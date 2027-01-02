"""One lock order for sessions, role assignments and the record sequence (P0 deadlock, 15 December 2026).

The defect: a suspension, a deactivation, a session or role revocation and the security-key routes locked session or
role rows and then needed the cell's record sequence for their audit record. A write in flight holds the record
sequence from its own audit record or event and then, as it commits, needs its session and role rows
(app/security.py). Each waited for the other; PostgreSQL failed one of them, sometimes the write of an unrelated
organisation that was only queued for the record sequence.

The order now (app/platform.py ``lock_record_seq``): the admin lock, the person, the credential and the organisation;
then the record sequence; then sessions; then role assignments.

Every overlap here is real: two or three API requests on their own PostgreSQL connections. The first is stopped inside
its transaction right after it takes a lock that another one needs; the next is released only once PostgreSQL reports it
blocked (pg_blocking_pids) or it has finished. ``test_every_pair_of_*`` runs every pair of the operations that take
these locks, in both orders. Any deadlock PostgreSQL reports to the application is collected (``deadlocks``), including
one a handler would swallow.
"""
from __future__ import annotations

import itertools
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text

TAG = secrets.token_hex(3)
REASON = {"reason": "Offboarding: ticket 5120"}
ENDED = "Session is no longer valid; sign in again"
LAST_ADMIN = "An active organisation must keep at least one active Organisation Admin; appoint a replacement first"
PW, NEW_PW = "Lock-Order-7291-x", "Lock-Order-7291-y"
_n = iter(range(100_000))


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


@pytest.fixture
def api(client):
    from app.main import app
    return TestClient(app, raise_server_exceptions=False)  # a failure inside a request is its 500, as in production


@pytest.fixture
def deadlocks(client):
    """Every deadlock PostgreSQL reports to an API transaction (SQLSTATE 40P01). None is expected, ever."""
    from app.db import engine
    seen: list[str] = []

    def on_error(context):
        if getattr(context.original_exception, "sqlstate", None) == "40P01":
            seen.append(context.statement)
    event.listen(engine, "handle_error", on_error)
    yield seen
    event.remove(engine, "handle_error", on_error)
    assert seen == []


# ============================================================================================= people and organisations
_hashes: dict[str, str] = {}


def _hash(pw: str) -> str:
    from app.auth import hash_password
    return _hashes.setdefault(pw, hash_password(pw))


def _session(actor_id: str, *, confirmed: bool = False) -> SimpleNamespace:
    """A live session of `actor_id`, as a sign-in leaves it (`confirmed`: with a security key)."""
    from app.auth import issue_token
    from app.db import AdminSession
    from app.models import AuthSession
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        s = AuthSession(actor_id=actor_id, expires_at=now + timedelta(hours=1), user_agent="lock-order",
                        step_up_at=now if confirmed else None)
        token = issue_token(s)
        db.add(s)
        db.flush()
        sid = s.session_id
        db.commit()
    return SimpleNamespace(id=sid, headers={"Authorization": f"Bearer {token}"})


def _person(db, tenant_id: str | None, roles: list[str]) -> SimpleNamespace:
    from app.models import AuthCredential
    from conftest import add_principal
    email = f"p{next(_n)}.{TAG}@lock-order.example"
    a = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Person {email}", email=email,
                      roles=roles)
    db.add(AuthCredential(actor_id=a.actor_id, password_hash=_hash(PW), must_change=False))
    return SimpleNamespace(id=a.actor_id, email=email)


def _org() -> SimpleNamespace:
    """A fresh ACTIVE organisation: an Organisation Admin `a`; a second one, `p`, who also holds an analyst role; an
    analyst `m`; a control owner `c`; two security administrators `t` and `t2`."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Tenant, new_id
    o = SimpleNamespace(id=new_id())
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.id, legal_name=f"Lock Order {TAG} {next(_n)}", contracting_region="EU",
                      status="ACTIVE"))
        db.flush()
        e = LegalEntity(tenant_id=o.id, legal_name="Lock Order Ltd", country="GB", home_cell_id=CELL_ID)
        db.add(e)
        db.flush()
        o.entity = e.entity_id
        for k, roles in (("a", ["TENANT_OWNER"]), ("p", ["TENANT_OWNER", "REGULATORY_ANALYST"]),
                         ("m", ["REGULATORY_ANALYST"]), ("c", ["CONTROL_OWNER"]), ("t", ["TENANT_SECURITY_ADMIN"]),
                         ("t2", ["TENANT_SECURITY_ADMIN"])):
            setattr(o, k, _person(db, o.id, roles))
        db.commit()
    return o


def _super_admin(keys: int = 1) -> dict:
    """A Super Admin with `keys` enrolled security keys and a session confirmed with one, in the form platform_helpers
    uses ({"id", "email", "pw", "key", "headers"}); "keys" holds them all."""
    from app.db import AdminSession
    from app.models import AuthWebauthnCredential
    from platform_helpers import SoftKey, b64
    soft = [SoftKey() for _ in range(keys)]
    with AdminSession() as db:
        who = _person(db, None, ["SUPER_ADMIN"])
        rows = [AuthWebauthnCredential(credential_id=b64(k.cred_id), actor_id=who.id, public_key=k._cose(),
                                       sign_count=0) for k in soft]
        db.add_all(rows)
        db.flush()
        for k, r in zip(soft, rows):
            k.row_id = r.id
        db.commit()
    return {"id": who.id, "email": who.email, "pw": PW, "key": soft[0], "keys": soft,
            "headers": _session(who.id, confirmed=True).headers}


@pytest.fixture(scope="module")
def supers(client):
    """Two independent Super Admins: two writes of one would queue on its security key and hide the locks tested."""
    return [_super_admin(), _super_admin()]


def _role_row(actor_id: str, role: str) -> tuple[str, str]:
    """(assignment id, status) of the person's assignment of `role`."""
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return tuple(db.execute(select(RoleAssignment.assignment_id, RoleAssignment.status).where(
            RoleAssignment.principal_id == actor_id, RoleAssignment.role_code == role)
            .order_by(RoleAssignment.record_seq.desc())).first())


def _live(*actor_ids: str) -> int:
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuthSession).where(
            AuthSession.actor_id.in_(actor_ids), AuthSession.revoked_at.is_(None))).scalar_one()


def _members(o) -> tuple[str, ...]:
    return tuple(getattr(o, k).id for k in ("a", "p", "m", "c", "t", "t2"))


def _column(model, key: str, column: str):
    from app import models
    from app.db import AdminSession
    with AdminSession() as db:
        return getattr(db.get(getattr(models, model), key), column)


def _audits(action: str, object_id: str) -> list[tuple[int, str | None]]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.record_seq, AuditEvent.reason).where(
            AuditEvent.action == action, AuditEvent.object_id == object_id).order_by(AuditEvent.record_seq))]


def _stored(o, name: str) -> tuple[int, int]:
    """(rows, outbox events) of the subject called `name`: what one save writes, or nothing at all."""
    from app.db import AdminSession
    from app.models import OutboxEvent, Subject
    with AdminSession() as db:
        ids = db.execute(select(Subject.subject_id).where(Subject.tenant_id == o.id,
                                                          Subject.display_name == name)).scalars().all()
        events = db.execute(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id.in_(ids), OutboxEvent.event_type == "subject.registered")).scalar_one()
    return len(ids), events


def _save_seq(name: str) -> int:
    from app.db import AdminSession
    from app.models import OutboxEvent, Subject
    with AdminSession() as db:
        return db.execute(select(OutboxEvent.record_seq).join(Subject, Subject.subject_id == OutboxEvent.aggregate_id)
                          .where(Subject.display_name == name)).scalar_one()


# ============================================================================================================== overlap
_CONTESTED = re.compile(r"^\s*UPDATE (platform_record_sequence|auth_session|iam_role_assignment)\b|"
                        r"FROM (platform_record_sequence|auth_session|iam_role_assignment)\b.*FOR (UPDATE|SHARE)",
                        re.S)
SEQUENCE = re.compile(r"^\s*UPDATE platform_record_sequence\b|FROM platform_record_sequence\b.*FOR UPDATE", re.S)
OWN_SESSION = re.compile(r"FROM auth_session\b.*FOR SHARE", re.S)
SESSIONS_ENDED = re.compile(r"^\s*UPDATE auth_session\b", re.S)
LEDGER_HEAD = re.compile(r"FROM evidence_tenant_ledger_head\b.*FOR UPDATE", re.S)


class Gate:
    """Stops the first API transaction that runs a statement matching `at`, right after it ran (so its lock is held),
    until released; then goes on, or fails there if `fail`. Only one request may be running until it is held. Leaving
    the block releases it and waits for every request it started."""

    def __init__(self, at: re.Pattern = _CONTESTED, *, fail: bool = False):
        from app.db import engine
        self.engine, self.at, self.fail = engine, at, fail
        self.held, self.release, self.pid, self._lock = threading.Event(), threading.Event(), None, threading.Lock()
        self.requests: list[Request] = []

    def start(self, call) -> Request:
        self.requests.append(Request(call))
        return self.requests[-1]

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        with self._lock:
            if self.pid is not None or not self.at.search(statement):
                return
            self.pid = conn.connection.driver_connection.info.backend_pid
        self.held.set()
        assert self.release.wait(60), "the gate was never released"
        if self.fail:
            raise RuntimeError("probe: the request fails here")

    def __enter__(self):
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *exc):
        self.release.set()
        for r in self.requests:
            r.join(60)
        event.remove(self.engine, "after_cursor_execute", self._after)


class Request(threading.Thread):
    """One API request on its own thread and connection."""

    def __init__(self, call):
        super().__init__(daemon=True)
        self.call, self.response = call, None
        self.start()

    def run(self):
        self.response = self.call()

    def done(self):
        self.join(60)
        assert self.response is not None, "the request never finished"
        return self.response

    @property
    def code(self) -> int:
        return self.done().status_code


def _blocked_by(pid: int, waiter: Request) -> int | None:
    """The backend waiting for a lock `pid` holds, once there is one; None if `waiter` finishes without waiting."""
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    with AdminSession() as admin:
        while time.monotonic() < deadline and waiter.is_alive():
            found = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                                  {"h": pid}).scalars().first()
            if found:
                return found
            admin.rollback()
            time.sleep(0.005)
    return None


def _waits_for_row_of(pid: int) -> str:
    """The table whose row backend `pid` is waiting for (pg_locks): while it waits for the transaction that holds a
    row, a backend holds, or waits for, the tuple lock of that very row."""
    from app.db import AdminSession
    with AdminSession() as admin:
        assert admin.execute(text("SELECT count(*) FROM pg_locks WHERE pid = :p AND NOT granted AND locktype IN "
                                  "('transactionid', 'tuple')"), {"p": pid}).scalar_one() == 1
        return admin.execute(text("SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                                  "WHERE l.pid = :p AND l.locktype = 'tuple'"), {"p": pid}).scalar_one()


def _unlocked(session_id: str) -> bool:
    """Whether no transaction holds a lock on the session's row."""
    from app.db import AdminSession
    with AdminSession() as admin:
        return admin.execute(text("SELECT 1 FROM auth_session WHERE session_id = :s FOR UPDATE SKIP LOCKED"),
                             {"s": session_id}).first() is not None


def _overlap(first, second, *, at: re.Pattern = _CONTESTED, fail: bool = False, hold: float = 0.0):
    """Run `first` to the gate, start `second`, wait until it is blocked by the first (or done), hold on for `hold`
    seconds, let both finish. (first response, second response, whether the second waited)."""
    with Gate(at, fail=fail) as gate:
        one = gate.start(first)
        assert gate.held.wait(60), one.response and one.response.text
        two = gate.start(second)
        waited = _blocked_by(gate.pid, two) is not None
        time.sleep(hold)
        gate.release.set()
        return one.done(), two.done(), waited


# =========================================================================================================== operations
def _save(api, o, headers: dict, name: str | None = None):
    """An ordinary save of an analyst: a new business unit (one row, one event)."""
    name = name or f"Unit {next(_n)}"
    return lambda: api.post("/api/org/subjects", headers=headers,
                            json={"entity_id": o.entity, "subject_type": "BUSINESS_UNIT", "display_name": name})


def _confirmed(api, client, who: dict, method: str, url: str, body: dict, *, key=None, headers: dict | None = None):
    """A platform write by `who`, its confirmation already made with `key`, ready to send."""
    from platform_helpers import proof, requirement
    action, subject = requirement(method, url)
    h = {**who["headers"], **(headers or {}),
         "X-Step-Up": proof(client, who, action, subject, key or who["key"], json=body)}
    return lambda: api.request(method, url, headers=h, json=body)


def _suspend(api, client, who: dict, o):
    return _confirmed(api, client, who, "POST", f"/api/platform/organisations/{o.id}/status",
                      {"status": "SUSPENDED", **REASON})


def _remove_admin(api, client, who: dict, o, person):
    return _confirmed(api, client, who, "POST", f"/api/platform/organisations/{o.id}/admins/{person.id}/revoke", REASON)


def _login(api, email: str):
    return lambda: api.post("/api/auth/login", json={"email": email, "password": PW})


def _change_password(api, headers: dict):
    return lambda: api.post("/api/auth/password", headers=headers,
                            json={"current_password": PW, "new_password": NEW_PW})


SUSPENSION, SAVE, NO_SEQ, SIGN_OUT, PASSWORD, SIGN_IN, RENAME, REMOVE_ADMIN, SA_DEACTIVATE, TSA_DEACTIVATE, \
    REVOKE_SESSION, REVOKE_ROLE, ASSIGN_ROLE = ORG_OPERATIONS = (
        "suspension", "save", "write that takes no sequence", "sign-out", "password change", "sign-in", "rename",
        "admin removal", "deactivation by a Super Admin", "deactivation by a security admin", "session revocation",
        "role revocation", "role assignment")
CONFIRMED_WRITE, REPLAY, STAFF_DEACTIVATE, STEP_UP, REVOKE_KEY, RECOVERY, STAFF_SIGN_OUT, STAFF_PASSWORD, \
    STAFF_SIGN_IN = STAFF_OPERATIONS = (
        "confirmed write", "repeated request", "staff deactivation", "step-up", "key revocation", "lost-key recovery",
        "sign-out", "password change", "sign-in")


def _org_calls(api, client, supers, pair: tuple[str, str]) -> SimpleNamespace:
    """A fresh organisation and the two requests of `pair`, both about the same person wherever the API allows it: the
    second Organisation Admin `p`, or the analyst `m` where a security administrator deactivates (it cannot deactivate
    an admin). Nothing is sent yet; every confirmation is already made."""
    o = _org()
    who = o.m if TSA_DEACTIVATE in pair else o.p
    s1, s2 = _session(who.id), _session(who.id)
    if REMOVE_ADMIN in pair and TSA_DEACTIVATE not in pair:  # a save that the role being removed authorised
        save = lambda: api.post("/api/org/entities", headers=s1.headers,  # noqa: E731
                                json={"legal_name": f"Entity {next(_n)}", "country": "GB"})
    else:
        save = None
    calls = []
    for slot, op in enumerate(pair):
        sa, tsa = supers[slot], _session((o.t, o.t2)[slot].id).headers
        calls.append({
            SUSPENSION: lambda: _suspend(api, client, sa, o),
            SAVE: lambda: save or _save(api, o, s1.headers),
            NO_SEQ: lambda: lambda: api.post("/api/ledger/verify", headers=s1.headers),
            SIGN_OUT: lambda: lambda: api.post("/api/auth/logout", headers=s1.headers),
            PASSWORD: lambda: _change_password(api, s2.headers),
            SIGN_IN: lambda: _login(api, who.email),
            RENAME: lambda: _confirmed(api, client, sa, "PATCH", f"/api/platform/organisations/{o.id}",
                                       {"legal_name": f"Renamed {next(_n)}"}),
            REMOVE_ADMIN: lambda: _remove_admin(api, client, sa, o, o.p),
            SA_DEACTIVATE: lambda: _confirmed(api, client, sa, "POST",
                                              f"/api/platform/principals/{o.p.id}/deactivate", REASON),
            TSA_DEACTIVATE: lambda: lambda: api.post(f"/api/principals/{o.m.id}/deactivate", headers=tsa, json=REASON),
            REVOKE_SESSION: lambda: lambda: api.post(f"/api/sessions/{s1.id}/revoke", headers=tsa, json=REASON),
            REVOKE_ROLE: lambda: (lambda rid: lambda: api.post(f"/api/role-assignments/{rid}/revoke", headers=tsa,
                                                              json=REASON))(_role_row(who.id, "REGULATORY_ANALYST")[0]),
            ASSIGN_ROLE: lambda: lambda: api.post("/api/role-assignments", headers=tsa, json={
                "principal_id": who.id, "role_code": "CONTROL_OWNER", **REASON}),
        }[op]())
    return SimpleNamespace(org=o, calls=calls)


def _staff_calls(api, client, supers, pair: tuple[str, str]) -> SimpleNamespace:
    """A fresh Super Admin `q` and the two requests of `pair`, all on q's own sessions, keys and account. Each request
    uses a key of its own, so that the two meet at the sessions and the record sequence, not at a key."""
    from platform_helpers import SoftKey, enrolment_code
    q = _super_admin(keys=7)
    s1, s2 = _session(q["id"], confirmed=True), _session(q["id"], confirmed=True)
    q1, q2 = {**q, "headers": s1.headers}, {**q, "headers": s2.headers}
    k_write, k_replay = q["keys"][0:2], q["keys"][2:4]
    k_step, k_gone, k_auth = q["keys"][4:]
    calls = []
    # One recovery code for q, used by both requests of a recovery pair: a later code supersedes an earlier unused one
    # (A7, 16 December 2026), so the second enrolment is refused as the code is spent, a decided refusal.
    recovery_code: list[str] = []
    for slot, op in enumerate(pair):
        o = _org()
        url, body = f"/api/platform/organisations/{o.id}", {"legal_name": f"Renamed {next(_n)}"}

        def replay():
            idem = {"Idempotency-Key": secrets.token_hex(12)}
            assert _confirmed(api, client, q1, "PATCH", url, body, key=k_replay[slot],
                              headers=idem)().status_code == 200
            return _confirmed(api, client, q1, "PATCH", url, body, key=k_replay[slot], headers=idem)

        def step_up():
            opts = client.post("/api/auth/step-up/options", headers=s1.headers).json()
            sent = {"challenge_id": opts["challenge_id"], "credential": k_step.get(opts)}
            return lambda: api.post("/api/auth/step-up", headers=s1.headers, json=sent)

        def revoke_key():
            path = f"/api/auth/webauthn/credentials/{k_gone.row_id}"
            opts = client.post(path + "/revocation/options", headers=s2.headers).json()
            sent = {"challenge_id": opts["challenge_id"], "credential": k_auth.get(opts), **REASON}
            return lambda: api.post(path + "/revoke", headers=s2.headers, json=sent)

        def recovery():
            if not recovery_code:
                recovery_code.append(enrolment_code(q["id"], "RECOVERY"))
            code = recovery_code[0]
            opts = client.post("/api/auth/webauthn/registration/options", headers=s2.headers,
                               json={"enrolment_code": code}).json()
            sent = {"challenge_id": opts["challenge_id"], "credential": SoftKey().create(opts), "enrolment_code": code}
            return lambda: api.post("/api/auth/webauthn/registration", headers=s2.headers, json=sent)
        calls.append({
            CONFIRMED_WRITE: lambda: _confirmed(api, client, q1, "PATCH", url, body, key=k_write[slot]),
            REPLAY: replay,
            STAFF_DEACTIVATE: lambda: _confirmed(api, client, supers[slot], "POST",
                                                 f"/api/platform/principals/{q['id']}/deactivate", REASON),
            STEP_UP: step_up, REVOKE_KEY: revoke_key, RECOVERY: recovery,
            STAFF_SIGN_OUT: lambda: lambda: api.post("/api/auth/logout", headers=s1.headers),
            STAFF_PASSWORD: lambda: _change_password(api, q2["headers"]),
            STAFF_SIGN_IN: lambda: _login(api, q["email"]),
        }[op]())
    return SimpleNamespace(q=q, calls=calls)


REFUSED = {400, 401, 403, 404, 409}  # the second request found the first's change: a decided refusal, never a failure


def _pairs(operations):
    return [pytest.param(p, id=" x ".join(p)) for p in itertools.combinations_with_replacement(operations, 2)]


# ======================================================================================= every pair of these operations
@pytest.mark.parametrize("pair", _pairs(ORG_OPERATIONS))
def test_every_pair_of_organisation_operations_completes(client, api, supers, pg, deadlocks, pair):
    """Both orders. The first request succeeds; the second, which waited for it, succeeds or is refused because of what
    the first changed. Neither fails. What ended sessions left none."""
    for order in (pair, pair[::-1]):
        w = _org_calls(api, client, supers, order)
        one, two, waited = _overlap(*w.calls)
        assert one.status_code in (200, 201), (order, one.text)
        assert two.status_code in {200, 201} | REFUSED, (order, two.text)
        assert waited or NO_SEQ in order, "the requests must really overlap"
        done = {op for op, r in zip(order, (one, two)) if r.status_code == 200}
        if SUSPENSION in done:
            assert _column("Tenant", w.org.id, "status") == "SUSPENDED" and _live(*_members(w.org)) == 0
        for op, who in ((SA_DEACTIVATE, w.org.p), (TSA_DEACTIVATE, w.org.m)):
            if op in done:
                assert _column("Actor", who.id, "status") == "DEACTIVATED" and _live(who.id) == 0
        if REVOKE_ROLE in done:
            assert _role_row((w.org.m if TSA_DEACTIVATE in pair else w.org.p).id, "REGULATORY_ANALYST")[1] == "REVOKED"
        if REMOVE_ADMIN in done:
            assert _role_row(w.org.p.id, "TENANT_OWNER")[1] == "REVOKED"
            assert _role_row(w.org.a.id, "TENANT_OWNER")[1] == "ACTIVE"


@pytest.mark.parametrize("pair", _pairs(STAFF_OPERATIONS))
def test_every_pair_of_staff_operations_completes(client, api, supers, pg, deadlocks, pair):
    """The same for one Super Admin's own requests and the deactivation of that Super Admin."""
    for order in (pair, pair[::-1]):
        w = _staff_calls(api, client, supers, order)
        one, two, waited = _overlap(*w.calls)
        assert one.status_code in (200, 201), (order, one.text)
        assert two.status_code in {200, 201} | REFUSED, (order, two.text)
        assert waited, "the requests must really overlap"
        if any(op == STAFF_DEACTIVATE and r.status_code == 200 for op, r in zip(order, (one, two))):
            assert _column("Actor", w.q["id"], "status") == "DEACTIVATED" and _live(w.q["id"]) == 0


# ================================================================================================= suspension and saves
@pytest.mark.parametrize("hold", [0.0, 1.5], ids=["short", "longer than deadlock_timeout"])
def test_a_suspension_waits_for_a_save_in_progress_holding_no_session(client, api, supers, pg, deadlocks, hold):
    """The save holds the record sequence. The suspension queues for that row (pg_locks) without having locked a single
    session, so the save finishes and the suspension follows: both succeed, in that order."""
    o = _org()
    s, other, name = _session(o.m.id), _session(o.a.id), f"Unit {next(_n)}"
    suspend = _suspend(api, client, supers[0], o)
    with Gate(SEQUENCE) as gate:
        save = gate.start(_save(api, o, s.headers, name))
        assert gate.held.wait(60)
        suspension = gate.start(suspend)
        waiting = _blocked_by(gate.pid, suspension)
        assert waiting is not None and _waits_for_row_of(waiting) == "platform_record_sequence"
        assert _unlocked(s.id) and _unlocked(other.id)
        time.sleep(hold)
    assert (save.code, suspension.code) == (200, 200), (save.response.text, suspension.response.text)
    assert _stored(o, name) == (1, 1)
    assert _column("Tenant", o.id, "status") == "SUSPENDED" and _live(*_members(o)) == 0
    [(seq, reason)] = _audits("organisation.status_changed", o.id)
    assert _save_seq(name) < seq and reason == f"{REASON['reason']} (2 session(s) revoked)"
    assert client.get("/api/auth/session", headers=s.headers).status_code == 401


@pytest.mark.parametrize("hold", [0.0, 1.5], ids=["short", "longer than deadlock_timeout"])
def test_a_save_that_meets_a_suspension_in_progress_is_refused_and_writes_nothing(client, api, supers, pg, deadlocks,
                                                                                  hold):
    o = _org()
    s, name = _session(o.m.id), f"Unit {next(_n)}"
    suspension, save, waited = _overlap(_suspend(api, client, supers[0], o), _save(api, o, s.headers, name), hold=hold)
    assert waited and suspension.status_code == 200, suspension.text
    assert (save.status_code, save.json()["detail"]) == (401, ENDED)
    assert _stored(o, name) == (0, 0)
    assert len(_audits("organisation.status_changed", o.id)) == 1 and _live(*_members(o)) == 0


def test_saves_after_a_suspension_are_refused_and_write_nothing(client, api, supers):
    o = _org()
    s, name = _session(o.m.id), f"Unit {next(_n)}"
    assert _suspend(api, client, supers[0], o)().status_code == 200
    r = _save(api, o, s.headers, name)()
    assert r.status_code == 401 and _stored(o, name) == (0, 0)
    assert _login(api, o.m.email)().status_code == 403


def test_several_members_saving_at_once_while_suspended(client, api, supers, pg, deadlocks):
    """Five members' saves and the suspension released together, five times: the suspension always succeeds, and each
    save is either stored whole or refused whole."""
    for _ in range(5):
        o = _org()
        saves = {f"Unit {next(_n)}": _session(p.id).headers for p in (o.m, o.p, o.m, o.p, o.m)}
        calls = {n: _save(api, o, h, n) for n, h in saves.items()}
        calls["suspend"] = _suspend(api, client, supers[0], o)
        go = threading.Barrier(len(calls))

        def at_once(call):
            go.wait(30)
            return call()
        out = {n: Request(lambda c=c: at_once(c)) for n, c in calls.items()}
        codes = {n: r.code for n, r in out.items()}
        assert codes.pop("suspend") == 200
        assert set(codes.values()) <= {200, 401, 403}, codes
        assert {n: _stored(o, n) for n in saves} == {n: (1, 1) if c == 200 else (0, 0) for n, c in codes.items()}
        assert _column("Tenant", o.id, "status") == "SUSPENDED" and _live(*_members(o)) == 0


def test_repeated_unforced_overlap_of_saves_and_suspensions(client, api, supers, pg, deadlocks):
    """No gate: four people save again and again until refused, and the organisation is suspended meanwhile; twelve
    times over. No request fails, every accepted save is stored and no refused one is."""
    accepted = 0
    for _ in range(12):
        o, results = _org(), []
        started = threading.Semaphore(0)

        def keep_saving(headers):
            while True:
                name = f"Unit {next(_n)}"
                r = _save(api, o, headers, name)()
                results.append((name, r.status_code))
                started.release()
                if r.status_code != 200:
                    return r
        people = [Request(lambda h=_session(p.id).headers: keep_saving(h)) for p in (o.m, o.p, o.m, o.p)]
        suspend = _suspend(api, client, supers[0], o)
        for _ in people:  # every one of them is saving
            assert started.acquire(timeout=30)
        r = suspend()
        assert r.status_code == 200, r.text
        assert all(p.code in (401, 403) for p in people)  # its session has ended, or its organisation is suspended
        assert {c for _, c in results} <= {200, 401, 403}
        assert all(_stored(o, n) == ((1, 1) if c == 200 else (0, 0)) for n, c in results)
        accepted += sum(c == 200 for _, c in results)
    assert accepted >= 12


def test_another_organisations_queued_save_is_untouched(client, api, supers, pg, deadlocks):
    """Y's save is queued for the record sequence behind a save of X when X is suspended. It was the one PostgreSQL
    failed in this position; now all three succeed, and X's suspension ends none of Y's sessions."""
    x, y = _org(), _org()
    sx, sy = _session(x.m.id), _session(y.m.id)
    nx, ny = f"Unit {next(_n)}", f"Unit {next(_n)}"
    suspend = _suspend(api, client, supers[0], x)
    with Gate(SEQUENCE) as gate:
        one = gate.start(_save(api, x, sx.headers, nx))
        assert gate.held.wait(60)
        bystander = gate.start(_save(api, y, sy.headers, ny))
        queued = _blocked_by(gate.pid, bystander)
        assert queued is not None
        suspension = gate.start(suspend)
        assert _blocked_by(queued, suspension) is not None  # behind Y in the queue for the row
    assert (one.code, bystander.code, suspension.code) == (200, 200, 200)
    assert _stored(x, nx) == _stored(y, ny) == (1, 1)
    assert _column("Tenant", x.id, "status") == "SUSPENDED" and _live(*_members(x)) == 0
    assert _column("Tenant", y.id, "status") == "ACTIVE" and _live(*_members(y)) == 1
    assert _save(api, y, sy.headers)().status_code == 200


# ============================================================================================= a failure on either side
def test_a_failed_save_leaves_nothing_and_the_suspension_completes(client, api, supers, pg, deadlocks):
    """The save fails at its last step, with its row and its event written."""
    o = _org()
    s, name = _session(o.m.id), f"Unit {next(_n)}"
    save, suspension, waited = _overlap(_save(api, o, s.headers, name), _suspend(api, client, supers[0], o),
                                        at=OWN_SESSION, fail=True)
    assert waited and (save.status_code, suspension.status_code) == (500, 200), suspension.text
    assert _stored(o, name) == (0, 0)
    assert _column("Tenant", o.id, "status") == "SUSPENDED" and _live(*_members(o)) == 0
    assert len(_audits("organisation.status_changed", o.id)) == 1


def test_a_failed_suspension_leaves_nothing_and_the_waiting_save_is_stored(client, api, supers, pg, deadlocks):
    """The suspension fails with the status changed and every session ended: all of it is rolled back, so the save that
    waited for it finds its session live."""
    o = _org()
    s, name = _session(o.m.id), f"Unit {next(_n)}"
    suspension, save, waited = _overlap(_suspend(api, client, supers[0], o), _save(api, o, s.headers, name),
                                        at=SESSIONS_ENDED, fail=True)
    assert waited and (suspension.status_code, save.status_code) == (500, 200), save.text
    assert _stored(o, name) == (1, 1)
    assert _column("Tenant", o.id, "status") == "ACTIVE" and _live(o.m.id) == 1
    assert _audits("organisation.status_changed", o.id) == []


def test_a_failed_admin_removal_leaves_the_role_and_the_sessions(client, api, supers, pg, deadlocks):
    """The removal fails after the sessions were ended and the role closed, while that admin's save waits for it."""
    o = _org()
    s = _session(o.p.id)
    closed = re.compile(r"^\s*UPDATE iam_role_assignment\b", re.S)
    removal, save, waited = _overlap(_remove_admin(api, client, supers[0], o, o.p), _save(api, o, s.headers),
                                     at=closed, fail=True)
    assert waited and (removal.status_code, save.status_code) == (500, 200), save.text
    assert _role_row(o.p.id, "TENANT_OWNER")[1] == "ACTIVE" and _live(o.p.id) == 1
    assert _audits("organisation.admin_revoked", o.p.id) == []
    assert _audits("role.revoked", _role_row(o.p.id, "TENANT_OWNER")[0]) == []


# =============================================================================== each revocation and that person's save
def _ending(kind: str, api, client, supers, o, person, session):
    tsa = _session(o.t.id).headers
    role = _role_row(person.id, "REGULATORY_ANALYST")[0]
    return {
        TSA_DEACTIVATE: lambda: lambda: api.post(f"/api/principals/{person.id}/deactivate", headers=tsa, json=REASON),
        SA_DEACTIVATE: lambda: _confirmed(api, client, supers[0], "POST",
                                          f"/api/platform/principals/{person.id}/deactivate", REASON),
        REVOKE_SESSION: lambda: lambda: api.post(f"/api/sessions/{session.id}/revoke", headers=tsa, json=REASON),
        REVOKE_ROLE: lambda: lambda: api.post(f"/api/role-assignments/{role}/revoke", headers=tsa, json=REASON),
        REMOVE_ADMIN: lambda: _remove_admin(api, client, supers[0], o, person),
    }[kind]()


AUDITED_AS = {TSA_DEACTIVATE: "account.deactivated", SA_DEACTIVATE: "account.deactivated",
              REVOKE_SESSION: "auth.session_revoked", REVOKE_ROLE: "role.revoked",
              REMOVE_ADMIN: "organisation.admin_revoked"}


@pytest.mark.parametrize("first", ["the save", "the revocation"])
@pytest.mark.parametrize("kind", list(AUDITED_AS))
def test_a_revocation_and_that_persons_save(client, api, supers, pg, deadlocks, kind, first):
    """The save first: it is stored, then access ends. The revocation first: the save is refused and writes nothing.
    Either way the revocation is complete and audited once."""
    o = _org()
    person = o.p if kind in (SA_DEACTIVATE, REMOVE_ADMIN) else o.m
    s, name = _session(person.id), f"Unit {next(_n)}"
    role = _role_row(person.id, "REGULATORY_ANALYST")[0]
    save, end = _save(api, o, s.headers, name), _ending(kind, api, client, supers, o, person, s)
    one, two, waited = _overlap(*((save, end) if first == "the save" else (end, save)))
    saved, ended = (one, two) if first == "the save" else (two, one)
    assert waited and ended.status_code == 200, ended.text
    if first == "the save":
        assert saved.status_code == 200 and _stored(o, name) == (1, 1)
    else:
        assert saved.status_code == (403 if kind == REVOKE_ROLE else 401), saved.text
        assert _stored(o, name) == (0, 0)
    subject = {REVOKE_SESSION: s.id, REVOKE_ROLE: role}.get(kind, person.id)
    [(seq, _)] = _audits(AUDITED_AS[kind], subject)
    if first == "the save":
        assert _save_seq(name) < seq
    assert _live(person.id) == (1 if kind == REVOKE_ROLE else 0)
    assert _save(api, o, s.headers)().status_code == (403 if kind == REVOKE_ROLE else 401)


def test_one_role_and_one_session_are_each_revoked_once(client, api, supers, pg, deadlocks):
    """Two security administrators at once: the second reads what the first committed and is told so."""
    from app.db import AdminSession
    from app.models import RoleAssignmentEvent
    o = _org()
    s, (role, _) = _session(o.m.id), _role_row(o.m.id, "REGULATORY_ANALYST")
    h1, h2 = _session(o.t.id).headers, _session(o.t2.id).headers
    for url, action, subject in ((f"/api/sessions/{s.id}/revoke", "auth.session_revoked", s.id),
                                 (f"/api/role-assignments/{role}/revoke", "role.revoked", role)):
        one, two, waited = _overlap(lambda: api.post(url, headers=h1, json=REASON),
                                    lambda: api.post(url, headers=h2, json=REASON))
        assert waited and (one.status_code, two.status_code) == (200, 409), (one.text, two.text)
        assert len(_audits(action, subject)) == 1
    with AdminSession() as db:
        events = db.execute(select(RoleAssignmentEvent.event_type).where(RoleAssignmentEvent.assignment_id == role)
                            .order_by(RoleAssignmentEvent.record_seq)).scalars().all()
    assert events == ["ASSIGNED", "REVOKED"]


def test_the_last_admin_stays_while_saving(client, api, supers, pg, deadlocks):
    """Last-administrator protection is decided before anything is ended: the refusal touches no session."""
    o = _org()
    assert _remove_admin(api, client, supers[0], o, o.p)().status_code == 200
    s = _session(o.a.id)
    name = f"Entity {next(_n)}"
    save, removal, _ = _overlap(
        lambda: api.post("/api/org/entities", headers=s.headers, json={"legal_name": name, "country": "GB"}),
        _remove_admin(api, client, supers[0], o, o.a))
    assert save.status_code == 200, save.text
    assert (removal.status_code, removal.json()["detail"]) == (409, LAST_ADMIN)
    assert _role_row(o.a.id, "TENANT_OWNER")[1] == "ACTIVE" and _live(o.a.id) == 1
    assert _audits("organisation.admin_revoked", o.a.id) == []


# ========================================================================================= writes that take no sequence
def test_a_check_that_commits_without_the_sequence_never_closes_a_circle(client, api, supers, pg, deadlocks):
    """Three requests of one organisation. An invalidation holds the evidence ledger's head row; a ledger check will write
    that head row as it commits; the suspension takes the record sequence and ends every session. The check therefore
    writes its row before it locks its session: were it the other way round, the check would wait for the invalidation,
    the invalidation for the suspension and the suspension for the check.

    Since 16 December 2026 every ledger write takes the record sequence before the head (engines/evidence.py
    append_ledger_event), so the invalidation holds both and the suspension waits for it at the record sequence; then all
    three finish, in an order that never closes a circle."""
    from app.db import AdminSession
    from app.models import EvidenceLedgerEvent
    o = _org()
    owner, check = _session(o.c.id), _session(o.m.id)
    now = datetime.now(timezone.utc)
    r = api.post("/api/evidence/upload", headers=owner.headers, files={"file": ("e.txt", "evidence", "text/plain")},
                 data={"entity_id": o.entity, "title": "Evidence", "coverage_from": now.isoformat(),
                       "coverage_to": (now + timedelta(days=1)).isoformat()})
    assert r.status_code == 200, r.text
    evidence = r.json()["evidence_id"]
    suspend = _suspend(api, client, supers[0], o)
    with Gate(LEDGER_HEAD) as gate:
        one = gate.start(lambda: api.post(f"/api/evidence/{evidence}/invalidate", headers=owner.headers, json=REASON))
        assert gate.held.wait(60)
        two = gate.start(lambda: api.post("/api/ledger/verify", headers=check.headers))
        waiting = _blocked_by(gate.pid, two)
        assert waiting is not None and _waits_for_row_of(waiting) == "evidence_tenant_ledger_head"
        assert _unlocked(check.id)  # it waits for the head row and holds no session
        suspension = gate.start(suspend)
        deadline, blocked = time.monotonic() + 60, None
        with AdminSession() as admin:  # the suspension queues behind the invalidation, for the record sequence
            while suspension.is_alive() and time.monotonic() < deadline:
                blocked = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid)) "
                                             "AND pid <> :w"), {"h": gate.pid, "w": waiting}).scalars().first()
                if blocked:
                    break
                admin.rollback()
                time.sleep(0.005)
        assert blocked and _waits_for_row_of(blocked) == "platform_record_sequence"
    # The invalidation commits first (the suspension waited for it); the check either commits before the suspension
    # ends its session or is refused after it.
    assert (one.code, suspension.code) == (200, 200) and two.code in (200, 401), two.response.text
    with AdminSession() as db:
        written = db.execute(select(EvidenceLedgerEvent.event_type).where(
            EvidenceLedgerEvent.evidence_id == evidence)).scalars().all()
    assert written.count("INVALIDATED") == 1  # recorded once
    assert _column("Tenant", o.id, "status") == "SUSPENDED" and _live(*_members(o)) == 0


# ================================================================================================ refusals are recorded
@pytest.mark.parametrize("first", ["the refusal", "the suspension"])
def test_a_refusal_during_a_suspension_is_always_recorded(client, api, supers, pg, deadlocks, first):
    """A refused request's authorization.denied record (IAM-REQ-037) is neither lost to a deadlock nor dropped because
    the session ended before the record committed."""
    from app.db import AdminSession
    from app.models import AuditEvent
    o = _org()
    s = _session(o.c.id)
    refused = _save(api, o, s.headers)  # a control owner may not register subjects
    suspend = _suspend(api, client, supers[0], o)
    one, two, waited = _overlap(*((refused, suspend) if first == "the refusal" else (suspend, refused)))
    refusal, suspension = (one, two) if first == "the refusal" else (two, one)
    assert waited and (refusal.status_code, suspension.status_code) == (403, 200), (refusal.text, suspension.text)
    with AdminSession() as db:
        rows = db.execute(select(AuditEvent.object_id, AuditEvent.new_state).where(
            AuditEvent.action == "authorization.denied", AuditEvent.actor_id == o.c.id)).all()
    assert [tuple(r) for r in rows] == [("POST /api/org/subjects", "MISSING_PERMISSION")]


# ===================================================================================================== staff operations
@pytest.mark.parametrize("first", [REPLAY, STAFF_DEACTIVATE])
def test_a_repeated_super_admin_request_and_their_deactivation(client, api, supers, pg, deadlocks, first):
    """A repeated request takes the record sequence only for the record of its confirmation, as it commits, and before
    its session. First, it replays its answer and its confirmation is recorded; second, it is refused and is not."""
    pair = (REPLAY, STAFF_DEACTIVATE) if first == REPLAY else (STAFF_DEACTIVATE, REPLAY)
    w = _staff_calls(api, client, supers, pair)
    before = len(_audits("auth.step_up_action", w.q["id"]))
    one, two, waited = _overlap(*w.calls)
    replay, deactivation = (one, two) if first == REPLAY else (two, one)
    assert waited and deactivation.status_code == 200, deactivation.text
    recorded = len(_audits("auth.step_up_action", w.q["id"])) - before
    if first == REPLAY:
        assert (replay.status_code, recorded) == (200, 1), replay.text
        assert replay.headers.get("Idempotent-Replayed") == "true"
    else:
        assert (replay.status_code, recorded) == (401, 0), replay.text
    assert _live(w.q["id"]) == 0 and len(_audits("account.deactivated", w.q["id"])) == 1


@pytest.mark.parametrize("kind", [STEP_UP, REVOKE_KEY, RECOVERY])
def test_a_staff_write_in_progress_and_a_security_key_operation(client, api, supers, pg, deadlocks, kind):
    """The write commits on the session it was made with; the key operation then ends that session (a step-up replaces
    it), so the next request on it is refused."""
    w = _staff_calls(api, client, supers, (CONFIRMED_WRITE, kind))
    one, two, waited = _overlap(*w.calls, hold=1.2)
    assert waited and one.status_code == 200, one.text
    assert two.status_code in (200, 201), two.text
    assert _live(w.q["id"]) == (3 if kind == STEP_UP else 1)  # a step-up replaces one; the others keep only their own


# ============================================================================================================= the lock
def test_the_lock_takes_no_number_writes_pending_changes_first_and_is_held_to_the_end(client):
    from app.db import CELL_ID, IS_POSTGRES, AdminSession
    from app.models import RecordSequence, Tenant
    from app.platform import lock_record_seq, next_record_seq
    o = _org()
    current = select(RecordSequence.current_seq).where(RecordSequence.cell_id == CELL_ID)
    with AdminSession() as db:
        before = db.execute(current).scalar_one()
        db.get(Tenant, o.id).legal_name = "Written before the lock"
        lock_record_seq(db)
        assert not db.dirty
        lock_record_seq(db)  # again in the same transaction: nothing to wait for
        assert db.execute(current).scalar_one() == before
        assert next_record_seq(db) == before + 1
        if IS_POSTGRES:
            with AdminSession() as other:
                assert other.execute(current.with_for_update(skip_locked=True)).first() is None
        db.rollback()
        assert db.execute(current).scalar_one() == before
    if IS_POSTGRES:
        with AdminSession() as other:
            assert other.execute(current.with_for_update(skip_locked=True)).first() is not None


def test_a_suspension_ends_exactly_its_own_organisations_live_sessions(client, api, supers):
    o, y = _org(), _org()
    gone = [_session(p.id) for p in (o.a, o.a, o.p, o.m, o.t)]
    kept = _session(y.m.id)
    assert client.post("/api/auth/logout", headers=gone[0].headers).status_code == 200
    ended = _column("AuthSession", gone[0].id, "revoked_at")
    assert _suspend(api, client, supers[0], o)().status_code == 200
    [(_, reason)] = _audits("organisation.status_changed", o.id)
    assert reason == f"{REASON['reason']} (4 session(s) revoked)" and _live(*_members(o)) == 0
    assert _column("AuthSession", gone[0].id, "revoked_at") == ended  # an ended session keeps the time it ended
    assert client.get("/api/auth/session", headers=kept.headers).status_code == 200
