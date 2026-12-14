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

from test_account_lifecycle import (_SESSIONS, LAST_ADMIN, _addr, _audit, _login, _org,  # noqa: F401
                                    _owner_assignments, _revoke, _session_of, _status, _wait_until_blocked,
                                    pg)  # (pg: fixture)
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
NO_ACTIVE_ADMIN = ("An organisation cannot be reactivated without an active Organisation Admin; appoint one or "
                   "reactivate a former admin first")


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module (not test_account_lifecycle's: its address is fixed) and signed in
    with its password and security key; each platform write carries a WebAuthn confirmation of that action (security
    review D2, tests/platform_helpers.py). Refused requests are fingerprinted after their confirmation was issued."""
    from platform_helpers import super_admin
    return super_admin(client, f"root.{TAG}@reactivation-guard.example")


def _confirmed(c, who, action: str, subject: str, body: dict) -> dict:
    """`who`'s headers with a confirmation of `action` on `subject` for exactly the request body `body`."""
    from platform_helpers import proof
    return {**who["headers"], "X-Step-Up": proof(c, who, action, subject, json=body)}


def _status_body(status: str) -> dict:
    return {"status": status, "reason": "Contract paused" if status == "SUSPENDED" else "Contract resumed"}


DEACTIVATION = {"reason": "Leaver: access ended by HR ticket"}
REACTIVATION = {"reason": "Returned from leave"}


def _set_status(c, root, tenant_id: str, status: str, *, headers: dict | None = None):
    body = _status_body(status)
    return c.post(f"/api/platform/organisations/{tenant_id}/status",
                  headers=headers or _confirmed(c, root, "organisation.status", tenant_id, body), json=body)


def _deactivate(c, who, pid, *, headers: dict | None = None):
    return c.post(f"/api/platform/principals/{pid}/deactivate",
                  headers=headers or _confirmed(c, who, "principal.deactivate", pid, DEACTIVATION), json=DEACTIVATION)


def _reactivate(c, who, pid):
    return c.post(f"/api/platform/principals/{pid}/reactivate",
                  headers=_confirmed(c, who, "principal.reactivate", pid, REACTIVATION), json=REACTIVATION)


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
    r = _deactivate(client, root, a)
    assert r.status_code == 200, r.text
    return t, a


def _refused(r) -> None:
    assert (r.status_code, r.json()["detail"]) == (409, NO_ACTIVE_ADMIN), r.text


# ------------------------------------------------------------------------------------------- refusal (both engines)
def test_reactivation_without_an_active_admin_is_refused_and_writes_nothing(client, root):
    t, a = _suspended_without_an_admin(client, root)
    confirmations = [_confirmed(client, root, "organisation.status", t, _status_body("ACTIVE")) for _ in range(2)]
    before = db_fingerprint()
    for headers in confirmations:  # a repeated attempt is refused the same way
        _refused(_set_status(client, root, t, "ACTIVE", headers=headers))
    assert db_fingerprint() == before  # no status change, no organisation.status_changed record, no other write
    assert (_org_status(t), _status(a)) == ("SUSPENDED", "DEACTIVATED")
    assert [x.status for x in _owner_assignments(a)] == ["ACTIVE"]  # the admin assignment is untouched
    assert _transitions(t) == [("ACTIVE", "SUSPENDED")]


def test_reactivation_is_refused_after_the_last_admin_role_was_revoked_while_suspended(client, root):
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    assert _set_status(client, root, t, "SUSPENDED").status_code == 200
    from platform_helpers import proof
    _SESSIONS[root["id"]] = _session_of(root["headers"])  # BE-01 needs a confirmation of this revocation
    _revoke(root["id"], t, a, proof=proof(client, root, "organisation.revoke_admin", a))  # allowed while suspended
    headers = _confirmed(client, root, "organisation.status", t, _status_body("ACTIVE"))
    before = db_fingerprint()
    _refused(_set_status(client, root, t, "ACTIVE", headers=headers))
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
    headers = _confirmed(client, root, "organisation.status", tid, _status_body("ACTIVE"))
    before = db_fingerprint()
    _refused(_set_status(client, root, tid, "ACTIVE", headers=headers))
    assert db_fingerprint() == before
    assert _org_status(tid) == "SUSPENDED"


# ------------------------------------------------------------------------------------------ recovery (both engines)
def test_appointing_an_admin_while_suspended_allows_reactivation(client, root):
    t, _ = _suspended_without_an_admin(client, root)
    _refused(_set_status(client, root, t, "ACTIVE"))
    from platform_helpers import enrol_admin, post
    email = _addr()
    # No active admin to protect, so the appointment takes effect at once; no password is shown to anyone (D1).
    ap = post(client, root, f"/api/platform/organisations/{t}/admins",
              json={"display_name": "Replacement Admin", "email": email})
    assert ap.status_code == 201, ap.text
    assert "initial_admin_password" not in ap.json() and ap.json()["admin_enrolment"]["email"] == email
    new = next(x for x in ap.json()["admins"] if x["email"] == email)
    r = _set_status(client, root, t, "ACTIVE")
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE"), r.text
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
    assert _login(client, {"email": email, "pw": enrol_admin(client, email)}).status_code == 200
    # The active-organisation rule holds again: the replacement is now the last active admin.
    r = _deactivate(client, root, new["actor_id"])
    assert (r.status_code, r.json()["detail"]) == (409, LAST_ADMIN), r.text


def test_reactivating_the_former_admin_allows_reactivation(client, root):
    t, a = _suspended_without_an_admin(client, root)
    _refused(_set_status(client, root, t, "ACTIVE"))
    assert _reactivate(client, root, a).status_code == 200
    r = _set_status(client, root, t, "ACTIVE")
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE"), r.text
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
    r = _deactivate(client, root, a)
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
    # The deactivation holds the lock just before it writes the account status; the reactivation must wait for it. The
    # reactivation comes from another Super Admin with a confirmation issued beforehand (one Super Admin's writes
    # already queue on its own security key's row, which would hide the organisation lock under test).
    from platform_helpers import second_super_admin
    other = second_super_admin(client)
    hd = _confirmed(client, root, "principal.deactivate", a, DEACTIVATION)
    hw = _confirmed(client, other, "organisation.status", t, _status_body("ACTIVE"))
    out = _race(client, "set_account_status", lambda c: _deactivate(c, root, a, headers=hd),
                lambda c: _set_status(c, other, t, "ACTIVE", headers=hw), monkeypatch)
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
    from platform_helpers import second_super_admin
    other = second_super_admin(client)  # as above: two Super Admins, confirmations issued beforehand
    hs = _confirmed(client, root, "organisation.status", t, _status_body("ACTIVE"))
    hw = _confirmed(client, other, "principal.deactivate", a, DEACTIVATION)
    out = _race(client, "audit", lambda c: _set_status(c, root, t, "ACTIVE", headers=hs),
                lambda c: _deactivate(c, other, a, headers=hw), monkeypatch)
    assert out["blocked_by_holder"]
    assert (out["holder"].status_code, out["holder"].json()["status"]) == (200, "ACTIVE"), out["holder"].text
    assert (out["waiter"].status_code, out["waiter"].json()["detail"]) == (409, LAST_ADMIN), out["waiter"].text
    assert (_org_status(t), _status(a)) == ("ACTIVE", "ACTIVE")
    assert _transitions(t) == [("ACTIVE", "SUSPENDED"), ("SUSPENDED", "ACTIVE")]
