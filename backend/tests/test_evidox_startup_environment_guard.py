"""The Evidox API does not start on a PostgreSQL database that its server records as one of another environment than
ZA_ENVIRONMENT, or of one this build does not know, or whose record cannot be read (app/evidox/installation.py
verify_database, called by app/evidox/app.py create_app, which `uvicorn app.evidox.main:app` runs before it listens
anywhere).

Reproduced on 24 December 2026 on a throwaway server: with ZA_ENVIRONMENT=development the service started on a database
recorded as production, answered /health with "healthy" and wrote its safety switch there.

Nothing here can record an environment, as the suite's own roles may not (tests/database_guard.py). So the service meets
the real record of this session's database, `test`, and the other records are stood in for. That a database without a
record is served as before is tested as what it is: whether each must have one is not decided. What else the start is held
to, the mode and whose database it is: test_evidox_startup_configuration_guard.py. The commands' own checks:
test_evidox_cli_isolation.py."""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import traceback
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import environment
from test_database_isolation import _record, _Server
from test_evidox_cli_isolation import BACKEND, SECRET, _file, _on_postgresql, _text
from test_installation_provisioning import _environment
from test_migrations import executed_sql  # noqa: F401
from test_startup_environment_guard import NAMES, READS, UNKNOWN, UNKNOWN_SAID

READ_KEY, INCIDENT_KEY, ORIGIN = "read-key-synthetic", "incident-key-synthetic", "https://www.example.test"
INTERNAL = "/internal/v1/evidox"
IDS = {"architecture_baseline_id": "B1", "corpus_release_id": "R1", "retention_schedule_id": "RS1",
       "notice_bundle_id": "N1", "slo_policy_id": "S1", "allowed_origins": (ORIGIN,), "citation_hosts": ("example.test",),
       "release_signing_key": "k" * 40}
NOBODY = f"postgresql+psycopg://evidox:{SECRET}@127.0.0.1:1/evidox_7f3a?connect_timeout=2"
MODES = {"staging": "integrated", "production": "production"}  # the environments with a server's database, and their mode
REFUSES, UNREADABLE = "Evidox refuses to start: ", "could not be read"
SERVED = {"status": "healthy", "dependencies": {"database": "ok", "generation": "disabled", "corpus_release": "set"}}


def _printed(refusal: BaseException) -> str:
    """All that the process prints when it stops: the errors that led to this one too, unless they are left out."""
    return "".join(traceback.format_exception(refusal))


def _says(recorded: str) -> str:
    return f"records this database as a {recorded} database" if recorded in NAMES else UNKNOWN_SAID


def _settings(url: str, **more):
    from app.evidox.config import Settings, key_digest
    return Settings(**{"mode": "integrated", "database_url": url, "ops_read_key_digest": key_digest(READ_KEY),
                       "ops_incident_key_digest": key_digest(INCIDENT_KEY), **IDS, **more})


def _health(app) -> dict:
    r = TestClient(app).get(f"{INTERNAL}/health", headers={"Authorization": f"Bearer {READ_KEY}"})
    assert r.status_code == 200 and set(r.json()) == {"status", "dependencies", "generated_at"}  # its contract
    return {k: v for k, v in r.json().items() if k != "generated_at"}


def _switch_off(app):
    """The first thing that this service can write."""
    return TestClient(app).post(f"{INTERNAL}/disable-generation", headers={"Authorization": f"Bearer {INCIDENT_KEY}"},
                                json={"incident_id": "INC-0001", "reason_code": "other", "requested_state": "disabled"})


@pytest.fixture
def nothing_later(monkeypatch):
    """A refusal comes before there is an app, a model gateway or a destination for contact requests."""
    from app.evidox import app as service
    for name in ("FastAPI", "Gateway", "build_sink"):
        monkeypatch.setattr(service, name, lambda *a, **k: pytest.fail("the start went on after the refusal"))


@pytest.fixture
def approved(monkeypatch):
    """Production mode starts only after the owners' decisions D-01..D-08, which are open: as if they were approved."""
    from app.evidox import readiness
    monkeypatch.setattr(readiness, "adr_problems", lambda settings: [])


# ----------------------------------------------------------------------------------------------- the rule, any database
class _Connection(_Server):
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self, settings, tables):
        super().__init__(settings)
        self.tables = tables

    def exec_driver_sql(self, _statement):
        return SimpleNamespace(all=lambda: [(name, True) for name in self.tables])


class _Engine:
    """Stands in for the engine of a server's database with these settings and tables."""
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self, settings, tables=("evx_session",), url=NOBODY):
        self.settings, self.tables, self.url, self.open, self.opened = settings, tables, url, 0, 0

    @contextmanager
    def connect(self):
        self.open, self.opened = self.open + 1, self.opened + 1
        yield _Connection(self.settings, self.tables)

    def dispose(self):
        self.open = 0


def _start_on(settings, mode="integrated", **more):
    from app.evidox.app import create_app
    engine = _Engine(settings, **more)
    try:
        return create_app(_settings(NOBODY, mode=mode), SimpleNamespace(engine=engine))
    finally:
        assert engine.open == 0  # none is left open for forked workers to share


@pytest.mark.parametrize("name", MODES)
@pytest.mark.parametrize("settings", [None, ["work_mem=64MB"], ["zoiko_assure.environment={0}"],
                                      ["Zoiko_Assure.Environment={0}", "zoiko_assure.environment={0}"]])
def test_the_same_environment_or_no_record_makes_an_app(monkeypatch, approved, settings, name):
    _environment(monkeypatch, name)
    assert _start_on(settings and [s.format(name) for s in settings], MODES[name]).title == "Evidox public assistant"


@pytest.mark.parametrize("name, other", [("staging", "production"), ("production", "staging")])
@pytest.mark.parametrize("settings, known", [
    (["zoiko_assure.environment={other}"], True), (["zoiko_assure.environment="], False),
    (["zoiko_assure.environment={spelt}"], False), (["zoiko_assure.environment={name} "], False),
    (["zoiko_assure.environment=qa-7f3a"], False),
    (["Zoiko_Assure.Environment={other}", "zoiko_assure.environment={name}"], False)])
def test_any_other_record_makes_none(monkeypatch, approved, nothing_later, settings, known, name, other):
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, name)
    with pytest.raises(WrongDatabase, match=REFUSES) as refused:
        _start_on([s.format(name=name, other=other, spelt=name.title()) for s in settings], MODES[name])
    said = str(refused.value)
    assert (_says(other) if known else UNKNOWN_SAID) in said and f"ZA_ENVIRONMENT is {name}" in said
    assert said.endswith("Nothing was changed.")
    assert "7f3a" not in said


@pytest.mark.parametrize("here", [None, "", "Production", "dev-7f3a"])
def test_a_record_fits_no_environment_that_is_missing_or_unknown(monkeypatch, here):
    """Neither does a start, now that it needs one. Asked for the record alone, the answer is still no."""
    from app.evidox.installation import verify_database
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, here)
    for recorded in ("production", "Production", ""):
        record = [f"zoiko_assure.environment={recorded}"]
        with pytest.raises(WrongDatabase, match="and ZA_ENVIRONMENT is not ") as refused:
            verify_database(SimpleNamespace(engine=_Engine(record)))
        assert "7f3a" not in str(refused.value)
        with pytest.raises(WrongDatabase, match="^ZA_ENVIRONMENT is not "):
            _start_on(record)


def test_a_server_that_does_not_answer_is_no_missing_record(monkeypatch, nothing_later):
    """Before, the service started, and its first request waited for the server instead."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, "staging")
    with pytest.raises(WrongDatabase, match=REFUSES) as refused:
        create_app(_settings(NOBODY))
    said = str(refused.value)
    assert UNREADABLE in said and "OperationalError" in said
    assert not [h for h in (SECRET, "127.0.0.1", "7f3a", "evidox:", "psycopg") if h in said]
    assert not [h for h in (SECRET, "127.0.0.1", "7f3a", "psycopg.") if h in _printed(refused.value)]


@pytest.mark.parametrize("name", ["development", "test", "staging"])
def test_mock_mode_starts_as_before_and_is_not_asked_for_a_record(tmp_path, monkeypatch, name):
    from app.evidox.app import create_app
    monkeypatch.setattr(environment, "recorded_environment", lambda conn: pytest.fail("SQLite was asked"))
    _environment(monkeypatch, name)
    path = tmp_path / "evidox.db"
    app = create_app(_settings(_file(path), mode="mock", public_v1_enabled=True))
    assert path.is_file() and _health(app) == SERVED and _switch_off(app).json()["transitioned"] is True
    r = TestClient(app, headers={"Origin": ORIGIN}).post("/public/v1/evidox/sessions", json={
        "locale": "en-GB", "ui_context": {"page": "public-home"}})
    assert r.status_code == 201 and r.json()["session_token"]


# ------------------------------------------------------------------------------------------------ on PostgreSQL
@pytest.fixture
def own(client, approved, monkeypatch):
    """Evidox's tables on the server, as reviewed migrations would leave them: in a throwaway schema of this session's
    database, for its real record. That one is the platform's, which the start refuses for itself; so that the record
    decides here, it is not known as the platform's. (It is in test_evidox_startup_configuration_guard.py.)"""
    from app.evidox import installation
    from app.evidox.store import Base
    owner, _ = _on_postgresql()
    monkeypatch.setattr(installation, "PLATFORM_TABLES", frozenset())
    for name in installation.PLATFORM_URLS:
        monkeypatch.delenv(name, raising=False)  # an Evidox process has none of the platform's
    schema = f"za_evx_{secrets.token_hex(4)}"
    url = owner.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(url)
    with engine.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        Base.metadata.create_all(c)
    try:
        yield url
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')  # this test's throwaway schema only
        engine.dispose()


def _rows(url) -> int:
    from app.evidox.store import Base
    engine = create_engine(url)
    try:
        with engine.connect() as c:
            return sum(c.execute(text(f"SELECT count(*) FROM {name}")).scalar_one() for name in Base.metadata.tables)
    finally:
        engine.dispose()


@pytest.fixture
def start(monkeypatch):
    """start(url, name, recorded): the service of environment `name`, in its mode; `recorded` stands in for what the server
    says, and left out, it is what the server really says."""
    from app.evidox.app import create_app
    from app.evidox.store import Store
    real, stores = environment.recorded_environment, []

    def run(url, name: str, *recorded):
        _environment(monkeypatch, name)

        def reader(conn):
            run.asked.append(conn.engine)
            answer = recorded[0] if recorded else real
            return answer(conn) if callable(answer) else answer
        monkeypatch.setattr(environment, "recorded_environment", reader)
        stores.append(Store(_text(url)))
        return create_app(_settings(_text(url), mode=MODES[name]), stores[-1])
    run.asked, run.stores = [], stores
    yield run
    for store in stores:
        store.engine.dispose()


def _hidden(url) -> list[str]:
    return [url.password, url.host, str(url.port), url.username, url.database, "za_evx_", "k" * 40, "7f3a"]


@pytest.mark.parametrize("recorded", ["the same", None])
@pytest.mark.parametrize("name", MODES)
def test_the_same_environment_or_no_record_is_served_as_before(start, own, executed_sql, name, recorded):
    before = _record()
    executed_sql.clear()
    app = start(own, name, name if recorded else None)
    assert start.asked == [app.state.store.engine]  # once, on the service's own connection
    assert app.state.store.engine.pool.checkedin() == 0  # and it is closed again
    assert _health(app) == SERVED
    assert executed_sql and [s for s in executed_sql if not READS.match(s)] == []
    assert _switch_off(app).status_code == 200 and _rows(own) == 2 and _record() == before


@pytest.mark.parametrize("recorded, name", [
    *((recorded, name) for name in MODES for recorded in NAMES if recorded != name), *((unknown, "production") for unknown in UNKNOWN)])
def test_a_contradicting_record_stops_the_start_before_anything_else(start, own, nothing_later, executed_sql, recorded,
                                                                     name):
    from app.evidox.store import WrongDatabase
    before = _record()
    executed_sql.clear()
    with pytest.raises(WrongDatabase, match=REFUSES) as refused:
        start(own, name, recorded)
    said = str(refused.value)
    assert _says(recorded) in said and f"ZA_ENVIRONMENT is {name}" in said and not [h for h in _hidden(own) if h in said]
    assert executed_sql and [s for s in executed_sql if not READS.match(s)] == []
    assert start.stores[-1].engine.pool.checkedin() == 0 and _rows(own) == 0 and _record() == before


def test_a_record_that_the_server_does_not_let_be_read_is_no_missing_record(start, own, nothing_later):
    """The server refuses the question, as it would one about the record: only a superuser may read this table."""
    from app.evidox.store import WrongDatabase
    with pytest.raises(WrongDatabase, match=UNREADABLE) as refused:
        start(own, "staging", lambda conn: conn.execute(text("SELECT rolpassword FROM pg_catalog.pg_authid")).scalar())
    said = str(refused.value)
    assert said.startswith(REFUSES) and _rows(own) == 0 and "InsufficientPrivilege" not in _printed(refused.value)
    assert not [h for h in (*_hidden(own), "pg_authid", "permission denied") if h in said]


def test_the_servers_own_record_decides(start, own):
    """`test`, for real, and none at all in `postgres`. Their names say so too, and are not looked at."""
    from app.evidox.store import WrongDatabase
    for name in MODES:
        with pytest.raises(WrongDatabase, match="records this database as a test database"):
            start(own, name)
        assert start(own.set(database="postgres"), name)


def test_health_still_says_when_the_database_is_gone(start, own):
    """The answer it always had, with nothing of the start-up check in it."""
    app = start(own, "staging", "staging")
    app.state.store.engine.dispose()
    app.state.store.engine = create_engine(NOBODY)
    assert _health(app) == {"status": "unavailable", "dependencies": {"database": "unavailable", "generation": "disabled",
                                                                      "corpus_release": "set"}}


# ------------------------------------------------------------------------------------------------ a server of its own
@pytest.mark.parametrize("options", [[], ["--lifespan", "off"]])
def test_a_refused_start_serves_nothing(own, tmp_path, options):
    """`uvicorn app.evidox.main:app`, as an installation runs it, by the real record: the address is never opened."""
    from app.evidox.config import key_digest
    before = _record()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "EVIDOX_", "DATABASE_", "REDIS_", "PG"))}
    env.update(ZA_ENVIRONMENT="staging", ZA_DATA_DIR=str(tmp_path / "data"), PYTHONDONTWRITEBYTECODE="1",
               EVIDOX_MODE="integrated", EVIDOX_DATABASE_URL=_text(own), EVIDOX_ARCHITECTURE_BASELINE_ID="B1",
               EVIDOX_PUBLIC_CORPUS_RELEASE="R1",
               EVIDOX_RETENTION_SCHEDULE_ID="RS1", EVIDOX_NOTICE_BUNDLE_ID="N1", EVIDOX_SLO_POLICY_ID="S1",
               EVIDOX_ALLOWED_ORIGINS=ORIGIN, EVIDOX_CITATION_HOSTS="example.test", EVIDOX_RELEASE_SIGNING_KEY="k" * 40,
               EVIDOX_OPS_READ_KEY_SHA256=key_digest(READ_KEY), EVIDOX_OPS_INCIDENT_KEY_SHA256=key_digest(INCIDENT_KEY))
    r = subprocess.run([sys.executable, "-m", "uvicorn", "app.evidox.main:app", "--host", "127.0.0.1", "--port", "0",
                        *options], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60)
    said = r.stdout + r.stderr
    assert r.returncode == 1 and REFUSES in said and _says("test") in said, said[-800:].replace(own.password, "***")
    assert "Uvicorn running on" not in said and "Application startup complete" not in said
    assert not [h for h in (own.password, f"{own.host}:{own.port}", own.database, "za_evx_", "k" * 40) if h in said]
    assert _rows(own) == 0 and _record() == before
