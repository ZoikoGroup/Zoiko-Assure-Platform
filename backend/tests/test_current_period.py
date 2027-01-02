"""Which of an obligation's assurance periods is the current one (engines/current_assurance.py).

Decision of 29 December 2026, after ZA-TIM-001 §01 CURRENT ("valid_at = now/today; known_at = latest committed record
watermark"): the current period is the one that contains today, and its result is read as known at the latest record
watermark. Before it, every screen showed the snapshot with the newest record cutoff, of whatever period: freezing an old
quarter again replaced this quarter's result. Pinned here:

  * the period containing today is taken, half-open and in UTC, and never the one frozen last, with the newest records,
    ending last, completed last or not yet begun;
  * without a snapshot of it there is no current state, whatever an earlier period said, and the earlier one stays listed;
  * where several different periods contain today none is chosen, since no rule says which one is current;
  * the dashboard, the register, the dossier and the assistant give one answer and name the instant and the record
    watermark it is for (TIM §16, TIM-REQ-017);
  * a look-back never becomes the current result, and still answers what was known then (TIM-REQ-006);
  * an issue does not close on the result of a period that had ended before the condition it was raised for (STA §17).

Days and record watermarks are fixed; nothing waits. The obligation passed in the third quarter. Runs on SQLite and on
PostgreSQL 17.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select

from conftest import H
from key_evidence_support import QUARTER as Q3
from key_evidence_support import captured, new_organisation, proven_obligation, today_is

Q4 = ("2026-10-01T00:00:00Z", "2027-01-01T00:00:00Z")
Q1 = ("2027-01-01T00:00:00Z", "2027-04-01T00:00:00Z")
YEAR = ("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
OCTOBER = ("2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z")
NOVEMBER = ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")
IN_Q3, IN_Q4, IN_Q1 = (2026, 8, 20), (2026, 11, 15), (2027, 2, 1)
STATUSES = ("PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW", "NOT_CURRENT", "NO_SNAPSHOT", "PERIOD_AMBIGUOUS")


@pytest.fixture
def f(client):
    """An obligation that is PROVEN for the third quarter, and evidence for tests of the fourth."""
    o = new_organisation()
    x = proven_obligation(client, o)
    f = SimpleNamespace(o=o, x=x, client=client)
    f.evidence = captured(client, o, coverage_from=YEAR[0], coverage_to=YEAR[1], validity_days="800").id
    f.test = lambda result, window: x.test(result, [f.evidence], window=window)
    f.freeze = lambda period, **body: x.freeze(period_from=period[0], period_to=period[1], **body)
    f.q3 = f.freeze(Q3)
    assert f.q3["state"] == "PROVEN"
    return f


def _get(f, path: str):
    r = f.client.get(f"/api{path}", headers=H(f.o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _shown(f) -> SimpleNamespace:
    """The obligation's current assurance on every surface, which must be one answer for one instant and watermark."""
    from app.copilot import answer, llm
    lineage = f.x.lineage
    dashboard, dossier = _get(f, "/dashboard"), _get(f, f"/obligations/{lineage}")
    [row] = [i for i in _get(f, "/obligations") if i["lineage_id"] == lineage]
    [paged] = [i for i in _get(f, "/obligations?limit=200")["items"] if i["lineage_id"] == lineage]
    now = row["current_assurance"]
    assert paged["current_assurance"] == now
    # Only the dossier computes the exact reason; that there is one, and everything else, is the same.
    assert {k: bool(v) if k == "not_current_because" else v for k, v in dossier["current_assurance"].items()} == {
        k: bool(v) if k == "not_current_because" else v for k, v in now.items()}
    [listed] = [i for i in dashboard["obligations"] if i["lineage_id"] == lineage]
    [source] = [i for i in dashboard["provenance"]["assurance_states"] if i["obligation_lineage_id"] == lineage]
    for shown in (listed, source):
        assert (shown["status"], shown["state"], shown["not_current_because"]) == (
            now["status"], now["state"], now["not_current_because"])
    period = [now["period_from"], now["period_to"]] if now["snapshot_id"] else None
    assert listed["period"] == period
    assert (source["snapshot"] and source["snapshot"]["snapshot_id"]) == now["snapshot_id"]
    assert (dashboard["as_of"]["valid_at"], dashboard["as_of"]["record_seq"]) == (
        now["valid_at"], now["record_watermark"]["record_seq"])
    assert dashboard["assurance_totals"] == {**dict.fromkeys(STATUSES, 0), now["status"]: 1}
    summary = _get(f, "/dashboard/summary")["assurance"]  # the Overview's own read: the same status and period
    assert summary["totals"] == dashboard["assurance_totals"]
    covered = [{"period_from": now["period_from"], "period_to": now["period_to"], "obligations": 1}] if now["snapshot_id"] else []
    assert summary["snapshot_periods"]["distinct"] == covered
    # The assistant reads the dashboard: what it says and what it hands to a language model.
    [claim] = answer.obligations({"obligations": [listed]}, "")
    said = (f"recorded state {now['state'].replace('_', ' ').lower()}." if now["state"] else answer.NO_CURRENT_STATE[now["status"]])
    assert claim.text.endswith(f": {said}")
    [record] = llm.compact({"dashboard": {**dashboard, "obligations": [listed]}})[0]["records"]
    assert record["state"] == now["status"]
    return SimpleNamespace(**now, period=tuple(period) if period else None, latest=row["latest_snapshot"], dossier=dossier)


def _stored(f) -> dict:
    from app.db import AdminSession
    from app.models import AssuranceSnapshot
    from app.platform import to_dict
    with AdminSession() as db:
        return {s.snapshot_id: json.dumps(to_dict(s), sort_keys=True, default=str) for s in db.execute(
            select(AssuranceSnapshot).where(AssuranceSnapshot.tenant_id == f.o.tenant)).scalars()}


# ------------------------------------------------------------------------------------------------ which period
@pytest.mark.parametrize("today, period, status", [
    ((2026, 6, 30, 23, 59, 59), None, "NO_SNAPSHOT"),
    ((2026, 7, 1, 0, 0, 0), Q3, "PROVEN"),
    (IN_Q3, Q3, "PROVEN"),
    ((2026, 9, 30, 23, 59, 59), Q3, "PROVEN"),
    ((2026, 10, 1, 0, 0, 0), Q4, "FAILING"),  # [start, end): a period's end is the next one's start
    (IN_Q4, Q4, "FAILING"),
    ((2027, 1, 1, 0, 0, 0), None, "NO_SNAPSHOT")])
def test_the_period_containing_today_is_the_current_one(f, monkeypatch, today, period, status):
    f.test("FAIL", OCTOBER)
    f.freeze(Q4)
    f.freeze(Q3)
    at = today_is(monkeypatch, *today)
    now = _shown(f)
    assert (now.period, now.status, now.valid_at) == (period, status, at.isoformat().replace("+00:00", "Z"))


def test_freezing_an_older_period_again_changes_nothing(f, monkeypatch):
    """Neither the newest snapshot nor the period with the newest records is the current one for that."""
    today_is(monkeypatch, *IN_Q4)
    f.test("FAIL", OCTOBER)
    q4 = f.freeze(Q4)
    before = _shown(f)
    assert (before.snapshot_id, before.status) == (q4["snapshot_id"], "FAILING")
    f.test("PASS", Q3)  # newer than anything recorded about this quarter
    again = f.freeze(Q3)
    assert again["state"] == "PROVEN" and again["record_cutoff_seq"] > q4["record_cutoff_seq"]
    now = _shown(f)
    assert (now.snapshot_id, now.period, now.status) == (q4["snapshot_id"], Q4, "FAILING")
    assert now.record_watermark["record_seq"] > before.record_watermark["record_seq"]
    # It is on record as the last one frozen, and in the history.
    assert now.latest["snapshot_id"] == again["snapshot_id"]
    assert [s["snapshot_id"] for s in now.dossier["snapshots"]] == [
        again["snapshot_id"], q4["snapshot_id"], f.q3["snapshot_id"]]


def test_the_last_completed_period_is_not_taken_in_place_of_a_current_one(f, monkeypatch):
    today_is(monkeypatch, *IN_Q4)
    running = f.freeze(Q4)  # nothing tested yet, and its end is still to come
    now = _shown(f)
    assert (now.snapshot_id, now.status) == (running["snapshot_id"], "NOT_PROVEN")


def test_without_a_result_for_the_current_period_there_is_no_status(f, monkeypatch):
    """The last quarter was PROVEN. That says nothing about this one, on any screen."""
    today_is(monkeypatch, *IN_Q4)
    before = _stored(f)
    now = _shown(f)
    assert (now.status, now.state, now.snapshot_id, now.period, now.not_current_because) == ("NO_SNAPSHOT", None, None, None, None)
    assert (now.latest["snapshot_id"], now.latest["state"]) == (f.q3["snapshot_id"], "PROVEN")
    assert [(s["snapshot_id"], s["state"]) for s in now.dossier["snapshots"]] == [(f.q3["snapshot_id"], "PROVEN")]
    assert _stored(f) == before


def test_a_period_that_has_not_begun_is_not_taken(f, monkeypatch):
    """TIM-REQ-026. It ends last and was frozen last."""
    future = f.freeze(Q1)
    today_is(monkeypatch, *IN_Q4)
    assert _shown(f).status == "NO_SNAPSHOT"
    q4 = f.freeze(Q4)
    f.freeze(Q1)
    assert _shown(f).snapshot_id == q4["snapshot_id"]
    today_is(monkeypatch, *IN_Q1)
    now = _shown(f)
    assert now.period == Q1 and now.snapshot_id != future["snapshot_id"]  # the newest one of that period


def test_the_newest_result_of_the_current_period_is_taken_at_the_latest_watermark(f, monkeypatch):
    today_is(monkeypatch, *IN_Q4)
    f.test("PASS", OCTOBER)
    first = f.freeze(OCTOBER), f.freeze(Q4)
    assert _shown(f).snapshot_id == first[1]["snapshot_id"]
    f.test("FAIL", NOVEMBER)  # recorded, not frozen: the result is of the right period but no longer true
    now = _shown(f)
    assert (now.status, now.state, now.snapshot_id) == ("NOT_CURRENT", None, first[1]["snapshot_id"])
    second = f.freeze(Q4)
    now = _shown(f)
    assert (now.status, now.snapshot_id) == ("FAILING", second["snapshot_id"])


def test_a_result_known_only_after_the_watermark_is_not_taken(f, monkeypatch):
    from app.db import AdminSession
    from app.engines.current_assurance import current_assurance
    at = today_is(monkeypatch, *IN_Q4)
    first = f.freeze(Q4)
    f.test("FAIL", OCTOBER)
    second = f.freeze(Q4)
    with AdminSession() as db:
        def chosen(known_at):
            a = current_assurance(db, f.o.tenant, valid_at=at, known_at=known_at)[f.x.lineage]
            assert (a.valid_at, a.known_at) == (at, known_at)
            return a.snapshot and a.snapshot.snapshot_id
        assert chosen(second["record_cutoff_seq"]) == second["snapshot_id"]
        assert chosen(second["record_cutoff_seq"] - 1) == first["snapshot_id"]
        assert chosen(first["record_cutoff_seq"] - 1) is None


# ------------------------------------------------------------------------------------------------ several periods
def test_several_periods_that_contain_today_give_no_status(f, monkeypatch):
    """A quarter and its year. No rule says which one is current, so neither is shown as the status (TIM §16 "FAIL CLOSED
    ON TIME AMBIGUITY"), and the answer names both."""
    today_is(monkeypatch, *IN_Q4)
    q4 = f.freeze(Q4)
    f.freeze(Q4)  # the same period again is still one period
    assert _shown(f).status == "NOT_PROVEN"
    f.freeze(YEAR)
    now = _shown(f)
    assert (now.status, now.state, now.snapshot_id, now.period) == ("PERIOD_AMBIGUOUS", None, None, None)
    assert now.not_current_because == ("more than one assessed period contains today (2026-01-01 to 2027-01-01; "
                                       "2026-10-01 to 2027-01-01)")
    today_is(monkeypatch, *IN_Q1)
    assert _shown(f).status == "NO_SNAPSHOT"
    assert q4["snapshot_id"] in _stored(f)


# ------------------------------------------------------------------------------------------------ history
def test_a_look_back_is_history_and_still_answers_what_was_known(f, monkeypatch):
    today_is(monkeypatch, *IN_Q4)
    f.test("PASS", OCTOBER)
    known = f.freeze(OCTOBER)["record_cutoff_seq"]
    passing = f.freeze(NOVEMBER)["state"]
    f.test("PASS", NOVEMBER)
    proven = f.freeze(NOVEMBER)
    f.test("FAIL", NOVEMBER)
    failing = f.freeze(NOVEMBER)
    assert (passing, proven["state"], failing["state"], _shown(f).status) == ("NOT_PROVEN", "PROVEN", "FAILING", "FAILING")
    before = _stored(f)
    for cutoff, state in ((proven["record_cutoff_seq"], "PROVEN"), (known, "NOT_PROVEN")):
        back = f.freeze(NOVEMBER, perspective="AS_KNOWN_THEN", record_cutoff_seq=cutoff)
        assert (back["state"], back["record_cutoff_seq"]) == (state, cutoff)
        now = _shown(f)
        assert (now.status, now.snapshot_id) == ("FAILING", failing["snapshot_id"])
    # The past is unchanged: what is stored, its reproduction, and the dossier as it was known then, which states none.
    after = _stored(f)
    assert {k: after[k] for k in before} == before
    r = f.client.get(f"/api/snapshots/{proven['snapshot_id']}/reproduce", headers=H(f.o.auditor))
    assert r.status_code == 200 and r.json()["reproducible"] is True, r.text
    past = _get(f, f"/obligations/{f.x.lineage}?as_of_record_seq={failing['record_cutoff_seq']}")
    assert past["current_assurance"] is None
    assert {s["snapshot_id"]: s["state"] for s in past["snapshots"]}[proven["snapshot_id"]] == "PROVEN"


# ------------------------------------------------------------------------------------------------ closing an issue
def _to_verification(f, issue_type: str) -> str:
    [issue] = [i for i in _get(f, "/issues") if i["issue_type"] == issue_type and i["state"] == "OPEN"]
    assign = [] if issue["owner_actor_id"] else [("assign", {"owner_actor_id": f.o.owner, "reason": "owner"})]
    for path, body in (*assign, *(("transition", {"state": s, "reason": "work"})
                                  for s in ("TRIAGED", "IN_REMEDIATION", "PENDING_VERIFICATION"))):
        r = f.client.post(f"/api/issues/{issue['issue_id']}/{path}", headers=H(f.o.owner), json=body)
        assert r.status_code == 200, r.text
    return issue["issue_id"]


def _close(f, issue_id: str, **result) -> str:
    """CLOSED, or the one reason it was refused for, which wrote nothing."""
    from app.db import AdminSession
    from app.models import AuditEvent, IssueEvent, OutboxEvent

    def written():
        with AdminSession() as db:
            return [db.execute(select(func.count()).select_from(t).where(t.tenant_id == f.o.tenant)).scalar()
                    for t in (AuditEvent, IssueEvent, OutboxEvent)]
    before = written()
    r = f.client.post(f"/api/issues/{issue_id}/close", headers=H(f.o.owner), json={"reason": "Retest passed", **result})
    if r.status_code == 200:
        return r.json()["state"]
    [problem] = r.json()["detail"]["problems"]
    assert r.status_code == 409 and written() == before, r.text
    return problem["code"]


def test_an_older_periods_result_does_not_close_an_issue_of_the_current_period(f, monkeypatch):
    """The issue is this quarter's proof gap. A test has failed since, so the quarter's newest result is no longer the
    state the issue was raised for; the last quarter's PROVEN, frozen again after the work, closed it all the same."""
    today_is(monkeypatch, *IN_Q4)
    assert f.freeze(Q4)["state"] == "NOT_PROVEN"
    gap = _to_verification(f, "PROOF_GAP")
    f.test("FAIL", OCTOBER)
    assert f.freeze(Q4)["state"] == "FAILING"
    f.test("PASS", Q3)
    older = f.freeze(Q3)
    assert older["state"] == "PROVEN"
    assert _close(f, gap, verification_snapshot_id=older["snapshot_id"]) == "VERIFICATION_WRONG_PERIOD"
    # The failure's own issue refuses it as well, and closes on a retest of the time after it.
    failing = _to_verification(f, "OBLIGATION_FAILING")
    f.test("PASS", Q3), f.test("PASS", NOVEMBER)
    assert _close(f, failing, verification_snapshot_id=f.freeze(Q3)["snapshot_id"]) == "VERIFICATION_WRONG_PERIOD"
    assert _close(f, failing, verification_snapshot_id=f.freeze(NOVEMBER)["snapshot_id"]) == "CLOSED"


def test_an_issue_still_closes_on_a_later_result_of_its_own_period(f):
    """Proof that arrived late: the period the gap was found in is PROVEN now."""
    assert f.freeze(OCTOBER)["state"] == "NOT_PROVEN"
    gap = _to_verification(f, "PROOF_GAP")
    f.test("PASS", OCTOBER)
    assert _close(f, gap, verification_snapshot_id=f.freeze(OCTOBER)["snapshot_id"]) == "CLOSED"


def test_an_older_windows_result_does_not_close_a_control_issue_of_the_current_period(f):
    """The control's evidence for November is disputed. Its retest for the last quarter passes."""
    from app.db import AdminSession
    from app.models import ControlImplementation
    with AdminSession() as db:
        control = db.execute(select(ControlImplementation.control_implementation_id).where(
            ControlImplementation.subject_id == f.x.subject)).scalar_one()

    def post(path, body, actor):
        r = f.client.post(f"/api{path}", headers=H(actor), json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def evaluate(window):
        return post(f"/controls/{control}/evaluate", {"window_from": window[0], "window_to": window[1]}, f.o.owner)
    f.test("PASS", NOVEMBER)
    conflict = post("/evidence-conflicts", {"member_evidence_ids": [f.evidence], "description": "disputed"}, f.o.owner)
    assert evaluate(NOVEMBER)["state"] == "REQUIRES_REVIEW"
    review = _to_verification(f, "CONTROL_REVIEW")
    f.x.test("PASS", [f.x.item.id])
    older = evaluate(Q3)
    assert older["state"] == "OPERATING"
    assert _close(f, review, verification_control_evaluation_id=older["evaluation_id"]) == "VERIFICATION_WRONG_PERIOD"
    post(f"/evidence-conflicts/{conflict['conflict_id']}/resolve", {"reason": "settled"}, f.o.cco)
    f.test("PASS", NOVEMBER)
    settled = evaluate(NOVEMBER)
    assert settled["state"] == "OPERATING"
    assert _close(f, review, verification_control_evaluation_id=settled["evaluation_id"]) == "CLOSED"


# ------------------------------------------------------------------------------------------------ cost
def test_the_statements_do_not_grow_with_the_periods(f, monkeypatch):
    from app.db import AdminSession
    from app.engines.current_assurance import current_assurance
    at = today_is(monkeypatch, *IN_Q4)

    def statements() -> int:
        with AdminSession() as db:
            n, bind = [], db.connection()
            hook = lambda *a: n.append(1)  # noqa: E731
            event.listen(bind, "before_cursor_execute", hook)
            try:
                assert current_assurance(db, f.o.tenant)[f.x.lineage].valid_at == at
            finally:
                event.remove(bind, "before_cursor_execute", hook)
            return len(n)
    f.freeze(Q4)
    before = statements()
    for period in (OCTOBER, Q3, Q1, Q4, ("2026-01-01T00:00:00Z", "2026-07-01T00:00:00Z")):
        f.freeze(period)
    assert statements() == before
