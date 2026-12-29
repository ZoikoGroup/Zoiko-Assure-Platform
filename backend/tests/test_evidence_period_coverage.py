"""Evidence proves the period it covers, whatever window a test run claims (ZA-TIM-001 §08 Evidence.coverage_range "Period/
population the evidence demonstrates. Primary period-proof coverage"; §08 auditor rule "A recent October screenshot with
a 'current' status is not automatically Q3 proof"; §09 boundary "Evidence coverage start/end"; ZA-STA-001 §04 rule 3, §05
CURRENT "Yes, if ... coverage requirements satisfied"; 28 December 2026).

Reproduced first: evidence of August with a year's validity, attached to a PASS run that claims October, made October
OPERATING and its obligation PROVEN. The run was checked for overlap with the period, the evidence for expiry, and nobody
compared what the evidence covers with either."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest

from conftest import H
from test_control_evaluation_integrity import (C, CCO, ENT, KEY_A, NOV, OCT, OWNER, SEP, TA, _control, _evaluate,  # noqa: F401
                                               _obligation, _period, _run, _state, _subject, org)

AUG = datetime(2026, 8, 1, tzinfo=timezone.utc)
OCT10, OCT20 = OCT + timedelta(days=9), OCT + timedelta(days=19)
GAP = ("NOT_EVALUATED", ["COVERAGE_GAP"])
PROVEN = ("OPERATING", [])


def _covering(client, start: datetime, end: datetime, *, days: int = 400) -> str:
    """Evidence that covers [start, end) and expires long after every period used here."""
    r = client.post("/api/evidence/upload", headers=H(OWNER),
                    files={"file": ("proof.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": ENT, "title": "Probe record", "coverage_from": start.isoformat(),
                          "coverage_to": end.isoformat(), "validity_days": str(days)})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _result(r) -> tuple:
    assert r.status_code == 200, r.text
    return r.json()["state"], r.json()["reason_codes"]


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.parametrize("start, end, expected", [
    pytest.param(AUG, SEP, GAP, id="of an earlier period"),
    pytest.param(NOV, NOV + timedelta(days=30), GAP, id="of a later period"),
    pytest.param(OCT, OCT10, GAP, id="of its first days"),
    pytest.param(OCT20, NOV, GAP, id="of its last days"),
    pytest.param(OCT, OCT, GAP, id="of an instant"),
    pytest.param(OCT, NOV, PROVEN, id="of exactly the period"),
    pytest.param(AUG, NOV + timedelta(days=30), PROVEN, id="of more than the period")])
def test_a_passing_run_proves_what_its_evidence_covers(client, org, start, end, expected):  # noqa: F811
    ci, (td,) = _control(client, _subject())
    _run(client, td, "PASS", evidence=[_covering(client, start, end)])
    assert _result(_evaluate(client, ci)) == expected


def test_each_part_of_the_window_needs_evidence_that_covers_it(client, org):  # noqa: F811
    """Items may cover the window between them: the monthly exports behind a quarterly review."""
    ci, (td,) = _control(client, _subject())
    _run(client, td, "PASS", evidence=[_covering(client, OCT, OCT10), _covering(client, OCT20, NOV)])
    assert _result(_evaluate(client, ci)) == GAP
    for a, b, expected in ((OCT, OCT10, PROVEN), (OCT20, NOV, PROVEN), (OCT10, OCT20, GAP),
                           (OCT10 - timedelta(days=1), OCT10 + timedelta(seconds=1), GAP)):
        assert _result(_state(client, ci, a, b)) == expected, (a, b)
    _run(client, td, "PASS", evidence=[_covering(client, OCT10, OCT20)])
    assert _result(_evaluate(client, ci)) == PROVEN


def test_evidence_does_not_prove_more_than_the_run_assessed(client, org):  # noqa: F811
    ci, (td,) = _control(client, _subject())
    _run(client, td, "PASS", start=OCT, end=OCT10, evidence=[_covering(client, AUG, NOV)])
    assert _result(_state(client, ci, OCT, OCT10)) == PROVEN and _result(_evaluate(client, ci)) == GAP


def test_a_failure_stands_whatever_its_evidence_covers(client, org):  # noqa: F811
    ci, (td,) = _control(client, _subject())
    _run(client, td, "FAIL", evidence=[_covering(client, AUG, SEP)])
    assert _evaluate(client, ci).json()["state"] == "FAILING"


def test_the_period_is_proven_only_where_it_is_covered(client, org):  # noqa: F811
    """The snapshot cuts the period where the coverage starts and ends, names what is missing and is reproduced; the
    stored evaluation shows the coverage it was decided on."""
    s = _subject()
    ci, (td,) = _control(client, s)
    evidence = _covering(client, OCT10, OCT20)
    _run(client, td, "PASS", evidence=[evidence])
    r = _period(client, _obligation(s, {"node_type": "ALL", "node_id": "n0", "children": [C(KEY_A, "n1")]}), persist=True)
    assert r.status_code == 200, r.text
    snap = r.json()
    assert snap["state"] == "NOT_PROVEN"
    assert [([_utc(x) for x in g["segment_range"]], g["assurance_state"], g["leaf_evaluations"][0]["reason_codes"])
            for g in snap["segments"]] == [([OCT, OCT10], "NOT_PROVEN", ["COVERAGE_GAP"]), ([OCT10, OCT20], "PROVEN", []),
                                           ([OCT20, NOV], "NOT_PROVEN", ["COVERAGE_GAP"])]
    rep = client.get(f"/api/snapshots/{snap['snapshot_id']}/reproduce", headers=H(CCO)).json()
    assert rep["status"] == "REPRODUCED", rep
    [row] = _state(client, ci, OCT10, OCT20).json()["tests"][0]["evidence"]
    assert row["evidence_id"] == evidence and [_utc(x) for x in row["coverage"]] == [OCT10, OCT20]


def test_the_earlier_evaluator_still_answers_as_it_did(client, org):  # noqa: F811
    """A snapshot stored by rollup-1.0 is reproduced with control-eval-1.0, which believed the run's window."""
    from app import codes
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import ControlImplementation
    from app.platform import current_watermark
    [old] = codes.EARLIER_ROLLUP_ENGINES.values()
    ci, (td,) = _control(client, _subject())
    _run(client, td, "PASS", evidence=[_covering(client, AUG, SEP)])
    with AdminSession() as db:
        row, seq = db.get(ControlImplementation, ci), current_watermark(db)["record_seq"]
        now, then = (asr.evaluate_control(db, row, OCT, NOV, seq, persist=False, evaluator=v) for v in (None, old))
        assert (now["state"], then["state"]) == ("NOT_EVALUATED", "OPERATING")
        assert now["dependency_digest"] != then["dependency_digest"]
        with pytest.raises(ValueError, match="never stores"):
            asr.evaluate_control(db, row, OCT, NOV, seq, evaluator=old)
