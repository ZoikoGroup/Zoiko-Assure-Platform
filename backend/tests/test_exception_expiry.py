"""An exception has effect only inside its approved interval (BR-38).

Defect corrected: nothing is recorded when an approved interval ends, so the exception keeps its recorded state APPROVED.
The obligation register counted every APPROVED exception as open, whatever its interval, and the exception list, a
decision's answer and the dossier said no more than APPROVED: an exception that had ended, or had not begun, was still
shown as in effect. The roll-up always took the interval into account; the tests of section 3 to 5 pin that.

Controlling text:
  * ZA-GLS-001 §07: APPROVED "Authorized exception is active for its exact scope and time interval"; EXPIRED "Approved
    interval ended; exception no longer has prospective effect"; REVOKED, SUPERSEDED, REJECTED, PENDING_APPROVAL.
  * FR-ASS-005: "Expired exceptions automatically cease to contribute to satisfaction."
  * ZA-STA-001 §10: an exception never changes the underlying state; expired or revoked, "Underlying assurance unchanged;
    treatment no longer prospectively active"; "underlying assurance snapshot remains the same for its historical period".
    STA-REQ-014, GLS-REQ-006/016 (treatment kept apart from state); STA-REQ-021/032 (snapshots pinned and reproducible).
  * ZA-TIM-001 §02 (UTC instants, half-open [start, end)), §9 (an exception's start and end are segment boundaries),
    TIM-REQ-006/030 (what was known then stays what was known then).
  * WF-STA-04: "Expired/out-of-scope/revoked compensation or exception shown as inactive; never silently reused".

"Now" is moved by key_evidence_support.today_is; every record keeps its real recording time. Each test has an
organisation or an obligation of its own. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import codes
from conftest import H
from key_evidence_support import QUARTER, new_organisation, proven_obligation, today_is
from test_authorization import db_fingerprint


def _utc(month: int, day: int = 1) -> datetime:
    return datetime(2026, month, day, tzinfo=timezone.utc)


JUL, OCT = _utc(7), _utc(10)          # the assessed period (QUARTER)
START, END = _utc(8), _utc(8, 21)     # the exception's approved interval, inside it
US = timedelta(microseconds=1)
NEXT = (OCT, _utc(12))                # a period after it that nothing was tested in


# ------------------------------------------------------------------------------------------------ records
@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


def _ok(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def _get(client, o, path):
    return _ok(client.get(f"/api{path}", headers=H(o.cco)))


def _obligation(client, o, kind: str = "FAILING"):
    """An obligation whose assurance over QUARTER is ``kind``, by its control's one test."""
    x = proven_obligation(client, o)
    if kind == "FAILING":
        x.test("FAIL")
    elif kind == "NOT_PROVEN":
        _ok(client.post(f"/api/evidence/{x.item.id}/invalidate", headers=H(o.owner), json={"reason": "probe"}))
    x.control = _control(x)
    return x


def _control(x) -> str:
    from app.db import AdminSession
    from app.models import ControlImplementation
    with AdminSession() as db:
        return db.execute(select(ControlImplementation.control_implementation_id).where(
            ControlImplementation.subject_id == x.subject)).scalar_one()


def _request(client, o, target: str, start=START, end=END, kind="OBLIGATION", **headers) -> dict:
    text = lambda v: v if isinstance(v, str) else v.isoformat()  # noqa: E731
    return _ok(client.post("/api/exceptions", headers={**H(o.owner), **headers}, json={
        "target_type": kind, "target_id": target, "reason": "approved deviation", "valid_from": text(start),
        "valid_to": text(end)}))


def _decide(client, o, exception_id: str, decision: str = "APPROVE") -> dict:
    return _ok(client.post(f"/api/exceptions/{exception_id}/decide", headers=H(o.cco),
                           json={"decision": decision, "reason": "board"}))


def _approved(client, o, target: str, *a, **k) -> str:
    x = _request(client, o, target, *a, **k)["exception_id"]
    _decide(client, o, x)
    return x


def _stored(o, target: str, state: str, start=START, end=END, *, history=True) -> str:
    """An exception that was already in ``state`` when its history began (the migration-0008 baseline): no route writes
    SUPERSEDED or EXPIRED. Without ``history``, one whose history is missing."""
    from app.db import AdminSession
    from app.engines.governance import MIGRATION_BASELINE_EVENT
    from app.models import ExceptionEvent, ExceptionRecord, new_id
    from app.platform import next_record_seq
    exception_id = new_id()
    with AdminSession() as db:
        same = dict(exception_id=exception_id, tenant_id=o.tenant, target_type="OBLIGATION", target_id=target,
                    reason="earlier record", valid_from=start, valid_to=end, record_seq=next_record_seq(db))
        db.add(ExceptionRecord(**same, state=state, requested_by=o.owner, approved_by=o.cco))
        if history:
            db.add(ExceptionEvent(**same, event_type=MIGRATION_BASELINE_EVENT, from_state=None, to_state=state, actor_id="migration"))
        db.commit()
    return exception_id


def _at(monkeypatch, instant: datetime) -> None:
    i = instant.astimezone(timezone.utc)
    today_is(monkeypatch, i.year, i.month, i.day, i.hour, i.minute, i.second, i.microsecond)


def _registered(client, o, x) -> dict:
    """The obligation's row of the register, which the bare list and the pages must give alike."""
    [row] = [r for r in _get(client, o, "/obligations") if r["lineage_id"] == x.lineage]
    [paged] = [r for r in _get(client, o, "/obligations?limit=200")["items"] if r["lineage_id"] == x.lineage]
    assert row == paged
    return row


def _open(client, o, x) -> int:
    return _registered(client, o, x)["open_exceptions"]


def _shown(client, o, x, exception_id: str) -> tuple[str | None, str | None]:
    """(recorded state, effective state) of an exception on the obligation: the list, its pages and the dossier agree."""
    of = lambda rows: next((r["state"], r["effective_state"]) for r in rows if r["exception_id"] == exception_id)  # noqa: E731
    seen = {of(_get(client, o, "/exceptions")), of(_get(client, o, "/exceptions?limit=200")["items"]),
            of(_get(client, o, f"/obligations/{x.lineage}")["exceptions"])}
    assert len(seen) == 1, seen
    return seen.pop()


def _evaluate(client, o, x, start=JUL, end=OCT, cutoff=None) -> dict:
    body = {"period_from": start.isoformat(), "period_to": end.isoformat()}
    return _ok(client.post(f"/api/obligations/{x.lineage}/preview", headers=H(o.cco),
                           json=body if cutoff is None else {**body, "record_cutoff_seq": cutoff}))


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _instant(v) -> datetime:
    return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc)


def _treated(r: dict) -> list[tuple]:
    """The parts of the period that carry an exception: (start, end, exceptions)."""
    return [(*map(_instant, s["segment_range"]), sorted(t["exception_id"] for t in s["exception_treatments"]))
            for s in r["segments"] if s["exception_treatments"]]


def _assurance(r: dict, at: datetime) -> tuple:
    """What the evaluation says of the obligation at one instant, exceptions apart: the state, why, and the result of the
    expression and of each control."""
    [s] = [s for s in r["segments"] if _instant(s["segment_range"][0]) <= at < _instant(s["segment_range"][1])]
    return (s["assurance_state"], s["expression_result"], s["reason_codes"], s["expression_version_id"],
            [(l["control_implementation_id"], l["control_state"], l["reason_codes"]) for l in s["leaf_evaluations"]])


AROUND = (JUL, START - US, START, _utc(8, 10), END - US, END, END + US, OCT - US)


# ------------------------------------------------------------------------------------------------ 1. in force now
@pytest.mark.parametrize("instant, in_force", [
    (JUL, 0), (START - US, 0), (START, 1), (_utc(8, 10), 1), (END - US, 1), (END, 0), (END + US, 0), (_utc(9, 1), 0),
    (_utc(12, 30), 0)], ids=lambda v: v.isoformat() if isinstance(v, datetime) else str(v))
def test_an_approved_exception_is_open_only_inside_its_interval(client, org, monkeypatch, instant, in_force):
    """In force from its first instant and ended at the very instant valid_to (TIM §02 half-open), months later too."""
    x = _obligation(client, org)
    e = _approved(client, org, x.lineage)
    _at(monkeypatch, instant)
    assert _open(client, org, x) == in_force
    # The decision stays on record. What it amounts to now is said beside it; one still to begin is not yet expired.
    assert _shown(client, org, x, e) == ("APPROVED", "EXPIRED" if instant >= END else "APPROVED")


@pytest.mark.parametrize("start, end", [
    ("2026-08-01T05:30:00+05:30", "2026-08-21T05:30:00+05:30"), ("2026-07-31T16:00:00-08:00", "2026-08-20T16:00:00-08:00"),
    ("2026-08-01T00:00:00Z", "2026-08-21T14:00:00+14:00")])
def test_the_end_is_one_instant_whatever_the_offset_it_was_given_in(client, org, monkeypatch, start, end):
    x = _obligation(client, org)
    e = _approved(client, org, x.lineage, start, end)
    seen = []
    for instant in (START - US, START, END - US, END):
        with monkeypatch.context() as m:
            _at(m, instant)
            seen.append((_open(client, org, x), _shown(client, org, x, e)[1]))
    assert seen == [(0, "APPROVED"), (1, "APPROVED"), (1, "APPROVED"), (0, "EXPIRED")]
    assert _treated(_evaluate(client, org, x)) == [(START, END, [e])]


@pytest.mark.parametrize("state", ["PENDING_APPROVAL", "REJECTED", "REVOKED", "SUPERSEDED", "EXPIRED"])
def test_only_an_approval_expires_and_every_other_state_stays_as_recorded(client, org, monkeypatch, state):
    """Pending, rejected, revoked, superseded and recorded as expired: never in force, and never renamed by the clock."""
    x = _obligation(client, org)
    if state in ("SUPERSEDED", "EXPIRED"):
        e = _stored(org, x.lineage, state)
    else:
        e = _request(client, org, x.lineage)["exception_id"]
        for decision in {"REJECTED": ["REJECT"], "REVOKED": ["APPROVE", "REVOKE"]}.get(state, []):
            _decide(client, org, e, decision)
    for instant in (START - US, _utc(8, 10), END, _utc(9)):
        with monkeypatch.context() as m:
            _at(m, instant)
            assert _open(client, org, x) == 0 and _shown(client, org, x, e) == (state, state), instant
    # Nor does it treat any part of the period, before or after its end.
    r = _evaluate(client, org, x)
    assert _treated(r) == [] and r["state"] == "FAILING"


def test_an_exception_approved_after_its_interval_ended_is_never_in_force_now(client, org, monkeypatch):
    """STA §10 "Exception approved retroactively": a treatment of the period it names, and no effect from then on."""
    x = _obligation(client, org)
    before = _seq()
    _at(monkeypatch, _utc(9, 10))
    asked = _request(client, org, x.lineage)
    assert (asked["state"], asked["effective_state"]) == ("PENDING_APPROVAL", "PENDING_APPROVAL")
    known = _seq()
    decided = _decide(client, org, asked["exception_id"])
    assert (decided["state"], decided["effective_state"]) == ("APPROVED", "EXPIRED")
    assert _open(client, org, x) == 0
    assert _treated(_evaluate(client, org, x)) == [(START, END, [asked["exception_id"]])]
    for cutoff in (before, known):  # "what was known then" still shows not approved
        assert _treated(_evaluate(client, org, x, cutoff=cutoff)) == []


def test_a_renewal_takes_over_at_the_instant_the_first_one_ends(client, org, monkeypatch):
    x = _obligation(client, org)
    first, second = _approved(client, org, x.lineage), _approved(client, org, x.lineage, END, _utc(9, 11))
    seen = []
    for instant in (END - US, END, _utc(9, 11) - US, _utc(9, 11)):
        with monkeypatch.context() as m:
            _at(m, instant)
            seen.append((_open(client, org, x), _shown(client, org, x, first)[1], _shown(client, org, x, second)[1]))
    assert seen == [(1, "APPROVED", "APPROVED"), (1, "EXPIRED", "APPROVED"), (1, "EXPIRED", "APPROVED"),
                    (0, "EXPIRED", "EXPIRED")]  # neither a gap nor two at once
    assert _treated(_evaluate(client, org, x)) == [(START, END, [first]), (END, _utc(9, 11), [second])]


def test_each_exception_ends_by_itself_for_its_own_target_and_organisation(client, monkeypatch):
    o, other = new_organisation(), new_organisation()
    x, y, z = _obligation(client, o), _obligation(client, o), _obligation(client, other)
    _approved(client, o, x.lineage)                                  # x: one that ends, one that goes on
    _approved(client, o, x.lineage, START, OCT)
    _approved(client, o, y.lineage, START, _utc(8, 11))              # y: an earlier end
    _approved(client, o, y.control, kind="CONTROL")                  # on a control, not on the obligation itself
    _approved(client, other, z.lineage, START, OCT)
    seen = []
    for instant in (_utc(8, 11) - US, _utc(8, 11), END, OCT):
        with monkeypatch.context() as m:
            _at(m, instant)
            seen.append((_open(client, o, x), _open(client, o, y), _open(client, other, z)))
    assert seen == [(2, 1, 1), (2, 0, 1), (1, 0, 1), (0, 0, 0)]


# ------------------------------------------------------------------------------------------------ 2. what the answers say
def test_every_answer_gives_the_recorded_and_the_effective_state(client, org, monkeypatch):
    """The answer to a request, to its retry and to a decision, read before and after the end. Reading records nothing."""
    x = _obligation(client, org)
    key = {"Idempotency-Key": f"br38-{x.lineage}"}
    asked = _request(client, org, x.lineage, **key)
    assert _decide(client, org, asked["exception_id"])["state"] == "APPROVED"
    before = db_fingerprint()
    for instant, effective in ((END - US, "APPROVED"), (END, "EXPIRED"), (_utc(12, 30), "EXPIRED")):
        with monkeypatch.context() as m:
            _at(m, instant)
            assert _shown(client, org, x, asked["exception_id"]) == ("APPROVED", effective)
            again = _request(client, org, x.lineage, **key)  # a retry: the exception as it is now
            assert (again["exception_id"], again["state"], again["effective_state"]) == (
                asked["exception_id"], "APPROVED", effective)
            history = _get(client, org, f"/exceptions/{asked['exception_id']}/events")
            assert [e["to_state"] for e in history] == ["PENDING_APPROVAL", "APPROVED"]
    assert db_fingerprint() == before


def test_a_decision_after_the_end_is_answered_with_what_it_amounts_to(client, org, monkeypatch):
    x = _obligation(client, org)
    e = _request(client, org, x.lineage)["exception_id"]
    _at(monkeypatch, END)
    assert _decide(client, org, e)["effective_state"] == "EXPIRED"
    revoked = _decide(client, org, e, "REVOKE")
    assert (revoked["state"], revoked["effective_state"]) == ("REVOKED", "REVOKED")


def test_the_dossier_at_an_earlier_cutoff_keeps_the_state_known_then(client, org, monkeypatch):
    """TIM-REQ-006/030: requested, approved and revoked as known at each cutoff. An approval known then is not shown as
    still in effect once its interval has ended."""
    x = _obligation(client, org)
    e = _request(client, org, x.lineage)["exception_id"]
    asked = _seq()
    _decide(client, org, e)
    approved = _seq()
    _decide(client, org, e, "REVOKE")
    revoked = _seq()
    seen = {}
    for instant in (END - US, END):
        with monkeypatch.context() as m:
            _at(m, instant)
            for name, cutoff in (("asked", asked), ("approved", approved), ("revoked", revoked)):
                [d] = _get(client, org, f"/obligations/{x.lineage}?as_of_record_seq={cutoff}")["exceptions"]
                seen[name, instant] = (d["state"], d["effective_state"])
    assert seen == {
        ("asked", END - US): ("PENDING_APPROVAL",) * 2, ("asked", END): ("PENDING_APPROVAL",) * 2,
        ("approved", END - US): ("APPROVED", "APPROVED"), ("approved", END): ("APPROVED", "EXPIRED"),
        ("revoked", END - US): ("REVOKED",) * 2, ("revoked", END): ("REVOKED",) * 2}


def test_a_state_the_history_does_not_prove_is_not_called_expired(client, monkeypatch):
    o = new_organisation()
    x = _obligation(client, o)
    e = _stored(o, x.lineage, "APPROVED", history=False)
    _at(monkeypatch, END)
    [d] = _get(client, o, f"/obligations/{x.lineage}?as_of_record_seq={_seq()}")["exceptions"]
    assert (d["exception_id"], d["state"], d["effective_state"]) == (e, None, None)


@pytest.mark.parametrize("state", [*codes.DIMENSIONS["exception_workflow"], None])
def test_the_effective_state_of_every_recorded_state(state):
    """The rule itself, for every state of ZA-GLS-001 §07 and for instants with any offset or none (UTC)."""
    from app.engines.governance import effective_exception_state
    ended = "EXPIRED" if state == "APPROVED" else state
    india = timezone(timedelta(hours=5, minutes=30))
    for end in (END, END.replace(tzinfo=None), END.astimezone(india)):
        assert [effective_exception_state(state, end, at) for at in (END - US, END, END + US, END.astimezone(india))] == [
            state, ended, ended, ended]


# ------------------------------------------------------------------------------------------------ 3. evaluation
@pytest.mark.parametrize("target", ["OBLIGATION", "CONTROL"])
@pytest.mark.parametrize("kind", ["FAILING", "NOT_PROVEN", "PROVEN"])
def test_neither_approval_nor_expiry_changes_what_was_proven(client, org, kind, target):
    """STA §10, STA-REQ-014: at every instant before, inside and after the interval the state, its reasons and the result
    of the expression and of each control are those of the obligation without the exception. The treatment stands beside
    them inside the interval, and stops at its end."""
    x = _obligation(client, org, kind)
    without = _evaluate(client, org, x)
    assert without["state"] == kind and _treated(without) == []
    e = _approved(client, org, x.lineage if target == "OBLIGATION" else x.control, kind=target)
    r = _evaluate(client, org, x)
    assert (r["state"], r["reason_codes"]) == (kind, without["reason_codes"])
    assert [_assurance(r, i) for i in AROUND] == [_assurance(without, i) for i in AROUND]
    assert _treated(r) == [(START, END, [e])]


@pytest.mark.parametrize("target", ["OBLIGATION", "CONTROL"])
@pytest.mark.parametrize("kind", ["FAILING", "NOT_PROVEN"])
def test_a_period_after_the_end_owes_nothing_to_the_exception(client, org, kind, target):
    """An expired exception satisfies neither the obligation nor the control: from the instant it ends, a period reads
    as if it had never been approved. So does a period that ends as it begins."""
    x = _obligation(client, org, kind)
    periods = ((END, OCT), (END + US, OCT), (JUL, START), NEXT)
    without = [_evaluate(client, org, x, *p) for p in periods]
    e = _approved(client, org, x.lineage if target == "OBLIGATION" else x.control, kind=target)
    for p, plain in zip(periods, without):
        r = _evaluate(client, org, x, *p)
        assert r["state"] == plain["state"] != "PROVEN" and r["reason_codes"] == plain["reason_codes"]
        assert r["exception_treatments"] == [] and _treated(r) == [] and len(r["segments"]) == len(plain["segments"])
        assert _assurance(r, p[0]) == _assurance(plain, p[0])
    # One microsecond earlier it still applies, for exactly that microsecond, and the state is no different.
    edge = _evaluate(client, org, x, END - US, OCT)
    assert _treated(edge) == [(END - US, END, [e])] and edge["state"] == without[0]["state"]


def test_an_exception_for_another_scope_or_period_never_treats_this_one(client, org):
    x, y = _obligation(client, org), _obligation(client, org)
    _approved(client, org, y.lineage)
    _approved(client, org, y.control, kind="CONTROL")
    assert _evaluate(client, org, x)["exception_treatments"] == []
    later = _approved(client, org, x.lineage, *NEXT)
    assert _treated(_evaluate(client, org, x)) == []
    assert _treated(_evaluate(client, org, x, *NEXT)) == [(*NEXT, [later])]
    assert _evaluate(client, org, x, *NEXT)["state"] == "NOT_PROVEN"


# ------------------------------------------------------------------------------------------------ 4. history
def test_a_historical_evaluation_reproduces_the_exception_of_its_cutoff_and_period(client, org, monkeypatch):
    """Before the request, while pending, approved and revoked; evaluated while in force and long after the end."""
    x = _obligation(client, org)
    cutoffs = {"none": _seq()}
    e = _request(client, org, x.lineage)["exception_id"]
    cutoffs["PENDING_APPROVAL"] = _seq()
    _decide(client, org, e)
    cutoffs["APPROVED"] = _seq()
    _decide(client, org, e, "REVOKE")
    cutoffs["REVOKED"] = _seq()
    answers = []
    for instant in (_utc(8, 10), _utc(12, 30)):
        with monkeypatch.context() as m:
            _at(m, instant)
            got = {}
            for name, cutoff in cutoffs.items():
                whole, after = (_evaluate(client, org, x, *p, cutoff) for p in ((JUL, OCT), (END, OCT)))
                assert whole["state"] == after["state"] == "FAILING"
                assert [t["state"] for t in whole["exception_treatments"]] == ([] if name == "none" else [name])
                assert _treated(whole) == ([(START, END, [e])] if name == "APPROVED" else [])
                assert after["exception_treatments"] == [] and _treated(after) == []
                got[name] = whole
            answers.append(got)
    assert answers[0] == answers[1]  # the interval decides, never the day on which it is asked


def test_a_frozen_snapshot_is_the_same_after_the_exception_ends_and_can_be_reproduced(client, org, monkeypatch):
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, ExceptionRecord
    x = _obligation(client, org)
    e = _approved(client, org, x.lineage)

    def stored(model, key) -> dict:
        with AdminSession() as db:
            row = db.get(model, key)
            return {c.key: getattr(row, c.key) for c in model.__table__.columns}
    _at(monkeypatch, _utc(8, 10))
    snap = x.freeze()["snapshot_id"]
    frozen, approval = stored(AssuranceSnapshot, snap), stored(ExceptionRecord, e)
    assert frozen["state"] == "FAILING" and [t["state"] for t in frozen["exception_treatments"]] == ["APPROVED"]
    before = db_fingerprint()
    for instant in (END - US, END, _utc(12, 30)):
        _at(monkeypatch, instant)
        assert _get(client, org, f"/snapshots/{snap}/reproduce")["status"] == "REPRODUCED"
        assert [t["exception_id"] for t in _get(client, org, f"/snapshots/{snap}")["exception_treatments"]] == [e]
        _shown(client, org, x, e)
        _open(client, org, x)
    # Nothing is recorded when it ends, in the snapshot, in the exception or anywhere else.
    assert db_fingerprint() == before
    # A later withdrawal is a record of its own. The snapshot keeps what was known, and still reproduces it.
    _decide(client, org, e, "REVOKE")
    assert stored(AssuranceSnapshot, snap) == frozen
    assert stored(ExceptionRecord, e) == {**approval, "state": "REVOKED"}
    assert _get(client, org, f"/snapshots/{snap}/reproduce")["status"] == "REPRODUCED"


# ------------------------------------------------------------------------------------------------ 5. the current state
@pytest.mark.parametrize("kind", ["FAILING", "PROVEN"])
def test_the_current_assurance_is_the_same_before_and_after_the_end(client, kind, monkeypatch):
    """STA §10 "Exception expires": the treatment is re-evaluated at once, the assurance is not. The approval overtakes a
    snapshot (it is a new record the snapshot does not hold); the end of the interval does not."""
    o = new_organisation()
    x, untouched = _obligation(client, o, kind), _obligation(client, o, "PROVEN")
    x.freeze()
    untouched.freeze()
    _at(monkeypatch, _utc(8, 10))
    assert _registered(client, o, x)["current_assurance"]["status"] == kind
    _approved(client, o, x.lineage)
    assert _registered(client, o, x)["current_assurance"]["status"] == "NOT_CURRENT"
    snap = x.freeze()["snapshot_id"]
    seen = {}
    for instant in (END - US, END, OCT - US):
        _at(monkeypatch, instant)
        row, dossier = _registered(client, o, x), _get(client, o, f"/obligations/{x.lineage}")
        seen[instant] = row["open_exceptions"]
        for now in (row["current_assurance"], dossier["current_assurance"]):
            assert (now["status"], now["state"], now["snapshot_id"], now["not_current_because"]) == (kind, kind, snap, None)
        assert _registered(client, o, untouched)["current_assurance"]["status"] == "PROVEN"
        assert _registered(client, o, untouched)["open_exceptions"] == 0
        totals = _get(client, o, "/dashboard")["assurance_totals"]
        assert {k: n for k, n in totals.items() if n} == ({"PROVEN": 2} if kind == "PROVEN" else {"PROVEN": 1, "FAILING": 1})
    assert seen == {END - US: 1, END: 0, OCT - US: 0}


def test_a_snapshot_frozen_after_the_end_still_tells_when_the_exception_applied(client, org, monkeypatch):
    """The same period frozen again later is the same result: its treatment inside the interval, none after it."""
    x = _obligation(client, org)
    e = _approved(client, org, x.lineage)
    _at(monkeypatch, _utc(8, 10))
    first = x.freeze()
    _at(monkeypatch, _utc(9, 10))
    second = x.freeze()
    assert first["snapshot_id"] != second["snapshot_id"]
    for r in (first, second):
        assert (r["state"], _treated(r)) == ("FAILING", [(START, END, [e])])
