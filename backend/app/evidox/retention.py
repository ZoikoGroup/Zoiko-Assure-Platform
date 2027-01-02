"""Retention and deletion (BLD-024, D-06). NO retention period is assumed: purge() runs only against a retention schedule that
Privacy/Legal has set to APPROVED (with approver, UTC time, evidence digest) and that gives a value for every class. Immutable
security history (editorial audit, O-02 receipts, revocation tombstones) is never purged here."""
from __future__ import annotations

import datetime as dt
import json

from .config import Settings
from .editorial import GovernanceError
from .handoff import erase_case
from .store import (ConsumedEvent, EventLog, FeedbackRecord, HandoffCase, OutboxMessage, PublicSession, RequestLedger, utcnow)


def load_schedule(settings: Settings) -> dict[str, int]:
    try:
        reg = json.loads(settings.retention_register.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise GovernanceError("retention schedule missing or unreadable")
    if reg.get("status") != "APPROVED" or not (reg.get("approved_by") and reg.get("evidence_digest") and reg.get("recorded_at_utc")):
        raise GovernanceError("retention schedule is not APPROVED with approver, UTC time and evidence digest (D-06)")
    ttl = {k: v.get("ttl_seconds") for k, v in reg["classes"].items()}
    bad = [k for k, v in ttl.items() if not isinstance(v, int) or v <= 0]
    if bad:
        raise GovernanceError("retention schedule has no positive ttl for: " + ", ".join(sorted(bad)))
    return ttl


def purge(db, settings: Settings, now: dt.datetime | None = None) -> dict:
    """Apply the approved schedule. Returns counts only (never identifiers)."""
    ttl = load_schedule(settings)
    now = now or utcnow()
    cut = lambda cls: now - dt.timedelta(seconds=ttl[cls])
    out = {}
    out["anonymous_session"] = db.query(PublicSession).filter(PublicSession.created_at < cut("anonymous_session")).delete(synchronize_session=False)
    out["request_ledger"] = db.query(RequestLedger).filter(RequestLedger.created_at < cut("request_ledger")).delete(synchronize_session=False)
    out["feedback"] = db.query(FeedbackRecord).filter(FeedbackRecord.created_at < cut("feedback")).delete(synchronize_session=False)
    out["operational_events"] = db.query(EventLog).filter(EventLog.occurred_at < cut("operational_events")).delete(synchronize_session=False)
    db.query(ConsumedEvent).filter(ConsumedEvent.consumed_at < cut("operational_events")).delete(synchronize_session=False)
    erased = 0
    for c in db.query(HandoffCase).filter(HandoffCase.created_at < cut("handoff_case_contact_data"), HandoffCase.state != "erased").all():
        erased += erase_case(db, c.case_ref)
    out["handoff_case_contact_data"] = erased
    out["outbox_terminal"] = db.query(OutboxMessage).filter(OutboxMessage.state.in_(("delivered", "quarantined")),
                                                           OutboxMessage.created_at < cut("outbox_terminal")).delete(synchronize_session=False)
    db.flush()
    return out
