"""WebAuthn step-up for privileged platform actions: the minimal SA1 BE-07 slice that SA5 BE-01 needs, with the BE-01 F1
enrolment controls.

Authority: the project head's instruction of 7 December 2026 to proceed with BE-01 under option (a) of the BE-01
decision request; for enrolment, recovery and key revocation, the project head's instruction of 7 December 2026 to
implement the recommendation of the F1 decision record (https://claude.ai/artifact/QBQeaoVstNoujC8LWACWFq), whose
per-owner approval fields are still blank. SA1 BE-01: "manage_organisations + step-up". SA1 BE-07: "MFA for platform
principals (TOTP or WebAuthn) and a step-up claim on the session"; audit auth.mfa_*, auth.step_up. ZA-IAM-001
(Proposed): IAM-REQ-006 phishing-resistant privileged step-up (SMS/email OTP cannot satisfy AAL3); IAM-ADR-05
WebAuthn/passkey for AAL3; §03 "New authenticated session ID after login/step-up/privilege elevation"; §05 "Step-up
proof: Short validity; binds principal + session + action class/scope where practical"; §18 independent approver
"cannot self-approve"; §19 recovery "cannot reduce privileged assurance silently"; §20 step-up provider unavailable:
high-risk action denied, no downgrade to a weaker factor.

What this slice is:
* HUMAN platform principals (tenant_id NULL) enrol a WebAuthn authenticator. User verification is required and
  attestation is not requested ("none"): the authenticator's make and model are not checked.
* The session alone never enrols a key (F1). The first key also needs a single-use FIRST_KEY code that an operator
  issued on the server (app/enrolment.py, D1). Every later key needs an assertion from an enrolled key, made against an
  ADD_KEY challenge of the same session and used once (D2): a step-up, however fresh, no longer adds a key.
* A key is revoked with an assertion from another of the principal's keys, made against a REVOKE_KEY challenge naming
  that key; the last key cannot be revoked this way (D4). Revoking ends the principal's other sessions.
* A principal who has lost its keys asks for recovery; another Super Admin approves it with their own key (an
  APPROVE_RECOVERY challenge naming the request; never the requester, D6) and receives a single-use RECOVERY code once,
  to hand over in person or by another channel. Enrolling with it revokes every earlier key and ends the principal's
  other sessions. With no second Super Admin, the operator command issues the code under dual control (D7). Rejecting
  a request needs a confirmation of that rejection with the rejecting Super Admin's key too (T4-11, REJECT_RECOVERY).
* POST /auth/step-up verifies an assertion against a single-use challenge bound to the principal and the session that
  asked for it, then replaces the session with a new one (new ID and token, same expiry) marked as stepped up. The old
  token stops working at once.
* Sign-in MFA (security review D2, migration 0020): a Super Admin's password-only session reaches nothing but these
  set-up routes until POST /auth/step-up has confirmed it with an enrolled key (app/security.py get_ctx, auth.py
  mfa_required). There is no password-only fallback; lost keys go through the recovery below.
* Every platform write (a route guarded with ``authorize(..., step_up="<action>")``) also needs a confirmation of that
  one action: POST /auth/step-up/action-options takes the action, its target and the exact text of the request body,
  and issues a single-use PLATFORM_ACTION challenge bound to the principal, the session, the action and its target,
  which expires after CHALLENGE_SECONDS. The challenge itself is 32 random bytes followed by the SHA-256 digest of that
  body, so the key's signature covers the body; the answer also says what the person is about to confirm (the action
  in words and the values in the body, security.STEP_UP_DISPLAY), which the browser shows before asking for the key.
  The assertion travels in the request's X-Step-Up header and is consumed in the request's own transaction
  (consume_action_proof), only if the request's body has exactly that digest. A missing, failed, expired, reused, other
  session's, other action's or other body's confirmation authorises nothing (403 STEP_UP_REQUIRED / STEP_UP_FAILED).
  Authority is still read on every request (IAM-REQ-036).
* Audit records of these operations name the session that made them and the key or code that authorised them (D5).
  A key's label is quoted there, so the text a principal chose cannot pass for part of the record.

Not in this slice: TOTP, tenant principals, password re-entry at enrolment (D3, not approved), and approver roles
granted for a limited time or apart from Super Admin (SA1 BE-19). What body binding does not cover: see
consume_action_proof.

Configuration: ZA_WEBAUTHN_RP_ID (the site's registrable domain, default: the first origin's host),
ZA_WEBAUTHN_ORIGINS (comma-separated, default: ZA_CORS), ZA_WEBAUTHN_RP_NAME, read and checked by
app/webauthn_config.py (docs/ci-cd.md, "WebAuthn step-up configuration"). Every endpoint reads and writes the
identity tables under the signed `auth` capability only (migrations 0016, 0017).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from webauthn import (generate_authentication_options, generate_registration_options, verify_authentication_response,
                      verify_registration_response)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json_dict
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AttestationConveyancePreference, AuthenticatorSelectionCriteria,
                                      PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)

from .auth import issue_token
from .db import capability, set_principal
from .engines.locks import xact_lock
from .enrolment import RECOVERY, RECOVERY_REQUEST_HOURS, EnrolmentError, display, issue_code, take_code
from .iam import record_sessions_revoked
from .models import (Actor, AuthCredential, AuthEnrolmentCode, AuthRecoveryRequest, AuthSession, AuthWebauthnChallenge,
                     AuthWebauthnCredential)
from .platform import audit, ensure_utc, lock_record_seq, utc_instants
from .security import Ctx, authenticated, authorize, step_up_fresh_until
from . import mfa_pause, security, webauthn_config

router = APIRouter(prefix="/auth")

CHALLENGE_SECONDS = 120
# ES256, EdDSA, RS256: what platform and roaming authenticators use. Nothing weaker is accepted.
ALGORITHMS = [COSEAlgorithmIdentifier.ECDSA_SHA_256, COSEAlgorithmIdentifier.EDDSA,
              COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256]
# Anything the library or the parsing of a malformed credential raises: answered as one failed verification.
BAD_CREDENTIAL = (WebAuthnException, ValueError, KeyError, TypeError, AttributeError)

def _unless_paused(guard):
    """`guard`, then a refusal (409 MFA_PAUSED, nothing changed) while the TEMPORARY local-development pause of the Super
    Admin's security-key MFA is in effect (app/mfa_pause.py): no key is enrolled, asked for, revoked or recovered then,
    and no challenge is issued. The caller is authenticated and authorised by `guard` first, as always."""
    def paused_guard(ctx: Ctx = Depends(guard)) -> Ctx:
        if mfa_pause.paused():
            raise HTTPException(409, mfa_pause.MFA_PAUSED)
        return ctx
    paused_guard.za_requirement, paused_guard.za_entity = guard.za_requirement, guard.za_entity
    return paused_guard


# enrolment and step-up: HUMAN platform principals only
PLATFORM_SELF = _unless_paused(authenticated(human=True, platform=True))
SIGNED_IN = authenticated()                                # status: any signed-in principal, about itself
# D6: the independent approver of a recovery is another Super Admin (the role that holds manage_organisations).
RECOVERY_APPROVER = _unless_paused(authorize("manage_organisations", human=True, platform=True))
# T4-11: rejecting a recovery request needs a confirmation of that rejection with the approver's own key, as every other
# platform write (security review D2). Registered like a guarded action, so POST /auth/step-up/action-options issues
# it; consumed by reject_recovery itself, once the request row is locked.
REJECT_RECOVERY = "recovery_request.reject"
security.register_step_up_action(REJECT_RECOVERY, "request_id", "Reject a security-key recovery request",
                                 (("Reason", "reason"),))

ENROLMENT_CODE_REQUIRED = {"error": "ENROLMENT_CODE_REQUIRED",
                           "message": "Your first security key needs the one-time enrolment code your platform operator "
                                      "gave you."}
KEY_AUTHORISATION_REQUIRED = {"error": "KEY_AUTHORISATION_REQUIRED",
                              "message": "Adding a security key needs a confirmation with one you already have."}
CODE_INVALID_MESSAGE = "The enrolment code is not valid for this account, or it has expired or been used."
LAST_KEY = {"error": "LAST_KEY",
            "message": "This is your only security key. To replace a lost key, ask for recovery instead."}


def relying_party() -> tuple[str, str, list[str]]:
    """(RP ID, RP name, accepted origins), read when used so a deployment's environment is what counts. The
    configuration is checked once at start-up (app/main.py)."""
    return webauthn_config.relying_party()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _session_id(ctx: Ctx) -> str:
    sid = ctx.db.info.get("auth_session_id")
    if sid is None:  # the development identity header carries no session, so nothing can be bound to one
        raise HTTPException(403, {"error": "SESSION_REQUIRED", "message": "Sign in with a session to use a security key."})
    return sid


def _credentials(ctx: Ctx) -> list[AuthWebauthnCredential]:
    """The caller's enrolled keys (a revoked key no longer counts)."""
    return list(ctx.db.execute(select(AuthWebauthnCredential).where(
        AuthWebauthnCredential.actor_id == ctx.actor.actor_id, AuthWebauthnCredential.revoked_at.is_(None))
        .order_by(AuthWebauthnCredential.created_at, AuthWebauthnCredential.id)).scalars())


def _new_challenge(ctx: Ctx, sid: str, purpose: str, challenge: bytes,
                   subject_id: str | None = None, action: str | None = None) -> AuthWebauthnChallenge:
    db, now = ctx.db, _now()
    # Spent and expired challenges of this principal are cleared as new ones are issued.
    db.execute(delete(AuthWebauthnChallenge).where(
        AuthWebauthnChallenge.actor_id == ctx.actor.actor_id,
        or_(AuthWebauthnChallenge.used_at.is_not(None), AuthWebauthnChallenge.expires_at <= now)))
    ch = AuthWebauthnChallenge(actor_id=ctx.actor.actor_id, session_id=sid, purpose=purpose,
                               challenge=bytes_to_base64url(challenge), created_at=now,
                               expires_at=now + timedelta(seconds=CHALLENGE_SECONDS), subject_id=subject_id,
                               action=action)
    db.add(ch)
    db.flush()
    return ch


def _failed(ctx: Ctx, action: str, reason_class: str, *, status: int = 400, error: str,
            message: str = "The security key response could not be verified.") -> HTTPException:
    """Record the failure (reason class only, never the credential or code) with anything already decided, such as a
    challenge marked used, and return the one answer every failure of this kind gets."""
    audit(ctx.db, action=action, object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor, tenant_id=None,
          reason=f"{reason_class}; session {ctx.db.info.get('auth_session_id')}")
    ctx.db.commit()
    return HTTPException(status, {"error": error, "message": message})


def _take_challenge(ctx: Ctx, challenge_id: str, purpose: str, sid: str, action: str, error: str,
                    subject_id: str | None = None) -> AuthWebauthnChallenge:
    """The caller's live challenge, locked and marked used: each challenge is answered once, whatever the outcome. It
    must have been issued to this principal and session, for this purpose and (where it names one) this subject."""
    ch = ctx.db.get(AuthWebauthnChallenge, challenge_id, with_for_update=True)
    if (ch is None or ch.actor_id != ctx.actor.actor_id or ch.purpose != purpose or ch.session_id != sid
            or ch.subject_id != subject_id):
        raise _failed(ctx, action, "UNKNOWN_CHALLENGE", error=error)
    if ch.used_at is not None:
        raise _failed(ctx, action, "CHALLENGE_ALREADY_USED", error=error)
    ch.used_at = _now()
    if ensure_utc(ch.expires_at) <= ch.used_at:
        raise _failed(ctx, action, "CHALLENGE_EXPIRED", error=error)
    return ch


def _check_assertion(ctx: Ctx, ch: AuthWebauthnChallenge, credential: Any,
                     exclude: str | None = None) -> tuple[AuthWebauthnCredential | None, str]:
    """Verify navigator.credentials.get()'s result against `ch` with one of the caller's enrolled keys (never the key
    `exclude`). On success advance that key's signature counter and return (key, ""); otherwise (None, reason class)."""
    rp_id, _, origins = relying_party()
    try:
        presented = bytes_to_base64url(base64url_to_bytes(str(credential.get("rawId") or "")))
    except BAD_CREDENTIAL:
        presented = ""
    q = select(AuthWebauthnCredential).where(
        AuthWebauthnCredential.credential_id == presented, AuthWebauthnCredential.actor_id == ctx.actor.actor_id,
        AuthWebauthnCredential.revoked_at.is_(None))
    if exclude is not None:
        q = q.where(AuthWebauthnCredential.id != exclude)
    key = ctx.db.execute(q.with_for_update()).scalars().first() if presented else None
    if key is None:
        return None, "UNKNOWN_CREDENTIAL"
    try:
        v = verify_authentication_response(credential=credential, expected_challenge=base64url_to_bytes(ch.challenge),
                                           expected_rp_id=rp_id, expected_origin=origins,
                                           credential_public_key=key.public_key,
                                           credential_current_sign_count=key.sign_count,
                                           require_user_verification=True)
    except BAD_CREDENTIAL:  # includes a signature counter that did not advance (a cloned authenticator)
        return None, "INVALID_ASSERTION"
    if bytes_to_base64url(v.credential_id) != key.credential_id:
        return None, "CREDENTIAL_MISMATCH"
    key.sign_count, key.last_used_at = v.new_sign_count, _now()
    return key, ""


def _verify_assertion(ctx: Ctx, ch: AuthWebauthnChallenge, credential: dict[str, Any], *, failed: str, error: str,
                      exclude: str | None = None) -> AuthWebauthnCredential:
    """_check_assertion, with every failure recorded and answered alike."""
    key, why = _check_assertion(ctx, ch, credential, exclude)
    if key is None:
        raise _failed(ctx, failed, why, error=error)
    return key


def _authorisation(ctx: Ctx, sid: str, purpose: str, keys: list[AuthWebauthnCredential],
                   subject_id: str | None = None, action: str | None = None, challenge: bytes | None = None) -> dict:
    """Options for navigator.credentials.get() that authorise one operation (`purpose`, on `subject_id`) with `keys`.
    `challenge`: the challenge to sign (default: random)."""
    rp_id, _, _ = relying_party()
    opts = generate_authentication_options(
        rp_id=rp_id, challenge=challenge, timeout=CHALLENGE_SECONDS * 1000,
        user_verification=UserVerificationRequirement.REQUIRED,
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in keys])
    ch = _new_challenge(ctx, sid, purpose, opts.challenge, subject_id, action)
    return utc_instants({"challenge_id": ch.challenge_id, "expires_at": ch.expires_at,
                         "public_key": options_to_json_dict(opts)})


def _end_other_sessions(ctx: Ctx, sid: str, now: datetime) -> int:
    """End the caller's sessions other than `sid`, each announced as session.revoked in this transaction; returns how
    many. The caller has locked its challenge, code and keys. The record sequence comes before any session
    (app/platform.py lock_record_seq): a write in flight on one of those sessions may hold it and need its session to
    commit."""
    lock_record_seq(ctx.db)
    ended = []
    for s in ctx.db.execute(select(AuthSession).where(AuthSession.actor_id == ctx.actor.actor_id,
                                                      AuthSession.revoked_at.is_(None),
                                                      AuthSession.session_id != sid)).scalars():
        s.revoked_at = now
        ended.append((s.session_id, s.actor_id))
    record_sessions_revoked(ctx.db, ended, None)
    return len(ended)


def _status(ctx: Ctx) -> dict:
    until = step_up_fresh_until(ctx.db)
    return {"step_up_at": None if until is None else until - timedelta(seconds=security.STEP_UP_MAX_AGE_SECONDS),
            "fresh_until": until, "fresh": until is not None and until > _now(),
            "max_age_seconds": security.STEP_UP_MAX_AGE_SECONDS}


class RegistrationOptionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enrolment_code: str | None = Field(default=None, max_length=64)


class AssertionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: str = Field(min_length=1, max_length=36)
    credential: dict[str, Any]


class RegistrationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    challenge_id: str = Field(min_length=1, max_length=36)
    credential: dict[str, Any]
    label: str | None = Field(default=None, max_length=100)
    # The first key (or a recovery): the single-use code. Any later key: an assertion from an enrolled key.
    enrolment_code: str | None = Field(default=None, max_length=64)
    authorisation: AssertionIn | None = None


class ReasonedAssertionIn(AssertionIn):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=3, max_length=500)


class ReasonIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=3, max_length=500)


@router.get("/step-up")
def step_up_status(ctx: Ctx = Depends(SIGNED_IN)):
    """The caller's own enrolled security keys and whether its session has a current step-up."""
    with capability(ctx.db, "auth"):
        keys = [{"id": c.id, "label": c.label, "created_at": c.created_at, "last_used_at": c.last_used_at}
                for c in _credentials(ctx)]
        out = _status(ctx)
    available = ctx.actor.tenant_id is None and ctx.actor.actor_type == "HUMAN"
    if available and mfa_pause.paused():  # the local development pause (app/mfa_pause.py): said so, keys listed as ever
        out = {**out, "paused": True}
    return utc_instants({"credentials": keys, **out, "available": available})


@router.post("/webauthn/registration/options")
def registration_options(body: RegistrationOptionsIn | None = Body(default=None), ctx: Ctx = Depends(PLATFORM_SELF)):
    """Options for navigator.credentials.create(). With no key enrolled, the single-use enrolment code is required (it is
    checked here and used at registration). With keys enrolled, the answer also carries `authorisation`: options for
    navigator.credentials.get() whose result, from an enrolled key, must accompany the registration (a recovery code
    stands in for it)."""
    sid, db = _session_id(ctx), ctx.db
    rp_id, rp_name, _ = relying_party()
    failed = "auth.mfa_enrolment_failed"
    code = body.enrolment_code if body else None
    with capability(db, "auth"):
        xact_lock(db, "webauthn-enrolment", ctx.actor.actor_id)
        existing = _credentials(ctx)
        if code:
            row, why = take_code(db, actor_id=ctx.actor.actor_id, text=code, has_keys=bool(existing))
            if row is None:
                raise _failed(ctx, failed, why, error="ENROLMENT_CODE_INVALID", message=CODE_INVALID_MESSAGE)
        elif not existing:
            raise ctx.deny("ENROLMENT_CODE_REQUIRED", "The first security key needs a single-use enrolment code.",
                           public=ENROLMENT_CODE_REQUIRED)
        opts = generate_registration_options(
            rp_id=rp_id, rp_name=rp_name, user_id=ctx.actor.actor_id.encode(),
            user_name=ctx.actor.email or ctx.actor.actor_id, user_display_name=ctx.actor.display_name,
            attestation=AttestationConveyancePreference.NONE, timeout=CHALLENGE_SECONDS * 1000,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.DISCOURAGED, user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
                                 for c in existing],
            supported_pub_key_algs=ALGORITHMS)
        ch = _new_challenge(ctx, sid, "REGISTER", opts.challenge)
        out = {"challenge_id": ch.challenge_id, "expires_at": ch.expires_at, "public_key": options_to_json_dict(opts)}
        if existing and not code:
            out["authorisation"] = _authorisation(ctx, sid, "ADD_KEY", existing)
        db.commit()
    return utc_instants(out)


@router.post("/webauthn/registration", status_code=201)
def register(body: RegistrationIn, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Verify navigator.credentials.create()'s result and enrol the key. Audited as auth.mfa_enrolled, naming what
    authorised it: the enrolment code (first key, recovery) or the enrolled key that confirmed it."""
    sid, db = _session_id(ctx), ctx.db
    rp_id, _, origins = relying_party()
    failed, error = "auth.mfa_enrolment_failed", "ENROLMENT_FAILED"
    with capability(db, "auth"):
        xact_lock(db, "webauthn-enrolment", ctx.actor.actor_id)  # enrolments of one principal never interleave
        ch = _take_challenge(ctx, body.challenge_id, "REGISTER", sid, failed, error)
        existing = _credentials(ctx)
        code_row: AuthEnrolmentCode | None = None
        authoriser: AuthWebauthnCredential | None = None
        if body.enrolment_code:
            code_row, why = take_code(db, actor_id=ctx.actor.actor_id, text=body.enrolment_code,
                                      has_keys=bool(existing))
            if code_row is None:
                raise _failed(ctx, failed, why, error="ENROLMENT_CODE_INVALID", message=CODE_INVALID_MESSAGE)
        elif not existing:
            raise _failed(ctx, failed, "ENROLMENT_CODE_REQUIRED", status=403, **ENROLMENT_CODE_REQUIRED)
        elif body.authorisation is None:
            raise _failed(ctx, failed, "KEY_AUTHORISATION_REQUIRED", status=403, **KEY_AUTHORISATION_REQUIRED)
        else:
            ach = _take_challenge(ctx, body.authorisation.challenge_id, "ADD_KEY", sid, failed, error)
            authoriser = _verify_assertion(ctx, ach, body.authorisation.credential, failed=failed, error=error)
        try:
            v = verify_registration_response(credential=body.credential,
                                             expected_challenge=base64url_to_bytes(ch.challenge),
                                             expected_rp_id=rp_id, expected_origin=origins,
                                             require_user_verification=True, supported_pub_key_algs=ALGORITHMS)
        except BAD_CREDENTIAL:
            raise _failed(ctx, failed, "INVALID_ATTESTATION", error=error) from None
        cred_id = bytes_to_base64url(v.credential_id)
        if db.execute(select(AuthWebauthnCredential.id).where(
                AuthWebauthnCredential.credential_id == cred_id)).first() is not None:
            raise _failed(ctx, failed, "CREDENTIAL_ALREADY_REGISTERED", status=409,
                          error="CREDENTIAL_ALREADY_REGISTERED", message="This security key is already registered.")
        now = _now()
        row = AuthWebauthnCredential(credential_id=cred_id, actor_id=ctx.actor.actor_id,
                                     public_key=v.credential_public_key, sign_count=v.sign_count,
                                     label=body.label or None, created_at=now)
        db.add(row)
        try:
            db.flush()
        except IntegrityError:  # registered concurrently by another principal
            db.rollback()
            raise HTTPException(409, {"error": "CREDENTIAL_ALREADY_REGISTERED",
                                      "message": "This security key is already registered."}) from None
        basis, replaced = f"credential {authoriser.id}" if authoriser else "", ""
        if code_row is not None:
            code_row.used_at, code_row.used_session_id, code_row.used_credential_id = now, sid, row.id
            basis = f"{code_row.purpose.lower().replace('_', '-')} code {code_row.code_id}"
            if code_row.purpose == RECOVERY:  # the lost keys stop working, and so does every other session
                for k in existing:
                    k.revoked_at = now
                replaced = (f"; {len(existing)} earlier key(s) revoked, "
                            f"{_end_other_sessions(ctx, sid, now)} other session(s) ended")
        db.flush()
        audit(db, action="auth.mfa_enrolled", object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
              tenant_id=None, new="WEBAUTHN",
              reason=(f"credential {row.id}" + (f" (label {row.label!r})" if row.label else "")
                      + f"; authorised by {basis}; session {sid}{replaced}"))
        db.commit()
    return utc_instants({"id": row.id, "label": row.label, "created_at": row.created_at})


@router.post("/step-up/options")
def step_up_options(ctx: Ctx = Depends(PLATFORM_SELF)):
    """Options for navigator.credentials.get(). With no enrolled key there is no step-up, and nothing weaker stands in
    for one (ZA-IAM-001 §20)."""
    sid, db = _session_id(ctx), ctx.db
    rp_id, _, _ = relying_party()
    with capability(db, "auth"):
        keys = _credentials(ctx)
        if not keys:
            raise HTTPException(409, {"error": "MFA_NOT_ENROLLED",
                                      "message": "Enrol a security key before confirming a privileged action."})
        opts = generate_authentication_options(
            rp_id=rp_id, timeout=CHALLENGE_SECONDS * 1000, user_verification=UserVerificationRequirement.REQUIRED,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in keys])
        ch = _new_challenge(ctx, sid, "STEP_UP", opts.challenge)
        db.commit()
    return utc_instants({"challenge_id": ch.challenge_id, "expires_at": ch.expires_at,
                         "public_key": options_to_json_dict(opts)})


@router.post("/step-up")
def step_up(body: AssertionIn, request: Request, response: Response, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Verify navigator.credentials.get()'s result. On success the session is replaced by a new one marked as stepped
    up (new token, same expiry); the old token stops working. Audited as auth.step_up / auth.step_up_failed. The answer
    carries the new bearer token, so it is never cached (Cache-Control: no-store, as for the recovery code below)."""
    sid, db = _session_id(ctx), ctx.db
    failed, error = "auth.step_up_failed", "STEP_UP_FAILED"
    with capability(db, "auth"):
        ch = _take_challenge(ctx, body.challenge_id, "STEP_UP", sid, failed, error)
        key = _verify_assertion(ctx, ch, body.credential, failed=failed, error=error)
        now = key.last_used_at
        # SA5 BE-02: serialised with a deactivation of this account, which locks the same credential row before it
        # revokes the account's sessions (app/iam.py set_account_status), as sign-in does (app/auth.py). A step-up
        # that waited for a deactivation reads its session revoked below and is refused; a deactivation that waited
        # for a step-up finds and revokes the session it created. Credential, record sequence, then session: the order
        # sign-in, password change and deactivation take them in (app/platform.py lock_record_seq).
        db.get(AuthCredential, ctx.actor.actor_id, with_for_update=True)
        lock_record_seq(db)
        # A concurrent logout or second step-up waits or wins; read again now that it is locked.
        old = db.get(AuthSession, sid, with_for_update=True, populate_existing=True)
        if old is None or old.revoked_at is not None or ensure_utc(old.expires_at) <= now:
            raise HTTPException(401, "Session is no longer valid; sign in again")
        # ZA-IAM-001 §03: a new session ID after step-up. Same expiry: a step-up never extends a session.
        new = AuthSession(actor_id=ctx.actor.actor_id, created_at=now, expires_at=old.expires_at,
                          user_agent=(request.headers.get("user-agent") or old.user_agent or "")[:300], step_up_at=now)
        token = issue_token(new)
        db.add(new)
        old.revoked_at = now
        db.flush()
        set_principal(db, None, ctx.actor.actor_id, new.session_id, ctx.actor.actor_type)  # checked again at commit
        audit(db, action="auth.step_up", object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
              tenant_id=None, new="WEBAUTHN", reason=f"credential {key.id}; session {sid} replaced by {new.session_id}")
        record_sessions_revoked(db, [(sid, ctx.actor.actor_id)], None)
        db.commit()
    response.headers["Cache-Control"] = "no-store"
    return utc_instants({"token": token, "expires_at": new.expires_at, "step_up_at": now,
                         "fresh_until": now + timedelta(seconds=security.STEP_UP_MAX_AGE_SECONDS),
                         "max_age_seconds": security.STEP_UP_MAX_AGE_SECONDS})


# ================================================================ confirmation of one platform write (D2, migration 0020)
PLATFORM_ACTION = "PLATFORM_ACTION"
MAX_PROOF_CHARS = 16_384  # an assertion is well under 2 KiB; anything far larger is refused unread


# A platform write's body, as confirmed: at most this many characters (the largest, creating an organisation, is well
# under 2,000). The challenge of a PLATFORM_ACTION is NONCE_BYTES random bytes and then the 32-byte SHA-256 digest of
# the body's UTF-8 bytes.
BODY_MAX_CHARS = 16_384
NONCE_BYTES = 32
# What the target of each kind of action is called where the person is shown it (by the route parameter naming it).
TARGET_KIND = {"tenant_id": "Organisation", "actor_id": "Organisation Admin", "principal_id": "Account",
               "appointment_id": "Appointment request", "request_id": "Recovery request"}
BODY_MISMATCH_MESSAGE = ("The security key confirmed different values from the ones sent, so nothing was changed. "
                         "Check the values and confirm again.")


def body_digest(body: bytes | None) -> bytes:
    """SHA-256 of a request body's exact bytes (none: the empty body)."""
    return hashlib.sha256(body or b"").digest()


def _body_matches(ch: AuthWebauthnChallenge, body: bytes | None) -> bool:
    """Whether a PLATFORM_ACTION challenge was issued for exactly `body` (constant-time comparison)."""
    try:
        raw = base64url_to_bytes(ch.challenge)
    except (ValueError, TypeError):
        return False
    return len(raw) == NONCE_BYTES + 32 and hmac.compare_digest(raw[NONCE_BYTES:], body_digest(body))


def _shown_values(action: str, text: str) -> list[dict]:
    """The values of `action`'s request body the person is shown before confirming it (security.STEP_UP_DISPLAY), read
    from that exact body as the API will read it. A field the body does not give is left out; a body that is not a JSON
    object shows none (the route then refuses it, 422)."""
    _, shows = security.STEP_UP_DISPLAY[action]
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    out = []
    for label, path in shows:
        value: Any = data
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is not None:
            out.append({"label": label, "value": value if isinstance(value, str) else json.dumps(value)})
    return out


class ActionOptionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    subject_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=36)] | None = None
    # The exact text of the request body the confirmation is for, as it will be sent (never trimmed).
    body: str = Field(max_length=BODY_MAX_CHARS)


@router.post("/step-up/action-options")
def action_options(body: ActionOptionsIn, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Options for navigator.credentials.get() that confirm one platform write: `action` (a name a route guard
    requires, e.g. organisation.status) on `subject_id` (the target it names, e.g. the organisation; none for an action
    without a target yet), with `body`, the exact text of that request's body. The answer goes in the X-Step-Up header
    of that request, as base64url of the JSON {"challenge_id", "credential"}. The challenge is single-use, bound to this
    principal, this session, the action and the target, expires after CHALLENGE_SECONDS, and is itself NONCE_BYTES
    random bytes followed by the SHA-256 digest of the body, so the key signs the digest and only a request with exactly
    that body is accepted. The answer also gives what the person is about to confirm, for the browser to show before
    asking for the key: `label` (the action in words), `target` and `values` (security.STEP_UP_DISPLAY), and
    `body_sha256`. The session itself must already have been confirmed with a key at sign-in (app/security.py
    get_ctx)."""
    sid, db = _session_id(ctx), ctx.db
    if body.action not in security.STEP_UP_ACTIONS:
        raise HTTPException(422, {"error": "UNKNOWN_ACTION", "message": "No platform action of that name needs a "
                                                                        "confirmation."})
    if (security.STEP_UP_ACTIONS[body.action] is None) != (body.subject_id is None):
        raise HTTPException(422, {"error": "SUBJECT_MISMATCH",
                                  "message": "Name the target of this action, and only for an action that has one."})
    try:
        digest = body_digest(body.body.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate: no request can carry it as sent
        raise HTTPException(422, {"error": "BODY_INVALID", "message": "The request body is not valid text."})
    with capability(db, "auth"):
        keys = _credentials(ctx)
        if not keys:
            raise HTTPException(409, {"error": "MFA_NOT_ENROLLED",
                                      "message": "Enrol a security key before confirming a privileged action."})
        out = _authorisation(ctx, sid, PLATFORM_ACTION, keys, subject_id=body.subject_id, action=body.action,
                             challenge=secrets.token_bytes(NONCE_BYTES) + digest)
        db.commit()
    param = security.STEP_UP_ACTIONS[body.action]
    return {**out, "action": body.action, "subject_id": body.subject_id,
            "label": security.STEP_UP_DISPLAY[body.action][0],
            "target": None if param is None else {"kind": TARGET_KIND.get(param, param), "id": body.subject_id},
            "values": _shown_values(body.action, body.body), "body_sha256": digest.hex()}


def _proof(text: str) -> tuple[str, dict] | None:
    """(challenge_id, credential) from an X-Step-Up header, or None if it is not one."""
    if len(text) > MAX_PROOF_CHARS:
        return None
    try:
        data = json.loads(base64url_to_bytes(text.strip()))
    except (ValueError, TypeError):
        return None
    cid, credential = (data.get("challenge_id"), data.get("credential")) if isinstance(data, dict) else (None, None)
    if not (isinstance(cid, str) and 0 < len(cid) <= 36 and isinstance(credential, dict)):
        return None
    return cid, credential


def consume_action_proof(ctx: Ctx, action: str, subject_id: str | None) -> None:
    """Called by Ctx.check for a route guarded with ``authorize(..., step_up=<action>)``, after the permission check,
    and by reject_recovery itself, after it has locked the request (REJECT_RECOVERY, register_step_up_action).
    Accept the request's X-Step-Up confirmation only if it answers a PLATFORM_ACTION challenge issued to this principal
    and this session for exactly `action` on `subject_id`, not yet used and not expired, with a valid user-verified
    assertion from one of the principal's enrolled keys. The challenge is marked used in the request's own transaction
    and auth.step_up_action is recorded as it commits, so both happen with the action and one confirmation authorises
    at most one committed action. Anything else is refused (403 STEP_UP_REQUIRED or STEP_UP_FAILED, naming the action
    and target to confirm); a presented challenge of this principal is spent even then, and the failure recorded.

    The confirmation is also bound to this request's exact body (Ctx.step_up_body, read by the route guard): the
    challenge ends with the SHA-256 digest of the body it was issued for, which the key signed, and a request whose body
    has another digest is refused (BODY_MISMATCH), even for the same action, target and session. Byte for byte: the
    same values written differently (spacing, key order) are another body.

    What this does not cover (remaining limitations, security review D2): the browser's own key prompt does not show
    the action or the values; the page shows them first (action-options `label`, `target`, `values`), so the person
    is trusting that page. Code running in the Super Admin's signed-in page (XSS, a malicious extension) could still
    show one thing and have the key confirm another request of its own making. The target is shown by kind and ID,
    not by name."""
    db = ctx.db
    sid = db.info.get("auth_session_id")
    target = f"action {action}" + (f" on {subject_id}" if subject_id is not None else "")
    if mfa_pause.paused():
        # TEMPORARY local-development pause (app/mfa_pause.py): no key is asked for. The permission was checked before
        # this, as always; the action is recorded instead as auth.step_up_action_paused, when (and only if) it commits.
        db.info.setdefault(security.STEP_UP_AUDITS, []).append(dict(
            action=mfa_pause.PAUSED_ACTION, object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
            tenant_id=None, new="NOT_CONFIRMED",
            reason=(f"{target}; body sha256 {body_digest(ctx.step_up_body).hex()}; {mfa_pause.AUDIT_NOTE}; "
                    f"session {sid}")[:2000]))
        return
    if sid is None or not ctx.step_up_proof:  # the development identity header has no session to bind a proof to
        raise ctx.deny("STEP_UP_REQUIRED", f"{target} needs a WebAuthn confirmation of this action.",
                       public=security.step_up_required(action, subject_id))
    parsed = _proof(ctx.step_up_proof)
    ch, why, now = None, "", _now()
    with capability(db, "auth"):
        if parsed is not None:
            ch = db.get(AuthWebauthnChallenge, parsed[0], with_for_update=True)
            if ch is not None and (ch.actor_id != ctx.actor.actor_id or ch.purpose != PLATFORM_ACTION):
                ch = None  # someone else's challenge, or another kind: never touched
        if ch is None:
            why = "UNKNOWN_CHALLENGE"
        elif ch.session_id != sid:
            why = "WRONG_SESSION"
        elif ch.action != action or ch.subject_id != subject_id:
            why = "WRONG_ACTION"
        elif ch.used_at is not None:
            why = "CHALLENGE_ALREADY_USED"
        elif ensure_utc(ch.expires_at) <= now:
            why = "CHALLENGE_EXPIRED"
        elif not _body_matches(ch, ctx.step_up_body):
            why = "BODY_MISMATCH"
        else:
            ch.used_at = now
            key, why = _check_assertion(ctx, ch, parsed[1])
            if key is not None:
                db.flush()  # the challenge is spent and the counter advanced, in this transaction (auth capability)
                # Recorded when this transaction commits, i.e. only with the action (app/security.py STEP_UP_AUDITS).
                db.info.setdefault(security.STEP_UP_AUDITS, []).append(dict(
                    action="auth.step_up_action", object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
                    tenant_id=None, new="WEBAUTHN",
                    reason=(f"{target}; body sha256 {body_digest(ctx.step_up_body).hex()}; credential {key.id}; "
                            f"challenge {ch.challenge_id}; session {sid}")[:2000]))
                return
        spent = ch.challenge_id if ch is not None else None
    raise _action_refused(ctx, action, subject_id, why, spent, target, sid)


def _action_refused(ctx: Ctx, action: str, subject_id: str | None, why: str, spent: str | None, target: str,
                    sid: str) -> HTTPException:
    """Record a refused confirmation (reason class only, never the assertion), spend the presented challenge so it can
    never be tried again, and return the refusal (also recorded as authorization.denied)."""
    db = ctx.db
    db.rollback()  # nothing the request did so far survives
    with capability(db, "auth"):
        if spent is not None:
            ch = db.get(AuthWebauthnChallenge, spent, with_for_update=True)
            if ch is not None and ch.used_at is None:
                ch.used_at = _now()
        audit(db, action="auth.step_up_failed", object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
              tenant_id=None, reason=f"{why}; {target}; session {sid}"[:2000])
        db.commit()
    return ctx.deny("STEP_UP_FAILED", f"{target}: the WebAuthn confirmation was refused ({why}).",
                    public=security.step_up_required(
                        action, subject_id, error="STEP_UP_FAILED",
                        message=BODY_MISMATCH_MESSAGE if why == "BODY_MISMATCH" else
                        "The security key confirmation was not accepted. Confirm the action again."))


# ======================================================================================= key revocation (D4, migration 0017)
def _own_key(keys: list[AuthWebauthnCredential], key_id: str) -> AuthWebauthnCredential:
    key = next((k for k in keys if k.id == key_id), None)
    if key is None:
        raise HTTPException(404, {"error": "KEY_NOT_FOUND", "message": "No such security key on your account."})
    if len(keys) < 2:
        raise HTTPException(409, LAST_KEY)
    return key


@router.post("/webauthn/credentials/{key_id}/revocation/options")
def key_revocation_options(key_id: str, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Options for navigator.credentials.get() with any of the caller's other keys, to revoke `key_id`."""
    sid, db = _session_id(ctx), ctx.db
    with capability(db, "auth"):
        xact_lock(db, "webauthn-enrolment", ctx.actor.actor_id)
        keys = _credentials(ctx)
        target = _own_key(keys, key_id)
        out = _authorisation(ctx, sid, "REVOKE_KEY", [k for k in keys if k.id != target.id], subject_id=target.id)
        db.commit()
    return out


@router.post("/webauthn/credentials/{key_id}/revoke")
def revoke_key(key_id: str, body: ReasonedAssertionIn, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Revoke one of the caller's keys, confirmed with another of them. The caller's other sessions end. Audited as
    auth.mfa_revoked / auth.mfa_revocation_failed."""
    sid, db = _session_id(ctx), ctx.db
    failed, error = "auth.mfa_revocation_failed", "KEY_REVOCATION_FAILED"
    with capability(db, "auth"):
        xact_lock(db, "webauthn-enrolment", ctx.actor.actor_id)
        ch = _take_challenge(ctx, body.challenge_id, "REVOKE_KEY", sid, failed, error, subject_id=key_id)
        target = _own_key(_credentials(ctx), key_id)
        authoriser = _verify_assertion(ctx, ch, body.credential, failed=failed, error=error, exclude=target.id)
        now = _now()
        target.revoked_at = now
        ended = _end_other_sessions(ctx, sid, now)
        db.flush()
        audit(db, action="auth.mfa_revoked", object_type="Actor", object_id=ctx.actor.actor_id, actor=ctx.actor,
              tenant_id=None, prior="WEBAUTHN", new="REVOKED",
              reason=(f"credential {target.id}" + (f" (label {target.label!r})" if target.label else "")
                      + f" revoked; authorised by credential {authoriser.id}; session {sid}; "
                      f"{ended} other session(s) ended; {body.reason}")[:2000])
        db.commit()
    return utc_instants({"id": target.id, "revoked_at": now, "sessions_ended": ended})


# ================================================================================= lost-key recovery (D6, migration 0017)
def _request_view(r: AuthRecoveryRequest, now: datetime) -> dict:
    expired = r.status == "PENDING" and ensure_utc(r.expires_at) <= now
    return utc_instants({"request_id": r.request_id, "actor_id": r.actor_id, "reason": r.reason,
                         "status": "EXPIRED" if expired else r.status, "created_at": r.created_at,
                         "expires_at": r.expires_at, "decided_by": r.decided_by, "decided_at": r.decided_at,
                         "decision_reason": r.decision_reason})


def _decidable(ctx: Ctx, request_id: str, *, lock: bool) -> AuthRecoveryRequest:
    """The request another Super Admin may decide now, or the refusal."""
    r = ctx.db.get(AuthRecoveryRequest, request_id, with_for_update=lock)
    if r is None:
        raise HTTPException(404, {"error": "RECOVERY_REQUEST_NOT_FOUND", "message": "No such recovery request."})
    if r.actor_id == ctx.actor.actor_id:  # ZA-IAM-001 §18: cannot self-approve (also a CHECK in migration 0017)
        raise ctx.deny("SELF_APPROVAL", "A recovery request is decided by someone other than its requester.",
                       public={"error": "SELF_APPROVAL_FORBIDDEN",
                               "message": "Another Super Admin must decide your recovery request."})
    if r.status != "PENDING":
        raise HTTPException(409, {"error": "RECOVERY_REQUEST_DECIDED", "message": "This request has been decided."})
    if ensure_utc(r.expires_at) <= _now():
        raise HTTPException(409, {"error": "RECOVERY_REQUEST_EXPIRED", "message": "This request has expired."})
    return r


def _holds(ctx: Ctx, permission: str) -> bool:
    from .iam import role_permissions
    return any(permission in role_permissions(g.role_code) for g in ctx.grants())


@router.post("/webauthn/recovery-requests", status_code=201)
def request_recovery(body: ReasonIn, ctx: Ctx = Depends(PLATFORM_SELF)):
    """Ask another Super Admin to approve replacing the caller's lost security keys. Audited as auth.recovery_requested.
    A principal with no key gets a first-key code from the operator instead."""
    sid, db = _session_id(ctx), ctx.db
    now = _now()
    with capability(db, "auth"):
        xact_lock(db, "webauthn-enrolment", ctx.actor.actor_id)
        if not _credentials(ctx):
            raise HTTPException(409, {"error": "NO_KEY_TO_RECOVER",
                                      "message": "You have no security key to recover. Your platform operator issues "
                                                 "the code for a first key."})
        live = db.execute(select(AuthRecoveryRequest).where(
            AuthRecoveryRequest.actor_id == ctx.actor.actor_id, AuthRecoveryRequest.status == "PENDING")).scalars()
        if any(ensure_utc(x.expires_at) > now for x in live):
            raise HTTPException(409, {"error": "RECOVERY_ALREADY_REQUESTED",
                                      "message": "You already have a recovery request waiting for a decision."})
        r = AuthRecoveryRequest(actor_id=ctx.actor.actor_id, session_id=sid, reason=body.reason, status="PENDING",
                                created_at=now, expires_at=now + timedelta(hours=RECOVERY_REQUEST_HOURS))
        db.add(r)
        db.flush()
        audit(db, action="auth.recovery_requested", object_type="Actor", object_id=ctx.actor.actor_id,
              actor=ctx.actor, tenant_id=None, new="PENDING",
              reason=f"request {r.request_id}; session {sid}; {body.reason}"[:2000])
        db.commit()
        return _request_view(r, now)


@router.get("/webauthn/recovery-requests")
def recovery_requests(ctx: Ctx = Depends(SIGNED_IN)):
    """The caller's own recovery requests, and (for a Super Admin) the requests of others waiting for a decision. Like
    GET /auth/step-up, any signed-in principal may ask; only HUMAN platform principals ever have any."""
    now = _now()
    if not (ctx.actor.tenant_id is None and ctx.actor.actor_type == "HUMAN"):
        return {"own": [], "awaiting_decision": []}
    with capability(ctx.db, "auth"):
        rows = ctx.db.execute(select(AuthRecoveryRequest).where(or_(
            AuthRecoveryRequest.actor_id == ctx.actor.actor_id, AuthRecoveryRequest.status == "PENDING"))
            .order_by(AuthRecoveryRequest.created_at.desc())).scalars().all()
        own = [_request_view(r, now) for r in rows if r.actor_id == ctx.actor.actor_id][:20]
        waiting = ([_request_view(r, now) for r in rows if r.actor_id != ctx.actor.actor_id and r.status == "PENDING"
                    and ensure_utc(r.expires_at) > now] if _holds(ctx, "manage_organisations") else [])
    return {"own": own, "awaiting_decision": waiting}


@router.post("/webauthn/recovery-requests/{request_id}/approval/options")
def recovery_approval_options(request_id: str, ctx: Ctx = Depends(RECOVERY_APPROVER)):
    """Options for navigator.credentials.get() with the approver's own key, to approve `request_id`."""
    sid, db = _session_id(ctx), ctx.db
    with capability(db, "auth"):
        r = _decidable(ctx, request_id, lock=False)
        keys = _credentials(ctx)
        if not keys:
            raise HTTPException(409, {"error": "MFA_NOT_ENROLLED",
                                      "message": "Enrol a security key before approving a recovery."})
        out = _authorisation(ctx, sid, "APPROVE_RECOVERY", keys, subject_id=r.request_id)
        db.commit()
    return out


@router.post("/webauthn/recovery-requests/{request_id}/approve")
def approve_recovery(request_id: str, body: ReasonedAssertionIn, response: Response,
                     ctx: Ctx = Depends(RECOVERY_APPROVER)):
    """Approve another Super Admin's recovery with the approver's own key. Returns the single-use RECOVERY code, once:
    the approver hands it over after checking the requester's identity by a channel other than the platform. Audited
    as auth.recovery_approved and auth.enrolment_code_issued (the code itself is never recorded)."""
    sid, db = _session_id(ctx), ctx.db
    failed, error = "auth.recovery_approval_failed", "RECOVERY_APPROVAL_FAILED"
    with capability(db, "auth"):
        r = _decidable(ctx, request_id, lock=True)
        ch = _take_challenge(ctx, body.challenge_id, "APPROVE_RECOVERY", sid, failed, error, subject_id=r.request_id)
        key = _verify_assertion(ctx, ch, body.credential, failed=failed, error=error)
        try:
            code, row = issue_code(db, actor=db.get(Actor, r.actor_id), purpose=RECOVERY,
                                   issued_by=f"approver {ctx.actor.actor_id} (session {sid})",
                                   reason=f"recovery request {r.request_id} approved: {body.reason}",
                                   issuer=ctx.actor, request_id=r.request_id)
        except EnrolmentError as e:
            raise HTTPException(409, {"error": "RECOVERY_NOT_POSSIBLE", "message": str(e)}) from None
        now = _now()
        r.status, r.decided_by, r.decided_at = "APPROVED", ctx.actor.actor_id, now
        r.decided_session_id, r.decision_reason = sid, body.reason
        db.flush()
        audit(db, action="auth.recovery_approved", object_type="Actor", object_id=r.actor_id, actor=ctx.actor,
              tenant_id=None, prior="PENDING", new="APPROVED",
              reason=(f"request {r.request_id}; approver session {sid}; authorised by credential {key.id}; "
                      f"code {row.code_id}; {body.reason}")[:2000])
        db.commit()
    response.headers["Cache-Control"] = "no-store"
    return utc_instants({"request_id": r.request_id, "status": "APPROVED", "recovery_code": display(code),
                         "code_id": row.code_id, "code_expires_at": row.expires_at})


@router.post("/webauthn/recovery-requests/{request_id}/reject")
def reject_recovery(request_id: str, body: ReasonIn, ctx: Ctx = Depends(RECOVERY_APPROVER),
                    raw: bytes = Depends(security.request_body)):
    """Refuse another Super Admin's recovery request, confirmed with the rejecting Super Admin's own key (T4-11): the
    X-Step-Up confirmation of REJECT_RECOVERY on this request, for this exact body, as every other platform write
    (POST /auth/step-up/action-options; 403 STEP_UP_REQUIRED or STEP_UP_FAILED otherwise). It is consumed after the
    request row is locked, the order of the approval (request row, challenge, key), so an approval and a rejection of
    one request never wait for each other in a circle; a request that cannot be decided is refused first, as there, and
    its confirmation is then not consumed. Audited as auth.recovery_rejected (and auth.step_up_action)."""
    sid, db = _session_id(ctx), ctx.db
    with capability(db, "auth"):
        r = _decidable(ctx, request_id, lock=True)
        ctx.step_up_body = raw
        consume_action_proof(ctx, REJECT_RECOVERY, r.request_id)
        now = _now()
        r.status, r.decided_by, r.decided_at = "REJECTED", ctx.actor.actor_id, now
        r.decided_session_id, r.decision_reason = sid, body.reason
        db.flush()
        audit(db, action="auth.recovery_rejected", object_type="Actor", object_id=r.actor_id, actor=ctx.actor,
              tenant_id=None, prior="PENDING", new="REJECTED",
              reason=f"request {r.request_id}; session {sid}; {body.reason}"[:2000])
        db.commit()
        return _request_view(r, now)
