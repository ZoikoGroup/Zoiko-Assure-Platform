"""Super Admin: the customer-organisation registry (ZA-TEN-001, ZA-IAM-001).

Only a HUMAN platform principal (tenant_id NULL) holding `manage_organisations` (role SUPER_ADMIN) may use these
endpoints. They manage organisation metadata only: legal name, status, legal entities, cell/isolation placement and
Organisation Admins (TENANT_OWNER). Nothing here reads or returns customer evidence, facts, assurance or audit content
(INV-14, IAM-REQ-030); the Super Admin role holds no tenant-data permission at all.

PostgreSQL RLS: writes stamp only the target organisation's tenant scope; the cross-organisation list is the single
documented `system_scope` read of registry metadata. Every change is audited under the affected organisation, so that
organisation's own audit trail shows what the platform did. There is no endpoint that grants SUPER_ADMIN
(WF-IAM-01: no "make super admin" button).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..accounts import ORG_ADMIN_ROLE
from ..auth import generate_password, hash_password
from ..db import CELL_ID, capability, set_tenant_scope
from ..engines.locks import xact_lock
from ..iam import (close_assignment, end_sessions, is_current, provision_roles, set_account_status,
                   sync_role_cache)
from ..models import (ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED, ACTOR_EMAIL_INDEX, ORG_ACTIVE, ORG_PENDING_REVIEW,
                      ORG_REJECTED, Actor, AuditEvent, AuthCredential, AuthSession, Cell, LegalEntity, RoleAssignment,
                      Subject, Tenant, new_id)
from ..platform import audit, emit, sha256_hex
from ..security import Ctx, Requirement, authorize, system_scope

router = APIRouter(prefix="/platform")

# ZA-TEN-001 defines no organisation lifecycle vocabulary beyond ACTIVE; SUSPENDED is the reversible deactivated state.
# PENDING_REVIEW and REJECTED (the project's instruction of 10 December 2026): a self-registered organisation awaits the
# Super Admin's review (POST .../review), which approves it (ACTIVE) or rejects it (REJECTED, final).
STATUSES = ("PENDING_REVIEW", "ACTIVE", "SUSPENDED", "REJECTED")
StatusFilter = Literal["PENDING_REVIEW", "ACTIVE", "SUSPENDED", "REJECTED"]


# Reads and mutations: the deny-by-default route guard, so every refusal is one audited decision (Ctx.check).
SUPER_ADMIN_ONLY = authorize("manage_organisations", human=True, platform=True)


def _admins(db, tenant_ids: list[str]) -> dict[str, list[dict]]:
    """Each organisation's current Organisation Admins, from the role registry (Stage 4b)."""
    out: dict[str, list[dict]] = {t: [] for t in tenant_ids}
    if tenant_ids:
        holders = {a.principal_id for a in db.execute(select(RoleAssignment).where(
            RoleAssignment.tenant_id.in_(tenant_ids), RoleAssignment.role_code == ORG_ADMIN_ROLE,
            RoleAssignment.scope_type == "TENANT")).scalars() if is_current(a)}
        for a in db.execute(select(Actor).where(Actor.tenant_id.in_(tenant_ids))
                            .order_by(Actor.display_name, Actor.actor_id)).scalars():
            if a.actor_id in holders:  # status: SA5 BE-02 (ACTIVE or DEACTIVATED)
                out[a.tenant_id].append({"actor_id": a.actor_id, "display_name": a.display_name, "email": a.email,
                                         "status": a.status})
    return out


PROFILE_FIELDS = ("website", "industry", "size_band", "business_phone", "business_address")


def _view(t: Tenant, entities: list[LegalEntity], admins: list[dict], cells: dict[str, Cell]) -> dict:
    return {
        "tenant_id": t.tenant_id, "legal_name": t.legal_name, "status": t.status,
        "contracting_region": t.contracting_region, "isolation_tier": t.isolation_tier, "created_at": t.created_at,
        # The organisation's profile as its registrant gave it (migration 0019); null for one the Super Admin created.
        "profile": {f: getattr(t, f) for f in PROFILE_FIELDS},
        "entities": [{"entity_id": e.entity_id, "legal_name": e.legal_name, "country": e.country,
                      "registration_ref": e.registration_ref, "home_cell_id": e.home_cell_id, "status": e.status,
                      "region": cells[e.home_cell_id].region if e.home_cell_id in cells else None} for e in entities],
        "cells": sorted({e.home_cell_id for e in entities}),
        "admins": admins,
    }


def _load(ctx: Ctx, tenant_id: str) -> Tenant:
    set_tenant_scope(ctx.db, tenant_id)  # narrow: only this organisation's registry rows are visible
    t = ctx.db.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "Organisation not found")
    return t


def _detail(ctx: Ctx, t: Tenant) -> dict:
    db = ctx.db
    entities = db.execute(select(LegalEntity).where(LegalEntity.tenant_id == t.tenant_id)).scalars().all()
    cells = {c.cell_id: c for c in db.execute(select(Cell)).scalars()}
    view = _view(t, entities, _admins(db, [t.tenant_id])[t.tenant_id], cells)
    # Only the platform's own administrative record of this organisation, never the customer's audit trail.
    events = db.execute(select(AuditEvent).where(AuditEvent.tenant_id == t.tenant_id,
                                                 AuditEvent.action.like("organisation.%")
                                                 | (AuditEvent.action == "account.bootstrap_created"))
                        .order_by(AuditEvent.record_seq.desc()).limit(50)).scalars()
    view["admin_events"] = [{"action": e.action, "actor_id": e.actor_id, "prior_state": e.prior_state,
                             "new_state": e.new_state, "reason": e.reason, "recorded_at": e.recorded_at,
                             "record_seq": e.record_seq} for e in events]
    return view


EMAIL_TAKEN = "An account with this email already exists"


def _email_taken(db, email: str) -> bool:
    """Whether an account in any organisation, or none, already uses `email` (trimmed and lower-cased by the caller),
    compared case-insensitively. The address is locked first, until this transaction commits or rolls back
    (engines/locks.py), so concurrent creates and appointments for one address run one after the other: the later one
    checks after the earlier has committed and gets the same 409. The database enforces the rule itself (SA5 BE-03,
    migration 0014: unique index on lower(email)) for every writer; the insert below maps a violation of it to the same
    409 (`_add_account`). Whether to keep this lock now that the index exists is the API/Platform Engineering Lead's
    decision; it is kept unchanged until then."""
    xact_lock(db, "account-email", sha256_hex(email))  # the address, not its text, names the lock
    with capability(db, "auth"):  # identity discovery across organisations (ZA-IAM-001 §22 lookup path)
        return db.execute(select(Actor.actor_id).where(func.lower(Actor.email) == email)).first() is not None


def _add_account(db, actor: Actor) -> None:
    """Insert `actor`. SA1 BE-03: a violation of the unique email index is the 409 the address check gives; the whole
    request is rolled back first, so nothing it wrote before (organisation, entity, subject) survives."""
    db.add(actor)
    try:
        db.flush()
    except IntegrityError as e:
        if not _email_index_violation(e):
            raise
        db.rollback()
        raise HTTPException(409, EMAIL_TAKEN) from None


def _email_index_violation(e: IntegrityError) -> bool:
    name = getattr(getattr(e.orig, "diag", None), "constraint_name", None)  # PostgreSQL (psycopg)
    return name == ACTOR_EMAIL_INDEX or (name is None and ACTOR_EMAIL_INDEX in str(e.orig))  # SQLite names the index


def _appoint_admin(ctx: Ctx, tenant_id: str, display_name: str, email: str) -> str:
    """Create a TENANT_OWNER with a one-time temporary password (hash stored, change required at first sign-in)."""
    temp = generate_password()
    admin = Actor(tenant_id=tenant_id, actor_type="HUMAN", display_name=display_name.strip(), email=email,
                  roles=[], authority_basis=f"Organisation Admin appointed by {ctx.actor.display_name}")
    _add_account(ctx.db, admin)
    # The organisation's first administrator, as a recorded TENANT-scope assignment (ZA-IAM-001 §22; Stage 4b). The
    # Super Admin gains no role in the organisation by doing this.
    provision_roles(ctx.db, admin, [ORG_ADMIN_ROLE], source="PLATFORM_APPOINTMENT", granted_by=ctx.actor,
                    authority=list(ctx.authority), reason=f"Organisation Admin appointed by {ctx.actor.display_name}")
    with capability(ctx.db, "auth"):  # written now, while the identity tables are reachable
        ctx.db.add(AuthCredential(actor_id=admin.actor_id, password_hash=hash_password(temp), must_change=True))
        ctx.db.flush()
    audit(ctx.db, action="organisation.admin_appointed", object_type="Actor", object_id=admin.actor_id, actor=ctx.actor,
          tenant_id=tenant_id, new=ORG_ADMIN_ROLE, reason=f"Organisation Admin {email}")
    return temp


# Names and reasons are trimmed before their length check, as AccountStatusIn is (TASK-059): whitespace alone is not a
# name or a reason, and was stored as ''. EntitySpec trims legal_name only, so country and registration_ref keep their
# exact contract; email and status are not changed by a model-wide trim.
class EntitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    legal_name: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(min_length=2, max_length=200)
    country: str = Field(min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$")
    registration_ref: str | None = Field(default=None, max_length=100)


class AdminSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=2, max_length=120)
    email: EmailStr


class OrganisationIn(BaseModel):
    # No role, cell, tier or tenant id fields: the server assigns them (TEN-REQ-005, WF-IAM-01).
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    legal_name: str = Field(min_length=2, max_length=200)
    entity: EntitySpec
    admin: AdminSpec


class OrganisationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    legal_name: str = Field(min_length=2, max_length=200)


class StatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["ACTIVE", "SUSPENDED"]
    reason: str = Field(min_length=3, max_length=500)


@router.get("/organisations")
def list_organisations(status: StatusFilter | None = None,
                       q: str | None = Query(None, min_length=1, max_length=100),
                       ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    """The organisation registry. Allowlisted, typed filters (API-REQ-023): `status` and `q`, a case-insensitive
    substring of the organisation's legal name. Without filters the response is unchanged."""
    db = ctx.db
    query = select(Tenant)
    if status:
        query = query.where(Tenant.status == status)
    if q and q.strip():
        query = query.where(func.lower(Tenant.legal_name).contains(q.strip().lower(), autoescape=True))
    with system_scope(db, "Super Admin organisation registry: org_tenant / org_legal_entity metadata only"):
        tenants = db.execute(query.order_by(Tenant.created_at)).scalars().all()
        ids = [t.tenant_id for t in tenants]
        entities = db.execute(select(LegalEntity).where(LegalEntity.tenant_id.in_(ids))).scalars().all() if ids else []
        admins = _admins(db, ids)  # Organisation Admin names and emails only
    cells = {c.cell_id: c for c in db.execute(select(Cell)).scalars()}
    by_tenant: dict[str, list[LegalEntity]] = {}
    for e in entities:
        by_tenant.setdefault(e.tenant_id, []).append(e)
    out = [_view(t, by_tenant.get(t.tenant_id, []), admins[t.tenant_id], cells) for t in tenants]
    # The one cross-organisation read (system_scope) is a platform record of its own (IAM-REQ-037, SEC-REQ-045). The
    # search text itself is not recorded (ZA-API-001 §11: search text is not embedded in logs by default).
    applied = ", ".join(x for x in (status and f"status={status}", q and "name search") if x)
    audit(db, action="platform.organisation_registry_read", object_type="OrganisationRegistry", object_id=CELL_ID,
          actor=ctx.actor, reason=f"{len(tenants)} organisation(s) listed" + (f" (filters: {applied})" if applied else ""))
    db.commit()
    return out


@router.get("/organisations/{tenant_id}")
def get_organisation(tenant_id: str, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    out = _detail(ctx, _load(ctx, tenant_id))
    # Recorded under the organisation, so its own audit trail shows the platform looked at it.
    audit(ctx.db, action="platform.organisation_viewed", object_type="Tenant", object_id=tenant_id, actor=ctx.actor,
          tenant_id=tenant_id)
    ctx.db.commit()
    return out


def provisioning_cell(db) -> Cell:
    """The server's own cell, which must be provisioned before an organisation is placed in it."""
    cell = db.get(Cell, CELL_ID)
    if cell is None:
        raise HTTPException(409, "This cell is not provisioned")
    return cell


def provision_organisation(db, cell: Cell, *, legal_name: str, entity: EntitySpec, actor: Actor | None,
                           action: str = "organisation.created", reason: str | None = None,
                           status: str = ORG_ACTIVE, profile: dict | None = None) -> Tenant:
    """A new organisation (ACTIVE, or PENDING_REVIEW when self-registered) with its first legal entity (and the entity's
    subject), placed in `cell`, audited under the new organisation as `action`. `profile`: PROFILE_FIELDS values. Leaves
    the session scoped to the new organisation. Used by the Super Admin registry and by self-service registration
    (app/registration.py, ``organisation.self_registered``)."""
    if status not in (ORG_ACTIVE, ORG_PENDING_REVIEW):
        raise ValueError(f"an organisation is created ACTIVE or PENDING_REVIEW, not {status}")
    tenant_id = new_id()
    # Row-level security checks a row when it is flushed, under the scope current then: what the caller staged (e.g.
    # self-registration's tenant-less auth.email_verified audit row, under the `auth` capability) is written in the
    # caller's scope before the scope moves to the new organisation.
    db.flush()
    set_tenant_scope(db, tenant_id)  # writes are confined to the new organisation's scope
    t = Tenant(tenant_id=tenant_id, legal_name=legal_name.strip(), contracting_region=cell.region,
               isolation_tier="POOLED", status=status,
               **{f: (profile or {}).get(f) for f in PROFILE_FIELDS})
    db.add(t)
    db.flush()
    e = LegalEntity(tenant_id=tenant_id, legal_name=entity.legal_name.strip(), country=entity.country.upper(),
                    registration_ref=(entity.registration_ref or "").strip() or None, home_cell_id=cell.cell_id)
    db.add(e)
    db.flush()
    s = Subject(tenant_id=tenant_id, entity_id=e.entity_id, subject_type="LEGAL_ENTITY", display_name=e.legal_name)
    db.add(s)
    db.flush()
    e.subject_id = s.subject_id
    emit(db, event_type="entity.registered", aggregate_type="LegalEntity", aggregate_id=e.entity_id,
         tenant_id=tenant_id, entity_id=e.entity_id, payload={"home_cell_id": e.home_cell_id})
    audit(db, action=action, object_type="Tenant", object_id=tenant_id, actor=actor,
          tenant_id=tenant_id, new=status, reason=reason or f"Organisation {t.legal_name} provisioned in {cell.cell_id}")
    return t


@router.post("/organisations", status_code=201)
def create_organisation(body: OrganisationIn, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    db = ctx.db
    cell = provisioning_cell(db)
    email = body.admin.email.strip().lower()
    if _email_taken(db, email):
        raise HTTPException(409, EMAIL_TAKEN)
    t = provision_organisation(db, cell, legal_name=body.legal_name, entity=body.entity, actor=ctx.actor)
    tenant_id = t.tenant_id
    temp = _appoint_admin(ctx, tenant_id, body.admin.display_name, email)
    db.commit()
    out = _detail(ctx, t)
    # Shown once to the Super Admin for secure hand-over; only its hash is stored and it must be changed at first sign-in.
    out["initial_admin_password"] = temp
    return out


@router.patch("/organisations/{tenant_id}")
def edit_organisation(tenant_id: str, body: OrganisationEdit, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    t = _load(ctx, tenant_id)
    new_name = body.legal_name.strip()
    if new_name != t.legal_name:
        audit(ctx.db, action="organisation.updated", object_type="Tenant", object_id=tenant_id, actor=ctx.actor,
              tenant_id=tenant_id, reason=f"Legal name changed from {t.legal_name!r} to {new_name!r}")
        t.legal_name = new_name
        ctx.db.commit()
    return _detail(ctx, t)


@router.post("/organisations/{tenant_id}/status")
def set_status(tenant_id: str, body: StatusIn, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    db = ctx.db
    # ZA-BE02-ZA1, Option A (project-lead authorisation under the SA5 approval, 4 December 2026): an organisation is
    # reactivated only while it has an active Organisation Admin. Decided under the organisation's admin lock, which
    # every removal of an admin also takes, so a reactivation and a removal run one after the other and each sees the
    # other's result. A refusal writes nothing: no status change, no audit record.
    t = _lock_admins(ctx, tenant_id) if body.status == "ACTIVE" else _load(ctx, tenant_id)
    if t.status == ORG_PENDING_REVIEW:  # decided by the review, never by suspend or reactivate
        raise HTTPException(409, AWAITING_REVIEW)
    if t.status == ORG_REJECTED:
        raise HTTPException(409, REJECTED_FINAL)
    if body.status == t.status:
        raise HTTPException(409, f"Organisation is already {t.status}")
    if body.status == "ACTIVE" and not _has_active_admin(db, t.tenant_id):
        raise HTTPException(409, NO_ACTIVE_ADMIN)
    prior, t.status = t.status, body.status
    revoked = _end_organisation_sessions(db, tenant_id) if body.status == "SUSPENDED" else 0
    audit(db, action="organisation.status_changed", object_type="Tenant", object_id=tenant_id, actor=ctx.actor,
          tenant_id=tenant_id, prior=prior, new=body.status,
          reason=body.reason.strip() + (f" ({revoked} session(s) revoked)" if revoked else ""))
    db.commit()
    return _detail(ctx, t)


AWAITING_REVIEW = "This organisation is awaiting review: approve or reject its registration instead"
REJECTED_FINAL = "This organisation's registration was rejected; a rejected organisation cannot be reactivated"


def _end_organisation_sessions(db, tenant_id: str) -> int:
    """End every live session of the organisation's people now; returns how many."""
    now, revoked = datetime.now(timezone.utc), 0
    ids = [a for (a,) in db.execute(select(Actor.actor_id).where(Actor.tenant_id == tenant_id))]
    with capability(db, "auth"):  # revoked now, while the identity tables are reachable
        for s in db.execute(select(AuthSession).where(AuthSession.actor_id.in_(ids),
                                                      AuthSession.revoked_at.is_(None))).scalars():
            s.revoked_at, revoked = now, revoked + 1
        db.flush()
    return revoked


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["APPROVE", "REJECT"]
    reason: str = Field(min_length=3, max_length=500)


@router.post("/organisations/{tenant_id}/review")
def review_organisation(tenant_id: str, body: ReviewIn, tasks: BackgroundTasks,
                        ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    """Decide a self-registered organisation's review (the project's instruction of 10 December 2026): APPROVE makes it
    ACTIVE, so its people reach the modules their roles permit; REJECT makes it REJECTED (final) and ends its people's
    sessions. Only while it is PENDING_REVIEW (409 otherwise), with a mandatory reason. Decided under the organisation's
    admin lock, as reactivation is: approval needs an active Organisation Admin (its registrant, unless removed since).
    Audited under the organisation as organisation.approved or organisation.rejected; its admins are emailed the outcome
    when email is configured."""
    db = ctx.db
    t = _lock_admins(ctx, tenant_id)
    if t.status != ORG_PENDING_REVIEW:
        raise HTTPException(409, f"Organisation is not awaiting review (it is {t.status})")
    approve = body.decision == "APPROVE"
    if approve and not _has_active_admin(db, t.tenant_id):
        raise HTTPException(409, NO_ACTIVE_ADMIN)
    prior, t.status = t.status, ORG_ACTIVE if approve else ORG_REJECTED
    revoked = 0 if approve else _end_organisation_sessions(db, tenant_id)
    audit(db, action="organisation.approved" if approve else "organisation.rejected", object_type="Tenant",
          object_id=tenant_id, actor=ctx.actor, tenant_id=tenant_id, prior=prior, new=t.status,
          reason=body.reason.strip() + (f" ({revoked} session(s) revoked)" if revoked else ""))
    db.commit()
    out = _detail(ctx, t)
    from ..registration import notify_review_outcome
    notify_review_outcome(tasks, t.legal_name, [a for a in out["admins"] if a["status"] == ACCOUNT_ACTIVE], approve)
    return out


@router.post("/organisations/{tenant_id}/admins", status_code=201)
def appoint_admin(tenant_id: str, body: AdminSpec, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    t = _load(ctx, tenant_id)
    email = body.email.strip().lower()
    if _email_taken(ctx.db, email):
        raise HTTPException(409, EMAIL_TAKEN)
    temp = _appoint_admin(ctx, tenant_id, body.display_name, email)
    ctx.db.commit()
    out = _detail(ctx, t)
    out["initial_admin_password"] = temp
    return out


# ---------------------------------------------------------------- Organisation Admins: account status and revocation
# SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026), items 1 and 2, with the SA1 audit's BE-01/BE-02.
STAFF_ACCOUNTS_UNAVAILABLE = ("Zoiko platform staff accounts cannot be deactivated or reactivated yet; only "
                              "Organisation Admin accounts can")
LAST_ADMIN = ("An active organisation must keep at least one active Organisation Admin; appoint a replacement first")
NO_ACTIVE_ADMIN = ("An organisation cannot be reactivated without an active Organisation Admin; appoint one or "
                   "reactivate a former admin first")


class AccountStatusIn(BaseModel):
    # Trimmed before the length check, as revoke_org_admin trims: a blank or padded reason is not a mandatory reason.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=3, max_length=500)


def _admin_assignments(db, tenant_id: str, principal_id: str | None = None, *, lock: bool = False) -> list:
    """The organisation's TENANT_OWNER assignments in force (one principal's, if given)."""
    q = select(RoleAssignment).where(RoleAssignment.tenant_id == tenant_id, RoleAssignment.role_code == ORG_ADMIN_ROLE,
                                     RoleAssignment.scope_type == "TENANT", RoleAssignment.status == "ACTIVE")
    if principal_id is not None:
        q = q.where(RoleAssignment.principal_id == principal_id)
    if lock:
        q = q.with_for_update()
    return [a for a in db.execute(q.order_by(RoleAssignment.record_seq)).scalars() if is_current(a)]


def _has_active_admin(db, tenant_id: str, leaving: str | None = None) -> bool:
    """Whether the organisation has an Organisation Admin other than `leaving`: an admin assignment in force and an
    ACTIVE account (BE-02)."""
    holders = {a.principal_id for a in _admin_assignments(db, tenant_id)} - {leaving}
    return bool(holders) and db.execute(select(Actor.actor_id).where(
        Actor.tenant_id == tenant_id, Actor.actor_id.in_(holders), Actor.status == ACCOUNT_ACTIVE)).first() is not None


def _keep_an_admin(db, t: Tenant, leaving: str) -> None:
    """SA1 BE-01: "Refuse to leave an active organisation with no admin unless a replacement is named". A replacement
    is named by appointing it first (POST .../admins); no other replacement mechanism is defined. An admin counts while
    the assignment is in force and the account is ACTIVE (BE-02). Called under the organisation's admin lock, so two
    concurrent removals cannot each count the other as the one who stays. A suspended organisation may lose its last
    admin; it is then not reactivated until it has one again (ZA-BE02-ZA1, set_status)."""
    if t.status != "ACTIVE":
        return
    if not _has_active_admin(db, t.tenant_id, leaving):
        raise HTTPException(409, LAST_ADMIN)


def _lock_admins(ctx: Ctx, tenant_id: str) -> Tenant:
    t = _load(ctx, tenant_id)
    # Every change that can remove an admin, and every reactivation (ZA-BE02-ZA1), takes this first.
    xact_lock(ctx.db, "organisation-admins", tenant_id)
    # Read again under the lock: a caller that waited sees the status the previous holder committed, not the one it read
    # before waiting (READ COMMITTED: a new statement sees committed rows).
    ctx.db.refresh(t)
    return t


def _org_admin_account(ctx: Ctx, principal_id: str) -> tuple[Actor, Tenant]:
    """The Organisation Admin `principal_id` names (it holds TENANT_OWNER in force), row-locked, with its organisation
    scope stamped. Any other organisation member answers 404 like an unknown ID: the Super Admin manages admins, not
    an organisation's people (INV-14)."""
    db = ctx.db
    with capability(db, "auth"):  # which organisation the principal belongs to (ZA-IAM-001 §22 lookup path)
        found = db.execute(select(Actor.tenant_id).where(Actor.actor_id == principal_id)).first()
    if found is None:
        raise HTTPException(404, "principal not found")
    if found.tenant_id is None:
        # Isolated (SA5 BE-02): a tenant-less staff row is not writable by any runtime context under the 0007 policies,
        # and no Data Architect decision defines the policy that would allow it.
        raise HTTPException(409, STAFF_ACCOUNTS_UNAVAILABLE)
    t = _lock_admins(ctx, found.tenant_id)
    p = db.get(Actor, principal_id, with_for_update=True)
    if p is None or p.tenant_id != t.tenant_id or not _admin_assignments(db, t.tenant_id, principal_id):
        raise HTTPException(404, "principal not found")
    return p, t


@router.post("/principals/{principal_id}/deactivate")
def deactivate_principal(principal_id: str, body: AccountStatusIn, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    """SA5 BE-02: deactivate an Organisation Admin's account. Its sessions are revoked at once; it is refused at sign-in
    and on every request until reactivated. Its admin assignment stays (removing the role is BE-01). Refused if it is
    the last active admin of an ACTIVE organisation. Audited under the organisation as account.deactivated."""
    p, t = _org_admin_account(ctx, principal_id)
    if p.status == ACCOUNT_ACTIVE:
        _keep_an_admin(ctx.db, t, p.actor_id)
    set_account_status(ctx.db, p, ACCOUNT_DEACTIVATED, actor=ctx.actor, tenant_id=t.tenant_id, reason=body.reason,
                       authority=list(ctx.authority))
    ctx.db.commit()
    return _detail(ctx, t)


@router.post("/principals/{principal_id}/reactivate")
def reactivate_principal(principal_id: str, body: AccountStatusIn, ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    """SA5 BE-02: reactivate a deactivated Organisation Admin's account (status only; no session is restored). Audited
    under the organisation as account.reactivated."""
    p, t = _org_admin_account(ctx, principal_id)
    set_account_status(ctx.db, p, ACCOUNT_ACTIVE, actor=ctx.actor, tenant_id=t.tenant_id, reason=body.reason,
                       authority=list(ctx.authority))
    ctx.db.commit()
    return _detail(ctx, t)


# SA1 BE-01 permission: "manage_organisations + step-up". The step-up is a WebAuthn step-up of the caller's own session
# within STEP_UP_MAX_AGE_SECONDS (app/step_up.py, migration 0016).
SUPER_ADMIN_STEPPED_UP = authorize("manage_organisations", human=True, platform=True, step_up=True)
REVOKE_ORG_ADMIN: Requirement = SUPER_ADMIN_STEPPED_UP.za_requirement


def revoke_org_admin(ctx: Ctx, tenant_id: str, principal_id: str, reason: str) -> dict:
    """SA5 BE-01: revoke an Organisation Admin's TENANT_OWNER assignment with a mandatory reason, end that person's
    sessions, and refuse to leave an ACTIVE organisation with no active admin (appoint the replacement first). Audited
    as role.revoked (per assignment, with its history event) and organisation.admin_revoked. The caller commits.

    The authorization decision, step-up included, is made here as well as by the route guard, so this cannot be called
    around it."""
    ctx.check(REVOKE_ORG_ADMIN)
    reason = (reason or "").strip()
    if not 3 <= len(reason) <= 500:
        raise HTTPException(422, "A reason of 3 to 500 characters is required")
    db = ctx.db
    t = _lock_admins(ctx, tenant_id)
    p = db.get(Actor, principal_id, with_for_update=True)
    held = _admin_assignments(db, tenant_id, principal_id, lock=True) if p is not None else []
    if p is None or p.tenant_id != tenant_id or not held:
        raise HTTPException(404, "Organisation Admin not found")
    _keep_an_admin(db, t, p.actor_id)
    for a in held:
        close_assignment(db, a, actor=ctx.actor, reason=reason, authority=list(ctx.authority))
    sync_role_cache(db, p)
    revoked = end_sessions(db, p.actor_id)
    audit(db, action="organisation.admin_revoked", object_type="Actor", object_id=p.actor_id, actor=ctx.actor,
          tenant_id=tenant_id, prior=ORG_ADMIN_ROLE, new="REVOKED",
          reason=f"{reason} ({revoked} session(s) revoked); session {db.info.get('auth_session_id')}"[:2000])
    return {"principal_id": p.actor_id, "revoked_assignments": [a.assignment_id for a in held],
            "sessions_revoked": revoked}


@router.post("/organisations/{tenant_id}/admins/{actor_id}/revoke")
def revoke_organisation_admin(tenant_id: str, actor_id: str, body: AccountStatusIn,
                              ctx: Ctx = Depends(SUPER_ADMIN_STEPPED_UP)):
    """SA5 BE-01: revoke an Organisation Admin (SA1: POST /platform/organisations/{id}/admins/{actor_id}/revoke
    {reason}). Needs a WebAuthn step-up within the last few minutes (403 STEP_UP_REQUIRED otherwise). Returns the
    organisation as GET /platform/organisations/{id} does, with `revocation`: what was revoked."""
    out = revoke_org_admin(ctx, tenant_id, actor_id, body.reason)
    ctx.db.commit()
    view = _detail(ctx, _load(ctx, tenant_id))
    view["revocation"] = out
    return view
