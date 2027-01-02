"""Every failed control an obligation needs satisfies its test policy again before the issue closes
(engines/closure_verification.py; decision of 29 December 2026, option D of the issue-closure investigation).

Before, any test recorded since remediation started was enough: another control's, another test of the same control, a
SKIPPED one. ZA-STA-001 §17 "Closure requires remediation plus a new test/evidence cycle", §03 ControlTestPolicy
aggregation, §04 "SKIPPED: Not a pass"; STA-REQ-023; ZA-WRK-001 §17. Pinned here, for issues of obligations and of controls:

  * each policy mode decides what its control's retest is: every required test, K of the peers, the primary and its
    corroboration; tests that did not pass, or pass on evidence that proves nothing, do not count;
  * every failed control the obligation needs is tested again; an alternative or an approved compensating control that
    stands in for one is tested instead, and another control's test never counts;
  * every refusal that existed keeps its code, and a closure stays one transaction and closes once.

The failure is September's and the retests are October's; every assessed date is fixed and past. Runs on SQLite and on
PostgreSQL 17.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from key_evidence_support import captured, new_organisation


def day(month: int, d: int) -> datetime:
    return datetime(2026, month, d, tzinfo=timezone.utc)


AUGUST, SEPTEMBER, OCTOBER, NOVEMBER = ((day(m, 1), day(m + 1, 1)) for m in (8, 9, 10, 11))
A, B, C = "C_ICT_INCIDENT_PROCESS", "C_ACCESS_REVIEW", "C_DEVICE_ATTESTATION"
KINDS = ("obligation", "control")


def leaf(key: str) -> dict:
    return {"node_type": "CONTROL", "node_id": key, "control_key": key}


def of(kind: str, *children, **more) -> dict:
    return {"node_type": kind, "node_id": "-".join([kind, *(c["node_id"] for c in children)]), "children": list(children), **more}


class Case:
    """An organisation of its own with one obligation, and what its people do, through the API."""

    def __init__(self, client, ast: dict | None = None, controls=((A, {}),)):
        from app.db import AdminSession
        from app.models import ObligationDefinition, ObligationInstance, Subject, new_id
        from app.platform import next_record_seq
        self.client, self.o, self.lineage, self.subject = client, new_organisation(), new_id(), new_id()
        with AdminSession() as db:
            db.add(Subject(subject_id=self.subject, tenant_id=self.o.tenant, entity_id=self.o.entity,
                           subject_type="AI_ASSET", display_name="closure"))
            definition = db.execute(select(ObligationDefinition.obligation_definition_id).order_by(ObligationDefinition.key)).scalars().first()
            db.add(ObligationInstance(lineage_id=self.lineage, tenant_id=self.o.tenant, entity_id=self.o.entity,
                                      subject_id=self.subject, obligation_definition_id=definition, lifecycle="ADOPTED",
                                      determination_revision_id="probe", attestation_id="probe", valid_from=day(1, 1),
                                      record_from_seq=next_record_seq(db)))
            db.commit()
        self.expression(1, ast or of("ALL", *(leaf(key) for key, _ in controls)), day(1, 1))
        self.evidence = captured(client, self.o, coverage_from="2026-01-01T00:00:00Z", coverage_to="2026-12-28T00:00:00Z",
                                 validity_days="400").id
        self.controls, self.tests = {}, {}
        for key, policy in controls:
            self.control(key, **policy)

    def expression(self, version: int, ast: dict, valid_from: datetime) -> None:
        from app.db import AdminSession
        from app.models import SatisfactionExpressionVersion
        from app.platform import digest, next_record_seq
        with AdminSession() as db:
            db.add(SatisfactionExpressionVersion(tenant_id=self.o.tenant, obligation_lineage_id=self.lineage, version=version,
                                                 ast=ast, ast_hash=digest(ast), rationale="probe", valid_from=valid_from,
                                                 record_seq=next_record_seq(db)))
            db.commit()

    def control(self, key: str, required: int = 1, optional: int = 0, subject: str | None = None, valid_from=day(1, 1), **policy):
        """A control whose required tests are 0, 1, ... and whose optional ones follow; the primary, if any, is test 0."""
        from app.db import AdminSession
        from app.models import ControlTestPolicy, TestDefinition
        primary = policy.get("aggregation_mode") == "PRIMARY_PLUS_CORROBORATION"
        self.controls[key] = self.ok(self.post(self.o.owner, "/controls", {
            "control_key": key, "subject_id": subject or self.subject, "method": "probe", "valid_from": valid_from.isoformat(),
            "automation_requirement": "NONE", **policy, "tests": [
                {"name": f"test {i}", "source_class": "MANUAL", "required": i < required, "primary": primary and i == 0}
                for i in range(required + optional)]}))["control_implementation_id"]
        with AdminSession() as db:
            self.tests[key] = db.execute(select(TestDefinition.test_definition_id).join(
                ControlTestPolicy, ControlTestPolicy.policy_version_id == TestDefinition.policy_version_id).where(
                ControlTestPolicy.control_implementation_id == self.controls[key]).order_by(TestDefinition.name)).scalars().all()

    def post(self, actor: str, path: str, body: dict):
        return self.client.post(f"/api{path}", headers=H(actor), json=body)

    @staticmethod
    def ok(r) -> dict:
        assert r.status_code == 200, r.text
        return r.json()

    def run(self, result: str, window, *tests: int, key: str = A, evidence: list | None = None) -> None:
        for test in tests or (0,):
            self.ok(self.post(self.o.owner, "/test-runs", {
                "test_definition_id": self.tests[key][test], "occurred_at": window[1].isoformat(), "result": result,
                "window_from": window[0].isoformat(), "window_to": window[1].isoformat(), "source_system": "probe",
                "detail": "probe", "evidence_ids": [self.evidence] if evidence is None else evidence}))

    def result(self, window, kind: str = "obligation") -> dict:
        """The snapshot, or control A's evaluation, of ``window``, as a closure names it; ``state`` is what it says."""
        span = [t.isoformat() for t in window]
        if kind == "obligation":
            r = self.ok(self.post(self.o.cco, f"/obligations/{self.lineage}/snapshots", {"period_from": span[0], "period_to": span[1]}))
            self.state = r["state"]
            return {"verification_snapshot_id": r["snapshot_id"]}
        r = self.ok(self.post(self.o.cco, f"/controls/{self.controls[A]}/evaluate", {"window_from": span[0], "window_to": span[1]}))
        self.state = r["state"]
        return {"verification_control_evaluation_id": r["evaluation_id"]}

    def raised(self, state: str, kind: str = "obligation", window=SEPTEMBER) -> str:
        """The issue the result of ``window`` raises, after its remediation, awaiting verification."""
        self.result(window, kind)
        assert self.state == state
        issue_type = {"obligation": {"FAILING": "OBLIGATION_FAILING", "NOT_PROVEN": "PROOF_GAP", "REQUIRES_REVIEW": "ASSURANCE_REVIEW"},
                      "control": {"FAILING": "CONTROL_FAILING", "REQUIRES_REVIEW": "CONTROL_REVIEW"}}[kind][state]
        [issue] = [i["issue_id"] for i in self.client.get("/api/issues", headers=H(self.o.cco)).json() if i["issue_type"] == issue_type
                   and (kind == "obligation" or self.controls[A] in i["dedupe_key"])]
        self.post(self.o.owner, f"/issues/{issue}/assign", {"owner_actor_id": self.o.owner, "reason": "owner"})
        for to in ("TRIAGED", "IN_REMEDIATION", "PENDING_VERIFICATION"):
            self.ok(self.post(self.o.owner, f"/issues/{issue}/transition", {"state": to, "reason": "work"}))
        return issue

    def written(self) -> dict:
        """Everything a closure writes, and the assurance records it must leave alone."""
        from app.db import AdminSession
        from app.models import AssuranceSnapshot, AuditEvent, ControlEvaluation, Issue, IssueEvent, OutboxEvent, TestRun
        with AdminSession() as db:
            return {**{t.__tablename__: db.execute(select(func.count()).select_from(t).where(t.tenant_id == self.o.tenant)).scalar()
                       for t in (AssuranceSnapshot, AuditEvent, ControlEvaluation, IssueEvent, OutboxEvent, TestRun)},
                    "issues": sorted(tuple(i) for i in db.execute(select(Issue.issue_id, Issue.state).where(Issue.tenant_id == self.o.tenant))),
                    "snapshots": sorted(tuple(s) for s in db.execute(select(AssuranceSnapshot.snapshot_id, AssuranceSnapshot.snapshot_hash)
                                                                     .where(AssuranceSnapshot.tenant_id == self.o.tenant)))}

    def close(self, issue: str, ref: dict, expect_proven: bool = True) -> str:
        """CLOSED, or the one code it was refused with. A refusal writes nothing; a closure writes one event, one audit
        record and its two outbox events at one record sequence, and no assurance record."""
        from app.db import AdminSession
        from app.models import AuditEvent, IssueEvent, OutboxEvent
        assert (self.state in ("PROVEN", "OPERATING")) == expect_proven, self.state  # refused for the reason under test
        before = self.written()
        r = self.post(self.o.owner, f"/issues/{issue}/close", {"reason": "Retest passed", **ref})
        after = self.written()
        if r.status_code != 200:
            assert r.status_code == 409 and after == before, r.text
            [problem] = r.json()["detail"]["problems"]
            assert r.json()["detail"]["error"] == problem["code"]
            self.message = problem["message"]
            return problem["code"]
        changed = {k: after[k] - before[k] for k in after if isinstance(after[k], int) and after[k] != before[k]}
        assert changed == {"assurance_issue_event": 1, "platform_audit_event": 1, "platform_outbox_event": 2}
        assert after["snapshots"] == before["snapshots"]
        with AdminSession() as db:
            [seq] = db.execute(select(IssueEvent.record_seq).where(IssueEvent.issue_id == issue, IssueEvent.to_state == "CLOSED")).scalars()
            assert db.execute(select(func.count()).select_from(AuditEvent).where(
                AuditEvent.object_id == issue, AuditEvent.record_seq == seq)).scalar() == 1
            assert set(db.execute(select(OutboxEvent.event_type).where(OutboxEvent.aggregate_id == issue, OutboxEvent.record_seq == seq))
                       .scalars()) == {"assurance.issue_transitioned", "issue.closed"}
        return r.json()["state"]


# ------------------------------------------------------------------------------------------------ which controls
def test_every_failed_control_is_tested_again(client):
    """Two controls failed. Both passed October's test before the repair, so October is proven; that verifies neither."""
    c = Case(client, controls=((A, {}), (B, {})))
    for key in (A, B):
        c.run("FAIL", SEPTEMBER, key=key), c.run("PASS", OCTOBER, key=key)
    issue = c.raised("FAILING")
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"  # nothing was tested since
    c.run("PASS", OCTOBER, key=A)
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"
    assert B in c.message and A not in c.message  # it names the one that is missing
    c.run("PASS", OCTOBER, key=B)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


def test_a_control_that_failed_later_under_the_same_issue_is_tested_again_too(client):
    """September raised the issue; October's failure of another control is covered by it (STA §17), so it counts."""
    c = Case(client, controls=((A, {}), (B, {})))
    c.run("PASS", SEPTEMBER, key=B), c.run("FAIL", SEPTEMBER, key=A)
    c.run("PASS", NOVEMBER, key=B)
    issue = c.raised("FAILING")
    c.run("PASS", OCTOBER, key=A), c.run("FAIL", OCTOBER, key=B)
    c.result(OCTOBER)
    assert c.state == "FAILING"
    c.ok(c.post(c.o.owner, f"/issues/{issue}/transition", {"state": "IN_REMEDIATION", "reason": "the other control as well"}))
    c.ok(c.post(c.o.owner, f"/issues/{issue}/transition", {"state": "PENDING_VERIFICATION", "reason": "done"}))
    c.run("PASS", NOVEMBER, key=A)
    assert c.close(issue, c.result(NOVEMBER)) == "RETEST_REQUIRED" and B in c.message
    c.run("PASS", NOVEMBER, key=B)
    assert c.close(issue, c.result(NOVEMBER)) == "CLOSED"


def test_a_test_of_a_control_that_did_not_fail_does_not_count(client):
    c = Case(client, controls=((A, {}), (B, {})))
    c.run("FAIL", SEPTEMBER, key=A), c.run("PASS", OCTOBER, key=A)
    c.run("PASS", SEPTEMBER, key=B), c.run("PASS", OCTOBER, key=B)
    issue = c.raised("FAILING")
    c.run("PASS", OCTOBER, key=B)
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED" and A in c.message
    c.run("PASS", OCTOBER, key=A)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


def test_a_failed_control_the_obligation_does_not_need_is_not_asked_for(client):
    """Any one of two is enough (STA §08 ANY). Both failed; one is repaired and tested, the other is given up."""
    c = Case(client, of("ANY", leaf(A), leaf(B)), ((A, {}), (B, {})))
    c.run("FAIL", SEPTEMBER, key=A), c.run("FAIL", SEPTEMBER, key=B), c.run("PASS", OCTOBER, key=B)
    issue = c.raised("FAILING")
    c.run("SKIPPED", OCTOBER, key=A, evidence=[])
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"  # B's result is from before the repair
    c.run("PASS", OCTOBER, key=A)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


def test_a_compensating_control_that_stands_in_for_the_failed_one_is_tested_instead(client):
    """B and C passed before the repair. C compensates for A, which is still failing: a test of C counts, one of B not."""
    c = Case(client, of("ALL", leaf(A), leaf(B)), ((A, {}), (B, {}), (C, {})))
    from app.db import AdminSession
    with AdminSession() as db:
        add_principal(db, actor_id=f"{c.o.owner}-risk", tenant_id=c.o.tenant, actor_type="HUMAN", display_name="risk", roles=["RISK_APPROVER"])
        db.commit()
    c.run("FAIL", (SEPTEMBER[0], OCTOBER[1]), key=A)
    for key in (B, C):
        c.run("PASS", (SEPTEMBER[0], OCTOBER[1]), key=key)
    issue = c.raised("FAILING")
    comp = c.ok(c.post(c.o.owner, "/compensations", {
        "obligation_lineage_id": c.lineage, "primary_control_key": A, "compensating_control_keys": [C],
        "equivalence_rationale": "It addresses the same incident-handling objective.", "valid_from": "2026-10-01T00:00:00Z"}))
    c.ok(c.post(f"{c.o.owner}-risk", f"/compensations/{comp['compensation_id']}/decide", {"decision": "APPROVE", "reason": "equivalent"}))
    c.run("PASS", OCTOBER, key=B)
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"
    c.run("PASS", OCTOBER, key=C)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


def test_an_expression_that_no_longer_names_the_failed_control_asks_for_a_test_of_one_it_names(client):
    """STA §17 "governed fact/content correction": from October the obligation rests on B."""
    c = Case(client, leaf(A), ((A, {}), (B, {})))
    c.run("FAIL", SEPTEMBER, key=A), c.run("PASS", OCTOBER, key=B)
    issue = c.raised("FAILING")
    c.expression(2, leaf(B), OCTOBER[0])
    c.run("PASS", OCTOBER, key=B, evidence=[])
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"  # it passed on no evidence
    c.run("PASS", OCTOBER, key=B)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


def test_a_control_that_replaced_the_failed_one_is_verified_by_its_own_policy(client):
    """The legal entity's control failed; the subject has one of its own from October on."""
    c = Case(client, leaf(A), ())
    c.control(A, subject=f"s-{c.o.entity}")
    c.run("FAIL", SEPTEMBER)
    c.control(A, required=2, valid_from=OCTOBER[0])
    c.run("PASS", OCTOBER, 0, 1)
    issue = c.raised("FAILING")
    c.run("PASS", OCTOBER, 0)
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED" and "not yet: test 1." in c.message
    c.run("PASS", OCTOBER, 1)
    assert c.close(issue, c.result(OCTOBER)) == "CLOSED"


# ------------------------------------------------------------------------------------------------ which tests
@pytest.mark.parametrize("kind", KINDS)
def test_all_required_needs_every_required_test_again(client, kind):
    """ALL_REQUIRED (STA §03). Two of three required tests failed; an optional one is not asked for."""
    c = Case(client, controls=((A, {"required": 3, "optional": 1}),))
    c.run("FAIL", SEPTEMBER, 0, 1), c.run("PASS", SEPTEMBER, 2), c.run("PASS", OCTOBER, 0, 1, 2)
    issue = c.raised("FAILING", kind)
    c.run("PASS", OCTOBER, 3)
    for test, missing in ((0, "test 1, test 2"), (1, "test 2")):
        c.run("PASS", OCTOBER, test)
        assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
        assert f"not yet: {missing}." in c.message and "ALL_REQUIRED" in c.message
    c.run("PASS", OCTOBER, 2)
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("peers", ((0, 1), (0, 2), (1, 2)))
def test_k_of_n_needs_k_of_its_peers_again_whichever_they_are(client, kind, peers):
    """K_OF_N_TESTS with K = 2 of 3, as its policy says explicitly. One peer twice is still one."""
    c = Case(client, controls=((A, {"required": 3, "optional": 1, "aggregation_mode": "K_OF_N_TESTS", "k_threshold": 2}),))
    c.run("FAIL", SEPTEMBER, 0, 1), c.run("PASS", OCTOBER, 0, 1, 2)
    issue = c.raised("FAILING", kind)
    c.run("PASS", OCTOBER, peers[0], peers[0], 3)
    assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
    assert "2 of its required tests" in c.message
    c.run("PASS", OCTOBER, peers[1])
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("first, then", ((1, 0), (0, 1)))
def test_the_primary_and_its_corroboration_are_both_needed_again(client, kind, first, then):
    """PRIMARY_PLUS_CORROBORATION: corroboration never replaces the primary, and is itself required (STA §03)."""
    c = Case(client, controls=((A, {"required": 2, "aggregation_mode": "PRIMARY_PLUS_CORROBORATION"}),))
    c.run("FAIL", SEPTEMBER, 0), c.run("PASS", SEPTEMBER, 1), c.run("PASS", OCTOBER, 0, 1)
    issue = c.raised("FAILING", kind)
    c.run("PASS", OCTOBER, first)
    assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
    assert "its primary test" in c.message and f"not yet: test {then}." in c.message
    c.run("PASS", OCTOBER, then)
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("result", ("SKIPPED", "ERROR", "INCONCLUSIVE"))
def test_a_test_that_did_not_pass_does_not_count(client, kind, result):
    """Whatever evidence it names (STA §04)."""
    c = Case(client)
    c.run("FAIL", SEPTEMBER), c.run("PASS", OCTOBER)
    issue = c.raised("FAILING", kind)
    c.run(result, OCTOBER)
    assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
    c.run("PASS", OCTOBER)
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("why", ("none", "of another time", "expired", "withdrawn"))
def test_a_pass_whose_evidence_proves_nothing_does_not_count(client, kind, why):
    """The engine's own admissibility (STA §04, §05). October stays proven by the test from before the repair."""
    c = Case(client)
    c.run("FAIL", SEPTEMBER), c.run("PASS", OCTOBER)
    issue = c.raised("FAILING", kind)
    span = {"of another time": (AUGUST, "400"), "expired": ((day(8, 1), day(9, 1)), "1")}.get(why, (OCTOBER, "400"))
    item = captured(client, c.o, coverage_from=span[0][0].isoformat(), coverage_to=span[0][1].isoformat(), validity_days=span[1]).id
    c.run("PASS", OCTOBER, evidence=[] if why == "none" else [item])
    if why == "withdrawn":
        c.ok(c.post(c.o.owner, f"/evidence/{item}/invalidate", {"reason": "forged"}))
    assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
    c.run("PASS", OCTOBER)
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


# ------------------------------------------------------------------------------------------------ issues without a failure
def test_a_proof_gap_closes_on_a_test_of_a_control_that_lacked_proof(client):
    """A gap has no failed control, so no control's whole policy is asked for again: what was missing is enough."""
    c = Case(client, controls=((A, {"required": 2}), (B, {})))
    c.run("PASS", SEPTEMBER, 0), c.run("PASS", OCTOBER, 0, 1), c.run("PASS", SEPTEMBER, key=B), c.run("PASS", OCTOBER, key=B)
    issue = c.raised("NOT_PROVEN")
    c.run("PASS", OCTOBER, key=B), c.run("PASS", OCTOBER, 0)  # another control, and the test that was not missing
    assert c.close(issue, c.result(OCTOBER)) == "RETEST_REQUIRED"
    c.run("PASS", SEPTEMBER, 1)
    assert c.close(issue, c.result(SEPTEMBER)) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
def test_a_review_closes_on_a_test_that_was_in_conflict(client, kind):
    c = Case(client, controls=((A, {"required": 2}),))
    disputed, other = (captured(client, c.o, coverage_from="2026-09-01T00:00:00Z", coverage_to="2026-10-01T00:00:00Z",
                                validity_days="400").id for _ in range(2))
    c.run("PASS", SEPTEMBER, 0, evidence=[disputed]), c.run("PASS", SEPTEMBER, 1), c.run("PASS", OCTOBER, 0, 1)
    c.ok(c.post(c.o.owner, "/evidence-conflicts", {"member_evidence_ids": [disputed, other], "description": "they disagree"}))
    issue = c.raised("REQUIRES_REVIEW", kind)
    c.run("PASS", OCTOBER, 1)
    assert c.close(issue, c.result(OCTOBER, kind)) == "RETEST_REQUIRED"
    c.run("PASS", OCTOBER, 0)
    assert c.close(issue, c.result(OCTOBER, kind)) == "CLOSED"


# ------------------------------------------------------------------------------------------------ what stays as it was
@pytest.mark.parametrize("kind", KINDS)
def test_what_was_refused_before_keeps_its_code(client, kind):
    """Each of these would now lack its retest as well; the check that refused it before still answers, alone."""
    c = Case(client, controls=((A, {"required": 2}),))
    c.run("FAIL", SEPTEMBER, 0), c.run("PASS", AUGUST, 0, 1), c.run("PASS", OCTOBER, 0, 1)
    early = c.result(OCTOBER, kind)
    issue = c.raised("FAILING", kind)
    c.state = "PROVEN"
    before = c.post(c.o.owner, f"/issues/{issue}/close", {"reason": "r", **early}).json()["detail"]
    assert {p["code"] for p in before["problems"]} == {"VERIFICATION_PREDATES_REMEDIATION", "RETEST_REQUIRED"}
    c.run("PASS", AUGUST, 1)
    assert c.close(issue, c.result(AUGUST, kind)) == "VERIFICATION_WRONG_PERIOD"
    c.run("PASS", OCTOBER, 1)
    passed = c.result(OCTOBER, kind)
    c.run("PASS", OCTOBER, 1)
    assert c.close(issue, passed) == "VERIFICATION_NOT_CURRENT"
    c.run("FAIL", NOVEMBER, 0)
    assert c.close(issue, c.result(NOVEMBER, kind), expect_proven=False) == \
        ("VERIFICATION_NOT_PROVEN" if kind == "obligation" else "VERIFICATION_NOT_OPERATING")


@pytest.mark.parametrize("kind", KINDS)
def test_a_closure_whose_event_cannot_be_sent_leaves_nothing_behind(client, kind, monkeypatch):
    from app.engines import governance
    c = Case(client)
    c.run("FAIL", SEPTEMBER)
    issue = c.raised("FAILING", kind)
    c.run("PASS", OCTOBER)
    ref, before, real = c.result(OCTOBER, kind), c.written(), governance.emit

    def failing(db, *, event_type, **kw):
        if event_type == "issue.closed":  # the last thing a closure writes
            raise RuntimeError("the outbox is unavailable")
        return real(db, event_type=event_type, **kw)
    monkeypatch.setattr(governance, "emit", failing)
    with pytest.raises(RuntimeError, match="outbox is unavailable"):
        c.post(c.o.owner, f"/issues/{issue}/close", {"reason": "Retest passed", **ref})
    assert c.written() == before
    monkeypatch.setattr(governance, "emit", real)
    assert c.close(issue, ref) == "CLOSED"


@pytest.mark.parametrize("kind", KINDS)
def test_of_several_closures_at_the_same_moment_one_closes_the_issue(client, kind):
    from app.db import IS_POSTGRES, AdminSession
    from app.models import AuditEvent, IssueEvent, OutboxEvent
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # concurrent transactions and row locks; exact reason required by the CI gate
    c = Case(client)
    c.run("FAIL", SEPTEMBER)
    issue = c.raised("FAILING", kind)
    c.run("PASS", OCTOBER)
    ref, together, answers = c.result(OCTOBER, kind), threading.Barrier(4), []

    def close():
        together.wait(30)
        answers.append(c.post(c.o.owner, f"/issues/{issue}/close", {"reason": "Retest passed", **ref}).status_code)
    threads = [threading.Thread(target=close) for _ in range(4)]
    [t.start() for t in threads], [t.join(60) for t in threads]
    assert sorted(answers) == [200, 409, 409, 409]
    with AdminSession() as db:
        def count(t, *where):
            return db.execute(select(func.count()).select_from(t).where(*where)).scalar()
        assert (count(IssueEvent, IssueEvent.issue_id == issue, IssueEvent.to_state == "CLOSED"),
                count(AuditEvent, AuditEvent.object_id == issue, AuditEvent.new_state == "CLOSED"),
                count(OutboxEvent, OutboxEvent.aggregate_id == issue, OutboxEvent.event_type == "issue.closed")) == (1, 1, 1)


def test_another_organisations_records_verify_nothing_and_are_answered_as_unknown(client):
    mine, theirs = Case(client), Case(client)
    for c in (mine, theirs):
        c.run("FAIL", SEPTEMBER)
    issue = mine.raised("FAILING")
    theirs.run("PASS", OCTOBER)
    r = mine.post(mine.o.owner, f"/issues/{issue}/close", {"reason": "r", **theirs.result(OCTOBER)})
    assert (r.status_code, r.json()["detail"]["error"]) == (404, "VERIFICATION_NOT_FOUND")
