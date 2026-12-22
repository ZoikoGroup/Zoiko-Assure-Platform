"""Organisation employee invitations (ZA-IAM-001 WF-IAM-01 "Invite/link identity"; migration 0024 org_invitation).

An organisation's role administrators invite a new person by email, from Team & Access (frontend /admin/users):

* Who may invite: a HUMAN principal of the organisation holding ``manage_role_assignments`` (TENANT_SECURITY_ADMIN) or
  ``delegate_admin`` (TENANT_OWNER, the Organisation Admin) organisation-wide, as for the role registry (routers/iam.py
  ROLE_ADMIN). Zoiko platform principals hold neither, so no platform role can invite anyone into an organisation.
* Which roles an invitation may propose: exactly those the inviter could assign through the role registry (app/iam.py
  ASSIGNABILITY and ``assign_role``): an Organisation Admin proposes TENANT_SECURITY_ADMIN (``delegate_admin``), a
  security administrator the business roles (``manage_role_assignments``); never TENANT_OWNER (the Super Admin's
  appointment, app/routers/platform.py), EXTERNAL_AUDITOR or SERVICE (not assignable), a platform role, or a role at a
  scope or for a principal type its rule does not allow. An invitation may propose no role: the account then holds none
  until one is assigned (WF-IAM-01 lists "Invite/link identity" and "assign scoped role" as separate actions).
* Not the Super Admin's Organisation Admin appointment: an Organisation Admin's invitation of a security administrator
  needs no second Super Admin (or any Super Admin) and never touches org_admin_appointment.
* The link: 32 random bytes (``secrets.token_urlsafe``), emailed once; only its SHA-256 is stored. It works once, until
  it expires (A13, approved 18 December 2026: 24 hours), and only while the invitation is PENDING. A resend issues a new
  link and replaces the stored hash, so every earlier link stops working; a revocation ends it.
* Acceptance creates the account (HUMAN, ACTIVE, the invited address) with the password the invitee chooses, and grants
  each proposed role only if the person who issued the link in use (the inviter, or whoever last resent it) can still
  grant it then: their account is active and still holds the permission organisation-wide, the role is still
  assignable, an entity scope still names an entity of the organisation, and the validity has not ended. A role that
  fails is not granted, and that is audited (``invitation.role_withheld``). No session is started: the person signs in.
* One account per address across the platform (migration 0014). An address that already has an account cannot accept:
  the person opening the link is told to contact their administrator (Team Lead decision, 22 December 2026, "Refuse at
  acceptance"); the inviter's answer never depends on whether an account exists (no account enumeration). Joining a
  second organisation needs the TenantMembership model, which does not exist (RW-17 Q3, open).

Every change is audited (``invitation.created``, ``invitation.resent``, ``invitation.revoked``, ``invitation.accepted``,
``invitation.acceptance_refused``, ``invitation.role_withheld``, and ``role.assigned`` with its role event for each
granted role). Neither the link nor its hash is ever returned or audited.

Email goes through app/mailer.py only: SMTP when configured, otherwise (development and test) the local outbox, which
sends nothing. The answer says which (``delivery``), never that the email was delivered.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import iam, mailer, ratelimit
from .auth import hash_password
from .db import capability, get_db, set_tenant_scope
from .engines.locks import xact_lock
from .models import (ACCOUNT_ACTIVE, ACTOR_EMAIL_INDEX, INVITATION_ACCEPTED, INVITATION_PENDING,
                     INVITATION_PENDING_INDEX, INVITATION_REVOKED, ORG_ACTIVE, Actor, AuthCredential, Invitation,
                     LegalEntity, RoleAssignment, Tenant)
from .platform import audit, ensure_utc, lock_record_seq, next_record_seq, sha256_hex
from .registration import (_password_problem, _plain, _require_mail, _send_later, _short_email, app_url, token_hash)
from .security import ROLE_PERMISSIONS, Ctx, authorize

router = APIRouter()                          # organisation routes, /api/invitations...
public_router = APIRouter(prefix="/auth")     # the invitee's link, /api/auth/invitations/...

# Same permissions as the role registry (routers/iam.py ROLE_ADMIN); the per-role rule is app/iam.py ASSIGNABILITY.
INVITE_ADMIN = ("manage_role_assignments", "delegate_admin")
INVITATION_TTL = timedelta(hours=24)  # A13 (approved 18 December 2026): an invitation link lives 24 hours
MAX_ROLES = 20
EXPIRED = "EXPIRED"  # derived: a PENDING invitation whose link has expired (never stored)

INVITATION_INVALID = {"error": "TOKEN_INVALID",
                      "message": "This invitation link is invalid or has been replaced by a newer one. Use the most "
                                 "recent invitation email, or ask your administrator to send a new invitation."}
INVITATION_STATES = {
    EXPIRED: (410, "INVITATION_EXPIRED", "This invitation has expired. Ask your administrator to send a new one."),
    INVITATION_REVOKED: (410, "INVITATION_REVOKED", "This invitation was withdrawn. Contact your administrator if you "
                                                    "still need access."),
    INVITATION_ACCEPTED: (410, "INVITATION_USED", "This invitation has already been used. Sign in with the account it "
                                                  "created."),
    "UNAVAILABLE": (410, "INVITATION_UNAVAILABLE", "This invitation can no longer be used. Contact your administrator."),
}
ACCOUNT_EXISTS = {"error": "INVITATION_ACCOUNT_EXISTS",
                  "message": "This invitation can't be used with this email address because it already has a Zoiko "
                             "Assure account. Contact the administrator who invited you."}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _state(inv: Invitation, at: datetime | None = None) -> str:
    if inv.status == INVITATION_PENDING and ensure_utc(inv.expires_at) <= (at or _now()):
        return EXPIRED
    return inv.status


def delivery_channel() -> str:
    """How an invitation email leaves this deployment: ``SMTP`` (handed to the configured SMTP server; delivery is not
    confirmed), ``DEVELOPMENT_OUTBOX`` (development and test: written to the local outbox, never sent) or
    ``UNAVAILABLE``."""
    return {"smtp": "SMTP", "outbox": "DEVELOPMENT_OUTBOX"}.get(mailer.mode(), "UNAVAILABLE")


def _iso(v: datetime | None) -> str | None:
    return ensure_utc(v).isoformat() if v is not None else None


def _parse(v: str | None) -> datetime | None:
    return ensure_utc(datetime.fromisoformat(v)) if v else None


# ---------------------------------------------------------------- request bodies
Text500 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class InvitedRole(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_code: str = Field(min_length=1, max_length=64)
    scope_type: Literal["TENANT", "LEGAL_ENTITY"] = "TENANT"
    scope_id: str | None = Field(default=None, max_length=36)  # the legal entity for LEGAL_ENTITY scope
    valid_from: datetime | None = None   # None: from acceptance
    valid_to: datetime | None = None     # None: open-ended


class InviteIn(BaseModel):
    # Server-owned fields (organisation, inviter, status, link, times) are not accepted (API-REQ-014).
    model_config = ConfigDict(extra="forbid")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    email: EmailStr
    principal_type: Literal["HUMAN"] = "HUMAN"  # only people are invited (IAM §14, §15: auditors, services elsewhere)
    roles: list[InvitedRole] = Field(default_factory=list, max_length=MAX_ROLES)
    reason: Text500

    @field_validator("display_name")
    @classmethod
    def plain_name(cls, v):
        return _plain(v)

    @field_validator("email")
    @classmethod
    def email_length(cls, v):
        return _short_email(v)


class RevokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Text500


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=10, max_length=128)


class AcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=10, max_length=128)
    new_password: str = Field(min_length=1, max_length=256)  # never trimmed; capped so hashing stays cheap


# ---------------------------------------------------------------- views
def _entity_names(db: Session, tenant_id: str) -> dict[str, str]:
    return {e.entity_id: e.legal_name for e in db.execute(
        select(LegalEntity).where(LegalEntity.tenant_id == tenant_id)).scalars()}


def _roles_view(roles: list[dict], entities: dict[str, str]) -> list[dict]:
    return [{**r, "entity_name": entities.get(r["scope_id"]) if r.get("scope_type") == iam.LEGAL_ENTITY else None}
            for r in roles]


def invitation_view(inv: Invitation, names: dict[str, str], entities: dict[str, str]) -> dict:
    """What an organisation's role administrators see of an invitation. Never the link or its hash."""
    return {"invitation_id": inv.invitation_id, "tenant_id": inv.tenant_id, "email": inv.email,
            "display_name": inv.display_name, "principal_type": inv.principal_type,
            "roles": _roles_view(inv.roles or [], entities), "reason": inv.reason, "status": _state(inv),
            "invited_by": inv.invited_by, "invited_by_name": names.get(inv.invited_by),
            "created_at": inv.created_at, "expires_at": inv.expires_at, "send_count": inv.send_count,
            "last_sent_at": inv.last_sent_at, "last_sent_by": inv.last_sent_by,
            "last_sent_by_name": names.get(inv.last_sent_by),
            "accepted_at": inv.accepted_at, "accepted_actor_id": inv.accepted_actor_id,
            "revoked_at": inv.revoked_at, "revoked_by": inv.revoked_by, "revoked_by_name": names.get(inv.revoked_by),
            "revoke_reason": inv.revoke_reason}


def _names(db: Session, tenant_id: str, ids: set[str]) -> dict[str, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {a.actor_id: a.display_name for a in db.execute(
        select(Actor).where(Actor.tenant_id == tenant_id, Actor.actor_id.in_(ids))).scalars()}


def _view(db: Session, inv: Invitation) -> dict:
    return invitation_view(inv, _names(db, inv.tenant_id, {inv.invited_by, inv.last_sent_by, inv.revoked_by}),
                           _entity_names(db, inv.tenant_id))


# ---------------------------------------------------------------- authority
def grantable_roles(ctx: Ctx) -> dict[str, list[str]]:
    """The roles the caller may propose in an invitation, each with the caller's authorising assignments: those it could
    assign through the role registry to a HUMAN principal (app/iam.py ASSIGNABILITY and assign_role)."""
    out = {}
    for code, rule in iam.ASSIGNABILITY.items():
        if rule.assignable and "HUMAN" in rule.principal_types and code in ROLE_PERMISSIONS:
            authority = iam._grantor_holds(ctx, rule)
            if authority:
                out[code] = authority
    return out


def _check_roles(ctx: Ctx, roles: list[InvitedRole]) -> tuple[list[dict], list[str]]:
    """Each proposed role, checked exactly as app/iam.py assign_role checks an assignment (refusals recorded as
    authorization.denied), for a HUMAN principal that does not exist yet. Returns what is stored and the caller's
    authorising assignments."""
    out, authority, seen = [], [], set()
    now = _now()
    for r in roles:
        if r.role_code not in ROLE_PERMISSIONS:
            raise HTTPException(422, f"Unknown role {r.role_code!r}")
        rule = iam.ASSIGNABILITY.get(r.role_code)
        if rule is None or not rule.assignable:
            raise ctx.deny("ROLE_NOT_ASSIGNABLE", f"Role {r.role_code} cannot be granted through an invitation "
                                                  "(ZA-IAM-001 §08, §14, §15).")
        held = iam._grantor_holds(ctx, rule)
        if not held:
            raise ctx.deny("NOT_DELEGABLE_BY_ACTOR", f"Inviting someone as {r.role_code} needs permission "
                                                     f"'{rule.by_permission}' held organisation-wide.")
        if "HUMAN" not in rule.principal_types:
            raise HTTPException(422, f"Role {r.role_code} can be held only by {sorted(rule.principal_types)} "
                                     "principals; an invitation is for a HUMAN.")
        if r.scope_type not in rule.scope_types:
            raise HTTPException(422, f"Role {r.role_code} can be assigned only at scope {sorted(rule.scope_types)}.")
        scope_id = r.scope_id
        if r.scope_type == iam.TENANT:
            if scope_id not in (None, ctx.tenant):
                raise HTTPException(422, "A TENANT-scope role is for the inviting organisation; omit scope_id.")
            scope_id = ctx.tenant
        else:
            ent = ctx.db.get(LegalEntity, scope_id) if scope_id else None
            if ent is None or ent.tenant_id != ctx.tenant:
                raise HTTPException(404, "entity not found")
        start, end = ensure_utc(r.valid_from), ensure_utc(r.valid_to)
        if start is not None and start < now - iam.CLOCK_SKEW:
            raise HTTPException(422, "valid_from cannot be in the past: an assignment cannot claim earlier authority.")
        if end is not None and end <= (start or now):
            raise HTTPException(422, "valid_to must be later than valid_from (and than now).")
        key = (r.role_code, r.scope_type, scope_id)
        if key in seen:
            raise HTTPException(422, f"{r.role_code} is proposed twice at the same scope.")
        seen.add(key)
        out.append({"role_code": r.role_code, "scope_type": r.scope_type, "scope_id": scope_id,
                    "valid_from": _iso(start), "valid_to": _iso(end)})
        authority.extend(a for a in held if a not in authority)
    return out, authority


def _require_authority_over(ctx: Ctx, inv: Invitation, verb: str) -> list[str]:
    """The caller may resend or revoke an invitation only if it could propose every role in it (as revoke_role needs the
    authority to assign the role it closes); an invitation proposing no role, any role administrator."""
    authority = []
    for r in inv.roles or []:
        rule = iam.ASSIGNABILITY.get(r["role_code"])
        held = iam._grantor_holds(ctx, rule) if rule is not None else []
        if not held:
            raise ctx.deny("NOT_DELEGABLE_BY_ACTOR", f"To {verb} an invitation proposing {r['role_code']} needs "
                                                     f"permission '{rule.by_permission if rule else '-'}' held "
                                                     "organisation-wide.")
        authority.extend(a for a in held if a not in authority)
    return authority or list(ctx.authority)


# ---------------------------------------------------------------- email
def _role_line(r: dict, entities: dict[str, str]) -> str:
    where = "the whole organisation" if r["scope_type"] == iam.TENANT else entities.get(r["scope_id"], "an entity")
    return f"  - {r['role_code']} ({where})"


def _invitation_email(inv: Invitation, raw: str, organisation: str, inviter: str,
                      entities: dict[str, str]) -> mailer.Message:
    link = f"{app_url()}/accept-invitation?token={raw}"
    hours = int(INVITATION_TTL.total_seconds() // 3600)
    roles = "\n".join(_role_line(r, entities) for r in inv.roles or [])
    access = (f"The access proposed for you:\n{roles}\n\nYour administrator confirms this access when you accept; "
              "access the inviter can no longer grant then is not given.\n\n") if roles else ""
    return mailer.Message(to=inv.email, kind="invitation", subject=f"You're invited to join {organisation} on Zoiko Assure",
                          text=(
        f"Hello {inv.display_name},\n\n"
        f"{inviter} has invited you to join {organisation} on Zoiko Assure. Open the link below to choose your password "
        f"and activate your account. It works once and expires in {hours} hours.\n\n"
        f"{link}\n\n"
        f"{access}"
        "Nobody at Zoiko Assure knows or will ask for your password. If you didn't expect this invitation, don't use "
        "the link; you can ignore this email.\n\n"
        "Zoiko Assure"))


def _issue_link(inv: Invitation) -> str:
    raw = secrets.token_urlsafe(32)
    inv.token_hash = token_hash(raw)
    return raw


# ---------------------------------------------------------------- organisation routes
@router.get("/invitations/options")
def invitation_options(ctx: Ctx = Depends(authorize(*INVITE_ADMIN))):
    """What the caller may put in an invitation, decided by the server: the roles it may propose (with the scopes each
    allows), the organisation's legal entities for an entity scope, the link lifetime, and how email leaves this
    deployment. The frontend offers only these."""
    roles = []
    for code in sorted(grantable_roles(ctx)):
        rule = iam.ASSIGNABILITY[code]
        roles.append({"role_code": code, "scope_types": sorted(rule.scope_types),
                      "permissions": sorted(ROLE_PERMISSIONS.get(code, set())),
                      "assigned_by_permission": rule.by_permission})
    entities = [{"entity_id": e.entity_id, "legal_name": e.legal_name, "country": e.country}
                for e in ctx.db.execute(select(LegalEntity).where(LegalEntity.tenant_id == ctx.tenant)
                                        .order_by(LegalEntity.legal_name, LegalEntity.entity_id)).scalars()]
    return {"roles": roles, "entities": entities, "principal_types": ["HUMAN"],
            "lifetime_hours": int(INVITATION_TTL.total_seconds() // 3600), "delivery": delivery_channel(),
            "email_available": mailer.deliverable(), "policy_version": iam.AUTHZ_POLICY_VERSION}


@router.get("/invitations")
def list_invitations(status: Literal["PENDING", "EXPIRED", "ACCEPTED", "REVOKED", "OPEN", "ALL"] = "ALL",
                     limit: int = 200, ctx: Ctx = Depends(authorize(*INVITE_ADMIN))):
    """The organisation's invitations, newest first. ``OPEN``: pending, expired included (what can still be resent or
    revoked); ``PENDING``: pending and unexpired; ``EXPIRED``: pending past its expiry."""
    limit = max(1, min(limit, 200))
    q = select(Invitation).where(Invitation.tenant_id == ctx.tenant)
    if status in ("PENDING", "EXPIRED", "OPEN"):
        q = q.where(Invitation.status == INVITATION_PENDING)
    elif status != "ALL":
        q = q.where(Invitation.status == status)
    rows = ctx.db.execute(q.order_by(Invitation.created_at.desc(), Invitation.invitation_id)).scalars().all()
    now = _now()
    if status == "PENDING":
        rows = [i for i in rows if _state(i, now) == INVITATION_PENDING]
    elif status == "EXPIRED":
        rows = [i for i in rows if _state(i, now) == EXPIRED]
    rows = rows[:limit]
    names = _names(ctx.db, ctx.tenant, {i.invited_by for i in rows} | {i.last_sent_by for i in rows}
                   | {i.revoked_by for i in rows if i.revoked_by})
    entities = _entity_names(ctx.db, ctx.tenant)
    return [invitation_view(i, names, entities) for i in rows]


def _pending_index_violation(e: IntegrityError) -> bool:
    name = getattr(getattr(e.orig, "diag", None), "constraint_name", None)  # PostgreSQL (psycopg)
    return name == INVITATION_PENDING_INDEX or (name is None and "org_invitation" in str(e.orig)
                                                and "email" in str(e.orig))  # SQLite names the columns


PENDING_EXISTS = {"error": "INVITATION_PENDING",
                  "message": "This address already has a pending invitation to this organisation (it may have expired). "
                             "Resend or revoke it instead."}


@router.post("/invitations", status_code=201)
def create_invitation(body: InviteIn, tasks: BackgroundTasks,
                      ctx: Ctx = Depends(authorize(*INVITE_ADMIN, human=True))):
    """Invite a person by email to the caller's organisation, optionally proposing roles the caller may grant. The
    answer is the same whether or not the address has a Zoiko Assure account elsewhere (no account enumeration);
    acceptance refuses an address that has one."""
    _require_mail()
    email = body.email.strip().lower()
    if email == (ctx.actor.email or "").strip().lower():  # IAM-REQ-021: nobody proposes their own roles
        raise ctx.deny("SELF_ASSIGNMENT", "A principal cannot invite itself or propose roles for itself "
                                          "(ZA-IAM-001 IAM-REQ-021).")
    roles, authority = _check_roles(ctx, body.roles)
    # Someone already in this organisation is assigned roles in the role registry, not invited. Only this
    # organisation's people are visible here (row-level security), so this reveals nothing about other organisations.
    if ctx.db.execute(select(Actor.actor_id).where(Actor.tenant_id == ctx.tenant,
                                                   func.lower(Actor.email) == email)).first() is not None:
        raise HTTPException(409, {"error": "ALREADY_MEMBER", "message": "This person already has an account in your "
                                  "organisation. Assign roles to them in the directory instead."})
    if ctx.db.execute(select(Invitation.invitation_id).where(
            Invitation.tenant_id == ctx.tenant, Invitation.email == email,
            Invitation.status == INVITATION_PENDING)).first() is not None:
        raise HTTPException(409, PENDING_EXISTS)  # a concurrent duplicate: the partial unique index, below
    now = _now()
    inv = Invitation(tenant_id=ctx.tenant, email=email, display_name=body.display_name, principal_type="HUMAN",
                     roles=roles, reason=body.reason, status=INVITATION_PENDING, invited_by=ctx.actor.actor_id,
                     created_at=now, expires_at=now + INVITATION_TTL, send_count=1, last_sent_at=now,
                     last_sent_by=ctx.actor.actor_id)
    raw = _issue_link(inv)
    ctx.db.add(inv)
    try:
        ctx.db.flush()
    except IntegrityError as e:
        if not _pending_index_violation(e):
            raise
        ctx.db.rollback()
        raise HTTPException(409, PENDING_EXISTS) from None
    audit(ctx.db, action="invitation.created", object_type="Invitation", object_id=inv.invitation_id, actor=ctx.actor,
          tenant_id=ctx.tenant, new=INVITATION_PENDING,
          reason=(f"roles proposed: {', '.join(r['role_code'] + '@' + r['scope_type'] for r in roles) or 'none'}; "
                  f"expires {inv.expires_at.isoformat()}; grantor authority {','.join(authority) or '-'}; "
                  f"policy {iam.AUTHZ_POLICY_VERSION}; delivery {delivery_channel()}; {body.reason}")[:2000])
    organisation = ctx.db.get(Tenant, ctx.tenant).legal_name
    entities = _entity_names(ctx.db, ctx.tenant)
    message = _invitation_email(inv, raw, organisation, ctx.actor.display_name, entities)
    ctx.db.commit()
    _send_later(tasks, message)
    return {**_view(ctx.db, inv), "delivery": delivery_channel()}


def _locked_invitation(ctx: Ctx, invitation_id: str) -> Invitation:
    """The invitation, locked, if it belongs to the caller's organisation; otherwise 404 whether or not it exists."""
    inv = ctx.db.get(Invitation, invitation_id, with_for_update=True, populate_existing=True)
    if inv is None or inv.tenant_id != ctx.tenant:
        raise HTTPException(404, "invitation not found")
    return inv


@router.post("/invitations/{invitation_id}/resend")
def resend_invitation(invitation_id: str, tasks: BackgroundTasks,
                      ctx: Ctx = Depends(authorize(*INVITE_ADMIN, human=True))):
    """Email a new link for a pending invitation (expired ones included) and restart its lifetime. Every earlier link
    stops working. The caller must be able to propose every role in it; acceptance then checks the caller's authority."""
    _require_mail()
    inv = ctx.db.get(Invitation, invitation_id)
    if inv is None or inv.tenant_id != ctx.tenant:
        raise HTTPException(404, "invitation not found")
    authority = _require_authority_over(ctx, inv, "resend")
    inv = _locked_invitation(ctx, invitation_id)
    if inv.status != INVITATION_PENDING:
        raise HTTPException(409, {"error": f"INVITATION_{inv.status}",
                                  "message": f"This invitation is {inv.status.lower()}; it can't be resent."})
    now = _now()
    raw = _issue_link(inv)
    inv.expires_at, inv.send_count, inv.last_sent_at, inv.last_sent_by = (now + INVITATION_TTL, inv.send_count + 1,
                                                                           now, ctx.actor.actor_id)
    audit(ctx.db, action="invitation.resent", object_type="Invitation", object_id=inv.invitation_id, actor=ctx.actor,
          tenant_id=ctx.tenant, prior=INVITATION_PENDING, new=INVITATION_PENDING,
          reason=(f"new link (send {inv.send_count}); earlier links invalidated; expires {inv.expires_at.isoformat()}; "
                  f"grantor authority {','.join(authority)}; delivery {delivery_channel()}")[:2000])
    organisation = ctx.db.get(Tenant, ctx.tenant).legal_name
    message = _invitation_email(inv, raw, organisation, ctx.actor.display_name, _entity_names(ctx.db, ctx.tenant))
    ctx.db.commit()
    _send_later(tasks, message)
    return {**_view(ctx.db, inv), "delivery": delivery_channel()}


@router.post("/invitations/{invitation_id}/revoke")
def revoke_invitation(invitation_id: str, body: RevokeIn, ctx: Ctx = Depends(authorize(*INVITE_ADMIN, human=True))):
    """Withdraw a pending invitation (expired ones included): its link stops working. Nothing was granted by it."""
    inv = ctx.db.get(Invitation, invitation_id)
    if inv is None or inv.tenant_id != ctx.tenant:
        raise HTTPException(404, "invitation not found")
    authority = _require_authority_over(ctx, inv, "revoke")
    inv = _locked_invitation(ctx, invitation_id)
    if inv.status != INVITATION_PENDING:
        raise HTTPException(409, {"error": f"INVITATION_{inv.status}",
                                  "message": f"This invitation is already {inv.status.lower()}."})
    now = _now()
    inv.status, inv.revoked_at, inv.revoked_by, inv.revoke_reason = INVITATION_REVOKED, now, ctx.actor.actor_id, body.reason
    audit(ctx.db, action="invitation.revoked", object_type="Invitation", object_id=inv.invitation_id, actor=ctx.actor,
          tenant_id=ctx.tenant, prior=INVITATION_PENDING, new=INVITATION_REVOKED,
          reason=f"grantor authority {','.join(authority)}; {body.reason}"[:2000])
    ctx.db.commit()
    return _view(ctx.db, inv)


# ---------------------------------------------------------------- the invitee's link (public)
def _find(db: Session, raw: str) -> Invitation | None:
    """The invitation whose current link is `raw`, read under the signed ``auth`` capability (policy
    invitation_lookup), before any organisation scope exists. None for an unknown or replaced link."""
    if not raw or len(raw) > 128:
        return None
    with capability(db, "auth"):
        return db.execute(select(Invitation).where(Invitation.token_hash == token_hash(raw))).scalars().first()


def _refuse(state: str) -> HTTPException:
    status, code, message = INVITATION_STATES[state]
    return HTTPException(status, {"error": code, "message": message})


@public_router.post("/invitations/lookup")
def lookup_invitation(body: TokenIn, request: Request, db: Session = Depends(get_db)):
    """What the invitation link is for, so the invitee can see it before choosing a password: the organisation, who
    invited them, the address, the roles proposed and when the link expires. An unknown or replaced link is
    TOKEN_INVALID; an expired, withdrawn or used one says which, and nothing more."""
    ratelimit.check(request, "invitation")
    inv = _find(db, body.token)
    if inv is None:
        raise HTTPException(400, INVITATION_INVALID)
    state = _state(inv)
    if state != INVITATION_PENDING:
        raise _refuse(state)
    set_tenant_scope(db, inv.tenant_id)
    t = db.get(Tenant, inv.tenant_id)
    if t is None or t.status != ORG_ACTIVE:
        raise _refuse("UNAVAILABLE")
    names = _names(db, inv.tenant_id, {inv.invited_by, inv.last_sent_by})
    out = {"status": INVITATION_PENDING, "organisation": t.legal_name, "display_name": inv.display_name,
           "email": inv.email, "invited_by_name": names.get(inv.last_sent_by) or names.get(inv.invited_by),
           "roles": [{k: r[k] for k in ("role_code", "scope_type", "valid_from", "valid_to", "entity_name")}
                     for r in _roles_view(inv.roles or [], _entity_names(db, inv.tenant_id))],
           "expires_at": inv.expires_at}
    db.rollback()
    return out


def _inviter_authority(db: Session, inviter: Actor | None, tenant_id: str) -> list[RoleAssignment]:
    """The inviter's role assignments in force now at organisation scope, read FOR SHARE (after the record sequence:
    app/platform.py lock_record_seq step 3), so a revocation either commits first and is seen, or waits for this
    acceptance. None for an inviter that is no longer an active person of the organisation."""
    if inviter is None or inviter.status != ACCOUNT_ACTIVE or inviter.tenant_id != tenant_id:
        return []
    now = _now()
    rows = db.execute(select(RoleAssignment).where(
        RoleAssignment.tenant_id == tenant_id, RoleAssignment.principal_id == inviter.actor_id,
        RoleAssignment.status == iam.ACTIVE).order_by(RoleAssignment.assignment_id)
        .with_for_update(read=True)).scalars().all()
    return [a for a in rows if iam.is_current(a, now) and a.scope_type == iam.TENANT and a.scope_id == tenant_id]


def _why_withheld(r: dict, held: list[RoleAssignment], tenant_id: str, db: Session, start: datetime,
                  end: datetime | None) -> tuple[str | None, list[str]]:
    rule = iam.ASSIGNABILITY.get(r["role_code"])
    if rule is None or not rule.assignable or r["role_code"] not in ROLE_PERMISSIONS:
        return "ROLE_NOT_ASSIGNABLE", []
    authority = [a.assignment_id for a in held if rule.by_permission in iam.role_permissions(a.role_code)]
    if not authority:
        return "INVITER_AUTHORITY_LOST", []
    if r["scope_type"] not in rule.scope_types:
        return "SCOPE_NOT_ALLOWED", []
    if r["scope_type"] == iam.LEGAL_ENTITY:
        ent = db.get(LegalEntity, r["scope_id"]) if r.get("scope_id") else None
        if ent is None or ent.tenant_id != tenant_id:
            return "ENTITY_NOT_FOUND", []
    elif r.get("scope_id") != tenant_id:
        return "SCOPE_NOT_ALLOWED", []
    if end is not None and end <= start:
        return "VALIDITY_ENDED", []
    return None, authority


@public_router.post("/invitations/accept")
def accept_invitation(body: AcceptIn, request: Request, db: Session = Depends(get_db)):
    """The invitee accepts with the link and chooses a password: the account is created and each proposed role granted
    that the person who issued this link can still grant (see the module docstring). No session is started.

    Lock order (app/engines/locks.py): the address's account-email lock (as every path that creates an account takes
    it first), the invitation row, the issuer's account (FOR SHARE), the organisation row (FOR SHARE, as sign-in reads
    it), the record sequence, then the issuer's role assignments (FOR SHARE). A resend, revocation, deactivation,
    suspension or role revocation either commits first and is seen here, or waits for this acceptance."""
    ratelimit.check(request, "invitation")
    with capability(db, "auth"):
        found = _find(db, body.token)
        if found is None:
            raise HTTPException(400, INVITATION_INVALID)
        tenant_id, invitation_id, email = found.tenant_id, found.invitation_id, found.email
        # The address never changes (migration 0024 grants no UPDATE of it), so it names the lock it is read under.
        xact_lock(db, "account-email", sha256_hex(email))
        set_tenant_scope(db, tenant_id)
        inv = db.get(Invitation, invitation_id, with_for_update=True, populate_existing=True)
        if inv is None or inv.token_hash != token_hash(body.token):  # replaced by a resend meanwhile
            raise HTTPException(400, INVITATION_INVALID)
        state = _state(inv)
        if state != INVITATION_PENDING:
            raise _refuse(state)
        issuer_id = inv.last_sent_by or inv.invited_by
        issuer = db.get(Actor, issuer_id, with_for_update={"read": True}, populate_existing=True)
        # The organisation row FOR SHARE, as sign-in reads it (app/auth.py tenant_status): a suspension updates it
        # first, so it either waits for this acceptance (and then ends the new account's sessions, of which there are
        # none) or this acceptance waits and is refused.
        org = db.get(Tenant, tenant_id, with_for_update={"read": True}, populate_existing=True)
        if org is None or org.status != ORG_ACTIVE:
            raise _refuse("UNAVAILABLE")
        # One account per address across the platform (migration 0014). Told to the person holding the link only.
        if db.execute(select(Actor.actor_id).where(func.lower(Actor.email) == email)).first() is not None:
            audit(db, action="invitation.acceptance_refused", object_type="Invitation", object_id=inv.invitation_id,
                  actor=None, tenant_id=tenant_id, prior=INVITATION_PENDING, new=INVITATION_PENDING,
                  reason="the invitation link was used, but the invitation could not be accepted with its address; "
                         "the invitation stays pending")
            db.commit()
            raise HTTPException(409, ACCOUNT_EXISTS)
        if problem := _password_problem(body.new_password, email):
            raise HTTPException(422, problem)
        now = _now()
        actor = Actor(tenant_id=tenant_id, actor_type="HUMAN", display_name=inv.display_name, email=email, roles=[],
                      status=ACCOUNT_ACTIVE,
                      authority_basis=f"Invited by {(issuer.display_name if issuer else issuer_id)}"[:200])
        db.add(actor)
        try:
            db.flush()
        except IntegrityError as e:  # the unique address index (0014): an account created around the lock
            if ACTOR_EMAIL_INDEX not in str(e.orig) and getattr(getattr(e.orig, "diag", None), "constraint_name",
                                                                None) != ACTOR_EMAIL_INDEX:
                raise
            db.rollback()
            raise HTTPException(409, ACCOUNT_EXISTS) from None
        db.add(AuthCredential(actor_id=actor.actor_id, password_hash=hash_password(body.new_password),
                              must_change=False, failed_attempts=0, updated_at=now))
        db.flush()
        lock_record_seq(db)
        held = _inviter_authority(db, issuer, tenant_id)
        granted, withheld = [], []
        for r in inv.roles or []:
            start = max(_parse(r.get("valid_from")) or now, now)
            end = _parse(r.get("valid_to"))
            why, authority = _why_withheld(r, held, tenant_id, db, start, end)
            if why:
                withheld.append({"role_code": r["role_code"], "scope_type": r["scope_type"]})  # why: audit only
                audit(db, action="invitation.role_withheld", object_type="Invitation", object_id=inv.invitation_id,
                      actor=issuer, tenant_id=tenant_id, new=why,
                      reason=(f"{r['role_code']}@{r['scope_type']} {r.get('scope_id')} not granted to "
                              f"{actor.actor_id}: {why}; policy {iam.AUTHZ_POLICY_VERSION}")[:2000])
                continue
            seq = next_record_seq(db)
            a = RoleAssignment(tenant_id=tenant_id, principal_id=actor.actor_id, role_code=r["role_code"],
                               scope_type=r["scope_type"], scope_id=r["scope_id"], valid_from=start, valid_to=end,
                               status=iam.ACTIVE, source="INVITATION", granted_by=issuer.actor_id,
                               reason=f"Invitation {inv.invitation_id}: {inv.reason}"[:2000], record_seq=seq)
            db.add(a)
            db.flush()
            iam._record(db, a, iam.ASSIGNED_EVENT, actor_id=issuer.actor_id, reason=a.reason, authority=authority,
                        record_seq=seq)
            audit(db, action="role.assigned", object_type="RoleAssignment", object_id=a.assignment_id, actor=issuer,
                  tenant_id=tenant_id, new=f"{a.role_code}@{a.scope_type}", record_seq=seq,
                  reason=(f"{a.role_code} for {actor.actor_id} at {a.scope_type} {a.scope_id}; valid "
                          f"{start.isoformat()} to {end.isoformat() if end else 'open'}; accepted invitation "
                          f"{inv.invitation_id}; grantor authority {','.join(authority)}; "
                          f"policy {iam.AUTHZ_POLICY_VERSION}")[:2000])
            granted.append({"role_code": a.role_code, "scope_type": a.scope_type, "scope_id": a.scope_id,
                            "valid_from": a.valid_from, "valid_to": a.valid_to})
        iam._sync_role_cache(db, actor)
        inv.status, inv.accepted_at, inv.accepted_actor_id = INVITATION_ACCEPTED, now, actor.actor_id
        audit(db, action="invitation.accepted", object_type="Invitation", object_id=inv.invitation_id, actor=actor,
              tenant_id=tenant_id, prior=INVITATION_PENDING, new=INVITATION_ACCEPTED,
              reason=(f"account {actor.actor_id} created with a password; {len(granted)} role(s) granted, "
                      f"{len(withheld)} withheld; link issued by {issuer_id}")[:2000])
        organisation = org.legal_name
        db.commit()
    return {"status": "INVITATION_ACCEPTED", "email": email, "organisation": organisation,
            "roles_granted": granted, "roles_withheld": withheld}
