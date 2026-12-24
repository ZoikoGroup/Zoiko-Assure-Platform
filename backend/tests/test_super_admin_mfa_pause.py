"""The TEMPORARY local-development pause of the Super Admin's security-key MFA (app/mfa_pause.py).

What is checked:
* it takes effect only with ZA_DEV_PAUSE_SUPER_ADMIN_MFA=1, ZA_ENVIRONMENT exactly "development" and a localhost WebAuthn
  relying party; anywhere else, or with any value but 0/1, the API refuses to start and nothing is paused;
* while paused: a Super Admin's password sign-in reaches the platform with no key screen (keyless or not), platform
  writes need no per-action key but are each recorded (auth.step_up_action_paused), every key ceremony answers 409
  MFA_PAUSED and changes no key, code, challenge or recovery row; passwords, sessions and permissions are enforced as
  ever;
* off (the default, and the test environment): the original flows are untouched; turning the pause off sends a session
  signed in while paused back to the key confirmation, and the existing key still confirms it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from conftest import add_principal
from platform_helpers import bearer, confirm_sign_in, organisation, patch, sign_in, super_admin

ORGS = "/api/platform/organisations"
FLAG = "ZA_DEV_PAUSE_SUPER_ADMIN_MFA"
BACKEND = Path(__file__).resolve().parent.parent
LOCAL = {"ZA_ENVIRONMENT": "development", FLAG: "1"}


def _pause(monkeypatch) -> None:
    for k, v in LOCAL.items():
        monkeypatch.setenv(k, v)


def _resume(monkeypatch) -> None:
    monkeypatch.setenv("ZA_ENVIRONMENT", "test")  # the suite's own environment (conftest)
    monkeypatch.delenv(FLAG, raising=False)


@pytest.fixture(scope="module")
def root(client):
    return super_admin(client)


def _audit(action: str, actor_id: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(
            select(AuditEvent.new_state, AuditEvent.reason).where(AuditEvent.action == action,
                                                                  AuditEvent.object_id == actor_id)
            .order_by(AuditEvent.record_seq)).all()]


def _mfa_rows(actor_id: str) -> dict:
    """Every security-key, enrolment-code, challenge and recovery row of `actor_id`, column by column."""
    from app.db import AdminSession
    from app.models import AuthEnrolmentCode, AuthRecoveryRequest, AuthWebauthnChallenge, AuthWebauthnCredential
    out = {}
    with AdminSession() as db:
        for model in (AuthWebauthnCredential, AuthEnrolmentCode, AuthWebauthnChallenge, AuthRecoveryRequest):
            rows = db.execute(select(model).where(model.actor_id == actor_id)).scalars().all()
            out[model.__tablename__] = sorted(tuple((c.key, getattr(r, c.key)) for c in model.__table__.columns)
                                              for r in rows)
    return out


def _error(r) -> tuple[int, str | None]:
    detail = r.json().get("detail")
    return r.status_code, detail.get("error") if isinstance(detail, dict) else None


# ------------------------------------------------------------------------------------------ where the pause applies
def test_the_pause_applies_only_when_set_explicitly_on_a_local_development_machine():
    from app.mfa_pause import paused, violation
    assert (paused({}), violation({})) == (False, None), "off by default"
    assert (paused({**LOCAL, FLAG: "0"}), violation({**LOCAL, FLAG: "0"})) == (False, None)
    for local in (LOCAL, {**LOCAL, FLAG: " 1 "}, {**LOCAL, "ZA_CORS": "http://localhost:5173,http://localhost:5174"},
                  {**LOCAL, "ZA_WEBAUTHN_RP_ID": "localhost", "ZA_WEBAUTHN_ORIGINS": "http://localhost:5173"}):
        assert (paused(local), violation(local)) == (True, None), local
    for stage in ("", "test", "staging", "production", "dev", "local"):
        env = {**LOCAL, "ZA_ENVIRONMENT": stage}
        assert paused(env) is False and "allowed only when ZA_ENVIRONMENT is exactly 'development'" in violation(env)
    del_env = dict(LOCAL)
    del del_env["ZA_ENVIRONMENT"]
    assert paused(del_env) is False and "(it is 'unset')" in violation(del_env)
    for remote in ({"ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example"},
                   {"ZA_CORS": "https://app.assure.example"}, {"ZA_WEBAUTHN_ORIGINS": "http://[::1"}):
        env = {**LOCAL, **remote}
        assert paused(env) is False and "only on a local machine" in violation(env), remote
    for value in ("true", "yes", "on", "2", "1;"):
        env = {**LOCAL, FLAG: value}
        assert paused(env) is False and violation(env) == f"Refusing to start: {FLAG} must be 0 or 1 (it is {value!r}).", value


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
    env.update(ZA_ALLOW_SQLITE="1", ZA_SKIP_DOTENV="1", ZA_DATA_DIR=tempfile.mkdtemp(), PYTHONDONTWRITEBYTECODE="1",
               **extra)
    return env


def _start(**extra):
    return subprocess.run([sys.executable, "-c", "import app.main"], cwd=BACKEND, env=_clean_env(**extra),
                          capture_output=True, text=True, timeout=120)


def test_the_api_refuses_to_start_with_the_pause_anywhere_but_local_development():
    production = {"ZA_ENVIRONMENT": "production", "ZA_WEBAUTHN_RP_ID": "assure.example",
                  "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example", "ZA_CORS": "https://app.assure.example"}
    for extra, message in (({**production, FLAG: "1"}, "allowed only when ZA_ENVIRONMENT is exactly 'development'"),
                           ({"ZA_ENVIRONMENT": "test", FLAG: "1"}, "(it is 'test')"),
                           ({FLAG: "1"}, "ZA_ENVIRONMENT is not set"),
                           ({**LOCAL, "ZA_CORS": "https://app.assure.example"}, "only on a local machine"),
                           ({**LOCAL, FLAG: "true"}, f"{FLAG} must be 0 or 1")):
        r = _start(**extra)
        assert r.returncode != 0 and "Refusing to start" in r.stderr and message in r.stderr, (extra, r.stderr[-600:])
    for extra in (production, {**production, FLAG: "0"}, {"ZA_ENVIRONMENT": "development"}):
        ok = _start(**extra)
        assert ok.returncode == 0 and "PAUSED" not in ok.stderr, (extra, ok.stderr[-600:])
    paused = _start(**LOCAL)
    assert paused.returncode == 0, paused.stderr[-600:]
    assert f"{FLAG}=1: the Super Admin's security-key sign-in and action confirmations are PAUSED" in paused.stderr


# -------------------------------------------------------------------------------------------------- while paused
def test_while_paused_a_super_admin_signs_in_with_the_password_and_reaches_the_platform(client, monkeypatch):
    keyless = super_admin(client, enrol=False)    # password changed, no key yet: the enrolment screen
    keyed = super_admin(client, confirm=False)    # key enrolled, sign-in not confirmed: the confirmation screen
    assert client.get(ORGS, headers=keyless["headers"]).json()["detail"]["error"] == "MFA_ENROLMENT_REQUIRED"
    assert client.get(ORGS, headers=keyed["headers"]).json()["detail"]["error"] == "MFA_REQUIRED"
    _pause(monkeypatch)
    for who, enrolled in ((keyless, False), (keyed, True)):
        body = sign_in(client, who)
        assert body["mfa"] == {"required": False, "verified": False, "enrolled": enrolled, "paused": True}
        assert client.get(ORGS, headers=who["headers"]).status_code == 200
        assert client.get("/api/me", headers=who["headers"]).status_code == 200
        assert client.get("/api/auth/session", headers=who["headers"]).json()["mfa"]["paused"] is True
        status = client.get("/api/auth/step-up", headers=who["headers"]).json()
        assert status["paused"] is True and len(status["credentials"]) == (1 if enrolled else 0)
        # the sign-in record says the key was not asked for
        assert "security-key sign-in confirmation paused" in _audit("auth.login", who["id"])[-1][1]
    # the password is still the password: a wrong one is refused as ever
    r = client.post("/api/auth/login", json={"email": keyed["email"], "password": keyed["pw"] + "x"})
    assert r.status_code == 401
    # nor is a session-less caller let in
    assert client.get(ORGS).status_code == 401


def test_while_paused_platform_writes_need_no_key_but_are_recorded_and_still_authorised(client, root, monkeypatch):
    org = organisation(client, root)  # made with the key, before the pause
    owner = org["admins"][0]
    who = super_admin(client, confirm=False)
    url = f"{ORGS}/{org['tenant_id']}"
    before_confirmed = _audit("auth.step_up_action", who["id"])
    _pause(monkeypatch)
    sign_in(client, who)
    r = client.patch(url, headers=who["headers"], json={"legal_name": "Renamed While Paused Ltd"})
    assert r.status_code == 200, r.text
    assert r.json()["legal_name"] == "Renamed While Paused Ltd"
    recorded = _audit("auth.step_up_action_paused", who["id"])
    assert len(recorded) == 1 and recorded[0][0] == "NOT_CONFIRMED"
    assert f"action organisation.edit on {org['tenant_id']}" in recorded[0][1]
    assert "ZA_DEV_PAUSE_SUPER_ADMIN_MFA" in recorded[0][1] and "body sha256 " in recorded[0][1]
    assert _audit("auth.step_up_action", who["id"]) == before_confirmed, "no key confirmation is claimed"
    # a refused write records nothing as done
    r = client.patch(url, headers=who["headers"], json={"legal_name": "x"})
    assert r.status_code == 422 and len(_audit("auth.step_up_action_paused", who["id"])) == 1
    # permissions are not paused: the organisation's own admin and other platform staff are refused as ever
    r = client.post("/api/auth/login", json={"email": owner["email"], "password": owner["pw"]})
    assert r.json()["mfa"] == {"required": False, "verified": False, "enrolled": None}, "no pause shown to tenant people"
    assert _error(client.patch(url, headers=bearer(r.json()["token"]), json={"legal_name": "Hijacked Ltd"}))[0] == 403
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        a = add_principal(db, tenant_id=None, actor_type="HUMAN", display_name="Analyst",
                          email=f"analyst.pause.{os.urandom(3).hex()}@platform-helpers.example", roles=["CONTENT_ANALYST"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password("Analyst-pass-123")))
        db.commit()
        email = a.email
    r = client.post("/api/auth/login", json={"email": email, "password": "Analyst-pass-123"})
    assert "paused" not in r.json()["mfa"]
    assert _error(client.patch(url, headers=bearer(r.json()["token"]), json={"legal_name": "Hijacked Ltd"}))[0] == 403
    assert client.patch(url, json={"legal_name": "Hijacked Ltd"}).status_code == 401
    assert client.get(url, headers=who["headers"]).json()["legal_name"] == "Renamed While Paused Ltd"


CEREMONIES = (  # every security-key route that issues a challenge or changes a key, code or recovery request
    "/api/auth/webauthn/registration/options", "/api/auth/webauthn/registration", "/api/auth/step-up/options",
    "/api/auth/step-up", "/api/auth/step-up/action-options", "/api/auth/webauthn/credentials/{key}/revocation/options",
    "/api/auth/webauthn/credentials/{key}/revoke", "/api/auth/webauthn/recovery-requests",
    "/api/auth/webauthn/recovery-requests/{request}/approval/options",
    "/api/auth/webauthn/recovery-requests/{request}/approve", "/api/auth/webauthn/recovery-requests/{request}/reject")


def test_every_ceremony_route_is_listed():
    from app.main import ROUTERS
    from app.security import operations
    from app.step_up import PLATFORM_SELF, RECOVERY_APPROVER
    paused_guards = {PLATFORM_SELF, RECOVERY_APPROVER}
    from app.step_up import router
    guarded = sorted(f"/api{r.path}" for r in router.routes  # the router's own paths carry its /auth prefix
                     if any(d.call in paused_guards for d in r.dependant.dependencies))
    assert guarded == sorted(c.replace("{key}", "{key_id}").replace("{request}", "{request_id}") for c in CEREMONIES)
    # the reads stay open; their requirement is still declared (deny by default)
    assert not [op for op in operations(ROUTERS) if op.path.startswith("/api/auth/") and op.requirement is None
                and op.public is None]


def test_while_paused_every_key_ceremony_is_refused_and_no_key_data_changes(client, root, monkeypatch):
    owner = organisation(client, root)["admins"][0]  # made with the key, before the pause
    who = super_admin(client, confirm=False)
    sign_in(client, who)
    r = client.post("/api/auth/webauthn/recovery-requests", headers=who["headers"], json={"reason": "Before the pause"})
    assert r.status_code == 201, r.text  # a recovery request made before the pause, to show it is left alone
    request_id = r.json()["request_id"]
    key_id = client.get("/api/auth/step-up", headers=who["headers"]).json()["credentials"][0]["id"]
    _pause(monkeypatch)
    sign_in(client, who)
    before = _mfa_rows(who["id"])
    assert before["auth_webauthn_credential"] and before["auth_enrolment_code"] and before["auth_recovery_request"]
    for path in CEREMONIES:
        url = path.replace("{key}", key_id).replace("{request}", request_id)
        approver = "recovery-requests/" in url and url.count("/") > 5
        r = client.post(url, headers=(root if approver else who)["headers"], json={})
        assert _error(r) == (409, "MFA_PAUSED"), (url, r.text)
        assert "Security keys are paused in this local development environment" in r.json()["detail"]["message"]
    assert _mfa_rows(who["id"]) == before, "no key, enrolment code, challenge or recovery request changed"
    # authentication and authorisation come first, as ever: no session is 401, a tenant person is refused the route
    assert client.post("/api/auth/webauthn/registration/options", json={}).status_code == 401
    tenant = bearer(client.post("/api/auth/login", json={"email": owner["email"], "password": owner["pw"]}).json()["token"])
    for url in ("/api/auth/step-up/options", "/api/auth/webauthn/registration/options"):
        assert client.post(url, headers=tenant, json={}).status_code == 403, url
    assert _error(client.post(f"/api/auth/webauthn/recovery-requests/{request_id}/reject", headers=tenant,
                              json={"reason": "Not a platform person"}))[0] == 403
    # the reads stay open while paused
    assert client.get("/api/auth/webauthn/recovery-requests", headers=who["headers"]).status_code == 200
    assert _mfa_rows(who["id"]) == before


# ------------------------------------------------------------------------------------ off: as before, and restored
def test_the_flag_does_nothing_outside_local_development(client, root, monkeypatch):
    who = super_admin(client, confirm=False)
    for stage in ("test", "production"):
        monkeypatch.setenv(FLAG, "1")
        monkeypatch.setenv("ZA_ENVIRONMENT", stage)
        body = sign_in(client, who)
        assert body["mfa"] == {"required": True, "verified": False, "enrolled": True}, stage
        assert _error(client.get(ORGS, headers=who["headers"])) == (403, "MFA_REQUIRED"), stage
        assert "paused" not in client.get("/api/auth/step-up", headers=who["headers"]).json()
    monkeypatch.setenv("ZA_ENVIRONMENT", "development")
    monkeypatch.setenv("ZA_CORS", "https://app.assure.example")  # not a local machine
    monkeypatch.setenv("ZA_WEBAUTHN_RP_ID", "assure.example")
    assert sign_in(client, who)["mfa"]["required"] is True


def test_turning_the_pause_off_restores_the_key_flows_and_the_existing_key_still_works(client, root, monkeypatch):
    org = organisation(client, root)
    who = super_admin(client, confirm=False)
    url = f"{ORGS}/{org['tenant_id']}"
    _pause(monkeypatch)
    sign_in(client, who)
    assert client.get(ORGS, headers=who["headers"]).status_code == 200
    _resume(monkeypatch)
    # the very session signed in while paused must now confirm its sign-in with the key before anything else
    assert _error(client.get(ORGS, headers=who["headers"])) == (403, "MFA_REQUIRED")
    assert _error(client.patch(url, headers=who["headers"], json={"legal_name": "Not Yet Ltd"})) == (403, "MFA_REQUIRED")
    r = client.post("/api/auth/password", headers=who["headers"],
                    json={"current_password": who["pw"], "new_password": "Another-Pass-789"})
    assert _error(r) == (403, "MFA_REQUIRED")
    session = client.get("/api/auth/session", headers=who["headers"]).json()["mfa"]
    assert session == {"required": True, "verified": False, "enrolled": True}
    assert "paused" not in client.get("/api/auth/step-up", headers=who["headers"]).json()
    assert confirm_sign_in(client, who).status_code == 200, "the key enrolled before the pause confirms the sign-in"
    assert client.get(ORGS, headers=who["headers"]).status_code == 200
    # each platform write needs its own key confirmation again, and is recorded as confirmed
    assert _error(client.patch(url, headers=who["headers"], json={"legal_name": "Unconfirmed Ltd"}))[1] == "STEP_UP_REQUIRED"
    confirmed = len(_audit("auth.step_up_action", who["id"]))
    r = patch(client, who, url, json={"legal_name": "Confirmed Again Ltd"})  # confirmed with the key, as the browser does
    assert r.status_code == 200, r.text
    assert len(_audit("auth.step_up_action", who["id"])) == confirmed + 1
    # and the ceremonies answer as they did: the enrolment of a further key asks for the existing one
    r = client.post("/api/auth/webauthn/registration/options", headers=who["headers"], json={})
    assert r.status_code == 200 and "authorisation" in r.json()
