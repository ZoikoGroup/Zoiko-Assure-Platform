"""Commands that work on an installation that is there already refuse any other one, before they change anything:
enrolment codes (app/enrolment.py), its two keys (app/migrate.py) and the SQLite import (tools/). app/migrate.py
refuse_wrong_installation; `upgrade` and `downgrade` have their own tests (test_operator_command_guards.py).

Reproduced on 24 December 2026, each with one installation's settings and the wrong DATABASE_ADMIN_URL: an enrolment code
was issued on another installation; a signing key was recorded in a copy of the database and not in the original; and the
import, run as production, copied an unrelated installation into another one, which refused both its own keys from then on.

Nothing decides yet whether a database must have its environment on record, or where (the owner's decision): that one
without a record is not refused for it is tested as what it is, not as what it should be."""
from __future__ import annotations

import importlib.util
import os
import re
import secrets
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from key_evidence_support import MASTER, SIGNING, ed25519_pem, empty_keys, session_keys  # noqa: F401
from platform_helpers import bootstrap_super_admin, enrolment_code
from test_authorization import db_fingerprint
from test_context_key_protection import OTHER, _give
from test_evidence_key_provisioning import Installation, installation  # noqa: F401
from test_installation_provisioning import _environment, _recorded, context_file  # noqa: F401
from test_migrations import DDL, executed_sql  # noqa: F401

BACKEND = Path(__file__).resolve().parents[1]
IMPORT = BACKEND / "tools" / "migrate_sqlite_to_postgres.py"
WRITES = re.compile(r"^\s*(INSERT|UPDATE|DELETE|MERGE|COPY)\b", re.I | re.M)
NOT_THE_API = "The API could not start here"
COMMANDS = ("issue a code", "revoke a code", "list the accounts", "provision-evidence-key", "provision-signing-key",
            "provision-signing-key --check", "import", "import, dry run")


@pytest.fixture(scope="module")
def tool(client):
    """tools/migrate_sqlite_to_postgres.py, which is not a package."""
    with pytest.MonkeyPatch.context() as m:
        m.setenv("ZA_ADMIN_TOOL", "1")  # it sets this for its process
        m.setattr(sys, "path", list(sys.path))
        spec = importlib.util.spec_from_file_location("za_sqlite_import", IMPORT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module


@pytest.fixture(scope="module")
def something_to_do(client, tmp_path_factory):
    """For each command, something that it would change here if it went on."""
    from app.db import CELL_ID, AdminSession, Base
    from app.models import AuthEnrolmentCode, Cell, Tenant
    keyless, holder = bootstrap_super_admin(), bootstrap_super_admin()
    enrolment_code(holder["id"])
    with AdminSession() as db:
        code_id = db.execute(select(AuthEnrolmentCode.code_id).where(AuthEnrolmentCode.actor_id == holder["id"])).scalar_one()
    old = tmp_path_factory.mktemp("old") / "assure.db"
    engine = create_engine(f"sqlite:///{old.as_posix()}")
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as db:
        db.add(Cell(cell_id=CELL_ID, region="test", status="ACTIVE", isolation_tier="POOLED"))
        db.flush()
        db.add(Tenant(tenant_id=f"t-{secrets.token_hex(4)}", legal_name="Old", contracting_region="EU"))
        db.commit()
    engine.dispose()
    return {"email": keyless["email"], "code_id": code_id, "old": old}


@pytest.fixture
def run(tool, something_to_do, session_keys, monkeypatch, capsys):
    """One of COMMANDS on the session's own installation: (exit code, everything it said)."""
    from app import db, enrolment, migrate
    monkeypatch.setattr(migrate, "_admin_engine", lambda: db.admin_engine)  # on SQLite too, as far as it goes
    who, why = ["--issued-by", "Alice"], ["--reason", "Testing the guard"]
    calls = {
        "issue a code": lambda: enrolment._main(["issue", "--email", something_to_do["email"], *who, *why]),
        "revoke a code": lambda: enrolment._main(["revoke", "--code-id", something_to_do["code_id"], *who, *why]),
        "list the accounts": lambda: enrolment._main(["status"]),
        "provision-evidence-key": lambda: migrate.main(["provision-evidence-key", "--operator", "Alice"]),
        "provision-signing-key": lambda: migrate.main(["provision-signing-key", "--operator", "Alice"]),
        "provision-signing-key --check": lambda: migrate.main(["provision-signing-key", "--check"]),
        "import": lambda: tool.migrate(something_to_do["old"], True),
        "import, dry run": lambda: tool.migrate(something_to_do["old"], False)}
    assert tuple(calls) == COMMANDS

    def call(name: str) -> tuple[int, str]:
        code = calls[name]()
        said = capsys.readouterr()
        return code, said.out + said.err
    call.keys = session_keys
    return call


def _on_postgresql() -> None:
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")


# ------------------------------------------------------------------------------------------------ the wrong installation
def _elsewhere(monkeypatch, **parts) -> None:
    from app import db, pg_bootstrap
    url = make_url(db.DATABASE_URL).set(**parts)
    monkeypatch.setattr(pg_bootstrap, "DATABASE_URL", url.render_as_string(hide_password=False))


def _a_copy(monkeypatch) -> None:
    """A restored copy keeps the name, the content and the context key; its server started at another time."""
    from app import pg_bootstrap
    real = pg_bootstrap._identity

    def identity(conn):
        started, oid = real(conn)
        runtime = conn.engine.url.username == make_url(pg_bootstrap.DATABASE_URL).username
        return (started - timedelta(microseconds=1), oid) if runtime else (started, oid)
    monkeypatch.setattr(pg_bootstrap, "_identity", identity)


def _no_key_in_the_database(monkeypatch) -> None:
    from app import migrate
    monkeypatch.setattr(migrate, "_held_context_key", lambda *a: None)


WRONG = {
    "DATABASE_URL leads to another database": (lambda m: _elsewhere(m, database="postgres"), "lead to different databases"),
    "DATABASE_ADMIN_URL leads to a copy": (_a_copy, "lead to different databases"),
    "DATABASE_URL leads nowhere": (lambda m: _elsewhere(m, database="za_none"), "could not be established"),
    "recorded as test, run as development": (lambda m: _environment(m, "development"),  # the real record of this database
                                             "records this database as a test database, and ZA_ENVIRONMENT is development"),
    "recorded as production": (lambda m: _recorded(m, "production"), "records this database as a production database"),
    "recorded as something unknown": (lambda m: _recorded(m, "qa-7f3a"), "an environment this build does not know"),
    "another context key here": (lambda m: _give(m, OTHER), NOT_THE_API),
    "no context key here": (lambda m: _give(m, None), NOT_THE_API),
    "an unusable context key here": (lambda m: _give(m, "7f3a not a key"), NOT_THE_API),
    "no context key in the database": (_no_key_in_the_database, NOT_THE_API),
}


@pytest.mark.parametrize("wrong", WRONG)
def test_no_command_touches_a_database_that_is_not_the_installations_own(run, executed_sql, monkeypatch, tmp_path, wrong):
    _on_postgresql()
    from app import db
    before, files = db_fingerprint(), run.keys.files()
    key = db.context_key().hex()
    if wrong == "no context key here":
        monkeypatch.setattr(db, "CONTEXT_KEY_FILE", tmp_path / "none" / "db_context.key")
    arrange, why = WRONG[wrong]
    arrange(monkeypatch)
    hidden = {key, OTHER, "7f3a", str(tmp_path), *(make_url(u).password for u in (db.DATABASE_URL, db.ADMIN_DATABASE_URL))}
    executed_sql.clear()
    for command in COMMANDS:
        code, said = run(command)
        assert code in (1, 2) and why in said and "Nothing was changed" in said, (command, code, said)
        assert not [h for h in hidden if h in said], command
    assert [s for s in executed_sql if DDL.search(s) or WRITES.search(s)] == []  # rolled back would not be enough
    monkeypatch.undo()
    assert db_fingerprint() == before and run.keys.files() == files and not (tmp_path / "none").exists()


@pytest.mark.parametrize("name", [None, "", "Production", "development ", "dev"])
def test_no_command_runs_without_an_environment_it_knows(run, tool, monkeypatch, name):
    _environment(monkeypatch, name)
    before, files = db_fingerprint(), run.keys.files()
    monkeypatch.setattr(tool, "ADMIN_DATABASE_URL", "postgresql+psycopg://assure@127.0.0.1:1/none")
    monkeypatch.setattr(tool, "admin_engine", None)  # the import does not get as far as this
    for command in COMMANDS:
        code, said = run(command)
        assert code in (1, 2) and "ZA_ENVIRONMENT is not " in said, (command, code, said)
    assert db_fingerprint() == before and run.keys.files() == files


@pytest.mark.parametrize("arguments, code", [
    (["-m", "app.enrolment", "status"], 1), (["-m", "app.enrolment", "revoke", "--code-id", "x", "--issued-by", "Alice",
                                              "--reason", "Testing the guard"], 1),
    (["-m", "app.migrate", "provision-signing-key", "--operator", "Alice"], 1), ([str(IMPORT), "--apply"], 2)])
def test_a_database_that_was_never_set_up_is_no_installation(client, something_to_do, tmp_path, arguments, code):
    """The commands themselves, each in a process of its own: both URLs lead to `postgres`, where nothing is."""
    _on_postgresql()
    from app import db
    urls = {name: make_url(url).set(database="postgres").render_as_string(hide_password=False)
            for name, url in (("DATABASE_ADMIN_URL", db.ADMIN_DATABASE_URL), ("DATABASE_URL", db.DATABASE_URL))}
    env = {k: v for k, v in os.environ.items() if k != "ZA_ADMIN_TOOL"} | urls
    env.update(ZA_SKIP_DOTENV="1", ZA_ENVIRONMENT="test", ZA_DATA_DIR=str(tmp_path / "data"),
               ZA_DB_CONTEXT_KEY=db.context_key().hex())
    if arguments[0] == str(IMPORT):
        arguments = [*arguments, "--sqlite", str(something_to_do["old"])]
    r = subprocess.run([sys.executable, *arguments], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
    said = r.stdout + r.stderr
    assert r.returncode == code and "the database holds none" in said and "Traceback" not in said, said
    assert not [u for u in urls.values() if make_url(u).password in said] and env["ZA_DB_CONTEXT_KEY"] not in said
    assert [p for p in (tmp_path / "data").rglob("*") if p.is_file()] == []  # no key was made either


# ------------------------------------------------------------------------------------------------ the right one
def test_the_installations_own_operator_is_served_as_before(run, something_to_do, executed_sql):
    from app.db import AdminSession, IS_POSTGRES
    from app.models import AuthEnrolmentCode
    code, said = run("issue a code")
    assert code == 0 and "cannot be shown again" in said
    assert run("revoke a code")[0] == 0 and run("list the accounts")[0] in (0, 3)
    with AdminSession() as db:
        assert db.get(AuthEnrolmentCode, something_to_do["code_id"]).revoked_at is not None
    files = run.keys.files()
    if IS_POSTGRES:  # the session's keys are provisioned, on a database at the head revision
        assert run("provision-signing-key --check")[0] == 0
        for command in ("provision-evidence-key", "provision-signing-key"):
            code, said = run(command)
            assert code == 2 and "already provisioned. Nothing was changed." in said
    assert run.keys.files() == files and [s for s in executed_sql if DDL.search(s)] == []  # no role was touched either


@pytest.mark.parametrize("name", ["development", "test", "staging", "production"])
def test_a_database_without_a_record_is_not_refused_for_that(client, monkeypatch, name):
    """The open decision (see above). With a record, only the environment it names is accepted."""
    _on_postgresql()
    from app import migrate
    from app.db import admin_engine
    _environment(monkeypatch, name)
    for recorded in (None, name):
        _recorded(monkeypatch, recorded)
        with admin_engine.connect() as conn:
            migrate.refuse_wrong_installation(conn)
    for other in ("development", "test", "staging", "production", "", name.upper(), f" {name}"):
        if other != name:
            _recorded(monkeypatch, other)
            with admin_engine.connect() as conn, pytest.raises(migrate.OperationRefused, match="records this database as"):
                migrate.refuse_wrong_installation(conn)


def test_the_record_is_the_one_the_test_suite_requires_and_is_read_from_the_catalog(client):
    import database_guard
    from app.db import admin_engine
    from app.pg_bootstrap import ENVIRONMENT_RECORD, recorded_environment
    assert ENVIRONMENT_RECORD == database_guard.MARKER

    class Answer:
        def __init__(self, settings):
            self.scalar, self.execute = lambda: settings, lambda _statement: self
    for settings, expected in ((None, None), (["work_mem=64MB"], None), ([f"{ENVIRONMENT_RECORD}="], ""),
                               ([f"{ENVIRONMENT_RECORD}_name=test", f"x.{ENVIRONMENT_RECORD}=test"], None),
                               (["work_mem=64MB", f"{ENVIRONMENT_RECORD}=production"], "production")):
        assert recorded_environment(Answer(settings)) == expected
    _on_postgresql()
    with admin_engine.connect() as conn:
        conn.execute(text(f"SET LOCAL {ENVIRONMENT_RECORD} = 'production'"))  # what a connection claims does not count
        assert recorded_environment(conn) == "test"


# ------------------------------------------------------------------------------------------------ the import and the keys
def _content(session) -> dict:
    from app.db import Base
    with session() as db:
        return {t.name: sorted(repr(tuple(r)) for r in db.execute(select(t))) for t in Base.metadata.sorted_tables}


def _states(installation) -> list[str]:
    from app import key_provisioning as kp
    with installation.session() as db:
        return [kp.state(db, key) for key in (kp.EVIDENCE_KEY, kp.SIGNING_KEY)]


@pytest.fixture
def both(installation, tool, tmp_path, monkeypatch, capsys):
    """(the target, an old SQLite installation with keys and evidence, the import of the second into the first). Both use
    the one key folder, as they do where the old build ran."""
    from app import key_provisioning as kp
    from app.db import Base
    from app.engines import locks
    _on_postgresql()
    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    old = Installation(installation.keys, installation.objects, sessionmaker(engine, autoflush=False, expire_on_commit=False))
    old.engine = engine
    with monkeypatch.context() as m:
        for module in (kp, locks):  # the old build ran on SQLite, which has neither roles nor advisory locks
            m.setattr(module, "IS_POSTGRES", False)
        for key in (kp.EVIDENCE_KEY, kp.SIGNING_KEY):
            old.provision(key=key)
        old.evidence = old.capture(old.organisation(), b"old evidence")
    monkeypatch.setattr(tool, "admin_engine", installation.session.kw["bind"])

    def run(apply: bool = True) -> tuple[int, str]:
        installation.keys.restart()
        capsys.readouterr()
        return tool.migrate(path, apply), capsys.readouterr().out
    yield installation, old, run
    engine.dispose()


def _refused(target, run, *why: str) -> None:
    before, files = _content(target.session), target.keys.files()
    for apply in (False, True):
        code, said = run(apply)
        assert code == 2 and "Nothing was changed" in said and not [w for w in why if w not in said], said
        assert said.count("\n  - ") == len(why)
    assert _content(target.session) == before and target.keys.files() == files


def test_an_old_database_is_imported_where_its_own_keys_are(both):
    from app import key_provisioning as kp
    target, old, run = both
    before, files = _content(target.session), target.keys.files()
    code, said = run(apply=False)
    assert code == 0 and "rolled back, nothing written" in said and _content(target.session) == before
    code, said = run()
    assert code == 0 and "\ncommitted" in said and ": VERIFIED (1 events" in said, said
    assert _states(target) == [kp.READY, kp.READY] and target.payload(old.evidence) == b"old evidence"
    after = _content(target.session)
    assert run()[0] == 0 and _content(target.session) == after and target.keys.files() == files  # repeatable


@pytest.mark.parametrize("replaced", [(MASTER,), (SIGNING,), (MASTER, SIGNING)], ids=["master", "signing", "both"])
def test_an_import_never_puts_another_installations_keys_in_place_of_the_targets(both, replaced):
    """The target has keys of its own. Imported, the old records would have made it refuse them for good."""
    from app import key_provisioning as kp
    target, old, run = both
    for path in target.objects.glob("*.bin"):
        path.unlink()  # the target's folder is not the old one's
    for name, material in ((MASTER, secrets.token_bytes(32)), (SIGNING, ed25519_pem())):
        if name in replaced:
            target.keys.put(name, material)
    for key in (kp.EVIDENCE_KEY, kp.SIGNING_KEY):
        assert target.provision(key=key) == kp.ADOPTED
    own = target.capture(target.organisation(), b"its own")
    names = {MASTER: "evidence master key", SIGNING: "signing key"}
    _refused(target, run, *(f"source: the {names[n]} stored here is not the one it was written with" for n in replaced))
    assert _states(target) == [kp.READY, kp.READY] and target.payload(own) == b"its own"


def test_an_import_needs_the_old_installations_keys_here(both):
    target, old, run = both
    for path in target.objects.glob("*.bin"):
        path.unlink()
    for name in (MASTER, SIGNING):
        target.keys.remove(name)
    _refused(target, run, "source: it was written with an installation's evidence master key, and none is stored here",
             "source: it was written with an installation's signing key, and none is stored here")


def test_nothing_is_imported_into_an_installation_whose_own_keys_are_not_in_order(both):
    """The data folder of another installation, or a lost key: the target knows its keys, and these are not they."""
    from app import key_provisioning as kp
    target, old, run = both
    for key in (kp.EVIDENCE_KEY, kp.SIGNING_KEY):
        target.provision(key=key)
    target.capture(target.organisation())
    target.keys.put(MASTER, secrets.token_bytes(32))
    target.keys.remove(SIGNING)
    assert _states(target) == ["KEY_CONFLICT", "KEY_LOST"]
    _refused(target, run, "target: The stored evidence master key", "target: This installation has had a key of this kind")


def test_a_source_that_cannot_tell_whose_keys_it_used_is_not_imported(both):
    target, old, run = both
    with old.engine.begin() as c:
        c.exec_driver_sql("DROP TABLE evidence_package")
    _refused(target, run, "source: it has no evidence_package")


@pytest.mark.parametrize("name", ["staging", "production"])
def test_the_demo_is_not_imported_into_a_deployed_environment(tool, something_to_do, monkeypatch, capsys, name):
    _environment(monkeypatch, name)
    monkeypatch.setattr(tool, "ADMIN_DATABASE_URL", "postgresql+psycopg://assure@127.0.0.1:1/none")
    monkeypatch.setattr(tool, "admin_engine", None)  # and nothing is connected to
    for apply in (False, True):
        assert tool.migrate(something_to_do["old"], apply) == 2
        said = capsys.readouterr().out
        assert f"in development and test only. ZA_ENVIRONMENT is {name}. Nothing was changed." in said


def test_an_import_without_a_migration_url_stops_with_words(tool, something_to_do, monkeypatch, capsys):
    monkeypatch.setattr(tool, "ADMIN_DATABASE_URL", "")
    assert tool.migrate(something_to_do["old"], True) == 2 and "nothing to migrate into" in capsys.readouterr().out
