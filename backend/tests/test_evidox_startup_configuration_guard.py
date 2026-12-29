"""The Evidox API starts only with settings that the operator commands accept too, and never on the platform's database
(app/evidox/installation.py named_database and verify_database, called by app/evidox/app.py create_app, which
`uvicorn app.evidox.main:app` runs before it listens anywhere).

Reproduced on 24 December 2026 on a throwaway server: the service started in mode integrated with ZA_ENVIRONMENT=production
and in mode mock with production or no environment at all, and on a platform database that EVIDOX_DATABASE_URL named, where
it wrote its safety switch.

The rules are the commands', so the wrong settings are those of test_evidox_cli_isolation.py, and the answers are compared.
The environment that the server records: test_evidox_startup_environment_guard.py. Nothing here can make a database, as the
suite's own roles may not: the platform's is this session's own, and one that is not is `postgres`."""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import environment
from test_evidox_cli_isolation import (BACKEND, PG, SECRET, WRONG, _call, _file, _on_postgresql, _tables, _text, mine,  # noqa: F401
                                       operator)
from test_evidox_startup_environment_guard import (INCIDENT_KEY, NOBODY, ORIGIN, READ_KEY, REFUSES, UNREADABLE,  # noqa: F401
                                                   _health, _printed, _settings, _start_on, _switch_off, approved,
                                                   nothing_later)
from test_installation_provisioning import _environment

NAMES = environment.LOCAL + environment.DEPLOYED
BELONG = {("mock", "development"), ("mock", "test"), ("mock", "staging"), ("integrated", "staging"), ("production", "production")}
PLATFORMS = "this is the platform's own database, and Evidox has its own"


def _configuration() -> dict[str, str]:
    """All that a service needs besides its mode, environment and database."""
    from app.evidox.config import key_digest
    return {"EVIDOX_ARCHITECTURE_BASELINE_ID": "B1", "EVIDOX_PUBLIC_CORPUS_RELEASE": "R1", "EVIDOX_RETENTION_SCHEDULE_ID": "RS1",
            "EVIDOX_NOTICE_BUNDLE_ID": "N1", "EVIDOX_SLO_POLICY_ID": "S1", "EVIDOX_ALLOWED_ORIGINS": ORIGIN,
            "EVIDOX_CITATION_HOSTS": "example.test", "EVIDOX_RELEASE_SIGNING_KEY": "k" * 40,
            "EVIDOX_OPS_READ_KEY_SHA256": key_digest(READ_KEY), "EVIDOX_OPS_INCIDENT_KEY_SHA256": key_digest(INCIDENT_KEY)}


@pytest.fixture
def nothing_opened(monkeypatch, nothing_later):
    """Nor is a database opened, not even an empty file."""
    from app.evidox import app as service
    monkeypatch.setattr(service, "Store", lambda url: pytest.fail("a database was opened"))


# ----------------------------------------------------------------------------------------------- the mode and environment
@pytest.mark.parametrize("name", [None, "", "Staging", "dev-7f3a", *NAMES])
@pytest.mark.parametrize("mode", ["mock", "integrated", "production"])
def test_a_mode_starts_only_in_an_environment_it_belongs_to(tmp_path, monkeypatch, approved, mode, name):
    """Each of the combinations, on a database that is right for the mode."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, name)
    path = tmp_path / "evidox.db"

    def start():
        return create_app(_settings(_file(path), mode=mode)) if mode == "mock" else _start_on(None, mode)
    if (mode, name) in BELONG:
        assert start().state.settings.mode == mode
        return
    with pytest.raises(WrongDatabase) as refused:
        start()
    said = str(refused.value)
    assert (f"EVIDOX_MODE {mode} belongs to " in said and f"ZA_ENVIRONMENT is {name}" in said if name in NAMES else
            said.startswith("ZA_ENVIRONMENT is not "))
    assert said.endswith("Nothing was changed.") and "7f3a" not in said and not path.exists()


@pytest.mark.parametrize("wrong", WRONG)
def test_what_a_command_refuses_is_refused_with_the_same_words(operator, mine, approved, nothing_opened, wrong):  # noqa: F811
    """From the environment of the process, as both read it."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    mode, name, url, why = WRONG[wrong]
    before = mine.read_bytes()
    operator.given(mode, name, _file(mine) if url == "MINE" else url, **_configuration())
    code, command = operator.run("editorial_cli", "import-seed")
    with pytest.raises(RuntimeError) as refused:
        create_app()
    said = str(refused.value)
    if isinstance(refused.value, WrongDatabase):
        assert code == 2 and command == f"REFUSED: {said}\n" and why in said
    else:  # these three the service has always refused, and says so with the rest of what is missing
        assert said == f"{REFUSES}a PostgreSQL EVIDOX_DATABASE_URL is required"
        assert wrong in ("integrated on a file", "production on a file", "no database")
    assert not [h for h in (SECRET, "7f3a", "example.org", str(mine), mine.as_posix(), "k" * 40) if h in said]
    assert mine.read_bytes() == before and not (operator.home / "data" / "evidox.db").exists()


@pytest.mark.parametrize("written, meant", [(None, "mock"), ("mock", "mock"), (" MOCK ", "mock"), ("Integrated", "integrated"),
                                            ("", None), (" ", None), ("prod", None), ("mode-7f3a", None), ("mock,integrated", None)])
def test_the_mode_is_read_as_the_commands_read_it(operator, monkeypatch, nothing_later, written, meant):  # noqa: F811
    """Left out, it is mock, which production refuses. Anything that is no mode is refused, and is not repeated."""
    from app.evidox import app as service
    operator.given(written, "production", None if meant != "integrated" else PG, **_configuration())
    monkeypatch.setattr(service, "Store", lambda url: pytest.fail("a database was opened"))
    if meant:
        code, command = operator.run("editorial_cli", "import-seed")
        with pytest.raises(RuntimeError, match=f"EVIDOX_MODE {meant} belongs to ") as refused:
            service.create_app()
        assert code == 2 and command == f"REFUSED: {refused.value}\n"
        return
    for start in (service.create_app, lambda: _call("editorial_cli", ["import-seed"])):
        with pytest.raises(RuntimeError, match="^EVIDOX_MODE must be one of ") as refused:
            start()
        assert "7f3a" not in str(refused.value) and "prod'" not in str(refused.value)
    assert not (operator.home / "data" / "evidox.db").exists()


# ----------------------------------------------------------------------------------------------- the platform's database
@pytest.mark.parametrize("name", ["DATABASE_URL", "DATABASE_ADMIN_URL"])
@pytest.mark.parametrize("where", ["a file", "a server"])
def test_the_database_that_the_platform_is_given_is_refused_unopened(tmp_path, monkeypatch, nothing_opened, name, where):
    """Even an empty one, in which nothing says whose it is. Written differently, it is the same."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    if where == "a file":
        settings, same = _settings(_file(tmp_path / "assure.db"), mode="mock"), _file(tmp_path / "x" / ".." / "assure.db")
    else:
        settings, same = _settings(PG), f"postgresql+psycopg://assure_app:{SECRET}@DB.example.org:5432/evidox?connect_timeout=9"
    _environment(monkeypatch, "staging")
    monkeypatch.setenv(name, same)
    with pytest.raises(WrongDatabase, match=f"names the same database as {name}, and Evidox has its own") as refused:
        create_app(settings)
    assert not [h for h in (SECRET, "example.org", "assure_app", str(tmp_path)) if h in str(refused.value)]
    assert not (tmp_path / "assure.db").exists()


def test_a_store_that_is_given_is_the_one_that_is_asked_about(monkeypatch, nothing_later):
    """Whatever the settings next to it say, as for the commands."""
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, "staging")
    monkeypatch.setenv("DATABASE_URL", PG)
    with pytest.raises(WrongDatabase, match="names the same database as DATABASE_URL"):
        _start_on(None, url=PG)


@pytest.mark.parametrize("table", ["org_tenant", "org_actor", "platform_audit_event"])
def test_one_of_the_platforms_tables_is_enough(monkeypatch, nothing_later, table):
    """Also next to Evidox's own, and where the server's record agrees."""
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, "staging")
    for record in (None, ["zoiko_assure.environment=staging"]):
        with pytest.raises(WrongDatabase, match=PLATFORMS):
            _start_on(record, tables=("evx_session", table))


@pytest.mark.parametrize("elsewhere", [None, f"no URL, {SECRET}", f"postgresql+psycopg://assure_app:{SECRET}@assure.example.org/assure"])
def test_the_platforms_database_is_known_by_what_is_in_it(client, monkeypatch, approved, nothing_later, elsewhere):
    """This session's, for real, as its owner and as the platform's runtime role, for whom it is not enough that no other
    address is known here: an Evidox process has none, or one that cannot be read, or another way to the same server."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    owner, runtime = _on_postgresql()
    monkeypatch.setattr(environment, "recorded_environment", lambda conn: None)  # as every platform database today
    for name in ("DATABASE_URL", "DATABASE_ADMIN_URL"):
        monkeypatch.delenv(name, raising=False) if elsewhere is None else monkeypatch.setenv(name, elsewhere)
    before = _tables(owner)
    for url, mode, name in ((owner, "integrated", "staging"), (runtime, "production", "production")):
        _environment(monkeypatch, name)
        with pytest.raises(WrongDatabase, match=PLATFORMS) as refused:
            create_app(_settings(_text(url), mode=mode))
        assert not [h for h in (url.password, url.host, url.username, url.database, SECRET) if h in str(refused.value)]
    assert _tables(owner) == before and not [name for _, name in before if name.startswith("evx_")]


@pytest.mark.parametrize("mode, name", [("integrated", "staging"), ("production", "production")])
def test_another_database_on_the_same_server_is_accepted(client, monkeypatch, approved, mode, name):
    """`postgres`, next to the platform's, whose address is known here. It has none of Evidox's tables, for which the start
    has never asked. (With them: test_evidox_startup_environment_guard.py.)"""
    from app.evidox.app import create_app
    owner, runtime = _on_postgresql()
    monkeypatch.setenv("DATABASE_URL", _text(runtime))
    monkeypatch.setenv("DATABASE_ADMIN_URL", _text(owner))
    _environment(monkeypatch, name)
    url = owner.set(database="postgres")
    before = _tables(url)
    app = create_app(_settings(_text(url), mode=mode))
    assert app.state.store.engine.pool.checkedin() == 0 and app.state.store.engine.url.database == "postgres"
    app.state.store.engine.dispose()
    assert _tables(url) == before


@pytest.mark.parametrize("question", ["the record", "the tables"])
def test_an_answer_that_the_server_refuses_is_no_yes(client, monkeypatch, nothing_later, question):
    from app.evidox import installation
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    owner, runtime = _on_postgresql()
    for name in ("DATABASE_URL", "DATABASE_ADMIN_URL"):
        monkeypatch.delenv(name, raising=False)

    def refused_by_the_server(conn):
        return conn.execute(text("SELECT rolpassword FROM pg_catalog.pg_authid")).all()
    monkeypatch.setattr(environment, "recorded_environment", refused_by_the_server if question == "the record" else lambda conn: None)
    if question == "the tables":
        monkeypatch.setattr(installation, "holds_evidox", refused_by_the_server)
    _environment(monkeypatch, "staging")
    with pytest.raises(WrongDatabase, match=UNREADABLE) as refused:
        create_app(_settings(_text(runtime.set(database="postgres"))))
    said = str(refused.value)
    assert said.startswith(REFUSES) and "(ProgrammingError)" in said and "InsufficientPrivilege" not in _printed(refused.value)
    assert not [h for h in (runtime.password, runtime.host, runtime.username, "pg_authid", "permission denied") if h in said]


# ----------------------------------------------------------------------------------------------- mock mode, on a file
def test_mock_mode_needs_no_more_than_the_environment(operator):  # noqa: F811
    """No mode and no URL, as in the README: the file is made, and what is in it stays there at the next start."""
    from app.evidox.app import create_app
    path = operator.home / "data" / "evidox.db"
    more = {k: v for k, v in _configuration().items() if "OPS" in k or "ORIGINS" in k}
    for name in environment.LOCAL + ("staging",):
        operator.given(None, name, None, EVIDOX_PUBLIC_V1_ENABLED="true", **more)
        app = create_app()
        assert path.is_file() and _health(app)["dependencies"]["database"] == "ok"
        assert _switch_off(app).json()["transitioned"] is (name == "development")  # the first of the three starts
        r = TestClient(app, headers={"Origin": ORIGIN}).post("/public/v1/evidox/sessions", json={
            "locale": "en-GB", "ui_context": {"page": "public-home"}})
        assert r.status_code == 201
        app.state.store.engine.dispose()


@pytest.mark.parametrize("held", ["the platform's tables", "someone else's table", "no database"])
def test_a_file_that_is_not_evidoxs_is_left_as_it_is(tmp_path, monkeypatch, nothing_later, held):
    from app.evidox.app import create_app
    path = tmp_path / "other.db"
    if held == "no database":
        path.write_bytes(b"not a database " * 200)
    else:
        with sqlite3.connect(path) as c:
            c.execute("CREATE TABLE org_tenant (x)" if held == "the platform's tables" else "CREATE TABLE ledger (x)")
        c.close()
    before = path.read_bytes()
    _environment(monkeypatch, "development")
    with pytest.raises(Exception, match={"the platform's tables": PLATFORMS, "no database": "file is not a database"}.get(
            held, "this database holds tables that are not Evidox's")) as refused:
        create_app(_settings(_file(path), mode="mock"))
    assert path.read_bytes() == before and str(tmp_path) not in str(refused.value) and tmp_path.as_posix() not in str(refused.value)


# ----------------------------------------------------------------------------------------------- the order, and the wait
def test_everything_is_asked_before_there_is_an_app(monkeypatch, approved):
    """What is written down first, then the server: its record, then its tables. Only then the app."""
    from app.evidox import app as service, installation
    order = []

    def noted(where, name, label):
        real = getattr(where, name)
        monkeypatch.setattr(where, name, lambda *a, **k: order.append(label) or real(*a, **k))
    noted(environment, "problem", "environment")
    noted(installation, "_refuse_the_platforms", "address")
    noted(environment, "recorded_environment", "record")
    noted(installation, "holds_evidox", "tables")
    noted(service, "FastAPI", "app")
    _environment(monkeypatch, "production")
    assert _start_on(["zoiko_assure.environment=production"], "production")
    assert list(dict.fromkeys(order)) == ["environment", "address", "record", "tables", "app"]


def test_the_wait_for_a_silent_server_is_what_the_url_says(monkeypatch, nothing_later):
    """A server that takes the connection and never answers. `connect_timeout` is the driver's own setting, and Evidox adds
    none: left out, the driver waits for about two minutes, and the start is refused all the same (docs/ci-cd.md)."""
    from app.evidox.app import create_app
    from app.evidox.store import WrongDatabase
    _environment(monkeypatch, "staging")
    with socket.create_server(("127.0.0.1", 0)) as silent:
        silent.settimeout(30)
        taken = []
        threading.Thread(target=lambda: taken.append(silent.accept()[0]), daemon=True).start()
        began = time.monotonic()
        with pytest.raises(WrongDatabase, match=UNREADABLE) as refused:
            create_app(_settings(NOBODY.replace(":1/", f":{silent.getsockname()[1]}/")))
        assert taken and time.monotonic() - began < 20  # two seconds, and a busy machine
        taken[0].close()
    assert not [h for h in (SECRET, "127.0.0.1", "7f3a", "psycopg.") if h in _printed(refused.value)]


# ----------------------------------------------------------------------------------------------- a server of its own
@pytest.mark.parametrize("mode, name, url, more, why", [
    ("mock", "production", None, {}, "EVIDOX_MODE mock belongs to development or test or staging, and ZA_ENVIRONMENT is production"),
    (None, None, None, {}, "ZA_ENVIRONMENT is not set"),
    ("integrated", "development", PG, {}, "EVIDOX_MODE integrated belongs to staging, and ZA_ENVIRONMENT is development"),
    ("integrated", "staging", PG, {"DATABASE_URL": PG}, "EVIDOX_DATABASE_URL names the same database as DATABASE_URL")],
    ids=["mock in production", "nothing given", "integrated in development", "the platform's"])
def test_a_refused_start_serves_nothing(tmp_path, mode, name, url, more, why):
    """`uvicorn app.evidox.main:app`, as an installation runs it: the address is never opened, and no file is made."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "EVIDOX_", "DATABASE_", "REDIS_", "PG"))}
    env.update(_configuration(), ZA_DATA_DIR=str(tmp_path / "data"), PYTHONDONTWRITEBYTECODE="1", **more)
    env.update({k: v for k, v in (("EVIDOX_MODE", mode), ("ZA_ENVIRONMENT", name), ("EVIDOX_DATABASE_URL", url)) if v is not None})
    r = subprocess.run([sys.executable, "-m", "uvicorn", "app.evidox.main:app", "--host", "127.0.0.1", "--port", "0"],
                       cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60)
    said = r.stdout + r.stderr
    assert r.returncode == 1 and why in said and "Uvicorn running on" not in said, said[-800:]
    assert not [h for h in (SECRET, "example.org", "k" * 40) if h in said]
    assert list((tmp_path / "data").iterdir()) == []
