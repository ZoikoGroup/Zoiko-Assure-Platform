"""Super Admin: the customer-organisation registry (ZA-TEN-001, ZA-IAM-001).

Only a HUMAN platform principal (tenant_id NULL) holding `manage_organisations` (role SUPER_ADMIN) may use these
endpoints. They manage organisation metadata only: legal name, status, legal entities, cell/isolation placement and
Organisation Admins (TENANT_OWNER). Nothing here reads or returns customer evidence, facts, assurance or audit content
(INV-14, IAM-REQ-030); the Super Admin role holds no tenant-data permission at all.

PostgreSQL RLS: writes stamp only the target organisation's tenant scope; the cross-organisation list is the single
documented `system_scope` read of registry metadata. Every change is audited under the affected organisation, so that
organisation's own audit trail shows what the platform did. There is no endpoint that grants SUPER_ADMIN
(WF-IAM-01: no "make super admin" button).

Security review D1/D2 (migration 0020):
* Every write here needs a WebAuthn confirmation of that one action on that one target, for the request's exact body
  (``authorize(step_up=...)``, app/step_up.py consume_action_proof), on top of the Super Admin's key-confirmed sign-in
  (app/security.py get_ctx). The person is shown the action and the values it confirms first (``_confirmed``).
* No password is ever generated for, or shown about, an Organisation Admin. An appointed admin's account is created
  without one, and a single-use, expiring enrolment link is emailed to the admin's own address
  (app/registration.py send_admin_enrolment); without deliverable email, appointing is refused (503 EMAIL_UNAVAILABLE).
* Appointing an admin to an organisation that already has an active one is a request (org_admin_appointment) that only
  a second, independent Super Admin can approve or reject; the organisation's active admins are emailed at each step.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..accounts import ORG_ADMIN_ROLE
from ..db import CELL_ID, capability, set_tenant_scope
from ..engines.locks import xact_lock
from ..iam import (close_assignment, end_sessions, is_current, provision_roles, set_account_status,
                   sync_role_cache)
from ..models import (ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED, ACTOR_EMAIL_INDEX, APPOINTMENT_APPROVED,
                      APPOINTMENT_PENDING, APPOINTMENT_REJECTED, ORG_ACTIVE, ORG_PENDING_REVIEW, ORG_REJECTED, Actor,
                      AdminAppointment, AuditEvent, AuthSession, Cell, LegalEntity, RoleAssignment, Subject, Tenant,
                      new_id)
from ..platform import audit, emit, ensure_utc, sha256_hex
from ..security import Ctx, Requirement, authorize, system_scope

router = APIRouter(prefix="/platform")

# ZA-TEN-001 defines no organisation lifecycle vocabulary beyond ACTIVE; SUSPENDED is the reversible deactivated state.
# PENDING_REVIEW and REJECTED (the project's instruction of 10 December 2026): a self-registered organisation awaits the
# Super Admin's review (POST .../review), which approves it (ACTIVE) or rejects it (REJECTED, final).
STATUSES = ("PENDING_REVIEW", "ACTIVE", "SUSPENDED", "REJECTED")
StatusFilter = Literal["PENDING_REVIEW", "ACTIVE", "SUSPENDED", "REJECTED"]


# Reads: the deny-by-default route guard, so every refusal is one audited decision (Ctx.check).
SUPER_ADMIN_ONLY = authorize("manage_organisations", human=True, platform=True)


def _confirmed(action: str, subject: str | None, label: str, *shows: tuple[str, str]):
    """The guard of a Super Admin write: SUPER_ADMIN_ONLY plus a WebAuthn confirmation of `action` on the target named
    by path parameter `subject`, for the request's exact body (security review D2; Requirement.step_up). `label` and
    `shows` (label, dotted body path) are what the person is shown before their key confirms it (STEP_UP_DISPLAY)."""
    return authorize("manage_organisations", human=True, platform=True, step_up=action, step_up_subject=subject,
                     step_up_label=label, step_up_shows=shows)


REASON = ("Reason", "reason")
CREATE_ORGANISATION = _confirmed(
    "organisation.create", None, "Create an organisation", ("Legal name", "legal_name"),
    ("Legal entity", "entity.legal_name"), ("Country", "entity.country"),
    ("Registration reference", "entity.registration_ref"), ("Organisation Admin", "admin.display_name"),
    ("Organisation Admin email", "admin.email"))
EDIT_ORGANISATION = _confirmed("organisation.edit", "tenant_id", "Rename an organisation", ("New legal name", "legal_name"))
SET_ORGANISATION_STATUS = _confirmed("organisation.status", "tenant_id", "Change an organisation's status",
                                     ("New status", "status"))
REVIEW_ORGANISATION = _confirmed("organisation.review", "tenant_id", "Decide an organisation's registration review",
                                 ("Decision", "decision"), REASON)
APPOINT_ADMIN = _confirmed("organisation.appoint_admin", "tenant_id", "Appoint an Organisation Admin",
                           ("Name", "display_name"), ("Email", "email"))
APPROVE_APPOINTMENT = _confirmed("organisation.approve_admin_appointment", "appointment_id",
                                 "Approve an Organisation Admin appointment request", REASON)
REJECT_APPOINTMENT = _confirmed("organisation.reject_admin_appointment", "appointment_id",
                                "Reject an Organisation Admin appointment request", REASON)
DEACTIVATE_PRINCIPAL = _confirmed("principal.deactivate", "principal_id", "Deactivate an account", REASON)
REACTIVATE_PRINCIPAL = _confirmed("principal.reactivate", "principal_id", "Reactivate an account", REASON)

# How long a request to appoint an admin to an organisation that already has one waits for the second Super Admin.
APPOINTMENT_APPROVAL_HOURS = 72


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
    now = datetime.now(timezone.utc)
    view["admin_appointments"] = [_appointment_view(a, now) for a in db.execute(
        select(AdminAppointment).where(AdminAppointment.tenant_id == t.tenant_id)
        .order_by(AdminAppointment.requested_at.desc()).limit(20)).scalars()]
    return view


def _appointment_view(a: AdminAppointment, now: datetime) -> dict:
    expired = a.status == APPOINTMENT_PENDING and ensure_utc(a.expires_at) <= now
    return {"appointment_id": a.appointment_id, "email": a.email, "display_name": a.display_name,
            "status": "EXPIRED" if expired else a.status, "requested_by": a.requested_by,
            "requested_at": a.requested_at, "expires_at": a.expires_at, "decided_by": a.decided_by,
            "decided_at": a.decided_at, "decision_reason": a.decision_reason, "actor_id": a.actor_id}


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


def _appoint_admin(ctx: Ctx, t: Tenant, display_name: str, email: str, tasks: BackgroundTasks, *,
                   basis: str) -> tuple[Actor, dict]:
    """Create a TENANT_OWNER account with no password and email its holder a single-use enrolment link (security
    review D1: nobody but the appointee ever chooses or sees the password). `basis`: who initiated and who approved the
    appointment, for the audit record. Returns the account and what may be shown about the link (never the link)."""
    from ..registration import send_admin_enrolment
    admin = Actor(tenant_id=t.tenant_id, actor_type="HUMAN", display_name=display_name.strip(), email=email,
                  roles=[], authority_basis=f"Organisation Admin appointed by {ctx.actor.display_name}")
    _add_account(ctx.db, admin)
    # A recorded TENANT-scope assignment (ZA-IAM-001 §22; Stage 4b). The Super Admin gains no role in the organisation
    # by doing this.
    provision_roles(ctx.db, admin, [ORG_ADMIN_ROLE], source="PLATFORM_APPOINTMENT", granted_by=ctx.actor,
                    authority=list(ctx.authority), reason=f"Organisation Admin appointed by {ctx.actor.display_name}")
    enrolment = send_admin_enrolment(ctx.db, tasks, admin, t.legal_name)
    audit(ctx.db, action="organisation.admin_appointed", object_type="Actor", object_id=admin.actor_id, actor=ctx.actor,
          tenant_id=t.tenant_id, new=ORG_ADMIN_ROLE,
          reason=(f"Organisation Admin {email}; {basis}; enrolment link emailed to the appointee, expires "
                  f"{ensure_utc(enrolment['expires_at']).isoformat()}; session {ctx.db.info.get('auth_session_id')}")
          [:2000])
    return admin, enrolment


def _active_owners(db, tenant_id: str) -> list[dict]:
    return [a for a in _admins(db, [tenant_id])[tenant_id] if a["status"] == ACCOUNT_ACTIVE]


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
def create_organisation(body: OrganisationIn, tasks: BackgroundTasks, response: Response,
                        ctx: Ctx = Depends(CREATE_ORGANISATION)):
    """Create an organisation and its first Organisation Admin. The admin gets no password from anyone: a single-use
    enrolment link is emailed to them (`admin_enrolment` says where and until when). Needs deliverable email."""
    from ..registration import _require_mail
    _require_mail()
    db = ctx.db
    cell = provisioning_cell(db)
    email = body.admin.email.strip().lower()
    if _email_taken(db, email):
        raise HTTPException(409, EMAIL_TAKEN)
    t = provision_organisation(db, cell, legal_name=body.legal_name, entity=body.entity, actor=ctx.actor)
    # A new organisation has no admin to protect, so one Super Admin's confirmed action appoints its first.
    _, enrolment = _appoint_admin(ctx, t, body.admin.display_name, email, tasks,
                                  basis=f"first admin of a new organisation, appointed by {ctx.actor.actor_id}")
    db.commit()
    out = _detail(ctx, t)
    out["admin_enrolment"] = enrolment
    response.headers["Cache-Control"] = "no-store"
    return out


@router.patch("/organisations/{tenant_id}")
def edit_organisation(tenant_id: str, body: OrganisationEdit, ctx: Ctx = Depends(EDIT_ORGANISATION)):
    t = _load(ctx, tenant_id)
    new_name = body.legal_name.strip()
    if new_name != t.legal_name:
        audit(ctx.db, action="organisation.updated", object_type="Tenant", object_id=tenant_id, actor=ctx.actor,
              tenant_id=tenant_id, reason=f"Legal name changed from {t.legal_name!r} to {new_name!r}")
        t.legal_name = new_name
        ctx.db.commit()
    return _detail(ctx, t)


@router.post("/organisations/{tenant_id}/status")
def set_status(tenant_id: str, body: StatusIn, ctx: Ctx = Depends(SET_ORGANISATION_STATUS)):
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
                        ctx: Ctx = Depends(REVIEW_ORGANISATION)):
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


APPOINTMENT_PENDING_ALREADY = {"error": "APPOINTMENT_ALREADY_PENDING",
                               "message": "An appointment of this person to this organisation is already waiting for a "
                                          "second Super Admin's decision."}


@router.post("/organisations/{tenant_id}/admins", status_code=201)
def appoint_admin(tenant_id: str, body: AdminSpec, tasks: BackgroundTasks, response: Response,
                  ctx: Ctx = Depends(APPOINT_ADMIN)):
    """Appoint an Organisation Admin (security review D1). Never returns a password: the appointee is emailed a
    single-use enrolment link. If the organisation has no active Organisation Admin, the appointment takes effect now
    (201, `admin_enrolment`). If it has one, this is a request (202, `appointment`) that a second, independent Super
    Admin approves or rejects (POST .../admin-appointments/{id}/approve | reject); the organisation's active admins are
    emailed about it. Decided under the organisation's admin lock, so two requests cannot both see "no active admin"."""
    from ..registration import _require_mail, notify_owners_of_appointment
    _require_mail()
    db = ctx.db
    t = _lock_admins(ctx, tenant_id)
    if t.status == ORG_REJECTED:
        raise HTTPException(409, REJECTED_FINAL)
    email = body.email.strip().lower()
    if _email_taken(db, email):
        raise HTTPException(409, EMAIL_TAKEN)
    owners = _active_owners(db, tenant_id)
    if not owners:
        _, enrolment = _appoint_admin(ctx, t, body.display_name, email, tasks,
                                      basis=f"initiated and approved by {ctx.actor.actor_id} (the organisation had no "
                                            f"active Organisation Admin, so no second approval applies)")
        db.commit()
        out = _detail(ctx, t)
        out["admin_enrolment"] = enrolment
        response.headers["Cache-Control"] = "no-store"
        return out
    now = datetime.now(timezone.utc)
    if any(a.email == email and ensure_utc(a.expires_at) > now for a in db.execute(select(AdminAppointment).where(
            AdminAppointment.tenant_id == tenant_id, AdminAppointment.status == APPOINTMENT_PENDING)).scalars()):
        raise HTTPException(409, APPOINTMENT_PENDING_ALREADY)
    sid = db.info.get("auth_session_id")
    a = AdminAppointment(tenant_id=tenant_id, email=email, display_name=body.display_name.strip(),
                         status=APPOINTMENT_PENDING, requested_by=ctx.actor.actor_id, requested_session_id=sid,
                         requested_at=now, expires_at=now + timedelta(hours=APPOINTMENT_APPROVAL_HOURS))
    db.add(a)
    db.flush()
    notified = notify_owners_of_appointment(tasks, t.legal_name, owners, f"{a.display_name} ({email})", "REQUESTED")
    audit(db, action="organisation.admin_appointment_requested", object_type="AdminAppointment",
          object_id=a.appointment_id, actor=ctx.actor, tenant_id=tenant_id, new=APPOINTMENT_PENDING,
          reason=(f"Organisation Admin {email}; initiated by {ctx.actor.actor_id} (session {sid}); needs a second "
                  f"Super Admin's approval by {ensure_utc(a.expires_at).isoformat()} because the organisation has "
                  f"{len(owners)} active Organisation Admin(s); {notified} of them notified")[:2000])
    db.commit()
    out = _detail(ctx, t)
    out["appointment"] = _appointment_view(a, now)
    response.status_code = 202
    return out


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=3, max_length=500)


def _decidable_appointment(ctx: Ctx, tenant_id: str, appointment_id: str) -> tuple[Tenant, AdminAppointment]:
    """The pending appointment request a Super Admin other than its requester may decide now, locked, under the
    organisation's admin lock; or the refusal."""
    t = _lock_admins(ctx, tenant_id)
    a = ctx.db.get(AdminAppointment, appointment_id, with_for_update=True)
    if a is None or a.tenant_id != tenant_id:
        raise HTTPException(404, {"error": "APPOINTMENT_NOT_FOUND", "message": "No such appointment request."})
    if a.requested_by == ctx.actor.actor_id:  # ZA-IAM-001 §18: cannot self-approve (also a CHECK in migration 0020)
        # The refusal is recorded under the Super Admin's own (platform) scope, as every refusal is: under the
        # organisation's scope taken above, row-level security would hide the Super Admin's own account (PostgreSQL).
        set_tenant_scope(ctx.db, ctx.actor.tenant_id)
        raise ctx.deny("SELF_APPROVAL", "An Organisation Admin appointment is decided by a Super Admin other than "
                                        "the one who requested it.",
                       public={"error": "SELF_APPROVAL_FORBIDDEN",
                               "message": "Another Super Admin must decide an appointment you requested."})
    if a.status != APPOINTMENT_PENDING:
        raise HTTPException(409, {"error": "APPOINTMENT_DECIDED", "message": "This appointment has been decided."})
    if ensure_utc(a.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(409, {"error": "APPOINTMENT_EXPIRED",
                                  "message": "This appointment request has expired; request it again."})
    return t, a


@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve")
def approve_admin_appointment(tenant_id: str, appointment_id: str, body: DecisionIn, tasks: BackgroundTasks,
                              response: Response, ctx: Ctx = Depends(APPROVE_APPOINTMENT)):
    """The second, independent Super Admin approves an appointment request: the account is created without a password
    and its holder is emailed a single-use enrolment link; the organisation's active admins are told. Audited under the
    organisation as organisation.admin_appointment_approved and organisation.admin_appointed, naming the requester, the
    approver and both sessions."""
    from ..registration import _require_mail, notify_owners_of_appointment
    _require_mail()
    db = ctx.db
    t, a = _decidable_appointment(ctx, tenant_id, appointment_id)
    if t.status == ORG_REJECTED:
        raise HTTPException(409, REJECTED_FINAL)
    if _email_taken(db, a.email):
        raise HTTPException(409, EMAIL_TAKEN)
    owners = _active_owners(db, tenant_id)
    sid = db.info.get("auth_session_id")
    basis = (f"appointment {a.appointment_id} initiated by {a.requested_by} (session {a.requested_session_id}) and "
             f"approved by {ctx.actor.actor_id}")
    admin, enrolment = _appoint_admin(ctx, t, a.display_name, a.email, tasks, basis=basis)
    now = datetime.now(timezone.utc)
    a.status, a.decided_by, a.decided_at = APPOINTMENT_APPROVED, ctx.actor.actor_id, now
    a.decided_session_id, a.decision_reason, a.actor_id = sid, body.reason, admin.actor_id
    db.flush()
    notified = notify_owners_of_appointment(tasks, t.legal_name, owners, f"{a.display_name} ({a.email})", "APPOINTED")
    audit(db, action="organisation.admin_appointment_approved", object_type="AdminAppointment",
          object_id=a.appointment_id, actor=ctx.actor, tenant_id=tenant_id, prior=APPOINTMENT_PENDING,
          new=APPOINTMENT_APPROVED,
          reason=(f"Organisation Admin {a.email} (account {admin.actor_id}); initiated by {a.requested_by} (session "
                  f"{a.requested_session_id}); approved by {ctx.actor.actor_id} (session {sid}); {notified} active "
                  f"Organisation Admin(s) notified; {body.reason}")[:2000])
    db.commit()
    out = _detail(ctx, t)
    out["admin_enrolment"] = enrolment
    out["appointment"] = _appointment_view(a, now)
    response.headers["Cache-Control"] = "no-store"
    return out


@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/reject")
def reject_admin_appointment(tenant_id: str, appointment_id: str, body: DecisionIn, tasks: BackgroundTasks,
                             ctx: Ctx = Depends(REJECT_APPOINTMENT)):
    """A Super Admin other than the requester rejects an appointment request; no account is created. Audited as
    organisation.admin_appointment_rejected; the organisation's active admins are told."""
    from ..registration import notify_owners_of_appointment
    db = ctx.db
    t, a = _decidable_appointment(ctx, tenant_id, appointment_id)
    sid = db.info.get("auth_session_id")
    now = datetime.now(timezone.utc)
    a.status, a.decided_by, a.decided_at = APPOINTMENT_REJECTED, ctx.actor.actor_id, now
    a.decided_session_id, a.decision_reason = sid, body.reason
    db.flush()
    notified = notify_owners_of_appointment(tasks, t.legal_name, _active_owners(db, tenant_id),
                                            f"{a.display_name} ({a.email})", "REJECTED")
    audit(db, action="organisation.admin_appointment_rejected", object_type="AdminAppointment",
          object_id=a.appointment_id, actor=ctx.actor, tenant_id=tenant_id, prior=APPOINTMENT_PENDING,
          new=APPOINTMENT_REJECTED,
          reason=(f"Organisation Admin {a.email}; initiated by {a.requested_by} (session {a.requested_session_id}); "
                  f"rejected by {ctx.actor.actor_id} (session {sid}); {notified} active Organisation Admin(s) "
                  f"notified; {body.reason}")[:2000])
    db.commit()
    out = _detail(ctx, t)
    out["appointment"] = _appointment_view(a, now)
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
def deactivate_principal(principal_id: str, body: AccountStatusIn, ctx: Ctx = Depends(DEACTIVATE_PRINCIPAL)):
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
def reactivate_principal(principal_id: str, body: AccountStatusIn, ctx: Ctx = Depends(REACTIVATE_PRINCIPAL)):
    """SA5 BE-02: reactivate a deactivated Organisation Admin's account (status only; no session is restored). Audited
    under the organisation as account.reactivated."""
    p, t = _org_admin_account(ctx, principal_id)
    set_account_status(ctx.db, p, ACCOUNT_ACTIVE, actor=ctx.actor, tenant_id=t.tenant_id, reason=body.reason,
                       authority=list(ctx.authority))
    ctx.db.commit()
    return _detail(ctx, t)


# SA1 BE-01 permission: "manage_organisations + step-up". Since migration 0020 the step-up is a WebAuthn confirmation of
# this one action on this one admin (app/step_up.py consume_action_proof), as for every other write here.
SUPER_ADMIN_STEPPED_UP = _confirmed("organisation.revoke_admin", "actor_id", "Remove an Organisation Admin role", REASON)
REVOKE_ORG_ADMIN: Requirement = SUPER_ADMIN_STEPPED_UP.za_requirement


def revoke_org_admin(ctx: Ctx, tenant_id: str, principal_id: str, reason: str) -> dict:
    """SA5 BE-01: revoke an Organisation Admin's TENANT_OWNER assignment with a mandatory reason, end that person's
    sessions, and refuse to leave an ACTIVE organisation with no active admin (appoint the replacement first). Audited
    as role.revoked (per assignment, with its history event) and organisation.admin_revoked. The caller commits.

    The authorization decision, step-up included, is made here as well as by the route guard, so this cannot be called
    around it: the confirmation must name this very admin (one the route guard already consumed counts once)."""
    ctx.check(REVOKE_ORG_ADMIN, params={"actor_id": principal_id})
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
    {reason}). Needs a WebAuthn confirmation of this revocation (403 STEP_UP_REQUIRED otherwise). Returns the
    organisation as GET /platform/organisations/{id} does, with `revocation`: what was revoked."""
    out = revoke_org_admin(ctx, tenant_id, actor_id, body.reason)
    ctx.db.commit()
    view = _detail(ctx, _load(ctx, tenant_id))
    view["revocation"] = out
    return view
