"""The suite runs only on a database its server records as a test database (tests/database_guard.py).

Reproduced on 24 December 2026: with ZA_ENVIRONMENT=production, on an installed database marked production, the suite
replaced the context key, reset every password, added its own accounts and passed.

What the server records cannot be varied here: nobody but its superuser can write it, and this suite never runs as one
(which is tested too). So the refusals of development, staging, production and unknown records put the value in place of the
server's answer; the acceptance, the missing record and the wrong database are the real thing, on this session's database
and on `postgres`, which every server has and no server records as anything."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

import database_guard as guard
from test_migrations import executed_sql  # noqa: F401

BACKEND = Path(__file__).resolve().parents[1]
REPOSITORY = BACKEND.parent
MADE_UP = "made-up-pw-31c7"
RUNTIME = f"postgresql+psycopg://assure_app:{MADE_UP}@127.0.0.1:1/assure_test"  # nothing listens on port 1
OWNER = f"postgresql+psycopg://assure:{MADE_UP}@127.0.0.1:1/assure_test"
GIVEN = {"ZA_ENVIRONMENT": "test", guard.RUNTIME_URL: RUNTIME, guard.OWNER_URL: OWNER}
NOT_TEST = [None, "", "development", "staging", "production", "TEST", "Test", "test ", " test", "testing", "prod", "qa"]
UNKNOWN = ["", "TEST", "Test", "test ", " test", "testing", "prod", "Production", "development,test", "qa-7f3a"]
# RESET ALL and DISCARD TEMP: what every connection of app/db.py does to its own session when it is given back.
READS = re.compile(r"\s*(SELECT|SHOW|SET TRANSACTION READ ONLY$|SET LOCAL search_path TO pg_catalog$|RESET ALL$|DISCARD TEMP$)\b", re.I)


def _refused(run, *needles: str) -> str:
    with pytest.raises(guard.NotATestDatabase) as e:
        run()
    said = str(e.value)
    assert said.startswith("Refusing to run the tests: ") and said.endswith(guard.NOTHING_DONE)
    assert not [n for n in needles if n not in said], said
    assert MADE_UP not in said
    return said


# ---------------------------------------------------------------- what is declared, before any connection
def test_a_declared_test_run_with_two_postgresql_urls_goes_on():
    guard.check_settings(GIVEN)


@pytest.mark.parametrize("declared", NOT_TEST)
def test_a_run_that_is_not_declared_a_test_run_is_refused(declared):
    given = {k: v for k, v in GIVEN.items() if k != "ZA_ENVIRONMENT"} | ({} if declared is None else {"ZA_ENVIRONMENT": declared})
    _refused(lambda: guard.check_settings(given), "ZA_ENVIRONMENT is not exactly 'test'")


@pytest.mark.parametrize("name", [guard.RUNTIME_URL, guard.OWNER_URL])
@pytest.mark.parametrize("url", [None, "", " ", "sqlite:///assure.db", f"mysql://assure:{MADE_UP}@db/assure_test"])
def test_both_urls_must_be_postgresql(name, url):
    given = {k: v for k, v in GIVEN.items() if k != name} | ({} if url is None else {name: url})
    _refused(lambda: guard.check_settings(given), f"{name} is not a PostgreSQL URL")


# ---------------------------------------------------------------- what the server records
class _Server:
    """Stands in for a connection: answers the one question with these settings of the database."""
    def __init__(self, settings):
        self.settings = settings

    def execute(self, _statement):
        return self

    def scalar(self):
        return self.settings


@pytest.mark.parametrize("settings, recorded", [
    (None, None), ([], None), (["work_mem=64MB"], None), (["zoiko_assure.environment=test"], "test"),
    (["work_mem=64MB", "zoiko_assure.environment=production"], "production"), (["zoiko_assure.environment="], ""),
    (["zoiko_assure.environment=test=1"], "test=1"),
    (["zoiko_assure.environment_name=test", "other.environment=test", "x.zoiko_assure.environment=test"], None)])
def test_only_the_marker_itself_is_read(settings, recorded):
    assert guard.recorded_environment(_Server(settings)) == recorded


def test_a_database_recorded_as_a_test_database_is_accepted():
    guard.check_marker("test", "assure@db:5432/anything")


@pytest.mark.parametrize("recorded", guard.OTHERS)
def test_a_database_of_another_environment_is_refused_whatever_its_name(recorded):
    _refused(lambda: guard.check_marker(recorded, "assure@db:5432/assure_test"), f"assure_test as a {recorded} database")


def test_a_database_with_nothing_recorded_is_refused_whatever_its_name():
    _refused(lambda: guard.check_marker(None, "assure@db:5432/assure_test"), "does not record", "assure_test", "superuser")


@pytest.mark.parametrize("recorded", UNKNOWN)
def test_a_database_recorded_as_something_unknown_is_refused(recorded):
    said = _refused(lambda: guard.check_marker(recorded, "assure@db:5432/assure_test"), "not known here")
    assert len(recorded.strip()) < 5 or recorded not in said  # it may be anything, so it is not repeated


# ---------------------------------------------------------------- the whole check, on this session's server
@pytest.fixture
def server(client, monkeypatch):
    """Points the check at other databases of this session's server: server(owner_url, runtime_url)."""
    from app import db, pg_bootstrap
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")

    def lead_to(owner=None, runtime=None):
        for module, name, url in ((db, "ADMIN_DATABASE_URL", owner), (db, "DATABASE_URL", runtime), (pg_bootstrap, "DATABASE_URL", runtime)):
            if url is not None:
                monkeypatch.setattr(module, name, url.render_as_string(hide_password=False))
    lead_to.owner, lead_to.runtime = make_url(db.ADMIN_DATABASE_URL), make_url(db.DATABASE_URL)
    return lead_to


def _record(db_name: str | None = None) -> list:
    """Every environment recorded on this server, read past the code under test."""
    from app.db import admin_engine
    with admin_engine.connect() as c:
        return c.execute(text("SELECT d.datname, unnest(s.setconfig) FROM pg_db_role_setting s JOIN pg_database d ON "
                              "d.oid = s.setdatabase WHERE CAST(:d AS text) IS NULL OR d.datname = :d ORDER BY 1, 2"),
                         {"d": db_name}).all()


def test_this_sessions_database_is_recorded_as_a_test_database_and_accepted(server, executed_sql):
    executed_sql.clear()
    guard.refuse_unless_test_database()
    assert executed_sql and not [s for s in executed_sql if not READS.match(s)]
    assert [v for _, v in _record(server.owner.database)].count(f"{guard.MARKER}=test") == 1


@pytest.mark.parametrize("recorded, needle", [(None, "does not record"), ("development", "a development database"),
                                              ("staging", "a staging database"), ("production", "a production database"),
                                              ("qa-7f3a", "not known here")])
def test_a_refusal_comes_first_and_only_reads(server, executed_sql, monkeypatch, recorded, needle):
    from app import pg_bootstrap
    monkeypatch.setattr(guard, "recorded_environment", lambda conn: recorded)
    for later in ("refuse_other_database", "_sign_in_problem"):
        monkeypatch.setattr(pg_bootstrap, later, lambda *a: pytest.fail("it went on after the refusal"))
    executed_sql.clear()
    said = _refused(guard.refuse_unless_test_database, needle)
    assert not [s for s in executed_sql if not READS.match(s)]
    assert server.owner.password not in said and server.runtime.password not in said


@pytest.mark.parametrize("options", [{}, {"options": f"-c {guard.MARKER}=test"}], ids=["plain", "a connection that claims to be test"])
def test_urls_of_another_database_are_refused(server, options):
    server(owner=server.owner.set(database="postgres", query=options), runtime=server.runtime.set(database="postgres", query=options))
    _refused(guard.refuse_unless_test_database, "does not record", "/postgres")


def test_a_runtime_url_of_another_database_is_refused(server):
    server(runtime=server.runtime.set(database="postgres"))
    said = _refused(guard.refuse_unless_test_database, "lead to different databases")
    assert f"{guard.OWNER_URL} (" in said and f"{guard.RUNTIME_URL} (" in said  # not the application's variables


def test_another_password_for_the_runtime_role_is_refused_and_not_set(server):
    from app.pg_bootstrap import _sign_in_problem
    server(runtime=server.runtime.set(password=MADE_UP))
    _refused(guard.refuse_unless_test_database, "does not sign in as 'assure_app'", "whole server")
    assert _sign_in_problem(server.runtime.username, server.runtime.password) is None


def test_a_database_that_cannot_be_asked_is_refused(server):
    server(owner=server.owner.set(password=MADE_UP))
    _refused(guard.refuse_unless_test_database, "could not be asked what it is")


@pytest.mark.parametrize("change", ["SET {m} = 'test'", "SET {m} = 'production'", "RESET {m}"])
@pytest.mark.parametrize("role", ["owner", "runtime"])
def test_the_suites_own_roles_cannot_record_or_change_an_environment(server, role, change):
    from app.db import admin_engine, engine
    before = _record()
    with (admin_engine if role == "owner" else engine).connect() as c:
        with pytest.raises(DBAPIError) as e:
            c.exec_driver_sql(f'ALTER DATABASE "{server.owner.database}" ' + change.format(m=guard.MARKER))
        assert e.value.orig.sqlstate == "42501"  # insufficient_privilege
        c.rollback()
    assert _record() == before


# ---------------------------------------------------------------- pytest itself, in a process of its own
ONE_TEST = "tests/test_database_isolation.py::test_this_run_is_on_a_database_of_its_own"


def _pytest(*args: str, **settings):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", ZA_DB_CONNECT_TIMEOUT="5", **settings)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=BACKEND, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)


def _stopped(r, *needles: str) -> None:
    """Before collection: no test module was imported and no fixture ran."""
    said = r.stdout + r.stderr
    assert r.returncode == pytest.ExitCode.USAGE_ERROR, said
    assert guard.NOTHING_DONE in said and "::" not in said and "collected" not in said and "passed" not in said
    assert not [n for n in needles if n not in said], said


def test_this_run_is_on_a_database_of_its_own():
    """Whichever run this is. Also what the SQLite case below runs in a process of its own."""
    from app import db
    if db.IS_POSTGRES:
        guard.refuse_unless_test_database()
    else:
        folder = Path(db.DATA_DIR).resolve()
        assert folder.name.startswith("za-test-") and folder.parent == Path(tempfile.gettempdir()).resolve()
        assert Path(make_url(db.DATABASE_URL).database).resolve().parent == folder and db.ADMIN_DATABASE_URL == db.DATABASE_URL


@pytest.mark.parametrize("declared", [None, "production"])
def test_pytest_stops_before_connecting_when_the_run_is_not_declared(declared):
    r = _pytest(ONE_TEST, **{guard.RUNTIME_URL: RUNTIME, guard.OWNER_URL: OWNER}, **({} if declared is None else {"ZA_ENVIRONMENT": declared}))
    _stopped(r, "ZA_ENVIRONMENT is not exactly 'test'")
    assert MADE_UP not in r.stdout + r.stderr


def test_pytest_changes_nothing_on_a_database_that_is_not_recorded_as_a_test_database(server):
    from app import pg_bootstrap
    urls = {k: u.set(database="postgres").render_as_string(hide_password=False)
            for k, u in ((guard.OWNER_URL, server.owner), (guard.RUNTIME_URL, server.runtime))}

    def state():
        with pg_bootstrap._signed_in(make_url(urls[guard.OWNER_URL])) as c:
            return [c.execute(text(q)).all() for q in (
                "SELECT oid, nspname FROM pg_namespace ORDER BY 1", "SELECT oid, relname FROM pg_class ORDER BY 1",
                "SELECT * FROM pg_roles ORDER BY oid", "SELECT setdatabase, setrole, setconfig FROM pg_db_role_setting ORDER BY 1, 2")]
    before = state()
    r = _pytest("tests/test_rls.py", ZA_ENVIRONMENT="test", **urls)
    _stopped(r, "does not record", "/postgres")
    assert server.owner.password not in r.stdout + r.stderr and server.runtime.password not in r.stdout + r.stderr
    assert state() == before
    assert pg_bootstrap._sign_in_problem(server.runtime.username, server.runtime.password) is None


def test_the_default_run_uses_a_throwaway_sqlite_database_and_no_other(tmp_path):
    """Whatever DATABASE_URL, ZA_DATA_DIR and the environment of the shell say; the database they name is not touched."""
    mine = tmp_path / "assure.db"
    with sqlite3.connect(mine) as c:
        c.execute("CREATE TABLE kept (x)")
    before = mine.read_bytes()
    url = f"sqlite:///{mine.as_posix()}"
    r = _pytest(ONE_TEST, DATABASE_URL=url, DATABASE_ADMIN_URL=url, ZA_DATA_DIR=str(tmp_path), ZA_ALLOW_SQLITE="1",
                ZA_ENVIRONMENT="development")
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr
    assert mine.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["assure.db"]


# ---------------------------------------------------------------- who records it
def test_a_database_is_recorded_only_where_it_is_created():
    """CI's bootstrap records each database it creates, right after creating it, and stops at the first failure, which
    CREATE DATABASE on an existing one is. Nothing else in the repository alters a database's settings."""
    bootstrap = REPOSITORY / ".github" / "scripts" / "ci_postgres_bootstrap.sql"
    sql = [line for line in bootstrap.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("--")]
    assert sql[0] == "\\set ON_ERROR_STOP on"
    created = [re.fullmatch(r"CREATE DATABASE (\w+) OWNER assure;", line) for line in sql]
    names = [m[1] for m in created if m]
    assert names == ["assure_test_rls", "assure_test"]
    for i, m in enumerate(created):
        if m:
            assert sql[i + 1] == f"ALTER DATABASE {m[1]} SET {guard.MARKER} = 'test';"
    assert sum("ALTER DATABASE" in line for line in sql) == len(names)
    code = [p for folder in (BACKEND / "app", BACKEND / "migrations", BACKEND / "tests", BACKEND / "tools", REPOSITORY / ".github")
            for p in folder.rglob("*") if p.suffix in (".py", ".sql", ".yml", ".mako") and p not in (bootstrap, Path(__file__).resolve())]
    assert len(code) > 100
    writes = re.compile(r"ALTER\s+(DATABASE|SYSTEM)\b", re.I)
    assert [p.name for p in code if writes.search(p.read_text(encoding="utf-8"))] == ["database_guard.py"]  # its instructions
