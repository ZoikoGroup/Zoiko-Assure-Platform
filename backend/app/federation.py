"""Federated sign-in with OpenID Connect: Microsoft, Google, Apple and a company identity provider ("Company SSO").

Authorization code flow with PKCE (S256), ``state`` and ``nonce`` (OIDC Core §3.1), as a confidential client:

1. ``POST /auth/sso/{provider}/start`` (from the sign-in or registration page) records a flow and answers the provider's
   authorization URL. The page sends the SHA-256 of a random value it keeps (``binding``), so only the browser that
   started the flow can collect its result (no login CSRF).
2. The provider redirects the browser to ``/auth/sso/{provider}/callback`` (GET; Apple POSTs a form). The code is
   exchanged directly with the provider's token endpoint over verified TLS, which OIDC Core §3.1.3.7 accepts in place of
   checking the ID token's signature; the issuer, audience, expiry and nonce are still checked. The browser is sent back
   to ``<ZA_APP_URL>/login/sso`` with a one-time handoff code.
3. ``POST /auth/sso/exchange`` (handoff + binding) answers the outcome once, within two minutes:
   * SIGNED_IN: the identity is linked to an active account: a session, as a password sign-in gives.
   * ONBOARDING: a new person whose provider asserted a verified email: the onboarding token (app/registration.py).
     Only such a provider can register anyone. Without that assertion (Microsoft never makes one) the answer is
     REFUSED SSO_EMAIL_UNVERIFIED: the person registers with their email address and a password, and connects the
     provider once the account exists (LINK_REQUIRED below). An emailed link can't stand in for the assertion: it would
     show only that the mailbox's owner clicked it, not that the provider's identity is theirs, so anyone could tie their
     own identity to someone else's address and wait for its owner to open the link (account pre-hijacking).
   * LINK_REQUIRED: the email already belongs to an account. Accounts are keyed by issuer + subject, never by email,
     and are never linked automatically (docs/frontend-backend-build-plan.md; IAM-REQ-003/004): the person signs in
     with that account's password once, with the returned ticket, and the identity is connected (``link_identity``).
     No second account is created.
   * REFUSED: with a reason code.

Configuration (backend environment; a provider without its settings is shown as unavailable):

    ZA_OIDC_MICROSOFT_CLIENT_ID, ZA_OIDC_MICROSOFT_CLIENT_SECRET, ZA_OIDC_MICROSOFT_TENANT (default "common")
    ZA_OIDC_GOOGLE_CLIENT_ID, ZA_OIDC_GOOGLE_CLIENT_SECRET
    ZA_OIDC_APPLE_CLIENT_ID (Services ID), ZA_OIDC_APPLE_TEAM_ID, ZA_OIDC_APPLE_KEY_ID,
        ZA_OIDC_APPLE_PRIVATE_KEY_FILE (the .p8 key; never commit it)
    ZA_OIDC_SSO_ISSUER (https), ZA_OIDC_SSO_CLIENT_ID, ZA_OIDC_SSO_CLIENT_SECRET, ZA_OIDC_SSO_LABEL
    ZA_API_PUBLIC_URL   the API's public origin for redirect URIs (default http://localhost:8000); register
                        <ZA_API_PUBLIC_URL>/api/auth/sso/<provider>/callback with each provider.

Zoiko platform accounts (no organisation) never sign in through a provider. SAML is not supported.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ratelimit
from .auth import INTERACTIVE_TYPES, start_session, tenant_signin_allowed, tenant_status
from .db import capability, get_db, set_tenant_scope
from .engines.locks import xact_lock
from .models import ACCOUNT_ACTIVE, Actor, AuthFederationFlow, AuthIdentity, AuthRegistration
from .platform import audit, emit, ensure_utc, sha256_hex
from .registration import (_plain, _retire_tokens, app_url, links_safe, onboarding_handoff, self_registration_enabled,
                           token_hash)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth")

PROVIDER_IDS = ("microsoft", "google", "apple", "sso")
LABELS = {"microsoft": "Microsoft", "google": "Google", "apple": "Apple", "sso": "Company SSO"}
FLOW_TTL = timedelta(minutes=10)
HANDOFF_TTL = timedelta(minutes=2)
LINK_TTL = timedelta(minutes=15)
DISCOVERY_TTL_SECONDS = 3600
MS_MULTI_TENANT = frozenset({"common", "organizations", "consumers"})
MS_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
GOOGLE_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

REFUSALS = {
    "PROVIDER_DENIED": "Sign-in was cancelled at the provider, so nothing changed.",
    "PROVIDER_UNAVAILABLE": "This sign-in option isn't available right now.",
    "ACCOUNT_UNAVAILABLE": "This account can't sign in. Contact your organisation's administrator.",
    "ORGANISATION_SUSPENDED": "Sign-in is disabled because your organisation's access is suspended.",
    "SSO_EMAIL_REQUIRED": "The provider didn't share an email address, so we can't create or find your account.",
    "SSO_EMAIL_UNVERIFIED": "The provider didn't confirm this email address, so it can't be used to register. Register "
                            "with your email address and a password; you can then connect the provider.",
    "REGISTRATION_DISABLED": "Self-service registration isn't available. Contact your organisation's administrator.",
    "REGISTRATION_IN_PROGRESS": "You've already started registering with this email. Sign in with your password to "
                                "finish setting up.",
    "ACCOUNT_NOT_ELIGIBLE": "This account can't use single sign-on. Sign in with your email and password.",
}
GENERIC_REFUSAL = "Sign-in with the provider didn't complete. Please try again."


class Refused(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------- configuration
def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    issuer: str            # the exact issuer expected; "" for Microsoft's multi-tenant endpoints (checked against tid)
    discovery_url: str
    client_id: str
    client_secret: str | None  # None: Apple, whose secret is a short-lived signed JWT
    scope: str = "openid email profile"
    form_post: bool = False
    ms_tenant: str | None = None
    extra: dict = field(default_factory=dict)


def provider(pid: str) -> Provider | None:
    """The configured provider `pid`, or None when it is not (fully) configured."""
    if pid == "microsoft":
        cid, secret = _env("ZA_OIDC_MICROSOFT_CLIENT_ID"), _env("ZA_OIDC_MICROSOFT_CLIENT_SECRET")
        if not (cid and secret):
            return None
        tenant = _env("ZA_OIDC_MICROSOFT_TENANT") or "common"
        base = f"https://login.microsoftonline.com/{tenant}/v2.0"
        return Provider("microsoft", LABELS["microsoft"], "" if tenant in MS_MULTI_TENANT else base,
                        base + "/.well-known/openid-configuration", cid, secret, ms_tenant=tenant,
                        extra={"prompt": "select_account"})
    if pid == "google":
        cid, secret = _env("ZA_OIDC_GOOGLE_CLIENT_ID"), _env("ZA_OIDC_GOOGLE_CLIENT_SECRET")
        if not (cid and secret):
            return None
        return Provider("google", LABELS["google"], "https://accounts.google.com",
                        "https://accounts.google.com/.well-known/openid-configuration", cid, secret,
                        extra={"prompt": "select_account"})
    if pid == "apple":
        cid, team, kid = _env("ZA_OIDC_APPLE_CLIENT_ID"), _env("ZA_OIDC_APPLE_TEAM_ID"), _env("ZA_OIDC_APPLE_KEY_ID")
        if not (cid and team and kid and _env("ZA_OIDC_APPLE_PRIVATE_KEY_FILE")):
            return None
        return Provider("apple", LABELS["apple"], "https://appleid.apple.com",
                        "https://appleid.apple.com/.well-known/openid-configuration", cid, None,
                        scope="openid email name", form_post=True)
    if pid == "sso":
        issuer, cid, secret = _env("ZA_OIDC_SSO_ISSUER").rstrip("/"), _env("ZA_OIDC_SSO_CLIENT_ID"), _env("ZA_OIDC_SSO_CLIENT_SECRET")
        if not (issuer.startswith("https://") and cid and secret):
            return None
        return Provider("sso", _env("ZA_OIDC_SSO_LABEL")[:40] or LABELS["sso"], issuer,
                        issuer + "/.well-known/openid-configuration", cid, secret)
    return None


def provider_options() -> list[dict]:
    """Every sign-in option the pages show, and whether it can be used here."""
    out = []
    for pid in PROVIDER_IDS:
        p = provider(pid)
        out.append({"id": pid, "label": p.label if p else LABELS[pid], "enabled": p is not None and links_safe()})
    return out


def api_public_url() -> str:
    return (_env("ZA_API_PUBLIC_URL") or "http://localhost:8000").rstrip("/")


def redirect_uri(pid: str) -> str:
    return f"{api_public_url()}/api/auth/sso/{pid}/callback"


def _configured(pid: str) -> Provider:
    p = provider(pid) if pid in PROVIDER_IDS else None
    if p is None or not links_safe():
        raise HTTPException(404, {"error": "PROVIDER_UNAVAILABLE", "message": REFUSALS["PROVIDER_UNAVAILABLE"]})
    return p


# ---------------------------------------------------------------- provider HTTP
# Tests replace this with an httpx.MockTransport; production uses the default transport (verified TLS).
_transport: httpx.BaseTransport | None = None
_discovery: dict[str, tuple[float, dict]] = {}


def _http() -> httpx.Client:
    return httpx.Client(timeout=10.0, transport=_transport, follow_redirects=False)


def discovery(p: Provider) -> dict:
    hit = _discovery.get(p.discovery_url)
    if hit and time.monotonic() - hit[0] < DISCOVERY_TTL_SECONDS:
        return hit[1]
    try:
        with _http() as c:
            r = c.get(p.discovery_url, headers={"Accept": "application/json"})
        r.raise_for_status()
        doc = r.json()
    except (httpx.HTTPError, ValueError):
        raise Refused("PROVIDER_UNAVAILABLE") from None
    if not all(str(doc.get(k, "")).startswith("https://") for k in ("authorization_endpoint", "token_endpoint")):
        raise Refused("PROVIDER_UNAVAILABLE")
    if p.issuer and str(doc.get("issuer", "")).rstrip("/") != p.issuer.rstrip("/"):
        raise Refused("PROVIDER_UNAVAILABLE")
    _discovery[p.discovery_url] = (time.monotonic(), doc)
    return doc


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _apple_client_secret(p: Provider) -> str:
    """Apple's client secret: an ES256 JWT signed with the team's private key, valid for five minutes."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    key = serialization.load_pem_private_key(Path(_env("ZA_OIDC_APPLE_PRIVATE_KEY_FILE")).read_bytes(), password=None)
    now = int(time.time())
    header = {"alg": "ES256", "kid": _env("ZA_OIDC_APPLE_KEY_ID")}
    payload = {"iss": _env("ZA_OIDC_APPLE_TEAM_ID"), "iat": now, "exp": now + 300,
               "aud": "https://appleid.apple.com", "sub": p.client_id}
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(payload).encode())}".encode()
    r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    return signing_input.decode() + "." + _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _id_token_claims(p: Provider, code: str, flow: AuthFederationFlow) -> dict:
    """Exchange the code (with the PKCE verifier) at the token endpoint and return the ID token's checked claims."""
    doc = discovery(p)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(p.id),
            "client_id": p.client_id, "code_verifier": flow.code_verifier}
    try:
        data["client_secret"] = p.client_secret if p.client_secret is not None else _apple_client_secret(p)
    except (OSError, ValueError, TypeError):
        log.error("Apple sign-in: the private key could not be read")
        raise Refused("PROVIDER_UNAVAILABLE") from None
    try:
        with _http() as c:
            r = c.post(doc["token_endpoint"], data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        raise Refused("PROVIDER_UNAVAILABLE") from None
    if r.status_code != 200:
        raise Refused("SSO_TOKEN_REJECTED")
    try:
        id_token = r.json().get("id_token")
        parts = id_token.split(".")
        claims = json.loads(_b64url_decode(parts[1])) if len(parts) == 3 else None
    except (AttributeError, ValueError, TypeError, json.JSONDecodeError):
        claims = None
    if not isinstance(claims, dict):
        raise Refused("SSO_TOKEN_INVALID")
    _check_claims(p, claims, flow)
    return claims


def _check_claims(p: Provider, claims: dict, flow: AuthFederationFlow) -> None:
    iss = str(claims.get("iss") or "")
    if p.id == "microsoft" and not p.issuer:
        tid = str(claims.get("tid") or "")
        if not GUID.match(tid) or iss != f"https://login.microsoftonline.com/{tid}/v2.0":
            raise Refused("SSO_ISSUER_MISMATCH")
        if (p.ms_tenant == "consumers") != (tid == MS_PERSONAL_TENANT) and p.ms_tenant != "common":
            raise Refused("SSO_ISSUER_MISMATCH")
    elif p.id == "google":
        if iss not in GOOGLE_ISSUERS:
            raise Refused("SSO_ISSUER_MISMATCH")
    elif iss.rstrip("/") != p.issuer.rstrip("/"):
        raise Refused("SSO_ISSUER_MISMATCH")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if p.client_id not in auds or (len(auds) > 1 and claims.get("azp") != p.client_id):
        raise Refused("SSO_AUDIENCE_MISMATCH")
    now = time.time()
    try:
        exp, iat = float(claims["exp"]), float(claims.get("iat", now))
    except (KeyError, TypeError, ValueError):
        raise Refused("SSO_TOKEN_INVALID") from None
    if exp + 60 < now or iat > now + 300:
        raise Refused("SSO_TOKEN_EXPIRED")
    if not hmac.compare_digest(str(claims.get("nonce") or ""), flow.nonce):
        raise Refused("SSO_NONCE_MISMATCH")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not 0 < len(sub) <= 255:
        raise Refused("SSO_TOKEN_INVALID")


def _identity(p: Provider, claims: dict, user_json: str | None) -> tuple[str, str, str | None, bool, str]:
    """(issuer, subject, email, email verified by the provider, display name) from checked claims."""
    issuer = "https://accounts.google.com" if p.id == "google" else str(claims["iss"]).rstrip("/")
    raw = claims.get("email") or (claims.get("preferred_username") if p.id == "microsoft" else None)
    email = raw.strip().lower() if isinstance(raw, str) and EMAIL.match(raw.strip()) and len(raw) <= 200 else None
    # Microsoft's email claim is not verified by Microsoft for every account type, so it is never trusted as verified.
    verified = p.id != "microsoft" and claims.get("email_verified") in (True, "true", "True")
    name = claims.get("name") or " ".join(x for x in (claims.get("given_name"), claims.get("family_name")) if x)
    if not name and user_json:  # Apple sends the name once, with the first authorization, beside the code
        try:
            n = json.loads(user_json).get("name") or {}
            name = " ".join(x for x in (n.get("firstName"), n.get("lastName")) if x)
        except (ValueError, AttributeError):
            name = ""
    try:
        name = _plain(str(name or ""))[:120]
    except ValueError:
        name = ""
    if len(name or "") < 2:
        name = (email.split("@")[0] if email else "New user")[:120]
    return issuer, claims["sub"], email, verified, name


# ---------------------------------------------------------------- outcome
def _resolve(db: Session, flow: AuthFederationFlow, p: Provider, issuer: str, subject: str,
             email: str | None, verified: bool, name: str) -> None:
    """Decide what this federated identity means (see the module docstring) and record it on the flow."""
    now = datetime.now(timezone.utc)
    flow.identity_issuer, flow.identity_subject, flow.identity_email = issuer, subject, email
    ident = db.execute(select(AuthIdentity).where(AuthIdentity.issuer == issuer, AuthIdentity.subject == subject)
                       ).scalars().first()
    if ident is not None:
        actor = db.get(Actor, ident.actor_id)
        if (actor is None or actor.status != ACCOUNT_ACTIVE or actor.actor_type not in INTERACTIVE_TYPES
                or not actor.tenant_id):
            raise Refused("ACCOUNT_UNAVAILABLE")
        set_tenant_scope(db, actor.tenant_id)
        if not tenant_signin_allowed(db, actor):
            raise Refused("ORGANISATION_SUSPENDED")
        flow.outcome, flow.actor_id = "SIGNED_IN", actor.actor_id
        return
    reg = db.execute(select(AuthRegistration).where(AuthRegistration.identity_issuer == issuer,
                                                    AuthRegistration.identity_subject == subject,
                                                    AuthRegistration.completed_at.is_(None))
                     .with_for_update()).scalars().first()
    if reg is not None:  # a registration this identity started earlier
        if reg.email_verified_at is None and verified and email == reg.email:
            reg.email_verified_at = reg.updated_at = now
        if reg.email_verified_at is None:
            raise Refused("SSO_EMAIL_UNVERIFIED")  # begun before registration required a verified email
        flow.registration_id = reg.registration_id
        flow.outcome = "ONBOARDING"
        return
    if not email:
        raise Refused("SSO_EMAIL_REQUIRED")
    xact_lock(db, "account-email", sha256_hex(email))  # the lock account creation takes (routers/platform.py)
    actor = db.execute(select(Actor).where(func.lower(Actor.email) == email)).scalars().first()
    if actor is not None:
        if not actor.tenant_id:
            raise Refused("ACCOUNT_NOT_ELIGIBLE")
        flow.outcome = "LINK_REQUIRED"  # never linked by email alone; the account's password decides
        return
    reg = db.execute(select(AuthRegistration).where(AuthRegistration.email == email).with_for_update()).scalars().first()
    if reg is not None and reg.completed_at is not None:
        raise Refused("ACCOUNT_UNAVAILABLE")
    if not self_registration_enabled():
        raise Refused("REGISTRATION_DISABLED")
    if not verified:
        raise Refused("SSO_EMAIL_UNVERIFIED")  # see the module docstring
    if reg is not None and reg.email_verified_at is not None:
        raise Refused("REGISTRATION_IN_PROGRESS")
    if reg is None:
        reg = AuthRegistration(email=email, display_name=name, created_at=now, failed_attempts=0)
        db.add(reg)
    # An unverified registration of this address is replaced by the one the provider vouches for, entirely: nothing the
    # earlier registrant gave (password, organisation, acceptances) carries over, and its emailed links stop working.
    reg.display_name, reg.company_name, reg.job_title, reg.organisation = name, None, None, None
    reg.password_hash, reg.provider, reg.identity_issuer, reg.identity_subject = None, p.id, issuer, subject
    reg.terms_version = reg.terms_accepted_at = reg.privacy_accepted_at = None
    reg.failed_attempts, reg.locked_until, reg.updated_at = 0, None, now
    reg.email_verified_at = now
    db.flush()
    _retire_tokens(db, "VERIFY_EMAIL", registration_id=reg.registration_id)
    flow.registration_id = reg.registration_id
    audit(db, action="auth.registration_requested", object_type="Registration", object_id=reg.registration_id,
          new="VERIFIED", reason=f"federated: {p.id}")
    flow.outcome = "ONBOARDING"


def link_identity(db: Session, actor: Actor, ticket: str) -> None:
    """Connect the federated identity of a LINK_REQUIRED flow to `actor`, whose password was just verified (app/auth.py,
    under the `auth` capability and the actor's tenant scope). The identity's email must be the account's."""
    now = datetime.now(timezone.utc)
    flow = db.execute(select(AuthFederationFlow).where(AuthFederationFlow.link_ticket_hash == token_hash(ticket))
                      .with_for_update()).scalars().first() if 0 < len(ticket) <= 128 else None
    invalid = HTTPException(409, {"error": "LINK_INVALID", "message": "The request to connect your sign-in has "
                                  "expired. Sign in, then continue with the provider again."})
    if (flow is None or flow.outcome != "LINK_REQUIRED" or flow.linked_at is not None or flow.exchanged_at is None
            or ensure_utc(flow.exchanged_at) + LINK_TTL < now or not actor.tenant_id
            or (flow.identity_email or "") != (actor.email or "").strip().lower()):
        raise invalid
    if db.execute(select(AuthIdentity.identity_id).where(AuthIdentity.issuer == flow.identity_issuer,
                                                         AuthIdentity.subject == flow.identity_subject)).first():
        raise invalid
    identity = AuthIdentity(actor_id=actor.actor_id, provider=flow.provider, issuer=flow.identity_issuer,
                            subject=flow.identity_subject, email_at_link=flow.identity_email, created_at=now,
                            last_used_at=now)
    db.add(identity)
    flow.linked_at = now
    audit(db, action="auth.identity_linked", object_type="Actor", object_id=actor.actor_id, actor=actor,
          tenant_id=actor.tenant_id, new=flow.provider, reason="Connected after the account's password was verified")
    record_identity_linked(db, identity, actor)


def record_identity_linked(db: Session, identity: AuthIdentity, actor: Actor) -> None:
    """ZA-EVT-001 §18 ``identity.linked``: the account and our own reference to the identity. The provider's issuer and
    subject, and the email it was linked under, stay in the identity row (ZA-EVT-001 §03 "Actor privacy minimization")."""
    db.flush()
    emit(db, event_type="identity.linked", aggregate_type="Principal", aggregate_id=actor.actor_id,
         tenant_id=actor.tenant_id, actor={"actor_id": actor.actor_id, "actor_type": actor.actor_type},
         payload={"identity_id": identity.identity_id, "provider": identity.provider})


# ---------------------------------------------------------------- endpoints
class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    next: str | None = Field(default=None, max_length=500)


class ExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handoff: str = Field(min_length=10, max_length=128)
    binding: str = Field(min_length=16, max_length=128)


@router.post("/sso/{provider_id}/start")
def sso_start(provider_id: str, body: StartIn, request: Request, db: Session = Depends(get_db)):
    ratelimit.check(request, "sso")
    p = _configured(provider_id)
    try:
        doc = discovery(p)
    except Refused:
        raise HTTPException(503, {"error": "PROVIDER_UNAVAILABLE", "message": REFUSALS["PROVIDER_UNAVAILABLE"]}) from None
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    nxt = body.next if body.next and body.next.startswith("/") and not body.next.startswith("//") else None
    now = datetime.now(timezone.utc)
    with capability(db, "auth"):
        flow = AuthFederationFlow(provider=p.id, state_hash=token_hash(state), binding_hash=body.binding_hash,
                                  code_verifier=verifier, nonce=nonce, next_path=nxt, created_at=now,
                                  expires_at=now + FLOW_TTL)
        db.add(flow)
        db.flush()
        audit(db, action="auth.sso_started", object_type="FederationFlow", object_id=flow.flow_id, new=p.id)
        db.commit()
    params = {"response_type": "code", "client_id": p.client_id, "redirect_uri": redirect_uri(p.id), "scope": p.scope,
              "state": state, "nonce": nonce, "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
              "code_challenge_method": "S256", **p.extra}
    if p.form_post:
        params["response_mode"] = "form_post"
    endpoint = doc["authorization_endpoint"]
    return {"authorize_url": endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)}


def _callback(provider_id: str, code: str | None, state: str | None, error: str | None, user_json: str | None,
              db: Session) -> RedirectResponse:
    def back(**query) -> RedirectResponse:
        return RedirectResponse(f"{app_url()}/login/sso?{urlencode(query)}", status_code=303)
    if not state or len(state) > 128 or provider_id not in PROVIDER_IDS:
        return back(error="SSO_STATE_INVALID")
    now = datetime.now(timezone.utc)
    with capability(db, "auth"):
        flow = db.execute(select(AuthFederationFlow).where(AuthFederationFlow.state_hash == token_hash(state))
                          .with_for_update()).scalars().first()
        if (flow is None or flow.provider != provider_id or flow.callback_at is not None
                or ensure_utc(flow.expires_at) <= now):
            return back(error="SSO_STATE_INVALID")
        handoff = secrets.token_urlsafe(32)
        flow.callback_at, flow.handoff_hash, flow.handoff_expires_at = now, token_hash(handoff), now + HANDOFF_TTL
        try:
            if error:
                raise Refused("PROVIDER_DENIED")
            if not code or len(code) > 4096:
                raise Refused("SSO_TOKEN_INVALID")
            p = provider(provider_id)
            if p is None or not links_safe():
                raise Refused("PROVIDER_UNAVAILABLE")
            claims = _id_token_claims(p, code, flow)
            _resolve(db, flow, p, *_identity(p, claims, user_json))
        except Refused as r:
            flow.outcome, flow.reason = "REFUSED", r.code
            audit(db, action="auth.sso_failed", object_type="FederationFlow", object_id=flow.flow_id,
                  reason=f"{provider_id}: {r.code}")
        db.commit()
    answer = back(handoff=handoff)
    answer.headers["Cache-Control"] = "no-store"  # it carries the one-time handoff code: never cached
    return answer


@router.get("/sso/{provider_id}/callback")
def sso_callback(provider_id: str, code: str | None = None, state: str | None = None,
                 error: str | None = None, db: Session = Depends(get_db)):
    return _callback(provider_id, code, state, error, None, db)


@router.post("/sso/{provider_id}/callback")
def sso_callback_form(provider_id: str, code: str | None = Form(None, max_length=4096),
                      state: str | None = Form(None, max_length=128), error: str | None = Form(None, max_length=200),
                      user: str | None = Form(None, max_length=2000), db: Session = Depends(get_db)):
    """Apple answers with response_mode=form_post: the same callback, as a form POST."""
    return _callback(provider_id, code, state, error, user, db)


@router.post("/sso/exchange")
def sso_exchange(body: ExchangeIn, request: Request, response: Response, db: Session = Depends(get_db)):
    # Every answer that succeeds hands over a secret (a session's bearer token, an onboarding token or a link
    # ticket), so it is never cached (Cache-Control: no-store), as the password sign-in answer (app/auth.py login).
    ratelimit.check(request, "sso")
    now = datetime.now(timezone.utc)
    with capability(db, "auth"):
        flow = db.execute(select(AuthFederationFlow).where(AuthFederationFlow.handoff_hash == token_hash(body.handoff))
                          .with_for_update()).scalars().first()
        if (flow is None or flow.exchanged_at is not None or flow.handoff_expires_at is None
                or ensure_utc(flow.handoff_expires_at) <= now
                or not hmac.compare_digest(token_hash(body.binding), flow.binding_hash)):
            raise HTTPException(400, {"error": "SSO_HANDOFF_INVALID",
                                      "message": "This sign-in has expired or was started in another browser. "
                                                 "Please try again."})
        flow.exchanged_at = now
        label = (provider(flow.provider).label if provider(flow.provider) else LABELS.get(flow.provider, flow.provider))
        if flow.outcome == "SIGNED_IN":
            actor = db.get(Actor, flow.actor_id)
            if actor is not None and actor.tenant_id:
                # The account row is read again FOR SHARE (under its organisation's scope, which row-level security
                # needs for a locking read): a deactivation locks it before it ends the account's sessions, so it either
                # waits for this sign-in and then ends its session, or this sign-in waits and is refused. Read without
                # the lock, a deactivation committed in between left this session live, usable again after a
                # reactivation (16 December 2026). An account with no password has no credential row to serialise on.
                set_tenant_scope(db, actor.tenant_id)
                actor = db.get(Actor, flow.actor_id, with_for_update={"read": True}, populate_existing=True)
            if actor is None or actor.status != ACCOUNT_ACTIVE or not actor.tenant_id:
                db.commit()
                raise HTTPException(403, {"error": "ACCOUNT_UNAVAILABLE", "message": REFUSALS["ACCOUNT_UNAVAILABLE"]})
            set_tenant_scope(db, actor.tenant_id)
            # The organisation row is read FOR SHARE, as a password sign-in reads it (app/auth.py tenant_status): a
            # suspension updates it before it ends the organisation's sessions, so it either waits for this sign-in and
            # then ends its session, or this sign-in waits and is refused. Read without the lock, a suspension committed
            # in between left this session live, usable again after a reactivation (16 December 2026).
            tenant_status(db, actor, lock=True)
            if not tenant_signin_allowed(db, actor):
                db.commit()
                raise HTTPException(403, {"error": "ORGANISATION_SUSPENDED", "message": REFUSALS["ORGANISATION_SUSPENDED"]})
            ident = db.execute(select(AuthIdentity).where(AuthIdentity.issuer == flow.identity_issuer,
                                                          AuthIdentity.subject == flow.identity_subject)).scalars().first()
            if ident is not None:
                ident.last_used_at = now
            out = start_session(db, actor, request, reason=f"federated sign-in ({flow.provider})")
            response.headers["Cache-Control"] = "no-store"
            return {**out, "next": flow.next_path}
        if flow.outcome == "ONBOARDING":
            reg = db.get(AuthRegistration, flow.registration_id, with_for_update=True)
            if reg is None or reg.completed_at is not None or reg.email_verified_at is None:
                db.commit()
                raise HTTPException(400, {"error": "SSO_HANDOFF_INVALID", "message": GENERIC_REFUSAL})
            out = onboarding_handoff(db, reg)
            audit(db, action="auth.onboarding_started", object_type="Registration", object_id=reg.registration_id,
                  reason=f"federated: {flow.provider}")
            db.commit()
            response.headers["Cache-Control"] = "no-store"
            return out
        if flow.outcome == "LINK_REQUIRED":
            ticket = secrets.token_urlsafe(32)
            flow.link_ticket_hash = token_hash(ticket)
            db.commit()
            response.headers["Cache-Control"] = "no-store"
            return {"link_required": True, "email": flow.identity_email, "provider": flow.provider,
                    "provider_label": label, "link_ticket": ticket}
        db.commit()
        reason = flow.reason or "SSO_FAILED"
        raise HTTPException(403, {"error": reason, "message": REFUSALS.get(reason, GENERIC_REFUSAL)})
