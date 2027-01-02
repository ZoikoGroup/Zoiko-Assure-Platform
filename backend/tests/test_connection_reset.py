"""DSA-19: nothing one request or job sets on a database connection reaches the next user of that connection.

ZA-DAT-001 §12 "Connection pooling" / DAT-REQ-005: the tenant context is transaction-local (app/db.py _stamp), and the
pool's check-in hook (app/db.py _reset_on_checkin: RESET ALL, DISCARD TEMP) clears what a transaction-local stamp cannot:
session-level settings and temporary tables. DAT-REQ-028: isolation holds on every tenant table, history tables
included, and on the non-request paths (system scope, platform scope, signed capabilities) as well as on requests.

Each test takes its connections from a fresh engine made by app/db.py's own factory, so the check-in hook under test is
the one the API's pool uses, and a reused connection is the same server backend (asserted by its PID). PostgreSQL only.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

TENANT, OTHER = "tenant-zoiko-group", "tenant-dsa19-other"
ACTOR, WORKER = "actor-cco", "dsa19-worker-probe"
HISTORY_SUFFIXES = ("_event", "_history", "_version", "_snapshot", "_revision", "_run")
PLANTED = "dsa19-planted"


@pytest.fixture(scope="module")
def pooled(client):
    """A fresh pool built by app/db.py's engine factory (with its check-in hook); disposed afterwards."""
    from app.db import CELL_ID, DATABASE_URL, IS_POSTGRES, AdminSession, _make_engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    from app.models import Tenant
    with AdminSession() as db:
        if db.get(Tenant, OTHER) is None:
            db.add(Tenant(tenant_id=OTHER, legal_name="DSA-19 Other", contracting_region=CELL_ID))
            db.commit()
    eng = _make_engine(DATABASE_URL)
    with eng.connect() as c:  # the pool's first, never-used connection: what "clean" means on this server and role
        CLEAN.update(_residue(c))
        c.rollback()
    assert {k: CLEAN[k] for k in UNSET} == UNSET, CLEAN
    yield eng
    eng.dispose()


def _pid(conn) -> int:
    return conn.execute(text("SELECT pg_backend_pid()")).scalar_one()


def _session(bind, tenant=None, actor=None):
    from app.db import SessionLocal, set_principal
    db = SessionLocal(bind=bind)
    if tenant or actor:
        set_principal(db, tenant, actor)
    return db


def _residue(conn) -> dict:
    """What a connection carries that it should not: settings, flags, temporary tables."""
    row = conn.execute(text(
        "SELECT coalesce(current_setting('app.context', true), ''), coalesce(current_setting('app.tenant_id', true), ''), "
        "coalesce(current_setting('app.system', true), ''), current_setting('search_path'), "
        "current_setting('row_security'), assure_current_tenant(), assure_system(), assure_context_has('auth'), "
        "assure_platform_reader(), (SELECT count(*) FROM pg_class WHERE relnamespace = pg_my_temp_schema())")).one()
    return dict(zip(("context", "tenant_id", "system", "search_path", "row_security", "current_tenant", "is_system",
                     "auth", "platform_reader", "temp_tables"), row))


# On a fresh connection nothing is set; CLEAN also records the role's own defaults (search_path, row_security) there.
UNSET = {"context": "", "tenant_id": "", "system": "", "row_security": "on", "current_tenant": None,
         "is_system": False, "auth": False, "platform_reader": False, "temp_tables": 0}
CLEAN: dict = {}


def _tenant_tables(conn) -> list[str]:
    return conn.execute(text(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
        "AND c.relkind = 'r' AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' "
        "AND NOT a.attisdropped) ORDER BY 1")).scalars().all()


def _owned_rows(admin_conn, tables) -> dict:
    return {t: admin_conn.execute(text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": TENANT}).scalar()
            for t in tables}


# ---------------------------------------------------------------- the check-in hook
def test_session_level_settings_and_shadow_tables_are_cleared_at_check_in(pooled):
    """A statement that sets state for the whole session (not just its transaction) and a temporary table that shadows
    a tenant table: the next checkout of the same backend sees neither, and its tenant reads hit the real table."""
    from app.db import admin_engine
    with admin_engine.connect() as a:
        real = a.execute(text("SELECT count(*) FROM evidence_artifact WHERE tenant_id = :t"), {"t": TENANT}).scalar()
    assert real > 0
    with pooled.connect() as c:
        pid = _pid(c)
        c.execute(text("SELECT set_config('app.tenant_id', :t, false), set_config('app.system', 'on', false), "
                       "set_config('app.context', 'v1|planted', false)"), {"t": TENANT})
        c.execute(text("SET search_path = pg_temp, public"))
        c.execute(text("CREATE TEMP TABLE evidence_artifact (tenant_id text)"))
        c.execute(text("INSERT INTO evidence_artifact VALUES (:p)"), {"p": PLANTED})
        c.execute(text("SET row_security = off"))
        c.commit()
    with pooled.connect() as c:  # checked in above: the hook has run
        assert _pid(c) == pid
        assert _residue(c) == CLEAN
        c.rollback()
    db = _session(pooled, TENANT, ACTOR)
    try:
        assert _pid(db.connection()) == pid
        assert db.execute(text("SELECT count(*) FROM evidence_artifact")).scalar() == real
        assert db.execute(text("SELECT count(*) FROM evidence_artifact WHERE tenant_id = :p"), {"p": PLANTED}).scalar() == 0
    finally:
        db.close()


def test_a_failed_request_leaves_no_context_on_its_connection(pooled):
    from app.db import capability
    db = _session(pooled, TENANT, ACTOR)
    pid = None
    with pytest.raises(RuntimeError):
        with capability(db, "auth"):
            pid = _pid(db.connection())
            assert db.execute(text("SELECT assure_current_tenant(), assure_context_has('auth')")).one() == (TENANT, True)
            raise RuntimeError("the request fails mid-transaction")
    db.close()
    with pooled.connect() as c:
        assert _pid(c) == pid
        assert _residue(c) == CLEAN
        assert c.execute(text("SELECT count(*) FROM auth_credential")).scalar() == 0
        assert c.execute(text("SELECT count(*) FROM evidence_artifact")).scalar() == 0
        c.rollback()


# ---------------------------------------------------------------- every tenant table, history tables included
@pytest.mark.parametrize("reuse", ["pooled", "same_connection"])
@pytest.mark.parametrize("end", ["commit", "rollback"])
def test_the_next_user_of_a_connection_sees_none_of_the_last_tenants_rows(pooled, reuse, end):
    """Tenant A reads every tenant table (history tables included); the next user of that backend, tenant B or no
    principal at all, sees none of A's rows in any of them, whether A committed or rolled back, and whether the
    connection went back to the pool in between or stayed checked out."""
    from app.db import admin_engine
    with admin_engine.connect() as a:
        tables = _tenant_tables(a)
        owned = _owned_rows(a, tables)
    history = [t for t in tables if t.endswith(HISTORY_SUFFIXES)]
    assert len(history) >= 10 and sum(owned[t] > 0 for t in history) >= 5, history  # the check is not vacuous

    def then(bind_for_next):
        b = _session(bind_for_next, OTHER, "dsa19-other-actor")
        try:
            leaked = {t: n for t in tables if (n := b.execute(
                text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": TENANT}).scalar())}
            assert leaked == {}
            assert b.execute(text("SELECT assure_current_tenant()")).scalar() == OTHER
            b.commit()
        finally:
            b.close()
        n = _session(bind_for_next)
        try:
            assert {t: c for t in tables if (c := n.execute(text(f"SELECT count(*) FROM {t}")).scalar())} == {}
            n.rollback()
        finally:
            n.close()

    if reuse == "pooled":
        a = _session(pooled, TENANT, ACTOR)
        pid = _pid(a.connection())
        seen = {t: a.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in tables}
        getattr(a, end)()
        a.close()
        with pooled.connect() as probe:  # used directly, with no session to stamp it: nothing of A's is left
            assert _pid(probe) == pid
            assert _residue(probe) == CLEAN
            probe.rollback()
        then(pooled)
    else:
        with pooled.connect() as conn:
            conn.commit()
            a = _session(conn, TENANT, ACTOR)
            seen = {t: a.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in tables}
            getattr(a, end)()
            a.close()
            assert _residue(conn) == CLEAN  # the stamp was transaction-local: gone without any check-in
            conn.rollback()
            then(conn)
    assert {t: n for t, n in seen.items() if owned[t]} == {t: n for t, n in owned.items() if n}  # A saw its own


# ---------------------------------------------------------------- non-request paths: system, platform and capabilities
def test_a_job_in_system_and_platform_scope_leaves_nothing_for_the_next_request(pooled):
    from app.db import capability, set_system_scope
    w = _session(pooled, None, WORKER)
    set_system_scope(w, True)
    with capability(w, "auth"):
        pid = _pid(w.connection())
        assert w.execute(text("SELECT assure_system(), assure_platform_reader(), assure_context_has('auth')")).one() == (
            True, True, True)
        assert w.execute(text("SELECT count(*) FROM auth_credential")).scalar() > 0
        w.commit()
    w.close()
    r = _session(pooled, TENANT, ACTOR)
    try:
        assert _pid(r.connection()) == pid
        assert r.execute(text("SELECT assure_current_tenant(), assure_system(), assure_platform_reader(), "
                              "assure_context_has('auth')")).one() == (TENANT, False, False, False)
        assert r.execute(text("SELECT count(*) FROM auth_credential")).scalar() == 0
        assert r.execute(text("SELECT count(*) FROM platform_audit_event WHERE tenant_id IS NULL")).scalar() == 0
    finally:
        r.close()


def test_a_request_leaves_nothing_for_the_next_job_in_platform_scope(pooled):
    """A platform-scope job (no organisation, no system flag) after a tenant request on the same backend: it inherits
    neither the tenant nor its rows. (The signed system flag is different by design: tenant_isolation admits every
    organisation's rows under it; that it never outlives its own work is pinned above.)"""
    r = _session(pooled, TENANT, ACTOR)
    pid = _pid(r.connection())
    assert r.execute(text("SELECT count(*) FROM evidence_artifact")).scalar() > 0
    r.commit()
    r.close()
    w = _session(pooled, None, WORKER)
    try:
        assert _pid(w.connection()) == pid
        assert w.execute(text("SELECT assure_current_tenant(), assure_system(), assure_platform_reader()")).one() == (
            None, False, True)
        assert w.execute(text("SELECT count(*) FROM evidence_artifact")).scalar() == 0
        assert w.execute(text("SELECT count(*) FROM org_subject_registry")).scalar() == 0
    finally:
        w.close()


def test_mixed_concurrent_requests_and_jobs_on_a_shared_pool_never_inherit_state(pooled):
    """Requests for two tenants, platform-scope jobs, system-scope jobs and unauthenticated work interleave on one
    pool. Each starts clean (no session-level setting, no temporary table) and sees only its own scope, although every
    one of them leaves session-level state and a temporary table behind for the hook to clear. A system-scope job sees
    every organisation's rows by design (tenant_isolation); what matters here is that no other unit inherits it."""
    from app.db import admin_engine, set_system_scope
    with admin_engine.connect() as a:
        everyone = set(a.execute(text("SELECT DISTINCT tenant_id FROM org_subject_registry")).scalars())
    assert TENANT in everyone and OTHER not in everyone

    def unit(i):
        kind = ("tenant", "other", "platform", "system", "anonymous")[i % 5]
        tenant, actor = {"tenant": (TENANT, ACTOR), "other": (OTHER, f"dsa19-{i}"), "platform": (None, WORKER),
                         "system": (None, WORKER), "anonymous": (None, None)}[kind]
        db = _session(pooled, tenant, actor)
        try:
            if kind == "system":
                set_system_scope(db, True)
            conn = db.connection()
            start = conn.execute(text(
                "SELECT coalesce(current_setting('app.tenant_id', true), ''), "
                "(SELECT count(*) FROM pg_class WHERE relnamespace = pg_my_temp_schema())")).one()
            seen = set(conn.execute(text("SELECT DISTINCT tenant_id FROM org_subject_registry")).scalars())
            scope = conn.execute(text("SELECT assure_current_tenant(), assure_system()")).one()
            conn.execute(text("SELECT set_config('app.tenant_id', :t, false)"), {"t": f"left-by-{i}"})
            conn.execute(text("CREATE TEMP TABLE IF NOT EXISTS dsa19_left_behind (i int)"))
            db.commit()
            return kind, tuple(start), seen, tuple(scope)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(unit, range(250)))
    expected = {"tenant": ({TENANT}, (TENANT, False)), "other": (set(), (OTHER, False)),
                "platform": (set(), (None, False)), "system": (everyone, (None, True)),
                "anonymous": (set(), (None, False))}
    for kind, start, seen, scope in results:
        assert start == ("", 0), (kind, start)
        assert (seen, scope) == expected[kind], (kind, seen, scope)
