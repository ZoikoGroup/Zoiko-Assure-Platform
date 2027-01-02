"""Self-service registration, email verification, organisation review and password reset (app/registration.py,
migrations 0018 and 0019).

Runs on SQLite and PostgreSQL. Email goes to the development outbox (ZA_ENVIRONMENT=test; app/mailer.py), from which
each test reads the single-use link it was sent. Every test uses its own addresses, so nothing is shared with other
modules.

Security review D2 (migration 0020): the reviewing Super Admin signs in with a password and a security key and confirms
each review and status change with the key (tests/platform_helpers.py).
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from platform_helpers import confirm_sign_in, enrol_key, post, sign_in

STRONG = "Registration-Pass-2026"
TENANT = "tenant-zoiko-group"
ORGANISATION = {"name": "Quinn Analytics Ltd", "website": "quinn-analytics.example", "country": "gb",
                "industry": "PAYMENTS_FINTECH", "size": "50-249", "phone": "+44 20 7946 0000",
                "address": "1 Example Street, London"}


@pytest.fixture(autouse=True)
def _fresh_limits():
    from app import ratelimit
    ratelimit.reset()
    yield
    ratelimit.reset()


def _email(tag: str) -> str:
    return f"reg-{tag}-{secrets.token_hex(4)}@selfreg.example"


def _register(client, email, organisation=None, **over):
    body = {"display_name": "Avery Quinn", "email": email, "password": STRONG, "accept_terms": True,
            "accept_privacy": True, "organisation": {**ORGANISATION, **(organisation or {})}, **over}
    return client.post("/api/auth/register", json=body)


def _mail(to: str, kind: str):
    from app.mailer import outbox_sent
    found = [m for m in outbox_sent if m.to == to and m.kind == kind]
    return found[-1] if found else None


def _link_token(message, path: str) -> str:
    url = next(u for u in re.findall(r"https?://\S+", message.text) if urlparse(u).path == path)
    return parse_qs(urlparse(url).query)["token"][0]


def _login(client, email, password=STRONG, **extra):
    return client.post("/api/auth/login", json={"email": email, "password": password, **extra})


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _verify_token(client, token, password=STRONG):
    """POST /auth/register/verify: the link's token and the password the registration was made with."""
    return client.post("/api/auth/register/verify", json={"token": token, "password": password})


def _verify(client, email, password=STRONG):
    return _verify_token(client, _link_token(_mail(email, "verify_email"), "/verify-email"), password)


def _registered(client, email, **over):
    """Registered and verified: the organisation exists, PENDING_REVIEW. Returns its tenant ID."""
    assert _register(client, email, **over).status_code == 202
    r = _verify(client, email)
    assert r.status_code == 200 and r.json()["status"] == "REGISTERED", r.text
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.execute(select(Actor.tenant_id).where(Actor.email == email)).scalar_one()


@pytest.fixture
def reviewer(client):
    """A platform Super Admin of its own (no tenant), signed in with its password and security key: the only role that
    reviews organisations. {"id", "email", "pw", "key", "headers"}."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    email = _email("reviewer")
    with AdminSession() as db:
        a = add_principal(db, tenant_id=None, actor_type="HUMAN", display_name="Registry Reviewer", email=email,
                          roles=["SUPER_ADMIN"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        db.commit()
        who = {"id": a.actor_id, "email": email, "pw": STRONG}
    assert sign_in(client, who)["mfa"] == {"required": True, "verified": False, "enrolled": False}
    who["key"] = enrol_key(client, who)
    assert confirm_sign_in(client, who).status_code == 200
    return who


def _review(client, who, tenant_id, decision, reason="Checked company registry and contact"):
    """The review by `who`: a Super Admin (confirmed with its key) or other request headers (sent as they are)."""
    url, body = f"/api/platform/organisations/{tenant_id}/review", {"decision": decision, "reason": reason}
    if "key" in who:
        return post(client, who, url, json=body)
    return client.post(url, headers=who, json=body)


# ------------------------------------------------------------------------------------------------ the full journey
def test_register_verify_pending_review_then_approval_opens_the_workspace(client, reviewer):
    email = _email("journey")
    r = _register(client, email.upper())  # the address is case-insensitive and stored lower-cased
    assert r.status_code == 202 and r.json() == {"status": "VERIFICATION_SENT", "email": email}
    message = _mail(email, "verify_email")
    assert message is not None and "/verify-email?token=" in message.text and "review" in message.text

    # Not an account yet: no session before the email is verified; the right password learns why, a wrong one doesn't.
    assert _login(client, email, "Wrong-Password-1").status_code == 401
    r = _login(client, email)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "EMAIL_NOT_VERIFIED"

    # Verifying creates the organisation, PENDING_REVIEW, and the account; it starts no session.
    token = _link_token(message, "/verify-email")
    r = _verify_token(client, token)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "REGISTERED", "email": email, "display_name": "Avery Quinn",
                        "organisation": {"name": "Quinn Analytics Ltd", "status": "PENDING_REVIEW"}}
    assert "token" not in r.json()
    assert _verify_token(client, token).status_code == 400  # single use

    from app.db import AdminSession
    from app.models import Actor, AuditEvent, AuthCredential, AuthRegistration, LegalEntity, RoleAssignment, Tenant
    with AdminSession() as db:
        actor = db.execute(select(Actor).where(Actor.email == email)).scalar_one()
        tenant = db.get(Tenant, actor.tenant_id)
        assert (tenant.status, tenant.legal_name) == ("PENDING_REVIEW", "Quinn Analytics Ltd")
        assert (tenant.website, tenant.industry, tenant.size_band, tenant.business_phone, tenant.business_address) == (
            "https://quinn-analytics.example", "PAYMENTS_FINTECH", "50-249", "+44 20 7946 0000",
            "1 Example Street, London")
        entity = db.execute(select(LegalEntity).where(LegalEntity.tenant_id == tenant.tenant_id)).scalar_one()
        assert entity.country == "GB" and entity.subject_id
        grants = db.execute(select(RoleAssignment).where(RoleAssignment.principal_id == actor.actor_id)).scalars().all()
        assert [(g.role_code, g.scope_type, g.scope_id, g.source) for g in grants] == [
            ("TENANT_OWNER", "TENANT", tenant.tenant_id, "SELF_REGISTRATION")]  # one organisation role, nothing platform
        cred = db.get(AuthCredential, actor.actor_id)
        assert cred.password_hash.startswith("scrypt$") and STRONG not in cred.password_hash
        reg = db.execute(select(AuthRegistration).where(AuthRegistration.email == email)).scalar_one()
        assert reg.completed_at is not None and reg.actor_id == actor.actor_id
        assert reg.terms_accepted_at is not None and reg.privacy_accepted_at is not None
        actions = set(db.execute(select(AuditEvent.action).where(AuditEvent.tenant_id == tenant.tenant_id)).scalars())
        assert {"organisation.self_registered", "account.self_registered", "role.assigned"} <= actions
        tenant_id = tenant.tenant_id

    # Signing in works and says the organisation awaits review.
    r = _login(client, email)
    assert r.status_code == 200, r.text
    session = r.json()
    assert session["actor"]["tenant_status"] == "PENDING_REVIEW" and session["actor"]["roles"] == ["TENANT_OWNER"]
    assert "manage_organisations" not in session["actor"]["permissions"]
    pending = _bearer(session["token"])
    assert client.get("/api/auth/session", headers=pending).json()["actor"]["tenant_status"] == "PENDING_REVIEW"

    # ...but nothing else: every route that needs a principal refuses it, reads and writes alike.
    for path in ("/api/me", "/api/org/tenant", "/api/dashboard/attention", "/api/evidence", "/api/sessions"):
        r = client.get(path, headers=pending)
        assert r.status_code == 403 and r.json()["detail"]["error"] == "ORGANISATION_PENDING_REVIEW", path
    r = client.post(f"/api/platform/organisations/{tenant_id}/review", headers=pending,
                    json={"decision": "APPROVE", "reason": "approving myself"})
    assert r.status_code == 403  # it cannot approve itself

    # The Super Admin sees it in the registry and approves it, with a reason.
    listed = client.get("/api/platform/organisations?status=PENDING_REVIEW", headers=reviewer["headers"]).json()
    assert tenant_id in {o["tenant_id"] for o in listed}
    detail = client.get(f"/api/platform/organisations/{tenant_id}", headers=reviewer["headers"]).json()
    assert detail["profile"]["industry"] == "PAYMENTS_FINTECH" and [a["email"] for a in detail["admins"]] == [email]
    assert _review(client, reviewer, tenant_id, "APPROVE", reason=" ").status_code == 422  # a reason is required
    r = _review(client, reviewer, tenant_id, "APPROVE")
    assert r.status_code == 200 and r.json()["status"] == "ACTIVE"
    assert _review(client, reviewer, tenant_id, "REJECT").status_code == 409  # decided once
    assert _mail(email, "organisation_approved") is not None

    # The same session now reaches what its role permits, and no more.
    me = client.get("/api/me", headers=pending)
    assert me.status_code == 200
    assert client.get("/api/auth/session", headers=pending).json()["actor"]["tenant_status"] == "ACTIVE"
    assert {"read", "manage_tenant", "delegate_admin"} == set(me.json()["permissions"])  # no attest/approve: SoD kept
    assert client.get("/api/org/tenant", headers=pending).status_code == 200
    assert client.get("/api/platform/organisations", headers=pending).status_code == 403  # never a platform function
    with AdminSession() as db:
        e = db.execute(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id,
                                                AuditEvent.action == "organisation.approved")).scalar_one()
        assert (e.prior_state, e.new_state) == ("PENDING_REVIEW", "ACTIVE")

    # A returning user signs in normally, and registering the address again creates nothing and reveals nothing.
    client.post("/api/auth/logout", headers=pending)
    assert client.get("/api/auth/session", headers=pending).status_code == 401
    assert _login(client, email).json()["actor"]["tenant_status"] == "ACTIVE"
    r = _register(client, email)
    assert r.status_code == 202 and r.json() == {"status": "VERIFICATION_SENT", "email": email}
    assert _mail(email, "already_registered") is not None


def test_a_rejected_organisation_cannot_sign_in_and_is_not_reactivated(client, reviewer):
    email = _email("rejected")
    tenant_id = _registered(client, email)
    session = _bearer(_login(client, email).json()["token"])
    # Suspend and reactivate are not the review: they refuse a pending organisation.
    r = post(client, reviewer, f"/api/platform/organisations/{tenant_id}/status",
             json={"status": "ACTIVE", "reason": "trying to skip the review"})
    assert r.status_code == 409 and "awaiting review" in r.json()["detail"]
    r = _review(client, reviewer, tenant_id, "REJECT", reason="Could not verify the company")
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"
    assert client.get("/api/auth/session", headers=session).status_code == 401  # its sessions ended at once
    r = _login(client, email)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "ORGANISATION_REJECTED"
    assert _login(client, email, "Wrong-Password-1").status_code == 401  # a wrong password learns nothing
    assert post(client, reviewer, f"/api/platform/organisations/{tenant_id}/status",
                json={"status": "ACTIVE", "reason": "reconsidered"}).status_code == 409  # final
    assert _review(client, reviewer, tenant_id, "APPROVE").status_code == 409
    assert _mail(email, "organisation_rejected") is not None
    client.post("/api/auth/password-reset/request", json={"email": email})
    assert _mail(email, "reset_password") is None  # no reset link for a rejected organisation's account


def test_only_the_platform_super_admin_reviews_organisations(client, reviewer):
    tenant_id = _registered(client, _email("authz"))
    from app.db import AdminSession
    with AdminSession() as db:
        owner = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="Other Org Admin",
                              email=_email("owner"), roles=["TENANT_OWNER"])
        db.commit()
        owner_id = owner.actor_id
    assert _review(client, H(owner_id), tenant_id, "APPROVE").status_code == 403  # an organisation role cannot
    assert client.post(f"/api/platform/organisations/{tenant_id}/review",
                       json={"decision": "APPROVE", "reason": "anonymous"}).status_code == 401
    r = client.post(f"/api/platform/organisations/{tenant_id}/review", headers=reviewer["headers"],
                    json={"decision": "APPROVE", "reason": "no key confirmation"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_REQUIRED")  # D2
    r = post(client, reviewer, f"/api/platform/organisations/{tenant_id}/review",
             json={"decision": "ACTIVATE", "reason": "not a decision"})
    assert r.status_code == 422
    assert _review(client, reviewer, "no-such-organisation", "APPROVE").status_code == 404
    from app.models import Tenant
    with AdminSession() as db:
        assert db.get(Tenant, tenant_id).status == "PENDING_REVIEW"  # nothing above changed it
    # An organisation the Super Admin created is ACTIVE at once and has nothing to review.
    assert _review(client, reviewer, TENANT, "APPROVE").status_code == 409


def test_registration_never_reveals_an_existing_account(client):
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential, AuthRegistration
    email = _email("existing")
    with AdminSession() as db:
        a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="Existing User", email=email,
                          roles=["CONTROL_OWNER"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        db.commit()
    unknown = _email("unknown")
    a, b = _register(client, email), _register(client, unknown)
    assert (a.status_code, b.status_code) == (202, 202)
    assert a.json() == {"status": "VERIFICATION_SENT", "email": email}  # the same answer as for a new address
    assert _mail(email, "already_registered") is not None and _mail(email, "verify_email") is None
    with AdminSession() as db:
        assert db.execute(select(func.count()).select_from(AuthRegistration)
                          .where(AuthRegistration.email == email)).scalar() == 0


def test_an_unverified_registration_is_replaced_and_a_completed_one_never_is(client):
    from app.db import AdminSession
    from app.models import Actor, AuthRegistration
    email = _email("replace")
    assert _register(client, email, display_name="First Try").status_code == 202
    first = _link_token(_mail(email, "verify_email"), "/verify-email")
    assert _register(client, email, display_name="Second Try", organisation={"name": "Second Org"}).status_code == 202
    # Only the latest link works, and there is still one registration for the address.
    assert _verify_token(client, first).status_code == 400
    r = _verify(client, email)
    assert r.json()["display_name"] == "Second Try" and r.json()["organisation"]["name"] == "Second Org"
    assert _register(client, email, display_name="Third Try", password="Another-Pass-2026").status_code == 202
    assert _mail(email, "already_registered") is not None
    with AdminSession() as db:
        regs = db.execute(select(AuthRegistration).where(AuthRegistration.email == email)).scalars().all()
        assert len(regs) == 1 and regs[0].display_name == "Second Try" and regs[0].completed_at is not None
        assert db.execute(select(func.count()).select_from(Actor).where(Actor.email == email)).scalar() == 1
    assert _login(client, email).status_code == 200  # the verified registrant's password, not the later one
    assert _login(client, email, "Another-Pass-2026").status_code == 401


@pytest.mark.parametrize("over, error", [
    ({"password": "short1A"}, "WEAK_PASSWORD"),
    ({"password": "alllowercase123"}, "WEAK_PASSWORD"),
    ({"accept_terms": False}, "TERMS_REQUIRED"),
    ({"accept_privacy": False}, "PRIVACY_REQUIRED"),
])
def test_registration_validates_password_terms_and_privacy(client, over, error):
    r = _register(client, _email("invalid"), **over)
    assert r.status_code == 422 and r.json()["detail"]["error"] == error


@pytest.mark.parametrize("over, organisation", [
    ({"email": "not-an-email"}, None), ({"display_name": " "}, None), ({"display_name": "Line\nbreak"}, None),
    ({"role": "SUPER_ADMIN"}, None), ({"tenant_id": TENANT}, None), ({"organisation": None}, None),
    ({}, {"name": "X"}), ({}, {"country": "GBR"}), ({}, {"industry": "MINING"}), ({}, {"size": "lots"}),
    ({}, {"phone": "call me"}), ({}, {"phone": "12"}), ({}, {"website": "not a website"}),
    ({}, {"website": "javascript:alert(1)"}), ({}, {"website": "https://user:pw@example.com"}),
    ({}, {"status": "ACTIVE"}), ({}, {"roles": ["SUPER_ADMIN"]}),
])
def test_registration_refuses_invalid_or_unknown_fields(client, over, organisation):
    fields = dict(over)
    email = fields.pop("email", _email("fields"))
    if "organisation" in fields:
        r = client.post("/api/auth/register", json={"display_name": "Avery Quinn", "email": email, "password": STRONG,
                                                    "accept_terms": True, "accept_privacy": True, **fields})
    else:
        r = _register(client, email, organisation=organisation, **fields)
    assert r.status_code == 422, (over, organisation)
    assert _mail(email, "verify_email") is None


def test_optional_organisation_details_may_be_left_out(client):
    email = _email("optional")
    tenant_id = _registered(client, email, organisation={"website": "", "address": None})
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        t = db.get(Tenant, tenant_id)
        assert (t.website, t.business_address, t.business_phone) == (None, None, "+44 20 7946 0000")


def test_the_password_cannot_be_the_email_address(client):
    email = "Reg-Same-Pass1@selfreg.example"
    r = _register(client, email, password=email)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "WEAK_PASSWORD"


def test_verification_link_can_be_resent_and_wrong_or_expired_tokens_are_refused(client):
    email = _email("resend")
    assert _register(client, email).status_code == 202
    first = _link_token(_mail(email, "verify_email"), "/verify-email")
    assert client.post("/api/auth/register/resend", json={"email": email}).status_code == 202
    second = _link_token(_mail(email, "verify_email"), "/verify-email")
    assert first != second
    assert _verify_token(client, first).status_code == 400
    assert _verify_token(client, "x" * 43).status_code == 400
    # An expired link is refused like a used one, and creates nothing.
    from app.db import AdminSession
    from app.models import Actor, AuthToken
    from app.registration import token_hash
    with AdminSession() as db:
        tok = db.execute(select(AuthToken).where(AuthToken.token_hash == token_hash(second))).scalar_one()
        tok.created_at = tok.created_at - timedelta(days=2)
        tok.expires_at = tok.created_at + timedelta(hours=24)
        db.commit()
    r = _verify_token(client, second)
    assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID"
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None
    # A new link works.
    assert client.post("/api/auth/register/resend", json={"email": email}).status_code == 202
    assert _verify(client, email).json()["status"] == "REGISTERED"
    # Resending for an unknown or completed address answers the same and sends nothing.
    unknown = _email("nobody")
    assert client.post("/api/auth/register/resend", json={"email": unknown}).status_code == 202
    assert _mail(unknown, "verify_email") is None


# ------------------------------------------------------------------- the link alone never completes a registration
ATTACKER = "Attacker-Pass-2026"


def test_verifying_needs_the_registrations_password_and_a_refusal_keeps_the_link(client):
    from app.db import AdminSession
    from app.models import Actor, AuditEvent, AuthRegistration
    email = _email("confirm")
    assert _register(client, email).status_code == 202
    token = _link_token(_mail(email, "verify_email"), "/verify-email")
    r = client.post("/api/auth/register/verify", json={"token": token})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "PASSWORD_REQUIRED"
    r = _verify_token(client, token, "Wrong-Password-1")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "PASSWORD_MISMATCH"
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None  # nothing was created
        reg = db.execute(select(AuthRegistration).where(AuthRegistration.email == email)).scalar_one()
        assert reg.email_verified_at is None and reg.failed_attempts == 1
        assert db.execute(select(AuditEvent).where(AuditEvent.action == "auth.verification_refused",
                                                   AuditEvent.object_id == reg.registration_id,
                                                   AuditEvent.reason == "PASSWORD_MISMATCH")).first() is not None
    r = _verify_token(client, token)  # the link still works for its registrant
    assert r.status_code == 200 and r.json()["status"] == "REGISTERED"
    assert _login(client, email).status_code == 200


def test_a_registration_of_someone_elses_address_cannot_be_completed_by_its_owner_opening_the_link(client):
    """Account pre-hijacking: someone registers an address that isn't theirs, with their own password and organisation,
    and waits for the address's owner to open the verification link. The owner doesn't know that password, so the
    registration can't be completed; registering themselves replaces it, and the earlier link stops working."""
    from app.db import AdminSession
    from app.models import Actor
    email = _email("prehijack")
    assert _register(client, email, password=ATTACKER, organisation={"name": "Impostor Holdings"}).status_code == 202
    planted = _link_token(_mail(email, "verify_email"), "/verify-email")
    r = _verify_token(client, planted)  # the owner opens the link and enters their own password
    assert r.status_code == 403 and r.json()["detail"]["error"] == "PASSWORD_MISMATCH"
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None
    assert _register(client, email).status_code == 202  # the owner registers: the planted registration is replaced
    assert _verify_token(client, planted, ATTACKER).status_code == 400  # and its link is dead, whatever the password
    r = _verify(client, email)
    assert r.status_code == 200 and r.json()["organisation"]["name"] == "Quinn Analytics Ltd"
    assert _login(client, email, ATTACKER).status_code == 401
    assert _login(client, email).status_code == 200


@pytest.mark.parametrize("links_sent", [1, 5])  # 5: the hourly limit, so replacing the registration sends no new link
def test_replacing_a_pending_registration_never_lets_its_owners_link_activate_another_password(client, links_sent):
    """The owner registered and holds a link; someone else then registers the same address with their own password.
    The owner's link stops working (also when the hourly limit means no new link is sent), and a link sent for the
    replacement still needs the replacement's password, which the owner doesn't have."""
    from app.db import AdminSession
    from app.mailer import outbox_sent
    from app.models import Actor

    def sent():
        return sum(1 for m in outbox_sent if m.to == email and m.kind == "verify_email")
    email = _email("race")
    assert _register(client, email).status_code == 202
    for _ in range(links_sent - 1):
        assert client.post("/api/auth/register/resend", json={"email": email}).status_code == 202
    owners = _link_token(_mail(email, "verify_email"), "/verify-email")
    assert sent() == links_sent
    assert _register(client, email, password=ATTACKER, organisation={"name": "Impostor Holdings"}).status_code == 202
    for password in (STRONG, ATTACKER):
        r = _verify_token(client, owners, password)
        assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID"
    if links_sent < 5:
        assert sent() == links_sent + 1
        r = _verify_token(client, _link_token(_mail(email, "verify_email"), "/verify-email"))  # the owner's password
        assert r.status_code == 403 and r.json()["detail"]["error"] == "PASSWORD_MISMATCH"
    else:
        assert sent() == links_sent  # over the hourly limit: no new link, and the earlier ones are dead
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None


def test_wrong_passwords_at_verification_lock_the_registration_as_at_sign_in(client):
    from app.db import AdminSession
    from app.models import Actor, AuthRegistration
    email = _email("verifylock")
    assert _register(client, email).status_code == 202
    token = _link_token(_mail(email, "verify_email"), "/verify-email")
    for _ in range(5):
        assert _verify_token(client, token, "Wrong-Password-1").json()["detail"]["error"] == "PASSWORD_MISMATCH"
    r = _verify_token(client, token)  # locked for 15 minutes: the right password is refused too
    assert r.status_code == 403 and r.json()["detail"]["error"] == "REGISTRATION_LOCKED"
    assert _login(client, email).status_code == 401  # sign-in shares the lock
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None
        reg = db.execute(select(AuthRegistration).where(AuthRegistration.email == email)).scalar_one()
        assert reg.locked_until is not None and reg.email_verified_at is None
        reg.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)  # the lock has run out
        db.commit()
    assert _verify_token(client, token).json()["status"] == "REGISTERED"


def test_switching_registration_off_also_stops_pending_verifications(client, monkeypatch):
    from app.db import AdminSession
    from app.models import Actor
    email = _email("switch")
    assert _register(client, email).status_code == 202
    token = _link_token(_mail(email, "verify_email"), "/verify-email")
    monkeypatch.setenv("ZA_SELF_REGISTRATION", "0")
    r = _verify_token(client, token)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "REGISTRATION_DISABLED"
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None
    monkeypatch.setenv("ZA_SELF_REGISTRATION", "1")
    assert _verify_token(client, token).json()["status"] == "REGISTERED"  # the link wasn't used up


def test_a_self_registered_account_locks_after_failed_sign_ins_and_sessions_expire(client):
    email = _email("lockout")
    _registered(client, email)
    for _ in range(5):
        assert _login(client, email, "Wrong-Password-1").status_code == 401
    assert _login(client, email).status_code == 401  # locked for 15 minutes: the right password is refused too
    from app.db import AdminSession
    from app.models import Actor, AuthCredential, AuthSession
    with AdminSession() as db:
        actor = db.execute(select(Actor).where(Actor.email == email)).scalar_one()
        cred = db.get(AuthCredential, actor.actor_id)
        assert cred.locked_until is not None
        cred.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)  # the lock has run out
        db.commit()
    r = _login(client, email)
    assert r.status_code == 200
    token = r.json()["token"]
    expires = datetime.fromisoformat(str(r.json()["expires_at"]).replace("Z", "+00:00"))
    expires = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
    assert timedelta(hours=7, minutes=59) < expires - datetime.now(timezone.utc) <= timedelta(hours=8)  # 8-hour session
    with AdminSession() as db:
        s = db.execute(select(AuthSession).where(AuthSession.actor_id == actor.actor_id,
                                                 AuthSession.revoked_at.is_(None))).scalar_one()
        s.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    assert client.get("/api/auth/session", headers=_bearer(token)).status_code == 401


def test_onboarding_takes_the_organisation_details_a_registration_lacks(client):
    """A verified registration without organisation details (a federated one, or one from before migration 0019) signs
    in to onboarding, which creates the same PENDING_REVIEW organisation and signs the account in."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthRegistration
    email = _email("onboard")
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        db.add(AuthRegistration(email=email, display_name="Legacy Registrant", company_name="Legacy Co",
                                password_hash=hash_password(STRONG), terms_version="t", terms_accepted_at=now,
                                created_at=now, updated_at=now, email_verified_at=now, failed_attempts=0))
        db.commit()
    r = _login(client, email)
    assert r.status_code == 200 and r.json()["onboarding_required"] is True and "token" not in r.json()
    token = r.json()["onboarding_token"]

    def onboard(**over):
        return client.post("/api/auth/onboarding", json={"onboarding_token": token, **over})

    assert onboard().status_code == 422  # no organisation details: ORGANISATION_REQUIRED
    assert onboard(organisation=ORGANISATION).json()["detail"]["error"] == "PRIVACY_REQUIRED"
    assert onboard(organisation={**ORGANISATION, "country": "GBR"}, accept_privacy=True).status_code == 422
    assert client.post("/api/auth/onboarding", json={"onboarding_token": "not-a-real-onboarding-token",
                                                     "organisation": ORGANISATION}).status_code == 400
    r = onboard(organisation={**ORGANISATION, "name": "Legacy Co"}, accept_privacy=True, job_title="Chief Risk Officer")
    assert r.status_code == 200, r.text
    session = r.json()
    assert session["actor"]["tenant_status"] == "PENDING_REVIEW" and session["actor"]["tenant_name"] == "Legacy Co"
    assert client.get("/api/me", headers=_bearer(session["token"])).status_code == 403  # pending: no module yet
    assert onboard(organisation=ORGANISATION, accept_privacy=True).status_code == 400  # single use


def test_self_registration_can_be_switched_off(client, monkeypatch):
    monkeypatch.setenv("ZA_SELF_REGISTRATION", "0")
    r = _register(client, _email("off"))
    assert r.status_code == 403 and r.json()["detail"]["error"] == "REGISTRATION_DISABLED"
    assert client.get("/api/auth/options").json()["self_registration"] is False


def test_registration_needs_email_delivery_and_https_links_outside_development(client, monkeypatch):
    monkeypatch.setenv("ZA_ENVIRONMENT", "staging")
    monkeypatch.delenv("ZA_SMTP_HOST", raising=False)
    r = _register(client, _email("staging"))
    assert r.status_code == 403  # http links outside development: registration stays off
    monkeypatch.setenv("ZA_APP_URL", "https://assure.example")
    r = _register(client, _email("staging"))
    assert r.status_code == 503 and r.json()["detail"]["error"] == "EMAIL_UNAVAILABLE"  # never claims to have sent
    options = client.get("/api/auth/options").json()
    assert options["self_registration"] is False and options["password_reset"] is False
    assert options["development_outbox"] is False


SENDER = "Zoiko Assure <no-reply@assure.example>"


@pytest.mark.parametrize("environment, settings, deliverable", [
    ("staging", {"ZA_MAIL_FROM": SENDER}, True),                                         # STARTTLS by default
    ("staging", {"ZA_MAIL_FROM": SENDER, "ZA_SMTP_SECURITY": "SSL"}, True),
    ("staging", {}, False),                                                              # no sender address
    ("staging", {"ZA_MAIL_FROM": SENDER, "ZA_SMTP_SECURITY": "starttls   # note"}, False),  # an inline comment / typo
    ("staging", {"ZA_MAIL_FROM": SENDER, "ZA_SMTP_SECURITY": "tls"}, False),
    ("staging", {"ZA_MAIL_FROM": SENDER, "ZA_SMTP_SECURITY": "none"}, False),            # never plaintext outside development
    ("development", {"ZA_MAIL_FROM": SENDER, "ZA_SMTP_SECURITY": "none"}, True),         # a local development relay
])
def test_misconfigured_smtp_delivers_nothing_rather_than_insecurely(client, monkeypatch, environment, settings, deliverable):
    """A misconfigured SMTP setup never sends, or authenticates, over an unencrypted connection by mistake, and never
    answers as if mail went out: registration answers 503 up front instead of losing the email in the background."""
    from app import mailer
    for name in ("ZA_MAIL_FROM", "ZA_SMTP_SECURITY", "ZA_SMTP_USERNAME", "ZA_SMTP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZA_ENVIRONMENT", environment)
    monkeypatch.setenv("ZA_SMTP_HOST", "smtp.assure.example")
    monkeypatch.setenv("ZA_APP_URL", "https://assure.example")
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    opened = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(OSError("no network in tests")))
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(OSError("no network in tests")))
    assert mailer.deliverable() is deliverable
    if deliverable:
        return
    assert mailer.smtp_problem() is not None
    with pytest.raises(mailer.MailUnavailable):
        mailer.send(mailer.Message(to="someone@assure.example", subject="s", text="t", kind="verify_email"))
    assert opened == []  # no connection was even attempted
    r = _register(client, _email("smtp-misconfigured"))
    assert r.status_code == 503 and r.json()["detail"]["error"] == "EMAIL_UNAVAILABLE"
    assert client.get("/api/auth/options").json()["self_registration"] is False


def test_public_account_endpoints_are_rate_limited(client, monkeypatch):
    monkeypatch.setenv("ZA_AUTH_RATE_LIMIT", "2")
    assert _register(client, _email("rl")).status_code == 202
    assert _register(client, _email("rl")).status_code == 202
    r = _register(client, _email("rl"))
    assert r.status_code == 429 and r.headers.get("retry-after")


def test_demo_account_list_is_development_only(client, monkeypatch):
    assert client.get("/api/auth/demo-accounts").status_code == 200  # the test environment, demo mode on
    monkeypatch.setenv("ZA_ENVIRONMENT", "production")
    assert client.get("/api/auth/demo-accounts").status_code == 404


def _demo_list_shows(client, *private):
    """Which of `private` the public demo account list reveals; its entries are fixture accounts' address, name and roles."""
    r = client.get("/api/auth/demo-accounts")
    assert r.status_code == 200
    assert all(set(a) == {"email", "display_name", "roles"} and a["email"].endswith("@zoiko.example")
               for a in r.json()["accounts"])
    return [p for p in private if p in r.text]


def test_the_demo_list_never_shows_a_self_registered_owner_or_its_super_admin_reviewer(client, reviewer):
    """Through the real flow (tests/test_demo_mode.py covers the rule itself): the owner of a self-registered
    organisation, pending and then approved, and the platform Super Admin who reviews it both sign in with passwords of
    their own, and neither they nor the organisation ever appear in the public demo account list."""
    email = _email("demo-list")
    tenant_id = _registered(client, email)
    private = (email, "selfreg.example", "Avery Quinn", ORGANISATION["name"], "Registry Reviewer")
    assert _demo_list_shows(client, *private) == []  # pending review
    assert _review(client, reviewer, tenant_id, "APPROVE").status_code == 200
    assert _login(client, email).status_code == 200  # a real, active account with its own password
    assert _demo_list_shows(client, *private) == []


# ------------------------------------------------------------------------------------------------ password reset
@pytest.fixture
def member(client):
    """An organisation account with a password, a live session and a lockout in progress."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    email = _email("member")
    with AdminSession() as db:
        a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="Reset Member", email=email,
                          roles=["CONTROL_OWNER"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG), failed_attempts=3))
        db.commit()
        return email, a.actor_id


def test_password_reset_sets_a_new_password_and_signs_out_everywhere(client, member):
    email, actor_id = member
    old = _login(client, email).json()["token"]
    assert client.post("/api/auth/password-reset/request", json={"email": email.upper()}).status_code == 202
    token = _link_token(_mail(email, "reset_password"), "/reset-password")
    r = client.post("/api/auth/password-reset/confirm", json={"token": token, "new_password": "weak"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "WEAK_PASSWORD"
    r = client.post("/api/auth/password-reset/confirm", json={"token": token, "new_password": STRONG})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "SAME_PASSWORD"
    r = client.post("/api/auth/password-reset/confirm", json={"token": token, "new_password": "Brand-New-Pass-2026"})
    assert r.status_code == 200 and r.json() == {"status": "PASSWORD_RESET"}
    assert client.post("/api/auth/password-reset/confirm",
                       json={"token": token, "new_password": "Brand-New-Pass-2027"}).status_code == 400  # single use
    assert client.get("/api/auth/session", headers=_bearer(old)).status_code == 401  # every session revoked
    assert _login(client, email).status_code == 401
    assert _login(client, email, "Brand-New-Pass-2026").status_code == 200
    assert _mail(email, "password_changed") is not None
    from app.db import AdminSession
    from app.models import AuditEvent, AuthCredential
    with AdminSession() as db:
        cred = db.get(AuthCredential, actor_id)
        assert cred.failed_attempts == 0 and cred.locked_until is None and not cred.must_change
        assert db.execute(select(AuditEvent).where(AuditEvent.action == "auth.password_reset",
                                                   AuditEvent.object_id == actor_id)).first() is not None
        # The audit trail never holds the link or the password.
        for e in db.execute(select(AuditEvent).where(AuditEvent.object_id == actor_id)).scalars():
            assert token not in (e.reason or "") and "Brand-New" not in (e.reason or "")


def test_a_pending_organisations_admin_can_reset_their_password(client):
    email = _email("pending-reset")
    _registered(client, email)
    assert client.post("/api/auth/password-reset/request", json={"email": email}).status_code == 202
    token = _link_token(_mail(email, "reset_password"), "/reset-password")
    r = client.post("/api/auth/password-reset/confirm", json={"token": token, "new_password": "Brand-New-Pass-2026"})
    assert r.status_code == 200
    assert _login(client, email, "Brand-New-Pass-2026").json()["actor"]["tenant_status"] == "PENDING_REVIEW"


def test_only_the_latest_reset_link_works(client, member):
    email, _ = member
    client.post("/api/auth/password-reset/request", json={"email": email})
    first = _link_token(_mail(email, "reset_password"), "/reset-password")
    client.post("/api/auth/password-reset/request", json={"email": email})
    second = _link_token(_mail(email, "reset_password"), "/reset-password")
    assert client.post("/api/auth/password-reset/confirm",
                       json={"token": first, "new_password": "Brand-New-Pass-2026"}).status_code == 400
    assert client.post("/api/auth/password-reset/confirm",
                       json={"token": second, "new_password": "Brand-New-Pass-2026"}).status_code == 200


def test_reset_requests_answer_the_same_and_skip_platform_accounts(client):
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    staff = _email("staff")
    with AdminSession() as db:
        a = add_principal(db, tenant_id=None, actor_type="HUMAN", display_name="Platform Staff", email=staff,
                          roles=["SUPER_ADMIN"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        db.commit()
    unknown = _email("ghost")
    for address in (staff, unknown):
        r = client.post("/api/auth/password-reset/request", json={"email": address})
        assert r.status_code == 202 and r.json() == {"status": "RESET_SENT"}
        assert _mail(address, "reset_password") is None


def test_options_describe_what_the_pages_may_offer(client):
    options = client.get("/api/auth/options").json()
    assert options["self_registration"] is True and options["password_reset"] is True
    assert options["development_outbox"] is True and options["terms_version"]
    assert [p["id"] for p in options["providers"]] == ["microsoft", "google", "apple", "sso"]
    assert not any(p["enabled"] for p in options["providers"])  # none configured in the test environment
