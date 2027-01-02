"""BR-18: handing recorded events on (app/event_delivery.py): the publisher, what an operator sees and can do, and the
effect-once step of a consumer. The contract of the events themselves is in tests/test_event_contract.py.

ZA-EVT-001 v1.0: §06 publisher (claim with SKIP LOCKED; a crash after the acknowledgement duplicates and never loses), §07
consumer inbox, EVT-REQ-003/-004 (at least once), -005 (effect once), -013 (order in one aggregate), -016 (the same event),
-018 (isolated replay), -019/-030/-031 (visible quarantine of one lane), -027 (an event grants nothing), -028 (critical
route), -029 (a failed delivery changes no fact), -038 (seen without payloads), -050 (never edited).

On PostgreSQL the publisher is a login of its own in the role migration 0007 made for it, so what it may read and write is
the database's decision and not this code's. No broker is chosen: `Box` below stands in for one."""
from __future__ import annotations

import json
import logging
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

TA, TB = "tenant-zoiko-group", "tenant-authz-b"
TAG = secrets.token_hex(4)
STANDARD, CRITICAL = "domain.standard", "security.critical"


class Box:
    """A broker for the tests: keeps what it is given, and fails as told: `fails` maps an aggregate to what it raises."""

    def __init__(self, fails=None):
        self.got, self.fails = [], fails or {}

    def publish(self, route, ordering_key, event_id, body):
        error = self.fails.get(ordering_key.partition(":")[2]) or self.fails.get("*")
        if error:
            raise error
        self.got.append((route, ordering_key, event_id, json.loads(body)))

    @property
    def ids(self):
        return [x[2] for x in self.got]


@pytest.fixture(scope="module")
def publisher(client):
    """Sessions of the publisher: on PostgreSQL a login that only this module has, removed afterwards."""
    from app.db import DATABASE_URL, IS_POSTGRES, SessionLocal, _make_engine, admin_engine
    from sqlalchemy.engine import make_url
    if not IS_POSTGRES:
        yield SessionLocal
        return
    login, password = f"za_test_publisher_{TAG}", secrets.token_urlsafe(24)
    with admin_engine.begin() as c:
        c.exec_driver_sql(f"CREATE ROLE {login} LOGIN PASSWORD '{password}'")
        c.exec_driver_sql(f"GRANT assure_outbox_publisher TO {login} WITH INHERIT TRUE, SET FALSE")
    engine = _make_engine(make_url(DATABASE_URL).set(username=login, password=password).render_as_string(hide_password=False))
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()
        with admin_engine.begin() as c:
            c.exec_driver_sql(f"DROP ROLE {login}")


@pytest.fixture(autouse=True)
def _nothing_waiting(client):
    """Each test starts with every earlier event delivered."""
    from app.db import AdminSession
    from app.models import OutboxEvent, utcnow
    with AdminSession() as db:
        db.execute(update(OutboxEvent).where(OutboxEvent.published_at.is_(None)).values(published_at=utcnow()))
        db.commit()


def _record(*aggregates, tenant=TA, event_type="obligation.occurrence_scheduled", aggregate_type="ObligationOccurrence",
            payload=None, one_batch=False) -> list[str]:
    from app.db import AdminSession
    from app.platform import emit, next_record_seq
    with AdminSession() as db:
        seq = next_record_seq(db) if one_batch else None
        out = [emit(db, event_type=event_type, aggregate_type=aggregate_type, aggregate_id=a, tenant_id=tenant,
                    record_seq=seq, payload=payload or {"obligation_lineage_id": "lineage-1", "due_at": "2027-01-01"}).event_id
               for a in aggregates]
        db.commit()
    return out


def _critical(aggregate, tenant=TA):
    return _record(aggregate, tenant=tenant, event_type="evidence.integrity_failed", aggregate_type="Integrity",
                   payload={"scope": "EVIDENCE", "failed_checks": ["PLAINTEXT_HMAC"], "incident_id": "issue-1"})


def _rows(*ids):
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        found = {e.event_id: e for e in db.execute(select(OutboxEvent).where(OutboxEvent.event_id.in_(ids))).scalars()}
    return [found[i] for i in ids]


def _set(event_id, **values):
    """Straight into the table, as nothing in the application can."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        db.execute(update(OutboxEvent).where(OutboxEvent.event_id == event_id).values(**values))
        db.commit()


def _run(publisher, box, **kw):
    from app.event_delivery import publish_due
    with publisher() as db:
        return publish_due(db, box, **kw)


def _new() -> str:
    return str(uuid.uuid4())


# ------------------------------------------------------------------------------------------------ delivery
def test_what_was_recorded_is_delivered_once_as_it_was_recorded(publisher):
    from app import events
    a, b = _new(), _new()
    ids = _record(a, b) + _record(a, tenant=TB)
    before = _rows(*ids)
    box = Box()
    assert _run(publisher, box) == {CRITICAL: {}, STANDARD: {"delivered": 3}}
    assert sorted(box.ids) == sorted(ids)
    for route, key, eid, body in box.got:
        [row] = [r for r in before if r.event_id == eid]
        assert route == STANDARD and key == f"ObligationOccurrence:{row.aggregate_id}"
        assert body == json.loads(json.dumps(events.envelope(row))) and body["tenantid"] == row.tenant_id
    after = _rows(*ids)
    assert all(r.published_at and r.attempts == 1 for r in after)
    assert [events.envelope(r) for r in after] == [events.envelope(r) for r in before]
    again = Box()
    assert _run(publisher, again) == {CRITICAL: {}, STANDARD: {}} and again.got == []


def test_uncommitted_changes_are_not_delivered(publisher):
    from app.db import IS_POSTGRES, AdminSession
    from app.platform import emit
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # SQLite lets one transaction write at a time
    agg = _new()
    with AdminSession() as db:
        emit(db, event_type="obligation.occurrence_scheduled", aggregate_type="ObligationOccurrence", aggregate_id=agg,
             tenant_id=TA, payload={"obligation_lineage_id": "lineage-1", "due_at": "2027-01-01"})
        db.flush()
        box = Box()
        assert _run(publisher, box)[STANDARD] == {} and box.got == []  # EVT-REQ-002
        db.rollback()
    assert _run(publisher, box)[STANDARD] == {} and box.got == []


@pytest.mark.parametrize("one_batch", [False, True])
def test_one_aggregates_events_keep_their_order(publisher, one_batch, monkeypatch):
    from app import event_delivery
    monkeypatch.setattr(event_delivery, "BATCH", 3)
    a, b = _new(), _new()
    ids = _record(a, b, a, b, a, a, a, one_batch=one_batch)
    box = Box()
    assert _run(publisher, box)[STANDARD] == {"delivered": 7}
    for agg in (a, b):
        assert [i for _, key, i, _ in box.got if key.endswith(agg)] == [
            i for i, r in zip(ids, _rows(*ids)) if r.aggregate_id == agg]


def test_a_limit_is_kept_and_the_rest_follows(publisher):
    ids, box = _record(*(_new() for _ in range(5))), Box()
    assert _run(publisher, box, limit=2)[STANDARD] == {"delivered": 2}
    assert _run(publisher, box)[STANDARD] == {"delivered": 3}
    assert box.ids == ids


# ------------------------------------------------------------------------------------------------ failures
def test_a_transport_that_is_down_delays_everything_and_loses_nothing(publisher, caplog):
    from app import events
    from app.platform import ensure_utc
    ids = _record(_new(), _new(), _new())
    rows, now = _rows(*ids), datetime.now(timezone.utc)
    down = Box({"*": ConnectionError("broker said: obligation_lineage_id=lineage-1")})
    with caplog.at_level(logging.WARNING, logger="zoiko.events"):
        assert _run(publisher, down)[STANDARD] == {"failed": 1}  # it is not asked again for each of the others
    [line] = caplog.messages
    assert ids[0] in line and "ConnectionError" in line and "lineage-1" not in line  # EVT-REQ-038
    first, *others = _rows(*ids)
    assert first.attempts == 1 and timedelta(seconds=20) < ensure_utc(first.available_at) - now < timedelta(seconds=60)
    assert all(r.attempts == 0 and ensure_utc(r.available_at) <= datetime.now(timezone.utc) and not r.published_at
               for r in others)
    box = Box()
    assert _run(publisher, box)[STANDARD] == {"delivered": 2} and box.ids == ids[1:]  # the first is not due yet
    _set(ids[0], available_at=now)
    assert _run(publisher, box)[STANDARD] == {"delivered": 1}
    assert box.got[-1][3] == json.loads(json.dumps(events.envelope(rows[0]))) and _rows(ids[0])[0].attempts == 2


def test_the_waits_grow_to_an_hour_and_never_end(publisher):
    from app.platform import ensure_utc
    [eid] = _record(_new())
    down, waits = Box({"*": TimeoutError()}), []
    for attempt in (1, 2, 3, 8, 9, 5000):
        now = datetime.now(timezone.utc)
        _set(eid, attempts=attempt - 1, available_at=now)
        assert _run(publisher, down)[STANDARD] == {"failed": 1}
        [row] = _rows(eid)
        assert row.attempts == attempt and row.published_at is None
        waits.append((ensure_utc(row.available_at) - now).total_seconds())
    for wait, nominal in zip(waits, (30, 60, 120, 3600, 3600, 3600)):
        assert 0.75 * nominal < wait < 1.25 * nominal + 5, waits


def test_a_publisher_that_dies_after_the_broker_took_an_event_sends_it_again(publisher):
    """§06 "Crash after broker ack but before published_at may duplicate delivery", and EVT-REQ-043: never a silent loss."""
    class Dies(Box):
        def publish(self, *a):
            super().publish(*a)
            raise KeyboardInterrupt  # not an error it handles: the process is gone

    ids = _record(agg := _new(), agg)
    box = Dies()
    with pytest.raises(KeyboardInterrupt):
        _run(publisher, box)
    assert _rows(ids[0])[0].published_at is None
    other = Box()
    assert _run(publisher, other)[STANDARD] == {}  # claimed, and its later one waits for it
    _set(ids[0], available_at=datetime.now(timezone.utc))  # the claim runs out
    assert _run(publisher, other)[STANDARD] == {"delivered": 2}
    assert other.ids == ids and other.got[0][2:] == box.got[0][2:]  # the same event, byte for byte


def test_a_publisher_slower_than_its_claim_leaves_the_rest_to_others(publisher, monkeypatch):
    from app import event_delivery
    monkeypatch.setattr(event_delivery, "LEASE", timedelta(0))
    ids, box = _record(_new(), _new()), Box()
    monkeypatch.setattr(event_delivery, "_claim", _once(event_delivery._claim))
    assert _run(publisher, box)[STANDARD] == {} and box.got == []
    monkeypatch.undo()
    assert _run(publisher, box)[STANDARD] == {"delivered": 2} and box.ids == ids


def _once(claim):
    """The real claim for the first call on each route, then nothing."""
    seen = set()

    def once(db, route, n):
        if route in seen:
            return [], datetime.now(timezone.utc)
        seen.add(route)
        return claim(db, route, n)
    return once


@pytest.mark.parametrize("cause", ["contract", "refused"])
def test_an_event_that_cannot_be_delivered_holds_its_own_lane_only(publisher, cause, caplog):
    """EVT-REQ-030/-031, and §09: not repaired, not skipped, not retried for ever."""
    from app import event_delivery as ed
    bad, good = _new(), _new()
    ids = _record(bad, bad, good, good)
    fails = {}
    if cause == "contract":
        _set(ids[0], payload={**_rows(ids[0])[0].payload, "customer_name": "Jo Smith"})
    else:
        fails = {bad: ed.EventRefused("too large: Jo Smith")}
    box = Box(fails)
    with caplog.at_level(logging.ERROR, logger="zoiko.events"):
        assert _run(publisher, box)[STANDARD] == {"held": 1, "delivered": 2}
    assert box.ids == ids[2:] and ids[0] in caplog.text and "Smith" not in caplog.text
    assert _run(publisher, box)[STANDARD] == {}
    with publisher() as db:
        seen = ed.status(db)
    assert seen["routes"][STANDARD] == {"undelivered": 2, "held": 1, "tried_and_waiting": 0,
                                        "oldest_undelivered_seconds": seen["routes"][STANDARD]["oldest_undelivered_seconds"]}
    [held] = seen["held"]
    assert (held["event_id"], held["aggregate_id"], held["tenant_id"], held["keeps_back"]) == (ids[0], bad, TA, 1)
    assert held["why"] == ("obligation.occurrence_scheduled does not declare customer_name" if cause == "contract"
                           else "refused by the transport") and "Smith" not in json.dumps(seen)


def test_the_critical_route_goes_first_and_neither_route_waits_for_the_other(publisher):
    [normal], [urgent] = _record(_new()), _critical(_new())
    box = Box()
    assert _run(publisher, box) == {CRITICAL: {"delivered": 1}, STANDARD: {"delivered": 1}}
    assert [(r, i) for r, _, i, _ in box.got] == [(CRITICAL, urgent), (STANDARD, normal)]
    [normal], [urgent] = _record(ok := _new()), _critical(down := _new())
    box = Box({down: ConnectionError()})
    assert _run(publisher, box) == {CRITICAL: {"failed": 1}, STANDARD: {"delivered": 1}}
    box = Box({ok: ConnectionError()})
    [normal] = _record(ok)
    _set(urgent, available_at=datetime.now(timezone.utc))
    assert _run(publisher, box) == {CRITICAL: {"delivered": 1}, STANDARD: {"failed": 1}}


def test_what_is_not_for_delivery_stays_recorded_and_is_counted(publisher):
    """Uncatalogued names, a failed check recorded as evidence.verified, and events from before the contract."""
    from app import event_delivery as ed
    with publisher() as db:
        before = ed.status(db)["never_delivered"]
    ids = [*_record(_new(), event_type="subject.registered", aggregate_type="Subject", payload={"subject_type": "PRODUCT"}),
           *_record(_new(), event_type="evidence.verified", aggregate_type="EvidenceArtifact", payload={"result": "FAILED"}),
           *_record(_new())]
    _set(ids[2], payload={"obligation_lineage_id": "lineage-1"})
    [ok] = _record(_new(), event_type="evidence.verified", aggregate_type="EvidenceArtifact", payload={"result": "VERIFIED"})
    box = Box()
    assert _run(publisher, box)[STANDARD] == {"delivered": 1} and box.ids == [ok]
    assert all(r.published_at is None and r.attempts == 0 for r in _rows(*ids))
    with publisher() as db:
        seen = ed.status(db)
    assert seen["routes"][STANDARD]["undelivered"] == 0
    assert seen["never_delivered"] == {"not_in_the_catalogue": before["not_in_the_catalogue"] + 1,
                                       "recorded_before_the_contract": before["recorded_before_the_contract"] + 1}


# ------------------------------------------------------------------------------------------------ PostgreSQL: roles and concurrency
@pytest.fixture
def pg(publisher):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    return publisher


def test_the_publisher_can_write_the_delivery_of_an_event_and_nothing_else(pg):
    [eid] = _record(_new())
    for sql in ("UPDATE platform_outbox_event SET payload = '{}'", "DELETE FROM platform_outbox_event",
                "UPDATE platform_outbox_event SET event_type = 'x'", "SELECT * FROM evidence_artifact",
                "SELECT * FROM org_actor", "INSERT INTO platform_audit_event DEFAULT VALUES",
                "SELECT * FROM platform_idempotency_record", "SET ROLE assure_outbox_publisher"):
        with pg() as db, pytest.raises(DBAPIError) as refused:
            db.execute(text(sql))
        assert getattr(refused.value.orig, "sqlstate", None) == "42501", (sql, str(refused.value))
    with pg() as db:
        assert db.execute(text("SELECT count(*) FROM platform_outbox_event WHERE event_id = :e"), {"e": eid}).scalar() == 1


def test_the_application_cannot_deliver_another_organisations_events(pg):
    """The API's own role sees one organisation, whoever calls the publisher with it."""
    from app.db import SessionLocal, set_tenant_scope
    from app.event_delivery import publish_due, status
    mine, theirs = _record(_new()), _record(_new(), tenant=TB)
    box = Box()
    with SessionLocal() as db:
        assert publish_due(db, box) == {CRITICAL: {}, STANDARD: {}}  # no organisation: nothing at all
        set_tenant_scope(db, TA)
        assert status(db)["routes"][STANDARD]["undelivered"] == 1
        publish_due(db, box)
    assert box.ids == mine and _rows(*theirs)[0].published_at is None


def test_two_publishers_share_the_work_and_keep_the_order(pg, monkeypatch):
    from app import event_delivery
    monkeypatch.setattr(event_delivery, "BATCH", 4)
    lanes = [_new() for _ in range(6)]
    ids = _record(*(a for _ in range(8) for a in lanes))
    lock, got, start, errors = threading.Lock(), [], threading.Barrier(4), []

    class Shared:
        def publish(self, route, key, event_id, body):
            with lock:
                got.append((key, event_id))

    def work():
        try:
            start.wait(10)
            for _ in range(30):
                _run(pg, Shared())
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert errors == [] and sorted(i for _, i in got) == sorted(ids)  # each once: no claim ran out
    for n, a in enumerate(lanes):
        assert [i for key, i in got if key.endswith(a)] == ids[n::6]


# ------------------------------------------------------------------------------------------------ the operator
def test_an_operator_releases_a_held_event_and_that_is_on_record(publisher):
    from app import event_delivery as ed
    from app.db import AdminSession
    from app.models import AuditEvent
    ids = _record(agg := _new(), agg)
    payload = _rows(ids[0])[0].payload
    assert _run(publisher, Box({agg: ed.EventRefused()}))[STANDARD] == {"held": 1}
    with AdminSession() as db:
        ev = ed.release(db, event_id=ids[0], issued_by="Ops One", reason="the broker's size limit was raised")
        assert ev.payload == payload
        db.commit()
    box = Box()
    assert _run(publisher, box)[STANDARD] == {"delivered": 2} and box.ids == ids
    with AdminSession() as db:
        [a] = db.execute(select(AuditEvent).where(AuditEvent.object_id == ids[0])).scalars().all()
    assert (a.action, a.object_type, a.prior_state, a.new_state, a.tenant_id) == (
        "event.delivery_released", "OutboxEvent", "HELD", "DUE", None) and "Ops One" in a.reason
    with AdminSession() as db:
        for kw in ({"event_id": ids[0]}, {"event_id": "no-such-event"}, {"issued_by": " "}, {"reason": " x "}):
            with pytest.raises(ValueError):
                ed.release(db, **{"event_id": _record(_new())[0], "issued_by": "Ops One", "reason": "again", **kw})


def test_the_operator_command(publisher, capsys):
    from app import event_delivery as ed
    [eid] = _record(agg := _new())
    assert ed.main(["status"]) == 0
    seen = json.loads(capsys.readouterr().out)
    assert seen["routes"][STANDARD]["undelivered"] == 1 and seen["held"] == []
    _run(publisher, Box({agg: ed.EventRefused()}))
    assert ed.main(["status"]) == 3  # something needs a person
    assert json.loads(capsys.readouterr().out)["held"][0]["event_id"] == eid
    assert ed.main(["release", "--event-id", eid, "--issued-by", "Ops One", "--reason", "repaired"]) == 0
    assert ed.main(["status"]) == 0 and ed.main(["release", "--event-id", "x", "--issued-by", "Ops", "--reason", "why"]) == 2
    assert "Refused: there is no undelivered event" in capsys.readouterr().err


def test_the_operator_command_refuses_another_installation(publisher, monkeypatch, capsys):
    from app import event_delivery as ed
    monkeypatch.setenv("ZA_ENVIRONMENT", "nowhere")
    assert ed.main(["status"]) == 2
    assert "Refused" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------------ consumers
ACCEPTS = {"obligation.occurrence_created": 1}


@pytest.fixture
def effects(client):
    """A consumer's own effect: rows in the organisation's database, here its audit records of one name."""
    from app.db import SessionLocal, set_tenant_scope
    from app.event_delivery import Consumer, consume_once
    from app.models import AuditEvent
    from app.platform import audit
    name = f"test.effect_{secrets.token_hex(4)}"
    consumer = Consumer(f"probe-{TAG}-{secrets.token_hex(3)}", "test", ACCEPTS, replay_safe=True)

    class E:
        def apply(self, db, env):
            audit(db, action=name, object_type="Probe", object_id=env["aggregateid"][:36], tenant_id=env["tenantid"])

        def consume(self, env, *, tenant=TA, by=consumer, then=None, **kw):
            with SessionLocal() as db:
                set_tenant_scope(db, tenant)
                done = consume_once(db, by, env, self.apply, **kw)
                if then:
                    then()
                db.commit()
                return done

        def count(self):
            from app.db import AdminSession
            with AdminSession() as db:
                return len(db.execute(select(AuditEvent).where(AuditEvent.action == name)).scalars().all())
    E.consumer = consumer
    return E()


def _envelope(**change):
    from app import events
    [eid] = _record(_new())
    return {**json.loads(json.dumps(events.envelope(_rows(eid)[0]))), **change}


@pytest.mark.parametrize("times", [1, 2, 20])
def test_however_often_an_event_arrives_its_effect_happens_once(effects, times):
    env = _envelope()
    assert [effects.consume(env) for _ in range(times)] == [True] + [False] * (times - 1)
    assert effects.count() == 1


def test_a_consumer_that_fails_halfway_leaves_nothing_and_succeeds_on_the_next_delivery(effects):
    env = _envelope()

    def fail():
        raise RuntimeError("after the effect, before the commit")
    with pytest.raises(RuntimeError):
        effects.consume(env, then=fail)
    assert effects.count() == 0
    assert effects.consume(env) is True and effects.consume(env) is False and effects.count() == 1


def test_simultaneous_deliveries_have_one_effect(effects):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    env, start, out = _envelope(), threading.Barrier(5), []

    def work():
        start.wait(10)
        out.append(effects.consume(env))
    ts = [threading.Thread(target=work) for _ in range(5)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert sorted(out) == [False] * 4 + [True] and effects.count() == 1


def test_two_consumers_each_have_their_effect(effects):
    from app.event_delivery import Consumer
    env, second = _envelope(), Consumer(f"other-{secrets.token_hex(3)}", "test", ACCEPTS)
    assert effects.consume(env) and effects.consume(env, by=second)
    assert effects.count() == 2


@pytest.mark.parametrize("change, says", [
    ({"type": "com.zoiko.assure.issue.created"}, "not registered"), ({"type": "obligation.occurrence_created.x"}, "not registered"),
    ({"specversion": "0.3"}, "not registered"), ({"schemaversion": 2}, "does not support this major version"),
    ({"tenantid": TB}, "does not belong"), ({"tenantid": None}, "does not belong")])
def test_what_a_consumer_does_not_know_has_no_effect(effects, change, says):
    from app.event_delivery import EventNotAccepted
    with pytest.raises(EventNotAccepted, match=says):
        effects.consume(_envelope(**change))
    assert effects.count() == 0


def test_an_event_opens_no_other_organisation(effects):
    """EVT-REQ-027. The consumer works for A; an event of B is refused, and B's own work applies it."""
    from app.event_delivery import EventNotAccepted
    [eid] = _record(_new(), tenant=TB)
    from app import events
    env = events.envelope(_rows(eid)[0])
    with pytest.raises(EventNotAccepted):
        effects.consume(env, tenant=TA)
    assert effects.count() == 0 and effects.consume(env, tenant=TB) is True


def test_an_id_that_comes_back_with_other_content_is_refused(effects):
    from app.event_delivery import EventNotAccepted
    env = _envelope()
    assert effects.consume(env)
    with pytest.raises(EventNotAccepted, match="another event was applied under this ID"):
        effects.consume({**env, "data": {**env["data"], "due_at": "2031-01-01"}})
    assert effects.count() == 1


def test_a_replay_rebuilds_apart_and_only_where_it_is_safe(effects):
    """EVT-REQ-018 and §10: an isolated namespace; consumers with an effect outside are left out."""
    from app.event_delivery import Consumer, EventNotAccepted
    env = _envelope()
    assert effects.consume(env) and not effects.consume(env)
    assert effects.consume(env, replay="rebuild-1") and not effects.consume(env, replay="rebuild-1")
    assert effects.consume(env, replay="rebuild-2")
    assert not effects.consume(env)  # the ordinary record is not touched by either
    assert effects.count() == 3
    unsafe = Consumer(f"mailer-{secrets.token_hex(3)}", "test", ACCEPTS)
    for by, job in ((unsafe, "rebuild-1"), (effects.consumer, "a name with spaces"), (effects.consumer, "")):
        with pytest.raises(EventNotAccepted, match="takes no part"):
            effects.consume(env, by=by, replay=job)
    assert effects.count() == 3


def test_from_the_recorded_change_to_the_effect(publisher, effects):
    """The whole way, with a broker that delivers everything twice."""
    class Twice(Box):
        def publish(self, *a):
            super().publish(*a)
            super().publish(*a)
    _record(agg := _new(), agg)
    box = Twice()
    assert _run(publisher, box)[STANDARD] == {"delivered": 2}
    assert [effects.consume(body) for *_, body in box.got] == [True, False, True, False] and effects.count() == 2
