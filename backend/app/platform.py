"""Shared platform primitives: record watermark, canonical JSON, outbox, audit (ZA-TIM-001 §3, ZA-DAT-001 §16)."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import codes, events, logs
from .db import CELL_ID
from .models import AuditEvent, OutboxEvent, RecordSequence, new_id, utcnow


def _default(o: Any):
    if isinstance(o, datetime):
        if o.tzinfo is None:
            o = o.replace(tzinfo=timezone.utc)
        return o.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (bytes, bytearray)):
        return o.hex()
    if isinstance(o, set):
        return sorted(o)
    raise TypeError(f"not canonicalizable: {type(o)}")


def canonical_json(obj: Any) -> bytes:
    """Versioned canonical JSON profile v1: UTF-8, sorted keys, no insignificant whitespace."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default).encode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def digest(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def next_record_seq(db: Session) -> int:
    """Server-authoritative monotonic cell-local record sequence (TIM-REQ-004/005)."""
    row = db.get(RecordSequence, CELL_ID)
    if row is None:
        row = RecordSequence(cell_id=CELL_ID, current_seq=0)
        db.add(row)
        db.flush()
    db.execute(update(RecordSequence).where(RecordSequence.cell_id == CELL_ID)
               .values(current_seq=RecordSequence.current_seq + 1))
    db.flush()
    return db.execute(select(RecordSequence.current_seq).where(RecordSequence.cell_id == CELL_ID)).scalar_one()


def lock_record_seq(db: Session) -> None:
    """Take the cell's record-sequence row now and hold it until this transaction ends, without using a number: the
    audit record or event written later still takes its own (``next_record_seq``). Nothing to wait for if this
    transaction already holds it.

    The lock order of every transaction that locks a session or a role assignment (P0, 15 December 2026):

      1. the organisation's admin lock, the person, their credential, the organisation (and a security-key challenge,
         key or code);
      2. this row;
      3. a person's sessions, then that person's role assignments.

    An ordinary write has no choice about 2 and 3: its audit record takes this row, and its session and role are checked
    again as it commits (app/security.py ``_revalidate_session``, ``_revalidate_authority``). So whatever ends sessions
    or closes roles calls this before it locks one. The other way round, each waits for the other: PostgreSQL fails one
    of them, sometimes another organisation's write that was only queued for this row.

    Pending changes are written first, so the rows of step 1 they touch are locked before this one."""
    db.flush()
    db.execute(select(RecordSequence.cell_id).where(RecordSequence.cell_id == CELL_ID).with_for_update())


def current_watermark(db: Session) -> dict:
    row = db.get(RecordSequence, CELL_ID)
    return {"cell_id": CELL_ID, "record_seq": row.current_seq if row else 0,
            "recorded_at": utcnow().isoformat()}


def emit(db: Session, *, event_type: str, aggregate_type: str, aggregate_id: str, payload: dict,
         tenant_id: str | None = None, entity_id: str | None = None, actor: dict | None = None,
         record_seq: int | None = None, correlation_id: str | None = None, event_id: str | None = None) -> OutboxEvent:
    """Transactional outbox insert — same transaction as the state change (DAT-REQ-014). ``correlation_id``: the
    request the event was recorded in, unless the caller names another (ZA-EVT-001 "Workflow/request correlation").

    The type must be registered and the payload must keep its contract (app/events.py), or nothing is recorded and the
    caller's transaction fails (events.EventContractError, EVT-REQ-008/-025). What the envelope needs and the table has no
    column for is kept with the payload, under ``meta`` (ZA-EVT-001 §03 ``data.meta``): the time of the record, which a
    delivery never changes; the event that caused this one (``caused_by``); and the order of several events of one
    aggregate under one record sequence. ``event_id``: only for an event others are recorded as caused by before it is
    written itself."""
    seq = record_seq if record_seq is not None else next_record_seq(db)
    payload, now = json.loads(canonical_json(payload)), utcnow()
    events.check(event_type, aggregate_type, payload)
    meta: dict[str, Any] = {"recorded_at": _default(now)}
    if db.info.get("event_cause"):
        meta["causation_id"] = db.info["event_cause"]
    batch = db.info.setdefault("event_batch", {})
    lane = (seq, aggregate_type, aggregate_id)
    if batch.get(lane):
        meta["batch_ordinal"] = batch[lane]
    batch[lane] = batch.get(lane, 0) + 1
    ev = OutboxEvent(event_id=event_id or new_id(), tenant_id=tenant_id, entity_id=entity_id, cell_id=CELL_ID,
                     aggregate_type=aggregate_type, aggregate_id=aggregate_id, event_type=event_type,
                     dictionary_version=codes.DICTIONARY_VERSION, actor_ref=_event_actor(db, actor), record_seq=seq,
                     correlation_id=correlation_id or logs.request_id(), payload={**payload, "meta": meta},
                     available_at=now)
    db.add(ev)
    return ev


def _event_actor(db: Session, actor: dict | None) -> dict | None:
    """Who acted, as an event names them: an opaque ID and a type, never a name (ZA-EVT-001 §03 "Actor privacy
    minimization"). The caller's, else the principal the session is authenticated as (EVT-REQ-011: never the client's
    word). In a cell-wide platform job (security.system_scope) it is the service, not the person whose request started it:
    their identity is not one organisation's business in another's events."""
    if actor is None and db.info.get("system"):
        actor = {"actor_id": "system", "actor_type": "SERVICE"}
    if actor is None and db.info.get("actor_id"):
        actor = {"actor_id": db.info["actor_id"], "actor_type": db.info.get("actor_type")}
    return {"actor_id": actor.get("actor_id"), "actor_type": actor.get("actor_type")} if actor else None


@contextmanager
def caused_by(db: Session, event_id: str | None):
    """Events recorded inside this block were caused by that event (ZA-EVT-001 §03 "causation is immediate parent")."""
    before = db.info.get("event_cause")
    db.info["event_cause"] = event_id
    try:
        yield
    finally:
        db.info["event_cause"] = before


def audit(db: Session, *, action: str, object_type: str, object_id: str, actor=None,
          tenant_id: str | None = None, prior: str | None = None, new: str | None = None,
          reason: str | None = None, record_seq: int | None = None) -> None:
    """An audit record, in the transaction of the action it records. It carries the request's own identifier
    (app/logs.py) as its correlation (IAM-REQ-037), the one its events, its log lines and the X-Assure-Request-Id header
    carry; work outside a request (a command, start-up) has none."""
    act_id = getattr(actor, "actor_id", actor if isinstance(actor, str) else None)
    act_type = getattr(actor, "actor_type", None)
    db.add(AuditEvent(tenant_id=tenant_id, actor_id=act_id,
                      actor_type=act_type, action=action,
                      object_type=object_type, object_id=object_id, prior_state=prior, new_state=new,
                      reason=reason, correlation_id=logs.request_id(), record_seq=record_seq if record_seq is not None else next_record_seq(db)))


# Columns of rows every organisation can read (no RLS, shared) whose values are not for every organisation: cross-
# organisation or platform-internal content that a response carries only when its route names the column (security
# review L2). The routes that do are reviewed in tests/test_restricted_serialization.py.
#   * evidence_ledger_checkpoint.leaves: each organisation's tenant ID, ledger position and head hash in a checkpoint;
#   * catalog_rule_draft.shadow_report, catalog_content_release.shadow_summary: the content-operations shadow run's counts
#     over every organisation's subjects (API-001 §17; engines/corrections.shadow_summary_for).
RESTRICTED_COLUMNS: dict[str, frozenset[str]] = {
    "evidence_ledger_checkpoint": frozenset({"leaves"}),
    "catalog_rule_draft": frozenset({"shadow_report"}),
    "catalog_content_release": frozenset({"shadow_summary"}),
}


def to_dict(obj, *, include_restricted: tuple[str, ...] = ()) -> dict:
    """Serialize an ORM row (bytes columns are never exposed).

    Restricted columns (RESTRICTED_COLUMNS) are left out unless the caller names them in ``include_restricted``: a new
    response that serialises one of these rows cannot leak them by default. Naming a column that is not restricted in
    this row's table is a programming error (TypeError), so a misspelt opt-in fails instead of passing silently."""
    restricted = RESTRICTED_COLUMNS.get(obj.__table__.name, frozenset())
    included = frozenset(include_restricted)
    if not included <= restricted:
        raise TypeError(f"to_dict: {sorted(included - restricted)} are not restricted columns of {obj.__table__.name}")
    out = {}
    for col in obj.__table__.columns:
        if col.key in restricted and col.key not in included:
            continue
        v = getattr(obj, col.key)
        if isinstance(v, (bytes, bytearray)):
            continue
        if isinstance(v, datetime):
            v = ensure_utc(v).isoformat().replace("+00:00", "Z")
        elif isinstance(v, date):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = str(v)
        out[col.key] = v
    return out


def utc_instants(obj: Any) -> Any:
    """``obj`` ready for a JSON response, every datetime in it written as to_dict and canonical_json write one: the UTC
    instant with "Z" (ZA-API-001 §03 "Canonical timestamps: RFC 3339/ISO 8601 UTC instants with `Z`"; ZA-TIM-001 §02).
    A naive value is the UTC instant it names (as ensure_utc reads it), never host or session local time, so the wire
    value depends neither on the database driver nor on the PostgreSQL session TimeZone. Dates (legal dates stay
    "YYYY-MM-DD"), keys, their order, None and every other value are left as they are."""
    if isinstance(obj, datetime):
        return _default(obj)
    if isinstance(obj, dict):
        return {k: utc_instants(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [utc_instants(v) for v in obj]
    return obj
