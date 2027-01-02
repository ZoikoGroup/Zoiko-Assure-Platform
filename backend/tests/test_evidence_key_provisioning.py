"""Provisioning of the evidence master key (app/key_provisioning.py; ZA-EVD-001 §9, §25; ZA-TEN-001 §15): it is created
once per installation, by an operator, and never again once the installation had one.

`installation` is an installation of its own: an empty database (a throwaway schema on PostgreSQL) and empty key and
object folders. The test session's own database has evidence, so nothing can be provisioned there for the first time.
Captures refused for want of the key are in test_key_and_evidence_integrity.py. No test prints key bytes."""
from __future__ import annotations

import ast
import base64
import hashlib
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from key_evidence_support import (MASTER, KeyFolder, at_each_step, empty_keys, outcome,  # noqa: F401
                                  seen_while_created, split_interleavings, under_another_key)

T0 = datetime(2026, 7, 1, tzinfo=timezone.utc)


class Installation:
    def __init__(self, keys, objects: Path, session):
        self.keys, self.objects, self.session = keys, objects, session

    def provision(self, by: str = "operator Alice", **key) -> str:
        """In a process of its own, as the command is. The evidence master key, unless another `key` is given."""
        from app import key_provisioning
        self.keys.restart()
        with self.session() as db:
            return key_provisioning.provision(db, by=by, **key)

    def refused(self, **key) -> str:
        from app.key_provisioning import ProvisioningRefused
        before = self.keys.files()
        with pytest.raises(ProvisioningRefused) as e:
            self.provision(**key)
        assert self.keys.files() == before  # no key created, replaced or changed
        return e.value.code

    def organisation(self) -> str:
        from app.db import CELL_ID
        from app.models import Cell, LegalEntity, Tenant
        tenant = f"t-{secrets.token_hex(4)}"
        with self.session() as db:
            if db.get(Cell, CELL_ID) is None:
                db.add(Cell(cell_id=CELL_ID, region="test", status="ACTIVE", isolation_tier="POOLED"))
                db.flush()
            db.add(Tenant(tenant_id=tenant, legal_name=tenant, contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=f"e-{tenant}", tenant_id=tenant, legal_name=tenant, country="DE",
                               home_cell_id=CELL_ID))
            db.commit()
        return tenant

    def capture(self, tenant: str, content: bytes = b"payload") -> str:
        from app.engines import evidence as evd
        with self.session() as db:
            art = evd.capture_evidence(
                db, tenant_id=tenant, entity_id=f"e-{tenant}", content=content, title="probe",
                content_type="text/plain", origin_class="SYSTEM_DIRECT", acquisition_method="API",
                provenance_class="P1_SYSTEM_DIRECT", coverage_from=T0, coverage_to=T0 + timedelta(days=1),
                valid_until=T0 + timedelta(days=90), actor_id="probe")
            db.commit()
            return art.evidence_id

    def payload(self, evidence_id: str) -> bytes:
        from app.engines import evidence as evd
        from app.models import EvidenceArtifact
        with self.session() as db:
            return evd.read_payload(db.get(EvidenceArtifact, evidence_id))

    def record(self) -> list[tuple]:
        """The key's audit records: (action, new state, reason), oldest first."""
        from app.models import AuditEvent
        with self.session() as db:
            rows = db.execute(select(AuditEvent).where(AuditEvent.action.like("evidence_key.%"))
                              .order_by(AuditEvent.record_seq)).scalars().all()
        assert all(r.tenant_id is None and r.object_type == "EvidenceMasterKey" for r in rows)  # the installation's
        return [(r.action, r.new_state, r.reason) for r in rows]


@pytest.fixture
def installation(client, empty_keys, tmp_path, monkeypatch):
    from app import key_provisioning
    from app.db import ADMIN_DATABASE_URL, IS_POSTGRES, Base, admin_engine
    from app.engines import evidence as evd
    objects, schema = tmp_path / "objects", f"za_key_{secrets.token_hex(4)}"
    for name, folder in (("OBJECT_DIR", objects), ("WORM_DIR", tmp_path / "worm"), ("PACKAGE_DIR", tmp_path / "packages")):
        folder.mkdir()
        monkeypatch.setattr(evd, name, folder)
        monkeypatch.setattr(key_provisioning, name, folder)
    if IS_POSTGRES:
        with admin_engine.begin() as c:
            c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_engine(ADMIN_DATABASE_URL, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine(f"sqlite:///{(tmp_path / 'installation.db').as_posix()}")
    try:
        Base.metadata.create_all(engine)
        yield Installation(empty_keys, objects, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False))
    finally:
        engine.dispose()
        if IS_POSTGRES:
            with admin_engine.begin() as c:
                c.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')  # this test's throwaway schema only


CREATED = ("evidence_key.provisioned", "CREATED", "By operator Alice")
ADOPTED = ("evidence_key.provisioned", "ADOPTED", "By operator Alice")


def _refusal(code: str) -> tuple:
    return ("evidence_key.provisioning_refused", code, "By operator Alice")


# ------------------------------------------------------------------------------------------------ the first key
def test_the_first_key_is_created_and_recorded_and_protects_every_organisation(installation):
    assert installation.provision() == "CREATED"
    created = installation.keys.files()
    assert set(created) == {MASTER} and len(created[MASTER][0]) == 32
    assert installation.record() == [CREATED]
    captured = {}
    for tenant in (installation.organisation(), installation.organisation()):
        for n in range(2):
            content = f"{tenant} {n}".encode()
            captured[installation.capture(tenant, content)] = content
    installation.keys.restart()
    assert {e: installation.payload(e) for e in captured} == captured
    assert installation.keys.files() == created  # one key, for all of them


def test_nothing_is_captured_before_the_key_is_provisioned(installation):
    """An organisation's request never provisions the installation's key, not even the first one ever."""
    from app.engines.evidence import EvidenceKeyUnavailable
    tenant = installation.organisation()
    with pytest.raises(EvidenceKeyUnavailable):
        installation.capture(tenant)
    assert installation.keys.files() == {} and list(installation.objects.iterdir()) == []
    assert installation.provision() == "CREATED"  # and the refused request does not count as history
    assert installation.payload(installation.capture(tenant)) == b"payload"


def test_a_second_provisioning_is_refused(installation):
    installation.provision()
    assert [installation.refused() for _ in range(2)] == ["ALREADY_PROVISIONED"] * 2
    installation.capture(installation.organisation())
    assert installation.refused() == "ALREADY_PROVISIONED"
    assert installation.record() == [CREATED] + [_refusal("ALREADY_PROVISIONED")] * 3


# ------------------------------------------------------------------------------------------------ a lost key
def _only_recorded(i: Installation) -> None:
    i.provision()


def _evidence_of_one_organisation(i: Installation) -> None:
    """An installation older than the record: its evidence alone says that it had a key."""
    i.organisation()
    i.keys.put(MASTER, secrets.token_bytes(32))
    i.capture(i.organisation())
    for p in i.objects.iterdir():
        p.unlink()


def _erased_evidence(i: Installation) -> None:
    """Erasure leaves the ledger only."""
    from app.models import EvidenceArtifact
    _evidence_of_one_organisation(i)
    with i.session() as db:
        for a in db.execute(select(EvidenceArtifact)).scalars():
            a.object_key = a.wrapped_dek = None
        db.commit()


def _an_object_file(i: Installation) -> None:
    """The database is new or restored from before the evidence; the objects are not."""
    (i.objects / "0123.bin").write_bytes(b"\x01" * 64)


@pytest.mark.parametrize("history", [_only_recorded, _evidence_of_one_organisation, _erased_evidence, _an_object_file])
def test_a_lost_key_is_never_replaced(installation, history):
    history(installation)
    before = installation.record()
    if installation.keys.master.exists():
        installation.keys.remove(MASTER)
    assert [installation.refused() for _ in range(2)] == ["KEY_LOST"] * 2
    assert not installation.keys.master.exists()
    assert installation.record() == before + [_refusal("KEY_LOST")] * 2


def test_the_key_restored_after_a_loss_works_again(installation):
    installation.provision()
    tenant, original = installation.organisation(), installation.keys.master.read_bytes()
    evidence = installation.capture(tenant)
    installation.keys.remove(MASTER)
    assert installation.refused() == "KEY_LOST"
    installation.keys.put(MASTER, original)
    assert installation.payload(evidence) == b"payload" == installation.payload(installation.capture(tenant))
    assert installation.refused() == "ALREADY_PROVISIONED"


# ------------------------------------------------------------------------------------------------ a key not on record
def test_the_key_of_an_older_installation_is_put_on_record(installation):
    installation.keys.put(MASTER, secrets.token_bytes(32))
    evidence, before = installation.capture(installation.organisation()), installation.keys.files()
    assert installation.provision() == "ADOPTED"
    assert installation.record() == [ADOPTED] and installation.keys.files() == before
    assert installation.payload(evidence) == b"payload"
    assert installation.refused() == "ALREADY_PROVISIONED"


@pytest.mark.parametrize("on_record", [False, True])
def test_a_key_that_does_not_open_the_evidence_is_refused(installation, on_record):
    installation.keys.put(MASTER, secrets.token_bytes(32))
    if on_record:
        installation.provision()
    before = installation.record()
    installation.capture(installation.organisation())
    installation.keys.put(MASTER, secrets.token_bytes(32))
    assert installation.refused() == "KEY_CONFLICT"
    assert installation.record() == before + [_refusal("KEY_CONFLICT")]


@pytest.mark.parametrize("on_record", [False, True])
def test_a_wrong_key_does_not_become_the_right_one_by_being_used(installation, on_record):
    """Whoever put another key in place, evidence captured under it since opens with it; the older evidence does not."""
    installation.keys.put(MASTER, secrets.token_bytes(32))
    if on_record:
        installation.provision()
    tenant, original = installation.organisation(), installation.keys.master.read_bytes()
    old = installation.capture(tenant)
    installation.keys.put(MASTER, secrets.token_bytes(32))
    with under_another_key():
        for _ in range(6):
            installation.capture(tenant)
    assert installation.refused() == "KEY_CONFLICT"
    installation.keys.put(MASTER, original)  # the installation's own key, whatever was captured in between
    if on_record:
        assert installation.refused() == "ALREADY_PROVISIONED"
    else:
        assert installation.provision() == "ADOPTED"
    assert installation.payload(old) == b"payload"


@pytest.mark.parametrize("position, expected", [(1, "ADOPTED"), (2, "ADOPTED"), (0, "KEY_CONFLICT")])
def test_only_the_oldest_item_decides_whose_key_it_is(installation, position, expected):
    """Damage to newer items does not matter. Damage to the oldest looks like another key and is refused, for a person
    to look at: nothing stored tells the two apart."""
    from app.models import EvidenceArtifact
    installation.keys.put(MASTER, secrets.token_bytes(32))
    tenant = installation.organisation()
    items = [installation.capture(tenant) for _ in range(3)]
    with installation.session() as db:
        db.get(EvidenceArtifact, items[position]).wrapped_dek = b"\0" * 60
        db.commit()
    assert (installation.provision() if expected == "ADOPTED" else installation.refused()) == expected


@pytest.mark.parametrize("problem", ["empty", "truncated", "not_a_file"])
def test_an_unusable_key_is_refused_and_left_as_it_is(installation, problem, caplog):
    """It is not "no key": a new one is never written over it, even where nothing was ever captured."""
    if problem == "not_a_file":
        installation.keys.master.mkdir()
    else:
        installation.keys.put(MASTER, b"\x01" * (0 if problem == "empty" else 31))
    assert installation.refused() == "KEY_UNUSABLE"
    assert "evidence master key" in caplog.text and installation.keys.path.parent.name not in caplog.text
    assert installation.keys.master.is_dir() == (problem == "not_a_file")
    assert [p.name for p in installation.keys.path.iterdir()] == [MASTER]


# ------------------------------------------------------------------------------------------------ interrupted runs
class Crash(BaseException):
    """The process ends here: nothing handles it."""


def test_a_run_interrupted_at_any_step_of_the_creation_leaves_no_key_or_the_whole_one(installation, tmp_path,
                                                                                      monkeypatch):
    from app.engines import keys
    from app.key_provisioning import _provision
    outcomes = []
    for step in range(1000):
        folder = KeyFolder(tmp_path / f"step-{step}")
        folder.path.mkdir()
        monkeypatch.setattr(keys, "KEY_DIR", folder.path)
        count = [0]

        def crash():
            count[0] += 1
            if count[0] == step + 1:
                raise Crash
        try:
            at_each_step(keys.create_master, crash)
        except Crash:
            pass
        else:
            break  # the creation has no further step
        stored = folder.master.read_bytes() if folder.master.exists() else None
        assert stored is None or len(stored) == 32
        folder.restart()
        with installation.session() as db:  # what the next run does, without its record
            outcomes.append(_provision(db))
        assert outcomes[-1] == ("CREATED" if stored is None else "ADOPTED")
        assert stored in (None, folder.master.read_bytes())
    assert set(outcomes) == {"CREATED", "ADOPTED"}  # interrupted before and after the key was there


def test_a_run_interrupted_before_its_record_is_completed_by_the_next(installation, monkeypatch):
    from app import key_provisioning
    with monkeypatch.context() as m:
        def crash(*a, **k):
            raise Crash
        m.setattr(key_provisioning, "audit", crash)
        with pytest.raises(Crash):
            installation.provision()
    created = installation.keys.files()
    assert len(created[MASTER][0]) == 32 and installation.record() == []
    assert installation.provision() == "ADOPTED"
    assert installation.keys.files() == created and installation.record() == [ADOPTED]


def test_a_key_that_could_not_be_recorded_is_kept_and_reported(installation, monkeypatch):
    from app import key_provisioning
    with monkeypatch.context() as m:
        def failing(*a, **k):
            raise OperationalError("COMMIT", {}, Exception("the connection was lost"))
        m.setattr(key_provisioning, "audit", failing)
        with pytest.raises(RuntimeError, match="stored but could not be recorded") as e:
            installation.provision()
    assert not isinstance(e.value, key_provisioning.ProvisioningRefused)
    created = installation.keys.files()
    assert installation.provision() == "ADOPTED" and installation.keys.files() == created


def test_what_a_crash_left_of_an_unfinished_key_is_never_used(installation):
    left = installation.keys.path / ".master.key.0123456789abcdef.tmp"
    left.write_bytes(b"\x01" * 32)
    assert installation.provision() == "CREATED"
    assert installation.keys.master.read_bytes() != left.read_bytes()


def test_storage_that_cannot_create_the_key_in_one_step_is_refused(installation, monkeypatch):
    def unsupported(*a, **k):
        raise PermissionError(1, "Operation not permitted", str(installation.keys.master))
    with monkeypatch.context() as m:
        m.setattr(os, "link", unsupported)
        assert installation.refused() == "NOT_STORED"
    assert installation.keys.files() == {}
    assert installation.provision() == "CREATED"


# ------------------------------------------------------------------------------------------------ simultaneous runs
def _create_and_use():
    from app.engines import keys
    outcome(keys.create_master)
    return keys.hmac_plaintext("t", b"x")


def test_the_key_is_never_visible_half_written(empty_keys):
    seen, final = seen_while_created(empty_keys, MASTER, _create_and_use)
    assert len(final) == 1 and seen == final


def test_two_processes_creating_the_key_end_with_the_same_key(empty_keys):
    split, steps = split_interleavings(empty_keys, _create_and_use)
    assert steps > 0 and split == 0, f"different keys after {split} of {steps} interleavings"


def test_the_creation_never_replaces_a_key(empty_keys):
    from app.engines import keys
    keys.create_master()
    before = empty_keys.files()
    with pytest.raises(keys.KeyExistsError):
        keys.create_master()
    assert empty_keys.files() == before


def test_of_simultaneous_provisionings_one_creates_the_key(installation):
    from app import key_provisioning
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # SQLite, for tests, has one writer and no advisory lock
    n = 6
    start, results = threading.Barrier(n), []

    def run():
        with installation.session() as db:
            start.wait()
            value, refusal = outcome(lambda: key_provisioning.provision(db, by="operator Alice"))
            results.append(value or getattr(refusal, "code", repr(refusal)))
    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(results) == ["ALREADY_PROVISIONED"] * (n - 1) + ["CREATED"]
    assert installation.record() == [CREATED] + [_refusal("ALREADY_PROVISIONED")] * (n - 1)
    assert list(installation.keys.files()) == [MASTER]


def test_a_second_run_waits_until_the_first_has_recorded_its_key(installation, monkeypatch):
    """It must not find a key without its record and take it for an interrupted run's."""
    from app import key_provisioning
    from app.db import IS_POSTGRES, admin_engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the advisory lock
    stored, go_on, results, real = threading.Event(), threading.Event(), {}, key_provisioning.audit

    def held(db, **k):
        if not stored.is_set():
            stored.set()
            go_on.wait(30)
        return real(db, **k)
    monkeypatch.setattr(key_provisioning, "audit", held)

    def run(name):
        with installation.session() as db:
            value, refusal = outcome(lambda: key_provisioning.provision(db, by="operator Alice"))
            results[name] = value or refusal.code
    first, second = (threading.Thread(target=run, args=(n,)) for n in ("first", "second"))
    first.start()
    try:
        assert stored.wait(30)
        second.start()
        waiting, deadline = 0, time.monotonic() + 20
        with admin_engine.connect() as c:
            while not waiting and time.monotonic() < deadline:
                waiting = c.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                                    ).scalar()
                time.sleep(0.02)
        assert waiting == 1 and results == {}
    finally:
        go_on.set()
        first.join(30)
        second.ident and second.join(30)
    assert results == {"first": "CREATED", "second": "ALREADY_PROVISIONED"}


# ------------------------------------------------------------------------------------------------ who may provision
def test_the_runtime_role_cannot_provision(client, empty_keys):
    """Row-level security would hide the other organisations' evidence from it, and a lost key would look like none."""
    from app import key_provisioning
    from app.db import IS_POSTGRES, SessionLocal
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # SQLite has no roles
    with SessionLocal() as db:
        with pytest.raises(RuntimeError, match="migration role"):
            key_provisioning.provision(db, by="operator Alice")
    assert empty_keys.files() == {}


def test_only_provisioning_creates_a_master_key():
    """Every use of the creating functions in the application, by module."""
    import app
    root, used = Path(app.__file__).parent, {}
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(tree)
                 if isinstance(n, (ast.Attribute, ast.Name))}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                  and (n.module or "").endswith("key_provisioning") for a in n.names}
        for name in names & {"create_master", "provision", "ensure", "ensure_evidence_key"}:
            used.setdefault(name, set()).add(p.relative_to(root).as_posix())
    assert used == {"create_master": {"key_provisioning.py"}, "provision": {"key_provisioning.py", "migrate.py"},
                    "ensure": {"seed.py"}, "ensure_evidence_key": {"seed.py"}}


def test_the_demo_fixture_provisions_its_key_like_an_operator(client, installation):
    """It fills an empty database only. Provisioned already, it goes on; with the key lost, it is refused."""
    from app import key_provisioning
    with installation.session() as db:
        key_provisioning.ensure(db, by="the demo fixture")
        created = installation.keys.files()
        key_provisioning.ensure(db, by="the demo fixture")
    assert installation.record() == [("evidence_key.provisioned", "CREATED", "By the demo fixture")]
    assert installation.keys.files() == created
    installation.keys.remove(MASTER)
    with installation.session() as db, pytest.raises(key_provisioning.ProvisioningRefused):
        key_provisioning.ensure(db, by="the demo fixture")
    assert installation.keys.files() == {}


# ----------------------------------------------------------------------------------------------- the operator's command
@pytest.fixture
def command(installation, monkeypatch, capsys):
    """`python -m app.migrate provision-evidence-key` against the installation: (exit code, everything it printed after
    its first line, which names the installation)."""
    from types import SimpleNamespace

    from app import db, migrate
    monkeypatch.setattr(db, "AdminSession", installation.session)
    monkeypatch.setattr(migrate, "status", lambda: SimpleNamespace(kind=migrate.CURRENT))
    monkeypatch.setattr(migrate, "_admin_engine", lambda: db.admin_engine)

    def run(*args: str, name: str = "provision-evidence-key") -> tuple[int, str]:
        installation.keys.restart()
        code = migrate.main([name, *(args or ("--operator", "Alice"))])
        out = capsys.readouterr()
        said = out.out.split("\n", 1) if out.out else ["", ""]
        run.context = said[0]
        return code, said[1] + out.err
    return run


def test_the_command_provisions_once_and_shows_and_records_no_key(installation, command, caplog):
    first, again = command(), command()
    material = installation.keys.master.read_bytes()
    installation.keys.remove(MASTER)
    lost = command()
    installation.keys.put(MASTER, material[:31])
    unusable = command()
    assert [first[0], again[0], lost[0], unusable[0]] == [0, 2, 2, 2]
    assert "created and recorded" in first[1] and "already provisioned" in again[1] and "Restore it" in lost[1]
    assert installation.record() == [CREATED, _refusal("ALREADY_PROVISIONED"), _refusal("KEY_LOST"),
                                     _refusal("KEY_UNUSABLE")]
    said = " ".join([first[1], again[1], lost[1], unusable[1], caplog.text, repr(installation.record())])
    shown = [n for n, form in enumerate((
        material.hex(), base64.b64encode(material).decode(), repr(material)[2:-1], material[:31].hex(),
        hashlib.sha256(material).hexdigest()[:12], installation.keys.path.parent.name)) if form in said]
    assert shown == []


def test_the_command_needs_an_operator_and_a_current_database(installation, command, monkeypatch):
    from types import SimpleNamespace

    from app import migrate
    assert command("--operator", "  ")[0] == 1
    monkeypatch.setattr(migrate, "status", lambda: SimpleNamespace(kind=migrate.BEHIND, describe=lambda limit: ""))
    assert command()[0] == 1
    assert installation.keys.files() == {} and installation.record() == []


def test_the_command_says_which_installation_it_works_on_before_it_does(installation, command, monkeypatch):
    from app.db import CELL_ID, DATA_DIR, IS_POSTGRES
    monkeypatch.setattr("app.key_provisioning.provision", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    assert command()[0] == 1  # stopped before the provisioning
    assert command.context.startswith("Installation: ") and installation.keys.files() == {}
    for named in (f"cell {CELL_ID}", str(DATA_DIR.resolve()), "(ZA_DATA_DIR)", "0 evidence object(s)", "account "):
        assert named in command.context
    if IS_POSTGRES:
        from sqlalchemy.engine import make_url

        from app.db import ADMIN_DATABASE_URL
        assert make_url(ADMIN_DATABASE_URL).database in command.context
        assert make_url(ADMIN_DATABASE_URL).password not in command.context


def test_the_check_reports_every_state_and_changes_nothing(installation, command):
    def check() -> tuple[int, str]:
        files, record = installation.keys.files(), installation.record()
        code, said = command("--check")
        assert (installation.keys.files(), installation.record()) == (files, record)
        return code, said.rsplit(": evidence master key: ", 1)[1].split(":")[0]
    assert check() == (2, "NOT_PROVISIONED")
    command()
    assert check() == (0, "ALREADY_PROVISIONED")
    original = installation.keys.master.read_bytes()
    installation.capture(installation.organisation())
    installation.keys.remove(MASTER)
    assert check() == (2, "KEY_LOST")
    installation.keys.put(MASTER, secrets.token_bytes(32))
    assert check() == (2, "KEY_CONFLICT")
    installation.keys.put(MASTER, b"")
    assert check() == (2, "KEY_UNUSABLE")
    installation.keys.put(MASTER, original)
    assert check() == (0, "ALREADY_PROVISIONED")


def test_the_check_reports_a_key_that_is_not_on_record(installation, command):
    installation.keys.put(MASTER, secrets.token_bytes(32))
    code, said = command("--check")
    assert code == 2 and "NOT_RECORDED" in said and installation.record() == []


@pytest.mark.parametrize("held", ["none", "another"])
def test_the_command_refuses_where_the_api_could_not_start(client, empty_keys, monkeypatch, capsys, held):
    """A mistyped or unmounted data folder, or another installation's: it does not hold the database's context key."""
    from app import db, migrate
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the context key
    other = empty_keys.path / "db_context.key"
    if held == "another":
        other.write_bytes(b"\x01" * 32)
    monkeypatch.setattr(db, "CONTEXT_KEY_FILE", other)
    monkeypatch.setattr(db, "_context_key_cache", None)
    before = empty_keys.files()
    for args in (["--check"], ["--operator", "Alice"]):
        assert migrate.main(["provision-evidence-key", *args]) == 1
        assert "The API could not start here" in capsys.readouterr().err
    assert empty_keys.files() == before


def test_the_command_refuses_a_lost_key_on_a_migrated_database(client, empty_keys, capsys):
    """The real command on the session's own database, whose organisations' evidence needs the session's key."""
    from app import migrate
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    assert migrate.main(["provision-evidence-key", "--operator", "Alice"]) == 2
    assert "Restore it" in capsys.readouterr().err and empty_keys.files() == {}
