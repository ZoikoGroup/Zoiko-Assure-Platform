"""A key that is usable but not the installation's own is refused where it would be used, and its state is reported
(app/engines/custody.py; ZA-EVD-001 §9, §25; production readiness, 28 December 2026).

The defect: a master key file that was replaced before the API started was accepted. A capture under it answered 200, and
the evidence could not be read once the right key was back. In the same way a replaced signing key signed checkpoints,
packages and releases that nobody can verify with the published key. Only provisioning (`python -m app.migrate
provision-evidence-key --check`) noticed, if an operator ran it.

Every key here is a throwaway one in pytest's temporary folders (key_evidence_support.py)."""
from __future__ import annotations

import logging
import os
import re
import secrets

import pytest

from conftest import H
from key_evidence_support import (MASTER, SIGNING, answering, captured, ed25519_pem, fetch,  # noqa: F401
                                  new_organisation, session_keys, under_another_key, upload, verified)


def _stored_key(evidence_id: str, data: bytes) -> None:
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        db.get(EvidenceArtifact, evidence_id).wrapped_dek = data
        db.commit()


def _refusals(o) -> list[tuple]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [(a.new_state, a.reason) for a in db.query(AuditEvent).filter(
            AuditEvent.tenant_id == o.tenant, AuditEvent.action == "evidence.capture_refused")]


def _refused(r) -> bool:
    return r.status_code == 503 and r.json()["detail"]["error"] == "EVIDENCE_KEY_UNAVAILABLE"


# ------------------------------------------------------------------------------------------------ the master key
def test_nothing_is_captured_under_another_installations_master_key(client, session_keys, caplog):
    from app.engines.evidence import OBJECT_DIR
    o, original = new_organisation(), session_keys.master.read_bytes()
    item, before = captured(client, o), set(OBJECT_DIR.iterdir())
    other = secrets.token_bytes(32)
    session_keys.put(MASTER, other)
    assert _refused(upload(client, o, b"payload")) and _refusals(o) == [("REFUSED", "EVIDENCE_KEY_UNAVAILABLE")]
    assert set(OBJECT_DIR.iterdir()) == before and session_keys.master.read_bytes() == other  # nothing stored or replaced
    assert "opens none of the organisation's oldest evidence" in caplog.text
    assert not [k for k in (original, other) if k.hex() in caplog.text] and str(session_keys.path) not in caplog.text
    session_keys.put(MASTER, original)
    assert upload(client, o, b"payload").status_code == 200 and fetch(client, o, item).content == item.content


def test_a_repeated_capture_under_another_key_is_no_conflict(client, session_keys):
    """The fingerprint of the same payload differs under another key: it used to be answered as a changed payload."""
    o = new_organisation()
    first = upload(client, o, b"payload", idempotency_key="k-1")
    original = session_keys.master.read_bytes()
    session_keys.put(MASTER, secrets.token_bytes(32))
    assert _refused(upload(client, o, b"payload", idempotency_key="k-1"))
    session_keys.put(MASTER, original)
    assert upload(client, o, b"payload", idempotency_key="k-1").json() == first.json()
    assert upload(client, o, b"other", idempotency_key="k-1").status_code == 409


def test_evidence_captured_since_the_replacement_does_not_make_the_key_the_right_one(client, session_keys):
    o, original = new_organisation(), session_keys.master.read_bytes()
    for _ in range(3):
        captured(client, o)
    session_keys.put(MASTER, secrets.token_bytes(32))
    with under_another_key():  # as before this check existed
        for _ in range(4):
            captured(client, o)
    assert _refused(upload(client, o, b"payload"))
    session_keys.put(MASTER, original)
    assert upload(client, o, b"payload").status_code == 200


@pytest.mark.parametrize("damage, damaged, accepted", [
    (b"\0" * 60, 1, True), (b"\0" * 60, 2, True), (b"\0" * 60, 3, False),  # it looks like another key: for a person
    (b"\0" * 59, 3, True), (None, 3, True)], ids=["one", "two", "all three", "not whole", "erased"])
def test_damage_to_old_evidence_stops_captures_only_where_nothing_tells_it_from_another_key(client, session_keys, damage,
                                                                                         damaged, accepted):
    o = new_organisation()
    items = [captured(client, o) for _ in range(3)]
    for i in items[:damaged]:
        _stored_key(i.id, damage)
    r = upload(client, o, b"payload")
    assert r.status_code == 200 if accepted else _refused(r)


def test_one_organisations_evidence_says_nothing_about_anothers(client, session_keys):
    """Row-level security shows a capture its own organisation only. One without evidence has nothing to compare: the gap
    that a key identifier kept with the installation would close."""
    a, b = new_organisation(), new_organisation()
    captured(client, a)
    session_keys.put(MASTER, secrets.token_bytes(32))
    assert _refused(upload(client, a, b"payload")) and upload(client, b, b"payload").status_code == 200


# ------------------------------------------------------------------------------------------------ the signing key
def test_nothing_is_signed_with_another_installations_signing_key(client, session_keys):
    from app.db import AdminSession
    from app.engines import keys
    from app.engines.evidence import WORM_DIR
    from app.models import LedgerCheckpoint
    o, original = new_organisation(), session_keys.signing.read_bytes()
    captured(client, o)
    before = set(WORM_DIR.iterdir())
    other = ed25519_pem()
    session_keys.put(SIGNING, other)
    r = answering(client).post("/api/ledger/checkpoint", headers=H(o.auditor))
    assert r.status_code >= 500 and "ed25519" not in r.text
    with pytest.raises(keys.KeyMismatchError, match="signed none of this installation's content releases"):
        client.post("/api/ledger/checkpoint", headers=H(o.auditor))
    assert set(WORM_DIR.iterdir()) == before and session_keys.signing.read_bytes() == other
    session_keys.put(SIGNING, original)
    r = client.post("/api/ledger/checkpoint", headers=H(o.auditor))
    assert r.status_code == 200, r.text
    with AdminSession() as db:
        assert db.get(LedgerCheckpoint, r.json()["checkpoint_id"]).signer_key_id == keys.signer_key_id()


def test_a_signature_made_before_a_restart_with_the_same_key_stays_verifiable(client, session_keys):
    """What the installation signed so far verifies as before, and with the right key nothing is refused."""
    from app.db import AdminSession
    from app.engines import keys
    from app.engines.evidence import checkpoint_manifest
    from app.models import ContentRelease, LedgerCheckpoint
    from app.platform import canonical_json
    session_keys.restart()
    with AdminSession() as db:
        ours = [(canonical_json(c.manifest), c.signature) for c in db.query(ContentRelease)
                if c.signer_key_id == keys.signer_key_id()]
        ours += [(canonical_json(checkpoint_manifest(c)), c.cell_signature) for c in db.query(LedgerCheckpoint)
                 if c.signer_key_id == keys.signer_key_id()]
    assert ours and all(keys.verify(data, signature) for data, signature in ours)


def test_every_signature_is_asked_for_whose_key_it_is():
    """No module but the demo fixture, which provisions the key itself, signs without the check."""
    from app.db import BASE_DIR
    direct = {p.name for p in (BASE_DIR / "app").rglob("*.py") if re.search(r"\bkeys\.sign\(", p.read_text(encoding="utf-8"))}
    assert direct == {"custody.py", "seed.py"}


# ------------------------------------------------------------------------------------------------ what is reported
@pytest.mark.parametrize("name", [MASTER, SIGNING])
@pytest.mark.parametrize("state", ["missing", "unusable", "changed while running"])
def test_health_says_that_evidence_cannot_be_stored(client, session_keys, caplog, name, state):
    from app.engines import keys
    before, data = client.get("/api/health").json(), (session_keys.path / name).read_bytes()
    assert before["status"] == "ok" and before["components"]["evidence_storage"] == {"state": "healthy"}
    if state == "missing":
        session_keys.remove(name)
    elif state == "unusable":
        session_keys.put(name, b"short")
    else:
        keys._master(), keys.signing_key()
        (session_keys.path / name).write_bytes(secrets.token_bytes(32) if name == MASTER else ed25519_pem())
    caplog.clear()  # the first request may have said that what an earlier module left is "usable again"
    with caplog.at_level(logging.INFO):
        answers = [client.get("/api/health") for _ in range(3)]
    for r in answers:
        assert r.status_code == 200 and r.json() == {**before, "status": "degraded", "components": {
            **before["components"], "evidence_storage": {"state": "unavailable", "reason": "KEY_UNAVAILABLE"}}}
    said = [r.getMessage() for r in caplog.records if r.name == "app.engines.custody"]
    assert len(said) == 1 and name in said[0] and str(session_keys.path) not in said[0]  # once, not on every request
    session_keys.put(name, data)
    assert client.get("/api/health").json() == before


@pytest.mark.parametrize("fault, reason", [("not writable", "STORAGE_NOT_WRITABLE"), ("full", "STORAGE_FULL"),
                                           ("failing", "STORAGE_UNAVAILABLE")])
def test_health_says_what_is_wrong_with_the_evidence_folders(client, session_keys, monkeypatch, fault, reason):
    from app.engines import custody
    from app.engines.evidence import MAX_UPLOAD_BYTES
    if fault == "not writable":
        monkeypatch.setattr(custody.os, "access", lambda path, mode: "worm" not in str(path))
    elif fault == "full":  # one evidence file of the largest size still fits, or it does not
        usage = custody.shutil.disk_usage(session_keys.path)
        free = [MAX_UPLOAD_BYTES]
        monkeypatch.setattr(custody.shutil, "disk_usage", lambda path: usage._replace(free=free[0]))
        assert client.get("/api/health").json()["components"]["evidence_storage"] == {"state": "healthy"}
        free[0] -= 1
    else:
        def fail(path):
            raise OSError(5, "Input/output error", str(path))
        monkeypatch.setattr(custody.shutil, "disk_usage", fail)
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["components"]["evidence_storage"] == {"state": "unavailable", "reason": reason}
    assert str(session_keys.path) not in r.text


@pytest.mark.parametrize("keys_here, says", [
    ("own", None), ("no signing key", "is missing"), ("another signing key", "nothing will be signed")])
def test_start_up_reports_the_keys_and_goes_on(client, session_keys, monkeypatch, caplog, keys_here, says):
    from fastapi.testclient import TestClient

    from app.engines import custody
    monkeypatch.setattr(custody, "_reported", None)
    if keys_here == "no signing key":
        session_keys.remove(SIGNING)
    elif keys_here == "another signing key":
        session_keys.put(SIGNING, ed25519_pem())
    with TestClient(client.app) as c:
        assert c.get("/api/dictionary").status_code == 200
    said = [r.getMessage() for r in caplog.records if r.name == "app.engines.custody" and r.levelno >= logging.ERROR]
    assert (said == []) if says is None else (len(said) == 1 and says in said[0])
    assert not [s for s in said if str(session_keys.path) in s or "ed25519:" in s]


@pytest.mark.skipif(os.name != "posix", reason="Windows keeps no POSIX mode bits")
def test_a_key_file_that_other_accounts_can_read_is_reported_and_left_as_it_is(session_keys):
    from app.engines import keys
    for p, mode in ((session_keys.master, 0o640), (session_keys.signing, 0o600)):
        p.chmod(mode)
    assert keys.readable_by_others() == [MASTER] and session_keys.master.stat().st_mode & 0o777 == 0o640
