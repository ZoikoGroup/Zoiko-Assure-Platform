"""Delivery of recorded domain events: the outbox publisher (ZA-EVT-001 §06), and the effect-once step of a consumer (§07).

    python -m app.event_delivery status
    python -m app.event_delivery release --event-id ID --issued-by OPERATOR --reason TEXT

``publish_due`` hands the events of platform_outbox_event, the one outbox, to a ``Transport``. Which broker that is has not
been decided (ZA-ADR-001 OPEN-05, EVT-ADR-01) and none is chosen here: until there is one, and a login with the publisher's
database role (``assure_outbox_publisher``, migration 0007: it reads the outbox and writes three delivery columns, and
nothing else), nothing calls ``publish_due`` outside the tests, and every event waits in the outbox, where ``status``
counts it.

What holds, whatever the broker:

* **At least once.** An event is marked delivered only after the transport took it. A publisher that dies in between leaves
  a claim that runs out, and the event is sent again with the same ID and the same body (EVT-REQ-003, -016, -043).
* **In order, per aggregate.** An event is not sent while an earlier one of its aggregate, on the same route, is undelivered
  (EVT-REQ-013). Between aggregates, and between the two routes, no order is promised.
* **A failure is seen, and stays in its lane.** The transport failed: again later, with a growing wait. The event itself
  cannot be delivered (it breaks its contract, or the transport refuses it): it is **held**, which keeps back the later
  events of its aggregate and nothing else, until an operator releases it (EVT-REQ-019, -030, -031). Nothing gives up.
* **The event is never changed.** Only published_at, attempts and available_at are written (EVT-REQ-050), and no failure
  touches what the event is about (EVT-REQ-029).

An event is held by an ``available_at`` that never comes, because the table has no column for it, nor for the error, the
claim or each single attempt (they need a migration: ZA-DAT-001 §16, ZA-EVT-001 §31): ``attempts`` counts, the log names.

Events recorded before the contract existed (app/events.py) have no recorded time of their own and are not delivered:
sending history needs an approved backfill (ZA-EVT-001 §10)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

if __name__ == "__main__":  # an operator tool, as app.migrate: backend/.env may supply DATABASE_ADMIN_URL. Must be set
    os.environ.setdefault("ZA_ADMIN_TOOL", "1")  # before app.db is first imported (below).

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import Integer, and_, func, or_, select, tuple_, update  # noqa: E402
from sqlalchemy.orm import Session, aliased  # noqa: E402

from . import events  # noqa: E402
from .engines import idempotency  # noqa: E402
from .models import OutboxEvent, utcnow  # noqa: E402
from .platform import audit, canonical_json  # noqa: E402

log = logging.getLogger("zoiko.events")

# ZA-EVT-001 §06: of the four routes, the two there are events for. The critical one goes first, and never waits for the other.
CRITICAL_ROUTE, STANDARD_ROUTE = ROUTES = ("security.critical", "domain.standard")

# This implementation's, not a policy's: ZA-EVT-001 gives no figures. The waits are those of the assistant's own outbox
# (app/evidox/outbox.py).
BATCH = 50
LEASE = timedelta(seconds=60)
FIRST_WAIT, LONGEST_WAIT = 30, 3600  # seconds
HELD_UNTIL = datetime(9999, 1, 1, tzinfo=timezone.utc)


class EventRefused(Exception):
    """The transport will never take this event (too large, say), whenever it is sent again."""


class Transport(Protocol):
    def publish(self, route: str, ordering_key: str, event_id: str, body: bytes) -> None:
        """Returns once the event is durably accepted. ``ordering_key``: events with the same key keep their order.
        EventRefused: never this one. Any other exception: not taken, or nobody knows; it will be sent again."""


# ---------------------------------------------------------------- publisher
def _deliverable(ev, route: str):
    """The events a route is for: catalogued types only, recorded under the contract."""
    types = [t for t in events.TYPES.values() if t.wire and t.critical == (route == CRITICAL_ROUTE)]
    return and_(ev.event_type.in_([t.name for t in types]), ev.payload["meta"]["recorded_at"].as_string().is_not(None),
                *(or_(ev.event_type != t.name, ev.payload[t.only_if[0]].as_string() == t.only_if[1])
                  for t in types if t.only_if))


def _position(ev):
    """An event's place in its aggregate's order: record sequence, then its order within that one (platform.emit)."""
    return tuple_(ev.record_seq, func.coalesce(ev.payload["meta"]["batch_ordinal"].as_string().cast(Integer), 0), ev.event_id)


def _same_lane(a, b):
    return and_(a.tenant_id.is_not_distinct_from(b.tenant_id), a.aggregate_type == b.aggregate_type,
                a.aggregate_id == b.aggregate_id)


def _claim(db: Session, route: str, n: int) -> tuple[list[OutboxEvent], datetime]:
    """Up to `n` events that are due and first in their lane, claimed until the returned time (§06 "FOR UPDATE SKIP LOCKED /
    lease"). Being first in its lane already keeps two publishers from sending one aggregate's events out of order."""
    earlier, now = aliased(OutboxEvent), utcnow()
    due = db.execute(select(OutboxEvent).where(
        _deliverable(OutboxEvent, route), OutboxEvent.published_at.is_(None), OutboxEvent.available_at <= now,
        ~select(earlier.event_id).where(_deliverable(earlier, route), earlier.published_at.is_(None),
                                        _same_lane(earlier, OutboxEvent),
                                        _position(earlier) < _position(OutboxEvent)).exists())
        .order_by(OutboxEvent.record_seq, OutboxEvent.event_id).limit(n)
        .with_for_update(skip_locked=True, of=OutboxEvent)
        .execution_options(populate_existing=True)).scalars().all()
    if due:
        _write(db, [e.event_id for e in due], available_at=now + LEASE, attempts=OutboxEvent.attempts + 1)
    db.commit()
    return list(due), now + LEASE


def _write(db: Session, event_ids: list[str], *only_if, **delivery) -> None:
    db.execute(update(OutboxEvent).where(OutboxEvent.event_id.in_(event_ids), *only_if).values(**delivery)
               .execution_options(synchronize_session=False))


def publish_due(db: Session, transport: Transport, *, limit: int = 1000) -> dict[str, dict[str, int]]:
    """Deliver what is due, at most `limit` events on each route: how many were delivered, held and failed, per route.
    Commits as it goes, so `db` must be the publisher's own session. Several publishers may run at once."""
    return {route: dict(_publish_route(db, transport, route, limit)) for route in ROUTES}


def _publish_route(db: Session, transport: Transport, route: str, limit: int) -> Counter:
    done: Counter = Counter()
    while done.total() < limit:
        claimed, until = _claim(db, route, min(BATCH, limit - done.total()))
        ours = OutboxEvent.available_at == until  # a claim that ran out may be another publisher's by now
        if not claimed:
            return done
        for i, ev in enumerate(claimed):
            event_id, name, attempt = ev.event_id, ev.event_type, ev.attempts + 1
            if utcnow() >= until:  # this one was too slow: leave them to whoever claims them next
                break
            try:
                body = canonical_json(events.envelope(ev))
                transport.publish(route, f"{ev.aggregate_type}:{ev.aggregate_id}", event_id, body)
            except (events.EventContractError, EventRefused) as e:
                why = str(e) if isinstance(e, events.EventContractError) else "refused by the transport"
                log.error("event %s (%s) is held after attempt %d: %s", event_id, name, attempt, why)
                _write(db, [event_id], ours, available_at=HELD_UNTIL)
                done["held"] += 1
            except Exception as e:  # noqa: BLE001 - whatever a transport raises; its text may repeat the event
                wait = min(FIRST_WAIT * 2 ** min(attempt - 1, 10), LONGEST_WAIT) * random.uniform(0.8, 1.2)
                log.warning("event %s (%s) was not delivered on attempt %d (%s); again in %d s", event_id, name, attempt,
                            type(e).__name__, wait)
                _write(db, [event_id], ours, available_at=utcnow() + timedelta(seconds=wait))
                # The transport is down, as far as anyone can tell: the rest of the claim was not tried.
                _write(db, [x.event_id for x in claimed[i + 1:]], ours, available_at=utcnow(), attempts=OutboxEvent.attempts - 1)
                db.commit()
                done["failed"] += 1
                return done
            else:
                _write(db, [event_id], OutboxEvent.published_at.is_(None), published_at=utcnow())
                done["delivered"] += 1
            db.commit()
    return done


# ---------------------------------------------------------------- operations (ZA-EVT-001 §25, WF-EVT-03)
def status(db: Session) -> dict:
    """What is undelivered, per route, and every held event with why: identifiers and counts, never a payload
    (EVT-REQ-038). `db` must see every organisation: the publisher's role, or an operator's."""
    now, o = utcnow(), OutboxEvent
    count = lambda *where: db.execute(select(func.count()).select_from(o).where(*where)).scalar_one()  # noqa: E731
    routes = {}
    for route in ROUTES:
        waiting = and_(_deliverable(o, route), o.published_at.is_(None))
        oldest = db.execute(select(o).where(waiting).order_by(o.record_seq).limit(1)).scalars().first()
        routes[route] = {
            "undelivered": count(waiting), "held": count(waiting, o.available_at >= HELD_UNTIL),
            "tried_and_waiting": count(waiting, o.attempts > 0, o.available_at < HELD_UNTIL),
            "oldest_undelivered_seconds": int((now - oldest.recorded_at).total_seconds()) if oldest else None}
    held = db.execute(select(o).where(o.published_at.is_(None), o.available_at >= HELD_UNTIL)
                      .order_by(o.record_seq).limit(100)).scalars().all()
    return {
        "routes": routes, "delivered": count(o.published_at.is_not(None)),
        "never_delivered": {
            "not_in_the_catalogue": count(o.event_type.in_([t.name for t in events.TYPES.values() if t.wire is None])),
            "recorded_before_the_contract": count(o.payload["meta"]["recorded_at"].as_string().is_(None))},
        "held": [{"event_id": e.event_id, "event_type": e.event_type, "aggregate_type": e.aggregate_type,
                  "aggregate_id": e.aggregate_id, "tenant_id": e.tenant_id, "attempts": e.attempts, "why": _why_held(e),
                  "keeps_back": count(_same_lane(o, e), o.published_at.is_(None), o.record_seq > e.record_seq)}
                 for e in held]}


def _why_held(ev: OutboxEvent) -> str:
    try:
        events.envelope(ev)
    except events.EventContractError as e:
        return str(e)
    return "refused by the transport"


def release(db: Session, *, event_id: str, issued_by: str, reason: str) -> OutboxEvent:
    """Make an undelivered event due now: a held one once its cause is repaired, or one whose next attempt is far off. The
    event itself cannot be edited (EVT-REQ-050): one that still breaks its contract is held again."""
    issued_by, reason = issued_by.strip(), reason.strip()
    if len(issued_by) < 2 or not 3 <= len(reason) <= 500:
        raise ValueError("name the operator and give a reason of 3 to 500 characters")
    ev = db.get(OutboxEvent, event_id, with_for_update=True)
    if ev is None or ev.published_at is not None:
        raise ValueError("there is no undelivered event with this ID")
    prior = "HELD" if ev.available_at.year >= HELD_UNTIL.year else "WAITING"
    ev.available_at = utcnow()
    audit(db, action="event.delivery_released", object_type="OutboxEvent", object_id=event_id, prior=prior, new="DUE",
          reason=f"released by operator {issued_by}; {reason}")
    return ev


# ---------------------------------------------------------------- consumers (ZA-EVT-001 §07, §22)
class EventNotAccepted(Exception):
    """This event is not one this consumer may apply here, however often it comes. The message carries no payload."""


@dataclass(frozen=True)
class Consumer:
    """A registered consumer of events (EVT-REQ-046). ``accepts``: the major version it supports of each catalogue type
    (without the prefix). ``replay_safe``: it only rebuilds something derived, so events may be replayed to it."""
    name: str
    owner: str
    accepts: Mapping[str, int]
    replay_safe: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{1,39}", self.name):  # part of a stored key (IdempotencyRecord)
            raise ValueError("a consumer's name is 2 to 40 lower-case letters, digits, dots, dashes or underscores")


def consume_once(db: Session, consumer: Consumer, envelope: Mapping, apply: Callable[[Session, Mapping], str | None], *,
                 replay: str | None = None) -> bool:
    """Apply an event at most once for this consumer: True if it was applied now, False if it had been already.

    The effect and the record of it are written in the caller's one transaction (§07), so they commit or vanish together: a
    failure in between leaves nothing, and the event applies when it comes again. The record is the one every repeated
    request uses (engines/idempotency.py): one of a kind per organisation, consumer and event ID, waited for by a
    simultaneous duplicate, and bound to the event's content. ``apply`` writes to the database only; what goes outside is
    queued there and sent after the commit. It may return a reference to what it wrote.

    The caller works inside the event's own organisation, as for any request; receiving an event opens no other
    (EVT-REQ-027). ``replay`` names a rebuild: it has records of its own, so events already applied are applied to the new
    copy, and only a consumer registered as safe for that takes part (EVT-REQ-018)."""
    kind = str(envelope.get("type", "")).removeprefix(events.NAMESPACE)
    if envelope.get("specversion") != "1.0" or kind not in consumer.accepts:
        raise EventNotAccepted(f"{consumer.name} is not registered for this event type")
    if envelope.get("schemaversion") != consumer.accepts[kind]:
        raise EventNotAccepted(f"{consumer.name} does not support this major version of {kind}")
    if not envelope.get("tenantid") or envelope["tenantid"] != db.info.get("tenant_id"):  # none: the record needs one
        raise EventNotAccepted("the event does not belong to the organisation this work is for")
    if replay is not None and not (consumer.replay_safe and re.fullmatch(r"[a-z0-9-]{1,16}", replay)):
        raise EventNotAccepted(f"{consumer.name} takes no part in this replay")
    record = {"tenant_id": envelope["tenantid"], "key": envelope["id"], "request": dict(envelope),
              "operation": f"replay:{replay}:{consumer.name}" if replay else f"event:{consumer.name}"}
    try:
        if idempotency.replay(db, **record) is not None:
            return False
    except HTTPException:
        raise EventNotAccepted("another event was applied under this ID") from None
    result = apply(db, envelope)
    idempotency.remember(db, **record, result_ref=result or "APPLIED")
    return True


# ---------------------------------------------------------------- operator command
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.event_delivery", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="undelivered and held events, as JSON; exit 3 if any is held")
    r = sub.add_parser("release", help="make a held or waiting event due now")
    r.add_argument("--event-id", required=True)
    r.add_argument("--issued-by", required=True, help="the operator releasing it")
    r.add_argument("--reason", required=True)
    a = p.parse_args(argv)

    from .db import AdminSession, admin_engine
    from .migrate import OperationRefused, refuse_wrong_installation
    if admin_engine is None:
        print("ERROR DATABASE_ADMIN_URL (the migration role) is not set. Run this command where migrations run.",
              file=sys.stderr)
        return 1
    try:
        with AdminSession() as db:
            refuse_wrong_installation(db.connection())
            if a.cmd == "status":
                found = status(db)
                print(json.dumps(found, indent=2))
                return 3 if found["held"] else 0
            release(db, event_id=a.event_id, issued_by=a.issued_by, reason=a.reason)
            db.commit()
            print(f"Event {a.event_id} is due now.")
            return 0
    except (ValueError, OperationRefused) as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
