"""A deployment never replaces the database context key (app/migrate.py; docs/ci-cd.md, "Database context key").

The API signs every transaction with that key and the database verifies it. An `upgrade` given another key used to put it
in the database's copy, with a warning: every signed-in user was refused at once (401) and every sign-in failed (500),
while /health still answered 200 (final audit, 23 December 2026). In staging and production another key is now refused
before the backup, before the migrations and once more where the key is stored.

Keys and schemas are throwaway. The tests against the running API use the session's own test database, as its operator
would: the command is a process of its own, with the key it is given."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text

from conftest import H
from test_authorization import db_fingerprint
from test_installation_provisioning import _environment, _recorded, _steps, _without_record, context_file  # noqa: F401

BACKEND = Path(__file__).resolve().parents[1]
DEPLOYED, LOCAL = ("staging", "production"), ("development", "test")
OWN, OTHER = "ab" * 32, "cd" * 32
REFUSED = "the database already holds a context key, and it is not the one given here"
CHECK, STEP = "check-context-key", "Check the database context key"


def _identifier(key: str) -> str:
    from app.db import context_key_id
    return context_key_id(bytes.fromhex(key))


def _give(monkeypatch, key: str | None) -> None:
    """What a new process is given: nothing is remembered from the one before."""
    from app import db
    monkeypatch.setattr(db, "_context_key_cache", None)
    monkeypatch.delenv("ZA_DB_CONTEXT_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("ZA_DB_CONTEXT_KEY", key)


# ------------------------------------------------------------------------------------------------ the rule, any database
@pytest.mark.parametrize("name", [*DEPLOYED, *LOCAL])
def test_the_check_tells_no_key_the_same_key_and_another_key_apart(context_file, monkeypatch, name):
    from app import migrate
    _environment(monkeypatch, name)
    _give(monkeypatch, OWN)
    for held, answer in ((None, False), (_identifier(OWN), True)):
        monkeypatch.setattr(migrate, "_held_context_key", lambda *a, held=held: held)
        assert migrate.refuse_other_context_key(None) is answer
    monkeypatch.setattr(migrate, "_held_context_key", lambda *a: _identifier(OTHER))
    with pytest.raises(migrate.ContextKeyMismatch, match=REFUSED) as e:
        migrate.refuse_other_context_key(None)
    said = str(e.value)
    assert "Nothing was changed" in said
    assert not [s for s in (OWN, OTHER, _identifier(OWN), _identifier(OTHER)) if s in said]
    assert not context_file.parent.exists()


@pytest.mark.parametrize("name, key, why", [
    ("staging", None, "None is generated outside development and test"),
    ("production", None, "None is generated outside development and test"),
    ("production", "7f3a not a key", "must be hexadecimal"), ("production", "7f3a", "must be 32 to 64 bytes"),
    ("Production", OWN, "ZA_ENVIRONMENT is not "), (None, OWN, "ZA_ENVIRONMENT is not ")])
@pytest.mark.parametrize("command", [CHECK, "upgrade"])
def test_neither_command_reaches_the_database_without_a_usable_key_and_environment(context_file, monkeypatch, capsys,
                                                                                   command, name, key, why):
    from app import auth, migrate
    _environment(monkeypatch, name)
    _give(monkeypatch, key)
    monkeypatch.setattr(auth, "DEMO_MODE", False)
    monkeypatch.setattr(migrate, "_admin_engine", lambda: pytest.fail("the database was reached"))
    assert migrate.main([command]) == 1
    said = capsys.readouterr()
    assert why in said.err and said.out == "" and "7f3a" not in said.err and OWN not in said.err
    assert not context_file.parent.exists()  # and no key was made


# ------------------------------------------------------------------------------------------------ on a schema of its own
class Installation:
    """A throwaway schema that `migrate.upgrade` sets up; every call is a process of its own, with the key it is given."""

    recorded = None  # what the server records for the database (test_migration_environment_guard.py)

    def __init__(self, monkeypatch, name: str):
        self.monkeypatch, self.schema, self.name = monkeypatch, f"za_ctxk_{secrets.token_hex(4)}", name

    def upgrade(self, key: str | None, target: str = "head", environment: str | None = None, **kw):
        from app import migrate
        _environment(self.monkeypatch, environment or self.name)
        _recorded(self.monkeypatch, self.recorded)
        _give(self.monkeypatch, key)
        return migrate.upgrade(target, schema=self.schema, **{"provision_role": False, **kw})

    def key(self) -> dict | None:
        """The key row the database holds, all of it: when it was provisioned included."""
        from app.db import admin_engine
        with admin_engine.connect() as c:
            row = c.execute(text(f"SELECT * FROM {self.schema}.assure_context_key")).mappings().one_or_none()
            return dict(row) if row else None

    def content(self) -> str:
        """Everything in the schema: its revision, its definition, every row of every table."""
        from app import migrate
        from app.db import admin_engine
        h = hashlib.sha256()
        with admin_engine.connect() as c:
            h.update(json.dumps(migrate.fingerprint(c, self.schema), sort_keys=True).encode())
            for table in sorted(migrate.app_tables(c, self.schema) | {"alembic_version"}):
                rows = c.execute(text(f'SELECT t::text FROM "{self.schema}"."{table}" t')).scalars()
                h.update(json.dumps([table, sorted(rows)]).encode())
        return h.hexdigest()


@pytest.fixture
def installation(context_file, monkeypatch, request):
    from app.db import IS_POSTGRES, admin_engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    made = Installation(monkeypatch, request.param)
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{made.schema}"')
    try:
        yield made
    finally:
        with admin_engine.begin() as c:
            c.exec_driver_sql(f'DROP SCHEMA "{made.schema}" CASCADE')  # this test's throwaway schema only


deployed = pytest.mark.parametrize("installation", DEPLOYED, indirect=True)


@deployed
def test_a_new_installation_gets_the_key_it_is_given_and_keeps_it(installation):
    before, after = installation.upgrade(OWN)
    first = installation.key()
    assert (before.kind, after.kind, first["key_id"]) == ("EMPTY", "CURRENT", _identifier(OWN))
    installation.upgrade(OWN)  # every later deployment, with the same key
    assert installation.key() == first


@deployed
def test_an_installation_from_before_the_key_gets_its_first_one(installation):
    """Below revision 0007 there is nothing to compare with: the revision and the first key arrive together."""
    installation.upgrade(None, target="0006")
    _, after = installation.upgrade(OWN)
    assert after.kind == "CURRENT" and installation.key()["key_id"] == _identifier(OWN)


@deployed
def test_pending_migrations_run_with_the_same_key(installation):
    from app import migrate
    previous = migrate.ScriptDirectory.from_config(migrate.alembic_config()).get_revision("head").down_revision
    installation.upgrade(OWN, target=previous)
    held = installation.key()
    before, after = installation.upgrade(OWN)
    assert (before.kind, before.revision, after.kind) == ("BEHIND", previous, "CURRENT")
    assert installation.key() == held


@deployed
@pytest.mark.parametrize("pending", [True, False], ids=["migrations pending", "at head"])
@pytest.mark.parametrize("given", [OTHER, None], ids=["another key", "no key"])
def test_nothing_is_run_or_changed_without_the_same_key(installation, monkeypatch, pending, given):
    from app import migrate, pg_bootstrap
    previous = migrate.ScriptDirectory.from_config(migrate.alembic_config()).get_revision("head").down_revision
    installation.upgrade(OWN, target=previous if pending else "head")
    before, ran = installation.content(), []
    with monkeypatch.context() as m:
        for step in ("upgrade", "stamp"):
            m.setattr(migrate.command, step, lambda *a, step=step, **k: ran.append(step))
        m.setattr(pg_bootstrap, "ensure_runtime_role", lambda *a: ran.append("runtime role"))
        with pytest.raises(RuntimeError, match=REFUSED if given else "None is generated") as e:
            installation.upgrade(given, provision_role=True)
    assert ran == [] and installation.content() == before
    assert OWN not in str(e.value) and OTHER not in str(e.value)
    _, after = installation.upgrade(OWN)  # and the right key still upgrades it
    assert after.kind == "CURRENT" and installation.key()["key_id"] == _identifier(OWN)


@deployed
def test_the_key_is_not_replaced_even_where_it_is_stored(installation):
    """The last step refuses too, should anything reach it without the check at the start of `upgrade`."""
    from app import migrate
    from app.db import admin_engine
    installation.upgrade(OWN)
    before = installation.key()
    _give(installation.monkeypatch, OTHER)
    with admin_engine.connect() as c:
        with pytest.raises(migrate.ContextKeyMismatch):
            migrate.provision_context_key(c, installation.schema)
        c.commit()  # whatever it had written would be kept
    assert installation.key() == before


@pytest.mark.parametrize("installation", LOCAL, indirect=True)
def test_a_local_machine_replaces_its_key_and_says_so_as_before(installation, context_file, caplog):
    with caplog.at_level(logging.WARNING, logger="app.migrate"):
        installation.upgrade(None)  # makes one of its own
        made = context_file.read_bytes().hex()
        assert installation.key()["key_id"] == _identifier(made) and caplog.records == []
        installation.upgrade(OTHER)
    assert installation.key()["key_id"] == _identifier(OTHER)
    assert [r.getMessage()[:42] for r in caplog.records] == ["The database context key is replaced by th"]
    assert OTHER not in caplog.text and made not in caplog.text


# ------------------------------------------------------------------------------------------------ while the API runs
@pytest.fixture
def running(client, tmp_path):
    """The session's API and database, and the operator's command as a process of its own. Should the command replace the
    key after all, it is put back, so that only this test fails."""
    from app import db
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations and row-level security
    with db.admin_engine.connect() as c:
        held = dict(c.execute(text("SELECT * FROM assure_context_key")).mappings().one())
    assert held["key_id"] == db.context_key_id(db.context_key())

    def command(name: str, environment: str, key: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "REDIS_"))}
        env.update(DATABASE_URL=os.environ["DATABASE_URL"], DATABASE_ADMIN_URL=os.environ["DATABASE_ADMIN_URL"],
                   ZA_ENVIRONMENT=environment, ZA_DB_CONTEXT_KEY=key, ZA_DATA_DIR=str(tmp_path / "runner"),
                   ZA_SKIP_DOTENV="1", ZA_DEMO_MODE="0")
        return subprocess.run([*_without_record("migrate"), name], cwd=BACKEND, env=env, capture_output=True,
                              text=True, timeout=180)
    yield command
    with db.admin_engine.begin() as c:
        c.execute(text("UPDATE assure_context_key SET key_id = :key_id, k_ipad = :k_ipad, k_opad = :k_opad, "
                       "provisioned_at = :provisioned_at WHERE key_id <> :key_id"), held)


def _users(client, token: str) -> list[int]:
    """What the API answers a signed-in user and a new sign-in."""
    from app.auth import DEMO_PASSWORD
    signed_in = {"Authorization": f"Bearer {token}"}
    return [client.get(f"/api/{path}", headers=signed_in).status_code for path in ("auth/session", "org/subjects",
                                                                                   "evidence", "obligations")] + [
        client.post("/api/auth/login", json={"email": "actor-cco@zoiko.example", "password": DEMO_PASSWORD}).status_code]


@pytest.mark.parametrize("name", DEPLOYED)
def test_users_stay_signed_in_when_a_deployment_brings_another_key(client, running, tmp_path, name):
    from app import db
    from app.auth import DEMO_PASSWORD
    token = client.post("/api/auth/login", json={"email": "actor-cco@zoiko.example",
                                                 "password": DEMO_PASSWORD}).json()["token"]
    assert _users(client, token) == [200] * 5
    before, other = db_fingerprint(), secrets.token_hex(32)
    for command in (CHECK, "upgrade"):
        r = running(command, name, other)
        assert r.returncode == 2 and r.stdout == "" and r.stderr.startswith("REFUSED ") and REFUSED in r.stderr, r.stderr
        assert not [s for s in (other, db.context_key().hex(), _identifier(other), db.context_key_id(db.context_key()))
                    if s in r.stderr]
        assert db_fingerprint() == before  # not one row, in any table
        with db.engine.connect() as c:
            assert c.execute(text("SELECT assure_context_key_id()")).scalar() == db.context_key_id(db.context_key())
        assert _users(client, token) == [200] * 5
        before = db_fingerprint()  # the sign-in just made is on record
    assert not [p for p in (tmp_path / "runner").rglob("*") if p.is_file()]


def test_a_deployment_with_the_apis_own_key_goes_on(client, running):
    from app import db
    own, before = db.context_key().hex(), db_fingerprint()
    r = running(CHECK, "production", own)
    assert r.returncode == 0 and "the database holds the one given here (at the head revision" in r.stdout, r.stderr
    assert own not in r.stdout + r.stderr and db_fingerprint() == before  # read-only
    assert running("upgrade", "production", own).returncode == 0
    assert client.get("/api/org/subjects", headers=H("actor-cco")).status_code == 200


# ------------------------------------------------------------------------------------------------ the deployment
def test_the_deployment_checks_the_key_before_the_backup_and_the_migrations():
    _, steps = _steps()
    order = ["Prepare migration tool from the release bundle", "Validate environment and key storage", STEP,
             "Back up the database before migrating", "Apply approved database migrations", "Deploy backend"]
    at = [list(steps).index(n) for n in order]
    assert at == sorted(at)
    step = steps[STEP]
    code = "\n".join(line for line in step.splitlines() if not line.lstrip().startswith("#"))
    assert f"-m app.migrate {CHECK} || {{" in code and "exit 1" in code
    assert "ZA_DB_CONTEXT_KEY: ${{ secrets.ZA_DB_CONTEXT_KEY }}" in code  # the one the migrations and the API are given
    assert "working-directory: ${{ runner.temp }}/backend-release/backend" in code  # the release being deployed
    assert "continue-on-error" not in code and "\n        if:" not in code
    assert "CONTEXT_KEY: ${{ steps.context_key.outcome }}" in steps["Record deployment result"]
    # Nothing before this step holds the credential that could change the database.
    assert [n for n, s in steps.items() if "DATABASE_ADMIN_URL: ${{ secrets." in s][0] == STEP
