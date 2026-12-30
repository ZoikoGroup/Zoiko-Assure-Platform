"""GET /dashboard/summary below the API (T1): PostgreSQL row-level security keeps each organisation's dashboard figures
to that organisation, whatever the summary's own queries ask for. PostgreSQL only.

The route filters every query to the signed-in organisation (tests/test_dashboard_summary.py). These tests prove that the
database enforces the same boundary underneath, as the API connects: a session from the API's session factory
(app.db.SessionLocal, as get_db) with the database context the API signs for a request (set_principal, migration 0007).

  1. The runtime role the API connects as is not a superuser and cannot bypass row-level security: no BYPASSRLS, no
     membership of a role with either attribute, and no ownership of a table the dashboard reads.
  2. Every organisation table the dashboard reads has row-level security enabled and forced, and a permissive read
     policy that applies to the runtime role and admits only the organisation in the signed database context; no read
     policy that applies to it is unconditional. The 20 tables GET /dashboard/summary reads are pinned and compared with
     the statements it sends; GET /dashboard also reads evidence_tenant_ledger_head, and GET /dashboard/tab-counts, in the
     same module, four more (25 in all; tests/test_dashboard_tab_counts_rls.py ties those counts to their own reads).
  3. Run in organisation A's database context with its organisation filter set to B, the summary returns none of B's
     records, and a query for B's rows by tenant_id finds none in any of the 25 tables; with A's own filter it returns
     A's records exactly as the API does; with no organisation in the database context it returns nothing; B's own
     context returns B's records.

tests/test_tenant_security.py and tests/test_rls_coverage.py cover every table's policies and forced row-level security;
this module ties them to the dashboard's own reads. The skip reason must stay exactly "PostgreSQL-only" (the CI
backend-unit gate allows only that skip); the backend-postgres full-suite gate requires these tests to run and pass
(--require test_dashboard_summary_rls in .github/workflows/ci.yml).
"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from test_dashboard_summary import _exception, _issue, _one_of_each, _org, _summary

# The organisation tables (each has a tenant_id column) GET /dashboard/summary reads, as its statements show (test 2).
SUMMARY_TABLES = (
    "applicability_determination_revision", "applicability_evaluation", "applicability_fact_request",
    "assurance_compensation_event", "assurance_compensation_revision", "assurance_control_evaluation",
    "assurance_control_implementation_revision", "assurance_control_test_policy_version", "assurance_exception_revision",
    "assurance_issue", "assurance_obligation_instance_revision", "assurance_obligation_occurrence", "assurance_snapshot",
    "assurance_test_run", "evidence_artifact", "evidence_ipe_anomaly", "evidence_ledger_event", "org_legal_entity",
    "org_subject_registry", "platform_outbox_event")
# With the ledger heads GET /dashboard reads, and the people, invitations, conflicts and risk acceptances GET
# /dashboard/tab-counts (T2) counts: every organisation table of the dashboard's models (routers/dashboard.py,
# engines/control_status.py).
DASHBOARD_TABLES = SUMMARY_TABLES + ("evidence_tenant_ledger_head", "evidence_conflict",
                                     "governance_risk_acceptance_revision", "org_actor", "org_invitation")
# The API's login role (migration 0007, RUNTIME_LOGIN): a member of assure_app_rw, which the policies name.
RUNTIME_ROLE = "assure_app"
# The figures that count the one open record of each kind test_dashboard_summary._one_of_each records.
ONE_OF_EACH = (("issues", "open"), ("controls", "needs_action"), ("evidence", "gaps"), ("evidence", "missing"),
               ("evidence", "stale"), ("obligation_occurrences", "overdue"), ("decisions", "awaiting_attestation"),
               ("approvals", "pending"), ("ipe_anomalies", "undecided"), ("fact_requests", "open"))

_TABLES = text(
    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, EXISTS (SELECT 1 FROM pg_attribute a "
    "WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped) FROM pg_class c "
    "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')")
_POLICIES = text("SELECT tablename, policyname, permissive, cmd, roles::text[], coalesce(qual, '') FROM pg_policies "
                 "WHERE schemaname = 'public' AND tablename = ANY(:t)")
# The roles whose privileges the current role has (itself included): the roles a policy applies to it through.
_HELD = text("SELECT rolname FROM pg_roles WHERE pg_has_role(current_user, oid, 'USAGE')")


# ------------------------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def pg(client):  # the client fixture migrates, provisions and seeds this session's database first
    from app.db import IS_POSTGRES, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return engine


@pytest.fixture(scope="module")
def orgs(pg):
    """Organisations A and B, each with one open record of every kind the summary counts and one closed or decided record
    of each that it must not (test_dashboard_summary._one_of_each); B has one more open issue and exception request."""
    a, b = _org("rls-a"), _org("rls-b")
    _one_of_each(a)
    _one_of_each(b)
    _issue(b, "CRITICAL")
    _exception(b, b["cco"])
    return a, b


# ------------------------------------------------------------------------------------------------------------- helpers
def _viewer(org: dict) -> tuple:
    """The organisation's CCO as the API resolves them for a request: their actor and organisation-wide permissions
    (Ctx.perms), read in their own organisation's database context."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, org["tenant"], org["cco"])
        actor = db.get(Actor, org["cco"])
        perms = frozenset(Ctx(db=db, actor=actor).perms())
        return SimpleNamespace(actor_id=actor.actor_id, actor_type=actor.actor_type), perms


def _summary_below_the_api(context: str | None, asked: str, viewer: tuple) -> dict:
    """GET /dashboard/summary's own function, run as the API runs it: a session from the API's session factory, the
    database context the API signs for the viewer's request (set_principal; no organisation and no principal when
    `context` is None), and the viewer's actor and permissions. Only the organisation filter differs: the API takes it
    from the signed-in actor (Ctx.tenant); here it is `asked`, so every query explicitly requests that organisation's
    records. Encoded as the API encodes its response."""
    from fastapi.encoders import jsonable_encoder
    from app.db import SessionLocal, set_principal
    from app.routers.dashboard import summary
    actor, perms = viewer
    with SessionLocal() as db:
        set_principal(db, context, actor.actor_id if context else None)
        return jsonable_encoder(summary(SimpleNamespace(db=db, tenant=asked, actor=actor, perms=lambda: set(perms))))


def _visible(x, path: str = "") -> list[str]:
    """Every organisation figure or record in a summary response, by path: each positive count and each non-empty list of
    records. Not organisation data: the instant and watermark (as_of), the item limit and the texts. test_runs_by_month
    always lists its six months, so its counts are what is looked at."""
    if isinstance(x, dict):
        return [p for k, v in x.items() if path or k not in ("as_of", "item_limit") for p in _visible(v, f"{path}.{k}")]
    if isinstance(x, list):
        if path == ".test_runs_by_month":
            return [p for i, month in enumerate(x) for p in _visible(month, f"{path}[{i}]")]
        return [path] if x else []
    return [path] if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else []


def _comparable(r: dict) -> dict:
    """A summary response without its instant and watermark (as_of), and its recent events in a fixed order: events with
    the same record_seq tie in the route's ordering."""
    return {**{k: v for k, v in r.items() if k != "as_of"},
            "recent_events": sorted(r["recent_events"], key=lambda e: json.dumps(e, sort_keys=True))}


@contextmanager
def _statements(engine):
    """The SQL text of every statement sent through `engine` inside the block."""
    sent: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        sent.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", record)


# --------------------------------------------------------------------------------------------------------------- tests
def test_the_api_connects_as_the_runtime_role_which_cannot_bypass_row_level_security(pg):
    from app.db import SessionLocal
    with SessionLocal() as db:  # the API's own session factory (get_db)
        role, superuser, bypass = db.execute(text(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one()
        # itself, and every role whose privileges it has or that it may SET ROLE to
        elevated = db.execute(text("SELECT rolname FROM pg_roles WHERE pg_has_role(current_user, oid, 'MEMBER') "
                                   "AND (rolsuper OR rolbypassrls)")).scalars().all()
        owner = dict(db.execute(text(
            "SELECT relname, pg_has_role(current_user, relowner, 'MEMBER') FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') AND relname = ANY(:t)"),
            {"t": list(DASHBOARD_TABLES)}).all())
    assert role == pg.url.username == RUNTIME_ROLE  # the role the API's database URL names
    assert (superuser, bypass) == (False, False)
    assert elevated == []
    assert sorted(owner) == sorted(DASHBOARD_TABLES) and not any(owner.values())  # an owner could turn RLS off


def test_every_organisation_table_the_dashboard_reads_has_forced_rls_and_a_policy_for_its_own_organisation(pg, orgs):
    import app.engines.control_status as control_status
    import app.routers.dashboard as dashboard
    a, _ = orgs
    models = {v for module in (dashboard, control_status) for v in vars(module).values()
              if isinstance(v, type) and hasattr(v, "__table__")}
    assert sorted(m.__tablename__ for m in models if "tenant_id" in m.__table__.c) == sorted(DASHBOARD_TABLES)
    viewer = _viewer(a)
    with _statements(pg) as sent:
        figures = _summary_below_the_api(a["tenant"], a["tenant"], viewer)
    assert all(figures[kind][figure] >= 1 for kind, figure in ONE_OF_EACH)  # every kind of record was read
    with pg.connect() as c:
        tables = {name: (enabled, forced, tenant) for name, enabled, forced, tenant in c.execute(_TABLES).all()}
        held = set(c.execute(_HELD).scalars())
        policies = c.execute(_POLICIES, {"t": list(DASHBOARD_TABLES)}).all()
    sql = "\n".join(sent)
    read = {t for t in tables if re.search(rf"\b{re.escape(t)}\b", sql)}
    assert sorted(t for t in read if tables[t][2]) == sorted(SUMMARY_TABLES)  # the organisation tables the summary reads
    assert RUNTIME_ROLE in held
    for t in DASHBOARD_TABLES:
        assert tables[t] == (True, True, True), t  # an organisation table; row-level security enabled and forced
        reads = [(name, qual) for table, name, permissive, cmd, roles, qual in policies
                 if table == t and permissive == "PERMISSIVE" and cmd in ("SELECT", "ALL")
                 and ("public" in roles or held & set(roles))]
        assert any("assure_current_tenant()" in qual and "IS NULL" not in qual for _, qual in reads), (t, reads)
        assert all(qual.strip() not in ("", "true") for _, qual in reads), (t, reads)


def test_organisation_a_cannot_retrieve_organisation_b_records_even_when_its_query_asks_for_them(client, orgs):
    from app.db import AdminSession, SessionLocal, set_principal
    a, b = orgs
    va, vb = _viewer(a), _viewer(b)
    api_a, api_b = _summary(client, a["cco"]), _summary(client, b["cco"])

    # 1. A's context, asking for A: A's own records, exactly as the API returns them, one of each kind.
    own = _summary_below_the_api(a["tenant"], a["tenant"], va)
    assert _comparable(own) == _comparable(api_a)
    assert all(own[kind][figure] >= 1 for kind, figure in ONE_OF_EACH), {f: own[f[0]][f[1]] for f in ONE_OF_EACH}
    assert [e["entity_id"] for e in own["entities"]] == [a["entity"]]

    # 2. A's context, every query explicitly asking for B: none of B's records.
    assert _visible(_summary_below_the_api(a["tenant"], b["tenant"], va)) == []

    # 3. No organisation in the database context: nothing, whichever organisation the queries ask for.
    for asked in (a["tenant"], b["tenant"]):
        assert _visible(_summary_below_the_api(None, asked, va)) == []

    # 4. B's context, asking for B: B's own records (one more open issue and exception request than A).
    theirs = _summary_below_the_api(b["tenant"], b["tenant"], vb)
    assert _comparable(theirs) == _comparable(api_b)
    assert theirs["issues"]["open"] == own["issues"]["open"] + 1
    assert theirs["approvals"]["exceptions"]["pending"] == own["approvals"]["exceptions"]["pending"] + 1 == 2

    # 5. Table by table, a query for B's rows by tenant_id finds none in A's context or with no organisation in the
    #    context, and in B's own context exactly the rows stored for B.
    def rows_of_b(db) -> dict:
        return {t: db.execute(text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": b["tenant"]}).scalar_one()
                for t in DASHBOARD_TABLES}

    with AdminSession() as db:  # the migration role: every row
        stored = rows_of_b(db)
    seen = {}
    for context, actor in ((a["tenant"], a["cco"]), (None, None), (b["tenant"], b["cco"])):
        with SessionLocal() as db:
            set_principal(db, context, actor)
            seen[context] = rows_of_b(db)
    assert seen[a["tenant"]] == seen[None] == dict.fromkeys(DASHBOARD_TABLES, 0)
    assert seen[b["tenant"]] == stored and sum(stored.values()) > 0
