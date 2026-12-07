"""ZA-BE02-ZA1, Option A: an organisation cannot become ACTIVE with no active Organisation Admin.

Authority: project-lead authorisation (4 December 2026), under the SA5 Backend Implementation Approval (Vijay Kumar,
3 December 2026), BE-01 zero-admin protection and BE-02 account lifecycle. Reactivating an organisation is refused with
409 while it has no admin assignment in force held by an ACTIVE account. The refusal writes nothing: no status change,
no audit record (no new audit action is defined). Recovery: appoint an admin while suspended, or reactivate a former
admin's account first. Option B is not implemented: a suspended organisation may still lose its last admin.

Race safety (PostgreSQL): a reactivation takes the organisation's admin lock that every admin removal takes, and both
read the organisation again under it. Two orders are pinned: a reactivation that waits behind the last admin's
deactivation is refused, and a deactivation that waits behind a reactivation finds an ACTIVE organisation and is refused.
"""
from __future__ import annotations

import secrets
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from test_account_lifecycle import (_SESSIONS, LAST_ADMIN, _addr, _audit, _deactivate, _login, _org,  # noqa: F401
                                    _owner_assignments, _reactivate, _revoke, _session, _status, _wait_until_blocked,
                                    pg)  # (pg: fixture)
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
NO_ACTIVE_ADMIN = ("An organisation cannot be reactivated without an active Organisation Admin; appoint one or "
                   "reactivate a former admin first")


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module and signed in (not test_account_lifecycle's: its address is fixed)."""
    from app.accounts import bootstrap_accounts
    from app.auth import generate_password
    from app.db import AdminSession
    email, pw = f"root.{TAG}@reactivation-guard.example", generate_password()
    with AdminSession() as db:
        bootstrap_accounts(db, {"ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": email, "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": pw})
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"id": r.json()["actor"]["actor_id"], "headers": {"Authorization": f"Bearer {r.json()['token']}"}}


def _set_status(c, root, tenant_id: str, status: str):
    reason = "Contract paused" if status == "SUSPENDED" else "Contract resumed"
    return c.post(f"/api/platform/organisations/{tenant_id}/status", headers=root["headers"],
                  json={"status": status, "reason": reason})


def _org_status(tenant_id: str) -> str:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.get(Tenant, tenant_id).status


def _transitions(tenant_id: str) -> list[tuple[str, str]]:
    return [(prior, new) for _, _, prior, new, _ in _audit("organisation.status_changed", tenant_id)]


def _suspended_without_an_admin(client, root) -> tuple[str, str]:
    """A suspended organisation whose only admin's account was then deactivated (allowed: Option B is not in force)."""
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    assert _set_status(client, root, t, "SUSPENDED").status_code == 200
    r = _deactivate(client, root["headers"], a)
    assert r.status_code == 200, r.text
    return t, a


def _refused(r) -> None:
    assert (r.status_code, r.json()["detail"]) == (409, NO_ACTIVE_ADMIN), r.text


# ------------------------------------------------------------------------------------------- refusal (both engines)
def test_reactivation_without_an_active_admin_is_refused_and_writes_nothing(client, root):
    t, a = _suspended_without_an_admin(client, root)
    before = db_fingerprint()
    for _ in range(2):  # a repeated attempt is refused the same way
        _refused(_set_status(client, root, t, "ACTIVE"))
    assert db_fingerprint() == before  # no status change, no organisation.status_changed record, no other write
    assert (_org_status(t), _status(a)) == ("SUSPENDED", "DEACTIVATED")
    assert [x.status for x in _owner_assignments(a)] == ["ACTIVE"]  # the admin assignment is untouched
    assert _transitions(t) == [("ACTIVE", "SUSPENDED")]


def test_reactivation_is_refused_after_the_last_admin_role_was_revoked_while_suspended(client, root):
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    assert _set_status(client, root, t, "SUSPENDED").status_code == 200
    _SESSIONS[root["id"]] = _session(root["id"], stepped_up=True)  # BE-01 needs a step-up (app/step_up.py)
    _revoke(root["id"], t, a)  # BE-01 service: allowed while the organisation is suspended
    before = db_fingerprint()
    _refused(_set_status(client, root, t, "ACTIVE"))
    assert db_fingerprint() == before
    assert (_org_status(t), _status(a)) == ("SUSPENDED", "ACTIVE")
    assert [x.status for x in _owner_assignments(a)] == ["REVOKED"]


def test_an_organisation_that_never_had_an_admin_is_suspended_but_not_reactivated(client, root):
    from app.db import AdminSession
    from app.models import Tenant
    tid = f"tenant-za1-{TAG}"
    with AdminSession() as db:
        db.add(Tenant(tenant_id=tid, legal_name="Reactivation Guard Probe Ltd", contracting_region="UK", status="ACTIVE"))
        db.commit()
    r = _set_status(client, root, tid, "ACTIVE")  # the existing answer comes first
    assert (r.status_code, r.json()["detail"]) == (409, "Organisation is already ACTIVE"), r.text
    assert _set_status(client, root, "no-such-organisation", "ACTIVE").status_code == 404
    assert _set_status(client, root, tid, "SUSPENDED").status_code == 200  # suspension needs no admin
    before = db_fingerprint()
    _refused(_set_status(client, root, tid, "ACTIVE"))
    assert db_fingerprint() == before
    assert _org_status(tid) == "SUSPENDED"


# ------------------------------------------------------------------------------------------ recovery (both engines)
def test_appointing_an_admin_while_suspended_allows_reactivation(client, root):
    t, _ = _suspended_without_an_admin(client, root)
    _refused(_set_status(client, root, t, "ACTIVE"))
    email = _addr()
    ap = client.post(f"/api/platform/organisations/{t}/admins", headers=root["headers"],
                     json={"display_name": "Replacement Admin", "email": email})
    assert ap.status_code == 201, ap.text
    new = next(x for x in ap.json()["admins"] if x["email"] == email)
    r = _set_status(client, root, t, "ACTIVE")
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE"), r.text
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
    assert _login(client, {"email": email, "pw": ap.json()["initial_admin_password"]}).status_code == 200
    # The active-organisation rule holds again: the replacement is now the last active admin.
    r = _deactivate(client, root["headers"], new["actor_id"])
    assert (r.status_code, r.json()["detail"]) == (409, LAST_ADMIN), r.text


def test_reactivating_the_former_admin_allows_reactivation(client, root):
    t, a = _suspended_without_an_admin(client, root)
    _refused(_set_status(client, root, t, "ACTIVE"))
    assert _reactivate(client, root["headers"], a).status_code == 200
    r = _set_status(client, root, t, "ACTIVE")
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE"), r.text
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
    r = _deactivate(client, root["headers"], a)
    assert (r.status_code, r.json()["detail"]) == (409, LAST_ADMIN), r.text
    assert (_org_status(t), _status(a)) == ("ACTIVE", "ACTIVE")


# ------------------------------------------------------------------------------- concurrency (PostgreSQL, both orders)
def _race(client, hold_target: str, holder, waiter, monkeypatch) -> dict:
    """Run `holder` until it reaches `hold_target` (inside its transaction, under the organisation lock), start `waiter`,
    prove the waiter is blocked by the holder's backend, then let both finish. Returns both responses."""
    from app.main import app
    from app.routers import platform as plat
    held, release, state = threading.Event(), threading.Event(), {}
    real = getattr(plat, hold_target)

    def hold(db, *args, **kw):
        if not held.is_set() and (hold_target != "audit" or kw.get("action") == "organisation.status_changed"):
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return real(db, *args, **kw)
    monkeypatch.setattr(plat, hold_target, hold)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    th = threading.Thread(target=lambda: out.__setitem__("holder", holder(c)), daemon=True)
    tw = threading.Thread(target=lambda: out.__setitem__("waiter", waiter(c)), daemon=True)
    try:
        th.start()
        assert held.wait(60)
        tw.start()
        out["blocked_by_holder"] = len(_wait_until_blocked(state["pid"], tw.is_alive)) == 1
    finally:
        release.set()
        th.join(60)
        tw.join(60)
    return out


def test_a_reactivation_waiting_behind_the_last_admins_deactivation_is_refused(client, root, monkeypatch, pg):
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    assert _set_status(client, root, t, "SUSPENDED").status_code == 200
    # The deactivation holds the lock just before it writes the account status; the reactivation must wait for it.
    out = _race(client, "set_account_status", lambda c: _deactivate(c, root["headers"], a),
                lambda c: _set_status(c, root, t, "ACTIVE"), monkeypatch)
    assert out["blocked_by_holder"]
    assert out["holder"].status_code == 200, out["holder"].text
    _refused(out["waiter"])
    assert (_org_status(t), _status(a)) == ("SUSPENDED", "DEACTIVATED")
    assert _transitions(t) == [("ACTIVE", "SUSPENDED")]


def test_a_deactivation_waiting_behind_a_reactivation_keeps_the_last_admin(client, root, monkeypatch, pg):
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    assert _set_status(client, root, t, "SUSPENDED").status_code == 200
    # The reactivation holds the lock after its admin check, just before its audit record; the deactivation read the
    # organisation as SUSPENDED before waiting and must see it ACTIVE once it holds the lock.
    out = _race(client, "audit", lambda c: _set_status(c, root, t, "ACTIVE"),
                lambda c: _deactivate(c, root["headers"], a), monkeypatch)
    assert out["blocked_by_holder"]
    assert (out["holder"].status_code, out["holder"].json()["status"]) == (200, "ACTIVE"), out["holder"].text
    assert (out["waiter"].status_code, out["waiter"].json()["detail"]) == (409, LAST_ADMIN), out["waiter"].text
    assert (_org_status(t), _status(a)) == ("ACTIVE", "ACTIVE")
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
