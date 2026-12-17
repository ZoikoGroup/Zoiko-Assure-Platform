"""Outbox delivery (BLD-021): at-least-once, bounded retry with backoff, poison quarantine, operator redrive, reconciliation.
Run from a scheduler/worker: `python -m app.evidox.outbox_cli run-once`."""
from __future__ import annotations

import datetime as dt

from . import casecrypt, events
from .config import Settings
from .editorial import _aware
from .sink import CasePayload, PermanentSinkError, SinkError
from .store import HandoffCase, OutboxMessage, utcnow

BASE_DELAY, MAX_DELAY = 30, 3600


def _backoff(attempts: int) -> dt.timedelta:
    return dt.timedelta(seconds=min(BASE_DELAY * 2 ** max(attempts - 1, 0), MAX_DELAY))


def _quarantine(db, ob: OutboxMessage, code: str) -> None:
    ob.state, ob.last_error = "quarantined", code
    case = db.get(HandoffCase, ob.case_ref)
    if case is not None and case.state == "accepted":
        case.state = "failed"
    events.emit(db, "handoff.failed", ob.case_ref, {"case_ref": ob.case_ref, "destination_alias": "support", "durable_delivery_state": "quarantined",
                "reason_code": code})


def process_due(db, settings: Settings, sink, now: dt.datetime | None = None, limit: int = 50) -> dict:
    now = now or utcnow()
    out = {"delivered": 0, "retry": 0, "quarantined": 0}
    due = (db.query(OutboxMessage).filter(OutboxMessage.state == "pending", OutboxMessage.next_attempt_at <= now)
           .order_by(OutboxMessage.id).limit(limit).all())
    for ob in due:
        case = db.get(HandoffCase, ob.case_ref)
        if case is None or case.state == "erased" or case.email_enc is None:
            _quarantine(db, ob, "case_missing_or_erased"); out["quarantined"] += 1; continue
        try:
            payload = CasePayload(case.case_ref, case.topic, casecrypt.decrypt(settings, case.email_enc),
                                  casecrypt.decrypt(settings, case.name_enc), casecrypt.decrypt(settings, case.message_enc), case.notice_version)
        except ValueError:
            _quarantine(db, ob, "undecryptable"); out["quarantined"] += 1; continue
        try:
            sink.deliver(payload)
        except PermanentSinkError:
            ob.attempts += 1
            _quarantine(db, ob, "destination_rejected"); out["quarantined"] += 1
        except SinkError:
            ob.attempts += 1
            if ob.attempts >= settings.outbox_max_attempts:
                _quarantine(db, ob, "retries_exhausted"); out["quarantined"] += 1
            else:
                ob.next_attempt_at, ob.last_error = now + _backoff(ob.attempts), "destination_unavailable"; out["retry"] += 1
        else:
            ob.state, ob.last_error = "delivered", None
            case.state = "queued"                    # destination acknowledged; still NOT "a person responded"
            out["delivered"] += 1
    db.flush()
    return out


def redrive(db, case_ref: str, actor: str, reason: str) -> bool:
    """Operator-authorised, audited. Only quarantined items for cases that still exist unerased."""
    from .editorial import Actor, audit
    ob = db.query(OutboxMessage).filter_by(case_ref=case_ref, state="quarantined").one_or_none()
    case = db.get(HandoffCase, case_ref)
    if ob is None or case is None or case.state == "erased" or not reason.strip():
        return False
    ob.state, ob.attempts, ob.last_error, ob.next_attempt_at = "pending", 0, None, utcnow()
    if case.state == "failed":
        case.state = "accepted"
    audit(db, Actor(actor, "release_manager"), "outbox.redrive", case_ref, reason)
    return True


def reconcile(db) -> dict:
    """Accepted cases must each have exactly one outbox row, and nothing may sit pending beyond the retry policy unnoticed."""
    cases = db.query(HandoffCase).filter(HandoffCase.state != "erased").count()
    boxes = {s: db.query(OutboxMessage).filter_by(state=s).count() for s in ("pending", "delivered", "quarantined")}
    missing = [c.case_ref for c in db.query(HandoffCase).filter(HandoffCase.state != "erased")
               if db.query(OutboxMessage).filter_by(case_ref=c.case_ref).count() != 1]
    return {"cases": cases, "outbox": boxes, "cases_without_exactly_one_outbox_row": missing}
