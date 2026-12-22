"""Self-service registration, email verification, onboarding and password reset.

Journey (frontend: /register, /verify-email, /login, /approval-status, /forgot-password, /reset-password):

1. ``POST /auth/register`` records a *registration* (app/models.py AuthRegistration), not an account: the person's name,
   email and password (hashed at once; never stored in plain text), their acceptance of the Terms of Service and of the
   Privacy Policy, and their organisation's details (``OrganisationDetails``). It emails a single-use verification link.
   The answer is the same whether or not the address already has an account, so the endpoint cannot be used to discover
   who is registered: an existing account holder is emailed instead, and no second account is ever created.
2. ``POST /auth/register/verify`` takes the link's token together with the password the registration was made with,
   consumes the link and, in one transaction, creates the organisation with status PENDING_REVIEW (and its first legal
   entity), the account (HUMAN) with the registration's password, and its role: an Organisation Admin (TENANT_OWNER) of
   that organisation, recorded in the role registry as source SELF_REGISTRATION. The password binds the link to the
   registrant: a mailbox owner who opens a link from someone else's registration of their address can't complete it,
   so nobody can set up an account for an address and have its owner activate it (account pre-hijacking). A wrong
   password is refused without using up the link and counts towards the registration's lockout.
   No session is started; the person signs in. TENANT_OWNER holds read, manage_tenant and delegate_admin only: no attest
   or approve permission and nothing platform-wide, so separation of duties is unchanged (app/security.py).
3. While the organisation is PENDING_REVIEW its people may sign in, but every API route that needs a principal refuses
   them (app/security.py get_ctx, 403 ORGANISATION_PENDING_REVIEW): the app shows the review status only. The Super
   Admin approves it (ACTIVE: its people reach what their roles permit) or rejects it (REJECTED: nobody in it can sign
   in), POST /platform/organisations/{id}/review. Nothing approves an organisation automatically.
4. A federated sign-in (app/federation.py) whose provider asserted a verified email, or a verified registration without
   organisation details, gets a one-time onboarding token instead (``pending_sign_in``); ``POST /auth/onboarding`` then
   takes the organisation details and creates the same PENDING_REVIEW organisation and account, and signs it in. A
   provider that didn't vouch for the email address can't register anyone (SSO_EMAIL_UNVERIFIED): the person registers
   with a password and connects the provider once the account exists.

Password reset (``/auth/password-reset/request`` and ``/confirm``) is for organisation accounts. Zoiko platform
accounts (no organisation, e.g. the Super Admin) keep their operator-controlled recovery and are never emailed a link.

Administrator enrolment (security review D1, migration 0020): an Organisation Admin appointed by the Super Admin gets
no password from anyone. Their account is created without one and a single-use ADMIN_ENROLMENT link (72 hours; only its
SHA-256 stored) is emailed to their own address; ``POST /auth/admin-enrolment/confirm`` sets their first password.

Switches: ``ZA_SELF_REGISTRATION=0`` turns registration, verification and onboarding off (sign-in and reset are
unaffected). Links in
emails point at ``ZA_APP_URL`` (the frontend, default http://localhost:5173); outside development and test it must be
https, or registration and federated sign-in stay off. ``ZA_TERMS_VERSION`` names the Terms of Service and Privacy
Policy version a registrant accepts. Email delivery: app/mailer.py.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import mailer, ratelimit
from .accounts import ORG_ADMIN_ROLE
from .auth import (INTERACTIVE_TYPES, MAX_FAILURES, LOCK_MINUTES, MIN_PASSWORD, _DUMMY_HASH, _login_failed,
                   check_password, hash_password, password_policy_ok, start_session, tenant_signin_allowed,
                   tenant_status)
from .db import capability, get_db, set_tenant_scope
from .engines.locks import xact_lock
from .iam import provision_roles
from .models import (ACCOUNT_ACTIVE, ORG_PENDING_REVIEW, Actor, AuthCredential, AuthIdentity, AuthRegistration,
                     AuthSession, AuthToken, Tenant)
from .platform import audit, ensure_utc, sha256_hex

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth")

VERIFY_TTL = timedelta(hours=24)
ONBOARDING_TTL = timedelta(hours=1)
RESET_TTL = timedelta(minutes=30)
ADMIN_ENROLMENT_TTL = timedelta(hours=72)  # an appointed Organisation Admin's link to set their first password
EMAILS_PER_HOUR = 5          # verification links per registration
RESETS_PER_HOUR = 3          # reset links per account
LOCAL_ENVIRONMENTS = frozenset({"development", "test"})
WEAK_PASSWORD = f"Use at least {MIN_PASSWORD} characters with upper- and lower-case letters and a digit."
TOKEN_INVALID = {"error": "TOKEN_INVALID", "message": "This link is invalid, has expired or has already been used."}


# ---------------------------------------------------------------- configuration
def _environment() -> str:
    return (os.environ.get("ZA_ENVIRONMENT") or "").strip().lower()


def app_url() -> str:
    return (os.environ.get("ZA_APP_URL") or "http://localhost:5173").strip().rstrip("/")


def terms_version() -> str:
    return (os.environ.get("ZA_TERMS_VERSION") or "unversioned").strip()[:64]


def links_safe() -> bool:
    """Links sent by email (and federated redirects) must be https outside development and test."""
    return _environment() in LOCAL_ENVIRONMENTS or app_url().startswith("https://")


def self_registration_enabled() -> bool:
    return os.environ.get("ZA_SELF_REGISTRATION", "1").strip() != "0" and links_safe()


def _require_registration() -> None:
    if not self_registration_enabled():
        raise HTTPException(403, {"error": "REGISTRATION_DISABLED",
                                  "message": "Self-service registration is not available. Contact your organisation's "
                                             "administrator for access."})


def _require_mail() -> None:
    if not mailer.deliverable() or not links_safe():
        raise HTTPException(503, {"error": "EMAIL_UNAVAILABLE",
                                  "message": "Email can't be sent right now, so this step isn't available. Try again "
                                             "later or contact support."})


# ---------------------------------------------------------------- tokens
def _now() -> datetime:
    return datetime.now(timezone.utc)


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_token(db: Session, purpose: str, ttl: timedelta, *, registration_id: str | None = None,
              actor_id: str | None = None) -> str:
    """A single-use token for `purpose`; only its SHA-256 is stored. Returned once. Call under the `auth` capability."""
    raw = secrets.token_urlsafe(32)
    now = _now()
    db.add(AuthToken(purpose=purpose, token_hash=token_hash(raw), registration_id=registration_id, actor_id=actor_id,
                     created_at=now, expires_at=now + ttl))
    db.flush()
    return raw


def _live_token(db: Session, raw: str, purpose: str) -> AuthToken | None:
    """The unused, unexpired token `raw` names for `purpose`, locked; None otherwise."""
    if not raw or len(raw) > 128:
        return None
    tok = db.execute(select(AuthToken).where(AuthToken.token_hash == token_hash(raw), AuthToken.purpose == purpose)
                     .with_for_update()).scalars().first()
    if tok is None or tok.used_at is not None or ensure_utc(tok.expires_at) <= _now():
        return None
    return tok


def _locked_registration(db: Session, raw: str, purpose: str) -> AuthRegistration | None:
    """The registration that token `raw` of `purpose` belongs to, locked in the one order every path that involves an
    address takes (P0, 15 December 2026): the address's account-email lock, then its registration row; the caller then
    locks the token (_live_token) and only after that the record sequence. Registration (register), a federated callback
    (federation._resolve) and account creation (routers/platform.py _email_taken) take the account-email lock first;
    resending a link, a password-reset request, a pending sign-in and a federated handoff lock the registration before
    its tokens. Verification and onboarding locked the token, then the registration, and took the account-email lock
    only as they created the account, after the record sequence: each could wait for the other until PostgreSQL failed
    one of them (deadlock).

    Read first without a lock: a registration's email and a token's registration never change (migration 0018 grants
    no UPDATE of either), so what is read here is what the locks then protect. None when the token names no
    registration; the caller refuses it as before."""
    if not raw or len(raw) > 128:
        return None
    found = db.execute(select(AuthRegistration.registration_id, AuthRegistration.email)
                       .join(AuthToken, AuthToken.registration_id == AuthRegistration.registration_id)
                       .where(AuthToken.token_hash == token_hash(raw), AuthToken.purpose == purpose)).first()
    if found is None:
        return None
    xact_lock(db, "account-email", sha256_hex(found.email))  # the lock account creation takes (routers/platform.py)
    return db.get(AuthRegistration, found.registration_id, with_for_update=True, populate_existing=True)


def _retire_tokens(db: Session, purpose: str, *, registration_id: str | None = None, actor_id: str | None = None) -> None:
    """Earlier unused tokens of `purpose` stop working when a new one is issued (only the latest link works)."""
    q = select(AuthToken).where(AuthToken.purpose == purpose, AuthToken.used_at.is_(None))
    q = q.where(AuthToken.registration_id == registration_id) if registration_id else q.where(AuthToken.actor_id == actor_id)
    now = _now()
    for t in db.execute(q).scalars():
        t.used_at = now


def _recent(db: Session, purpose: str, *, registration_id: str | None = None, actor_id: str | None = None) -> int:
    q = select(func.count()).select_from(AuthToken).where(AuthToken.purpose == purpose,
                                                           AuthToken.created_at > _now() - timedelta(hours=1))
    q = q.where(AuthToken.registration_id == registration_id) if registration_id else q.where(AuthToken.actor_id == actor_id)
    return db.execute(q).scalar() or 0


def _attempt_ref(email: str) -> str:
    return "email-sha256:" + sha256_hex(email)[:32]


# ---------------------------------------------------------------- emails
def _send_later(tasks: BackgroundTasks, message: mailer.Message) -> None:
    """Send after the response (and after the transaction committed), so every branch of a public endpoint answers in
    the same time whether or not it sends anything. A failure is logged by the mailer, never shown."""
    def run():
        try:
            mailer.send(message)
        except mailer.MailUnavailable:
            pass
    tasks.add_task(run)


def _verification_email(to: str, name: str, raw: str) -> mailer.Message:
    link = f"{app_url()}/verify-email?token={raw}"
    return mailer.Message(to=to, kind="verify_email", subject="Verify your email for Zoiko Assure", text=(
        f"Hello {name},\n\n"
        "Thank you for registering with Zoiko Assure. Confirm that this is your email address by opening the link "
        "below. It works once and expires in 24 hours.\n\n"
        f"{link}\n\n"
        "Once your email is verified, your organisation is submitted for review by the Zoiko Assure team. You can sign "
        "in with the password you chose at any time to see its status; the compliance workspace opens when the "
        "registration is approved.\n\n"
        "If you didn't register, ignore this email: no account is created unless the address is verified.\n\n"
        "Zoiko Assure"))


def _review_outcome_email(to: str, name: str, organisation: str, approved: bool) -> mailer.Message:
    if approved:
        return mailer.Message(to=to, kind="organisation_approved",
                              subject=f"{organisation} is approved on Zoiko Assure", text=(
            f"Hello {name},\n\n"
            f"Your organisation's registration, {organisation}, has been approved. Its Zoiko Assure workspace is now "
            "available: sign in to start.\n\n"
            f"{app_url()}/login\n\n"
            "Zoiko Assure"))
    return mailer.Message(to=to, kind="organisation_rejected",
                          subject=f"Your Zoiko Assure registration for {organisation}", text=(
        f"Hello {name},\n\n"
        f"Your organisation's registration, {organisation}, was not approved, so its accounts cannot sign in. If you "
        "think this is a mistake, contact Zoiko Assure support.\n\n"
        "Zoiko Assure"))


def notify_review_outcome(tasks: BackgroundTasks, organisation: str, admins: list[dict], approved: bool) -> None:
    """Email the outcome of an organisation's review to its Organisation Admins (app/routers/platform.py
    review_organisation), after the response. Nothing is sent when email is not configured."""
    if not mailer.deliverable():
        return
    for a in admins:
        if a.get("email"):
            _send_later(tasks, _review_outcome_email(a["email"], a.get("display_name") or "", organisation, approved))


def _admin_enrolment_email(to: str, name: str, organisation: str, raw: str) -> mailer.Message:
    link = f"{app_url()}/admin-enrolment?token={raw}"
    hours = int(ADMIN_ENROLMENT_TTL.total_seconds() // 3600)
    return mailer.Message(to=to, kind="admin_enrolment",
                          subject=f"You are an Organisation Admin of {organisation} on Zoiko Assure", text=(
        f"Hello {name},\n\n"
        f"You have been appointed as an Organisation Admin of {organisation} on Zoiko Assure. Open the link below to "
        f"choose your password and activate your account. It works once and expires in {hours} hours.\n\n"
        f"{link}\n\n"
        "Nobody at Zoiko Assure knows or will ask for your password. If you didn't expect this appointment, don't use "
        "the link, and contact Zoiko Assure support.\n\n"
        "Zoiko Assure"))


APPOINTMENT_NOTICES = {
    "REQUESTED": ("A new Organisation Admin is proposed for {org}",
                  "A Zoiko Assure platform administrator has proposed appointing {who} as an Organisation Admin of "
                  "{org}. The appointment takes effect only if a second, independent Zoiko Assure administrator "
                  "approves it."),
    "APPOINTED": ("A new Organisation Admin was appointed for {org}",
                  "{who} has been appointed as an Organisation Admin of {org} on Zoiko Assure, and has been emailed a "
                  "link to activate their account."),
    "REJECTED": ("A proposed Organisation Admin for {org} was not appointed",
                 "The proposal to appoint {who} as an Organisation Admin of {org} was declined. No account was "
                 "created."),
}


def _appointment_notice_email(to: str, name: str, organisation: str, who: str, outcome: str) -> mailer.Message:
    subject, body = APPOINTMENT_NOTICES[outcome]
    return mailer.Message(to=to, kind=f"admin_appointment_{outcome.lower()}",
                          subject=subject.format(org=organisation), text=(
        f"Hello {name},\n\n"
        f"{body.format(org=organisation, who=who)}\n\n"
        "You are receiving this because you are an Organisation Admin of this organisation. If you don't recognise "
        "this change, contact Zoiko Assure support at once.\n\n"
        "Zoiko Assure"))


def notify_owners_of_appointment(tasks: BackgroundTasks, organisation: str, owners: list[dict], who: str,
                                 outcome: str) -> int:
    """Email an organisation's active Organisation Admins about an appointment of another (`outcome`: REQUESTED,
    APPOINTED or REJECTED), after the response. Returns how many were emailed (none when email is not configured)."""
    if outcome not in APPOINTMENT_NOTICES or not mailer.deliverable():
        return 0
    sent = 0
    for a in owners:
        if a.get("email"):
            _send_later(tasks, _appointment_notice_email(a["email"], a.get("display_name") or "", organisation, who,
                                                         outcome))
            sent += 1
    return sent


def send_admin_enrolment(db: Session, tasks: BackgroundTasks, actor: Actor, organisation: str) -> dict:
    """Issue an appointed Organisation Admin's single-use enrolment link (only its SHA-256 is stored; earlier unused
    links of the account stop working) and email it to the account's own address after the response. The link is never
    returned to anyone else. Returns what may be shown to the Super Admin: where it went and when it expires."""
    with capability(db, "auth"):
        _retire_tokens(db, "ADMIN_ENROLMENT", actor_id=actor.actor_id)
        raw = new_token(db, "ADMIN_ENROLMENT", ADMIN_ENROLMENT_TTL, actor_id=actor.actor_id)
        expires = db.execute(select(AuthToken.expires_at).where(AuthToken.token_hash == token_hash(raw))).scalar()
    _send_later(tasks, _admin_enrolment_email(actor.email, actor.display_name, organisation, raw))
    return {"email": actor.email, "status": "LINK_SENT", "expires_at": expires}


def _already_registered_email(to: str) -> mailer.Message:
    return mailer.Message(to=to, kind="already_registered", subject="You already have a Zoiko Assure account", text=(
        "Hello,\n\n"
        "Someone tried to register a new Zoiko Assure account with this email address, which already has an account. "
        "No new account was created.\n\n"
        f"Sign in: {app_url()}/login\n"
        f"Forgot your password? {app_url()}/forgot-password\n\n"
        "If this wasn't you, you can ignore this email.\n\n"
        "Zoiko Assure"))


def _continue_registration_email(to: str, name: str) -> mailer.Message:
    return mailer.Message(to=to, kind="continue_registration", subject="Finish setting up Zoiko Assure", text=(
        f"Hello {name},\n\n"
        "Your email address is already verified. Sign in with the password you chose to finish setting up your "
        f"organisation:\n\n{app_url()}/login\n\n"
        "If you didn't register, you can ignore this email.\n\n"
        "Zoiko Assure"))


def _reset_email(to: str, name: str, raw: str) -> mailer.Message:
    link = f"{app_url()}/reset-password?token={raw}"
    return mailer.Message(to=to, kind="reset_password", subject="Reset your Zoiko Assure password", text=(
        f"Hello {name},\n\n"
        "We received a request to reset the password for your Zoiko Assure account. Open the link below to choose a "
        "new password. It works once and expires in 30 minutes.\n\n"
        f"{link}\n\n"
        "If you didn't ask for this, ignore this email: your password stays the same.\n\n"
        "Zoiko Assure"))


def _password_changed_email(to: str, name: str) -> mailer.Message:
    return mailer.Message(to=to, kind="password_changed", subject="Your Zoiko Assure password was changed", text=(
        f"Hello {name},\n\n"
        "The password for your Zoiko Assure account was just reset, and every signed-in session was signed out.\n\n"
        "If you didn't do this, reset your password again now and contact your organisation's administrator.\n\n"
        f"{app_url()}/forgot-password\n\n"
        "Zoiko Assure"))


# ---------------------------------------------------------------- views
def registration_view(reg: AuthRegistration) -> dict:
    """What the registrant may see of their own registration (no hash, identity subject or internal ID), returned only
    to whoever holds its verification or onboarding token."""
    return {"email": reg.email, "display_name": reg.display_name, "company_name": reg.company_name,
            "job_title": reg.job_title, "terms_accepted": reg.terms_accepted_at is not None,
            "privacy_accepted": reg.privacy_accepted_at is not None, "organisation": _held_details(reg),
            "method": "provider" if reg.identity_subject else "password", "provider": reg.provider}


def _held_details(reg: AuthRegistration) -> dict | None:
    """The organisation details the registration holds, as OrganisationDetails reads them; None if none or unreadable."""
    if not reg.organisation:
        return None
    try:
        return OrganisationDetails.model_validate(reg.organisation).model_dump()
    except ValidationError:
        return None


def onboarding_handoff(db: Session, reg: AuthRegistration) -> dict:
    """The answer that sends a verified registrant to onboarding: a one-time token, never a session."""
    _retire_tokens(db, "ONBOARDING", registration_id=reg.registration_id)
    raw = new_token(db, "ONBOARDING", ONBOARDING_TTL, registration_id=reg.registration_id)
    return {"onboarding_required": True, "onboarding_token": raw, "registration": registration_view(reg)}


def pending_registration(db: Session, email: str) -> AuthRegistration | None:
    return db.execute(select(AuthRegistration).where(AuthRegistration.email == email,
                                                     AuthRegistration.completed_at.is_(None))
                      .with_for_update()).scalars().first()


def pending_sign_in(db: Session, email: str, password: str) -> dict | None:
    """Sign-in for an address that has a registration but no account yet (called by app/auth.py under the `auth`
    capability). None when there is no such registration. A wrong password, a registration without one (federated) or a
    locked registration get the generic sign-in failure; only the right password learns that the email is unverified
    (403 EMAIL_NOT_VERIFIED) or receives the onboarding token."""
    reg = pending_registration(db, email)
    if reg is None:
        return None
    now = _now()
    if reg.password_hash is None:
        check_password(password, _DUMMY_HASH)
        raise _login_failed(db, "NO_CREDENTIAL", email=email)
    if reg.locked_until and ensure_utc(reg.locked_until) > now:
        check_password(password, _DUMMY_HASH)
        raise _login_failed(db, "LOCKED", email=email)
    if not check_password(password, reg.password_hash):
        reg.failed_attempts += 1
        locked = reg.failed_attempts >= MAX_FAILURES
        if locked:
            reg.locked_until, reg.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
        raise _login_failed(db, "BAD_PASSWORD", email=email, locked=locked)
    reg.failed_attempts, reg.locked_until = 0, None
    if reg.email_verified_at is None:
        audit(db, action="auth.login_refused_unverified", object_type="Registration", object_id=reg.registration_id)
        db.commit()
        raise HTTPException(403, {"error": "EMAIL_NOT_VERIFIED",
                                  "message": "Verify your email address to continue. Open the link we sent you, or ask "
                                             "for a new one."})
    out = onboarding_handoff(db, reg)
    audit(db, action="auth.onboarding_started", object_type="Registration", object_id=reg.registration_id,
          reason="password")
    db.commit()
    return out


# ---------------------------------------------------------------- request bodies
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]


def _plain(v: str | None) -> str | None:
    """Names and titles are single-line text: no control characters, inner whitespace collapsed."""
    if v is None:
        return None
    if _CONTROL.search(v):
        raise ValueError("must be plain text on one line")
    return " ".join(v.split())


def _short_email(v: str) -> str:
    if len(v) > 200:
        raise ValueError("must be at most 200 characters")
    return v


# The organisation details a registrant gives (frontend lib/authFlow.ts INDUSTRIES and ORGANISATION_SIZES mirror these).
INDUSTRIES = ("BANKING", "INSURANCE", "ASSET_MANAGEMENT", "PAYMENTS_FINTECH", "HEALTHCARE_LIFE_SCIENCES", "TECHNOLOGY",
              "TELECOMMUNICATIONS", "ENERGY_UTILITIES", "MANUFACTURING", "RETAIL_CONSUMER", "PROFESSIONAL_SERVICES",
              "PUBLIC_SECTOR", "OTHER")
ORGANISATION_SIZES = ("1-49", "50-249", "250-999", "1000-4999", "5000+")
_HOST = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_PHONE = re.compile(r"^\+?[0-9][0-9 ().\-/]*[0-9]$")
WEBSITE_HINT = "must be a web address such as https://example.com"


def _website(v: str | None) -> str | None:
    """An organisation's website as https://host[/path]: a bare domain gets https://; only http(s), a public-looking
    host name and no credentials are accepted."""
    if v is None or not v.strip():
        return None
    v = v.strip()
    if _CONTROL.search(v) or any(c.isspace() for c in v):
        raise ValueError(WEBSITE_HINT)
    url = v if re.match(r"^https?://", v, re.IGNORECASE) else f"https://{v}"
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        raise ValueError(WEBSITE_HINT) from None
    if (parts.scheme.lower() not in ("http", "https") or parts.username or parts.password
            or not _HOST.match((parts.hostname or "").lower()) or len(url) > 300):
        raise ValueError(WEBSITE_HINT)
    return url


def _phone(v: str) -> str:
    v = " ".join(v.split())
    digits = sum(c.isdigit() for c in v)
    if not _PHONE.match(v) or not 6 <= digits <= 20:
        raise ValueError("must be a phone number, such as +44 20 7946 0000")
    return v


class OrganisationDetails(BaseModel):
    """The organisation a registrant registers: created PENDING_REVIEW once the email is verified."""
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
    website: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None
    country: str = Field(pattern=r"^[A-Za-z]{2}$")
    industry: Literal[INDUSTRIES]
    size: Literal[ORGANISATION_SIZES]
    phone: Annotated[str, StringConstraints(strip_whitespace=True, min_length=6, max_length=40)]
    address: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None

    @field_validator("name", "address")
    @classmethod
    def plain_text(cls, v):
        return _plain(v) or None  # a blank address is no address; a name is at least 2 characters already

    @field_validator("website")
    @classmethod
    def website_url(cls, v):
        return _website(v)

    @field_validator("phone")
    @classmethod
    def phone_number(cls, v):
        return _phone(v)

    @field_validator("country")
    @classmethod
    def country_code(cls, v):
        return v.upper()

    def profile(self) -> dict:
        """The org_tenant profile columns (migration 0019) these details fill."""
        return {"website": self.website, "industry": self.industry, "size_band": self.size,
                "business_phone": self.phone, "business_address": self.address or None}


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014
    display_name: Name
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)  # never trimmed; capped so hashing stays cheap
    accept_terms: bool
    accept_privacy: bool
    organisation: OrganisationDetails
    job_title: Name | None = None

    @field_validator("display_name", "job_title")
    @classmethod
    def plain_text(cls, v):
        return _plain(v)

    @field_validator("email")
    @classmethod
    def email_length(cls, v):
        return _short_email(v)


class EmailIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr

    @field_validator("email")
    @classmethod
    def email_length(cls, v):
        return _short_email(v)


class VerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=10, max_length=128)
    # The password the registration was made with; required for a password registration (verify_email).
    password: str | None = Field(default=None, max_length=256)


class OnboardingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    onboarding_token: str = Field(min_length=10, max_length=128)
    # Required unless the registration already holds its organisation's details.
    organisation: OrganisationDetails | None = None
    display_name: Name | None = None
    job_title: Name | None = None
    accept_terms: bool = False
    accept_privacy: bool = False

    @field_validator("display_name", "job_title")
    @classmethod
    def plain_text(cls, v):
        return _plain(v)


class ResetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=10, max_length=128)
    new_password: str = Field(min_length=1, max_length=256)


TERMS_REQUIRED = {"error": "TERMS_REQUIRED", "message": "Accept the Terms of Service to create an account."}
PRIVACY_REQUIRED = {"error": "PRIVACY_REQUIRED", "message": "Accept the Privacy Policy to create an account."}
ACCOUNT_EXISTS = {"error": "ACCOUNT_EXISTS", "message": "An account with this email already exists. Sign in instead."}
PASSWORD_REQUIRED = {"error": "PASSWORD_REQUIRED", "message": "Enter the password you chose when you registered."}
PASSWORD_MISMATCH = {"error": "PASSWORD_MISMATCH", "message": "That isn't the password this registration was made with."}
REGISTRATION_LOCKED = {"error": "REGISTRATION_LOCKED", "message": "Too many incorrect passwords. Wait a few minutes, "
                                                                  "then try again."}
SSO_EMAIL_UNVERIFIED = {"error": "SSO_EMAIL_UNVERIFIED", "message": "The provider didn't confirm this email address, "
                        "so it can't be used to register. Register with your email address and a password instead."}


def _password_problem(password: str, email: str) -> dict | None:
    if not password_policy_ok(password):
        return {"error": "WEAK_PASSWORD", "message": WEAK_PASSWORD}
    if password.strip().lower() == email:
        return {"error": "WEAK_PASSWORD", "message": "Your password can't be your email address."}
    return None


# ---------------------------------------------------------------- endpoints
@router.post("/register", status_code=202)
def register(body: RegisterIn, request: Request, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    ratelimit.check(request, "register")
    _require_registration()
    if not body.accept_terms:
        raise HTTPException(422, TERMS_REQUIRED)
    if not body.accept_privacy:
        raise HTTPException(422, PRIVACY_REQUIRED)
    email = str(body.email).strip().lower()
    if problem := _password_problem(body.password, email):
        raise HTTPException(422, problem)
    _require_mail()
    password_hash = hash_password(body.password)  # in every branch, so each answers in about the same time
    with capability(db, "auth"):
        xact_lock(db, "account-email", sha256_hex(email))  # the lock account creation takes (routers/platform.py)
        actor = db.execute(select(Actor.actor_id).where(func.lower(Actor.email) == email)).first()
        reg = db.execute(select(AuthRegistration).where(AuthRegistration.email == email)
                         .with_for_update()).scalars().first()
        now = _now()
        if actor is not None or (reg is not None and reg.completed_at is not None):
            # Never reveal that the address is taken: the answer is the same, and its owner is told instead.
            if ratelimit.allow_key("already-registered", email, limit=3, window=3600):
                _send_later(tasks, _already_registered_email(email))
            audit(db, action="auth.registration_refused", object_type="LoginAttempt", object_id=_attempt_ref(email),
                  reason="ACCOUNT_EXISTS")
            db.commit()
            return {"status": "VERIFICATION_SENT", "email": email}
        if reg is not None and reg.email_verified_at is not None:
            # A verified registration is not overwritten by another registration of the same address.
            if ratelimit.allow_key("continue-registration", email, limit=3, window=3600):
                _send_later(tasks, _continue_registration_email(email, reg.display_name))
            audit(db, action="auth.registration_refused", object_type="Registration", object_id=reg.registration_id,
                  reason="ALREADY_VERIFIED")
            db.commit()
            return {"status": "VERIFICATION_SENT", "email": email}
        if reg is None:
            reg = AuthRegistration(email=email, display_name=body.display_name, created_at=now, failed_attempts=0)
            db.add(reg)
        # An unverified registration of this address is replaced: whoever verifies the email decides.
        org = body.organisation
        reg.display_name, reg.company_name, reg.job_title = body.display_name, org.name, body.job_title
        reg.organisation = org.model_dump()
        reg.password_hash, reg.provider, reg.identity_issuer, reg.identity_subject = password_hash, None, None, None
        reg.terms_version, reg.terms_accepted_at, reg.privacy_accepted_at, reg.updated_at = terms_version(), now, now, now
        reg.failed_attempts, reg.locked_until = 0, None
        db.flush()
        # Links already sent stop working whatever happens next: they were sent for what the registration held before.
        _retire_tokens(db, "VERIFY_EMAIL", registration_id=reg.registration_id)
        if _recent(db, "VERIFY_EMAIL", registration_id=reg.registration_id) < EMAILS_PER_HOUR:
            raw = new_token(db, "VERIFY_EMAIL", VERIFY_TTL, registration_id=reg.registration_id)
            _send_later(tasks, _verification_email(email, reg.display_name, raw))
        audit(db, action="auth.registration_requested", object_type="Registration", object_id=reg.registration_id,
              new="PENDING_VERIFICATION", reason=f"terms {reg.terms_version}")
        db.commit()
    return {"status": "VERIFICATION_SENT", "email": email}


def send_verification(db: Session, tasks: BackgroundTasks, reg: AuthRegistration) -> None:
    """A new verification link for an unverified registration (at most EMAILS_PER_HOUR an hour)."""
    if _recent(db, "VERIFY_EMAIL", registration_id=reg.registration_id) >= EMAILS_PER_HOUR:
        return
    _retire_tokens(db, "VERIFY_EMAIL", registration_id=reg.registration_id)
    raw = new_token(db, "VERIFY_EMAIL", VERIFY_TTL, registration_id=reg.registration_id)
    _send_later(tasks, _verification_email(reg.email, reg.display_name, raw))


@router.post("/register/resend", status_code=202)
def resend_verification(body: EmailIn, request: Request, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """A new verification link for a pending, unverified registration. Same answer for every address."""
    ratelimit.check(request, "register")
    _require_registration()
    _require_mail()
    email = str(body.email).strip().lower()
    with capability(db, "auth"):
        reg = pending_registration(db, email)
        if reg is not None and reg.email_verified_at is None and reg.password_hash:  # only these verify by link
            send_verification(db, tasks, reg)
            audit(db, action="auth.verification_resent", object_type="Registration", object_id=reg.registration_id)
        db.commit()
    return {"status": "VERIFICATION_SENT", "email": email}


def _confirm_registrant(db: Session, reg: AuthRegistration, password: str | None) -> None:
    """Whoever completes a registration from its emailed link must also know the password it was made with. The link
    alone proves only access to the mailbox: without this, anyone could register someone else's address with a password
    of their own and wait for its owner to open the link (account pre-hijacking). Every refusal here leaves the link
    usable; wrong passwords count towards the registration's lockout, as at sign-in (pending_sign_in)."""
    if not reg.password_hash:
        # Begun with a provider that didn't vouch for the address (before app/federation.py required that): the link
        # can't show that the provider's identity belongs to the mailbox's owner.
        raise HTTPException(409, SSO_EMAIL_UNVERIFIED)
    if not password:
        raise HTTPException(422, PASSWORD_REQUIRED)
    now = _now()
    if reg.locked_until and ensure_utc(reg.locked_until) > now:
        check_password(password, _DUMMY_HASH)
        audit(db, action="auth.verification_refused", object_type="Registration", object_id=reg.registration_id,
              reason="LOCKED")
        db.commit()
        raise HTTPException(403, REGISTRATION_LOCKED)
    if not check_password(password, reg.password_hash):
        reg.failed_attempts += 1
        locked = reg.failed_attempts >= MAX_FAILURES
        if locked:
            reg.locked_until, reg.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
        audit(db, action="auth.verification_refused", object_type="Registration", object_id=reg.registration_id,
              new="LOCKED" if locked else None, reason="PASSWORD_MISMATCH")
        db.commit()
        raise HTTPException(403, PASSWORD_MISMATCH)
    reg.failed_attempts, reg.locked_until = 0, None


@router.post("/register/verify")
def verify_email(body: VerifyIn, request: Request, db: Session = Depends(get_db)):
    ratelimit.check(request, "verify")
    _require_registration()  # switched off, a pending registration no longer creates an organisation either
    with capability(db, "auth"):
        reg = _locked_registration(db, body.token, "VERIFY_EMAIL")  # the address, then the registration, then the link
        tok = _live_token(db, body.token, "VERIFY_EMAIL") if reg else None
        if tok is None or reg is None or tok.registration_id != reg.registration_id or reg.completed_at is not None:
            raise HTTPException(400, TOKEN_INVALID)
        _confirm_registrant(db, reg, body.password)  # before the link is used, so a refusal leaves it working
        now = _now()
        tok.used_at = now
        if reg.email_verified_at is None:
            reg.email_verified_at, reg.updated_at = now, now
            audit(db, action="auth.email_verified", object_type="Registration", object_id=reg.registration_id,
                  new="VERIFIED")
        details = _held_details(reg)
        if details is not None and not reg.identity_subject:
            # The registration is complete: the organisation (PENDING_REVIEW) and the account, in this transaction. No
            # session: the person signs in with their password.
            t, actor = complete_registration(db, reg, OrganisationDetails.model_validate(details))
            db.commit()
            return {"status": "REGISTERED", "email": reg.email, "display_name": actor.display_name,
                    "organisation": {"name": t.legal_name, "status": t.status}}
        # A registration without organisation details: sign-in with the password continues to onboarding.
        db.commit()
        return {"status": "VERIFIED", **registration_view(reg)}


def complete_registration(db: Session, reg: AuthRegistration, details: OrganisationDetails, *,
                          display_name: str | None = None, job_title: str | None = None) -> tuple[Tenant, Actor]:
    """Turn a verified registration into its organisation and account, in the caller's transaction (which commits):

    * the organisation, PENDING_REVIEW, with its first legal entity and the profile the registrant gave;
    * the account (HUMAN) with the registration's password hash and/or federated identity;
    * its single role, Organisation Admin (TENANT_OWNER) of that organisation only, in the role registry (source
      SELF_REGISTRATION). Never a platform role: no API grants SUPER_ADMIN (routers/platform.py).

    409 ACCOUNT_EXISTS if the address (or the federated identity) already belongs to an account. Call under the `auth`
    capability with the registration locked, its address's account-email lock taken before it (_locked_registration)."""
    from .routers.platform import EntitySpec, _add_account, _email_taken, provision_organisation, provisioning_cell
    now = _now()
    if _email_taken(db, reg.email):
        raise HTTPException(409, ACCOUNT_EXISTS)
    if reg.identity_subject and db.execute(select(AuthIdentity.identity_id).where(
            AuthIdentity.issuer == reg.identity_issuer, AuthIdentity.subject == reg.identity_subject)).first():
        raise HTTPException(409, {"error": "ACCOUNT_EXISTS",
                                  "message": "This sign-in is already connected to an account. Sign in instead."})
    cell = provisioning_cell(db)
    t = provision_organisation(db, cell, legal_name=details.name, entity=EntitySpec(legal_name=details.name,
                                                                                    country=details.country),
                               actor=None, action="organisation.self_registered", status=ORG_PENDING_REVIEW,
                               profile=details.profile(),
                               reason=f"Organisation {details.name} registered by self-service registration in "
                                      f"{cell.cell_id}; awaiting review")
    actor = Actor(tenant_id=t.tenant_id, actor_type="HUMAN", display_name=display_name or reg.display_name,
                  email=reg.email, roles=[], job_title=job_title or reg.job_title,
                  authority_basis="Self-registered; Organisation Admin of the organisation it registered")
    _add_account(db, actor)
    provision_roles(db, actor, [ORG_ADMIN_ROLE], source="SELF_REGISTRATION",
                    reason="Self-service registration: Organisation Admin of the organisation it registered")
    if reg.password_hash:
        db.add(AuthCredential(actor_id=actor.actor_id, password_hash=reg.password_hash, must_change=False))
    if reg.identity_subject:
        db.add(AuthIdentity(actor_id=actor.actor_id, provider=reg.provider or "oidc", issuer=reg.identity_issuer,
                            subject=reg.identity_subject, email_at_link=reg.email, created_at=now))
    reg.completed_at, reg.actor_id, reg.updated_at = now, actor.actor_id, now
    reg.job_title, reg.company_name, reg.organisation = actor.job_title, details.name, details.model_dump()
    audit(db, action="account.self_registered", object_type="Actor", object_id=actor.actor_id, actor=actor,
          tenant_id=t.tenant_id, new=ORG_ADMIN_ROLE,
          reason=f"Registration {reg.registration_id}; terms {reg.terms_version}; organisation awaiting review")
    db.flush()
    return t, actor


@router.post("/onboarding")
def complete_onboarding(body: OnboardingIn, request: Request, response: Response, db: Session = Depends(get_db)):
    """Take a verified registration's organisation details, create its organisation (PENDING_REVIEW) and account
    (complete_registration) and sign it in: the session sees the review status only until the organisation is approved.
    Authorised by the one-time onboarding token alone (handed over only after the email was verified and the password
    or federated identity was proved)."""
    ratelimit.check(request, "onboarding")
    _require_registration()
    with capability(db, "auth"):
        reg = _locked_registration(db, body.onboarding_token, "ONBOARDING")  # as verify_email: address, row, token
        tok = _live_token(db, body.onboarding_token, "ONBOARDING") if reg else None
        if (tok is None or reg is None or tok.registration_id != reg.registration_id or reg.completed_at is not None
                or reg.email_verified_at is None):
            raise HTTPException(400, {"error": "TOKEN_INVALID",
                                      "message": "Your setup session has expired. Sign in again to continue."})
        held = _held_details(reg)
        details = body.organisation or (OrganisationDetails.model_validate(held) if held else None)
        if details is None:
            raise HTTPException(422, {"error": "ORGANISATION_REQUIRED", "message": "Enter your organisation's details."})
        now = _now()
        if reg.terms_accepted_at is None:
            if not body.accept_terms:
                raise HTTPException(422, {**TERMS_REQUIRED, "message": "Accept the Terms of Service to continue."})
            reg.terms_version, reg.terms_accepted_at = terms_version(), now
        if reg.privacy_accepted_at is None:
            if not body.accept_privacy:
                raise HTTPException(422, {**PRIVACY_REQUIRED, "message": "Accept the Privacy Policy to continue."})
            reg.privacy_accepted_at = now
        _t, actor = complete_registration(db, reg, details, display_name=body.display_name,
                                          job_title=body.job_title)
        tok.used_at = now
        db.flush()
        out = start_session(db, actor, request,
                            reason="first sign-in after self-service registration; organisation pending review")
    # The answer carries the new session's bearer token: never cached, as the sign-in answer (app/auth.py login).
    response.headers["Cache-Control"] = "no-store"
    return out


@router.post("/password-reset/request", status_code=202)
def request_password_reset(body: EmailIn, request: Request, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Email a reset link to an active organisation account with this address. The answer never says whether one
    exists; an unverified registration gets a fresh verification link instead."""
    ratelimit.check(request, "reset")
    _require_mail()
    email = str(body.email).strip().lower()
    outcome = "UNKNOWN_ACCOUNT"
    with capability(db, "auth"):
        actor = db.execute(select(Actor).where(func.lower(Actor.email) == email)).scalars().first()
        if actor is not None:
            set_tenant_scope(db, actor.tenant_id)
            if not actor.tenant_id:
                outcome = "PLATFORM_ACCOUNT"  # operator-controlled recovery only
            elif actor.actor_type not in INTERACTIVE_TYPES or actor.status != ACCOUNT_ACTIVE:
                outcome = "NOT_ELIGIBLE"
            elif not tenant_signin_allowed(db, actor):  # a pending organisation's people may reset their password
                outcome = "ORGANISATION_SUSPENDED"
            elif _recent(db, "RESET_PASSWORD", actor_id=actor.actor_id) >= RESETS_PER_HOUR:
                outcome = "THROTTLED"
            else:
                _retire_tokens(db, "RESET_PASSWORD", actor_id=actor.actor_id)
                raw = new_token(db, "RESET_PASSWORD", RESET_TTL, actor_id=actor.actor_id)
                _send_later(tasks, _reset_email(email, actor.display_name, raw))
                outcome = "SENT"
            audit(db, action="auth.password_reset_requested", object_type="Actor", object_id=actor.actor_id,
                  actor=actor, tenant_id=actor.tenant_id, reason=outcome)
        else:
            reg = pending_registration(db, email)
            if reg is not None and reg.email_verified_at is None and self_registration_enabled():
                send_verification(db, tasks, reg)
                outcome = "REGISTRATION_UNVERIFIED"
            audit(db, action="auth.password_reset_requested", object_type="LoginAttempt",
                  object_id=_attempt_ref(email), reason=outcome)
        db.commit()
    return {"status": "RESET_SENT"}


def _organisation_still_open(db: Session, actor: Actor) -> bool:
    """Whether the actor's organisation still lets its people sign in, read again with its row FOR SHARE (as a password
    sign-in reads it, app/auth.py tenant_status), after the credential is locked: the order sign-in takes them in. A
    suspension updates that row first, so it either waits for this link and then ends the person's sessions, or this
    link waits and is refused. Read without the lock, a suspension committed in between let the link set a password or
    activate the account of a suspended organisation (16 December 2026)."""
    tenant_status(db, actor, lock=True)
    return tenant_signin_allowed(db, actor)


@router.post("/password-reset/confirm")
def confirm_password_reset(body: ResetIn, request: Request, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Set a new password with a reset link: clears any lockout and temporary-password flag and signs the account out
    everywhere. An account that signed in only through a provider gets a password this way."""
    ratelimit.check(request, "reset")
    with capability(db, "auth"):
        tok = _live_token(db, body.token, "RESET_PASSWORD")
        actor = db.get(Actor, tok.actor_id) if tok else None
        if tok is None or actor is None or actor.status != ACCOUNT_ACTIVE or not actor.tenant_id:
            raise HTTPException(400, TOKEN_INVALID)
        set_tenant_scope(db, actor.tenant_id)
        # The account row is read again FOR SHARE (row-level security needs the organisation scope for a locking read),
        # before the credential, as a deactivation locks them: it either waits for this reset or the reset waits and is
        # refused. Read without the lock, a deactivation committed in between let the link set the password of a
        # deactivated account, or give one that had none a password (16 December 2026).
        if (db.get(Actor, actor.actor_id, with_for_update={"read": True}, populate_existing=True) is None
                or actor.status != ACCOUNT_ACTIVE):
            raise HTTPException(400, TOKEN_INVALID)
        if not tenant_signin_allowed(db, actor):
            raise HTTPException(400, TOKEN_INVALID)
        if problem := _password_problem(body.new_password, (actor.email or "").lower()):
            raise HTTPException(422, problem)
        now = _now()
        cred = db.get(AuthCredential, actor.actor_id, with_for_update=True)
        if not _organisation_still_open(db, actor):
            raise HTTPException(400, TOKEN_INVALID)
        if cred is not None and check_password(body.new_password, cred.password_hash):
            raise HTTPException(422, {"error": "SAME_PASSWORD",
                                      "message": "Choose a new password that differs from the current one."})
        if cred is None:
            db.add(AuthCredential(actor_id=actor.actor_id, password_hash=hash_password(body.new_password),
                                  must_change=False, failed_attempts=0, updated_at=now))
        else:
            cred.password_hash, cred.must_change, cred.updated_at = hash_password(body.new_password), False, now
            cred.failed_attempts, cred.locked_until = 0, None
        tok.used_at = now
        _retire_tokens(db, "ADMIN_ENROLMENT", actor_id=actor.actor_id)  # the password is set: no enrolment link remains
        revoked = 0
        for s in db.execute(select(AuthSession).where(AuthSession.actor_id == actor.actor_id,
                                                      AuthSession.revoked_at.is_(None))).scalars():
            s.revoked_at, revoked = now, revoked + 1
        audit(db, action="auth.password_reset", object_type="Actor", object_id=actor.actor_id, actor=actor,
              tenant_id=actor.tenant_id, reason=f"{revoked} session(s) revoked")
        db.commit()
        if actor.email:
            _send_later(tasks, _password_changed_email(actor.email, actor.display_name))
    return {"status": "PASSWORD_RESET"}


@router.post("/admin-enrolment/confirm")
def confirm_admin_enrolment(body: ResetIn, request: Request, db: Session = Depends(get_db)):
    """An appointed Organisation Admin activates their account with the single-use link emailed to them
    (app/routers/platform.py) and chooses their first password. Nobody else ever knew a password for the account. The
    link works once, only while it is unexpired and the account has no password yet, and only for an active account of
    an organisation whose people may sign in; every refusal is the same TOKEN_INVALID. No session is started: the person
    signs in. Audited as auth.admin_enrolment_completed."""
    ratelimit.check(request, "admin-enrolment")
    with capability(db, "auth"):
        tok = _live_token(db, body.token, "ADMIN_ENROLMENT")
        actor = db.get(Actor, tok.actor_id) if tok else None
        if (tok is None or actor is None or actor.status != ACCOUNT_ACTIVE or not actor.tenant_id
                or actor.actor_type not in INTERACTIVE_TYPES):
            raise HTTPException(400, TOKEN_INVALID)
        set_tenant_scope(db, actor.tenant_id)
        # The account row is read again FOR SHARE, as password-reset confirmation reads it (under the organisation's
        # scope, which row-level security needs for a locking read), before the credential: a deactivation locks the
        # account first, so it either waits for this enrolment or the enrolment waits and is refused. An appointed admin
        # has no credential row yet to serialise on. Read without the lock, a deactivation committed in between let the
        # link set the first password of a deactivated account (16 December 2026).
        if (db.get(Actor, actor.actor_id, with_for_update={"read": True}, populate_existing=True) is None
                or actor.status != ACCOUNT_ACTIVE):
            raise HTTPException(400, TOKEN_INVALID)
        if not tenant_signin_allowed(db, actor):
            raise HTTPException(400, TOKEN_INVALID)
        cred = db.get(AuthCredential, actor.actor_id, with_for_update=True)
        if not _organisation_still_open(db, actor):
            raise HTTPException(400, TOKEN_INVALID)
        now = _now()
        if cred is not None:  # already activated (e.g. through a password reset): the link is spent, nothing changes
            tok.used_at = now
            db.commit()
            raise HTTPException(400, TOKEN_INVALID)
        if problem := _password_problem(body.new_password, (actor.email or "").lower()):
            raise HTTPException(422, problem)
        db.add(AuthCredential(actor_id=actor.actor_id, password_hash=hash_password(body.new_password),
                              must_change=False, failed_attempts=0, updated_at=now))
        tok.used_at = now
        revoked = 0
        for s in db.execute(select(AuthSession).where(AuthSession.actor_id == actor.actor_id,
                                                      AuthSession.revoked_at.is_(None))).scalars():
            s.revoked_at, revoked = now, revoked + 1
        audit(db, action="auth.admin_enrolment_completed", object_type="Actor", object_id=actor.actor_id, actor=actor,
              tenant_id=actor.tenant_id, new="PASSWORD_SET", reason=f"enrolment link used; {revoked} session(s) revoked")
        db.commit()
        return {"status": "ENROLMENT_COMPLETE", "email": actor.email}


@router.get("/options")
def auth_options():
    """What the sign-in and registration pages may offer: whether self-registration and password reset are available,
    which federated providers are configured, and the terms version a registrant accepts. No account data."""
    from .federation import provider_options
    mail = mailer.deliverable() and links_safe()
    return {"self_registration": self_registration_enabled() and mail, "password_reset": mail,
            "providers": provider_options(), "terms_version": terms_version(),
            # Development only: where verification and reset emails go instead of being sent.
            "development_outbox": mailer.mode() == "outbox"}
