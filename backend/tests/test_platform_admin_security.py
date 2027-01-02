"""Security review D1 and D2 (migration 0020): secure Organisation Admin appointment and Super Admin authentication.

D1 "a Super Admin can appoint an administrator to any organisation and receives that administrator's initial
password": no administrator password is ever generated for, or returned to, anyone; the appointee is emailed a
single-use, expiring enrolment link (only its SHA-256 stored); each appointment needs a WebAuthn confirmation; an
appointment to an organisation that already has an active Organisation Admin is a request that only a second,
independent Super Admin can approve; the organisation's active admins are notified; the audit trail names the
initiator, the approver, the organisation and the outcome.

D2 "Super Admin sign-in uses a password only; step-up is required on 1 of 12 Super Admin operations": a Super Admin's
password-only session reaches nothing but setting up and making its security-key confirmation; every platform write
needs a WebAuthn confirmation of exactly that action on exactly that target, bound to the session and single-use and
expiring; a bootstrap password must be changed and a key enrolled before anything else.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from conftest import H, add_principal
from platform_helpers import (SoftKey, action_options, appoint, bearer, body_text, bootstrap_super_admin,
                              confirm_sign_in, enrol_admin, enrol_key, enrolment_link_token, organisation, post, proof,
                              proof_header, requirement, second_super_admin, sign_in, super_admin)
from test_authorization import db_fingerprint, denials

ORGS = "/api/platform/organisations"


@pytest.fixture(scope="module")
def root(client):
    return super_admin(client)


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _addr(tag: str = "") -> str:
    import secrets
    return f"appointee.{tag}{secrets.token_hex(4)}@d1-d2.example"


def _keys_named_password(obj, path="") -> list[str]:
    """Every key anywhere in a JSON document that names a password."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if "password" in k.lower():
                out.append(f"{path}.{k}")
            out += _keys_named_password(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _keys_named_password(v, f"{path}[{i}]")
    return out


def _credential(actor_id: str):
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        return db.get(AuthCredential, actor_id)


def _audit(action: str, tenant_id: str | None = None) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        q = select(AuditEvent).where(AuditEvent.action == action)
        if tenant_id:
            q = q.where(AuditEvent.tenant_id == tenant_id)
        return [(e.actor_id, e.tenant_id, e.object_id, e.prior_state, e.new_state, e.reason)
                for e in db.execute(q.order_by(AuditEvent.record_seq)).scalars()]


def _mail(to: str, kind: str) -> list:
    from app.mailer import outbox_sent
    return [m for m in outbox_sent if m.to == to.lower() and m.kind == kind]


def _session_id(headers: dict) -> str:
    from app.auth import token_hash
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return db.execute(select(AuthSession.session_id).where(
            AuthSession.token_hash == token_hash(headers["Authorization"][7:]))).scalar_one()


def _step_up_failures(actor_id: str) -> list[str]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [r.split(";")[0] for (r,) in db.execute(select(AuditEvent.reason).where(
            AuditEvent.object_id == actor_id, AuditEvent.action == "auth.step_up_failed")
            .order_by(AuditEvent.record_seq))]


def _suspend_and_strip(client, root, org) -> None:
    """Leave `org` with no active Organisation Admin: suspend it, then deactivate its only admin."""
    tid, admin = org["tenant_id"], org["admins"][0]["id"]
    assert post(client, root, f"{ORGS}/{tid}/status", json={"status": "SUSPENDED", "reason": "Test"}).status_code == 200
    assert post(client, root, f"/api/platform/principals/{admin}/deactivate",
                json={"reason": "Left the company"}).status_code == 200


# =========================================================================== D1: no administrator password, anywhere
def test_creating_an_organisation_returns_no_password_and_emails_a_single_use_link(client, root):
    email = _addr("create.")
    r = post(client, root, ORGS, json={"legal_name": "D1 Create Ltd", "entity": {"legal_name": "D1 Create Ltd",
                                                                                  "country": "GB"},
                                       "admin": {"display_name": "First Admin", "email": email}})
    assert r.status_code == 201, r.text
    body = r.json()
    assert _keys_named_password(body) == [] and r.headers["cache-control"] == "no-store"
    assert set(body["admin_enrolment"]) == {"email", "status", "expires_at"}
    assert (body["admin_enrolment"]["email"], body["admin_enrolment"]["status"]) == (email, "LINK_SENT")
    admin = body["admins"][0]["actor_id"]
    assert _credential(admin) is None  # nobody has a password for the account until its holder chooses one
    token = enrolment_link_token(email)
    assert token and token not in r.text
    # the token is held only as its SHA-256, names the account, is single-use and expires in 72 hours
    from app.db import AdminSession
    from app.models import AuthToken
    with AdminSession() as db:
        [row] = db.execute(select(AuthToken).where(AuthToken.actor_id == admin,
                                                   AuthToken.purpose == "ADMIN_ENROLMENT")).scalars().all()
        assert row.token_hash == hashlib.sha256(token.encode()).hexdigest() and row.used_at is None
        assert timedelta(hours=71, minutes=59) < row.expires_at - row.created_at <= timedelta(hours=72)
        stored = " ".join(str(v) for v in db.execute(text("SELECT * FROM auth_token WHERE actor_id = :a"),
                                                       {"a": admin}).one())
        assert token not in stored
    # the account cannot sign in before enrolment, whatever password is tried
    assert client.post("/api/auth/login", json={"email": email, "password": "Guess-Password-1"}).status_code == 401
    pw = enrol_admin(client, email)
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200 and r.json()["must_change_password"] is False
    [(actor, tenant, _, _, new, reason)] = _audit("auth.admin_enrolment_completed", body["tenant_id"])
    assert (actor, tenant, new) == (admin, body["tenant_id"], "PASSWORD_SET")
    # no password or token appears in any audit record
    for rows in (_audit("organisation.admin_appointed", body["tenant_id"]),
                 _audit("auth.admin_enrolment_completed", body["tenant_id"])):
        assert all(pw not in str(x) and token not in str(x) for x in rows)


def test_an_enrolment_link_works_once_and_not_after_it_expires(client, root):
    org = organisation(client, root)
    tid = org["tenant_id"]
    _suspend_and_strip(client, root, org)
    email = _addr("expiry.")
    r = appoint(client, root, tid, email)  # no active admin: takes effect at once
    assert r.status_code == 201, r.text
    token = enrolment_link_token(email)
    from app import ratelimit
    ratelimit.reset()
    # not while the organisation is suspended (its people cannot sign in); the link stays usable for later
    r = client.post("/api/auth/admin-enrolment/confirm", json={"token": token, "new_password": "Chosen-Pass-123"})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "TOKEN_INVALID")
    assert post(client, root, f"{ORGS}/{tid}/status", json={"status": "ACTIVE", "reason": "New admin"}).status_code == 200
    ok = client.post("/api/auth/admin-enrolment/confirm", json={"token": token, "new_password": "Chosen-Pass-123"})
    assert ok.status_code == 200, ok.text
    again = client.post("/api/auth/admin-enrolment/confirm", json={"token": token, "new_password": "Other-Pass-456"})
    assert (again.status_code, again.json()["detail"]["error"]) == (400, "TOKEN_INVALID")
    # an expired link
    email2 = _addr("expired.")
    assert appoint(client, root, tid, email2).status_code == 200  # now independently approved
    token2 = enrolment_link_token(email2)
    from app.db import AdminSession
    from app.models import AuthToken
    with AdminSession() as db:
        row = db.execute(select(AuthToken).where(AuthToken.token_hash == hashlib.sha256(token2.encode()).hexdigest())
                         ).scalar_one()
        row.created_at = datetime.now(timezone.utc) - timedelta(hours=73)  # CHECK: expires after creation
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    r = client.post("/api/auth/admin-enrolment/confirm", json={"token": token2, "new_password": "Chosen-Pass-123"})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "TOKEN_INVALID")
    # weak passwords are refused without spending a live link; an unknown token is the same TOKEN_INVALID
    email3 = _addr("weak.")
    assert appoint(client, root, tid, email3).status_code == 200
    token3 = enrolment_link_token(email3)
    r = client.post("/api/auth/admin-enrolment/confirm", json={"token": token3, "new_password": "short"})
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "WEAK_PASSWORD")
    assert client.post("/api/auth/admin-enrolment/confirm",
                       json={"token": "x" * 43, "new_password": "Chosen-Pass-123"}).status_code == 400
    assert enrol_admin(client, email3)


def test_appointing_to_an_organisation_with_an_active_admin_needs_an_independent_second_approval(client, root):
    org = organisation(client, root)
    tid, owner = org["tenant_id"], org["admins"][0]
    email = _addr("dual.")
    r = post(client, root, f"{ORGS}/{tid}/admins", json={"display_name": "Proposed Admin", "email": email})
    assert r.status_code == 202, r.text
    appt = r.json()["appointment"]
    assert (appt["status"], appt["email"], appt["requested_by"]) == ("PENDING", email, root["id"])
    assert _keys_named_password(r.json()) == [] and email not in {a["email"] for a in r.json()["admins"]}
    assert enrolment_link_token(email) is None  # nothing is sent to the appointee yet, and no account exists
    # the requester cannot approve it, whatever it presents; nothing is created
    url = f"{ORGS}/{tid}/admin-appointments/{appt['appointment_id']}"
    x = proof(client, root, "organisation.approve_admin_appointment", appt["appointment_id"],
              json={"reason": "Self approval"})
    before = db_fingerprint()
    r = client.post(f"{url}/approve", headers={**root["headers"], "X-Step-Up": x}, json={"reason": "Self approval"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "SELF_APPROVAL_FORBIDDEN")
    assert db_fingerprint() == before
    # a second, independent Super Admin approves it: the account is created without a password and the link is emailed
    approver = second_super_admin(client)
    r = post(client, approver, f"{url}/approve", json={"reason": "Confirmed with the customer by phone"})
    assert r.status_code == 200, r.text
    assert _keys_named_password(r.json()) == [] and r.json()["appointment"]["status"] == "APPROVED"
    new_admin = next(a["actor_id"] for a in r.json()["admins"] if a["email"] == email)
    assert r.json()["appointment"]["actor_id"] == new_admin and _credential(new_admin) is None
    assert enrolment_link_token(email)
    # decided once
    r = post(client, approver, f"{url}/reject", json={"reason": "Too late"})
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "APPOINTMENT_DECIDED")
    # the audit trail names the initiator, the approver, the organisation and the outcome
    [(a_actor, a_tenant, a_obj, _, a_new, a_reason)] = _audit("organisation.admin_appointment_requested", tid)
    assert (a_actor, a_tenant, a_obj, a_new) == (root["id"], tid, appt["appointment_id"], "PENDING")
    [(b_actor, b_tenant, b_obj, b_prior, b_new, b_reason)] = _audit("organisation.admin_appointment_approved", tid)
    assert (b_actor, b_tenant, b_obj, b_prior, b_new) == (approver["id"], tid, appt["appointment_id"], "PENDING",
                                                          "APPROVED")
    assert f"initiated by {root['id']}" in b_reason and f"approved by {approver['id']}" in b_reason
    assert "1 active Organisation Admin(s) notified" in b_reason
    appointed = [x for x in _audit("organisation.admin_appointed", tid) if x[2] == new_admin]
    assert len(appointed) == 1 and appointed[0][0] == approver["id"]
    assert f"initiated by {root['id']}" in appointed[0][5] and f"approved by {approver['id']}" in appointed[0][5]
    # the database itself refuses a self-decided request (CHECK ck_org_admin_appointment_independent)
    from sqlalchemy.exc import IntegrityError
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        row = db.get(AdminAppointment, appt["appointment_id"])
        row.decided_by = row.requested_by
        with pytest.raises(IntegrityError):
            db.commit()


def test_existing_owners_are_notified_of_each_step_and_a_rejection_creates_nothing(client, root):
    org = organisation(client, root, admins=2)
    tid = org["tenant_id"]
    owners = [a["email"] for a in org["admins"]]
    seen = {o: len(_mail(o, "admin_appointment_requested")) for o in owners}
    email = _addr("notify.")
    r = post(client, root, f"{ORGS}/{tid}/admins", json={"display_name": "Proposed Admin", "email": email})
    assert r.status_code == 202, r.text
    for o in owners:
        assert len(_mail(o, "admin_appointment_requested")) == seen[o] + 1, o
        assert email in _mail(o, "admin_appointment_requested")[-1].text
    appt = r.json()["appointment"]["appointment_id"]
    r = post(client, second_super_admin(client), f"{ORGS}/{tid}/admin-appointments/{appt}/reject",
             json={"reason": "Not requested by the customer"})
    assert r.status_code == 200 and r.json()["appointment"]["status"] == "REJECTED", r.text
    for o in owners:
        assert email in _mail(o, "admin_appointment_rejected")[-1].text
    assert enrolment_link_token(email) is None and email not in {a["email"] for a in r.json()["admins"]}
    [(actor, _, _, prior, new, reason)] = _audit("organisation.admin_appointment_rejected", tid)
    assert (actor, prior, new) == (second_super_admin(client)["id"], "PENDING", "REJECTED")
    assert f"initiated by {root['id']}" in reason
    # an approval tells them too
    email2 = _addr("notify2.")
    assert appoint(client, root, tid, email2).status_code == 200
    for o in owners:
        assert email2 in _mail(o, "admin_appointment_appointed")[-1].text


def test_an_expired_or_duplicate_request_is_refused(client, root):
    org = organisation(client, root)
    tid = org["tenant_id"]
    email = _addr("dup.")
    r = post(client, root, f"{ORGS}/{tid}/admins", json={"display_name": "Proposed Admin", "email": email})
    assert r.status_code == 202
    r2 = post(client, root, f"{ORGS}/{tid}/admins", json={"display_name": "Proposed Admin", "email": email})
    assert (r2.status_code, r2.json()["detail"]["error"]) == (409, "APPOINTMENT_ALREADY_PENDING")
    appt = r.json()["appointment"]["appointment_id"]
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        row = db.get(AdminAppointment, appt)
        row.requested_at = datetime.now(timezone.utc) - timedelta(hours=80)
        row.expires_at = datetime.now(timezone.utc) - timedelta(hours=8)
        db.commit()
    r = post(client, second_super_admin(client), f"{ORGS}/{tid}/admin-appointments/{appt}/approve",
             json={"reason": "Too late"})
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "APPOINTMENT_EXPIRED")
    detail = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    assert [a["status"] for a in detail["admin_appointments"]] == ["EXPIRED"]


def test_appointing_needs_deliverable_email(client, root, monkeypatch):
    org = organisation(client, root)
    from app import mailer
    appointment = {"display_name": "Nope", "email": _addr()}
    creation = {"legal_name": "No Mail Ltd", "entity": {"legal_name": "No Mail Ltd", "country": "GB"},
                "admin": {"display_name": "Nope", "email": _addr()}}
    appoint_x = proof(client, root, "organisation.appoint_admin", org["tenant_id"], json=appointment)
    create_x = proof(client, root, "organisation.create", json=creation)
    monkeypatch.setattr(mailer, "deliverable", lambda: False)
    before = db_fingerprint()
    r = client.post(f"{ORGS}/{org['tenant_id']}/admins", headers={**root["headers"], "X-Step-Up": appoint_x},
                    json=appointment)
    assert (r.status_code, r.json()["detail"]["error"]) == (503, "EMAIL_UNAVAILABLE")
    r = client.post(ORGS, headers={**root["headers"], "X-Step-Up": create_x}, json=creation)
    assert (r.status_code, r.json()["detail"]["error"]) == (503, "EMAIL_UNAVAILABLE")
    assert db_fingerprint() == before  # nothing written; the confirmations roll back with the refused requests


# ============================================================================ D2: Super Admin sign-in needs the key
def test_a_password_only_super_admin_session_reaches_nothing_but_key_set_up(client):
    who = super_admin(client, confirm=False)  # password changed, key enrolled, sign-in not yet confirmed
    body = sign_in(client, who)
    assert body["mfa"] == {"required": True, "verified": False, "enrolled": True}
    for method, path in (("GET", ORGS), ("GET", "/api/me"), ("POST", ORGS),
                         ("POST", "/api/auth/step-up/action-options")):
        r = client.request(method, path, headers=who["headers"], json={} if method == "POST" else None)
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_REQUIRED"), path
    # the routes that set up and make the confirmation stay open, and recovery can be asked for
    assert client.get("/api/auth/step-up", headers=who["headers"]).status_code == 200
    assert client.get("/api/auth/webauthn/recovery-requests", headers=who["headers"]).status_code == 200
    assert client.get("/api/auth/session", headers=who["headers"]).json()["mfa"]["verified"] is False
    # nor can it change the password with the password alone
    r = client.post("/api/auth/password", headers=who["headers"],
                    json={"current_password": who["pw"], "new_password": "Another-Pass-789"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_REQUIRED")
    assert _audit("auth.password_change_failed")[-1][5] == "MFA_REQUIRED"
    # a failed key confirmation leaves it password-only
    assert confirm_sign_in(client, who, SoftKey()).status_code == 400
    assert client.get(ORGS, headers=who["headers"]).json()["detail"]["error"] == "MFA_REQUIRED"
    # the key confirmation unlocks it
    assert confirm_sign_in(client, who).status_code == 200
    assert client.get(ORGS, headers=who["headers"]).status_code == 200
    assert client.get("/api/auth/session", headers=who["headers"]).json()["mfa"] == {
        "required": True, "verified": True, "enrolled": True}


def test_a_bootstrap_super_admin_must_change_its_password_and_enrol_a_key_first(client):
    who = bootstrap_super_admin()
    body = sign_in(client, who)
    assert body["must_change_password"] is True
    assert body["mfa"] == {"required": True, "verified": False, "enrolled": False}
    r = client.get(ORGS, headers=who["headers"])
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "PASSWORD_CHANGE_REQUIRED")
    # enrolment is possible before the change, so neither requirement locks the other out
    assert client.get("/api/auth/step-up", headers=who["headers"]).status_code == 200
    r = client.post("/api/auth/password", headers=who["headers"],
                    json={"current_password": who["pw"], "new_password": "Changed-Pass-123"})
    assert r.status_code == 200, r.text
    who["pw"] = "Changed-Pass-123"
    r = client.get(ORGS, headers=who["headers"])
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_ENROLMENT_REQUIRED")
    # the first key needs the operator's single-use code: the session alone enrols nothing
    r = client.post("/api/auth/webauthn/registration/options", headers=who["headers"])
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "ENROLMENT_CODE_REQUIRED")
    who["key"] = enrol_key(client, who)
    assert client.get(ORGS, headers=who["headers"]).json()["detail"]["error"] == "MFA_REQUIRED"
    assert confirm_sign_in(client, who).status_code == 200
    assert client.get(ORGS, headers=who["headers"]).status_code == 200
    # an existing account is never touched by a later bootstrap
    from app.accounts import bootstrap_accounts
    from app.db import AdminSession
    with AdminSession() as db:
        lines = bootstrap_accounts(db, {"ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": who["email"],
                                        "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": "Reset-Attempt-123"})
    assert "already exists, left unchanged" in lines[0] and _credential(who["id"]).must_change is False


def test_a_lost_key_super_admin_can_still_ask_for_recovery_but_not_act(client):
    who = super_admin(client, confirm=False)
    sign_in(client, who)
    r = client.post("/api/auth/webauthn/recovery-requests", headers=who["headers"], json={"reason": "Key lost"})
    assert r.status_code == 201, r.text
    assert client.get(ORGS, headers=who["headers"]).json()["detail"]["error"] == "MFA_REQUIRED"


def test_tenant_people_and_other_platform_staff_are_not_asked_for_a_key(client, root):
    org = organisation(client, root)
    owner = org["admins"][0]
    r = client.post("/api/auth/login", json={"email": owner["email"], "password": owner["pw"]})
    assert r.json()["mfa"] == {"required": False, "verified": False, "enrolled": None}
    assert client.get("/api/me", headers=bearer(r.json()["token"])).status_code == 200
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        a = add_principal(db, tenant_id=None, actor_type="HUMAN", display_name="Analyst", email=_addr("analyst."),
                          roles=["CONTENT_ANALYST"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password("Analyst-pass-123")))
        db.commit()
        email = a.email
    r = client.post("/api/auth/login", json={"email": email, "password": "Analyst-pass-123"})
    assert r.json()["mfa"]["required"] is False
    assert client.get("/api/me", headers=bearer(r.json()["token"])).status_code == 200


# ============================================================================ D2: every platform write is confirmed
WRITES = [  # (method, path template, action, subject parameter)
    ("POST", "/api/platform/organisations", "organisation.create", None),
    ("PATCH", "/api/platform/organisations/{tenant_id}", "organisation.edit", "tenant_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/status", "organisation.status", "tenant_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/review", "organisation.review", "tenant_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/admins", "organisation.appoint_admin", "tenant_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve",
     "organisation.approve_admin_appointment", "appointment_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/admin-appointments/{appointment_id}/reject",
     "organisation.reject_admin_appointment", "appointment_id"),
    ("POST", "/api/platform/organisations/{tenant_id}/admins/{actor_id}/revoke", "organisation.revoke_admin",
     "actor_id"),
    ("POST", "/api/platform/principals/{principal_id}/deactivate", "principal.deactivate", "principal_id"),
    ("POST", "/api/platform/principals/{principal_id}/reactivate", "principal.reactivate", "principal_id"),
]


def test_every_super_admin_write_declares_its_confirmation():
    from app.main import ROUTERS
    from app.security import MUTATING_METHODS, STEP_UP_ACTIONS, operations
    declared = {(o.method, o.path): o.requirement for o in operations(ROUTERS)}
    platform_writes = {k for k, r in declared.items() if r is not None and k[0] in MUTATING_METHODS
                       and "manage_organisations" in r.permissions and k[1].startswith("/api/platform/")}
    assert platform_writes == {(m, p) for m, p, _, _ in WRITES}
    for m, p, action, subject in WRITES:
        r = declared[(m, p)]
        assert (r.step_up, r.step_up_action, r.step_up_subject, r.human, r.platform) == (True, action, subject, True,
                                                                                          True), p
        assert STEP_UP_ACTIONS[action] == subject


def _fill(path: str, tenant_id: str, actor_id: str) -> str:
    return path.format(tenant_id=tenant_id, appointment_id="appt-probe", actor_id=actor_id, principal_id=actor_id)


@pytest.mark.parametrize("method,path,action,subject", WRITES, ids=[w[2] for w in WRITES])
def test_every_platform_write_refuses_a_missing_or_expired_confirmation(client, root, method, path, action, subject,
                                                                        monkeypatch):
    org = organisation(client, root)
    url = _fill(path, org["tenant_id"], org["admins"][0]["id"])
    _, target = requirement(method, url)
    before, refused = db_fingerprint(), denials(root["id"])
    r = client.request(method, url, headers=root["headers"], json={"reason": "Probe"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {"error": "STEP_UP_REQUIRED", "action": action, "subject_id": target,
                                  "message": r.json()["detail"]["message"]}
    assert db_fingerprint() == before and denials(root["id"]) == refused + 1
    # the development identity header has no session, so it can never carry a confirmation
    r = client.request(method, url, headers=H(root["id"]), json={"reason": "Probe"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_REQUIRED")
    # an expired challenge authorises nothing, and is spent
    import app.step_up as su
    monkeypatch.setattr(su, "CHALLENGE_SECONDS", -1)
    o = action_options(client, root, action, target, body_text(client, {"reason": "Probe"})).json()
    monkeypatch.setattr(su, "CHALLENGE_SECONDS", 120)
    x = proof_header(o["challenge_id"], root["key"].get(o))
    r = client.request(method, url, headers={**root["headers"], "X-Step-Up": x}, json={"reason": "Probe"})
    assert (r.status_code, r.json()["detail"]["error"], r.json()["detail"]["action"]) == (403, "STEP_UP_FAILED",
                                                                                         action)
    assert _step_up_failures(root["id"])[-1] == "CHALLENGE_EXPIRED"


def test_a_confirmation_is_bound_to_its_action_target_session_and_single_use(client, root):
    a, b = organisation(client, root), organisation(client, root)
    edit_a = f"{ORGS}/{a['tenant_id']}"
    status_a = f"{ORGS}/{a['tenant_id']}/status"

    rename = {"legal_name": "Renamed Ltd"}

    def send(url, x, method="PATCH", body=None, headers=None):
        return client.request(method, url, headers={**(headers or root["headers"]), "X-Step-Up": x},
                              json=body or rename)
    cases = []
    # another action on the same target (confirmed for the very body sent)
    probe = {"status": "SUSPENDED", "reason": "Probe"}
    x = proof(client, root, "organisation.edit", a["tenant_id"], json=probe)
    cases.append((send(status_a, x, "POST", probe), "WRONG_ACTION"))
    # the same action on another target
    x = proof(client, root, "organisation.edit", b["tenant_id"], json=rename)
    cases.append((send(edit_a, x), "WRONG_ACTION"))
    # another session of the same Super Admin
    other_session = dict(root)
    sign_in(client, other_session)
    confirm_sign_in(client, other_session)
    x = proof(client, other_session, "organisation.edit", a["tenant_id"], json=rename)
    cases.append((send(edit_a, x), "WRONG_SESSION"))
    # another Super Admin's challenge
    x = proof(client, second_super_admin(client), "organisation.edit", a["tenant_id"], json=rename)
    cases.append((send(edit_a, x), "UNKNOWN_CHALLENGE"))
    # not a confirmation at all
    cases.append((send(edit_a, "not-base64-json"), "UNKNOWN_CHALLENGE"))
    # signed by a key that is not the Super Admin's: refused, and the challenge is spent
    o = action_options(client, root, "organisation.edit", a["tenant_id"], body_text(client, rename)).json()
    bad = proof_header(o["challenge_id"], SoftKey().get(o))
    cases.append((send(edit_a, bad), "UNKNOWN_CREDENTIAL"))
    good = proof_header(o["challenge_id"], root["key"].get(o))
    cases.append((send(edit_a, good), "CHALLENGE_ALREADY_USED"))
    for r, why in cases:
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED"), (why, r.text)
    assert _step_up_failures(root["id"])[-len(cases):] == [w for _, w in cases]
    # the right confirmation works once, and only once
    x = proof(client, root, "organisation.edit", a["tenant_id"], json=rename)
    assert send(edit_a, x).status_code == 200
    r = send(edit_a, x, body={"legal_name": "Renamed Again Ltd"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED")
    assert _step_up_failures(root["id"])[-1] == "CHALLENGE_ALREADY_USED"
    # each accepted confirmation is recorded with the action, target, body digest, key, challenge and session
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        last = db.execute(select(AuditEvent).where(AuditEvent.action == "auth.step_up_action",
                                                   AuditEvent.actor_id == root["id"])
                          .order_by(AuditEvent.record_seq.desc())).scalars().first()
    digest = hashlib.sha256(body_text(client, rename).encode()).hexdigest()
    assert last.reason.startswith(f"action organisation.edit on {a['tenant_id']}; body sha256 {digest}; credential ")
    assert f"session {_session_id(root['headers'])}" in last.reason and last.tenant_id is None


def test_challenges_are_issued_only_for_known_actions_and_matching_targets(client, root):
    for body, err in (({"action": "organisation.delete", "body": ""}, "UNKNOWN_ACTION"),
                      ({"action": "organisation.edit", "body": ""}, "SUBJECT_MISMATCH"),
                      ({"action": "organisation.create", "subject_id": "t", "body": ""}, "SUBJECT_MISMATCH")):
        r = client.post("/api/auth/step-up/action-options", headers=root["headers"], json=body)
        assert (r.status_code, r.json()["detail"]["error"]) == (422, err), body
    keyless = super_admin(client, enrol=False)
    sign_in(client, keyless)
    r = client.post("/api/auth/step-up/action-options", headers=keyless["headers"],
                    json={"action": "organisation.create", "body": ""})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_ENROLMENT_REQUIRED")


# ============================================================================== organisation review still works
def _pending(client, root) -> dict:
    org = organisation(client, root)
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:  # as a self-registration leaves it (test setup only)
        db.get(Tenant, org["tenant_id"]).status = "PENDING_REVIEW"
        db.commit()
    return org


def test_organisation_approval_and_rejection_still_work_with_a_confirmation(client, root):
    yes, no = _pending(client, root), _pending(client, root)
    r = post(client, root, f"{ORGS}/{yes['tenant_id']}/review", json={"decision": "APPROVE", "reason": "KYC passed"})
    assert r.status_code == 200 and r.json()["status"] == "ACTIVE", r.text
    r = post(client, root, f"{ORGS}/{no['tenant_id']}/review", json={"decision": "REJECT", "reason": "Not a business"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED", r.text
    r = client.post(f"{ORGS}/{yes['tenant_id']}/review", headers=root["headers"],
                    json={"decision": "APPROVE", "reason": "KYC passed"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_REQUIRED")
    # a rejected organisation gets no new admin
    r = post(client, root, f"{ORGS}/{no['tenant_id']}/admins", json={"display_name": "Late", "email": _addr()})
    assert r.status_code == 409


def test_other_principals_never_reach_these_writes_and_are_not_told_about_confirmation(client, root):
    org = organisation(client, root)
    owner = org["admins"][0]
    tok = client.post("/api/auth/login", json={"email": owner["email"], "password": owner["pw"]}).json()["token"]
    for headers in (bearer(tok), H("actor-cco"), H("actor-agent")):
        r = client.post(f"{ORGS}/{org['tenant_id']}/admins", headers=headers,
                        json={"display_name": "Me", "email": _addr()})
        assert r.status_code == 403 and isinstance(r.json()["detail"], str)


# ======================================================================================= PostgreSQL: the 0020 table
def test_appointment_requests_are_isolated_per_organisation_and_append_only_where_it_counts(client, root, pg):
    from sqlalchemy.exc import ProgrammingError
    from app.db import engine
    from conftest import stamp
    a, b = organisation(client, root), organisation(client, root)
    r = post(client, root, f"{ORGS}/{a['tenant_id']}/admins", json={"display_name": "Proposed", "email": _addr()})
    assert r.status_code == 202
    appt = r.json()["appointment"]["appointment_id"]
    with engine.connect() as c:
        tx = c.begin()
        stamp(c, b["tenant_id"])
        assert c.execute(text("SELECT count(*) FROM org_admin_appointment WHERE appointment_id = :i"),
                         {"i": appt}).scalar() == 0
        tx.rollback()
        tx = c.begin()
        stamp(c, a["tenant_id"])
        assert c.execute(text("SELECT count(*) FROM org_admin_appointment WHERE appointment_id = :i"),
                         {"i": appt}).scalar() == 1
        tx.rollback()
        for sql in ("UPDATE org_admin_appointment SET requested_by = 'someone-else' WHERE appointment_id = :i",
                    "UPDATE org_admin_appointment SET email = 'x@y.example' WHERE appointment_id = :i",
                    "DELETE FROM org_admin_appointment WHERE appointment_id = :i"):
            tx = c.begin()
            stamp(c, a["tenant_id"])
            with pytest.raises(ProgrammingError, match="permission denied"):
                c.execute(text(sql), {"i": appt})
            tx.rollback()
