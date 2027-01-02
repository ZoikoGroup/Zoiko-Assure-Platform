"""Whether an installation restored from a backup is whole: the database, the evidence files and the keys belong together,
nothing is missing, and every hash and signature still holds (ZA-EVD-001 §9, §17, §25; docs/backup-and-recovery.md).

    python -m app.recovery manifest --out FILE      before a backup: what a restore of it has to contain
    python -m app.recovery verify [--manifest FILE] after a restore, before the API is started

An operator runs both where the API's ZA_DATA_DIR is mounted, with the settings of the API and the migration role
(DATABASE_ADMIN_URL), which sees every organisation. Both read one unchanging state of the database in a transaction that
PostgreSQL itself keeps read-only, and change no file: unlike the checks in the application (app/engines/evidence.py), they
record no ledger event, no incident and no audit entry, and never repair anything.

What only the manifest can tell. A database and files that are both older than they should be are consistent, so without it
an outdated or cut-off backup passes. The manifest names how far each organisation's ledger had come and with which hash:
the restored one must contain exactly that event, and may go on after it. So the manifest is written first, then the
database is dumped, then the files are copied, and the API may keep running. The manifest holds identifiers, counts and
hashes: no key, no name and no content. It is not signed: the signing key has no approved use for it (ZA-ADR-001 C-07), so
keep it, or the digest that is printed, apart from the backup.

What nothing here can tell: evidence that was erased after the backup is back with it. Those erasures must be repeated; which
record names them after a loss is not decided.

Exit 0: whole. 2: something is not, or this is refused. 1: it could not be checked."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

if __name__ == "__main__":  # an operator tool, as app.migrate: backend/.env may supply DATABASE_ADMIN_URL. Must be set
    os.environ.setdefault("ZA_ADMIN_TOOL", "1")  # before app.db is first imported (below).

from cryptography.exceptions import InvalidTag  # noqa: E402
from cryptography.hazmat.primitives.serialization import load_pem_public_key  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from . import environment  # noqa: E402
from .db import CELL_ID, DATA_DIR, IS_POSTGRES  # noqa: E402
from .engines import custody, keys  # noqa: E402
from .engines import evidence as evd  # noqa: E402
from .engines.release_verification import verify_release  # noqa: E402
from .models import (AuditEvent, ContentRelease, EvidenceArtifact, EvidenceLedgerEvent, EvidencePackage,  # noqa: E402
                     LedgerCheckpoint, TenantLedgerHead, utcnow)
from .platform import canonical_json, current_watermark  # noqa: E402

FORMAT = "zoiko-assure-recovery-manifest/1"
COUNTED = {"evidence": EvidenceArtifact, "ledger_events": EvidenceLedgerEvent, "checkpoints": LedgerCheckpoint,
           "packages": EvidencePackage, "content_releases": ContentRelease, "audit_events": AuditEvent}
SHOWN = 20  # of each check: a lost folder would name every item


@dataclass
class Findings:
    """`problems` maps a check to what is wrong, one entry per item; a check without any passed."""
    checked: dict[str, str] = field(default_factory=dict)
    problems: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def of(self, check: str, problems: list[str], detail: str) -> None:
        self.checked[check] = detail
        if problems:
            self.problems[check] = problems


# ------------------------------------------------------------------------------------------------ the checks
def _events(db: Session) -> Iterator:
    e = EvidenceLedgerEvent
    return db.execute(select(e.tenant_id, e.ledger_seq, e.evidence_id, e.event_type, e.previous_event_hash, e.event_hash,
                             e.canonical_event_body, e.reason).order_by(e.tenant_id, e.ledger_seq)
                      .execution_options(yield_per=1000))


def ledgers(db: Session, out: Findings, wanted: set[tuple[str, int]]) -> tuple[dict, dict, set]:
    """Every organisation's chain from its first event, against its head. Returns the hashes at the `wanted` positions,
    and of the events: what each item was captured as, and which items were erased."""
    heads = {h.tenant_id: h for h in db.execute(select(TenantLedgerHead)).scalars()}
    problems, at, captured, erased = [], {}, {}, set()
    last: dict[str, tuple[int, str]] = {}
    broken: set[str] = set()
    n = 0
    for event in _events(db):
        tenant, seq, evidence_id, kind, _, stored, body, _ = event
        n += 1
        before, prev = last.get(tenant, (0, evd.GENESIS_HASH))
        if tenant not in broken:
            if not evd.event_holds(tenant, before + 1, prev, event):
                broken.add(tenant)  # what follows cannot be right either: the first place is what to look at
                problems.append(f"organisation {tenant}: the ledger does not hold at event {before + 1}")
        last[tenant] = (seq, stored)
        if (tenant, seq) in wanted:
            at[(tenant, seq)] = stored
        if kind == "MANIFEST_CREATED":
            captured[evidence_id] = (tenant, seq, body if isinstance(body, dict) else {})
        elif kind == "PAYLOAD_ERASED":
            erased.add(evidence_id)
    for tenant in sorted({*heads, *last} - broken):
        head = heads.get(tenant)
        if head is None:
            problems.append(f"organisation {tenant}: the ledger has no head")
        elif (head.current_seq, head.current_event_hash) != last.get(tenant, (0, evd.GENESIS_HASH)):
            problems.append(f"organisation {tenant}: the ledger ends at event {last.get(tenant, (0,))[0]}, its head at "
                            f"{head.current_seq}")
    out.of("evidence ledgers", problems, f"{n} event(s) of {len(last)} organisation(s)")
    return at, captured, erased


def _item_problem(a, captured: tuple | None, erased: bool) -> str | None:
    if captured is None:
        return "the ledger does not record its capture"
    tenant, seq, body = captured
    if (tenant, seq, body.get("ciphertext_digest"), body.get("plaintext_hmac"), body.get("size_bytes")) != (
            a.tenant_id, a.ledger_seq, a.ciphertext_digest, a.plaintext_hmac, a.size_bytes):
        return "its record is not what the ledger says was captured"
    if a.object_key is None or a.wrapped_dek is None:
        return None if erased and a.object_key is None and a.wrapped_dek is None else "its content is gone, unrecorded"
    if erased:
        return "it was erased, but its content is still referred to"
    try:
        data = (evd.OBJECT_DIR / f"{a.object_key}.bin").read_bytes()
    except FileNotFoundError:
        return "its stored object is missing"
    except OSError as e:
        return f"its stored object cannot be read ({type(e).__name__})"
    if hashlib.sha256(data).hexdigest() != a.ciphertext_digest:
        return "its stored object was altered"
    try:
        content = keys.decrypt_payload(a.tenant_id, a.evidence_id, data, a.wrapped_dek)
        if len(content) != a.size_bytes or \
                keys.hmac_plaintext(a.tenant_id, content, a.fingerprint_key_version) != a.plaintext_hmac:
            return "its content is not what was captured"
    except keys.KeyMismatchError:
        return "the master key here does not open it"
    except (keys.KeyMaterialError, OSError):
        return "there is no usable master key to open it with"
    except (InvalidTag, ValueError):
        return "its content cannot be decrypted"
    return None


def evidence(db: Session, out: Findings, captured: dict, erased: set) -> None:
    """Every item: its record against its ledger entry, and its stored object read, opened and compared."""
    a, problems, n, objects = EvidenceArtifact, [], 0, set()
    seen = set()
    for item in db.execute(select(a.evidence_id, a.tenant_id, a.ledger_seq, a.object_key, a.wrapped_dek, a.size_bytes,
                                  a.ciphertext_digest, a.plaintext_hmac, a.fingerprint_key_version)
                           .order_by(a.record_seq).execution_options(yield_per=100)):
        n += 1
        seen.add(item.evidence_id)
        if item.object_key:
            objects.add(f"{item.object_key}.bin")
        if why := _item_problem(item, captured.get(item.evidence_id), item.evidence_id in erased):
            problems.append(f"evidence {item.evidence_id}: {why}")
    problems += [f"evidence {i}: the ledger records its capture, but there is no such item" for i in captured if i not in seen]
    out.of("evidence", problems, f"{n} item(s), {len(objects)} with content")
    _unknown(out, evd.OBJECT_DIR, "*.bin", objects, "evidence object")


def _unknown(out: Findings, folder: Path, pattern: str, known: set[str], what: str) -> None:
    if n := sum(1 for p in folder.glob(pattern) if p.name not in known):
        out.notes.append(f"{n} {what} file(s) that the database does not know: the files were copied after the database "
                         "was dumped, as they should be, or the database is older than it should be (the manifest tells)")


def _public_key(record: dict, signer: str):
    """The key a checkpoint was signed with: the installation's, or the one kept beside the signature, if it is the one
    that is named."""
    held = keys.existing_public_key()
    if held is not None and keys.key_id_of(held) == signer:
        return held
    other = load_pem_public_key(str(record.get("public_key_pem", "")).encode())
    return other if keys.key_id_of(other) == signer else None


def checkpoints(db: Session, out: Findings, at: dict) -> None:
    """Each checkpoint: its copy in the write-once store, its Merkle root, its signature, and that the ledgers contain the
    very events it signed. The last also finds a ledger that was rewritten together with all its hashes."""
    problems, known, others = [], set(), 0
    for cp in db.execute(select(LedgerCheckpoint).order_by(LedgerCheckpoint.created_at)).scalars():
        known.add(cp.worm_object_ref)
        name = f"checkpoint {cp.checkpoint_id}"
        manifest = canonical_json(evd.checkpoint_manifest(cp))
        try:
            record = json.loads((evd.WORM_DIR / Path(cp.worm_object_ref).name).read_bytes())
        except FileNotFoundError:
            problems.append(f"{name}: its write-once copy is missing")
            continue
        except (OSError, ValueError):
            problems.append(f"{name}: its write-once copy cannot be read")
            continue
        if not isinstance(record, dict) or canonical_json(record.get("manifest")) != manifest or (
                record.get("cell_signature"), record.get("signer_key_id")) != (cp.cell_signature, cp.signer_key_id):
            problems.append(f"{name}: its record and its write-once copy differ")
            continue
        try:
            public = _public_key(record, cp.signer_key_id)
            signed = public is not None and keys.verify_with(public, manifest, bytes.fromhex(cp.cell_signature))
            leaves = [evd.leaf_hash(x["tenant_id"], x["head_seq"], x["head_hash"]) for x in cp.leaves]
            root = evd.merkle_root_and_proofs(leaves)[0]
        except (ValueError, TypeError, KeyError, IndexError):
            problems.append(f"{name}: it is malformed")
            continue
        if not signed or hashlib.sha256(manifest).hexdigest() != cp.manifest_hash:
            problems.append(f"{name}: its signature does not hold")
        elif root != cp.merkle_root or leaves != [x["leaf"] for x in cp.leaves]:
            problems.append(f"{name}: its Merkle root does not hold")
        elif missing := [x for x in cp.leaves if at.get((x["tenant_id"], x["head_seq"])) != x["head_hash"]]:
            problems.append(f"{name}: the ledger of organisation {missing[0]['tenant_id']} does not contain event "
                            f"{missing[0]['head_seq']} as it was signed")
        others += keys.existing_public_key() is None or public != keys.existing_public_key()
    out.of("checkpoints", problems, f"{len(known)} signed")
    if others:
        out.notes.append(f"{others} checkpoint(s) were signed with another key than the one stored here")
    _unknown(out, evd.WORM_DIR, "checkpoint-*.json", known, "checkpoint")


def packages(db: Session, out: Findings) -> None:
    problems, known = [], set()
    for p in db.execute(select(EvidencePackage).order_by(EvidencePackage.created_at)).scalars():
        name = Path(p.file_ref).name
        known.add(name)
        try:
            data = (evd.PACKAGE_DIR / name).read_bytes()
        except OSError as e:
            problems.append(f"package {p.package_id}: its file " + ("is missing" if isinstance(e, FileNotFoundError) else
                                                                   f"cannot be read ({type(e).__name__})"))
            continue
        if found := evd.stored_package_problems(p, data):
            problems.append(f"package {p.package_id}: {'; '.join(found)}")
    out.of("evidence packages", problems, f"{len(known)} signed")
    _unknown(out, evd.PACKAGE_DIR, "*.zip", known, "package")


def releases(db: Session, out: Findings) -> None:
    """The signed content releases. Whether the signing key is a trusted release authority is an open decision
    (app/engines/release_verification.py) and no damage; what the signature covers is checked in full."""
    problems, n = [], 0
    for r in db.execute(select(ContentRelease).order_by(ContentRelease.published_at)).scalars():
        n += 1
        report = verify_release(db, r)
        if report["signature"]["status"] != "VALID" or report["integrity"] != "INTACT":
            problems.append(f"content release {r.content_release_id}: signature {report['signature']['status']}, content "
                            f"{report['integrity']}")
    out.of("content releases", problems, f"{n} signed")


def own_keys(db: Session, out: Findings) -> None:
    """Both keys are the installation's own, as `provision-*-key --check` sees them."""
    from .key_provisioning import EVIDENCE_KEY, READY, SIGNING_KEY, state
    found = {k.name: state(db, k) for k in (EVIDENCE_KEY, SIGNING_KEY)}
    out.of("keys", [f"{name}: {st}" for name, st in found.items() if st != READY], "both are on record and the right ones")


def against(db: Session, out: Findings, manifest: dict, at: dict) -> None:
    """The restored state contains everything the manifest names."""
    problems, now = [], describe(db)
    for what in ("cell_id", "signer_key_id"):
        if manifest[what] != now[what]:
            problems.append(f"{what}: {now[what]} here, {manifest[what]} in the manifest")
    if now["record_seq"] < manifest["record_seq"]:
        problems.append(f"the record sequence ends at {now['record_seq']}; the manifest names {manifest['record_seq']}")
    for tenant, head in sorted(manifest["ledger_heads"].items()):
        if head["seq"] and at.get((tenant, head["seq"])) != head["hash"]:
            problems.append(f"organisation {tenant}: event {head['seq']} of its ledger is missing or another one")
    problems += [f"{what}: {now['counts'][what]} here, {n} in the manifest" for what, n in manifest["counts"].items()
                 if now["counts"].get(what, 0) < n]
    out.of("manifest", problems, f"everything recorded until {manifest['taken_at']} is here")
    if manifest["schema_revision"] != now["schema_revision"]:
        out.notes.append(f"the schema was at revision {manifest['schema_revision']} and is at {now['schema_revision']} here")


def examine(db: Session, manifest: dict | None = None) -> Findings:
    """Everything above, for the whole installation. Read-only."""
    out = Findings()
    wanted = {(x["tenant_id"], x["head_seq"]) for leaves in db.execute(select(LedgerCheckpoint.leaves)).scalars()
              for x in leaves if isinstance(x, dict) and "tenant_id" in x and "head_seq" in x}
    if manifest:
        wanted |= {(t, h["seq"]) for t, h in manifest["ledger_heads"].items()}
    own_keys(db, out)
    at, captured, erased = ledgers(db, out, wanted)
    evidence(db, out, captured, erased)
    checkpoints(db, out, at)
    packages(db, out)
    releases(db, out)
    if manifest:
        against(db, out, manifest, at)
    found = custody.problem(evd.FOLDERS, evd.MAX_UPLOAD_BYTES)
    out.of("evidence storage", [found] if found else [], "the folders can be written and have room")
    return out


# ------------------------------------------------------------------------------------------------ the manifest
def describe(db: Session) -> dict:
    """What a restore of this moment's backup has to contain."""
    try:
        signer = keys.signer_key_id()
    except (keys.KeyMaterialError, OSError):
        signer = None
    revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar() if IS_POSTGRES else None
    return {"format": FORMAT, "taken_at": utcnow().isoformat(), "environment": os.environ.get(environment.SETTING),
            "cell_id": CELL_ID, "schema_revision": revision, "signer_key_id": signer,
            "record_seq": current_watermark(db)["record_seq"],
            "ledger_heads": {h.tenant_id: {"seq": h.current_seq, "hash": h.current_event_hash}
                             for h in db.execute(select(TenantLedgerHead).order_by(TenantLedgerHead.tenant_id)).scalars()},
            "counts": {what: db.execute(select(func.count()).select_from(t)).scalar_one() for what, t in COUNTED.items()}}


def read_manifest(path: Path) -> dict:
    try:
        m = json.loads(path.read_bytes())
        if m["format"] != FORMAT:
            raise ValueError
        m["taken_at"], m["schema_revision"], m["cell_id"], m["signer_key_id"]
        if not all(isinstance(n, int) for n in (m["record_seq"], *m["counts"].values())) or not all(
                isinstance(h["seq"], int) and isinstance(h["hash"], str) for h in m["ledger_heads"].values()):
            raise ValueError
        return m
    except OSError as e:
        raise RuntimeError(f"The manifest cannot be read ({type(e).__name__}).") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("The file is no recovery manifest of this build.") from None


def write_manifest(path: Path, manifest: dict) -> str:
    """Never over an existing file: it may belong to another backup. Returns the file's SHA-256."""
    data = canonical_json(manifest) + b"\n"
    try:
        with open(path, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except FileExistsError:
        raise RuntimeError("The file exists already and was left as it is: give another name.") from None
    except OSError as e:
        raise RuntimeError(f"The manifest could not be written ({type(e).__name__}).") from None
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------------------------------------ the command
def _verify(db: Session, manifest: dict | None) -> int:
    from .db import engine
    from .migrate import check
    from .pg_bootstrap import RuntimeRoleError, verify_runtime_role
    out = Findings()
    out.of("schema", check(), "at this build's revision, with row-level security on every table of an organisation")
    try:
        with engine.connect() as conn:
            verify_runtime_role(conn)
        out.of("runtime role", [], "it can sign in and has no more rights than it needs")
    except RuntimeRoleError as e:
        out.of("runtime role", [str(e)], "")
    if any(p.startswith(("schema version", "model drift")) for p in out.problems.get("schema", [])):
        out.notes.append("nothing else was checked: the schema is not the one this build reads")
    else:
        rest = examine(db, manifest)
        out.checked |= rest.checked
        out.problems |= rest.problems
        out.notes += rest.notes
    for check_, detail in out.checked.items():
        found = out.problems.get(check_, [])
        print(f"PASS  {check_}: {detail}" if not found else f"FAIL  {check_}: {len(found)} problem(s)")
        for p in found[:SHOWN]:
            print(f"      {p}")
        if len(found) > SHOWN:
            print(f"      and {len(found) - SHOWN} more")
    for n in out.notes:
        print(f"NOTE  {n}")
    if manifest is None:
        print("NOTE  without --manifest, a backup that is older than it should be, or was cut off, is not noticed")
    print("Whole: every check passed." if not out.problems else
          f"NOT WHOLE: {len(out.problems)} check(s) failed. Do not start the API on it.")
    return 0 if not out.problems else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.recovery", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest", help="read-only, before a backup: write what a restore of it has to contain")
    m.add_argument("--out", required=True, type=Path, help="a new file, to be kept apart from the backup")
    v = sub.add_parser("verify", help="read-only, after a restore: exit 0 if the installation is whole, 2 if not")
    v.add_argument("--manifest", type=Path, help="the manifest written before the backup")
    args = ap.parse_args(argv)

    from sqlalchemy.exc import SQLAlchemyError

    from .db import AdminSession, check_database
    from .migrate import (AnotherEnvironment, OperationRefused, _admin_engine, _where, refuse_wrong_installation)
    try:
        if unknown := environment.problem():
            raise RuntimeError(f"{unknown}.")
        _admin_engine()  # PostgreSQL only
        keys.require_provider()
        manifest = read_manifest(args.manifest) if args.cmd == "verify" and args.manifest else None
        check_database(runtime=False)
        with AdminSession() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            refuse_wrong_installation(db.connection())  # the API could start here: the settings are one installation's
            print(f"Installation: {os.environ[environment.SETTING]}; cell {CELL_ID}; database {_where()}; data folder "
                  f"{DATA_DIR.resolve()}", flush=True)
            if args.cmd == "verify":
                return _verify(db, manifest)
            found = describe(db)
        digest = write_manifest(args.out, found)
        print(f"Written: {found['counts']['evidence']} evidence item(s), {len(found['ledger_heads'])} ledger(s), record "
              f"sequence {found['record_seq']}. SHA-256 {digest}. Now dump the database, then copy the data folder.")
        return 0
    except (AnotherEnvironment, OperationRefused) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:  # key storage, connection, role and settings: messages written for the operator
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    except SQLAlchemyError as e:  # the statement and its values are not repeated
        print(f"ERROR The database could not be read ({type(getattr(e, 'orig', None) or e).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
