"""Which PostgreSQL database this suite may use: only one its own server records as a test database.

The suite migrates the database it is given, seeds it, replaces the context key it holds and resets every sign-in
password in it. Reproduced on 24 December 2026: pointed at an installed database marked production, it did all of that,
changed the runtime role's password for the whole server, and reported "5 passed".

A run on PostgreSQL (ZA_TEST_DATABASE_URL) therefore goes no further than tests/conftest.py unless all of this holds:

* the person or job running it says so: ZA_ENVIRONMENT is exactly `test`;
* the server says so: the database's own settings hold MARKER with exactly the value `test`. Missing, unknown or the name
  of another environment, it is refused. The database's name proves nothing and is not looked at;
* both URLs lead to that one database, as the server answers (app/pg_bootstrap.py refuse_other_database);
* the runtime role, if the server has it already, can sign in with the password given. It belongs to the whole server, so
  setting up the suite would change its password for every other database there.

The marker is written once, by the server's superuser, for a database made for the tests:

    CREATE DATABASE assure_test OWNER assure;
    ALTER DATABASE assure_test SET zoiko_assure.environment = 'test';

PostgreSQL lets nobody but a superuser record a setting of this kind, so neither the suite nor the application, whose roles
are not superusers, can mark a database, or change or remove a marker that is there. Nothing here ever tries to. It is read
from the server's catalog, not with current_setting(), which would also answer what a connection was told to say. A copy
made with CREATE DATABASE ... TEMPLATE does not inherit it.

What is read here is read in a read-only transaction, before anything else connects."""
from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

TEST, OTHERS = "test", ("development", "staging", "production")
MARKER = "zoiko_assure.environment"
RUNTIME_URL, OWNER_URL = "ZA_TEST_DATABASE_URL", "ZA_TEST_DATABASE_ADMIN_URL"
NOTHING_DONE = "No test ran and nothing was changed."


class NotATestDatabase(RuntimeError):
    """This database was not shown to be a test database. Says why, without any password."""


def _refuse(why: str):
    raise NotATestDatabase(f"Refusing to run the tests: {why}. {NOTHING_DONE}") from None


def check_settings(environ: Mapping[str, str]) -> None:
    """What can be told before connecting: this is declared a test run, on a PostgreSQL database named by both URLs."""
    if environ.get("ZA_ENVIRONMENT") != TEST:
        _refuse(f"{RUNTIME_URL} names a database, and the suite changes the one it is given, but ZA_ENVIRONMENT is not "
                f"exactly {TEST!r}. Set it for this run only")
    for name in (RUNTIME_URL, OWNER_URL):
        if not (environ.get(name) or "").startswith("postgresql"):
            _refuse(f"{name} is not a PostgreSQL URL. Set both {RUNTIME_URL} and {OWNER_URL}, or neither for a throwaway "
                    "SQLite database")


def recorded_environment(conn) -> str | None:
    """What the server records as the environment of the database `conn` is on: the setting of the database itself, for
    every role. None if nothing is recorded."""
    settings = conn.execute(text(
        "SELECT s.setconfig FROM pg_catalog.pg_db_role_setting s JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase "
        "WHERE d.datname = pg_catalog.current_database() AND s.setrole = 0")).scalar()
    return next((value for name, _, value in (s.partition("=") for s in settings or ()) if name == MARKER), None)


def check_marker(recorded: str | None, where: str) -> None:
    if recorded == TEST:
        return
    if recorded is None:
        _refuse(f"the server does not record {where} as a test database, whatever its name. If it was made for these tests, "
                f"and holds nothing else, the server's superuser marks it (README.md, Tests on PostgreSQL)")
    if recorded in OTHERS:
        _refuse(f"the server records {where} as a {recorded} database")
    _refuse(f"the server records an environment for {where} that is not known here")


def refuse_unless_test_database() -> None:
    """Raises NotATestDatabase unless the database that DATABASE_URL and DATABASE_ADMIN_URL lead to is recorded as a test
    database and setting the suite up there changes nothing outside it. Read-only."""
    from app import pg_bootstrap
    from app.db import ADMIN_DATABASE_URL, DATABASE_URL, describe_url
    where, runtime = describe_url(ADMIN_DATABASE_URL), make_url(DATABASE_URL)
    try:
        with pg_bootstrap._signed_in(make_url(ADMIN_DATABASE_URL)) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL search_path TO pg_catalog"))
            check_marker(recorded_environment(conn), where)
            pg_bootstrap.refuse_other_database(conn)
            role_exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": runtime.username}).scalar()
    except pg_bootstrap.DifferentDatabaseError as e:
        _refuse(str(e).replace("DATABASE_", "ZA_TEST_DATABASE_").rstrip("."))  # the names the caller set
    except DBAPIError as e:
        _refuse(f"{where} could not be asked what it is ({pg_bootstrap._reason(e)})")
    if role_exists and (why := pg_bootstrap._sign_in_problem(runtime.username, runtime.password or "")):
        _refuse(f"{RUNTIME_URL} does not sign in as {runtime.username!r}, which this server has already ({why}). The role "
                "belongs to the whole server, and the suite would give it another password. Supply the one it has")
