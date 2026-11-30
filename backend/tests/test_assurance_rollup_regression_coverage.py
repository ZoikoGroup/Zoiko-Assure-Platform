"""Assurance roll-up and occurrence regression coverage: ZA-STA-001 STA-REQ-017, -018, -024, -025 and -027, and the
DEGRADED control state (STA-REQ-007, §03/§04/§06) wherever those requirements meet it.

Tests only. Every expected result is taken from the controlled text below, not from the implementation; nothing the
specification leaves undecided is asserted (see "Not asserted").

Controlling text (ZA-STA-001 v1.0 unless stated):
  STA-REQ-017  "Any decisively FAILING required segment makes the period FAILING regardless of review/missing-proof
               states in other segments." §12 period table and "Why FAILING outranks REQUIRES_REVIEW at period level ...
               the trace still exposes review-required segments"; §12 partial applicability ("Roll-up covers only the
               active obligation valid range").
  STA-REQ-018  "Where no segment fails, REQUIRES_REVIEW outranks NOT_PROVEN for the period when a material governed
               ambiguity remains." §12 table rows 1-4; §05 CONFLICTING evidence "REQUIRES_REVIEW by default"; §14
               "Re-evaluation occurs at the new record cutoff and may change REQUIRES_REVIEW to
               OPERATING/FAILING/NOT_EVALUATED".
  STA-REQ-024  "Risk acceptance MUST remain separate from assurance state and exception treatment." GLS Risk
               Acceptance "Separate from an exception and separate from assurance state"; §10 exception treatment
               reported separately and never changing state; §17 "Risk acceptance / exception: Governance treatment
               chosen by authorized customer authority"; DAT-REQ-018; QA-REQ-015.
  STA-REQ-025  "An automation-required control MUST NOT become OPERATING solely from manual-uploaded evidence." §03
               AutomationRequirement "REQUIRED means manual-only evidence cannot independently yield OPERATING"; §05
               "Manual upload may explain/remediate but cannot alone produce OPERATING"; §14 "Manual attestation says
               control operates; required automated source says FAIL: FAILING"; ZA-EVD-001 §12 HUMAN_UPLOAD "cannot
               alone satisfy automation-required control", ATTESTATION "not a substitute for machine evidence".
  STA-REQ-027  "Occurrence-based obligations MUST preserve each occurrence and MUST NOT overwrite missed/failed
               occurrences with later success." §13 occurrence mapping (completed in window with evidence PROVEN;
               "Window elapsed and required action definitively not completed" FAILING) and "Missed occurrence history
               is never overwritten by a later successful occurrence"; §26 G1 "Missed and later successful occurrences
               remain separately reconstructable".
  DEGRADED     STA-REQ-007 "DEGRADED MUST NOT independently map to a SATISFIED required obligation leaf in v1"; §04
               precedence (DEGRADED only when no failure, conflict or missing proof, from "an explicit approved
               degradation rule"); §06 DEGRADED -> UNKNOWN, "Use explicit compensation if an alternative path should
               satisfy the obligation"; §08 segment mapping UNKNOWN -> NOT_PROVEN.

The ticket's investigation notes described 018/024/025/027 as occurrence, degraded-input, consistency and DEGRADED
requirements; the tests follow the controlled text above instead.

Not asserted (open decisions; nothing here invents or pins them):
  * Which evidence origins besides HUMAN_UPLOAD and ATTESTATION count as "manual" (EXTERNAL_IMPORT,
    GENERATED_DOCUMENT), and what "reviewer requirements" PREFERRED manual evidence must meet.
  * Occurrence timeliness at the exact due instant and before window_from (§13 TIMELINESS_RULE is not modelled), the
    state of a segment in which no occurrence is due, and duplicate occurrences.
  * The content of a coalesced segment's trace for an occurrence obligation: segments whose occurrence results differ
    are merged and only the first one's trace is kept, and occurrence reasons never reach reason_codes (reported; a
    fix changes snapshot output, which STA-REQ-032 governs).
  * Whether a failing optional test without a degradation rule, or a degradation-rule test that did not run, changes
    the control state (§03 DegradationRule "absence means partial/unknown conditions yield NOT_EVALUATED").
Each test builds its own subject, control and obligation; seeded data is only read. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import copy
import secrets
from datetime import datetime, timedelta, timezone
from itertools import combinations

import pytest
from sqlalchemy import func, select

from app.engines import assurance as asr
from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-arr-{TAG}", f"tenant-arrb-{TAG}"
ENT, ENT_B = f"entity-arr-{TAG}", f"entity-arrb-{TAG}"
OWNER, CCO, B_CCO = f"arr-owner-{TAG}", f"arr-cco-{TAG}", f"arr-b-cco-{TAG}"
KEY = "C_ICT_INCIDENT_PROCESS"  # seeded catalogue control definition
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP, OCT, NOV = (datetime(2026, m, 1, tzinfo=timezone.utc) for m in (9, 10, 11))
FAR = datetime(2027, 6, 1, tzinfo=timezone.utc)  # evidence valid beyond every period used here
PERIOD_STATES = ("FAILING", "REQUIRES_REVIEW", "NOT_PROVEN", "PROVEN")
CONTROL_STATES = ("OPERATING", "DEGRADED", "FAILING", "NOT_EVALUATED", "REQUIRES_REVIEW")
SEGMENT_OF = {"FAILING": "FAILING", "REQUIRES_REVIEW": "REQUIRES_REVIEW", "NOT_PROVEN": "NOT_PROVEN",
              "PROVEN": "PROVEN", "DEGRADED": "NOT_PROVEN"}  # DEGRADED leaves its segment NOT_PROVEN (§06/§08)
LEAF_OF = {"FAILING": "FAILING", "REQUIRES_REVIEW": "REQUIRES_REVIEW", "NOT_PROVEN": "NOT_EVALUATED",
           "PROVEN": "OPERATING", "DEGRADED": "DEGRADED"}


def _period_state(segment_states) -> str:
    """ZA-STA-001 §12 "Period roll-up semantics", transcribed: at least one FAILING segment -> FAILING; no FAILING and
    at least one REQUIRES_REVIEW -> REQUIRES_REVIEW; no FAILING/REQUIRES_REVIEW and at least one NOT_PROVEN ->
    NOT_PROVEN; every required segment PROVEN -> PROVEN."""
    for s in PERIOD_STATES:
        if s in segment_states and s != "PROVEN":
            return s
    assert set(segment_states) == {"PROVEN"}
    return "PROVEN"


# ================================================================================================ organisation
@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tenant, ent in ((TA, ENT), (TB, ENT_B)):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"{ent} AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=f"s-{ent}"))
            db.add(Subject(subject_id=f"s-{ent}", tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                           display_name=ent))
        for aid, tenant, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


def _subject() -> str:
    """A fresh subject in the probe entity, so each test owns its control implementation (INV-08)."""
    from app.db import AdminSession
    from app.models import Subject, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=ENT, subject_type="AI_ASSET", display_name=sid[:8]))
        db.commit()
    return sid


REQUIRED_TEST = {"name": "required", "source_class": "MANUAL"}
DEGRADING_TEST = {"name": "limitation", "source_class": "MANUAL", "required": False, "degrades_on_fail": True}


def _control(client, subject, tests=(REQUIRED_TEST,), automation="NONE", **policy) -> tuple[str, list[str]]:
    """(control implementation, test definition ids in the order given)."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    r = client.post("/api/controls", headers=H(OWNER), json={
        "control_key": KEY, "subject_id": subject, "method": "probe", "valid_from": T0.isoformat(),
        "automation_requirement": automation, "tests": [dict(t) for t in tests], **policy})
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        by_name = {t.name: t.test_definition_id for t in db.execute(select(TestDefinition).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalars()}
    return ci, [by_name[t["name"]] for t in tests]


def _upload(client) -> str:
    """Manual evidence (HUMAN_UPLOAD) of the probe entity, valid beyond every period used here."""
    r = client.post("/api/evidence/upload", headers=H(OWNER),
                    files={"file": ("proof.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": ENT, "title": "Probe record", "coverage_from": SEP.isoformat(),
                          "coverage_to": NOV.isoformat(), "validity_days": "300"})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _captured(origin: str) -> str:
    """Evidence of another origin class, captured as the connector extraction captures it (engines/evidence.py
    capture_evidence: manifest, ledger event and outbox event in one transaction)."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    prov = {"SYSTEM_DIRECT": "P1_SYSTEM_DIRECT", "ATTESTATION": "P3_CUSTOMER_ATTESTED"}[origin]
    with AdminSession() as db:
        art = evd.capture_evidence(db, tenant_id=TA, entity_id=ENT, content=secrets.token_bytes(16),
                                   title=f"{origin} probe", content_type="application/octet-stream",
                                   origin_class=origin,
                                   acquisition_method="API" if origin == "SYSTEM_DIRECT" else "SIGNED_STATEMENT",
                                   provenance_class=prov, coverage_from=SEP, coverage_to=NOV, valid_until=FAR,
                                   actor_id=OWNER, source_system="probe")
        db.commit()
        return art.evidence_id


def _run(client, td, result, start=OCT, end=NOV, evidence=()) -> str:
    r = client.post("/api/test-runs", headers=H(OWNER), json={
        "test_definition_id": td, "occurred_at": start.isoformat(), "window_from": start.isoformat(),
        "window_to": end.isoformat(), "result": result, "source_system": "probe", "evidence_ids": list(evidence)})
    assert r.status_code == 200, r.text
    return r.json()["test_run_id"]


def _conflict(client, *evidence_ids) -> str:
    r = client.post("/api/evidence-conflicts", headers=H(OWNER),
                    json={"member_evidence_ids": list(evidence_ids), "description": "sources disagree"})
    assert r.status_code == 200, r.text
    return r.json()["conflict_id"]


def _evaluate(client, ci, start=OCT, end=NOV):
    return client.post(f"/api/controls/{ci}/evaluate", headers=H(OWNER),
                       json={"window_from": start.isoformat(), "window_to": end.isoformat()})


def _obligation(subject, ast, valid_from=T0) -> str:
    """An ADOPTED obligation of the probe entity on ``subject`` whose one expression version is ``ast``."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=valid_from, record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=TA, obligation_lineage_id=lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", valid_from=T0,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


CONTROL_AST = {"node_type": "ALL", "node_id": "all", "children": [
    {"node_type": "CONTROL", "node_id": "leaf", "control_key": KEY}]}
OCCURRENCES_AST = {"node_type": "OCCURRENCES", "node_id": "occ"}


def _period(client, lineage, *, persist=False, start=OCT, end=NOV, cutoff=None, actor=CCO):
    body = {"period_from": start.isoformat(), "period_to": end.isoformat()}
    if cutoff is not None:
        body["record_cutoff_seq"] = cutoff
    route = "snapshots" if persist else "preview"
    return client.post(f"/api/obligations/{lineage}/{route}", headers=H(actor), json=body)


def _ok(response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


def _reproduce(client, snapshot_id) -> dict:
    return _ok(client.get(f"/api/snapshots/{snapshot_id}/reproduce", headers=H(CCO)))


def _stored_snapshot(snapshot_id):
    from app.db import AdminSession
    from app.models import AssuranceSnapshot
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, snapshot_id)
        db.expunge(s)
        return s


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _outcome(r: dict, *, across_cutoffs: bool = False) -> dict:
    """The derived result of a preview or snapshot, without what differs between two requests (IDs). Across two record
    cutoffs the dependency digest differs by construction (each control evaluation's digest pins its cutoff), so the
    dependency set is compared instead: the same records, nothing added."""
    keep = ("state", "segments", "excluded_segments", "dependency_digest", "reason_codes", "exception_treatments",
            "history_problems", "rollup_engine_version")
    out = {k: copy.deepcopy(r[k]) for k in keep}
    if across_cutoffs:
        out.pop("dependency_digest")
        out["dependencies"] = {k: v for k, v in r["dependency_manifest"].items() if k != "control_evaluation_digests"}
    for s in out["segments"]:
        for leaf in s["leaf_evaluations"]:
            leaf.pop("control_evaluation_id", None)
        _strip(s["expression_trace"])
    return out


def _strip(node):
    if isinstance(node, dict):
        node.pop("control_evaluation_id", None)
        for v in node.values():
            _strip(v)
    elif isinstance(node, list):
        for v in node:
            _strip(v)


# ================================================================================================ segment scenarios
def _slices(n, start=OCT, end=NOV) -> list[tuple[datetime, datetime]]:
    step = (end - start) / n
    edges = [start + step * i for i in range(n)] + [end]
    return list(zip(edges[:-1], edges[1:]))


def _scenario(client, kinds, *, start=OCT, end=NOV) -> tuple[str, str, list]:
    """One control on a fresh subject whose state in each consecutive slice of the period is kinds[i]:
    PROVEN (a PASS run with current evidence: OPERATING), FAILING (a FAIL run of the required test),
    REQUIRES_REVIEW (a PASS run whose evidence is in an open conflict), NOT_PROVEN (no run: NOT_EVALUATED) or
    DEGRADED (the required test passes with evidence and the approved degradation-rule test fails). Returns
    (obligation lineage, control implementation, slices)."""
    subject = _subject()
    ci, (req, deg) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    slices = _slices(len(kinds), start, end)
    for kind, (a, b) in zip(kinds, slices):
        if kind == "PROVEN":
            _run(client, req, "PASS", a, b, [_upload(client)])
        elif kind == "FAILING":
            _run(client, req, "FAIL", a, b)
        elif kind == "REQUIRES_REVIEW":
            disputed = _upload(client)
            _conflict(client, disputed, _upload(client))
            _run(client, req, "PASS", a, b, [disputed])
        elif kind == "DEGRADED":
            _run(client, req, "PASS", a, b, [_upload(client)])
            _run(client, deg, "FAIL", a, b)
        else:
            assert kind == "NOT_PROVEN"
    return _obligation(subject, CONTROL_AST), ci, slices


def _check_segments(r: dict, kinds, slices) -> None:
    """One segment per slice, in order, each with the state and control state its slice was given."""
    got = [(s["segment_range"], s["assurance_state"], s["leaf_evaluations"][0]["control_state"]) for s in r["segments"]]
    want = [([a.isoformat().replace("+00:00", "Z"), b.isoformat().replace("+00:00", "Z")], SEGMENT_OF[k], LEAF_OF[k])
            for k, (a, b) in zip(kinds, slices)]
    assert got == want, got
    # (segment_count is the raw count before identical neighbours are merged; every implementation of the control key
    # in the organisation contributes boundaries, so it is not a property of this obligation alone.)
    assert r["segment_count"] >= len(kinds) and r["excluded_segments"] == []


def _check_period(client, kinds) -> dict:
    """Preview twice, persist, read back and reproduce: the §12 period state on every surface, deterministically."""
    lineage, _, slices = _scenario(client, kinds)
    expected = _period_state([SEGMENT_OF[k] for k in kinds])
    first = _ok(_period(client, lineage))
    assert first["state"] == expected, (kinds, first["state"], first["precedence_explanation"])
    _check_segments(first, kinds, slices)
    assert _outcome(_ok(_period(client, lineage))) == _outcome(first)  # deterministic across repeated runs
    snap = _ok(_period(client, lineage, persist=True))
    assert _outcome(snap) == _outcome(first)
    stored = _stored_snapshot(snap["snapshot_id"])
    assert (stored.state, stored.dependency_digest, stored.reason_codes) == (expected, first["dependency_digest"],
                                                                              first["reason_codes"])
    assert _ok(_period(client, lineage))["state"] == expected
    rep = _reproduce(client, snap["snapshot_id"])
    assert (rep["status"], rep["original_state"], rep["reproduced_state"]) == ("REPRODUCED", expected, expected)
    return first


WITH_FAILING = [c for n in range(1, 5) for c in combinations(PERIOD_STATES, n) if "FAILING" in c]
WITHOUT_FAILING = [c for n in range(1, 4) for c in combinations(PERIOD_STATES[1:], n)]


def _ids(kinds) -> str:
    return "+".join(k.lower() for k in kinds)


# ================================================================================================ STA-REQ-017
@pytest.mark.parametrize("kinds", WITH_FAILING + [
    ("PROVEN", "REQUIRES_REVIEW", "NOT_PROVEN", "FAILING"),  # the failing segment last
    ("NOT_PROVEN", "FAILING", "REQUIRES_REVIEW"),            # in the middle
    ("FAILING", "DEGRADED"), ("DEGRADED", "REQUIRES_REVIEW", "FAILING")], ids=_ids)
def test_sta017_any_failing_segment_makes_the_period_failing(client, org, kinds):
    r = _check_period(client, kinds)
    # "the trace still exposes review-required segments": every other segment keeps its own state.
    assert sorted(s["assurance_state"] for s in r["segments"]) == sorted(SEGMENT_OF[k] for k in kinds)


def test_sta017_a_one_second_failure_at_the_end_of_the_period_makes_it_failing(client, org):
    subject = _subject()
    ci, (req, _) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    last = NOV - timedelta(seconds=1)
    _run(client, req, "PASS", OCT, last, [_upload(client)])
    _run(client, req, "FAIL", last, NOV)
    lineage = _obligation(subject, CONTROL_AST)
    r = _ok(_period(client, lineage))
    assert [(s["assurance_state"], s["segment_range"][1]) for s in r["segments"]] == \
        [("PROVEN", "2026-10-31T23:59:59Z"), ("FAILING", "2026-11-01T00:00:00Z")]
    assert r["state"] == "FAILING"
    # A period that ends before that second does not contain it.
    assert _ok(_period(client, lineage, end=last))["state"] == "PROVEN"


def test_sta017_a_failure_outside_the_obligations_applicable_range_is_not_a_required_segment(client, org):
    """§12 partial applicability: "Roll-up covers only the active obligation valid range"."""
    subject = _subject()
    ci, (req, _) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    mid = OCT + timedelta(days=15)
    _run(client, req, "FAIL", OCT, mid)
    _run(client, req, "PASS", mid, NOV, [_upload(client)])
    lineage = _obligation(subject, CONTROL_AST, valid_from=mid)
    r = _ok(_period(client, lineage))
    assert r["state"] == "PROVEN" and [s["assurance_state"] for s in r["segments"]] == ["PROVEN"]
    assert r["segments"][0]["segment_range"] == ["2026-10-16T00:00:00Z", "2026-11-01T00:00:00Z"]
    excluded = r["excluded_segments"]  # contiguous pieces covering exactly the non-applicable range
    assert {x["reason"] for x in excluded} == {"OBLIGATION_NOT_APPLICABLE"}
    assert excluded[0]["segment_range"][0] == "2026-10-01T00:00:00Z"
    assert excluded[-1]["segment_range"][1] == "2026-10-16T00:00:00Z"
    assert all(x["segment_range"][1] == y["segment_range"][0] for x, y in zip(excluded, excluded[1:]))
    # The same failure inside the applicable range is a required segment.
    assert _ok(_period(client, _obligation(subject, CONTROL_AST)))["state"] == "FAILING"


def test_sta017_a_failure_recorded_later_changes_the_new_snapshot_and_never_the_earlier_one(client, org):
    """STA-REQ-019 with 017: the decisive failure recorded after a snapshot makes the new period FAILING; the earlier
    snapshot, and any reconstruction at its cutoff, keep the state known then."""
    lineage, ci, slices = _scenario(client, ("PROVEN", "PROVEN"))
    before = _ok(_period(client, lineage, persist=True))
    assert before["state"] == "PROVEN"
    req = _control_tests(ci)[0]
    _run(client, req, "FAIL", *slices[1])
    now = _ok(_period(client, lineage, persist=True))
    assert now["state"] == "FAILING" and [s["assurance_state"] for s in now["segments"]] == ["PROVEN", "FAILING"]
    then = _ok(_period(client, lineage, cutoff=before["record_cutoff_seq"]))
    assert _outcome(then) == _outcome(before)
    assert _stored_snapshot(before["snapshot_id"]).state == "PROVEN"
    assert _reproduce(client, before["snapshot_id"])["status"] == "REPRODUCED"


def _control_tests(ci) -> list[str]:
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        return [t.test_definition_id for t in db.execute(select(TestDefinition).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalars() if t.required]


def test_sta017_refused_period_requests_write_nothing_and_another_organisation_sees_nothing(client, org):
    lineage, _, _ = _scenario(client, ("FAILING", "PROVEN"))
    before = db_fingerprint()
    assert _period(client, lineage, persist=True, start=NOV, end=OCT).status_code == 422  # inverted period
    assert _period(client, lineage, persist=True, start=OCT, end=OCT).status_code == 422  # empty period
    for persist in (False, True):
        assert _period(client, lineage, persist=persist, actor=B_CCO).status_code == 404
    assert _period(client, lineage, persist=True, cutoff=_seq() + 10**6).status_code == 422  # beyond the watermark
    assert db_fingerprint() == before
    assert _ok(_period(client, lineage))["state"] == "FAILING"  # a preview writes nothing either
    assert db_fingerprint() == before


# ================================================================================================ STA-REQ-018
@pytest.mark.parametrize("kinds", WITHOUT_FAILING + [
    ("NOT_PROVEN", "PROVEN", "REQUIRES_REVIEW"),             # the review segment last
    ("DEGRADED",), ("DEGRADED", "PROVEN"), ("PROVEN", "DEGRADED", "REQUIRES_REVIEW"),
    ("NOT_PROVEN", "DEGRADED")], ids=_ids)
def test_sta018_without_a_failure_review_outranks_missing_proof(client, org, kinds):
    _check_period(client, kinds)


def test_sta018_a_one_second_review_segment_outranks_a_month_of_missing_proof(client, org):
    subject = _subject()
    ci, (req, _) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    disputed = _upload(client)
    _conflict(client, disputed, _upload(client))
    _run(client, req, "PASS", OCT, OCT + timedelta(seconds=1), [disputed])
    r = _ok(_period(client, _obligation(subject, CONTROL_AST)))
    assert r["state"] == "REQUIRES_REVIEW"
    assert [s["assurance_state"] for s in r["segments"]] == ["REQUIRES_REVIEW", "NOT_PROVEN"]
    assert "SOURCE_CONFLICT" in r["reason_codes"]


def test_sta018_once_the_ambiguity_is_resolved_it_no_longer_outranks_and_history_keeps_it(client, org):
    """§14: resolving the conflict produces new records and the re-evaluation at the new cutoff no longer has a governed
    ambiguity; the snapshot taken while it remained still records REQUIRES_REVIEW and reproduces."""
    subject = _subject()
    ci, (req, _) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    a, b = _slices(2)
    _run(client, req, "PASS", *a, [_upload(client)])
    disputed = _upload(client)
    conflict = _conflict(client, disputed, _upload(client))
    _run(client, req, "PASS", *b, [disputed])
    lineage = _obligation(subject, CONTROL_AST)
    during = _ok(_period(client, lineage, persist=True))
    assert during["state"] == "REQUIRES_REVIEW"
    r = client.post(f"/api/evidence-conflicts/{conflict}/resolve", headers=H(CCO), json={"reason": "source reconciled"})
    assert r.status_code == 200, r.text
    after = _ok(_period(client, lineage, persist=True))
    assert after["state"] == "PROVEN" and {s["assurance_state"] for s in after["segments"]} == {"PROVEN"}
    assert _ok(_period(client, lineage, cutoff=during["record_cutoff_seq"]))["state"] == "REQUIRES_REVIEW"
    assert _stored_snapshot(during["snapshot_id"]).state == "REQUIRES_REVIEW"
    assert _reproduce(client, during["snapshot_id"])["status"] == "REPRODUCED"


# ================================================================================================ STA-REQ-024
def _governance_rows() -> tuple:
    """This organisation's exceptions (with their events), risk acceptances, issues and their states."""
    from app.db import AdminSession
    from app.models import ExceptionEvent, ExceptionRecord, Issue, RiskAcceptance
    with AdminSession() as db:
        n = lambda m: db.execute(select(func.count()).select_from(m).where(m.tenant_id == TA)).scalar()  # noqa: E731
        issues = sorted((i.issue_id, i.state) for i in db.execute(select(Issue).where(Issue.tenant_id == TA)).scalars())
        return n(ExceptionRecord), n(ExceptionEvent), n(RiskAcceptance), issues


def _accept_risk(client, scope_ref, actor=CCO, **over):
    return client.post("/api/risk-acceptances", headers=H(actor), json={
        "scope_ref": scope_ref, "residual_risk_statement": "Residual risk accepted by the board.",
        "valid_from": OCT.isoformat(), "valid_to": NOV.isoformat(), **over})


def test_sta024_a_risk_acceptance_changes_no_assurance_state_and_no_exception_treatment(client, org):
    lineage, ci, slices = _scenario(client, ("PROVEN", "FAILING"))
    snap = _ok(_period(client, lineage, persist=True))
    control = _ok(_evaluate(client, ci, *slices[1]))
    assert (snap["state"], control["state"]) == ("FAILING", "FAILING")
    exceptions, exception_events, risks, issues = _governance_rows()
    for scope in (lineage, ci):  # accepted for the obligation and for the failing control
        assert _accept_risk(client, scope).status_code == 200
    assert _governance_rows() == (exceptions, exception_events, risks + 2, issues)  # no exception, issue untouched
    again = _ok(_period(client, lineage, persist=True))
    assert _outcome(again, across_cutoffs=True) == _outcome(snap, across_cutoffs=True)
    assert again["exception_treatments"] == []
    assert _ok(_period(client, lineage))["state"] == "FAILING"
    later = _ok(_evaluate(client, ci, *slices[1]))
    assert (later["state"], later["reason_codes"], later["precedence_rule"]) == \
        (control["state"], control["reason_codes"], control["precedence_rule"])
    assert _stored_snapshot(snap["snapshot_id"]).state == "FAILING"
    assert _reproduce(client, snap["snapshot_id"])["status"] == "REPRODUCED"
    listed = _ok(client.get("/api/risk-acceptances", headers=H(CCO)))
    assert {r["scope_ref"] for r in listed} >= {lineage, ci}
    assert not {"state", "status", "assurance_state"} & set(listed[0])  # a treatment record, not a state


def test_sta024_an_exception_is_reported_as_treatment_and_a_risk_acceptance_is_not(client, org):
    lineage, ci, _ = _scenario(client, ("FAILING",))
    r = client.post("/api/exceptions", headers=H(OWNER), json={
        "target_type": "OBLIGATION", "target_id": lineage, "reason": "approved deviation",
        "valid_from": OCT.isoformat(), "valid_to": NOV.isoformat()})
    assert r.status_code == 200, r.text
    exception_id = r.json()["exception_id"]
    assert client.post(f"/api/exceptions/{exception_id}/decide", headers=H(CCO),
                       json={"decision": "APPROVE", "reason": "board"}).status_code == 200
    with_exception = _ok(_period(client, lineage))
    assert with_exception["state"] == "FAILING"  # §10: FAILING + APPROVED EXCEPTION, never recoloured
    assert [t["exception_id"] for t in with_exception["exception_treatments"]] == [exception_id]
    _, _, risks, _ = _governance_rows()
    assert _accept_risk(client, lineage).status_code == 200
    with_both = _ok(_period(client, lineage))
    # The risk acceptance is neither a state, a treatment nor a dependency.
    assert _outcome(with_both, across_cutoffs=True) == _outcome(with_exception, across_cutoffs=True)
    exceptions = _ok(client.get("/api/exceptions", headers=H(CCO)))
    assert [x["exception_id"] for x in exceptions if x["target_id"] == lineage] == [exception_id]
    assert _governance_rows()[2] == risks + 1


def test_sta024_a_refused_risk_acceptance_writes_nothing_and_stays_in_its_organisation(client, org):
    lineage, _, _ = _scenario(client, ("NOT_PROVEN",))
    before = db_fingerprint()
    r = _accept_risk(client, lineage, valid_to=OCT.isoformat())
    assert r.status_code == 422 and r.json()["detail"]["error"] == "RISK_ACCEPTANCE_PERIOD_EMPTY", r.text
    assert _accept_risk(client, lineage, actor=OWNER).status_code == 403  # requesting is not approving
    assert db_fingerprint() == before  # (the refusal's own authorization.denied audit row aside)
    assert _accept_risk(client, lineage).status_code == 200
    assert lineage not in {r["scope_ref"] for r in _ok(client.get("/api/risk-acceptances", headers=H(B_CCO)))}
    assert _ok(_period(client, lineage))["state"] == "NOT_PROVEN"


def test_sta024_no_assurance_state_column_holds_a_treatment_value(client, org):
    """DAT-REQ-018: exception/risk-acceptance states are never stored in control/obligation assurance-state columns."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, ControlEvaluation
    lineage, ci, _ = _scenario(client, ("FAILING", "PROVEN"))
    _ok(_period(client, lineage, persist=True))
    assert _accept_risk(client, lineage).status_code == 200
    _ok(_period(client, lineage, persist=True))
    with AdminSession() as db:
        snaps = set(db.execute(select(AssuranceSnapshot.state).where(AssuranceSnapshot.tenant_id == TA)).scalars())
        evals = set(db.execute(select(ControlEvaluation.state).where(ControlEvaluation.tenant_id == TA)).scalars())
    assert snaps and snaps <= set(PERIOD_STATES) and evals and evals <= set(CONTROL_STATES)


# ================================================================================================ STA-REQ-025
def _manual_only_case(client, automation, evidence_kinds, **policy) -> tuple[str, dict]:
    """A control with one required test whose single PASS run over October carries evidence of ``evidence_kinds``."""
    subject = _subject()
    ci, (req,) = _control(client, subject, automation=automation, **policy)
    ev = [{"HUMAN_UPLOAD": lambda: _upload(client), "ATTESTATION": lambda: _captured("ATTESTATION"),
           "SYSTEM_DIRECT": lambda: _captured("SYSTEM_DIRECT")}[k]() for k in evidence_kinds]
    _run(client, req, "PASS", evidence=ev)
    return ci, _ok(_evaluate(client, ci))


@pytest.mark.parametrize("evidence", [("HUMAN_UPLOAD",), ("ATTESTATION",), ("HUMAN_UPLOAD", "ATTESTATION")],
                         ids=["upload", "attestation", "upload+attestation"])
def test_sta025_manual_evidence_alone_never_makes_an_automation_required_control_operating(client, org, evidence):
    ci, r = _manual_only_case(client, "REQUIRED", evidence)
    assert r["state"] == "NOT_EVALUATED" and r["state"] != "OPERATING"
    assert "MANUAL_EVIDENCE_INSUFFICIENT" in r["reason_codes"] and r["precedence_rule"] == "3:NOT_EVALUATED"
    from app.db import AdminSession
    from app.models import ControlEvaluation
    with AdminSession() as db:
        stored = db.get(ControlEvaluation, r["evaluation_id"])
        assert (stored.state, stored.reason_codes) == (r["state"], r["reason_codes"])
    again = _ok(_evaluate(client, ci))  # at a later cutoff (the first evaluation's issue hook recorded since)
    assert (again["state"], again["reason_codes"]) == (r["state"], r["reason_codes"])
    cutoff = _seq()
    reads = [_ok(client.get(f"/api/controls/{ci}/state", headers=H(OWNER), params={
        "window_from": OCT.isoformat(), "window_to": NOV.isoformat(), "as_of_record_seq": cutoff})) for _ in range(2)]
    assert reads[0] == reads[1] and reads[0]["state"] == "NOT_EVALUATED"  # deterministic at one cutoff
    snap = _ok(_period(client, _obligation(_subject_of(ci), CONTROL_AST)))
    assert snap["state"] == "NOT_PROVEN"
    leaf = snap["segments"][0]["leaf_evaluations"][0]
    assert leaf["control_state"] == "NOT_EVALUATED" and "MANUAL_EVIDENCE_INSUFFICIENT" in leaf["reason_codes"]


def _subject_of(ci) -> str:
    from app.db import AdminSession
    from app.models import ControlImplementation
    with AdminSession() as db:
        return db.get(ControlImplementation, ci).subject_id


@pytest.mark.parametrize("automation, evidence", [
    ("REQUIRED", ("SYSTEM_DIRECT",)),                 # machine evidence: the requirement is met
    ("REQUIRED", ("HUMAN_UPLOAD", "SYSTEM_DIRECT")),  # manual evidence alongside machine evidence: not "solely" manual
    ("NONE", ("HUMAN_UPLOAD",))],                     # the same manual evidence where automation is not required
    ids=["required-system", "required-mixed", "none-upload"])
def test_sta025_machine_evidence_or_no_automation_requirement_still_proves_the_control(client, org, automation,
                                                                                       evidence):
    _, r = _manual_only_case(client, automation, evidence)
    assert (r["state"], r["reason_codes"], r["precedence_rule"]) == ("OPERATING", [], "5:OPERATING")


def test_sta025_manual_evidence_cannot_fill_a_gap_in_machine_coverage(client, org):
    subject = _subject()
    ci, (req,) = _control(client, subject, automation="REQUIRED")
    _run(client, req, "PASS", OCT, NOV, [_upload(client)])
    _run(client, req, "PASS", OCT, OCT + timedelta(days=15), [_captured("SYSTEM_DIRECT")])
    r = _ok(_evaluate(client, ci))
    assert r["state"] == "NOT_EVALUATED" and {"MANUAL_EVIDENCE_INSUFFICIENT", "COVERAGE_GAP"} <= set(r["reason_codes"])
    assert _ok(_evaluate(client, ci, OCT, OCT + timedelta(days=15)))["state"] == "OPERATING"  # the covered days


def test_sta025_a_required_automated_failure_wins_over_a_manual_pass(client, org):
    """§14 "Manual attestation says control operates; required automated source says FAIL: FAILING"."""
    subject = _subject()
    ci, (req,) = _control(client, subject, automation="REQUIRED")
    _run(client, req, "PASS", evidence=[_captured("ATTESTATION")])
    _run(client, req, "FAIL", evidence=[_captured("SYSTEM_DIRECT")])
    r = _ok(_evaluate(client, ci))
    assert (r["state"], r["precedence_rule"]) == ("FAILING", "1:FAILING") and "TEST_FAIL" in r["reason_codes"]


@pytest.mark.parametrize("mode", ["K_OF_N_TESTS", "PRIMARY_PLUS_CORROBORATION"])
def test_sta025_every_aggregation_mode_refuses_manual_only_proof(client, org, mode):
    subject = _subject()
    tests = ({"name": "a", "source_class": "MANUAL", "primary": mode == "PRIMARY_PLUS_CORROBORATION"},
             {"name": "b", "source_class": "CONNECTOR"})
    extra = {"k_threshold": 1} if mode == "K_OF_N_TESTS" else {}
    ci, (a, b) = _control(client, subject, tests=tests, automation="REQUIRED", aggregation_mode=mode, **extra)
    _run(client, a, "PASS", evidence=[_upload(client)])
    if mode == "PRIMARY_PLUS_CORROBORATION":
        _run(client, b, "PASS", evidence=[_captured("SYSTEM_DIRECT")])  # corroboration cannot replace the primary
    r = _ok(_evaluate(client, ci))
    assert r["state"] == "NOT_EVALUATED" and "MANUAL_EVIDENCE_INSUFFICIENT" in r["reason_codes"]
    if mode == "K_OF_N_TESTS":  # one peer with machine evidence meets K = 1
        _run(client, b, "PASS", evidence=[_captured("SYSTEM_DIRECT")])
        assert _ok(_evaluate(client, ci))["state"] == "OPERATING"


def test_sta025_a_historical_evaluation_keeps_the_manual_only_answer_after_machine_evidence_arrives(client, org):
    ci, r = _manual_only_case(client, "REQUIRED", ("HUMAN_UPLOAD",))
    cutoff = _seq()
    _run(client, _control_tests(ci)[0], "PASS", evidence=[_captured("SYSTEM_DIRECT")])
    assert _ok(_evaluate(client, ci))["state"] == "OPERATING"
    then = client.get(f"/api/controls/{ci}/state", headers=H(OWNER), params={
        "window_from": OCT.isoformat(), "window_to": NOV.isoformat(), "as_of_record_seq": cutoff})
    assert then.status_code == 200, then.text
    assert then.json()["state"] == "NOT_EVALUATED" and "MANUAL_EVIDENCE_INSUFFICIENT" in then.json()["reason_codes"]


# ================================================================================================ STA-REQ-027
def _schedule(client, lineage, window_from, due_at, actor=OWNER):
    return client.post(f"/api/obligations/{lineage}/occurrences", headers=H(actor),
                       json={"window_from": window_from.isoformat(), "due_at": due_at.isoformat()})


def _fulfil(client, occurrence_id, when, evidence, actor=OWNER):
    return client.post(f"/api/occurrences/{occurrence_id}/fulfil", headers=H(actor),
                       json={"fulfilled_at": when.isoformat(), "evidence_ids": list(evidence)})


def _occurrence_obligation(client, schedule) -> tuple[str, list[str]]:
    """An occurrence-based obligation with one occurrence per (window_from, due_at) in ``schedule``."""
    lineage = _obligation(_subject(), OCCURRENCES_AST)
    return lineage, [_ok(_schedule(client, lineage, w, d))["occurrence_id"] for w, d in schedule]


def _occurrence_results(r: dict) -> dict:
    """occurrence_id -> {(result, reason)} over every returned segment trace."""
    out: dict = {}
    for s in r["segments"]:
        for o in s["expression_trace"].get("occurrences", []):
            out.setdefault(o["occurrence_id"], set()).add((o["result"], o["reason"]))
    return out


def _history(r: dict) -> dict:
    return {o["occurrence_id"]: (o["fulfilled_at"], tuple(o["evidence_ids"]), o["problem"])
            for o in r["historical_state"]["occurrences"]}


def _events(client, occurrence_id) -> list[tuple]:
    rows = _ok(client.get(f"/api/occurrences/{occurrence_id}/events", headers=H(CCO)))
    return [(e["event_type"], e.get("fulfilled_at"), e.get("is_late")) for e in rows]


D = {d: datetime(2026, 9 + (d > 30), d - 30 * (d > 30), tzinfo=timezone.utc) for d in (1, 15, 45, 55)}
# D[1] = 1 Sep, D[15] = 15 Sep, D[45] = 15 Oct, D[55] = 25 Oct 2026 (all in the past: missed-ness is settled)


def test_sta027_a_later_success_never_overwrites_an_earlier_missed_occurrence(client, org):
    lineage, (missed, later) = _occurrence_obligation(client, [(D[1], D[15]), (D[15], D[45])])
    proof = _upload(client)
    assert _fulfil(client, later, D[45] - timedelta(days=5), [proof]).status_code == 200
    r = _ok(_period(client, lineage, persist=True, start=SEP, end=NOV))
    assert r["state"] == "FAILING"
    # No part of the period after the later success reads as proven while the miss stands (§13 ALL over the required
    # occurrences): every segment is FAILING, the last one included.
    assert {s["assurance_state"] for s in r["segments"]} == {"FAILING"}
    assert r["segments"][-1]["segment_range"][1] == "2026-11-01T00:00:00Z"
    assert _occurrence_results(r)[missed] == {("UNSATISFIED", "OCCURRENCE_MISSED")}
    assert _history(r) == {missed: (None, (), None), later: ("2026-10-10T00:00:00Z", (proof,), None)}
    assert sorted(r["dependency_manifest"]["occurrences"]) == sorted([missed, later])
    # The missed occurrence itself cannot be completed "on time" afterwards; a late completion stays late.
    late = D[15] + timedelta(days=5)
    assert _fulfil(client, missed, late, [_upload(client)]).status_code == 200
    again = _ok(_period(client, lineage, persist=True, start=SEP, end=NOV))
    assert again["state"] == "FAILING" and _occurrence_results(again)[missed] == {("UNSATISFIED", "OCCURRENCE_MISSED")}
    assert _events(client, missed) == [("SCHEDULED", None, False), ("FULFILLED", "2026-09-20T00:00:00Z", True)]
    assert _stored_snapshot(r["snapshot_id"]).state == "FAILING"
    assert _reproduce(client, r["snapshot_id"])["status"] == "REPRODUCED"


def test_sta027_occurrences_completed_in_their_windows_with_evidence_are_proven(client, org):
    lineage, occs = _occurrence_obligation(client, [(D[1], D[15]), (D[15], D[45])])
    for o, when in zip(occs, (D[15] - timedelta(days=2), D[45] - timedelta(days=2))):
        assert _fulfil(client, o, when, [_upload(client)]).status_code == 200
    r = _ok(_period(client, lineage, start=SEP, end=NOV))
    assert r["state"] == "PROVEN" and all(v == {("SATISFIED", None)} for v in _occurrence_results(r).values())


def test_sta027_an_occurrence_completed_one_second_late_is_missed(client, org):
    lineage, (o,) = _occurrence_obligation(client, [(D[1], D[15])])
    assert _fulfil(client, o, D[15] + timedelta(seconds=1), [_upload(client)]).status_code == 200
    r = _ok(_period(client, lineage, start=SEP, end=OCT))
    assert r["state"] == "FAILING" and _occurrence_results(r)[o] == {("UNSATISFIED", "OCCURRENCE_MISSED")}


def test_sta027_a_completed_occurrence_cannot_be_completed_again_and_a_refusal_writes_nothing(client, org):
    lineage, (missed,) = _occurrence_obligation(client, [(D[1], D[15])])
    assert _fulfil(client, missed, D[15] + timedelta(days=3), [_upload(client)]).status_code == 200
    proof = _upload(client)
    before = db_fingerprint()
    r = _fulfil(client, missed, D[15] - timedelta(days=1), [proof])  # an "on time" claim over the late completion
    assert r.status_code == 409, r.text
    assert _fulfil(client, missed, D[15] - timedelta(days=1), []).status_code in (409, 422)
    assert _fulfil(client, missed, D[15], [proof], actor=B_CCO).status_code == 404
    assert db_fingerprint() == before
    assert _events(client, missed) == [("SCHEDULED", None, False), ("FULFILLED", "2026-09-18T00:00:00Z", True)]
    assert _ok(_period(client, lineage, start=SEP, end=OCT))["state"] == "FAILING"


def test_sta027_the_period_with_the_miss_stays_failing_after_later_periods_succeed(client, org):
    """Each occurrence belongs to its own reporting period: success in a later period leaves the earlier period's miss,
    and a snapshot recorded before the later success reproduces unchanged."""
    lineage, (missed, later) = _occurrence_obligation(client, [(D[1], D[15]), (D[45], D[55])])
    september = _ok(_period(client, lineage, persist=True, start=SEP, end=OCT))
    assert september["state"] == "FAILING"
    assert _fulfil(client, later, D[55] - timedelta(days=1), [_upload(client)]).status_code == 200
    assert _ok(_period(client, lineage, start=OCT, end=NOV))["state"] == "PROVEN"
    assert _ok(_period(client, lineage, start=SEP, end=OCT))["state"] == "FAILING"
    assert _ok(_period(client, lineage, start=SEP, end=NOV))["state"] == "FAILING"
    assert _reproduce(client, september["snapshot_id"])["status"] == "REPRODUCED"


def test_sta027_another_organisation_can_neither_complete_nor_read_an_occurrence(client, org):
    lineage, (o,) = _occurrence_obligation(client, [(D[1], D[15])])
    before = db_fingerprint()
    assert _schedule(client, lineage, D[1], D[15], actor=B_CCO).status_code == 404
    assert client.get(f"/api/occurrences/{o}/events", headers=H(B_CCO)).status_code == 404
    assert _period(client, lineage, start=SEP, end=OCT, actor=B_CCO).status_code == 404
    assert db_fingerprint() == before


# ======================================================================================== DEGRADED (STA-REQ-007, §04)
def test_degraded_comes_only_from_an_explicit_degradation_rule_once_required_criteria_pass(client, org):
    subject = _subject()
    ci, (req, deg) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST))
    _run(client, req, "PASS", evidence=[_upload(client)])
    assert _ok(_evaluate(client, ci))["state"] == "OPERATING"  # the rule's test has not failed: no limitation
    _run(client, deg, "PASS")
    assert _ok(_evaluate(client, ci))["state"] == "OPERATING"
    _run(client, deg, "FAIL", OCT + timedelta(days=10), NOV)
    r = _ok(_evaluate(client, ci))
    assert (r["state"], r["precedence_rule"]) == ("DEGRADED", "4:DEGRADED") and "DEGRADATION_RULE" in r["reason_codes"]
    early = _ok(_evaluate(client, ci, OCT, OCT + timedelta(days=10)))
    assert early["state"] == "OPERATING"  # the limitation applies only to the window it was observed in


@pytest.mark.parametrize("case, expected", [
    ("required_failure", "FAILING"), ("conflicting_evidence", "REQUIRES_REVIEW"),
    ("missing_evidence", "NOT_EVALUATED"), ("manual_only_where_automation_required", "NOT_EVALUATED"),
    ("required_test_with_the_rule_fails", "FAILING")])
def test_degraded_is_never_selected_over_failure_review_or_missing_proof(client, org, case, expected):
    subject = _subject()
    if case == "required_test_with_the_rule_fails":  # a degradation rule never softens a decisive required failure
        ci, (req,) = _control(client, subject, tests=({**REQUIRED_TEST, "degrades_on_fail": True},))
        _run(client, req, "FAIL")
    else:
        automation = "REQUIRED" if case == "manual_only_where_automation_required" else "NONE"
        ci, (req, deg) = _control(client, subject, tests=(REQUIRED_TEST, DEGRADING_TEST), automation=automation)
        _run(client, deg, "FAIL")
        if case == "required_failure":
            _run(client, req, "FAIL")
        elif case == "conflicting_evidence":
            disputed = _upload(client)
            _conflict(client, disputed, _upload(client))
            _run(client, req, "PASS", evidence=[disputed])
        elif case == "missing_evidence":
            _run(client, req, "PASS")
        else:
            _run(client, req, "PASS", evidence=[_upload(client)])
    r = _ok(_evaluate(client, ci))
    assert r["state"] == expected and r["state"] != "DEGRADED", r


def _leaf(states: dict):
    return lambda key, impl=None: (asr.LEAF_MAP[states[key]], {"control_state": states[key]})


def C(key):
    return {"node_type": "CONTROL", "node_id": key, "control_key": key}


@pytest.mark.parametrize("shape, states, expected", [
    ({"node_type": "ALL", "node_id": "r", "children": [C("a")]}, {"a": "DEGRADED"}, "UNKNOWN"),
    ({"node_type": "ANY", "node_id": "r", "children": [C("a"), C("b")]}, {"a": "DEGRADED", "b": "DEGRADED"}, "UNKNOWN"),
    ({"node_type": "ANY", "node_id": "r", "children": [C("a"), C("b")]}, {"a": "DEGRADED", "b": "FAILING"}, "UNKNOWN"),
    ({"node_type": "K_OF_N", "node_id": "r", "k": 2, "children": [C("a"), C("b")]},
     {"a": "OPERATING", "b": "DEGRADED"}, "UNKNOWN"),
    ({"node_type": "ALL", "node_id": "r", "children": [C("a"), C("b")]}, {"a": "DEGRADED", "b": "REQUIRES_REVIEW"},
     "REVIEW"),
    ({"node_type": "ALL", "node_id": "r", "children": [C("a"), C("b")]}, {"a": "DEGRADED", "b": "FAILING"},
     "UNSATISFIED"),
    ({"node_type": "ANY", "node_id": "r", "children": [C("a"), C("b")]}, {"a": "DEGRADED", "b": "OPERATING"},
     "SATISFIED")])  # satisfied by the OPERATING alternative, never by the DEGRADED leaf
def test_degraded_never_independently_satisfies_a_required_leaf(shape, states, expected):
    trace = asr.eval_expression(shape, _leaf(states), lambda c: (False, {}), lambda: ("SATISFIED", {}))
    assert trace["result"] == expected
    assert asr.SEGMENT_STATE[trace["result"]] != "PROVEN" or "OPERATING" in states.values()


def test_degraded_is_satisfied_only_through_an_explicit_valid_compensation():
    """§06 "Use explicit compensation if an alternative path should satisfy the obligation"."""
    node = {"node_type": "COMPENSATION", "node_id": "c", "compensation_id": "x", "primary": C("p"),
            "compensating": C("q")}
    states = {"p": "DEGRADED", "q": "OPERATING"}
    valid = asr.eval_expression(node, _leaf(states), lambda c: (True, {"valid": True}), lambda: ("SATISFIED", {}))
    assert valid["result"] == "SATISFIED" and valid["satisfied_via_compensation"] is True
    expired = asr.eval_expression(node, _leaf(states), lambda c: (False, {"reason": "COMPENSATION_EXPIRED"}),
                                  lambda: ("SATISFIED", {}))
    assert expired["result"] == "UNKNOWN"  # without a valid compensation the DEGRADED primary result stands
