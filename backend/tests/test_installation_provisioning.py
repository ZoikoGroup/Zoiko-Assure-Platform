"""Setting up an installation (python -m app.migrate; docs/ci-cd.md, "Keys of an installation"): it knows which
environment it is before it changes anything, nothing of the demo reaches a deployed one, and no step makes a key that
takes the place of another, the database context key included.

Each key's own provisioning is covered in test_evidence_key_provisioning.py and test_signing_key_integrity.py. Keys,
data folders and schemas are throwaway."""
from __future__ import annotations

import logging
import secrets
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from key_evidence_support import MASTER, SIGNING, ed25519_pem, empty_keys, outcome  # noqa: F401
from test_evidence_key_provisioning import command, installation  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
SUPPORTED = "stand-in"  # no real managed provider is chosen (ZA-ADR-001 OPEN-01)
COMMANDS = ("provision-evidence-key", "provision-signing-key")


def _environment(monkeypatch, name: str | None, provider: str | None = None) -> None:
    for setting, value in (("ZA_ENVIRONMENT", name), ("ZA_KEY_PROVIDER", provider)):
        monkeypatch.delenv(setting, raising=False) if value is None else monkeypatch.setenv(setting, value)


def _recorded(monkeypatch, environment) -> None:
    """The server records the database as one of `environment`, or for None as none, as every database but the test ones
    today. This session's is recorded as `test`, for real, which its own roles cannot change (database_guard.py)."""
    from app import pg_bootstrap
    monkeypatch.setattr(pg_bootstrap, "recorded_environment",
                        environment if callable(environment) else lambda conn: environment)


def _without_record(module: str) -> list[str]:
    """`python -m app.<module>` in a process of its own, on a database without a record."""
    return [sys.executable, "-c", f"import sys; from app import pg_bootstrap, {module} as m; "
                                  "pg_bootstrap.recorded_environment = lambda conn: None; sys.exit(m.main())"]


@pytest.fixture
def context_file(client, tmp_path, monkeypatch):
    """A machine with no database context key, as a deployment's runner is."""
    from app import db
    path = tmp_path / "runner" / "db_context.key"
    monkeypatch.setattr(db, "CONTEXT_KEY_FILE", path)
    monkeypatch.setattr(db, "_context_key_cache", None)
    monkeypatch.delenv("ZA_DB_CONTEXT_KEY", raising=False)
    return path


@pytest.fixture
def upgrade(context_file, monkeypatch, capsys):
    """`python -m app.migrate upgrade` up to its first change: (exit code, what it said, what it went on to do)."""
    from app import auth, migrate

    def run(demo: bool = False) -> tuple[int, str, list]:
        reached = []

        def stop(*a, **k):
            reached.append("database")
            raise RuntimeError("stopped here")
        monkeypatch.setattr(auth, "DEMO_MODE", demo)
        monkeypatch.setattr(migrate, "_admin_engine", stop)
        code = migrate.main(["upgrade"])
        return code, capsys.readouterr().err, reached
    return run


# ------------------------------------------------------------------------------------------------ which environment
@pytest.mark.parametrize("name", [None, "", "Production", "production ", "developmnt"])
def test_an_unknown_environment_is_not_set_up(upgrade, monkeypatch, name):
    _environment(monkeypatch, name)
    monkeypatch.setenv("ZA_DB_CONTEXT_KEY", "ab" * 32)
    for demo in (False, True):
        code, said, reached = upgrade(demo)
        assert code == 1 and reached == [] and "ZA_ENVIRONMENT is not " in said and "Nothing was changed." in said


@pytest.mark.parametrize("name", ["development", "test"])
def test_a_local_machine_is_set_up_as_before(upgrade, context_file, monkeypatch, name):
    _environment(monkeypatch, name)
    for demo in (False, True):
        assert upgrade(demo)[2] == ["database"]
    assert not context_file.exists()  # made only with the database's copy, in the same run


@pytest.mark.parametrize("name", ["staging", "production"])
def test_a_deployed_environment_is_set_up_with_the_apis_own_context_key_only(upgrade, context_file, monkeypatch, name):
    _environment(monkeypatch, name)
    code, said, reached = upgrade()
    assert code == 1 and reached == [] and "None is generated outside development and test" in said
    assert not context_file.parent.exists()
    monkeypatch.setenv("ZA_DB_CONTEXT_KEY", "not a key: 7f3a")
    code, said, reached = upgrade()
    assert code == 1 and reached == [] and "must be hexadecimal" in said and "7f3a" not in said
    monkeypatch.setenv("ZA_DB_CONTEXT_KEY", "ab" * 32)
    assert upgrade()[2] == ["database"] and not context_file.parent.exists()


# ------------------------------------------------------------------------------------------------ the demo
@pytest.mark.parametrize("name", ["staging", "production"])
def test_the_demo_is_refused_in_a_deployed_environment_before_anything_is_changed(upgrade, monkeypatch, name):
    from app import db, migrate
    _environment(monkeypatch, name, SUPPORTED)
    monkeypatch.setattr("app.environment.MANAGED_PROVIDERS", frozenset({SUPPORTED}))
    monkeypatch.setenv("ZA_DB_CONTEXT_KEY", "ab" * 32)
    code, said, reached = upgrade(demo=True)
    assert code == 1 and reached == [] and "ZA_DEMO_MODE=1 is for development and test only" in said
    opened = []
    monkeypatch.setattr(db, "AdminSession", lambda: opened.append(1))
    with pytest.raises(RuntimeError, match="ZA_DEMO_MODE=1 is for development and test only"):
        migrate.provision_data()  # and whoever else calls the step that would load it
    assert opened == []


@pytest.mark.parametrize("name, provider", [("staging", None), ("production", "file"), ("production", SUPPORTED), (None, None)])
def test_the_demo_fixture_makes_no_key_and_no_organisation_outside_development_and_test(installation, monkeypatch, name,
                                                                                         provider):
    from app.engines import keys
    from app.models import AuditEvent, Tenant
    from app.seed import seed_if_empty
    monkeypatch.setattr("app.environment.MANAGED_PROVIDERS", frozenset({SUPPORTED}))
    _environment(monkeypatch, name, provider)
    with installation.session() as db:
        with pytest.raises(keys.KeyProviderError):
            seed_if_empty(db)
        db.rollback()
        assert db.query(Tenant).count() == 0 and db.query(AuditEvent).count() == 0
    assert installation.keys.files() == {}


def test_an_upgrade_without_the_demo_makes_neither_key(client, empty_keys, monkeypatch, capsys):
    """The real command on the session's own database, which is at the head revision already."""
    from app import auth, db, migrate
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    monkeypatch.setattr(auth, "DEMO_MODE", False)
    held = db.context_key()
    for name in ("test", "production"):  # in production with the API's key, supplied as a deployment supplies it
        _environment(monkeypatch, name)
        _recorded(monkeypatch, name)
        monkeypatch.setenv("ZA_DB_CONTEXT_KEY", held.hex())
        assert migrate.main(["upgrade"]) == 0, capsys.readouterr().err
        assert "at the head revision" in capsys.readouterr().out and empty_keys.files() == {}
        with db.engine.connect() as c:  # and the running API's key is still the one the database verifies
            assert c.execute(text("SELECT assure_context_key_id()")).scalar() == db.context_key_id(held)


# ------------------------------------------------------------------------------------------------ the database context key
def test_the_context_key_is_made_once_and_only_on_a_local_machine(context_file, monkeypatch):
    from app import db
    for name in (None, "staging", "production", "Production"):
        _environment(monkeypatch, name)
        for create in (True, False):
            _, refusal = outcome(lambda: db.context_key(create=create))
            assert isinstance(refusal, RuntimeError) and "None is generated outside" in str(refusal)
    assert not context_file.parent.exists()
    _environment(monkeypatch, "development")
    made = db.context_key(create=True)
    assert len(made) == 32 and context_file.read_bytes() == made == db.context_key(create=True)
    _environment(monkeypatch, "production")
    assert db.context_key(create=True) == made  # one that is held is used, wherever it is


def test_a_deployment_never_replaces_the_key_the_running_api_signs_with(context_file, monkeypatch, caplog):
    """The runner has no key. It used to make one with every deployment and put it in the place of the API's, which the
    database then refused; the key itself was lost with the runner."""
    from app import db, migrate
    if not db.IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # migrations
    api, other, schema = "ab" * 32, "cd" * 32, f"za_ctx_{secrets.token_hex(4)}"

    def verified() -> str | None:
        with db.admin_engine.connect() as c:
            if not c.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"{schema}.assure_context_key"}).scalar():
                return None
            return c.execute(text(f"SELECT key_id FROM {schema}.assure_context_key")).scalar()

    def deploy() -> None:
        monkeypatch.setattr(db, "_context_key_cache", None)  # each deployment is a process of its own
        migrate.upgrade(schema=schema, provision_role=False)
    with db.admin_engine.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    try:
        _environment(monkeypatch, "production")
        _recorded(monkeypatch, None)
        with pytest.raises(RuntimeError, match="None is generated"):
            deploy()
        assert verified() is None  # the whole run is rolled back: not half an installation
        monkeypatch.setenv("ZA_DB_CONTEXT_KEY", api)
        with caplog.at_level(logging.WARNING, logger="app.migrate"):
            deploy()
            deploy()
            assert verified() == db.context_key_id(bytes.fromhex(api)) and caplog.records == []
            monkeypatch.delenv("ZA_DB_CONTEXT_KEY")
            with pytest.raises(RuntimeError, match="None is generated"):
                deploy()
            assert verified() == db.context_key_id(bytes.fromhex(api)) and not context_file.parent.exists()
            monkeypatch.setenv("ZA_DB_CONTEXT_KEY", other)  # one that is supplied neither (test_context_key_protection.py)
            with pytest.raises(migrate.ContextKeyMismatch) as refused:
                deploy()
        assert verified() == db.context_key_id(bytes.fromhex(api)) and caplog.records == []
        assert api not in str(refused.value) and other not in str(refused.value)
    finally:
        with db.admin_engine.begin() as c:
            c.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')  # this test's throwaway schema only


# ------------------------------------------------------------------------------------------------ the installation's two keys
def test_an_installation_is_ready_only_with_both_keys_and_repeating_a_step_changes_nothing(installation, command):
    from app.engines import keys

    def check() -> list[int]:
        return [command("--check", name=c)[0] for c in COMMANDS]
    assert check() == [2, 2] and installation.keys.files() == {}
    assert command(name=COMMANDS[0])[0] == 0
    evidence = installation.keys.files()
    assert set(evidence) == {MASTER} and check() == [0, 2]  # half done, and said so
    assert installation.payload(installation.capture(installation.organisation(), b"kept")) == b"kept"
    assert isinstance(outcome(lambda: keys.sign(b"m"))[1], keys.MissingKeyError)
    assert command(name=COMMANDS[0])[0] == 2 and installation.keys.files() == evidence
    assert command(name=COMMANDS[1])[0] == 0 and check() == [0, 0]
    both = installation.keys.files()
    assert both[MASTER] == evidence[MASTER] and set(both) == {MASTER, SIGNING}
    for _ in range(2):
        assert [command(name=c)[0] for c in COMMANDS] == [2, 2]
    assert installation.keys.files() == both and check() == [0, 0]


@pytest.mark.parametrize("name, provider", [("staging", None), ("production", None), ("production", "file"),
                                            ("staging", SUPPORTED), ("production", SUPPORTED), (None, None),
                                            ("Development", None), ("development", "unknown")])
def test_no_step_touches_the_keys_that_are_there_where_local_files_are_not_allowed(installation, command, monkeypatch,
                                                                                   name, provider):
    """Including a managed provider that is supported by name: files never stand in for it."""
    monkeypatch.setattr("app.environment.MANAGED_PROVIDERS", frozenset({SUPPORTED}))
    _environment(monkeypatch, name, provider)
    for stored in ({}, {MASTER: secrets.token_bytes(32), SIGNING: ed25519_pem()}):
        for file, data in stored.items():
            installation.keys.put(file, data)
        before = installation.keys.files()
        for c in COMMANDS:
            for args in (("--check",), ("--operator", "Alice")):
                code, said = command(*args, name=c)
                assert code == 1 and "ERROR" in command.context + said
        assert installation.keys.files() == before and installation.record() == []


# ------------------------------------------------------------------------------------------------ the deployment
def _steps() -> tuple[str, dict[str, str]]:
    deploy = (REPO / ".github/workflows/deploy-environment.yml").read_text(encoding="utf-8")
    return deploy, {part.split("\n", 1)[0]: part for part in deploy.split("\n      - name: ")[1:]}


def test_the_deployment_validates_the_environment_first_and_checks_the_keys_before_the_release():
    deploy, steps = _steps()
    order = ["Validate deployment configuration", "Prepare migration tool from the release bundle",
             "Validate environment and key storage", "Validate CORS origins", "Back up the database before migrating",
             "Apply approved database migrations", "Check that the installation's keys are provisioned", "Deploy backend"]
    at = [list(steps).index(n) for n in order]
    assert at == sorted(at)
    storage, keys = steps[order[2]], steps[order[6]]
    assert '"$RUNNER_TEMP/migrate-venv/bin/python" -m app.environment' in storage and "exit 1" in storage
    assert all(c in keys for c in COMMANDS) and "--check" in keys and 'exit "$failed"' in keys
    for step in (storage, keys):
        assert "working-directory: ${{ runner.temp }}/backend-release/backend" in step  # the release being deployed
        assert "continue-on-error" not in step and "\n        if:" not in step
    for outcome_ in ("KEY_STORAGE: ${{ steps.key_storage.outcome }}", "KEYS: ${{ steps.keys.outcome }}"):
        assert outcome_ in steps["Record deployment result"]
    assert "staging|production) ;;" in steps[order[0]]  # a `development` environment would relax every other rule
    assert "      ZA_KEY_PROVIDER: ${{ vars.ZA_KEY_PROVIDER }}\n" in deploy


def test_the_deployment_supplies_the_context_key_and_provisions_nothing():
    deploy, steps = _steps()
    given = "ZA_DB_CONTEXT_KEY: ${{ secrets.ZA_DB_CONTEXT_KEY }}"
    assert [n for n, s in steps.items() if given in s] == ["Check the database context key",
                                                           "Apply approved database migrations",
                                                           "Check that the installation's keys are provisioned"]
    assert "HAS_DB_CONTEXT_KEY: ${{ secrets.ZA_DB_CONTEXT_KEY != '' }}" in steps["Validate deployment configuration"]
    code = "\n".join(line for line in deploy.splitlines() if not line.lstrip().startswith("#"))
    assert "--operator" not in code  # which would create one
    assert "secrets.ZA_KEY" not in code and "ZA_DEMO_MODE=1" not in code


def test_the_settings_template_names_the_environment_and_the_documentation_every_setting():
    template = (REPO / "backend/.env.example").read_text(encoding="utf-8").splitlines()
    assert "ZA_ENVIRONMENT=development" in template  # for a local machine; it has no default
    assert not [line for line in template if line.startswith(("ZA_KEY_PROVIDER=", "ZA_DB_CONTEXT_KEY="))]
    for doc, names in (("docs/ci-cd.md", ("ZA_ENVIRONMENT", "ZA_KEY_PROVIDER", "ZA_DB_CONTEXT_KEY", *COMMANDS)),
                       ("README.md", ("ZA_ENVIRONMENT", "ZA_KEY_PROVIDER", *COMMANDS))):
        said = (REPO / doc).read_text(encoding="utf-8")
        assert not [n for n in names if n not in said], doc
