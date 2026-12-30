"""GET /dashboard/tab-counts below the API (T2): PostgreSQL row-level security keeps each organisation's tab counts to
that organisation, whatever the counts' own queries ask for. PostgreSQL only.

The route filters every query to the signed-in organisation (tests/test_dashboard_tab_counts.py). These tests prove that
the database enforces the same boundary underneath, as the API connects: a session from the API's session factory
(app.db.SessionLocal, as get_db) with the database context the API signs for a request (set_principal, migration 0007).

  1. The runtime role the API connects as is not a superuser and cannot bypass row-level security: no BYPASSRLS, no
     membership of a role with either attribute, and no ownership of a table the tab counts read.
  2. Every organisation table the tab counts read has row-level security enabled and forced, and a permissive read
     policy that applies to the runtime role and admits only the organisation in the signed database context; no read
     policy that applies to it is unconditional. The 14 tables the counts read are pinned and compared with the
     statements they send.
  3. Run in organisation A's database context with its organisation filter set to B, every count is zero, and a query
     for B's rows by tenant_id finds none in any of the 14 tables; with A's own filter the counts are the API's; with no
     organisation in the database context every count is zero; B's own context gives B's counts.

tests/test_tenant_security.py and tests/test_rls_coverage.py cover every table's policies and forced row-level security;
this module ties them to the tab counts' own reads, as tests/test_dashboard_summary_rls.py does for the summary. The skip
reason must stay exactly "PostgreSQL-only" (the CI backend-unit gate allows only that skip); the backend-postgres
full-suite gate requires these tests to run and pass (--require test_dashboard_tab_counts_rls in
.github/workflows/ci.yml).
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from test_dashboard_summary import DAY, NOW, _evidence, _exception, _issue, _one_of_each, _org
from test_dashboard_tab_counts import _conflict, _counts, _hold, _invitation, _principal, _risk

# The organisation tables (each has a tenant_id column) GET /dashboard/tab-counts reads, as its statements show (test 2).
TAB_COUNT_TABLES = (
    "applicability_determination_revision", "applicability_evaluation", "assurance_compensation_event",
    "assurance_compensation_revision", "assurance_exception_revision", "assurance_issue",
    "assurance_obligation_instance_revision", "evidence_artifact", "evidence_conflict", "evidence_ipe_anomaly",
    "evidence_legal_hold_revision", "governance_risk_acceptance_revision", "org_actor", "org_invitation")
# The API's login role (migration 0007, RUNTIME_LOGIN): a member of assure_app_rw, which the policies name.
RUNTIME_ROLE = "assure_app"
# The figures that count the one record of each kind the fixture records for each organisation.
ONE_OF_EACH = (("exceptions", "pending"), ("compensations", "pending"), ("issues", "open"),
               ("risk_acceptances", "in_force"), ("evidence_conflicts", "open"), ("ipe_anomalies", "undecided"),
               ("legal_holds", "active"), ("decisions", "awaiting_attestation"), ("obligations", "adopted"),
               ("people", "active"), ("invitations", "open"))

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
    """Organisations A and B, each with an Organisation Admin (given every count) and one counted record of every kind
    beside records each count must leave out (test_dashboard_summary._one_of_each and the tab counts' own records); B
    has one more open issue, exception request, open conflict and active person."""
    a, b = _org("tcrls-a", owner=["TENANT_OWNER"]), _org("tcrls-b", owner=["TENANT_OWNER"])
    for t in (a, b):
        _one_of_each(t)
        _risk(t, NOW - DAY)
        _risk(t, NOW - 30 * DAY, NOW - DAY)  # expired: not counted
        _conflict(t)
        _conflict(t, "RESOLVED")
        _hold(t, _evidence(t, NOW + 300 * DAY))
        _invitation(t)
        _invitation(t, "REVOKED")
    _issue(b, "CRITICAL")
    _exception(b, b["cco"])
    _conflict(b)
    _principal(b)
    return a, b


# ------------------------------------------------------------------------------------------------------------- helpers
def _viewer(org: dict) -> tuple:
    """The organisation's Organisation Admin as the API resolves them for a request: their actor and organisation-wide
    permissions (Ctx.perms), read in their own organisation's database context."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, org["tenant"], org["owner"])
        actor = db.get(Actor, org["owner"])
        perms = frozenset(Ctx(db=db, actor=actor).perms())
        return SimpleNamespace(actor_id=actor.actor_id, actor_type=actor.actor_type), perms


def _counts_below_the_api(context: str | None, asked: str, viewer: tuple) -> dict:
    """GET /dashboard/tab-counts' own counting function, every section, run as the API runs it: a session from the API's
    session factory, the database context the API signs for the viewer's request (set_principal; no organisation and no
    principal when `context` is None), and the viewer's actor and permissions. Only the organisation filter differs: the
    API takes it from the signed-in actor (Ctx.tenant); here it is `asked`, so every query explicitly requests that
    organisation's records. Encoded as the API encodes its response."""
    from fastapi.encoders import jsonable_encoder
    from app.db import SessionLocal, set_principal
    from app.routers.dashboard import TAB_LISTS, tab_count_figures
    actor, perms = viewer
    with SessionLocal() as db:
        set_principal(db, context, actor.actor_id if context else None)
        return jsonable_encoder(tab_count_figures(db, asked, actor, set(perms), list(TAB_LISTS)))


def _positive(counts: dict) -> list[str]:
    """Every count above zero in a tab-counts response, by section and figure."""
    return [f"{section}.{figure}" for section, figures in counts["counts"].items()
            for figure, n in figures.items() if n > 0]


def _without_instant(r: dict) -> dict:
    return {k: v for k, v in r.items() if k != "as_of"}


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
            {"t": list(TAB_COUNT_TABLES)}).all())
    assert role == pg.url.username == RUNTIME_ROLE  # the role the API's database URL names
    assert (superuser, bypass) == (False, False)
    assert elevated == []
    assert sorted(owner) == sorted(TAB_COUNT_TABLES) and not any(owner.values())  # an owner could turn RLS off


def test_every_organisation_table_the_tab_counts_read_has_forced_rls_and_a_policy_for_its_own_organisation(pg, orgs):
    a, _ = orgs
    viewer = _viewer(a)
    with _statements(pg) as sent:
        counts = _counts_below_the_api(a["tenant"], a["tenant"], viewer)["counts"]
    assert all(counts[section][figure] >= 1 for section, figure in ONE_OF_EACH)  # every kind of record was read
    with pg.connect() as c:
        tables = {name: (enabled, forced, tenant) for name, enabled, forced, tenant in c.execute(_TABLES).all()}
        held = set(c.execute(_HELD).scalars())
        policies = c.execute(_POLICIES, {"t": list(TAB_COUNT_TABLES)}).all()
    sql = "\n".join(sent)
    read = {t for t in tables if re.search(rf"\b{re.escape(t)}\b", sql)}
    assert sorted(t for t in read if tables[t][2]) == sorted(TAB_COUNT_TABLES)  # the organisation tables counted
    assert RUNTIME_ROLE in held
    for t in TAB_COUNT_TABLES:
        assert tables[t] == (True, True, True), t  # an organisation table; row-level security enabled and forced
        reads = [(name, qual) for table, name, permissive, cmd, roles, qual in policies
                 if table == t and permissive == "PERMISSIVE" and cmd in ("SELECT", "ALL")
                 and ("public" in roles or held & set(roles))]
        assert any("assure_current_tenant()" in qual and "IS NULL" not in qual for _, qual in reads), (t, reads)
        assert all(qual.strip() not in ("", "true") for _, qual in reads), (t, reads)


def test_organisation_a_cannot_count_organisation_b_records_even_when_its_query_asks_for_them(client, orgs):
    from app.db import AdminSession, SessionLocal, set_principal
    a, b = orgs
    va, vb = _viewer(a), _viewer(b)
    api_a, api_b = _counts(client, a["owner"]), _counts(client, b["owner"])

    # 1. A's context, asking for A: A's own counts, exactly as the API gives them, one of each kind.
    own = _counts_below_the_api(a["tenant"], a["tenant"], va)
    assert _without_instant(own) == _without_instant(api_a)
    assert all(own["counts"][section][figure] == 1 for section, figure in ONE_OF_EACH if section != "people")
    assert own["counts"]["people"]["active"] == 2  # the CCO and the Organisation Admin

    # 2. A's context, every query explicitly asking for B: every count is zero.
    assert _positive(_counts_below_the_api(a["tenant"], b["tenant"], va)) == []

    # 3. No organisation in the database context: every count is zero, whichever organisation the queries ask for.
    for asked in (a["tenant"], b["tenant"]):
        assert _positive(_counts_below_the_api(None, asked, va)) == []

    # 4. B's context, asking for B: B's own counts (one more open issue, exception request, conflict and person than A).
    theirs = _counts_below_the_api(b["tenant"], b["tenant"], vb)
    assert _without_instant(theirs) == _without_instant(api_b)
    for section, figure in (("issues", "open"), ("exceptions", "pending"), ("evidence_conflicts", "open"),
                            ("people", "active")):
        assert theirs["counts"][section][figure] == own["counts"][section][figure] + 1, section

    # 5. Table by table, a query for B's rows by tenant_id finds none in A's context or with no organisation in the
    #    context, and in B's own context exactly the rows stored for B.
    def rows_of_b(db) -> dict:
        return {t: db.execute(text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": b["tenant"]}).scalar_one()
                for t in TAB_COUNT_TABLES}

    with AdminSession() as db:  # the migration role: every row
        stored = rows_of_b(db)
    seen = {}
    for context, actor in ((a["tenant"], a["owner"]), (None, None), (b["tenant"], b["owner"])):
        with SessionLocal() as db:
            set_principal(db, context, actor)
            seen[context] = rows_of_b(db)
    assert seen[a["tenant"]] == seen[None] == dict.fromkeys(TAB_COUNT_TABLES, 0)
    assert seen[b["tenant"]] == stored and all(stored.values()), stored  # B has rows in every one of the tables
