"""BLD-020/021 (+BLD-022 feedback gating): H-01 exactly-once, truthful acceptance, encrypted contact data, outbox recovery.
FX-07, FX-08, FX-09; CT-06/07; UAT-17/18/19 floor. Synthetic contact data only."""
import dataclasses
import datetime as dt
import sqlite3

import pytest
from evx_helpers import ORIGIN, new_session
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.evidox import handoff as handoff_mod, outbox, outbox_cli, readiness
from app.evidox.config import Settings
from app.evidox.sink import MockSink
from app.evidox.store import EventLog, HandoffCase, OutboxMessage, Store

URL = "/public/v1/evidox/handoffs"
NOTICE = "NOTICE-TEST-1"
KEY = "idem-key-0000000001"
EMAIL = "canary.visitor@example.com"


def body(tok, **kw):
    d = {"session_token": tok, "request_id": "evx_req_ho_0001", "contact_email": EMAIL, "topic": "demo_request",
         "visitor_message": "Please contact me about a demo.", "privacy_notice_version": NOTICE}
    d.update(kw)
    return d


@pytest.fixture()
def api(tmp_path):
    return make(tmp_path)


def make(tmp_path, name="h", **over):
    from app.evidox.app import create_app
    s = Settings(mode="mock", database_url=f"sqlite:///{(tmp_path / (name + '.db')).as_posix()}", public_v1_enabled=True,
                 allowed_origins=(ORIGIN,), handoff_enabled=True, handoff_destination="mock", notice_version=NOTICE)
    s = dataclasses.replace(s, **over)
    app = create_app(s, Store(s.database_url))
    return TestClient(app, headers={"Origin": ORIGIN}), app


def post(c, tok, key=KEY, **kw):
    return c.post(URL, json=body(tok, **kw), headers={"Idempotency-Key": key})


def counts(app):
    with app.state.store.session() as db:
        return db.query(HandoffCase).count(), db.query(OutboxMessage).count()


def run_outbox(app, now=None):
    with app.state.store.session() as db:
        out = outbox.process_due(db, app.state.settings, app.state.sink, now=now)
        db.commit()
    return out


# ---- availability and truthfulness -----------------------------------------------------------------------------------
@pytest.mark.parametrize("over", [dict(handoff_enabled=False), dict(handoff_destination=""), ])
def test_handoff_disabled_or_without_destination_creates_nothing(tmp_path, over):
    c, app = make(tmp_path, "off", **over)
    r = post(c, new_session(c))
    assert r.status_code == 503 and r.json()["error"]["code"] == "handoff_unavailable" and "case_reference" not in r.text
    assert counts(app) == (0, 0)


def test_no_notice_configured_means_no_collection(tmp_path):
    c, app = make(tmp_path, "nn", notice_version="")
    assert post(c, new_session(c)).status_code == 503 and counts(app) == (0, 0)


def test_accepted_response_and_durable_rows(api):
    c, app = api
    r = post(c, new_session(c))
    b = r.json()
    assert r.status_code == 202 and b["state"] == "accepted" and b["case_reference"].startswith("EVX-CASE-") and b["correlation_id"].startswith("evx_c_")
    assert counts(app) == (1, 1)


def test_fx09_commit_failure_never_shows_a_reference(api, monkeypatch):
    c, app = api
    tok = new_session(c)
    def boom(self): raise OperationalError("COMMIT", {}, Exception("disk"))
    monkeypatch.setattr(Session, "commit", boom)
    r = post(c, tok)
    monkeypatch.undo()
    assert r.status_code == 503 and r.json()["error"]["code"] == "handoff_not_confirmed" and "case_reference" not in r.text
    assert "could not confirm" in r.json()["error"]["message"] and counts(app) == (0, 0)


# ---- idempotency -----------------------------------------------------------------------------------------------------
def test_fx07_same_key_same_body_one_case(api):
    c, app = api
    tok = new_session(c)
    a, b = post(c, tok), post(c, tok)
    assert a.status_code == b.status_code == 202 and a.json() == b.json() and counts(app) == (1, 1)


def test_fx08_same_key_changed_body_conflicts_without_mutation(api):
    c, app = api
    tok = new_session(c)
    first = post(c, tok).json()
    r = post(c, tok, contact_email="someone.else@example.com")
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_conflict" and counts(app) == (1, 1)
    assert post(c, tok).json() == first


def test_idempotency_keys_are_scoped_per_session(api):
    c, app = api
    a, b = post(c, new_session(c)).json(), post(c, new_session(c)).json()
    assert a["case_reference"] != b["case_reference"] and counts(app) == (2, 2)


@pytest.mark.parametrize("key", ["", "short", "x" * 129, "has space in the key!!"])
def test_idempotency_key_is_mandatory_and_bounded(api, key):
    c, app = api
    r = c.post(URL, json=body(new_session(c)), headers={"Idempotency-Key": key} if key else {})
    assert r.status_code == 400 and counts(app) == (0, 0)


# ---- validation and privacy ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw,code", [
    (dict(contact_email="not-an-email"), 422), (dict(contact_email="a@b"), 422), (dict(topic="legal_opinion"), 422),
    (dict(visitor_message="x" * 501), 422), (dict(tenant_id="t-1"), 422), (dict(privacy_notice_version="OLD-NOTICE"), 409),
    (dict(visitor_message="my password is hunter2"), 422), (dict(name="card 4111 1111 1111 1111"), 422)])
def test_invalid_requests_store_nothing(api, kw, code):
    c, app = api
    assert post(c, new_session(c), **kw).status_code == code
    assert counts(app) == (0, 0)


def test_bad_session_and_per_session_limit(api):
    c, app = api
    assert post(c, "x" * 40).status_code == 401
    tok = new_session(c)
    codes = [post(c, tok, key=f"idem-key-{i:010d}").status_code for i in range(4)]
    assert codes == [202, 202, 202, 429] and counts(app) == (3, 3)


def test_contact_data_is_encrypted_at_rest_and_absent_from_events(api):
    c, app = api
    post(c, new_session(c), visitor_message="CANARY-MESSAGE-TEXT please call", name="Canary Name")
    path = app.state.settings.database_url.replace("sqlite:///", "")
    blob = "\n".join(sqlite3.connect(path).iterdump())
    for canary in (EMAIL, "CANARY-MESSAGE-TEXT", "Canary Name", "canary.visitor"):
        assert canary not in blob
    with app.state.store.session() as db:
        ev = " ".join(e.payload_json for e in db.query(EventLog))
        assert "canary" not in ev.lower() and "@" not in ev
        assert {"evidox.handoff.requested", "evidox.handoff.accepted"} <= {e.event_type for e in db.query(EventLog)}
        case = db.query(HandoffCase).one()
        assert "@" not in case.fingerprint and case.email_enc.startswith("gAAAA")


# ---- outbox (BLD-021) ------------------------------------------------------------------------------------------------
def test_delivery_marks_queued_and_is_not_repeated(api):
    c, app = api
    ref = post(c, new_session(c)).json()["case_reference"]
    assert run_outbox(app) == {"delivered": 1, "retry": 0, "quarantined": 0}
    assert run_outbox(app)["delivered"] == 0
    sink = app.state.sink
    assert sink.attempts == 1 and sink.delivered[ref].email == EMAIL and sink.delivered[ref].notice_version == NOTICE
    with app.state.store.session() as db:
        assert db.get(HandoffCase, ref).state == "queued"


def test_outage_retries_with_backoff_then_recovers_without_duplicates(api):
    c, app = api
    ref = post(c, new_session(c)).json()["case_reference"]
    app.state.sink.mode = "down"
    t0 = dt.datetime.now(dt.timezone.utc)
    assert run_outbox(app, t0)["retry"] == 1
    assert run_outbox(app, t0 + dt.timedelta(seconds=5)) == {"delivered": 0, "retry": 0, "quarantined": 0}     # not due yet
    assert run_outbox(app, t0 + dt.timedelta(seconds=40))["retry"] == 1                                         # 30s then 60s...
    with app.state.store.session() as db:
        ob = db.query(OutboxMessage).one()
        assert ob.attempts == 2 and ob.state == "pending" and ob.last_error == "destination_unavailable"
        assert db.get(HandoffCase, ref).state == "accepted"                    # still recoverable, never lost
    app.state.sink.mode = "ok"
    assert run_outbox(app, t0 + dt.timedelta(hours=1))["delivered"] == 1
    assert list(app.state.sink.delivered) == [ref]


def test_retries_exhausted_quarantine_support_visible_then_redrive(api):
    c, app = api
    ref = post(c, new_session(c)).json()["case_reference"]
    app.state.sink.mode = "down"
    t = dt.datetime.now(dt.timezone.utc)
    for i in range(6):
        run_outbox(app, t + dt.timedelta(hours=2 * (i + 1)))
    with app.state.store.session() as db:
        ob = db.query(OutboxMessage).one()
        assert ob.state == "quarantined" and ob.attempts == 5 and ob.last_error == "retries_exhausted"
        assert db.get(HandoffCase, ref).state == "failed"
        failed = [e for e in db.query(EventLog) if e.event_type == "handoff.failed"]
        assert len(failed) == 1 and "@" not in failed[0].payload_json
        assert not outbox.redrive(db, ref, "ops-olive", " ")                   # reason mandatory
        assert outbox.redrive(db, ref, "ops-olive", "destination restored")
        db.commit()
    app.state.sink.mode = "ok"
    assert run_outbox(app, t + dt.timedelta(days=1))["delivered"] == 1 and len(app.state.sink.delivered) == 1
    with app.state.store.session() as db:
        from app.evidox.store import EditorialAudit
        assert db.query(EditorialAudit).filter_by(action="outbox.redrive").one().reason == "destination restored"


def test_poison_message_is_quarantined_immediately_not_retried(api):
    c, app = api
    post(c, new_session(c))
    app.state.sink.mode = "poison"
    assert run_outbox(app)["quarantined"] == 1
    assert run_outbox(app, dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)) == {"delivered": 0, "retry": 0, "quarantined": 0}
    assert app.state.sink.attempts == 1


def test_erasure_destroys_contact_data_and_cancels_delivery(api):
    c, app = api
    ref = post(c, new_session(c)).json()["case_reference"]
    with app.state.store.session() as db:
        assert handoff_mod.erase_case(db, ref) and not handoff_mod.erase_case(db, "EVX-CASE-NONE")
        db.commit()
    assert run_outbox(app)["delivered"] == 0 and app.state.sink.attempts == 0
    path = app.state.settings.database_url.replace("sqlite:///", "")
    with app.state.store.session() as db:
        case = db.get(HandoffCase, ref)
        assert case.state == "erased" and case.email_enc is None and case.message_enc is None
        assert not outbox.redrive(db, ref, "ops", "try anyway")                   # erased cases cannot be revived


def test_reconciliation_flags_cases_without_exactly_one_outbox_row(api):
    c, app = api
    post(c, new_session(c))
    with app.state.store.session() as db:
        assert outbox.reconcile(db)["cases_without_exactly_one_outbox_row"] == []
        db.query(OutboxMessage).delete(); db.commit()
        assert len(outbox.reconcile(db)["cases_without_exactly_one_outbox_row"]) == 1


def test_outbox_cli(tmp_path, capsys):
    c, app = make(tmp_path, "cli")
    post(c, new_session(c))
    s, st = app.state.settings, app.state.store
    assert outbox_cli.run(["run-once"], s, st, app.state.sink) == 0
    capsys.readouterr()
    assert outbox_cli.run(["status"], s, st, app.state.sink) == 0
    assert '"delivered": 1' in capsys.readouterr().out
    assert outbox_cli.run(["run-once"], dataclasses.replace(s, handoff_destination=""), st, None) == 2   # no destination: refuses, no crash


# ---- release gating --------------------------------------------------------------------------------------------------
def test_handoff_cannot_be_enabled_outside_mock_while_decisions_are_open():
    s = Settings(mode="integrated", handoff_enabled=True)
    probs = readiness.handoff_problems(s)
    assert any(p.startswith("D-05") for p in probs) and any("adapter" in p for p in probs) and any("NOTICE" in p for p in probs)
    assert readiness.handoff_problems(dataclasses.replace(s, handoff_enabled=False)) == []
