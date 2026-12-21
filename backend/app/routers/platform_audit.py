"""Super Admin: the platform administrative audit feed (T15: SA1 BE-09; security owner decision D3,
docs/T15_D3_Security_Approval.md).

GET /platform/audit-events lists, newest first, the administrative actions the platform takes on customer organisations
and on its own staff accounts, across every organisation, so that a Super Admin can review them in one place. Before
this they could be reviewed one organisation at a time only, from the latest 50 on its record (routers/platform.py
`_detail`), which is unchanged, as are the organisations' own audit routes (routers/core.py /audit, /audit-events).

Who (D3 item 1): a HUMAN principal of no organisation holding `manage_organisations` (role SUPER_ADMIN), through the
Super Admin guard (routers/platform.py SUPER_ADMIN_ONLY), on a sign-in confirmed with a security key (app/security.py
get_ctx). Everyone else is refused, and each refusal is recorded as authorization.denied (Ctx.check). No new permission.

What (D3 items 2, 6, 9: Tier 1): the events of VISIBLE below, the one application allowlist, whenever recorded, and
nothing else. ``account.deactivated``, ``account.reactivated`` and ``role.revoked``, which an organisation's own security
administration also writes (routers/iam.py), are listed only when a platform principal performed them. Platform staff
security events, content operations and connector certification (Tier 2) need a separate approval; customer business
records and an organisation's own access and sign-in events are never listed.

How a record is shown (D3 items 3, 4): the fixed projection FIELDS. The free-text ``reason`` never leaves the database,
only whether one was recorded (``reason_recorded``), so the email addresses, session, credential, challenge and
enrolment-code identifiers, request digests and other values it can hold are never returned. No organisation names:
``tenant_id`` only (the registry, GET /platform/organisations, names the organisations).

Paging (D3 item 7): ZA-API-001 §04/§11 cursor pages (app/pagination.py): 50 records by default, at most 100; one fixed
order, record_seq DESC then id DESC; the record watermark pinned on the first page; a signed cursor bound to this Super
Admin and these exact filters, which expires after an hour. Typed, allowlisted filters only; no totals, export,
free-text search or client sorting. An unknown or repeated query parameter is refused, so that no client believes it
filtered or sorted when it did not.

Recording (D3 item 5): every listing is a platform record of its own, ``platform.audit_read``, written once, with its
first page, naming the filters used and the organisation filtered by; its later pages write nothing. The watermark is
pinned before that record is written, so a listing never includes its own read (the next listing does). A refusal is
recorded only as authorization.denied, and a refused cursor or filter writes nothing.

PostgreSQL row-level security (D3 items 8, 10): the listing reads inside the signed ``platform_audit_read`` capability
(app/db.py ``capability``), never ``system_scope``. Organisation records become readable to it only through the T15
migration's two policies on platform_audit_event: ``platform_audit_read`` (permissive: an allowlisted organisation
record, inside the capability, for a verified platform principal) and ``platform_audit_read_guard`` (restrictive: inside
the capability every record read, platform records included, must be allowlisted), with a partial index on the
allowlisted events. Until that migration is applied, tenant isolation keeps every organisation record out of this
listing on PostgreSQL, which then lists platform records only: it fails closed. SQLite has no row-level security; the
same allowlist is applied here, in every query, on both.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, bindparam, func, or_, select

from .. import pagination
from ..db import CELL_ID, capability
from ..models import Actor, AuditEvent
from ..platform import audit, current_watermark, ensure_utc, utc_instants
from ..security import Ctx
from .platform import SUPER_ADMIN_ONLY

router = APIRouter(prefix="/platform")

CAPABILITY = "platform_audit_read"   # the signed database capability of this listing (D3 item 8)
READ_ACTION = "platform.audit_read"  # the record of one listing (D3 item 5)
ORGANISATION, PLATFORM = "organisation", "platform"
PAGE_DEFAULT, PAGE_MAX = 50, 100

# D3 Tier 1, the only events listed: (scope, listed only when a platform principal performed it, the object type it must
# be recorded about or None, event types). Scope "organisation": a record stored under an organisation (tenant_id set);
# "platform": a record of no organisation. A new event type is listed only through a reviewed change of this list and of
# the T15 migration's policies, which repeat it in SQL (tests/test_platform_audit_events.py holds both to D3).
VISIBLE: tuple[tuple[str, bool, str | None, tuple[str, ...]], ...] = (
    (ORGANISATION, False, None, (
        "organisation.created", "organisation.self_registered",           # creation and registration
        "organisation.updated", "organisation.status_changed",            # rename, status changes
        "organisation.approved", "organisation.rejected",                 # the registration review
        "organisation.admin_appointed", "organisation.admin_appointment_requested",  # Organisation Admin appointments
        "organisation.admin_appointment_approved", "organisation.admin_appointment_rejected",
        "organisation.admin_revoked",                                     # and revocations
        "account.bootstrap_created",                                      # an account bootstrap (no actor)
        "platform.organisation_viewed")),                                 # a Super Admin opened the organisation
    (ORGANISATION, True, None, ("role.revoked", "account.deactivated", "account.reactivated")),
    (PLATFORM, False, None, ("account.bootstrap_created", "platform.organisation_registry_read", READ_ACTION)),
    (PLATFORM, True, None, ("account.deactivated", "account.reactivated")),  # platform staff accounts
    (PLATFORM, True, "ContentRelease", ("content.verify",)),  # content releases verified by platform principals (D2)
)
ACTIONS = tuple(sorted({a for *_, actions in VISIBLE for a in actions}))
CATEGORIES = tuple(sorted({a.split(".", 1)[0] for a in ACTIONS}))
OBJECT_TYPES = ("Actor", "AdminAppointment", "ContentRelease", "OrganisationRegistry", "PlatformAudit",
                "RoleAssignment", "Tenant")  # what the listed events are recorded about
FIELDS = ("id", "record_seq", "recorded_at", "action", "category", "scope", "tenant_id", "actor_id", "actor_type",
          "object_type", "object_id", "prior_state", "new_state", "reason_recorded", "correlation_id")
FILTERS = ("action", "category", "scope", "tenant_id", "actor_id", "object_type", "object_id", "recorded_from",
           "recorded_to")
PARAMETERS = frozenset(FILTERS) | {"limit", "cursor"}
ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"  # a record identifier: a UUID or a seeded one (tenant-…, actor-…, a cell)
SORT = "record_seq:desc,id:desc"

# Typed filters (API-REQ-023): FastAPI answers 422 for any value outside these lists.
ActionFilter = Literal[ACTIONS]  # type: ignore[valid-type]
CategoryFilter = Literal[CATEGORIES]  # type: ignore[valid-type]
ObjectTypeFilter = Literal[OBJECT_TYPES]  # type: ignore[valid-type]
ScopeFilter = Literal["organisation", "platform"]

# The projection, read as such: `reason` itself is never selected, only whether it holds any text.
COLUMNS = (AuditEvent.id, AuditEvent.record_seq, AuditEvent.recorded_at, AuditEvent.action, AuditEvent.tenant_id,
           AuditEvent.actor_id, AuditEvent.actor_type, AuditEvent.object_type, AuditEvent.object_id,
           AuditEvent.prior_state, AuditEvent.new_state, AuditEvent.correlation_id,
           (func.coalesce(func.length(func.trim(AuditEvent.reason)), 0) > 0).label("reason_recorded"))


def _among(column, values):
    """`column IN (values)` with the values written into the SQL text, not bound: they are this module's constants, and
    PostgreSQL matches a query to a partial index only through constants."""
    return column.in_(bindparam(None, list(values), expanding=True, literal_execute=True))


def _by_platform_principal():
    """The record's actor is an account of no organisation, a Zoiko platform principal: identified positively, so a
    record with no actor, or whose actor has no account, never counts as one (as routers/platform.py `_detail`)."""
    return AuditEvent.actor_id.in_(select(Actor.actor_id).where(Actor.tenant_id.is_(None)))


def visible():
    """VISIBLE as one SQL condition. Its first term names every allowlisted event type at the top level, so that the T15
    partial index on those event types serves every listing."""
    rules = []
    for scope, by_platform, object_type, actions in VISIBLE:
        rule = [_among(AuditEvent.action, actions),
                AuditEvent.tenant_id.is_not(None) if scope == ORGANISATION else AuditEvent.tenant_id.is_(None)]
        if object_type:
            rule.append(AuditEvent.object_type == object_type)
        if by_platform:
            rule.append(_by_platform_principal())
        rules.append(and_(*rule))
    return and_(_among(AuditEvent.action, ACTIONS), or_(*rules))


def _item(r) -> dict:
    return utc_instants({
        "id": r.id, "record_seq": r.record_seq, "recorded_at": r.recorded_at, "action": r.action,
        "category": r.action.split(".", 1)[0], "scope": PLATFORM if r.tenant_id is None else ORGANISATION,
        "tenant_id": r.tenant_id, "actor_id": r.actor_id, "actor_type": r.actor_type, "object_type": r.object_type,
        "object_id": r.object_id, "prior_state": r.prior_state, "new_state": r.new_state,
        "reason_recorded": bool(r.reason_recorded), "correlation_id": r.correlation_id})


def _read_reason(listed: int, more: bool, filters: dict) -> str:
    """The text of a listing's platform.audit_read record: what its first page held, the names of the filters used and
    the organisation filtered by (D3 item 5). No other filter value is recorded."""
    used = [name for name in FILTERS if filters[name] is not None]
    return (f"{listed} record(s) on the first page" + (", more available" if more else "")
            + (f"; filters: {', '.join(used)}" if used else "; no filters")
            + (f"; organisation {filters['tenant_id']}" if filters["tenant_id"] else ""))


def _invalid_cursor() -> HTTPException:
    return HTTPException(400, {"error": "invalid_cursor", "message": "The cursor is not valid. Start again from the "
                                                                     "first page."})


@router.get("/audit-events")
def audit_events(request: Request,
                 limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
                 cursor: str | None = Query(None, min_length=1, max_length=2048),
                 action: ActionFilter | None = None,
                 category: CategoryFilter | None = None,
                 scope: ScopeFilter | None = None,
                 tenant_id: str | None = Query(None, min_length=1, max_length=36, pattern=ID),
                 actor_id: str | None = Query(None, min_length=1, max_length=36, pattern=ID),
                 object_type: ObjectTypeFilter | None = None,
                 object_id: str | None = Query(None, min_length=1, max_length=64, pattern=ID),
                 recorded_from: datetime | None = None, recorded_to: datetime | None = None,
                 ctx: Ctx = Depends(SUPER_ADMIN_ONLY)):
    """The platform administrative audit feed: D3 Tier 1 events across every organisation and the platform, newest
    first, cursor-paginated, in the fixed projection (module docstring). Filters: an exact `action`, an action
    `category` (the part before the first dot), `scope` (organisation or platform), `tenant_id`, `actor_id`,
    `object_type`, `object_id`, and a half-open record-time window [`recorded_from`, `recorded_to`)."""
    names = [name for name, _ in request.query_params.multi_items()]
    if not set(names) <= PARAMETERS or len(names) != len(set(names)):
        raise HTTPException(422, "Unknown or repeated query parameter. This list accepts each of "
                                 + ", ".join(sorted(PARAMETERS)) + " at most once.")
    start, end = ensure_utc(recorded_from), ensure_utc(recorded_to)
    if start and end and end <= start:
        raise HTTPException(422, "recorded_to must be later than recorded_from.")
    filters = {"action": action, "category": category, "scope": scope, "tenant_id": tenant_id, "actor_id": actor_id,
               "object_type": object_type, "object_id": object_id,
               "recorded_from": start and start.isoformat(), "recorded_to": end and end.isoformat()}
    fp = pagination.query_fingerprint({**filters, "sort": SORT, "limit": limit})
    bound = f"platform-audit-events:{ctx.actor.actor_id}"  # this Super Admin's cursors only
    db = ctx.db
    q = select(*COLUMNS).where(visible())
    if action:
        q = q.where(AuditEvent.action == action)
    if category:
        q = q.where(_among(AuditEvent.action, [a for a in ACTIONS if a.split(".", 1)[0] == category]))
    if scope:
        q = q.where(AuditEvent.tenant_id.is_not(None) if scope == ORGANISATION else AuditEvent.tenant_id.is_(None))
    if tenant_id:
        q = q.where(AuditEvent.tenant_id == tenant_id)
    if actor_id:
        q = q.where(AuditEvent.actor_id == actor_id)
    if object_type:
        q = q.where(AuditEvent.object_type == object_type)
    if object_id:
        q = q.where(AuditEvent.object_id == object_id)
    if start:
        q = q.where(AuditEvent.recorded_at >= start)
    if end:
        q = q.where(AuditEvent.recorded_at < end)
    if cursor:
        c = pagination.decode_cursor(cursor, scope=bound, query=fp)
        pinned = c["watermark"]
        try:
            seq, last_id = int(c["position"][0]), str(c["position"][1])
        except (KeyError, TypeError, ValueError, IndexError):
            raise _invalid_cursor() from None
        q = q.where(AuditEvent.record_seq <= seq,  # where the previous page ended: the index range starts there
                    or_(AuditEvent.record_seq < seq, and_(AuditEvent.record_seq == seq, AuditEvent.id < last_id)))
    else:
        pinned = current_watermark(db)["record_seq"]  # before this listing's own record is written
    q = q.where(AuditEvent.record_seq <= pinned).order_by(AuditEvent.record_seq.desc(), AuditEvent.id.desc())
    with capability(db, CAPABILITY):
        rows = db.execute(q.limit(limit + 1)).all()
    more, rows = len(rows) > limit, rows[:limit]
    items = [_item(r) for r in rows]
    nxt = (pagination.encode_cursor(scope=bound, query=fp, position=[rows[-1].record_seq, rows[-1].id],
                                    watermark=pinned) if more else None)
    if not cursor:  # one record per listing, with its first page; its later pages are part of the same listing
        audit(db, action=READ_ACTION, object_type="PlatformAudit", object_id=CELL_ID, actor=ctx.actor,
              reason=_read_reason(len(items), more, filters))
        db.commit()
    return pagination.page(items, next_cursor=nxt, limit=limit, watermark={"cell_id": CELL_ID, "record_seq": pinned})
