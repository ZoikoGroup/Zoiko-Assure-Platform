"""ASR-01: only admissible proof makes a control OPERATING or an obligation PROVEN (roll-up 1.2, control evaluator 1.2).

ZA-STA-001 §05 (INVALID, STALE, ERASED, CONFLICTING; "Manual upload may explain/remediate but cannot alone produce
OPERATING"), §13 "Required action completed within window with required evidence -> PROVEN", §14 "Evidence integrity check
fails -> Evidence INVALID; control normally NOT_EVALUATED"; STA-REQ-006, 020, 025, 026, 032; EVD-REQ-032; ZA-EVD-001 §16
"Mark affected evidence integrity INVALID/incident-linked; downstream assurance re-evaluates"; TIM-REQ-006, 015.

Four paths gave PROVEN without proof, each pinned here:
  E1  evidence whose integrity check FAILED still proved the control it was used for;
  E2  a deadline was met by any evidence named for it: withdrawn, erased, damaged or expired;
  E3  a deadline could be recorded as met on a day that has not come;
  E4  one item from a system let manual uploads prove the rest of the period of a control that requires automation.
What the engines 1.0 and 1.1 answered is still reproduced as they answered it.

Every assessed date is fixed and past unless a test is about the future. Runs on SQLite and on PostgreSQL 17.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from conftest import H
from key_evidence_support import captured, proven_obligation
from test_authorization import db_fingerprint
from test_issue_closure_failed_controls import A, AUGUST, OCTOBER, SEPTEMBER, Case, day, leaf, of

NEVER, OK, FAILED = "NOT_YET_CHECKED", "VERIFIED", "FAILED"
DEADLINES = {"node_type": "OCCURRENCES", "node_id": "due"}
DUE, DONE = day(9, 15), day(9, 10)


# ------------------------------------------------------------------------------------------------ what people do
def item(c: Case, **data):
    """Another captured item of the organisation's; by default it covers the whole year."""
    return captured(c.client, c.o, **{"coverage_from": "2026-01-01T00:00:00Z", "coverage_to": "2026-12-28T00:00:00Z",
                                      "validity_days": "400", **data})


def check(c: Case, evidence, expected: str) -> None:
    r = c.client.post(f"/api/evidence/{evidence.id}/verify", headers=H(c.o.auditor))
    assert r.status_code == 200 and r.json()["result"] == expected, r.text


def damage(c: Case, evidence) -> None:
    evidence.path.write_bytes(b"altered after it was captured")
    check(c, evidence, FAILED)


def restore(c: Case, evidence) -> None:
    evidence.path.write_bytes(evidence.stored)
    check(c, evidence, OK)


def withdraw(c: Case, evidence) -> None:
    c.ok(c.post(c.o.owner, f"/evidence/{evidence.id}/invalidate", {"reason": "it was forged"}))


def erase(c: Case, evidence) -> None:
    c.ok(c.post(c.o.cco, f"/evidence/{evidence.id}/erase", {"reason": "an erasure request"}))


def dispute(c: Case, evidence) -> str:
    r = c.post(c.o.owner, "/evidence-conflicts", {"member_evidence_ids": [evidence.id], "description": "two receipts"})
    assert r.status_code in (200, 201), r.text
    return r.json()["conflict_id"]


def from_a_system(c: Case, *evidence) -> None:
    """Evidence as a connector captures it: the API's only capture route is the manual upload."""
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        for e in evidence:
            db.get(EvidenceArtifact, e.id).origin_class = "SYSTEM_DIRECT"
        db.commit()


def scheduled(c: Case, due: datetime = DUE) -> str:
    return c.ok(c.post(c.o.owner, f"/obligations/{c.lineage}/occurrences", {
        "window_from": (due - timedelta(days=20)).isoformat(), "due_at": due.isoformat()}))["occurrence_id"]


def fulfil(c: Case, occurrence: str, at: datetime, *evidence):
    return c.post(c.o.owner, f"/occurrences/{occurrence}/fulfil", {"fulfilled_at": at.isoformat(),
                                                                   "evidence_ids": [e.id for e in evidence]})


def recorded(c: Case, occurrence: str, at: datetime, *evidence) -> None:
    """A fulfilment as it could be recorded before this change: the row and its event, whatever the evidence."""
    from app.db import AdminSession
    from app.models import ObligationOccurrence, ObligationOccurrenceEvent
    from app.platform import next_record_seq
    ids = [e.id for e in evidence]
    with AdminSession() as db:
        o = db.get(ObligationOccurrence, occurrence)
        o.fulfilled_at, o.evidence_ids = at, ids
        db.add(ObligationOccurrenceEvent(occurrence_id=occurrence, tenant_id=c.o.tenant, obligation_lineage_id=c.lineage,
                                         event_type="FULFILLED", actor_id=c.o.owner, window_from=o.window_from,
                                         due_at=o.due_at, fulfilled_at=at, evidence_ids=ids, is_late=False,
                                         record_seq=next_record_seq(db)))
        db.commit()


def deadline(client, due: datetime = DUE) -> tuple[Case, str]:
    """An obligation that is its deadlines, with one of them."""
    c = Case(client, ast=DEADLINES, controls=())
    return c, scheduled(c, due)


# ------------------------------------------------------------------------------------------------ what Assure answers
def seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def freeze(c: Case, window=SEPTEMBER, **body) -> dict:
    return c.ok(c.post(c.o.cco, f"/obligations/{c.lineage}/snapshots",
                       {"period_from": window[0].isoformat(), "period_to": window[1].isoformat(), **body}))


def answer(c: Case, window=SEPTEMBER, **body) -> tuple[str, list[str]]:
    s = freeze(c, window, **body)
    return s["state"], s["reason_codes"]


def as_known(c: Case, cutoff: int, window=SEPTEMBER) -> tuple[str, list[str]]:
    return answer(c, window, record_cutoff_seq=cutoff, perspective="AS_KNOWN_THEN")


def control(c: Case, window=SEPTEMBER, as_of: int | None = None) -> tuple[str, list[str]]:
    r = c.client.get(f"/api/controls/{c.controls[A]}/state", headers=H(c.o.cco), params={
        "window_from": window[0].isoformat(), "window_to": window[1].isoformat(),
        **({} if as_of is None else {"as_of_record_seq": as_of})})
    return c.ok(r)["state"], r.json()["reason_codes"]


def computed(c: Case, window=SEPTEMBER, **kw) -> dict:
    """The answer without storing it, at another instant or by an earlier engine."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    with AdminSession() as db:
        try:
            return asr.compute_snapshot(db, tenant_id=c.o.tenant, obligation_lineage_id=c.lineage, period_from=window[0],
                                        period_to=window[1], **{"record_cutoff_seq": None, "perspective": "RECONSTRUCTED_NOW",
                                                                "actor_id": c.o.cco, "persist": False, **kw})
        finally:
            db.rollback()


def shown(c: Case, evidence) -> tuple[str, str, str]:
    one = c.ok(c.client.get(f"/api/evidence/{evidence.id}", headers=H(c.o.cco)))
    [listed] = [e for e in c.ok(c.client.get("/api/evidence", headers=H(c.o.cco))) if e["evidence_id"] == evidence.id]
    of_both = [(e["lifecycle"], e["condition"], e["integrity"]) for e in (one.get("evidence", one), listed)]
    assert of_both[0] == of_both[1]
    return of_both[0]


def passing(client, **policy) -> tuple[Case, object]:
    """A control whose September test passed on one item."""
    c = Case(client, controls=((A, policy),))
    e = item(c)
    c.run("PASS", SEPTEMBER, evidence=[e.id])
    return c, e


PROVEN, OPERATING = ("PROVEN", []), ("OPERATING", [])
UNPROVEN, UNEVALUATED = ("NOT_PROVEN", ["INVALID_EVIDENCE"]), ("NOT_EVALUATED", ["INVALID_EVIDENCE"])


# ================================================================================================ E1: integrity
@pytest.mark.parametrize("how", ["altered", "missing"])
def test_evidence_that_failed_its_integrity_check_proves_nothing(client, how):
    c, e = passing(client)
    assert (control(c), answer(c)) == (OPERATING, PROVEN)
    e.path.write_bytes(b"altered") if how == "altered" else e.path.unlink()
    assert (control(c), answer(c)) == (OPERATING, PROVEN)  # nobody has looked yet
    check(c, e, FAILED)
    assert (control(c), answer(c)) == (UNEVALUATED, UNPROVEN)
    s = freeze(c)
    assert [(g["assurance_state"], g["reason_codes"]) for g in s["segments"]] == [UNPROVEN]
    assert e.id in s["dependency_manifest"]["evidence"]


def test_integrity_is_a_dimension_of_its_own(client):
    """EVD-REQ-032: the lifecycle does not change, the condition is INVALID, and the check's result is shown."""
    c, e = passing(client)
    assert shown(c, e) == ("ACTIVE", "CURRENT", NEVER)
    check(c, e, OK)
    assert shown(c, e) == ("ACTIVE", "CURRENT", OK)
    damage(c, e)
    assert shown(c, e) == ("ACTIVE", "INVALID", FAILED)
    figures = c.ok(client.get("/api/dashboard", headers=H(c.o.cco)))["evidence_conditions"]
    assert figures == {"INVALID": 1, "CURRENT": 1}  # and the case's own item
    withdraw(c, e)
    assert shown(c, e) == ("INVALIDATED", "INVALID", FAILED)
    erase(c, e)
    assert shown(c, e) == ("ERASED", "ERASED", FAILED)


def test_evidence_never_checked_is_not_evidence_that_failed(client):
    c, e = passing(client)
    assert control(c) == OPERATING
    check(c, e, OK)
    assert (control(c), answer(c)) == (OPERATING, PROVEN)


def test_the_latest_check_decides(client):
    """An object restored from a backup and verified proves again (EVD §16 "may restore from a known-good backup"); the
    incident stays for its owner to close."""
    c, e = passing(client)
    damage(c, e)
    assert control(c) == UNEVALUATED
    restore(c, e)
    assert (control(c), answer(c), shown(c, e)[2]) == (OPERATING, PROVEN, OK)
    damage(c, e)
    assert (control(c), answer(c)) == (UNEVALUATED, UNPROVEN)
    assert [i for i in c.ok(client.get("/api/issues", headers=H(c.o.cco))) if i["issue_type"] == "INTEGRITY_INCIDENT"]


def test_a_look_back_answers_from_the_checks_known_then(client):
    c, e = passing(client)
    known = [seq()]
    for change in (damage, restore, damage):
        change(c, e)
        known.append(seq())
    assert [control(c, as_of=k) for k in known] == [OPERATING, UNEVALUATED, OPERATING, UNEVALUATED]
    assert [as_known(c, k) for k in known] == [PROVEN, UNPROVEN, PROVEN, UNPROVEN]


def test_a_check_that_cannot_be_placed_in_time_is_not_guessed(client):
    """A failed check whose event is gone: today's answer is certain, a look-back's is not (TIM §09)."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    c, e = passing(client)
    before = seq()
    damage(c, e)
    after = seq()
    c.run("PASS", AUGUST)
    with AdminSession() as db:
        db.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id == e.id, OutboxEvent.event_type == "evidence.verified"))
        db.commit()
    unresolved = ["EVIDENCE_HISTORY_UNRESOLVED"]
    assert control(c) == UNEVALUATED
    assert [control(c, as_of=k) for k in (before, after)] == [("REQUIRES_REVIEW", unresolved)] * 2
    assert as_known(c, before) == ("REQUIRES_REVIEW", unresolved)


def test_a_missing_event_of_a_passed_check_changes_nothing(client):
    """Whenever it was made, it could not have been a failure."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    c, e = passing(client)
    before = seq()
    check(c, e, OK)
    with AdminSession() as db:
        db.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id == e.id, OutboxEvent.event_type == "evidence.verified"))
        db.commit()
    assert control(c) == control(c, as_of=before) == OPERATING


def test_a_failed_test_still_fails_on_damaged_evidence(client):
    c = Case(client)
    e = item(c)
    c.run("FAIL", SEPTEMBER, evidence=[e.id])
    damage(c, e)
    assert control(c)[0] == "FAILING" and answer(c)[0] == "FAILING"


def test_a_package_is_refused_once_its_evidence_failed(client):
    """The frozen result is not the current one any more (engines/current_assurance.py)."""
    from key_evidence_support import new_organisation
    o = new_organisation()
    x = proven_obligation(client, o)
    x.freeze()
    x.build()
    checker = Case.__new__(Case)
    checker.client, checker.o = client, o
    check(checker, x.item, OK)
    x.build()  # a check that passed changes no answer
    damage(checker, x.item)
    assert "is no longer the current assurance" in x.build(409)["detail"]


# ================================================================================================ E2: deadlines
def expired(c: Case):
    """Its validity ended in August, before the duty was done."""
    return item(c, coverage_from="2026-07-01T00:00:00Z", coverage_to="2026-08-01T00:00:00Z", validity_days="10")


BAD = {"withdrawn": (withdraw, "INVALID_EVIDENCE"), "erased": (erase, "MISSING_EVIDENCE"),
       "damaged": (damage, "INVALID_EVIDENCE"), "expired": (None, "STALE_EVIDENCE")}


def bad_item(c: Case, kind: str):
    e = expired(c) if kind == "expired" else item(c)
    if BAD[kind][0]:
        BAD[kind][0](c, e)
    return e


@pytest.mark.parametrize("kind", BAD)
def test_a_deadline_is_not_met_by_evidence_that_proves_nothing(client, kind):
    c, o = deadline(client)
    e, reason = bad_item(c, kind), BAD[kind][1]
    recorded(c, o, DONE, e)
    s = freeze(c)
    assert (s["state"], s["reason_codes"]) == ("NOT_PROVEN", [reason])
    [segment] = [g for g in s["segments"] if g["assurance_state"] != "PROVEN"]
    assert segment["reason_codes"] == [reason]
    [found] = segment["expression_trace"]["occurrences"]
    assert (found["occurrence_id"], found["result"], found["reason"], found["reason_codes"]) == (o, "UNKNOWN", reason, [reason])
    assert [x["evidence_id"] for x in found["evidence"]] == [e.id]
    assert s["dependency_manifest"]["evidence"] == [e.id] and s["dependency_manifest"]["occurrences"] == [o]
    stored = c.ok(client.get(f"/api/snapshots/{s['snapshot_id']}", headers=H(c.o.cco)))
    assert (stored["state"], stored["reason_codes"], stored["segments"]) == (s["state"], s["reason_codes"], s["segments"])


@pytest.mark.parametrize("kind", ["withdrawn", "erased", "damaged"])
def test_evidence_that_stops_proving_reopens_the_deadline(client, kind):
    c, o = deadline(client)
    e = item(c)
    c.ok(fulfil(c, o, DONE, e))
    s = freeze(c)
    assert s["state"] == "PROVEN" and s["dependency_manifest"]["evidence"] == [e.id]
    before = seq()
    BAD[kind][0](c, e)
    assert answer(c) == ("NOT_PROVEN", [BAD[kind][1]])
    assert as_known(c, before) == PROVEN  # what was known then


def test_one_bad_item_among_good_ones_is_named(client):
    c, o = deadline(client)
    good, bad = item(c), item(c)
    c.ok(fulfil(c, o, DONE, good, bad))
    assert answer(c) == PROVEN
    withdraw(c, bad)
    assert answer(c) == ("NOT_PROVEN", ["INVALID_EVIDENCE"])


def test_validity_must_outlast_the_moment_it_was_done(client):
    """valid_until is exclusive, as everywhere (ZA-TIM-001 §02)."""
    for at, expected in ((DONE, ("NOT_PROVEN", ["STALE_EVIDENCE"])), (DONE - timedelta(seconds=1), PROVEN)):
        c, o = deadline(client)
        e = item(c, coverage_from="2026-09-01T00:00:00Z", coverage_to="2026-09-09T00:00:00Z", validity_days="1")
        r = fulfil(c, o, at, e)
        assert r.status_code == (200 if expected == PROVEN else 422), r.text
        if expected != PROVEN:
            recorded(c, o, at, e)
        assert answer(c) == expected, at


def test_disputed_evidence_puts_the_deadline_under_review(client):
    """The act can be recorded while its proof is disputed; only the dispute's outcome makes it proof or not."""
    c, o = deadline(client)
    e = item(c)
    conflict = dispute(c, e)
    c.ok(fulfil(c, o, DONE, e))
    open_at = seq()
    assert answer(c) == ("REQUIRES_REVIEW", ["SOURCE_CONFLICT"])
    c.ok(c.post(c.o.cco, f"/evidence-conflicts/{conflict}/resolve", {"reason": "the same receipt"}))
    assert answer(c) == PROVEN and as_known(c, open_at) == ("REQUIRES_REVIEW", ["SOURCE_CONFLICT"])


def test_a_late_act_is_missed_whatever_its_evidence(client):
    for spoil in (None, withdraw):
        c, o = deadline(client)
        e = item(c)
        c.ok(fulfil(c, o, day(9, 20), e))
        if spoil:
            spoil(c, e)
        assert answer(c) == ("FAILING", ["OCCURRENCE_MISSED"])


@pytest.mark.parametrize("whose", ["another organisation's", "another entity's", "not yet recorded"])
def test_evidence_that_is_not_the_obligations_is_no_proof(client, whose):
    """Below the API, which refuses it: the same rule for a deadline as for a test (TEN-REQ-008, TIM-REQ-015)."""
    from app.db import CELL_ID, AdminSession
    from app.models import EvidenceArtifact, LegalEntity, new_id
    from app.platform import next_record_seq
    c, o = deadline(client)
    e = item(Case(client, controls=()) if whose == "another organisation's" else c)
    recorded(c, o, DONE, e)
    cutoff = seq()
    if whose != "another organisation's":
        with AdminSession() as db:
            art = db.get(EvidenceArtifact, e.id)
            if whose == "another entity's":
                other = new_id()
                db.add(LegalEntity(entity_id=other, tenant_id=c.o.tenant, legal_name="Another AG", country="DE",
                                   home_cell_id=CELL_ID, subject_id=f"s-{other[:30]}"))
                db.flush()
                art.entity_id = other
            else:
                art.record_seq = next_record_seq(db)
            db.commit()
    s = freeze(c, record_cutoff_seq=cutoff, perspective="AS_KNOWN_THEN")
    assert (s["state"], s["reason_codes"], s["dependency_manifest"]["evidence"]) == ("NOT_PROVEN", ["MISSING_EVIDENCE"], [])


def test_each_unproven_deadline_keeps_its_own_trace(client):
    """Two parts of the period with the same state and reason are not stored as one when different deadlines cause them."""
    c, first = deadline(client)
    second = scheduled(c, day(9, 25))
    for o, at in ((first, DONE), (second, day(9, 20))):
        recorded(c, o, at, bad_item(c, "withdrawn"))
    s = freeze(c)
    named = {o["occurrence_id"] for g in s["segments"] for o in g["expression_trace"].get("occurrences", [])
             if o["result"] == "UNKNOWN"}
    assert s["state"] == "NOT_PROVEN" and named == {first, second}


def test_the_reasons_of_deadlines_and_controls_are_reported_together(client):
    c = Case(client, ast=of("ALL", leaf(A), DEADLINES))
    recorded(c, scheduled(c), DONE, bad_item(c, "expired"))
    assert answer(c) == ("NOT_PROVEN", ["STALE_EVIDENCE", "TEST_NOT_RUN"])


# ------------------------------------------------------------------------------------------------ recording it
@pytest.mark.parametrize("kind", BAD)
def test_a_fulfilment_is_refused_on_evidence_that_proves_nothing(client, kind):
    c, o = deadline(client)
    good, bad = item(c), bad_item(c, kind)
    before = db_fingerprint()
    for evidence in ((bad,), (good, bad)):
        r = fulfil(c, o, DONE, *evidence)
        assert r.status_code == 422, r.text
        d = r.json()["detail"]
        assert (d["error"], d["evidence"]) == ("EVIDENCE_NOT_ADMISSIBLE", [{"evidence_id": bad.id, "reason_codes": [BAD[kind][1]]}])
    assert db_fingerprint() == before  # nothing was written
    c.ok(fulfil(c, o, DONE, good))
    assert answer(c) == PROVEN


@pytest.mark.parametrize("kind, disputed", [("withdrawn", "before"), ("withdrawn", "after"), ("erased", "before"),
                                            ("erased", "after"), ("damaged", "before"), ("damaged", "after"),
                                            ("expired", "after")])
def test_a_dispute_does_not_hide_that_evidence_proves_nothing(client, kind, disputed):
    """Disputed evidence is accepted for what it may still prove (test_disputed_evidence_puts_the_deadline_under_review).
    Withdrawn, erased, damaged or expired evidence was accepted with it, as a final fulfilment nothing could ever prove."""
    c, o = deadline(client)
    if disputed == "after":
        bad = bad_item(c, kind)
        dispute(c, bad)
    else:
        bad = item(c)
        dispute(c, bad)
        BAD[kind][0](c, bad)
    good, before = item(c), db_fingerprint()
    for evidence in ((bad,), (good, bad)):
        r = fulfil(c, o, DONE, *evidence)
        assert r.status_code == 422, r.text
        d = r.json()["detail"]
        assert (d["error"], d["evidence"]) == ("EVIDENCE_NOT_ADMISSIBLE", [{"evidence_id": bad.id, "reason_codes": [BAD[kind][1]]}])
    assert db_fingerprint() == before
    c.ok(fulfil(c, o, DONE, good))
    assert answer(c) == PROVEN


def test_a_dispute_that_has_ended_changes_nothing(client):
    c, o = deadline(client)
    e, gone = item(c), item(c)
    for x in (e, gone):
        c.ok(c.post(c.o.cco, f"/evidence-conflicts/{dispute(c, x)}/resolve", {"reason": "the same receipt"}))
    withdraw(c, gone)
    assert fulfil(c, o, DONE, gone).status_code == 422
    c.ok(fulfil(c, o, DONE, e))
    assert answer(c) == PROVEN


# ================================================================================================ E3: the future
def test_an_act_that_has_not_happened_cannot_be_recorded(client):
    now = datetime.now(timezone.utc)
    c, o = deadline(client, now + timedelta(days=30))
    e = item(c)
    before = db_fingerprint()
    for ahead in (timedelta(days=170), timedelta(days=1), timedelta(minutes=10)):
        r = fulfil(c, o, now + ahead, e)
        assert r.status_code == 422 and r.json()["detail"]["error"] == "FULFILMENT_IN_FUTURE", r.text
    assert db_fingerprint() == before
    c.ok(fulfil(c, o, now + timedelta(seconds=30), e))  # the clock of whoever records it may be a little ahead


def test_a_stored_future_act_is_pending_until_it_happens(client):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    done, due = now + timedelta(days=10), now + timedelta(days=20)
    period = (now + timedelta(days=5), now + timedelta(days=40))
    c, o = deadline(client, due)
    recorded(c, o, done, item(c))
    assert answer(c, period) == ("NOT_PROVEN", ["OCCURRENCE_PENDING"])
    states = [computed(c, period, evaluated_at=at)["state"]
              for at in (done - timedelta(seconds=1), done, due + timedelta(days=1))]
    assert states == ["NOT_PROVEN", "PROVEN", "PROVEN"]


def test_a_result_is_overtaken_when_a_stored_future_act_happens(client):
    """No record is made at that moment, so the register has to look at the time."""
    from app.db import AdminSession
    from app.engines import current_assurance
    from app.models import AssuranceSnapshot
    now = datetime.now(timezone.utc).replace(microsecond=0)
    done, due = now + timedelta(days=10), now + timedelta(days=20)
    c, o = deadline(client, due)
    recorded(c, o, done, item(c))
    s = freeze(c, (now + timedelta(days=5), now + timedelta(days=40)))
    with AdminSession() as db:
        snap = db.get(AssuranceSnapshot, s["snapshot_id"])
        for at, affected in ((done - timedelta(days=1), set()), (done, {snap.snapshot_id})):
            assert set().union(*current_assurance._affected(db, c.o.tenant, [snap], [c.lineage], at)) == affected


# ================================================================================================ E4: automation
MANUAL = "MANUAL_EVIDENCE_INSUFFICIENT"
FIRST = {"coverage_from": "2026-09-01T00:00:00Z", "coverage_to": "2026-09-02T00:00:00Z"}
REST = {"coverage_from": "2026-09-02T00:00:00Z", "coverage_to": "2026-10-01T00:00:00Z"}


def automated(client, *machine: dict, manual: tuple[dict, ...] = (), requirement="REQUIRED") -> Case:
    c = Case(client, controls=((A, {"automation_requirement": requirement}),))
    systems, uploads = [item(c, **d) for d in machine], [item(c, **d) for d in manual]
    from_a_system(c, *systems)
    c.run("PASS", SEPTEMBER, evidence=[e.id for e in (*systems, *uploads)])
    return c


def test_a_manual_upload_does_not_stand_in_for_the_days_a_system_did_not_report(client):
    c = automated(client, FIRST, manual=({},))
    assert control(c) == ("NOT_EVALUATED", ["COVERAGE_GAP", MANUAL])
    days = {d: control(c, (day(9, d), day(9, d + 1))) for d in (1, 2, 15, 29)}
    assert days == {1: OPERATING, **{d: ("NOT_EVALUATED", ["COVERAGE_GAP", MANUAL]) for d in (2, 15, 29)}}
    s = freeze(c)
    assert (s["state"], s["reason_codes"]) == ("NOT_PROVEN", ["COVERAGE_GAP", MANUAL])
    assert [(g["segment_range"][0][:10], g["segment_range"][1][:10], g["assurance_state"]) for g in s["segments"]] == [
        ("2026-09-01", "2026-09-02", "PROVEN"), ("2026-09-02", "2026-10-01", "NOT_PROVEN")]


def test_an_attestation_is_manual_too(client):
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    c = Case(client, controls=((A, {"automation_requirement": "REQUIRED"}),))
    machine, attested = item(c, **FIRST), item(c)
    from_a_system(c, machine)
    with AdminSession() as db:
        db.get(EvidenceArtifact, attested.id).origin_class = "ATTESTATION"
        db.commit()
    c.run("PASS", SEPTEMBER, evidence=[machine.id, attested.id])
    assert control(c) == ("NOT_EVALUATED", ["COVERAGE_GAP", MANUAL])


def test_systems_that_report_every_day_between_them_prove_the_period(client):
    for c in (automated(client, {}, manual=({},)), automated(client, FIRST, REST), automated(client, FIRST, REST, manual=(FIRST,))):
        assert (control(c), answer(c)) == (OPERATING, PROVEN)


def test_a_day_nobody_reported_is_a_gap_and_not_a_manual_upload(client):
    """The upload covers only the day the system covered as well."""
    c = automated(client, FIRST, manual=(FIRST,))
    assert control(c) == ("NOT_EVALUATED", ["COVERAGE_GAP"])


@pytest.mark.parametrize("requirement", ["NONE", "PREFERRED"])
def test_manual_evidence_still_proves_a_control_that_does_not_require_automation(client, requirement):
    c = automated(client, FIRST, manual=({},), requirement=requirement)
    assert (control(c), answer(c)) == (OPERATING, PROVEN)


def test_a_manual_retest_does_not_close_the_issue_of_an_automated_control(client):
    """engines/closure_verification.py reads the same coverage: October is proven by a system's test recorded before the
    remediation, and the only test since rests on an upload beside a system's report about another month."""
    c = Case(client, controls=((A, {"automation_requirement": "REQUIRED"}),))
    machine, elsewhere, upload = item(c), item(c, **FIRST), item(c)
    from_a_system(c, machine, elsewhere)
    c.run("FAIL", SEPTEMBER, evidence=[machine.id])
    c.run("PASS", OCTOBER, evidence=[machine.id])
    issue = c.raised("FAILING")
    c.run("PASS", OCTOBER, evidence=[elsewhere.id, upload.id])
    ref = c.result(OCTOBER)
    r = c.post(c.o.cco, f"/issues/{issue}/close", {"reason": "done", **ref})
    assert c.state == "PROVEN" and r.status_code == 409 and r.json()["detail"]["error"] == "RETEST_REQUIRED", r.text
    c.run("PASS", OCTOBER, evidence=[machine.id])
    c.ok(c.post(c.o.cco, f"/issues/{issue}/close", {"reason": "done", **c.result(OCTOBER)}))


# ================================================================================================ earlier engines
ROLLUP = "ZA-STA-001:rollup-1."


def test_the_engines_this_runtime_holds():
    from app import codes
    assert (codes.ROLLUP_ENGINE_VERSION, codes.CONTROL_EVALUATOR_VERSION) == (f"{ROLLUP}2", "ZA-STA-001:control-eval-1.2")
    assert codes.EARLIER_ROLLUP_ENGINES == {f"{ROLLUP}{n}": f"ZA-STA-001:control-eval-1.{n}" for n in (0, 1)}


def damaged_control(client):
    c, e = passing(client)
    damage(c, e)
    return c


def withdrawn_deadline(client):
    c, o = deadline(client)
    recorded(c, o, DONE, bad_item(c, "withdrawn"))
    return c


def one_automated_day(client):
    return automated(client, FIRST, manual=({},))


def covered_elsewhere(client):
    """Evidence about August for a test of September: 1.0 believed the test, 1.1 and later do not."""
    c = Case(client)
    c.run("PASS", SEPTEMBER, evidence=[item(c, coverage_from="2026-08-01T00:00:00Z", coverage_to="2026-09-01T00:00:00Z").id])
    return c


@pytest.mark.parametrize("case, then", [(damaged_control, ("PROVEN", "PROVEN")), (withdrawn_deadline, ("PROVEN", "PROVEN")),
                                        (one_automated_day, ("PROVEN", "PROVEN")),
                                        (covered_elsewhere, ("PROVEN", "NOT_PROVEN"))])
def test_a_result_of_an_earlier_engine_is_reproduced_by_its_own_rules(client, case, then):
    from app.db import AdminSession
    from app.engines.assurance import _snapshot_hash
    from app.models import AssuranceSnapshot
    c = case(client)
    new = freeze(c)
    assert new["state"] == "NOT_PROVEN" and new["rollup_engine_version"] == f"{ROLLUP}2"
    for n, state in enumerate(then):
        engine = f"{ROLLUP}{n}"
        with AdminSession() as db:
            s = db.get(AssuranceSnapshot, new["snapshot_id"])
            old = computed(c, record_cutoff_seq=s.record_cutoff_seq, evaluated_at=s.created_at, engine=engine)
            assert (old["state"], old["rollup_engine_version"]) == (state, engine)
            if case is withdrawn_deadline:  # they named no deadline's evidence, and gave no reason
                assert (old["dependency_manifest"]["evidence"], old["reason_codes"]) == ([], [])
                [found] = [o for g in old["segments"] for o in g["expression_trace"].get("occurrences", [])]
                assert set(found) == {"occurrence_id", "due_at", "result", "reason"}
            copy = AssuranceSnapshot(**{k.key: getattr(s, k.key) for k in s.__table__.columns if k.key != "snapshot_id"})
            copy.rollup_engine_version, copy.state, copy.reason_codes = engine, old["state"], old["reason_codes"]
            copy.segments, copy.dependency_manifest = old["segments"], old["dependency_manifest"]
            copy.dependency_digest = old["dependency_digest"]
            copy.snapshot_hash = _snapshot_hash(old["state"], old["segments"], old["dependency_digest"], s.period_from,
                                                s.period_to, s.record_cutoff_seq)
            db.add(copy)
            db.commit()
            stored = copy.snapshot_id
        r = c.ok(client.get(f"/api/snapshots/{stored}/reproduce", headers=H(c.o.cco)))
        assert (r["status"], r["reproducible"], r["reproduced_state"]) == ("REPRODUCED", True, state), r
        assert r["rollup_engine_version"] == {"recorded": engine, "running": f"{ROLLUP}2"}
    r = c.ok(client.get(f"/api/snapshots/{new['snapshot_id']}/reproduce", headers=H(c.o.cco)))
    assert (r["status"], r["reproduced_state"]) == ("REPRODUCED", "NOT_PROVEN")


def test_a_result_stays_reproducible_after_its_evidence_fails(client):
    """Its cutoff is before the failure."""
    c, e = passing(client)
    s = freeze(c)
    damage(c, e)
    r = c.ok(client.get(f"/api/snapshots/{s['snapshot_id']}/reproduce", headers=H(c.o.cco)))
    assert (r["status"], r["reproduced_state"]) == ("REPRODUCED", "PROVEN")


# ================================================================================================ concurrency
def test_a_fulfilment_and_a_withdrawal_at_the_same_moment(client):
    """Both take the record sequence before they read the evidence, so one is first: neither deadlocks, and a fulfilment
    that was second is refused. Whichever it was, the withdrawn item proves nothing."""
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    for _ in range(8):
        c, o = deadline(client)
        e = item(c)
        start, codes = threading.Barrier(2), {}

        def act(name, call):
            start.wait(20)
            codes[name] = call()
        threads = [threading.Thread(target=act, args=a) for a in (
            ("fulfil", lambda: fulfil(c, o, DONE, e).status_code),
            ("withdraw", lambda: c.post(c.o.owner, f"/evidence/{e.id}/invalidate", {"reason": "forged"}).status_code))]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        assert codes["withdraw"] == 200 and codes["fulfil"] in (200, 422), codes
        assert answer(c) == (("NOT_PROVEN", ["INVALID_EVIDENCE"]) if codes["fulfil"] == 200 else ("FAILING", ["OCCURRENCE_MISSED"]))
