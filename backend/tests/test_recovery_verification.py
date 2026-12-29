"""Whether a restored installation is whole (app/recovery.py; docs/backup-and-recovery.md; production readiness, 28 December
2026). Nothing checked one before: `migrate check` looks at the schema and `provision-*-key --check` at the keys, and the
application's own verifications write to the ledger they verify and see one organisation each.

Damage is planted by the owner of the tables, who lifts the append-only triggers for it, and undone again. The command as
an operator runs it needs PostgreSQL; the restore of a real dump and its files is rehearsed by
.github/scripts/restore_rehearsal.py (docs/backup-and-recovery.md). Other tests of a whole run leave damage behind on
purpose, so what is compared is what each fault adds."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text, update

from conftest import H
from key_evidence_support import (MASTER, SIGNING, captured, ed25519_pem, new_organisation,  # noqa: F401
                                  session_keys)


def examine(manifest=None):
    from app.db import AdminSession
    from app.recovery import examine
    with AdminSession() as db:
        return examine(db, manifest)


def flat(findings) -> set[tuple[str, str]]:
    return {(check, p) for check, ps in findings.problems.items() for p in ps}


@pytest.fixture(scope="module")
def org(client):
    """An organisation with three items, one of them erased, two verifications, a checkpoint and a signed package."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    from app.platform import utcnow
    o = new_organisation()
    o.items = [captured(client, o) for _ in range(3)]
    with AdminSession() as db:
        for i in o.items[:2]:
            assert evd.verify_evidence(db, db.get(EvidenceArtifact, i.id), o.cco)["result"] == "VERIFIED"
        erased = evd.erase_payload(db, db.get(EvidenceArtifact, o.items[2].id), o.cco, "retention")
        db.commit()
        evd.delete_object(erased)
        o.checkpoint = evd.create_checkpoint(db, tenant_id=o.tenant).checkpoint_id
        o.package = evd.build_package(db, tenant_id=o.tenant, entity_id=o.entity, period_from=utcnow(), period_to=utcnow(),
                                      evidence=[db.get(EvidenceArtifact, o.items[0].id)], snapshots=[], evaluations=[], chains=[],
                                      ipe=[], include_payloads=True, actor_id=o.cco, record_cutoff_seq=1).package_id
        db.commit()
    return o


def _mine(findings, o) -> list:
    return [p for p in flat(findings) if any(i in p[1] for i in (o.tenant, *(x.id for x in o.items), o.checkpoint, o.package))]


# ------------------------------------------------------------------------------------------------ nothing wrong
def test_what_the_installation_holds_is_whole(client, org):
    out = examine()
    assert _mine(out, org) == [] and not {"keys", "content releases", "evidence storage"} & set(out.problems)
    assert set(out.checked) == {"keys", "evidence ledgers", "evidence", "checkpoints", "evidence packages",
                                "content releases", "evidence storage"}


@pytest.mark.parametrize("column, value", [("event_type", "VERIFIED"), ("reason", "another"), ("evidence_id", "another-item")])
def test_the_applications_own_check_finds_a_rewritten_column(client, org, column, value):
    """ZA-EVD-001 §05: the ledger detects modification of earlier events. The API shows these three columns and reads the
    lifecycle from them; only the copy in the hashed body was checked, so the ledger was VERIFIED with another type."""
    def verified():
        r = client.post("/api/ledger/verify", headers=H(org.cco))
        assert r.status_code == 200, r.text
        return r.json()["result"], r.json()["first_failing_seq"]
    assert verified() == ("VERIFIED", None)
    undo = _change("evidence_ledger_event", column, lambda was: value, EVENT, org.tenant)
    try:
        assert verified() == ("FAILED", 3)
    finally:
        undo()
    assert verified() == ("VERIFIED", None)


def test_the_examination_changes_nothing(client, org):
    """Not one row and not one file, unlike the verifications that the application runs."""
    from app.db import DATA_DIR, AdminSession, Base

    def state():
        with AdminSession() as db:
            rows = {t.name: db.execute(select(func.count()).select_from(t)).scalar() for t in Base.metadata.sorted_tables}
            rows["last_verified"] = db.execute(text("SELECT sum(last_verified_seq) FROM evidence_tenant_ledger_head")).scalar()
        return rows, {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in DATA_DIR.rglob("*")
                      if p.is_file() and not p.name.startswith("assure.db")}
    before = state()
    examine(_manifest())
    assert state() == before


# ------------------------------------------------------------------------------------------------ damage
@contextmanager
def _unguarded(*tables: str):
    """The owner's session, with the triggers of these tables lifted inside its own transaction only."""
    from app.db import IS_POSTGRES, AdminSession
    with AdminSession() as db:
        for state in ("DISABLE", "ENABLE"):
            for t in tables if IS_POSTGRES else ():
                db.execute(text(f"ALTER TABLE {t} {state} TRIGGER USER"))
            if state == "DISABLE":
                yield db
                db.flush()
        db.commit()


def _change(table: str, column: str, value, where: str, key: str):
    """Sets one column and returns what puts it back."""
    from app.db import AdminSession, Base
    t, row = Base.metadata.tables[table], text(where).bindparams(k=key)
    with AdminSession() as db:
        was = db.execute(select(t.c[column]).where(row)).scalar_one()

    def put(v):
        with _unguarded(table) as db:
            assert db.execute(update(t).where(row).values({column: v})).rowcount == 1
    put(value(was))
    return lambda: put(was)


def _file(path, change):
    data, mode = path.read_bytes(), path.stat().st_mode
    path.chmod(0o666)
    change(path, data)

    def undo():
        path.write_bytes(data)
        path.chmod(mode)
    return undo


def _flip(path, data):
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))


def _worm(o):
    from app.engines.evidence import WORM_DIR
    return WORM_DIR / f"checkpoint-{o.checkpoint}.json"


def _zip(o):
    from app.engines.evidence import PACKAGE_DIR
    return PACKAGE_DIR / f"{o.package}.zip"


def _rewritten_ledger(o):
    """Somebody with the database but not the signing key: an event's content is changed and every later hash and the head
    are calculated again, so the chain itself holds."""
    from app.engines.evidence import ledger_hash
    from app.models import EvidenceLedgerEvent, TenantLedgerHead
    tables = "evidence_ledger_event", "evidence_tenant_ledger_head"
    with _unguarded(*tables) as db:
        events = db.query(EvidenceLedgerEvent).filter_by(tenant_id=o.tenant).order_by(EvidenceLedgerEvent.ledger_seq).all()
        head = db.get(TenantLedgerHead, o.tenant)
        was = [(e.event_id, e.canonical_event_body, e.previous_event_hash, e.event_hash, e.reason) for e in events], head.current_event_hash
        prev = events[2].event_hash
        for i, e in enumerate(events[3:]):
            if i == 0:
                e.canonical_event_body, e.reason = {**e.canonical_event_body, "reason": "another reason"}, "another reason"
            e.previous_event_hash = prev
            e.event_hash = prev = ledger_hash(o.tenant, e.ledger_seq, prev, e.canonical_event_body)
        head.current_event_hash = prev

    def undo():
        with _unguarded(*tables) as again:
            for event_id, body, previous, own, reason in was[0]:
                row = again.get(EvidenceLedgerEvent, event_id)
                row.canonical_event_body, row.previous_event_hash, row.event_hash, row.reason = body, previous, own, reason
            again.get(TenantLedgerHead, o.tenant).current_event_hash = was[1]
    return undo


EVENT = "event_id = (SELECT event_id FROM evidence_ledger_event WHERE tenant_id = :k AND ledger_seq = 3)"
DAMAGE = {
    "object altered": (lambda o: _file(o.items[0].path, _flip), {("evidence", "altered")}),
    "object missing": (lambda o: _file(o.items[0].path, lambda p, d: p.unlink()), {("evidence", "object is missing")}),
    "object of another item": (lambda o: _file(o.items[0].path, lambda p, d: p.write_bytes(o.items[1].stored)),
                               {("evidence", "altered")}),
    "stored key damaged": (lambda o: _change("evidence_artifact", "wrapped_dek", lambda w: b"\0" * 60, "evidence_id = :k",
                                             o.items[0].id), {("evidence", "does not open it")}),
    "record altered": (lambda o: _change("evidence_artifact", "ciphertext_digest", lambda w: "0" * 64, "evidence_id = :k",
                                         o.items[0].id), {("evidence", "not what the ledger says")}),
    "erasure undone": (lambda o: _change("evidence_artifact", "object_key", lambda w: "f" * 32, "evidence_id = :k",
                                         o.items[2].id), {("evidence", "content is gone, unrecorded")}),
    "erased without a record": (lambda o: _change("evidence_artifact", "object_key", lambda w: None, "evidence_id = :k",
                                                  o.items[0].id), {("evidence", "content is gone, unrecorded")}),
    "ledger event altered": (lambda o: _change("evidence_ledger_event", "canonical_event_body", lambda w: {"x": 1}, EVENT,
                                               o.tenant), {("evidence ledgers", "does not hold at event 3"),
                                                           ("evidence", "not what the ledger says")}),
    # What the hash covers is unchanged in these two: the type and the reason that the API shows are columns of their own.
    "ledger event given another reason": (lambda o: _change("evidence_ledger_event", "reason", lambda w: "another", EVENT, o.tenant),
                                          {("evidence ledgers", "does not hold at event 3")}),
    "ledger event given another type": (lambda o: _change("evidence_ledger_event", "event_type", lambda w: "VERIFIED", EVENT,
                                                          o.tenant), {("evidence ledgers", "does not hold at event 3"),
                                                                      ("evidence", "does not record its capture")}),
    "ledger cut off": (lambda o: _change("evidence_tenant_ledger_head", "current_seq", lambda w: w + 1, "tenant_id = :k",
                                         o.tenant), {("evidence ledgers", "its head at")}),
    "ledger rewritten": (_rewritten_ledger, {("checkpoints", "as it was signed")}),
    "checkpoint altered": (lambda o: _change("evidence_ledger_checkpoint", "merkle_root", lambda w: "0" * 64,
                                             "checkpoint_id = :k", o.checkpoint), {("checkpoints", "differ")}),
    "checkpoint file missing": (lambda o: _file(_worm(o), lambda p, d: p.unlink()), {("checkpoints", "copy is missing")}),
    "checkpoint signature altered in both": (
        lambda o: (lambda a, b: lambda: (a(), b()))(
            _change("evidence_ledger_checkpoint", "cell_signature", lambda w: "00" * 64, "checkpoint_id = :k", o.checkpoint),
            _file(_worm(o), lambda p, d: p.write_text(json.dumps({**json.loads(d), "cell_signature": "00" * 64})))),
        {("checkpoints", "signature does not hold")}),
    "package altered": (lambda o: _file(_zip(o), lambda p, d: p.write_bytes(d[:-200])), {("evidence packages", "not a readable package")}),
    "package missing": (lambda o: _file(_zip(o), lambda p, d: p.unlink()), {("evidence packages", "file is missing")}),
}


@pytest.mark.parametrize("fault", DAMAGE)
def test_each_kind_of_damage_is_found_and_nothing_else_is_blamed(client, org, fault):
    plant, expected = DAMAGE[fault]
    before = flat(examine())
    undo = plant(org)
    try:
        found = flat(examine()) - before
    finally:
        undo()
    assert {(check, why) for check, why in expected if any(check == c and why in p for c, p in found)} == expected, found
    assert {c for c, _ in found} == {c for c, _ in expected}, found
    assert flat(examine()) == before


@pytest.mark.parametrize("name", [MASTER, SIGNING])
@pytest.mark.parametrize("state", ["another", "missing"])
def test_a_restore_with_the_wrong_keys_is_not_whole(client, org, session_keys, name, state):
    if state == "missing":
        session_keys.remove(name)
    else:
        session_keys.put(name, os.urandom(32) if name == MASTER else ed25519_pem())
    found = examine()
    assert [p for p in found.problems["keys"] if p.endswith("KEY_LOST" if state == "missing" else "KEY_CONFLICT")]
    if name == MASTER:
        assert ("evidence", f"evidence {org.items[0].id}: " + (
            "the master key here does not open it" if state == "another" else
            "there is no usable master key to open it with")) in flat(found)
    else:  # a checkpoint names its own key and keeps it beside the signature: it still verifies
        assert found.problems["content releases"] and not [p for p in _mine(found, org) if p[0] == "checkpoints"]
        assert [n for n in found.notes if "signed with another key" in n]


def test_a_file_that_the_database_does_not_know_is_a_note(client, org):
    from app.engines.evidence import OBJECT_DIR
    extra = OBJECT_DIR / "00000000000000000000000000000000.bin"
    before = examine()
    extra.write_bytes(b"later")
    try:
        after = examine()
    finally:
        extra.unlink()
    assert flat(after) == flat(before)
    assert [n for n in after.notes if n not in before.notes and "evidence object file(s) that the database does not know" in n]


# ------------------------------------------------------------------------------------------------ the manifest
def _manifest() -> dict:
    from app.db import AdminSession
    from app.recovery import describe
    with AdminSession() as db:
        return json.loads(json.dumps(describe(db), default=str))


def test_a_restore_must_contain_what_the_manifest_names(client, org):
    m = _manifest()
    captured(client, org)  # the API goes on while the backup is made
    assert "manifest" not in examine(m).problems
    head = m["ledger_heads"][org.tenant]
    for change, why in [
            ({"ledger_heads": {**m["ledger_heads"], org.tenant: {**head, "seq": head["seq"] + 100}}}, "is missing or another"),
            ({"ledger_heads": {**m["ledger_heads"], org.tenant: {**head, "hash": "0" * 64}}}, "is missing or another"),
            ({"ledger_heads": {**m["ledger_heads"], "tenant-gone": {"seq": 1, "hash": "0" * 64}}}, "tenant-gone"),
            ({"counts": {**m["counts"], "audit_events": m["counts"]["audit_events"] + 1000}}, "audit_events"),
            ({"record_seq": m["record_seq"] + 1000}, "record sequence ends at"), ({"cell_id": "another-cell"}, "cell_id"),
            ({"signer_key_id": "ed25519:0000000000000000"}, "signer_key_id")]:
        found = examine({**m, **change}).problems["manifest"]
        assert len(found) == 1 and why in found[0], (change, found)


def test_the_manifest_holds_no_key_no_name_and_no_content(client, org):
    from app.db import IS_POSTGRES, AdminSession, context_key
    from app.engines import keys
    from app.models import Actor, LegalEntity, Tenant
    said = json.dumps(_manifest())
    with AdminSession() as db:
        names = {n for t in (Actor.display_name, Actor.email, LegalEntity.legal_name, Tenant.legal_name)
                 for n in db.execute(select(t)).scalars() if n and len(n) > 4}
    assert names and not [n for n in names if n in said]
    secret = [keys._master(), org.items[0].content, *([context_key()] if IS_POSTGRES else [])]
    assert not [s for s in secret if s.hex() in said or hashlib.sha256(s).hexdigest()[:16] in said]


def test_a_manifest_is_never_written_over_another(tmp_path):
    from app.recovery import read_manifest, write_manifest
    m = {"format": "zoiko-assure-recovery-manifest/1", "taken_at": "t", "schema_revision": None, "cell_id": "c",
         "signer_key_id": None, "record_seq": 1, "ledger_heads": {"t": {"seq": 1, "hash": "h"}}, "counts": {"evidence": 1}}
    digest = write_manifest(tmp_path / "m.json", m)
    assert read_manifest(tmp_path / "m.json") == m
    assert hashlib.sha256((tmp_path / "m.json").read_bytes()).hexdigest() == digest
    with pytest.raises(RuntimeError, match="exists already"):
        write_manifest(tmp_path / "m.json", {})
    assert read_manifest(tmp_path / "m.json") == m
    with pytest.raises(RuntimeError, match="could not be written"):
        write_manifest(tmp_path / "no such folder" / "m.json", m)
    for data in (b"", b"[]", b"{}", b"\xff", b'{"format": "other"}',
                 json.dumps({**m, "record_seq": "1"}).encode(), json.dumps({**m, "ledger_heads": {"t": 1}}).encode(),
                 json.dumps({k: v for k, v in m.items() if k != "cell_id"}).encode()):
        (tmp_path / "bad.json").write_bytes(data)
        with pytest.raises(RuntimeError, match="no recovery manifest"):
            read_manifest(tmp_path / "bad.json")


# ------------------------------------------------------------------------------------------------ the command
def _run(*args, **env):
    r = subprocess.run([sys.executable, "-m", "app.recovery", *args], env={**os.environ, **env}, capture_output=True,
                       text=True, timeout=120, encoding="utf-8")
    return SimpleNamespace(code=r.returncode, said=r.stdout + r.stderr)


def test_the_command(client, org, tmp_path):
    from app.db import ADMIN_DATABASE_URL, IS_POSTGRES
    if not IS_POSTGRES:
        r = _run("verify")
        assert r.code == 1 and "PostgreSQL only" in r.said and "Traceback" not in r.said
        pytest.skip("PostgreSQL-only")  # verbatim: the CI backend-unit gate's --allow-skip-reason
    from sqlalchemy.engine import make_url
    path = tmp_path / "manifest.json"
    r = _run("manifest", "--out", str(path))
    assert r.code == 0 and hashlib.sha256(path.read_bytes()).hexdigest() in r.said, r.said
    # The command answers for the whole database, and in a whole run other modules have left damage in it on purpose
    # (alphabetically before this one). So it must say exactly what the examination finds, about each check. That an
    # undamaged installation passes as a whole is proved on one of its own by .github/scripts/restore_rehearsal.py.
    found = examine(json.loads(path.read_bytes()))
    assert _mine(found, org) == []
    whole = _run("verify", "--manifest", str(path))
    assert whole.code == (2 if found.problems else 0), whole.said
    assert ("Whole: every check passed." in whole.said) is not bool(found.problems)
    for check in ("schema", "runtime role", "keys", "evidence ledgers", "evidence", "checkpoints", "evidence packages",
                  "content releases", "manifest", "evidence storage"):
        bad = len(found.problems.get(check, []))
        assert (f"FAIL  {check}: {bad} problem(s)" if bad else f"PASS  {check}: ") in whole.said, whole.said
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "record_seq": 10 ** 9}))
    cut = _run("verify", "--manifest", str(path))
    assert cut.code == 2 and "FAIL  manifest: 1 problem(s)" in cut.said and "Do not start the API" in cut.said
    moved = _run("verify", ZA_DATA_DIR=str(tmp_path / "other"))  # another installation's folder: no context key in it
    assert moved.code == 1 and "does not hold the database's context key" in moved.said, moved.said
    elsewhere = _run("verify", ZA_ENVIRONMENT="development")
    assert elsewhere.code == 2 and "REFUSED" in elsewhere.said
    assert _run("verify", ZA_ENVIRONMENT="production").code == 1  # no managed key storage: no key is read there
    password = make_url(ADMIN_DATABASE_URL).password
    assert not [r for r in (whole, cut, moved, elsewhere) if password in r.said or "Traceback" in r.said]


def test_the_command_cannot_write(client, org):
    """PostgreSQL itself refuses a change in the transaction that the command reads in."""
    from sqlalchemy.exc import DBAPIError

    from app import recovery
    from app.db import IS_POSTGRES, AdminSession
    assert 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY' in open(recovery.__file__, encoding="utf-8").read()
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # verbatim: the CI backend-unit gate's --allow-skip-reason
    with AdminSession() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        assert "evidence" in recovery.examine(db).checked
        with pytest.raises(DBAPIError, match="read-only transaction"):
            db.execute(text("UPDATE evidence_tenant_ledger_head SET last_verified_seq = 0"))
