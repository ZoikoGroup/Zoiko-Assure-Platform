"""TEMPORARY, local-development-only pause of the platform Super Admin's security-key (WebAuthn) MFA.

Requested by the project head (16 December 2026) as a local development convenience, to be resumed later. It is not an
approved change to the authentication policy, and nothing here applies outside one developer's own machine.

Turned on with ZA_DEV_PAUSE_SUPER_ADMIN_MFA=1, and in effect only while ALL of these hold:
* ZA_ENVIRONMENT is exactly ``development`` (unset, ``test``, staging, production or anything else: never);
* the WebAuthn relying party is ``localhost`` (app/webauthn_config.py relying_party: the frontend is served from this
  machine, as http://localhost:5173 is; a deployed environment is refused a localhost RP ID).
Set anywhere else, or to any value but 0 or 1, the API refuses to start (app/main.py, `violation`), so a deployment
can never run with it. Unset or 0 (the default): nothing changes, and every check below is enforced as before.

While it is in effect:
* a Super Admin's password sign-in is not asked for a security key (app/auth.py mfa_required), so the session reaches
  the platform without the enrolment or confirmation screen; the login audit record says the key was not asked for;
* platform writes are not asked for a per-action key confirmation (app/step_up.py consume_action_proof); each is
  recorded instead as ``auth.step_up_action_paused``, naming the action, target, body digest and session;
* every security-key ceremony (enrolling, signing-in and action challenges, key revocation, recovery requests and their
  decisions) answers 409 MFA_PAUSED and changes nothing (app/step_up.py PLATFORM_SELF, RECOVERY_APPROVER);
* sign-in and GET /auth/session report ``"paused": true`` in ``mfa``, and GET /auth/step-up too, so the app says so.

What it does not change: password checks, lockout, sessions and their revalidation, roles and permissions, tenant
isolation and RLS, audit records, and the data. No key, enrolment code, challenge, recovery request or audit row is
deleted or altered. Unset the variable (or set it to 0) and restart the API: every flow is back as it was, and a session
signed in while paused must then confirm its sign-in with a key before it reaches anything else (its step_up_at is
NULL).

Only the standard library and app/webauthn_config.py are imported; the value is read on every use, so the process's
environment at the time is what counts.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

from .webauthn_config import relying_party

FLAG = "ZA_DEV_PAUSE_SUPER_ADMIN_MFA"
ENVIRONMENT = "development"  # the one ZA_ENVIRONMENT value the pause works in
MFA_PAUSED = {"error": "MFA_PAUSED",
              "message": "Security keys are paused in this local development environment "
                         f"({FLAG}=1), so nothing was changed. Turn the pause off and restart the API to use them."}
# Added to the auth.login record of a Super Admin who signed in with the password alone while paused.
AUDIT_NOTE = f"security-key sign-in confirmation paused ({FLAG}, local development only)"
PAUSED_ACTION = "auth.step_up_action_paused"


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def violation(environ: Mapping[str, str] | None = None) -> str | None:
    """Why the API must not start with this environment's pause setting, or None (unset, 0, or 1 where it may apply)."""
    env = _env(environ)
    value = (env.get(FLAG) or "").strip()
    if value in ("", "0"):
        return None
    if value != "1":
        return f"Refusing to start: {FLAG} must be 0 or 1 (it is {value!r})."
    stage = (env.get("ZA_ENVIRONMENT") or "").strip().lower()
    if stage != ENVIRONMENT:
        return (f"Refusing to start: {FLAG}=1 pauses the Super Admin's security-key MFA and is allowed only when "
                f"ZA_ENVIRONMENT is exactly {ENVIRONMENT!r} (it is {stage or 'unset'!r}).")
    try:
        rp_id = relying_party(env)[0]
    except ValueError:  # an origin that cannot be read: not shown to be local, so not paused
        rp_id = "?"
    if not (rp_id == "localhost" or rp_id.endswith(".localhost")):
        return (f"Refusing to start: {FLAG}=1 is allowed only on a local machine, whose WebAuthn relying party is "
                f"localhost (it is {rp_id!r}).")
    return None


def paused(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the Super Admin's security-key MFA is paused now: the flag is 1 and `violation` finds nothing wrong."""
    env = _env(environ)
    return (env.get(FLAG) or "").strip() == "1" and violation(env) is None
