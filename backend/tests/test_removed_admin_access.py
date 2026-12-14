"""SA5 BE-01: what an Organisation Admin keeps after removal, whichever way decision A9 goes.

Removal (POST /platform/organisations/{id}/admins/{actor_id}/revoke) closes the person's TENANT_OWNER assignment and ends
their sessions (tests/test_step_up_webauthn.py). The account itself stays ACTIVE with no role. Whether removal should
also deactivate it, and so whether the person may sign in again at all, is open decision A9 (Security Architecture /
IAM Lead; ZA-IAM-001 §04). Pinned here is only what must hold either way:

- the session the person had is refused at once;
- if they can sign in again, the account holds no role and no permission, and reaches nothing but its own self-service
  operations: every other read and every state-changing route answers 403, each refusal is recorded once as
  authorization.denied, and nothing else is written. Authorization is deny-by-default (ZA-IAM-001 §04: "default role is
  minimum/no access"); this checks it holds for the one way an account loses every role in the product today.

If A9 makes removal end the account, sign-in gives the generic failure and there is nothing left to reach.
"""
from __future__ import annotations

import itertools
import re
import secrets

import pytest

from platform_helpers import organisation, post, super_admin
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3)
DOMAIN = "removed-admin.example"
REVOKE = "/api/platform/organisations/{t}/admins/{a}/revoke"
PROBE = "removed-admin-probe"
_n = itertools.count(1)


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module, signed in with its password and security key; each platform write
    carries a WebAuthn confirmation of that action (security review D2, tests/platform_helpers.py)."""
    return super_admin(client, f"root.{TAG}@{DOMAIN}")


def _addr() -> str:
    return f"admin.{TAG}.{next(_n)}@{DOMAIN}"


def _organisation_with_two_admins(client, root) -> tuple[str, dict]:
    """A new organisation, its first admin, and a second admin (appointed and independently approved, password chosen
    through the enrolment link emailed to them) who can then be removed: (tenant_id, {"id", "email", "pw"})."""
    org = organisation(client, root, admins=2, legal_name=f"Removed Admin Org {TAG} {next(_n)}", email=_addr,
                       entity={"legal_name": "Removed Admin Ltd", "country": "GB"})
    return org["tenant_id"], org["admins"][1]


def _signed_in(client, who: dict) -> dict:
    """A session of `who` with nothing pending (the password was chosen at enrolment, so none is to be changed)."""
    r = client.post("/api/auth/login", json={"email": who["email"], "password": who["pw"]})
    assert r.status_code == 200 and r.json()["must_change_password"] is False, r.text
    return {"id": r.json()["actor"]["actor_id"], "pw": who["pw"],
            "headers": {"Authorization": f"Bearer {r.json()['token']}"}}


def test_a_removed_organisation_admin_reaches_nothing_but_its_own_self_service(client, root):
    from app.main import ROUTERS
    from app.security import operations
    tid, second = _organisation_with_two_admins(client, root)
    admin = _signed_in(client, second)
    assert client.get("/api/org/tenant", headers=admin["headers"]).status_code == 200  # control: an admin reads it
    removed = post(client, root, REVOKE.format(t=tid, a=admin["id"]), json={"reason": "Left the organisation"})
    assert removed.status_code == 200, removed.text
    assert client.get("/api/me", headers=admin["headers"]).status_code == 401  # the session ended with the role

    again = client.post("/api/auth/login", json={"email": second["email"], "password": admin["pw"]})
    if again.status_code != 200:  # A9 made removal end the account: the generic sign-in failure, nothing to reach
        assert again.status_code == 401 and "token" not in again.json(), again.text
        return
    actor = again.json()["actor"]
    assert (actor["roles"], actor["permissions"], actor["role_assignments"]) == ([], [], [])
    headers = {"Authorization": f"Bearer {again.json()['token']}"}

    ops = [o for o in operations(ROUTERS) if o.public is None]
    own = [o for o in ops if o.requirement is not None and o.requirement.self_service and not o.requirement.platform]
    assert {o.path for o in own if o.method == "GET"} >= {"/api/me", "/api/auth/step-up"}
    before, denied_before = db_fingerprint(), denials(admin["id"])
    wrong, refused = [], 0
    for o in ops:
        if o in own:
            continue
        r = client.request(o.method, re.sub(r"\{[^}]+\}", PROBE, o.path), headers=headers,
                           json=None if o.method == "GET" else {})
        refused += 1
        if r.status_code != 403:
            wrong.append(f"{o.method} {o.path} -> {r.status_code}")
    assert not wrong, f"a removed admin reached routes it must not: {wrong[:20]}"
    assert refused >= 120, refused
    assert db_fingerprint() == before, "refused requests by the removed admin changed the database"
    assert denials(admin["id"]) - denied_before == refused, "every refusal is recorded once, as authorization.denied"
    for o in own:
        if o.method == "GET" and "{" not in o.path:
            r = client.get(o.path, headers=headers)
            assert r.status_code == 200, (o.path, r.status_code, r.text)
    me = client.get("/api/me", headers=headers).json()
    assert me["actor_id"] == admin["id"] and me["roles"] == [] and me["permissions"] == []
