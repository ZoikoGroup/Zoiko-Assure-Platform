"""An issue closes only on a result that is current when it closes (engines/governance.py close_issue).

Defect fixed (audit finding H-B): any stored PROVEN snapshot made after remediation started closed the issue, whatever
had been recorded since. A passing retest followed by a failing one could be closed on the passing one's snapshot, or on
a look-back at the moment between them, and the look-back announced FAILING -> PROVEN. Control issues closed the same way
on an OPERATING evaluation that a later failing test had overtaken. ZA-STA-001 §17: "The resulting new ...
AssuranceSnapshot provides the actual updated state"; STA-REQ-023; ZA-GLS-001 CLOSED. Pinned here:

  * a look-back, an overtaken result and an altered one are refused, and refusing writes nothing;
  * so is a period that the obligation's own newest results contradict; which period counts as the current one is not
    decided (no controlled document says), so a later period that passes still closes the issue, as before;
  * a current result closes it, unrelated records notwithstanding, with its event, audit record and issue.closed;
  * on PostgreSQL, a failure being recorded while the issue closes is either seen by the closure or waits for it.

The issue is Q3's failure; the retests are of October and November. Runs on SQLite and on PostgreSQL 17.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from conftest import H
from key_evidence_support import captured, new_organisation, proven_obligation

Q3 = ("2026-07-01T00:00:00Z", "2026-10-01T00:00:00Z")
OCTOBER = ("2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z")
NOVEMBER = ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")
FOURTH_QUARTER = ("2026-10-01T00:00:00Z", "2026-12-01T00:00:00Z")
FIRST_HALF = ("2026-01-01T00:00:00Z", "2026-07-01T00:00:00Z")


@pytest.fixture
def failed(client):
    """An obligation whose Q3 failed, with its obligation-level issue in PENDING_VERIFICATION and evidence for later
    retests."""
    o = new_organisation()
    x = proven_obligation(client, o)
    x.test("FAIL", [x.item.id])
    assert x.freeze()["state"] == "FAILING"
    [issue] = [i for i in _issues(client, o) if i["issue_type"] == "OBLIGATION_FAILING"]
    f = SimpleNamespace(o=o, x=x, id=issue["issue_id"])
    _to_verification(client, o, f.id)
    f.evidence = captured(client, o, coverage_from=FIRST_HALF[0], coverage_to=NOVEMBER[1], validity_days="800").id
    f.retest = lambda result, window: x.test(result, [f.evidence], window=window)
    f.freeze = lambda period, **body: x.freeze(period_from=period[0], period_to=period[1], **body)
    return f


def _issues(client, o) -> list[dict]:
    r = client.get("/api/issues", headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _to_verification(client, o, issue_id: str) -> None:
    r = client.post(f"/api/issues/{issue_id}/assign", headers=H(o.owner), json={"owner_actor_id": o.owner, "reason": "owner"})
    assert r.status_code == 200, r.text
    for state in ("TRIAGED", "IN_REMEDIATION", "PENDING_VERIFICATION"):
        r = client.post(f"/api/issues/{issue_id}/transition", headers=H(o.owner), json={"state": state, "reason": "work"})
        assert r.status_code == 200, r.text


def _close(client, o, issue_id: str, **result):
    return client.post(f"/api/issues/{issue_id}/close", headers=H(o.owner), json={"reason": "Retest passed", **result})


def _written(tenant: str) -> dict:
    """Everything a closure writes, and the assurance records it must leave alone."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, AuditEvent, ControlEvaluation, Issue, IssueEvent, OutboxEvent
    with AdminSession() as db:
        out = {t.__tablename__: db.execute(select(func.count()).select_from(t).where(t.tenant_id == tenant)).scalar()
               for t in (AssuranceSnapshot, AuditEvent, ControlEvaluation, IssueEvent, OutboxEvent)}
        out["states"] = sorted(tuple(i) for i in db.execute(select(Issue.issue_id, Issue.state).where(Issue.tenant_id == tenant)))
        return out


def _refused(client, f, code: str, **result) -> str:
    before = _written(f.o.tenant)
    r = _close(client, f.o, f.id, **result)
    assert r.status_code == 409 and r.json()["detail"]["error"] == code, r.text
    assert [p["code"] for p in r.json()["detail"]["problems"]] == [code]
    assert _written(f.o.tenant) == before  # no event, no audit record, no outbox event, no state
    return r.json()["detail"]["message"]


def _closed(client, f, **result) -> None:
    from app.db import AdminSession
    from app.models import AuditEvent, IssueEvent, OutboxEvent
    before = _written(f.o.tenant)
    r = _close(client, f.o, f.id, **result)
    assert r.status_code == 200 and r.json()["state"] == "CLOSED", r.text
    after = _written(f.o.tenant)
    assert {k: after[k] - before[k] for k in after if k != "states"} == {
        "assurance_snapshot": 0, "assurance_control_evaluation": 0, "assurance_issue_event": 1,
        "platform_audit_event": 1, "platform_outbox_event": 2}
    with AdminSession() as db:  # all of one closure, at one record sequence
        [event] = db.execute(select(IssueEvent).where(IssueEvent.issue_id == f.id, IssueEvent.to_state == "CLOSED")).scalars()
        [record] = db.execute(select(AuditEvent).where(AuditEvent.object_id == f.id, AuditEvent.new_state == "CLOSED")).scalars()
        sent = db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == f.id,
                                                    OutboxEvent.record_seq == event.record_seq)).scalars().all()
        assert record.record_seq == event.record_seq
        assert {e.event_type for e in sent} == {"assurance.issue_transitioned", "issue.closed"}


# ------------------------------------------------------------------------------------------------ overtaken and historical
def test_a_passing_retest_that_a_failing_one_followed_does_not_close_the_issue(client, failed):
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    assert passed["state"] == "PROVEN"
    failed.retest("FAIL", OCTOBER)
    # Nothing was frozen since, so the passing snapshot is the newest one there is.
    message = _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=passed["snapshot_id"])
    assert "the obligation is FAILING now, not PROVEN" in message
    now = failed.freeze(OCTOBER)
    assert now["state"] == "FAILING"
    _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=passed["snapshot_id"])
    _refused(client, failed, "VERIFICATION_NOT_PROVEN", verification_snapshot_id=now["snapshot_id"])


def test_a_look_back_at_the_passing_retest_does_not_close_it_and_announces_no_change(client, failed):
    from app.db import AdminSession
    from app.models import OutboxEvent
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    failed.retest("FAIL", OCTOBER)
    now = failed.freeze(OCTOBER)
    back = failed.freeze(OCTOBER, perspective="AS_KNOWN_THEN", record_cutoff_seq=passed["record_cutoff_seq"])
    assert (back["state"], back["perspective"]) == ("PROVEN", "AS_KNOWN_THEN")
    message = _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=back["snapshot_id"])
    assert "AS_KNOWN_THEN" in message
    with AdminSession() as db:
        changes = [(e.data["prior_state"], e.data["new_state"], e.aggregate_id) for e in db.execute(select(OutboxEvent).where(
            OutboxEvent.tenant_id == failed.o.tenant, OutboxEvent.event_type == "assurance.state_changed")).scalars()]
    assert changes == [("PROVEN", "FAILING", now["snapshot_id"])]


def test_a_look_back_does_not_close_it_even_while_it_is_still_true(client, failed):
    failed.retest("PASS", OCTOBER)
    now = failed.freeze(OCTOBER)
    back = failed.freeze(OCTOBER, perspective="AS_KNOWN_THEN", record_cutoff_seq=now["record_cutoff_seq"])
    _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=back["snapshot_id"])
    _closed(client, failed, verification_snapshot_id=now["snapshot_id"])


def test_withdrawn_evidence_behind_the_retest_does_not_close_it(client, failed):
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    r = client.post(f"/api/evidence/{failed.evidence}/invalidate", headers=H(failed.o.owner), json={"reason": "forged"})
    assert r.status_code == 200, r.text
    _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=passed["snapshot_id"])


def test_an_altered_snapshot_does_not_close_it(client, failed):
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, new_id
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, passed["snapshot_id"])
        altered = AssuranceSnapshot(**{**{c.key: getattr(s, c.key) for c in s.__table__.columns}, "snapshot_id": new_id(),
                                       "snapshot_hash": "0" * 64})
        db.add(altered)
        db.commit()
        altered = altered.snapshot_id
    message = _refused(client, failed, "VERIFICATION_NOT_CURRENT", verification_snapshot_id=altered)
    assert "no longer matches its recorded hash" in message


# ------------------------------------------------------------------------------------------------ the period
def test_a_period_before_the_failure_does_not_close_it(client, failed):
    failed.retest("PASS", FIRST_HALF)
    earlier = failed.freeze(FIRST_HALF)
    assert earlier["state"] == "PROVEN"
    message = _refused(client, failed, "VERIFICATION_WRONG_PERIOD", verification_snapshot_id=earlier["snapshot_id"])
    assert "2026-07-01" in message and "FAILING until 2026-10-01" in message


def test_a_later_period_that_is_known_to_fail_again_keeps_it_open(client, failed):
    """October passed, November failed: the same issue covers November (STA §17), so October does not close it."""
    failed.retest("PASS", OCTOBER)
    october = failed.freeze(OCTOBER)
    failed.retest("FAIL", NOVEMBER)
    assert failed.freeze(NOVEMBER)["state"] == "FAILING"
    assert len([i for i in _issues(client, failed.o) if i["issue_type"] == "OBLIGATION_FAILING"]) == 1
    message = _refused(client, failed, "VERIFICATION_WRONG_PERIOD", verification_snapshot_id=october["snapshot_id"])
    assert "FAILING until 2026-12-01" in message


def test_a_longer_period_whose_failure_ended_before_the_retest_does_not_keep_it_open(client, failed):
    """What counts is when the condition ended, not when a period that contains it does."""
    failed.retest("FAIL", OCTOBER)
    whole = failed.freeze(FOURTH_QUARTER)
    assert whole["state"] == "FAILING"
    failed.retest("PASS", ("2026-11-01T00:00:00Z", "2026-11-20T00:00:00Z"))
    after = failed.freeze(("2026-11-01T00:00:00Z", "2026-11-20T00:00:00Z"))
    assert after["state"] == "PROVEN"
    _closed(client, failed, verification_snapshot_id=after["snapshot_id"])


def test_a_later_period_that_passes_closes_it_whatever_else_is_recorded(client, failed):
    """The established flow (tests/test_issue_remediation.py): Q3 stays FAILING, October verifies the remediation."""
    failed.retest("PASS", OCTOBER)
    october = failed.freeze(OCTOBER)
    proven_obligation(client, failed.o).freeze()  # other obligations' records change nothing here
    captured(client, failed.o)
    _closed(client, failed, verification_snapshot_id=october["snapshot_id"])
    r = _close(client, failed.o, failed.id, verification_snapshot_id=october["snapshot_id"])
    assert r.status_code == 409  # closed once


# ------------------------------------------------------------------------------------------------ control issues
@pytest.fixture
def failed_control(client):
    """The same for a control-level issue."""
    from app.db import AdminSession
    from app.models import ControlImplementation
    o = new_organisation()
    x = proven_obligation(client, o)
    with AdminSession() as db:
        control = db.execute(select(ControlImplementation.control_implementation_id).where(
            ControlImplementation.subject_id == x.subject)).scalar_one()
    f = SimpleNamespace(o=o, x=x)
    f.evidence = captured(client, o, coverage_from=FIRST_HALF[0], coverage_to=NOVEMBER[1], validity_days="800").id
    f.retest = lambda result, window: x.test(result, [f.evidence], window=window)

    def evaluate(window) -> dict:
        r = client.post(f"/api/controls/{control}/evaluate", headers=H(o.cco), json={"window_from": window[0], "window_to": window[1]})
        assert r.status_code == 200, r.text
        return r.json()
    f.evaluate = evaluate
    f.retest("FAIL", Q3)
    assert evaluate(Q3)["state"] == "FAILING"
    [issue] = [i for i in _issues(client, o) if i["issue_type"] == "CONTROL_FAILING"]
    f.id = issue["issue_id"]
    _to_verification(client, o, f.id)
    return f


def test_a_control_result_that_a_failing_test_overtook_does_not_close_its_issue(client, failed_control):
    f = failed_control
    f.retest("PASS", OCTOBER)
    passed = f.evaluate(OCTOBER)
    assert passed["state"] == "OPERATING"
    f.retest("FAIL", OCTOBER)
    message = _refused(client, f, "VERIFICATION_NOT_CURRENT", verification_control_evaluation_id=passed["evaluation_id"])
    assert "the control is FAILING now, not OPERATING" in message


def test_a_control_evaluated_as_failing_again_later_keeps_its_issue_open(client, failed_control):
    f = failed_control
    f.retest("PASS", OCTOBER)
    october = f.evaluate(OCTOBER)
    f.retest("FAIL", NOVEMBER)
    assert f.evaluate(NOVEMBER)["state"] == "FAILING"
    _refused(client, f, "VERIFICATION_WRONG_PERIOD", verification_control_evaluation_id=october["evaluation_id"])


def test_a_current_control_result_closes_its_issue(client, failed_control):
    f = failed_control
    f.retest("PASS", OCTOBER)
    _closed(client, f, verification_control_evaluation_id=f.evaluate(OCTOBER)["evaluation_id"])


# ------------------------------------------------------------------------------------------------ at the same moment
@pytest.fixture
def postgres(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # concurrent transactions and row locks; exact reason required by the CI gate


def _in_thread(call) -> tuple[threading.Thread, list]:
    out: list = []

    def run():
        try:
            out.append(call())
        except Exception as e:  # noqa: BLE001 - asserted on by the caller
            out.append(e)
    t = threading.Thread(target=run)
    t.start()
    return t, out


def test_a_failure_recorded_while_it_closes_waits_for_the_closure(client, failed, postgres, monkeypatch):
    """After the closure's check nothing can be recorded until it commits, so the result it relied on is still true."""
    from app.engines import governance
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    checked, go = threading.Event(), threading.Event()
    real = governance.closure_problems

    def paused(*args):
        out = real(*args)
        checked.set()
        assert go.wait(30)
        return out
    monkeypatch.setattr(governance, "closure_problems", paused)
    closing, closed = _in_thread(lambda: _close(client, failed.o, failed.id, verification_snapshot_id=passed["snapshot_id"]))
    assert checked.wait(30)
    recording, recorded = _in_thread(lambda: failed.retest("FAIL", OCTOBER))
    recording.join(1)
    waited = recording.is_alive()
    go.set()
    closing.join(60), recording.join(60)
    assert waited and closed[0].status_code == 200 and recorded[0]["result"] == "FAIL", (waited, closed, recorded)
    assert closed[0].json()["state"] == "CLOSED"
    # The failure came after the closure, so it raises an issue of its own.
    assert failed.freeze(OCTOBER)["state"] == "FAILING"
    assert sorted(i["state"] for i in _issues(client, failed.o) if i["issue_type"] == "OBLIGATION_FAILING") == ["CLOSED", "OPEN"]


def test_a_failure_being_recorded_as_the_closure_starts_is_seen_by_it(client, failed, postgres):
    from app.db import AdminSession
    from app.models import TestRun, new_id
    from app.platform import next_record_seq
    failed.retest("PASS", OCTOBER)
    passed = failed.freeze(OCTOBER)
    with AdminSession() as db:
        run = db.execute(select(TestRun).where(TestRun.tenant_id == failed.o.tenant).order_by(TestRun.record_seq.desc())).scalars().first()
        db.add(TestRun(**{**{c.key: getattr(run, c.key) for c in run.__table__.columns}, "test_run_id": new_id(),
                          "result": "FAIL", "record_seq": next_record_seq(db)}))
        db.flush()  # recorded, not committed: the closure has to wait for it
        closing, closed = _in_thread(lambda: _close(client, failed.o, failed.id, verification_snapshot_id=passed["snapshot_id"]))
        closing.join(1)
        waited = closing.is_alive()
        db.commit()
    closing.join(60)
    assert waited and closed[0].status_code == 409, (waited, closed)
    assert closed[0].json()["detail"]["error"] == "VERIFICATION_NOT_CURRENT"
