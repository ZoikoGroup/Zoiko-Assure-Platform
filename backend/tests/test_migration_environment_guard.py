"""`python -m app.migrate upgrade` and `downgrade` refuse a database that its server records as one of another
environment than ZA_ENVIRONMENT, or of one this build does not know, or whose record cannot be read, before they change
anything (app/migrate.py _refuse_another_environment, by the one rule of app/environment.py).

Reproduced on 24 December 2026 on a throwaway server: with development settings, `upgrade` built its schema in a database
recorded as production, and `downgrade` dropped a table of it.

Nothing here can record an environment, as the suite's own roles may not (tests/database_guard.py). So the commands, as
their operators run them, meet the real record of this session's database, `test`; the other records are stood in for.
That a database without a record is migrated as before is tested as what it is: whether each must have one is not
decided. What the commands refuse besides: test_operator_command_guards.py."""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app import environment
from test_database_isolation import _record, _Server
from test_dev_auto_migration import _child, _state, approved, pg, schema  # noqa: F401
from test_installation_provisioning import _environment, context_file  # noqa: F401
from test_migrations import executed_sql  # noqa: F401
from test_operator_command_guards import DIFFERENT, _previous, _refused, _untouched, fresh, operator, shared, target  # noqa: F401
from test_startup_environment_guard import READS, UNKNOWN, UNKNOWN_SAID

NAMES, LOCAL, DEPLOYED = environment.LOCAL + environment.DEPLOYED, environment.LOCAL, environment.DEPLOYED
UNREADABLE = "could not be read"


def _says(recorded: str) -> str:
    return f"records this database as a {recorded} database" if recorded in NAMES else UNKNOWN_SAID


def _hidden() -> list[str]:
    """What no refusal may repeat: the credentials, and where the database is. (The keys: `_refused` and `_untouched`.)"""
    from app import db
    urls = [make_url(u) for u in (db.DATABASE_URL, db.ADMIN_DATABASE_URL)]
    return [*(u.password for u in urls), str(urls[0].port), urls[0].host, urls[0].username, urls[0].database]


# ------------------------------------------------------------------------------------------------ the rule, any database
@pytest.mark.parametrize("settings, why", [
    ([], None), (["work_mem=64MB"], None), (["zoiko_assure.environment=development"], None),
    (["zoiko_assure.environment=staging"], "as a staging database"),
    (["zoiko_assure.environment="], UNKNOWN_SAID), (["zoiko_assure.environment=Development"], UNKNOWN_SAID),
    (["zoiko_assure.environment= development"], UNKNOWN_SAID), (["zoiko_assure.environment=qa-7f3a"], UNKNOWN_SAID),
    (["Zoiko_Assure.Environment=production", "zoiko_assure.environment=development"], UNKNOWN_SAID)])
def test_the_command_reads_the_record_with_the_shared_reader_and_rule(monkeypatch, settings, why):
    from app import migrate
    _environment(monkeypatch, "development")
    if why is None:
        assert migrate._refuse_another_environment(_Server(settings)) is None
        return
    with pytest.raises(migrate.OperationRefused, match=why) as refused:
        migrate._refuse_another_environment(_Server(settings))
    said = str(refused.value)
    assert "Nothing was changed" in said and "ZA_ENVIRONMENT is development" in said and "7f3a" not in said


@pytest.mark.parametrize("here", [None, "", "Production", " production", "qa-7f3a"])
def test_an_environment_nobody_knows_matches_no_record_not_even_its_own(monkeypatch, here):
    """The command line refuses it before the database is asked; so does whatever else calls `upgrade` with a record."""
    _environment(monkeypatch, here)
    assert environment.another_environment(None) is None  # as before: `upgrade` then goes by the rules of a deployed one
    for recorded in (*NAMES, "", "Production", " production", "qa-7f3a"):
        said = environment.another_environment(recorded)
        assert said and "ZA_ENVIRONMENT is not " in said and "7f3a" not in said and "is None" not in said


def test_sqlite_is_refused_as_before_and_not_asked_for_a_record(client, monkeypatch):
    from app import db, migrate, pg_bootstrap
    monkeypatch.setattr(db, "IS_POSTGRES", False)
    monkeypatch.setattr(pg_bootstrap, "recorded_environment", lambda conn: pytest.fail("SQLite was asked"))
    _environment(monkeypatch, "development")
    for call in (migrate.upgrade, lambda: migrate.downgrade("0002", confirm=True)):
        with pytest.raises(SystemExit, match="Migrations run on PostgreSQL only"):
            call()


# ------------------------------------------------------------------------------------------------ on a schema of its own
@pytest.mark.parametrize("recorded", ["the same", None])
@pytest.mark.parametrize("name", NAMES)
def test_the_same_environment_or_no_record_is_migrated_as_before(target, name, recorded):
    before, target.recorded = _record(), name if recorded else None
    was, now = target.install(name)
    assert (was.revision, was.kind, now.kind) == (_previous(), "BEHIND", "CURRENT")
    back = name if name in LOCAL else "test"  # a downgrade runs nowhere else
    target.recorded = back if recorded else None
    assert target.downgrade(_previous(), back).revision == _previous()
    assert _record() == before  # neither writes one


@pytest.mark.parametrize("command, name, recorded", [
    ("upgrade", "development", "staging"), ("upgrade", "staging", "development"),
    ("upgrade", "development", "production"), ("upgrade", "production", "development"),
    ("upgrade", "production", "staging"), ("upgrade", "test", "production"),
    ("downgrade", "development", "staging"), ("downgrade", "development", "production"),
    ("downgrade", "test", "production"), ("downgrade", "development", "test"), ("downgrade", "test", "development"),
    *(("upgrade", "production", unknown) for unknown in UNKNOWN),
    *(("downgrade", "test", unknown) for unknown in UNKNOWN)])
def test_a_contradicting_record_is_refused_before_anything_is_changed(target, executed_sql, command, name, recorded):
    hidden, before, target.recorded = _hidden(), _record(), recorded
    said = _refused(target, executed_sql, lambda: target.run(command, name), _says(recorded))
    assert f"ZA_ENVIRONMENT is {name}" in said and "7f3a" not in said and not [h for h in hidden if h in said]
    assert [s for s in executed_sql if not READS.match(s)] == [] and _record() == before


@pytest.mark.parametrize("name, recorded", [("development", "production"), ("production", "development"),
                                            ("production", "production, staging")])
def test_a_new_database_gets_no_table_no_version_and_no_role(fresh, executed_sql, name, recorded):
    fresh.recorded = recorded
    from app import migrate
    from app.db import admin_engine
    with pytest.raises(migrate.OperationRefused, match=_says(recorded)):
        fresh.install(name)
    assert [s for s in executed_sql if not READS.match(s)] == [] and fresh.role_row() is None
    with admin_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE "
                              "n.nspname = :s"), {"s": fresh.schema}).scalar() == 0
    fresh.recorded = name  # and with the right one it is set up
    assert fresh.install(name)[1].kind == "CURRENT"


@pytest.mark.parametrize("command, name", [("upgrade", "development"), ("upgrade", "production"), ("downgrade", "test")])
def test_a_record_that_cannot_be_read_is_no_missing_record(target, executed_sql, command, name):
    """The server refuses the question, as it would one about the record: only a superuser may read this table."""
    target.recorded = lambda conn: conn.execute(text("SELECT rolpassword FROM pg_catalog.pg_authid")).scalar()
    said = _refused(target, executed_sql, lambda: target.run(command, name), UNREADABLE)
    assert not [w for w in (*_hidden(), "pg_authid", "permission denied") if w in said]
    assert [s for s in executed_sql if not READS.match(s)] == []


# ------------------------------------------------------------------------------------------------ the earlier protections
@pytest.mark.parametrize("command, name", [("upgrade", "development"), ("upgrade", "production"), ("downgrade", "test")])
def test_the_right_record_does_not_make_two_databases_one(target, executed_sql, command, name):
    target.recorded = name
    target.give(database="postgres")
    _refused(target, executed_sql, lambda: target.run(command, name), DIFFERENT)
    target.recorded = "staging"  # both wrong: refused for the record, which names no address
    said = _refused(target, executed_sql, lambda: target.run(command, name), _says("staging"))
    assert not [h for h in _hidden() if h in said]


@pytest.mark.parametrize("name", DEPLOYED)
def test_the_right_record_permits_no_downgrade_in_a_deployment(target, executed_sql, name):
    target.recorded = name
    _refused(target, executed_sql, lambda: target.downgrade("0002", name), "development and test only")


@pytest.mark.parametrize("recorded", ["test", None, "production"])
def test_a_downgrade_still_needs_its_confirmation_first(target, executed_sql, recorded):
    target.recorded = recorded
    executed_sql.clear()
    with pytest.raises(SystemExit, match="--confirm"):
        target.downgrade("0002", "test", confirm=False)
    assert executed_sql == []


# ------------------------------------------------------------------------------------------------ the operator's command
@pytest.mark.parametrize("command, name", [("upgrade", "development"), ("upgrade", "staging"), ("upgrade", "production"),
                                           ("downgrade", "development")])
def test_the_command_refuses_this_database_by_its_real_record(operator, command, name):
    """Each a process of its own, with nothing stood in for: it exits 2, leaves every row, key, role and record, and says
    neither where the database is nor anything secret."""
    hidden, before = _hidden(), _record()
    arguments = [command] if command == "upgrade" else [command, _previous(), "--confirm"]
    r = _untouched(lambda: operator(*arguments, environment=name, real_record=True))
    assert r.stderr.startswith("REFUSED: ") and _says("test") in r.stderr and f"ZA_ENVIRONMENT is {name}" in r.stderr
    assert "Traceback" not in r.stderr and not [h for h in hidden if h in r.stderr] and _record() == before


def test_the_command_goes_on_where_the_real_record_agrees(operator):
    before = _record()
    r = operator("upgrade", environment="test", real_record=True)
    assert r.returncode == 0 and "at the head revision" in r.stdout, r.stderr
    assert _record() == before


def test_nor_does_the_real_record_make_two_databases_one(operator):
    from app import db
    url = make_url(db.DATABASE_URL).set(database="postgres")
    r = _untouched(lambda: operator("upgrade", environment="test", url=url, real_record=True))
    assert DIFFERENT in r.stderr


def test_the_automatic_migration_refuses_it_too(approved, schema):  # noqa: F811
    """app/devmigrate.py: `development` only, and approved by the database's owner, who cannot write its record."""
    from app import migrate
    from app.devmigrate import EXIT_FAILED
    r = _child(approved, schema, real_record=True)
    assert r.returncode == EXIT_FAILED and r.stdout == "" and _says("test") in r.stderr, r.stderr
    assert not [h for h in _hidden() if h in r.stderr]
    assert _state(schema)[0] == migrate.EMPTY
