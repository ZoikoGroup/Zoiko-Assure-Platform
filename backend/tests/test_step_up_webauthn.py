"""SA5 BE-01 Organisation Admin revocation route and the minimal SA1 BE-07 WebAuthn step-up it needs.

Authority: the project head's instruction of 7 December 2026 to proceed with BE-01 under option (a) of the BE-01
decision request. SA1 BE-01: POST /platform/organisations/{id}/admins/{actor_id}/revoke {reason}; permission
"manage_organisations + step-up"; audit organisation.admin_revoked, role.revoked. SA1 BE-07: "a step-up claim on the
session"; audit auth.mfa_*, auth.step_up. ZA-IAM-001 (Proposed): IAM-REQ-006, IAM-ADR-05 (WebAuthn), §03 (new session ID
after step-up), §05 (short validity; binds principal + session), §20 (no downgrade to a weaker factor).

The authenticator is a software one built here (P-256, "none" attestation), so every check the server makes can be
driven both ways: origin, RP ID, user verification, challenge binding and reuse, signature and signature counter.

Pinned choices awaiting ratification, each so that a decision changes a test, not hidden behaviour: five-minute step-up
validity; HUMAN platform principals only; the step-up replaces the session (same expiry). BE-01 F1 (migration 0017)
replaced "the first enrolment trusts the signed-in session and later ones need a step-up": the first key needs an
operator-issued single-use code and every later key an assertion from an enrolled key; key revocation and recovery are
tested in test_enrolment_security.py.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import struct
from datetime import datetime, timedelta, timezone

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, text

from conftest import H, add_principal
from platform_helpers import SoftKey, organisation, post, proof
from test_account_lifecycle import LAST_ADMIN, _audit, _live, _member, _owner_assignments, _token
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3)
DOMAIN = "step-up.example"
RP_ID, ORIGIN = "assure.test", "https://assure.test"
REVOKE = "/api/platform/organisations/{t}/admins/{a}/revoke"
_n = iter(range(10_000))


@pytest.fixture(autouse=True)
def relying_party(monkeypatch):
    monkeypatch.setenv("ZA_WEBAUTHN_RP_ID", RP_ID)
    monkeypatch.setenv("ZA_WEBAUTHN_ORIGINS", f"{ORIGIN},https://other-allowed.assure.test")


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# ------------------------------------------------------------------------------------------------------------ helpers
def _super_admin(client) -> dict:
    """A Super Admin of its own, signed in with its password only (each test enrols its own keys). Its bootstrap
    password is temporary, so it is changed first (security review D2)."""
    from app.accounts import bootstrap_accounts
    from app.auth import generate_password
    from app.db import AdminSession
    email, pw = f"root.{next(_n)}.{TAG}@{DOMAIN}", generate_password()
    with AdminSession() as db:
        bootstrap_accounts(db, {"ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": email, "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": pw})
    who = {"email": email, "pw": pw}
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200 and r.json()["must_change_password"], r.text
    who.update(id=r.json()["actor"]["actor_id"], headers={"Authorization": f"Bearer {r.json()['token']}"})
    new = generate_password()
    r = client.post("/api/auth/password", headers=who["headers"], json={"current_password": pw, "new_password": new})
    assert r.status_code == 200, r.text
    who["pw"] = new
    return who


@pytest.fixture
def root(client):
    return _super_admin(client)


def _options(client, who, kind: str):
    url = "/api/auth/webauthn/registration/options" if kind == "register" else "/api/auth/step-up/options"
    return client.post(url, headers=who["headers"])


def _code(who: dict, purpose: str = "FIRST_KEY") -> str:
    """A single-use enrolment code for `who`, as the operator command issues it (app/enrolment.py, BE-01 F1)."""
    from app.db import AdminSession
    from app.enrolment import issue_code
    from app.models import Actor
    with AdminSession() as db:
        code, _ = issue_code(db, actor=db.get(Actor, who["id"]), purpose=purpose, issued_by="operator test-suite",
                             reason="Test enrolment")
        db.commit()
    return code


def _enrol(client, who, key: SoftKey | None = None, label: str | None = None, *,
           with_key: SoftKey | None = None) -> SoftKey:
    """Enrol `key`: a first key with a fresh enrolment code, a later one confirmed with `with_key` (enrolled)."""
    key = key or SoftKey()
    extra = {} if with_key else {"enrolment_code": _code(who)}
    o = client.post("/api/auth/webauthn/registration/options", headers=who["headers"], json=extra or None)
    assert o.status_code == 200, o.text
    body = {"challenge_id": o.json()["challenge_id"], "credential": key.create(o.json()), "label": label, **extra}
    if with_key:
        a = o.json()["authorisation"]
        body["authorisation"] = {"challenge_id": a["challenge_id"], "credential": with_key.get(a)}
    r = client.post("/api/auth/webauthn/registration", headers=who["headers"], json=body)
    assert r.status_code == 201, r.text
    return key


def _step_up(client, who, key: SoftKey, **kw):
    """One step-up; on success the caller's headers carry the new session's token."""
    o = _options(client, who, "step-up")
    assert o.status_code == 200, o.text
    r = client.post("/api/auth/step-up", headers=who["headers"],
                    json={"challenge_id": o.json()["challenge_id"], "credential": key.get(o.json(), **kw)})
    if r.status_code == 200:
        who["headers"] = {"Authorization": f"Bearer {r.json()['token']}"}
    return r


def _stepped_up(client) -> tuple[dict, SoftKey]:
    who = _super_admin(client)
    key = _enrol(client, who)
    assert _step_up(client, who, key).status_code == 200
    who["key"] = key
    return who, key


def _org(client, who, admins: int = 1) -> dict:
    """A fresh organisation with enrolled admins (tests/platform_helpers.py), created by `who` (key-confirmed)."""
    return organisation(client, who, admins=admins)


def _session_of(headers: dict):
    from app.auth import token_hash
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return db.execute(select(AuthSession).where(
            AuthSession.token_hash == token_hash(headers["Authorization"][7:]))).scalars().one()


def _keys(actor_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuthWebauthnCredential
    with AdminSession() as db:
        return db.execute(select(AuthWebauthnCredential).where(AuthWebauthnCredential.actor_id == actor_id)
                          .order_by(AuthWebauthnCredential.created_at)).scalars().all()


def _failures(actor_id: str, action: str) -> list[str]:
    """The reason classes of `action` failure records about `actor_id` (each record also names the session)."""
    rows = _actions(actor_id, action)
    assert all(r and "; session " in r for _, r in rows), rows
    return [r.split(";")[0] for _, r in rows]


def _actions(actor_id: str, prefix: str) -> list[tuple[str, str | None]]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.action, AuditEvent.reason).where(
            AuditEvent.object_id == actor_id, AuditEvent.action.like(prefix + "%")).order_by(AuditEvent.record_seq))]


def _age_step_up(headers: dict, seconds: int) -> None:
    """Move the session's step-up `seconds` into the past (test-only, through the migrator path)."""
    from app.db import AdminSession
    from app.models import AuthSession
    sid = _session_of(headers).session_id
    with AdminSession() as db:
        s = db.get(AuthSession, sid)
        s.step_up_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        db.commit()


def _revoke(client, who, org, pid, reason="Left the company", **body):
    """The revocation, confirmed with `who`'s key for exactly this admin."""
    return post(client, who, REVOKE.format(t=org["tenant_id"], a=pid), json={"reason": reason, **body})


# ================================================================================== enrolment and step-up (both engines)
def test_enrolment_and_step_up_replace_the_session_and_are_audited(client, root):
    before = _session_of(root["headers"])
    st = client.get("/api/auth/step-up", headers=root["headers"]).json()
    assert (st["credentials"], st["fresh"], st["available"], st["max_age_seconds"]) == ([], False, True, 300)
    key = _enrol(client, root, label="YubiKey 5C")
    [row] = _keys(root["id"])
    assert (row.label, row.sign_count, row.revoked_at) == ("YubiKey 5C", 0, None)
    assert client.get("/api/auth/step-up", headers=root["headers"]).json()["fresh"] is False  # enrolment is not a step-up
    old = dict(root["headers"])
    r = _step_up(client, root, key)
    assert r.status_code == 200, r.text
    after = _session_of(root["headers"])
    assert after.session_id != before.session_id and after.step_up_at is not None  # IAM §03: a new session ID
    assert after.expires_at == before.expires_at and r.json()["max_age_seconds"] == 300  # never extends the session
    assert client.get("/api/auth/session", headers=old).status_code == 401  # the old token stops at once
    st = client.get("/api/auth/step-up", headers=root["headers"]).json()
    assert st["fresh"] is True and [k["label"] for k in st["credentials"]] == ["YubiKey 5C"]
    assert _keys(root["id"])[0].sign_count == 1 and _keys(root["id"])[0].last_used_at is not None
    assert [a for a, _ in _actions(root["id"], "auth.")] == ["auth.login", "auth.password_changed",
                                                            "auth.enrolment_code_issued", "auth.mfa_enrolled",
                                                            "auth.step_up"]
    assert _actions(root["id"], "auth.step_up")[0][1] == (f"credential {row.id}; session {before.session_id} replaced "
                                                          f"by {after.session_id}")


def test_the_step_up_answer_carries_the_new_token_and_is_never_cached(client, root):
    """The step-up answer hands over the replacement session's bearer token: Cache-Control no-store, as the recovery
    code's answer; the status read, which carries no token, is not marked this way."""
    key = _enrol(client, root)
    r = _step_up(client, root, key)
    assert r.status_code == 200 and r.json()["token"]
    assert r.headers.get("cache-control") == "no-store"
    assert not any(r.json()["token"] in v for v in r.headers.values())
    status = client.get("/api/auth/step-up", headers=root["headers"])
    assert status.status_code == 200 and "token" not in status.json()
    assert status.headers.get("cache-control") != "no-store"


def test_step_up_without_an_enrolled_key_is_refused_and_writes_nothing(client, root):
    before = db_fingerprint()
    r = _options(client, root, "step-up")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "MFA_NOT_ENROLLED")
    assert db_fingerprint() == before


@pytest.mark.parametrize("fault", ["origin", "rp_id", "no_user_verification", "other_key_signed", "challenge",
                                   "counter_not_advanced", "unknown_credential"])
def test_a_bad_assertion_is_refused_audited_and_leaves_the_session_as_it_was(client, fault):
    who = _super_admin(client)
    key = _enrol(client, who)
    if fault == "counter_not_advanced":
        assert _step_up(client, who, key).status_code == 200  # the stored counter is now 1
    session, keys_before = _session_of(who["headers"]), [(k.sign_count, k.last_used_at) for k in _keys(who["id"])]
    kw = {"origin": {"origin": "https://evil.example"}, "rp_id": {"rp_id": "evil.example"},
          "no_user_verification": {"uv": False}, "other_key_signed": {"signer": ec.generate_private_key(ec.SECP256R1())},
          "challenge": {"challenge": _b64(os.urandom(64))}, "counter_not_advanced": {"advance": 0}}.get(fault, {})
    if fault == "unknown_credential":
        key = SoftKey()
    r = _step_up(client, who, key, **kw)
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "STEP_UP_FAILED"), r.text
    assert _session_of(who["headers"]).session_id == session.session_id  # not replaced
    assert _session_of(who["headers"]).step_up_at == session.step_up_at
    assert [(k.sign_count, k.last_used_at) for k in _keys(who["id"])] == keys_before
    reason = "UNKNOWN_CREDENTIAL" if fault == "unknown_credential" else "INVALID_ASSERTION"
    assert _failures(who["id"], "auth.step_up_failed")[-1] == reason


def test_a_challenge_is_answered_once_by_the_session_and_principal_it_was_issued_to(client, monkeypatch):
    import app.step_up as su
    who = _super_admin(client)
    key = _enrol(client, who)
    o = _options(client, who, "step-up").json()
    assertion = key.get(o)

    def answer(headers, challenge_id, credential):
        r = client.post("/api/auth/step-up", headers=headers, json={"challenge_id": challenge_id,
                                                                     "credential": credential})
        assert (r.status_code, r.json()["detail"]["error"]) == (400, "STEP_UP_FAILED"), r.text
    # another session of the same principal, and another principal, cannot answer it
    other, _ = _stepped_up(client)
    for headers in (_token(client, who), other["headers"]):
        answer(headers, o["challenge_id"], assertion)
    # a failed answer spends it: the right answer afterwards is refused too
    answer(who["headers"], o["challenge_id"], key.get(o, signer=ec.generate_private_key(ec.SECP256R1())))
    answer(who["headers"], o["challenge_id"], assertion)
    # expired
    monkeypatch.setattr(su, "CHALLENGE_SECONDS", -1)
    r = _step_up(client, who, key)
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "STEP_UP_FAILED")
    monkeypatch.setattr(su, "CHALLENGE_SECONDS", 120)
    assert _step_up(client, who, key).status_code == 200
    # a registration challenge is not a step-up challenge
    reg = _options(client, who, "register").json()
    answer(who["headers"], reg["challenge_id"], key.get({"public_key": {**reg["public_key"], "rpId": RP_ID}}))
    reasons = _failures(who["id"], "auth.step_up_failed")
    assert reasons == ["UNKNOWN_CHALLENGE", "INVALID_ASSERTION", "CHALLENGE_ALREADY_USED", "CHALLENGE_EXPIRED",
                       "UNKNOWN_CHALLENGE"]
    assert _failures(other["id"], "auth.step_up_failed") == ["UNKNOWN_CHALLENGE"]


@pytest.mark.parametrize("fault", ["origin", "rp_id", "no_user_verification", "challenge"])
def test_a_bad_registration_is_refused_and_enrols_nothing(client, root, fault):
    code = _code(root)
    o = client.post("/api/auth/webauthn/registration/options", headers=root["headers"],
                    json={"enrolment_code": code}).json()
    kw = {"origin": {"origin": "https://evil.example"}, "rp_id": {"rp_id": "evil.example"},
          "no_user_verification": {"uv": False}, "challenge": {"challenge": _b64(os.urandom(64))}}[fault]
    r = client.post("/api/auth/webauthn/registration", headers=root["headers"],
                    json={"challenge_id": o["challenge_id"], "credential": SoftKey().create(o, **kw),
                          "enrolment_code": code})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "ENROLMENT_FAILED")
    assert _keys(root["id"]) == []
    assert _failures(root["id"], "auth.mfa_enrolment_failed") == ["INVALID_ATTESTATION"]
    _enrol(client, root)  # a failed registration does not spend the code's owner's chance: a new code works


def test_another_key_needs_an_enrolled_one_not_a_step_up_and_a_key_registers_once(client, root):
    first = _enrol(client, root)
    assert _step_up(client, root, first).status_code == 200  # a fresh step-up no longer adds a key by itself (F1, D2)
    o = _options(client, root, "register").json()
    r = client.post("/api/auth/webauthn/registration", headers=root["headers"],
                    json={"challenge_id": o["challenge_id"], "credential": SoftKey().create(o)})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "KEY_AUTHORISATION_REQUIRED")
    _enrol(client, root, label="backup", with_key=first)
    assert [k.label for k in _keys(root["id"])] == [None, "backup"]
    o = _options(client, root, "register").json()  # the same authenticator again
    assert [c["id"] for c in o["public_key"]["excludeCredentials"]] == [_b64(first.cred_id), _keys(root["id"])[1]
                                                                        .credential_id]
    a = o["authorisation"]
    r = client.post("/api/auth/webauthn/registration", headers=root["headers"],
                    json={"challenge_id": o["challenge_id"], "credential": first.create(o),
                          "authorisation": {"challenge_id": a["challenge_id"], "credential": first.get(a)}})
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "CREDENTIAL_ALREADY_REGISTERED")
    # and no other principal can claim it
    other = _super_admin(client)
    code = _code(other)
    o = client.post("/api/auth/webauthn/registration/options", headers=other["headers"],
                    json={"enrolment_code": code}).json()
    r = client.post("/api/auth/webauthn/registration", headers=other["headers"],
                    json={"challenge_id": o["challenge_id"], "credential": first.create(o), "enrolment_code": code})
    assert r.status_code == 409 and _keys(other["id"]) == []


def test_only_signed_in_human_platform_principals_enrol_or_step_up(client, root):
    org = _org(client, _stepped_up(client)[0])
    tenant_headers = _token(client, _member(org["tenant_id"], ["TENANT_OWNER"], password="Tenant-pass-123"))
    analyst = _member(None, ["CONTENT_ANALYST"], password="Analyst-pass-123")
    for path in ("/api/auth/webauthn/registration/options", "/api/auth/step-up/options"):
        r = client.post(path, headers=tenant_headers)
        assert r.status_code == 403 and r.json()["detail"].startswith("This is a Zoiko platform function")
        r = client.post(path, headers=H(root["id"]))  # development identity header: no session to bind to
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "SESSION_REQUIRED")
        assert client.post(path).status_code == 401
    st = client.get("/api/auth/step-up", headers=tenant_headers).json()
    assert (st["available"], st["credentials"], st["fresh"]) == (False, [], False)
    # any HUMAN platform principal may hold a key, whatever its role (SA1 BE-07: "MFA for platform principals")
    _enrol(client, {"id": analyst["id"], "headers": _token(client, analyst)})


# ============================================================================================= BE-01 route (both engines)
def test_the_revocation_route_needs_a_confirmation_of_this_revocation_and_a_refusal_writes_nothing(client):
    """Since migration 0020 a fresh session step-up is not enough: the revocation needs a WebAuthn confirmation of
    revoking this very admin (security review D2). Confirmations themselves: test_platform_admin_security.py."""
    who, _ = _stepped_up(client)
    org = _org(client, who, admins=2)
    a, b = (x["id"] for x in org["admins"])
    wrong = proof(client, who, "organisation.revoke_admin", a, json={"reason": "Left"})  # of revoking the other admin
    before, refused = db_fingerprint(), denials(who["id"])
    r = client.post(REVOKE.format(t=org["tenant_id"], a=b), headers=who["headers"], json={"reason": "Left"})
    assert r.json()["detail"] == {"error": "STEP_UP_REQUIRED", "action": "organisation.revoke_admin", "subject_id": b,
                                  "message": r.json()["detail"]["message"]}  # a fresh step-up, but no confirmation
    r = client.post(REVOKE.format(t=org["tenant_id"], a=b), headers=H(who["id"]), json={"reason": "Left"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_REQUIRED")  # no session, so no confirmation
    assert db_fingerprint() == before and denials(who["id"]) == refused + 2
    r = client.post(REVOKE.format(t=org["tenant_id"], a=b), headers={**who["headers"], "X-Step-Up": wrong},
                    json={"reason": "Left"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED")
    assert _failures(who["id"], "auth.step_up_failed")[-1] == "WRONG_ACTION"
    assert [x.status for x in _owner_assignments(b)] == ["ACTIVE"]


def test_revocation_after_step_up_closes_the_role_ends_sessions_and_returns_the_organisation(client):
    who, _ = _stepped_up(client)
    org = _org(client, who, admins=2)
    a, b = org["admins"]
    tok = _token(client, b)
    r = _revoke(client, who, org, b["id"], "  Left the company  ")
    assert r.status_code == 200, r.text
    body = r.json()
    [assignment] = _owner_assignments(b["id"])
    assert body["revocation"] == {"principal_id": b["id"], "revoked_assignments": [assignment.assignment_id],
                                  "sessions_revoked": 1}
    assert body["tenant_id"] == org["tenant_id"] and [x["actor_id"] for x in body["admins"]] == [a["id"]]
    assert body["admin_events"][0]["action"] == "organisation.admin_revoked"
    assert (assignment.status, assignment.revoke_reason) == ("REVOKED", "Left the company")
    assert client.get("/api/auth/session", headers=tok).status_code == 401 and _live(b["id"]) == 0
    [(actor, tenant, prior, new, reason)] = _audit("organisation.admin_revoked", b["id"])
    assert (actor, tenant, prior, new, reason) == (who["id"], org["tenant_id"], "TENANT_OWNER", "REVOKED",
                                                   f"Left the company (1 session(s) revoked); session "
                                                   f"{_session_of(who['headers']).session_id}")  # F1 D5
    assert len(_audit("role.revoked", assignment.assignment_id)) == 1
    # the same request again: nothing left to revoke
    assert _revoke(client, who, org, b["id"]).status_code == 404


@pytest.mark.parametrize("body", [{"reason": ""}, {"reason": "  "}, {"reason": "ab"}, {"reason": "x" * 501},
                                  {"reason": "Left the company", "extra": 1}, {}])
def test_revocation_route_validates_its_body(client, body):
    who, _ = _stepped_up(client)
    org = _org(client, who, admins=2)
    x = proof(client, who, "organisation.revoke_admin", org["admins"][1]["id"], json=body)
    before = db_fingerprint()
    r = client.post(REVOKE.format(t=org["tenant_id"], a=org["admins"][1]["id"]),
                    headers={**who["headers"], "X-Step-Up": x}, json=body)
    assert r.status_code == 422 and db_fingerprint() == before


def test_revocation_route_keeps_an_admin_and_masks_what_it_cannot_reach(client):
    who, _ = _stepped_up(client)
    org, other = _org(client, who), _org(client, who, admins=2)
    only = org["admins"][0]["id"]
    member = _member(org["tenant_id"], ["CONTROL_OWNER"])

    def confirmed(pid):
        return {**who["headers"], "X-Step-Up": proof(client, who, "organisation.revoke_admin", pid,
                                                     json={"reason": "Left the company"})}
    cases = [(tenant, pid, confirmed(pid)) for tenant, pid in (
        (other["tenant_id"], only), (org["tenant_id"], member["id"]), (org["tenant_id"], "nobody"))]
    h_only, h_unknown = confirmed(only), confirmed(only)
    before = db_fingerprint()
    r = client.post(REVOKE.format(t=org["tenant_id"], a=only), headers=h_only, json={"reason": "Left the company"})
    assert (r.status_code, r.json()["detail"]) == (409, LAST_ADMIN)
    for tenant, pid, headers in cases:
        r = client.post(REVOKE.format(t=tenant, a=pid), headers=headers, json={"reason": "Left the company"})
        assert (r.status_code, r.json()["detail"]) == (404, "Organisation Admin not found")
    r = client.post(REVOKE.format(t="no-such-organisation", a=only), headers=h_unknown,
                    json={"reason": "Left the company"})
    assert (r.status_code, r.json()["detail"]) == (404, "Organisation not found")
    assert db_fingerprint() == before


def test_no_other_principal_reaches_the_revocation_and_none_is_told_about_step_up(client):
    who, _ = _stepped_up(client)
    org = _org(client, who, admins=2)
    b = org["admins"][1]["id"]
    analyst = _member(None, ["CONTENT_ANALYST"], password="Analyst-pass-123")
    analyst_headers = {"id": analyst["id"], "headers": _token(client, analyst)}
    key = _enrol(client, analyst_headers)
    assert _step_up(client, analyst_headers, key).status_code == 200  # stepped up, but holds no manage_organisations
    owner = _member(org["tenant_id"], ["TENANT_OWNER"], password="Tenant-pass-123")
    plain = _member(None, ["CONTENT_ANALYST"], password="Analyst-pass-123")  # no step-up either
    callers = {"org admin": _token(client, owner), "stepped-up analyst": analyst_headers["headers"],
               "analyst": _token(client, plain), "agent": H("actor-agent")}
    x = proof(client, who, "organisation.revoke_admin", b, json={"reason": "Left the company"})  # helps nobody else
    before = db_fingerprint()
    for name, headers in callers.items():
        r = client.post(REVOKE.format(t=org["tenant_id"], a=b), headers={**headers, "X-Step-Up": x},
                        json={"reason": "Left the company"})
        assert r.status_code == 403 and isinstance(r.json()["detail"], str), name  # never STEP_UP_REQUIRED
        assert "lacks permission" in r.json()["detail"] or name in ("org admin", "agent"), (name, r.json())
    assert client.post(REVOKE.format(t=org["tenant_id"], a=b), json={"reason": "Left"}).status_code == 401
    assert db_fingerprint() == before and [x.status for x in _owner_assignments(b)] == ["ACTIVE"]


def test_the_replaced_token_cannot_be_used_for_the_revocation(client):
    who, key = _stepped_up(client)
    org = _org(client, who, admins=2)
    old = dict(who["headers"])
    x = proof(client, who, "organisation.revoke_admin", org["admins"][1]["id"])
    assert _step_up(client, who, key).status_code == 200  # the session is replaced again
    r = client.post(REVOKE.format(t=org["tenant_id"], a=org["admins"][1]["id"]), headers={**old, "X-Step-Up": x},
                    json={"reason": "Left the company"})
    assert r.status_code == 401 and [x.status for x in _owner_assignments(org["admins"][1]["id"])] == ["ACTIVE"]
    # nor does the old session's confirmation work with the new token
    r = client.post(REVOKE.format(t=org["tenant_id"], a=org["admins"][1]["id"]),
                    headers={**who["headers"], "X-Step-Up": x}, json={"reason": "Left the company"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED")


def test_the_route_and_the_operation_registry_declare_the_step_up():
    from app.main import ROUTERS
    from app.security import operations
    ops = {(o.method, o.path): o for o in operations(ROUTERS)}
    op = ops[("POST", "/api/platform/organisations/{tenant_id}/admins/{actor_id}/revoke")]
    assert op.operation_id == "platform.revoke_organisation_admin"
    assert (op.requirement.permissions, op.requirement.human, op.requirement.platform, op.requirement.step_up,
            op.requirement.step_up_action, op.requirement.step_up_subject) == (
        ("manage_organisations",), True, True, True, "organisation.revoke_admin", "actor_id")
    # Since migration 0020 every Super Admin write needs a confirmation (test_platform_admin_security.py lists them).
    stepped = {k for k, o in ops.items() if o.requirement is not None and o.requirement.step_up}
    assert ("POST", "/api/platform/organisations/{tenant_id}/admins/{actor_id}/revoke") in stepped
    assert all(p.startswith("/api/platform/") and m == "POST" or m == "PATCH" for m, p in stepped)
    for path in ("/api/auth/webauthn/registration/options", "/api/auth/webauthn/registration",
                 "/api/auth/step-up/options", "/api/auth/step-up", "/api/auth/step-up/action-options"):
        r = ops[("POST", path)].requirement
        assert (r.self_service, r.human, r.platform) == (True, True, True), path
    assert ops[("GET", "/api/auth/step-up")].requirement.self_service


# ============================================================================================ PostgreSQL: the 0016 tables
def test_the_webauthn_tables_are_reachable_only_under_the_auth_capability_and_keys_cannot_be_rewritten(client, pg):
    from sqlalchemy.exc import ProgrammingError
    from app.db import engine
    from conftest import stamp
    who = _super_admin(client)
    _enrol(client, who)
    [row] = _keys(who["id"])
    with engine.connect() as c:
        tx = c.begin()
        stamp(c, None, actor=who["id"])  # the principal itself, without the capability
        for t in ("auth_webauthn_credential", "auth_webauthn_challenge"):
            assert c.execute(text(f"SELECT count(*) FROM {t}")).scalar() == 0, t
        tx.rollback()
        tx = c.begin()
        stamp(c, None, actor=who["id"], flags=("auth",))
        assert c.execute(text("SELECT count(*) FROM auth_webauthn_credential WHERE id = :i"), {"i": row.id}).scalar() == 1
        c.execute(text("UPDATE auth_webauthn_credential SET sign_count = 7, last_used_at = now(), revoked_at = now() "
                       "WHERE id = :i"), {"i": row.id})  # granted columns only (revoked_at: migration 0017)
        tx.rollback()
        for sql in ("UPDATE auth_webauthn_credential SET public_key = '\\x00' WHERE id = :i",
                    "UPDATE auth_webauthn_credential SET actor_id = 'someone-else' WHERE id = :i",
                    "UPDATE auth_webauthn_credential SET credential_id = 'another' WHERE id = :i",
                    "DELETE FROM auth_webauthn_credential WHERE id = :i"):
            tx = c.begin()
            stamp(c, None, actor=who["id"], flags=("auth",))
            with pytest.raises(ProgrammingError, match="permission denied"):
                c.execute(text(sql), {"i": row.id})
            tx.rollback()
        assert not c.execute(text("SELECT has_table_privilege('assure_app_ro', 'auth_webauthn_credential', 'SELECT') "
                                  "OR has_table_privilege('assure_app_ro', 'auth_webauthn_challenge', 'SELECT')")).scalar()
