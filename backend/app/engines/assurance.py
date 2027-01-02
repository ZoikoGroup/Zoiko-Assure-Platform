"""Assurance state machines & period roll-up (ZA-STA-001) over bitemporal segments (ZA-TIM-001 §9).

* Control state precedence: FAILING > REQUIRES_REVIEW > NOT_EVALUATED > DEGRADED > OPERATING.
* Internal four values SATISFIED / UNSATISFIED / UNKNOWN / REVIEW (never UI states).
* Expression nodes: CONTROL, ALL, ANY, K_OF_N, COMPENSATION, OPTIONAL_EVIDENCE, OCCURRENCES.
* Period: FAILING > REQUIRES_REVIEW > NOT_PROVEN > PROVEN; every boundary creates a segment.
* Exceptions are reported separately and never change any state (STA-REQ-014).
* Inputs are read in record order (record_seq, then id; DAT-REQ-007, TIM-REQ-005) and within the evaluated tenant, so
  digests, traces and selections do not depend on physical row order or on RLS (STA-REQ-020/021; roadmap Stage 3a).
  Test definitions carry no record order and keep their stored order (roadmap §6, B1).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import literal_column, or_, select
from sqlalchemy.orm import Session

from .. import codes
from ..models import (AssuranceSnapshot, Compensation, ControlDefinition, ControlEvaluation, ControlImplementation,
                      ControlTestPolicy, EvidenceArtifact, EvidenceConflict, ExceptionRecord, Issue,
                      ObligationDefinition, ObligationInstance, ObligationOccurrence, SatisfactionExpressionVersion,
                      SourceRun, Subject, TestDefinition, TestRun, new_id)
from ..platform import caused_by, digest, emit, ensure_utc, next_record_seq
from . import evidence as evd
from . import ipe

log = logging.getLogger("zoiko.assurance")

# ZA-STA-001 §03, "ControlTestPolicy aggregation v1" and "AutomationRequirement". CUSTOM_VERSIONED_POLICY is a v1 mode
# that this evaluator does not implement ("only when expressed through the same constrained test-policy AST and approved
# through Assurance governance"): it is refused explicitly rather than evaluated as another mode.
AGGREGATION_MODES = ("ALL_REQUIRED", "K_OF_N_TESTS", "PRIMARY_PLUS_CORROBORATION")
UNSUPPORTED_AGGREGATION_MODES = ("CUSTOM_VERSIONED_POLICY",)
AUTOMATION_REQUIREMENTS = ("NONE", "PREFERRED", "REQUIRED")
EXPRESSION_NODES = ("CONTROL", "ALL", "ANY", "K_OF_N", "COMPENSATION", "OPTIONAL_EVIDENCE", "OCCURRENCES")


class AssuranceConfigurationError(HTTPException):
    """A control test policy or SatisfactionExpression that cannot be evaluated. ZA-STA-001 §16: errors are not business
    states, and an invalid SatisfactionExpression "is a release/configuration error and must be blocked before
    production use"; STA-REQ-022. Raised instead of returning OPERATING, FAILING, NOT_PROVEN or any other state, so no
    evaluation, snapshot or issue is written from it. HTTP 409 with a stable code, as for a missing expression."""

    def __init__(self, code: str, message: str, **refs):
        super().__init__(409, {"error": "ASSURANCE_CONFIGURATION_INVALID", "code": code, "message": message, **refs})
        log.warning("assurance configuration invalid: %s %s %s", code, message, refs)  # identifiers only, no evidence


def policy_problems(aggregation_mode, k_threshold, automation_requirement, tests) -> list[str]:
    """Why a control test policy cannot be evaluated (empty list: it can). ``tests`` are (required, primary) pairs.
    Shared by the API boundary (routers/assurance.py create_control) and the evaluator, so stored data that predates
    the API check is refused at evaluation as well."""
    out = []
    if aggregation_mode in UNSUPPORTED_AGGREGATION_MODES:
        out.append(f"aggregation_mode {aggregation_mode} is not supported by this evaluator (ZA-STA-001 §03 requires the "
                   "constrained test-policy AST approved through Assurance governance)")
    elif aggregation_mode not in AGGREGATION_MODES:
        out.append(f"aggregation_mode must be one of {list(AGGREGATION_MODES)} (ZA-STA-001 §03)")
    if automation_requirement not in AUTOMATION_REQUIREMENTS:
        out.append(f"automation_requirement must be one of {list(AUTOMATION_REQUIREMENTS)} (ZA-STA-001 §03)")
    required = [t for t in tests if t[0]]
    if tests and not required:
        out.append("a policy with tests needs at least one required test; optional tests alone cannot prove a control "
                   "(STA-REQ-006)")
    if aggregation_mode == "K_OF_N_TESTS":
        k = k_threshold
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= len(required):
            out.append(f"K_OF_N_TESTS needs an integer k_threshold between 1 and the number of required tests "
                       f"({len(required)}); got {k!r}")
    elif k_threshold is not None:
        out.append("k_threshold applies only to K_OF_N_TESTS")
    if aggregation_mode == "PRIMARY_PLUS_CORROBORATION" and len([t for t in required if t[1]]) != 1:
        out.append("PRIMARY_PLUS_CORROBORATION needs exactly one named primary test among the required tests "
                   "(ZA-STA-001 §03: 'Named primary test must pass')")
    return out


def expression_problems(node, path: str = "$", count: list | None = None) -> list[str]:
    """Structural validation of a SatisfactionExpression AST (STA-REQ-009/010/011, STA §09). Every ALL / ANY / K_OF_N
    needs at least one binding child (OPTIONAL_EVIDENCE is not binding), K_OF_N needs 1 <= k <= binding children, and
    COMPENSATION needs a primary, a non-empty compensating branch and a compensation_id. Control-key existence is
    checked where keys are introduced (catalog.validate_template, governance.propose_compensation)."""
    count = count if count is not None else [0]
    count[0] += 1
    if count[0] > 500:
        return ["expression exceeds 500 nodes"]
    if not isinstance(node, dict) or node.get("node_type") not in EXPRESSION_NODES:
        return [f"{path}: node_type must be one of {list(EXPRESSION_NODES)}"]
    nt, out = node["node_type"], []
    if nt == "CONTROL":
        if not isinstance(node.get("control_key"), str) or not node["control_key"]:
            out.append(f"{path}: CONTROL needs a control_key")
        if "control_implementation_id" in node and not (isinstance(node["control_implementation_id"], str)
                                                        and node["control_implementation_id"]):
            out.append(f"{path}: control_implementation_id must be a non-empty string when present")
    elif nt in ("ALL", "ANY", "K_OF_N"):
        kids = node.get("children")
        if not isinstance(kids, list):
            return [f"{path}: {nt} needs a children list"]
        for i, c in enumerate(kids):
            out += expression_problems(c, f"{path}.children[{i}]", count)
        binding = [c for c in kids if isinstance(c, dict) and c.get("node_type") != "OPTIONAL_EVIDENCE"]
        if not binding:
            out.append(f"{path}: {nt} needs at least one binding child; an empty {nt} proves nothing")
        if nt == "K_OF_N":
            k = node.get("k")
            if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= len(binding):
                out.append(f"{path}: K_OF_N needs an integer k between 1 and {len(binding)}; got {k!r}")
    elif nt == "COMPENSATION":
        if not node.get("compensation_id"):
            out.append(f"{path}: COMPENSATION needs a compensation_id")
        for part in ("primary", "compensating"):
            if not isinstance(node.get(part), dict):
                out.append(f"{path}: COMPENSATION needs a {part} branch")
            else:
                out += expression_problems(node[part], f"{path}.{part}", count)
        comp = node.get("compensating")
        if isinstance(comp, dict) and comp.get("node_type") == "OPTIONAL_EVIDENCE":
            out.append(f"{path}.compensating: a compensating branch must contain controls (ZA-STA-001 §09)")
    return out


def repeated_peer_problems(node, path: str = "$") -> list[str]:
    """K_OF_N children that name the same control more than once. STA §07 K_OF_N: "At least K children must be
    SATISFIED", with a "rationale proving children are valid peers"; a control listed twice is one peer, so counting it
    twice lets a single control satisfy K >= 2 (a false SATISFIED). Authoring already refuses such a version
    (satisfaction.metadata_problems DUPLICATE_CONTROL_LEAF, "peers must be distinct"); this applies the same rule to
    versions stored without it, at evaluation. ALL / ANY are not affected: a repeated child cannot change their result."""
    if not isinstance(node, dict):
        return []
    out = []
    kids = node.get("children") if isinstance(node.get("children"), list) else []
    if node.get("node_type") == "K_OF_N" and _repeated_peers(kids):
        out.append(f"{path}: {_repeated_peers_message(kids)}")
    for i, c in enumerate(kids):
        out += repeated_peer_problems(c, f"{path}.children[{i}]")
    for part in ("primary", "compensating"):
        out += repeated_peer_problems(node.get(part), f"{path}.{part}")
    return out


def _repeated_peers(kids: list) -> list:
    """Control keys named by more than one CONTROL child of one node (the DUPLICATE_CONTROL_LEAF comparison)."""
    keys = [c.get("control_key") for c in kids if isinstance(c, dict) and c.get("node_type") == "CONTROL"]
    return sorted({k for k in keys if keys.count(k) > 1}, key=str)


def _repeated_peers_message(kids: list) -> str:
    return f"K_OF_N lists {_repeated_peers(kids)} more than once; peers must be distinct (ZA-STA-001 §07)"


SAT, UNSAT, UNK, REV = "SATISFIED", "UNSATISFIED", "UNKNOWN", "REVIEW"
LEAF_MAP = {"OPERATING": SAT, "FAILING": UNSAT, "NOT_EVALUATED": UNK, "DEGRADED": UNK, "REQUIRES_REVIEW": REV}
SEGMENT_STATE = {SAT: "PROVEN", UNSAT: "FAILING", UNK: "NOT_PROVEN", REV: "REQUIRES_REVIEW"}
PERIOD_ORDER = ["FAILING", "REQUIRES_REVIEW", "NOT_PROVEN", "PROVEN"]


def _in(dt_from, dt_to, a, b) -> bool:
    """Does [dt_from, dt_to) fully cover [a, b)? None = open."""
    return ensure_utc(dt_from) <= a and (dt_to is None or ensure_utc(dt_to) >= b)


def _overlap(f, t, a, b) -> bool:
    return ensure_utc(f) < b and (t is None or ensure_utc(t) > a)


# ------------------------------------------------------------------ control evaluation
def _ipe_overall(db: Session, source_run_id: str | None, cutoff_seq: int, ci: ControlImplementation,
                 known: _EvidenceKnowledge) -> str | None:
    """The run's bound IPE result (ipe.bound_evaluation), never the newest evaluation: a later re-evaluation, or one
    under a weaker policy, cannot turn a failed population proof into a verified one. A run recorded after the cutoff
    was not known then, so it supports nothing (None counts as IPE_INCONCLUSIVE below). Nor does a run of another
    organisation or legal entity: it is not population proof for this control (TEN-REQ-008, TEN §14; the same rule
    test_results._validate applies at ingestion), and it is treated as not found on every backend, not only where
    row-level security hides it. The run and its evaluation are read through ``known`` (read here, or already read for
    a list of controls: ControlReads)."""
    if not source_run_id:
        return None
    run = known.source_run(source_run_id)
    if run is None or run.record_seq > cutoff_seq or run.tenant_id != ci.tenant_id or run.entity_id != ci.entity_id:
        return None
    ev = known.bound_evaluation(run)
    return ev.overall_result if ev else None


# Evidence lifecycle ledger events that change an artifact's condition, and the outbox event the owning route writes in
# the same transaction (routers/evidence.py supersede/invalidate, engines/evidence.py erase_payload; DAT-REQ-014). The
# ledger orders events by ledger_seq only; their Assure record sequence is that of the outbox event.
LIFECYCLE_OUTBOX_EVENTS = {"SUPERSEDED": "evidence.superseded", "INVALIDATED": "evidence.invalidated",
                           "PAYLOAD_ERASED": "evidence.erased"}
EVIDENCE_HISTORY_UNRESOLVED = "EVIDENCE_HISTORY_UNRESOLVED"
# The event of an integrity check (engines/evidence.py verify_evidence), whatever it found. Not a lifecycle event: a check
# does not change the artifact, it says whether the artifact is still what was captured (EVD-REQ-032).
INTEGRITY_OUTBOX_EVENT = "evidence.verified"
MANUAL_ORIGINS = ("HUMAN_UPLOAD", "ATTESTATION")


class _EvidenceKnowledge:
    """The evaluated organisation's evidence lifecycle and source-conflict state as known at one record cutoff.

    TIM §11 "Correction join: Historical AS_KNOWN_THEN excludes revisions first recorded after K"; TIM-REQ-006/015;
    STA-REQ-019 (new knowledge creates new evaluations; it never changes what an earlier cutoff derives). A historical
    control evaluation therefore reads
      * an artifact's lifecycle from the ledger events placed at or before the cutoff (record sequence of the outbox
        event written with each one), and
      * each evidence conflict's status from evidence_conflict_event recorded at or before the cutoff,
    never today's projection. Where that history cannot be placed in record time (a lifecycle event without its outbox
    event, a conflict with no recorded history, or one known at the cutoff only through the migration-0008 baseline,
    which records the state at migration time, stamped record_seq 0), the gap is reported as
    EVIDENCE_HISTORY_UNRESOLVED and the evidence cannot support the control: TIM §09 "Any unresolved temporal
    ambiguity/conflict that prevents deterministic roll-up REQUIRES_REVIEW". Current state is never substituted.

    An artifact's integrity (EVD-REQ-032: a dimension of its own, not part of the lifecycle) is the latest check recorded
    by the cutoff, placed the same way.

    A cutoff at or after the current record watermark (a current evaluation) keeps the projection reads used before.

    Evidence items, their lifecycle events, their integrity checks and IPE source runs are read one at a time, or once
    for a list of controls (prefetch, ControlReads); either way each item's answer is the same."""

    def __init__(self, db: Session, tenant_id: str, cutoff: int):
        from ..platform import current_watermark
        self.db, self.tenant_id, self.cutoff = db, tenant_id, cutoff
        self.historical = cutoff < current_watermark(db)["record_seq"]
        self._conflicts: tuple[set[str], set[str]] | None = None
        # prefetch(): evidence ID -> artifact (None: not found), this organisation's evidence ID -> ledger event types
        # in ledger order and -> (outbox event, record_seq) placements in record order, -> the results of its integrity
        # checks in ledger order and -> their (record_seq, result) placements in record order, source run ID -> run
        # (None: not found), and the bound IPE evaluations of the runs that can support a control at the cutoff.
        self._artifacts: dict[str, EvidenceArtifact | None] = {}
        self._ledger: dict[str, list[str]] = {}
        self._outbox: dict[str, list[tuple[str, int]]] = {}
        self._checks: dict[str, list[str]] = {}
        self._check_events: dict[str, list[tuple[int, str | None]]] = {}
        self._source_runs: dict[str, SourceRun | None] = {}
        self._bound: dict[str, object] = {}
        self._bound_read: set[str] = set()

    def prefetch(self, runs: list[tuple[TestRun, TestDefinition]]) -> None:
        """Read once, for these PASS runs (and their test definitions), every evidence item, lifecycle event, integrity
        check and IPE source run that _evidence_admissible would otherwise read one at a time: by the same predicates, in the same
        order per item (ControlReads, T4.4). Reads nothing when nothing is cited."""
        from ..models import EvidenceLedgerEvent, OutboxEvent
        ids = sorted({e for r, _ in runs for e in (r.evidence_ids or [])})
        if not ids:
            return
        found = {x.evidence_id: x for x in self.db.execute(
            select(EvidenceArtifact).where(EvidenceArtifact.evidence_id.in_(ids))).scalars()}
        self._artifacts = {e: found.get(e) for e in ids}
        own = sorted(e for e, x in self._artifacts.items() if x is not None and x.tenant_id == self.tenant_id)
        self._ledger, self._checks = {e: [] for e in own}, {e: [] for e in own}
        if own:
            checked_as = EvidenceLedgerEvent.canonical_event_body["result"].as_string()  # what a VERIFIED event found
            for e, t, result in self.db.execute(
                    select(EvidenceLedgerEvent.evidence_id, EvidenceLedgerEvent.event_type, checked_as).where(
                        EvidenceLedgerEvent.tenant_id == self.tenant_id, EvidenceLedgerEvent.evidence_id.in_(own))
                    .order_by(EvidenceLedgerEvent.ledger_seq)):
                self._ledger[e].append(t)
                if t == "VERIFIED":
                    self._checks[e].append(result)
        material = sorted(e for e, types in self._ledger.items() if any(t in LIFECYCLE_OUTBOX_EVENTS for t in types))
        self._outbox = {e: [] for e in material}
        if material:
            for e, name, seq in self.db.execute(
                    select(OutboxEvent.aggregate_id, OutboxEvent.event_type, OutboxEvent.record_seq).where(
                        OutboxEvent.tenant_id == self.tenant_id, OutboxEvent.aggregate_type == "EvidenceArtifact",
                        OutboxEvent.aggregate_id.in_(material),
                        OutboxEvent.event_type.in_(list(LIFECYCLE_OUTBOX_EVENTS.values())))
                    .order_by(OutboxEvent.record_seq)):
                self._outbox[e].append((name, seq))
        checked = sorted(e for e, results in self._checks.items() if results) if self.historical else []
        self._check_events = {e: [] for e in checked}  # a current cutoff needs no placement (integrity())
        if checked:
            for e, seq, payload in self.db.execute(self._check_event_query(self.tenant_id, checked)):
                self._check_events[e].append((seq, payload.get("result")))
        source_ids = sorted({x.source_run_id or r.source_run_id for r, td in runs if td.ipe_required
                             for x in (self._artifacts[e] for e in (r.evidence_ids or [])) if x is not None}
                            - {None})
        if source_ids:
            found_runs = {x.source_run_id: x for x in self.db.execute(
                select(SourceRun).where(SourceRun.source_run_id.in_(source_ids))).scalars()}
            self._source_runs = {s: found_runs.get(s) for s in source_ids}
            usable = [x for x in self._source_runs.values()
                      if x is not None and x.tenant_id == self.tenant_id and x.record_seq <= self.cutoff]
            self._bound = ipe.bound_evaluations(self.db, usable)
            self._bound_read = {x.source_run_id for x in usable}

    def artifact(self, evidence_id: str) -> EvidenceArtifact | None:
        if evidence_id in self._artifacts:
            return self._artifacts[evidence_id]
        return self.db.get(EvidenceArtifact, evidence_id)

    def source_run(self, source_run_id: str) -> SourceRun | None:
        if source_run_id in self._source_runs:
            return self._source_runs[source_run_id]
        return self.db.get(SourceRun, source_run_id)

    def bound_evaluation(self, run: SourceRun):
        if run.source_run_id in self._bound_read:
            return self._bound.get(run.source_run_id)
        return ipe.bound_evaluation(self.db, run)

    def _ledger_event_types(self, art: EvidenceArtifact):
        if art.tenant_id == self.tenant_id and art.evidence_id in self._ledger:
            return self._ledger[art.evidence_id]
        from ..models import EvidenceLedgerEvent
        return self.db.execute(select(EvidenceLedgerEvent.event_type).where(
            EvidenceLedgerEvent.tenant_id == art.tenant_id, EvidenceLedgerEvent.evidence_id == art.evidence_id)
            .order_by(EvidenceLedgerEvent.ledger_seq)).scalars()

    def _lifecycle_placements(self, art: EvidenceArtifact, names: list[str]):
        if art.tenant_id == self.tenant_id and art.evidence_id in self._outbox:
            return self._outbox[art.evidence_id]
        from ..models import OutboxEvent
        return self.db.execute(select(OutboxEvent.event_type, OutboxEvent.record_seq).where(
            OutboxEvent.tenant_id == art.tenant_id, OutboxEvent.aggregate_type == "EvidenceArtifact",
            OutboxEvent.aggregate_id == art.evidence_id, OutboxEvent.event_type.in_(names))
            .order_by(OutboxEvent.record_seq))

    @staticmethod
    def _check_event_query(tenant_id: str, evidence_ids: list[str]):
        from ..models import OutboxEvent
        return select(OutboxEvent.aggregate_id, OutboxEvent.record_seq, OutboxEvent.payload).where(
            OutboxEvent.tenant_id == tenant_id, OutboxEvent.aggregate_type == "EvidenceArtifact",
            OutboxEvent.aggregate_id.in_(evidence_ids), OutboxEvent.event_type == INTEGRITY_OUTBOX_EVENT) \
            .order_by(OutboxEvent.record_seq)

    def _check_results(self, art: EvidenceArtifact) -> list[str]:
        if art.tenant_id == self.tenant_id and art.evidence_id in self._checks:
            return self._checks[art.evidence_id]
        from ..models import EvidenceLedgerEvent
        return [body["result"] for body in self.db.execute(select(EvidenceLedgerEvent.canonical_event_body).where(
            EvidenceLedgerEvent.tenant_id == art.tenant_id, EvidenceLedgerEvent.evidence_id == art.evidence_id,
            EvidenceLedgerEvent.event_type == "VERIFIED").order_by(EvidenceLedgerEvent.ledger_seq)).scalars()]

    def _check_placements(self, art: EvidenceArtifact) -> list[tuple[int, str | None]]:
        if art.tenant_id == self.tenant_id and art.evidence_id in self._check_events:
            return self._check_events[art.evidence_id]
        return [(seq, payload.get("result")) for _, seq, payload in self.db.execute(
            self._check_event_query(art.tenant_id, [art.evidence_id]))]

    def lifecycle(self, art: EvidenceArtifact) -> tuple[str | None, str | None]:
        """(lifecycle at the cutoff, problem). The lifecycle is None when the problem is set."""
        material = [t for t in self._ledger_event_types(art) if t in LIFECYCLE_OUTBOX_EVENTS]
        if not material:
            return evd._fold_lifecycle(()), None
        placed: dict[str, list[int]] = {t: [] for t in LIFECYCLE_OUTBOX_EVENTS}
        by_name = {v: k for k, v in LIFECYCLE_OUTBOX_EVENTS.items()}
        for name, seq in self._lifecycle_placements(art, list(by_name)):
            placed[by_name[name]].append(seq)
        seqs = []
        if all(len(placed[t]) == material.count(t) for t in LIFECYCLE_OUTBOX_EVENTS):
            seqs = [placed[t].pop(0) for t in material]
        if len(seqs) == len(material) and all(x < y for x, y in zip(seqs, seqs[1:])):
            return evd._fold_lifecycle([t for t, s in zip(material, seqs) if s <= self.cutoff]), None
        if not self.historical:  # every recorded event is known at a current cutoff
            return evd._fold_lifecycle(material), None
        return None, EVIDENCE_HISTORY_UNRESOLVED

    def integrity(self, art: EvidenceArtifact) -> tuple[str | None, str | None]:
        """(what the latest check at the cutoff found, problem). None without a problem: it cannot be placed in record
        time, but none of its checks ever failed, so it was no failure at any cutoff."""
        found = self._check_results(art)
        if not found:
            return evd.NOT_YET_CHECKED, None
        if not self.historical:  # every recorded check is known at a current cutoff
            return found[-1], None
        events = self._check_placements(art)
        if [result for _, result in events] == found:
            return next((r for seq, r in reversed(events) if seq <= self.cutoff),
                        evd.NOT_YET_CHECKED), None
        return None, EVIDENCE_HISTORY_UNRESOLVED if evd.INTEGRITY_FAILED in found else None

    def conflicts(self) -> tuple[set[str], set[str]]:
        """(member evidence IDs of conflicts OPEN at the cutoff, member IDs whose conflict state there is unknown)."""
        if self._conflicts is not None:
            return self._conflicts
        rows = self.db.execute(select(EvidenceConflict).where(EvidenceConflict.tenant_id == self.tenant_id)
                               .order_by(EvidenceConflict.created_at, EvidenceConflict.conflict_id)).scalars().all()
        open_ids: set[str] = set()
        unknown: set[str] = set()
        if not self.historical:
            for c in rows:
                if c.status == "OPEN":
                    open_ids |= set(c.member_evidence_ids or [])
            self._conflicts = (open_ids, unknown)
            return self._conflicts
        from ..models import EvidenceConflictEvent
        from .governance import MIGRATION_BASELINE_EVENT
        events: dict[str, list] = {}
        for e in self.db.execute(select(EvidenceConflictEvent).where(EvidenceConflictEvent.tenant_id == self.tenant_id)
                                 .order_by(EvidenceConflictEvent.record_seq, EvidenceConflictEvent.event_id)).scalars():
            events.setdefault(e.conflict_id, []).append(e)
        for c in rows:
            own = events.get(c.conflict_id, [])
            known = [e for e in own if e.record_seq <= self.cutoff]
            if not own:  # no recorded history: whether and how it existed at the cutoff is unknown
                unknown |= set(c.member_evidence_ids or [])
            elif not known:  # first recorded after the cutoff: not known then
                continue
            elif known[-1].event_type == MIGRATION_BASELINE_EVENT:
                unknown |= set(known[-1].member_evidence_ids or [])
            elif known[-1].status == "OPEN":
                open_ids |= set(known[-1].member_evidence_ids or [])
        self._conflicts = (open_ids, unknown)
        return self._conflicts


def evidence_standing(db, evidence_ids, *, tenant_id: str, entity_id: str, at: datetime, cutoff_seq: int,
                      known: _EvidenceKnowledge, by_integrity: bool = True,
                      by_conflict: bool = True) -> tuple[str, list[str], list[dict], list]:
    """Whether evidence is admissible as proof, one rule for a test run and for the fulfilment of an occurrence (STA §05,
    §13; STA-REQ-006): (status, reasons, a row for each item, the items). ``at``: the instant from which it has to be
    valid, the start of a control window or the moment an act was done. Status OK, UNKNOWN (it proves nothing, and why) or
    CONFLICT (a governed ambiguity, REQUIRES_REVIEW: it is disputed, or its state at the cutoff cannot be established).
    ``by_integrity``: False for the engines before 1.2, which did not read the integrity checks. ``by_conflict``: False
    asks about the evidence itself, whatever dispute it is in: a dispute is answered in place of the item's own state, so
    evidence that is disputed and withdrawn is CONFLICTING here and nothing says that it proves nothing."""
    reasons, rows = [], []
    if not evidence_ids:
        return UNK, ["MISSING_EVIDENCE"], rows, []
    arts = [known.artifact(e) for e in evidence_ids]
    # This organisation's and this legal entity's evidence only: proof is not reused across entities without a governed
    # shared-evidence reference (TEN-REQ-008, TEN §14; test_results._validate refuses it at ingestion). A reference
    # that is not, or was not yet at the cutoff, is treated as missing, as another organisation's always was.
    arts = [x for x in arts if x is not None and x.tenant_id == tenant_id and x.entity_id == entity_id
            and x.record_seq <= cutoff_seq]
    if not arts:
        return UNK, ["MISSING_EVIDENCE"], rows, []
    open_ids, unknown_ids = known.conflicts() if by_conflict else (set(), set())
    conflict = unresolved = False
    for art in arts:
        lc, problem = known.lifecycle(art)
        intact = None
        if by_integrity and lc not in ("ERASED", "INVALIDATED"):
            intact, unplaced = known.integrity(art)
            problem = problem or unplaced
        cond = None if problem else "CURRENT"
        if lc == "ERASED":
            cond = "ERASED"
        elif lc == "INVALIDATED" or intact == evd.INTEGRITY_FAILED:
            cond = "INVALID"
        elif cond and ensure_utc(art.valid_until) <= at:
            cond = "STALE"
        if art.evidence_id in open_ids:
            cond = "CONFLICTING"
            conflict = True
        problem = problem or (EVIDENCE_HISTORY_UNRESOLVED if art.evidence_id in unknown_ids else None)
        row = {"evidence_id": art.evidence_id, "condition": cond, "origin_class": art.origin_class,
               "provenance_class": art.provenance_class, "valid_until": art.valid_until,
               "coverage": [ensure_utc(art.coverage_from), ensure_utc(art.coverage_to)]}
        if intact == evd.INTEGRITY_FAILED:  # why it is INVALID; a check that passed decides nothing and is not recorded
            row["integrity"] = intact
        if problem:
            row["history_problem"] = problem
            reasons.append(problem)
            unresolved = True
        rows.append(row)
        if cond in ("STALE", "INVALID", "ERASED"):
            reasons.append({"STALE": "STALE_EVIDENCE", "INVALID": "INVALID_EVIDENCE", "ERASED": "MISSING_EVIDENCE"}[cond])
    if conflict:
        reasons.append("SOURCE_CONFLICT")
    status = "CONFLICT" if conflict or unresolved else "UNKNOWN" if reasons else "OK"
    return status, sorted(set(reasons)), rows, arts


def _evidence_admissible(db, run: TestRun, td: TestDefinition, policy: ControlTestPolicy, a, b, cutoff_seq,
                         ci: ControlImplementation, known: _EvidenceKnowledge, by_integrity: bool = True):
    """Returns (status, reasons, evidence_rows) of a test run's evidence: evidence_standing, and what a control test asks
    of it besides, population proof (IPE) and, where automation is REQUIRED, some evidence that is not manual."""
    status, reasons, rows, arts = evidence_standing(
        db, run.evidence_ids, tenant_id=run.tenant_id, entity_id=ci.entity_id, at=a, cutoff_seq=cutoff_seq, known=known,
        by_integrity=by_integrity)
    if not arts:
        return status, reasons, rows
    more = []
    for art, row in zip(arts, rows):
        row["ipe_result"] = ipe = _ipe_overall(db, art.source_run_id or run.source_run_id, cutoff_seq, ci, known) \
            if td.ipe_required else None
        if td.ipe_required and ipe != "IPE_VERIFIED":
            more.append("IPE_FAILED" if ipe == "IPE_FAILED" else "IPE_INCONCLUSIVE")
    if not automated_rows(policy, rows):
        more.append("MANUAL_EVIDENCE_INSUFFICIENT")
    return "UNKNOWN" if more and status == "OK" else status, sorted({*reasons, *more}), rows


def automated_rows(policy: ControlTestPolicy, rows: list[dict]) -> list[dict]:
    """The evidence whose coverage can prove this policy's control: all of it, or where automation is REQUIRED what is not
    manual (STA §05 "Manual upload may explain/remediate but cannot alone produce OPERATING"; STA-REQ-025)."""
    return [r for r in rows if policy.automation_requirement != "REQUIRED" or r["origin_class"] not in MANUAL_ORIGINS]


EMPTY_CONTROL_WINDOW = "The control window must be a non-empty half-open interval"


def require_control_window(a: datetime, b: datetime) -> None:
    """A control state is derived for an explicit, non-empty valid-time window (STA §04; TIM §16). An empty or inverted
    window holds no proof: the coverage check would find it "covered" by nothing and every required test without a
    failure would read as passed, a vacuous OPERATING (STA-REQ-006). It is invalid input (STA §18 "Missing required
    temporal context returns validation error rather than guessing"), refused before any state is derived or stored,
    with the 422 GET /controls/{id}/state already gives."""
    if b <= a:
        raise HTTPException(422, EMPTY_CONTROL_WINDOW)


class ControlReads:
    """The records evaluate_control reads, read once for many controls of one organisation at one record cutoff and
    valid-time window instead of once per control or per item (GET /controls, T4.4; assessment F1). Each read keeps
    the predicates and the order of the per-control read it replaces, so every control's derivation, trace and
    dependency digest are exactly what evaluate_control derives on its own:
      * the policy: per control, the latest version recorded by the cutoff (version descending, then ID);
      * its test definitions: per policy in stored order (no record order exists for them; roadmap §6, B1). The
        per-policy read has no ORDER BY and returns them in physical order (SQLite: rowid order whichever index or
        scan it uses; PostgreSQL: heap order, as an index scan returns equal keys and a bitmap or small sequential
        scan returns rows). A read of many policies could be planned as a scan that returns rows in another order (a
        synchronized or parallel sequential scan of a large table), so this read orders by that physical position
        explicitly and groups by policy, which keeps each policy's own order;
      * each test's runs recorded by the cutoff, in record order (record_seq, then ID);
      * evidence items, their lifecycle events and integrity checks, and IPE source runs of the PASS runs inside the window, the record
        watermark and the organisation's evidence conflicts: through one _EvidenceKnowledge for the list.
    Only controls recorded by the cutoff and in force for the whole window are read for, as evaluate_control derives
    nothing for the others. Holds one request's reads and writes nothing."""

    def __init__(self, db: Session, tenant_id: str, cis: list[ControlImplementation], a: datetime, b: datetime,
                 cutoff: int):
        self.tenant_id = tenant_id
        live = sorted({ci.control_implementation_id for ci in cis if ci.tenant_id == tenant_id
                       and ci.record_seq <= cutoff and _in(ci.valid_from, ci.valid_to, a, b)})
        self._policies: dict[str, ControlTestPolicy | None] = dict.fromkeys(live)
        if live:
            for p in db.execute(select(ControlTestPolicy).where(
                    ControlTestPolicy.tenant_id == tenant_id, ControlTestPolicy.control_implementation_id.in_(live),
                    ControlTestPolicy.record_seq <= cutoff)
                    .order_by(ControlTestPolicy.version.desc(), ControlTestPolicy.policy_version_id)).scalars():
                if self._policies[p.control_implementation_id] is None:
                    self._policies[p.control_implementation_id] = p
        policies = sorted(p.policy_version_id for p in self._policies.values() if p is not None)
        self._tests: dict[str, list[TestDefinition]] = {p: [] for p in policies}
        if policies:
            q = select(TestDefinition).where(TestDefinition.tenant_id == tenant_id,
                                             TestDefinition.policy_version_id.in_(policies))
            physical = {"postgresql": "ctid", "sqlite": "rowid"}.get(db.get_bind().dialect.name)
            if physical:
                q = q.order_by(literal_column(f"{TestDefinition.__tablename__}.{physical}"))
            for td in db.execute(q).scalars():
                self._tests[td.policy_version_id].append(td)
        tests = sorted(td.test_definition_id for tds in self._tests.values() for td in tds)
        self._runs: dict[str, list[TestRun]] = {t: [] for t in tests}
        if tests:
            for r in db.execute(select(TestRun).where(
                    TestRun.tenant_id == tenant_id, TestRun.test_definition_id.in_(tests), TestRun.record_seq <= cutoff)
                    .order_by(TestRun.record_seq, TestRun.test_run_id)).scalars():
                self._runs[r.test_definition_id].append(r)
        # Read only when some control has a policy: evaluate_control reaches the evidence after the policy only.
        self.known = _EvidenceKnowledge(db, tenant_id, cutoff) if policies else None
        if self.known is not None:
            self.known.prefetch([(r, td) for tds in self._tests.values() for td in tds
                                 for r in self._runs[td.test_definition_id]
                                 if r.result == "PASS" and _overlap(r.window_from, r.window_to, a, b)])

    def policy(self, ci: ControlImplementation) -> ControlTestPolicy | None:
        return self._policies[ci.control_implementation_id]

    def test_definitions(self, policy: ControlTestPolicy) -> list[TestDefinition]:
        return self._tests[policy.policy_version_id]

    def runs(self, td: TestDefinition) -> list[TestRun]:
        return self._runs[td.test_definition_id]


def evaluate_control(db: Session, ci: ControlImplementation, a: datetime, b: datetime, cutoff_seq: int,
                     persist: bool = True, emit_event: bool = False, evaluator: str | None = None,
                     reads: ControlReads | None = None) -> dict:
    """``emit_event``: write the control.evaluated outbox event for a newly stored evaluation (ZA-EVT-001 §17
    "Immutable ControlEvaluation completed"), after its issue hook so the lock order stays issue-raising lock ->
    record sequence. Never written when no evaluation is stored (no state derived for the window, a preview, or an
    identical stored evaluation reused). ``evaluator``: an earlier evaluator's rules, for a reproduction only
    (codes.EARLIER_ROLLUP_ENGINES); it stores nothing.

    ``reads``: the records already read for a list of controls that includes this one, at this cutoff and window
    (ControlReads, control_states_at); None reads them here. The derivation is the same either way."""
    evaluator = evaluator or codes.CONTROL_EVALUATOR_VERSION
    by_coverage = evaluator != codes.CONTROL_EVAL_1_0  # since 1.1
    by_proof = evaluator not in (codes.CONTROL_EVAL_1_0, codes.CONTROL_EVAL_1_1)  # since 1.2: integrity, automated days
    if persist and evaluator != codes.CONTROL_EVALUATOR_VERSION:
        raise ValueError("an earlier evaluator never stores an evaluation")
    a, b = ensure_utc(a), ensure_utc(b)
    require_control_window(a, b)
    if ci.record_seq > cutoff_seq or not _in(ci.valid_from, ci.valid_to, a, b):
        return {"state": "NOT_EVALUATED", "reason_codes": ["CONTROL_NOT_IMPLEMENTED"], "tests": [],
                "precedence_rule": "3:NOT_EVALUATED", "evaluation_id": None}
    if reads is not None:
        policy = reads.policy(ci)
    else:
        policy = db.execute(select(ControlTestPolicy).where(ControlTestPolicy.tenant_id == ci.tenant_id,
                                                            ControlTestPolicy.control_implementation_id == ci.control_implementation_id,
                                                            ControlTestPolicy.record_seq <= cutoff_seq)
                            .order_by(ControlTestPolicy.version.desc(), ControlTestPolicy.policy_version_id)).scalars().first()
    if not policy:
        return {"state": "NOT_EVALUATED", "reason_codes": ["TEST_NOT_RUN"], "tests": [],
                "precedence_rule": "3:NOT_EVALUATED", "evaluation_id": None}
    # Stored order, deliberately: test definitions have no record_seq, and any other order would change this digest for
    # multi-test policies, an engine change STA-REQ-032 reserves to an ADR (roadmap §6, B1).
    if reads is not None:
        tds = reads.test_definitions(policy)
    else:
        tds = db.execute(select(TestDefinition).where(TestDefinition.tenant_id == ci.tenant_id,
                                                      TestDefinition.policy_version_id == policy.policy_version_id)).scalars().all()
    problems = policy_problems(policy.aggregation_mode, policy.k_threshold, policy.automation_requirement,
                               [(td.required, td.primary) for td in tds])
    if problems:  # refused before any state is derived or an evaluation is stored (STA §16, STA-REQ-006/022)
        raise AssuranceConfigurationError("CONTROL_TEST_POLICY_INVALID", "; ".join(problems),
                                          control_implementation_id=ci.control_implementation_id,
                                          policy_version_id=policy.policy_version_id)
    test_rows = []
    known = reads.known if reads is not None else _EvidenceKnowledge(db, ci.tenant_id, cutoff_seq)
    deps = {"control_implementation": ci.control_implementation_id, "policy": policy.policy_version_id, "runs": [], "evidence": []}
    for td in tds:
        if reads is not None:
            runs = reads.runs(td)
        else:
            runs = db.execute(select(TestRun).where(TestRun.tenant_id == ci.tenant_id,
                                                    TestRun.test_definition_id == td.test_definition_id,
                                                    TestRun.record_seq <= cutoff_seq)
                              .order_by(TestRun.record_seq, TestRun.test_run_id)).scalars().all()
        runs = [r for r in runs if _overlap(r.window_from, r.window_to, a, b)]
        deps["runs"] += [r.test_run_id for r in runs]
        status, reasons, ev_rows, covered, claimed, manual = None, [], [], [], [], []
        fails = [r for r in runs if r.result == "FAIL"]
        if fails:
            status = "FAIL"
            reasons.append("TEST_FAIL")
        else:
            conflict = False
            for r in runs:
                if r.result == "PASS":
                    st, rs, rows = _evidence_admissible(db, r, td, policy, a, b, cutoff_seq, ci, known, by_proof)
                    ev_rows += rows
                    deps["evidence"] += [x["evidence_id"] for x in rows]
                    if st == "OK":
                        # STA §05 STALE: "No for current/period slice outside validity. NOT_EVALUATED for uncovered
                        # slice" (STA-REQ-006). A run's evidence proves its window only up to the earliest valid_until
                        # (exclusive) of that evidence; the days after it are uncovered. Snapshot segments already end
                        # at every valid_until (TIM §09 expiry boundary), so no segment result changes; a window that
                        # straddles an expiry is no longer OPERATING for days the evidence does not cover.
                        start, stop = ensure_utc(r.window_from), ensure_utc(r.window_to)
                        end = min([stop] + [ensure_utc(x["valid_until"]) for x in rows])
                        # The window is what the run says it assessed; its evidence says what it demonstrates (TIM §08
                        # coverage_range "Period/population the evidence demonstrates. Primary period-proof coverage";
                        # "A recent October screenshot ... is not automatically Q3 proof"; STA §04 rule 3 "required
                        # coverage has a gap"). So the run proves the parts of its window that at least one of its
                        # items covers; items may cover it between them. Where automation is REQUIRED, manual items
                        # cover nothing: one item from a system does not let an upload prove the days it is silent on.
                        def within(items):
                            spans = [(max(start, f), min(stop, t)) for f, t in (x["coverage"] for x in items)]
                            return [(f, t) for f, t in spans if f < t]
                        proving = automated_rows(policy, rows) if by_proof else rows
                        manual += within([x for x in rows if x not in proving])
                        parts = within(proving) if by_coverage else [(start, stop)]
                        covered += [(f, min(t, end)) for f, t in parts if f < end]
                        claimed += parts
                        if not parts:
                            reasons.append("COVERAGE_GAP")
                    elif st == "CONFLICT":
                        conflict = True
                        reasons += rs
                    else:
                        reasons += rs
                elif r.result in ("ERROR", "INCONCLUSIVE", "SKIPPED"):
                    reasons.append({"ERROR": "TEST_ERROR", "INCONCLUSIVE": "TEST_INCONCLUSIVE", "SKIPPED": "TEST_NOT_RUN"}[r.result])
            if conflict:
                status = "CONFLICT"
            elif _covers(covered, a, b):
                status = "OK"
                reasons = []
            else:
                status = "UNKNOWN"
                if not runs:
                    reasons.append("TEST_NOT_RUN")
                elif covered:
                    reasons.append("COVERAGE_GAP")
                if not reasons:
                    reasons.append("COVERAGE_GAP")
                if _covers(claimed, a, b):  # the PASS runs prove the whole window; their evidence expires inside it
                    reasons.append("STALE_EVIDENCE")
                if any(max(f, x) < min(t, y) for f, t in manual for x, y in _uncovered(covered, a, b)):
                    reasons.append("MANUAL_EVIDENCE_INSUFFICIENT")  # only manual evidence covers some of the time
        test_rows.append({"test_definition_id": td.test_definition_id, "name": td.name, "required": td.required,
                          "primary": td.primary, "ipe_required": td.ipe_required, "status": status,
                          "reason_codes": sorted(set(reasons)), "runs": [{"test_run_id": r.test_run_id, "result": r.result,
                                                                         "source_system": r.source_system,
                                                                         "external_status": r.external_status,
                                                                         "window": [r.window_from, r.window_to]} for r in runs],
                          "evidence": ev_rows, "degrades_on_fail": td.degrades_on_fail})
    state, rule, reasons = _aggregate(policy, test_rows)
    out = {"state": state, "reason_codes": reasons, "tests": test_rows, "precedence_rule": rule,
           "policy_version_id": policy.policy_version_id, "aggregation_mode": policy.aggregation_mode,
           "automation_requirement": policy.automation_requirement}
    dep_digest = digest({**deps, "window": [a, b], "cutoff": cutoff_seq, "v": evaluator})
    out["dependency_digest"] = dep_digest
    if persist:
        # Concurrent requests can store twins (nothing makes the digest unique); always reuse the earliest. The digest
        # names the inputs, not the result, so an evaluation is reused only if it records this result: one stored
        # before historical reads excluded later evidence events, or altered since, must never lend its ID to a
        # different state (STA §19 deduplication "identical ... input digest"; STA-REQ-019/020). A new immutable
        # evaluation is stored instead and the earlier one is left as it is.
        existing = authoritative_evaluation(db, ci, policy, state, reasons, rule, a, b, cutoff_seq, dep_digest)
        if existing:
            out["evaluation_id"] = existing.evaluation_id
        else:
            ce = ControlEvaluation(tenant_id=ci.tenant_id, control_implementation_id=ci.control_implementation_id,
                                   policy_version_id=policy.policy_version_id, window_from=a, window_to=b,
                                   record_cutoff_seq=cutoff_seq, state=state, reason_codes=reasons,
                                   inputs=_jsonable({"tests": test_rows, "deps": deps}), precedence_rule=rule,
                                   evaluator_version=codes.CONTROL_EVALUATOR_VERSION, dependency_digest=dep_digest)
            db.add(ce)
            db.flush()
            out["evaluation_id"] = ce.evaluation_id
            # STA §17: a newly stored FAILING / REQUIRES_REVIEW evaluation creates or links its control-level issue in
            # the same transaction (committed together, rolled back together). A reused evaluation (same digest) is
            # not new, so retries raise nothing; previews (persist=False) store nothing and raise nothing.
            from . import governance
            if not emit_event:
                governance.raise_control_issue(db, ci=ci, evaluation=ce)
            else:
                event = new_id()  # of control.evaluated below, which the issue comes from
                with caused_by(db, event):
                    governance.raise_control_issue(db, ci=ci, evaluation=ce)
                record_control_evaluated(db, ci, ce, event)
    return out


def record_control_evaluated(db: Session, ci: ControlImplementation, ce: ControlEvaluation,
                             event_id: str | None = None) -> None:
    """The control.evaluated outbox event of one newly stored ControlEvaluation, in its transaction (DAT-REQ-014): the
    ZA-EVT-001 §20 IMMUTABLE_RESULT profile (result/evaluation ID, subject/scope, exact semantic versions, outcome,
    input digest) with the ZA-STA-001 §18 minimum payload (tenant/entity, subject/control revision, window, record
    cutoff, evaluation ID, state, reason codes). And control.state_changed, when it changes the control's state."""
    evaluated = emit(db, event_type="control.evaluated", aggregate_type="ControlEvaluation", aggregate_id=ce.evaluation_id,
                     tenant_id=ci.tenant_id, entity_id=ci.entity_id, event_id=event_id,
                     payload={"evaluation_id": ce.evaluation_id, "control_implementation_id": ci.control_implementation_id,
                              "subject_id": ci.subject_id, "policy_version_id": ce.policy_version_id,
                              "window": [ce.window_from, ce.window_to], "record_cutoff_seq": ce.record_cutoff_seq,
                              "state": ce.state, "reason_codes": list(ce.reason_codes or []),
                              "evaluator_version": ce.evaluator_version, "dependency_digest": ce.dependency_digest})
    # ZA-EVT-001 §17 control.state_changed: "New evaluation changes operating state for comparable scope/window". As for
    # assurance.state_changed (compute_snapshot): comparable is the newest earlier evaluation of the same control and the
    # same window, and one made with less knowledge than that (a look-back at an earlier record) changes no state.
    prior = db.execute(select(ControlEvaluation).where(
        ControlEvaluation.tenant_id == ci.tenant_id,
        ControlEvaluation.control_implementation_id == ci.control_implementation_id,
        ControlEvaluation.window_from == ce.window_from, ControlEvaluation.window_to == ce.window_to,
        ControlEvaluation.evaluation_id != ce.evaluation_id)
        .order_by(ControlEvaluation.record_cutoff_seq.desc(), ControlEvaluation.created_at.desc(),
                  ControlEvaluation.evaluation_id.desc()).limit(1)).scalars().first()
    if prior is not None and prior.state != ce.state and ce.record_cutoff_seq >= prior.record_cutoff_seq:
        with caused_by(db, evaluated.event_id):
            emit(db, event_type="control.state_changed", aggregate_type="ControlImplementation",
                 aggregate_id=ci.control_implementation_id, tenant_id=ci.tenant_id, entity_id=ci.entity_id,
                 payload={"resource_id": ci.control_implementation_id, "prior_state": prior.state, "new_state": ce.state,
                          "prior_evaluation_id": prior.evaluation_id, "new_evaluation_id": ce.evaluation_id,
                          "window": [ce.window_from, ce.window_to], "reason_codes": list(ce.reason_codes or [])})


def authoritative_evaluation(db: Session, ci: ControlImplementation, policy: ControlTestPolicy, state, reasons, rule,
                             a: datetime, b: datetime, cutoff: int, dep_digest: str) -> ControlEvaluation | None:
    """The stored immutable evaluation that is this derivation (STA §19 deduplication: same input digest, evaluator,
    policy version and temporal context, recording the same result): the earliest such row, or None. Concurrent
    requests can store twins; the earliest is always the one named."""
    return next((e for e in db.execute(
        select(ControlEvaluation).where(ControlEvaluation.tenant_id == ci.tenant_id,
                                        ControlEvaluation.dependency_digest == dep_digest)
        .order_by(ControlEvaluation.created_at, ControlEvaluation.evaluation_id)).scalars()
        if _records_result(e, ci, policy, state, reasons, rule, a, b, cutoff)), None)


def control_state_at(db: Session, ci: ControlImplementation, a: datetime, b: datetime, cutoff: int) -> dict:
    """The control's operating state for the valid window [a, b) as known at record sequence ``cutoff``: ZA-STA-001 §18
    "GET /controls/{id}/state: Current/historical control state", FR-CTL-005 (period-queryable, reproducible from stored
    test/evidence revisions). The same derivation as evaluate_control, with nothing stored and no issue raised; records
    first recorded after ``cutoff`` are not read (TIM §11 correction join). ``evaluation_id`` names the stored immutable
    evaluation with exactly these inputs and this result (STA-REQ-028: reference the authoritative evaluation), or is
    None when none is stored; a stored row carries no record time of its own, so the link says that an identical
    evaluation exists, not when it was stored."""
    out = evaluate_control(db, ci, a, b, cutoff, persist=False)
    out["evaluation_id"] = None
    if out.get("dependency_digest"):
        policy = db.get(ControlTestPolicy, out["policy_version_id"])
        stored = authoritative_evaluation(db, ci, policy, out["state"], out["reason_codes"], out["precedence_rule"],
                                          ensure_utc(a), ensure_utc(b), cutoff, out["dependency_digest"])
        out["evaluation_id"] = stored.evaluation_id if stored else None
    return out


def control_states_at(db: Session, cis: list[ControlImplementation], a: datetime, b: datetime,
                      cutoff: int) -> list:
    """control_state_at for every control of ``cis``, in that order, with each kind of record read once for the list
    (ControlReads) and the stored evaluations of all derived states read in one query: the number of statements does
    not depend on how many controls are listed (GET /controls, T4.4). Each item is exactly control_state_at's answer
    for that control, or, where its policy cannot be evaluated, the AssuranceConfigurationError control_state_at
    raises (returned, not raised, so the other controls are still derived). Any other error is raised, as it was
    from the first control that met it.

    All controls are derived from one read of their records, so within one list the record watermark (whether the
    cutoff is historical), the organisation's evidence conflicts and the evidence lifecycle are read once and are the
    same for every row; read per control, a write committed during the request could reach the later rows only."""
    if not cis:
        return []
    a, b = ensure_utc(a), ensure_utc(b)
    require_control_window(a, b)
    out: list = [None] * len(cis)
    groups: dict[str, list[int]] = {}
    for i, ci in enumerate(cis):
        groups.setdefault(ci.tenant_id, []).append(i)
    for tenant_id, positions in groups.items():
        reads = ControlReads(db, tenant_id, [cis[i] for i in positions], a, b, cutoff)
        for i in positions:
            try:
                out[i] = evaluate_control(db, cis[i], a, b, cutoff, persist=False, reads=reads)
            except AssuranceConfigurationError as e:
                out[i] = e
                continue
            out[i]["evaluation_id"] = None
        # The stored immutable evaluation of each derived state: authoritative_evaluation's rows (this organisation,
        # this digest, earliest first) for all digests at once, the first that records this result named.
        derived = [i for i in positions if isinstance(out[i], dict) and out[i].get("dependency_digest")]
        stored: dict[str, list[ControlEvaluation]] = {}
        if derived:
            for e in db.execute(select(ControlEvaluation).where(
                    ControlEvaluation.tenant_id == tenant_id,
                    ControlEvaluation.dependency_digest.in_(sorted({out[i]["dependency_digest"] for i in derived})))
                    .order_by(ControlEvaluation.created_at, ControlEvaluation.evaluation_id)).scalars():
                stored.setdefault(e.dependency_digest, []).append(e)
        for i in derived:
            ci, res = cis[i], out[i]
            policy = reads.policy(ci)
            match = next((e for e in stored.get(res["dependency_digest"], ())
                          if _records_result(e, ci, policy, res["state"], res["reason_codes"], res["precedence_rule"],
                                             a, b, cutoff)), None)
            res["evaluation_id"] = match.evaluation_id if match else None
    return out


def _records_result(e: ControlEvaluation, ci, policy, state, reasons, rule, a, b, cutoff) -> bool:
    """Whether a stored evaluation is the one just derived: same control implementation, policy version, window, record
    cutoff and evaluator, and the same state, reason codes and precedence rule."""
    return (e.control_implementation_id == ci.control_implementation_id and e.policy_version_id == policy.policy_version_id
            and ensure_utc(e.window_from) == a and ensure_utc(e.window_to) == b and e.record_cutoff_seq == cutoff
            and e.evaluator_version == codes.CONTROL_EVALUATOR_VERSION and e.state == state
            and list(e.reason_codes or []) == list(reasons) and e.precedence_rule == rule)


def _jsonable(o):
    import json
    from ..platform import canonical_json
    return json.loads(canonical_json(o))


def _covers(intervals, a, b) -> bool:
    cur = a
    for f, t in sorted(intervals):
        if f > cur:
            return False
        cur = max(cur, t)
        if cur >= b:
            return True
    return cur >= b


def _uncovered(intervals, a, b) -> list[tuple]:
    """The parts of [a, b) that none of the intervals covers."""
    out, cur = [], a
    for f, t in sorted(intervals):
        if f > cur:
            out.append((cur, min(f, b)))
        cur = max(cur, t)
        if cur >= b:
            break
    else:
        out.append((cur, b))
    return [(f, t) for f, t in out if f < t]


def _aggregate(policy: ControlTestPolicy, tests: list[dict]) -> tuple[str, str, list[str]]:
    reasons = sorted({r for t in tests for r in t["reason_codes"]})
    if not tests:
        return "NOT_EVALUATED", "3:NOT_EVALUATED", ["TEST_NOT_RUN"]
    req = [t for t in tests if t["required"]]
    opt = [t for t in tests if not t["required"]]
    degraded = any(t["status"] == "FAIL" and t["degrades_on_fail"] for t in opt)
    mode = policy.aggregation_mode
    # Defence in depth: evaluate_control validates the policy first; an unknown mode or out-of-range k never falls
    # through to another mode or to a vacuous threshold.
    if mode not in AGGREGATION_MODES:
        raise AssuranceConfigurationError("CONTROL_TEST_POLICY_INVALID", f"unsupported aggregation_mode {mode!r}")
    if not req:
        raise AssuranceConfigurationError("CONTROL_TEST_POLICY_INVALID", "no required test in the policy")
    if mode == "K_OF_N_TESTS":
        k = policy.k_threshold
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= len(req):
            raise AssuranceConfigurationError("CONTROL_TEST_POLICY_INVALID",
                                              f"k_threshold {k!r} outside 1..{len(req)} required tests")
        ok = sum(t["status"] == "OK" for t in req)
        conflict = sum(t["status"] == "CONFLICT" for t in req)
        unknown = sum(t["status"] == "UNKNOWN" for t in req)
        if ok >= k:
            return ("DEGRADED", "4:DEGRADED", reasons + ["DEGRADATION_RULE"]) if degraded else ("OPERATING", "5:OPERATING", [])
        if ok + conflict + unknown < k:
            return "FAILING", "1:FAILING", reasons
        if conflict:
            return "REQUIRES_REVIEW", "2:REQUIRES_REVIEW", reasons
        return "NOT_EVALUATED", "3:NOT_EVALUATED", reasons
    if mode == "PRIMARY_PLUS_CORROBORATION":
        prim = [t for t in req if t["primary"]]
        if len(prim) != 1:  # "Named primary test": never an implicit choice of the first required test
            raise AssuranceConfigurationError("CONTROL_TEST_POLICY_INVALID",
                                              "PRIMARY_PLUS_CORROBORATION needs exactly one named primary required test")
        if any(t["status"] == "FAIL" for t in prim):
            return "FAILING", "1:FAILING", reasons
        req = prim + [t for t in req if t not in prim]
    # ALL_REQUIRED (and corroboration remainder)
    if any(t["status"] == "FAIL" for t in req):
        return "FAILING", "1:FAILING", reasons
    if any(t["status"] == "CONFLICT" for t in req):
        return "REQUIRES_REVIEW", "2:REQUIRES_REVIEW", reasons
    if any(t["status"] in ("UNKNOWN", None) for t in req):
        return "NOT_EVALUATED", "3:NOT_EVALUATED", reasons
    if degraded:
        return "DEGRADED", "4:DEGRADED", sorted(set(reasons + ["DEGRADATION_RULE"]))
    return "OPERATING", "5:OPERATING", []


# ------------------------------------------------------------------ expression evaluation (pure four-valued)
def combine_all(vals):
    if UNSAT in vals: return UNSAT
    if REV in vals: return REV
    if UNK in vals: return UNK
    return SAT


def combine_any(vals):
    if SAT in vals: return SAT
    if REV in vals: return REV
    if UNK in vals: return UNK
    return UNSAT


def combine_k(vals, k):
    s, r, u = vals.count(SAT), vals.count(REV), vals.count(UNK)
    if s >= k: return SAT
    if s + r + u < k: return UNSAT
    if r > 0: return REV
    return UNK


def eval_expression(node: dict, leaf_fn, comp_fn, occ_fn) -> dict:
    nt = node["node_type"]
    base = {"node_id": node.get("node_id"), "node_type": nt}
    if nt == "CONTROL":
        # An exact mapping (STA §07 "exact ControlImplementation") is passed through; a selector leaf keeps the
        # one-argument call, so selector traces and digests are unchanged.
        impl = node.get("control_implementation_id")
        v, info = leaf_fn(node["control_key"], impl) if impl is not None else leaf_fn(node["control_key"])
        base.update(result=v, control_key=node["control_key"], **info)
        return base
    if nt == "OCCURRENCES":
        v, info = occ_fn()
        base.update(result=v, **info)
        return base
    if nt == "OPTIONAL_EVIDENCE":
        base.update(result="NOT_BINDING", note=node.get("note"))
        return base
    if nt == "COMPENSATION":
        p = eval_expression(node["primary"], leaf_fn, comp_fn, occ_fn)
        valid, cinfo = comp_fn(node.get("compensation_id"))
        if p["result"] == SAT:
            c = {"node_id": node["compensating"].get("node_id"), "node_type": node["compensating"]["node_type"],
                 "result": "NOT_EVALUATED", "short_circuit_reason": "Primary satisfied; compensation not needed."}
            res = SAT
        else:
            c = eval_expression(node["compensating"], leaf_fn, comp_fn, occ_fn)
            if valid:
                res = combine_any([p["result"], c["result"]])
            elif cinfo.get("reason") == "COMPENSATION_UNRESOLVABLE":
                c["compensation_invalid"] = cinfo
                res = combine_any([p["result"], REV])  # cannot reconstruct the approved branch -> governed review
            else:
                # expired / out-of-scope / unapproved: the alternative path is absent; the primary result stands
                c["compensation_invalid"] = cinfo
                res = p["result"]
            if res == SAT:
                base["satisfied_via_compensation"] = True
        base.update(result=res, children=[p, c], compensation=cinfo)
        return base
    if nt not in ("ALL", "ANY", "K_OF_N"):
        raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID", f"unsupported node type {nt!r}",
                                          node_id=node.get("node_id"))
    kids = node.get("children")
    if not isinstance(kids, list):
        raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID", f"{nt} node has no children list",
                                          node_id=node.get("node_id"))
    if nt == "K_OF_N" and _repeated_peers(kids):  # before any child is evaluated: no leaf state from an invalid node
        raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID", _repeated_peers_message(kids),
                                          node_id=node.get("node_id"))
    traces = [eval_expression(k, leaf_fn, comp_fn, occ_fn) for k in kids]
    vals = [t["result"] for t in traces if t["result"] != "NOT_BINDING"]
    if not vals:  # an empty ALL/ANY/K_OF_N proves nothing; never vacuous truth (STA §09, §16)
        raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID", f"{nt} node has no binding children",
                                          node_id=node.get("node_id"))
    if nt == "ALL":
        res = combine_all(vals)
    elif nt == "ANY":
        res = combine_any(vals)
    else:
        k = node.get("k")
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= len(vals):
            raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID",
                                              f"K_OF_N k {k!r} outside 1..{len(vals)} binding children",
                                              node_id=node.get("node_id"))
        res = combine_k(vals, k)
        base["k"] = k
    base.update(result=res, children=traces)
    return base


# ------------------------------------------------------------------ period roll-up
def _leaf_subject_ids(db, tenant_id, subject: Subject) -> list[str]:
    """The subjects whose control implementations a selector CONTROL leaf of ``subject``'s obligation may evaluate, in
    preference order: the subject itself, then its legal entity's LEGAL_ENTITY subject."""
    subj_ids = [subject.subject_id]
    if subject.entity_id:
        ent = db.execute(select(Subject).where(Subject.tenant_id == tenant_id, Subject.entity_id == subject.entity_id,
                                               Subject.subject_type == "LEGAL_ENTITY")
                         .order_by(Subject.subject_id)).scalars().first()
        if ent:
            subj_ids.append(ent.subject_id)
    return subj_ids


_READ_HERE = object()  # _resolve_impl's definition when the caller did not pass one: read by key


def _resolve_impl(db, tenant_id, control_key, subject: Subject, a, b, cutoff, *, definition=_READ_HERE,
                  scope: list[str] | None = None):
    """The implementation a selector CONTROL leaf of ``control_key`` resolves to for ``subject``: of the implementations
    recorded by ``cutoff`` and held by _leaf_subject_ids(subject), in that preference order, the first valid in [a, b),
    else the first; None if there is none. A caller resolving several keys for one subject may pass what is otherwise
    read here for each key: ``definition``, the key's ControlDefinition or None if it has none (keys are unique), and
    ``scope``, _leaf_subject_ids(subject). The selection is the same either way."""
    if definition is _READ_HERE:
        definition = db.execute(select(ControlDefinition).where(ControlDefinition.key == control_key)).scalars().first()
    cd = definition
    if not cd:
        return None
    if scope is None:
        subj_ids = _leaf_subject_ids(db, tenant_id, subject)
    else:
        subj_ids = list(scope)
    impls = db.execute(select(ControlImplementation).where(ControlImplementation.tenant_id == tenant_id,
                                                           ControlImplementation.control_definition_id == cd.control_definition_id,
                                                           ControlImplementation.subject_id.in_(subj_ids),
                                                           ControlImplementation.record_seq <= cutoff)
                       .order_by(ControlImplementation.record_seq, ControlImplementation.control_implementation_id)).scalars().all()
    impls.sort(key=lambda i: subj_ids.index(i.subject_id))
    for i in impls:
        if _overlap(i.valid_from, i.valid_to, a, b):
            return i
    return impls[0] if impls else None


def _control_keys(node) -> set[str]:
    out = set()
    if node.get("node_type") == "CONTROL":
        out.add(node["control_key"])
    for k in ("children",):
        for c in node.get(k, []) or []:
            out |= _control_keys(c)
    for k in ("primary", "compensating"):
        if node.get(k):
            out |= _control_keys(node[k])
    return out


def _comp_ids(node) -> set[str]:
    out = set()
    if node.get("node_type") == "COMPENSATION" and node.get("compensation_id"):
        out.add(node["compensation_id"])
    for c in node.get("children", []) or []:
        out |= _comp_ids(c)
    for k in ("primary", "compensating"):
        if node.get(k):
            out |= _comp_ids(node[k])
    return out


def _exact_impl_ids(node) -> set[str]:
    """The control implementations CONTROL leaves bind exactly (control_implementation_id; engines/satisfaction.py)."""
    out = set()
    if not isinstance(node, dict):
        return out
    if node.get("node_type") == "CONTROL" and isinstance(node.get("control_implementation_id"), str):
        out.add(node["control_implementation_id"])
    for c in node.get("children", []) or []:
        out |= _exact_impl_ids(c)
    for k in ("primary", "compensating"):
        out |= _exact_impl_ids(node.get(k))
    return out


def _leaf_implementation_candidates(db, tenant_id, subject: Subject, exprs, cutoff) -> set[str]:
    """Every control implementation a CONTROL leaf of this obligation can evaluate at ``cutoff``: for a selector leaf,
    an implementation of its control key held by the subject or its legal entity (_resolve_impl's candidates); for an
    exact leaf, the implementation it names. An exception targeting any other implementation of the same control
    (another subject's) is outside this obligation's scope (GLS §07 APPROVED "active for its exact scope"; STA §19
    ExceptionTreatmentRef "Exact exception revision(s) applicable to period/segment")."""
    keys = set().union(*(_control_keys(e.ast) for e in exprs)) if exprs else set()
    out = set().union(*(_exact_impl_ids(e.ast) for e in exprs)) if exprs else set()
    if keys:
        out |= set(db.execute(select(ControlImplementation.control_implementation_id).join(
            ControlDefinition, ControlDefinition.control_definition_id == ControlImplementation.control_definition_id)
            .where(ControlImplementation.tenant_id == tenant_id, ControlDefinition.key.in_(sorted(keys)),
                   ControlImplementation.subject_id.in_(_leaf_subject_ids(db, tenant_id, subject)),
                   ControlImplementation.record_seq <= cutoff)).scalars())
    return out


def applicable_ranges(history: list[ObligationInstance], cutoff: int) -> tuple[list, list[ObligationInstance]]:
    """When an obligation applied, as known at ``cutoff``: ([from, to) ranges, the revisions they come from).

    ``history``: every revision of the lineage recorded by the cutoff, in record order. A closure ends the duty; it does
    not say that the duty never was (DOM §6.3 CLOSED "Duty ended and no future occurrence remains; history retained";
    TIM-REQ-009 "Prospective supersession MUST be distinguished from correction and MUST NOT imply prior error";
    STA-REQ-015). So the obligation applied over the range of
      * each current ADOPTED or CLOSED revision, and
      * each CLOSED revision that a re-adoption followed, which is no longer current but was not corrected: the next
        revision starts at or after its end. Where the next one reaches back into it, that one replaced it.
    A CLOSED revision without an end states no range: none is assumed."""
    def current(r) -> bool:
        return r.record_to_seq is None or r.record_to_seq > cutoff
    used = []
    for i, r in enumerate(history):
        if r.lifecycle not in ("ADOPTED", "CLOSED") or (r.lifecycle == "CLOSED" and r.valid_to is None):
            continue
        after = next((n for n in history[i + 1:] if n.record_from_seq == r.record_to_seq), None)
        if current(r) or (r.lifecycle == "CLOSED" and after is not None
                          and ensure_utc(after.valid_from) >= ensure_utc(r.valid_to)):
            used.append(r)
    return [(ensure_utc(r.valid_from), ensure_utc(r.valid_to)) for r in used], used


def compute_snapshot(db: Session, *, tenant_id: str, obligation_lineage_id: str, period_from: datetime,
                     period_to: datetime, record_cutoff_seq: int | None, perspective: str, actor_id: str,
                     persist: bool = True, evaluated_at: datetime | None = None, engine: str | None = None) -> dict:
    """``evaluated_at``: the instant that decides whether an unfulfilled occurrence's due time has passed (MISSED) or
    not yet (PENDING). A reproduction passes the stored snapshot's ``created_at``, which a persisted snapshot sets to
    exactly this instant, so rebuilding it later gives the same result. Without it the request instant is used
    (``evaluation_instant_source`` REQUEST_TIME; a persisted snapshot stores it as created_at). No other wall-clock time
    is read.

    ``engine``: the roll-up engine whose rules apply, for a reproduction only; None: the one that is running. An earlier
    one (codes.EARLIER_ROLLUP_ENGINES) stores nothing."""
    from ..platform import current_watermark
    engine = engine or codes.ROLLUP_ENGINE_VERSION
    if engine != codes.ROLLUP_ENGINE_VERSION and (persist or engine not in codes.EARLIER_ROLLUP_ENGINES):
        raise ValueError("an earlier roll-up engine only reproduces")
    by_applicability = engine != codes.ROLLUP_1_0  # since 1.1: when it applied, and evidence coverage as a boundary
    by_proof = engine not in (codes.ROLLUP_1_0, codes.ROLLUP_1_1)  # since 1.2: the evidence of an occurrence is checked
    now = ensure_utc(evaluated_at) if evaluated_at is not None else datetime.now(timezone.utc)
    period_from, period_to = ensure_utc(period_from), ensure_utc(period_to)
    if period_to <= period_from:
        raise HTTPException(422, "Assurance period must be a non-empty half-open interval")
    cutoff = record_cutoff_seq if record_cutoff_seq is not None else current_watermark(db)["record_seq"]
    history = db.execute(select(ObligationInstance).where(ObligationInstance.tenant_id == tenant_id,
                                                          ObligationInstance.lineage_id == obligation_lineage_id,
                                                          ObligationInstance.record_from_seq <= cutoff)
                         .order_by(ObligationInstance.record_from_seq, ObligationInstance.revision_id)).scalars().all()
    revs = [r for r in history if r.record_to_seq is None or r.record_to_seq > cutoff]
    if not revs:
        raise HTTPException(404, "Obligation not known at this record cutoff")
    obl = revs[-1]  # the most recently recorded revision known at the cutoff
    subject = db.get(Subject, obl.subject_id)
    odef = db.get(ObligationDefinition, obl.obligation_definition_id)
    exprs = db.execute(select(SatisfactionExpressionVersion).where(
        SatisfactionExpressionVersion.tenant_id == tenant_id,
        SatisfactionExpressionVersion.obligation_lineage_id == obligation_lineage_id,
        SatisfactionExpressionVersion.record_seq <= cutoff)
        .order_by(SatisfactionExpressionVersion.record_seq, SatisfactionExpressionVersion.expression_version_id)).scalars().all()
    if not exprs:
        raise HTTPException(409, "No SatisfactionExpressionVersion for obligation (configuration error)")
    checked: set[str] = set()

    def in_force(a, b):
        """The SatisfactionExpressionVersion in force for [a, b): the highest version whose valid period covers the
        segment, among versions recorded by the cutoff. No fallback to a version that was not in force (audit F-09;
        STA-REQ-021, TIM-REQ-015): an applicable segment without one is a configuration error, not a state. The chosen
        version is validated once (STA §16)."""
        e = next((e for e in sorted(exprs, key=lambda e: -e.version)
                  if ensure_utc(e.valid_from) <= a and (e.valid_to is None or ensure_utc(e.valid_to) >= b)), None)
        if e is None:
            raise AssuranceConfigurationError(
                "NO_EXPRESSION_IN_FORCE", "No SatisfactionExpressionVersion is in force for an applicable segment",
                obligation_lineage_id=obligation_lineage_id, segment=[a.isoformat(), b.isoformat()],
                record_cutoff_seq=cutoff)
        if e.expression_version_id not in checked:
            from .satisfaction import hash_intact
            if not hash_intact(e):  # substituted in place after release: never evaluated as the released version
                raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_HASH_MISMATCH",
                                                  "the stored expression no longer matches its recorded hash",
                                                  expression_version_id=e.expression_version_id, version=e.version)
            problems = expression_problems(e.ast) or repeated_peer_problems(e.ast)
            if problems:
                raise AssuranceConfigurationError("SATISFACTION_EXPRESSION_INVALID", "; ".join(problems[:5]),
                                                  expression_version_id=e.expression_version_id, version=e.version)
            # A CONTROL leaf must name a catalogue control definition (STA §07 "control selector resolved before
            # evaluation"; the authoring rule UNKNOWN_CONTROL_DEFINITION). One that names none can never be resolved:
            # a configuration error (STA §18), never a NOT_EVALUATED leaf standing in for it, as an exact binding
            # that no longer holds already is (CONTROL_MAPPING_INVALID below).
            keys = _control_keys(e.ast)
            known = set(db.execute(select(ControlDefinition.key).where(ControlDefinition.key.in_(sorted(keys) or ["-"])))
                        .scalars())
            unknown = sorted(keys - known)
            if unknown:
                raise AssuranceConfigurationError("CONTROL_MAPPING_INVALID",
                                                  f"{unknown} is not a catalogue control definition",
                                                  expression_version_id=e.expression_version_id, version=e.version)
            checked.add(e.expression_version_id)
        return e
    if by_applicability:
        active_ranges, used = applicable_ranges(history, cutoff)
        revs = [r for r in history if r in revs or r in used]  # what this snapshot rests on, in record order
    else:
        active_ranges = [(ensure_utc(r.valid_from), ensure_utc(r.valid_to)) for r in revs if r.lifecycle == "ADOPTED"]

    # ---- boundary collection (ZA-TIM-001 §9)
    bounds = {period_from, period_to}
    def add(*dts):
        for d in dts:
            d = ensure_utc(d)
            if d and period_from < d < period_to:
                bounds.add(d)
    for r in revs:
        add(r.valid_from, r.valid_to)
    for e in exprs:
        add(e.valid_from, e.valid_to)
    keys_all = set()
    for e in exprs:
        keys_all |= _control_keys(e.ast)
    # Boundary candidates are the dependencies known at the cutoff only (TIM §11 "Correction join: Historical
    # AS_KNOWN_THEN excludes revisions first recorded after K"; TIM-REQ-015). An implementation, policy or evidence
    # record first recorded later must not re-segment an earlier perspective (STA-REQ-019).
    for key in keys_all:
        cd = db.execute(select(ControlDefinition).where(ControlDefinition.key == key)).scalars().first()
        if not cd:
            continue
        for ci in db.execute(select(ControlImplementation).where(ControlImplementation.tenant_id == tenant_id,
                                                                 ControlImplementation.control_definition_id == cd.control_definition_id,
                                                                 ControlImplementation.record_seq <= cutoff)).scalars():
            add(ci.valid_from, ci.valid_to)
            for pol in db.execute(select(ControlTestPolicy).where(ControlTestPolicy.tenant_id == tenant_id,
                                                                  ControlTestPolicy.control_implementation_id == ci.control_implementation_id,
                                                                  ControlTestPolicy.record_seq <= cutoff)).scalars():
                for td in db.execute(select(TestDefinition).where(TestDefinition.tenant_id == tenant_id,
                                                                  TestDefinition.policy_version_id == pol.policy_version_id)).scalars():
                    for run in db.execute(select(TestRun).where(TestRun.tenant_id == tenant_id,
                                                                TestRun.test_definition_id == td.test_definition_id,
                                                                TestRun.record_seq <= cutoff)).scalars():
                        add(run.window_from, run.window_to)
                        for eid in run.evidence_ids:
                            art = db.get(EvidenceArtifact, eid)
                            if art and art.tenant_id == tenant_id and art.record_seq <= cutoff:
                                add(art.valid_until)
                                if by_applicability:  # TIM §09: "Evidence coverage start/end" is a boundary too
                                    add(art.coverage_from, art.coverage_to)
    comps = db.execute(select(Compensation).where(Compensation.tenant_id == tenant_id,
                                                  Compensation.obligation_lineage_id == obligation_lineage_id,
                                                  Compensation.record_seq <= cutoff)
                       .order_by(Compensation.record_seq, Compensation.compensation_id)).scalars().all()
    for c in comps:
        add(c.valid_from, c.valid_to)
    comp_status = _compensation_status_at(db, tenant_id, comps, cutoff)
    # Exceptions within this obligation's scope (GLS §07 APPROVED "active for its exact scope and time interval"): those
    # targeting the obligation itself or a control implementation one of its CONTROL leaves can evaluate. Another
    # subject's implementation of the same control is not this obligation's: its exception is never a candidate here,
    # neither as a treatment, a dependency, a segment boundary nor a history problem (STA-REQ-021, STA §19).
    leaf_impls = sorted(_leaf_implementation_candidates(db, tenant_id, subject, exprs, cutoff)) or ["-"]
    exceptions = db.execute(select(ExceptionRecord).where(ExceptionRecord.tenant_id == tenant_id,
                                                          ExceptionRecord.record_seq <= cutoff,
                                                          or_(ExceptionRecord.target_id == obligation_lineage_id,
                                                              ExceptionRecord.target_id.in_(leaf_impls)))
                            .order_by(ExceptionRecord.record_seq, ExceptionRecord.exception_id)).scalars().all()
    for x in exceptions:
        add(x.valid_from, x.valid_to)
    exc_hist = exception_states_at(db, tenant_id, exceptions, cutoff)
    occs = db.execute(select(ObligationOccurrence).where(ObligationOccurrence.tenant_id == tenant_id,
                                                         ObligationOccurrence.obligation_lineage_id == obligation_lineage_id,
                                                         ObligationOccurrence.record_seq <= cutoff)
                      .order_by(ObligationOccurrence.record_seq, ObligationOccurrence.occurrence_id)).scalars().all()
    for o in occs:
        add(o.due_at)
    occ_hist = occurrence_states_at(db, tenant_id, occs, cutoff)
    pts = sorted(bounds)
    raw = list(zip(pts[:-1], pts[1:]))

    deps = {"obligation_revisions": sorted(r.revision_id for r in revs), "expression_versions": sorted(e.expression_version_id for e in exprs),
            "control_implementations": set(), "control_evaluation_digests": set(), "test_runs": set(), "evidence": set(),
            "compensations": sorted(c.compensation_id for c in comps), "exceptions": sorted(x.exception_id for x in exceptions),
            "occurrences": sorted(o.occurrence_id for o in occs)}
    segments, excluded = [], []
    known, standing = _EvidenceKnowledge(db, tenant_id, cutoff), {}  # occurrence -> what its evidence proves
    for a, b in raw:
        if not any(f <= a and (t is None or t >= b) for f, t in active_ranges):
            excluded.append({"segment_range": [a, b], "reason": "OBLIGATION_NOT_APPLICABLE"})
            continue
        expr = in_force(a, b)
        leaves, unproven = [], []

        def leaf_fn(key, impl_id=None, a=a, b=b, leaves=leaves):
            exact = {}
            if impl_id is not None:  # exact control mapping (engines/satisfaction.py): never re-resolved by selector
                from .satisfaction import binding_problem
                problem = binding_problem(db, tenant_id, subject, key, impl_id) if isinstance(impl_id, str) else \
                    "control_implementation_id must be a string"
                if problem:  # stored mapping no longer valid: a configuration error, never a leaf state (STA §16)
                    raise AssuranceConfigurationError("CONTROL_MAPPING_INVALID", problem, control_key=key,
                                                      expression_version_id=expr.expression_version_id)
                exact = {"binding": "EXACT"}
                ci = db.get(ControlImplementation, impl_id)
                if ci.record_seq > cutoff:  # not yet known at this record cutoff
                    ci = None
            else:
                ci = _resolve_impl(db, tenant_id, key, subject, a, b, cutoff)
            if ci is None:
                info = {"control_state": "NOT_EVALUATED", "reason_codes": ["CONTROL_NOT_IMPLEMENTED"], **exact}
                leaves.append({"control_key": key, **info})
                return UNK, info
            ce = evaluate_control(db, ci, a, b, cutoff, persist=persist,
                                  evaluator=codes.EARLIER_ROLLUP_ENGINES.get(engine))
            deps["control_implementations"].add(ci.control_implementation_id)
            # Where the implementation is not in force for the segment (or has no test policy at the cutoff),
            # evaluate_control derives no state: NOT_EVALUATED, no stored evaluation, no digest. The leaf is then
            # UNKNOWN, as for a segment with no implementation at all, with no digest to pin (this used to KeyError).
            if ce.get("dependency_digest") is not None:
                deps["control_evaluation_digests"].add(ce["dependency_digest"])
            for t in ce["tests"]:
                deps["test_runs"] |= {r["test_run_id"] for r in t["runs"]}
                deps["evidence"] |= {e["evidence_id"] for e in t["evidence"]}
            info = {"control_implementation_id": ci.control_implementation_id, "control_state": ce["state"],
                    "reason_codes": ce["reason_codes"], "control_evaluation_id": ce.get("evaluation_id"),
                    "precedence_rule": ce["precedence_rule"], **exact}
            leaves.append({"control_key": key, **info})
            return LEAF_MAP[ce["state"]], info

        def comp_fn(cid, a=a, b=b):
            c = next((c for c in comps if c.compensation_id == cid), None)
            if c is None:
                return False, {"compensation_id": cid, "valid": False, "reason": "COMPENSATION_UNRESOLVABLE"}
            status, source = comp_status[cid]
            ok = status == "APPROVED" and ensure_utc(c.valid_from) <= a and (c.valid_to is None or ensure_utc(c.valid_to) >= b)
            return ok, {"compensation_id": cid, "valid": ok, "status": status, "status_source": source,
                        "reason": None if ok else "COMPENSATION_EXPIRED", "rationale": c.equivalence_rationale}

        def occ_fn(a=a, b=b, unproven=unproven):
            due = [o for o in occs if ensure_utc(o.due_at) <= b and ensure_utc(o.due_at) > period_from and ensure_utc(o.window_from) < b]
            if not due:
                return SAT, {"occurrences": [], "note": "No occurrence due in segment"}
            vals, info = [], []
            for o in due:
                h = occ_hist[o.occurrence_id]  # as known at the cutoff, never today's projection
                fulfilled_at = h["fulfilled_at"]
                on_time = fulfilled_at is not None and ensure_utc(fulfilled_at) <= ensure_utc(o.due_at)
                if by_proof and on_time and ensure_utc(fulfilled_at) > now:
                    on_time = False  # an act dated after this evaluation is not done yet, whoever recorded it
                proof, why, rows = "OK", [], []
                if by_proof and on_time and h["evidence_ids"]:
                    # STA §13 "completed within window with required evidence: PROVEN". Its evidence is held to what a
                    # test's is, and has to be valid when the act was done. An act whose evidence proves nothing is
                    # "evidence incomplete", NOT_PROVEN: whether it was done is not known, so it was not missed.
                    if o.occurrence_id not in standing:
                        standing[o.occurrence_id] = evidence_standing(
                            db, h["evidence_ids"], tenant_id=tenant_id, entity_id=obl.entity_id,
                            at=ensure_utc(fulfilled_at), cutoff_seq=cutoff, known=known)
                    proof, why, rows, _ = standing[o.occurrence_id]
                    deps["evidence"] |= {x["evidence_id"] for x in rows}
                if h["problem"]:
                    # Unresolved history prevents a deterministic result: REQUIRES_REVIEW (ZA-TIM-001 §9), never a
                    # substitute read of the current row.
                    v, r = REV, h["problem"]
                elif h["disputed"]:
                    v, r = REV, "SOURCE_CONFLICT"
                elif proof == "CONFLICT":
                    v, r = REV, "SOURCE_CONFLICT" if "SOURCE_CONFLICT" in why else EVIDENCE_HISTORY_UNRESOLVED
                elif proof != "OK":
                    v, r = UNK, why[0]
                elif on_time and h["evidence_ids"]:
                    v, r = SAT, None
                elif ensure_utc(o.due_at) <= min(b, now) and not on_time:
                    v, r = UNSAT, "OCCURRENCE_MISSED"
                else:
                    v, r = UNK, "OCCURRENCE_PENDING"
                vals.append(v)
                info.append({"occurrence_id": o.occurrence_id, "due_at": o.due_at, "result": v, "reason": r})
                if by_proof:
                    info[-1] |= {"reason_codes": why or ([r] if r else []), "evidence": rows}
                    if v != SAT:
                        unproven.append(info[-1])
            return combine_all(vals), {"occurrences": info}

        trace = eval_expression(expr.ast, leaf_fn, comp_fn, occ_fn)
        state = SEGMENT_STATE[trace["result"]]
        # A segment's treatments (STA §11 "Exact exception version, reported separately"): approved exceptions on the
        # obligation, or on a control implementation this segment evaluated (its leaves), overlapping the segment.
        seg_impls = {l["control_implementation_id"] for l in leaves if l.get("control_implementation_id")}
        treat = [{"exception_id": x.exception_id, "state": "APPROVED", "target_type": x.target_type, "valid": [x.valid_from, x.valid_to]}
                 for x in exceptions
                 if (x.target_id == obligation_lineage_id or x.target_id in seg_impls)
                 and exc_hist[x.exception_id]["state"] == "APPROVED" and _overlap(x.valid_from, x.valid_to, a, b)]
        reasons = sorted({r for l in (*leaves, *unproven) for r in l.get("reason_codes", [])})
        segments.append({"_unproven": tuple((x["occurrence_id"], x["result"], *x["reason_codes"]) for x in unproven),
                         "segment_range": [a, b], "expression_version_id": expr.expression_version_id,
                         "expression_result": trace["result"], "assurance_state": state, "leaf_evaluations": leaves,
                         "expression_trace": trace, "exception_treatments": treat, "reason_codes": reasons,
                         "dependency_digest": digest({"leaves": [{k: v for k, v in l.items() if k != "control_evaluation_id"} for l in leaves], "expr": expr.expression_version_id, "range": [a, b]})})
    if not segments:
        raise HTTPException(409, {"error": "NO_ACTIVE_ASSURANCE", "message": "Obligation not applicable for the entire requested period",
                                  "excluded": _jsonable(excluded)})
    states = {s["assurance_state"] for s in segments}
    period_state = next(s for s in PERIOD_ORDER if s in states)
    coalesced = _coalesce(segments)
    # The exceptions this snapshot depends on and reports (STA-REQ-021 exact dependencies; STA §19
    # ExceptionTreatmentRef "Exact exception revision(s) applicable to period/segment"): those on the obligation, or on
    # a control implementation one of its segments evaluated. An exception on an implementation the obligation could
    # evaluate but did not (e.g. its legal entity's, where the subject's own implementation was used) is not one.
    evaluated_impls = deps["control_implementations"]
    exceptions = [x for x in exceptions if x.target_id == obligation_lineage_id or x.target_id in evaluated_impls]
    exc_hist = {x.exception_id: exc_hist[x.exception_id] for x in exceptions}
    deps["exceptions"] = sorted(x.exception_id for x in exceptions)
    deps_json = _jsonable({k: sorted(v) if isinstance(v, set) else v for k, v in deps.items()})
    dep_digest = digest(deps_json)
    period_reasons = sorted({r for s in segments for r in s["reason_codes"]})
    treatments = []
    for x in exceptions:
        if _overlap(x.valid_from, x.valid_to, period_from, period_to):
            h = exc_hist[x.exception_id]
            t = {"exception_id": x.exception_id, "state": h["state"], "valid": [x.valid_from, x.valid_to],
                 "note": f"{period_state} + {h['state'] or 'UNRESOLVED'} EXCEPTION — underlying state unchanged"}
            if h["problem"]:
                t["history_problem"] = h["problem"]
            treatments.append(t)
    # Where each exception's and occurrence's historical state came from (TIM-REQ-015), and every gap in that history.
    historical_state = {
        "exceptions": [{"exception_id": k, **{f: v[f] for f in ("state", "source", "problem", "event_ids")}}
                       for k, v in exc_hist.items()],
        "occurrences": [{"occurrence_id": k, **{f: v[f] for f in ("fulfilled_at", "evidence_ids", "disputed", "source",
                                                                   "problem", "event_ids")}}
                        for k, v in occ_hist.items()]}
    history_problems = sorted({v["problem"] for v in (*exc_hist.values(), *occ_hist.values()) if v["problem"]})
    period_reasons = sorted(set(period_reasons) | set(history_problems))
    result = {"tenant_id": tenant_id, "entity_id": obl.entity_id, "obligation_lineage_id": obligation_lineage_id,
              "obligation_revision_id": obl.revision_id, "obligation_definition": odef.key,
              "subject": {"subject_id": subject.subject_id, "display_name": subject.display_name, "type": subject.subject_type},
              "period": [period_from, period_to], "record_cutoff_seq": cutoff, "perspective": perspective, "state": period_state,
              "segment_count": len(segments), "segments": _jsonable(coalesced), "excluded_segments": _jsonable(excluded),
              "dependency_manifest": deps_json, "dependency_digest": dep_digest, "reason_codes": period_reasons,
              "exception_treatments": _jsonable(treatments), "rollup_engine_version": engine,
              "precedence_explanation": _explain(period_state, segments),
              "legal_date_policy": "Assurance periods are UTC instants; legal dates convert at UTC start-of-day (explicit policy).",
              "evaluation_instant_source": "SNAPSHOT_CREATED_AT" if evaluated_at is not None else "REQUEST_TIME",
              "historical_state": _jsonable(historical_state), "history_problems": history_problems}
    if evaluated_at is not None:
        # Echoed only when the caller fixed it (a reproduction): identical inputs keep byte-identical output
        # (tests/test_snapshot_determinism.py). A persisted snapshot returns the same instant as its created_at.
        result["evaluation_instant"] = now
    if not persist:
        return result
    if period_state in OBLIGATION_ISSUE_RULES:
        # This snapshot will create or find its obligation-level issue (_issue_hooks). Take the organisation's
        # issue-raising lock before the record sequence, as raise_control_issue does and as issue closure and
        # cancellation do (one lock order: issue-raising lock -> issue row -> record-sequence row). Without it the
        # snapshot could find an issue that a concurrent closure is about to end, and its new condition would then be
        # covered by no active issue (STA §17). The snapshot's content is not affected.
        from .governance import lock_issue_raising
        lock_issue_raising(db, tenant_id)
    seq = next_record_seq(db)
    snap = AssuranceSnapshot(tenant_id=tenant_id, entity_id=obl.entity_id, obligation_lineage_id=obligation_lineage_id,
                             obligation_revision_id=obl.revision_id, period_from=period_from, period_to=period_to,
                             record_cutoff_seq=cutoff, perspective=perspective, expression_version_id=segments[-1]["expression_version_id"],
                             rollup_engine_version=engine, state=period_state,
                             segments=result["segments"], dependency_manifest=deps_json, dependency_digest=dep_digest,
                             snapshot_hash=_snapshot_hash(period_state, result["segments"], dep_digest, period_from,
                                                          period_to, cutoff),
                             exception_treatments=result["exception_treatments"], reason_codes=period_reasons, created_by=actor_id,
                             created_at=now)  # the evaluation instant, stored so /reproduce rebuilds with the same one
    db.add(snap)
    db.flush()
    # ZA-EVT-001 §17 assurance.state_changed: "New comparable snapshot changes assurance state", of one assurance_period.
    # Comparable: the newest earlier snapshot of the same period that also states what Assure knows now. A look-back at an
    # earlier record changes no state, and another period's state is not this one's earlier state (STA-REQ-030).
    prior = db.execute(select(AssuranceSnapshot).where(
        AssuranceSnapshot.tenant_id == tenant_id, AssuranceSnapshot.obligation_lineage_id == obligation_lineage_id,
        AssuranceSnapshot.period_from == period_from, AssuranceSnapshot.period_to == period_to,
        AssuranceSnapshot.lifecycle == "FROZEN", AssuranceSnapshot.perspective.in_(CURRENT_PERSPECTIVES),
        AssuranceSnapshot.snapshot_id != snap.snapshot_id)
        .order_by(AssuranceSnapshot.record_cutoff_seq.desc(), AssuranceSnapshot.created_at.desc(),
                  AssuranceSnapshot.snapshot_id.desc())).scalars().first() if perspective in CURRENT_PERSPECTIVES else None
    created = emit(db, event_type="assurance.snapshot_created", aggregate_type="AssuranceSnapshot",
                   aggregate_id=snap.snapshot_id, tenant_id=tenant_id, entity_id=obl.entity_id, record_seq=seq,
                   payload={"obligation_lineage_id": obligation_lineage_id, "state": period_state,
                            "period": [period_from, period_to], "record_cutoff_seq": cutoff, "dependency_digest": dep_digest})
    with caused_by(db, created.event_id):
        if prior and prior.state != period_state:
            emit(db, event_type="assurance.state_changed", aggregate_type="AssuranceSnapshot",  # ZA-EVT-001 §30
                 aggregate_id=snap.snapshot_id, tenant_id=tenant_id, entity_id=obl.entity_id,
                 payload={"obligation_lineage_id": obligation_lineage_id, "period": [period_from, period_to],
                          "prior_snapshot_id": prior.snapshot_id, "new_snapshot_id": snap.snapshot_id,
                          "prior_state": prior.state, "new_state": period_state, "rollup_engine_version": engine,
                          "reason_codes": period_reasons, "dependency_digest": dep_digest})
        _issue_hooks(db, tenant_id, snap, odef)
    result["snapshot_id"] = snap.snapshot_id
    result["snapshot_hash"] = snap.snapshot_hash
    result["created_at"] = snap.created_at
    return result


def _snapshot_hash(state: str, segments: list, dep_digest: str, period_from: datetime, period_to: datetime,
                   cutoff: int) -> str:
    return digest({"state": state, "segments": segments, "deps": dep_digest,
                   "period": [ensure_utc(period_from), ensure_utc(period_to)], "cutoff": cutoff})


# ---- whether a stored snapshot is the obligation's current assurance
# The perspectives that answer what Assure knows now about a period (ZA-TIM-001 §01). The other two, AS_KNOWN_THEN and
# CUSTOM_BITEMPORAL, answer what it knew at another moment.
CURRENT_PERSPECTIVES = ("CURRENT", "RECONSTRUCTED_NOW")


def snapshot_intact(s: AssuranceSnapshot) -> bool:
    """Whether the stored snapshot is still what was frozen (TIM §10 "snapshot_hash: Integrity proof")."""
    return s.dependency_digest == digest(s.dependency_manifest) and s.snapshot_hash == _snapshot_hash(
        s.state, s.segments, s.dependency_digest, s.period_from, s.period_to, s.record_cutoff_seq)


def not_current_because(db: Session, s: AssuranceSnapshot, actor_id: str, evaluated_at: datetime | None = None) -> str | None:
    """Why a stored snapshot is not the obligation's current assurance for its period, or None when it is: a snapshot
    keeps its answer for ever, and newer knowledge supersedes it for the current view (TIM §10, STA §15
    SUPERSEDED_FOR_CURRENT_VIEW; TIM §10 stale_indicator "Derived ... MUST NOT mutate historical snapshot").

    Derived, never stored: the period is computed again from everything recorded now, and the snapshot is current when
    the answer is the same one from the same records. Its record cutoff alone says nothing, since most records are about
    something else. A computation that fails leaves the snapshot unconfirmed, so not current. Callers who act on the
    answer hold the record sequence (platform.lock_record_seq), so nothing is recorded in between. ``evaluated_at``: the
    instant to compute it at (None: now), which decides only whether an occurrence is due yet.

    It says nothing about which of an obligation's periods is the current one (engines/current_assurance.py)."""
    if s.perspective not in CURRENT_PERSPECTIVES:
        return f"it states what was known at record {s.record_cutoff_seq} ({s.perspective})"
    if s.lifecycle != "FROZEN":
        return f"it is {s.lifecycle}"
    if s.rollup_engine_version != codes.ROLLUP_ENGINE_VERSION:
        return f"it was computed by an earlier engine ({s.rollup_engine_version})"
    try:
        now = compute_snapshot(db, tenant_id=s.tenant_id, obligation_lineage_id=s.obligation_lineage_id,
                               period_from=s.period_from, period_to=s.period_to, record_cutoff_seq=None,
                               perspective=s.perspective, actor_id=actor_id, persist=False, evaluated_at=evaluated_at)
    except HTTPException:  # e.g. the obligation no longer applies in the period, or its configuration is invalid
        return "its result cannot be computed from the records as they are now"
    if now["state"] != s.state:
        return f"the obligation is {now['state']} now, not {s.state}"
    recorded = {"obligation_revision_id": s.obligation_revision_id, "reason_codes": s.reason_codes, "segments": s.segments,
                "dependency_manifest": s.dependency_manifest, "exception_treatments": s.exception_treatments}
    if any(_without_cutoff(now[k]) != _without_cutoff(v) for k, v in recorded.items()):
        return "records it rests on have changed since"
    return None


def _without_cutoff(o):
    """A snapshot part without the two values that name the record cutoff it was computed at, and so differ between any
    two cutoffs: the ID and the input digests of its control evaluations (evaluate_control). The implementations, test
    runs and evidence behind them are compared by their own IDs."""
    if isinstance(o, dict):
        return {k: _without_cutoff(v) for k, v in o.items() if k not in ("control_evaluation_id", "control_evaluation_digests")}
    return [_without_cutoff(v) for v in o] if isinstance(o, list) else o


def _compensation_status_at(db, tenant_id: str, comps, cutoff: int) -> dict:
    """Each compensation's status as known at the record cutoff (audit F-08; STA-REQ-021, TIM-REQ-006).

    The ``assurance_compensation_revision`` row is a projection whose ``status`` is updated in place (migration 0010
    allows only ``status`` and ``approved_by``); its append-only history is ``assurance_compensation_event`` (0008).
    A historical snapshot must use the status as of its cutoff, not today's: otherwise a later revocation would change
    the result of an earlier record perspective. A compensation with no recorded history at all (created before 0008,
    e.g. seeded rows) falls back to its projection status, labelled as such in the trace."""
    from ..models import CompensationEvent
    ids = [c.compensation_id for c in comps]
    events = db.execute(select(CompensationEvent).where(CompensationEvent.tenant_id == tenant_id,
                                                        CompensationEvent.compensation_id.in_(ids or ["-"]))
                        .order_by(CompensationEvent.record_seq, CompensationEvent.event_id)).scalars().all()
    out = {}
    for c in comps:
        own = [e for e in events if e.compensation_id == c.compensation_id]
        known = [e for e in own if e.record_seq <= cutoff]
        if known:
            out[c.compensation_id] = (known[-1].to_status, "EVENT_HISTORY")
        elif own:  # history exists but none of it was known at the cutoff: nothing was approved then
            out[c.compensation_id] = ("PENDING_APPROVAL", "EVENT_HISTORY")
        else:
            out[c.compensation_id] = (c.status, "PROJECTION_NO_HISTORY")
    return out


# Historical exception and occurrence state (audit F2; STA-REQ-021, TIM-REQ-006/015). The rows assurance_exception_revision
# and assurance_obligation_occurrence are current-state projections updated in place (migration 0010 allows only their
# lifecycle columns to change); what was true at a record cutoff is in their append-only event tables (0008). A snapshot
# reads the events recorded by its cutoff, never today's projection. Where that history is missing or does not prove
# itself, the gap is reported (problem code) and the projection is NOT substituted.
EXCEPTION_TRANSITIONS = {("PENDING_APPROVAL", "APPROVED"), ("PENDING_APPROVAL", "REJECTED"), ("APPROVED", "REVOKED")}
BASELINE_SOURCE = "BASELINE_0008"  # migration 0008 backfill: the state at migration time, stamped at the row's record_seq


def _same_instant(a, b) -> bool:
    return (a is None and b is None) or (a is not None and b is not None and ensure_utc(a) == ensure_utc(b))


def _ordered_unambiguously(events) -> bool:
    """One object's events must have distinct record sequences: within one sequence their order is not knowable."""
    seqs = [e.record_seq for e in events]
    return len(seqs) == len(set(seqs))


def exception_states_at(db: Session, tenant_id: str, exceptions, cutoff: int) -> dict[str, dict]:
    """Each exception's lifecycle state as known at ``cutoff``, from assurance_exception_event only.

    {exception_id: {"state", "source", "problem", "event_ids"}}: ``state`` is the to_state of the last event recorded by
    the cutoff; ``source`` is EVENT_HISTORY, or BASELINE_0008 when that event is the migration 0008 baseline (state at
    migration time, not necessarily at the row's own record sequence). ``state`` is None, with a ``problem``, when the
    history is missing (EXCEPTION_HISTORY_MISSING) or does not prove itself (EXCEPTION_HISTORY_INCONSISTENT: no event by
    the cutoff although the row was recorded by then, an ambiguous order, a broken from_state chain, a transition the
    lifecycle does not allow, identity fields that differ from the immutable row, or a projection that disagrees with a
    fully known history)."""
    from .governance import MIGRATION_BASELINE_EVENT as _BASELINE
    ids = [x.exception_id for x in exceptions]
    from ..models import ExceptionEvent
    events = db.execute(select(ExceptionEvent).where(ExceptionEvent.tenant_id == tenant_id,
                                                     ExceptionEvent.exception_id.in_(ids or ["-"]))
                        .order_by(ExceptionEvent.record_seq, ExceptionEvent.event_id)).scalars().all()
    out = {}
    for x in exceptions:
        own = [e for e in events if e.exception_id == x.exception_id]
        known = [e for e in own if e.record_seq <= cutoff]
        res = {"state": None, "source": None, "problem": None, "event_ids": [e.event_id for e in known]}
        out[x.exception_id] = res
        if not own:
            res["problem"] = "EXCEPTION_HISTORY_MISSING"
            continue
        ok = bool(known) and _ordered_unambiguously(own)
        if ok:
            first = known[0]
            ok = first.event_type in ("REQUESTED", _BASELINE) and first.from_state is None and \
                (first.event_type == _BASELINE or first.to_state == "PENDING_APPROVAL")
        for prev, e in zip(known, known[1:]):
            ok = ok and e.event_type != _BASELINE and e.from_state == prev.to_state and \
                (e.from_state, e.to_state) in EXCEPTION_TRANSITIONS and e.event_type == e.to_state
        ok = ok and all(e.target_type == x.target_type and e.target_id == x.target_id
                        and _same_instant(e.valid_from, x.valid_from) and _same_instant(e.valid_to, x.valid_to)
                        for e in known)
        if ok and len(known) == len(own) and known[-1].to_state != x.state:
            ok = False  # the whole history is known, yet the projection says otherwise
        if not ok:
            res["problem"] = "EXCEPTION_HISTORY_INCONSISTENT"
            continue
        res["state"] = known[-1].to_state
        res["source"] = BASELINE_SOURCE if known[-1].event_type == _BASELINE else "EVENT_HISTORY"
    return out


def occurrence_states_at(db: Session, tenant_id: str, occs, cutoff: int) -> dict[str, dict]:
    """Each occurrence's fulfilment and dispute as known at ``cutoff``, from assurance_obligation_occurrence_event.

    {occurrence_id: {"fulfilled_at", "evidence_ids", "disputed", "source", "problem", "event_ids"}}.
      * fulfilment and its evidence references come from the FULFILLED event recorded by the cutoff (or the 0008
        BASELINE event, labelled BASELINE_0008), never from the projection;
      * ``disputed``: the row's ``disputed`` column, immutable since insertion (0010 immutable_columns), or a DISPUTED
        event recorded by the cutoff;
      * no events at all: an occurrence that is still unfulfilled is reconstructed exactly (fulfil_occurrence always
        writes its FULFILLED event and the projection can only go from unfulfilled to fulfilled), source NO_EVENTS; a
        fulfilled one has no recorded fulfilment time, so OCCURRENCE_HISTORY_MISSING;
      * OCCURRENCE_HISTORY_INCONSISTENT: no event by the cutoff although the row was recorded by then, an ambiguous order,
        a first event other than SCHEDULED/BASELINE, more than one fulfilment, a fulfilment event without a fulfilment
        time, schedule fields that differ from the immutable row, or a projection that disagrees with a fully known
        history."""
    from .governance import MIGRATION_BASELINE_EVENT as _BASELINE
    ids = [o.occurrence_id for o in occs]
    from ..models import ObligationOccurrenceEvent as OccEvent
    events = db.execute(select(OccEvent).where(OccEvent.tenant_id == tenant_id, OccEvent.occurrence_id.in_(ids or ["-"]))
                        .order_by(OccEvent.record_seq, OccEvent.event_id)).scalars().all()
    out = {}
    for o in occs:
        own = [e for e in events if e.occurrence_id == o.occurrence_id]
        known = [e for e in own if e.record_seq <= cutoff]
        res = {"fulfilled_at": None, "evidence_ids": [], "disputed": bool(o.disputed), "source": None, "problem": None,
               "event_ids": [e.event_id for e in known]}
        out[o.occurrence_id] = res
        if not own:
            if o.fulfilled_at is None and not o.evidence_ids:
                res["source"] = "NO_EVENTS"
            else:
                res["problem"] = "OCCURRENCE_HISTORY_MISSING"
            continue
        fulfils = [e for e in own if e.event_type == "FULFILLED" or (e.event_type == _BASELINE and e.fulfilled_at)]
        ok = bool(known) and _ordered_unambiguously(own) and known[0].event_type in ("SCHEDULED", _BASELINE) \
            and len(fulfils) <= 1 and all(e.event_type != _BASELINE for e in known[1:]) \
            and all(e.fulfilled_at is not None for e in own if e.event_type == "FULFILLED") \
            and all(_same_instant(e.window_from, o.window_from) and _same_instant(e.due_at, o.due_at) for e in own)
        done = next((e for e in known if e in fulfils), None)
        if ok and len(known) == len(own):  # the whole history is known: the projection must agree with it
            ok = _same_instant(o.fulfilled_at, done.fulfilled_at if done else None) and \
                list(o.evidence_ids or []) == list((done.evidence_ids or []) if done else [])
        if not ok:
            res["problem"] = "OCCURRENCE_HISTORY_INCONSISTENT"
            continue
        res["disputed"] = res["disputed"] or any(e.event_type == "DISPUTED" for e in known)
        if done is not None:
            res["fulfilled_at"], res["evidence_ids"] = done.fulfilled_at, list(done.evidence_ids or [])
        res["source"] = BASELINE_SOURCE if known[0].event_type == _BASELINE and (done is None or done is known[0]) \
            else "EVENT_HISTORY"
    return out


COMPENSATION_TRANSITIONS = {("PENDING_APPROVAL", "APPROVED"), ("PENDING_APPROVAL", "REJECTED"), ("APPROVED", "REVOKED")}


def compensation_states_at(db: Session, tenant_id: str, comps, cutoff: int) -> dict[str, dict]:
    """Each compensation's status and approver as known at ``cutoff``, from assurance_compensation_event only, with the
    same discipline as exception_states_at. Read-only; used by historical dossier reads.

    {compensation_id: {"state", "approved_by", "source", "problem", "event_ids"}}. ``state`` is the to_status of the
    last event recorded by the cutoff; ``approved_by`` the actor of the APPROVED event recorded by then. None, with a
    problem, when the history is missing (COMPENSATION_HISTORY_MISSING) or does not prove itself
    (COMPENSATION_HISTORY_INCONSISTENT: no event by the cutoff although the row was recorded by then, an ambiguous
    order, a first event other than SUBMITTED/BASELINE, a broken from_status chain, a transition the lifecycle does not
    allow, identity fields that differ from the row, or a projection that disagrees with the full history).

    Unlike _compensation_status_at (the snapshot engine's reader, unchanged: changing its result would change snapshot
    output), a missing history is never answered with the projection's status and an unknown status is never assumed
    PENDING_APPROVAL (STA §09: a compensation "never silently inherits its prior approval")."""
    from ..models import CompensationEvent
    from .governance import MIGRATION_BASELINE_EVENT as _BASELINE
    ids = [c.compensation_id for c in comps]
    events = db.execute(select(CompensationEvent).where(CompensationEvent.tenant_id == tenant_id,
                                                        CompensationEvent.compensation_id.in_(ids or ["-"]))
                        .order_by(CompensationEvent.record_seq, CompensationEvent.event_id)).scalars().all()
    out = {}
    for c in comps:
        own = [e for e in events if e.compensation_id == c.compensation_id]
        known = [e for e in own if e.record_seq <= cutoff]
        res = {"state": None, "approved_by": None, "source": None, "problem": None,
               "event_ids": [e.event_id for e in known]}
        out[c.compensation_id] = res
        if not own:
            res["problem"] = "COMPENSATION_HISTORY_MISSING"
            continue
        first = own[0]
        ok = bool(known) and _ordered_unambiguously(own) and first.from_status is None and \
            (first.event_type == _BASELINE or (first.event_type == "SUBMITTED" and first.to_status == "PENDING_APPROVAL"))
        for prev, e in zip(own, own[1:]):
            ok = ok and e.event_type != _BASELINE and e.from_status == prev.to_status and \
                (e.from_status, e.to_status) in COMPENSATION_TRANSITIONS and e.event_type == e.to_status
        ok = ok and all(e.obligation_lineage_id == c.obligation_lineage_id
                        and e.primary_control_key == c.primary_control_key for e in own)
        ok = ok and own[-1].to_status == c.status  # the full history is recorded; the projection must agree
        if not ok:
            res["problem"] = "COMPENSATION_HISTORY_INCONSISTENT"
            continue
        res["state"] = known[-1].to_status
        res["source"] = BASELINE_SOURCE if known[-1].event_type == _BASELINE else "EVENT_HISTORY"
        approval = next((e for e in reversed(known) if e.event_type == "APPROVED"), None)
        res["approved_by"] = approval.actor_id if approval is not None else None
    return out


def _explain(state, segments) -> str:
    n = len(segments)
    cnt = sum(1 for s in segments if s["assurance_state"] == state)
    if state == "PROVEN":
        return f"PROVEN because all {n} applicable segment(s) were proven."
    return f"{state} because {cnt} of {n} segment(s) were {state} (precedence FAILING > REQUIRES_REVIEW > NOT_PROVEN > PROVEN)."


def _coalesce(segments):
    out = []
    for s in segments:
        sig = (s["assurance_state"], tuple((l["control_key"], l.get("control_state"), tuple(l.get("reason_codes", [])))
                                           for l in s["leaf_evaluations"]), s["expression_version_id"],
               tuple(t["exception_id"] for t in s["exception_treatments"]), s.pop("_unproven"))
        if out and out[-1]["_sig"] == sig and out[-1]["segment_range"][1] == s["segment_range"][0]:
            out[-1]["segment_range"] = [out[-1]["segment_range"][0], s["segment_range"][1]]
            out[-1]["coalesced_from"] += 1
            continue
        out.append({**s, "_sig": sig, "coalesced_from": 1})
    for s in out:
        s.pop("_sig")
    return out


# Obligation-level issue raised by a persisted snapshot in each state: (title, issue type, severity, priority).
OBLIGATION_ISSUE_RULES = {"FAILING": ("Obligation FAILING", "OBLIGATION_FAILING", "HIGH", "P1"),
                          "NOT_PROVEN": ("Proof gap", "PROOF_GAP", "MEDIUM", "P2"),
                          "REQUIRES_REVIEW": ("Assurance requires review", "ASSURANCE_REVIEW", "HIGH", "P1")}


def _issue_hooks(db, tenant_id, snap: AssuranceSnapshot, odef: ObligationDefinition):
    """Create the obligation-level issue for a persisted snapshot unless an active one (not CLOSED / CANCELLED) already
    covers the same condition (issue type + obligation lineage). Runs under the organisation's issue-raising lock,
    taken by compute_snapshot before the snapshot's record sequence, so the active-issue read below sees any closure
    or cancellation that committed first, and none can commit in between."""
    mapping = OBLIGATION_ISSUE_RULES
    if snap.state not in mapping:
        return
    title, itype, sev, pri = mapping[snap.state]
    key = f"{itype}:{snap.obligation_lineage_id}"
    if db.execute(select(Issue).where(Issue.tenant_id == tenant_id, Issue.dedupe_key == key,
                                      Issue.state.notin_(["CLOSED", "CANCELLED"]))).scalars().first():
        return
    iss = Issue(tenant_id=tenant_id, title=f"{title}: {odef.title}", issue_type=itype, severity=sev, priority=pri,
                source_ref_type="AssuranceSnapshot", source_ref_id=snap.snapshot_id, dedupe_key=key)
    db.add(iss)
    db.flush()
    from . import governance
    # The reason names this rule's own condition (OBLIGATION_ISSUE_RULES: "Obligation FAILING", "Proof gap", "Assurance
    # requires review") with the snapshot state. It was "Proof gap: <state>" for every rule, which described a FAILING or
    # REQUIRES_REVIEW obligation as a proof gap; a proof gap keeps exactly the reason it had.
    ev = governance.record_issue_created(db, issue=iss, actor_id="system", reason=f"{title}: {snap.state}")
    # ZA-EVT-001 §17 issue.created "created from control/assurance condition", as when a person raises the same issue
    # (governance.raise_obligation_issue).
    emit(db, event_type="issue.created", aggregate_type="Issue", aggregate_id=iss.issue_id, tenant_id=tenant_id,
         entity_id=snap.entity_id, record_seq=ev.record_seq,
         payload={"issue_id": iss.issue_id, "issue_type": itype, "obligation_lineage_id": snap.obligation_lineage_id,
                  "obligation_revision_id": snap.obligation_revision_id, "assurance_snapshot_id": snap.snapshot_id})
    if snap.state == "NOT_PROVEN":
        emit(db, event_type="assurance.proof_gap_detected", aggregate_type="AssuranceSnapshot",
             aggregate_id=snap.snapshot_id, tenant_id=tenant_id, entity_id=snap.entity_id,
             payload={"obligation_lineage_id": snap.obligation_lineage_id, "period": [snap.period_from, snap.period_to],
                      "reason_codes": list(snap.reason_codes or [])})
