"""Which environment an installation is, and that it never starts on a guess (app/environment.py, app/main.py).

ZA_ENVIRONMENT is exactly development, test, staging or production. Missing or anything else, the API refuses to start,
as it does in staging and production without a managed key provider. The start-up cases start the real API, its start-up
checks included, in a process of its own on an empty SQLite database."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from app import environment

BACKEND = Path(__file__).resolve().parents[1]
APP, LOCAL = "https://app.assure.example", "http://localhost:5173"
# A complete deployed configuration but for its environment name and key provider, so only those decide.
CONFIGURED = {"ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_WEBAUTHN_ORIGINS": APP, "ZA_CORS": APP}
SUPPORTED, UNKNOWN = "stand-in", "somewhere-managed-7f3a"  # no real provider is chosen (ZA-ADR-001 OPEN-01)
MISSING = [None, "", "  "]
MALFORMED = ["Production", "PRODUCTION", "production ", " staging", "Development", " development", "TEST", "test\t",
             "prod", "prodution", "stage", "dev", "local", "uat", "development,test", "production\n", "0"]
START = """
import sys
from app import environment
environment.MANAGED_PROVIDERS = frozenset(sys.argv[1:])
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as api:  # start-up runs here, before anything is served
    print("SERVING", api.get("/api/health").status_code)
    ask = lambda o: api.get("/api/no-such-route", headers={"Origin": o}).headers.get("access-control-allow-origin")
    print("ALLOWS", [o for o in ("%s", "%s") if ask(o) == o])
""" % (APP, LOCAL)


def _run(*args: str, folder: str | None = None, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
    env.update(ZA_ALLOW_SQLITE="1", ZA_SKIP_DOTENV="1", ZA_DATA_DIR=folder or tempfile.mkdtemp(),
               PYTHONDONTWRITEBYTECODE="1", **extra)
    return subprocess.run([sys.executable, *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)


def _start(*supported: str, folder: str | None = None, **extra):
    return _run("-c", START, *supported, folder=folder, **extra)


def _refused(r, why: str) -> None:
    assert r.returncode != 0 and "SERVING" not in r.stdout, r.stdout
    assert why in r.stderr.strip().splitlines()[-1], r.stderr[-600:]


# ------------------------------------------------------------------------------------------------ the name
@pytest.mark.parametrize("name, is_deployed", [("development", False), ("test", False), ("staging", True), ("production", True)])
def test_the_four_environments(name, is_deployed):
    assert environment.problem({"ZA_ENVIRONMENT": name}) is None
    assert environment.deployed({"ZA_ENVIRONMENT": name}) is is_deployed


@pytest.mark.parametrize("name", MISSING + MALFORMED)
def test_anything_else_is_no_environment_and_relaxes_nothing(name):
    env = {} if name is None else {"ZA_ENVIRONMENT": name}
    found = environment.problem(env)
    assert found.startswith("ZA_ENVIRONMENT is not " + ("set" if name in MISSING else "an environment this build knows"))
    assert environment.deployed(env)  # the rules of a deployed environment, not those of a local machine
    for provider in ("", "file", SUPPORTED, UNKNOWN):  # and no key storage, whatever is named for it
        assert environment.provider_problem({**env, "ZA_KEY_PROVIDER": provider}) == found


def test_a_refused_name_is_not_repeated():
    """It may be anything, a password pasted into the wrong setting included."""
    assert "hunter2" not in environment.problem({"ZA_ENVIRONMENT": "hunter2"})


# ------------------------------------------------------------------------------------------------ start-up
@pytest.mark.parametrize("name", ["development", "test"])
def test_a_local_machine_starts_with_local_key_files(name):
    r = _start(ZA_ENVIRONMENT=name)
    assert r.returncode == 0 and "SERVING 200" in r.stdout and f"ALLOWS ['{LOCAL}']" in r.stdout, r.stderr[-600:]


@pytest.mark.parametrize("name", [None, "", "Production", "developmnt"])
def test_the_api_does_not_start_without_an_environment(name):
    """Whatever else is configured: neither the local defaults nor a complete deployed configuration stands in for it."""
    named = {} if name is None else {"ZA_ENVIRONMENT": name}
    for rest in ({}, {**CONFIGURED, "ZA_KEY_PROVIDER": SUPPORTED}):
        _refused(_start(SUPPORTED, **named, **rest), "Refusing to start: ZA_ENVIRONMENT is not ")


@pytest.mark.parametrize("name", ["staging", "production"])
def test_a_deployed_environment_does_not_start_without_a_managed_provider(name, tmp_path):
    for provider, why in (({}, "ZA_KEY_PROVIDER is not set"), ({"ZA_KEY_PROVIDER": "file"}, "names local key files"),
                          ({"ZA_KEY_PROVIDER": UNKNOWN}, "a key provider this build does not have")):
        r = _start(folder=str(tmp_path), ZA_ENVIRONMENT=name, **CONFIGURED, **provider)
        _refused(r, "Refusing to start: key storage: ")
        _refused(r, why)
        assert UNKNOWN not in r.stderr and str(tmp_path) not in r.stderr.strip().splitlines()[-1]
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == []  # no key, no database


def test_an_unknown_provider_is_refused_on_a_local_machine_too():
    _refused(_start(ZA_ENVIRONMENT="development", ZA_KEY_PROVIDER=UNKNOWN), "a key provider this build does not have")


@pytest.mark.parametrize("name", ["staging", "production"])
def test_a_deployed_environment_starts_with_a_supported_provider_and_makes_no_key(name, tmp_path):
    """With one this build knew. There is none yet, so `file` in its place is refused here as well."""
    r = _start(SUPPORTED, folder=str(tmp_path), ZA_ENVIRONMENT=name, ZA_KEY_PROVIDER=SUPPORTED, **CONFIGURED)
    assert r.returncode == 0 and "SERVING 200" in r.stdout and f"ALLOWS ['{APP}']" in r.stdout, r.stderr[-600:]
    assert list((tmp_path / "keys").iterdir()) == []
    _refused(_start(SUPPORTED, ZA_ENVIRONMENT=name, ZA_KEY_PROVIDER="file", **CONFIGURED), "names local key files")


def test_no_managed_provider_is_supported_yet():
    """Adding one is a decision (ZA-ADR-001 OPEN-01) and needs its operations in app/engines/keys.py first."""
    assert environment.MANAGED_PROVIDERS == frozenset()


# ------------------------------------------------------------------------------------------------ the deployment's check
@pytest.mark.parametrize("env", [{}, {"ZA_ENVIRONMENT": "Production"}, {"ZA_ENVIRONMENT": "staging"},
                                 {"ZA_ENVIRONMENT": "production", "ZA_KEY_PROVIDER": "file"},
                                 {"ZA_ENVIRONMENT": "production", "ZA_KEY_PROVIDER": UNKNOWN}])
def test_the_deployment_refuses_what_the_api_refuses_in_the_same_words(env, monkeypatch, capsys):
    for name in ("ZA_ENVIRONMENT", "ZA_KEY_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert environment.main() == 1
    assert capsys.readouterr().out.strip() == environment.provider_problem()


def test_the_check_runs_from_the_release_without_a_database_or_a_file(tmp_path):
    refused = _run("-m", "app.environment", folder=str(tmp_path / "none"), ZA_ENVIRONMENT="production")
    assert (refused.returncode, refused.stderr) == (1, "") and refused.stdout.startswith("ZA_KEY_PROVIDER is not set")
    ok = _run("-m", "app.environment", folder=str(tmp_path / "none"), ZA_ENVIRONMENT="development")
    assert (ok.returncode, ok.stdout.strip()) == (0, "ZA_ENVIRONMENT accepted: development; keys: file")
    assert not (tmp_path / "none").exists()
