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
