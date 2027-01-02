"""The Super Admin's platform administrative audit feed (T15: SA1 BE-09; security owner decision D3,
docs/T15_D3_Security_Approval.md): GET /api/platform/audit-events (app/routers/platform_audit.py).

Covered: who may read it (a key-confirmed human Super Admin only; every other principal is refused, each refusal
recorded); the approved Tier 1 list and nothing else (Tier 2, business and organisation-internal records are never
listed; the shared account and role events only when a platform principal performed them); the fixed projection (no
reason text, email address, session or credential identifier or organisation name); typed filters and the refusal of
every other value or parameter; page sizes; the signed cursor (integrity, expiry, filters, the Super Admin it was issued
to); no gap or duplicate under the pinned watermark; one platform.audit_read record per listing; a fixed number of
statements per page; the signed capability; and the organisations' own audit routes, unchanged.

Expected listings are read below the API (AdminSession) through the approved list as written here (APPROVED), never
through the route's own allowlist; a test holds the two lists equal.

PostgreSQL: organisation records reach the listing only through the T15 migration's row-level security policies
(platform_audit_read, platform_audit_read_guard). Until it is applied the listing holds platform records only there (it
fails closed), and the expectations follow what the database allows (_org_records_listed); on SQLite they are always
listed. The policies themselves, the migration and its partial index are tested with that migration.

Records written below the API (_plant) are dated in windows of their own, years in the past, so only the test that wrote
them finds them; their organisations (T_P, T_Q) have no records of any other kind.
"""
from __future__ import annotations

import base64
import inspect
import json
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, text

from conftest import H, add_principal, stamp
from platform_helpers import organisation, patch, post, second_super_admin, super_admin

TAG = secrets.token_hex(3)
LIST = "/api/platform/audit-events"
TENANT = "tenant-zoiko-group"                       # the seeded organisation (Customer Zero)
T_P, T_Q = f"t15-p-{TAG}", f"t15-q-{TAG}"           # organisations of planted records only
PLAT, STAFF = f"t15-plat-{TAG}", f"t15-staff-{TAG}"  # Zoiko platform accounts (no organisation)
ORGSEC = f"t15-orgsec-{TAG}"                        # an organisation's own security administrator
GHOST = f"t15-ghost-{TAG}"                          # an actor ID that no account has
REJECTED_EMAIL = f"t15.rejected.{TAG}@audit-feed.example"
ORG, PLATFORM = "organisation", "platform"
BASE = datetime(2001, 1, 1, tzinfo=timezone.utc) + timedelta(days=secrets.randbelow(3000))

# D3 section 3, Tier 1, as approved: (event type, scope, only when a platform principal performed it, object type).
APPROVED = frozenset(
    {(f"organisation.{a}", ORG, False, None) for a in (
        "created", "self_registered", "updated", "status_changed", "approved", "rejected", "admin_appointed",
        "admin_appointment_requested", "admin_appointment_approved", "admin_appointment_rejected", "admin_revoked")}
    | {("role.revoked", ORG, True, None)}
    | {(a, scope, True, None) for a in ("account.deactivated", "account.reactivated") for scope in (ORG, PLATFORM)}
    | {("account.bootstrap_created", scope, False, None) for scope in (ORG, PLATFORM)}
    | {("platform.organisation_registry_read", PLATFORM, False, None),
       ("platform.organisation_viewed", ORG, False, None)}
    | {("content.verify", PLATFORM, True, "ContentRelease")}
    | {("platform.audit_read", PLATFORM, False, None)})  # D3 section 6
# D3 section 4: the fixed projection.
APPROVED_FIELDS = ("id", "record_seq", "recorded_at", "action", "category", "scope", "tenant_id", "actor_id",
                   "actor_type", "object_type", "object_id", "prior_state", "new_state", "reason_recorded",
                   "correlation_id")


# ------------------------------------------------------------------------------------------------------------ helpers
def _org_records_listed() -> bool:
    """Whether organisation records can reach the listing: always on SQLite (no row-level security); on PostgreSQL
    only once the T15 migration's two policies exist."""
    from app.db import IS_POSTGRES, admin_engine
    if not IS_POSTGRES:
        return True
    with admin_engine.connect() as c:
        found = set(c.execute(text("SELECT policyname FROM pg_policies WHERE schemaname = current_schema() "
                                   "AND tablename = 'platform_audit_event'")).scalars())
        c.rollback()
    return {"platform_audit_read", "platform_audit_read_guard"} <= found


def _platform_ids() -> set[str]:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return set(db.execute(select(Actor.actor_id).where(Actor.tenant_id.is_(None))).scalars())


def _approved(e, platform: set[str]) -> bool:
    scope = PLATFORM if e.tenant_id is None else ORG
    return any(action == e.action and s == scope and (not by_platform or e.actor_id in platform)
               and object_type in (None, e.object_type) for action, s, by_platform, object_type in APPROVED)


def _stored(*, pinned: int | None = None, tenant_id=None, actor_id=None, window=None, action=None) -> list:
    """The audit records so filtered, read below the API (every record, whatever row-level security allows)."""
    from app.db import AdminSession
    from app.models import AuditEvent
    q = select(AuditEvent)
    if pinned is not None:
        q = q.where(AuditEvent.record_seq <= pinned)
    if tenant_id:
        q = q.where(AuditEvent.tenant_id == tenant_id)
    if actor_id:
        q = q.where(AuditEvent.actor_id == actor_id)
    if action:
        q = q.where(AuditEvent.action == action)
    if window:
        q = q.where(AuditEvent.recorded_at >= window[0], AuditEvent.recorded_at < window[1])
    with AdminSession() as db:
        return db.execute(q).scalars().all()


def _expected(pinned: int, **filters) -> list[str]:
    """IDs of the records D3 lists among those `filters` select, as of watermark `pinned`, newest first."""
    platform, org = _platform_ids(), _org_records_listed()
    keep = [e for e in _stored(pinned=pinned, **filters)
            if _approved(e, platform) and (org or e.tenant_id is None)]
    return [e.id for e in sorted(keep, key=lambda e: (e.record_seq, e.id), reverse=True)]


def _day(n: int) -> tuple[datetime, datetime]:
    start = BASE + timedelta(days=n)
    return start, start + timedelta(days=1)


def _window(n: int) -> dict:
    start, end = _day(n)
    return {"recorded_from": start.isoformat(), "recorded_to": end.isoformat()}


def _rec(action: str, tenant_id: str | None, actor_id: str | None, at: datetime, *, object_type: str = "Tenant",
         object_id: str | None = None, **more) -> dict:
    return {"action": action, "tenant_id": tenant_id, "actor_id": actor_id,
            "actor_type": "HUMAN" if actor_id else None, "object_type": object_type,
            "object_id": object_id or tenant_id or "eu-west-cell-a", "recorded_at": at, **more}


def _plant(*specs: dict) -> list[str]:
    """Writes audit records below the API, as their writers would; a spec with "tie": True shares the previous spec's
    record_seq, every other takes the next one. Returns their IDs, in order."""
    from app.db import AdminSession
    from app.models import AuditEvent, new_id
    from app.platform import next_record_seq
    ids, seq = [], None
    with AdminSession() as db:
        for spec in specs:
            spec = dict(spec)
            if not (spec.pop("tie", False) and seq is not None):
                seq = next_record_seq(db)
            e = AuditEvent(id=new_id(), record_seq=seq, **spec)
            db.add(e)
            ids.append(e.id)
        db.commit()
    return ids


def _page(client, who: dict, **params) -> dict:
    r = client.get(LIST, headers=who["headers"], params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _walk(client, who: dict, **params) -> tuple[list[dict], int, int]:
    """Every page of one listing, following its cursor: (items, pages, the watermark pinned on its first page). A page
    that repeats a record, or promises more without holding any, fails here at once: a cursor that does not move on
    must fail the test, never loop it."""
    body = _page(client, who, **params)
    pinned, items, pages = body["page"]["watermark"]["record_seq"], [], 0
    while True:
        assert not set(_ids(items)) & set(_ids(body["items"])), f"page {pages + 1} repeats a record"
        items += body["items"]
        pages += 1
        assert body["page"]["watermark"]["record_seq"] == pinned
        assert body["page"]["has_more"] == (body["page"]["next_cursor"] is not None)
        if not body["page"]["next_cursor"]:
            return items, pages, pinned
        assert body["items"], f"page {pages} promises more records but holds none"
        body = _page(client, who, **params, cursor=body["page"]["next_cursor"])


def _ids(items: list[dict]) -> list[str]:
    return [i["id"] for i in items]


def _reads(actor_id: str) -> list:
    """`actor_id`'s platform.audit_read records, oldest first."""
    return sorted(_stored(actor_id=actor_id, action="platform.audit_read"), key=lambda e: (e.record_seq, e.id))


def _refusals(actor_id: str) -> dict:
    """{audit id: reason code} of every refusal recorded for `actor_id` (authorization.denied)."""
    return {e.id: e.new_state for e in _stored(actor_id=actor_id, action="authorization.denied")}


def _refused(client, path: str, actor_id: str, headers: dict) -> list[str]:
    """GETs `path` (expecting 403) and returns the reason codes of the refusals that request recorded."""
    before = _refusals(actor_id)
    r = client.get(path, headers=headers)
    assert r.status_code == 403, f"{path} as {actor_id}: {r.status_code} {r.text}"
    return [v for k, v in _refusals(actor_id).items() if k not in before]


@contextmanager
def _statements(state: dict | None = None):
    """Every SQL statement the API's engine runs meanwhile, as (text, state["inside"] when it ran)."""
    from app.db import engine
    seen: list[tuple[str, object]] = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, state.get("inside") if state is not None else None))

    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _cursor_body(cursor: str) -> dict:
    part = cursor.split(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


# ----------------------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def sa(client) -> dict:
    """A real Super Admin: bootstrap password changed, security key enrolled, sign-in confirmed with the key."""
    return super_admin(client)


@pytest.fixture(scope="module")
def sb(client) -> dict:
    """Another Super Admin: the independent approver of appointment requests, and a reader with cursors of its own."""
    return second_super_admin(client)


@pytest.fixture(scope="module")
def accounts(client) -> None:
    from app.db import AdminSession
    with AdminSession() as db:
        add_principal(db, actor_id=PLAT, tenant_id=None, actor_type="HUMAN", display_name=PLAT, roles=[])
        add_principal(db, actor_id=STAFF, tenant_id=None, actor_type="HUMAN", display_name=STAFF,
                      roles=["CONTENT_ANALYST"])
        add_principal(db, actor_id=ORGSEC, tenant_id=TENANT, actor_type="HUMAN", display_name=ORGSEC,
                      roles=["TENANT_SECURITY_ADMIN"])
        db.commit()


@pytest.fixture(scope="module")
def world(client, sa, sb, accounts) -> dict:
    """The platform's own actions, through the API: an organisation created with its first admin and given a second
    (requested, independently approved), renamed, suspended and reactivated; the second admin's account deactivated and
    reactivated, then the admin removed; another appointment requested and rejected; the organisation viewed and the
    registry read; a platform staff account deactivated and reactivated; a content release verified by the Super Admin,
    an organisation reader and content staff."""
    org = organisation(client, sa, admins=2, legal_name=f"Audit Feed Org {TAG}")
    tid, second = org["tenant_id"], org["admins"][1]
    org_url = f"/api/platform/organisations/{tid}"
    r = patch(client, sa, org_url, json={"legal_name": f"Audit Feed Org {TAG} Renamed"})
    assert r.status_code == 200, r.text
    for status in ("SUSPENDED", "ACTIVE"):
        r = post(client, sa, f"{org_url}/status", json={"status": status, "reason": f"Audit feed check: {status}"})
        assert r.status_code == 200, r.text
    for verb in ("deactivate", "reactivate"):
        r = post(client, sa, f"/api/platform/principals/{second['id']}/{verb}", json={"reason": f"Audit feed {verb}"})
        assert r.status_code == 200, r.text
    r = post(client, sa, f"{org_url}/admins", json={"display_name": "Rejected Admin", "email": REJECTED_EMAIL})
    assert r.status_code == 202, r.text
    appointment = r.json()["appointment"]["appointment_id"]
    r = post(client, sb, f"{org_url}/admin-appointments/{appointment}/reject",
             json={"reason": "Not confirmed with the customer"})
    assert r.status_code == 200, r.text
    r = post(client, sa, f"{org_url}/admins/{second['id']}/revoke", json={"reason": "Left the customer organisation"})
    assert r.status_code == 200, r.text
    assert client.get(org_url, headers=sa["headers"]).status_code == 200
    assert client.get("/api/platform/organisations", headers=sa["headers"]).status_code == 200
    for verb in ("deactivate", "reactivate"):
        r = post(client, sa, f"/api/platform/principals/{STAFF}/{verb}", json={"reason": f"Staff account {verb}"})
        assert r.status_code == 200, r.text
    releases = client.get("/api/catalog/releases", headers=sa["headers"])
    assert releases.status_code == 200, releases.text
    release = releases.json()[0]["content_release_id"]
    for headers in (sa["headers"], H("actor-cco"), H("actor-content-analyst")):
        assert client.get(f"/api/catalog/releases/{release}/verify", headers=headers).status_code == 200
    return {"tenant_id": tid, "admins": org["admins"], "release": release,
            "names": (f"Audit Feed Org {TAG}", f"Audit Feed Org {TAG} Renamed")}


# ------------------------------------------------------------------------------------------------------- declarations
def test_the_route_is_one_super_admin_read_behind_the_existing_guard():
    from app.main import ROUTERS
    from app.routers.platform import SUPER_ADMIN_ONLY
    from app.security import operations
    ops = [o for o in operations(ROUTERS) if o.path == LIST]
    assert [(o.method, o.operation_id) for o in ops] == [("GET", "platform_audit.audit_events")]
    r = ops[0].requirement
    assert (r.permissions, r.human, r.platform, r.step_up, r.self_service) == (("manage_organisations",), True, True,
                                                                               False, False)
    assert r == SUPER_ADMIN_ONLY.za_requirement  # the Super Admin's existing read guard, no new permission


def test_the_allowlist_and_the_projection_are_the_approved_ones():
    from app import pagination
    from app.routers import platform_audit as pa
    listed = {(a, scope, by_platform, object_type) for scope, by_platform, object_type, actions in pa.VISIBLE
              for a in actions}
    assert listed == APPROVED
    assert set(pa.ACTIONS) == {a for a, *_ in APPROVED}
    assert pa.FIELDS == APPROVED_FIELDS
    assert (pa.PAGE_DEFAULT, pa.PAGE_MAX, pagination.CURSOR_TTL_SECONDS) == (50, 100, 3600)
    assert pa.CAPABILITY == "platform_audit_read"
    source = inspect.getsource(pa)
    assert "system_scope(" not in source and "set_tenant_scope(" not in source  # never the isolation bypass (D3 item 8)


def test_only_the_super_admin_reads_the_feed_in_the_reviewed_read_matrix():
    from pathlib import Path
    golden = json.loads(Path(__file__).with_name("read_authorization_matrix.json").read_text(encoding="utf-8"))
    holders = sorted(role for role, ops in golden["matrix"].items() if "platform_audit.audit_events" in ops)
    assert holders == ["SUPER_ADMIN"]


# ---------------------------------------------------------------------------------------------------------------- who
def test_a_key_confirmed_super_admin_reads_the_feed(client, sa):
    body = _page(client, sa)
    assert set(body) == {"items", "page"}
    assert set(body["page"]) == {"next_cursor", "has_more", "watermark", "limit"}
    assert body["page"]["limit"] == 50 and len(body["items"]) <= 50
    assert set(body["page"]["watermark"]) == {"cell_id", "record_seq"}
    assert body["items"], "the Super Admin's own sign-in left platform records (at least its bootstrap)"


@pytest.mark.parametrize("enrol, error", [(False, "MFA_ENROLMENT_REQUIRED"), (True, "MFA_REQUIRED")])
def test_a_super_admin_sign_in_not_confirmed_with_a_security_key_is_refused(client, enrol, error):
    who = super_admin(client, enrol=enrol, confirm=False)
    r = client.get(LIST, headers=who["headers"])
    assert (r.status_code, r.json()["detail"]["error"]) == (403, error)
    assert client.get(LIST).status_code == 401  # not signed in at all
    assert _reads(who["id"]) == []


@pytest.fixture(scope="module")
def refused(client) -> list[tuple[str, str]]:
    """(actor, the refusal it must get) for every kind of principal that is not a human Super Admin of the platform:
    one organisation person per organisation role and one holding none, the seeded organisation service, external
    auditor and agent, and the Super Admin's role held by an agent, a workload or an organisation's person."""
    from app.db import AdminSession
    from app.iam import ASSIGNABILITY
    kinds = {"EXTERNAL_AUDITOR": "EXTERNAL_AUDITOR", "SERVICE": "SERVICE"}  # the actor types those roles are for
    made = [(f"t15-r{i}-{TAG}", TENANT, kinds.get(role, "HUMAN"), [role], "PLATFORM_FUNCTION")
            for i, role in enumerate(sorted(set(ASSIGNABILITY) | {"TENANT_OWNER"}))]
    made += [(f"t15-norole-{TAG}", TENANT, "HUMAN", [], "PLATFORM_FUNCTION"),
             (f"t15-agent-{TAG}", TENANT, "AGENT", ["CCO"], "AGENT_WITHOUT_GRANT"),
             (f"t15-sa-agent-{TAG}", None, "AGENT", ["SUPER_ADMIN"], "AGENT_WITHOUT_GRANT"),
             (f"t15-sa-svc-{TAG}", None, "SERVICE", ["SUPER_ADMIN"], "HUMAN_REQUIRED"),
             (f"t15-sa-org-{TAG}", TENANT, "HUMAN", ["SUPER_ADMIN"], "PLATFORM_FUNCTION")]
    with AdminSession() as db:
        for aid, tenant, kind, roles, _ in made:
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type=kind, display_name=aid, roles=roles)
        db.commit()
    seeded = [("actor-cco", "PLATFORM_FUNCTION"), ("actor-svc", "PLATFORM_FUNCTION"),
              ("actor-ext-auditor", "PLATFORM_FUNCTION"), ("actor-agent", "AGENT_WITHOUT_GRANT")]
    return [(aid, code) for aid, *_, code in made] + seeded


def test_every_other_principal_is_refused_and_each_refusal_is_recorded(client, refused):
    assert len(refused) >= 15
    for actor, code in refused:
        assert _refused(client, LIST, actor, H(actor)) == [code], actor
        assert _reads(actor) == [], actor


def test_platform_staff_without_the_super_admin_permission_are_refused(client):
    """Every Zoiko platform role that does not hold manage_organisations (computed, so roles added later are covered)."""
    from app.db import AdminSession
    from app.iam import ASSIGNABILITY
    from app.security import ROLE_PERMISSIONS
    roles = sorted(r for r, p in ROLE_PERMISSIONS.items()
                   if r not in ASSIGNABILITY and r != "TENANT_OWNER" and "manage_organisations" not in p)
    assert {"CONTENT_ANALYST", "CONTENT_RELEASE_MANAGER", "CONNECTOR_CERTIFICATION_MANAGER"} <= set(roles)
    staff = {f"t15-s{i}-{TAG}": role for i, role in enumerate(roles)}
    with AdminSession() as db:
        for aid, role in staff.items():
            add_principal(db, actor_id=aid, tenant_id=None, actor_type="HUMAN", display_name=aid, roles=[role])
        db.commit()
    for actor, role in staff.items():
        assert _refused(client, LIST, actor, H(actor)) == ["MISSING_PERMISSION"], role
        assert _reads(actor) == [], role


# --------------------------------------------------------------------------------------------------------------- what
def test_the_platforms_actions_on_an_organisation_are_listed_as_recorded(client, sa, world):
    tid = world["tenant_id"]
    items, _, pinned = _walk(client, sa, tenant_id=tid)
    assert _ids(items) == _expected(pinned, tenant_id=tid)
    stored = {e.action for e in _stored(pinned=pinned, tenant_id=tid)}
    platform_actions = {"organisation.created", "organisation.updated", "organisation.status_changed",
                        "organisation.admin_appointed", "organisation.admin_appointment_requested",
                        "organisation.admin_appointment_approved", "organisation.admin_appointment_rejected",
                        "organisation.admin_revoked", "role.revoked", "account.deactivated", "account.reactivated",
                        "platform.organisation_viewed"}
    assert platform_actions <= stored  # the Super Admins' actions, all recorded under the organisation
    assert stored - {a for a, *_ in APPROVED}  # and records of other kinds, which are never listed
    listed = {i["action"] for i in items}
    assert listed <= {a for a, *_ in APPROVED}
    if _org_records_listed():
        assert platform_actions <= listed
        assert {i["tenant_id"] for i in items} == {tid} and {i["scope"] for i in items} == {ORG}
    else:
        assert items == []  # PostgreSQL before the T15 migration: no organisation record (fail closed)


def test_the_super_admins_own_records_and_the_verifications_of_platform_principals(client, sa, world):
    items, _, pinned = _walk(client, sa, actor_id=sa["id"])
    assert _ids(items) == _expected(pinned, actor_id=sa["id"])
    on_platform = {i["action"] for i in items if i["scope"] == PLATFORM}
    assert {"platform.organisation_registry_read", "account.deactivated", "account.reactivated",
            "content.verify"} <= on_platform  # staff account changes, the registry read, its verification
    verify = [i for i in items if i["action"] == "content.verify"]
    assert {(i["object_type"], i["object_id"], i["tenant_id"]) for i in verify} == {
        ("ContentRelease", world["release"], None)}
    staff, _, pinned = _walk(client, sa, actor_id="actor-content-analyst", action="content.verify")
    assert staff and _ids(staff) == _expected(pinned, actor_id="actor-content-analyst", action="content.verify")
    org_reader, _, pinned = _walk(client, sa, actor_id="actor-cco", action="content.verify")
    assert _stored(actor_id="actor-cco", action="content.verify")  # recorded under its organisation...
    assert org_reader == [] == _expected(pinned, actor_id="actor-cco", action="content.verify")  # ...never listed


def _mix(at: datetime, sa_id: str) -> list[tuple[dict, bool]]:
    """(record, whether D3 lists it), by hand, for every case the approved list distinguishes."""
    t = lambda m: at + timedelta(minutes=m)  # noqa: E731
    yes = [_rec("organisation.created", T_P, PLAT, t(1), new_state="ACTIVE"),
           _rec("organisation.self_registered", T_P, ORGSEC, t(2), new_state="PENDING_REVIEW"),
           _rec("organisation.approved", T_P, sa_id, t(3), prior_state="PENDING_REVIEW", new_state="ACTIVE"),
           _rec("organisation.rejected", T_Q, sa_id, t(4), prior_state="PENDING_REVIEW", new_state="REJECTED"),
           _rec("organisation.updated", T_Q, sa_id, t(5)),
           _rec("organisation.status_changed", T_P, sa_id, t(6), prior_state="ACTIVE", new_state="SUSPENDED"),
           _rec("organisation.admin_appointed", T_P, sa_id, t(7), object_type="Actor", object_id=GHOST,
                new_state="TENANT_OWNER"),
           _rec("organisation.admin_appointment_requested", T_P, sa_id, t(8), object_type="AdminAppointment",
                new_state="PENDING"),
           _rec("organisation.admin_appointment_approved", T_P, PLAT, t(9), object_type="AdminAppointment",
                prior_state="PENDING", new_state="APPROVED"),
           _rec("organisation.admin_appointment_rejected", T_P, PLAT, t(10), object_type="AdminAppointment",
                prior_state="PENDING", new_state="REJECTED"),
           _rec("organisation.admin_revoked", T_P, sa_id, t(11), object_type="Actor", prior_state="TENANT_OWNER",
                new_state="REVOKED"),
           _rec("role.revoked", T_P, sa_id, t(12), object_type="RoleAssignment", prior_state="ACTIVE",
                new_state="REVOKED"),
           _rec("account.deactivated", T_P, PLAT, t(13), object_type="Actor", new_state="DEACTIVATED"),
           _rec("account.reactivated", T_P, sa_id, t(14), object_type="Actor", new_state="ACTIVE"),
           _rec("account.deactivated", None, sa_id, t(15), object_type="Actor", object_id=STAFF),
           _rec("account.reactivated", None, PLAT, t(16), object_type="Actor", object_id=STAFF),
           _rec("account.bootstrap_created", T_P, None, t(17), object_type="Actor", new_state="TENANT_OWNER"),
           _rec("account.bootstrap_created", None, None, t(18), object_type="Actor", new_state="SUPER_ADMIN"),
           _rec("platform.organisation_registry_read", None, sa_id, t(19), object_type="OrganisationRegistry"),
           _rec("platform.organisation_viewed", T_Q, sa_id, t(20)),
           _rec("platform.audit_read", None, PLAT, t(21), object_type="PlatformAudit"),
           _rec("content.verify", None, STAFF, t(22), object_type="ContentRelease", object_id="cr-listed",
                new_state="UNVERIFIABLE")]
    no = [  # an organisation's own security administration, an actor with no account or none at all
          _rec("role.revoked", T_P, ORGSEC, t(30), object_type="RoleAssignment"),
          _rec("account.deactivated", T_P, ORGSEC, t(31), object_type="Actor"),
          _rec("account.reactivated", T_P, None, t(32), object_type="Actor"),
          _rec("role.revoked", T_P, GHOST, t(33), object_type="RoleAssignment"),
          _rec("account.deactivated", None, ORGSEC, t(34), object_type="Actor"),
          # the right event type in the wrong scope, or about the wrong object
          _rec("role.revoked", None, sa_id, t(35), object_type="RoleAssignment"),
          _rec("organisation.created", None, sa_id, t(36)),
          _rec("platform.organisation_registry_read", T_P, sa_id, t(37), object_type="OrganisationRegistry"),
          _rec("platform.organisation_viewed", None, sa_id, t(38)),
          _rec("platform.audit_read", T_P, sa_id, t(39), object_type="PlatformAudit"),
          _rec("content.verify", T_P, ORGSEC, t(40), object_type="ContentRelease"),
          _rec("content.verify", None, STAFF, t(41), object_type="RuleVersion"),
          _rec("content.verify", None, None, t(42), object_type="ContentRelease"),
          _rec("content.verify", None, GHOST, t(43), object_type="ContentRelease"),
          # Tier 2: platform staff security events, content operations, connector certification
          *(_rec(a, None, sa_id, t(44 + i), object_type="Actor") for i, a in enumerate((
              "auth.step_up_action", "auth.step_up", "auth.mfa_enrolled", "auth.mfa_revoked",
              "auth.enrolment_code_issued", "auth.recovery_requested", "auth.recovery_approved", "auth.login",
              "auth.login_failed", "authorization.denied"))),
          *(_rec(a, None, STAFF, t(60 + i), object_type="ContentRelease") for i, a in enumerate((
              "content.publish", "content.impact", "provision.lifecycle", "requirement.lifecycle",
              "requirement.verify", "source.ingest", "source.lifecycle", "connector.certification_changed"))),
          # never: customer business records and an organisation's own access and sign-in events
          *(_rec(a, T_P, ORGSEC, t(70 + i), object_type="Record") for i, a in enumerate((
              "exception.requested", "evidence.captured", "issue.created", "legal_hold.placed", "control.evaluated",
              "determination.attest", "ipe.evaluated", "auth.login", "auth.registration_requested",
              "account.self_registered", "role.assigned", "authorization.denied"))),
          _rec("role.assigned", T_P, sa_id, t(85), object_type="RoleAssignment"),  # assigned, not revoked
          # look-alikes of listed event types
          *(_rec(a, T_P, sa_id, t(86 + i)) for i, a in enumerate((
              "organisation.create", "Organisation.created", "organisation_created", "organisation.created.extra",
              "organisation.%", " organisation.created", "platform.audit_read ")))]
    return [(r, True) for r in yes] + [(r, False) for r in no]


def test_only_tier_1_records_are_listed(client, sa, accounts):
    start, _ = _day(1)
    mix = _mix(start, sa["id"])
    planted = list(zip(_plant(*(r for r, _ in mix)), mix))
    items, _, pinned = _walk(client, sa, **_window(1))
    org = _org_records_listed()
    by_hand = {rid for rid, (r, listed) in planted if listed and (org or r["tenant_id"] is None)}
    assert set(_ids(items)) == by_hand  # the approved list as labelled by hand...
    assert _ids(items) == _expected(pinned, window=_day(1))  # ...and as read through APPROVED, in order
    assert len(by_hand) == (22 if org else 6)


def test_shared_account_and_role_events_are_listed_only_when_a_platform_principal_acted(client, sa, accounts):
    """account.deactivated, account.reactivated and role.revoked: an organisation's own security administration writes
    them too. Listed when a platform principal (an account of no organisation) acted, never for an organisation's
    person, an actor with no account, or no actor (D3 item 9)."""
    at, _ = _day(2)
    cases = [(ORG, "role.revoked"), (ORG, "account.deactivated"), (ORG, "account.reactivated"),
             (PLATFORM, "account.deactivated"), (PLATFORM, "account.reactivated")]
    actors = {sa["id"]: True, PLAT: True, ORGSEC: False, GHOST: False, None: False}
    specs, listed = [], []
    for n, ((scope, action), (actor, ok)) in enumerate((c, a) for c in cases for a in actors.items()):
        specs.append(_rec(action, T_Q if scope == ORG else None, actor, at + timedelta(minutes=n),
                          object_type="RoleAssignment" if action.startswith("role.") else "Actor"))
        listed.append(ok and (scope == PLATFORM or _org_records_listed()))
    ids = _plant(*specs)
    items, _, _ = _walk(client, sa, **_window(2))
    assert set(_ids(items)) == {i for i, ok in zip(ids, listed) if ok}
    assert {(i["action"], i["actor_id"] in (sa["id"], PLAT)) for i in items} <= {(a, True) for _, a in cases}


# -------------------------------------------------------------------------------------------------- data protection
def test_each_record_is_the_fixed_projection_and_never_its_reason(client, sa, world, accounts):
    """No reason text, and so none of what it holds: email addresses and their hashes, session, credential, challenge,
    enrolment-code and recovery-request identifiers, request digests, verification fingerprints, organisation names.
    Only whether a reason was recorded."""
    at, _ = _day(3)
    secrets_in_reasons = [f"alice.{TAG}@customer.example", f"sess-{TAG}-0001", f"cred-{TAG}-key", f"chal-{TAG}-9",
                          f"email-sha256:{TAG}{'0' * 26}", f"enrol-code-{TAG}", f"recovery-{TAG}", f"{TAG}" + "ab" * 29,
                          f"fingerprint={TAG}ff", f"Secret Customer Name {TAG}"]
    reason = "; ".join(secrets_in_reasons)
    ids = _plant(_rec("organisation.updated", T_P, sa["id"], at, reason=f"Legal name changed: {reason}"),
                 _rec("organisation.admin_appointment_requested", T_P, sa["id"], at + timedelta(minutes=1),
                      object_type="AdminAppointment", reason=reason),
                 _rec("account.deactivated", None, sa["id"], at + timedelta(minutes=2), object_type="Actor",
                      reason=reason),
                 _rec("content.verify", None, STAFF, at + timedelta(minutes=3), object_type="ContentRelease",
                      reason=f"operation=verify {reason}"),
                 _rec("platform.organisation_viewed", T_P, sa["id"], at + timedelta(minutes=4)),          # no reason
                 _rec("platform.organisation_registry_read", None, sa["id"], at + timedelta(minutes=5),
                      object_type="OrganisationRegistry", reason="   "))                                # blank
    r = client.get(LIST, headers=sa["headers"], params=_window(3))
    assert r.status_code == 200, r.text
    items = {i["id"]: i for i in r.json()["items"]}
    org = _org_records_listed()
    assert set(items) == {ids[i] for i in (0, 1, 4) if org} | {ids[i] for i in (2, 3, 5)}
    for i in items.values():
        assert tuple(i) == APPROVED_FIELDS  # exactly the projection, in its order
        assert i["category"] == i["action"].split(".", 1)[0]
        assert i["scope"] == (ORG if i["tenant_id"] else PLATFORM)
        assert i["correlation_id"] is None and i["recorded_at"].endswith("Z")
    assert {k: i["reason_recorded"] for k, i in items.items()} == {
        k: v for k, v in zip(ids, (True, True, True, True, False, False)) if k in items}
    assert not any(s in r.text for s in secrets_in_reasons) and "reason\"" not in r.text
    # The real records: the Super Admins' session identifiers, the appointees' emails and the organisation's names,
    # all held in their reasons today, appear in no listing of them.
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        sessions = set(db.execute(select(AuthSession.session_id).where(AuthSession.actor_id == sa["id"])).scalars())
    tid = world["tenant_id"]
    assert any(any(s in (e.reason or "") for s in sessions) for e in _stored(tenant_id=tid))  # held in the reasons...
    served = (client.get(LIST, headers=sa["headers"], params={"tenant_id": tid, "limit": 100}).text
              + client.get(LIST, headers=sa["headers"], params={"actor_id": sa["id"], "limit": 100}).text)
    emails = [a["email"] for a in world["admins"]] + [REJECTED_EMAIL]
    assert not any(s in served for s in [*sessions, *emails, *world["names"]])  # ...never served


# ------------------------------------------------------------------------------------------------------------ filters
def test_each_filter_narrows_the_listing_to_exactly_its_records(client, sa, accounts):
    at, _ = _day(4)
    hour = timedelta(hours=1)
    _plant(_rec("organisation.created", T_P, sa["id"], at),
           _rec("organisation.updated", T_P, sa["id"], at + hour),                       # exactly on a boundary...
           _rec("platform.organisation_registry_read", None, PLAT, at + hour, object_type="OrganisationRegistry",
                tie=True),                                                               # ...one of each scope
           _rec("role.revoked", T_P, PLAT, at + 2 * hour, object_type="RoleAssignment", object_id=f"ra-{TAG}"),
           _rec("content.verify", None, PLAT, at + 2 * hour, object_type="ContentRelease", object_id=f"cr-{TAG}"),
           _rec("account.deactivated", T_Q, sa["id"], at + 3 * hour, object_type="Actor", object_id=GHOST),
           _rec("account.deactivated", None, sa["id"], at + 3 * hour, object_type="Actor", object_id=STAFF),
           _rec("organisation.approved", T_Q, PLAT, at + 4 * hour),
           _rec("platform.audit_read", None, sa["id"], at + 5 * hour, object_type="PlatformAudit"))
    window = _window(4)
    every = _page(client, sa, **window, limit=100)["items"]
    assert len(every) == (9 if _org_records_listed() else 4)

    def only(**f):
        return _ids(_page(client, sa, **window, limit=100, **f)["items"])

    def keep(pred):
        return [i["id"] for i in every if pred(i)]

    assert only(action="organisation.updated") == keep(lambda i: i["action"] == "organisation.updated")
    assert only(action="account.deactivated") == keep(lambda i: i["action"] == "account.deactivated")
    assert only(category="account") == keep(lambda i: i["action"].startswith("account."))
    assert only(category="organisation") == keep(lambda i: i["action"].startswith("organisation."))
    assert only(category="platform") == keep(lambda i: i["action"].startswith("platform."))
    assert only(scope=ORG) == keep(lambda i: i["tenant_id"] is not None)
    assert only(scope=PLATFORM) == keep(lambda i: i["tenant_id"] is None) and len(only(scope=PLATFORM)) == 4
    assert only(tenant_id=T_Q) == keep(lambda i: i["tenant_id"] == T_Q)
    assert only(actor_id=PLAT) == keep(lambda i: i["actor_id"] == PLAT)
    assert only(object_type="ContentRelease") == keep(lambda i: i["object_type"] == "ContentRelease")
    assert only(object_id=STAFF) == keep(lambda i: i["object_id"] == STAFF) and len(only(object_id=STAFF)) == 1
    assert only(tenant_id=T_P, category="role") == keep(lambda i: i["tenant_id"] == T_P and i["action"] == "role.revoked")
    assert only(scope=PLATFORM, tenant_id=T_P) == []
    # the record-time window is half-open: [recorded_from, recorded_to)
    stamp_of = {i["id"]: datetime.fromisoformat(i["recorded_at"].replace("Z", "+00:00")) for i in every}
    one_two = {"recorded_from": (at + hour).isoformat(), "recorded_to": (at + 2 * hour).isoformat()}
    assert _ids(_page(client, sa, **one_two, limit=100)["items"]) == keep(
        lambda i: at + hour <= stamp_of[i["id"]] < at + 2 * hour)
    assert len(keep(lambda i: stamp_of[i["id"]] == at + hour)) == (2 if _org_records_listed() else 1)
    assert len(keep(lambda i: stamp_of[i["id"]] == at + 2 * hour)) == (2 if _org_records_listed() else 1)


BAD = [  # (query parameters, status): typed, allowlisted filters only
    ({"action": "auth.login"}, 422), ({"action": "authorization.denied"}, 422), ({"action": "role.assigned"}, 422),
    ({"action": "organisation.create"}, 422), ({"action": "Organisation.created"}, 422), ({"action": "organisation.%"}, 422),
    ({"action": ""}, 422), ({"category": "auth"}, 422), ({"category": "authorization"}, 422), ({"category": "Account"}, 422),
    ({"scope": "tenant"}, 422), ({"scope": ""}, 422), ({"object_type": "Evidence"}, 422), ({"object_type": "tenant"}, 422),
    ({"tenant_id": "a b"}, 422), ({"tenant_id": "%"}, 422), ({"tenant_id": "t" * 37}, 422), ({"tenant_id": ""}, 422),
    ({"actor_id": "a;b"}, 422), ({"actor_id": "a" * 37}, 422), ({"object_id": "o" * 65}, 422), ({"object_id": "-x"}, 422),
    ({"recorded_from": "yesterday"}, 422),
    ({"recorded_from": "2026-01-02T00:00:00Z", "recorded_to": "2026-01-02T00:00:00Z"}, 422),
    ({"recorded_from": "2026-01-03T00:00:00Z", "recorded_to": "2026-01-02T00:00:00Z"}, 422),
    ({"limit": 0}, 422), ({"limit": -1}, 422), ({"limit": 101}, 422), ({"limit": "ten"}, 422),
    ({"cursor": ""}, 422), ({"cursor": "c" * 2049}, 422), ({"cursor": "not-a-cursor"}, 400), ({"cursor": "a.b"}, 400),
    # no free-text search, client sorting, export, totals, field selection or reason
    ({"q": "x"}, 422), ({"search": "x"}, 422), ({"sort": "record_seq"}, 422), ({"order": "asc"}, 422),
    ({"export": "csv"}, 422), ({"total": "true"}, 422), ({"fields": "reason"}, 422), ({"reason": "x"}, 422),
    ([("action", "organisation.created"), ("action", "organisation.updated")], 422),  # a repeated parameter
    ([("limit", "5"), ("limit", "100")], 422)]


@pytest.mark.parametrize("params, status", BAD, ids=[str(p) for p, _ in BAD])
def test_an_invalid_filter_is_refused_and_writes_nothing(client, sa, params, status):
    reads, refusals = len(_reads(sa["id"])), len(_refusals(sa["id"]))
    r = client.get(LIST, headers=sa["headers"], params=params)
    assert r.status_code == status, r.text
    if status == 400:
        assert r.json()["detail"]["error"] == "invalid_cursor"
    assert (len(_reads(sa["id"])), len(_refusals(sa["id"]))) == (reads, refusals)  # no read record, no refusal


# --------------------------------------------------------------------------------------------- pages and the cursor
@pytest.fixture(scope="module")
def sixty(client, accounts) -> list[str]:
    """60 listed platform records in day 5's window, in 20 groups of 3 sharing a record_seq, with an unlisted record
    after each group; the listed IDs, newest first."""
    at, _ = _day(5)
    specs = []
    for g in range(20):
        for k in range(3):
            specs.append({**_rec("platform.organisation_registry_read", None, PLAT,
                                 at + timedelta(minutes=4 * g + k), object_type="OrganisationRegistry"),
                          "tie": k > 0})
        specs.append(_rec("auth.step_up_action", None, PLAT, at + timedelta(minutes=4 * g + 3), object_type="Actor"))
    _plant(*specs)
    ids = _expected(10 ** 15, window=_day(5))
    assert len(ids) == 60
    return ids


def test_pages_hold_50_records_by_default_and_100_at_most(client, sa, sixty):
    first = _page(client, sa, **_window(5))
    assert (len(first["items"]), first["page"]["limit"], first["page"]["has_more"]) == (50, 50, True)
    assert _ids(first["items"]) == sixty[:50]
    every = _page(client, sa, **_window(5), limit=100)
    assert (len(every["items"]), every["page"]["has_more"], every["page"]["next_cursor"]) == (60, False, None)
    assert _ids(every["items"]) == sixty
    one = _page(client, sa, **_window(5), limit=1)
    assert _ids(one["items"]) == sixty[:1] and one["page"]["has_more"] is True
    assert client.get(LIST, headers=sa["headers"], params={**_window(5), "limit": 101}).status_code == 422


@pytest.mark.parametrize("size", [1, 7, 50])
def test_walking_every_page_lists_each_record_once_in_the_fixed_order(client, sa, sixty, size):
    items, pages, _ = _walk(client, sa, **_window(5), limit=size)
    assert _ids(items) == sixty  # no gap, no duplicate; record_seq DESC then id DESC, ties split across pages
    assert pages == -(-60 // size)
    seqs = [(i["record_seq"], i["id"]) for i in items]
    assert seqs == sorted(seqs, reverse=True)


def test_records_written_after_a_listing_began_never_enter_it(client, sa, accounts):
    at, _ = _day(6)
    _plant(*(_rec("platform.organisation_registry_read", None, PLAT, at + timedelta(minutes=m),
                  object_type="OrganisationRegistry") for m in range(10)))
    first = _page(client, sa, **_window(6), limit=3)
    pinned = first["page"]["watermark"]["record_seq"]
    later = _plant(*(_rec("platform.organisation_registry_read", None, PLAT, at + timedelta(minutes=30 + m),
                          object_type="OrganisationRegistry") for m in range(5)))  # newer, inside the same window
    items, cursor = first["items"], first["page"]["next_cursor"]
    for _ in range(4):  # 10 records in pages of 3: three more pages; a cursor that does not move on fails below
        if not cursor:
            break
        body = _page(client, sa, **_window(6), limit=3, cursor=cursor)
        assert body["page"]["watermark"]["record_seq"] == pinned
        items, cursor = items + body["items"], body["page"]["next_cursor"]
    assert cursor is None
    assert _ids(items) == _expected(pinned, window=_day(6)) and len(items) == 10
    assert not set(later) & set(_ids(items))
    fresh, _, _ = _walk(client, sa, **_window(6), limit=3)  # a new listing has them, first
    assert _ids(fresh)[:5] == later[::-1] and len(fresh) == 15


def test_an_altered_cursor_or_one_presented_with_other_filters_is_refused(client, sa, sixty):
    first = _page(client, sa, **_window(5), limit=7)
    cursor = first["page"]["next_cursor"]
    body, sig = cursor.split(".", 1)
    reads = len(_reads(sa["id"]))
    flip = lambda s, i: s[:i] + ("A" if s[i] != "A" else "B") + s[i + 1:]  # noqa: E731  (never the last character)
    for altered in (f"{flip(body, 5)}.{sig}", f"{flip(body, len(body) - 3)}.{sig}", f"{body}.{flip(sig, 2)}",
                    body, f"{sig}.{body}", f"{body}.{sig}.{sig}"):
        r = client.get(LIST, headers=sa["headers"], params={**_window(5), "limit": 7, "cursor": altered})
        assert (r.status_code, r.json()["detail"]["error"]) == (400, "invalid_cursor"), altered
    for other in ({"limit": 8}, {"scope": PLATFORM}, {"action": "platform.organisation_registry_read"}, {}):
        params = {**({} if other == {} else _window(5)), "limit": 7, **other, "cursor": cursor}
        r = client.get(LIST, headers=sa["headers"], params=params)
        assert (r.status_code, r.json()["detail"]["error"]) == (400, "invalid_cursor"), other
    assert len(_reads(sa["id"])) == reads  # refused cursors write nothing
    r = client.get(LIST, headers=sa["headers"], params={**_window(5), "limit": 7, "cursor": cursor})
    assert r.status_code == 200 and _ids(r.json()["items"]) == sixty[7:14]  # the cursor itself still serves


def test_a_cursor_expires_after_an_hour(client, sa, sixty, monkeypatch):
    from app import pagination
    first = _page(client, sa, **_window(5), limit=7)
    expiry = _cursor_body(first["page"]["next_cursor"])["e"]
    assert 3590 <= expiry - time.time() <= 3601
    monkeypatch.setattr(pagination, "CURSOR_TTL_SECONDS", 0)  # cursors issued now are already an hour old
    stale = _page(client, sa, **_window(5), limit=7)["page"]["next_cursor"]
    r = client.get(LIST, headers=sa["headers"], params={**_window(5), "limit": 7, "cursor": stale})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "cursor_expired")


def test_a_cursor_serves_only_the_super_admin_it_was_issued_to(client, sa, sb, sixty):
    params = {**_window(5), "limit": 7}
    cursor = _page(client, sa, **params)["page"]["next_cursor"]
    reads, refusals = len(_reads(sb["id"])), len(_refusals(sb["id"]))
    r = client.get(LIST, headers=sb["headers"], params={**params, "cursor": cursor})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "invalid_cursor")
    assert (len(_reads(sb["id"])), len(_refusals(sb["id"]))) == (reads, refusals)
    own = _page(client, sb, **params)["page"]["next_cursor"]
    assert _ids(_page(client, sb, **params, cursor=own)["items"]) == sixty[7:14]
    r = client.get(LIST, headers=sa["headers"], params={**params, "cursor": own})
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "invalid_cursor")


# ------------------------------------------------------------------------------------------------------- recording
def test_one_read_record_per_listing_written_with_its_first_page(client, sa, sixty):
    before = len(_reads(sa["id"]))
    first = _page(client, sa, **_window(5), limit=20)
    assert len(_reads(sa["id"])) == before + 1
    second = _page(client, sa, **_window(5), limit=20, cursor=first["page"]["next_cursor"])
    _page(client, sa, **_window(5), limit=20, cursor=second["page"]["next_cursor"])
    assert len(_reads(sa["id"])) == before + 1  # later pages are the same listing
    _page(client, sa, **_window(5), limit=20)
    assert len(_reads(sa["id"])) == before + 2  # a new listing


def test_a_listing_never_includes_its_own_read_record_and_the_next_one_does(client, sa):
    params = {"action": "platform.audit_read", "actor_id": sa["id"]}
    first = _page(client, sa, **params)
    own = _reads(sa["id"])[-1]
    assert own.record_seq > first["page"]["watermark"]["record_seq"]
    assert own.id not in _ids(first["items"])
    second = _page(client, sa, **params)
    assert _ids(second["items"])[0] == own.id
    assert _reads(sa["id"])[-1].id not in _ids(second["items"])
    assert _ids(second["items"]) == _expected(second["page"]["watermark"]["record_seq"], **params)[:50]


def test_the_read_record_is_a_platform_record_naming_the_filters_and_the_organisation_only(client, sa, sixty):
    from app.db import CELL_ID
    body = _page(client, sa, **_window(5), tenant_id=T_P, category="account", limit=5)
    rec = _reads(sa["id"])[-1]
    assert (rec.tenant_id, rec.actor_id, rec.actor_type, rec.object_type, rec.object_id, rec.prior_state,
            rec.new_state) == (None, sa["id"], "HUMAN", "PlatformAudit", CELL_ID, None, None)
    assert rec.correlation_id  # the request it was recorded in (tests/test_request_correlation.py)
    assert rec.reason == (f"{len(body['items'])} record(s) on the first page; filters: category, tenant_id, "
                          f"recorded_from, recorded_to; organisation {T_P}")
    _page(client, sa, **_window(5), limit=5)
    assert _reads(sa["id"])[-1].reason == ("5 record(s) on the first page, more available; filters: recorded_from, "
                                           "recorded_to")
    _page(client, sa, actor_id=PLAT, object_id=f"cr-{TAG}", action="content.verify")
    reason = _reads(sa["id"])[-1].reason
    assert reason.endswith("filters: action, actor_id, object_id") and PLAT not in reason and TAG not in reason
    _page(client, sa, limit=1)
    assert _reads(sa["id"])[-1].reason == "1 record(s) on the first page, more available; no filters"


# ------------------------------------------------------------------------------------------- cost and the database
def test_a_page_is_a_fixed_number_of_statements(client, sa, sixty):
    def run(**params):
        with _statements() as seen:
            body = _page(client, sa, **_window(5), **params)
        audit = [s for s, _ in seen if "platform_audit_event" in s]
        return body, len(seen), audit

    _, one, audit_one = run(limit=1)
    first, many, audit_many = run(limit=100)
    assert len(first["items"]) == 60 and one == many  # the same statements for 1 record or 60
    for audit in (audit_one, audit_many):  # one page query and the listing's record, nothing per record
        assert [s.lstrip().split()[0].upper() for s in audit] == ["SELECT", "INSERT"]
    cursor = _page(client, sa, **_window(5), limit=7)["page"]["next_cursor"]
    with _statements() as seen:
        _page(client, sa, **_window(5), limit=7, cursor=cursor)
    assert [s.lstrip().split()[0].upper() for s, _ in seen if "platform_audit_event" in s] == ["SELECT"]


def test_the_listing_reads_inside_its_signed_capability_and_records_outside_it(client, sa, sixty, monkeypatch):
    from app.routers import platform_audit as pa
    real, state, entered = pa.capability, {"inside": False}, []

    @contextmanager
    def spy(db, name):
        entered.append(name)
        with real(db, name):
            state["inside"] = True
            try:
                yield
            finally:
                state["inside"] = False

    monkeypatch.setattr(pa, "capability", spy)
    with _statements(state) as seen:
        _page(client, sa, **_window(5), limit=5)
    assert entered == ["platform_audit_read"]
    feed = [(s.lstrip().split()[0].upper(), inside) for s, inside in seen if "platform_audit_event" in s]
    assert feed == [("SELECT", True), ("INSERT", False)]


def test_postgresql_shows_organisation_records_only_through_the_t15_policies(client, sa, world):
    """Row-level security below the API, as the runtime role with the Super Admin's signed context: outside the
    capability no organisation record is readable (tenant isolation, unchanged); inside it, only the D3-listed ones, and
    before the T15 migration none at all (fail closed). Platform records stay readable to a platform principal (0007);
    the guard narrows them inside the capability once the migration is applied."""
    from app.db import IS_POSTGRES, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    from app.routers.platform_audit import CAPABILITY
    tid, policies = world["tenant_id"], _org_records_listed()

    def readable(flags, where: str, **params) -> set[str]:
        with engine.connect() as conn, conn.begin():
            stamp(conn, None, actor=sa["id"], flags=flags)
            return set(conn.execute(text(f"SELECT id FROM platform_audit_event WHERE {where}"), params).scalars())

    stored = _stored(tenant_id=tid)
    assert {"organisation.created", "organisation.admin_revoked"} <= {e.action for e in stored}
    assert readable((), "tenant_id = :t", t=tid) == set()
    assert readable(("auth",), "tenant_id = :t", t=tid) == set()  # no other capability opens them
    assert readable((CAPABILITY,), "tenant_id = :t", t=tid) == set(_expected(10 ** 15, tenant_id=tid))
    if not policies:
        assert readable((CAPABILITY,), "tenant_id = :t", t=tid) == set()
    own = {e.id for e in _stored(actor_id=sa["id"]) if e.tenant_id is None}
    assert readable((), "tenant_id IS NULL AND actor_id = :a", a=sa["id"]) == own
    inside = readable((CAPABILITY,), "tenant_id IS NULL AND actor_id = :a", a=sa["id"])
    assert inside == (set(_expected(10 ** 15, actor_id=sa["id"])) & own if policies else own)
    assert own - set(_expected(10 ** 15, actor_id=sa["id"]))  # its Tier 2 platform records (sign-in, key, ...)
    items, _, pinned = _walk(client, sa, tenant_id=tid)
    assert _ids(items) == _expected(pinned, tenant_id=tid)
    assert bool(items) == policies


# ---------------------------------------------------------------------------------------------------------- unchanged
def test_the_organisations_own_audit_routes_are_unchanged(client, sa, world):
    """GET /api/audit and /api/audit-events still serve an organisation's readers their organisation's complete records
    (reason included) and nothing of the platform's; the Super Admin is still refused there. The organisation record
    still carries its own administrative history."""
    for path in ("/api/audit", "/api/audit-events"):
        assert _refused(client, path, sa["id"], sa["headers"]) == ["MISSING_PERMISSION"], path
    r = client.get("/api/audit-events", headers=H("actor-cco"), params={"limit": 200})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert items and {i["tenant_id"] for i in items} == {TENANT} and "reason" in items[0]
    assert not {"platform.audit_read", "platform.organisation_registry_read"} & {i["action"] for i in items}
    legacy = client.get("/api/audit", headers=H("actor-cco"), params={"limit": 200})
    assert legacy.status_code == 200 and {i["tenant_id"] for i in legacy.json()} == {TENANT}
    record = client.get(f"/api/platform/organisations/{world['tenant_id']}", headers=sa["headers"]).json()
    history = {e["action"] for e in record["admin_events"]}
    assert {"organisation.created", "organisation.admin_revoked"} <= history
    assert "platform.audit_read" not in history and all("reason" in e for e in record["admin_events"])
