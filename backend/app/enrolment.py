"""Single-use enrolment codes for platform security keys, and the operator command that issues them (SA5 BE-01 F1).

Why: a copied session token used to be enough to enrol a keyless Super Admin's first key, step up with it and remove
Organisation Admins (F1, reproduced 7 December 2026). The first key now also needs a code issued on the server by an
operator and delivered to the account holder by a channel the browser session does not control.

Authority: the project head's instruction of 7 December 2026 to implement the recommendation of the F1 decision record
(https://claude.ai/artifact/QBQeaoVstNoujC8LWACWFq). Its per-owner approval fields are still blank, so every value
below is a named constant that a ratified decision changes, each pinned by a test (tests/test_enrolment_security.py):

* FIRST_KEY codes (D1): issued only by this command, for an active HUMAN platform principal with no security key;
  valid DEFAULT_MINUTES (MIN_MINUTES to MAX_MINUTES); used once, by that principal only. The operator who runs
  bootstrap can already create Super Admins, so this adds no new trusted party; it makes the existing one explicit.
* RECOVERY codes (D6, D7): issued by an independent approver when they approve a recovery request (app/step_up.py), or
  by this command in an emergency under dual control (two named operators and an incident reference). Using one
  enrols a new key, revokes every earlier key of the principal and ends its other sessions.
* A code is 160 random bits: 32 characters of RFC 4648 base32, shown once in groups of four. Only the SHA-256 of its
  canonical form is stored. Codes never appear in audit records, logs or any later response.
* Only the latest code of a principal and purpose works (A7 of the CTO response of 14 December 2026): issuing one
  supersedes every earlier unused one, in a transaction serialised on the principal's enrolment lock (issue_code).

Operator command. Run it where the deployment runs migrations, with the installation's own settings: DATABASE_ADMIN_URL,
DATABASE_URL, ZA_ENVIRONMENT and its context key (ZA_DB_CONTEXT_KEY or ZA_DATA_DIR). Unless they all belong to the one
installation, every subcommand refuses before it reads or changes anything (app/migrate.py refuse_wrong_installation):

    python -m app.enrolment issue --email ADDRESS --issued-by NAME --reason TEXT [--minutes N]
    python -m app.enrolment issue --email ADDRESS --recovery --issued-by NAME --second-operator NAME \\
        --incident REFERENCE --reason TEXT [--minutes N]
    python -m app.enrolment revoke --code-id ID --issued-by NAME --reason TEXT
    python -m app.enrolment status

docs/ci-cd.md, "Enrolling a platform account's first security key", is the procedure.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

if __name__ == "__main__":  # an operator tool, as app.migrate: backend/.env may supply DATABASE_ADMIN_URL. Must run
    os.environ.setdefault("ZA_ADMIN_TOOL", "1")  # before app.db is first imported (by .models, below).

from .engines.locks import xact_lock  # noqa: E402
from .models import ACCOUNT_ACTIVE, Actor, AuthEnrolmentCode, AuthWebauthnCredential  # noqa: E402
from .platform import audit, ensure_utc  # noqa: E402

FIRST_KEY, RECOVERY = "FIRST_KEY", "RECOVERY"
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"  # RFC 4648 base32: no 0/1/8/9, so no O/0 or I/1 confusion
CODE_LENGTH = 32                                 # 32 x 5 bits = 160 bits
DEFAULT_MINUTES, MIN_MINUTES, MAX_MINUTES = 30, 5, 60
RECOVERY_REQUEST_HOURS = 24
_CANONICAL = re.compile(f"[{ALPHABET}]{{{CODE_LENGTH}}}")


class EnrolmentError(ValueError):
    """A code cannot be issued or revoked as asked; the message says why, in words for the operator."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def display(code: str) -> str:
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def canonical(text: object) -> str | None:
    """The code as stored (hashed): spaces and hyphens removed, upper case. None for anything that cannot be a code."""
    if not isinstance(text, str) or len(text) > 64:
        return None
    t = re.sub(r"[\s-]", "", text).upper()
    return t if _CANONICAL.fullmatch(t) else None


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def active_keys(db: Session, actor_id: str) -> list[AuthWebauthnCredential]:
    return list(db.execute(select(AuthWebauthnCredential).where(
        AuthWebauthnCredential.actor_id == actor_id, AuthWebauthnCredential.revoked_at.is_(None))
        .order_by(AuthWebauthnCredential.created_at, AuthWebauthnCredential.id)).scalars())


def superseded(db: Session, row: AuthEnrolmentCode) -> bool:
    """Whether a later code has been issued to the same principal for the same purpose: only the latest one works (A7:
    issuing a code invalidates every earlier unused code of that principal and purpose). Derived from the later row,
    which the same serialised issuance inserts; the runtime role may not write revoked_at (migration 0017).

    "Later" is issuance order: issue_code gives each code a created_at strictly after every earlier code of the principal
    and purpose, whatever the issuing host's clock says, so the last committed issuance is the only latest code. Equal
    created_at values (possible only for codes issued before 16 December 2026) are ordered by code_id, so at most one
    code is ever the latest."""
    return db.execute(select(AuthEnrolmentCode.code_id).where(
        AuthEnrolmentCode.actor_id == row.actor_id, AuthEnrolmentCode.purpose == row.purpose,
        or_(AuthEnrolmentCode.created_at > row.created_at,
            and_(AuthEnrolmentCode.created_at == row.created_at, AuthEnrolmentCode.code_id > row.code_id)))
        .limit(1)).first() is not None


def platform_human(actor: Actor | None) -> str | None:
    """Why `actor` cannot hold a platform security key, or None if it can."""
    if actor is None:
        return "no such account"
    if actor.tenant_id is not None or actor.actor_type != "HUMAN":
        return "not a HUMAN platform account (security keys are for Zoiko platform staff)"
    if actor.status != ACCOUNT_ACTIVE:
        return f"the account is {actor.status}"
    return None


def issue_code(db: Session, *, actor: Actor, purpose: str, issued_by: str, reason: str,
               minutes: int = DEFAULT_MINUTES, issuer: Actor | None = None, request_id: str | None = None,
               emergency: bool = False) -> tuple[str, AuthEnrolmentCode]:
    """Create a code for `actor` and audit it. Returns (the code, shown once; the row). The caller holds the `auth`
    capability (runtime role) or the migration role, and commits."""
    if purpose not in (FIRST_KEY, RECOVERY):
        raise EnrolmentError(f"unknown purpose {purpose!r}")
    if (problem := platform_human(actor)) is not None:
        raise EnrolmentError(problem)
    if not MIN_MINUTES <= minutes <= MAX_MINUTES:
        raise EnrolmentError(f"a code is valid for {MIN_MINUTES} to {MAX_MINUTES} minutes (asked for {minutes})")
    reason, issued_by = (reason or "").strip(), (issued_by or "").strip()
    if not 3 <= len(reason) <= 500:
        raise EnrolmentError("a reason of 3 to 500 characters is required")
    if not 2 <= len(issued_by) <= 300:
        raise EnrolmentError("the issuer must be named")
    # A7 (CTO response of 14 December 2026; implementation authorised by the task brief of 16 December): a code is
    # issued, and every earlier unused code of the principal and purpose stops working, in one serialised transaction.
    # The principal's enrolment lock is the one key enrolment takes before it reads a code (app/step_up.py), so issuing
    # and redeeming one person's codes run one after the other, and a later code is always the later-committed one.
    xact_lock(db, "webauthn-enrolment", actor.actor_id)
    keys = active_keys(db, actor.actor_id)
    if purpose == FIRST_KEY and keys:
        raise EnrolmentError("the account already has a security key: a further key is added with that key, and a "
                             "lost key is replaced through recovery")
    if purpose == RECOVERY and not keys:
        raise EnrolmentError("the account has no security key to recover: issue a first-key code instead")
    now = _now()
    replaced = [c.code_id for c in db.execute(select(AuthEnrolmentCode).where(
        AuthEnrolmentCode.actor_id == actor.actor_id, AuthEnrolmentCode.purpose == purpose,
        AuthEnrolmentCode.used_at.is_(None), AuthEnrolmentCode.revoked_at.is_(None))
        .order_by(AuthEnrolmentCode.created_at)).scalars()
        if ensure_utc(c.expires_at) > now and not superseded(db, c)]
    # Issuance order, not wall-clock order: strictly after the latest earlier code of the principal and purpose. Under the
    # lock above every earlier issuance has committed and is visible here, so this holds even when this host's clock reads
    # the same instant as the previous issuance's, or an earlier one (a clock step back, or another host's clock).
    latest = db.execute(select(func.max(AuthEnrolmentCode.created_at)).where(
        AuthEnrolmentCode.actor_id == actor.actor_id, AuthEnrolmentCode.purpose == purpose)).scalar()
    created = now if latest is None or ensure_utc(latest) < now else ensure_utc(latest) + timedelta(microseconds=1)
    code = new_code()
    row = AuthEnrolmentCode(actor_id=actor.actor_id, purpose=purpose, code_hash=code_hash(code), issued_by=issued_by,
                            issuer_actor_id=issuer.actor_id if issuer else None, request_id=request_id, reason=reason,
                            created_at=created, expires_at=created + timedelta(minutes=minutes))
    db.add(row)
    db.flush()
    audit(db, action="auth.emergency_recovery_code_issued" if emergency else "auth.enrolment_code_issued",
          object_type="Actor", object_id=actor.actor_id, actor=issuer, tenant_id=None, new=purpose,
          reason=(f"code {row.code_id}; issued by {issued_by}; valid {minutes} minutes"
                  + (f"; request {request_id}" if request_id else "") + f"; {reason}"
                  + (f"; supersedes code {', '.join(replaced)}" if replaced else ""))[:2000])
    return code, row


def take_code(db: Session, *, actor_id: str, text: object, has_keys: bool) -> tuple[AuthEnrolmentCode | None, str]:
    """The live code `text` names for `actor_id`, locked, or (None, the reason class for the audit record). Nothing is
    marked: the caller records the use once the key is enrolled. Every failure reads the same to the caller's client."""
    c = canonical(text)
    if c is None:
        return None, "CODE_INVALID"
    row = db.execute(select(AuthEnrolmentCode).where(AuthEnrolmentCode.code_hash == code_hash(c))
                     .with_for_update()).scalars().first()
    if row is None or row.actor_id != actor_id:
        return None, "CODE_INVALID"
    if row.revoked_at is not None:
        return None, "CODE_REVOKED"
    if row.used_at is not None:
        return None, "CODE_ALREADY_USED"
    if superseded(db, row):  # a later code was issued to this principal for this purpose (A7)
        return None, "CODE_SUPERSEDED"
    if ensure_utc(row.expires_at) <= _now():
        return None, "CODE_EXPIRED"
    if row.purpose == FIRST_KEY and has_keys:
        return None, "CODE_NOT_APPLICABLE"
    return row, ""


def revoke_code(db: Session, *, code_id: str, issued_by: str, reason: str) -> AuthEnrolmentCode:
    """Withdraw an unused code (operator command only: the runtime role cannot)."""
    row = db.get(AuthEnrolmentCode, code_id, with_for_update=True)
    reason, issued_by = (reason or "").strip(), (issued_by or "").strip()
    if row is None:
        raise EnrolmentError("no such code")
    if row.used_at is not None or row.revoked_at is not None:
        raise EnrolmentError("the code has already been used or revoked")
    if not 3 <= len(reason) <= 500 or len(issued_by) < 2:
        raise EnrolmentError("name the operator and give a reason of 3 to 500 characters")
    row.revoked_at = _now()
    audit(db, action="auth.enrolment_code_revoked", object_type="Actor", object_id=row.actor_id, tenant_id=None,
          prior=row.purpose, new="REVOKED", reason=f"code {row.code_id}; revoked by {issued_by}; {reason}"[:2000])
    return row


def platform_accounts(db: Session) -> list[dict]:
    """Every HUMAN platform account, its roles, active keys and live codes (`status` and the minimum-approver check)."""
    from .iam import active_assignments
    now, out = _now(), []
    for a in db.execute(select(Actor).where(Actor.tenant_id.is_(None), Actor.actor_type == "HUMAN")
                        .order_by(func.lower(Actor.email))).scalars():
        live = [c for c in db.execute(select(AuthEnrolmentCode).where(AuthEnrolmentCode.actor_id == a.actor_id))
                .scalars() if c.used_at is None and c.revoked_at is None and ensure_utc(c.expires_at) > now
                and not superseded(db, c)]
        out.append({"actor_id": a.actor_id, "email": a.email, "status": a.status,
                    "roles": sorted({g.role_code for g in active_assignments(db, a)}),
                    "keys": len(active_keys(db, a.actor_id)), "live_codes": [(c.code_id, c.purpose) for c in live]})
    return out


MIN_SUPER_ADMINS_WITH_KEYS = 2  # D9: lost-key recovery needs an independent approver who holds a key


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.enrolment", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("issue", help="issue a single-use code (printed once)")
    i.add_argument("--email", required=True)
    i.add_argument("--recovery", action="store_true", help="emergency recovery code (dual control)")
    i.add_argument("--issued-by", required=True, help="the operator issuing the code")
    i.add_argument("--second-operator", help="recovery only: the second operator approving it")
    i.add_argument("--incident", help="recovery only: the incident or change reference")
    i.add_argument("--reason", required=True)
    i.add_argument("--minutes", type=int, default=DEFAULT_MINUTES)
    r = sub.add_parser("revoke", help="withdraw an unused code")
    r.add_argument("--code-id", required=True)
    r.add_argument("--issued-by", required=True)
    r.add_argument("--reason", required=True)
    sub.add_parser("status", help="platform accounts, their keys and live codes")
    a = p.parse_args(argv)

    from .db import AdminSession, admin_engine
    from .migrate import OperationRefused, refuse_wrong_installation
    if admin_engine is None:  # no migration-role URL: say so instead of failing on an unbound session
        print("ERROR DATABASE_ADMIN_URL (the migration role) is not set. Run this command where migrations run, "
              "with DATABASE_ADMIN_URL in backend/.env or the environment.", file=sys.stderr)
        return 1
    try:
        with AdminSession() as db:
            refuse_wrong_installation(db.connection())
            if a.cmd == "status":
                rows = platform_accounts(db)
                for x in rows:
                    print(f"{x['email'] or x['actor_id']}: {x['status']}, roles {','.join(x['roles']) or '-'}, "
                          f"{x['keys']} key(s), live codes {x['live_codes'] or '-'}")
                ready = sum(1 for x in rows if "SUPER_ADMIN" in x["roles"] and x["keys"] and x["status"] == ACCOUNT_ACTIVE)
                print(f"Super Admins with a security key: {ready} (lost-key recovery needs at least "
                      f"{MIN_SUPER_ADMINS_WITH_KEYS}; below that, only the emergency procedure can recover a key)")
                return 0 if ready >= MIN_SUPER_ADMINS_WITH_KEYS else 3
            if a.cmd == "revoke":
                row = revoke_code(db, code_id=a.code_id, issued_by=a.issued_by, reason=a.reason)
                db.commit()
                print(f"Code {row.code_id} revoked.")
                return 0
            actor = db.execute(select(Actor).where(func.lower(Actor.email) == a.email.strip().lower(),
                                                   Actor.tenant_id.is_(None))).scalars().first()
            issued_by, emergency = a.issued_by.strip(), False
            if a.recovery:
                second, incident = (a.second_operator or "").strip(), (a.incident or "").strip()
                if len(second) < 2 or second.casefold() == issued_by.casefold() or len(incident) < 2:
                    raise EnrolmentError("an emergency recovery code needs a second, different operator "
                                         "(--second-operator) and an incident reference (--incident)")
                issued_by, emergency = f"operator {issued_by} with {second}; incident {incident}", True
            else:
                if a.second_operator or a.incident:
                    raise EnrolmentError("--second-operator and --incident apply to --recovery only")
                issued_by = f"operator {issued_by}"
            code, row = issue_code(db, actor=actor, purpose=RECOVERY if a.recovery else FIRST_KEY,
                                   issued_by=issued_by, reason=a.reason, minutes=a.minutes, emergency=emergency)
            db.commit()
    except (EnrolmentError, OperationRefused) as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    print(f"{'Recovery' if a.recovery else 'First-key'} enrolment code for {actor.email} (code {row.code_id}):")
    print(f"\n    {display(code)}\n")
    print(f"Valid until {ensure_utc(row.expires_at).isoformat().replace('+00:00', 'Z')}, once, for this account only. "
          "Give it to the account holder yourself, by a channel other than the platform. It is not stored and "
          "cannot be shown again.")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
