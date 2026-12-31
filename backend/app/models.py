"""Logical/physical data model (ZA-DAT-001).

Bounded schemas are expressed as table-name prefixes so the same model works on
SQLite (dev) and PostgreSQL (where migration 0002 adds RLS and the append-only
triggers). Authoritative fields are typed relational columns; JSON is used
only for validated canonical artifacts (AST, traces, manifests) per DAT-REQ-006.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Integer,
                        LargeBinary, Numeric, String, Text, UniqueConstraint, Index, event, func, inspect, select, text)
from sqlalchemy.orm import Mapped, Session, mapped_column, validates

from . import codes
from .db import Base


def new_id() -> str:
    gen = getattr(uuid, "uuid7", None)  # UUIDv7 where runtime supports it (DAT-ADR-01)
    return str(gen() if gen else uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _id():
    return mapped_column(String(36), primary_key=True, default=new_id)


TS = DateTime(timezone=True)


def _controlled(**dimension_of: str):
    """GLS-REQ-001 ("Every controlled state stored or emitted by Assure MUST use a code defined in an approved dictionary
    version") at the persistence boundary: a validator on the model's controlled-state attributes, field -> ZA-GLS-001
    dimension (codes.DIMENSIONS, codes.DICTIONARY_VERSION). Every write of the attribute, by any writer (engine, router,
    seed or a direct ORM construction), goes through codes.assert_code with the exact value that will be stored, before
    it can be flushed: an undeclared code raises its ValueError and nothing is stored. Exact match, no normalisation
    (case and spelling as written) and no substitution. A column default is a dictionary code and is not an attribute
    write; None is left to the column's NOT NULL. Declare it in the model body: `_codes = _controlled(state="...")`."""
    @validates(*dimension_of)
    def check(self, key: str, value):
        return value if value is None else codes.assert_code(dimension_of[key], value)
    return check


def _reason_coded(*fields: str):
    """GLS-REQ-008 ("Unknown/missing material facts MUST use explicit reason codes; semantic nulls are prohibited") at
    the persistence boundary, as _controlled is for the state dimensions: every write of these attributes goes through
    codes.assert_reason_code (codes.REASON_CODES, ZA-GLS-001 §08) with the exact value stored, so an unregistered code
    raises its ValueError and nothing is stored. No normalisation or substitution; None is left to the column's NOT
    NULL. Declare it in the model body: `_reasons = _reason_coded("reason_code")`."""
    @validates(*fields)
    def check(self, key: str, value):
        return value if value is None else codes.assert_reason_code(value)
    return check


# ---------------------------------------------------------------- platform
class RecordSequence(Base):
    """Cell-local monotonic record sequence (TIM-REQ-005)."""
    __tablename__ = "platform_record_sequence"
    cell_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    current_seq: Mapped[int] = mapped_column(BigInteger, default=0)


class OutboxEvent(Base):
    __tablename__ = "platform_outbox_event"
    event_id: Mapped[str] = _id()
    tenant_id: Mapped[str | None] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    cell_id: Mapped[str] = mapped_column(String(64))
    aggregate_type: Mapped[str] = mapped_column(String(64))
    aggregate_id: Mapped[str] = mapped_column(String(36))
    event_type: Mapped[str] = mapped_column(String(96), index=True)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    dictionary_version: Mapped[str] = mapped_column(String(32))
    actor_ref: Mapped[dict | None] = mapped_column(JSON)
    correlation_id: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[dict] = mapped_column(JSON)
    available_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(TS)
    attempts: Mapped[int] = mapped_column(Integer, default=0)

    @property
    def recorded_at(self) -> datetime:
        """When the event was recorded. ``available_at`` starts as that time, and moves when a delivery is retried; the
        time itself is kept in the payload's ``meta`` (app/platform.py emit), which rows older than it do not have."""
        at = ((self.payload or {}).get("meta") or {}).get("recorded_at")
        return datetime.fromisoformat(at.replace("Z", "+00:00")) if at else self.available_at

    @property
    def data(self) -> dict:
        """What the event says: the fields its type declares (app/events.py), without ``meta``."""
        return {k: v for k, v in (self.payload or {}).items() if k != "meta"}


# The delivery columns, all that the publisher's database role may write (migration 0007 PUBLISHER_COLUMNS).
OUTBOX_DELIVERY_COLUMNS = frozenset({"published_at", "attempts", "available_at"})


@event.listens_for(OutboxEvent, "before_update")
def _recorded_events_do_not_change(_mapper, _connection, target: OutboxEvent) -> None:
    """A recorded event is never changed or removed (EVT-REQ-016, -050): only its delivery is updated. Engines also read
    past events as the record of when something became known. SQL that bypasses the model is not checked: the runtime
    role may still update its own organisation's rows (withdrawing that right needs a migration)."""
    if {a.key for a in inspect(target).attrs if a.history.has_changes()} - OUTBOX_DELIVERY_COLUMNS:
        raise RuntimeError("a recorded domain event cannot be changed")


@event.listens_for(OutboxEvent, "before_delete")
def _recorded_events_are_kept(_mapper, _connection, _target: OutboxEvent) -> None:
    raise RuntimeError("a recorded domain event cannot be deleted")


class IdempotencyRecord(Base):
    __tablename__ = "platform_idempotency_record"
    __table_args__ = (UniqueConstraint("tenant_id", "operation_code", "idempotency_key"),)
    id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36))
    operation_code: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    result_ref: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class PlatformRetryRecord(Base):
    """SA5 BE-04 (decision A13, migration 0022): an Idempotency-Key a Super Admin sent with one of the four organisation
    registry writes. Platform scope, not tenant scope: an organisation being created has no tenant yet. Unique per
    operation, principal and key, so another principal's key never answers with this one's result. It holds the request
    fingerprint, the result reference (the organisation) and the original status code, never a response body or a
    credential (A13 fields 5 and 12). Reachable only under the signed ``platform_retry`` capability, and only the rows
    of the principal the context names (migration 0022)."""
    __tablename__ = "platform_registry_retry"
    __table_args__ = (UniqueConstraint("operation_code", "principal_id", "idempotency_key",
                                       name="uq_platform_registry_retry_key"),
                      CheckConstraint("response_status BETWEEN 200 AND 299", name="ck_platform_registry_retry_status"),
                      CheckConstraint("expires_at > created_at", name="ck_platform_registry_retry_expiry"))
    id: Mapped[str] = _id()
    operation_code: Mapped[str] = mapped_column(String(64))
    principal_id: Mapped[str] = mapped_column(String(36))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    result_ref: Mapped[str] = mapped_column(String(64))
    response_status: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)


class AuditEvent(Base):
    """State-transition audit (NFR-010)."""
    __tablename__ = "platform_audit_event"
    id: Mapped[str] = _id()
    tenant_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36))
    actor_type: Mapped[str | None] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(96))
    object_type: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[str] = mapped_column(String(64))
    prior_state: Mapped[str | None] = mapped_column(String(64))
    new_state: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    correlation_id: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- org
class Cell(Base):
    __tablename__ = "org_cell"
    cell_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    region: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    isolation_tier: Mapped[str] = mapped_column(String(32), default="POOLED")


# Organisation lifecycle (app/routers/platform.py STATUSES). A self-registered organisation starts PENDING_REVIEW: its
# people may sign in, but every API route refuses them (app/security.py get_ctx) until the Super Admin approves it
# (ACTIVE) or rejects it (REJECTED, final). SUSPENDED is the reversible deactivated state of an approved organisation.
ORG_ACTIVE, ORG_PENDING_REVIEW, ORG_SUSPENDED, ORG_REJECTED = "ACTIVE", "PENDING_REVIEW", "SUSPENDED", "REJECTED"


class Tenant(Base):
    __tablename__ = "org_tenant"
    tenant_id: Mapped[str] = _id()
    legal_name: Mapped[str] = mapped_column(String(200))
    contracting_region: Mapped[str] = mapped_column(String(64))
    isolation_tier: Mapped[str] = mapped_column(String(32), default="POOLED")
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    # Migration 0019: the organisation's profile as its registrant gave it (app/registration.py). Descriptive only.
    website: Mapped[str | None] = mapped_column(String(300))
    industry: Mapped[str | None] = mapped_column(String(48))
    size_band: Mapped[str | None] = mapped_column(String(16))
    business_phone: Mapped[str | None] = mapped_column(String(40))
    business_address: Mapped[str | None] = mapped_column(String(300))


class LegalEntity(Base):
    __tablename__ = "org_legal_entity"
    entity_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("org_tenant.tenant_id"), index=True)
    legal_name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(8))
    registration_ref: Mapped[str | None] = mapped_column(String(100))
    home_cell_id: Mapped[str] = mapped_column(ForeignKey("org_cell.cell_id"))
    subject_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")


class Subject(Base):
    """Canonical typed subject registry (SubjectRef integrity)."""
    __tablename__ = "org_subject_registry"
    subject_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("org_tenant.tenant_id"), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    subject_type: Mapped[str] = mapped_column(String(40))  # LEGAL_ENTITY, BUSINESS_UNIT, REGULATED_ACTIVITY, PRODUCT_SERVICE, ENVIRONMENT, AI_ASSET, CONTRACT_THIRD_PARTY
    display_name: Mapped[str] = mapped_column(String(200))
    parent_subject_id: Mapped[str | None] = mapped_column(String(36))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class UnitPlacementError(codes.ClientSafeValueError):
    """A unit is not under a legal entity of its own organisation. The message is for the caller (422, app/main.py)."""


@event.listens_for(Session, "before_flush")
def _units_stay_under_their_legal_entity(db: Session, _context, _instances) -> None:
    """TEN-REQ-003 / FR-ORG-002: a unit (any Subject) belongs to a legal entity of its own organisation, and its parent
    and the units under it belong to that same entity; it never changes organisation. Checked before anything is
    written, for every writer that uses the model (API, engine, seed, script), when a unit is added or its organisation,
    entity or parent changes; so a refused placement writes nothing. A row whose placement does not change is left as it
    is.

    Rows of the same flush count as they will be stored, others as they are stored now. The database has no foreign key
    on these columns, so SQL that bypasses the model is not checked."""
    def changed(unit: Subject, *fields: str) -> bool:
        state = inspect(unit)
        return state.pending or any(state.attrs[f].history.has_changes() for f in fields)

    placed = [s for s in (*db.new, *db.dirty)
              if isinstance(s, Subject) and changed(s, "tenant_id", "entity_id", "parent_subject_id")]
    if not placed:
        return
    units = {s.subject_id: s for s in placed}
    entities = {e.entity_id: e for e in db.new if isinstance(e, LegalEntity) and e.entity_id}
    stored = select(Subject.subject_id, Subject.tenant_id, Subject.entity_id)
    for unit in placed:
        if inspect(unit).persistent and changed(unit, "tenant_id"):
            raise UnitPlacementError("A unit cannot be moved to another organisation. Nothing was saved.")
        entity = entities.get(unit.entity_id) or db.execute(
            select(LegalEntity.tenant_id).where(LegalEntity.entity_id == unit.entity_id)).first()
        if entity is None or entity.tenant_id != unit.tenant_id:
            raise UnitPlacementError("The legal entity was not found in this organisation. Nothing was saved.")
        if unit.parent_subject_id is not None:
            parent = units.get(unit.parent_subject_id) or db.execute(
                stored.where(Subject.subject_id == unit.parent_subject_id)).first()
            if parent is None or parent.tenant_id != unit.tenant_id:
                raise UnitPlacementError("The parent unit was not found in this organisation. Nothing was saved.")
            if parent.entity_id != unit.entity_id:
                raise UnitPlacementError("The parent unit belongs to another legal entity. Choose a parent under the "
                                         "same legal entity as the unit. Nothing was saved.")
        if inspect(unit).persistent and changed(unit, "entity_id"):
            under = db.execute(stored.where(Subject.parent_subject_id == unit.subject_id)).all()
            if any(c.subject_id not in units and c.entity_id != unit.entity_id for c in under):
                raise UnitPlacementError("Other units sit under this unit and would stay with the previous legal "
                                         "entity. Nothing was saved.")


ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED = "ACTIVE", "DEACTIVATED"


class Actor(Base):
    __tablename__ = "org_actor"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE', 'DEACTIVATED')", name="ck_org_actor_status"),)
    actor_id: Mapped[str] = _id()
    tenant_id: Mapped[str | None] = mapped_column(String(36), index=True)  # null = Zoiko content/platform staff
    actor_type: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(200))
    # Cache of the current organisation-/platform-wide roles since migration 0009; authority is iam_role_assignment.
    roles: Mapped[list] = mapped_column(JSON, default=list)
    authority_basis: Mapped[str | None] = mapped_column(String(200))
    # SA5 BE-02 (migration 0015): a DEACTIVATED account is refused at sign-in and on every request, and its sessions are
    # revoked when it is deactivated (app/iam.py set_account_status). Its role assignments are left as they are.
    status: Mapped[str] = mapped_column(String(16), default=ACCOUNT_ACTIVE, server_default=ACCOUNT_ACTIVE)
    # Migration 0018: the job title a self-registered account gave (app/registration.py). Descriptive only: it confers
    # nothing, and authority comes from the role registry alone.
    job_title: Mapped[str | None] = mapped_column(String(120))


APPOINTMENT_PENDING, APPOINTMENT_APPROVED, APPOINTMENT_REJECTED = "PENDING", "APPROVED", "REJECTED"


class AdminAppointment(Base):
    """A Super Admin's request to appoint an Organisation Admin (TENANT_OWNER) to an organisation that already has an
    active one, and the independent decision on it by another Super Admin (migration 0020; ZA-IAM-001 §18 "cannot
    self-approve"). Nothing here confers access: the account and its role are created only when the request is
    APPROVED (``actor_id``). The decider can never be the requester (CHECK). Organisation-scoped (tenant_isolation), so
    a request is written and decided under the target organisation's scope, as every other Super Admin write is."""
    __tablename__ = "org_admin_appointment"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_org_admin_appointment_status"),
        CheckConstraint("(status = 'PENDING') = (decided_at IS NULL)", name="ck_org_admin_appointment_decided"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="ck_org_admin_appointment_independent"),
        CheckConstraint("(status = 'APPROVED') = (actor_id IS NOT NULL)", name="ck_org_admin_appointment_account"),
        CheckConstraint("expires_at > requested_at", name="ck_org_admin_appointment_expiry"),
    )
    appointment_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("org_tenant.tenant_id"), index=True)
    email: Mapped[str] = mapped_column(String(200))
    display_name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16), default=APPOINTMENT_PENDING)
    requested_by: Mapped[str] = mapped_column(String(36))
    requested_session_id: Mapped[str] = mapped_column(String(36))
    requested_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    decided_by: Mapped[str | None] = mapped_column(String(36))
    decided_at: Mapped[datetime | None] = mapped_column(TS)
    decided_session_id: Mapped[str | None] = mapped_column(String(36))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(String(36))


INVITATION_PENDING, INVITATION_ACCEPTED, INVITATION_REVOKED = "PENDING", "ACCEPTED", "REVOKED"


class Invitation(Base):
    """An organisation's invitation of a new person (migration 0024; ZA-IAM-001 WF-IAM-01 "Invite/link identity",
    TenantMembership source "invite"; app/invitations.py). An Organisation Admin or a security administrator invites
    someone by email, optionally with the role assignments they would grant (``roles``: role, scope, validity), each of
    which the inviter must be able to grant under app/iam.py ASSIGNABILITY. Nothing here confers access: the account is
    created, and the roles granted, only when the invitee accepts with the emailed single-use link, and only those roles
    the inviter can still grant then. A separate workflow from the Super Admin's Organisation Admin appointment
    (org_admin_appointment), which it never uses.

    Only the SHA-256 of the current link is held (``token_hash``); a resend replaces it, so every earlier link stops
    working. Expiry is ``expires_at`` (EXPIRED is derived, never stored). One PENDING invitation per address per
    organisation (partial unique index). Organisation-scoped (tenant_isolation); the public link lookup reads it under the
    signed ``auth`` capability (policy invitation_lookup, SELECT only)."""
    __tablename__ = "org_invitation"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'ACCEPTED', 'REVOKED')", name="ck_org_invitation_status"),
        CheckConstraint("principal_type IN ('HUMAN')", name="ck_org_invitation_principal_type"),
        CheckConstraint("(status = 'ACCEPTED') = (accepted_at IS NOT NULL AND accepted_actor_id IS NOT NULL)",
                        name="ck_org_invitation_accepted"),
        CheckConstraint("(status = 'REVOKED') = (revoked_at IS NOT NULL AND revoked_by IS NOT NULL)",
                        name="ck_org_invitation_revoked"),
        CheckConstraint("expires_at > created_at", name="ck_org_invitation_expiry"),
    )
    invitation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("org_tenant.tenant_id"), index=True)
    email: Mapped[str] = mapped_column(String(200))  # trimmed and lower-cased by the API
    display_name: Mapped[str] = mapped_column(String(120))
    principal_type: Mapped[str] = mapped_column(String(32), default="HUMAN")
    roles: Mapped[list] = mapped_column(JSON, default=list)  # [{role_code, scope_type, scope_id, valid_from, valid_to}]
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default=INVITATION_PENDING)
    invited_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    send_count: Mapped[int] = mapped_column(Integer, default=1)
    last_sent_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    last_sent_by: Mapped[str] = mapped_column(String(36))
    accepted_at: Mapped[datetime | None] = mapped_column(TS)
    accepted_actor_id: Mapped[str | None] = mapped_column(String(36))
    revoked_at: Mapped[datetime | None] = mapped_column(TS)
    revoked_by: Mapped[str | None] = mapped_column(String(36))
    revoke_reason: Mapped[str | None] = mapped_column(Text)


class AuthCredential(Base):
    """Interactive sign-in credential (scrypt). Only HUMAN / EXTERNAL_AUDITOR actors hold one;
    agents and services authenticate with workload identity, never passwords."""
    __tablename__ = "auth_credential"
    actor_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(TS)
    must_change: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class AuthSession(Base):
    """Server-side session record so logout / revocation is effective before token expiry.
    Holds only the SHA-256 of the bearer token (migration 0006); the token itself is never stored."""
    __tablename__ = "auth_session"
    session_id: Mapped[str] = _id()
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    revoked_at: Mapped[datetime | None] = mapped_column(TS)
    user_agent: Mapped[str | None] = mapped_column(String(300))
    # SA5 BE-01 / SA1 BE-07 (migration 0016): when this session passed a WebAuthn step-up (ZA-IAM-001 IAM-REQ-006). A
    # step-up always starts a new session (§03: new session ID after step-up), so it is set only when the row is created.
    step_up_at: Mapped[datetime | None] = mapped_column(TS)


# ---------------------------------------------------------------- WebAuthn step-up (SA1 BE-07 minimal slice; 0016)
WEBAUTHN_PURPOSES = ("REGISTER", "STEP_UP")


class AuthWebauthnCredential(Base):
    """A platform principal's WebAuthn authenticator (security key or passkey), used for privileged step-up
    (ZA-IAM-001 IAM-REQ-006, IAM-ADR-05). Only the public key is held; the private key never leaves the authenticator.
    An identity table: reachable only under the signed `auth` capability (migration 0016, as 0007 for auth_session)."""
    __tablename__ = "auth_webauthn_credential"
    id: Mapped[str] = _id()
    credential_id: Mapped[str] = mapped_column(String(1400), unique=True, index=True)  # base64url, as issued
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)  # COSE_Key
    sign_count: Mapped[int] = mapped_column(BigInteger, default=0)
    label: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(TS)
    # Set by the key-revocation and recovery routes (app/step_up.py, migration 0017); never cleared.
    revoked_at: Mapped[datetime | None] = mapped_column(TS)


class AuthWebauthnChallenge(Base):
    """A single-use WebAuthn challenge, bound to the principal and the session that asked for it, with a short life.
    ADD_KEY, REVOKE_KEY and APPROVE_RECOVERY challenges authorise one operation with an enrolled key; ``subject_id``
    names what that operation acts on (migration 0017). PLATFORM_ACTION challenges (migration 0020) authorise one
    platform write: ``action`` names the operation (app/security.py STEP_UP_ACTIONS) and ``subject_id`` its target, and
    the answer is consumed in the same transaction as that write (app/step_up.py consume_action_proof)."""
    __tablename__ = "auth_webauthn_challenge"
    __table_args__ = (
        CheckConstraint("purpose IN ('REGISTER', 'STEP_UP', 'ADD_KEY', 'REVOKE_KEY', 'APPROVE_RECOVERY', "
                        "'PLATFORM_ACTION')", name="ck_auth_webauthn_challenge_purpose"),
        CheckConstraint("(purpose = 'PLATFORM_ACTION') = (action IS NOT NULL)", name="ck_auth_webauthn_challenge_action"),
    )
    challenge_id: Mapped[str] = _id()
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    session_id: Mapped[str] = mapped_column(String(36))
    purpose: Mapped[str] = mapped_column(String(16))
    challenge: Mapped[str] = mapped_column(String(128))  # base64url
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    used_at: Mapped[datetime | None] = mapped_column(TS)
    subject_id: Mapped[str | None] = mapped_column(String(36))
    action: Mapped[str | None] = mapped_column(String(64))


class AuthEnrolmentCode(Base):
    """A single-use code that authorises enrolling a security key without one already enrolled (BE-01 F1, migration
    0017): FIRST_KEY codes come from the operator command (app/enrolment.py), RECOVERY codes from an independent
    approver (or, in an emergency, the operator command under dual control). Only the SHA-256 of the code is held."""
    __tablename__ = "auth_enrolment_code"
    __table_args__ = (
        CheckConstraint("purpose IN ('FIRST_KEY', 'RECOVERY')", name="ck_auth_enrolment_code_purpose"),
        CheckConstraint("expires_at > created_at", name="ck_auth_enrolment_code_expiry"),
        CheckConstraint("(used_at IS NULL) = (used_session_id IS NULL AND used_credential_id IS NULL)",
                        name="ck_auth_enrolment_code_use"),
    )
    code_id: Mapped[str] = _id()
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    purpose: Mapped[str] = mapped_column(String(16))
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    issued_by: Mapped[str] = mapped_column(String(300))
    issuer_actor_id: Mapped[str | None] = mapped_column(String(36))
    request_id: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    used_at: Mapped[datetime | None] = mapped_column(TS)
    used_session_id: Mapped[str | None] = mapped_column(String(36))
    used_credential_id: Mapped[str | None] = mapped_column(String(36))
    revoked_at: Mapped[datetime | None] = mapped_column(TS)


class AuthRecoveryRequest(Base):
    """A platform principal's request to replace lost security keys, and the independent decision on it (BE-01 F1,
    migration 0017). The decider can never be the requester (ZA-IAM-001 §18)."""
    __tablename__ = "auth_recovery_request"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_auth_recovery_request_status"),
        CheckConstraint("(status = 'PENDING') = (decided_at IS NULL)", name="ck_auth_recovery_request_decided"),
        CheckConstraint("decided_by IS NULL OR decided_by <> actor_id", name="ck_auth_recovery_request_independent"),
        CheckConstraint("expires_at > created_at", name="ck_auth_recovery_request_expiry"),
    )
    request_id: Mapped[str] = _id()
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    session_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    decided_by: Mapped[str | None] = mapped_column(String(36))
    decided_at: Mapped[datetime | None] = mapped_column(TS)
    decided_session_id: Mapped[str | None] = mapped_column(String(36))
    decision_reason: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- self-registration and federated sign-in (0018)
# Identity tables, like auth_session: reachable only under the signed `auth` capability (FORCE RLS, migration 0018).
AUTH_TOKEN_PURPOSES = ("VERIFY_EMAIL", "ONBOARDING", "RESET_PASSWORD", "ADMIN_ENROLMENT")
FEDERATION_OUTCOMES = ("SIGNED_IN", "ONBOARDING", "VERIFY_EMAIL", "LINK_REQUIRED", "REFUSED")


class AuthRegistration(Base):
    """A self-service registration before it becomes an account (app/registration.py). It holds what the registrant
    gave and how they authenticate (a password hash, or a federated identity: issuer + subject), until the email is
    verified and onboarding creates the organisation, the account and its Organisation Admin role. Nothing here confers
    any access: there is no actor, session or role until ``completed_at``. One registration per email address."""
    __tablename__ = "auth_registration"
    __table_args__ = (
        CheckConstraint("(completed_at IS NULL) = (actor_id IS NULL)", name="ck_auth_registration_completion"),
        CheckConstraint("password_hash IS NOT NULL OR identity_subject IS NOT NULL", name="ck_auth_registration_method"),
        CheckConstraint("(identity_issuer IS NULL) = (identity_subject IS NULL)", name="ck_auth_registration_identity"),
        UniqueConstraint("identity_issuer", "identity_subject", name="uq_auth_registration_identity"),
    )
    registration_id: Mapped[str] = _id()
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)  # trimmed and lower-cased by the API
    display_name: Mapped[str] = mapped_column(String(120))
    company_name: Mapped[str | None] = mapped_column(String(200))
    job_title: Mapped[str | None] = mapped_column(String(120))
    password_hash: Mapped[str | None] = mapped_column(String(300))
    provider: Mapped[str | None] = mapped_column(String(32))
    identity_issuer: Mapped[str | None] = mapped_column(String(300))
    identity_subject: Mapped[str | None] = mapped_column(String(255))
    terms_version: Mapped[str | None] = mapped_column(String(64))
    terms_accepted_at: Mapped[datetime | None] = mapped_column(TS)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    email_verified_at: Mapped[datetime | None] = mapped_column(TS)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(TS)
    completed_at: Mapped[datetime | None] = mapped_column(TS)
    actor_id: Mapped[str | None] = mapped_column(String(36))
    # Migration 0019: the organisation details the registrant gave (app/registration.py OrganisationDetails), held until
    # the email is verified and the organisation is created; and the Privacy Policy acceptance, apart from the Terms.
    organisation: Mapped[dict | None] = mapped_column(JSON)
    privacy_accepted_at: Mapped[datetime | None] = mapped_column(TS)


class AuthToken(Base):
    """A single-use, short-lived token sent by email (VERIFY_EMAIL, RESET_PASSWORD, ADMIN_ENROLMENT) or returned once to
    the person who proved who they are (ONBOARDING). Only the SHA-256 of the token is held; it names a registration or an
    account. ADMIN_ENROLMENT (migration 0020): the link an appointed Organisation Admin sets their first password with;
    the platform never sees or returns a password for them (app/routers/platform.py)."""
    __tablename__ = "auth_token"
    __table_args__ = (
        CheckConstraint("purpose IN ('VERIFY_EMAIL', 'ONBOARDING', 'RESET_PASSWORD', 'ADMIN_ENROLMENT')",
                        name="ck_auth_token_purpose"),
        CheckConstraint("(registration_id IS NULL) <> (actor_id IS NULL)", name="ck_auth_token_subject"),
        CheckConstraint("expires_at > created_at", name="ck_auth_token_expiry"),
    )
    token_id: Mapped[str] = _id()
    purpose: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    registration_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    used_at: Mapped[datetime | None] = mapped_column(TS)


class AuthIdentity(Base):
    """A federated identity (OpenID Connect issuer + subject) that signs in as an account. Keyed by issuer and subject,
    never by email (ZA-IAM-001 IAM-REQ-003/004; docs/frontend-backend-build-plan.md: no auto-linking): a link is made
    only by onboarding a registration that began with this identity, or by the account holder's password."""
    __tablename__ = "auth_identity"
    __table_args__ = (UniqueConstraint("issuer", "subject", name="uq_auth_identity_issuer_subject"),)
    identity_id: Mapped[str] = _id()
    actor_id: Mapped[str] = mapped_column(String(36), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    issuer: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(String(255))
    email_at_link: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(TS)


class AuthFederationFlow(Base):
    """One OpenID Connect sign-in attempt (authorization code + PKCE + nonce), from the start request to the hand-over
    of its outcome to the browser that started it (``binding_hash``). Short-lived; the state, handoff and link ticket
    are held as SHA-256 hashes only."""
    __tablename__ = "auth_federation_flow"
    __table_args__ = (
        CheckConstraint("outcome IS NULL OR outcome IN ('SIGNED_IN', 'ONBOARDING', 'VERIFY_EMAIL', 'LINK_REQUIRED', "
                        "'REFUSED')", name="ck_auth_federation_flow_outcome"),
        CheckConstraint("expires_at > created_at", name="ck_auth_federation_flow_expiry"),
    )
    flow_id: Mapped[str] = _id()
    provider: Mapped[str] = mapped_column(String(32))
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    binding_hash: Mapped[str] = mapped_column(String(64))
    code_verifier: Mapped[str] = mapped_column(String(128))
    nonce: Mapped[str] = mapped_column(String(64))
    next_path: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TS)
    callback_at: Mapped[datetime | None] = mapped_column(TS)
    outcome: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64))
    actor_id: Mapped[str | None] = mapped_column(String(36))
    registration_id: Mapped[str | None] = mapped_column(String(36))
    identity_issuer: Mapped[str | None] = mapped_column(String(300))
    identity_subject: Mapped[str | None] = mapped_column(String(255))
    identity_email: Mapped[str | None] = mapped_column(String(200))
    handoff_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    handoff_expires_at: Mapped[datetime | None] = mapped_column(TS)
    exchanged_at: Mapped[datetime | None] = mapped_column(TS)
    link_ticket_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    linked_at: Mapped[datetime | None] = mapped_column(TS)


# ---------------------------------------------------------------- IAM role registry (ZA-IAM-001 §02, §22; 0009)
ROLE_ASSIGNMENT_SCOPE_CHECK = (
    "(scope_type = 'PLATFORM' AND tenant_id IS NULL AND scope_id IS NULL)"
    " OR (scope_type = 'TENANT' AND tenant_id IS NOT NULL AND scope_id = tenant_id)"
    " OR (scope_type = 'LEGAL_ENTITY' AND tenant_id IS NOT NULL AND scope_id IS NOT NULL)")


class RoleAssignment(Base):
    """A principal's role at an explicit scope for a valid-time period (IAM-REQ-010). The authority source for
    authorisation (app/iam.py); ``org_actor.roles`` is only a cache. Revocation closes the row (status, valid_to and the
    revoked_* columns, the only columns a database trigger lets change); history is in RoleAssignmentEvent."""
    __tablename__ = "iam_role_assignment"
    __table_args__ = (CheckConstraint(ROLE_ASSIGNMENT_SCOPE_CHECK, name="ck_iam_role_assignment_scope"),
                      CheckConstraint("status IN ('ACTIVE', 'REVOKED')", name="ck_iam_role_assignment_status"),
                      CheckConstraint("valid_to IS NULL OR valid_to >= valid_from", name="ck_iam_role_assignment_period"))
    assignment_id: Mapped[str] = _id()
    tenant_id: Mapped[str | None] = mapped_column(String(36), index=True)  # NULL: Zoiko platform principal
    principal_id: Mapped[str] = mapped_column(String(36), index=True)
    role_code: Mapped[str] = mapped_column(String(64))
    scope_type: Mapped[str] = mapped_column(String(16))  # TENANT, LEGAL_ENTITY, PLATFORM
    scope_id: Mapped[str | None] = mapped_column(String(36))  # tenant_id, entity_id, or NULL for PLATFORM
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    source: Mapped[str] = mapped_column(String(32))  # MIGRATION, BOOTSTRAP, SEED, PLATFORM_APPOINTMENT, ADMIN, SELF_REGISTRATION
    granted_by: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(TS)
    revoked_by: Mapped[str | None] = mapped_column(String(36))
    revoke_reason: Mapped[str | None] = mapped_column(Text)
    revoked_record_seq: Mapped[int | None] = mapped_column(BigInteger)


class RoleAssignmentEvent(Base):
    """Append-only history of role assignments: who assigned or revoked what, at which scope, on whose authority and
    under which policy version (IAM-INV-09, IAM-REQ-037, IAM §21)."""
    __tablename__ = "iam_role_assignment_event"
    event_id: Mapped[str] = _id()
    tenant_id: Mapped[str | None] = mapped_column(String(36), index=True)
    assignment_id: Mapped[str] = mapped_column(String(36), index=True)
    principal_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(16))  # ASSIGNED, REVOKED
    role_code: Mapped[str] = mapped_column(String(64))
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[str | None] = mapped_column(String(36))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    source: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    authorized_by: Mapped[list] = mapped_column(JSON, default=list)  # the actor's authorising assignment IDs
    policy_version: Mapped[str] = mapped_column(String(40))
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- catalog
class ContentRelease(Base):
    __tablename__ = "catalog_content_release"
    content_release_id: Mapped[str] = _id()
    label: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="PUBLISHED")
    _codes = _controlled(status="content_lifecycle")  # GLS-REQ-001
    manifest: Mapped[dict] = mapped_column(JSON)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    signature: Mapped[str] = mapped_column(Text)
    signer_key_id: Mapped[str] = mapped_column(String(64))
    changelog: Mapped[str | None] = mapped_column(Text)
    shadow_summary: Mapped[dict | None] = mapped_column(JSON)
    released_by: Mapped[str] = mapped_column(String(36))
    published_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    cell_received_seq: Mapped[int] = mapped_column(BigInteger)
    correction_of_release_id: Mapped[str | None] = mapped_column(String(36))


class RegulatorySource(Base):
    __tablename__ = "catalog_source_record"
    source_id: Mapped[str] = _id()
    authority: Mapped[str] = mapped_column(String(200))
    jurisdiction: Mapped[str] = mapped_column(String(32))
    source_type: Mapped[str] = mapped_column(String(48))
    title: Mapped[str] = mapped_column(String(300))
    locator: Mapped[str] = mapped_column(String(500))
    fingerprint: Mapped[str] = mapped_column(String(64))
    rights_class: Mapped[str] = mapped_column(String(48))  # e.g. OFFICIAL_REUSE_PERMITTED, REFERENCE_ONLY, LICENSED
    rights_record: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_text: Mapped[str | None] = mapped_column(Text)
    publication_date: Mapped[date | None] = mapped_column(Date)
    effective_date: Mapped[date | None] = mapped_column(Date)
    lifecycle: Mapped[str] = mapped_column(String(32), default="INGESTED")
    _codes = _controlled(lifecycle="content_lifecycle")  # GLS-REQ-001
    fetched_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class Instrument(Base):
    __tablename__ = "catalog_regulatory_instrument"
    instrument_id: Mapped[str] = _id()
    identifier: Mapped[str] = mapped_column(String(120), unique=True)
    title: Mapped[str] = mapped_column(String(300))
    jurisdiction: Mapped[str] = mapped_column(String(32))
    authority: Mapped[str] = mapped_column(String(200))
    coverage_mode: Mapped[str] = mapped_column(String(32), default="ENCODED")
    _codes = _controlled(coverage_mode="coverage_mode")  # GLS-REQ-001
    regime_owner: Mapped[str | None] = mapped_column(String(120))


class RequirementVersion(Base):
    __tablename__ = "catalog_requirement_version"
    requirement_version_id: Mapped[str] = _id()
    requirement_key: Mapped[str] = mapped_column(String(120), index=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("catalog_regulatory_instrument.instrument_id"))
    source_id: Mapped[str] = mapped_column(ForeignKey("catalog_source_record.source_id"))
    title: Mapped[str] = mapped_column(String(300))
    locator: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[date] = mapped_column(Date)  # LEGAL_DATE_RANGE
    valid_to: Mapped[date | None] = mapped_column(Date)
    lifecycle: Mapped[str] = mapped_column(String(32), default="REVIEW_REQUIRED")
    _codes = _controlled(lifecycle="content_lifecycle")  # GLS-REQ-001
    origin: Mapped[str] = mapped_column(String(32), default="ZOIKO_ENCODED")
    content_release_id: Mapped[str | None] = mapped_column(String(36))
    reviewed_by: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger)


class Provision(Base):
    __tablename__ = "catalog_provision"
    provision_id: Mapped[str] = _id()
    requirement_version_id: Mapped[str] = mapped_column(ForeignKey("catalog_requirement_version.requirement_version_id"))
    locator: Mapped[str] = mapped_column(String(200))
    duty_bearer: Mapped[str] = mapped_column(String(64))
    modality: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(120))
    regulated_object: Mapped[str] = mapped_column(String(200))
    timing: Mapped[str | None] = mapped_column(String(120))
    normalized_meaning: Mapped[str] = mapped_column(Text)
    evidence_expectation: Mapped[str | None] = mapped_column(Text)
    semantic_origin: Mapped[str] = mapped_column(String(32), default="ZOIKO_ENCODED")
    lifecycle: Mapped[str] = mapped_column(String(32), default="REVIEW_REQUIRED")
    _codes = _controlled(lifecycle="content_lifecycle")  # GLS-REQ-001


class ObligationDefinition(Base):
    __tablename__ = "catalog_obligation_definition"
    obligation_definition_id: Mapped[str] = _id()
    key: Mapped[str] = mapped_column(String(120), unique=True)
    title: Mapped[str] = mapped_column(String(300))
    instrument_id: Mapped[str] = mapped_column(ForeignKey("catalog_regulatory_instrument.instrument_id"))
    provision_ids: Mapped[list] = mapped_column(JSON, default=list)
    subject_type: Mapped[str] = mapped_column(String(40))
    coverage_mode: Mapped[str] = mapped_column(String(32), default="ENCODED")
    _codes = _controlled(coverage_mode="coverage_mode")  # GLS-REQ-001
    schedule_kind: Mapped[str] = mapped_column(String(32), default="CONTINUOUS")  # CONTINUOUS, RECURRING, EVENT_TRIGGERED
    recurrence_days: Mapped[int | None] = mapped_column(Integer)
    material: Mapped[bool] = mapped_column(Boolean, default=True)
    satisfaction_template: Mapped[dict | None] = mapped_column(JSON)  # expression over control definition keys


class FactDefinition(Base):
    __tablename__ = "catalog_fact_definition"
    fact_definition_id: Mapped[str] = _id()
    key: Mapped[str] = mapped_column(String(120), unique=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    label: Mapped[str] = mapped_column(String(200))
    data_type: Mapped[str] = mapped_column(String(48))  # BOOLEAN, ENUM, STRING, INTEGER, DECIMAL, DATE, COUNTRY, JURISDICTION, SET<..>
    enum_domain: Mapped[list | None] = mapped_column(JSON)
    subject_type: Mapped[str] = mapped_column(String(40))
    sensitivity: Mapped[str] = mapped_column(String(32), default="CUSTOMER_INTERNAL")
    allowed_provenance: Mapped[list] = mapped_column(JSON, default=lambda: ["P1_SYSTEM_DIRECT", "P2_SYSTEM_DERIVED", "P3_CUSTOMER_ATTESTED"])
    manual_attestation_policy: Mapped[str] = mapped_column(String(32), default="ALLOWED")
    expiry_days: Mapped[int | None] = mapped_column(Integer)
    conflict_policy: Mapped[str] = mapped_column(String(32), default="ERROR_TO_UNKNOWN")
    owner_role: Mapped[str] = mapped_column(String(64), default="REGULATORY_ANALYST")
    status: Mapped[str] = mapped_column(String(32), default="RELEASED")


class SetVersion(Base):
    __tablename__ = "catalog_controlled_set_version"
    set_version_id: Mapped[str] = mapped_column(String(80), primary_key=True)  # e.g. set_annex_iii@4
    set_key: Mapped[str] = mapped_column(String(80))
    element_type: Mapped[str] = mapped_column(String(48))
    members: Mapped[list] = mapped_column(JSON)
    canonical_hash: Mapped[str] = mapped_column(String(64))
    valid_from: Mapped[date] = mapped_column(Date)
    source_note: Mapped[str | None] = mapped_column(Text)


class RuleDraft(Base):
    __tablename__ = "catalog_rule_draft"
    draft_id: Mapped[str] = _id()
    obligation_definition_id: Mapped[str] = mapped_column(ForeignKey("catalog_obligation_definition.obligation_definition_id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    authoring_mode: Mapped[str] = mapped_column(String(32), default="AST")  # AST | DECISION_TABLE
    ast: Mapped[dict | None] = mapped_column(JSON)
    decision_table: Mapped[dict | None] = mapped_column(JSON)
    source_mappings: Mapped[list] = mapped_column(JSON, default=list)
    golden_vectors: Mapped[list] = mapped_column(JSON, default=list)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(32), default="DRAFT")
    change_class: Mapped[str | None] = mapped_column(String(48))
    validation_report: Mapped[dict | None] = mapped_column(JSON)
    vector_report: Mapped[dict | None] = mapped_column(JSON)
    shadow_report: Mapped[dict | None] = mapped_column(JSON)
    author_id: Mapped[str] = mapped_column(String(36))
    peer_reviewer_id: Mapped[str | None] = mapped_column(String(36))
    legal_reviewer_id: Mapped[str | None] = mapped_column(String(36))
    supersedes_rule_version_id: Mapped[str | None] = mapped_column(String(36))
    updated_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class RuleVersion(Base):
    __tablename__ = "catalog_rule_version"
    rule_version_id: Mapped[str] = _id()
    obligation_definition_id: Mapped[str] = mapped_column(ForeignKey("catalog_obligation_definition.obligation_definition_id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    coverage_mode: Mapped[str] = mapped_column(String(32), default="ENCODED")
    rule_schema_version: Mapped[str] = mapped_column(String(16))
    operator_set_version: Mapped[str] = mapped_column(String(16))
    canonical_ast: Mapped[dict] = mapped_column(JSON)
    ast_hash: Mapped[str] = mapped_column(String(64))
    required_facts: Mapped[list] = mapped_column(JSON)
    set_refs: Mapped[list] = mapped_column(JSON, default=list)
    source_mappings: Mapped[list] = mapped_column(JSON, default=list)
    golden_vectors: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="PUBLISHED")
    _codes = _controlled(status="content_lifecycle", coverage_mode="coverage_mode")  # GLS-REQ-001
    content_release_id: Mapped[str] = mapped_column(String(36))
    draft_id: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger)


class ControlDefinition(Base):
    __tablename__ = "catalog_control_definition"
    control_definition_id: Mapped[str] = _id()
    key: Mapped[str] = mapped_column(String(80), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    objective: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(64))


class FrameworkMapping(Base):
    __tablename__ = "catalog_framework_mapping"
    id: Mapped[str] = _id()
    control_definition_id: Mapped[str] = mapped_column(ForeignKey("catalog_control_definition.control_definition_id"))
    framework: Mapped[str] = mapped_column(String(64))
    reference: Mapped[str] = mapped_column(String(120))
    rights_note: Mapped[str | None] = mapped_column(String(200))


# ---------------------------------------------------------------- applicability
class FactAssertion(Base):
    """Bitemporal fact revision (OPERATIONAL_INSTANT_RANGE profile)."""
    __tablename__ = "applicability_fact_assertion_revision"
    revision_id: Mapped[str] = _id()
    lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    subject_id: Mapped[str] = mapped_column(String(36), index=True)
    fact_definition_id: Mapped[str] = mapped_column(ForeignKey("catalog_fact_definition.fact_definition_id"))
    value_type: Mapped[str] = mapped_column(String(48))
    value_boolean: Mapped[bool | None] = mapped_column(Boolean)
    value_integer: Mapped[int | None] = mapped_column(BigInteger)
    value_decimal: Mapped[str | None] = mapped_column(Numeric(38, 10).with_variant(String(64), "sqlite"))
    value_text: Mapped[str | None] = mapped_column(String(500))
    value_date: Mapped[date | None] = mapped_column(Date)
    value_set: Mapped[list | None] = mapped_column(JSON)  # only for controlled SET<T> types
    provenance_class: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str | None] = mapped_column(String(300))
    semantic_origin: Mapped[str] = mapped_column(String(32), default="CUSTOMER_FACT")
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    record_from_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    record_to_seq: Mapped[int | None] = mapped_column(BigInteger)
    record_batch_id: Mapped[str] = mapped_column(String(36))
    change_kind: Mapped[str] = mapped_column(String(40))
    change_reason: Mapped[str | None] = mapped_column(Text)
    correction_of_revision_id: Mapped[str | None] = mapped_column(String(36))
    actor_id: Mapped[str] = mapped_column(String(36))


class FactConflict(Base):
    __tablename__ = "applicability_fact_conflict"
    conflict_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    subject_id: Mapped[str] = mapped_column(String(36))
    fact_definition_id: Mapped[str] = mapped_column(String(36))
    candidate_revision_ids: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="OPEN")
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ApplicabilityEvaluation(Base):
    """Immutable evaluation (DOM-INV-02, APP-REQ-003)."""
    __tablename__ = "applicability_evaluation"
    __table_args__ = (UniqueConstraint("tenant_id", "evaluation_key"),)
    evaluation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    subject_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_definition_id: Mapped[str] = mapped_column(String(36), index=True)
    rule_version_id: Mapped[str] = mapped_column(String(36))
    effective_at: Mapped[datetime] = mapped_column(TS)
    record_cutoff_seq: Mapped[int] = mapped_column(BigInteger)
    evaluator_build: Mapped[str] = mapped_column(String(64))
    input_bundle: Mapped[dict] = mapped_column(JSON)
    input_bundle_hash: Mapped[str] = mapped_column(String(64))
    evaluation_key: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(32))
    _codes = _controlled(outcome="applicability_outcome")  # GLS-REQ-001
    trace: Mapped[dict] = mapped_column(JSON)
    missing_facts: Mapped[list] = mapped_column(JSON, default=list)
    non_material_unknowns: Mapped[list] = mapped_column(JSON, default=list)
    trigger: Mapped[str] = mapped_column(String(40))
    requested_by: Mapped[str] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ApplicabilityDetermination(Base):
    __tablename__ = "applicability_determination_revision"
    revision_id: Mapped[str] = _id()
    lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    subject_id: Mapped[str] = mapped_column(String(36))
    obligation_definition_id: Mapped[str] = mapped_column(String(36))
    evaluation_id: Mapped[str] = mapped_column(String(36))
    outcome: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32))
    _codes = _controlled(outcome="applicability_outcome", state="determination_state")  # GLS-REQ-001
    basis: Mapped[str | None] = mapped_column(Text)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    review_reason: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    record_from_seq: Mapped[int] = mapped_column(BigInteger)
    record_to_seq: Mapped[int | None] = mapped_column(BigInteger)
    actor_id: Mapped[str] = mapped_column(String(36))
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class AdoptionAttestation(Base):
    __tablename__ = "governance_attestation"
    attestation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    target_type: Mapped[str] = mapped_column(String(48))
    target_revision_id: Mapped[str] = mapped_column(String(36))
    actor_id: Mapped[str] = mapped_column(String(36))
    authority_basis: Mapped[str] = mapped_column(String(200))
    statement_version: Mapped[str] = mapped_column(String(32))
    statement: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(String(32))  # ATTESTED, DECLINED
    signed_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class DeterminationChallenge(Base):
    __tablename__ = "applicability_determination_challenge"
    challenge_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    determination_lineage_id: Mapped[str] = mapped_column(String(36))
    evaluation_id: Mapped[str] = mapped_column(String(36))
    challenge_class: Mapped[str] = mapped_column(String(40))  # FACT_WRONG, FACT_MISSING, RULE_WRONG, INTERPRETATION, DECLINE
    detail: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="OPEN")
    disposition: Mapped[str | None] = mapped_column(Text)
    actor_id: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class FactRequest(Base):
    __tablename__ = "applicability_fact_request"
    request_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    subject_id: Mapped[str] = mapped_column(String(36))
    fact_definition_id: Mapped[str] = mapped_column(String(36))
    reason_code: Mapped[str] = mapped_column(String(48))
    _reasons = _reason_coded("reason_code")  # GLS-REQ-008; ZA-APP-001 §06 "or other GLS-approved code"
    owner_role: Mapped[str] = mapped_column(String(64))
    due_at: Mapped[datetime] = mapped_column(TS)
    status: Mapped[str] = mapped_column(String(32), default="OPEN")
    linked_evaluation_ids: Mapped[list] = mapped_column(JSON, default=list)
    resolution: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- assurance
class ObligationInstance(Base):
    __tablename__ = "assurance_obligation_instance_revision"
    revision_id: Mapped[str] = _id()
    lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    subject_id: Mapped[str] = mapped_column(String(36))
    obligation_definition_id: Mapped[str] = mapped_column(String(36))
    determination_revision_id: Mapped[str] = mapped_column(String(36))
    attestation_id: Mapped[str] = mapped_column(String(36))
    owner_actor_id: Mapped[str | None] = mapped_column(String(36))
    lifecycle: Mapped[str] = mapped_column(String(32), default="ADOPTED")
    _codes = _controlled(lifecycle="obligation_lifecycle")  # GLS-REQ-001
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    record_from_seq: Mapped[int] = mapped_column(BigInteger)
    record_to_seq: Mapped[int | None] = mapped_column(BigInteger)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class SatisfactionExpressionVersion(Base):
    __tablename__ = "assurance_satisfaction_expression_version"
    expression_version_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    version: Mapped[int] = mapped_column(Integer)
    ast: Mapped[dict] = mapped_column(JSON)
    ast_hash: Mapped[str] = mapped_column(String(64))
    rationale: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class ObligationOccurrence(Base):
    __tablename__ = "assurance_obligation_occurrence"
    occurrence_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    window_from: Mapped[datetime] = mapped_column(TS)
    due_at: Mapped[datetime] = mapped_column(TS)
    fulfilled_at: Mapped[datetime | None] = mapped_column(TS)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    disputed: Mapped[bool] = mapped_column(Boolean, default=False)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class ObligationOccurrenceEvent(Base):
    __tablename__ = "assurance_obligation_occurrence_event"
    event_id: Mapped[str] = _id()
    occurrence_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # SCHEDULED, FULFILLED, DISPUTED, BASELINE
    actor_id: Mapped[str] = mapped_column(String(36))
    window_from: Mapped[datetime] = mapped_column(TS)
    due_at: Mapped[datetime] = mapped_column(TS)
    fulfilled_at: Mapped[datetime | None] = mapped_column(TS)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    is_late: Mapped[bool] = mapped_column(Boolean, default=False)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ControlImplementation(Base):
    __tablename__ = "assurance_control_implementation_revision"
    __table_args__ = (UniqueConstraint("tenant_id", "control_definition_id", "subject_id", "variant"),)  # INV-08
    control_implementation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    subject_id: Mapped[str] = mapped_column(String(36))
    control_definition_id: Mapped[str] = mapped_column(ForeignKey("catalog_control_definition.control_definition_id"))
    variant: Mapped[str] = mapped_column(String(64), default="default")
    owner_actor_id: Mapped[str | None] = mapped_column(String(36))
    method: Mapped[str] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class ControlTestPolicy(Base):
    __tablename__ = "assurance_control_test_policy_version"
    policy_version_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    control_implementation_id: Mapped[str] = mapped_column(String(36), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    aggregation_mode: Mapped[str] = mapped_column(String(40), default="ALL_REQUIRED")
    k_threshold: Mapped[int | None] = mapped_column(Integer)
    automation_requirement: Mapped[str] = mapped_column(String(16), default="PREFERRED")  # NONE/PREFERRED/REQUIRED
    evidence_validity_days: Mapped[int] = mapped_column(Integer, default=90)
    status: Mapped[str] = mapped_column(String(32), default="RELEASED")
    record_seq: Mapped[int] = mapped_column(BigInteger)


class TestDefinition(Base):
    __tablename__ = "assurance_test_definition_version"
    __test__ = False
    test_definition_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    policy_version_id: Mapped[str] = mapped_column(String(36), index=True)
    name: Mapped[str] = mapped_column(String(200))
    source_class: Mapped[str] = mapped_column(String(48))  # CONNECTOR, EXTERNAL_GRC, MANUAL, NATIVE
    cadence_days: Mapped[int] = mapped_column(Integer, default=30)
    required: Mapped[bool] = mapped_column(Boolean, default=True)
    primary: Mapped[bool] = mapped_column(Boolean, default=False)
    degrades_on_fail: Mapped[bool] = mapped_column(Boolean, default=False)
    ipe_required: Mapped[bool] = mapped_column(Boolean, default=False)
    criterion: Mapped[dict | None] = mapped_column(JSON)  # {"quantifier":"ALL","field":"mfa_enabled","op":"EQ","value":true}


class TestRun(Base):
    __tablename__ = "assurance_test_run"
    __test__ = False
    test_run_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    test_definition_id: Mapped[str] = mapped_column(String(36), index=True)
    occurred_at: Mapped[datetime] = mapped_column(TS)
    window_from: Mapped[datetime] = mapped_column(TS)
    window_to: Mapped[datetime] = mapped_column(TS)
    result: Mapped[str] = mapped_column(String(16))
    _codes = _controlled(result="test_result")  # GLS-REQ-001
    source_system: Mapped[str] = mapped_column(String(80))
    external_status: Mapped[str | None] = mapped_column(String(64))  # vendor "PASS" kept as input only
    source_run_id: Mapped[str | None] = mapped_column(String(36))
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    detail: Mapped[str | None] = mapped_column(Text)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class Compensation(Base):
    __tablename__ = "assurance_compensation_revision"
    compensation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_lineage_id: Mapped[str] = mapped_column(String(36))
    primary_control_key: Mapped[str] = mapped_column(String(80))
    compensating_expression: Mapped[dict] = mapped_column(JSON)
    equivalence_rationale: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="PENDING_APPROVAL")
    approved_by: Mapped[str | None] = mapped_column(String(36))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class CompensationEvent(Base):
    __tablename__ = "assurance_compensation_event"
    event_id: Mapped[str] = _id()
    compensation_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # SUBMITTED, APPROVED, REJECTED, REVOKED, BASELINE
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    obligation_lineage_id: Mapped[str] = mapped_column(String(36))
    primary_control_key: Mapped[str] = mapped_column(String(80))
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ControlEvaluation(Base):
    """Immutable derived control state (DAT-REQ-011)."""
    __tablename__ = "assurance_control_evaluation"
    evaluation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    control_implementation_id: Mapped[str] = mapped_column(String(36), index=True)
    policy_version_id: Mapped[str] = mapped_column(String(36))
    window_from: Mapped[datetime] = mapped_column(TS)
    window_to: Mapped[datetime] = mapped_column(TS)
    record_cutoff_seq: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(32))
    _codes = _controlled(state="control_operating_state")  # GLS-REQ-001
    reason_codes: Mapped[list] = mapped_column(JSON)
    inputs: Mapped[dict] = mapped_column(JSON)
    precedence_rule: Mapped[str] = mapped_column(String(64))
    evaluator_version: Mapped[str] = mapped_column(String(64))
    dependency_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class AssuranceSnapshot(Base):
    __tablename__ = "assurance_snapshot"
    snapshot_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(36))
    obligation_lineage_id: Mapped[str] = mapped_column(String(36), index=True)
    obligation_revision_id: Mapped[str] = mapped_column(String(36))
    period_from: Mapped[datetime] = mapped_column(TS)
    period_to: Mapped[datetime] = mapped_column(TS)
    record_cutoff_seq: Mapped[int] = mapped_column(BigInteger)
    perspective: Mapped[str] = mapped_column(String(32))
    expression_version_id: Mapped[str] = mapped_column(String(36))
    rollup_engine_version: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32))
    lifecycle: Mapped[str] = mapped_column(String(40), default="FROZEN")
    segments: Mapped[list] = mapped_column(JSON)
    dependency_manifest: Mapped[dict] = mapped_column(JSON)
    dependency_digest: Mapped[str] = mapped_column(String(64))
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    exception_treatments: Mapped[list] = mapped_column(JSON, default=list)
    reason_codes: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ExceptionRecord(Base):
    __tablename__ = "assurance_exception_revision"
    exception_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    target_type: Mapped[str] = mapped_column(String(32))  # OBLIGATION, CONTROL
    target_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(32), default="DRAFT")
    _codes = _controlled(state="exception_workflow")  # GLS-REQ-001
    requested_by: Mapped[str] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class ExceptionEvent(Base):
    __tablename__ = "assurance_exception_event"
    event_id: Mapped[str] = _id()
    exception_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # REQUESTED, APPROVED, REJECTED, REVOKED, BASELINE
    from_state: Mapped[str | None] = mapped_column(String(32))
    to_state: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(36))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class RiskAcceptance(Base):
    __tablename__ = "governance_risk_acceptance_revision"
    risk_acceptance_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    scope_ref: Mapped[str] = mapped_column(String(200))
    residual_risk_statement: Mapped[str] = mapped_column(Text)
    approver_id: Mapped[str] = mapped_column(String(36))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)


class Issue(Base):
    __tablename__ = "assurance_issue"
    issue_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(300))
    issue_type: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(16), default="MEDIUM")
    priority: Mapped[str] = mapped_column(String(8), default="P2")
    state: Mapped[str] = mapped_column(String(32), default="OPEN")
    _codes = _controlled(state="issue_workflow")  # GLS-REQ-001
    source_ref_type: Mapped[str] = mapped_column(String(48))
    source_ref_id: Mapped[str] = mapped_column(String(36))
    owner_actor_id: Mapped[str | None] = mapped_column(String(36))
    due_at: Mapped[datetime | None] = mapped_column(TS)
    dedupe_key: Mapped[str] = mapped_column(String(200), index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class IssueEvent(Base):
    __tablename__ = "assurance_issue_event"
    event_id: Mapped[str] = _id()
    issue_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # CREATED, TRANSITIONED, ASSIGNED, RESOLVED, CANCELLED, BASELINE
    from_state: Mapped[str | None] = mapped_column(String(32))
    to_state: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    owner_actor_id: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- evidence
class EvidenceArtifact(Base):
    __tablename__ = "evidence_artifact"
    __table_args__ = (UniqueConstraint("tenant_id", "capture_key"),)
    evidence_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str] = mapped_column(String(36))
    home_cell: Mapped[str] = mapped_column(String(64))
    capture_key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(300))
    origin_class: Mapped[str] = mapped_column(String(32))  # SYSTEM_DIRECT, SYSTEM_DERIVED, HUMAN_UPLOAD, ATTESTATION, GENERATED_DOCUMENT, EXTERNAL_IMPORT
    acquisition_method: Mapped[str] = mapped_column(String(32))
    provenance_class: Mapped[str] = mapped_column(String(32))
    source_system: Mapped[str | None] = mapped_column(String(120))
    source_run_id: Mapped[str | None] = mapped_column(String(36))
    coverage_from: Mapped[datetime] = mapped_column(TS)
    coverage_to: Mapped[datetime] = mapped_column(TS)
    source_observed_at: Mapped[datetime | None] = mapped_column(TS)
    captured_at: Mapped[datetime] = mapped_column(TS)
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    valid_until: Mapped[datetime] = mapped_column(TS)
    ledger_seq: Mapped[int] = mapped_column(BigInteger)
    data_classification: Mapped[str] = mapped_column(String(32))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    plaintext_hmac: Mapped[str] = mapped_column(String(64))
    fingerprint_key_version: Mapped[str] = mapped_column(String(32))
    ciphertext_digest: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str | None] = mapped_column(String(80))
    wrapped_dek: Mapped[bytes | None] = mapped_column(LargeBinary)
    encryption_profile: Mapped[str] = mapped_column(String(48), default="AES-256-GCM/envelope-v1")
    source_checksum: Mapped[str | None] = mapped_column(String(128))
    record_seq: Mapped[int] = mapped_column(BigInteger)
    uploader_id: Mapped[str] = mapped_column(String(36))
    review_status: Mapped[str | None] = mapped_column(String(32))


class TenantLedgerHead(Base):
    __tablename__ = "evidence_tenant_ledger_head"
    tenant_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    current_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    current_event_hash: Mapped[str] = mapped_column(String(64))
    last_checkpointed_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_checkpointed_hash: Mapped[str | None] = mapped_column(String(64))
    last_verified_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class EvidenceLedgerEvent(Base):
    __tablename__ = "evidence_ledger_event"
    __table_args__ = (UniqueConstraint("tenant_id", "ledger_seq"), UniqueConstraint("tenant_id", "event_hash"))
    event_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    ledger_seq: Mapped[int] = mapped_column(BigInteger)
    evidence_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(40))
    previous_event_hash: Mapped[str] = mapped_column(String(64))
    event_hash: Mapped[str] = mapped_column(String(64))
    canonical_event_body: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    record_batch_id: Mapped[str] = mapped_column(String(36))
    recorded_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class LedgerCheckpoint(Base):
    __tablename__ = "evidence_ledger_checkpoint"
    checkpoint_id: Mapped[str] = _id()
    cell_id: Mapped[str] = mapped_column(String(64))
    window_start: Mapped[datetime] = mapped_column(TS)
    window_end: Mapped[datetime] = mapped_column(TS)
    leaf_count: Mapped[int] = mapped_column(Integer)
    leaves: Mapped[list] = mapped_column(JSON)  # [{tenant_id, head_seq, head_hash, leaf}]
    merkle_algorithm: Mapped[str] = mapped_column(String(64))
    merkle_root: Mapped[str] = mapped_column(String(64))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    cell_signature: Mapped[str] = mapped_column(Text)
    signer_key_id: Mapped[str] = mapped_column(String(64))
    tsa_status: Mapped[str] = mapped_column(String(32))
    tsa_note: Mapped[str | None] = mapped_column(Text)
    worm_object_ref: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class EvidenceBinding(Base):
    __tablename__ = "evidence_binding_revision"
    binding_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    evidence_id: Mapped[str] = mapped_column(String(36), index=True)
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String(36))
    rationale: Mapped[str | None] = mapped_column(Text)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class EvidenceConflict(Base):
    __tablename__ = "evidence_conflict"
    conflict_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    member_evidence_ids: Mapped[list] = mapped_column(JSON)
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="OPEN")
    disposition: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class EvidenceConflictEvent(Base):
    __tablename__ = "evidence_conflict_event"
    event_id: Mapped[str] = _id()
    conflict_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # OPENED, RESOLVED, BASELINE
    status: Mapped[str] = mapped_column(String(32))      # OPEN, RESOLVED
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    member_evidence_ids: Mapped[list] = mapped_column(JSON)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class LegalHold(Base):
    __tablename__ = "evidence_legal_hold_revision"
    hold_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    evidence_id: Mapped[str] = mapped_column(String(36), index=True)
    authority: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    placed_by: Mapped[str] = mapped_column(String(36))
    placed_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    released_at: Mapped[datetime | None] = mapped_column(TS)


class LegalHoldEvent(Base):
    __tablename__ = "evidence_legal_hold_event"
    event_id: Mapped[str] = _id()
    hold_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    evidence_id: Mapped[str] = mapped_column(String(36), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # HOLD_PLACED, HOLD_RELEASED, BASELINE
    status: Mapped[str] = mapped_column(String(32))      # ACTIVE, RELEASED
    authority: Mapped[str] = mapped_column(String(200))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class EvidencePackage(Base):
    __tablename__ = "evidence_package"
    package_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str] = mapped_column(String(36))
    period_from: Mapped[datetime] = mapped_column(TS)
    period_to: Mapped[datetime] = mapped_column(TS)
    record_cutoff_seq: Mapped[int] = mapped_column(BigInteger)
    scope: Mapped[dict] = mapped_column(JSON)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    signer_key_id: Mapped[str] = mapped_column(String(64))
    file_ref: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(32), default="SIGNED")
    verification_report: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- integration / IPE
class ConnectorDefinition(Base):
    __tablename__ = "integration_connector_definition"
    connector_id: Mapped[str] = _id()
    key: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    provider: Mapped[str] = mapped_column(String(120))
    source_class: Mapped[str] = mapped_column(String(48))
    build_version: Mapped[str] = mapped_column(String(32))
    release_availability: Mapped[str] = mapped_column(String(32), default="PRIVATE_BETA")
    certification: Mapped[str] = mapped_column(String(32), default="UNASSESSED")
    delivery_model: Mapped[str] = mapped_column(String(32), default="STANDARD")
    runtime_health: Mapped[str] = mapped_column(String(32), default="HEALTHY")
    supported_objects: Mapped[list] = mapped_column(JSON, default=list)
    certification_matrix: Mapped[dict] = mapped_column(JSON, default=dict)
    known_limitations: Mapped[list] = mapped_column(JSON, default=list)


CERT_EVENT_SUBJECT_CHECK = (
    "(subject_type = 'CONNECTOR_DEFINITION' AND subject_id IS NULL AND from_runtime_health IS NOT NULL "
    "AND to_runtime_health IS NOT NULL) OR (subject_type IN ('EXTRACTION_CONTRACT_VERSION', 'MAPPING_CONTRACT_VERSION') "
    "AND subject_id IS NOT NULL AND from_runtime_health IS NULL AND to_runtime_health IS NULL)")


class ConnectorCertificationEvent(Base):
    """Append-only history of the global certification registry (Stage 3c; migration 0012). One row per effective change
    of certification and/or runtime health, kept as separate dimensions (GLS-REQ-017). No tenant: the registry is global;
    the database lets only a verified platform principal write it (docs/connector-certification-history-design.md)."""
    __tablename__ = "integration_connector_certification_event"
    __table_args__ = (CheckConstraint(CERT_EVENT_SUBJECT_CHECK, name="ck_connector_certification_event_subject"),)
    event_id: Mapped[str] = _id()
    connector_id: Mapped[str] = mapped_column(String(36), index=True)
    # Migration 0013 (D2): the certified subject. CONNECTOR_DEFINITION (the registry row; subject_id NULL) or an exact
    # contract version; runtime health exists only for the connector itself (ZA-GLS-001 §07).
    subject_type: Mapped[str] = mapped_column(String(32), default="CONNECTOR_DEFINITION", server_default="CONNECTOR_DEFINITION")
    subject_id: Mapped[str | None] = mapped_column(String(36))
    build_version: Mapped[str] = mapped_column(String(32))
    from_certification: Mapped[str] = mapped_column(String(32))
    to_certification: Mapped[str] = mapped_column(String(32))
    from_runtime_health: Mapped[str | None] = mapped_column(String(32))
    to_runtime_health: Mapped[str | None] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    prior_event_id: Mapped[str | None] = mapped_column(String(36))
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class ConnectorInstallation(Base):
    __tablename__ = "integration_connector_installation_revision"
    installation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str] = mapped_column(String(36))
    connector_id: Mapped[str] = mapped_column(String(36))
    granted_scopes: Mapped[list] = mapped_column(JSON)
    credential_ref: Mapped[str] = mapped_column(String(120))  # vault reference only, never secret bytes
    schedule_days: Mapped[int] = mapped_column(Integer, default=1)
    last_run_at: Mapped[datetime | None] = mapped_column(TS)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")


# Migration 0013 (D2): a contract version is an immutable, uniquely identified certification subject (ZA-IPE-001 §04/§11,
# IPE-REQ-028/029). Only `status` (its ZA-GLS-001 certification code) changes, through app/engines/connectors.py.
CONTRACT_CERTIFICATION_CHECK = "status IN ('UNASSESSED', 'CERTIFIED', 'SUSPENDED', 'REVOKED')"


class ExtractionContractVersion(Base):
    __tablename__ = "integration_extraction_contract_version"
    __table_args__ = (UniqueConstraint("connector_id", "version", name="uq_extraction_contract_connector_version"),
                      CheckConstraint(CONTRACT_CERTIFICATION_CHECK, name="ck_extraction_contract_certification"))
    extraction_contract_version_id: Mapped[str] = _id()
    connector_id: Mapped[str] = mapped_column(ForeignKey("integration_connector_definition.connector_id",
                                                         name="fk_extraction_contract_connector"))
    version: Mapped[int] = mapped_column(Integer)
    source_object: Mapped[str] = mapped_column(String(120))
    endpoint_id: Mapped[str] = mapped_column(String(200))
    query_template: Mapped[str] = mapped_column(Text)
    record_identity: Mapped[str] = mapped_column(String(80))
    required_scopes: Mapped[list] = mapped_column(JSON)
    ordering: Mapped[str] = mapped_column(String(80))
    consistency_strategy: Mapped[str] = mapped_column(String(40))
    pagination_method: Mapped[str] = mapped_column(String(80))
    population_proof_methods: Mapped[list] = mapped_column(JSON)
    known_limitations: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="CERTIFIED")


class MappingContractVersion(Base):
    __tablename__ = "integration_mapping_contract_version"
    __table_args__ = (UniqueConstraint("connector_id", "version", name="uq_mapping_contract_connector_version"),
                      CheckConstraint(CONTRACT_CERTIFICATION_CHECK, name="ck_mapping_contract_certification"))
    mapping_contract_version_id: Mapped[str] = _id()
    connector_id: Mapped[str] = mapped_column(ForeignKey("integration_connector_definition.connector_id",
                                                         name="fk_mapping_contract_connector"))
    version: Mapped[int] = mapped_column(Integer)
    source_schema_fingerprint: Mapped[str] = mapped_column(String(64))
    source_fields: Mapped[list] = mapped_column(JSON)
    field_mappings: Mapped[list] = mapped_column(JSON)  # [{source, target, type, transform, enum_map?}]
    relied_upon_fields: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="CERTIFIED")


class IPEPolicyVersion(Base):
    __tablename__ = "evidence_ipe_policy_version"
    ipe_policy_version_id: Mapped[str] = _id()
    name: Mapped[str] = mapped_column(String(200))
    purpose: Mapped[str] = mapped_column(Text)
    completeness_required: Mapped[bool] = mapped_column(Boolean, default=True)
    required_completeness_checks: Mapped[list] = mapped_column(JSON)
    accuracy_required: Mapped[bool] = mapped_column(Boolean, default=True)
    required_accuracy_checks: Mapped[list] = mapped_column(JSON)
    allowed_exclusions: Mapped[list] = mapped_column(JSON, default=list)
    allow_partial: Mapped[bool] = mapped_column(Boolean, default=False)


class SourceRun(Base):
    __tablename__ = "evidence_source_run"
    source_run_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    entity_id: Mapped[str] = mapped_column(String(36))
    installation_id: Mapped[str] = mapped_column(String(36))
    connector_build: Mapped[str] = mapped_column(String(32))
    # IPE-REQ-002: exact contract versions; migration 0013 makes the references foreign keys
    extraction_contract_version_id: Mapped[str] = mapped_column(ForeignKey(
        "integration_extraction_contract_version.extraction_contract_version_id", name="fk_source_run_extraction_contract"))
    mapping_contract_version_id: Mapped[str] = mapped_column(ForeignKey(
        "integration_mapping_contract_version.mapping_contract_version_id", name="fk_source_run_mapping_contract"))
    ipe_policy_version_id: Mapped[str] = mapped_column(String(36))
    actual_scopes: Mapped[list] = mapped_column(JSON)
    request_parameters: Mapped[dict] = mapped_column(JSON)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    consistency_boundary: Mapped[dict | None] = mapped_column(JSON)
    lifecycle: Mapped[str] = mapped_column(String(32))
    run_outcome: Mapped[str] = mapped_column(String(32))
    pages: Mapped[list] = mapped_column(JSON, default=list)
    coverage_from: Mapped[datetime] = mapped_column(TS)
    coverage_to: Mapped[datetime] = mapped_column(TS)
    started_at: Mapped[datetime] = mapped_column(TS, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(TS)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    record_seq: Mapped[int] = mapped_column(BigInteger)


class PopulationManifest(Base):
    __tablename__ = "evidence_population_manifest"
    population_manifest_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    source_run_id: Mapped[str] = mapped_column(String(36), index=True)
    population_definition: Mapped[str] = mapped_column(Text)
    scope_manifest: Mapped[dict] = mapped_column(JSON)
    consistency_boundary: Mapped[dict | None] = mapped_column(JSON)
    source_reported_total: Mapped[int | None] = mapped_column(BigInteger)
    extracted_raw_count: Mapped[int] = mapped_column(BigInteger)
    unique_identity_count: Mapped[int] = mapped_column(BigInteger)
    duplicate_count: Mapped[int] = mapped_column(BigInteger)
    rejected_count: Mapped[int] = mapped_column(BigInteger)
    excluded_count: Mapped[int] = mapped_column(BigInteger)
    terminal_state: Mapped[dict] = mapped_column(JSON)
    source_checksum_refs: Mapped[list] = mapped_column(JSON, default=list)  # source-provided only
    assure_population_digest: Mapped[str] = mapped_column(String(64))  # Assure-generated, labeled separately
    assure_raw_response_digest: Mapped[str] = mapped_column(String(64))
    mapping_output_digest: Mapped[str] = mapped_column(String(64))
    digest_algorithm: Mapped[str] = mapped_column(String(64), default="SHA-256/canonical-sorted-identity-v1")
    duplicate_keys: Mapped[list] = mapped_column(JSON, default=list)
    rejected_keys: Mapped[list] = mapped_column(JSON, default=list)


class IPEEvaluation(Base):
    __tablename__ = "evidence_ipe_evaluation"
    ipe_evaluation_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    source_run_id: Mapped[str] = mapped_column(String(36), index=True)
    ipe_policy_version_id: Mapped[str] = mapped_column(String(36))
    mapping_contract_version_id: Mapped[str] = mapped_column(String(36))
    lifecycle: Mapped[str] = mapped_column(String(32), default="COMPLETED")
    completeness_result: Mapped[str] = mapped_column(String(32))
    accuracy_result: Mapped[str] = mapped_column(String(32))
    overall_result: Mapped[str] = mapped_column(String(32))
    checks: Mapped[list] = mapped_column(JSON)
    reason_codes: Mapped[list] = mapped_column(JSON)
    engine_version: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class IPEAnomaly(Base):
    __tablename__ = "evidence_ipe_anomaly"
    anomaly_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    source_run_id: Mapped[str] = mapped_column(String(36), index=True)
    ipe_evaluation_id: Mapped[str] = mapped_column(String(36))
    check_id: Mapped[str] = mapped_column(String(64))
    anomaly_class: Mapped[str] = mapped_column(String(64))
    dimension: Mapped[str] = mapped_column(String(32))
    affected_count: Mapped[int] = mapped_column(BigInteger, default=0)
    affected_keys: Mapped[list] = mapped_column(JSON, default=list)
    severity: Mapped[str] = mapped_column(String(16), default="HIGH")
    disposition_code: Mapped[str | None] = mapped_column(String(48))
    disposition_rationale: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


# ---------------------------------------------------------------- AI / agents
class AIAssetVersion(Base):
    __tablename__ = "ai_asset_version"
    version_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    asset_subject_id: Mapped[str] = mapped_column(String(36), index=True)
    asset_kind: Mapped[str] = mapped_column(String(48))
    version_label: Mapped[str] = mapped_column(String(48))
    purpose: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(120))
    model: Mapped[str] = mapped_column(String(120))
    environment: Mapped[str] = mapped_column(String(64))
    owner_actor_id: Mapped[str | None] = mapped_column(String(36))
    agbom: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class AuthorityGrant(Base):
    __tablename__ = "ai_authority_grant"
    # ZA-DOM-001 §10.2 authority vocabulary (migration 0011; DAT-REQ-039 review R039-02)
    __table_args__ = (CheckConstraint("authority_level IN ('A0', 'A1', 'A2', 'A3', 'A4')",
                                      name="ck_ai_authority_grant_level"),)
    grant_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    agent_subject_id: Mapped[str] = mapped_column(String(36), index=True)
    action_class: Mapped[str] = mapped_column(String(120))
    authority_level: Mapped[str] = mapped_column(String(8))  # A0..A4
    scope: Mapped[str] = mapped_column(String(200))
    reversibility: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(TS)
    granted_by: Mapped[str] = mapped_column(String(36))
    # A projection of ai_authority_grant_event since migration 0011: only `status` changes in place (ACTIVE ->
    # REVOKED, written by app/engines/governance.py), REVOKED is final, and no row is deleted.
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    fail_mode: Mapped[str] = mapped_column(String(16), default="FAIL_CLOSED")
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class AuthorityGrantEvent(Base):
    """Append-only history of an agent AuthorityGrant (Roadmap Stage 3c; migration 0011). IAM-INV-09: grant changes are
    versioned and auditable; ZA-IAM-001 §21: issue/revoke carry grant, action/authority, scope, expiry, grantor."""
    __tablename__ = "ai_authority_grant_event"
    event_id: Mapped[str] = _id()
    grant_id: Mapped[str] = mapped_column(String(36), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    agent_subject_id: Mapped[str] = mapped_column(String(36))
    event_type: Mapped[str] = mapped_column(String(32))  # ISSUED, REVOKED
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str] = mapped_column(String(32))
    action_class: Mapped[str] = mapped_column(String(120))
    authority_level: Mapped[str] = mapped_column(String(8))
    scope: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(TS)
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    record_seq: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


class PolicyDecisionReceipt(Base):
    __tablename__ = "ai_policy_decision_receipt"
    receipt_id: Mapped[str] = _id()
    tenant_id: Mapped[str] = mapped_column(String(36), index=True)
    agent_subject_id: Mapped[str] = mapped_column(String(36))
    action_class: Mapped[str] = mapped_column(String(120))
    scope: Mapped[str] = mapped_column(String(200))
    decision: Mapped[str] = mapped_column(String(16))
    grant_id: Mapped[str | None] = mapped_column(String(36))
    obligation_refs: Mapped[list] = mapped_column(JSON, default=list)
    request_digest: Mapped[str] = mapped_column(String(64))
    rationale: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(TS, default=utcnow)


Index("ix_fact_current", FactAssertion.tenant_id, FactAssertion.subject_id,
      FactAssertion.fact_definition_id, FactAssertion.record_to_seq)
# SA5 BE-03 (migration 0014): one account per email address, compared case-insensitively, across every organisation and
# the platform. The SA1 audit's DDL as approved on 3 December 2026: a unique index on lower(org_actor.email).
ACTOR_EMAIL_INDEX = "uq_org_actor_email_lower"
Index(ACTOR_EMAIL_INDEX, func.lower(Actor.email), unique=True)
# Migration 0024: at most one PENDING invitation per address per organisation (app/invitations.py answers 409).
INVITATION_PENDING_INDEX = "uq_org_invitation_pending_email"
Index(INVITATION_PENDING_INDEX, Invitation.tenant_id, Invitation.email, unique=True,
      postgresql_where=Invitation.status == "PENDING", sqlite_where=Invitation.status == "PENDING")
# Migration 0025 (T4.11/T4.12): read-path indexes, each measured on PostgreSQL before it was added (the revision's
# docstring gives the queries and the measurements). None is unique: revisions, retries and ties share keys.
Index("ix_obligation_instance_subject", ObligationInstance.tenant_id, ObligationInstance.subject_id)
Index("ix_source_run_installation_started", SourceRun.installation_id, SourceRun.started_at)
Index("ix_control_evaluation_digest", ControlEvaluation.tenant_id, ControlEvaluation.dependency_digest)
Index("ix_audit_event_tenant_seq", AuditEvent.tenant_id, AuditEvent.record_seq, AuditEvent.id)
Index("ix_determination_current", ApplicabilityDetermination.tenant_id, ApplicabilityDetermination.subject_id,
      ApplicabilityDetermination.obligation_definition_id, ApplicabilityDetermination.record_to_seq)
# PostgreSQL only: an organisation's own checkpoints, by the tenant its single leaf names, newest first. The expression
# is the one app/engines/evidence.py tenant_checkpoints filters on; SQLite test databases do without the index.
Index("ix_ledger_checkpoint_tenant", text("((leaves -> 0) ->> 'tenant_id')"),
      LedgerCheckpoint.created_at).ddl_if(dialect="postgresql")
