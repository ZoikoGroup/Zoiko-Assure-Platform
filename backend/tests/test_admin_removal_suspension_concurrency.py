"""Removing an Organisation Admin while the same organisation is being suspended (audit 14 Dec 2026, T1-01 / S-07).

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026) item 1, SA1 BE-01: "Revoke a TENANT_OWNER
assignment and end that person's sessions. Refuse to leave an active organisation with no admin unless a replacement is
named"; and the organisation status route, where a suspension ends every session of the organisation's people.

The defect: a revocation wrote the cell's record sequence (``close_assignment``) and then locked the admin's sessions
(``end_sessions``); a suspension locked every session of the organisation (``_end_organisation_sessions``) and then
wrote the record sequence (its audit record). Run together, each held what the other waited for: PostgreSQL broke the
deadlock by failing one of them, a server error to the Super Admin. A suspension now takes the organisation's admin
lock first, as a reactivation, a registration review and every change to the organisation's admins already do, so a
suspension and a revocation of the same organisation run one after the other and each sees what the other committed.
(Both now also take the record sequence before any session: tests/test_lock_order_concurrency.py.)

The overlap here is real: two requests on two connections, one held at a chosen point by a monkeypatched hook and
released only once the other is seen waiting for it (pg_blocking_pids). The two requests come from two Super Admins: one
Super Admin's writes already queue on its own security key's row, which would hide the organisation lock under test.
"""
from __future__ import annotations

import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

TAG = secrets.token_hex(3)
DOMAIN = "admin-suspension.example"
REVOKE_REASON = "Left the company: HR ticket 4471"
SUSPEND_REASON = "Contract ended: offboarding"
LAST_ADMIN = "An active organisation must keep at least one active Organisation Admin; appoint a replacement first"
NO_ACTIVE_ADMIN_FRAGMENT = "active Organisation Admin"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def root(client):
    from platform_helpers import super_admin
    return super_admin(client, f"root.{TAG}@{DOMAIN}")


@pytest.fixture(scope="module")
def other(client):
    from platform_helpers import second_super_admin
    return second_super_admin(client)


@pytest.fixture(scope="module")
def third(client):
    from platform_helpers import super_admin
    return super_admin(client, f"third.{TAG}@{DOMAIN}")


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _org(client, root, admins: int = 2) -> dict:
    from platform_helpers import organisation
    return organisation(client, root, admins=admins, legal_name=f"Suspension Org {TAG} {next(_n)}",
                        email=lambda: f"admin.{next(_n)}.{TAG}@{DOMAIN}",
                        entity={"legal_name": "Suspension Ltd", "country": "GB"})


def _sign_in(client, who: dict) -> dict:
    r = client.post("/api/auth/login", json={"email": who["email"], "password": who["pw"]})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _revoke_body() -> dict:
    return {"reason": REVOKE_REASON}


def _status_body(status: str) -> dict:
    return {"status": status, "reason": SUSPEND_REASON}


def _revoke_headers(client, who: dict, pid: str) -> dict:
    from platform_helpers import proof
    return {**who["headers"], "X-Step-Up": proof(client, who, "organisation.revoke_admin", pid, json=_revoke_body())}


def _status_headers(client, who: dict, tenant_id: str, status: str = "SUSPENDED") -> dict:
    from platform_helpers import proof
    return {**who["headers"], "X-Step-Up": proof(client, who, "organisation.status", tenant_id,
                                                 json=_status_body(status))}


def _revoke(c, headers: dict, tenant_id: str, pid: str):
    return c.post(f"/api/platform/organisations/{tenant_id}/admins/{pid}/revoke", headers=headers,
                  json=_revoke_body())


def _set_status(c, headers: dict, tenant_id: str, status: str = "SUSPENDED"):
    return c.post(f"/api/platform/organisations/{tenant_id}/status", headers=headers, json=_status_body(status))


def _live(pid: str) -> int:
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return len(db.execute(select(AuthSession.session_id).where(AuthSession.actor_id == pid,
                                                                   AuthSession.revoked_at.is_(None))).all())


def _owner_status(pid: str) -> list[str]:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return db.execute(select(RoleAssignment.status).where(RoleAssignment.principal_id == pid,
                                                              RoleAssignment.role_code == "TENANT_OWNER")).scalars().all()


def _org_status(tenant_id: str) -> str:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.get(Tenant, tenant_id).status


def _audit(action: str, object_id: str) -> list[tuple[int, str]]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(
            select(AuditEvent.record_seq, AuditEvent.reason).where(AuditEvent.action == action,
                                                                  AuditEvent.object_id == object_id)
            .order_by(AuditEvent.record_seq))]


def _role_revoked(pid: str) -> list[tuple[int, str]]:
    """The role.revoked audit records of `pid`'s TENANT_OWNER assignments."""
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        ids = db.execute(select(RoleAssignment.assignment_id).where(RoleAssignment.principal_id == pid,
                                                                    RoleAssignment.role_code == "TENANT_OWNER")
                         ).scalars().all()
    return [rec for i in ids for rec in _audit("role.revoked", i)]


class Gate:
    """Holds one request inside its transaction at a hook until released; remembers its database backend pid."""

    def __init__(self):
        self.held, self.release, self.pid = threading.Event(), threading.Event(), None

    def stop_here(self, db) -> None:
        if self.held.is_set():  # only the first call of the hook stops
            return
        self.pid = db.execute(text("SELECT pg_backend_pid()")).scalar()
        self.held.set()
        assert self.release.wait(60), "the gate was never released"


def _blocked_by(holder_pid: int, alive) -> list[int]:
    """The backends waiting for a lock `holder_pid` holds, polled until one appears (or the waiter has finished)."""
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            waiting = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                                    {"h": holder_pid}).scalars().all()
            if waiting:
                return waiting
            admin.rollback()
            time.sleep(0.02)
    return []


def _waits_for(pid: int) -> list[str]:
    """The kind of lock backend `pid` is waiting for: 'advisory' (the organisation's admin lock) or a row lock
    ('transactionid' / 'tuple': the record sequence or a session row)."""
    from app.db import AdminSession
    with AdminSession() as admin:
        return admin.execute(text("SELECT locktype FROM pg_locks WHERE pid = :p AND NOT granted"),
                             {"p": pid}).scalars().all()


def _run(name: str, fn, out: dict) -> threading.Thread:
    t = threading.Thread(target=lambda: out.__setitem__(name, fn()), daemon=True)
    t.start()
    return t


def _at_once(calls: dict) -> dict:
    """Every request of `calls` (name: function) released together, each on its own connection; their responses."""
    go, out = threading.Barrier(len(calls)), {}

    def one(name, fn):
        go.wait(30)
        out[name] = fn()
    threads = [threading.Thread(target=one, args=item, daemon=True) for item in calls.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert set(out) == set(calls), "a request never finished"
    return out


def _owner_events(pid: str) -> list[str]:
    from app.db import AdminSession
    from app.models import RoleAssignmentEvent
    with AdminSession() as db:
        return db.execute(select(RoleAssignmentEvent.event_type).where(
            RoleAssignmentEvent.principal_id == pid, RoleAssignmentEvent.role_code == "TENANT_OWNER")
            .order_by(RoleAssignmentEvent.record_seq)).scalars().all()


def _deadlocks_logged() -> int:
    from app.db import AdminSession
    with AdminSession() as admin:
        admin.execute(text("SELECT pg_stat_clear_snapshot()"))
        return admin.execute(text("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")
                             ).scalar_one()


# ================================================================================================ each operation alone
def test_admin_removal_alone_closes_the_role_ends_sessions_and_is_audited(client, root):
    org = _org(client, root)
    a, b = org["admins"]
    tok = _sign_in(client, b)
    r = _revoke(client, _revoke_headers(client, root, b["id"]), org["tenant_id"], b["id"])
    assert r.status_code == 200, r.text
    assert r.json()["revocation"]["sessions_revoked"] == 1
    assert _owner_status(b["id"]) == ["REVOKED"] and _live(b["id"]) == 0
    assert client.get("/api/auth/session", headers=tok).status_code == 401
    assert len(_role_revoked(b["id"])) == 1
    [(_, reason)] = _audit("organisation.admin_revoked", b["id"])
    assert reason.startswith(f"{REVOKE_REASON} (1 session(s) revoked)")
    assert _org_status(org["tenant_id"]) == "ACTIVE" and _owner_status(a["id"]) == ["ACTIVE"]


def test_suspension_alone_ends_every_session_and_is_audited(client, root):
    org = _org(client, root)
    a, b = org["admins"]
    _sign_in(client, a), _sign_in(client, b)
    r = _set_status(client, _status_headers(client, root, org["tenant_id"]), org["tenant_id"])
    assert r.status_code == 200, r.text
    assert _org_status(org["tenant_id"]) == "SUSPENDED" and _live(a["id"]) == _live(b["id"]) == 0
    [(_, reason)] = _audit("organisation.status_changed", org["tenant_id"])
    assert reason == f"{SUSPEND_REASON} (2 session(s) revoked)"
    assert _owner_status(a["id"]) == _owner_status(b["id"]) == ["ACTIVE"]  # suspension closes no role


# ============================================================================== both at once (PostgreSQL, real overlap)
@pytest.mark.parametrize("run", range(3))
@pytest.mark.parametrize("first", ["revocation", "suspension"])
def test_removal_and_suspension_at_once_run_one_after_the_other(client, root, other, monkeypatch, pg, first, run):
    """Each request is held at the point where, before the fix, it held one of the two contested locks (the record
    sequence for a revocation, the organisation's sessions for a suspension); the other then starts. Now the other
    waits for the organisation's admin lock, before it has locked anything the first needs: no deadlock, both succeed."""
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root)
    a, b = org["admins"]
    tok_a, tok_b = _sign_in(client, a), _sign_in(client, b)
    gate = Gate()
    if first == "revocation":
        real = plat.sync_role_cache

        def hook(db, principal):  # the sessions are ended and the role is closed: the record sequence is held
            gate.stop_here(db)
            return real(db, principal)
        monkeypatch.setattr(plat, "sync_role_cache", hook)
    else:
        real = plat._end_organisation_sessions

        def hook(db, tenant_id):  # the organisation's sessions are revoked and still locked
            n = real(db, tenant_id)
            gate.stop_here(db)
            return n
        monkeypatch.setattr(plat, "_end_organisation_sessions", hook)
    revoke_h = _revoke_headers(client, root, b["id"])
    suspend_h = _status_headers(client, other, org["tenant_id"])
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    start_revocation = lambda: _run("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], b["id"]), out)  # noqa
    start_suspension = lambda: _run("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"]), out)  # noqa
    threads = []
    try:
        threads.append(start_revocation() if first == "revocation" else start_suspension())
        assert gate.held.wait(60)
        threads.append(start_suspension() if first == "revocation" else start_revocation())
        waiting = _blocked_by(gate.pid, threads[1].is_alive)
        assert len(waiting) == 1, "the second request must wait for the first"
        # It waits for the organisation's admin lock, holding no row the first still has to lock.
        assert _waits_for(waiting[0]) == ["advisory"]
    finally:
        gate.release.set()
        for t in threads:
            t.join(60)
    assert out["revoke"].status_code == 200, out["revoke"].text
    assert out["suspend"].status_code == 200, out["suspend"].text
    # Both changes are whole: the role is closed, the organisation suspended, nobody keeps a session.
    assert _owner_status(b["id"]) == ["REVOKED"] and _owner_status(a["id"]) == ["ACTIVE"]
    assert _org_status(org["tenant_id"]) == "SUSPENDED"
    assert _live(a["id"]) == _live(b["id"]) == 0
    for tok in (tok_a, tok_b):
        assert client.get("/api/auth/session", headers=tok).status_code == 401
    # Each is audited once, in the order the two ran, and each counts only the sessions it ended itself.
    role = _role_revoked(b["id"])
    [(rev_seq, rev_reason)] = _audit("organisation.admin_revoked", b["id"])
    [(sus_seq, sus_reason)] = _audit("organisation.status_changed", org["tenant_id"])
    assert len(role) == 1 and role[0][0] < rev_seq
    if first == "revocation":
        assert rev_seq < sus_seq
        assert rev_reason.startswith(f"{REVOKE_REASON} (1 session(s) revoked)")
        assert sus_reason == f"{SUSPEND_REASON} (1 session(s) revoked)"
    else:
        assert sus_seq < role[0][0]
        assert sus_reason == f"{SUSPEND_REASON} (2 session(s) revoked)"
        assert rev_reason.startswith(f"{REVOKE_REASON} (0 session(s) revoked)")


def test_repeated_simultaneous_removal_and_suspension_never_fail(client, root, other, pg):
    """Without hooks: both requests released together, ten times over. None fails, none deadlocks, every pair ends with
    the role closed, the organisation suspended and no session left."""
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    before = _deadlocks_logged()
    for _ in range(10):
        org = _org(client, root)
        a, b = org["admins"]
        _sign_in(client, a), _sign_in(client, b)
        revoke_h = _revoke_headers(client, root, b["id"])
        suspend_h = _status_headers(client, other, org["tenant_id"])
        go, out = threading.Barrier(2), {}

        def both(name, fn):
            go.wait(30)
            out[name] = fn()
        tr = threading.Thread(target=both, args=("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], b["id"])),
                              daemon=True)
        ts = threading.Thread(target=both, args=("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"])),
                              daemon=True)
        tr.start(), ts.start()
        tr.join(60), ts.join(60)
        assert (out["revoke"].status_code, out["suspend"].status_code) == (200, 200), (out["revoke"].text,
                                                                                         out["suspend"].text)
        assert _owner_status(b["id"]) == ["REVOKED"] and _org_status(org["tenant_id"]) == "SUSPENDED"
        assert _live(a["id"]) == _live(b["id"]) == 0
    deadline = time.monotonic() + 5  # statistics reach pg_stat_database shortly after each backend goes idle
    while time.monotonic() < deadline and _deadlocks_logged() == before:
        time.sleep(0.2)
    assert _deadlocks_logged() == before


# ================================================================================ last-admin protection, concurrently
def test_a_suspension_committed_first_lets_the_last_admin_go(client, root, other, monkeypatch, pg):
    """SA1 BE-01 keeps an admin only in an ACTIVE organisation (_keep_an_admin). The revocation waits for the
    suspension, then reads the status it committed: the organisation is suspended, so its last admin may be removed;
    it is reactivated only once it has an active admin again (ZA-BE02-ZA1)."""
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root, admins=1)
    [a] = org["admins"]
    _sign_in(client, a)
    gate, real = Gate(), plat._end_organisation_sessions

    def hook(db, tenant_id):
        n = real(db, tenant_id)
        gate.stop_here(db)
        return n
    monkeypatch.setattr(plat, "_end_organisation_sessions", hook)
    suspend_h = _status_headers(client, other, org["tenant_id"])
    revoke_h = _revoke_headers(client, root, a["id"])
    c, out = TestClient(app, raise_server_exceptions=False), {}
    ts = _run("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"]), out)
    tr = None
    try:
        assert gate.held.wait(60)
        tr = _run("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], a["id"]), out)
        waiting = _blocked_by(gate.pid, tr.is_alive)
        assert len(waiting) == 1 and _waits_for(waiting[0]) == ["advisory"]
    finally:
        gate.release.set()
        ts.join(60)
        if tr:
            tr.join(60)
    assert out["suspend"].status_code == 200, out["suspend"].text
    assert out["revoke"].status_code == 200, out["revoke"].text
    assert _owner_status(a["id"]) == ["REVOKED"] and _org_status(org["tenant_id"]) == "SUSPENDED"
    monkeypatch.undo()
    r = _set_status(client, _status_headers(client, root, org["tenant_id"], "ACTIVE"), org["tenant_id"], "ACTIVE")
    assert r.status_code == 409 and NO_ACTIVE_ADMIN_FRAGMENT in r.json()["detail"]
    assert _org_status(org["tenant_id"]) == "SUSPENDED"


def test_a_revocation_deciding_first_keeps_the_last_admin(client, root, other, monkeypatch, pg):
    """The revocation reads ACTIVE under the organisation's admin lock and refuses to remove the last admin; the
    suspension waits for that decision instead of changing the status underneath it, then suspends."""
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root, admins=1)
    [a] = org["admins"]
    gate, real = Gate(), plat._keep_an_admin

    def hook(db, t, leaving):  # the revocation holds the admin lock and has read the organisation's status
        gate.stop_here(db)
        return real(db, t, leaving)
    monkeypatch.setattr(plat, "_keep_an_admin", hook)
    revoke_h = _revoke_headers(client, root, a["id"])
    suspend_h = _status_headers(client, other, org["tenant_id"])
    c, out = TestClient(app, raise_server_exceptions=False), {}
    tr = _run("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], a["id"]), out)
    ts = None
    try:
        assert gate.held.wait(60)
        ts = _run("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"]), out)
        waiting = _blocked_by(gate.pid, ts.is_alive)
        assert len(waiting) == 1 and _waits_for(waiting[0]) == ["advisory"]
    finally:
        gate.release.set()
        tr.join(60)
        if ts:
            ts.join(60)
    assert (out["revoke"].status_code, out["revoke"].json()["detail"]) == (409, LAST_ADMIN)
    assert out["suspend"].status_code == 200, out["suspend"].text
    assert _owner_status(a["id"]) == ["ACTIVE"] and _org_status(org["tenant_id"]) == "SUSPENDED"
    assert _role_revoked(a["id"]) == [] and _audit("organisation.admin_revoked", a["id"]) == []


# ============================================================================== several admins removed at the same time
def test_several_admins_removed_while_the_organisation_is_suspended(client, root, other, third, pg):
    """Three Super Admins at once, without hooks, five times over: two remove one admin each, the third suspends the
    organisation. Whatever the order, every request succeeds, each change is whole and recorded once, and the sessions
    the three say they ended are exactly the organisation's three, each counted once."""
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    for _ in range(5):
        org = _org(client, root, admins=3)
        tid, (a, x, y) = org["tenant_id"], org["admins"]
        for who in (a, x, y):
            _sign_in(client, who)
        hx, hy = _revoke_headers(client, root, x["id"]), _revoke_headers(client, other, y["id"])
        hs = _status_headers(client, third, tid)
        out = _at_once({"x": lambda: _revoke(c, hx, tid, x["id"]), "y": lambda: _revoke(c, hy, tid, y["id"]),
                        "suspend": lambda: _set_status(c, hs, tid)})
        assert {k: r.status_code for k, r in out.items()} == {"x": 200, "y": 200, "suspend": 200}, \
            {k: r.text for k, r in out.items()}
        assert [_owner_status(w["id"]) for w in (a, x, y)] == [["ACTIVE"], ["REVOKED"], ["REVOKED"]]
        assert _org_status(tid) == "SUSPENDED" and [_live(w["id"]) for w in (a, x, y)] == [0, 0, 0]
        ended = sum(out[k].json()["revocation"]["sessions_revoked"] for k in ("x", "y"))
        [(_, reason)] = _audit("organisation.status_changed", tid)
        assert reason == f"{SUSPEND_REASON} ({3 - ended} session(s) revoked)"
        for w in (x, y):
            assert _owner_events(w["id"]) == ["ASSIGNED", "REVOKED"]
            assert len(_role_revoked(w["id"])) == len(_audit("organisation.admin_revoked", w["id"])) == 1
        assert _owner_events(a["id"]) == ["ASSIGNED"]


def test_removing_every_admin_at_once_keeps_one(client, root, other, third, pg):
    """Three Super Admins at once, without hooks, five times over, each removing a different admin of an active
    organisation with three: exactly one is refused as the last admin, and that admin keeps the role and the session;
    the refusal records no change."""
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    for _ in range(5):
        org = _org(client, root, admins=3)
        tid, admins = org["tenant_id"], org["admins"]
        for who in admins:
            _sign_in(client, who)
        headers = {w["id"]: _revoke_headers(client, by, w["id"]) for w, by in zip(admins, (root, other, third))}
        out = _at_once({pid: (lambda pid=pid: _revoke(c, headers[pid], tid, pid)) for pid in headers})
        assert sorted(r.status_code for r in out.values()) == [200, 200, 409], {k: r.text for k, r in out.items()}
        [kept] = [pid for pid, r in out.items() if r.status_code == 409]
        assert out[kept].json()["detail"] == LAST_ADMIN
        for pid in headers:
            gone = pid != kept
            assert (_owner_status(pid), _live(pid)) == ((["REVOKED"], 0) if gone else (["ACTIVE"], 1))
            assert _owner_events(pid) == (["ASSIGNED", "REVOKED"] if gone else ["ASSIGNED"])
            assert len(_role_revoked(pid)) == len(_audit("organisation.admin_revoked", pid)) == (1 if gone else 0)
        assert _org_status(tid) == "ACTIVE"


# ============================================================================================ a failure on either side
def test_a_failed_revocation_leaves_nothing_and_the_suspension_completes(client, root, other, monkeypatch, pg):
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root)
    a, b = org["admins"]
    _sign_in(client, a), _sign_in(client, b)
    gate = Gate()

    def failing(db, principal):  # after the sessions were ended, the role closed and its records written
        gate.stop_here(db)
        raise RuntimeError("probe: failure after the role was closed")
    monkeypatch.setattr(plat, "sync_role_cache", failing)
    revoke_h = _revoke_headers(client, root, b["id"])
    suspend_h = _status_headers(client, other, org["tenant_id"])
    c, out = TestClient(app, raise_server_exceptions=False), {}
    tr = _run("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], b["id"]), out)
    ts = None
    try:
        assert gate.held.wait(60)
        ts = _run("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"]), out)
        assert len(_blocked_by(gate.pid, ts.is_alive)) == 1
    finally:
        gate.release.set()
        tr.join(60)
        if ts:
            ts.join(60)
    assert out["revoke"].status_code == 500
    assert out["suspend"].status_code == 200, out["suspend"].text
    assert _owner_status(b["id"]) == ["ACTIVE"]  # the closed role was rolled back with the rest
    assert _role_revoked(b["id"]) == [] and _audit("organisation.admin_revoked", b["id"]) == []
    assert _org_status(org["tenant_id"]) == "SUSPENDED" and _live(a["id"]) == _live(b["id"]) == 0
    [(_, reason)] = _audit("organisation.status_changed", org["tenant_id"])
    assert reason == f"{SUSPEND_REASON} (2 session(s) revoked)"


def test_a_failed_suspension_leaves_nothing_and_the_revocation_completes(client, root, other, monkeypatch, pg):
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root)
    a, b = org["admins"]
    tok_a, _ = _sign_in(client, a), _sign_in(client, b)
    gate, real = Gate(), plat._end_organisation_sessions

    def failing(db, tenant_id):  # after the status changed and every session was revoked
        real(db, tenant_id)
        gate.stop_here(db)
        raise RuntimeError("probe: failure after the sessions were revoked")
    monkeypatch.setattr(plat, "_end_organisation_sessions", failing)
    suspend_h = _status_headers(client, other, org["tenant_id"])
    revoke_h = _revoke_headers(client, root, b["id"])
    c, out = TestClient(app, raise_server_exceptions=False), {}
    ts = _run("suspend", lambda: _set_status(c, suspend_h, org["tenant_id"]), out)
    tr = None
    try:
        assert gate.held.wait(60)
        tr = _run("revoke", lambda: _revoke(c, revoke_h, org["tenant_id"], b["id"]), out)
        assert len(_blocked_by(gate.pid, tr.is_alive)) == 1
    finally:
        gate.release.set()
        ts.join(60)
        if tr:
            tr.join(60)
    assert out["suspend"].status_code == 500
    assert out["revoke"].status_code == 200, out["revoke"].text
    assert _org_status(org["tenant_id"]) == "ACTIVE" and _audit("organisation.status_changed", org["tenant_id"]) == []
    assert _live(a["id"]) == 1 and client.get("/api/auth/session", headers=tok_a).status_code == 200
    assert _owner_status(b["id"]) == ["REVOKED"] and _live(b["id"]) == 0
    [(_, reason)] = _audit("organisation.admin_revoked", b["id"])
    assert reason.startswith(f"{REVOKE_REASON} (1 session(s) revoked)")


# ===================================================================================================== tenant isolation
def test_another_organisations_suspension_neither_waits_nor_touches_this_one(client, root, other, monkeypatch, pg):
    """The lock is the organisation's own: suspending organisation X runs to the end while a revocation in Y holds Y's
    admin lock and its admin's rows, and touches none of Y's sessions. (Y is held before it writes the cell's record
    sequence: every audited write in the cell takes that one row, so any two writes queue there briefly whatever the
    organisation; that is the sequence's design, not this lock.)"""
    from app.main import app
    from app.routers import platform as plat
    x, y = _org(client, root), _org(client, root)
    xa, xb = x["admins"]
    ya, yb = y["admins"]
    for who in (xa, xb, ya, yb):
        _sign_in(client, who)
    gate, real = Gate(), plat._keep_an_admin

    def hook(db, t, leaving):  # Y's admin lock, admin row and assignments are held; no record sequence yet
        gate.stop_here(db)
        return real(db, t, leaving)
    monkeypatch.setattr(plat, "_keep_an_admin", hook)
    revoke_h = _revoke_headers(client, root, yb["id"])
    suspend_h = _status_headers(client, other, x["tenant_id"])
    c, out = TestClient(app, raise_server_exceptions=False), {}
    tr = _run("revoke", lambda: _revoke(c, revoke_h, y["tenant_id"], yb["id"]), out)
    try:
        assert gate.held.wait(60)
        ts = _run("suspend", lambda: _set_status(c, suspend_h, x["tenant_id"]), out)
        ts.join(60)
        assert not ts.is_alive() and out["suspend"].status_code == 200, "X's suspension must not wait for Y"
        assert tr.is_alive()  # Y's revocation is still held
    finally:
        gate.release.set()
        tr.join(60)
    assert out["revoke"].status_code == 200, out["revoke"].text
    assert _org_status(x["tenant_id"]) == "SUSPENDED" and _live(xa["id"]) == _live(xb["id"]) == 0
    assert _org_status(y["tenant_id"]) == "ACTIVE" and _live(ya["id"]) == 1 and _live(yb["id"]) == 0
    assert _owner_status(yb["id"]) == ["REVOKED"] and _owner_status(xb["id"]) == ["ACTIVE"]
