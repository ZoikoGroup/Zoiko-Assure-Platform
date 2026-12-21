"""Evidence-ledger checkpoints are organisation checkpoints (security review L1).

evidence_ledger_checkpoint has no tenant column and no RLS: every organisation's checkpoints are in the one table. Before
L1, POST /ledger/checkpoint ran a cell job in system scope over every organisation's ledger head, and GET /ledger listed
the cell's latest checkpoints with their leaf_count (how many organisations had ledger activity in each window). These
tests prove, on SQLite and PostgreSQL 17:

  * POST /ledger/checkpoint checkpoints the caller's own organisation only: one leaf, its own head; no other
    organisation's head is read into it or changed by it;
  * its window starts where the organisation's own previous checkpoint ended, never where another organisation's did;
  * GET /ledger and GET /evidence/{id} show only the organisation's own checkpoints, never another organisation's or a
    cell checkpoint (as the route took before L1), and no leaf_count, leaf list or includes_tenant;
  * a package is anchored by the organisation's own checkpoint, so its signed checkpoint manifest carries the
    organisation's leaf alone, and the package verifies stored and uploaded;
  * a head last anchored by a cell checkpoint is re-anchored in the organisation's own checkpoint;
  * Zoiko platform principals are still refused.
"""
from __future__ import annotations

import io
import json
import secrets
import zipfile

import pytest

from conftest import H, add_principal

TAG = secrets.token_hex(4)
TENANT_A, ENTITY_A = "tenant-zoiko-group", "entity-eu"
A_ADMIN, A_AUDIT, A_OWNER, A_CCO, A_AUDITOR = "actor-admin", "actor-audit", "actor-owner", "actor-cco", "actor-ext-auditor"
TENANT_B, ENTITY_B, SUBJECT_B = f"tenant-l1-b-{TAG}", f"entity-l1-b-{TAG}", f"subj-l1-b-{TAG}"
B_CCO, B_OWNER = f"l1-b-cco-{TAG}", f"l1-b-owner-{TAG}"
CONTENT = "actor-content-analyst"  # Zoiko platform content staff (no organisation)
# A checkpoint as organisation routes show it: every recorded column except the leaf list and leaf_count.
VIEW_KEYS = {"checkpoint_id", "cell_id", "window_start", "window_end", "merkle_algorithm", "merkle_root", "manifest_hash",
             "cell_signature", "signer_key_id", "tsa_status", "tsa_note", "worm_object_ref", "status", "created_at"}
NEVER = ("leaf_count", "leaves", "includes_tenant")
VERIFIED = ("PASS", "PASS_WITH_WARNINGS")
S: dict = {}


@pytest.fixture(scope="module")
def world(client):
    """Organisation B (this module's own), with a CCO (package: may checkpoint) and a control owner (uploads)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TENANT_B, legal_name="L1 Probe Group B", contracting_region="UK"))
        db.flush()
        db.add(LegalEntity(entity_id=ENTITY_B, tenant_id=TENANT_B, legal_name="L1 Probe Ltd", country="GB",
                           home_cell_id=CELL_ID, subject_id=SUBJECT_B))
        db.add(Subject(subject_id=SUBJECT_B, tenant_id=TENANT_B, entity_id=ENTITY_B, subject_type="LEGAL_ENTITY",
                       display_name="L1 Probe Ltd"))
        add_principal(db, actor_id=B_CCO, tenant_id=TENANT_B, actor_type="HUMAN", display_name=B_CCO, roles=["CCO"])
        add_principal(db, actor_id=B_OWNER, tenant_id=TENANT_B, actor_type="HUMAN", display_name=B_OWNER,
                      roles=["CONTROL_OWNER"])
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _upload(client, actor: str, entity_id: str) -> str:
    """One manual evidence upload: a MANIFEST_CREATED event that moves the organisation's ledger head."""
    r = client.post("/api/evidence/upload", headers=H(actor),
                    files={"file": ("l1.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": entity_id, "title": "L1 probe", "coverage_from": "2026-07-01T00:00:00Z",
                          "coverage_to": "2026-08-01T00:00:00Z"})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _checkpoint(client, actor: str) -> dict:
    r = client.post("/api/ledger/checkpoint", headers=H(actor))
    assert r.status_code == 200, r.text
    return r.json()


def _head(tenant_id: str) -> dict | None:
    """Every column of the organisation's ledger head row."""
    from app.db import AdminSession
    from app.models import TenantLedgerHead
    with AdminSession() as db:
        h = db.get(TenantLedgerHead, tenant_id)
        return None if h is None else {c.key: getattr(h, c.key) for c in TenantLedgerHead.__table__.columns}


def _row(checkpoint_id: str):
    from app.db import AdminSession
    from app.models import LedgerCheckpoint
    with AdminSession() as db:
        return db.get(LedgerCheckpoint, checkpoint_id)


def _own_ids(tenant_id: str) -> list[str]:
    """The organisation's own checkpoints (one leaf, its own), newest first, read below the API."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    with AdminSession() as db:
        return [cp.checkpoint_id for cp, _ in evd.tenant_checkpoints(db, tenant_id)]


def _checkpoint_count() -> int:
    from sqlalchemy import func, select
    from app.db import AdminSession
    from app.models import LedgerCheckpoint
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(LedgerCheckpoint)).scalar_one()


def _cell_checkpoint():
    """A cell checkpoint over every changed head, as POST /ledger/checkpoint took one before L1 (system scope). Rows like
    it remain in existing databases; the table is append-only."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.security import system_scope
    with AdminSession() as db:
        with system_scope(db, "test: a cell checkpoint as POST /ledger/checkpoint took one before security review L1"):
            cp = evd.create_checkpoint(db, tenant_id=None)
        db.commit()
    assert cp is not None
    tenants = {leaf["tenant_id"] for leaf in cp.leaves}
    assert {TENANT_A, TENANT_B} <= tenants and cp.leaf_count == len(cp.leaves) >= 2, "a multi-organisation checkpoint"
    return cp


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _foreign(cp, own_tenant: str) -> list[str]:
    """Values of another organisation that a checkpoint row holds: its tenant ID, ledger head hash and leaf hash."""
    return [v for leaf in cp.leaves if leaf["tenant_id"] != own_tenant
            for v in (leaf["tenant_id"], leaf["head_hash"], leaf["leaf"])]


# -------------------------------------------------------------------------------------------------------- checkpoints
def test_an_organisation_checkpoint_covers_its_own_head_and_changes_no_other(client, world):
    from app.engines.evidence import leaf_hash
    _upload(client, A_OWNER, ENTITY_A)
    _upload(client, B_OWNER, ENTITY_B)  # B's head has changed too: a cell job would take it, and update it
    b_before = _head(TENANT_B)
    assert b_before["current_seq"] > b_before["last_checkpointed_seq"]

    out = _checkpoint(client, A_ADMIN)  # PLATFORM_ADMIN (checkpoint)
    assert set(out) == VIEW_KEYS, set(out) ^ VIEW_KEYS
    a = _head(TENANT_A)
    cp = _row(out["checkpoint_id"])
    leaf = leaf_hash(TENANT_A, a["current_seq"], a["current_event_hash"])
    assert cp.leaves == [{"tenant_id": TENANT_A, "head_seq": a["current_seq"], "head_hash": a["current_event_hash"],
                          "leaf": leaf}]
    assert cp.leaf_count == 1 and cp.merkle_root == out["merkle_root"] == leaf  # one leaf: the root is the leaf
    assert (a["last_checkpointed_seq"], a["last_checkpointed_hash"]) == (a["current_seq"], a["current_event_hash"])
    assert _head(TENANT_B) == b_before, "another organisation's head was changed"

    # Its event is the organisation's own, without a leaf count, and only that organisation sees it.
    a_events = [e for e in client.get("/api/outbox", headers=H(A_CCO)).json()
                if e["aggregate_id"] == out["checkpoint_id"]]
    assert [(e["event_type"], e["tenant_id"], e["payload"]) for e in a_events] == [
        ("evidence.chain_checkpointed", TENANT_A, {"merkle_root": leaf, "tsa_status": out["tsa_status"]})]
    assert out["checkpoint_id"] not in json.dumps(client.get("/api/outbox", headers=H(B_CCO)).json())
    S["a_first"] = out


def test_the_other_organisation_checkpoints_itself_without_touching_the_first(client, world):
    a_before = _head(TENANT_A)
    out = _checkpoint(client, B_CCO)  # CCO (package)
    cp = _row(out["checkpoint_id"])
    b = _head(TENANT_B)
    assert [leaf["tenant_id"] for leaf in cp.leaves] == [TENANT_B] and cp.leaf_count == 1
    assert cp.leaves[0]["head_seq"] == b["current_seq"] == b["last_checkpointed_seq"]
    assert _head(TENANT_A) == a_before
    # B's first checkpoint of its own: its window starts where it ends (no earlier checkpoint of B's), not where A's
    # checkpoint, taken just before, ended.
    assert out["window_start"] == out["window_end"] != S["a_first"]["window_end"]
    S["b_first"] = out


def test_a_window_starts_where_the_organisations_own_previous_checkpoint_ended(client, world):
    _upload(client, A_OWNER, ENTITY_A)
    out = _checkpoint(client, A_AUDIT)  # INTERNAL_AUDIT (package)
    assert _own_ids(TENANT_A)[:2] == [out["checkpoint_id"], S["a_first"]["checkpoint_id"]]
    # B checkpointed in between; A's window still runs from A's own previous checkpoint.
    assert out["window_start"] == S["a_first"]["window_end"] != S["b_first"]["window_end"]
    S["a_second"] = out


def test_nothing_new_means_no_checkpoint_and_no_change(client, world):
    from test_authorization import db_fingerprint
    count, before = _checkpoint_count(), db_fingerprint()
    assert _checkpoint(client, A_ADMIN) == {"message": "No new ledger events since this organisation's last checkpoint"}
    assert _checkpoint_count() == count and db_fingerprint() == before


def test_platform_principals_are_still_refused(client, world):
    count = _checkpoint_count()
    for method, path in (("POST", "/api/ledger/checkpoint"), ("GET", "/api/ledger")):
        r = client.request(method, path, headers=H(CONTENT))
        assert r.status_code == 403, (method, path, r.text)
    assert _checkpoint_count() == count


# ------------------------------------------------------------------------------------------------------------ reading
def test_an_organisation_lists_its_own_checkpoints_only(client, world):
    _upload(client, A_OWNER, ENTITY_A)
    _upload(client, B_OWNER, ENTITY_B)
    cell = _cell_checkpoint()
    S["cell"] = cell
    for actor, tenant, other in ((A_CCO, TENANT_A, TENANT_B), (A_AUDITOR, TENANT_A, TENANT_B),
                                 (B_CCO, TENANT_B, TENANT_A)):
        r = client.get("/api/ledger", headers=H(actor))
        assert r.status_code == 200, (actor, r.text)
        body = r.json()
        listed = [c["checkpoint_id"] for c in body["checkpoints"]]
        assert listed == _own_ids(tenant)[:20], actor  # its own, newest first, at most 20
        assert cell.checkpoint_id not in listed
        mine = (S["a_first"], S["a_second"]) if tenant == TENANT_A else (S["b_first"],)
        theirs = (S["b_first"],) if tenant == TENANT_A else (S["a_first"], S["a_second"])
        assert {c["checkpoint_id"] for c in mine} <= set(listed)
        assert all(set(c) == VIEW_KEYS for c in body["checkpoints"]), actor
        assert not set(NEVER) & set(_walk_keys(body)), actor
        text = json.dumps(body)
        for value in [cell.checkpoint_id, cell.merkle_root, other, *_foreign(cell, tenant),
                      *(c["checkpoint_id"] for c in theirs), *(c["merkle_root"] for c in theirs)]:
            assert value not in text, (actor, "another organisation's or the cell's checkpoint data")


def test_evidence_shows_only_an_own_checkpoint_and_a_cell_anchored_head_is_re_anchored(client, world):
    evidence_id = _upload(client, A_OWNER, ENTITY_A)
    _upload(client, B_OWNER, ENTITY_B)
    cell = _cell_checkpoint()  # A's head (with this evidence) is now anchored by a cell checkpoint only
    a = _head(TENANT_A)
    assert a["last_checkpointed_seq"] == a["current_seq"]
    shown = client.get(f"/api/evidence/{evidence_id}", headers=H(A_CCO)).json()
    assert shown["checkpoint"] is None  # not the cell checkpoint that lists another organisation
    assert cell.checkpoint_id not in json.dumps(shown) and cell.merkle_root not in json.dumps(shown)

    b_before = _head(TENANT_B)
    out = _checkpoint(client, A_ADMIN)  # no own checkpoint covers the head: one is taken, though nothing is new
    assert _row(out["checkpoint_id"]).leaves[0]["head_seq"] == a["current_seq"]
    assert _head(TENANT_B) == b_before
    from datetime import datetime
    from app.platform import ensure_utc
    shown = client.get(f"/api/evidence/{evidence_id}", headers=H(A_CCO)).json()["checkpoint"]
    assert {k: shown[k] for k in ("checkpoint_id", "merkle_root", "tsa_status")} == {
        k: out[k] for k in ("checkpoint_id", "merkle_root", "tsa_status")}
    assert ensure_utc(datetime.fromisoformat(shown["created_at"])) == ensure_utc(_row(out["checkpoint_id"]).created_at)
    assert client.get(f"/api/evidence/{evidence_id}", headers=H(B_CCO)).status_code == 404


# ----------------------------------------------------------------------------------------------------------- packages
def _lineages(client) -> list[str]:
    return [o["lineage_id"] for o in client.get("/api/obligations", headers=H(A_CCO)).json() if o["latest_snapshot"]]


def test_a_package_carries_only_the_organisations_own_checkpoint_and_verifies(client, world):
    from app.engines import keys
    from app.engines.evidence import PACKAGE_DIR, tenant_leaf
    from app.routers.evidence import _load_verifier
    _upload(client, A_OWNER, ENTITY_A)
    _upload(client, B_OWNER, ENTITY_B)
    cell = _cell_checkpoint()  # A's current head is anchored by a cell checkpoint only
    b_before = _head(TENANT_B)
    r = client.post("/api/packages", headers=H(A_AUDIT), json={
        "entity_id": ENTITY_A, "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
        "obligation_lineage_ids": _lineages(client)})
    assert r.status_code == 200, r.text
    pkg = r.json()
    assert not set(NEVER) & set(_walk_keys(pkg))
    assert _head(TENANT_B) == b_before, "building a package changed another organisation's head"

    raw = (PACKAGE_DIR / pkg["file_ref"]).read_bytes()
    z = zipfile.ZipFile(io.BytesIO(raw))
    stamp = json.loads(z.read("timestamp/checkpoint.json"))
    proof = json.loads(z.read("merkle-proofs/tenant-head-inclusion.json"))
    chain = json.loads(z.read("ledger-proofs/tenant-chain.json"))
    manifest = stamp["manifest"]
    used = _row(manifest["checkpoint_id"])
    leaf = tenant_leaf(used, TENANT_A)
    assert leaf is not None and manifest["checkpoint_id"] != cell.checkpoint_id  # the organisation's own checkpoint
    assert pkg["verification_report"]["checkpoint"]["checkpoint_id"] == manifest["checkpoint_id"]
    assert manifest["leaf_count"] == 1 and manifest["leaves"] == [leaf["leaf"]] == [proof["leaf"]]
    assert proof["path"] == [] and proof["merkle_root"] == manifest["merkle_root"] == leaf["leaf"]
    assert chain["checkpointed_head"] == {"head_seq": leaf["head_seq"], "head_hash": leaf["head_hash"]}
    foreign = [cell.checkpoint_id, cell.merkle_root, *_foreign(cell, TENANT_A), TENANT_B,
               S["b_first"]["checkpoint_id"], S["b_first"]["merkle_root"]]
    for name in z.namelist():
        member = z.read(name)
        for value in foreign:
            assert value.encode() not in member, (name, "another organisation's or the cell's checkpoint data")

    stored = client.post(f"/api/packages/{pkg['package_id']}/verify", headers=H(A_AUDIT)).json()
    uploaded = client.post("/api/packages/verify-upload",
                           files={"file": ("package.zip", raw, "application/zip")}).json()
    for out in (stored, uploaded, _load_verifier().verify(raw, keys.public_key_pem().encode())):
        assert out["result"] in VERIFIED, out
        steps = {s["step"]: s["result"] for s in out["steps"]}
        assert steps["6. Merkle proof"] == steps["7. Checkpoint signature"] == "PASS", steps
