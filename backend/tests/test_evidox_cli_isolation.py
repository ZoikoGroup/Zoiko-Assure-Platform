"""The Evidox operator commands work on this installation's own Evidox database and on no other: app/evidox/installation.py,
which editorial_cli, outbox_cli and `ops_cli metrics` open it through.

Reproduced on 24 December 2026 on a throwaway server, each with exit code 0: `editorial_cli status`, in its default mode,
created 18 tables and wrote a row in the platform's database that EVIDOX_DATABASE_URL named; `outbox_cli run-once`, in the
same mode, marked an accepted contact request of a shared database as failed for good; and `import-seed` in mode
integrated (shared staging) wrote where ZA_ENVIRONMENT was production.

Nothing says yet which installation an Evidox database belongs to (the owner's decision), so nothing here claims to tell
two of them apart: only a record that the server happens to hold is respected."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from test_installation_provisioning import _environment

BACKEND = Path(__file__).resolve().parents[1]
SECRET = "made-up-7f3a"
CHANGE = re.compile(r"^\s*(CREATE|ALTER|DROP|GRANT|REVOKE|TRUNCATE|COMMENT|INSERT|UPDATE|DELETE|MERGE|COPY)\b", re.I)
WHO, WHY = ["--actor", "Alice"], ["--reason", "Testing the guard"]
SOURCE = ["ZA-PUB-001", "r1"]
CHANGING = {  # with what each needs to have something to change in `mine`
    "editorial_cli": {"import-seed": [], "source-add": ["{file}"], "source-submit": SOURCE, "source-approve": [*SOURCE, *WHY],
                      "source-revoke": [*SOURCE, "--reason-code", "superseded"], "faq-edit": ["KB-07", "--stage", "TARGET"],
                      "faq-submit": ["KB-07"], "faq-approve": ["KB-07", *WHY], "faq-reject": ["KB-07", *WHY],
                      "release-build": ["REL-1"], "release-activate": ["REL-1"], "release-rollback": []},
    "outbox_cli": {"run-once": [], "redrive": ["CASE-1", *WHO, *WHY]}}
READING = {"editorial_cli": {"faq-show": ["KB-07"], "status": []}, "outbox_cli": {"status": []}, "ops_cli": {"metrics": []}}
BY_API = {"ops_cli": {"health": [], "disable-generation": ["--incident", "INC-0001", "--reason", "other"]}}


def _each(commands: dict):
    return [(cli, name) for cli, named in commands.items() for name in named]


def _call(cli: str, arguments: list[str], role: str = "editor", **more) -> int:
    from app.evidox import editorial_cli, ops_cli, outbox_cli
    from app.evidox.sink import MockSink
    if cli == "editorial_cli":
        return editorial_cli.run([*WHO, "--role", role, *arguments])
    if cli == "outbox_cli":
        return outbox_cli.run(arguments, sink=MockSink())
    return ops_cli.run(arguments, **more)


class Operator:
    """The commands with every setting from the environment, as in a process of their own; what they opened and sent."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.home, self.patch, self.said, self.engines, self.sql = tmp_path, monkeypatch, capsys, [], []
        self.file = tmp_path / "source.json"
        self.file.write_text(json.dumps({
            "source_id": "ZA-PUB-001", "revision": "r1", "canonical_url": "https://www.example.org/overview", "title": "Overview",
            "owner_role": "Product", "licence": "owned", "provenance": "synthetic", "spans": ["Zoiko Assure connects evidence."],
            "valid_from": "2026-01-01T00:00:00Z", "valid_to": "2099-01-01T00:00:00Z"}))
        for name in ("DATABASE_URL", "DATABASE_ADMIN_URL", *(n for n in os.environ if n.startswith("EVIDOX_"))):
            monkeypatch.delenv(name, raising=False)  # an Evidox process has none of the platform's
        monkeypatch.setenv("ZA_DATA_DIR", str(tmp_path / "data"))

    def watch(self, engine):
        self.engines.append(engine)
        event.listen(engine, "before_cursor_execute", lambda c, cur, statement, *a: self.sql.append(statement))
        return engine

    def given(self, mode: str | None, environment: str | None, url: str | None, **more) -> None:
        _environment(self.patch, environment)
        for name, value in {"EVIDOX_MODE": mode, "EVIDOX_DATABASE_URL": url, **more}.items():
            self.patch.delenv(name, raising=False) if value is None else self.patch.setenv(name, value)

    def run(self, cli: str, name: str, role: str = "editor") -> tuple[int, str]:
        arguments = {**CHANGING, **{k: {**CHANGING.get(k, {}), **v} for k, v in READING.items()}}[cli][name]
        code = _call(cli, [name, *(a.format(file=self.file) for a in arguments)], role)
        said = self.said.readouterr()
        return code, said.out + said.err

    def refused(self, commands: dict, why: str, *hidden: str) -> None:
        for cli, name in _each(commands):
            code, said = self.run(cli, name)
            assert code == 2 and said.startswith("REFUSED: ") and why in said, (cli, name, code, said)
            assert said.count("Nothing was changed.") == 1 and not [h for h in (SECRET, *hidden) if h in said], (cli, name, said)
        assert [s for s in self.sql if CHANGE.match(s)] == []  # rolled back would not be enough

    def changes(self) -> list[str]:
        return [s for s in self.sql if CHANGE.match(s)]


@pytest.fixture
def operator(client, tmp_path, monkeypatch, capsys):
    from app.evidox import installation
    from app.evidox.store import Store
    op = Operator(tmp_path, monkeypatch, capsys)

    class Watched(Store):
        def __init__(self, url):
            super().__init__(url)
            op.watch(self.engine)
    monkeypatch.setattr(installation, "Store", Watched)
    yield op
    for engine in op.engines:
        engine.dispose()


def _something_to_change(store) -> None:
    from app.evidox import casecrypt, editorial
    from app.evidox.config import Settings
    from app.evidox.store import HandoffCase, OutboxMessage, utcnow
    now = utcnow()
    with store.session() as db:
        seed = json.loads((BACKEND / "app/evidox/governance/seed_faq_draft.json").read_text(encoding="utf-8"))["records"]
        editorial.import_seed(db, editorial.Actor("erin", "editor"), seed)
        for ref, state, outbox in (("CASE-1", "failed", "quarantined"), ("CASE-2", "accepted", "pending")):
            db.add(HandoffCase(case_ref=ref, session_id="s", idempotency_key=ref, fingerprint="f", state=state, correlation_id="c",
                               request_id="r", topic="sales", notice_version="N1", created_at=now,
                               email_enc=casecrypt.encrypt(Settings(), "visitor@example.org")))
            db.add(OutboxMessage(case_ref=ref, state=outbox, attempts=0, created_at=now, next_attempt_at=now - dt.timedelta(minutes=1)))
        db.commit()


@pytest.fixture
def mine(tmp_path):
    """This installation's own mock database, with something in it for every command to change or show."""
    from app.evidox.store import Store
    path = tmp_path / "evidox.db"
    store = Store(_file(path))
    store.create_schema()
    _something_to_change(store)
    store.engine.dispose()
    return path


def _file(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _on_postgresql():
    """The URLs of the session's own platform database, or a skip."""
    from app import db
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    return make_url(db.ADMIN_DATABASE_URL), make_url(db.DATABASE_URL)


def _text(url) -> str:
    return url.render_as_string(hide_password=False)


# ------------------------------------------------------------------------------------------------ the inventory
@pytest.mark.parametrize("cli", ["editorial_cli", "outbox_cli", "ops_cli"])
def test_every_command_is_known_here(cli, capsys):
    """A new one changes the database until it is listed as one that only reads (editorial_cli.READS_ONLY, outbox_cli.run)."""
    with pytest.raises(SystemExit):
        _call(cli, ["?"])
    offered = capsys.readouterr().err.partition("choose from")[2]
    known = [name for group in (CHANGING, READING, BY_API) for name in group.get(cli, {})]
    assert sorted(re.findall(r"[a-z][a-z-]+", offered)) == sorted(known)


def test_the_commands_open_no_database_themselves():
    """Nor does any other module of Evidox make tables than these: the service in mock mode, and the drills in a new folder."""
    code = {p.name: p.read_text(encoding="utf-8") for p in (BACKEND / "app" / "evidox").glob("*.py")}
    commands = [name for name in code if name.endswith("_cli.py")]
    assert sorted(commands) == ["editorial_cli.py", "ops_cli.py", "outbox_cli.py"]
    for name in commands:
        assert "installation.database(" in code[name]
        assert not re.search(r"\bStore\(|create_engine|\.session\(\)|\.connect\(|create_schema|create_all", code[name]), name
    assert sorted(n for n, t in code.items() if ".create_schema(" in t) == ["app.py", "drills.py", "installation.py"]
    assert [n for n, t in code.items() if "create_all(" in t] == ["store.py"]


def test_the_platform_is_known_by_tables_it_always_had(client):
    from app.db import Base
    from app.evidox.installation import PLATFORM_TABLES
    from app.evidox.store import Base as Evidox
    baseline = BACKEND / "migrations" / "versions" / "0001_baseline_schema.py"
    first = set(re.findall(r"op\.create_table\('(\w+)'", baseline.read_text(encoding="utf-8")))
    assert PLATFORM_TABLES and PLATFORM_TABLES <= first & set(Base.metadata.tables)
    assert all(name.startswith("evx_") for name in Evidox.metadata.tables)
    assert not [name for name in Base.metadata.tables if name.startswith("evx_")]


# ------------------------------------------------------------------------------------------------ the wrong settings
PG = f"postgresql+psycopg://evidox:{SECRET}@db.example.org/evidox"
UNKNOWN, MOCK_ONLY = "ZA_ENVIRONMENT is not ", "EVIDOX_MODE mock works on synthetic data in a local SQLite file only"
UNCLEAR = "EVIDOX_DATABASE_URL does not name exactly one database"
WRONG = {  # mode, environment, URL (None: not set; MINE: this installation's own mock database), what is said
    "no environment": ("mock", None, "MINE", UNKNOWN),
    "an empty one": ("mock", "", "MINE", UNKNOWN),
    "an unknown one": ("mock", "dev-7f3a", "MINE", UNKNOWN),
    "another spelling": ("production", "Production", PG, UNKNOWN),
    "no environment, integrated": ("integrated", None, PG, UNKNOWN),
    "mock in production": ("mock", "production", "MINE", "EVIDOX_MODE mock belongs to development or test or staging"),
    "no mode in production": (None, "production", "MINE", "EVIDOX_MODE mock belongs to development or test or staging"),
    "integrated in production": ("integrated", "production", PG, "EVIDOX_MODE integrated belongs to staging, and ZA_ENVIRONMENT is production"),
    "integrated in development": ("integrated", "development", PG, "EVIDOX_MODE integrated belongs to staging"),
    "production in staging": ("production", "staging", PG, "EVIDOX_MODE production belongs to production"),
    "mock on a server": ("mock", "development", PG, MOCK_ONLY),
    "no mode, a server": (None, "staging", PG, MOCK_ONLY),
    "integrated on a file": ("integrated", "staging", "MINE", "EVIDOX_MODE integrated needs a PostgreSQL database"),
    "production on a file": ("production", "production", "MINE", "EVIDOX_MODE production needs a PostgreSQL database"),
    "no database": ("integrated", "staging", None, "EVIDOX_DATABASE_URL is not set"),
    "an empty URL": ("mock", "development", "", "EVIDOX_DATABASE_URL is not set"),
    "no URL": ("integrated", "staging", f"{SECRET}, not a URL", "is not the URL of a PostgreSQL or SQLite database"),
    "a password that breaks the URL": ("integrated", "staging", f"postgresql+psycopg://evidox:{SECRET}@b:{SECRET}/x",
                                       "is not the URL of a PostgreSQL or SQLite database"),
    "another product": ("integrated", "staging", f"mysql://evidox:{SECRET}@db.example.org/evidox", "is not the URL of a PostgreSQL"),
    "no host": ("integrated", "staging", f"postgresql+psycopg://evidox:{SECRET}@/evidox", UNCLEAR),
    "no name": ("integrated", "staging", f"postgresql+psycopg://evidox:{SECRET}@db.example.org", UNCLEAR),
    "two hosts": ("integrated", "staging", f"postgresql+psycopg://evidox:{SECRET}@/evidox?host=a.example.org&host=b.example.org", UNCLEAR),
    "a second host": ("integrated", "staging", f"{PG}?host=other.example.org", UNCLEAR),
    "a second name": ("integrated", "staging", f"{PG}?dbname=assure", UNCLEAR),
    "a service file": ("integrated", "staging", f"{PG}?service=assure", UNCLEAR),
}


@pytest.mark.parametrize("wrong", WRONG)
def test_no_command_changes_anything_with_settings_that_do_not_fit(operator, mine, wrong):
    """Refused from the settings alone: no database is even opened."""
    mode, environment, url, why = WRONG[wrong]
    before = mine.read_bytes()
    operator.given(mode, environment, _file(mine) if url == "MINE" else url)
    operator.refused(CHANGING, why, "example.org", str(mine), mine.as_posix(), "7f3a")
    assert operator.engines == [] and mine.read_bytes() == before and not (operator.home / "data" / "evidox.db").exists()


@pytest.mark.parametrize("name", ["DATABASE_URL", "DATABASE_ADMIN_URL"])
@pytest.mark.parametrize("where", ["a file", "a server"])
def test_no_command_works_on_the_database_the_platform_is_given(operator, name, where):
    """Even an empty one, which nothing in it tells from an Evidox database that is not there yet."""
    if where == "a file":
        path = operator.home / "assure.db"
        operator.given("mock", "development", _file(path))
        operator.patch.setenv(name, _file(path.parent / "x" / ".." / "assure.db"))
    else:
        operator.given("integrated", "staging", PG)
        operator.patch.setenv(name, f"postgresql+psycopg://assure_app:{SECRET}@DB.example.org:5432/evidox")
    operator.refused({**CHANGING, "ops_cli": READING["ops_cli"]}, f"names the same database as {name}", "example.org", "assure_app")
    operator.refused(READING, f"names the same database as {name}")
    assert operator.engines == [] and not (operator.home / "assure.db").exists()


@pytest.mark.parametrize("whose, why", [("the platform's", "this is the platform's own database"),
                                        ("someone else's", "this database holds tables that are not Evidox's")])
def test_no_command_works_in_a_file_that_is_not_evidoxs(operator, mine, whose, why):
    """Also where an earlier run left Evidox's own tables in it."""
    from app.db import Base
    for path in (operator.home / "other.db", mine):
        engine = create_engine(_file(path))
        if whose == "the platform's":
            Base.metadata.create_all(engine)
        else:
            with engine.begin() as c:
                c.execute(text("CREATE TABLE ledger (x)"))
        engine.dispose()
        before = path.read_bytes()
        operator.given("mock", "development", _file(path))
        operator.refused(CHANGING, why, str(path), path.as_posix())
        operator.refused(READING, why)
        assert path.read_bytes() == before


def test_a_file_that_is_no_database_is_refused_without_repeating_what_the_driver_said(operator):
    path = operator.home / "notes.db"
    path.write_bytes(b"not a database " * 200)
    operator.given("mock", "development", _file(path))
    operator.refused(CHANGING, "could not be opened or read (DatabaseError)", str(path), path.as_posix(), "sqlite")
    operator.refused(READING, "could not be opened or read (DatabaseError)", str(path), path.as_posix(), "sqlite")
    assert path.read_bytes() == b"not a database " * 200


# ------------------------------------------------------------------------------------------------ the wrong server database
def _tables(url) -> list:
    engine = create_engine(url)
    try:
        with engine.connect() as c:
            return c.execute(text("SELECT oid, relname FROM pg_catalog.pg_class WHERE relkind IN ('r', 'p', 'v', 'S') ORDER BY 1")).all()
    finally:
        engine.dispose()


def test_no_command_works_on_the_platforms_database(operator):
    """As the owner and as the runtime role, with no DATABASE_URL to compare with, as in an Evidox process: the database
    itself is asked. Without a record, as every platform database is today except those made for tests."""
    from app import environment
    owner, runtime = _on_postgresql()
    operator.patch.setattr(environment, "recorded_environment", lambda conn: None)
    before = _tables(owner)
    for url, mode, name in ((owner, "integrated", "staging"), (runtime, "production", "production")):
        operator.given(mode, name, _text(url))
        operator.refused(CHANGING, "this is the platform's own database", url.password, url.username)
        operator.given(None, None, _text(url))  # a default run, which made the tables
        operator.refused(READING, "this is the platform's own database", url.password, url.username)
    assert len(operator.engines) == 2 * (len(_each(CHANGING)) + len(_each(READING)))  # each asked the database itself
    assert _tables(owner) == before and not [name for _, name in before if name.startswith("evx_")]


def test_no_command_works_on_a_database_the_server_records_as_another_environments(operator):
    """The real record of this database, `test`. One that is not known counts as another."""
    from app import environment
    owner, _ = _on_postgresql()
    for name in ("staging", "production"):
        operator.given({"staging": "integrated"}.get(name, name), name, _text(owner))
        operator.refused({**CHANGING, **READING}, f"records this database as a test database, and ZA_ENVIRONMENT is {name}", owner.password)
        operator.refused(CHANGING, "records this database as a test database")
    operator.patch.setattr(environment, "recorded_environment", lambda conn: "qa-7f3a")
    operator.refused(CHANGING, "one of an environment this build does not know", "7f3a", owner.password)


def test_no_command_makes_tables_on_a_server(operator):
    """`postgres`, where neither the platform nor Evidox is. A role that may not sign in is refused without its details."""
    owner, _ = _on_postgresql()
    url = owner.set(database="postgres")
    before = _tables(url)
    for mode, name in (("integrated", "staging"), ("production", "production")):
        operator.given(mode, name, _text(url))
        operator.refused(CHANGING, "holds no Evidox tables, which only reviewed migrations create", owner.password)
        operator.refused(READING, "holds no Evidox tables", owner.password)
    operator.given("integrated", "staging", _text(url.set(password=SECRET)))
    operator.refused({"editorial_cli": {"import-seed": []}, "ops_cli": {"metrics": []}},
                     "could not be opened or read (OperationalError)", owner.username, owner.host)
    assert _tables(url) == before


# ------------------------------------------------------------------------------------------------ the right one
@pytest.fixture
def shared(operator):
    """An Evidox database on the server, as reviewed migrations would leave it. The test role may create none, so these are
    temporary tables in `postgres`, on the one connection that the commands then use; they end with it."""
    from app.evidox import installation
    from app.evidox.store import Base, Store
    owner, _ = _on_postgresql()
    url = owner.set(database="postgres")  # not as text: a failed test would show its password
    store = Store.__new__(Store)
    engine = create_engine(url, poolclass=StaticPool)
    with engine.begin() as c:
        for table in Base.metadata.sorted_tables:
            c.exec_driver_sql(str(CreateTable(table).compile(engine)).replace("CREATE TABLE", "CREATE TEMPORARY TABLE"))
    store.engine = operator.watch(engine)
    store.session = sessionmaker(engine, expire_on_commit=False)
    _something_to_change(store)
    operator.sql.clear()
    operator.patch.setattr(installation, "Store", lambda given: store)
    operator.store = store
    return url


@pytest.mark.parametrize("mode, name", [("integrated", "staging"), ("production", "production")])
def test_the_installations_own_commands_work_on_its_server(operator, shared, mode, name):
    operator.given(mode, name, _text(shared), EVIDOX_RELEASE_SIGNING_KEY="k" * 40, EVIDOX_CITATION_HOSTS="example.org")
    for cli, command in (("editorial_cli", "source-add"), ("editorial_cli", "source-submit"), ("editorial_cli", "faq-edit"),
                         ("outbox_cli", "redrive")):
        code, said = operator.run(cli, command)
        assert code == 0, said
    assert operator.changes() and not [s for s in operator.changes() if not re.match(r"\s*(INSERT|UPDATE)", s)]
    with operator.store.engine.connect() as c:  # committed
        assert c.execute(text("SELECT state FROM evx_source_revision")).scalar_one() == "in_review"
        assert c.execute(text("SELECT state FROM evx_handoff_case WHERE case_ref = 'CASE-1'")).scalar_one() == "accepted"
        assert c.execute(text("SELECT current_setting('transaction_read_only')")).scalar_one() == "off"
    code, said = operator.run("editorial_cli", "release-activate", "release_manager")  # the service's own rules still decide after that
    assert code == 2 and "D-03" in said


def test_a_command_that_reads_cannot_change_a_server_database(operator, shared):
    """Read-only for the server, not by intention: temporary tables are exempt from that, so the setting itself is asked."""
    from app.evidox import outbox
    states, real = [], outbox.reconcile
    operator.patch.setattr(outbox, "reconcile", lambda db: states.append(
        db.execute(text("SELECT current_setting('transaction_read_only')")).scalar_one()) or real(db))
    for environment in (None, "staging"):
        operator.given("integrated", environment, _text(shared), EVIDOX_RELEASE_SIGNING_KEY="k" * 40)
        for cli, name in _each(READING):
            code, said = operator.run(cli, name)
            assert code == 0 and json.loads(said), said
    assert states == ["on", "on"] and operator.changes() == []


@pytest.mark.parametrize("environment", ["development", "test", "staging"])
def test_a_new_mock_database_is_made_by_the_first_command_that_needs_it(operator, environment):
    """The default: no mode, no URL. Only `editorial_cli` makes one, as before."""
    path = operator.home / "data" / "evidox.db"
    operator.given(None, environment, None)
    operator.refused({"outbox_cli": CHANGING["outbox_cli"], **READING}, "there is no Evidox database here yet", str(path))
    operator.refused(READING, "there is no Evidox database here yet", str(path))
    assert not path.exists() and operator.engines == []
    assert operator.run("editorial_cli", "import-seed") == (0, json.dumps({"imported_as_DRAFT": 18}, indent=1) + "\n")
    code, said = operator.run("editorial_cli", "status")
    assert code == 0 and json.loads(said) == {"active_release": None, "faq_states": {"DRAFT": 18}, "servable_records": 0}


def test_commands_that_change_something_still_do(operator, mine):
    """What is refused above is not refused because it could not have worked. (The whole workflow, with every role:
    tests/evidox/test_wave2_cli.py.)"""
    operator.given("mock", "development", _file(mine))
    order = ["source-add", "source-submit", "faq-edit"]
    for cli, name in [*(("editorial_cli", n) for n in order), ("outbox_cli", "run-once"), ("outbox_cli", "redrive")]:
        before = mine.read_bytes()
        code, said = operator.run(cli, name)
        assert code == 0 and mine.read_bytes() != before, (name, said)
    assert {s.split()[0] for s in operator.changes()} == {"INSERT", "UPDATE"}  # the tables were there


def test_a_command_that_reads_needs_no_environment_and_changes_nothing(operator, mine):
    from app.evidox import outbox
    from app.evidox.store import EditorialAudit, utcnow
    before = mine.read_bytes()
    for environment in (None, "dev", "production", "development"):
        operator.given(None, environment, _file(mine))
        for cli, name in _each(READING):
            code, said = operator.run(cli, name)
            assert code == 0 and json.loads(said), (environment, name, said)
    assert operator.changes() == [] and mine.read_bytes() == before

    def writes(db):
        db.add(EditorialAudit(actor="a", role="editor", action="x", target="x", at=utcnow()))
        db.flush()
    with pytest.MonkeyPatch.context() as m:  # the database refuses it, whatever the command does
        m.setattr(outbox, "reconcile", writes)
        with pytest.raises(OperationalError, match="readonly"):
            operator.run("outbox_cli", "status")
    assert mine.read_bytes() == before


def test_reading_leaves_the_connection_as_it_was(operator, mine):
    """One store for several commands, as a process that calls them has: its pool hands the same connection out again."""
    from app.evidox import outbox_cli
    from app.evidox.config import Settings
    from app.evidox.sink import MockSink
    from app.evidox.store import Store
    operator.given("mock", "development", _file(mine))
    store = Store(_file(mine))
    operator.watch(store.engine)
    settings = Settings.from_env()
    for command in ("status", "run-once", "status"):
        assert outbox_cli.run([command], settings, store, MockSink()) == 0
    assert '"delivered": 1' in operator.said.readouterr().out
    operator.patch.setenv("ZA_ENVIRONMENT", "production")  # a store that is given is asked the same questions
    assert outbox_cli.run(["run-once"], settings, store, MockSink()) == 2


# ------------------------------------------------------------------------------------------------ tables, and the API
def test_tables_are_made_in_no_database_that_is_not_evidoxs(operator, mine):
    """Whoever asks for them: the service does too, when it starts in mock mode."""
    from app.evidox.app import create_app
    from app.evidox.config import Settings
    from app.evidox.store import Store, WrongDatabase
    with sqlite3.connect(operator.home / "assure.db") as c:
        c.execute("CREATE TABLE org_tenant (x)")
    c.close()
    before = (operator.home / "assure.db").read_bytes()
    for url, why, at_the_start in ((_file(operator.home / "assure.db"), "the platform's own database", "the platform's own database"),
                                   (PG, "only in a local SQLite file", MOCK_ONLY)):
        with pytest.raises(WrongDatabase, match=at_the_start) as refusal:
            create_app(Settings(mode="mock", database_url=url))
        assert SECRET not in str(refusal.value) and "example.org" not in str(refusal.value)
        with pytest.raises(WrongDatabase, match=why):
            Store(url).create_schema()
    assert (operator.home / "assure.db").read_bytes() == before
    assert create_app(Settings(mode="mock", database_url=_file(mine))) and create_app(Settings(mode="mock", database_url=_file(operator.home / "new.db")))


@pytest.mark.parametrize("base, trusted", [
    ("https://ops.example.org", True), ("http://localhost:8081", True), ("http://127.0.0.1:8081/", True),
    ("http://ops.example.org", False), ("http://localhost.example.org", False), ("http://127.0.0.1.example.org", False),
    ("http://localhost@example.org", False), ("http://localhost:1@example.org", False), ("https://", False), ("https:///x", False),
    ("http://[::1", False), ("ftp://localhost", False), ("localhost:8081", False)])
def test_the_operators_key_goes_to_no_other_host(operator, base, trusted):
    """The commands that use the API work as before: no database, no ZA_ENVIRONMENT. The service authorises them itself."""
    sent = []

    def transport(method, url, headers, body):
        sent.append((method, url.removeprefix(base.rstrip("/")), headers["Authorization"]))
        return 200, {}
    operator.given("integrated", None, "nowhere")
    for name, arguments in BY_API["ops_cli"].items():
        code = _call("ops_cli", ["--base", base, name, *arguments], transport=transport, env={"EVIDOX_OPS_KEY": "k"})
        assert code == (0 if trusted else 2)
    assert sent == ([("GET", "/internal/v1/evidox/health", "Bearer k"),
                     ("POST", "/internal/v1/evidox/disable-generation", "Bearer k")] if trusted else [])
    assert operator.engines == []


# ------------------------------------------------------------------------------------------------ as an operator runs them
def test_the_commands_themselves(client, tmp_path):
    """Each in a process of its own, with nothing but the operating system's settings and what is given here."""
    def command(*arguments, **settings):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "EVIDOX_", "DATABASE_", "PG"))}
        env.update(settings, ZA_DATA_DIR=str(tmp_path / "data"), ZA_SKIP_DOTENV="1")
        r = subprocess.run([sys.executable, "-m", *arguments], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=100)
        assert "Traceback" not in r.stderr, r.stderr
        return r.returncode, r.stdout + r.stderr
    seed = ("app.evidox.editorial_cli", *WHO, "--role", "editor", "import-seed")
    code, said = command(*seed)
    assert code == 2 and UNKNOWN in said
    code, said = command("app.evidox.ops_cli", "metrics")
    assert code == 2 and "there is no Evidox database here yet" in said
    assert not (tmp_path / "data" / "evidox.db").exists()
    code, said = command(*seed, ZA_ENVIRONMENT="development")
    assert code == 0 and "18" in said and (tmp_path / "data" / "evidox.db").exists()
    assert command("app.evidox.outbox_cli", "status")[0] == 0
