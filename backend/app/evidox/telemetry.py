"""Operator view of service behaviour: AGGREGATE counters only (BLD-024, UAT-23). Built from the event log and state tables;
it never reads question text, contact data, tokens, sessions or any identifier, and returns none."""
from __future__ import annotations

import json
from collections import Counter

from .store import EventLog, FeedbackRecord, HandoffCase, OutboxMessage, PublicSession


def summary(db) -> dict:
    types, kinds, reasons, safety = Counter(), Counter(), Counter(), Counter()
    for e in db.query(EventLog):
        types[e.event_type] += 1
        p = json.loads(e.payload_json)
        if e.event_type == "evidox.answer.issued":
            kinds[p.get("answer_kind", "?")] += 1
        elif e.event_type == "evidox.answer.abstained":
            kinds[p.get("answer_kind", "?")] += 1
            reasons[str(p.get("reason_code", "?")).split(":")[0]] += 1
        elif e.event_type == "evidox.safety.intervention":
            safety[p.get("reason_code", "?")] += 1
    fb = Counter(f"{r.rating}" for r in db.query(FeedbackRecord))
    return {"sessions_started": types.get("evidox.session.started", 0),
            "sessions_stored": db.query(PublicSession).count(),
            "answers_by_kind": dict(kinds), "abstain_reasons": dict(reasons), "safety_interventions": dict(safety),
            "provider_degraded_events": types.get("evidox.provider.degraded", 0),
            "feedback": dict(fb),
            "handoff_cases_by_state": dict(Counter(c.state for c in db.query(HandoffCase))),
            "outbox_by_state": dict(Counter(o.state for o in db.query(OutboxMessage))),
            "events_by_type": dict(types)}
