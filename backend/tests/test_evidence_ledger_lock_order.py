"""One lock order for evidence ledger writes (P0, 16 December 2026): the cell's record sequence, then the tenant's ledger
head.

The defect: a capture (evidence upload) takes the record sequence for its record_seq and then appends MANIFEST_CREATED
under the tenant's ledger-head lock; an invalidation (and verification, supersession, erasure) appended under the head
lock first and took the record sequence after it, for its outbox event. An upload and an invalidation of the same
organisation each waited for the other and PostgreSQL failed one (40P01), in each order.

The order now (engines/evidence.py append_ledger_event): every append takes the record sequence (app/platform.py
lock_record_seq) before the head, so every ledger write takes them in the same order.

Every overlap is real: API requests on their own PostgreSQL connections. The first is stopped inside its transaction
right after it takes the record sequence or the ledger head; the second is let go, and the test waits until PostgreSQL
reports it blocked by the first (pg_blocking_pids) and reads from pg_locks what each holds and waits for; an unrelated
organisation's write is queued behind them. Then both are answered, the ledger is contiguous and verifies, each ledger
event and outbox event is there exactly once, a repeated upload changes nothing, and no lock is held or awaited. Any
deadlock PostgreSQL reports to an API transaction fails the test (``deadlocks``).
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text

from test_lock_order_concurrency import (LEDGER_HEAD, REASON, SEQUENCE, Gate, Request, _org, _person, _save,  # noqa: F401
                                         _session, _stored, _waits_for_row_of, api, deadlocks, pg)

TAG = secrets.token_hex(3)
_n = iter(range(100_000))
ROUNDS = 5

UPLOAD, INVALIDATE = "upload", "invalidation"
SEQ, HEAD = "record sequence", "ledger head"
GATES = {SEQ: SEQUENCE, HEAD: LEDGER_HEAD}


def _forced_cases():
    for first, second in ((UPLOAD, INVALIDATE), (INVALIDATE, UPLOAD)):
        for gate in (SEQ, HEAD):
            yield pytest.param(first, second, gate, id=f"{first} first, held at its {gate}")


# ============================================================================================================== locks
def _holds(pid: int, table: str) -> bool:
    """Whether backend `pid` holds a row lock intent on `table` (granted): it has written or locked one of its rows."""
    from app.db import AdminSession
    with AdminSession() as admin:
        return admin.execute(text("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE l.pid = :p "
                                  "AND c.relname = :t AND l.granted AND l.mode IN ('RowShareLock', 'RowExclusiveLock')"),
                             {"p": pid, "t": table}).scalar_one() > 0


def _blocked_by(holder: int, *, at_least: int, alive, queued_behind: int | None = None) -> list[int]:
    """The backends PostgreSQL reports blocked by `holder` (pg_blocking_pids), or by `queued_behind` (a request already
    waiting for the same row: one queued after it is reported blocked by it), once there are `at_least` of them or no
    request is still running."""
    from app.db import AdminSession
    deadline = time.monotonic() + 30
    found: list[int] = []
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            found = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid)) OR "
                                       ":w = ANY(pg_blocking_pids(pid)) ORDER BY backend_start"),
                                  {"h": holder, "w": queued_behind or holder}).scalars().all()
            if len(found) >= at_least:
                break
            admin.rollback()
            time.sleep(0.005)
    return found


def _quiet() -> None:
    """No backend waits for any lock; none holds the record sequence or a ledger head any more."""
    from app.db import AdminSession
    with AdminSession() as admin:
        assert admin.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one() == 0
        assert admin.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE c.relname IN "
            "('evidence_tenant_ledger_head', 'platform_record_sequence') AND l.mode IN "
            "('RowShareLock', 'RowExclusiveLock')")).scalar_one() == 0


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api)
    ratelimit.reset()


def _organisation(api) -> SimpleNamespace:
    """A fresh organisation with a control owner (two sessions), a CCO and an internal auditor, and one evidence item
    already captured (its ledger head exists)."""
    from app.db import AdminSession
    o = _org()
    with AdminSession() as db:
        o.cco = _person(db, o.id, ["CCO"])
        o.auditor = _person(db, o.id, ["INTERNAL_AUDIT"])
        db.commit()
    o.h1, o.h2 = _session(o.c.id).headers, _session(o.c.id).headers
    o.cco_h, o.auditor_h = _session(o.cco.id).headers, _session(o.auditor.id).headers
    r = _upload(api, o, o.h1, f"Existing {TAG} {next(_n)}")()
    assert r.status_code == 200, r.text
    o.existing = r.json()["evidence_id"]
    return o


def _upload(api, o, headers: dict, title: str, key: str | None = None):
    now = datetime.now(timezone.utc)
    data = {"entity_id": o.entity, "title": title, "coverage_from": now.isoformat(),
            "coverage_to": (now + timedelta(days=1)).isoformat()}
    if key:
        data["idempotency_key"] = key
    content = f"evidence {title}"
    return lambda: api.post("/api/evidence/upload", headers=headers, files={"file": ("e.txt", content, "text/plain")},
                            data=data)


def _invalidate(api, o, evidence_id: str):
    return lambda: api.post(f"/api/evidence/{evidence_id}/invalidate", headers=o.h2, json=REASON)


def _calls(t, o) -> dict:
    o.title, o.key = f"New {TAG} {next(_n)}", f"upload-{TAG}-{next(_n)}"
    return {UPLOAD: _upload(t.api, o, o.h1, o.title, o.key), INVALIDATE: _invalidate(t.api, o, o.existing)}


def _unrelated(t) -> SimpleNamespace:
    o = _org()
    name = f"Unrelated {TAG} {next(_n)}"
    return SimpleNamespace(org=o, name=name, call=_save(t.api, o, _session(o.m.id).headers, name))


# ============================================================================================================ outcome
def _ledger(o) -> SimpleNamespace:
    """The organisation's ledger: (seq, event type, evidence id) in order, whether the chain verifies, and its head."""
    from app.db import AdminSession
    from app.engines.evidence import verify_chain
    from app.models import EvidenceLedgerEvent, TenantLedgerHead
    with AdminSession() as db:
        events = [tuple(r) for r in db.execute(select(
            EvidenceLedgerEvent.ledger_seq, EvidenceLedgerEvent.event_type, EvidenceLedgerEvent.evidence_id).where(
            EvidenceLedgerEvent.tenant_id == o.id).order_by(EvidenceLedgerEvent.ledger_seq))]
        result = verify_chain(db, o.id)["result"]
        head = db.get(TenantLedgerHead, o.id).current_seq
        db.rollback()  # verify_chain notes the verified head; nothing of the check is kept
    return SimpleNamespace(events=events, result=result, head=head)


def _outbox(event_type: str, evidence_id: str | None) -> int:
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == event_type, OutboxEvent.aggregate_id == evidence_id)).scalar_one()


def _new_evidence(o) -> list[str]:
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        return list(db.execute(select(EvidenceArtifact.evidence_id).where(
            EvidenceArtifact.tenant_id == o.id, EvidenceArtifact.title == o.title)).scalars())


def _objects() -> int:
    from app.engines.evidence import OBJECT_DIR
    return len(list(OBJECT_DIR.glob("*.bin")))


def _check(t, o, r: dict, winner: str) -> None:
    """Both answered; the ledger holds the existing capture, then the winner's event, then the other's, contiguous and
    verifying; each ledger and outbox event once; the same upload again returns the same evidence, writing nothing."""
    assert {op: resp.status_code for op, resp in r.items()} == {UPLOAD: 200, INVALIDATE: 200}, r
    new = r[UPLOAD].json()["evidence_id"]
    assert r[INVALIDATE].json()["lifecycle"] == "INVALIDATED" and _new_evidence(o) == [new]
    ledger = _ledger(o)
    mine = {UPLOAD: (2 if winner == UPLOAD else 3, "MANIFEST_CREATED", new),
            INVALIDATE: (2 if winner == INVALIDATE else 3, "INVALIDATED", o.existing)}
    assert ledger.events == [(1, "MANIFEST_CREATED", o.existing), *sorted(mine.values())], ledger.events
    assert ledger.result == "VERIFIED" and ledger.head == 3
    assert r[UPLOAD].json()["ledger_seq"] == mine[UPLOAD][0]
    assert _outbox("evidence.captured", new) == 1 and _outbox("evidence.invalidated", o.existing) == 1
    again = _upload(t.api, o, o.h1, o.title, o.key)()
    assert again.status_code == 200 and again.json()["evidence_id"] == new, again.text
    assert _ledger(o).events == ledger.events and _outbox("evidence.captured", new) == 1


# ============================================================================================================== tests
@pytest.mark.parametrize("first,second,gate", list(_forced_cases()))
def test_forced_overlap(t, first, second, gate):
    """`first` is held right after it takes its `gate` lock; `second` waits for it at the record sequence (pg_locks),
    holding no ledger head; an unrelated organisation's write queues behind the holder of the record sequence; then all
    finish, with no deadlock. Held at the ledger head, the first already holds the record sequence."""
    o = _organisation(t.api)
    calls = _calls(t, o)
    other = _unrelated(t)
    with Gate(GATES[gate]) as g:
        one = g.start(calls[first])
        assert g.held.wait(60), one.response and one.response.text
        assert _holds(g.pid, "platform_record_sequence")
        if gate == HEAD:
            assert _holds(g.pid, "evidence_tenant_ledger_head")
        two = g.start(calls[second])
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked, f"{second} never waited for {first}: {two.done().text}"
        assert _waits_for_row_of(blocked[0]) == "platform_record_sequence"
        assert not _holds(blocked[0], "evidence_tenant_ledger_head")
        third = Request(other.call)  # queues for the record sequence behind both
        assert len(_blocked_by(g.pid, at_least=2, alive=third.is_alive, queued_behind=blocked[0])) == 2
    r = {first: one.done(), second: two.done()}
    assert third.done().status_code == 200, third.response.text
    assert _stored(other.org, other.name) == (1, 1)
    _quiet()
    _check(t, o, r, first)


def test_unforced_overlap(t):
    """An upload, an invalidation of the same organisation and an unrelated organisation's write sent at the same moment,
    ROUNDS times: whichever appends first, both are answered, the ledger verifies, nothing is written twice."""
    seen = set()
    for _ in range(ROUNDS):
        o = _organisation(t.api)
        calls = _calls(t, o)
        other = _unrelated(t)
        start = threading.Barrier(3)
        sent = {op: Request(lambda f=f: (start.wait(30), f())[1]) for op, f in {**calls, "other": other.call}.items()}
        r = {op: req.done() for op, req in sent.items()}
        assert r.pop("other").status_code == 200 and _stored(other.org, other.name) == (1, 1)
        _quiet()
        winner = UPLOAD if r[UPLOAD].status_code == 200 and r[UPLOAD].json()["ledger_seq"] == 2 else INVALIDATE
        seen.add(winner)
        _check(t, o, r, winner)
    assert seen <= {UPLOAD, INVALIDATE}


ROUTES = ("upload", "verify", "supersede", "invalidate", "hold", "release-hold", "erase")


@pytest.mark.parametrize("route", ROUTES)
def test_each_ledger_write_takes_the_record_sequence_before_the_head(t, route):
    """Every route that appends to the ledger takes the record sequence first and the tenant's ledger head after it, as
    PostgreSQL receives the statements."""
    from app.db import engine
    api = t.api
    o = _organisation(api)
    eid = o.existing
    if route == "release-hold":
        assert api.post(f"/api/evidence/{eid}/hold", headers=o.cco_h, json=REASON).status_code == 200
    if route == "supersede":
        successor = _upload(api, o, o.h1, f"Successor {TAG} {next(_n)}")().json()["evidence_id"]
    call = {"upload": _upload(api, o, o.h1, f"Traced {TAG} {next(_n)}"),
            "verify": lambda: api.post(f"/api/evidence/{eid}/verify", headers=o.auditor_h),
            "supersede": lambda: api.post(f"/api/evidence/{eid}/supersede", headers=o.h1,
                                          json={**REASON, "successor_evidence_id": successor}),
            "invalidate": _invalidate(api, o, eid),
            "hold": lambda: api.post(f"/api/evidence/{eid}/hold", headers=o.cco_h, json=REASON),
            "release-hold": lambda: api.post(f"/api/evidence/{eid}/release-hold", headers=o.cco_h, json=REASON),
            "erase": lambda: api.post(f"/api/evidence/{eid}/erase", headers=o.cco_h, json=REASON)}[route]
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        for kind, pattern in ((SEQ, SEQUENCE), (HEAD, LEDGER_HEAD)):
            if pattern.search(statement) and kind not in taken:
                taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code == 200, r.text
    assert taken == [SEQ, HEAD]
    assert _ledger(o).result == "VERIFIED"


@pytest.mark.parametrize("failing", [UPLOAD, INVALIDATE])
def test_a_failed_ledger_write_leaves_nothing_and_the_other_goes_on(t, failing):
    """One request fails after it took both locks (at the ledger head) while the other waits for it at the record
    sequence: the failed one leaves nothing (no artifact, stored payload, ledger event or outbox event); the waiter is
    appended next, the ledger stays contiguous and verifies; the failed request sent again succeeds."""
    o = _organisation(t.api)
    calls = _calls(t, o)
    other = UPLOAD if failing == INVALIDATE else INVALIDATE
    objects = _objects()
    with Gate(LEDGER_HEAD, fail=True) as g:
        one = g.start(calls[failing])
        assert g.held.wait(60)
        two = g.start(calls[other])
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked and _waits_for_row_of(blocked[0]) == "platform_record_sequence"
    assert (one.code, two.code) == (500, 200), two.response.text
    _quiet()
    ledger = _ledger(o)
    assert ledger.result == "VERIFIED" and ledger.head == 2
    if failing == UPLOAD:
        assert _new_evidence(o) == [] and _objects() == objects  # the stored payload of the failed capture is removed
        assert ledger.events == [(1, "MANIFEST_CREATED", o.existing), (2, "INVALIDATED", o.existing)]
    else:
        new = two.response.json()["evidence_id"]
        assert _objects() == objects + 1 and _outbox("evidence.invalidated", o.existing) == 0
        assert ledger.events == [(1, "MANIFEST_CREATED", o.existing), (2, "MANIFEST_CREATED", new)]
    r = calls[failing]()
    assert r.status_code == 200, r.text
    ledger = _ledger(o)
    assert ledger.result == "VERIFIED" and [s for s, _, _ in ledger.events] == [1, 2, 3]
    assert _outbox("evidence.invalidated", o.existing) == 1 and len(_new_evidence(o)) == 1


def test_ledger_writes_answer_as_before(client):
    """The record sequence is taken earlier; no answer changes (both databases): uploads, an invalidation, a verification,
    a legal hold placed and released and an erasure each append their event once, in order; the chain verifies."""
    o = _organisation(client)
    eid = o.existing
    second = _upload(client, o, o.h1, f"Second {TAG} {next(_n)}")().json()["evidence_id"]
    r = _invalidate(client, o, eid)()
    assert r.status_code == 200 and r.json()["lifecycle"] == "INVALIDATED", r.text
    r = client.post(f"/api/evidence/{second}/verify", headers=o.auditor_h)
    assert r.status_code == 200 and r.json()["result"] == "VERIFIED", r.text
    for step in ("hold", "release-hold"):
        assert client.post(f"/api/evidence/{second}/{step}", headers=o.cco_h, json=REASON).status_code == 200
    r = client.post(f"/api/evidence/{eid}/erase", headers=o.cco_h, json=REASON)
    assert r.status_code == 200 and r.json()["payload_available"] is False, r.text
    ledger = _ledger(o)
    assert ledger.events == [(1, "MANIFEST_CREATED", eid), (2, "MANIFEST_CREATED", second), (3, "INVALIDATED", eid),
                             (4, "VERIFIED", second), (5, "HOLD_PLACED", second), (6, "HOLD_RELEASED", second),
                             (7, "ERASE_REQUESTED", eid), (8, "PAYLOAD_ERASED", eid)]
    assert ledger.result == "VERIFIED" and ledger.head == 8
    for kind, evidence_id in (("evidence.captured", eid), ("evidence.captured", second),
                              ("evidence.invalidated", eid), ("evidence.verified", second), ("evidence.erased", eid)):
        assert _outbox(kind, evidence_id) == 1, kind
