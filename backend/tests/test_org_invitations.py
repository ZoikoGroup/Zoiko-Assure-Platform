"""Organisation employee invitations (app/invitations.py; migration 0024; frontend /admin/users and /accept-invitation).

What the server guarantees:

* who may invite whom: an Organisation Admin (TENANT_OWNER, ``delegate_admin``) proposes TENANT_SECURITY_ADMIN, and
  nothing else; a security administrator (``manage_role_assignments``) proposes the business roles, never
  TENANT_SECURITY_ADMIN or TENANT_OWNER; nobody proposes TENANT_OWNER, EXTERNAL_AUDITOR, SERVICE, a platform role or an
  unknown role; nobody invites themselves; people without a role administration permission, and Zoiko platform
  principals, cannot invite at all. Every refusal is recorded as ``authorization.denied`` and writes nothing else;
* an Organisation Admin's invitation of a security administrator needs no Super Admin: no appointment request, no
  approval, and the Super Admin appointment workflow is untouched;
* the options the screen offers are exactly the roles the caller may propose;
* tenant isolation: another organisation's invitations are not listed and answer 404, and an entity scope must be one of
  the organisation's own entities;
* the link: single use; only its SHA-256 is stored; a resend replaces it (earlier links stop working); expired,
  revoked, used and replaced links are refused with what the acceptance page shows; it never appears in an answer or an
  audit record;
* acceptance creates the account with the invitee's password and grants each proposed role the link's issuer can still
  grant; a role the issuer can no longer grant (revoked, deactivated, validity over) is withheld and audited; an address
  with an account anywhere is refused at acceptance, while the inviter's answer is the same either way (no account
  enumeration); a suspended organisation's invitation cannot be accepted;
* email goes to the development outbox here, and the answer says so (never "delivered"); no mail, no invitation (503);
* the public endpoints are rate-limited;
* every invitation flow takes its locks in the registered order (app/engines/locks.py), and concurrently (PostgreSQL)
  two acceptances of one link create one account, and acceptance against a revocation, a resend or the issuer losing
  their role is serialised without a deadlock.
"""
from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from conftest import H, add_principal
from test_authorization import db_fingerprint, denials
from test_lock_order_concurrency import Gate, _blocked_by, _waits_for_row_of, deadlocks  # noqa: F401 - fixture

TAG = secrets.token_hex(3).lower()
TA, TB, TC = f"tenant-inv-{TAG}", f"tenant-invb-{TAG}", f"tenant-invc-{TAG}"
E1, EB, EC = f"entity-inv1-{TAG}", f"entity-invb-{TAG}", f"entity-invc-{TAG}"
OWNER, SEC, SEC2, CCO = f"inv-owner-{TAG}", f"inv-sec-{TAG}", f"inv-sec2-{TAG}", f"inv-cco-{TAG}"
B_SEC, C_SEC, STAFF = f"invb-sec-{TAG}", f"invc-sec-{TAG}", f"inv-staff-{TAG}"
OTHER_ACCOUNT = f"invb-member-{TAG}"  # an account of organisation B, for the existing-account cases
PASSWORD = "Invited-person-pass-123"
REASON = "Joining the compliance team"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tid in (TA, TB, TC):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        for tid, eid in ((TA, E1), (TB, EB), (TC, EC)):
            sid = f"subj-{eid}"
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{eid} AG", country="DE", home_cell_id=CELL_ID,
                               subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY", display_name=eid))
        for aid, tid, roles in ((OWNER, TA, ["TENANT_OWNER"]), (SEC, TA, ["TENANT_SECURITY_ADMIN"]),
                                (SEC2, TA, ["TENANT_SECURITY_ADMIN"]), (CCO, TA, ["CCO"]),
                                (B_SEC, TB, ["TENANT_SECURITY_ADMIN"]), (OTHER_ACCOUNT, TB, []),
                                (C_SEC, TC, ["TENANT_SECURITY_ADMIN"]), (STAFF, None, ["SUPER_ADMIN"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles,
                          email=f"{aid}@invitations.example")
        db.commit()
    return True


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    from app import ratelimit
    ratelimit.reset()
    yield
    ratelimit.reset()


def _email() -> str:
    return f"Person.{next(_n)}.{TAG}@Invitations.Example"  # mixed case: stored trimmed and lower-cased


def _invite(c, by, email=None, roles=(), *, name="Pat Example", reason=REASON, **kw):
    body = {"display_name": name, "email": email or _email(), "roles": list(roles), "reason": reason, **kw}
    return c.post("/api/invitations", headers=H(by), json=body)


def _role(code, scope_type="TENANT", scope_id=None, **kw):
    return {"role_code": code, "scope_type": scope_type, "scope_id": scope_id, **kw}


def _link(email: str) -> str:
    """The raw token of the latest invitation email to `email` (development outbox)."""
    from app import mailer
    msgs = [m for m in mailer.outbox_sent if m.to == email.strip().lower() and m.kind == "invitation"]
    assert msgs, f"no invitation email to {email}"
    found = re.search(r"/accept-invitation\?token=([A-Za-z0-9_\-]+)", msgs[-1].text)
    assert found, msgs[-1].text
    return found.group(1)


def _lookup(c, token):
    return c.post("/api/auth/invitations/lookup", json={"token": token})


def _accept(c, token, password=PASSWORD):
    return c.post("/api/auth/invitations/accept", json={"token": token, "new_password": password})


def _audit(action: str, object_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.actor_id, AuditEvent.tenant_id, AuditEvent.new_state,
                                                    AuditEvent.reason).where(
            AuditEvent.action == action, AuditEvent.object_id == object_id).order_by(AuditEvent.record_seq))]


def _account(email: str):
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        a = db.execute(select(Actor).where(func.lower(Actor.email) == email.lower())).scalars().first()
        if a is not None:
            db.expunge(a)
        return a


def _grants(actor_id: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return sorted((a.role_code, a.scope_type, a.scope_id, a.source, a.granted_by, a.status) for a in db.execute(
            select(RoleAssignment).where(RoleAssignment.principal_id == actor_id)).scalars())


def _stored(invitation_id: str):
    from app.db import AdminSession
    from app.models import Invitation
    with AdminSession() as db:
        inv = db.get(Invitation, invitation_id)
        db.expunge(inv)
        return inv


def _error(r) -> str:
    d = r.json().get("detail")
    return d.get("error") if isinstance(d, dict) else str(d)


def _sec_member(tenant=TA) -> str:
    """A fresh security administrator of `tenant` (so a test can revoke or deactivate it without affecting others)."""
    from app.db import AdminSession
    aid = f"inv-s{next(_n)}-{TAG}"
    with AdminSession() as db:
        add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid,
                      roles=["TENANT_SECURITY_ADMIN"], email=f"{aid}@invitations.example")
        db.commit()
    return aid


# ============================================================================================ role authorisation
def test_organisation_admin_invites_a_security_administrator_without_any_super_admin(client, org):
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        appointments = db.execute(select(func.count()).select_from(AdminAppointment)).scalar()
    email = _email()
    r = _invite(client, OWNER, email, [_role("TENANT_SECURITY_ADMIN")])
    assert r.status_code == 201, r.text
    inv = r.json()
    assert inv["status"] == "PENDING" and inv["email"] == email.lower() and inv["invited_by"] == OWNER
    assert inv["delivery"] == "DEVELOPMENT_OUTBOX"  # never "delivered"
    assert "token" not in r.text and "token_hash" not in inv
    acc = _accept(client, _link(email))
    assert acc.status_code == 200, acc.text
    assert [g["role_code"] for g in acc.json()["roles_granted"]] == ["TENANT_SECURITY_ADMIN"]
    person = _account(email)
    assert person.tenant_id == TA and person.status == "ACTIVE" and person.actor_type == "HUMAN"
    assert _grants(person.actor_id) == [("TENANT_SECURITY_ADMIN", "TENANT", TA, "INVITATION", OWNER, "ACTIVE")]
    with AdminSession() as db:  # no appointment request, no Super Admin approval
        assert db.execute(select(func.count()).select_from(AdminAppointment)).scalar() == appointments
    # the new security administrator signs in and holds the security administration permission
    login = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    me = client.get("/api/me", headers={"Authorization": f"Bearer {login.json()['token']}"})
    assert "manage_role_assignments" in me.json()["permissions"]


def test_organisation_admin_cannot_propose_business_roles(client, org):
    before = db_fingerprint()
    n = denials(OWNER)
    for code in ("CCO", "CONTROL_OWNER", "RISK_APPROVER"):
        r = _invite(client, OWNER, roles=[_role(code)])
        assert r.status_code == 403 and "manage_role_assignments" in r.text, r.text
    assert denials(OWNER) == n + 3
    assert db_fingerprint() == before


def test_security_administrator_invites_business_roles_at_tenant_and_entity_scope(client, org):
    email = _email()
    r = _invite(client, SEC, email, [_role("CCO"), _role("CONTROL_OWNER", "LEGAL_ENTITY", E1)])
    assert r.status_code == 201, r.text
    assert [(x["role_code"], x["scope_type"], x["scope_id"], x["entity_name"]) for x in r.json()["roles"]] == [
        ("CCO", "TENANT", TA, None), ("CONTROL_OWNER", "LEGAL_ENTITY", E1, f"{E1} AG")]
    look = _lookup(client, _link(email))
    assert look.status_code == 200, look.text
    assert look.json()["organisation"] == f"{TA} Group" and look.json()["invited_by_name"] == SEC
    acc = _accept(client, _link(email))
    assert acc.status_code == 200, acc.text
    pid = _account(email).actor_id
    assert _grants(pid) == [("CCO", "TENANT", TA, "INVITATION", SEC, "ACTIVE"),
                            ("CONTROL_OWNER", "LEGAL_ENTITY", E1, "INVITATION", SEC, "ACTIVE")]


@pytest.mark.parametrize("code, error", [("TENANT_SECURITY_ADMIN", "delegate_admin"),
                                         ("TENANT_OWNER", "cannot be granted"), ("SUPER_ADMIN", "cannot be granted"),
                                         ("SERVICE", "cannot be granted"), ("EXTERNAL_AUDITOR", "cannot be granted")])
def test_security_administrator_cannot_propose_admin_platform_or_non_human_roles(client, org, code, error):
    before = db_fingerprint()
    r = _invite(client, SEC, roles=[_role(code)])
    assert r.status_code == 403 and error in r.text, r.text
    assert db_fingerprint() == before


def test_nobody_proposes_the_organisation_admin_role(client, org):
    r = _invite(client, OWNER, roles=[_role("TENANT_OWNER")])
    assert r.status_code == 403 and "cannot be granted" in r.text


def test_unknown_roles_scopes_and_principal_types_are_refused(client, org):
    assert _invite(client, SEC, roles=[_role("NO_SUCH_ROLE")]).status_code == 422
    assert _invite(client, OWNER, roles=[_role("TENANT_SECURITY_ADMIN", "LEGAL_ENTITY", E1)]).status_code == 422
    assert _invite(client, SEC, roles=[_role("CCO", scope_id=TB)]).status_code == 422
    assert _invite(client, SEC, principal_type="SERVICE").status_code == 422
    assert _invite(client, SEC, principal_type="EXTERNAL_AUDITOR").status_code == 422
    assert _invite(client, SEC, roles=[_role("CCO"), _role("CCO")]).status_code == 422  # proposed twice
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert _invite(client, SEC, roles=[_role("CCO", valid_from=past)]).status_code == 422
    soon = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    sooner = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert _invite(client, SEC, roles=[_role("CCO", valid_from=soon, valid_to=sooner)]).status_code == 422
    assert _invite(client, SEC, tenant_id=TB).status_code == 422  # server-owned fields are not accepted
    assert _invite(client, SEC, status="ACCEPTED").status_code == 422


def test_people_without_role_administration_and_platform_staff_cannot_invite(client, org):
    before = db_fingerprint()
    for who in (CCO, STAFF):
        assert _invite(client, who, roles=[_role("CCO")]).status_code == 403
        assert _invite(client, who).status_code == 403
        assert client.get("/api/invitations", headers=H(who)).status_code == 403
        assert client.get("/api/invitations/options", headers=H(who)).status_code == 403
    assert db_fingerprint() == before


def test_nobody_invites_themselves(client, org):
    before = db_fingerprint()
    r = _invite(client, SEC, f"  {SEC.upper()}@INVITATIONS.EXAMPLE ", [_role("CCO")])
    assert r.status_code == 403 and "itself" in r.text
    assert db_fingerprint() == before


def test_an_invitation_may_propose_no_role(client, org):
    email = _email()
    r = _invite(client, OWNER, email)
    assert r.status_code == 201 and r.json()["roles"] == []
    acc = _accept(client, _link(email))
    assert acc.status_code == 200 and acc.json()["roles_granted"] == [] and acc.json()["roles_withheld"] == []
    assert _grants(_account(email).actor_id) == []


def test_options_offer_exactly_the_roles_the_caller_may_propose(client, org):
    owner = client.get("/api/invitations/options", headers=H(OWNER)).json()
    assert [r["role_code"] for r in owner["roles"]] == ["TENANT_SECURITY_ADMIN"]
    assert owner["roles"][0]["scope_types"] == ["TENANT"]
    sec = client.get("/api/invitations/options", headers=H(SEC)).json()
    assert [r["role_code"] for r in sec["roles"]] == sorted(
        ["AI_GOVERNANCE_LEAD", "CCO", "CONTROL_OWNER", "INTERNAL_AUDIT", "LEGAL_REVIEWER", "PLATFORM_ADMIN",
         "REGULATORY_ANALYST", "RISK_APPROVER"])
    assert all(r["scope_types"] == ["LEGAL_ENTITY", "TENANT"] for r in sec["roles"])
    assert [e["entity_id"] for e in sec["entities"]] == [E1]  # this organisation's entities only
    assert sec["lifetime_hours"] == 24 and sec["delivery"] == "DEVELOPMENT_OUTBOX" and sec["principal_types"] == ["HUMAN"]


# ============================================================================================ tenant isolation
def test_another_organisations_invitations_are_invisible_and_unreachable(client, org):
    inv = _invite(client, SEC, roles=[_role("CCO")]).json()
    assert inv["invitation_id"] not in {i["invitation_id"] for i in
                                         client.get("/api/invitations", headers=H(B_SEC)).json()}
    assert inv["invitation_id"] in {i["invitation_id"] for i in client.get("/api/invitations", headers=H(SEC)).json()}
    before = db_fingerprint()
    assert client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(B_SEC)).status_code == 404
    assert client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(B_SEC),
                       json={"reason": "Not ours"}).status_code == 404
    assert client.post("/api/invitations/no-such-invitation/revoke", headers=H(B_SEC),
                       json={"reason": "Not ours"}).status_code == 404
    assert db_fingerprint() == before
    r = _invite(client, B_SEC, roles=[_role("CCO", "LEGAL_ENTITY", E1)])  # A's entity, from organisation B
    assert r.status_code == 404


def test_acceptance_creates_the_account_in_the_inviting_organisation_only(client, org):
    email = _email()
    assert _invite(client, B_SEC, email, [_role("CCO", "LEGAL_ENTITY", EB)]).status_code == 201
    assert _accept(client, _link(email)).status_code == 200
    person = _account(email)
    assert person.tenant_id == TB
    assert _grants(person.actor_id) == [("CCO", "LEGAL_ENTITY", EB, "INVITATION", B_SEC, "ACTIVE")]
    assert person.actor_id not in {a["actor_id"] for a in client.get("/api/actors", headers=H(SEC)).json()}


# ============================================================================================ duplicates and members
def test_one_pending_invitation_per_address_and_members_are_not_invited(client, org):
    email = _email()
    assert _invite(client, SEC, email).status_code == 201
    dup = _invite(client, SEC2, email.upper())
    assert dup.status_code == 409 and _error(dup) == "INVITATION_PENDING"
    other_org = _invite(client, B_SEC, email)  # another organisation may invite the same address
    assert other_org.status_code == 201
    member = _invite(client, SEC, f"{CCO}@invitations.example")
    assert member.status_code == 409 and _error(member) == "ALREADY_MEMBER"


# ============================================================================================ link lifecycle
def test_the_link_is_single_use_and_only_its_hash_is_stored(client, org):
    from app.registration import token_hash
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    raw = _link(email)
    stored = _stored(inv["invitation_id"])
    assert stored.token_hash == token_hash(raw) and raw not in stored.token_hash and len(raw) >= 40
    assert _accept(client, raw).status_code == 200
    again = _accept(client, raw)
    assert again.status_code == 410 and _error(again) == "INVITATION_USED"
    assert _error(_lookup(client, raw)) == "INVITATION_USED"
    for action in ("invitation.created", "invitation.accepted"):
        for row in _audit(action, inv["invitation_id"]):
            assert raw not in (row[3] or "") and stored.token_hash not in (row[3] or "")
    listed = {i["invitation_id"]: i for i in client.get("/api/invitations?status=ACCEPTED", headers=H(SEC)).json()}
    assert listed[inv["invitation_id"]]["status"] == "ACCEPTED"
    assert listed[inv["invitation_id"]]["accepted_actor_id"] == _account(email).actor_id


def test_unknown_links_are_refused_alike(client, org):
    for token in ("x" * 43, secrets.token_urlsafe(32)):
        assert _lookup(client, token).status_code == 400 and _error(_lookup(client, token)) == "TOKEN_INVALID"
        assert _accept(client, token).status_code == 400


def test_a_resend_replaces_the_link_and_restarts_its_lifetime(client, org):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    old = _link(email)
    r = client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(SEC2))
    assert r.status_code == 200, r.text
    assert r.json()["send_count"] == 2 and r.json()["last_sent_by"] == SEC2 and r.json()["delivery"] == "DEVELOPMENT_OUTBOX"
    new = _link(email)
    assert new != old
    assert _error(_lookup(client, old)) == "TOKEN_INVALID" and _accept(client, old).status_code == 400
    assert _lookup(client, new).json()["invited_by_name"] == SEC2
    assert len(_audit("invitation.resent", inv["invitation_id"])) == 1
    acc = _accept(client, new)
    assert acc.status_code == 200
    # the roles are granted on the authority of the person who issued the link in use
    assert _grants(_account(email).actor_id) == [("CCO", "TENANT", TA, "INVITATION", SEC2, "ACTIVE")]


def test_an_expired_link_is_refused_and_a_resend_renews_it(client, org):
    from app.db import AdminSession
    from app.models import Invitation
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    raw = _link(email)
    past = datetime.now(timezone.utc) - timedelta(days=3)
    with AdminSession() as db:
        db.execute(update(Invitation).where(Invitation.invitation_id == inv["invitation_id"])
                   .values(created_at=past, expires_at=past + timedelta(hours=24)))
        db.commit()
    assert _error(_lookup(client, raw)) == "INVITATION_EXPIRED" and _lookup(client, raw).status_code == 410
    assert _error(_accept(client, raw)) == "INVITATION_EXPIRED"
    assert _account(email) is None
    assert inv["invitation_id"] in {i["invitation_id"] for i in
                                     client.get("/api/invitations?status=EXPIRED", headers=H(SEC)).json()}
    assert client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(SEC)).status_code == 200
    assert _accept(client, _link(email)).status_code == 200


def test_a_revoked_invitation_cannot_be_used_resent_or_revoked_again(client, org):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    raw = _link(email)
    assert client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(SEC),
                       json={"reason": " "}).status_code == 422  # a reason is required
    r = client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(SEC), json={"reason": "Hired elsewhere"})
    assert r.status_code == 200 and r.json()["status"] == "REVOKED" and r.json()["revoked_by"] == SEC
    assert r.json()["revoke_reason"] == "Hired elsewhere"
    assert _error(_lookup(client, raw)) == "INVITATION_REVOKED" and _error(_accept(client, raw)) == "INVITATION_REVOKED"
    assert client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(SEC),
                       json={"reason": "Again"}).status_code == 409
    assert client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(SEC)).status_code == 409
    assert _account(email) is None
    assert len(_audit("invitation.revoked", inv["invitation_id"])) == 1
    assert _invite(client, SEC, email).status_code == 201  # the address can be invited again


def test_resend_and_revoke_need_authority_over_every_proposed_role(client, org):
    inv = _invite(client, SEC, roles=[_role("CCO")]).json()
    before = db_fingerprint()
    assert client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(OWNER)).status_code == 403
    assert client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(OWNER),
                       json={"reason": "Not mine"}).status_code == 403
    assert db_fingerprint() == before
    sa = _invite(client, OWNER, roles=[_role("TENANT_SECURITY_ADMIN")]).json()
    assert client.post(f"/api/invitations/{sa['invitation_id']}/revoke", headers=H(SEC),
                       json={"reason": "Not mine"}).status_code == 403


# ============================================================================================ identities
def test_an_existing_account_is_refused_at_acceptance_without_enumeration_to_the_inviter(client, org):
    existing = f"{OTHER_ACCOUNT}@invitations.example"  # an account of organisation B
    fresh = _email()
    a = _invite(client, SEC, existing, [_role("CCO")])
    b = _invite(client, SEC, fresh, [_role("CCO")])
    assert a.status_code == b.status_code == 201
    strip = lambda d: {k for k in d}  # noqa: E731
    assert strip(a.json()) == strip(b.json()) and a.json()["status"] == b.json()["status"] == "PENDING"
    assert a.json()["delivery"] == b.json()["delivery"]
    before = _account(existing)
    r = _accept(client, _link(existing))
    assert r.status_code == 409 and _error(r) == "INVITATION_ACCOUNT_EXISTS"
    assert "administrator" in r.json()["detail"]["message"]
    after = _account(existing)
    assert (after.actor_id, after.tenant_id) == (before.actor_id, TB)  # no second account, nothing moved
    assert _grants(after.actor_id) == []
    assert _stored(a.json()["invitation_id"]).status == "PENDING"
    refused = _audit("invitation.acceptance_refused", a.json()["invitation_id"])
    assert len(refused) == 1 and refused[0][1] == TA and TB not in (refused[0][3] or "")
    assert OTHER_ACCOUNT not in (refused[0][3] or "")


def test_the_new_account_and_its_password(client, org):
    email = _email()
    inv = _invite(client, SEC, email, name="  Jordan   Lee ").json()
    raw = _link(email)
    weak = _accept(client, raw, "short")
    assert weak.status_code == 422 and _error(weak) == "WEAK_PASSWORD"
    assert _accept(client, raw, email.lower()).status_code == 422
    assert _account(email) is None and _stored(inv["invitation_id"]).status == "PENDING"  # the link still works
    assert _accept(client, raw).status_code == 200
    person = _account(email)
    assert person.email == email.lower() and person.display_name == "Jordan Lee"
    assert person.authority_basis.startswith("Invited by")
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    assert _audit("invitation.accepted", inv["invitation_id"])[0][0] == person.actor_id


# ============================================================================================ authority at acceptance
def test_a_role_the_issuer_lost_before_acceptance_is_withheld_and_audited(client, org):
    issuer = _sec_member()
    email = _email()
    inv = _invite(client, issuer, email, [_role("CCO"), _role("RISK_APPROVER", "LEGAL_ENTITY", E1)]).json()
    sa = [a for a in client.get(f"/api/role-assignments?principal_id={issuer}", headers=H(OWNER)).json()
          if a["role_code"] == "TENANT_SECURITY_ADMIN"][0]
    assert client.post(f"/api/role-assignments/{sa['assignment_id']}/revoke", headers=H(OWNER),
                       json={"reason": "Left the security team"}).status_code == 200
    r = _accept(client, _link(email))
    assert r.status_code == 200, r.text
    assert r.json()["roles_granted"] == []
    assert sorted(w["role_code"] for w in r.json()["roles_withheld"]) == ["CCO", "RISK_APPROVER"]
    assert "reason" not in r.json()["roles_withheld"][0]  # why: in the audit record only
    assert _grants(_account(email).actor_id) == []
    withheld = _audit("invitation.role_withheld", inv["invitation_id"])
    assert [w[2] for w in withheld] == ["INVITER_AUTHORITY_LOST", "INVITER_AUTHORITY_LOST"]


def test_a_deactivated_issuers_roles_are_withheld(client, org):
    issuer = _sec_member()
    email = _email()
    inv = _invite(client, issuer, email, [_role("CCO")]).json()
    # A security administrator's account is deactivated by a platform operator (a peer cannot: app/iam.py
    # account_target); the acceptance only reads the status, so it is set directly here.
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        db.execute(update(Actor).where(Actor.actor_id == issuer).values(status="DEACTIVATED"))
        db.commit()
    r = _accept(client, _link(email))
    assert r.status_code == 200 and r.json()["roles_granted"] == []
    assert [w[2] for w in _audit("invitation.role_withheld", inv["invitation_id"])] == ["INVITER_AUTHORITY_LOST"]


def test_a_role_whose_validity_ended_before_acceptance_is_withheld(client, org):
    email = _email()
    end = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    inv = _invite(client, SEC, email, [_role("CCO", valid_to=end), _role("CONTROL_OWNER")]).json()
    time.sleep(2.5)
    r = _accept(client, _link(email))
    assert [g["role_code"] for g in r.json()["roles_granted"]] == ["CONTROL_OWNER"]
    assert [w[2] for w in _audit("invitation.role_withheld", inv["invitation_id"])] == ["VALIDITY_ENDED"]


def test_a_future_start_is_kept_and_an_open_start_begins_at_acceptance(client, org):
    email = _email()
    start = datetime.now(timezone.utc) + timedelta(days=7)
    _invite(client, SEC, email, [_role("CCO", valid_from=start.isoformat()), _role("CONTROL_OWNER")])
    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    granted = {g["role_code"]: g for g in _accept(client, _link(email)).json()["roles_granted"]}
    assert abs(datetime.fromisoformat(granted["CCO"]["valid_from"]) - start) < timedelta(seconds=1)
    assert datetime.fromisoformat(granted["CONTROL_OWNER"]["valid_from"]) >= before


def test_a_suspended_organisations_invitation_cannot_be_accepted(client, org):
    from app.db import AdminSession
    from app.models import Tenant
    email = _email()
    assert _invite(client, C_SEC, email, [_role("CCO")]).status_code == 201
    with AdminSession() as db:
        db.execute(update(Tenant).where(Tenant.tenant_id == TC).values(status="SUSPENDED"))
        db.commit()
    try:
        assert _error(_lookup(client, _link(email))) == "INVITATION_UNAVAILABLE"
        assert _error(_accept(client, _link(email))) == "INVITATION_UNAVAILABLE"
        assert _account(email) is None
    finally:
        with AdminSession() as db:
            db.execute(update(Tenant).where(Tenant.tenant_id == TC).values(status="ACTIVE"))
            db.commit()


# ============================================================================================ audit, email, limits
def test_the_lifecycle_is_audited_with_who_and_why(client, org):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")], reason="Covering the audit season").json()
    iid = inv["invitation_id"]
    created = _audit("invitation.created", iid)
    assert len(created) == 1 and created[0][0] == SEC and created[0][1] == TA
    assert "CCO@TENANT" in created[0][3] and "Covering the audit season" in created[0][3]
    assert "DEVELOPMENT_OUTBOX" in created[0][3]
    client.post(f"/api/invitations/{iid}/resend", headers=H(SEC))
    assert _accept(client, _link(email)).status_code == 200
    pid = _account(email).actor_id
    assert len(_audit("invitation.resent", iid)) == 1 and len(_audit("invitation.accepted", iid)) == 1
    from app.db import AdminSession
    from app.models import AuditEvent, RoleAssignment, RoleAssignmentEvent
    with AdminSession() as db:
        a = db.execute(select(RoleAssignment).where(RoleAssignment.principal_id == pid)).scalars().one()
        assert db.execute(select(func.count()).select_from(RoleAssignmentEvent).where(
            RoleAssignmentEvent.assignment_id == a.assignment_id)).scalar() == 1
        assigned = db.execute(select(AuditEvent).where(AuditEvent.action == "role.assigned",
                                                       AuditEvent.object_id == a.assignment_id)).scalars().one()
        assert assigned.actor_id == SEC and iid in assigned.reason


def test_the_invitation_email_goes_to_the_invitee_from_the_development_outbox(client, org):
    from app import mailer
    email = _email()
    _invite(client, SEC, email, [_role("CONTROL_OWNER", "LEGAL_ENTITY", E1)], name="Sam Rivera")
    msg = [m for m in mailer.outbox_sent if m.to == email.lower()][-1]
    assert msg.kind == "invitation" and f"{TA} Group" in msg.subject
    assert "Hello Sam Rivera" in msg.text and SEC in msg.text and "24 hours" in msg.text
    assert f"CONTROL_OWNER ({E1} AG)" in msg.text
    assert "http://localhost:5173/accept-invitation?token=" in msg.text


def test_no_email_no_invitation(client, org, monkeypatch):
    from app import mailer
    monkeypatch.setattr(mailer, "mode", lambda: "none")
    before = db_fingerprint()
    r = _invite(client, SEC, roles=[_role("CCO")])
    assert r.status_code == 503 and _error(r) == "EMAIL_UNAVAILABLE"
    assert db_fingerprint() == before


def test_the_public_link_endpoints_are_rate_limited(client, org, monkeypatch):
    monkeypatch.setenv("ZA_AUTH_RATE_LIMIT", "3")
    codes = [_lookup(client, "y" * 43).status_code for _ in range(4)]
    assert codes == [400, 400, 400, 429]
    r = _accept(client, "y" * 43)
    assert r.status_code == 429 and r.headers.get("Retry-After")


# ============================================================================================ lock order (runtime)
def test_every_invitation_flow_takes_its_locks_in_the_registered_order(client, org):
    from app.engines.locks import track_lock_order
    with track_lock_order() as tracker:
        email = _email()
        inv = _invite(client, SEC, email, [_role("CCO")]).json()
        assert client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(SEC)).status_code == 200
        assert _lookup(client, _link(email)).status_code == 200
        assert _accept(client, _link(email)).status_code == 200
        other = _invite(client, SEC, roles=[_role("CCO")]).json()
        assert client.post(f"/api/invitations/{other['invitation_id']}/revoke", headers=H(SEC),
                           json={"reason": "Not needed"}).status_code == 200
        existing = _invite(client, C_SEC, f"{OTHER_ACCOUNT}@invitations.example")  # organisation C: A has one pending
        assert _accept(client, _link(f"{OTHER_ACCOUNT}@invitations.example")).status_code == 409
        assert existing.status_code == 201
    assert tracker.violations == []
    assert ("org_invitation", "platform_record_sequence") in tracker.observed
    assert ("account-email", "org_invitation") in tracker.observed


# ===================================================================================== concurrency (PostgreSQL only)
@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


ACCOUNT_CREATED = re.compile(r"^\s*INSERT INTO org_actor\b")
INVITATION_CHANGED = re.compile(r"^\s*UPDATE org_invitation\b")
ROLE_CLOSED = re.compile(r"^\s*UPDATE iam_role_assignment\b")


def test_two_acceptances_of_one_link_at_once_create_one_account(client, org, pg, deadlocks):
    email = _email()
    _invite(client, SEC, email, [_role("CCO")])
    raw = _link(email)
    with Gate(ACCOUNT_CREATED) as gate:
        first = gate.start(lambda: _accept(client, raw))
        assert gate.held.wait(60)
        second = gate.start(lambda: _accept(client, raw))
        assert _blocked_by(gate.pid, second)  # the address's lock
    assert sorted([first.code, second.code]) == [200, 410]
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        assert db.execute(select(func.count()).select_from(Actor).where(
            func.lower(Actor.email) == email.lower())).scalar() == 1
    assert len(_grants(_account(email).actor_id)) == 1


def test_acceptance_waits_for_a_revocation_in_flight_and_is_refused(client, org, pg, deadlocks):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    raw = _link(email)
    with Gate(INVITATION_CHANGED) as gate:
        revoke = gate.start(lambda: client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(SEC),
                                                json={"reason": "Withdrawn"}))
        assert gate.held.wait(60)
        accept = gate.start(lambda: _accept(client, raw))
        waiting = _blocked_by(gate.pid, accept)
        assert waiting and _waits_for_row_of(waiting) == "org_invitation"
    assert revoke.code == 200 and accept.code == 410 and _error(accept.done()) == "INVITATION_REVOKED"
    assert _account(email) is None


def test_a_revocation_waits_for_an_acceptance_in_flight_and_finds_it_accepted(client, org, pg, deadlocks):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    raw = _link(email)
    with Gate(ACCOUNT_CREATED) as gate:
        accept = gate.start(lambda: _accept(client, raw))
        assert gate.held.wait(60)
        revoke = gate.start(lambda: client.post(f"/api/invitations/{inv['invitation_id']}/revoke", headers=H(SEC),
                                                json={"reason": "Withdrawn"}))
        waiting = _blocked_by(gate.pid, revoke)
        assert waiting and _waits_for_row_of(waiting) == "org_invitation"
    assert accept.code == 200 and revoke.code == 409
    assert _stored(inv["invitation_id"]).status == "ACCEPTED"


def test_acceptance_with_a_link_being_replaced_is_refused(client, org, pg, deadlocks):
    email = _email()
    inv = _invite(client, SEC, email, [_role("CCO")]).json()
    old = _link(email)
    with Gate(INVITATION_CHANGED) as gate:
        resend = gate.start(lambda: client.post(f"/api/invitations/{inv['invitation_id']}/resend", headers=H(SEC)))
        assert gate.held.wait(60)
        accept = gate.start(lambda: _accept(client, old))
        assert _blocked_by(gate.pid, accept)
    assert resend.code == 200 and accept.code == 400
    assert _accept(client, _link(email)).status_code == 200


def test_acceptance_after_the_issuers_role_revocation_in_flight_withholds_the_role(client, org, pg, deadlocks):
    issuer = _sec_member()
    email = _email()
    inv = _invite(client, issuer, email, [_role("CCO")]).json()
    sa = [a for a in client.get(f"/api/role-assignments?principal_id={issuer}", headers=H(OWNER)).json()
          if a["role_code"] == "TENANT_SECURITY_ADMIN"][0]
    with Gate(ROLE_CLOSED) as gate:
        revoke = gate.start(lambda: client.post(f"/api/role-assignments/{sa['assignment_id']}/revoke",
                                                headers=H(OWNER), json={"reason": "Left the security team"}))
        assert gate.held.wait(60)
        accept = gate.start(lambda: _accept(client, _link(email)))
        waiting = _blocked_by(gate.pid, accept)
        assert waiting and _waits_for_row_of(waiting) == "org_actor"  # the issuer's account
    assert revoke.code == 200 and accept.code == 200
    assert accept.done().json()["roles_granted"] == []
    assert [w[2] for w in _audit("invitation.role_withheld", inv["invitation_id"])] == ["INVITER_AUTHORITY_LOST"]


def test_a_role_revocation_waits_for_an_acceptance_in_flight_that_grants_it(client, org, pg, deadlocks):
    issuer = _sec_member()
    email = _email()
    _invite(client, issuer, email, [_role("CCO")])
    sa = [a for a in client.get(f"/api/role-assignments?principal_id={issuer}", headers=H(OWNER)).json()
          if a["role_code"] == "TENANT_SECURITY_ADMIN"][0]
    with Gate(ACCOUNT_CREATED) as gate:
        accept = gate.start(lambda: _accept(client, _link(email)))
        assert gate.held.wait(60)
        revoke = gate.start(lambda: client.post(f"/api/role-assignments/{sa['assignment_id']}/revoke",
                                                headers=H(OWNER), json={"reason": "Left the security team"}))
        waiting = _blocked_by(gate.pid, revoke)
        assert waiting and _waits_for_row_of(waiting) == "org_actor"
    assert accept.code == 200 and revoke.code == 200
    assert [g["role_code"] for g in accept.done().json()["roles_granted"]] == ["CCO"]
