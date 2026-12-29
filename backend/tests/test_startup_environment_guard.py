"""The API does not start on a PostgreSQL database that its server records as one of another environment than
ZA_ENVIRONMENT, or of one this build does not know (app/pg_bootstrap.py verify_environment, app/main.py).

Reproduced on 24 December 2026 on a throwaway server: with ZA_ENVIRONMENT=development the API started on a database
recorded as production, served it, and /api/health answered 200 "ok".

Nothing here can record an environment, as the suite's own roles may not (tests/database_guard.py). So this session's
database, really recorded as `test`, is started with the wrong settings, and the other records are stood in for. That a
database without a record is started as before is tested as what it is: whether each must have one is not decided."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app import environment
from test_database_isolation import _record, _Server
from test_migrations import executed_sql  # noqa: F401

BACKEND = Path(__file__).resolve().parents[1]
NAMES = environment.LOCAL + environment.DEPLOYED
UNKNOWN = ["qa-7f3a", "Production", " production", "production ", "", "production, staging"]
READS = re.compile(r"\s*((SELECT|SHOW|SET LOCAL|RESET ALL|DISCARD TEMP)\b|;$)", re.I)  # `;`: the pool asks if a connection lives
UNKNOWN_SAID = "one of an environment this build does not know"
HEALTHY = {"state": "healthy"}


def _on_postgresql() -> None:
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")


def _hidden() -> list[str]:
    """What no refusal may repeat: the credentials and the keys, and where the database is."""
    from app import db
    urls = [make_url(u) for u in (db.DATABASE_URL, db.ADMIN_DATABASE_URL)]
    return [*(u.password for u in urls), *(str(u.port) for u in urls), urls[0].host, urls[0].username, urls[0].database,
            db.context_key().hex(), db.context_key_id(db.context_key()), str(db.DATA_DIR)]


@pytest.fixture
def api(client, monkeypatch):
    """api(name, recorded): starts the API again, start-up checks included, as an installation of that environment, on a
    database recorded as `recorded` (left out: what the server really says). Answers /api/health of the running API."""
    _on_postgresql()
    from app import pg_bootstrap
    from app.main import app
    asked = []
    real = pg_bootstrap.recorded_environment

    def configure(name: str, *recorded: str | None):
        monkeypatch.setenv("ZA_ENVIRONMENT", name)
        monkeypatch.setenv("ZA_KEY_PROVIDER", "stand-in" if name in environment.DEPLOYED else "file")
        monkeypatch.setattr(environment, "MANAGED_PROVIDERS", frozenset({"stand-in"}))  # none is chosen (OPEN-01)

        def reader(conn):
            asked.append(conn.engine.url.username)
            return recorded[0] if recorded else real(conn)
        monkeypatch.setattr(pg_bootstrap, "recorded_environment", reader)

    def start(name: str, *recorded: str | None):
        configure(name, *recorded)
        with TestClient(app) as running:
            return running.get("/api/health")
    start.configure, start.asked = configure, asked
    return start


@pytest.fixture
def nothing_later(monkeypatch):
    """Start-up goes no further than the refusal: not to the automatic migration, which changes a database, either."""
    from app import devmigrate, migrate, pg_bootstrap, redis_client
    for module, name in ((devmigrate, "startup_auto_migrate"), (migrate, "require_current"), (migrate, "provision_data"),
                         (pg_bootstrap, "verify_runtime_role"), (pg_bootstrap, "verify_context_key"),
                         (redis_client.manager, "start")):
        monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("start-up went on after the refusal"))


# ------------------------------------------------------------------------------------------------ the rule and the record
@pytest.mark.parametrize("name", NAMES)
def test_only_the_same_environment_or_none_on_record_is_accepted(monkeypatch, name):
    monkeypatch.setenv("ZA_ENVIRONMENT", name)
    assert environment.another_environment(None) is None and environment.another_environment(name) is None
    for other in set(NAMES) - {name}:
        assert environment.another_environment(other) == (f"the server records this database as a {other} database, and "
                                                          f"ZA_ENVIRONMENT is {name}")
    for unknown in UNKNOWN:
        said = environment.another_environment(unknown)
        assert UNKNOWN_SAID in said and said.endswith(f"ZA_ENVIRONMENT is {name}") and "7f3a" not in said


@pytest.mark.parametrize("settings, recorded", [
    (None, None), (["work_mem=64MB", "zoiko_assure.environment=staging"], "staging"),
    (["zoiko_assure.environment="], ""), (["zoiko_assure.environment= Production"], " Production"),
    (["Zoiko_Assure.Environment=production"], "production"),  # to PostgreSQL the same setting, kept as it was written
    (["ZOIKO_ASSURE.ENVIRONMENT=test", "zoiko_assure.environment=test"], "test"),
    (["Zoiko_Assure.Environment=production", "zoiko_assure.environment=staging"], "production, staging"),
    (["zoiko_assure.environment_name=test", "other.environment=test"], None)])
def test_the_record_is_read_as_the_server_understands_it(settings, recorded):
    assert environment.recorded_environment(_Server(settings)) == recorded


def test_sqlite_has_no_record_and_is_not_asked_for_one(monkeypatch):
    from app import pg_bootstrap
    monkeypatch.setattr(pg_bootstrap, "recorded_environment", lambda conn: pytest.fail("SQLite was asked"))
    with create_engine("sqlite://").connect() as conn:
        assert pg_bootstrap.verify_environment(conn) is None


# ------------------------------------------------------------------------------------------------ start-up
@pytest.mark.parametrize("recorded, name", [("development", "staging"), ("production", "development"),
                                            ("staging", "production"), ("production", "staging"), ("test", "production"),
                                            *((unknown, "production") for unknown in UNKNOWN), ("qa-7f3a", "development")])
def test_a_contradicting_record_stops_the_start_before_anything_else(api, nothing_later, executed_sql, recorded, name):
    from app.pg_bootstrap import RUNTIME_ROLE, WrongEnvironment
    hidden, before = _hidden(), _record()
    executed_sql.clear()
    with pytest.raises(WrongEnvironment) as refused:
        api(name, recorded)
    said = str(refused.value)
    assert said.startswith("Refusing to start: ") and "Nothing was changed" in said and f"ZA_ENVIRONMENT is {name}" in said
    assert (f"a {recorded} database" if recorded in NAMES else UNKNOWN_SAID) in said
    assert "7f3a" not in said and not [h for h in hidden if h in said]
    assert api.asked == [RUNTIME_ROLE]  # the API's own connection, not the migration role's
    assert [s for s in executed_sql if not READS.match(s)] == [] and _record() == before


@pytest.mark.parametrize("recorded", ["the same", None])
@pytest.mark.parametrize("name", NAMES)
def test_the_same_environment_or_no_record_starts_as_before(api, executed_sql, recorded, name):
    before = _record()
    executed_sql.clear()
    r = api(name, name if recorded else None)
    assert r.status_code == 200 and r.json()["components"]["postgresql"] == HEALTHY
    # A deployed environment has no key storage yet, which start-up refuses; here only that refusal is switched off.
    keys_here = name in ("development", "test")
    assert r.json()["status"] == ("ok" if keys_here else "degraded")
    assert (r.json()["components"]["evidence_storage"] == HEALTHY) == keys_here
    assert len(api.asked) == 2  # start-up and /api/health
    assert [s for s in executed_sql if not READS.match(s)] == [] and _record() == before  # nothing is recorded for it


def test_the_servers_own_record_decides(api, nothing_later, monkeypatch):
    """This session's database is recorded as `test`, for real. Its name says so too, and is not looked at."""
    from app.pg_bootstrap import WrongEnvironment
    with pytest.raises(WrongEnvironment, match="records this database as a test database, and ZA_ENVIRONMENT is development"):
        api("development")
    monkeypatch.undo()
    from app.main import app
    with TestClient(app) as running:
        assert running.get("/api/health").status_code == 200


def test_a_record_that_cannot_be_read_is_no_missing_record(api, monkeypatch):
    from app import pg_bootstrap
    api.configure("test")

    def unreadable(conn):
        raise DBAPIError("SELECT", {}, Exception("permission denied for table pg_db_role_setting"))
    monkeypatch.setattr(pg_bootstrap, "recorded_environment", unreadable)
    from app.main import app
    with pytest.raises(DBAPIError, match="permission denied"):
        with TestClient(app):
            pytest.fail("the API started")


# ------------------------------------------------------------------------------------------------ a server of its own
def _serve(database: str | None = None, **extra) -> subprocess.CompletedProcess:
    """`uvicorn app.main:app`, as an installation runs it, on a port the system chooses."""
    from app import db
    url = make_url(db.DATABASE_URL)
    url = url.set(database=database or url.database).render_as_string(hide_password=False)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_", "REDIS_"))}
    env.update(ZA_SKIP_DOTENV="1", ZA_DEMO_MODE="0", ZA_DATA_DIR=str(db.DATA_DIR), PYTHONDONTWRITEBYTECODE="1",
               DATABASE_URL=url, **extra)
    return subprocess.run([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"],
                          cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("database, name, why", [
    (None, "development", "WrongEnvironment: Refusing to start: the server records this database as a test database"),
    ("postgres", "development", "SchemaVersionError: Database schema is not at the revision")])
def test_a_refused_start_serves_nothing(client, database, name, why):
    """No health report either: the address is never opened. The second database has no record, so it is stopped only by
    the check that comes next, as before."""
    _on_postgresql()
    hidden, before = _hidden(), _record()
    r = _serve(database, ZA_ENVIRONMENT=name)
    said = r.stdout + r.stderr
    assert r.returncode == 3 and why in said and "Application startup failed" in said, said[-800:]
    assert "Uvicorn running on" not in said and "Application startup complete" not in said
    message = next(line for line in said.splitlines() if why in line)
    assert not [h for h in hidden if h in message and h != database]
    assert not [h for h in (hidden[0], hidden[1], *hidden[-3:]) if h in said]  # the credentials and keys, nowhere
    assert _record() == before


# ------------------------------------------------------------------------------------------------ /api/health
def test_health_keeps_its_contract(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and set(r.json()) == {"status", "cell_id", "dictionary_version", "demo_mode", "components"}
    assert r.json()["status"] == "ok" and set(r.json()["components"]) == {"application", "postgresql", "evidence_storage", "redis"}
    assert r.json()["components"]["postgresql"] == HEALTHY


@pytest.mark.parametrize("recorded", ["production", "qa-7f3a"])
def test_health_is_never_ok_on_a_database_recorded_as_another_environments(client, api, recorded):
    """A record written, or another server behind the address, while the API runs. The answer has the shape of any database
    that cannot be used, and names no environment. It is no lasting state: the next answer asks again."""
    before = client.get("/api/health").json()
    api.configure("development", recorded)
    r = client.get("/api/health")
    assert r.status_code == 503 and r.json() == {**before, "status": "unavailable", "components": {
        **before["components"], "postgresql": {"state": "unavailable", "reason": "WrongEnvironment"}}}
    assert not [w for w in (*NAMES, "7f3a", *_hidden()) if w in r.text]
    api.configure("development", "development")
    assert client.get("/api/health").json() == before
