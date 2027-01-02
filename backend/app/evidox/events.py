"""Event envelope and durable outbox (Doc 05 §07/§08). Eleven logical types; payloads are ids only."""
from __future__ import annotations

import json
import secrets

from .store import ConsumedEvent, EventLog, utcnow

EVENT_TYPES = ("source.published", "source.revoked", "evidox.source.revoked", "evidox.answer.issued",
               "evidox.answer.abstained", "evidox.handoff.requested", "evidox.handoff.accepted", "evidox.session.started",
               "evidox.safety.intervention", "evidox.provider.degraded", "handoff.failed")
SUPPORTED_SCHEMA_MAJOR = 1


def emit(db, event_type: str, aggregate_ref: str, payload: dict, correlation_id: str | None = None) -> str:
    assert event_type in EVENT_TYPES, event_type
    eid = "evt_" + secrets.token_hex(10)
    db.add(EventLog(event_id=eid, event_type=event_type, schema_version=SUPPORTED_SCHEMA_MAJOR, occurred_at=utcnow(),
                    correlation_id=correlation_id or "evx_c_" + secrets.token_hex(10), aggregate_ref=aggregate_ref,
                    payload_json=json.dumps(payload, sort_keys=True)))
    return eid


def mark_consumed(db, event_id: str) -> bool:
    """True the first time an event id is seen, False for a duplicate (the caller then acknowledges without effects)."""
    if db.get(ConsumedEvent, event_id) is not None:
        return False
    db.add(ConsumedEvent(event_id=event_id, consumed_at=utcnow()))
    return True
