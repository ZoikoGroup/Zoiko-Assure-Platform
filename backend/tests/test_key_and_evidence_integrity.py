"""Key safety and evidence integrity: what the controlled specifications require and the application already does.

  * ZA-EVD-001 §20 and EVD-REQ-036: damaged, missing or substituted evidence is detected and never replaced; §21: "Zero
    accepted silent mismatch".
  * ZA-EVD-001 §25: "KMS unavailable: do not capture/decrypt/export evidence requiring key use; fail/retry explicitly",
    and a fingerprint that cannot be checked is "never state[d] VERIFIED".
  * EVD-REQ-011 (authenticated encryption under the key hierarchy) and SEC-REQ-049 (every cryptographic use declares its
    algorithm): a master key too short to protect evidence, or a signing key of another algorithm, is refused. No
    specification states a key length; the 32-byte minimum is the approved engineering choice.
  * SEC-REQ-048: an integrity failure fails closed. EVD-REQ-020/021, §14: legal hold and lawful erasure.

How the master key comes to exist is in test_evidence_key_provisioning.py, how the signing key does and what happens
without it in test_signing_key_integrity.py, and where keys may be kept in test_key_storage_provider.py. The status code and body of a refused download are an open API decision, so
these tests require that refusal without naming its status. All keys are temporary (key_evidence_support.py)."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import traceback
import zipfile

import pytest

from conftest import H
from key_evidence_support import (DAMAGE, MASTER, SIGNING, answering, artifacts, assert_not_served,  # noqa: F401
                                  captured, damaged, ed25519_pem, empty_keys, fetch, new_organisation, outcome,
                                  private_pem, records, session_keys, under_another_key, unreadable,
                                  upload, verified)


@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


@pytest.fixture
def item(client, org):
    return captured(client, org)


# ------------------------------------------------------------------------------------------------ key safety
def test_the_read_only_lookup_of_a_missing_key_reports_it_missing_and_creates_nothing(empty_keys):
    from app.engines import keys
    assert keys.existing_public_key() is None
    assert list(empty_keys.path.iterdir()) == []


INVALID_PEM = {"empty": lambda pem: b"", "truncated": lambda pem: pem[: len(pem) // 2],
               "not_a_key": lambda pem: b"\x00not a key\xff" * 8,
               "public_key_only": lambda pem: _public_pem(pem)}


def _public_pem(pem: bytes) -> bytes:
    from cryptography.hazmat.primitives import serialization as s
    public = s.load_pem_private_key(pem, None).public_key()
    return public.public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo)


@pytest.mark.parametrize("kind", INVALID_PEM)
def test_an_invalid_signing_key_is_refused_and_left_as_it_is(empty_keys, kind):
    """Nothing is signed, identified or published with it, and no usable key is written over it."""
    from app.engines import keys
    empty_keys.put(SIGNING, INVALID_PEM[kind](ed25519_pem()))
    before = empty_keys.files()
    for use in (lambda: keys.sign(b"manifest"), keys.signer_key_id, keys.public_key_pem, keys.existing_public_key,
                lambda: keys.verify(b"manifest", "00" * 64)):
        value, refusal = outcome(use)
        assert refusal is not None, value
    assert empty_keys.files() == before


USES = {MASTER: lambda keys: keys.hmac_plaintext("t", b"x"), SIGNING: lambda keys: keys.sign(b"x")}


@pytest.mark.parametrize("name", USES)
def test_an_unreadable_key_file_is_refused_and_never_replaced(empty_keys, monkeypatch, name):
    from pathlib import Path

    from app.engines import keys
    empty_keys.put(name, b"\x01" * 32 if name == MASTER else ed25519_pem())
    before, tried = empty_keys.files(), []
    real = Path.read_bytes

    def denied(self):
        if self == empty_keys.path / name:
            tried.append(name)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", denied)
        value, refusal = outcome(lambda: USES[name](keys))
    assert isinstance(refusal, PermissionError) and tried, value
    assert empty_keys.files() == before
    assert outcome(lambda: USES[name](keys))[1] is None  # readable again: the same key is used, nothing was remembered
    assert empty_keys.files() == before


@pytest.mark.parametrize("name", USES)
def test_a_key_path_the_system_cannot_read_is_refused(empty_keys, name):
    """The same with a real operating-system error: the path exists and is no readable file."""
    from app.engines import keys
    (empty_keys.path / name).mkdir()
    _, refusal = outcome(lambda: USES[name](keys))
    assert isinstance(refusal, OSError)
    assert [p.name for p in empty_keys.path.iterdir()] == [name] and (empty_keys.path / name).is_dir()


def test_using_and_reading_keys_never_changes_the_key_files(client, org, item, session_keys):
    from app.engines import keys
    before = session_keys.files()
    assert set(before) == {MASTER, SIGNING}
    ciphertext, wrapped = keys.encrypt_payload("t", "e", b"x")
    assert keys.decrypt_payload("t", "e", ciphertext, wrapped) == b"x"
    assert keys.verify(b"m", keys.sign(b"m")) and not keys.verify(b"other", keys.sign(b"m"))
    assert keys.key_id_of(keys.existing_public_key()) == keys.signer_key_id()
    api = answering(client)
    session_keys.restart()
    published = api.get("/api/trust/public-key")
    assert published.json() == {"signer_key_id": keys.signer_key_id(), "public_key_pem": keys.public_key_pem()}
    assert api.get("/api/ledger", headers=H(org.auditor)).json()["signer_key_id"] == keys.signer_key_id()
    assert api.post("/api/packages/verify-upload", files={"file": ("p.zip", b"not a package")}).json()["result"] == "FAIL"
    assert fetch(client, org, item).content == item.content
    assert verified(org, item).result == "VERIFIED"
    assert session_keys.files() == before


# ------------------------------------------------------------------------------------------------ damaged evidence
@pytest.mark.parametrize("kind", DAMAGE)
def test_damaged_evidence_is_never_served_or_recorded_as_a_download(client, org, item, kind):
    """A served download leaves one `evidence.download` record, a refused one none: its record has a name of its own
    (test_a_download_refused_for_damaged_evidence_is_recorded)."""
    with damaged(item, kind):
        assert_not_served(fetch(client, org, item), item)
        assert "evidence.download" not in records(item.id).audit
        assert item.path.exists() == (kind != "missing")  # EVD-REQ-036: no replacement is created
    r = fetch(client, org, item)
    assert r.status_code == 200 and r.content == item.content
    assert records(item.id).audit.count("evidence.download") == 1


def _download_records(evidence_id: str) -> list:
    """Every audit record about one item's downloads, whole, oldest first."""
    from sqlalchemy import select

    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent).where(
            AuditEvent.object_id == evidence_id, AuditEvent.action.startswith("evidence.download"))
            .order_by(AuditEvent.record_seq)).scalars())


def _assert_one_refusal(org, item, before, why: str, *secrets: bytes) -> None:
    """Exactly one new record of any kind, naming who, what and the outcome, and nothing secret."""
    from app.platform import to_dict
    after = records(item.id)
    assert after.audit == [*before.audit, "evidence.download_refused"]
    assert (after.outbox, after.ledger, after.issues) == (before.outbox, before.ledger, before.issues)
    row = _download_records(item.id)[-1]
    assert (row.actor_id, row.actor_type, row.tenant_id, row.object_type, row.object_id, row.prior_state, row.new_state,
            row.reason) == (org.auditor, "HUMAN", org.tenant, "EvidenceArtifact", item.id, None, "REFUSED", why)
    shown = json.dumps(to_dict(row))
    for secret in (item.content, item.stored, *secrets):
        forms = (secret.hex(), base64.b64encode(secret).decode(), secret.decode("latin-1"))
        assert not [n for n, form in enumerate(forms) if form in shown]  # the form's number only, never its value
    assert item.path.stem not in shown and "KEI-PLAINTEXT" not in shown


@pytest.mark.parametrize("kind", [*DAMAGE, "unreadable"])
def test_a_download_refused_for_damaged_evidence_is_recorded(client, org, item, kind):
    """SEC-REQ-048, EVD-REQ-035. The organisation finds the refusal in its own audit trail."""
    before = records(item.id)
    with unreadable(item.path) if kind == "unreadable" else damaged(item, kind):
        assert_not_served(fetch(client, org, item), item)
        why = {"missing": "the stored evidence is missing",
               "unreadable": "the stored evidence or its key could not be read"}.get(
                   kind, "the stored evidence does not match what was captured")
        _assert_one_refusal(org, item, before, why)
    found = client.get("/api/audit-events", headers=H(org.auditor), params={"action": "evidence.download_refused",
                                                                           "object_id": item.id}).json()["items"]
    assert [(e["object_id"], e["new_state"], e["actor_id"]) for e in found] == [(item.id, "REFUSED", org.auditor)]


def test_a_download_refused_for_its_fingerprint_is_recorded(client, org, monkeypatch):
    from app.engines import keys
    real = keys.hmac_plaintext
    with monkeypatch.context() as m:
        m.setattr(keys, "hmac_plaintext", lambda tenant, data, *version: real(tenant, data + b"!", *version))
        other = captured(client, org)
    before = records(other.id)
    assert_not_served(fetch(client, org, other), other)
    _assert_one_refusal(org, other, before, "the stored evidence does not match what was captured")


def test_a_served_download_is_recorded_as_before(client, org, item):
    before = records(item.id)
    r = fetch(client, org, item)
    assert r.status_code == 200 and r.content == item.content
    assert records(item.id).audit == [*before.audit, "evidence.download"]
    row, = _download_records(item.id)
    assert (row.actor_id, row.tenant_id, row.object_type, row.prior_state, row.new_state, row.reason) == \
        (org.auditor, org.tenant, "EvidenceArtifact", None, None, None)


def test_a_download_refused_to_an_outsider_leaves_no_record_on_the_evidence(client, org, item):
    """That refusal is an authorisation denial, recorded elsewhere; damaged or not, the outsider learns nothing new."""
    outsider, before = new_organisation(), records(item.id)
    intact = fetch(client, outsider, item)
    with damaged(item, "altered"):
        altered = fetch(client, outsider, item)
    assert (intact.status_code, intact.content) == (altered.status_code, altered.content) and intact.status_code == 404
    assert records(item.id) == before


def test_a_refusal_that_cannot_be_recorded_is_still_a_refusal(client, org, item, monkeypatch):
    from app.routers import evidence as routes
    with damaged(item, "altered"):
        recorded = fetch(client, org, item)
        before = records(item.id)

        def failing(*a, **k):
            raise RuntimeError("the audit store is unavailable")
        with monkeypatch.context() as m:
            m.setattr(routes, "audit", failing)
            unrecorded = fetch(client, org, item)
    assert_not_served(unrecorded, item)
    # Alike but for each request's own reference (app/logs.py).
    alike = [(r.status_code, r.text.replace(r.json()["request_id"], "")) for r in (unrecorded, recorded)]
    assert alike[0] == alike[1]
    assert records(item.id) == before
    assert fetch(client, org, item).content == item.content


@pytest.mark.parametrize("failure", ["damaged evidence", "missing key"])
def test_every_refused_download_is_recorded_once_and_never_as_served(client, org, item, session_keys, failure):
    """EVD-REQ-035: one record for each attempt, in order, so repeated refusals can be counted."""
    from contextlib import nullcontext
    original, before = session_keys.master.read_bytes(), records(item.id)
    why = "the stored evidence does not match what was captured"
    if failure == "missing key":
        session_keys.remove(MASTER)
        why = "the evidence key is missing or could not be used; the evidence was not checked"
    with damaged(item, "altered") if failure == "damaged evidence" else nullcontext():
        for _ in range(3):
            assert_not_served(fetch(client, org, item), item)
    refused = ("evidence.download_refused", "REFUSED", why)
    assert [(r.action, r.new_state, r.reason) for r in _download_records(item.id)] == [refused] * 3
    session_keys.put(MASTER, original)
    assert fetch(client, org, item).content == item.content
    with damaged(item, "altered"):
        assert_not_served(fetch(client, org, item), item)
    assert [(r.action, r.new_state) for r in _download_records(item.id)] == [
        refused[:2]] * 3 + [("evidence.download", None), refused[:2]]
    after = records(item.id)
    assert (after.outbox, after.ledger, after.issues) == (before.outbox, before.ledger, before.issues)


@pytest.mark.parametrize("failing", ["write", "commit"])
def test_a_download_that_cannot_be_recorded_is_not_served(client, org, item, monkeypatch, failing):
    """EVD-REQ-035: the record comes first. Nothing is sent without it, and no record claims a download that was not."""
    from app import platform
    before, real = records(item.id), platform.audit

    def unavailable(*a, **k):
        raise RuntimeError("the audit store is unavailable")

    def written_then_lost(db, **k):
        real(db, **k)
        db.flush()
        db.commit = unavailable  # this request's session only
    with monkeypatch.context() as m:
        m.setattr(platform, "audit", unavailable if failing == "write" else written_then_lost)
        assert_not_served(fetch(client, org, item), item)
    assert records(item.id) == before
    assert fetch(client, org, item).content == item.content
    assert records(item.id).audit == [*before.audit, "evidence.download"]


def test_evidence_the_system_cannot_read_is_never_served_or_verified(client, org, item):
    with unreadable(item.path):
        assert_not_served(fetch(client, org, item), item)
        assert verified(org, item).result != "VERIFIED"
        assert "evidence.download" not in records(item.id).audit
    assert fetch(client, org, item).content == item.content


@pytest.mark.parametrize("kind", DAMAGE)
def test_verification_detects_damaged_evidence(org, item, kind):
    with damaged(item, kind):
        v = verified(org, item)
    assert v.result == "FAILED"
    assert v.checks["OBJECT_PRESENT" if kind == "missing" else "CIPHERTEXT_DIGEST"] == "FAILED"
    # A mismatch opens an incident and raises the integrity event (ZA-EVD-001 §16, §22).
    assert "INTEGRITY_INCIDENT" in v.records.issues and "evidence.integrity_failed" in v.records.outbox
    assert verified(org, item).result == "VERIFIED"  # the object as captured verifies again


def test_a_fingerprint_that_does_not_match_the_evidence_is_detected(client, org, monkeypatch):
    """The object is intact and decrypts; only the fingerprint recorded at capture is another payload's."""
    from app.engines import keys
    real = keys.hmac_plaintext
    with monkeypatch.context() as m:
        m.setattr(keys, "hmac_plaintext", lambda tenant, data, *version: real(tenant, data + b"!", *version))
        other = captured(client, org)
    assert_not_served(fetch(client, org, other), other)
    assert "evidence.download" not in records(other.id).audit
    v = verified(org, other)
    assert (v.result, v.checks) == ("FAILED", {"CIPHERTEXT_DIGEST": "VERIFIED", "PLAINTEXT_HMAC": "FAILED"})


def test_a_fingerprint_of_another_key_version_does_not_match(item, org):
    """ZA-EVD-001 §30 "wrong key version"."""
    from app.engines import keys
    recorded = keys.hmac_plaintext(org.tenant, item.content)
    assert keys.hmac_plaintext(org.tenant, item.content, "efk-other") != recorded
    assert keys.hmac_plaintext("another-tenant", item.content) != recorded


# ------------------------------------------------------------------------------------------------ packages
def _create_package(client):
    obligations = client.get("/api/obligations", headers=H("actor-cco")).json()
    return answering(client).post("/api/packages", headers=H("actor-audit"), json={
        "entity_id": "entity-eu", "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
        "obligation_lineage_ids": [o["lineage_id"] for o in obligations if o["latest_snapshot"]]})


@pytest.fixture(scope="module")
def package(client, demo_assurance):
    r = _create_package(client)
    assert r.status_code == 200, r.text
    return r.json()


def _packages(tenant: str) -> tuple:
    """The recorded packages, their files, the organisation's ledger head and its package audit records."""
    from sqlalchemy import func, select

    from app.db import AdminSession
    from app.engines.evidence import PACKAGE_DIR
    from app.models import AuditEvent, EvidencePackage, TenantLedgerHead
    with AdminSession() as db:
        def count(table, *where) -> int:
            return db.execute(select(func.count()).select_from(table).where(*where)).scalar_one()
        return (count(EvidencePackage), sorted(p.name for p in PACKAGE_DIR.iterdir()),
                db.get(TenantLedgerHead, tenant).current_seq,
                count(AuditEvent, AuditEvent.action == "evidence_package.create"))


@pytest.mark.parametrize("kind", ["missing", "altered"])
def test_a_package_is_never_built_from_damaged_evidence(client, package, kind):
    from types import SimpleNamespace

    from app.db import AdminSession
    from app.engines.evidence import OBJECT_DIR, PACKAGE_DIR
    from app.models import EvidenceArtifact
    names = zipfile.ZipFile(io.BytesIO((PACKAGE_DIR / package["file_ref"]).read_bytes())).namelist()
    included = sorted(n.split("/")[1] for n in names if n.startswith("evidence/"))
    assert included  # the package carries payloads
    with AdminSession() as db:
        art = db.get(EvidenceArtifact, included[0])
        path, tenant = OBJECT_DIR / f"{art.object_key}.bin", art.tenant_id
    before = _packages(tenant)
    with damaged(SimpleNamespace(path=path, stored=path.read_bytes()), kind):
        assert _create_package(client).status_code >= 400
        assert _packages(tenant) == before  # no package, file, ledger entry or success record
    assert _create_package(client).status_code == 200


# ------------------------------------------------------------------------------------------------ a missing master key
@pytest.mark.parametrize("read", ["download", "verification"])
def test_reading_existing_evidence_never_creates_a_master_key(client, org, item, session_keys, read):
    session_keys.remove(MASTER)
    if read == "download":
        assert fetch(client, org, item).status_code >= 400
    else:
        assert verified(org, item).result != "VERIFIED"
    assert not session_keys.master.exists()


@pytest.mark.parametrize("use", ["tenant_kek", "tenant_fingerprint_key", "unwrap_dek", "decrypt_payload"])
def test_reading_with_no_master_key_is_refused_and_creates_nothing(empty_keys, use):
    from app.engines import keys
    args = {"unwrap_dek": ("e", b"x" * 60), "decrypt_payload": ("e", b"x" * 40, b"x" * 60)}.get(use, ())
    _, refusal = outcome(lambda: getattr(keys, use)("t", *args))
    assert isinstance(refusal, keys.MissingKeyError) and MASTER in str(refusal)
    assert list(empty_keys.path.iterdir()) == []


def _capture_refusals(o) -> list[tuple]:
    from sqlalchemy import select

    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.object_type, AuditEvent.object_id, AuditEvent.actor_id,
                                                    AuditEvent.new_state, AuditEvent.reason)
                                             .where(AuditEvent.tenant_id == o.tenant,
                                                    AuditEvent.action == "evidence.capture_refused"))]


def _assert_capture_refused(r) -> None:
    """The whole answer: it names no key, file, path or cause."""
    assert r.status_code == 503, r.text
    assert r.json() == {"detail": {"error": "EVIDENCE_KEY_UNAVAILABLE", "message":
                                   "Evidence cannot be captured at the moment. Nothing was stored; try again later or "
                                   "contact your administrator."}}


def _lose(session_keys, how: str) -> None:
    """`running`: the process still has the key in memory, so what it captured would be unreadable after a restart."""
    if how == "restarted":
        session_keys.remove(MASTER)
    elif how == "running":
        session_keys.master.unlink()
    else:
        session_keys.master.write_bytes(bytes(b ^ 0xFF for b in session_keys.master.read_bytes()))


@pytest.mark.parametrize("how", ["restarted", "running", "replaced_while_running"])
def test_no_organisation_captures_evidence_once_the_key_is_lost(client, org, item, session_keys, how):
    """ZA-EVD-001 section 25. The key is the installation's: an organisation with no evidence yet is refused like one
    whose evidence needs the lost key, and neither makes a new one. With the key back, both capture and all
    evidence reads."""
    from app.engines import keys
    from app.engines.evidence import OBJECT_DIR
    fresh, original = new_organisation(), session_keys.master.read_bytes()
    keys.tenant_kek(org.tenant)  # the running process holds the key
    _lose(session_keys, how)
    files, objects, before = session_keys.files(), sorted(OBJECT_DIR.iterdir()), len(_capture_refusals(org))
    for o in (org, fresh, org):
        stored = artifacts(o)
        _assert_capture_refused(upload(client, o, b"KEI-PLAINTEXT-after-the-loss"))
        assert artifacts(o) == stored
    assert session_keys.files() == files and sorted(OBJECT_DIR.iterdir()) == objects
    refused = lambda o: ("LegalEntity", o.entity, o.owner, "REFUSED", "EVIDENCE_KEY_UNAVAILABLE")  # noqa: E731
    assert _capture_refusals(org)[before:] == [refused(org)] * 2 and _capture_refusals(fresh) == [refused(fresh)]
    session_keys.put(MASTER, original)
    for o in (org, fresh):
        assert fetch(client, o, captured(client, o)).status_code == 200
    assert fetch(client, org, item).content == item.content and verified(org, item).result == "VERIFIED"


@pytest.mark.parametrize("use", ["hmac_plaintext", "encrypt_payload"])
def test_protecting_new_evidence_never_creates_a_master_key(empty_keys, use):
    from app.engines import keys
    _, refusal = outcome(lambda: getattr(keys, use)(*(("t", b"x") if use == "hmac_plaintext" else ("t", "e", b"x"))))
    assert isinstance(refusal, keys.MissingKeyError)
    assert list(empty_keys.path.iterdir()) == []


@pytest.mark.parametrize("problem", ["truncated", "unreadable"])
def test_a_capture_with_an_unusable_key_is_refused_without_saying_why(client, org, session_keys, problem, caplog):
    if problem == "truncated":
        session_keys.put(MASTER, b"\x01" * 31)
        _assert_capture_refused(upload(client, org, b"KEI-PLAINTEXT-unusable"))
    else:
        with unreadable(session_keys.master):
            session_keys.restart()
            _assert_capture_refused(upload(client, org, b"KEI-PLAINTEXT-unusable"))
    said = [r.getMessage() for r in caplog.records if "evidence not captured" in r.getMessage()]
    folder = session_keys.path.parent.name  # not the whole path: an OSError's message doubles its backslashes
    assert len(said) == 1 and folder not in said[0]  # the server's log has the cause, not the path


def test_a_capture_refusal_that_cannot_be_recorded_is_still_a_refusal(client, org, session_keys, monkeypatch):
    from app.routers import evidence as routes

    def failing(*a, **k):
        raise RuntimeError("the audit store is unavailable")
    session_keys.remove(MASTER)
    before, stored = _capture_refusals(org), artifacts(org)
    with monkeypatch.context() as m:
        m.setattr(routes, "audit", failing)
        _assert_capture_refused(upload(client, org, b"KEI-PLAINTEXT-unrecorded"))
    assert (_capture_refusals(org), artifacts(org)) == (before, stored)


def test_a_source_run_without_the_key_is_refused_and_leaves_nothing_behind(client, session_keys):
    """The connector route stores the run, its population and its checks before it captures: none of them is kept."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.db import AdminSession
    from app.models import IPEPolicyVersion, SourceRun
    from test_ipe_required_checks import FULL, RUNS, _checksum, _payload, _users
    with AdminSession() as db:
        policy = db.execute(select(IPEPolicyVersion).where(IPEPolicyVersion.name == FULL)).scalar_one()
        run = db.execute(select(SourceRun).where(SourceRun.ipe_policy_version_id == policy.ipe_policy_version_id)
                         .order_by(SourceRun.record_seq)).scalars().first()
        o = SimpleNamespace(tenant=run.tenant_id, entity=run.entity_id, owner="actor-owner")
        body = {"installation_id": run.installation_id, "ipe_policy_version_id": policy.ipe_policy_version_id,
                "payload": _payload(_users(3), checksum=_checksum(_users(3)))}
    original, refusals = session_keys.master.read_bytes(), _capture_refusals(o)
    session_keys.remove(MASTER)
    before = _everything_recorded()
    _assert_capture_refused(answering(client).post(RUNS, headers=H(o.owner), json=body))
    after = _everything_recorded()
    assert {t: n - before[t] for t, n in after.items() if n != before[t]} == {"platform_audit_event": 1}
    assert _capture_refusals(o)[len(refusals):] == [("LegalEntity", o.entity, o.owner, "REFUSED",
                                                     "EVIDENCE_KEY_UNAVAILABLE")]
    assert not session_keys.master.exists()
    session_keys.put(MASTER, original)
    assert client.post(RUNS, headers=H(o.owner), json=body).status_code == 200


def test_a_retried_upload_never_creates_a_master_key(client, org, session_keys):
    """The retry returns evidence already captured. Under a new key it would be answered as a conflicting payload."""
    content, retry = b"KEI-PLAINTEXT-retried", {"idempotency_key": "kei-retry"}
    first = upload(client, org, content, **retry)
    assert first.status_code == 200, first.text
    original, before = session_keys.master.read_bytes(), artifacts(org)
    session_keys.remove(MASTER)
    refused = upload(client, org, content, **retry)
    assert refused.status_code >= 400 and "IDEMPOTENCY_CONFLICT" not in refused.text
    assert not session_keys.master.exists() and artifacts(org) == before
    session_keys.put(MASTER, original)
    again = upload(client, org, content, **retry)
    assert again.status_code == 200 and again.json()["evidence_id"] == first.json()["evidence_id"]


def test_a_package_is_never_built_without_the_master_key(client, package, session_keys):
    from app.db import AdminSession
    from app.models import EvidencePackage
    with AdminSession() as db:
        tenant = db.get(EvidencePackage, package["package_id"]).tenant_id
    original, before = session_keys.master.read_bytes(), _packages(tenant)
    session_keys.remove(MASTER)
    assert _create_package(client).status_code >= 400
    assert _packages(tenant) == before and not session_keys.master.exists()
    session_keys.put(MASTER, original)
    assert _create_package(client).status_code == 200


# ------------------------------------------------------------------------------------------------ a missing signing key
READS = {"GET /trust/public-key (public)": lambda api, org: api.get("/api/trust/public-key"),
         "POST /packages/verify-upload (public)": lambda api, org: api.post("/api/packages/verify-upload",
                                                                            files={"file": ("p.zip", b"not a package")}),
         "GET /ledger": lambda api, org: api.get("/api/ledger", headers=H(org.auditor))}


def _everything_recorded() -> dict[str, int]:
    """The number of rows of every table of the test database."""
    from sqlalchemy import func, select

    from app.db import AdminSession, Base
    with AdminSession() as db:
        return {t.name: db.execute(select(func.count()).select_from(t)).scalar_one() for t in Base.metadata.sorted_tables}


@pytest.mark.parametrize("route", READS)
def test_a_read_never_creates_a_signing_key(client, org, session_keys, route):
    """SEC-REQ-026. Refused like any key failure, with nothing recorded; the same key then answers without a restart."""
    api, original = answering(client), session_keys.signing.read_bytes()
    session_keys.remove(SIGNING)
    files, recorded = session_keys.files(), _everything_recorded()
    r = READS[route](api, org)
    assert not session_keys.signing.exists()
    assert r.status_code >= 400 and "ed25519" not in r.text and "PUBLIC KEY" not in r.text
    assert session_keys.files() == files and _everything_recorded() == recorded
    session_keys.signing.write_bytes(original)  # not put(): a missing key must not be remembered
    assert READS[route](api, org).status_code == 200
    assert session_keys.signing.read_bytes() == original


def test_checking_a_stored_package_never_creates_a_signing_key(client, package, session_keys):
    """Verification needs the key and is refused. A download is still checked against the recorded manifest and digests,
    as for a package signed by a key no longer held, so an altered package is refused all the same."""
    from app.engines.evidence import PACKAGE_DIR
    path, url = PACKAGE_DIR / package["file_ref"], f"/api/packages/{package['package_id']}"
    api, stored = answering(client), path.read_bytes()
    session_keys.remove(SIGNING)
    assert api.post(f"{url}/verify", headers=H("actor-audit")).status_code >= 400
    served = api.get(f"{url}/download", headers=H("actor-audit"))
    assert served.status_code == 200 and served.content == stored
    path.write_bytes(stored[: len(stored) // 2])
    try:
        assert api.get(f"{url}/download", headers=H("actor-audit")).status_code == 409
    finally:
        path.write_bytes(stored)
    assert not session_keys.signing.exists()


@pytest.mark.parametrize("use", ["signing_key", "held_public_key", "verify"])
def test_reading_with_no_signing_key_is_refused_and_creates_nothing(empty_keys, use):
    from app.engines import keys
    _, refusal = outcome(lambda: getattr(keys, use)(*((b"m", "00" * 64) if use == "verify" else ())))
    assert isinstance(refusal, keys.MissingKeyError) and SIGNING in str(refusal)
    assert list(empty_keys.path.iterdir()) == []


# ------------------------------------------------------------------------------------------------ invalid key contents
def _other_algorithm(kind: str) -> bytes:
    from cryptography.hazmat.primitives.asymmetric import ec, ed448, rsa, x25519
    return private_pem({"ed448": ed448.Ed448PrivateKey.generate, "x25519": x25519.X25519PrivateKey.generate,
                        "p256": lambda: ec.generate_private_key(ec.SECP256R1()),
                        "rsa": lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048)}[kind]())


def _password_protected() -> bytes:
    from cryptography.hazmat.primitives import serialization as s
    key = s.load_pem_private_key(ed25519_pem(), None)
    return key.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.BestAvailableEncryption(b"temporary"))


UNUSABLE_SIGNING = {**{k: lambda k=k: _other_algorithm(k) for k in ("ed448", "x25519", "p256", "rsa")},
                    "password_protected": _password_protected, "corrupt": lambda: b"\x00not a key\xff" * 8}


def _assert_names_the_file_only(refusal, name: str, data: bytes) -> None:
    """A KeyMaterialError that names the key file, and neither it nor its logged traceback shows any of the contents."""
    from app.engines.keys import KeyMaterialError
    assert isinstance(refusal, KeyMaterialError) and not isinstance(refusal, ValueError)
    assert name in str(refusal)
    shown = "".join(traceback.format_exception(refusal)) + repr(refusal)
    body = [line for line in data.decode("latin-1").splitlines() if len(line) >= 8 and not line.startswith("-----")]
    forms = [*body, data.hex(), base64.b64encode(data).decode(), repr(data)[2:-1]] if len(data) >= 8 else []
    assert not [n for n, form in enumerate(forms) if form in shown], "key contents are shown"  # never printed here either


@pytest.mark.parametrize("length", [0, 1, 31])
def test_an_empty_or_truncated_master_key_is_refused(empty_keys, length):
    from app.engines import keys
    empty_keys.put(MASTER, b"\x01" * length)
    before = empty_keys.files()
    _, refusal = outcome(lambda: keys.encrypt_payload("t", "e", b"x"))
    assert refusal is not None
    assert empty_keys.files() == before
    for use in (lambda: keys.hmac_plaintext("t", b"x"), lambda: keys.decrypt_payload("t", "e", b"x" * 40, b"x" * 60)):
        _assert_names_the_file_only(outcome(use)[1], MASTER, b"\x01" * length)
    assert empty_keys.files() == before


@pytest.mark.parametrize("length", [32, 64])
def test_a_master_key_of_32_bytes_or_more_is_used_whole(empty_keys, length):
    """Every byte counts: a longer key is neither trimmed nor refused."""
    from app.engines import keys
    material = bytes(range(length))
    empty_keys.put(MASTER, material)
    before, fingerprint = empty_keys.files(), keys.hmac_plaintext("t", b"x")
    ciphertext, wrapped = keys.encrypt_payload("t", "e", b"payload")
    assert keys.decrypt_payload("t", "e", ciphertext, wrapped) == b"payload"
    assert empty_keys.files() == before
    empty_keys.put(MASTER, material[:-1] + b"\xff")
    assert keys.hmac_plaintext("t", b"x") != fingerprint


def test_evidence_is_not_captured_under_a_truncated_master_key(client, org, item, session_keys):
    """Refused before anything is stored; with the whole key back in place, without a restart, the evidence reads again."""
    from app.engines import keys
    from app.engines.evidence import OBJECT_DIR
    original = session_keys.master.read_bytes()
    session_keys.put(MASTER, original[:31])
    before, objects, files = artifacts(org), len(list(OBJECT_DIR.iterdir())), session_keys.files()
    assert upload(client, org, b"KEI-PLAINTEXT-short-key").status_code >= 400
    assert (artifacts(org), len(list(OBJECT_DIR.iterdir())), session_keys.files()) == (before, objects, files)
    assert_not_served(fetch(client, org, item), item)
    session_keys.master.write_bytes(original)  # not put(): a refused key must not be remembered
    assert keys.hmac_plaintext(org.tenant, b"x") and fetch(client, org, item).content == item.content


def test_a_signing_key_of_another_algorithm_is_refused(empty_keys):
    from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PrivateKey

    from app.engines import keys
    empty_keys.put(SIGNING, private_pem(Ed448PrivateKey.generate()))
    signature, refusal = outcome(lambda: (keys.signer_key_id(), keys.sign(b"manifest")))
    assert refusal is not None, signature and signature[0]


@pytest.mark.parametrize("kind", UNUSABLE_SIGNING)
def test_an_unusable_signing_key_signs_identifies_and_publishes_nothing(empty_keys, kind):
    from app.engines import keys
    pem = UNUSABLE_SIGNING[kind]()
    empty_keys.put(SIGNING, pem)
    before = empty_keys.files()
    for use in (lambda: keys.sign(b"manifest"), keys.signer_key_id, keys.public_key_pem, keys.existing_public_key,
                lambda: keys.verify(b"manifest", "00" * 64)):
        value, refusal = outcome(use)
        assert refusal is not None, value
        _assert_names_the_file_only(refusal, SIGNING, pem)
    assert empty_keys.files() == before


def test_a_key_of_another_algorithm_is_never_published_as_ed25519(client, org, session_keys):
    session_keys.put(SIGNING, _other_algorithm("ed448"))
    api = answering(client)
    for r in (api.get("/api/trust/public-key"), api.get("/api/ledger", headers=H(org.auditor))):
        assert r.status_code >= 400 and "ed25519" not in r.text and "PUBLIC KEY" not in r.text


def test_an_existing_ed25519_key_still_signs_under_its_own_identifier(empty_keys):
    from cryptography.hazmat.primitives import serialization as s

    from app.engines import keys
    pem = ed25519_pem()
    empty_keys.put(SIGNING, pem)
    before = empty_keys.files()
    public = s.load_pem_private_key(pem, None).public_key()
    signature = bytes.fromhex(keys.sign(b"manifest"))
    public.verify(signature, b"manifest")  # raises unless this very key signed it
    raw = public.public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)
    assert keys.signer_key_id() == "ed25519:" + hashlib.sha256(raw).hexdigest()[:16]
    assert keys.public_key_pem().encode() == _public_pem(pem) and empty_keys.files() == before


# ------------------------------------------------------------------------------------------------ key or evidence?
def test_a_wrong_key_reads_nothing_and_leaves_the_evidence_verifiable_once_the_key_is_back(client, org, item, session_keys):
    """The object still matches its own recorded digest, which is what tells a wrong key from damaged evidence. Every
    check under the wrong key is rolled back (verified), so no damage record is kept."""
    original = session_keys.master.read_bytes()
    session_keys.put(MASTER, bytes(b ^ 0xFF for b in original))
    assert_not_served(fetch(client, org, item), item)
    v = verified(org, item)
    assert v.result != "VERIFIED"
    assert v.checks.get("CIPHERTEXT_DIGEST", "VERIFIED") == "VERIFIED"
    assert item.path.read_bytes() == item.stored
    assert "evidence.download" not in records(item.id).audit
    session_keys.put(MASTER, original)
    v = verified(org, item)
    assert (v.result, v.checks) == ("VERIFIED", {"CIPHERTEXT_DIGEST": "VERIFIED", "PLAINTEXT_HMAC": "VERIFIED"})
    r = fetch(client, org, item)
    assert r.status_code == 200 and r.content == item.content


@pytest.mark.parametrize("state", ["wrong", "missing"])
def test_a_key_failure_is_not_recorded_as_damaged_evidence(client, org, item, session_keys, state):
    """The object is intact (its digest matches), so there is no evidence damage to record. The check is rolled back."""
    if state == "wrong":
        session_keys.put(MASTER, bytes(b ^ 0xFF for b in session_keys.master.read_bytes()))
    else:
        session_keys.remove(MASTER)
    v = verified(org, item)
    assert item.path.read_bytes() == item.stored
    assert v.result != "VERIFIED"
    assert "INTEGRITY_INCIDENT" not in v.records.issues and "evidence.integrity_failed" not in v.records.outbox


def _verify(client, o, item):
    return answering(client).post(f"/api/evidence/{item.id}/verify", headers=H(o.auditor))


KEY_FAILURES = {"missing": lambda k: k.remove(MASTER),
                "truncated": lambda k: k.put(MASTER, k.master.read_bytes()[:31]),
                "wrong": lambda k: k.put(MASTER, bytes(b ^ 0xFF for b in k.master.read_bytes()))}


@pytest.mark.parametrize("state", [*KEY_FAILURES, "unreadable"])
def test_a_check_refused_for_its_key_records_nothing_and_can_be_retried(client, org, item, session_keys, state):
    """Through the API, which commits: ZA-EVD-001 §25, "fail/retry explicitly"."""
    captured(client, org)  # evidence on both sides of the item, which the key in use does not open either
    before, original = records(item.id), session_keys.master.read_bytes()
    if state == "unreadable":
        with unreadable(session_keys.master):
            session_keys.restart()
            refused = _verify(client, org, item)
    else:
        KEY_FAILURES[state](session_keys)
        refused = _verify(client, org, item)
    assert refused.status_code >= 400 and "VERIFIED" not in refused.text
    assert records(item.id) == before
    session_keys.put(MASTER, original)
    r = _verify(client, org, item)
    assert r.status_code == 200 and r.json()["result"] == "VERIFIED"


@pytest.mark.parametrize("state", KEY_FAILURES)
def test_a_download_refused_for_its_key_is_recorded_without_calling_the_evidence_damaged(client, org, item, session_keys,
                                                                                       state):
    original, before = session_keys.master.read_bytes(), records(item.id)
    KEY_FAILURES[state](session_keys)
    held = session_keys.master.read_bytes() if session_keys.master.exists() else original
    assert_not_served(fetch(client, org, item), item)
    _assert_one_refusal(org, item, before, "the evidence key is missing or could not be used; the evidence was not checked",
                        original, held)


@pytest.mark.parametrize("state", KEY_FAILURES)
@pytest.mark.parametrize("kind", ["missing", "altered"])
def test_damaged_evidence_is_still_detected_without_its_key(org, item, session_keys, kind, state):
    """Presence and digest need no key. The fingerprint, which does, is not reported as checked."""
    KEY_FAILURES[state](session_keys)
    before = session_keys.files()
    with damaged(item, kind):
        v = verified(org, item)
    failed = "OBJECT_PRESENT" if kind == "missing" else "CIPHERTEXT_DIGEST"
    assert (v.result, v.checks) == ("FAILED", {failed: "FAILED"})
    assert "INTEGRITY_INCIDENT" in v.records.issues and "evidence.integrity_failed" in v.records.outbox
    assert session_keys.files() == before


def _stored_key(item, value: bytes | None = None) -> bytes:
    """The item's stored (wrapped) evidence key, after setting it if a value is given."""
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        art = db.get(EvidenceArtifact, item.id)
        if value is not None:
            art.wrapped_dek = value
            db.commit()
        return art.wrapped_dek


STORED_KEY_DAMAGE = {"altered": lambda own, other: own[:-1] + bytes([own[-1] ^ 0xFF]), "cut": lambda own, other: own[:4],
                     "another_item's": lambda own, other: other}


@pytest.mark.parametrize("kind", STORED_KEY_DAMAGE)
def test_a_damaged_stored_evidence_key_is_still_an_integrity_failure(client, org, kind):
    """The master key opens the evidence captured on both sides, so it is the item's own stored key that is damaged."""
    before, item, _ = (captured(client, org) for _ in range(3))
    original = _stored_key(item)
    _stored_key(item, STORED_KEY_DAMAGE[kind](original, _stored_key(before)))
    try:
        assert_not_served(fetch(client, org, item), item)
        v = verified(org, item)
    finally:
        _stored_key(item, original)
    assert (v.result, v.checks) == ("FAILED", {"CIPHERTEXT_DIGEST": "VERIFIED", "PLAINTEXT_HMAC": "FAILED"})
    assert "INTEGRITY_INCIDENT" in v.records.issues and "evidence.integrity_failed" in v.records.outbox
    assert verified(org, item).result == "VERIFIED"


@pytest.mark.parametrize("state", ["right", *KEY_FAILURES])
@pytest.mark.parametrize("place", ["only", "first", "last"])
def test_a_stored_evidence_key_that_is_not_whole_is_damage_whatever_the_key(client, session_keys, place, state):
    """Its length is fixed (keys.encrypt_payload), so this needs neither a key nor a neighbour, and is no inference."""
    o = new_organisation()
    item = [captured(client, o) for _ in range(1 if place == "only" else 2)][-1 if place == "last" else 0]
    original, master = _stored_key(item), session_keys.master.read_bytes()
    for not_whole in (original[:-1], original + b"\0", b""):
        if state != "right":
            KEY_FAILURES[state](session_keys)
        _stored_key(item, not_whole)
        v = verified(o, item)
        _stored_key(item, original)
        assert (v.result, v.checks) == ("FAILED", {"CIPHERTEXT_DIGEST": "VERIFIED", "PLAINTEXT_HMAC": "FAILED"})
        assert "INTEGRITY_INCIDENT" in v.records.issues and "evidence.integrity_failed" in v.records.outbox
        session_keys.put(MASTER, master)
    assert verified(o, item).result == "VERIFIED"


def _incident_titles(item) -> list[str]:
    from sqlalchemy import select

    from app.db import AdminSession
    from app.models import Issue
    with AdminSession() as db:
        return list(db.execute(select(Issue.title).where(Issue.source_ref_id == item.id)).scalars())


@pytest.mark.parametrize("cause", ["stored key damaged", "captured under another key"])
def test_an_item_that_alone_does_not_open_is_reported_with_both_possible_causes(client, session_keys, cause):
    """The key opens the items on both sides and not this one. Nothing stored tells the two causes apart, so the incident
    is kept (EVD-REQ-036) and names both; it does not say that the evidence is damaged."""
    o, original = new_organisation(), session_keys.master.read_bytes()
    captured(client, o)
    if cause == "stored key damaged":
        item = captured(client, o)
        _stored_key(item, STORED_KEY_DAMAGE["altered"](_stored_key(item), b""))
    else:
        session_keys.put(MASTER, bytes(b ^ 0xFF for b in original))
        with under_another_key():
            item = captured(client, o)
        session_keys.put(MASTER, original)
    captured(client, o)
    r = _verify(client, o, item)
    assert r.status_code == 200 and r.json()["result"] == "FAILED"
    assert _incident_titles(item) == [f"Evidence {item.id} integrity verification FAILED: its stored key is damaged or it "
                                      "was captured under another key"]


def test_an_altered_object_is_reported_without_doubt_about_its_key(client, org, item):
    captured(client, org)
    with damaged(item, "altered"):
        assert _verify(client, org, item).json()["result"] == "FAILED"
    assert _incident_titles(item) == [f"Evidence {item.id} integrity verification FAILED"]


def test_evidence_captured_before_and_after_a_replaced_master_key_is_not_called_damaged(client, session_keys):
    """Each master key opens its own captures only: whichever is in use, the others are intact evidence without a key."""
    o, original = new_organisation(), session_keys.master.read_bytes()
    replaced = bytes(b ^ 0xFF for b in original)
    under = {original: [captured(client, o) for _ in range(2)]}
    session_keys.put(MASTER, replaced)
    with under_another_key():
        under[replaced] = [captured(client, o) for _ in range(2)]
    for in_use in (original, replaced):
        session_keys.put(MASTER, in_use)
        for key, items in under.items():
            for v in (verified(o, i) for i in items):
                assert (v.result == "VERIFIED") == (key == in_use)
                assert v.records.issues == [] and "evidence.integrity_failed" not in v.records.outbox


def test_an_unreadable_master_key_reads_nothing_and_the_evidence_survives(client, org, item, session_keys):
    with unreadable(session_keys.master):
        session_keys.restart()
        assert_not_served(fetch(client, org, item), item)
        assert verified(org, item).result != "VERIFIED"
        assert upload(client, org, b"KEI-PLAINTEXT-new").status_code >= 400  # never captured without its key
    session_keys.restart()
    assert verified(org, item).result == "VERIFIED" and fetch(client, org, item).content == item.content


@pytest.mark.parametrize("place", ["only", "first", "last"])
def test_one_item_captured_under_another_key_is_not_called_damaged(client, session_keys, place):
    """With evidence on one side of it at most, nothing shows whether the key or the item's stored key is at fault: the
    check is refused and nothing is recorded. Between two items the key opens, that is not told apart yet: it needs a
    key identifier stored with the evidence."""
    o, original = new_organisation(), session_keys.master.read_bytes()
    another, item = bytes(b ^ 0xFF for b in original), None
    for key in {"only": [another], "first": [another, original], "last": [original, another]}[place]:
        session_keys.put(MASTER, key)
        with under_another_key():
            latest = captured(client, o)
        item = latest if key == another else item
    session_keys.put(MASTER, original)
    v = verified(o, item)
    assert v.refusal is not None and v.result is None
    assert v.records.issues == [] and "evidence.integrity_failed" not in v.records.outbox
    session_keys.put(MASTER, another)
    assert verified(o, item).result == "VERIFIED"


# ------------------------------------------------------------------------------------------------ refused, however often
def _incidents(tenant: str) -> tuple:
    """The organisation's integrity incidents and the events announcing them."""
    from sqlalchemy import func, select

    from app.db import AdminSession
    from app.models import Issue, OutboxEvent
    with AdminSession() as db:
        return tuple(db.execute(select(func.count()).select_from(t).where(t.tenant_id == tenant, kind)).scalar_one()
                     for t, kind in ((Issue, Issue.issue_type == "INTEGRITY_INCIDENT"),
                                     (OutboxEvent, OutboxEvent.event_type == "evidence.integrity_failed")))


@pytest.mark.parametrize("state", [*KEY_FAILURES, "empty", "unreadable"])
@pytest.mark.parametrize("read", ["download", "verification", "package"])
def test_repeated_reads_without_the_key_change_no_key_and_report_no_damage(client, org, item, package, session_keys,
                                                                         read, state):
    """ZA-EVD-001 §25, through the API, which commits. The same process tries twice, then a restarted one: each
    is refused, the key folder stays as it was, and intact evidence is neither served, packaged nor called damaged."""
    from contextlib import nullcontext

    from app.db import AdminSession
    from app.models import EvidencePackage
    with AdminSession() as db:
        tenant = org.tenant if read != "package" else db.get(EvidencePackage, package["package_id"]).tenant_id
    captured(client, org)  # evidence on both sides of the item, which the key in use does not open either
    call = {"download": lambda: fetch(client, org, item), "verification": lambda: _verify(client, org, item),
            "package": lambda: _create_package(client)}[read]

    def kept() -> tuple:
        r = records(item.id)
        return (_incidents(tenant), _packages(tenant), r.ledger, r.outbox, r.issues,
                [a for a in r.audit if a != "evidence.download_refused"])
    original, before = session_keys.master.read_bytes(), kept()
    if state == "empty":
        session_keys.put(MASTER, b"")
    elif state in KEY_FAILURES:
        KEY_FAILURES[state](session_keys)
    with unreadable(session_keys.master) if state == "unreadable" else nullcontext():
        session_keys.restart()
        names, files = sorted(p.name for p in session_keys.path.iterdir()), session_keys.files()
        for restarted in (False, False, True):
            if restarted:
                session_keys.restart()
            r = call()
            assert_not_served(r, item)
            assert MASTER not in r.text and str(session_keys.path) not in r.text
            assert (sorted(p.name for p in session_keys.path.iterdir()), session_keys.files()) == (names, files)
        assert kept() == before
    session_keys.put(MASTER, original)
    assert call().status_code == 200


def test_a_package_verifies_again_once_its_signing_key_is_back(client, package, session_keys):
    """Under another signing key the package's digests, ledger chain and Merkle proof still pass: its contents are intact.
    How the result names a signature by a key no longer held is an open trust decision, and is not asserted."""
    def steps():
        r = client.post(f"/api/packages/{package['package_id']}/verify", headers=H("actor-audit"))
        assert r.status_code == 200, r.text
        return r.json()["result"], {s["step"]: s["result"] for s in r.json()["steps"]}
    original, expected = session_keys.signing.read_bytes(), steps()
    assert expected[1]["2. Package signature"] == "PASS"
    session_keys.put(SIGNING, ed25519_pem())
    under_another = steps()[1]
    for step in ("3. Member digests", "4. Manifest event hashes", "5. Ledger chain", "6. Merkle proof"):
        assert under_another[step] == "PASS", step
    session_keys.put(SIGNING, original)
    assert steps() == expected


# ------------------------------------------------------------------------------------------------ lawful erasure
def test_lawfully_erased_evidence_is_reported_erased_never_damaged(client, org, item, session_keys):
    """With the right key and with a wrong one: erasure is no integrity failure and needs no key."""
    assert client.post(f"/api/evidence/{item.id}/erase", headers=H(org.cco), json={"reason": "DSR"}).status_code == 200
    assert not item.path.exists()
    original = session_keys.master.read_bytes()
    for key in (original, bytes(b ^ 0xFF for b in original)):
        session_keys.put(MASTER, key)
        r = fetch(client, org, item)
        assert_not_served(r, item)
        assert (r.status_code, r.json()["detail"]) == (410, "Payload erased")
        v = verified(org, item)
        assert (v.result, v.checks) == ("PAYLOAD_NOT_AVAILABLE", {"PAYLOAD": "PAYLOAD_ERASED"})
        assert v.records.issues == [] and "evidence.integrity_failed" not in v.records.outbox
    kept = records(item.id)
    assert kept.ledger.count("PAYLOAD_ERASED") == 1 and "evidence.download" not in kept.audit


def test_evidence_under_legal_hold_is_not_erased(client, org, item):
    body = {"reason": "Litigation", "authority": "General Counsel"}
    assert client.post(f"/api/evidence/{item.id}/hold", headers=H(org.cco), json=body).status_code == 200
    assert client.post(f"/api/evidence/{item.id}/erase", headers=H(org.cco), json={"reason": "DSR"}).status_code == 409
    assert item.path.read_bytes() == item.stored and fetch(client, org, item).content == item.content
