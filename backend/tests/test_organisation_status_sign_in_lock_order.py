"""The organisation row before the record sequence (P0, 16 December 2026).

The defect: a reactivation (POST /platform/organisations/{id}/status, ACTIVE) and an approval (POST .../review, APPROVE)
changed the organisation's status in memory and wrote it only at the flush their audit record started, after
next_record_seq had taken the cell's record-sequence row. A sign-in of one of the organisation's people reads the
organisation row FOR SHARE (app/auth.py tenant_status, so that it runs one after the other with a status change) and
then takes the record sequence for its own audit record. Each waited for the other and PostgreSQL failed one of them
(40P01): both pairs deadlocked, in each order, before the fix.

The order now (routers/platform.py set_status, review_organisation): the status is written as soon as it is decided.
Every writer of the organisation row (rename, suspension, reactivation, approval, rejection) and every sign-in takes the
organisation row before the record sequence; the status changes take the organisation's admin lock before both (T1-01),
and a suspension or rejection ends the sessions after them (app/platform.py lock_record_seq).

Every overlap is real: API requests on their own PostgreSQL connections. The first is stopped inside its transaction
right after it takes the organisation row or the record sequence; the second is let go, and the test waits until
PostgreSQL reports it blocked by the first (pg_blocking_pids) and reads from pg_locks what each holds and waits for; an
unrelated organisation's write is sent behind them. Then: both requests got their answer for that order, each audit
record is there exactly once, a repeated request changes nothing, and no lock is held or awaited. ``test_unforced_*``
sends both requests at once, repeatedly, with no gate. Any deadlock PostgreSQL reports to an API transaction fails the
test (``deadlocks``).
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text, update

from test_lock_order_concurrency import (REASON, SEQUENCE, Gate, Request, _column, _confirmed, _live, _login,  # noqa: F401
                                         _org, _save, _session, _stored, _waits_for_row_of, api, deadlocks, pg, supers)

TAG = secrets.token_hex(3)
_n = iter(range(100_000))
ROUNDS = 5  # unforced overlaps per pair

REACTIVATION, APPROVAL, SIGN_IN = "reactivation", "approval", "sign-in"
ORG, SEQ = "organisation row", "record sequence"
SUSPENDED, PENDING, ACTIVE = "SUSPENDED", "PENDING_REVIEW", "ACTIVE"
PENDING_REASON = "organisation pending review"  # app/auth.py _login: the reason of a sign-in while the review is open

# The pairs: the status change, and the status the organisation has before it. The person signing in: an analyst of the
# suspended organisation (refused while it is suspended), the registrant (Organisation Admin) of the one under review.
PAIRS = {"reactivation x sign-in": (REACTIVATION, SUSPENDED), "approval x sign-in": (APPROVAL, PENDING)}

ORG_ROW = re.compile(r"^\s*UPDATE org_tenant\b|FROM org_tenant\b.*FOR (SHARE|UPDATE)", re.S)
GATES = {ORG: ORG_ROW, SEQ: SEQUENCE}


def _forced_cases():
    for name, (writer, _) in PAIRS.items():
        for first, second in ((writer, SIGN_IN), (SIGN_IN, writer)):
            for gate in (ORG, SEQ):
                yield pytest.param(name, first, second, gate, id=f"{name}: {first} first, held at its {gate}")


# ============================================================================================================== locks
def _holds(pid: int, table: str, mode: str) -> bool:
    """Whether backend `pid` holds `mode` on `table` (granted): RowExclusiveLock once it has written one of its rows,
    RowShareLock once it has locked one FOR SHARE or FOR UPDATE."""
    from app.db import AdminSession
    with AdminSession() as admin:
        return admin.execute(text("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE l.pid = :p "
                                  "AND c.relname = :t AND l.mode = :m AND l.granted"),
                             {"p": pid, "t": table, "m": mode}).scalar_one() == 1


def _blocked_by(holder: int, *, at_least: int, alive) -> list[int]:
    """The backends PostgreSQL reports blocked by `holder` (pg_blocking_pids), once there are `at_least` of them or no
    request is still running."""
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    found: list[int] = []
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            found = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid)) "
                                       "ORDER BY backend_start"), {"h": holder}).scalars().all()
            if len(found) >= at_least:
                break
            admin.rollback()
            time.sleep(0.005)
    return found


def _quiet() -> None:
    """No backend waits for any lock, and none holds the organisation table or the record sequence any more."""
    from app.db import AdminSession
    with AdminSession() as admin:
        assert admin.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one() == 0
        assert admin.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE c.relname IN "
            "('org_tenant', 'platform_record_sequence') AND l.mode IN ('RowShareLock', 'RowExclusiveLock')")).scalar_one() == 0


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, supers, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api, supers=supers)
    ratelimit.reset()


def _set_status(tenant_id: str, status: str) -> None:
    """The organisation's status as a registration leaves it (PENDING_REVIEW) or a decision would; no audit record."""
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        db.execute(update(Tenant).where(Tenant.tenant_id == tenant_id).values(status=status))
        db.commit()


def _status_change(t, o, status: str, key: str | None = None):
    headers = {"Idempotency-Key": key} if key else None
    return _confirmed(t.api, t.client, t.supers[0], "POST", f"/api/platform/organisations/{o.id}/status",
                      {"status": status, **REASON}, headers=headers)


def _review(t, o, decision: str):
    return _confirmed(t.api, t.client, t.supers[0], "POST", f"/api/platform/organisations/{o.id}/review",
                      {"decision": decision, **REASON})


def _organisation(t, name: str) -> SimpleNamespace:
    """A fresh organisation in the pair's starting status, the person who signs in, and the reactivation's key."""
    writer, start = PAIRS[name]
    o = _org()
    o.name, o.writer, o.key = name, writer, f"reactivate-{TAG}-{next(_n)}"
    o.signer = o.m if writer == REACTIVATION else o.a
    if start == SUSPENDED:
        assert _status_change(t, o, SUSPENDED)().status_code == 200
    else:
        _set_status(o.id, start)
    return o


def _call(t, o, op: str):
    """The request `op` about `o`, ready to send (its confirmation made now)."""
    if op == SIGN_IN:
        return _login(t.api, o.signer.email)
    if op == REACTIVATION:
        return _status_change(t, o, ACTIVE, o.key)
    if op == APPROVAL:
        return _review(t, o, "APPROVE")
    raise AssertionError(op)


def _unrelated(t) -> SimpleNamespace:
    """A save of another organisation's analyst: it needs the record sequence and nothing of the organisation."""
    o = _org()
    name = f"Unrelated {TAG} {next(_n)}"
    return SimpleNamespace(org=o, name=name, call=_save(t.api, o, _session(o.m.id).headers, name))


# ============================================================================================================ outcome
def _audits(action: str, object_id: str, **where) -> list:
    """The audit records of `action` about `object_id` (`where`: further column values), oldest first."""
    from app.db import AdminSession
    from app.models import AuditEvent
    q = select(AuditEvent).where(AuditEvent.action == action, AuditEvent.object_id == object_id)
    for column, value in where.items():
        q = q.where(getattr(AuditEvent, column) == value)
    with AdminSession() as db:
        rows = db.execute(q.order_by(AuditEvent.record_seq)).scalars().all()
        db.expunge_all()
        return rows


def _confirmations(o, action: str) -> int:
    """The Super Admins' recorded confirmations (auth.step_up_action) of `action` on the organisation."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "auth.step_up_action",
            AuditEvent.reason.like(f"action {action} on {o.id};%"))).scalar_one()


def _retry_records(o) -> int:
    from app.db import AdminSession
    from app.models import PlatformRetryRecord
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(PlatformRetryRecord).where(
            PlatformRetryRecord.idempotency_key == o.key)).scalar_one()


def _changed(o) -> list:
    """The organisation's audit records of the change under test: reactivated (status_changed to ACTIVE) or approved."""
    if o.writer == REACTIVATION:
        return _audits("organisation.status_changed", o.id, new_state=ACTIVE)
    return _audits("organisation.approved", o.id)


def _signed_in(o) -> list[str | None]:
    """The reasons of the signer's auth.login records."""
    return [a.reason for a in _audits("auth.login", o.signer.id)]


def _winner(o, r: dict) -> str:
    """Which request of the pair took the organisation row first, read from the answers and the sign-in's record."""
    if o.writer == REACTIVATION:
        return SIGN_IN if r[SIGN_IN].status_code == 403 else REACTIVATION
    return SIGN_IN if _signed_in(o) == [PENDING_REASON] else APPROVAL


def _check(t, o, r: dict, winner: str) -> None:
    """What the database holds once both requests finished and `winner` took the organisation row first: the status
    change once, with its confirmation; the sign-in's session and record once, or its refusal once; a repeated request
    changes nothing."""
    from app.auth import ORGANISATION_SUSPENDED
    codes = {op: resp.status_code for op, resp in r.items()}
    assert r[o.writer].json()["status"] == ACTIVE and _column("Tenant", o.id, "status") == ACTIVE
    changed = _changed(o)
    assert len(changed) == 1 and changed[0].prior_state == PAIRS[o.name][1] and changed[0].new_state == ACTIVE
    assert changed[0].actor_id == t.supers[0]["id"] and changed[0].tenant_id == o.id
    if o.writer == REACTIVATION:
        assert _confirmations(o, "organisation.status") == 2  # the suspension that set the scene, and this one
        assert _retry_records(o) == 1
        if winner == SIGN_IN:  # refused: the organisation was still suspended; no session, the refusal recorded once
            assert codes == {SIGN_IN: 403, REACTIVATION: 200} and r[SIGN_IN].json()["detail"] == ORGANISATION_SUSPENDED
            assert _signed_in(o) == [] and _live(o.signer.id) == 0
            assert len(_audits("auth.login_refused_suspended", o.signer.id)) == 1
        else:
            assert codes == {REACTIVATION: 200, SIGN_IN: 200}, r
            assert _signed_in(o) == [None] and _live(o.signer.id) == 1
            assert _audits("auth.login_refused_suspended", o.signer.id) == []
        # The same reactivation again, with its Idempotency-Key: the stored answer; no second change or record.
        again = _call(t, o, REACTIVATION)()
        assert again.status_code == 200 and again.headers.get("Idempotent-Replayed") == "true", again.text
        assert len(_changed(o)) == 1 and _retry_records(o) == 1
    else:
        assert codes == {APPROVAL: 200, SIGN_IN: 200}, r
        assert _confirmations(o, "organisation.review") == 1
        # Signed in while the review was open (the session stays: an approval ends none), or after the approval.
        assert _signed_in(o) == ([PENDING_REASON] if winner == SIGN_IN else [None]) and _live(o.signer.id) == 1
        again = _call(t, o, APPROVAL)()  # decided already: refused, nothing written
        assert again.status_code == 409 and len(_changed(o)) == 1, again.text
    # Either way the person can now sign in to an active organisation.
    assert _login(t.api, o.signer.email)().status_code == 200


# ============================================================================================================== tests
@pytest.mark.parametrize("name,first,second,gate", list(_forced_cases()))
def test_forced_overlap(t, name, first, second, gate):
    """`first` is held right after it takes its `gate` lock; `second` waits for it at the organisation row (pg_locks),
    an unrelated organisation's write is queued behind them; then all finish in order, with no deadlock. At the record
    sequence, the first already holds the organisation row."""
    o = _organisation(t, name)
    calls = {first: _call(t, o, first), second: _call(t, o, second)}
    other = _unrelated(t)
    with Gate(GATES[gate]) as g:
        one = g.start(calls[first])
        assert g.held.wait(60), one.response and one.response.text
        # What the holder has: the organisation row (written by a status change, FOR SHARE by a sign-in) and, held at
        # the record sequence, that too.
        assert _holds(g.pid, "org_tenant", "RowShareLock" if first == SIGN_IN else "RowExclusiveLock")
        if gate == SEQ:
            assert _holds(g.pid, "platform_record_sequence", "RowExclusiveLock")
        two = g.start(calls[second])
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked, f"{second} never waited for {first}: {two.done().text}"
        assert _waits_for_row_of(blocked[0]) == "org_tenant"  # never for the record sequence, never for anything else
        assert not _holds(blocked[0], "platform_record_sequence", "RowExclusiveLock")
        third = Request(other.call)
        if gate == SEQ:  # the unrelated write queues behind the holder of the record sequence, and only there
            assert len(_blocked_by(g.pid, at_least=2, alive=third.is_alive)) == 2
    r = {first: one.done(), second: two.done()}
    assert third.done().status_code == 200, third.response.text
    assert _stored(other.org, other.name) == (1, 1)
    _quiet()
    assert _winner(o, r) == first
    _check(t, o, r, first)


@pytest.mark.parametrize("name", list(PAIRS))
def test_unforced_overlap(t, name):
    """Both requests and an unrelated organisation's write sent at the same moment, ROUNDS times: whichever takes the
    organisation row first, the other gets its answer for that order, nothing is written twice, nothing deadlocks."""
    from app import ratelimit
    seen = set()
    for _ in range(ROUNDS):
        ratelimit.reset()
        o = _organisation(t, name)
        calls = {o.writer: _call(t, o, o.writer), SIGN_IN: _call(t, o, SIGN_IN)}
        other = _unrelated(t)
        start = threading.Barrier(3)
        sent = {op: Request(lambda f=f: (start.wait(30), f())[1]) for op, f in {**calls, "other": other.call}.items()}
        r = {op: req.done() for op, req in sent.items()}
        assert r.pop("other").status_code == 200 and _stored(other.org, other.name) == (1, 1)
        _quiet()
        winner = _winner(o, r)
        seen.add(winner)
        _check(t, o, r, winner)
    assert seen <= {PAIRS[name][0], SIGN_IN}


ADMINS, SESSIONS = "organisation admin lock", "sessions ended"
REJECTION, SUSPENSION, RENAME = "rejection", "suspension", "rename"


def _kind_of(statement: str, parameters) -> str | None:
    if "pg_advisory_xact_lock(" in statement and "|organisation-admins|" in str(parameters):
        return ADMINS
    for kind, pattern in ((ORG, ORG_ROW), (SEQ, SEQUENCE), (SESSIONS, re.compile(r"^\s*UPDATE auth_session\b"))):
        if pattern.search(statement):
            return kind
    return None


TRACES = [(REACTIVATION, SUSPENDED, 200, (ADMINS, ORG, SEQ)),
          (APPROVAL, PENDING, 200, (ADMINS, ORG, SEQ)),
          (REJECTION, PENDING, 200, (ADMINS, ORG, SEQ, SESSIONS)),
          (SUSPENSION, ACTIVE, 200, (ADMINS, ORG, SEQ, SESSIONS)),
          (RENAME, ACTIVE, 200, (ORG, SEQ)),
          (SIGN_IN, ACTIVE, 200, (ORG, SEQ)),
          (SIGN_IN, PENDING, 200, (ORG, SEQ)),
          (SIGN_IN, SUSPENDED, 403, (ORG, SEQ)),
          (SIGN_IN, "REJECTED", 403, (ORG, SEQ))]


@pytest.mark.parametrize("op,start,expected,locks", TRACES, ids=[f"{op} ({start})" for op, start, _, _ in TRACES])
def test_each_request_takes_its_locks_in_order(t, op, start, expected, locks):
    """The order, as PostgreSQL receives the statements: a status change takes the organisation's admin lock, then the
    organisation row, then the record sequence, then (suspension, rejection) the sessions; a rename and a sign-in (also
    one refused) the organisation row, then the record sequence. No request takes the organisation row for the first
    time after the record sequence."""
    from app.db import engine
    o = _org()
    if start != ACTIVE:
        _set_status(o.id, start)
    call = {REACTIVATION: lambda: _status_change(t, o, ACTIVE), APPROVAL: lambda: _review(t, o, "APPROVE"),
            REJECTION: lambda: _review(t, o, "REJECT"), SUSPENSION: lambda: _status_change(t, o, SUSPENDED),
            RENAME: lambda: _confirmed(t.api, t.client, t.supers[0], "PATCH", f"/api/platform/organisations/{o.id}",
                                       {"legal_name": f"Renamed {TAG} {next(_n)}"}),
            SIGN_IN: lambda: _login(t.api, o.m.email)}[op]()
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        kind = _kind_of(statement, parameters)
        if kind and kind not in taken:
            taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code == expected, r.text
    assert tuple(taken) == locks


@pytest.mark.parametrize("name", list(PAIRS))
@pytest.mark.parametrize("failing", ["status change", SIGN_IN])
def test_a_failed_request_leaves_nothing_and_the_other_goes_on(t, name, failing):
    """One request fails after it took both locks (at the record sequence) while the other waits for it at the
    organisation row: the failed one is rolled back whole (no status change, no session, no audit record, no retry
    record, no confirmation recorded), the waiter goes on as if it ran alone, and the failed request sent again
    completes."""
    from app.auth import ORGANISATION_SUSPENDED
    o = _organisation(t, name)
    first = o.writer if failing == "status change" else SIGN_IN
    second = SIGN_IN if first == o.writer else o.writer
    calls = {first: _call(t, o, first), second: _call(t, o, second)}
    with Gate(SEQUENCE, fail=True) as g:
        one = g.start(calls[first])
        assert g.held.wait(60)
        two = g.start(calls[second])
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked and _waits_for_row_of(blocked[0]) == "org_tenant"
    assert one.code == 500
    _quiet()
    if first == o.writer:
        # Nothing of the status change: still suspended / under review, no record, no confirmation, no retry record.
        assert _column("Tenant", o.id, "status") == PAIRS[name][1] and _changed(o) == []
        assert _confirmations(o, "organisation.status" if o.writer == REACTIVATION else "organisation.review") == \
            (1 if o.writer == REACTIVATION else 0)
        if o.writer == REACTIVATION:
            assert _retry_records(o) == 0
            assert two.code == 403 and two.response.json()["detail"] == ORGANISATION_SUSPENDED
            assert _signed_in(o) == [] and len(_audits("auth.login_refused_suspended", o.signer.id)) == 1
        else:
            assert two.code == 200 and _signed_in(o) == [PENDING_REASON]
        # The same change again (its Idempotency-Key unused, so it is carried out, not replayed).
        again = _call(t, o, o.writer)()
        assert again.status_code == 200 and again.headers.get("Idempotent-Replayed") is None, again.text
        assert len(_changed(o)) == 1 and _column("Tenant", o.id, "status") == ACTIVE
    else:
        # Nothing of the sign-in: no session, no record of it or of a refusal; the status change went ahead.
        assert two.code == 200 and len(_changed(o)) == 1 and _column("Tenant", o.id, "status") == ACTIVE
        assert _signed_in(o) == [] and _live(o.signer.id) == 0
        assert _audits("auth.login_refused_suspended", o.signer.id) == []
    r = _login(t.api, o.signer.email)()
    assert r.status_code == 200, r.text
    assert _live(o.signer.id) == (2 if first == o.writer and o.writer == APPROVAL else 1)


def test_status_decisions_answer_as_before(client, supers):
    """The status is written earlier; no answer changes (both databases): a reactivation and an approval make the
    organisation ACTIVE once, recorded once with its prior status; the same change again is refused and writes nothing;
    its people sign in afterwards; a rejection still ends the sessions of the organisation's people."""
    from app import ratelimit
    from app.auth import ORGANISATION_REJECTED
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers)
    o = _org()
    assert _status_change(t, o, SUSPENDED)().status_code == 200
    r = _status_change(t, o, ACTIVE)()
    assert r.status_code == 200 and r.json()["status"] == ACTIVE, r.text
    assert [(a.prior_state, a.new_state) for a in _audits("organisation.status_changed", o.id)] == \
        [(ACTIVE, SUSPENDED), (SUSPENDED, ACTIVE)]
    r = _status_change(t, o, ACTIVE)()
    assert r.status_code == 409 and len(_audits("organisation.status_changed", o.id)) == 2, r.text
    assert _login(client, o.m.email)().status_code == 200

    o = _org()
    _set_status(o.id, PENDING)
    r = _review(t, o, "APPROVE")()
    assert r.status_code == 200 and r.json()["status"] == ACTIVE, r.text
    assert [(a.prior_state, a.new_state) for a in _audits("organisation.approved", o.id)] == [(PENDING, ACTIVE)]
    r = _review(t, o, "APPROVE")()
    assert r.status_code == 409 and len(_audits("organisation.approved", o.id)) == 1, r.text
    assert _login(client, o.a.email)().status_code == 200

    o = _org()
    _set_status(o.id, PENDING)
    assert _login(client, o.a.email)().status_code == 200 and _live(o.a.id) == 1
    r = _review(t, o, "REJECT")()
    assert r.status_code == 200 and r.json()["status"] == "REJECTED", r.text
    assert _live(o.a.id) == 0
    r = _login(client, o.a.email)()
    assert r.status_code == 403 and r.json()["detail"] == ORGANISATION_REJECTED, r.text
    ratelimit.reset()
