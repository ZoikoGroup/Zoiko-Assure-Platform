"""No production deployment without an approval that is really set up (.github/scripts/production_gate.py; production
readiness, 28 December 2026). The approval is a setting on GitHub: a missing environment is created without any rule, so the
deployment would have run straight after staging."""
from __future__ import annotations

import importlib.util
import io
import re
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / ".github"
REVIEWERS = {"type": "required_reviewers", "prevent_self_review": True,
             "reviewers": [{"type": "User", "reviewer": {"login": "a-reviewer"}}]}
CUSTOM = {"protected_branches": False, "custom_branch_policies": True}
MAIN = {"branch_policies": [{"name": "main", "type": "branch"}]}
READY = {"protection_rules": [{"type": "wait_timer", "wait_timer": 30}, REVIEWERS, {"type": "branch_policy"}],
         "deployment_branch_policy": CUSTOM}


@pytest.fixture
def gate():
    spec = importlib.util.spec_from_file_location("production_gate_under_test", ROOT / "scripts" / "production_gate.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def answers(env, policies=(200, MAIN)):
    asked = []

    def get(path):
        asked.append(path)
        return policies if path.endswith("/deployment-branch-policies?per_page=100") else env
    get.asked = asked
    return get


def test_the_documented_settings_pass(gate):
    get = answers((200, READY))
    assert gate.problems("o/r", "production", get) == []
    assert get.asked == ["/repos/o/r/environments/production",
                         "/repos/o/r/environments/production/deployment-branch-policies?per_page=100"]


@pytest.mark.parametrize("env, policies, why", [
    pytest.param((404, None), None, ["does not exist"], id="no-environment"),
    pytest.param((403, None), None, ["could not be read (HTTP 403)"], id="not-allowed"),
    pytest.param((0, None), None, ["could not be read (HTTP no answer)"], id="no-answer"),
    pytest.param((200, None), None, ["could not be read"], id="not-json"),
    pytest.param((200, [READY]), None, ["could not be read"], id="not-an-object"),
    pytest.param((200, {}), None, ["no required reviewer", "limited to the branch"], id="created-without-rules"),
    pytest.param((200, {**READY, "protection_rules": None}), None, ["no required reviewer"], id="rules-null"),
    pytest.param((200, {**READY, "protection_rules": [{"type": "wait_timer"}]}), None, ["no required reviewer"], id="only-a-timer"),
    pytest.param((200, {**READY, "protection_rules": [{**REVIEWERS, "reviewers": []}]}), None, ["no required reviewer"],
                 id="nobody-named"),
    pytest.param((200, {**READY, "protection_rules": [{**REVIEWERS, "prevent_self_review": False}]}), None, ["may approve it"],
                 id="self-review"),
    pytest.param((200, {**READY, "protection_rules": [{k: v for k, v in REVIEWERS.items() if k != "prevent_self_review"}]}),
                 None, ["may approve it"], id="self-review-not-reported"),
    pytest.param((200, {**READY, "deployment_branch_policy": None}), None, ["limited to the branch"], id="any-branch"),
    pytest.param((200, {**READY, "deployment_branch_policy": {"protected_branches": True, "custom_branch_policies": False}}),
                 None, ["limited to the branch"], id="every-protected-branch"),
    pytest.param((200, READY), (200, {"branch_policies": [{"name": "main"}, {"name": "release/*"}]}), ["limited to the branch"],
                 id="another-branch-too"),
    pytest.param((200, READY), (200, {"branch_policies": [{"name": "main", "type": "tag"}]}), ["limited to the branch"],
                 id="a-tag-called-main"),
    pytest.param((200, READY), (200, {"branch_policies": []}), ["limited to the branch"], id="no-branch"),
    pytest.param((200, READY), (500, None), ["limited to the branch"], id="branches-unreadable"),
])
def test_anything_less_is_refused(gate, env, policies, why):
    found = gate.problems("o/r", "production", answers(env, policies or (200, MAIN)))
    assert len(found) == len(why) and all(w in f for w, f in zip(why, found)), found


def test_the_command(gate, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "token-of-this-run")
    seen = []

    def urlopen(req, timeout):
        seen.append((req.full_url, req.get_header("Authorization"), req.get_method()))
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(gate.urllib.request, "urlopen", urlopen)
    assert gate.main() == 1
    assert seen == [("https://api.github.com/repos/o/r/environments/production", "Bearer token-of-this-run", "GET")]
    said = capsys.readouterr().out
    assert "::error title=Production approval::" in said and "token-of-this-run" not in said
    monkeypatch.setattr(gate, "problems", lambda *a: [])
    assert gate.main() == 0 and "approval of a required reviewer" in capsys.readouterr().out
    for name, value in (("GITHUB_TOKEN", ""), ("GITHUB_REPOSITORY", "")):
        with monkeypatch.context() as m:
            m.setenv(name, value)
            assert gate.main() == 1


def test_production_waits_for_the_gate():
    workflow = (ROOT / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    jobs = dict(re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)+)", workflow.split("\njobs:\n")[1], re.M))
    assert "production_gate.py" in jobs["production-approval"]
    assert "needs: [verify-ci, staging, production-approval]" in jobs["production"]
    for job in ("production-approval", "production"):  # neither runs, nor goes on, when something before it failed
        assert not re.search(r"^    if:|continue-on-error", jobs[job], re.M)
    assert "environment:" in (ROOT / "workflows" / "deploy-environment.yml").read_text(encoding="utf-8")
