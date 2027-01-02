"""SA5 BE-01 deployment hardening (TASK-SA5-BE01-F6): the WebAuthn relying-party and step-up window configuration.

app/webauthn_config.py reads ZA_WEBAUTHN_RP_ID, ZA_WEBAUTHN_ORIGINS, ZA_WEBAUTHN_RP_NAME and ZA_STEP_UP_MAX_AGE_SECONDS
as app/step_up.py and app/security.py always have, and refuses, at start-up (app/main.py) and before a deployment
(deploy-environment.yml), a configuration no browser can use or a deployed environment left on development defaults.
These tests pin both halves: the derivation is unchanged (checked against the code it replaced), and each refusal
names the variable. Nothing here approves the step-up policy itself; see docs/ci-cd.md.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.environment import deployed
from app.webauthn_config import problems, relying_party, step_up_max_age_seconds

BACKEND = Path(__file__).resolve().parent.parent
REPO = BACKEND.parent
VARS = ("ZA_WEBAUTHN_RP_ID", "ZA_WEBAUTHN_ORIGINS", "ZA_WEBAUTHN_RP_NAME", "ZA_STEP_UP_MAX_AGE_SECONDS")
PRODUCTION = {"ZA_ENVIRONMENT": "production", "ZA_WEBAUTHN_RP_ID": "assure.example",
              "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example"}
LOCAL = {"ZA_ENVIRONMENT": "development"}


def _before(env):
    """app/step_up.py relying_party() as it was before this change, verbatim but for `env` in place of os.environ."""
    origins = [o.strip().rstrip("/") for o in (env.get("ZA_WEBAUTHN_ORIGINS")
                                               or env.get("ZA_CORS", "http://localhost:5173")).split(",")
               if o.strip()]
    rp_id = env.get("ZA_WEBAUTHN_RP_ID") or (urlsplit(origins[0]).hostname if origins else None) or "localhost"
    return rp_id, env.get("ZA_WEBAUTHN_RP_NAME", "Zoiko Assure"), origins


# ------------------------------------------------------------------------------------------- unchanged derivation
@pytest.mark.parametrize("env", [
    {}, {"ZA_CORS": "http://localhost:5173,http://localhost:5174"}, {"ZA_CORS": "*"}, {"ZA_CORS": ""}, {"ZA_CORS": " , "},
    {"ZA_CORS": "https://App.Assure.Example/,https://b.example"}, {"ZA_WEBAUTHN_ORIGINS": "", "ZA_CORS": "https://x.example"},
    {"ZA_WEBAUTHN_ORIGINS": "https://a.example/ , https://b.example//"}, {"ZA_WEBAUTHN_RP_ID": ""},
    {"ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_CORS": "http://localhost:5173"}, {"ZA_WEBAUTHN_RP_NAME": ""},
    {"ZA_WEBAUTHN_RP_NAME": "Zoiko Assure (staging)"}, {"ZA_CORS": "localhost:5173"}, PRODUCTION,
])
def test_the_relying_party_is_derived_exactly_as_before(env):
    assert relying_party(env) == _before(env)


def test_step_up_still_reads_the_process_environment_on_every_ceremony(monkeypatch):
    from app.step_up import relying_party as used
    monkeypatch.setenv("ZA_WEBAUTHN_RP_ID", "assure.example")
    monkeypatch.setenv("ZA_WEBAUTHN_ORIGINS", "https://app.assure.example")
    monkeypatch.setenv("ZA_WEBAUTHN_RP_NAME", "Assure test")
    assert used() == ("assure.example", "Assure test", ["https://app.assure.example"])
    monkeypatch.setenv("ZA_WEBAUTHN_ORIGINS", "https://other.assure.example")
    assert used()[2] == ["https://other.assure.example"]


# -------------------------------------------------------------------------------------------------- step-up window
@pytest.mark.parametrize("raw, seconds", [(None, 300), ("300", 300), ("1", 1), (" 900 ", 900), ("+60", 60), ("1_000", 1000)])
def test_the_step_up_window_accepts_what_it_always_accepted(raw, seconds):
    assert step_up_max_age_seconds({} if raw is None else {"ZA_STEP_UP_MAX_AGE_SECONDS": raw}) == seconds


@pytest.mark.parametrize("raw", ["", " ", "abc", "1.5", "5m", "0", "-5", "-0"])
def test_the_step_up_window_refuses_anything_but_a_positive_whole_number(raw):
    env = {"ZA_STEP_UP_MAX_AGE_SECONDS": raw}
    with pytest.raises(ValueError, match="ZA_STEP_UP_MAX_AGE_SECONDS must be a whole number of seconds, 1 or more"):
        step_up_max_age_seconds(env)
    assert any(p.startswith("ZA_STEP_UP_MAX_AGE_SECONDS") and repr(raw) in p for p in problems(env))


def test_the_api_reads_its_window_through_the_checked_reader():
    from app import security
    assert security.STEP_UP_MAX_AGE_SECONDS == step_up_max_age_seconds() == 300


# ------------------------------------------------------------------------------------- development (unchanged)
@pytest.mark.parametrize("env", [LOCAL, {**LOCAL, "ZA_CORS": "http://localhost:5173,http://localhost:5174"},
                                 {**LOCAL, "ZA_CORS": "*"}, {"ZA_ENVIRONMENT": "test"},
                                 {"ZA_ENVIRONMENT": "test", "ZA_CORS": "*"},
                                 {"ZA_ENVIRONMENT": "test", "ZA_CORS": "http://127.0.0.1:5173"}])
def test_development_defaults_are_accepted_as_before(env):
    assert problems(env) == []


@pytest.mark.parametrize("stage, is_deployed", [(None, True), ("", True), ("development", False), ("test", False),
                                                (" TEST ", True), ("production", True), ("staging", True),
                                                ("Production", True), ("uat", True), ("dev", True)])
def test_only_development_and_test_keep_the_development_defaults(stage, is_deployed):
    assert deployed({} if stage is None else {"ZA_ENVIRONMENT": stage}) is is_deployed


# ------------------------------------------------------------------------------------------------------- RP ID
@pytest.mark.parametrize("rp_id", ["   ", " assure.example", "https://assure.example", "assure.example:443",
                                   "assure.example/x", "Assure.Example", "192.0.2.10", "[::1]", "::1", "assure..example",
                                   "-assure.example", "assure.example.", "*.assure.example", "assure_example.com"])
def test_the_rp_id_must_be_a_lower_case_domain_name(rp_id):
    found = problems({"ZA_WEBAUTHN_RP_ID": rp_id, "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example"})
    assert len(found) == 1 and found[0].startswith("ZA_WEBAUTHN_RP_ID"), found


@pytest.mark.parametrize("rp_id, origins", [
    ("assure.example", "https://assure.example"),
    ("assure.example", "https://app.assure.example,https://a.b.assure.example:8443"),
    ("assure.example", "https://app.assure.example/"),
    ("localhost", "http://localhost:5173,http://localhost:5174"),
    ("localhost", "http://app.localhost:3000"),
    ("xn--bcher-kva.example", "https://app.xn--bcher-kva.example"),
])
def test_consistent_relying_parties_are_accepted(rp_id, origins):
    assert problems({**LOCAL, "ZA_WEBAUTHN_RP_ID": rp_id, "ZA_WEBAUTHN_ORIGINS": origins}) == []


# ----------------------------------------------------------------------------------------------------- origins
@pytest.mark.parametrize("origin, why", [
    ("app.assure.example", "is not an origin"), ("https://app.assure.example/path", "is not an origin"),
    ("https://app.assure.example?x=1", "is not an origin"), ("https://app.assure.example#f", "is not an origin"),
    ("https://user@app.assure.example", "is not an origin"), ("ftp://app.assure.example", "is not an origin"),
    ("*", "is not an origin"), ("https://*.assure.example", "is not an origin"),
    ("https://app.assure.example:abc", "is not an origin"), ("https://App.Assure.Example", "lower case"),
    ("https://app.assure.example:443", "default port"), ("http://app.assure.example", "uses http"),
    ("https://app.other.example", "cannot use the RP ID"), ("https://notassure.example", "cannot use the RP ID"),
    ("https://assure.example.evil.test", "cannot use the RP ID"), ("http://localhost:5173", "cannot use the RP ID"),
])
def test_each_accepted_origin_must_be_an_origin_that_can_use_the_rp_id(origin, why):
    found = problems({"ZA_WEBAUTHN_RP_ID": "assure.example",
                      "ZA_WEBAUTHN_ORIGINS": f"https://app.assure.example,{origin}"})
    assert len(found) == 1 and found[0].startswith("ZA_WEBAUTHN_ORIGINS") and why in found[0], found


def test_an_origin_list_with_no_origin_is_refused():
    assert problems({**LOCAL, "ZA_WEBAUTHN_ORIGINS": " , "}) == ["ZA_WEBAUTHN_ORIGINS lists no origin"]


def test_an_rp_id_with_origins_from_za_cors_needs_one_that_can_use_it():
    refused = problems({**LOCAL, "ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_CORS": "http://localhost:5173"})
    assert len(refused) == 1 and refused[0].startswith("no ZA_CORS origin can use ZA_WEBAUTHN_RP_ID 'assure.example'")
    assert problems({**LOCAL, "ZA_WEBAUTHN_RP_ID": "assure.example",
                     "ZA_CORS": "http://localhost:5173,https://app.assure.example"}) == []


@pytest.mark.parametrize("name, ok", [(None, True), ("Zoiko Assure (staging)", True), ("", False), ("   ", False)])
def test_an_rp_name_that_is_set_is_not_blank(name, ok):
    env = LOCAL if name is None else {**LOCAL, "ZA_WEBAUTHN_RP_NAME": name}
    assert (problems(env) == []) is ok
    if not ok:
        assert problems(env)[0].startswith("ZA_WEBAUTHN_RP_NAME is blank")


# ---------------------------------------------------------------------------------------- deployed environments
@pytest.mark.parametrize("stage", ["production", "staging", "Production", " uat "])
def test_a_deployed_environment_must_name_its_relying_party(stage):
    for env in ({"ZA_ENVIRONMENT": stage}, {"ZA_ENVIRONMENT": stage, "ZA_CORS": "https://app.assure.example"}):
        found = problems(env)
        assert [p.split(" ")[0] for p in found] == ["ZA_WEBAUTHN_RP_ID", "ZA_WEBAUTHN_ORIGINS"], found
        assert all("is required when ZA_ENVIRONMENT is" in p for p in found)
    only_rp = problems({"ZA_ENVIRONMENT": stage, "ZA_WEBAUTHN_RP_ID": "Assure.Example"})
    assert [p.split(" ")[0] for p in only_rp] == ["ZA_WEBAUTHN_ORIGINS", "ZA_WEBAUTHN_RP_ID"], only_rp  # still checked


def test_a_deployed_environment_refuses_development_values():
    found = problems({**PRODUCTION, "ZA_WEBAUTHN_RP_ID": "localhost", "ZA_WEBAUTHN_ORIGINS": "http://localhost:5173"})
    assert found == ["ZA_WEBAUTHN_RP_ID is 'localhost', a development value, in deployed environment 'production'"]
    found = problems({**PRODUCTION, "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example,http://localhost:5173"})
    assert len(found) == 1 and "cannot use the RP ID" in found[0]


def test_a_complete_production_configuration_is_accepted():
    assert problems(PRODUCTION) == []
    assert problems({**PRODUCTION, "ZA_WEBAUTHN_RP_NAME": "Zoiko Assure", "ZA_STEP_UP_MAX_AGE_SECONDS": "300",
                     "ZA_WEBAUTHN_ORIGINS": "https://app.assure.example,https://admin.assure.example"}) == []


# ------------------------------------------------------------------------------- the real start-up and deploy paths
def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
    env.update(ZA_ALLOW_SQLITE="1", ZA_SKIP_DOTENV="1", ZA_DATA_DIR=tempfile.mkdtemp(), PYTHONDONTWRITEBYTECODE="1",
               **extra)
    return env


def _run(args, **extra):
    return subprocess.run([sys.executable, *args], cwd=BACKEND, env=_clean_env(**extra), capture_output=True, text=True,
                          timeout=120)


def test_the_api_refuses_to_start_on_a_refused_configuration():
    for extra, message in (({**LOCAL, "ZA_WEBAUTHN_RP_ID": "https://assure.example"},
                            "Refusing to start: WebAuthn step-up configuration: ZA_WEBAUTHN_RP_ID must be"),
                           ({"ZA_ENVIRONMENT": "production"}, "ZA_WEBAUTHN_RP_ID is required when ZA_ENVIRONMENT"),
                           ({**LOCAL, "ZA_STEP_UP_MAX_AGE_SECONDS": "abc"}, "ZA_STEP_UP_MAX_AGE_SECONDS must be a whole number")):
        r = _run(["-c", "import app.main"], **extra)
        assert r.returncode != 0 and message in r.stderr, (extra, r.stderr[-500:])
    for extra in (LOCAL, {**PRODUCTION, "ZA_CORS": "https://app.assure.example"}):  # required there (app/cors.py)
        ok = _run(["-c", "import app.main"], **extra)
        assert ok.returncode == 0, (extra, ok.stderr[-500:])


def test_the_deployment_check_command():
    ok = _run(["-m", "app.webauthn_config", "--frontend-url", "https://app.assure.example/"], **PRODUCTION)
    assert ok.returncode == 0 and "WebAuthn configuration accepted for ZA_ENVIRONMENT=production" in ok.stdout, ok
    missing = _run(["-m", "app.webauthn_config", "--frontend-url", "https://www.assure.example"], **PRODUCTION)
    assert missing.returncode == 1 and missing.stdout.startswith(
        "ZA_WEBAUTHN_ORIGINS must list the frontend origin 'https://www.assure.example'"), missing
    refused = _run(["-m", "app.webauthn_config"], ZA_ENVIRONMENT="staging", ZA_STEP_UP_MAX_AGE_SECONDS="0")
    assert refused.returncode == 1 and len(refused.stdout.strip().splitlines()) == 3, refused.stdout


def test_the_deploy_workflow_and_the_documentation_cover_every_variable():
    # Read as text (PyYAML is not a backend dependency): the step's own block, between its name and the next step.
    deploy = (REPO / ".github/workflows/deploy-environment.yml").read_text(encoding="utf-8").replace("\r\n", "\n")
    at = {n: deploy.index(f"      - name: {n}\n") for n in ("Validate WebAuthn step-up configuration",
                                                          "Back up the database before migrating",
                                                          "Apply approved database migrations")}
    assert list(at.values()) == sorted(at.values())  # validated before the backup and the migrations
    block = deploy[at["Validate WebAuthn step-up configuration"]:at["Back up the database before migrating"]]
    assert "id: webauthn\n" in block
    assert all(f"          {v}: ${{{{ vars.{v} }}}}\n" in block for v in VARS)
    assert "-m app.webauthn_config --frontend-url \"$ZA_FRONTEND_URL\"" in block
    assert "WEBAUTHN: ${{ steps.webauthn.outcome }}" in deploy  # in the deployment record
    for doc in (REPO / "docs/ci-cd.md", BACKEND / ".env.example"):
        text = doc.read_text(encoding="utf-8")
        assert all(v in text for v in VARS), doc
