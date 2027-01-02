"""ZA_CORS (app/cors.py; CTO directive ZA-CTO-RESP-2026-12-22, R4): what the API refuses to start with, and what a browser
is told, and that the deployment checks the same rules first. The answers are real HTTP responses: of an app with only the CORS layer and a few routes, of this process's own
API, and of the API started in another process as production. No database is involved in any refusal or preflight."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient

from app import cors

BACKEND = Path(__file__).resolve().parents[1]
APP, ADMIN = "https://app.assure.example", "https://admin.assure.example:8443"
DEPLOYED = {"ZA_ENVIRONMENT": "production"}
METHODS, HEADERS = "access-control-request-method", "access-control-request-headers"


def cors_headers(r) -> dict:
    return {k: v for k, v in r.headers.items() if k.startswith("access-control-")}


def vary(r) -> set[str]:
    return {v.strip().lower() for v in r.headers.get("vary", "").split(",")}


@pytest.fixture(scope="module")
def browser():
    app = FastAPI()

    @app.get("/read")
    def read():
        return {"ok": True}

    @app.get("/varies")
    def varies(response: Response):
        response.headers["Vary"] = "Accept"
        return {}

    @app.get("/refused")
    def refused():
        raise HTTPException(403, "no")

    @app.post("/write")
    def write():
        return {"ok": True}
    cors.install(app, {**DEPLOYED, "ZA_CORS": f"{APP}, {ADMIN}"})
    return TestClient(app)


# ------------------------------------------------------------------------------------------------ the configuration
@pytest.mark.parametrize("value,origins", [
    (APP, (APP,)), (f"{APP},{ADMIN}", (APP, ADMIN)), (f" {APP} , {ADMIN} ", (APP, ADMIN)), (f"{APP},{APP}", (APP,)),
    ("https://10.0.0.5:8443", ("https://10.0.0.5:8443",)), ("https://[2001:db8::1]", ("https://[2001:db8::1]",)),
])
def test_exact_https_origins_are_accepted(value, origins):
    assert cors.allowed_origins({**DEPLOYED, "ZA_CORS": value}) == origins


@pytest.mark.parametrize("entry,why", [
    ("*", "wildcard"), ("https://*.assure.example", "wildcard"), ("https://*", "wildcard"),
    ("null", "'null'"), ("NULL", "'null'"), ("", "is empty"), ("  ", "is empty"),
    ("app.assure.example", "not an origin"), ("https://", "not an origin"), ("https:app.assure.example", "not an origin"),
    ("https://app.assure.example/", "not an origin"), ("https://app.assure.example/login", "not an origin"),
    ("https://app.assure.example?", "not an origin"), ("https://app.assure.example#x", "not an origin"),
    ("https://App.Assure.Example", "not an origin"), ("HTTPS://app.assure.example", "not an origin"),
    ("https://app.assure.example:", "not an origin"), ("https://app.assure.example:0", "not an origin"),
    ("https://app.assure.example:08443", "not an origin"), ("https://app.assure.example:99999", "not an origin"),
    ("https://app.assure.example:port", "not an origin"), ("https://app assure.example", "not an origin"),
    ("https://app.assure.example\n", "not an origin"), ("https://app.assure.example\t.evil.example", "not an origin"),
    ("https://app..example", "not an origin"), ("https://-app.example", "not an origin"),
    ("https://1.2.3", "not an origin"), ("https://[::1", "not an origin"), ("https://b\u00fccher.example", "not an origin"),
    ("ftp://app.assure.example", "not an origin"), ("javascript://app.assure.example", "not an origin"),
    ("https://app.assure.example;https://b.example", "not an origin"),
    ("https://app.assure.example:443", "default port"),
    ("http://app.assure.example", "uses http"), ("http://localhost:5173", "uses http"),
    ("http://127.0.0.1:5173", "uses http"), ("http://localhost.evil.example", "uses http"),
])
def test_anything_else_is_refused_wherever_it_stands_in_the_list(entry, why):
    for value, position in ((entry, 1), (f"{APP},{entry}", 2), (f"{entry},{APP}", 1)):
        with pytest.raises(RuntimeError, match="Refusing to start: ZA_CORS: ") as e:
            cors.allowed_origins({**DEPLOYED, "ZA_CORS": value})
        assert f"entry {position} " in str(e.value) and why in str(e.value) and str(e.value).count("entry ") == 1, value


def test_a_refusal_names_every_bad_entry_but_repeats_none():
    with pytest.raises(RuntimeError) as e:
        cors.allowed_origins({**DEPLOYED, "ZA_CORS": f"https://ops:hunter2@app.assure.example,{APP},*"})
    assert "entry 1 " in str(e.value) and "entry 3 " in str(e.value) and "entry 2 " not in str(e.value)
    assert "hunter2" not in str(e.value) and "ops" not in str(e.value)


@pytest.mark.parametrize("stage", ["production", "staging", "Production ", "prod", "anything", "", " development"])
def test_a_deployed_environment_has_no_default_and_no_http(stage):
    with pytest.raises(RuntimeError, match="ZA_CORS is required"):
        cors.allowed_origins({"ZA_ENVIRONMENT": stage})
    for origin in ("http://localhost:5173", "http://app.localhost:5173"):
        with pytest.raises(RuntimeError, match="uses http"):
            cors.allowed_origins({"ZA_ENVIRONMENT": stage, "ZA_CORS": origin})


@pytest.mark.parametrize("env", [{"ZA_ENVIRONMENT": "development"}, {"ZA_ENVIRONMENT": "test"}])
def test_local_development_keeps_http_localhost_and_nothing_wider(env):
    assert cors.allowed_origins(env) == ("http://localhost:5173",)  # the default, as before
    both = "http://localhost:5173,http://localhost:5174,http://app.localhost:5173"
    assert cors.allowed_origins({**env, "ZA_CORS": both}) == tuple(both.split(","))
    for entry in ("*", "null", "", "http://app.assure.example", "http://192.168.1.10:5173", "http://localhost:5173/"):
        with pytest.raises(RuntimeError):
            cors.allowed_origins({**env, "ZA_CORS": entry})


# ----------------------------------------------------------------------------------------------- what a browser is told
@pytest.mark.parametrize("origin", [APP, ADMIN])
def test_each_configured_origin_is_answered_as_itself_with_credentials(browser, origin):
    for r in (browser.get("/read", headers={"Origin": origin}), browser.get("/refused", headers={"Origin": origin}),
              browser.get("/read", headers={"Origin": origin, "Cookie": "a=1"}), browser.post("/write", headers={"Origin": origin})):
        assert cors_headers(r) == {"access-control-allow-origin": origin, "access-control-allow-credentials": "true"}
        assert "origin" in vary(r)


UNAPPROVED = ["https://evil.example", "null", "*", "", "http://app.assure.example", "https://app.assure.example:8443",
              "https://admin.assure.example", "https://admin.assure.example:8444", "https://assure.example",
              "https://x.app.assure.example", "https://app.assure.example.evil.example", "https://App.assure.example",
              "https://app.assure.example/", f"{APP}, {ADMIN}", f"{APP},{ADMIN}"]


@pytest.mark.parametrize("origin", UNAPPROVED)
def test_an_unapproved_origin_is_told_nothing(browser, origin):
    for r in (browser.get("/read", headers={"Origin": origin}), browser.get("/refused", headers={"Origin": origin}),
              browser.get("/read", headers={"Origin": origin, "Cookie": "a=1"}), browser.post("/write", headers={"Origin": origin})):
        assert cors_headers(r) == {} and "origin" in vary(r), origin


@pytest.mark.parametrize("origin", UNAPPROVED)
def test_an_unapproved_preflight_approves_nothing(browser, origin):
    r = browser.options("/write", headers={"Origin": origin, METHODS: "POST", HEADERS: "authorization"})
    assert r.status_code == 400 and cors_headers(r) == {} and "origin" in vary(r)


@pytest.mark.parametrize("origin", [APP, ADMIN])
def test_an_approved_preflight_names_the_configured_methods_and_headers(browser, origin):
    r = browser.options("/write", headers={"Origin": origin, METHODS: "POST", HEADERS: "authorization, content-type, x-step-up"})
    assert r.status_code == 200 and "origin" in vary(r)
    h = cors_headers(r)
    assert h["access-control-allow-origin"] == origin and h["access-control-allow-credentials"] == "true"
    assert h["access-control-allow-methods"] == "GET, POST, PUT, PATCH"
    assert {"authorization", "content-type", "idempotency-key", "if-match", "x-step-up"} <= {
        v.strip().lower() for v in h["access-control-allow-headers"].split(",")}
    assert "*" not in "".join(h.values())


@pytest.mark.parametrize("ask", [{METHODS: "DELETE"}, {METHODS: "TRACE"}, {METHODS: "POST", HEADERS: "x-actor-id"},
                                 {METHODS: "POST", HEADERS: "authorization, x-anything"}])
def test_an_approved_origin_gets_no_other_method_or_header(browser, ask):
    r = browser.options("/write", headers={"Origin": APP, **ask})
    assert r.status_code == 400 and cors_headers(r) == {}


def test_every_answer_varies_by_origin(browser):
    r = browser.get("/read")                 # no Origin: not a cross-origin request
    assert cors_headers(r) == {} and vary(r) == {"origin"}
    for origin in (None, APP, "https://evil.example"):  # a route's own Vary is kept
        assert vary(browser.get("/varies", headers={"Origin": origin} if origin else {})) == {"accept", "origin"}


# ------------------------------------------------------------------------------------------------------- the API itself
def test_the_configured_methods_and_headers_are_the_ones_the_routes_use():
    from app.main import app
    from app.security import STEP_UP_HEADER
    methods, headers = set(), {STEP_UP_HEADER.lower()}
    for path in app.openapi()["paths"].values():
        for method, operation in path.items():
            methods.add(method.upper())
            headers |= {p["name"].lower() for p in operation.get("parameters", []) if p["in"] == "header"}
    assert methods == set(cors.ALLOWED_METHODS)
    assert headers | {"content-type"} == {h.lower() for h in cors.ALLOWED_HEADERS} | {"x-actor-id"}


def test_this_api_answers_the_local_frontend_only(client):
    ok = client.get("/api/packages", headers={"Origin": "http://localhost:5173"})  # refused, yet readable by the page
    assert ok.status_code == 401 and cors_headers(ok)["access-control-allow-origin"] == "http://localhost:5173"
    for origin in ("https://evil.example", "null", "http://localhost:5174", "http://127.0.0.1:5173"):
        r = client.get("/api/packages", headers={"Origin": origin})
        assert r.status_code == 401 and cors_headers(r) == {}, origin
    # CORS stays outside the upload cap: its 413 is readable by the page (app/main.py, middleware order).
    big = client.post("/api/packages/verify-upload", headers={"Origin": "http://localhost:5173", "Content-Length": str(10**12)},
                      content=b"x")
    assert big.status_code == 413 and cors_headers(big)["access-control-allow-origin"] == "http://localhost:5173"


def _python(args: list[str], **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
    env.update(ZA_ALLOW_SQLITE="1", ZA_SKIP_DOTENV="1", ZA_DATA_DIR=tempfile.mkdtemp(), PYTHONDONTWRITEBYTECODE="1", **extra)
    return subprocess.run([sys.executable, *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)


def _start(code: str, **extra):
    return _python(["-c", code], **extra)


PRODUCTION = {"ZA_ENVIRONMENT": "production", "ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_WEBAUTHN_ORIGINS": APP}


@pytest.mark.parametrize("extra,message", [
    ({**PRODUCTION}, "ZA_CORS is required"), ({**PRODUCTION, "ZA_CORS": ""}, "entry 1 is empty"),
    ({**PRODUCTION, "ZA_CORS": "*"}, "entry 1 is a wildcard"), ({**PRODUCTION, "ZA_CORS": f"{APP},null"}, "entry 2 is 'null'"),
    ({**PRODUCTION, "ZA_CORS": "http://app.assure.example"}, "entry 1 uses http"),
    ({"ZA_ENVIRONMENT": "development", "ZA_CORS": "*"}, "entry 1 is a wildcard"),
])
def test_the_api_does_not_start_on_a_refused_configuration(extra, message):
    r = _start("import app.main; print('STARTED')", **extra)
    assert r.returncode != 0 and "STARTED" not in r.stdout
    assert "RuntimeError: Refusing to start: ZA_CORS" in r.stderr and message in r.stderr, r.stderr[-500:]
    # The deployment's command, in the same environment, refuses it in the same words.
    check = _python(["-m", "app.cors", "--frontend-url", APP], **extra)
    assert check.returncode == 1 and check.stdout.strip() == r.stderr.strip().splitlines()[-1].removeprefix("RuntimeError: ")


def test_the_api_started_as_production_answers_its_configured_origins_only():
    r = _start("""
import json
from fastapi.testclient import TestClient
from app.main import app
c, out = TestClient(app), {}
for o in %r:
    a = c.options("/api/auth/login", headers={"Origin": o, "Access-Control-Request-Method": "POST",
                                              "Access-Control-Request-Headers": "content-type"})
    b = c.get("/api/no-such-route", headers={"Origin": o})
    out[o] = [[x.status_code, x.headers.get("access-control-allow-origin"), x.headers.get("access-control-allow-credentials")]
              for x in (a, b)]
print("RESULT" + json.dumps(out))
""" % ([APP, ADMIN, "https://evil.example", "null", "http://localhost:5173"],), **PRODUCTION, ZA_CORS=f"{APP},{ADMIN}")
    assert r.returncode == 0, r.stderr[-800:]
    out = json.loads(r.stdout.split("RESULT")[1])
    for origin in (APP, ADMIN):
        assert out.pop(origin) == [[200, origin, "true"], [404, origin, "true"]]
    assert len(out) == 3 and all(v == [[400, None, None], [404, None, None]] for v in out.values()), out


# ------------------------------------------------------------------------------- the deployment's check (deploy-environment.yml)
BAD = ["*", "https://*.assure.example", "null", "", " ", f"{APP},", f",{APP}", f"{APP},,{ADMIN}", f"{APP},null", f"{APP},*",
       "app.assure.example", f"{APP}/", f"{APP}:443", "https://App.assure.example", f"{APP};{ADMIN}", f"{APP} {ADMIN}",
       "http://app.assure.example", f"{APP},http://localhost:5173", f"{APP},ftp://files.assure.example", f"{APP}\n"]
GOOD = [APP, f"{APP},{ADMIN}", f"{ADMIN}, {APP}", f" {APP} ", f"{APP},{APP}", f"https://[2001:db8::1],{APP}"]


def _deployment(monkeypatch, capsys, value: str | None, frontend: str = APP, stage: str = "production") -> tuple[int, str]:
    monkeypatch.setenv("ZA_ENVIRONMENT", stage)
    monkeypatch.delenv("ZA_CORS", raising=False)
    if value is not None:
        monkeypatch.setenv("ZA_CORS", value)
    code = cors.main(["--frontend-url", frontend])
    return code, capsys.readouterr().out.strip()


@pytest.mark.parametrize("stage", ["staging", "production"])
@pytest.mark.parametrize("value", [None, *BAD])
def test_what_the_api_refuses_the_deployment_refuses_in_the_same_words(monkeypatch, capsys, value, stage):
    code, said = _deployment(monkeypatch, capsys, value, stage=stage)
    with pytest.raises(RuntimeError) as e:
        cors.install(FastAPI())  # what app/main.py calls, in the same environment
    assert code == 1 and said == str(e.value)


@pytest.mark.parametrize("stage", ["staging", "production"])
@pytest.mark.parametrize("value", GOOD)
def test_what_the_api_accepts_the_deployment_accepts(monkeypatch, capsys, value, stage):
    code, said = _deployment(monkeypatch, capsys, value, stage=stage)
    cors.install(FastAPI())
    assert code == 0 and said == "ZA_CORS accepted: " + ", ".join(cors.allowed_origins())


@pytest.mark.parametrize("frontend", ["https://www.assure.example", "http://app.assure.example", f"{APP}:8443", f"{APP}/", "",
                                      "https://admin.assure.example", "assure.example"])
def test_the_frontend_itself_must_be_listed_exactly(monkeypatch, capsys, frontend):
    code, said = _deployment(monkeypatch, capsys, f"{APP},{ADMIN}", frontend)
    assert (code, said) == (1, "ZA_CORS must list ZA_FRONTEND_URL, the frontend's origin, exactly")


def test_the_deployment_command_accepts_a_valid_production_configuration_and_needs_the_frontend():
    ok = _python(["-m", "app.cors", "--frontend-url", APP], ZA_ENVIRONMENT="production", ZA_CORS=f"{APP},{ADMIN}")
    assert (ok.returncode, ok.stdout.strip()) == (0, f"ZA_CORS accepted: {APP}, {ADMIN}"), ok.stderr[-500:]
    assert _python(["-m", "app.cors"], ZA_ENVIRONMENT="production", ZA_CORS=APP).returncode == 2


def test_the_deploy_workflow_runs_the_check_before_it_changes_anything():
    deploy = (BACKEND.parent / ".github/workflows/deploy-environment.yml").read_text(encoding="utf-8")
    steps = {part.split("\n", 1)[0]: part for part in deploy.split("\n      - name: ")[1:]}
    names = list(steps)
    at = names.index("Validate CORS origins")
    assert names.index("Prepare migration tool from the release bundle") < at < min(
        names.index(n) for n in ("Back up the database before migrating", "Apply approved database migrations",
                                 "Deploy backend", "Deploy frontend"))
    step = steps["Validate CORS origins"]
    assert '"$RUNNER_TEMP/migrate-venv/bin/python" -m app.cors --frontend-url "$ZA_FRONTEND_URL"' in step and "exit 1" in step
    assert "working-directory: ${{ runner.temp }}/backend-release/backend" in step  # the release being deployed
    assert "continue-on-error" not in step and "\n        if:" not in step
    assert all(f"      {v}\n" in deploy for v in ("ZA_CORS: ${{ vars.ZA_CORS }}", "ZA_ENVIRONMENT: ${{ inputs.environment }}"))
    assert "$ZA_CORS" not in deploy.replace('[ -n "$ZA_CORS" ]', "")  # no second set of rules in shell
