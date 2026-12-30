"""The paged organisation lists below the API (T3): PostgreSQL row-level security keeps every page, every cursor and
every total to the organisation in the database context, whatever the list's own queries ask for. PostgreSQL only.

Each list filters its queries to the signed-in organisation (tests/test_org_list_pagination.py). These tests prove that
the database enforces the same boundary underneath, as the API connects: a session from the API's session factory
(app.db.SessionLocal, as get_db) with the database context the API signs for a request (set_principal, migration 0007).
The lists: GET /exceptions, /compensations, /issues, /risk-acceptances, /ipe/anomalies, /ipe/source-runs,
/org/subjects, /packages, /fact-requests and /actors, each called as its own route function with every parameter given.

  1. The runtime role the API connects as is not a superuser and cannot bypass row-level security: no BYPASSRLS, no
     membership of a role with either attribute, and no ownership of a table the lists read.
  2. Every organisation table the lists read, pages and totals alike, has row-level security enabled and forced, and a
     permissive read policy that applies to the runtime role and admits only the organisation in the signed database
     context; no read policy that applies to it is unconditional. The 15 tables are pinned and compared with the
     statements the lists send.
  3. Run in organisation A's database context with the list's organisation set to B, every list is empty, unpaged and
     paged, with a total of zero, and so is a page read with a valid cursor from B's own walk; a query for B's rows by
     tenant_id finds none in any of the 15 tables. With A's own organisation every list is the API's; with no
     organisation in the database context every list is empty; B's own context gives B's lists.

tests/test_tenant_security.py and tests/test_rls_coverage.py cover every table's policies and forced row-level security;
this module ties them to the paged lists' own reads, as tests/test_dashboard_tab_counts_rls.py does for the tab counts.
The skip reason must stay exactly "PostgreSQL-only" (the CI backend-unit gate allows only that skip); the
backend-postgres full-suite gate requires these tests to run and pass (--require test_org_list_pagination_rls in
.github/workflows/ci.yml).
"""
from __future__ import annotations

import re

import pytest
from sqlalchemy import text

from test_dashboard_summary import _org
from test_dashboard_tab_counts_rls import _HELD, _POLICIES, _TABLES, RUNTIME_ROLE, _statements
from test_org_list_pagination import LISTS, _ok

# The organisation tables (each has a tenant_id column) the paged lists read below the API, as their statements show
# (test 2): the lists' own rows, the rows their items name (a source run's evaluation and installation, a fact
# request's subject, a principal's organisation) and the role registry the directory's role filter reads.
LIST_TABLES = (
    "applicability_fact_request", "assurance_compensation_revision", "assurance_exception_revision", "assurance_issue",
    "assurance_issue_event", "evidence_ipe_anomaly", "evidence_ipe_evaluation", "evidence_package",
    "evidence_source_run", "governance_risk_acceptance_revision", "iam_role_assignment",
    "integration_connector_installation_revision", "org_actor", "org_subject_registry", "org_tenant")


def _routes() -> dict:
    """Each list's route function and its filters, every one given (FastAPI fills unset ones only for a request)."""
    from app.routers import applicability, assurance, core, evidence, integration
    return {
        "exceptions": (assurance.list_exceptions, {}),
        "compensations": (assurance.list_compensations, {}),
        "issues": (assurance.issues, {}),
        "risk_acceptances": (assurance.risks, {}),
        "ipe_anomalies": (integration.anomalies, {}),
        "source_runs": (integration.runs, {}),
        "subjects": (core.subjects, {"subject_type": None}),
        "packages": (evidence.packages, {}),
        "fact_requests": (applicability.fact_requests, {"status": None}),
        "actors": (core.actors, {"actor_type": None, "role": None, "q": None, "status": None}),
    }


# ------------------------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def pg(client):  # the client fixture migrates, provisions and seeds this session's database first
    from app.db import IS_POSTGRES, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return engine


def _created_events(t: dict) -> None:
    """Each of the organisation's issues with the CREATED event the engine records with every issue, in the same
    transaction (engines/governance.py), which the issues list reads to leave out an issue recorded after its pinned
    watermark. The list makers record the issue rows only."""
    from sqlalchemy import select
    from app.db import AdminSession
    from app.models import Issue, IssueEvent
    from app.platform import next_record_seq
    with AdminSession() as db:
        for i in db.execute(select(Issue).where(Issue.tenant_id == t["tenant"])).scalars().all():
            db.add(IssueEvent(issue_id=i.issue_id, tenant_id=i.tenant_id, event_type="CREATED", from_state=None,
                              to_state=i.state, actor_id="system", reason=i.title, owner_actor_id=i.owner_actor_id,
                              record_seq=next_record_seq(db)))
        db.commit()


@pytest.fixture(scope="module")
def orgs(pg):
    """Organisations A and B, each with a Chief Compliance Officer (who may read every list) and one row of every list,
    each issue with its CREATED event; B has a second row of every list, so each of B's lists has a next page at one row
    a page."""
    a, b = _org("lprls-a"), _org("lprls-b")
    for name, (_, _, make) in LISTS.items():
        make(a, 0)
        make(b, 0)
        make(b, 1)
    _created_events(a)
    _created_events(b)
    return a, b


# ------------------------------------------------------------------------------------------------------------- helpers
def _below_the_api(context: str | None, principal: str | None, asked: str, name: str, **params):
    """List `name`'s own route function, run as the API runs it: a session from the API's session factory and the
    database context the API signs for the principal's request (set_principal; no organisation and no principal when
    `context` is None). Only the list's organisation differs: the API takes it from the signed-in actor (Ctx.tenant,
    Ctx.actor.tenant_id); here it is `asked`, so every query explicitly requests that organisation's rows. Unpaged
    unless `params` page it; encoded as the API encodes its response."""
    from fastapi.encoders import jsonable_encoder
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    route, filters = _routes()[name]
    with SessionLocal() as db:
        set_principal(db, context, principal if context else None)
        ctx = Ctx(db=db, actor=Actor(actor_id=principal or "probe", tenant_id=asked, actor_type="HUMAN"))
        answer = route(**{**filters, "limit": None, "cursor": None, "include_total": False, **params, "ctx": ctx})
        return jsonable_encoder(answer)


def _page(context, principal, asked, name, **params) -> dict:
    return _below_the_api(context, principal, asked, name, limit=200, include_total=True, **params)


def _is_empty(page: dict) -> bool:
    return page["items"] == [] and page["page"]["total"] == 0 and page["page"]["has_more"] is False \
        and page["page"]["next_cursor"] is None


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
            {"t": list(LIST_TABLES)}).all())
    assert role == pg.url.username == RUNTIME_ROLE  # the role the API's database URL names
    assert (superuser, bypass) == (False, False)
    assert elevated == []
    assert sorted(owner) == sorted(LIST_TABLES) and not any(owner.values())  # an owner could turn RLS off


def test_every_organisation_table_the_lists_read_has_forced_rls_and_a_policy_for_its_own_organisation(pg, orgs):
    a, _ = orgs
    with _statements(pg) as sent:
        for name in LISTS:
            assert _below_the_api(a["tenant"], a["cco"], a["tenant"], name), name                 # unpaged, A's rows
            page = _page(a["tenant"], a["cco"], a["tenant"], name)                                # a page and its total
            assert page["items"] and page["page"]["total"] == len(page["items"]), name
        assert _page(a["tenant"], a["cco"], a["tenant"], "actors", role="CCO")["items"]           # the role filter
    with pg.connect() as c:
        tables = {name: (enabled, forced, tenant) for name, enabled, forced, tenant in c.execute(_TABLES).all()}
        held = set(c.execute(_HELD).scalars())
        policies = c.execute(_POLICIES, {"t": list(LIST_TABLES)}).all()
    sql = "\n".join(sent)
    read = {t for t in tables if re.search(rf"\b{re.escape(t)}\b", sql)}
    assert sorted(t for t in read if tables[t][2]) == sorted(LIST_TABLES)  # the organisation tables the lists read
    assert RUNTIME_ROLE in held
    for t in LIST_TABLES:
        assert tables[t] == (True, True, True), t  # an organisation table; row-level security enabled and forced
        reads = [(name, qual) for table, name, permissive, cmd, roles, qual in policies
                 if table == t and permissive == "PERMISSIVE" and cmd in ("SELECT", "ALL")
                 and ("public" in roles or held & set(roles))]
        assert any("assure_current_tenant()" in qual and "IS NULL" not in qual for _, qual in reads), (t, reads)
        assert all(qual.strip() not in ("", "true") for _, qual in reads), (t, reads)


def test_organisation_a_cannot_page_through_organisation_b_rows_even_when_its_queries_ask_for_them(client, orgs):
    from app.db import AdminSession, SessionLocal, set_principal
    a, b = orgs
    for name, (path, _, _) in LISTS.items():
        # 1. A's context, asking for A: A's own list, unpaged and paged, exactly as the API gives it.
        own = _page(a["tenant"], a["cco"], a["tenant"], name)
        assert own == _ok(client, a["cco"], path, limit=200, include_total="true"), name
        assert _below_the_api(a["tenant"], a["cco"], a["tenant"], name) == _ok(client, a["cco"], path), name
        assert own["page"]["total"] >= 1, name

        # 2. A's context, every query asking for B: the list is empty, unpaged and paged, with a total of zero.
        assert _below_the_api(a["tenant"], a["cco"], b["tenant"], name) == [], name
        assert _is_empty(_page(a["tenant"], a["cco"], b["tenant"], name)), name

        # 3. A valid cursor from B's own walk (bound to B's list, which A's queries now name) reads nothing in A's
        #    context: the next page and its total are counted under A's row-level security too.
        first = _below_the_api(b["tenant"], b["cco"], b["tenant"], name, limit=1, include_total=True)
        cursor = first["page"]["next_cursor"]
        assert cursor and first["page"]["total"] >= 2, name
        assert _below_the_api(b["tenant"], b["cco"], b["tenant"], name, limit=1, cursor=cursor,
                              include_total=True)["items"], name                         # B's next page has B's rows
        assert _is_empty(_below_the_api(a["tenant"], a["cco"], b["tenant"], name, limit=1, cursor=cursor,
                                        include_total=True)), name

        # 4. No organisation in the database context: empty, whichever organisation the queries ask for.
        for asked in (a["tenant"], b["tenant"]):
            assert _below_the_api(None, None, asked, name) == [], (name, asked)
            assert _is_empty(_page(None, None, asked, name)), (name, asked)

        # 5. B's context, asking for B: B's own list, as the API gives it, one row more than A's.
        theirs = _page(b["tenant"], b["cco"], b["tenant"], name)
        assert theirs == _ok(client, b["cco"], path, limit=200, include_total="true"), name
        assert theirs["page"]["total"] == own["page"]["total"] + 1, name

    # The directory's role filter reads the role registry: A's context finds none of B's holders either.
    assert _is_empty(_page(a["tenant"], a["cco"], b["tenant"], "actors", role="CCO"))
    assert _page(b["tenant"], b["cco"], b["tenant"], "actors", role="CCO")["items"]

    # 6. Table by table, a query for B's rows by tenant_id finds none in A's context or with no organisation in the
    #    context, and in B's own context exactly the rows stored for B.
    def rows_of_b(db) -> dict:
        return {t: db.execute(text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": b["tenant"]}).scalar_one()
                for t in LIST_TABLES}

    with AdminSession() as db:  # the migration role: every row
        stored = rows_of_b(db)
    seen = {}
    for context, actor in ((a["tenant"], a["cco"]), (None, None), (b["tenant"], b["cco"])):
        with SessionLocal() as db:
            set_principal(db, context, actor)
            seen[context] = rows_of_b(db)
    assert seen[a["tenant"]] == seen[None] == dict.fromkeys(LIST_TABLES, 0)
    assert seen[b["tenant"]] == stored and all(stored.values()), stored  # B has rows in every one of the tables
