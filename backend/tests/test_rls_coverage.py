"""DSA-02: every table in the public schema has row-level security enabled and forced, or is on the reviewed list of
tables without it below. A table added without RLS and without a reviewed entry here fails this module.

DAT-REQ-003 (ENABLE + FORCE RLS on every tenant table) and DAT-REQ-039. Migration 0007 enables and forces RLS on every
table that has a tenant_id column, and each later migration that creates a table carries its own; the tables below
have no tenant_id column. tests/test_tenant_security.py pins the policies of the RLS tables; this module pins that
nothing is outside both lists. PostgreSQL only.
"""
import pytest
from sqlalchemy import text

# The 12 regulatory catalogue tables (migrations 0001/0004): the catalogue is content every organisation reads, with no
# tenant (DAT-REQ-012); its writes are the catalogue's own release and correction paths.
CATALOGUE = ("catalog_content_release", "catalog_control_definition", "catalog_controlled_set_version",
             "catalog_fact_definition", "catalog_framework_mapping", "catalog_obligation_definition",
             "catalog_provision", "catalog_regulatory_instrument", "catalog_requirement_version", "catalog_rule_draft",
             "catalog_rule_version", "catalog_source_record")

# Reviewed tables without RLS, each with the reason it has none. An entry here is a statement about the table as it
# is now; it is not an approval of the design. Adding a table here needs the same review (DAT-REQ-003).
WITHOUT_RLS = {
    **{t: "regulatory catalogue, shared by every organisation (DAT-REQ-012)" for t in CATALOGUE},
    "org_cell": "the deployment cell registry; one row per cell, no organisation data",
    "platform_record_sequence": "the cell-wide record-sequence counter (TIM-REQ-005); no organisation data",
    "evidence_ipe_policy_version": "IPE policies have no tenant column: one seeded set that every organisation's "
                                   "source runs are evaluated under; no API creates one",
    "evidence_ledger_checkpoint": "OPEN FINDING EIP-26, not global by design: no tenant column, and the runtime role "
                                  "can read every organisation's leaves; isolation is application filtering only "
                                  "(tenant_checkpoints, RESTRICTED_COLUMNS). Adding tenant_id and RLS needs a migration "
                                  "and SR-02 review",
    "assure_context_key": "the context-signing key (migration 0007); the runtime role has no privilege on it at all",
    "alembic_version": "migration bookkeeping; the runtime role may only read it",
}

RUNTIME_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
# Where the runtime role's privileges on a listed table are themselves the reason it needs no RLS, they are pinned.
PINNED_PRIVILEGES = {"assure_context_key": set(), "alembic_version": {"SELECT"}}

_COVERAGE = text(
    "SELECT c.relname, c.relkind, c.relrowsecurity, c.relforcerowsecurity, EXISTS (SELECT 1 FROM pg_attribute a "
    "WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped) FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') ORDER BY 1")


def without_forced_rls(conn) -> dict:
    """Every public table (ordinary or partitioned) whose RLS is not both enabled and forced: name -> has tenant_id."""
    return {name: tenant for name, _kind, enabled, forced, tenant in conn.execute(_COVERAGE).all()
            if not (enabled and forced)}


def coverage_problems(conn) -> list[str]:
    missing = without_forced_rls(conn)
    tables = set(conn.execute(text(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')")).scalars())
    problems = [f"{t}: no forced RLS and not on the reviewed list" for t in sorted(set(missing) - set(WITHOUT_RLS))]
    problems += [f"{t}: has a tenant_id column, so it must have forced RLS" for t, tenant in sorted(missing.items())
                 if tenant]
    problems += [f"{t}: on the reviewed list but no longer exists" for t in sorted(set(WITHOUT_RLS) - tables)]
    problems += [f"{t}: on the reviewed list but now has forced RLS; remove the entry" for t in
                 sorted(set(WITHOUT_RLS) & tables - set(missing))]
    return problems


@pytest.fixture(scope="module")
def pg(client):  # client fixture: this session's migration run has happened
    from app.db import IS_POSTGRES, admin_engine, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    return engine, admin_engine


def test_every_public_table_has_forced_rls_or_a_reviewed_entry(pg):
    engine, _ = pg
    with engine.connect() as c:
        assert coverage_problems(c) == []
        assert len(without_forced_rls(c)) == len(WITHOUT_RLS) == 18


def test_every_reviewed_entry_says_why():
    assert all(reason.strip() for reason in WITHOUT_RLS.values())
    assert len(CATALOGUE) == 12 and all(t.startswith("catalog_") for t in CATALOGUE)


def test_the_runtime_role_holds_only_the_pinned_privileges_on_the_key_and_migration_tables(pg):
    engine, _ = pg
    with engine.connect() as c:
        for table, expected in PINNED_PRIVILEGES.items():
            held = {p for p in RUNTIME_PRIVILEGES
                    if c.execute(text("SELECT has_table_privilege(current_user, :t, :p)"),
                                 {"t": f"public.{table}", "p": p}).scalar()}
            assert held == expected, (table, held)


# ---------------------------------------------------------------- the check itself catches what it is for
@pytest.mark.parametrize("ddl, table, expected", [
    ("CREATE TABLE dsa02_probe_global (id text PRIMARY KEY)", "dsa02_probe_global",
     "dsa02_probe_global: no forced RLS and not on the reviewed list"),
    ("CREATE TABLE dsa02_probe_tenant (id text PRIMARY KEY, tenant_id text)", "dsa02_probe_tenant",
     "dsa02_probe_tenant: has a tenant_id column, so it must have forced RLS"),
    ("CREATE TABLE dsa02_probe_enabled (id text PRIMARY KEY, tenant_id text); "
     "ALTER TABLE dsa02_probe_enabled ENABLE ROW LEVEL SECURITY", "dsa02_probe_enabled",
     "dsa02_probe_enabled: no forced RLS and not on the reviewed list"),
    ("CREATE TABLE dsa02_probe_parted (id text, tenant_id text) PARTITION BY LIST (tenant_id)", "dsa02_probe_parted",
     "dsa02_probe_parted: no forced RLS and not on the reviewed list"),
])
def test_a_new_table_without_forced_rls_is_reported(pg, ddl, table, expected):
    """Created and rolled back inside one migration-role transaction: nothing is left in the schema."""
    _, admin = pg
    with admin.connect() as c:
        tx = c.begin()
        try:
            for statement in ddl.split("; "):
                c.execute(text(statement))
            assert expected in coverage_problems(c)
        finally:
            tx.rollback()
        assert table not in without_forced_rls(c)


def test_a_new_table_with_forced_rls_is_not_reported(pg):
    _, admin = pg
    with admin.connect() as c:
        tx = c.begin()
        try:
            c.execute(text("CREATE TABLE dsa02_probe_forced (id text PRIMARY KEY, tenant_id text)"))
            c.execute(text("ALTER TABLE dsa02_probe_forced ENABLE ROW LEVEL SECURITY"))
            c.execute(text("ALTER TABLE dsa02_probe_forced FORCE ROW LEVEL SECURITY"))
            assert coverage_problems(c) == []
        finally:
            tx.rollback()


def test_a_reviewed_table_that_gains_forced_rls_must_leave_the_list(pg):
    _, admin = pg
    with admin.connect() as c:
        tx = c.begin()
        try:
            c.execute(text("ALTER TABLE org_cell ENABLE ROW LEVEL SECURITY"))
            c.execute(text("ALTER TABLE org_cell FORCE ROW LEVEL SECURITY"))
            assert coverage_problems(c) == ["org_cell: on the reviewed list but now has forced RLS; remove the entry"]
        finally:
            tx.rollback()


def test_a_reviewed_table_that_is_dropped_must_leave_the_list(pg):
    _, admin = pg
    with admin.connect() as c:
        tx = c.begin()
        try:
            c.execute(text("ALTER TABLE platform_record_sequence RENAME TO dsa02_probe_renamed"))
            assert coverage_problems(c) == [
                "dsa02_probe_renamed: no forced RLS and not on the reviewed list",
                "platform_record_sequence: on the reviewed list but no longer exists"]
        finally:
            tx.rollback()
