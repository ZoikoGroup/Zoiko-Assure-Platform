#!/usr/bin/env python3
"""Refuses a production deployment that nobody would have to approve.

The manual approval of a production deployment is a setting of the `production` environment on GitHub, outside this
repository (docs/ci-cd.md, "GitHub settings to configure"). When the environment does not exist, GitHub creates it without
any rule as soon as a workflow names it, and on some plans a private repository cannot have required reviewers at all: the
deployment would then run straight after staging, with nothing to say so. This reads the settings before the production job
and stops unless they hold what docs/ci-cd.md asks for: a required reviewer, no approval of one's own deployment, and
deployments from `main` only. It changes nothing, and what it cannot read counts as missing.

GITHUB_REPOSITORY and GITHUB_API_URL come from the runner; GITHUB_TOKEN needs `actions: read`. Tested by
backend/tests/test_production_gate.py."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BRANCHES = ["main"]


def http(path: str) -> tuple[int, object]:
    """The API's answer: its status and what it holds, or None when that is not JSON."""
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    req = urllib.request.Request(base + path, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError):  # no answer
        return 0, None
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def problems(repository: str, environment: str, get=http) -> list[str]:
    path = f"/repos/{repository}/environments/{urllib.parse.quote(environment, safe='')}"
    status, env = get(path)
    if status == 404:
        return [f"the environment '{environment}' does not exist, or this workflow may not read it"]
    if status != 200 or not isinstance(env, dict):
        return [f"the settings of the environment '{environment}' could not be read (HTTP {status or 'no answer'})"]
    found = []
    rules = env.get("protection_rules")
    reviews = [r for r in (rules if isinstance(rules, list) else [])
               if isinstance(r, dict) and r.get("type") == "required_reviewers" and r.get("reviewers")]
    if not reviews:
        found.append("no required reviewer: nobody would have to approve the deployment (a private repository can have "
                     "required reviewers only on some GitHub plans)")
    elif not all(r.get("prevent_self_review") is True for r in reviews):
        found.append("the person who starts a deployment may approve it: 'Prevent self-review' is off")
    policy = env.get("deployment_branch_policy")
    names = None
    if isinstance(policy, dict) and policy.get("custom_branch_policies") is True:
        status, listed = get(path + "/deployment-branch-policies?per_page=100")
        entries = listed.get("branch_policies") if status == 200 and isinstance(listed, dict) else None
        if isinstance(entries, list):
            names = [e.get("name") if isinstance(e, dict) and e.get("type", "branch") == "branch" else "a tag" for e in entries]
    if names != BRANCHES:
        found.append(f"deployments are not limited to the branch {BRANCHES[0]}")
    return found


def main() -> int:
    repository, environment = os.environ.get("GITHUB_REPOSITORY", ""), "production"
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not os.environ.get("GITHUB_TOKEN"):
        found = ["GITHUB_REPOSITORY and GITHUB_TOKEN are required"]
    else:
        found = problems(repository, environment)
    for p in found:
        print(f"::error title=Production approval::{p}")
    if found:
        print("Nothing is deployed to production until its approval is set up: docs/ci-cd.md, GitHub settings to configure.")
        return 1
    print("Production needs the approval of a required reviewer who did not start the deployment, and takes main only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
