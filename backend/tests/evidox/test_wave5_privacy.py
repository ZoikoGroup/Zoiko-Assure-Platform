"""BLD-024: data map completeness, retention/deletion propagation, minimal telemetry, log hygiene. CT-12, UAT-23/24, ENG-15/16 floor."""
import dataclasses
import datetime as dt
import json
import logging
import sqlite3
from pathlib import Path

import pytest
from evx_helpers import ask, new_session
from fastapi.testclient import TestClient
from test_wave4_handoff import body as ho_body, make as make_h
from test_wave3_answers import make as make_w3

from app.evidox import retention, telemetry
from app.evidox.editorial import GovernanceError
from app.evidox.store import (Base, ConsumedEvent, EditorialAudit, EventLog, FeedbackRecord, HandoffCase, OutboxMessage, PublicSession,
                              RequestLedger, Revocation)

GOV = Path(__file__).resolve().parents[2] / "app" / "evidox" / "governance"


def test_every_table_is_classified_in_the_data_map():
    dm = {t["table"]: t for t in json.loads((GOV / "data_map.json").read_text(encoding="utf-8"))["tables"]}
    assert set(Base.metadata.tables) == set(dm), set(Base.metadata.tables) ^ set(dm)
    sched = json.loads((GOV / "retention_schedule.json").read_text(encoding="utf-8"))["classes"]
    for t in dm.values():
        if t["retention_class"] and t["retention_class"] != "immutable_security_history":
            assert t["retention_class"] in sched, t
        if t["personal_data"]:
            assert t["retention_class"], f"{t['table']} holds personal data but has no retention class"


def test_shipped_schedule_is_open_and_purge_refuses(tmp_path):
    c, app = make_h(tmp_path, "ret")
    with app.state.store.session() as db:
        with pytest.raises(GovernanceError, match="not APPROVED"):
            retention.purge(db, app.state.settings)


def _schedule(tmp_path, **ttl):
    classes = {k: {"ttl_seconds": 3600} for k in ["anonymous_session", "request_ledger", "feedback", "operational_events", "handoff_case_contact_data", "outbox_terminal"]}
    for k, v in ttl.items():
        classes[k] = {"ttl_seconds": v}
    p = tmp_path / "sched.json"
    p.write_text(json.dumps({"status": "APPROVED", "approved_by": ["dpo"], "recorded_at_utc": "2026-01-01T00:00:00Z", "evidence_digest": "sha256:0", "classes": classes}))
    return p


def test_schedule_must_be_complete_and_evidenced(tmp_path):
    c, app = make_h(tmp_path, "ret2")
    s = app.state.settings
    p = _schedule(tmp_path, feedback=None)
    with app.state.store.session() as db, pytest.raises(GovernanceError, match="no positive ttl"):
        retention.purge(db, dataclasses.replace(s, retention_register=p))
    q = tmp_path / "noevidence.json"
    q.write_text(json.dumps({"status": "APPROVED", "classes": {}}))
    with app.state.store.session() as db, pytest.raises(GovernanceError, match="not APPROVED"):
        retention.purge(db, dataclasses.replace(s, retention_register=q))


def test_purge_propagates_to_every_store_and_spares_immutable_history(tmp_path):
    c, app = make_h(tmp_path, "ret3")
    s = dataclasses.replace(app.state.settings, retention_register=_schedule(tmp_path))
    tok = new_session(c)
    rid = ask(c, tok, text="CANARY-QUESTION", rid="evx_req_pv_0001").json()["response_id"]
    c.post("/public/v1/evidox/feedback", json={"session_token": tok, "response_id": rid, "rating": "helpful"})
    assert c.post("/public/v1/evidox/handoffs", json=ho_body(tok), headers={"Idempotency-Key": "idem-key-0000000001"}).status_code == 202
    from app.evidox import outbox
    from app.evidox.store import AuditReceipt, utcnow
    with app.state.store.session() as db:
        outbox.process_due(db, s, app.state.sink)
        db.add(Revocation(source_id="ZA-PUB-001", revision="r1", reason_code="x", revoked_at=utcnow()))
        db.add(AuditReceipt(receipt_id="evx_a_keep", action="disable_generation", incident_id="INC-1", reason_code="other", actor_role="incident_commander", correlation_id="c", recorded_at=utcnow()))
        db.add(EditorialAudit(actor="rae", role="reviewer", action="x", target="y", at=utcnow()))
        db.commit()
        before = {m.__tablename__: db.query(m).count() for m in (PublicSession, RequestLedger, FeedbackRecord, EventLog, HandoffCase, OutboxMessage)}
        assert all(v > 0 for v in before.values()), before
        # nothing is old enough yet
        assert retention.purge(db, s, now=utcnow()) == {"anonymous_session": 0, "request_ledger": 0, "feedback": 0, "operational_events": 0,
                                                       "handoff_case_contact_data": 0, "outbox_terminal": 0}
        done = retention.purge(db, s, now=utcnow() + dt.timedelta(hours=2))
        db.commit()
        assert done["handoff_case_contact_data"] == 1 and done["anonymous_session"] == 1
        assert db.query(PublicSession).count() == db.query(RequestLedger).count() == db.query(FeedbackRecord).count() == 0
        assert db.query(EventLog).count() == db.query(ConsumedEvent).count() == db.query(OutboxMessage).count() == 0
        case = db.query(HandoffCase).one()
        assert case.state == "erased" and case.email_enc is None and case.message_enc is None
        # immutable history survives
        assert db.query(Revocation).count() == 1 and db.query(AuditReceipt).count() == 1 and db.query(EditorialAudit).count() == 1


def test_telemetry_is_aggregate_only(tmp_path):
    c, app = make_w3(tmp_path, "tel")
    tok = new_session(c)
    for i, t in enumerate(["What is Zoiko Assure? CANARY-Q", "my password is CANARY-PW", "weather on mars", "records keep provenance version history"]):
        ask(c, tok, text=t, rid=f"evx_req_tel_{i:04d}")
    with app.state.store.session() as db:
        s = telemetry.summary(db)
    assert s["answers_by_kind"] and s["safety_interventions"] == {"sensitive_input_detected": 1} and s["sessions_started"] == 1
    flat = json.dumps(s)
    assert "evx_" not in flat and "CANARY" not in flat and "tok" not in flat.lower().replace("token", "")


def test_application_logs_never_contain_visitor_text_or_contact_data(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    c, app = make_h(tmp_path, "log")
    tok = new_session(c)
    ask(c, tok, text="LOG-CANARY-QUESTION my password is LOG-CANARY-PW", rid="evx_req_lg_0001")
    c.post("/public/v1/evidox/handoffs", json=ho_body(tok, visitor_message="LOG-CANARY-MESSAGE"), headers={"Idempotency-Key": "idem-key-0000000002"})
    c.post("/public/v1/evidox/handoffs", json=ho_body(tok, contact_email="not-an-email"), headers={"Idempotency-Key": "idem-key-0000000003"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    for canary in ("LOG-CANARY", "canary.visitor", tok):
        assert canary not in text
