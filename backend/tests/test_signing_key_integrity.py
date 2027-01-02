"""The cell signing key: signing never creates or replaces it, and an operator provisions it once (app/engines/keys.py,
app/key_provisioning.py).

  * ZA-SEC-001 SEC-REQ-026 and §14: signing keys are "accessible only to authorized release/signing services", and key
    changes preserve the "ability to verify historical signatures". A key created by signing would be published as the
    key of everything signed before it, and could verify none of it.
  * ZA-EVD-001 §09, §25: a cell-scoped signing key "under separation of duties"; without a key, "fail/retry explicitly".
  * SEC-REQ-048: a signature that cannot be checked is never reported as valid.

The four operations that sign are an organisation's ledger checkpoint, an evidence package, a content release and an
agent's policy bundle. The status code of a refused signature is an open API decision, so only the refusal is required.
Reads without the key, and key files of another kind, are in test_key_and_evidence_integrity.py; the creation itself
(whole, and once) is in test_key_custody_requirements.py. `installation` is an empty installation of its own
(test_evidence_key_provisioning.py). All keys are temporary (key_evidence_support.py); no test prints key bytes."""
from __future__ import annotations

import ast
import secrets
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import H
from key_evidence_support import (MASTER, SIGNING, answering, captured, ed25519_pem, empty_keys,  # noqa: F401
                                  new_organisation, outcome, session_keys, unreadable)
from test_authorization import db_fingerprint
from test_evidence_key_provisioning import T0, command, installation  # noqa: F401
from test_publication_and_valid_time import _publish


def _id_of(pem: bytes) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    from app.engines.keys import key_id_of
    return key_id_of(load_pem_private_key(pem, None).public_key())


# ------------------------------------------------------------------------------------------------ without a usable key
@pytest.fixture(scope="module")
def org(client, demo_assurance):  # what _package packages is current
    return new_organisation()


def _reviewed_draft(client) -> str:
    """A rule draft ready for release, on an instrument of its own."""
    import test_publication_and_valid_time as content
    from app.db import AdminSession
    from app.models import Instrument
    name = f"SKI{secrets.token_hex(3).upper()}"
    with AdminSession() as db:
        db.add(Instrument(identifier=name, title="Signing", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(content, "INSTR", name)
        return content._ready_draft(client, content._content(client, name), content.day(-30))


@pytest.fixture(scope="module")
def draft(client):
    """A refused publication leaves it ready for release."""
    return _reviewed_draft(client)


def _package(api):
    obligations = api.get("/api/obligations", headers=H("actor-cco")).json()
    return api.post("/api/packages", headers=H("actor-audit"), json={
        "entity_id": "entity-eu", "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
        "obligation_lineage_ids": [o["lineage_id"] for o in obligations if o["latest_snapshot"]]})


SIGNERS = {"checkpoint": lambda api, org, draft: api.post("/api/ledger/checkpoint", headers=H(org.auditor)),
           "package": lambda api, org, draft: _package(api),
           "policy bundle": lambda api, org, draft: api.get("/api/ai/policy-bundle/subj-ai-payables", headers=H("actor-cco")),
           "content release": lambda api, org, draft: _publish(api, draft)}
UNUSABLE = {"missing": lambda k: k.remove(SIGNING), "empty": lambda k: k.put(SIGNING, b""),
            "cut in half": lambda k: k.put(SIGNING, k.signing.read_bytes()[: len(k.signing.read_bytes()) // 2])}


def _stored_files() -> list[str]:
    from app.engines.evidence import PACKAGE_DIR, WORM_DIR
    return sorted(p.name for folder in (PACKAGE_DIR, WORM_DIR) for p in folder.iterdir())


def _assert_nothing_is_signed(client, org, draft, session_keys, operation: str, restarts=(False, False, True)) -> None:
    """Each attempt is refused and leaves the key folder, the whole database and the stored files as they were."""
    names = lambda: sorted(p.name for p in session_keys.path.iterdir())  # noqa: E731
    before = (names(), session_keys.files(), db_fingerprint(), _stored_files())
    for restarted in restarts:
        if restarted:
            session_keys.restart()
        r = SIGNERS[operation](answering(client), org, draft)
        assert r.status_code >= 400, r.text
        assert "signature" not in r.text and SIGNING not in r.text and str(session_keys.path) not in r.text
        assert (names(), session_keys.files(), db_fingerprint(), _stored_files()) == before


@pytest.mark.parametrize("operation", SIGNERS)
@pytest.mark.parametrize("state", [*UNUSABLE, "unreadable"])
def test_nothing_is_signed_without_a_usable_key_and_none_is_created(client, org, draft, session_keys, operation, state):
    captured(client, org)  # so that there is something new for a checkpoint
    original = session_keys.signing.read_bytes()
    if state == "unreadable":
        with unreadable(session_keys.signing):
            session_keys.restart()
            _assert_nothing_is_signed(client, org, draft, session_keys, operation)
        session_keys.restart()
    else:
        UNUSABLE[state](session_keys)
        _assert_nothing_is_signed(client, org, draft, session_keys, operation)
        session_keys.put(SIGNING, original)
    if operation != "content release":  # once per draft: below
        r = SIGNERS[operation](answering(client), org, draft)
        assert r.status_code == 200 and r.json()["signer_key_id"] == _id_of(original), r.text


@pytest.mark.parametrize("operation", SIGNERS)
@pytest.mark.parametrize("change", ["lost", "replaced"])
def test_nothing_is_signed_with_a_key_that_is_no_longer_the_stored_one(client, org, draft, session_keys, operation, change):
    """The running process still has the key in memory; what it signed now would name a key nobody holds afterwards."""
    from app.engines import keys
    captured(client, org)
    keys.signing_key()
    original = session_keys.signing.read_bytes()
    if change == "lost":
        session_keys.signing.unlink()
    else:
        session_keys.signing.write_bytes(ed25519_pem())
    _assert_nothing_is_signed(client, org, draft, session_keys, operation, restarts=(False, False))
    session_keys.signing.write_bytes(original)  # and it goes on without a restart
    if operation != "content release":
        assert SIGNERS[operation](answering(client), org, draft).status_code == 200


def test_the_refused_release_is_published_once_the_key_is_back(client, session_keys):
    did = _reviewed_draft(client)
    original = session_keys.signing.read_bytes()
    session_keys.remove(SIGNING)
    assert _publish(answering(client), did).status_code >= 400
    session_keys.put(SIGNING, original)
    r = _publish(client, did)
    assert r.status_code == 200 and r.json()["content_release"]["signer_key_id"] == _id_of(original), r.text


@pytest.mark.parametrize("use", ["sign", "signer_key_id", "public_key_pem"])
def test_no_use_of_the_key_creates_it(empty_keys, use):
    from app.engines import keys
    for _ in range(3):
        _, refusal = outcome(lambda: getattr(keys, use)(*((b"m",) if use == "sign" else ())))
        assert isinstance(refusal, keys.MissingKeyError) and SIGNING in str(refusal)
        empty_keys.restart()
    assert list(empty_keys.path.iterdir()) == []


def test_starting_the_api_creates_no_key(client, session_keys):
    session_keys.remove(SIGNING)
    session_keys.remove(MASTER)
    with TestClient(client.app) as restarted:
        assert restarted.get("/api/health").status_code == 200
    assert session_keys.files() == {}


# ------------------------------------------------------------------------------------------------ what was signed before
def test_what_was_signed_before_a_loss_still_verifies(client, org, draft, session_keys):
    """During the loss with the retained public key, after it as before. Never with a key that took its place."""
    from app.engines.evidence import PACKAGE_DIR
    from app.routers.evidence import _load_verifier
    api = answering(client)
    release = api.get("/api/catalog/releases", headers=H("actor-release")).json()
    release = (release["items"] if isinstance(release, dict) else release)[0]["content_release_id"]
    built = _package(api).json()
    trusted, raw = api.get("/api/trust/public-key").json()["public_key_pem"], (PACKAGE_DIR / built["file_ref"]).read_bytes()

    def checked() -> list:
        session_keys.restart()
        r = api.post(f"/api/packages/{built['package_id']}/verify", headers=H("actor-audit"))
        c = api.get(f"/api/catalog/releases/{release}/verify", headers=H("actor-release"))
        signature = [x["result"] for x in r.json()["steps"] if "signature" in x["step"]] if r.status_code == 200 else None
        return [r.status_code, signature, c.status_code, c.json()["signature_ok"]]
    before, original = checked(), session_keys.signing.read_bytes()
    assert before == [200, ["PASS", "PASS"], 200, True]  # the package's own signature and its checkpoint's
    assert built["signer_key_id"] == _id_of(original)
    session_keys.remove(SIGNING)
    during = checked()
    assert during[0] >= 400 and during[3] is not True  # not checked, and not called invalid by another key
    offline = _load_verifier().verify(raw, trusted.encode())["steps"]
    assert [x["result"] for x in offline if "signature" in x["step"]] == ["PASS", "PASS"]
    assert not session_keys.signing.exists()
    session_keys.put(SIGNING, original)
    assert checked() == before


# ------------------------------------------------------------------------------------------------ provisioning
def _signing() -> dict:
    from app.key_provisioning import SIGNING_KEY
    return {"key": SIGNING_KEY}


def _record(i) -> list[tuple]:
    """The signing key's audit records, oldest first: (action, the object named, new state, reason)."""
    from app.models import AuditEvent
    with i.session() as db:
        rows = db.execute(select(AuditEvent).where(AuditEvent.action.like("signing_key.%"))
                          .order_by(AuditEvent.record_seq)).scalars().all()
    assert all(r.tenant_id is None and r.object_type == "CellSigningKey" for r in rows)
    return [(r.action, r.object_id, r.new_state, r.reason) for r in rows]


def _provisioned(pem: bytes, how: str = "CREATED") -> tuple:
    return ("signing_key.provisioned", _id_of(pem), how, "By operator Alice")


def _refusal(code: str) -> tuple:
    from app.db import CELL_ID
    return ("signing_key.provisioning_refused", CELL_ID, code, "By operator Alice")


def _checkpoint(i, tenant: str):
    from app.engines import evidence as evd
    with i.session() as db:
        cp = evd.create_checkpoint(db, tenant_id=tenant)
        db.commit()
        return cp


def test_the_first_key_is_created_and_recorded_and_signs(installation):
    from app.engines import keys
    installation.provision()  # the evidence master key, which is another matter
    tenant = installation.organisation()
    installation.capture(tenant)
    _, refusal = outcome(lambda: _checkpoint(installation, tenant))
    assert isinstance(refusal, keys.MissingKeyError)  # before the provisioning
    assert set(installation.keys.files()) == {MASTER} and _record(installation) == []
    assert installation.provision(**_signing()) == "CREATED"  # and the refused checkpoint does not count as history
    created, pem = installation.keys.files(), installation.keys.signing.read_bytes()
    assert set(created) == {MASTER, SIGNING} and _record(installation) == [_provisioned(pem)]
    for _ in range(2):
        installation.keys.restart()
        assert keys.verify(b"m", keys.sign(b"m")) and keys.signer_key_id() == _id_of(pem)
    assert _checkpoint(installation, tenant).signer_key_id == _id_of(pem)
    assert installation.keys.files() == created


def test_each_key_is_provisioned_on_its_own(installation):
    assert installation.provision(**_signing()) == "CREATED"
    assert set(installation.keys.files()) == {SIGNING} and installation.record() == []
    assert installation.provision() == "CREATED"
    assert [installation.refused(), installation.refused(**_signing())] == ["ALREADY_PROVISIONED"] * 2


def _signed(i, what: str, key_id: str) -> None:
    """Something this installation signed, as it stays on record or on disk."""
    from app.engines import evidence as evd
    from app.models import ContentRelease, EvidencePackage, LedgerCheckpoint
    common = {"signer_key_id": key_id, "manifest_hash": "0" * 64}
    row = {"checkpoint": lambda: LedgerCheckpoint(
               cell_id="c", window_start=T0, window_end=T0, leaf_count=1, leaves=[], merkle_algorithm="m",
               merkle_root="0" * 64, cell_signature="00", tsa_status="TSA_PENDING", worm_object_ref="w",
               status="TSA_PENDING", **common),
           "package": lambda: EvidencePackage(
               tenant_id="t", entity_id="e", period_from=T0, period_to=T0 + timedelta(days=1), record_cutoff_seq=1,
               scope={}, file_ref="p.zip", verification_report={}, created_by="a", **common),
           "content release": lambda: ContentRelease(label="r", manifest={}, signature="00", released_by="a",
                                                     cell_received_seq=1, **common)}
    if what in row:
        with i.session() as db:
            db.add(row[what]())
            db.commit()
    elif what == "checkpoint file":
        (evd.WORM_DIR / "checkpoint-1.json").write_bytes(b"{}")
    else:
        (evd.PACKAGE_DIR / "p.zip").write_bytes(b"")


@pytest.mark.parametrize("history", ["record", "checkpoint", "package", "content release", "checkpoint file", "package file"])
def test_a_lost_key_is_never_replaced(installation, history):
    if history == "record":
        installation.provision(**_signing())
        original = installation.keys.signing.read_bytes()
        installation.keys.remove(SIGNING)
    else:
        original = ed25519_pem()
        _signed(installation, history, _id_of(original))
    before = _record(installation)
    assert [installation.refused(**_signing()) for _ in range(2)] == ["KEY_LOST"] * 2
    assert installation.keys.files() == {} and _record(installation) == before + [_refusal("KEY_LOST")] * 2
    installation.keys.put(SIGNING, original)  # restored, it is the installation's key again
    if history == "record":
        assert installation.refused(**_signing()) == "ALREADY_PROVISIONED"
    else:
        assert installation.provision(**_signing()) == "ADOPTED"
        assert _record(installation)[-1] == _provisioned(original, "ADOPTED")


@pytest.mark.parametrize("on_record", [False, True])
def test_another_key_is_never_taken_for_the_installations(installation, on_record):
    original = ed25519_pem()
    installation.keys.put(SIGNING, original)
    _signed(installation, "checkpoint", _id_of(original))
    if on_record:
        assert installation.provision(**_signing()) == "ADOPTED"
    another = ed25519_pem()
    installation.keys.put(SIGNING, another)
    assert installation.refused(**_signing()) == "KEY_CONFLICT"
    if on_record:  # its record names the key, so using another one does not make it the right one
        _signed(installation, "package", _id_of(another))
        assert installation.refused(**_signing()) == "KEY_CONFLICT"
    installation.keys.put(SIGNING, original)
    if on_record:
        assert installation.refused(**_signing()) == "ALREADY_PROVISIONED"
    else:
        assert installation.provision(**_signing()) == "ADOPTED"


def test_an_installation_whose_key_was_replaced_before_keeps_the_key_it_signs_with(installation):
    """Older versions replaced a lost key silently. The key held now signed something, so it is put on record."""
    held = ed25519_pem()
    _signed(installation, "checkpoint", _id_of(ed25519_pem()))
    _signed(installation, "package", _id_of(held))
    installation.keys.put(SIGNING, held)
    before = installation.keys.files()
    assert installation.provision(**_signing()) == "ADOPTED"
    assert installation.keys.files() == before and _record(installation) == [_provisioned(held, "ADOPTED")]


@pytest.mark.parametrize("problem", ["empty", "not a key", "not a file"])
def test_an_unusable_key_is_refused_and_left_as_it_is(installation, problem, caplog):
    if problem == "not a file":
        installation.keys.signing.mkdir()
    else:
        installation.keys.put(SIGNING, b"" if problem == "empty" else b"\x00not a key\xff" * 8)
    assert installation.refused(**_signing()) == "KEY_UNUSABLE"
    assert "signing key: " in caplog.text and installation.keys.path.parent.name not in caplog.text
    assert [p.name for p in installation.keys.path.iterdir()] == [SIGNING]


class Crash(BaseException):
    """The process ends here: nothing handles it."""


def test_a_run_interrupted_before_its_record_is_completed_by_the_next(installation, monkeypatch):
    from app import key_provisioning
    with monkeypatch.context() as m:
        def crash(*a, **k):
            raise Crash
        m.setattr(key_provisioning, "audit", crash)
        with pytest.raises(Crash):
            installation.provision(**_signing())
    created = installation.keys.files()
    assert set(created) == {SIGNING} and _record(installation) == []
    assert installation.provision(**_signing()) == "ADOPTED" and installation.keys.files() == created


def test_the_command_provisions_once_and_shows_no_key(installation, command, caplog):
    run = lambda *a: command(*a, name="provision-signing-key")  # noqa: E731
    states = [run("--check")]
    first = run()
    pem = installation.keys.signing.read_bytes()
    states.append(run("--check"))
    again = run()
    installation.keys.remove(SIGNING)
    lost = run()
    states.append(run("--check"))
    installation.keys.put(SIGNING, ed25519_pem())
    states.append(run("--check"))
    assert [first[0], again[0], lost[0]] == [0, 2, 2] and [s[0] for s in states] == [2, 0, 2, 2]
    assert [s[1].rsplit(": signing key: ", 1)[1].split(":")[0] for s in states] == [
        "NOT_PROVISIONED", "ALREADY_PROVISIONED", "KEY_LOST", "KEY_CONFLICT"]
    assert "created and recorded" in first[1] and "already provisioned" in again[1] and "Restore it" in lost[1]
    assert _record(installation) == [_provisioned(pem), _refusal("ALREADY_PROVISIONED"), _refusal("KEY_LOST")]
    said = " ".join([first[1], again[1], lost[1], *(s[1] for s in states), caplog.text, repr(_record(installation))])
    body = [line for line in pem.decode().splitlines() if not line.startswith("-----")]
    assert not [n for n, form in enumerate((*body, installation.keys.path.parent.name)) if form in said]
    assert installation.record() == []  # nothing was done to the evidence master key


def test_the_demo_fixture_provisions_its_signing_key_like_an_operator(installation):
    from app import key_provisioning
    with installation.session() as db:
        for _ in range(2):
            key_provisioning.ensure_signing_key(db, by="the demo fixture")
    created = installation.keys.files()
    assert set(created) == {SIGNING} and [r[2:] for r in _record(installation)] == [("CREATED", "By the demo fixture")]
    installation.keys.remove(SIGNING)
    with installation.session() as db, pytest.raises(key_provisioning.ProvisioningRefused):
        key_provisioning.ensure_signing_key(db, by="the demo fixture")
    assert installation.keys.files() == {}


def test_only_provisioning_creates_a_signing_key():
    """Every use of the creating functions in the application, by module, and nowhere else is a private key made."""
    import app
    root, used = Path(app.__file__).parent, {}
    for p in root.rglob("*.py"):
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            name = n.attr if isinstance(n, ast.Attribute) else n.id if isinstance(n, ast.Name) else None
            if name in ("create_signing_key", "ensure_signing_key", "_store_new", "Ed25519PrivateKey", "private_bytes"):
                used.setdefault(name, set()).add(p.relative_to(root).as_posix())
    assert used == {"create_signing_key": {"key_provisioning.py"}, "ensure_signing_key": {"seed.py"},
                    **{n: {"engines/keys.py"} for n in ("_store_new", "Ed25519PrivateKey", "private_bytes")}}
