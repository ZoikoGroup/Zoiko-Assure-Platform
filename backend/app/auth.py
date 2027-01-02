"""Interactive authentication: password sign-in, signed session tokens, logout (ZA-IAM-001 baseline).

* Passwords are hashed with scrypt (stdlib) and a per-credential salt; comparison is constant-time.
* A session token is 32 random bytes, returned once at sign-in. The server-side ``AuthSession`` row keeps only its
  SHA-256 (``token_hash``), so neither the database nor any key on disk can re-create a live token, and logout or
  revocation takes effect on the next request (ZA-IAM-001 §05, §22).
* Only HUMAN and EXTERNAL_AUDITOR actors may sign in interactively; agents and services never
  hold passwords (INV-01 — they cannot become the accountable authoriser by logging in).
* Repeated failures lock the credential temporarily. Unknown, non-interactive, locked and wrong-password attempts get
  the same answer after the same work, so neither the message nor the timing reveals whether an account exists or is
  locked (ZA-IAM-001 §03); the reason class goes to the security audit only (§21 identity.authentication_failed).

Production replaces this module with OIDC/SAML federation + SCIM; the ``Ctx`` contract is unchanged.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mfa_pause, ratelimit
from .db import capability, get_db, set_principal, set_system_scope, set_tenant_scope
from .iam import record_sessions_revoked
from .models import (ACCOUNT_ACTIVE, ORG_ACTIVE, ORG_PENDING_REVIEW, ORG_REJECTED, Actor, AuthCredential, AuthIdentity,
                     AuthSession, Tenant)
from .platform import audit, ensure_utc

INTERACTIVE_TYPES = {"HUMAN", "EXTERNAL_AUDITOR"}
SESSION_HOURS = int(os.environ.get("ZA_SESSION_HOURS", "8"))
MAX_FAILURES = 5
LOCK_MINUTES = 15
MIN_PASSWORD = 10
# Demo/dev only and off by default. There is deliberately no built-in demo password: demo sign-in exists only when
# ZA_DEMO_MODE=1 *and* a locally chosen ZA_DEMO_PASSWORD are both set.
DEMO_MODE = os.environ.get("ZA_DEMO_MODE", "0") == "1"
DEMO_PASSWORD = os.environ.get("ZA_DEMO_PASSWORD", "")
TOKEN_BYTES = 32


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(dk) // 2)
        return hmac.compare_digest(got.hex(), dk)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))  # equalises timing for unknown accounts


def password_policy_ok(pw: str) -> bool:
    return len(pw) >= MIN_PASSWORD and pw.lower() != pw and pw.upper() != pw and any(c.isdigit() for c in pw)


def generate_password() -> str:
    """A strong random password that satisfies the password policy (used for one-time temporary passwords)."""
    while True:
        pw = secrets.token_urlsafe(18)
        if password_policy_ok(pw):
            return pw


def tenant_status(db: Session, actor: Actor, *, lock: bool = False) -> str | None:
    """The actor's organisation status (models.py ORG_*), or None for platform staff, who have no organisation. An
    organisation the actor's scope cannot read counts as missing (""). Callers stamp the actor's tenant scope first
    (org_tenant is tenant-scoped under RLS).

    `lock` (sign-in): the organisation row is read FOR SHARE (PostgreSQL) and stays locked until this transaction ends.
    A suspension updates that row before it revokes the organisation's sessions (routers/platform.py set_status), so
    the two run one after the other: a sign-in that waited sees SUSPENDED, and a suspension that waited revokes the
    session the sign-in created."""
    if not actor.tenant_id:
        return None
    t = db.get(Tenant, actor.tenant_id, with_for_update={"read": True} if lock else None, populate_existing=lock)
    return t.status if t is not None else ""


# What an organisation status (tenant_status) allows its people. None: platform staff, who have no organisation.
ACTIVE_STATUSES = (None, ORG_ACTIVE)  # may act
SIGN_IN_STATUSES = (None, ORG_ACTIVE, ORG_PENDING_REVIEW)  # may hold a session


def tenant_active(db: Session, actor: Actor) -> bool:
    """Platform staff have no tenant; a tenant actor may act only while its organisation is ACTIVE."""
    return tenant_status(db, actor) in ACTIVE_STATUSES


def tenant_signin_allowed(db: Session, actor: Actor) -> bool:
    """Whether the actor may hold a session: its organisation is ACTIVE, or PENDING_REVIEW. A pending organisation's
    people sign in only to see that it awaits review; every API route refuses them until it is approved
    (app/security.py get_ctx). SUSPENDED and REJECTED organisations' people cannot sign in."""
    return tenant_status(db, actor) in SIGN_IN_STATUSES


ORGANISATION_SUSPENDED = "Sign-in is disabled because this organisation is suspended"
ORGANISATION_REJECTED = {"error": "ORGANISATION_REJECTED",
                         "message": "This organisation's registration was not approved, so its accounts cannot sign in. "
                                    "Contact Zoiko Assure support if you think this is a mistake."}


def refused_organisation(status: str | None) -> HTTPException:
    """The sign-in refusal for an organisation whose people cannot sign in (after the password was verified)."""
    if status == ORG_REJECTED:
        return HTTPException(403, ORGANISATION_REJECTED)
    return HTTPException(403, ORGANISATION_SUSPENDED)


# ---------------------------------------------------------------- tokens
def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(session: AuthSession) -> str:
    """A new bearer token for `session`, which keeps only its hash. Call before the session row is committed; the token
    is returned to the caller once and is never stored or logged."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    session.token_hash = token_hash(token)
    return token


def resolve_token(db: Session, token: str) -> tuple[Actor, AuthSession]:
    """The live session a bearer token names, and its actor; the database context then names that principal. Call inside
    ``capability(db, "auth")``: the identity tables are unreachable otherwise (migration 0007)."""
    actor, sess, _status = resolve_token_with_status(db, token)
    return actor, sess


def resolve_token_with_status(db: Session, token: str) -> tuple[Actor, AuthSession, str | None]:
    """resolve_token, also returning the organisation status it checked (tenant_status; None for platform staff).

    T4.3: the status is read once, in this request's transaction, under the principal's own database context (stamped
    just before), and the caller decides what else that status allows from the same read (app/security.py get_ctx:
    the pending-review and suspension refusals) instead of reading the organisation row again. Nothing is kept: every
    other tenant_status call, and every later request, reads the row again."""
    if not token or len(token) > 128:
        raise HTTPException(401, "Invalid session token")
    sess = db.execute(select(AuthSession).where(AuthSession.token_hash == token_hash(token))).scalars().first()
    if sess is None:
        raise HTTPException(401, "Invalid session token")
    if sess.revoked_at or ensure_utc(sess.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(401, "Session is no longer valid; sign in again")
    actor = db.get(Actor, sess.actor_id)
    if not actor:
        raise HTTPException(401, "Unknown actor")
    if actor.status != ACCOUNT_ACTIVE:  # SA5 BE-02: refused on every request, even for a session that escaped revocation
        raise HTTPException(401, "Session is no longer valid; sign in again")
    set_principal(db, actor.tenant_id, actor.actor_id, sess.session_id, actor.actor_type)
    # A session of a PENDING_REVIEW organisation stays valid (its holder sees the review status); what it may reach is
    # decided per request (app/security.py get_ctx). SUSPENDED and REJECTED end it.
    status = tenant_status(db, actor)
    if status not in SIGN_IN_STATUSES:  # tenant_signin_allowed, on this read
        raise HTTPException(401, "Your organisation's access is suspended")
    return actor, sess, status


def bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


# ---------------------------------------------------------------- sign-in MFA for the platform's Super Admins (D2)
# The permissions whose holders must confirm every sign-in with a registered security key: a session signed in with a
# password only reaches nothing but setting up and making that confirmation (app/security.py MFA_SETUP_ROUTES) until it
# has been confirmed (POST /auth/step-up replaces it with a session carrying step_up_at). There is no password-only
# fallback, and recovery of lost keys is the independent, key-approved recovery of app/step_up.py.
MFA_PERMISSIONS = frozenset({"manage_organisations"})


def mfa_applies(db: Session, actor: Actor) -> bool:
    """Whether `actor` is an account that signs in with a password *and* a security key: a HUMAN platform principal (no
    organisation) with a role in force that confers one of MFA_PERMISSIONS. Read from the role registry on every
    request, so a role granted later makes it apply at once. Call with the actor's own scope stamped (resolve_token
    does)."""
    if actor.tenant_id is not None or actor.actor_type != "HUMAN":
        return False
    from .iam import active_assignments, role_permissions
    return any(role_permissions(a.role_code) & MFA_PERMISSIONS for a in active_assignments(db, actor))


def mfa_required(db: Session, actor: Actor) -> bool:
    """Whether `actor` must confirm its sign-in with a security key now (mfa_applies). Not while the TEMPORARY
    local-development pause is in effect (app/mfa_pause.py: ZA_DEV_PAUSE_SUPER_ADMIN_MFA=1, ZA_ENVIRONMENT=development,
    localhost only), which every enforcement of the sign-in confirmation reads through here (app/security.py get_ctx,
    _change_password, mfa_state)."""
    if actor.tenant_id is not None or actor.actor_type != "HUMAN" or mfa_pause.paused():
        return False
    return mfa_applies(db, actor)


def active_key_count(db: Session, actor_id: str) -> int:
    """How many security keys `actor_id` has enrolled and not revoked. Call inside ``capability(db, "auth")``."""
    from sqlalchemy import func
    from .models import AuthWebauthnCredential
    return db.execute(select(func.count()).select_from(AuthWebauthnCredential).where(
        AuthWebauthnCredential.actor_id == actor_id, AuthWebauthnCredential.revoked_at.is_(None))).scalar() or 0


def mfa_state(db: Session, actor: Actor, sess: AuthSession) -> dict:
    """What a session still owes before it may act: {"required": the account must confirm sign-in with a key,
    "verified": this session has, "enrolled": the account has a key to do it with}. Call inside the `auth` capability."""
    required = mfa_required(db, actor)
    if not required and mfa_pause.paused() and mfa_applies(db, actor):
        # The local development pause (app/mfa_pause.py): nothing is asked of the session, and the app is told why.
        return {"required": False, "verified": sess.step_up_at is not None,
                "enrolled": active_key_count(db, actor.actor_id) > 0, "paused": True}
    return {"required": required, "verified": sess.step_up_at is not None,
            "enrolled": active_key_count(db, actor.actor_id) > 0 if required else None}


# ---------------------------------------------------------------- demo credentials
def _sees_identity_links(db: Session) -> bool:
    """Whether this session sees every identity-provider link: the migration role always does, the runtime role only
    inside a signed ``auth`` capability (migration 0018, FORCE RLS). Anywhere else a missing link proves nothing."""
    from .db import IS_POSTGRES, admin_engine
    return (not IS_POSTGRES or "auth" in db.info.get("caps", ())
            or (admin_engine is not None and db.get_bind() is admin_engine))


def demo_fixture_account(db: Session, a: Actor | None) -> bool:
    """Whether ``a`` is one of the synthetic Customer Zero sign-in accounts (app/seed.py DEMO_ACCOUNTS) exactly as the
    fixture defines it: its fixed id, type, reserved-domain address, organisation (none for the content staff) and
    name, active, and linked to no identity provider. Fails closed: anything else, including a fixture account that has
    since changed or a session that cannot see identity links, is not a demo account. No real, self-registered, Super
    Admin, bootstrap, federated or deactivated account ever qualifies."""
    from .seed import DEMO_ACCOUNTS, demo_email
    d = DEMO_ACCOUNTS.get(a.actor_id) if a is not None else None
    if d is None or d.actor_type not in INTERACTIVE_TYPES:
        return False
    if (a.actor_type, a.tenant_id, a.email, a.display_name, a.status) != (
            d.actor_type, d.tenant_id, demo_email(d.actor_id), d.display_name, ACCOUNT_ACTIVE):
        return False
    if not _sees_identity_links(db):
        return False
    return db.execute(select(AuthIdentity.identity_id).where(AuthIdentity.actor_id == a.actor_id).limit(1)).first() is None


def ensure_demo_credentials(db: Session) -> None:
    """Demo mode only: give the locally configured demo password to each synthetic Customer Zero sign-in account
    (demo_fixture_account) that has no password. No other account ever gets it, an account linked to an identity
    provider never does, and an existing password is never replaced. Must change on first use is not forced so the demo
    stays usable; production disables ZA_DEMO_MODE and provisions via SCIM/IdP. An error commits nothing."""
    if not DEMO_MODE:
        return
    if not DEMO_PASSWORD:
        logging.getLogger(__name__).warning("ZA_DEMO_MODE=1 but ZA_DEMO_PASSWORD is not set: no demo credentials created")
        return
    from .seed import DEMO_ACCOUNTS
    for aid, d in DEMO_ACCOUNTS.items():
        if d.actor_type not in INTERACTIVE_TYPES or db.get(AuthCredential, aid) is not None:
            continue  # the service and the agent never sign in; an existing password is kept as it is
        a = db.get(Actor, aid)
        if a is None:
            continue  # not seeded
        if not demo_fixture_account(db, a):
            logging.getLogger(__name__).warning("Demo account %s is changed, deactivated or linked to an identity "
                                                "provider: no demo password set", aid)
            continue
        db.add(AuthCredential(actor_id=aid, password_hash=hash_password(DEMO_PASSWORD)))
    db.commit()


# ---------------------------------------------------------------- API
router = APIRouter(prefix="/auth")


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    email: str
    password: str
    # Connects a federated identity to this account once the password is verified (app/federation.py link_identity):
    # the one-time ticket a federated sign-in returned when its email already belonged to an account.
    link_ticket: str | None = Field(default=None, max_length=128)


def _actor_view(db: Session, a: Actor) -> dict:
    """The signed-in principal as GET /me reports it (app/iam.py ``principal_view``: roles and permissions from the role
    registry, entity-scoped ones under role_assignments), plus its organisation's name and whether it must change its
    password before continuing."""
    from .iam import principal_view
    d = principal_view(db, a)
    t = db.get(Tenant, a.tenant_id) if a.tenant_id else None
    d["tenant_name"] = t.legal_name if t else "Zoiko content/platform operations"
    # PENDING_REVIEW: the organisation awaits approval and every API route refuses its people (app/security.py), so the
    # app shows its review status only. None for platform staff.
    d["tenant_status"] = t.status if t else None
    d["tenant_created_at"] = t.created_at if t else None
    cred = db.get(AuthCredential, a.actor_id)
    d["must_change_password"] = bool(cred and cred.must_change)
    return d


def _attempt_ref(email: str) -> str:
    """Pseudonymous correlation of attempts on an identifier that matches no account; the identifier is not stored."""
    return "email-sha256:" + hashlib.sha256(email.encode()).hexdigest()[:32]


def _login_failed(db: Session, reason_class: str, *, actor: Actor | None = None, email: str = "",
                  locked: bool = False) -> HTTPException:
    """Record ZA-IAM-001 §21 identity.authentication_failed (as ``auth.login_failed``; reason class only, never the
    password) and return the single generic answer every failed sign-in gets."""
    audit(db, action="auth.login_failed", object_type="Actor" if actor else "LoginAttempt",
          object_id=actor.actor_id if actor else _attempt_ref(email), actor=actor,
          tenant_id=actor.tenant_id if actor else None, new="LOCKED" if locked else None, reason=reason_class)
    db.commit()
    return HTTPException(401, "Email or password is incorrect")


# Every endpoint here reads or writes the identity tables, so each runs under the signed `auth` capability; nothing
# else in the API holds it (migration 0007).
@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    with ratelimit.failures(request, "login"), capability(db, "auth"):
        out = _login(body, request, db)
    # The answer carries the new session's bearer token: no browser or proxy cache keeps it, as for the step-up answer
    # and the recovery code (app/step_up.py).
    response.headers["Cache-Control"] = "no-store"
    return out


def _login(body: LoginIn, request: Request, db: Session):
    email = body.email.strip().lower()
    actor = db.execute(select(Actor).where(Actor.email == email)).scalars().first()
    now = datetime.now(timezone.utc)
    if not actor:
        # A self-service registration that is not an account yet (app/registration.py): with the right password it
        # answers "verify your email" or hands over to onboarding; otherwise the same generic failure as below.
        from .registration import pending_sign_in
        pending = pending_sign_in(db, email, body.password)
        if pending is not None:
            return pending
        check_password(body.password, _DUMMY_HASH)
        raise _login_failed(db, "UNKNOWN_ACCOUNT", email=email)
    set_tenant_scope(db, actor.tenant_id)  # audit rows are tenant-scoped under RLS
    # One attempt at a time per credential: concurrent guesses cannot outrun the failure counter.
    cred = db.get(AuthCredential, actor.actor_id, with_for_update=True)
    if not cred or actor.actor_type not in INTERACTIVE_TYPES:
        check_password(body.password, _DUMMY_HASH)
        raise _login_failed(db, "NOT_INTERACTIVE" if actor.actor_type not in INTERACTIVE_TYPES else "NO_CREDENTIAL",
                            actor=actor)
    # SA5 BE-02: a deactivated account gets the same answer as a wrong password. The status is read again now that the
    # credential row is locked: deactivation locks it too (app/iam.py), so a sign-in that waited for a deactivation
    # sees it, and a deactivation that waited for a sign-in revokes the session that sign-in created.
    if db.execute(select(Actor.status).where(Actor.actor_id == actor.actor_id)).scalar() != ACCOUNT_ACTIVE:
        check_password(body.password, _DUMMY_HASH)
        raise _login_failed(db, "DEACTIVATED", actor=actor)
    if cred.locked_until and ensure_utc(cred.locked_until) > now:
        check_password(body.password, _DUMMY_HASH)  # same answer and the same work as a wrong password
        raise _login_failed(db, "LOCKED", actor=actor)
    if not check_password(body.password, cred.password_hash):
        cred.failed_attempts += 1
        locked = cred.failed_attempts >= MAX_FAILURES
        if locked:
            cred.locked_until, cred.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
        raise _login_failed(db, "BAD_PASSWORD", actor=actor, locked=locked)
    cred.failed_attempts, cred.locked_until = 0, None
    status = tenant_status(db, actor, lock=True)  # serialised with a suspension of the organisation (tenant_status)
    if not tenant_signin_allowed(db, actor):
        audit(db, action="auth.login_refused_rejected" if status == ORG_REJECTED else "auth.login_refused_suspended",
              object_type="Actor", object_id=actor.actor_id, actor=actor, tenant_id=actor.tenant_id)
        db.commit()
        raise refused_organisation(status)
    if body.link_ticket:  # the password is verified: connect the federated identity that asked for it (or refuse)
        from .federation import link_identity
        link_identity(db, actor, body.link_ticket)
    return start_session(db, actor, request,
                         reason="organisation pending review" if status == ORG_PENDING_REVIEW else None)


def start_session(db: Session, actor: Actor, request: Request, *, reason: str | None = None) -> dict:
    """Sign `actor` in: a new session and token, the ``auth.login`` audit record, committed. The caller has
    authenticated the actor and checked that the account and its organisation are active. Call inside
    ``capability(db, "auth")``. Used by password sign-in, the end of onboarding and federated sign-in."""
    # A new session (and session ID) on every sign-in: nothing the client presents is reused (ZA-IAM-001 §03 fixation).
    now = datetime.now(timezone.utc)
    sess = AuthSession(actor_id=actor.actor_id, expires_at=now + timedelta(hours=SESSION_HOURS),
                       user_agent=(request.headers.get("user-agent") or "")[:300])
    token = issue_token(sess)
    db.add(sess)
    db.flush()
    set_principal(db, actor.tenant_id, actor.actor_id, sess.session_id, actor.actor_type)  # its own registry rows are readable
    if mfa_pause.paused() and mfa_applies(db, actor):  # the record says the key was not asked for (app/mfa_pause.py)
        reason = "; ".join(filter(None, (reason, mfa_pause.AUDIT_NOTE)))
    audit(db, action="auth.login", object_type="Actor", object_id=actor.actor_id, actor=actor, tenant_id=actor.tenant_id,
          reason=reason)
    db.commit()
    cred = db.get(AuthCredential, actor.actor_id)
    # `mfa`: a Super Admin's session is not usable until it is confirmed with a security key (mfa_required).
    return {"token": token, "expires_at": sess.expires_at, "actor": _actor_view(db, actor),
            "must_change_password": bool(cred and cred.must_change), "mfa": mfa_state(db, actor, sess)}


@router.post("/logout")
def logout(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    with capability(db, "auth"):
        return _logout(authorization, db)


def _logout(authorization: str | None, db: Session):
    tok = bearer(authorization)
    if not tok:
        return {"ok": True}
    try:
        actor, sess = resolve_token(db, tok)
    except HTTPException:
        return {"ok": True}  # already invalid — logout is idempotent
    sess.revoked_at = datetime.now(timezone.utc)
    set_tenant_scope(db, actor.tenant_id)
    audit(db, action="auth.logout", object_type="Actor", object_id=actor.actor_id, actor=actor, tenant_id=actor.tenant_id)
    record_sessions_revoked(db, [(sess.session_id, actor.actor_id)], actor.tenant_id)
    db.commit()
    return {"ok": True}


@router.get("/session")
def session(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    tok = bearer(authorization)
    if not tok:
        raise HTTPException(401, "Not signed in")
    with capability(db, "auth"):
        actor, sess = resolve_token(db, tok)
        return {"actor": _actor_view(db, actor), "expires_at": sess.expires_at, "mfa": mfa_state(db, actor, sess)}


class PasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    current_password: str
    new_password: str


PASSWORD_LOCKED = {"error": "PASSWORD_LOCKED", "message": "Too many incorrect passwords. Wait a few minutes, then try "
                                                          "again."}


@router.post("/password")
def change_password(body: PasswordIn, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    with capability(db, "auth"):
        return _change_password(body, authorization, db)


def _change_password(body: PasswordIn, authorization: str | None, db: Session):
    tok = bearer(authorization)
    if not tok:
        raise HTTPException(401, "Not signed in")
    actor, sess = resolve_token(db, tok)
    # A Super Admin's password-only session may change the password only while the account has no security key yet
    # (a temporary password is changed before the first key is enrolled). Once there is a key, the session must have
    # been confirmed with it first: a stolen password alone can neither act nor replace the password.
    if sess.step_up_at is None and mfa_required(db, actor) and active_key_count(db, actor.actor_id):
        set_tenant_scope(db, actor.tenant_id)
        audit(db, action="auth.password_change_failed", object_type="Actor", object_id=actor.actor_id, actor=actor,
              tenant_id=actor.tenant_id, reason="MFA_REQUIRED")
        db.commit()
        from .security import MFA_REQUIRED
        raise HTTPException(403, MFA_REQUIRED)
    set_tenant_scope(db, actor.tenant_id)
    # Locked first, so two concurrent changes for one account cannot interleave their session revocations.
    cred = db.get(AuthCredential, actor.actor_id, with_for_update=True)
    # Wrong passwords count towards the account's lockout as they do at sign-in: a session left open or stolen is no way
    # to try out passwords without a limit. The answer names the lock, as the person is signed in.
    now = datetime.now(timezone.utc)
    if cred and cred.locked_until and ensure_utc(cred.locked_until) > now:
        audit(db, action="auth.password_change_failed", object_type="Actor", object_id=actor.actor_id, actor=actor,
              tenant_id=actor.tenant_id, reason="LOCKED")
        db.commit()
        raise HTTPException(403, PASSWORD_LOCKED)
    if not cred or not check_password(body.current_password, cred.password_hash):
        locked = False
        if cred:
            cred.failed_attempts += 1
            if locked := cred.failed_attempts >= MAX_FAILURES:
                cred.locked_until, cred.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
        audit(db, action="auth.password_change_failed", object_type="Actor", object_id=actor.actor_id, actor=actor,
              tenant_id=actor.tenant_id, new="LOCKED" if locked else None, reason="BAD_CURRENT_PASSWORD")
        db.commit()
        if locked:
            raise HTTPException(403, PASSWORD_LOCKED)
        raise HTTPException(403, "Current password is incorrect")
    pw = body.new_password
    if not password_policy_ok(pw):
        raise HTTPException(422, f"Use at least {MIN_PASSWORD} characters with upper- and lower-case letters and a digit")
    if check_password(pw, cred.password_hash):
        raise HTTPException(422, "Choose a new password that differs from the current one")
    cred.password_hash, cred.must_change, cred.updated_at = hash_password(pw), False, datetime.now(timezone.utc)
    cred.failed_attempts, cred.locked_until = 0, None
    # revoke every other session for this actor
    revoked = []
    for s in db.execute(select(AuthSession).where(AuthSession.actor_id == actor.actor_id,
                                                  AuthSession.revoked_at.is_(None),
                                                  AuthSession.session_id != sess.session_id)).scalars():
        s.revoked_at = datetime.now(timezone.utc)
        revoked.append((s.session_id, s.actor_id))
    audit(db, action="auth.password_changed", object_type="Actor", object_id=actor.actor_id, actor=actor,
          tenant_id=actor.tenant_id, reason=f"{len(revoked)} other session(s) revoked")
    record_sessions_revoked(db, revoked, actor.tenant_id)
    db.commit()
    return {"ok": True}


DEMO_LIST_ENVIRONMENTS = frozenset({"development", "test"})


def demo_list_enabled() -> bool:
    """The demo account list is a development convenience only: ZA_DEMO_MODE=1 *and* ZA_ENVIRONMENT development or test.
    A deployed environment never lists accounts, whatever ZA_DEMO_MODE says."""
    return DEMO_MODE and (os.environ.get("ZA_ENVIRONMENT") or "").strip().lower() in DEMO_LIST_ENVIRONMENTS


@router.get("/demo-accounts")
def demo_accounts(db: Session = Depends(get_db)):
    """Development convenience for the sign-in screen: the synthetic Customer Zero accounts that can sign in. Disabled
    (404) unless ZA_DEMO_MODE=1 in a development or test environment. Lists only accounts that pass
    demo_fixture_account, and only with values from the fixture definition (address, name, roles): never a real,
    self-registered, Super Admin, federated or deactivated account, never an organisation, never a credential."""
    if not demo_list_enabled():
        raise HTTPException(404)
    from .seed import DEMO_ACCOUNTS, demo_email
    out = []
    set_system_scope(db, True)  # demo mode only: the fixture's own accounts, looked up by their fixed ids
    with capability(db, "auth"):  # passwords and identity-provider links are visible only inside this capability
        for aid, d in DEMO_ACCOUNTS.items():
            if demo_fixture_account(db, db.get(Actor, aid)) and db.get(AuthCredential, aid) is not None:
                out.append({"email": demo_email(aid), "display_name": d.display_name, "roles": list(d.roles)})
    return {"accounts": out}  # never a password
