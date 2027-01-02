"""Whether the tests made since remediation verify what an issue was raised for (decision of 29 December 2026: "Every
required failed control must satisfy its applicable ControlTestPolicy before an obligation issue can close").

ZA-STA-001 §17: "Closure requires remediation plus a new test/evidence cycle"; STA-REQ-023; ZA-WRK-001 §17 Retest. Before,
any test recorded since remediation started counted as that cycle: another control's, another test of the same control, a
SKIPPED one. Asked last, by governance.closure_problems and control_closure_problems, about a result that every other check
accepts, so whatever they refuse keeps its code. Read-only, under the closure's own locks.

  * A failed control is verified when the tests recorded since remediation started satisfy its test policy by themselves:
    every required test, K of the peers, or the primary with its corroboration (STA §03; asr._aggregate decides, for the
    policy version the verifying result was computed with). A result recorded before that does not verify a closure.
  * A test counts when it passed and its evidence is admissible, by the engine's own check (STA §04, §05). SKIPPED is "Not
    a pass". It need not cover the whole verifying period: that the period is proven is the result's own statement.
  * A failed control is required when the obligation is not satisfied without it, by its satisfaction expression
    (STA-REQ-009..012). Where an alternative or an approved compensating control stands in for it, or the expression no
    longer names it (STA §17 "governed ... content correction"), one of the controls it now rests on instead is tested.
  * An issue that records no failure (a proof gap, a review) has no failed control. One of the controls, and of its tests,
    that caused it has to have passed since.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (AssuranceSnapshot, ControlEvaluation, ControlImplementation, ControlTestPolicy, Issue, TestDefinition,
                      TestRun)
from ..platform import current_watermark, ensure_utc
from . import assurance as asr


def not_verified_because(db: Session, issue: Issue, source, result, started: int) -> str | None:
    """Why the tests ``result`` rests on do not verify the remediation of what ``source`` recorded, or None. Both are
    snapshots of one obligation, or both evaluations of one control; ``started`` is the record sequence at which the
    current remediation cycle began."""
    if isinstance(result, ControlEvaluation):
        tests = _Retests(db, result, ((result.inputs or {}).get("deps") or {}).get("runs"),
                         [(result.window_from, result.window_to)], started)
        if tests.answer(source, source.state == "FAILING"):
            return None
        return f"The control was not tested again as its closure needs: {tests.needs(source.state == 'FAILING')}."
    return _Obligation(db, source, result, started).problem()


class _Retests:
    """The tests of one control that passed again: ``passed``, of the ``runs`` a verifying result rests on, those recorded
    after remediation started that passed on admissible evidence and prove a part of ``spans``, the time it evaluated."""

    def __init__(self, db: Session, evaluation: ControlEvaluation, runs, spans: list[tuple[datetime, datetime]], started: int):
        self.db = db
        self.policy = db.get(ControlTestPolicy, evaluation.policy_version_id)
        self.tests = {t.test_definition_id: t for t in db.execute(select(TestDefinition).where(
            TestDefinition.tenant_id == evaluation.tenant_id,
            TestDefinition.policy_version_id == evaluation.policy_version_id).order_by(TestDefinition.name)).scalars()}
        control = db.get(ControlImplementation, evaluation.control_implementation_id)
        now = current_watermark(db)["record_seq"]  # the result is current, so the records say the same as at its cutoff
        known = asr._EvidenceKnowledge(db, evaluation.tenant_id, now)
        self.passed: set[str] = set()
        for run in db.execute(select(TestRun).where(
                TestRun.tenant_id == evaluation.tenant_id, TestRun.test_run_id.in_(list(runs or []) or ["-"]),
                TestRun.test_definition_id.in_(sorted(self.tests) or ["-"]), TestRun.record_seq > started,
                TestRun.result == "PASS")).scalars():
            for a, b in spans:
                a, b = max(ensure_utc(a), ensure_utc(run.window_from)), min(ensure_utc(b), ensure_utc(run.window_to))
                if a >= b:
                    continue
                status, _, evidence = asr._evidence_admissible(db, run, self.tests[run.test_definition_id], self.policy, a, b,
                                                               now, control, known)
                # What it proves ends where its evidence does, and only what can prove it covers it (asr.evaluate_control).
                b = min([b, *(ensure_utc(e["valid_until"]) for e in evidence)])
                covers = (e["coverage"] for e in asr.automated_rows(self.policy, evidence))
                if status == "OK" and any(max(a, f) < min(b, t) for f, t in covers):
                    self.passed.add(run.test_definition_id)
                    break

    def answer(self, raised: ControlEvaluation | None, failure: bool) -> bool:
        """Whether they verify this control: for a failure, they satisfy its test policy by themselves; otherwise one of
        them is of a test that ``raised`` found without a valid result (any, if the control no longer has it)."""
        if failure:
            rows = [{"status": "OK" if t.test_definition_id in self.passed else "UNKNOWN", "reason_codes": [],
                     "required": t.required, "primary": t.primary, "degrades_on_fail": t.degrades_on_fail}
                    for t in self.tests.values()]
            return asr._aggregate(self.policy, rows)[0] == "OPERATING"
        rows = (raised.inputs or {}).get("tests") or [] if raised is not None else []
        causes = {t["test_definition_id"] for t in rows if t["status"] != "OK"} & set(self.tests)
        return bool(self.passed & causes if causes else self.passed)

    def needs(self, failure: bool) -> str:
        """What is missing, in words: the policy and the tests that have not passed again."""
        if not failure:
            return "no test that raised this issue has passed on valid evidence since remediation started"
        p = self.policy
        rule = {"K_OF_N_TESTS": f"{p.k_threshold} of its required tests",
                "PRIMARY_PLUS_CORROBORATION": "its primary test and every other required test"}.get(p.aggregation_mode,
                                                                                                    "every required test")
        missing = ", ".join(t.name for i, t in self.tests.items() if t.required and i not in self.passed)
        return (f"its test policy ({p.aggregation_mode}) needs {rule} to pass on valid evidence since remediation started; "
                f"not yet: {missing}")


@dataclass(frozen=True)
class _Branch:
    """A part of a satisfaction expression, with a failed control that was not verified again counted as not proven."""
    value: str
    unverified: bool = False                   # it holds such a control
    satisfied_by: frozenset = frozenset()      # the control implementations that satisfy it
    standing_in: frozenset = frozenset()       # those of them that satisfy a part of it in such a control's place


class _Obligation:
    def __init__(self, db: Session, source: AssuranceSnapshot, snap: AssuranceSnapshot, started: int):
        self.db, self.source, self.snap, self.started = db, source, snap, started
        self.failure = source.state == "FAILING"
        self.leaves: dict[str, dict] = {}   # control implementation -> its leaf of the verifying snapshot, where evaluated
        self.spans: dict[str, list] = {}
        for seg in snap.segments:
            for leaf in seg["leaf_evaluations"]:
                if leaf.get("control_evaluation_id"):
                    self.leaves[leaf["control_implementation_id"]] = leaf
                    self.spans.setdefault(leaf["control_implementation_id"], []).append(
                        tuple(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in seg["segment_range"]))
        self.raised = self._raised()
        self._retests: dict[str, _Retests] = {}

    def _raised(self) -> dict[tuple, str | None]:
        """{(control key, implementation): its evaluation} of the controls that raised the issue. For a failure, those of
        every failing result since are its as well: STA §17 "unless an existing open issue already covers"."""
        S, results = AssuranceSnapshot, [self.source]
        if self.failure:
            results += self.db.execute(select(S).where(
                S.tenant_id == self.source.tenant_id, S.obligation_lineage_id == self.source.obligation_lineage_id,
                S.lifecycle == "FROZEN", S.perspective.in_(asr.CURRENT_PERSPECTIVES), S.state == self.source.state,
                S.record_cutoff_seq >= self.source.record_cutoff_seq, S.snapshot_id != self.source.snapshot_id)
                .order_by(S.record_cutoff_seq, S.snapshot_id)).scalars().all()
        alone = {"FAILING": "FAILING", "REQUIRES_REVIEW": "REQUIRES_REVIEW"}.get(self.source.state)
        return {(leaf["control_key"], leaf.get("control_implementation_id")): leaf.get("control_evaluation_id")
                for r in results for seg in r.segments if seg["assurance_state"] == r.state for leaf in seg["leaf_evaluations"]
                if (leaf["control_state"] == alone if alone else leaf["control_state"] != "OPERATING")}

    def _cause(self, key: str, implementation: str | None) -> tuple | None:
        """The control that raised the issue which this one is, or which it replaced in the expression."""
        if (key, implementation) in self.raised:
            return key, implementation
        return next(((k, i) for k, i in self.raised if k == key and i not in self.leaves), None)

    def retests(self, implementation: str) -> _Retests:
        if implementation not in self._retests:
            self._retests[implementation] = _Retests(
                self.db, self.db.get(ControlEvaluation, self.leaves[implementation]["control_evaluation_id"]),
                (self.snap.dependency_manifest or {}).get("test_runs"), self.spans[implementation], self.started)
        return self._retests[implementation]

    def verified(self, implementation: str, cause: tuple) -> bool:
        raised = self.db.get(ControlEvaluation, self.raised[cause]) if self.raised[cause] else None
        return self.retests(implementation).answer(raised, self.failure)

    def read(self, node: dict) -> _Branch:
        """asr.eval_expression's recorded trace, combined again by its own rules (STA §08, §10)."""
        kind, result = node["node_type"], node["result"]
        if kind == "CONTROL" and "control_key" in node:
            implementation = node.get("control_implementation_id")
            cause = self._cause(node["control_key"], implementation)
            proven = result == asr.SAT
            if cause is not None and not (proven and self.verified(implementation, cause)):
                return _Branch(asr.UNK if proven else result, unverified=True)
            return _Branch(result, satisfied_by=frozenset([implementation]) if proven else frozenset())
        if "short_circuit_reason" in node:  # a compensating branch that was not needed, so not evaluated
            return _Branch(asr.UNK)
        parts = [self.read(k) for k in node.get("children") or [] if k["result"] != "NOT_BINDING"]
        if not parts:
            return _Branch(result)
        values = [p.value for p in parts]
        if kind == "COMPENSATION":
            value = asr.combine_any(values) if node["compensation"].get("valid") else values[0]
        else:
            value = asr.combine_k(values, node["k"]) if kind == "K_OF_N" else \
                {"ALL": asr.combine_all, "ANY": asr.combine_any}[kind](values)
        by = [p for p in parts if p.value == asr.SAT] if value == asr.SAT else []
        satisfied = frozenset().union(*(p.satisfied_by for p in by))
        instead = any(p.unverified and p.value != asr.SAT for p in parts)
        return _Branch(value, any(p.unverified for p in parts), satisfied,
                       satisfied if instead else frozenset().union(*(p.standing_in for p in by)))

    def problem(self) -> str | None:
        branches = [self.read(seg["expression_trace"]) for seg in self.snap.segments]
        again = {i: cause for i, leaf in self.leaves.items() if (cause := self._cause(leaf["control_key"], i)) is not None}
        verified = {i for i, cause in again.items() if self.verified(i, cause)}
        if not self.failure or all(b.value == asr.SAT for b in branches):
            if verified:
                return None
            instead = frozenset().union(*(b.standing_in for b in branches))
            if not again:  # nothing that raised the issue is in the expression any more, or nothing of a control did
                instead = frozenset().union(*(b.satisfied_by for b in branches))
            if any(self.retests(i).passed for i in instead):
                return None
        open_ = [f"{self.leaves[i]['control_key']}: {self.retests(i).needs(self.failure)}" for i in sorted(
            set(again) - verified, key=lambda i: (self.leaves[i]["control_key"], i))]
        return ("The controls that raised this issue were not tested again as its closure needs. " + "; ".join(open_) if open_
                else "No control the obligation now rests on has passed a test on valid evidence since remediation started") + "."
