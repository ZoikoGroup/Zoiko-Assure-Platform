"""What `python -m app.migrate upgrade` and `downgrade` refuse before they change anything (app/migrate.py,
app/pg_bootstrap.py). Reproduced on 23 December 2026: an `upgrade` that was given another installation's
DATABASE_ADMIN_URL next to a developer's own settings changed that installation's context key, runtime password and
accounts; a deployment to one database locked out the API on another database of the same server; and a downgrade ran in
production.

  * DATABASE_URL and DATABASE_ADMIN_URL must lead to the same database, as the servers themselves answer;
  * a runtime password that is there is replaced in development and test only, with a warning;
  * a downgrade runs in development and test only.

What they make of the environment that the server records for a database: test_migration_environment_guard.py. Here it
records none, and they do as they did before they asked. Schemas and roles are throwaway. The runtime role belongs to the
whole server, so these tests change the password of a role of their own, never of the session's. Refusals change
nothing, so their tests share one schema, one revision short of the head: every command would have something to do."""
from __future__ import annotations

import logging
import os
import re
import secrets
import subprocess
import sys
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from test_authorization import db_fingerprint
from test_context_key_protection import BACKEND, OTHER, OWN, Installation
from test_installation_provisioning import _environment, _recorded, _without_record, context_file  # noqa: F401
from test_migrations import DDL, executed_sql  # noqa: F401

DEPLOYED, LOCAL = ("staging", "production"), ("development", "test")
NO_ENVIRONMENT = (None, "", "Production", "development ", "TEST", "prod", "dev", "qa")
DIFFERENT, UNKNOWN = "lead to different databases", "could not be established"
NO_SIGN_IN = "does not sign in as the runtime role"
WRITES = re.compile(r"^\s*(INSERT|UPDATE|DELETE|MERGE|COPY)\b", re.I | re.M)


def _previous() -> str:
    from app import migrate
    return migrate.ScriptDirectory.from_config(migrate.alembic_config()).get_revision("head").down_revision


def _render(url) -> str:
    return url.render_as_string(hide_password=False)


class Target(Installation):
    """A throwaway schema and a runtime role of its own that the commands work on, each call with settings of its own."""

    def __init__(self):
        super().__init__(None, "test")
        self.role, self.password = f"za_guard_{secrets.token_hex(4)}", secrets.token_hex(12)

    def use(self, monkeypatch) -> "Target":
        from app import pg_bootstrap
        self.monkeypatch, self.recorded = monkeypatch, None
        monkeypatch.setattr(pg_bootstrap, "RUNTIME_ROLE", self.role)
        self.give()
        return self

    def give(self, password: str | None = None, query: dict | None = None, **parts) -> str:
        """DATABASE_URL for the next command: this role at the test database, but for what is given here."""
        from app import db, pg_bootstrap
        url = make_url(db.DATABASE_URL).set(username=self.role, password=password or self.password)
        url = _render(url.set(**parts).update_query_dict(query or {}))
        self.monkeypatch.setattr(pg_bootstrap, "DATABASE_URL", url)
        return url

    def signs_in(self, password: str) -> bool:
        from app.db import DATABASE_URL
        from app.pg_bootstrap import _signed_in
        try:
            with _signed_in(make_url(DATABASE_URL).set(username=self.role, password=password)):
                return True
        except DBAPIError:
            return False

    def install(self, environment: str = "test", target: str = "head"):
        return self.upgrade(OWN, environment=environment, provision_role=True, target=target)

    def downgrade(self, target: str, environment: str | None, confirm: bool = True):
        from app import migrate
        _environment(self.monkeypatch, environment)
        _recorded(self.monkeypatch, self.recorded)
        return migrate.downgrade(target, confirm=confirm, schema=self.schema)

    def run(self, command: str, environment: str | None):
        return self.install(environment) if command == "upgrade" else self.downgrade("0002", environment)

    def role_row(self):
        from app.db import admin_engine
        with admin_engine.connect() as c:
            return c.execute(text("SELECT * FROM pg_roles WHERE rolname = :r"), {"r": self.role}).one_or_none()


@contextmanager
def _throwaway():
    from app.db import IS_POSTGRES, admin_engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    made = Target()
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{made.schema}"')
    try:
        yield made
    finally:
        with admin_engine.begin() as c:  # this throwaway schema and role only
            c.exec_driver_sql(f'DROP SCHEMA "{made.schema}" CASCADE')
            c.exec_driver_sql(f'DROP ROLE IF EXISTS "{made.role}"')


@pytest.fixture(scope="module")
def shared(client):
    from app import db
    with _throwaway() as made, pytest.MonkeyPatch.context() as m:
        m.setattr(db, "_context_key_cache", None)
        made.use(m).install(target=_previous())
        m.undo()
        yield made


@pytest.fixture
def target(shared, context_file, monkeypatch):
    """One revision short of the head."""
    return shared.use(monkeypatch)


@pytest.fixture
def fresh(context_file, monkeypatch):
    """A new installation: an empty schema and no runtime role."""
    with _throwaway() as made:
        yield made.use(monkeypatch)


def _refused(target, executed, call, why: str, *secret: str) -> str:
    """`call` is refused for `why` and neither its connection nor any other changed anything. Returns the refusal."""
    from app import migrate
    content, role = target.content(), target.role_row()
    executed.clear()
    with pytest.raises(migrate.OperationRefused, match=why) as e:
        call()
    changes = [s for s in executed if DDL.search(s) or WRITES.search(s)]
    assert [s for s in changes if not s.startswith("SET LOCAL")] == []
    assert target.content() == content and target.role_row() == role
    said = str(e.value)
    assert "Nothing was changed" in said
    from app.db import ADMIN_DATABASE_URL, DATABASE_URL
    hidden = (target.password, make_url(ADMIN_DATABASE_URL).password, make_url(DATABASE_URL).password, OWN, *secret)
    assert not [h for h in hidden if h in said]
    return said


COMMANDS = [("upgrade", name) for name in LOCAL + DEPLOYED] + [("downgrade", name) for name in LOCAL]


# ------------------------------------------------------------------------------------------------ which database
@pytest.mark.parametrize("command, environment", COMMANDS)
def test_another_database_is_refused_before_anything_is_changed(target, executed_sql, command, environment):
    target.give(database="postgres")  # the same server, role and password; another database of it
    said = _refused(target, executed_sql, lambda: target.run(command, environment), DIFFERENT)
    assert "/postgres)" in said and "DATABASE_ADMIN_URL" in said  # and it says which two


@pytest.mark.parametrize("command, environment", COMMANDS)
def test_another_database_is_refused_also_where_the_runtime_role_cannot_sign_in(target, executed_sql, command,
                                                                                environment):
    """The migration role then asks in its place, at the address it signs in to anyway."""
    other = secrets.token_hex(12)
    target.give(other, database="postgres")
    _refused(target, executed_sql, lambda: target.run(command, environment), DIFFERENT, other)
    assert target.signs_in(target.password)


@pytest.mark.parametrize("command", ["upgrade", "downgrade"])
def test_a_copy_of_the_database_on_another_server_is_another_database(target, executed_sql, monkeypatch, command):
    """A restored copy keeps its name and its OID; what differs is when its server started."""
    from app import pg_bootstrap
    real = pg_bootstrap._identity

    def copy(conn):
        started, oid = real(conn)
        return (started - timedelta(microseconds=1), oid) if conn.engine.url.username == target.role else (started, oid)
    monkeypatch.setattr(pg_bootstrap, "_identity", copy)
    _refused(target, executed_sql, lambda: target.run(command, "test"), DIFFERENT)


@pytest.mark.parametrize("command, environment", [("upgrade", "production"), ("downgrade", "test")])
@pytest.mark.parametrize("where", ["no such database", "nobody listens there", "another host"])
def test_a_database_that_cannot_be_told_is_refused(target, executed_sql, monkeypatch, command, environment, where):
    from app import pg_bootstrap
    from app.db import ADMIN_DATABASE_URL
    monkeypatch.setenv("ZA_DB_CONNECT_TIMEOUT", "2")
    here, real = make_url(ADMIN_DATABASE_URL).host, pg_bootstrap._signed_in
    wrong, asked = secrets.token_hex(12), []
    if where == "another host":  # another name of this one, which nothing but signing in could tell
        target.give(wrong, host="localhost" if here == "127.0.0.1" else "127.0.0.1")
    else:
        target.give(**({"database": "za_none_" + secrets.token_hex(4)} if where == "no such database" else {"port": 1}))
    monkeypatch.setattr(pg_bootstrap, "_signed_in", lambda url: asked.append(url) or real(url))
    _refused(target, executed_sql, lambda: target.run(command, environment), UNKNOWN, wrong)
    owner = [(u.host, u.database) for u in asked if u.username != target.role]  # its password goes to no other address
    assert owner == ([(here, asked[0].database)] if where == "no such database" else [])


@pytest.mark.parametrize("environment", LOCAL + DEPLOYED)
def test_a_new_installation_gets_its_runtime_role(fresh, caplog, environment):
    """There is no such role yet to sign in with, and no password to replace."""
    fresh.password = "p@ss:/w%rd 100%s 5%% #\u00e9'?&=" + secrets.token_hex(4)
    assert fresh.password not in fresh.give()  # encoded, as it must be in a URL
    before, after = fresh.install(environment)
    assert (before.kind, after.kind) == ("EMPTY", "CURRENT") and fresh.signs_in(fresh.password)
    assert caplog.records == []


@pytest.mark.parametrize("environment", LOCAL + DEPLOYED)
@pytest.mark.parametrize("written", ["as usual", "in the query"])
def test_the_same_database_is_accepted_however_it_is_written(target, environment, written):
    from app.db import DATABASE_URL
    here = make_url(DATABASE_URL)
    if written == "in the query":
        target.give(host=None, port=None, database=None, query={
            "host": here.host, "port": str(here.port or 5432), "dbname": here.database, "application_name": "za guard"})
    assert target.install(environment, target=_previous())[1].revision == _previous()


def test_the_same_database_is_accepted_under_another_name_of_its_host(target, monkeypatch):
    from app.db import DATABASE_URL
    monkeypatch.setenv("ZA_DB_CONNECT_TIMEOUT", "2")
    target.give(host="localhost" if make_url(DATABASE_URL).host == "127.0.0.1" else "127.0.0.1")
    assert target.install("production", target=_previous())[1].revision == _previous()


# ------------------------------------------------------------------------------------------------ the runtime password
@pytest.mark.parametrize("environment", DEPLOYED)
def test_a_deployment_never_replaces_the_runtime_password(target, executed_sql, caplog, environment):
    other = secrets.token_hex(12)
    target.give(other)
    said = _refused(target, executed_sql, lambda: target.install(environment), NO_SIGN_IN, other)
    assert target.role in said and target.signs_in(target.password) and not target.signs_in(other)
    assert caplog.records == []  # refused, not warned about


@pytest.mark.parametrize("environment", DEPLOYED)
def test_a_runtime_role_that_was_disabled_stays_disabled_in_a_deployment(target, executed_sql, environment):
    from app.db import admin_engine
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'ALTER ROLE "{target.role}" NOLOGIN')
    try:
        _refused(target, executed_sql, lambda: target.install(environment), NO_SIGN_IN)
        assert target.role_row().rolcanlogin is False
    finally:
        with admin_engine.begin() as c:
            c.exec_driver_sql(f'ALTER ROLE "{target.role}" LOGIN')


@pytest.mark.parametrize("environment", LOCAL)
def test_a_local_machine_replaces_the_runtime_password_and_says_so(target, caplog, environment):
    earlier, target.password = target.password, secrets.token_hex(12)
    target.give()
    with caplog.at_level(logging.WARNING, logger="app.pg_bootstrap"):
        target.install(environment, target=_previous())
        said = [r.getMessage() for r in caplog.records]
        assert len(said) == 1 and said[0].startswith(f"The password of the runtime role '{target.role}' will be replaced")
        target.install(environment, target=_previous())  # it signs in now: nothing to replace, nothing to warn about
    assert len(caplog.records) == 1
    assert target.signs_in(target.password) and not target.signs_in(earlier)
    assert target.password not in caplog.text and earlier not in caplog.text


@pytest.mark.parametrize("environment", LOCAL + DEPLOYED)
def test_a_runtime_role_that_signs_in_is_left_as_it_is(target, executed_sql, caplog, environment):
    target.install(environment, target=_previous())
    assert [s for s in executed_sql if re.search(r"\b(ALTER|CREATE)\s+ROLE\b", s)] == [] and caplog.records == []


# ------------------------------------------------------------------------------------------------ downgrade
@pytest.mark.parametrize("environment", DEPLOYED + NO_ENVIRONMENT)
def test_the_downgrade_command_is_refused_outside_development_and_test(client, monkeypatch, capsys, environment):
    from app import migrate
    _environment(monkeypatch, environment)
    monkeypatch.setattr(migrate, "_admin_engine", lambda: pytest.fail("the database was reached"))
    for confirm in (["--confirm"], []):
        assert migrate.main(["downgrade", "0001", *confirm]) == 2
        said = capsys.readouterr()
        assert said.out == "" and said.err.startswith("REFUSED ") and "development and test only" in said.err
        assert "Nothing was changed" in said.err and "--confirm" not in said.err
        assert (f"ZA_ENVIRONMENT is {environment}." if environment in DEPLOYED else "ZA_ENVIRONMENT is not ") in said.err


@pytest.mark.parametrize("environment", DEPLOYED + (None, "developmnt"))
def test_nor_does_the_downgrade_itself_run_there(target, executed_sql, environment):
    _refused(target, executed_sql, lambda: target.downgrade("0002", environment), "development and test only")


@pytest.mark.parametrize("environment", LOCAL)
def test_a_downgrade_still_runs_in_development_and_test_with_its_confirmation(fresh, executed_sql, environment):
    fresh.install()
    executed_sql.clear()
    with pytest.raises(SystemExit, match="--confirm"):
        fresh.downgrade(_previous(), environment, confirm=False)
    assert executed_sql == []
    st = fresh.downgrade(_previous(), environment)
    assert (st.kind, st.revision) == ("BEHIND", _previous())
    assert fresh.install()[1].kind == "CURRENT"


# ------------------------------------------------------------------------------------------------ the operator's command
@pytest.fixture
def operator(client, tmp_path):
    """The command as a process of its own, on the session's database and the session's runtime role, without a record or
    with the real one. Should it change either after all, both are put back, so that only this test fails."""
    from app import db
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    runtime = make_url(db.DATABASE_URL)
    with db.admin_engine.connect() as c:
        key = dict(c.execute(text("SELECT * FROM assure_context_key")).mappings().one())

    def run(*command: str, environment: str, url=runtime, context_key: str | None = None,
            real_record: bool = False) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "REDIS_"))}
        env.update(DATABASE_ADMIN_URL=db.ADMIN_DATABASE_URL, DATABASE_URL=_render(url), ZA_ENVIRONMENT=environment,
                   ZA_DB_CONTEXT_KEY=context_key or db.context_key().hex(), ZA_DATA_DIR=str(tmp_path / "operator"),
                   ZA_SKIP_DOTENV="1", ZA_DEMO_MODE="0", ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL="operator@guard.example",
                   ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD="Operator-" + secrets.token_hex(8))
        start = [sys.executable, "-m", "app.migrate"] if real_record else _without_record("migrate")
        return subprocess.run([*start, *command], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=180)
    yield run
    from app import pg_bootstrap
    with db.admin_engine.begin() as c:
        c.execute(text("UPDATE assure_context_key SET key_id = :key_id, k_ipad = :k_ipad, k_opad = :k_opad, "
                       "provisioned_at = :provisioned_at WHERE key_id <> :key_id"), key)
        if pg_bootstrap._sign_in_problem(runtime.username, runtime.password):
            c.exec_driver_sql(f"ALTER ROLE \"{runtime.username}\" WITH LOGIN PASSWORD '{runtime.password}'")


def _untouched(run) -> subprocess.CompletedProcess:
    """`run` refuses (exit 2), says nothing secret and leaves every row, the context key and the runtime password."""
    from app import db, pg_bootstrap
    runtime, owner = make_url(db.DATABASE_URL), make_url(db.ADMIN_DATABASE_URL)
    before = db_fingerprint()
    r = run()
    assert r.returncode == 2 and r.stdout == "" and r.stderr.startswith(("REFUSED ", "REFUSED: ")), r.stderr
    assert not [s for s in (runtime.password, owner.password, OTHER, db.context_key().hex()) if s in r.stderr]
    assert db_fingerprint() == before
    assert pg_bootstrap._sign_in_problem(runtime.username, runtime.password) is None
    with db.engine.connect() as c:
        assert c.execute(text("SELECT assure_context_key_id()")).scalar() == db.context_key_id(db.context_key())
    return r


@pytest.mark.parametrize("environment", LOCAL)
def test_a_developers_settings_change_nothing_on_another_installation(operator, environment):
    """The case of 23 December: only DATABASE_ADMIN_URL is the other installation's. The context key, the runtime
    password, the bootstrap account and DATABASE_URL are the developer's own."""
    from app.db import DATABASE_URL
    own = make_url(DATABASE_URL).set(database="postgres", password="developer-" + secrets.token_hex(6))
    r = _untouched(lambda: operator("upgrade", environment=environment, url=own, context_key=OTHER))
    assert DIFFERENT in r.stderr and own.password not in r.stderr


@pytest.mark.parametrize("environment", DEPLOYED)
def test_a_deployment_with_a_stale_runtime_password_locks_nobody_out(operator, environment):
    from app.db import DATABASE_URL
    stale = make_url(DATABASE_URL).set(password="stale-" + secrets.token_hex(6))
    r = _untouched(lambda: operator("upgrade", environment=environment, url=stale))
    assert NO_SIGN_IN in r.stderr and stale.password not in r.stderr
    assert operator("upgrade", environment="test").returncode == 0  # and with the right one it runs


@pytest.mark.parametrize("environment", DEPLOYED)
def test_the_downgrade_command_changes_nothing_in_a_deployment(operator, environment):
    from app import migrate
    r = _untouched(lambda: operator("downgrade", migrate.head_revision(), "--confirm", environment=environment))
    assert "development and test only" in r.stderr
