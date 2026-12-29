"""Runtime-role provisioning and verification (DAT-REQ-004/027, SEC-REQ-023).

The schema itself is no longer built here: tables, row-level security and grants are versioned migrations applied by
``python -m app.migrate`` (``ensure_runtime_role`` runs inside that transaction, with the owner role). API start-up
only calls the read-only ``verify_environment``, ``verify_runtime_role`` and ``verify_context_key``, as the runtime role
itself.

From revision 0007 (ZA-DAT-001 §13) the runtime login holds its privileges through exactly one membership,
``assure_app_rw`` (INHERIT, without SET or ADMIN), and that group role is itself a member of nothing: the runtime
credential cannot reach the owner, the migrator or any administrative role.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from . import environment
from .db import ADMIN_DATABASE_URL, DATABASE_URL, _make_engine, describe_url
from .environment import RECORD as ENVIRONMENT_RECORD, recorded_environment  # noqa: F401  (app/migrate.py asks here)

RUNTIME_ROLE = "assure_app"  # the runtime login (DATABASE_URL); its privileges come from APP_RW_ROLE since 0007
APP_RW_ROLE = "assure_app_rw"  # ZA-DAT-001 §13 "Approved DML under RLS; no BYPASSRLS; no DDL" (migration 0007)

# Attributes the runtime role must never hold (ZA-DAT-001 DAT-REQ-004/027, ZA-SEC-001 SEC-REQ-023).
_FORBIDDEN_ATTRS = {"rolsuper": "SUPERUSER", "rolcreatedb": "CREATEDB", "rolcreaterole": "CREATEROLE",
                    "rolreplication": "REPLICATION", "rolbypassrls": "BYPASSRLS"}


class RuntimeRoleError(RuntimeError):
    """The runtime role cannot be put into, or is not in, its least-privilege state; start-up must stop."""


class RuntimePasswordMismatch(RuntimeRoleError):
    """DATABASE_URL does not sign in as the runtime role that is there; the role was left as it is."""


class WrongEnvironment(RuntimeError):
    """The server records the database as one of another environment than ZA_ENVIRONMENT names; nothing was changed."""


class DifferentDatabaseError(RuntimeError):
    """DATABASE_URL does not lead to the database that DATABASE_ADMIN_URL is about to change; nothing was changed."""


# ---------------------------------------------------------------- which database DATABASE_URL leads to
@contextmanager
def _signed_in(url):
    """A connection of its own, never one from a pool: whether `url` signs in now, configured as the API's are."""
    engine = _make_engine(url.render_as_string(hide_password=False))
    try:
        with engine.connect() as conn:
            yield conn
    finally:
        engine.dispose()


def _reason(e: DBAPIError) -> str:
    """The server's or the driver's own first line. Neither repeats a password."""
    return (str(e.orig).strip().splitlines() or [type(e.orig).__name__])[0]


def _identity(conn) -> tuple:
    """Which database of which running server this is. Names, addresses and ports do not tell: one database has several,
    and a restored copy keeps its name, its OID and even its server's system identifier. But a copy is served by a server
    of its own, started at another time, and while a connection is open its server has not restarted."""
    return tuple(conn.execute(text("SELECT pg_postmaster_start_time(), oid FROM pg_database "
                                   "WHERE datname = current_database()")).one())


def _address(url) -> tuple:
    """Where the driver would connect, a `?host=` or `?port=` in the URL included."""
    args = url.get_dialect()().create_connect_args(url)[1]
    return str(args.get("host") or "").lower(), args.get("hostaddr"), str(args.get("port") or 5432)


def refuse_other_database(conn) -> None:
    """Raises DifferentDatabaseError unless DATABASE_URL leads to the very database `conn` (the migration role's
    connection) is about to change. Read-only.

    The runtime role signs in and the two answers are compared. Where it cannot (a new installation has no such role
    yet, or it has another password), the migration role asks in its place, but only at the address it signs in to
    anyway: its password goes nowhere else. If neither can tell, that is a refusal too."""
    runtime, owner = make_url(DATABASE_URL), conn.engine.url
    names = f"DATABASE_ADMIN_URL ({describe_url(owner)}) and DATABASE_URL ({describe_url(runtime)})"
    urls = [runtime]
    if _address(runtime) == _address(owner):
        urls.append(runtime.set(username=owner.username, password=owner.password))
    reasons = []
    for url in urls:
        try:
            with _signed_in(url) as other:
                same = _identity(other) == _identity(conn)
        except DBAPIError as e:
            reasons.append(_reason(e))
            continue
        if not same:
            raise DifferentDatabaseError(f"{names} lead to different databases. Nothing was changed. Both must lead to "
                                         "the one database this command is meant for.")
        return
    raise DifferentDatabaseError(f"whether {names} lead to the same database could not be established "
                                 f"({'; '.join(reasons)}). Nothing was changed. Correct DATABASE_URL; before the runtime "
                                 "role exists, write the same host and port in both.")


# ---------------------------------------------------------------- the runtime role
def _role_ddl(conn, statement: str, role: str) -> None:
    # The statement carries the password literal: run it without SQLAlchemy parameter parsing and never let the SQL
    # text reach an exception message or traceback. The driver still reads % as a parameter: 100%s became 100$1.
    try:
        conn.exec_driver_sql(statement.replace("%", "%%"))
    except DBAPIError as e:
        diag = getattr(e.orig, "diag", None)
        msg = diag.message_primary if diag else type(e.orig).__name__
        detail = f" ({diag.message_detail})" if diag and diag.message_detail else ""
        raise RuntimeRoleError(f"Could not provision runtime role {role!r}: {msg}{detail}") from None


def _assert_least_privilege(conn, role: str) -> None:
    """Fail closed unless `role` is least-privilege. Read-only: start-up never tries to remove privileges, because on
    PostgreSQL 16+ only a role holding an attribute may change it, and a misconfigured role needs a human anyway."""
    params = {"r": role}
    row = conn.execute(text("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
                            "FROM pg_roles WHERE rolname = :r"), params).mappings().one()
    problems = [name for col, name in _FORBIDDEN_ATTRS.items() if row[col]]
    if conn.execute(text("SELECT 1 FROM pg_database WHERE datname = current_database() "
                         "AND datdba = (SELECT oid FROM pg_roles WHERE rolname = :r)"), params).scalar():
        problems.append("owns the database")
    owned = conn.execute(text("SELECT count(*) FROM pg_class "
                              "WHERE relowner = (SELECT oid FROM pg_roles WHERE rolname = :r)"), params).scalar()
    if owned:
        problems.append(f"owns {owned} relation(s)")
    # One membership is expected from revision 0007: assure_app_rw, inherited only (no SET ROLE, no ADMIN OPTION).
    member_of = conn.execute(text("SELECT g.rolname, m.admin_option, m.set_option FROM pg_auth_members m "
                                  "JOIN pg_roles g ON g.oid = m.roleid "
                                  "WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = :r) ORDER BY 1"),
                             params).all()
    unexpected = sorted({g for g, admin, can_set in member_of if g != APP_RW_ROLE or admin or can_set})
    if unexpected:
        problems.append("is a member of " + ", ".join(unexpected))
    if any(g == APP_RW_ROLE for g, _, _ in member_of):
        rw = conn.execute(text("SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
                               "(SELECT count(*) FROM pg_auth_members WHERE member = r.oid) FROM pg_roles r "
                               "WHERE rolname = :g"), {"g": APP_RW_ROLE}).one()
        if any(rw[:6]) or rw[6]:
            problems.append(f"inherits from {APP_RW_ROLE}, which has LOGIN, an elevated attribute or a membership")
    if problems:
        raise RuntimeRoleError(f"Refusing to start: runtime role {role!r} is not least-privilege ({'; '.join(problems)}). "
                               "Correct the role as a superuser; start-up never grants or tolerates these.")


def _sign_in_problem(role: str, password: str) -> str | None:
    """Why DATABASE_URL does not sign in as `role` with `password`, or None if it does. PostgreSQL shows nobody but a
    superuser what a password is, so the only way to know is to use it."""
    try:
        with _signed_in(make_url(DATABASE_URL).set(username=role, password=password)):
            return None
    except DBAPIError as e:
        return _reason(e)


def _provision_runtime_role(conn, role: str, password: str) -> None:
    """Create `role`, or make sure DATABASE_URL signs in as the one that is there. A role that it does sign in as is left
    as it is. Otherwise development and test replace its password, with a warning, and any other environment refuses."""
    q = conn.dialect.identifier_preparer.quote(role)
    lit = "'" + password.replace("'", "''") + "'"
    if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        # Existing role: inspect first, then touch at most LOGIN and PASSWORD, which a CREATEROLE owner holding ADMIN
        # OPTION may change. Never re-state SUPERUSER/BYPASSRLS/REPLICATION/CREATEDB here: on PostgreSQL 16+ a
        # non-superuser may not even mention an attribute it does not itself hold, even to switch it off.
        _assert_least_privilege(conn, role)
        if (problem := _sign_in_problem(role, password)) is not None:
            if environment.deployed():
                raise RuntimePasswordMismatch(
                    f"DATABASE_URL does not sign in as the runtime role {role!r}, which exists already ({problem}). Nothing "
                    "was changed. The role belongs to the whole PostgreSQL server: with another password, every API that "
                    "uses the present one would be locked out, also one on another database of that server. Supply the "
                    "password the role has; it is never replaced here.")
            logging.getLogger(__name__).warning(
                "The password of the runtime role %r will be replaced by the one in DATABASE_URL, which does not sign in "
                "(%s). The role belongs to the whole PostgreSQL server: an API on any of its databases that still uses the "
                "earlier password is locked out until it is given this one.", role, problem)
            _role_ddl(conn, f"ALTER ROLE {q} WITH LOGIN PASSWORD {lit}", role)
    else:
        # Switching privileges OFF is permitted at CREATE time for any CREATEROLE role; only switching them on is not.
        _role_ddl(conn, f"CREATE ROLE {q} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
                        f"PASSWORD {lit}", role)
    _assert_least_privilege(conn, role)


def _runtime_url():
    app_url = make_url(DATABASE_URL)
    if ADMIN_DATABASE_URL and app_url.username == make_url(ADMIN_DATABASE_URL).username:
        raise RuntimeError("DATABASE_URL must use a non-owner role (e.g. assure_app) so row-level security applies; "
                           "use DATABASE_ADMIN_URL for the owner role.")
    if app_url.username != RUNTIME_ROLE:
        raise RuntimeRoleError(f"DATABASE_URL must connect as {RUNTIME_ROLE!r}: the row-level security policies and "
                               f"grants (migration 0002) name that role, so any other role would bypass them.")
    return app_url


def ensure_runtime_role(conn) -> None:
    """Create or update the runtime role, then prove it is least-privilege. Owner role, inside the migration transaction."""
    app_url = _runtime_url()
    # NOBYPASSRLS / non-owner: the runtime role can never see across tenants outside system scope
    _provision_runtime_role(conn, app_url.username, app_url.password or "")
    if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :g"), {"g": APP_RW_ROLE}).scalar():
        # a runtime login (re)created after revision 0007 gets its one membership (0007 grants it on first upgrade)
        _role_ddl(conn, f'GRANT {APP_RW_ROLE} TO {conn.dialect.identifier_preparer.quote(app_url.username)} '
                        "WITH INHERIT TRUE, SET FALSE", app_url.username)


def verify_environment(conn) -> None:
    """Start-up check, and /health's: raises WrongEnvironment if the server records the database that `conn`, a connection
    of the API's own, is on as one of another environment, or of one this build does not know. The database's name is not
    looked at. One without a record passes, as before: whether each must have one, and an identity beyond its environment,
    is not decided. Read-only: the record is never written here."""
    if conn.dialect.name != "postgresql":
        return  # an isolated test run on SQLite, which has no such record
    if another := environment.another_environment(recorded_environment(conn)):
        raise WrongEnvironment(f"Refusing to start: {another}. Nothing was changed. DATABASE_URL and "
                               f"{environment.SETTING} must be those of one installation.")


def verify_context_key(conn) -> None:
    """Start-up check, as the runtime role: the database verifies contexts signed with this process's key (0007)."""
    from .db import context_key, context_key_id
    expected = context_key_id(context_key())
    found = conn.execute(text("SELECT assure_context_key_id()")).scalar()
    if found != expected:
        raise RuntimeRoleError("Refusing to start: the database does not hold this process's context key "
                               f"({'none provisioned' if found is None else 'a different key'}), so every tenant context "
                               "would be refused. Run `python -m app.migrate upgrade` with the same ZA_DATA_DIR or "
                               "ZA_DB_CONTEXT_KEY as the API.")


def verify_runtime_role(conn) -> None:
    """Start-up check, read-only: the runtime role exists and is least-privilege. Never creates or alters it."""
    role = _runtime_url().username
    if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar():
        raise RuntimeRoleError(f"Runtime role {role!r} does not exist. Run `python -m app.migrate upgrade`, which "
                               "provisions it (docs/database-migrations.md).")
    _assert_least_privilege(conn, role)
