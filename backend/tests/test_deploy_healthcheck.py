"""The post-deployment check's demo-mode verification (.github/scripts/deploy_healthcheck.py; docs/ci-cd.md).

Demo mode counts as off only when the running API says so (/api/health "demo_mode" exactly false) and its demo account
list is unavailable (404). The 404 alone proves nothing: the API refuses the list outside development and test whatever
ZA_DEMO_MODE says, so a staging or production API with ZA_DEMO_MODE=1 used to pass. The script is loaded from its file
and driven through a fake transport, then against this API itself.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "deploy_healthcheck.py"
API = "https://deploy-check.invalid/api"
HEALTHY = {"status": "ok", "cell_id": "uk-south-cell-a", "dictionary_version": "test",
           "components": {"application": {"state": "healthy"}}}


@pytest.fixture
def demo_check(monkeypatch):
    """Runs the script's backend checks over the given transport; returns the demo-mode check's result."""
    spec = importlib.util.spec_from_file_location("deploy_healthcheck_under_test", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def run(http):
        monkeypatch.setattr(script, "http", http)
        script.results.clear()
        script.backend_checks(API)
        [result] = [r for r in script.results if r["check"] == "demo mode disabled"]
        return result
    return run


def _transport(health, demo_status):
    def http(method, url, headers=None, timeout=15.0):
        if url == f"{API}/health":
            body = health if isinstance(health, bytes) else json.dumps(health).encode()
            return 200, {"Content-Type": "application/json"}, body
        if url == f"{API}/auth/demo-accounts":
            return demo_status, {}, b'{"detail":"Not Found"}' if demo_status == 404 else b'{"accounts":[]}'
        return 404, {}, b""
    return http


@pytest.mark.parametrize("health, demo_status, passes", [
    pytest.param({**HEALTHY, "demo_mode": False}, 404, True, id="off-and-no-list"),
    pytest.param({**HEALTHY, "demo_mode": True}, 404, False, id="on-though-the-list-is-404"),
    pytest.param(HEALTHY, 404, False, id="not-reported"),
    pytest.param({**HEALTHY, "demo_mode": None}, 404, False, id="null"),
    pytest.param({**HEALTHY, "demo_mode": "false"}, 404, False, id="string-not-boolean"),
    pytest.param({**HEALTHY, "demo_mode": 0}, 404, False, id="zero-not-boolean"),
    pytest.param(b"<html>maintenance</html>", 404, False, id="unreadable"),
    pytest.param([HEALTHY], 404, False, id="not-an-object"),
    pytest.param({**HEALTHY, "demo_mode": False}, 200, False, id="the-list-answers"),
    pytest.param({**HEALTHY, "demo_mode": False}, 500, False, id="the-list-errors"),
])
def test_demo_mode_counts_as_off_only_on_an_explicit_false_and_no_list(demo_check, health, demo_status, passes):
    result = demo_check(_transport(health, demo_status))
    assert result["ok"] is passes, result["detail"]


def test_the_check_against_this_api(demo_check, client, monkeypatch):
    from app import auth

    def via_app(method, url, headers=None, timeout=15.0):
        assert url.startswith(API), url
        r = client.request(method, "/api" + url[len(API):], headers=headers or {})
        return r.status_code, dict(r.headers), r.content

    assert demo_check(via_app)["ok"] is False  # this test run: demo mode on, test environment, the list answers

    # A deployed environment with ZA_DEMO_MODE=1: the list is refused, so the old 404-only check passed it. Not now.
    monkeypatch.setenv("ZA_ENVIRONMENT", "production")
    assert client.get("/api/auth/demo-accounts").status_code == 404
    result = demo_check(via_app)
    assert result["ok"] is False and "demo_mode=True" in result["detail"], result["detail"]

    monkeypatch.setattr(auth, "DEMO_MODE", False)  # demo mode really off
    result = demo_check(via_app)
    assert result["ok"] is True, result["detail"]


# ------------------------------------------------------------------------------------------------ the whole check
# 28 December 2026: the database check read GET /watermark, which has needed a sign-in since the permission review. The
# script never sends one, so it failed against every healthy API and no deployment could have been verified.
@pytest.fixture
def script(monkeypatch):
    spec = importlib.util.spec_from_file_location("deploy_healthcheck_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.results.clear()
    return module


def test_every_backend_check_passes_against_an_api_configured_as_a_deployed_one(client, script, monkeypatch):
    from app import auth, security
    from app.db import IS_POSTGRES

    def via_app(method, url, headers=None, timeout=15.0):
        r = client.request(method, "/api" + url[len(API):], headers=headers or {})
        return r.status_code, dict(r.headers), r.content
    monkeypatch.setattr(script, "http", via_app)
    script.backend_checks(API)
    assert {r["check"] for r in script.results if not r["ok"]} == {  # what this test run really has switched on
        "auth boundary: dev identity header disabled", "demo mode disabled"}, script.results
    script.results.clear()
    monkeypatch.setattr(security, "DEV_HEADER", False)
    monkeypatch.setattr(auth, "DEMO_MODE", False)
    assert script.wait_for_health(API, 1, 0)
    script.backend_checks(API)
    assert len(script.results) == 8 and all(r["ok"] for r in script.results), script.results
    script.results.clear()
    monkeypatch.setenv("ZA_ENVIRONMENT", "production")  # local key files are no key storage there (ZA-SEC-001 §14)
    script.backend_checks(API)
    # Nor is a database that the server records as `test`, as a PostgreSQL test database is, a production one.
    assert [r["check"] for r in script.results if not r["ok"]] == [
        *(["database connectivity"] if IS_POSTGRES else []), "evidence storage"], script.results


@pytest.mark.parametrize("name, check", [("postgresql", "database connectivity"), ("evidence_storage", "evidence storage")])
@pytest.mark.parametrize("answer, status, passes", [
    ({"state": "healthy"}, 200, True), ({"state": "healthy"}, 503, False), ({"state": "unavailable"}, 200, False),
    ({}, 200, False), (None, 200, False), ("healthy", 200, False), ("absent", 200, False)])
def test_a_component_passes_only_when_the_api_says_healthy(script, monkeypatch, name, check, answer, status, passes):
    components = {} if answer == "absent" else {name: answer}
    monkeypatch.setattr(script, "http", lambda *a, **k: (status, {}, json.dumps({"components": components}).encode()))
    script.backend_checks(API)
    assert [r["ok"] for r in script.results if r["check"] == check] == [passes]


@pytest.mark.parametrize("body", [b"[]", b'{"components": []}', b'{"components": null}', b"<html>", b""])
def test_an_answer_that_is_no_health_report_fails_every_component(script, monkeypatch, body):
    monkeypatch.setattr(script, "http", lambda *a, **k: (200, {}, body))
    script.backend_checks(API)
    assert not [r for r in script.results if r["check"] in ("database connectivity", "evidence storage") and r["ok"]]
