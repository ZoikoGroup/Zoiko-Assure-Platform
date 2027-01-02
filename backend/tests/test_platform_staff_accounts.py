"""SA5 BE-02 for Zoiko platform staff accounts, and the organisation suspension / sign-in race.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026) item 2 "BE-02 - Account Lifecycle", with
SA1 section 6 BE-02: "POST /platform/principals/{id}/deactivate and /reactivate (staff and Organisation Admins)";
"Deactivated accounts are refused at sign-in and in get_ctx; sessions are revoked at once"; permission
manage_organisations; audit account.deactivated, account.reactivated. Migration 0021 lets the runtime role update a
tenant-less org_actor row only inside the signed ``platform_account_status`` capability. Every Super Admin write here
carries a WebAuthn confirmation of that one action on that one account, for its exact body, from a Super Admin whose
sign-in was itself confirmed with a key (security review D2, migration 0020; tests/platform_helpers.py).

Pinned choices where SA1 is silent, so that a decision changes a test, not hidden behaviour: a Super Admin never changes
its own account's status (so one always remains active), but may deactivate another Super Admin; only sign-in
accounts (people) are reachable, a tenant-less service or agent answers 404; the staff route answers the account, not
an organisation; a staff record is audited with no organisation (tenant_id NULL) and names the acting session.
"""
from __future__ import annotations

import secrets
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from conftest import add_principal
from platform_helpers import organisation, proof, super_admin
from test_account_lifecycle import (SIGN_IN_FAILED, _audit, _live, _login, _member, _status, _token,
                                    _wait_until_blocked)
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3)
DOMAIN = "staff-accounts.example"
REASON = "Leaver: access ended by HR ticket"
SELF = "A principal cannot deactivate or reactivate its own account."
_n = iter(range(10_000))


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _super_admin(client, **kw) -> dict:
    """A Super Admin of its own, signed in with its password and a security key (tests/platform_helpers.py):
    {"id", "email", "pw", "key", "headers"}. `confirm=False`: the sign-in not yet confirmed with the key."""
    return super_admin(client, f"root.{next(_n)}.{TAG}@{DOMAIN}", **kw)


@pytest.fixture(scope="module")
def root(client):
    return _super_admin(client)


def _org(client, root, admins: int = 1) -> dict:
    return organisation(client, root, admins=admins, legal_name=f"Staff Org {TAG} {next(_n)}",
                        email=lambda: f"admin.{next(_n)}.{TAG}@{DOMAIN}")


_ACTION = {"deactivate": "principal.deactivate", "reactivate": "principal.reactivate"}
_REASON = {"deactivate": REASON, "reactivate": "Returned from leave"}


def _confirmed(client, who: dict, verb: str, pid: str, reason: str | None = None) -> dict:
    """`who`'s headers with a WebAuthn confirmation of deactivating or reactivating `pid`, for the body the call below
    sends. Issued ahead of the call: issuing a challenge is a write of its own, so fingerprints are taken after it."""
    body = {"reason": reason if reason is not None else _REASON[verb]}
    return {**who["headers"], "X-Step-Up": proof(client, who, _ACTION[verb], pid, json=body)}


def _call(verb: str, c, who, pid: str, reason: str | None = None, *, headers: dict | None = None):
    """POST /platform/principals/{pid}/<verb> as `who` (a Super Admin dict, confirmed now with its key unless `headers`
    are given: a ready confirmation, or a caller with no key at all)."""
    if headers is None:
        headers = _confirmed(c, who, verb, pid, reason)
    return c.post(f"/api/platform/principals/{pid}/{verb}", headers=headers,
                  json={"reason": reason if reason is not None else _REASON[verb]})


def _deactivate(c, who, pid, reason=None, **kw):
    return _call("deactivate", c, who, pid, reason, **kw)


def _reactivate(c, who, pid, reason=None, **kw):
    return _call("reactivate", c, who, pid, reason, **kw)


def _sid(headers: dict) -> str:
    from app.auth import token_hash
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return db.execute(select(AuthSession.session_id).where(
            AuthSession.token_hash == token_hash(headers["Authorization"][7:]))).scalar_one()


def _last_denials(n: int) -> list[str]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent.new_state).where(AuditEvent.action == "authorization.denied")
                               .order_by(AuditEvent.record_seq.desc()).limit(n)).scalars())


def _staff(roles=("CONTENT_ANALYST",)) -> dict:
    from app.auth import generate_password
    return _member(None, list(roles), password=generate_password())


# =================================================================================================== both engines
def test_a_staff_account_is_deactivated_and_reactivated(client, root):
    staff = _staff()
    t1, _t2 = _token(client, staff), _token(client, staff)
    r = _deactivate(client, root, staff["id"])
    assert r.status_code == 200, r.text
    assert r.json() == {"principal_id": staff["id"], "display_name": "Lifecycle Member", "actor_type": "HUMAN",
                        "tenant_id": None, "status": "DEACTIVATED", "sessions_revoked": 2}
    assert _status(staff["id"]) == "DEACTIVATED" and _live(staff["id"]) == 0
    assert client.get("/api/auth/session", headers=t1).status_code == 401
    failed = _login(client, staff)
    assert (failed.status_code, failed.json()["detail"]) == (401, SIGN_IN_FAILED)  # the generic answer
    assert _audit("auth.login_failed", staff["id"])[-1][4] == "DEACTIVATED"
    [(actor, tenant, prior, new, reason)] = _audit("account.deactivated", staff["id"])
    assert (actor, tenant, prior, new) == (root["id"], None, "ACTIVE", "DEACTIVATED")  # a platform record
    assert reason.startswith(f"{REASON} (2 session(s) revoked); authority ")
    assert reason.endswith(f"; session {_sid(root['headers'])}")
    r = _reactivate(client, root, staff["id"])
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["sessions_revoked"]) == ("ACTIVE", 0)
    assert client.get("/api/auth/session", headers=t1).status_code == 401  # no session comes back
    assert _login(client, staff).status_code == 200
    [(actor, tenant, prior, new, reason)] = _audit("account.reactivated", staff["id"])
    assert (actor, tenant, prior, new) == (root["id"], None, "DEACTIVATED", "ACTIVE")
    assert reason.startswith("Returned from leave; authority ")
    assert reason.endswith(f"; session {_sid(root['headers'])}")


def test_another_super_admin_can_be_deactivated_but_never_ones_own_account(client, root):
    other = _super_admin(client)
    assert client.get("/api/platform/organisations", headers=other["headers"]).status_code == 200
    own = {call: _confirmed(client, root, call.__name__[1:], root["id"]) for call in (_deactivate, _reactivate)}
    before = db_fingerprint()
    for call, headers in own.items():
        r = call(client, root, root["id"], headers=headers)
        assert (r.status_code, r.json()["detail"]) == (403, SELF), call.__name__
    assert db_fingerprint() == before and _status(root["id"]) == "ACTIVE"
    r = _deactivate(client, root, other["id"])
    # Its password sign-in and the key-confirmed session that replaced it: only the second is still live.
    assert r.status_code == 200 and r.json()["sessions_revoked"] == 1, r.text
    assert client.get("/api/platform/organisations", headers=other["headers"]).status_code == 401
    assert _login(client, other).status_code == 401
    assert _reactivate(client, root, other["id"]).status_code == 200
    assert _login(client, other).status_code == 200


def test_refusals_write_nothing(client, root):
    from app.db import AdminSession
    staff = _staff()
    with AdminSession() as db:
        service = add_principal(db, tenant_id=None, actor_type="SERVICE", display_name="Platform service",
                                email=f"svc.{TAG}@{DOMAIN}", roles=[]).actor_id
        db.commit()
    assert _deactivate(client, root, staff["id"]).status_code == 200
    cases = [(call, pid, status, detail, _confirmed(client, root, call.__name__[1:], pid))
             for call, pid, status, detail in ((_deactivate, staff["id"], 409, "Account is already DEACTIVATED"),
                                               (_deactivate, "no-such-principal", 404, "principal not found"),
                                               (_deactivate, service, 404, "principal not found"),  # people only
                                               (_reactivate, service, 404, "principal not found"))]
    invalid = [(body, {**root["headers"], "X-Step-Up": proof(client, root, "principal.reactivate", staff["id"],
                                                             json=body)})
               for body in ({}, {"reason": "  ab "}, {"reason": "x" * 501}, {"reason": REASON, "status": "ACTIVE"})]
    before = db_fingerprint()
    for call, pid, status, detail, headers in cases:
        r = call(client, root, pid, headers=headers)
        assert (r.status_code, r.json()["detail"]) == (status, detail), (call.__name__, pid)
    for body, headers in invalid:
        r = client.post(f"/api/platform/principals/{staff['id']}/reactivate", headers=headers, json=body)
        assert r.status_code == 422, (body, r.text)
    assert db_fingerprint() == before
    assert _reactivate(client, root, staff["id"]).status_code == 200
    again = _confirmed(client, root, "reactivate", staff["id"])
    before = db_fingerprint()
    r = _reactivate(client, root, staff["id"], headers=again)
    assert (r.status_code, r.json()["detail"]) == (409, "Account is already ACTIVE")
    assert db_fingerprint() == before and _status(service) == "ACTIVE"


def test_only_a_confirmed_super_admin_changes_a_staff_account(client, root):
    target, analyst = _staff(), _staff()
    admin = _org(client, root)["admins"][0]
    unchecked = _super_admin(client, confirm=False)  # signed in with its password, the key not used yet
    # Refused by the route guard, each recorded as one authorization.denied: no platform permission, an organisation's
    # account, and a key-confirmed Super Admin who did not confirm this action.
    callers = {"content analyst": _token(client, analyst), "organisation admin": _token(client, admin),
               "super admin without a confirmation of this action": root["headers"]}
    expected = {"content analyst": "MISSING_PERMISSION", "organisation admin": "PLATFORM_FUNCTION",
                "super admin without a confirmation of this action": "STEP_UP_REQUIRED"}
    before = db_fingerprint()
    for who, headers in callers.items():
        n = denials()
        for call in (_deactivate, _reactivate):
            r = call(client, None, target["id"], headers=headers)
            assert r.status_code == 403, (who, r.text)
        assert denials() == n + 2 and _last_denials(2) == [expected[who]] * 2, who
    # A Super Admin whose sign-in is not confirmed with its key reaches nothing but that confirmation (sign-in MFA).
    for call in (_deactivate, _reactivate):
        r = call(client, None, target["id"], headers=unchecked["headers"])
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_REQUIRED"), r.text
    assert db_fingerprint() == before and _status(target["id"]) == "ACTIVE"


# ====================================================================================================== PostgreSQL
def test_the_staff_account_policy_admits_only_the_signed_capability(client, root, pg):
    from sqlalchemy.exc import ProgrammingError
    from app.db import engine
    from conftest import stamp
    staff, org = _staff(), _org(client, root)
    member = _member(org["tenant_id"], ["CONTROL_OWNER"])
    deactivate = "UPDATE org_actor SET status = 'DEACTIVATED' WHERE actor_id = :a"
    cases = [((None,), {"actor": root["id"]}, 0),                                      # platform, no capability
             ((None,), {"actor": root["id"], "flags": ("platform_account_status",)}, 1),  # the API's path
             ((None,), {"flags": ("platform_account_status",)}, 0),                    # no actor named
             ((org["tenant_id"],), {"actor": member["id"], "flags": ("platform_account_status",)}, 0),  # a tenant
             ((None,), {"actor": root["id"], "flags": ("auth",)}, 0)]                  # sign-in lookup: read only
    with engine.connect() as c:
        for args, kw, rows in cases:
            tx = c.begin()
            stamp(c, *args, **kw)
            assert c.execute(text(deactivate), {"a": staff["id"]}).rowcount == rows, (args, kw)
            tx.rollback()
        tx = c.begin()
        stamp(c, None, actor=root["id"], flags=("platform_account_status",))
        with pytest.raises(ProgrammingError, match="row-level security"):  # never moved into an organisation
            c.execute(text("UPDATE org_actor SET tenant_id = :t WHERE actor_id = :a"),
                      {"t": org["tenant_id"], "a": staff["id"]})
        tx.rollback()
        tx = c.begin()
        stamp(c, None, actor=root["id"], flags=("platform_account_status",))
        assert c.execute(text(deactivate), {"a": member["id"]}).rowcount == 0  # an organisation's account: not here
        tx.rollback()
    assert _status(staff["id"]) == _status(member["id"]) == "ACTIVE"


def test_two_super_admins_deactivating_each_other_leave_one_active(client, root, monkeypatch, pg):
    from app.main import app
    from app.routers import platform as plat
    a, b = _super_admin(client), _super_admin(client)
    ha, hb = _confirmed(client, a, "deactivate", b["id"]), _confirmed(client, b, "deactivate", a["id"])
    held, release, state = threading.Event(), threading.Event(), {}
    real = plat.set_account_status

    def hold(db, principal, status, **kw):  # the first holds the platform-accounts lock and its target's row
        if not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return real(db, principal, status, **kw)
    monkeypatch.setattr(plat, "set_account_status", hold)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    ta = threading.Thread(target=lambda: out.__setitem__("a", _deactivate(c, a, b["id"], headers=ha)), daemon=True)
    tb = threading.Thread(target=lambda: out.__setitem__("b", _deactivate(c, b, a["id"], headers=hb)), daemon=True)
    try:
        ta.start()
        assert held.wait(60)
        tb.start()
        assert len(_wait_until_blocked(state["pid"], tb.is_alive)) == 1, "b must queue behind a"
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert out["a"].status_code == 200, out["a"].text
    assert (out["b"].status_code, out["b"].json()["detail"]) == (401, "Session is no longer valid; sign in again")
    assert (_status(a["id"]), _status(b["id"])) == ("ACTIVE", "DEACTIVATED")
    assert _audit("account.deactivated", a["id"]) == []


@pytest.mark.parametrize("first", ["suspension", "sign-in"])
def test_suspension_and_sign_in_serialise_on_the_organisation(client, root, monkeypatch, pg, first):
    """BE-02 organisation suspension: a sign-in either commits before the suspension, whose sweep then revokes the
    session it created, or waits for the suspension and is refused. The sign-in reads the organisation row FOR SHARE
    (app/auth.py tenant_status) and the suspension updates that row before its sweep (routers/platform.py set_status)."""
    from app import auth
    from app.db import AdminSession
    from app.main import app
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    t_login = threading.Thread(target=lambda: out.__setitem__("login", _login(c, b)), daemon=True)
    if first == "suspension":
        with AdminSession() as holder:  # the suspension, between its update of the organisation row and its commit
            holder.execute(text("UPDATE org_tenant SET status = 'SUSPENDED' WHERE tenant_id = :t"),
                           {"t": org["tenant_id"]})
            pid = holder.execute(text("SELECT pg_backend_pid()")).scalar()
            t_login.start()
            try:
                waiting = _wait_until_blocked(pid, t_login.is_alive)
                assert len(waiting) == 1, "the sign-in must wait for the suspension"
                holder.commit()
            finally:
                t_login.join(60)
        assert out["login"].status_code == 403, out["login"].text
        assert out["login"].json()["detail"] == "Sign-in is disabled because this organisation is suspended"
        assert _live(b["id"]) == 0
        return
    held, release, state = threading.Event(), threading.Event(), {}
    real = auth.set_principal

    def hold(db, tenant_id, actor_id, session_id=None, actor_type=None):  # the sign-in holds the organisation row FOR SHARE by now
        if actor_id == b["id"] and not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return real(db, tenant_id, actor_id, session_id, actor_type)
    monkeypatch.setattr(auth, "set_principal", hold)
    body = {"status": "SUSPENDED", "reason": "Contract paused"}
    confirmed = {**root["headers"], "X-Step-Up": proof(client, root, "organisation.status", org["tenant_id"], json=body)}
    t_suspend = threading.Thread(target=lambda: out.__setitem__("suspend", c.post(
        f"/api/platform/organisations/{org['tenant_id']}/status", headers=confirmed, json=body)), daemon=True)
    try:
        t_login.start()
        assert held.wait(60)
        t_suspend.start()
        assert len(_wait_until_blocked(state["pid"], t_suspend.is_alive)) == 1, "the suspension must wait"
    finally:
        release.set()
        t_login.join(60)
        t_suspend.join(60)
    assert out["login"].status_code == 200 and out["suspend"].status_code == 200, (out["login"].text,
                                                                                  out["suspend"].text)
    assert _live(b["id"]) == 0  # the suspension's sweep found the session the sign-in committed
    assert client.get("/api/auth/session", headers={"Authorization": f"Bearer {out['login'].json()['token']}"}
                      ).status_code == 401
    assert "(1 session(s) revoked)" in _audit("organisation.status_changed", org["tenant_id"])[-1][4]

@pytest.mark.parametrize("first", ["step-up", "deactivation"])
def test_a_step_up_and_a_deactivation_of_the_same_account_serialise(client, root, monkeypatch, pg, first):
    """BE-02 for a Super Admin's own staff account, against the session rotation of its key-confirmed sign-in (the
    8 December design note: "step-up rotation must serialise with any future staff deactivation"). A step-up replaces
    its session with a new one (app/step_up.py); a deactivation revokes every session of the account (app/iam.py
    set_account_status). Both lock the account's credential row, as sign-in does, and the step-up reads the account's
    status and its session under that lock: either the step-up commits first and the deactivation's sweep revokes the session it created, or it waits for
    the deactivation and is refused. Either way no session of the deactivated account is left, so none comes back when
    the account is reactivated (set_account_status: "Reactivation restores the status only")."""
    from app import step_up
    from app.main import app
    from app.routers import platform as plat
    b = _super_admin(client, confirm=False)  # a key enrolled; its sign-in is confirmed with it below
    o = client.post("/api/auth/step-up/options", headers=b["headers"])
    assert o.status_code == 200, o.text
    body = {"challenge_id": o.json()["challenge_id"], "credential": b["key"].get(o.json())}
    confirmed = _confirmed(client, root, "deactivate", b["id"])
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    t_step = threading.Thread(target=lambda: out.__setitem__("step", c.post("/api/auth/step-up", headers=b["headers"],
                                                                            json=body)), daemon=True)
    t_deact = threading.Thread(target=lambda: out.__setitem__("deact", _deactivate(c, root, b["id"],
                                                                                   headers=confirmed)), daemon=True)
    held, release, state = threading.Event(), threading.Event(), {}

    def hold(db):
        state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
        held.set()
        assert release.wait(60)
    if first == "step-up":  # held with its new session written, the old one revoked, neither committed
        real_set = step_up.set_principal

        def held_step_up(db, tenant_id, actor_id, session_id=None, actor_type=None):
            if actor_id == b["id"] and not held.is_set():
                hold(db)
            return real_set(db, tenant_id, actor_id, session_id, actor_type)
        monkeypatch.setattr(step_up, "set_principal", held_step_up)
        first_t, second_t = t_step, t_deact
    else:  # held with the account deactivated and its sessions revoked, not committed
        real_status = plat.set_account_status

        def held_deactivation(db, principal, status, **kw):
            n = real_status(db, principal, status, **kw)
            if principal.actor_id == b["id"] and not held.is_set():
                hold(db)
            return n
        monkeypatch.setattr(plat, "set_account_status", held_deactivation)
        first_t, second_t = t_deact, t_step
    try:
        first_t.start()
        assert held.wait(60)
        second_t.start()
        assert len(_wait_until_blocked(state["pid"], second_t.is_alive)) == 1, f"the other must wait for the {first}"
    finally:
        release.set()
        t_step.join(60)
        t_deact.join(60)
    assert out["deact"].status_code == 200, out["deact"].text
    if first == "step-up":
        assert out["step"].status_code == 200, out["step"].text
        new = {"Authorization": f"Bearer {out['step'].json()['token']}"}
    else:
        assert (out["step"].status_code, out["step"].json()["detail"]) == (401, "Session is no longer valid; sign in "
                                                                                "again"), out["step"].text
        new = None
    assert _status(b["id"]) == "DEACTIVATED" and _live(b["id"]) == 0
    assert _reactivate(c, root, b["id"]).status_code == 200
    assert _live(b["id"]) == 0  # no session came back with the account
    for headers in (b["headers"], new):
        if headers is not None:
            assert client.get("/api/auth/session", headers=headers).status_code == 401
    assert _login(client, b).status_code == 200  # the account itself works again
