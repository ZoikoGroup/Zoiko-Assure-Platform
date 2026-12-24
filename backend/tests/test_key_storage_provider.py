"""Where the installation's keys may be kept (app/environment.py provider_problem; ZA-SEC-001 §14: "Application services
do not receive root/master key material"; ZA-EVD-001 §9, §25).

This build has one key storage, local files, for development and test. A deployed environment has none until a managed
provider is chosen and built, so it refuses to start and never reads, uses or creates a key file; and nobody who names a
provider gets files instead. An environment that is not named, or not known, has no key storage at all.
All keys are temporary (key_evidence_support.py)."""
from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from conftest import H
from key_evidence_support import (MASTER, SIGNING, answering, artifacts, assert_not_served, captured,  # noqa: F401
                                  damaged, ed25519_pem, empty_keys, fetch, new_organisation, outcome, records,
                                  session_keys, upload, verified)
from test_evidence_key_provisioning import installation  # noqa: F401

UNKNOWN, SUPPORTED = "somewhere-managed-7f3a", "stand-in"  # no real managed provider is chosen (ZA-ADR-001 OPEN-01)
PROVIDERS = ({}, {"ZA_KEY_PROVIDER": ""}, {"ZA_KEY_PROVIDER": "file"}, {"ZA_KEY_PROVIDER": UNKNOWN})
FILES = [{"ZA_ENVIRONMENT": stage, **provider} for stage in ("development", "test")
         for provider in ({}, {"ZA_KEY_PROVIDER": ""}, {"ZA_KEY_PROVIDER": "file"}, {"ZA_KEY_PROVIDER": " FILE "})]
NONE = [{"ZA_ENVIRONMENT": stage, **provider} for stage in ("production", "staging") for provider in PROVIDERS]
NONE += [{"ZA_ENVIRONMENT": stage, "ZA_KEY_PROVIDER": UNKNOWN} for stage in ("development", "test")]
UNNAMED = [{**stage, **provider} for stage in ({}, {"ZA_ENVIRONMENT": ""}, {"ZA_ENVIRONMENT": "Production "}, {"ZA_ENVIRONMENT": "uat"})
           for provider in PROVIDERS]


def _set(monkeypatch, environment: dict) -> None:
    for name in ("ZA_ENVIRONMENT", "ZA_KEY_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("environment", FILES)
def test_development_and_test_keep_using_local_key_files(environment):
    from app.environment import provider_problem
    assert provider_problem(environment) is None


@pytest.mark.parametrize("environment", NONE)
def test_no_other_environment_and_no_other_provider_gets_local_key_files(environment):
    from app.environment import provider_problem
    problem = provider_problem(environment)
    assert problem.startswith("ZA_KEY_PROVIDER ") and UNKNOWN not in problem  # a secret put there is not repeated


@pytest.mark.parametrize("environment", UNNAMED)
def test_an_environment_that_is_not_named_has_no_key_storage(environment):
    from app.environment import provider_problem
    assert provider_problem(environment).startswith("ZA_ENVIRONMENT is not ")


@pytest.mark.parametrize("stage", ["staging", "production"])
def test_a_deployed_environment_accepts_a_supported_managed_provider_and_nothing_else(monkeypatch, stage):
    from app import environment
    monkeypatch.setattr(environment, "MANAGED_PROVIDERS", frozenset({SUPPORTED}))
    assert environment.provider_problem({"ZA_ENVIRONMENT": stage, "ZA_KEY_PROVIDER": SUPPORTED}) is None
    for provider in PROVIDERS:  # missing, empty, local files, unknown
        assert environment.provider_problem({"ZA_ENVIRONMENT": stage, **provider}).startswith("ZA_KEY_PROVIDER ")


# ------------------------------------------------------------------------------------------------ keys
OPERATIONS = {"capture": lambda k: k.encrypt_payload("t", "e", b"x"), "fingerprint": lambda k: k.hmac_plaintext("t", b"x"),
              "read": lambda k: k.decrypt_payload("t", "e", b"x" * 40, b"x" * 60), "sign": lambda k: k.sign(b"m"),
              "signer_key_id": lambda k: k.signer_key_id(), "public_key": lambda k: k.held_public_key(),
              "verify": lambda k: k.verify(b"m", "00" * 64), "create_master": lambda k: k.create_master(),
              "create_signing_key": lambda k: k.create_signing_key(), "master_is_stored": lambda k: k.master_is_stored(),
              "signing_key_is_stored": lambda k: k.signing_key_is_stored()}


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("files", ["stored", "none"])
def test_a_deployed_environment_neither_uses_nor_creates_a_key_file(empty_keys, monkeypatch, operation, files):
    """Nor one with a managed provider that is supported by name but has no operations here."""
    from app.engines import keys
    monkeypatch.setattr("app.environment.MANAGED_PROVIDERS", frozenset({SUPPORTED}))
    material, pem = b"\x07" * 32, ed25519_pem()
    if files == "stored":
        empty_keys.put(MASTER, material)
        empty_keys.put(SIGNING, pem)
    before = empty_keys.files()
    for environment in ({"ZA_ENVIRONMENT": "production"}, {"ZA_ENVIRONMENT": "production", "ZA_KEY_PROVIDER": "file"},
                        {"ZA_ENVIRONMENT": "production", "ZA_KEY_PROVIDER": SUPPORTED},
                        {"ZA_ENVIRONMENT": "test", "ZA_KEY_PROVIDER": UNKNOWN}, {}):
        _set(monkeypatch, environment)
        empty_keys.restart()
        for _ in range(2):
            value, refusal = outcome(lambda: OPERATIONS[operation](keys))
            assert isinstance(refusal, keys.KeyProviderError), value
            assert isinstance(refusal, keys.KeyMaterialError)  # a key failure to every caller, never damaged evidence
            said = str(refusal)
            assert str(empty_keys.path) not in said and material.hex() not in said and "PRIVATE" not in said
        assert empty_keys.files() == before


# ------------------------------------------------------------------------------------------------ start-up
@pytest.mark.parametrize("environment", [{"ZA_ENVIRONMENT": "production"}, {"ZA_ENVIRONMENT": "staging", "ZA_KEY_PROVIDER": "file"},
                                         {"ZA_ENVIRONMENT": "test", "ZA_KEY_PROVIDER": UNKNOWN}])
def test_the_api_refuses_to_start_without_key_storage_and_touches_nothing(client, session_keys, monkeypatch, environment):
    from app import migrate
    reached = []
    monkeypatch.setattr(migrate, "provision_data", lambda *a, **k: reached.append("data"))
    monkeypatch.setattr(migrate, "require_current", lambda *a, **k: reached.append("schema"))
    before = session_keys.files()
    _set(monkeypatch, environment)
    with pytest.raises(RuntimeError, match="Refusing to start: key storage: ") as e, TestClient(client.app):
        pass
    assert reached == [] and session_keys.files() == before and UNKNOWN not in str(e.value)


# ------------------------------------------------------------------------------------------------ evidence
def test_unavailable_key_storage_is_a_key_failure_and_never_damaged_evidence(client, session_keys, monkeypatch):
    """ZA-EVD-001 §25: "Do not capture/decrypt/export evidence requiring key use; fail/retry explicitly"."""
    o = new_organisation()
    item, other = captured(client, o), captured(client, o)
    before, count, files = records(item.id), artifacts(o), session_keys.files()
    with monkeypatch.context() as m:
        m.setenv("ZA_KEY_PROVIDER", UNKNOWN)
        session_keys.restart()
        for _ in range(2):
            assert_not_served(fetch(client, o, item), item)
            assert answering(client).post(f"/api/evidence/{item.id}/verify", headers=H(o.auditor)).status_code >= 400
            refused = upload(client, o, b"KEI-PLAINTEXT-new")
            assert refused.status_code == 503 and refused.json()["detail"]["error"] == "EVIDENCE_KEY_UNAVAILABLE"
        after = records(item.id)
        assert after.audit == [*before.audit, *["evidence.download_refused"] * 2]
        assert (after.ledger, after.outbox, after.issues) == (before.ledger, before.outbox, before.issues)
        with damaged(other, "altered"):  # which no key is needed to see
            v = verified(o, other)
        assert v.result == "FAILED" and "INTEGRITY_INCIDENT" in v.records.issues
    session_keys.restart()
    assert artifacts(o) == count and session_keys.files() == files
    assert fetch(client, o, item).content == item.content and verified(o, item).result == "VERIFIED"


def test_naming_the_local_files_changes_nothing_for_existing_evidence(client, session_keys, monkeypatch):
    o = new_organisation()
    before = captured(client, o)
    monkeypatch.setenv("ZA_KEY_PROVIDER", "file")
    session_keys.restart()
    after = captured(client, o)
    monkeypatch.delenv("ZA_KEY_PROVIDER")
    session_keys.restart()
    for item in (before, after):
        assert fetch(client, o, item).content == item.content and verified(o, item).result == "VERIFIED"


# ------------------------------------------------------------------------------------------------ provisioning
@pytest.mark.parametrize("environment", [{"ZA_ENVIRONMENT": "production"}, {"ZA_ENVIRONMENT": "production", "ZA_KEY_PROVIDER": "file"}])
def test_an_operator_cannot_create_local_key_files_for_a_deployed_environment(installation, monkeypatch, capsys,
                                                                              environment):
    from types import SimpleNamespace

    from app import db, key_provisioning, migrate
    from app.engines import keys
    monkeypatch.setattr(db, "AdminSession", installation.session)
    monkeypatch.setattr(migrate, "status", lambda: SimpleNamespace(kind=migrate.CURRENT))
    monkeypatch.setattr(migrate, "_admin_engine", lambda: db.admin_engine)
    _set(monkeypatch, environment)
    for command, key in (("provision-evidence-key", key_provisioning.EVIDENCE_KEY),
                         ("provision-signing-key", key_provisioning.SIGNING_KEY)):
        with pytest.raises(keys.KeyProviderError):
            installation.provision(key=key)
        for args in (["--operator", "Alice"], ["--check"]):
            assert migrate.main([command, *args]) == 1
            assert "needs managed key storage" in capsys.readouterr().err
    assert installation.keys.files() == {} and installation.record() == []


def test_no_refusal_shows_key_material(client, session_keys, monkeypatch, caplog):
    """In an answer or in the log, exceptions included."""
    o = new_organisation()
    item = captured(client, o)
    material = [session_keys.master.read_bytes(), session_keys.signing.read_bytes()]
    monkeypatch.setenv("ZA_KEY_PROVIDER", UNKNOWN)
    session_keys.restart()
    api = answering(client)
    said = [api.get("/api/trust/public-key").text, api.get("/api/ledger", headers=H(o.auditor)).text,
            fetch(client, o, item).text, upload(client, o, b"KEI-PLAINTEXT-x").text,
            api.post("/api/ledger/checkpoint", headers=H(o.auditor)).text, caplog.text]
    body = [line for line in material[1].decode().splitlines() if not line.startswith("-----")]
    shown = json.dumps(said)
    assert not [n for n, form in enumerate((material[0].hex(), base64.b64encode(material[0]).decode(), *body)) if form in shown]
    assert UNKNOWN not in shown and str(session_keys.path) not in shown
