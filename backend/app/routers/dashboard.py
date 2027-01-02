"""Executive exposure & readiness views (PRD §12, ZA-STA-001 §22 anti-misrepresentation rules)."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cache
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func, or_, select

from .. import events
from ..auth import INTERACTIVE_TYPES
from ..engines import control_status as cs
from ..engines import evidence as evd
from ..engines import governance
from ..engines.current_assurance import NO_SNAPSHOT, NOT_CURRENT, PERIOD_AMBIGUOUS, CurrentByLineage, current_assurance
from ..models import (ACCOUNT_ACTIVE, INVITATION_PENDING, Actor, ApplicabilityDetermination, ApplicabilityEvaluation,
                      AssuranceSnapshot, Compensation, CompensationEvent, ConnectorDefinition, ControlDefinition,
                      ControlImplementation, EvidenceArtifact, EvidenceConflict, EvidenceLedgerEvent, ExceptionRecord,
                      FactDefinition, FactRequest, Invitation, IPEAnomaly, Issue, LegalEntity, ObligationDefinition,
                      ObligationInstance, ObligationOccurrence, OutboxEvent, RiskAcceptance, Subject, TenantLedgerHead,
                      TestRun)
from ..platform import current_watermark, ensure_utc, utc_instants
from ..security import DOSSIER_READ, Ctx, Requirement, authorize, operations

router = APIRouter()


def _open_issues(t: str) -> tuple:
    return Issue.tenant_id == t, Issue.state.notin_(["CLOSED", "CANCELLED"])


def _open_fact_requests(t: str) -> tuple:
    return FactRequest.tenant_id == t, FactRequest.status.in_(["OPEN", "IN_PROGRESS"])


def _adopted_obligations(t: str) -> tuple:
    """The organisation's current obligation revisions whose lifecycle is ADOPTED: the obligations whose occurrences and
    assurance the summary counts, and the obligations register's Adopted figure (the Current Obligations tab count)."""
    return (ObligationInstance.tenant_id == t, ObligationInstance.record_to_seq.is_(None),
            ObligationInstance.lifecycle == "ADOPTED")


# What an adopted obligation is counted as: its current assurance state, or why it has none (engines/current_assurance).
ASSURANCE_STATUSES = ("PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW", NOT_CURRENT, NO_SNAPSHOT, PERIOD_AMBIGUOUS)
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
LANGUAGE_NOTE = "Assure reports evidential states against named requirement versions and periods — never an unqualified compliance claim."
DENOMINATOR_RULE = ("Counts cover ADOPTED applicable obligations for the tenant; UNCERTAIN applicability is reported "
                    "separately, never silently excluded.")


def _open_issue_counts(db, t: str) -> dict[str, int]:
    """Open issues by recorded severity (every severity recorded, not only the four named), counted in the database."""
    return {s: n for s, n in db.execute(select(Issue.severity, func.count()).where(*_open_issues(t))
                                        .group_by(Issue.severity)).all()}


@router.get("/dashboard")
def dashboard(ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    # Each table is read once for the whole view rather than once per entity, obligation or evidence artifact (which
    # grew with the tenant's data); every figure is computed as before.
    db, t = ctx.db, ctx.tenant
    # The two coordinates of CURRENT (ZA-TIM-001 §01), resolved once, before anything is read, and echoed in ``as_of``.
    now, watermark = datetime.now(timezone.utc), current_watermark(db)
    obls = db.execute(select(ObligationInstance).where(ObligationInstance.tenant_id == t,
                                                       ObligationInstance.record_to_seq.is_(None))).scalars().all()
    # Each obligation's current assurance, as the register and the dossier choose it: of the period containing today. An
    # obligation with no snapshot of that period is counted NO_SNAPSHOT, whatever an earlier period said, and one whose
    # snapshot newer records have overtaken NOT_CURRENT, never as what it said.
    current = current_assurance(db, t, valid_at=now, known_at=watermark["record_seq"])
    # UNCERTAIN applicability (STA-REQ-031) is each subject and definition whose latest evaluation is UNCERTAIN, counted
    # once, from the same latest evaluations as applicability_outcomes below; never every UNCERTAIN evaluation recorded.
    evaluations = _latest_evaluations(db, t)
    uncertain: dict[str | None, int] = {}
    for ev in evaluations:
        if ev.outcome == "UNCERTAIN":
            uncertain[ev.entity_id] = uncertain.get(ev.entity_id, 0) + 1
    ents = db.execute(select(LegalEntity).where(LegalEntity.tenant_id == t)).scalars().all()
    by_entity = []
    totals = dict.fromkeys(ASSURANCE_STATUSES, 0)
    for e in ents:
        counts = {k: 0 for k in totals}
        adopted = [o for o in obls if o.entity_id == e.entity_id and o.lifecycle == "ADOPTED"]
        for o in adopted:
            counts[current[o.lineage_id].status] += 1
        for k, v in counts.items():
            totals[k] += v
        by_entity.append({"entity_id": e.entity_id, "legal_name": e.legal_name, "country": e.country, "home_cell_id": e.home_cell_id,
                          "denominator": len(adopted), "assurance_counts": counts, "uncertain_evaluations": uncertain.get(e.entity_id, 0)})
    # The determination figures are counts by state and review flag, so they are counted in the database (T1).
    D = ApplicabilityDetermination
    det_counts = db.execute(select(D.state, D.needs_review, func.count())
                            .where(D.tenant_id == t, D.record_to_seq.is_(None))
                            .group_by(D.state, D.needs_review)).all()
    # The evidence figures need three columns, not whole artifact rows.
    arts = db.execute(select(EvidenceArtifact.evidence_id, EvidenceArtifact.valid_until, EvidenceArtifact.coverage_from)
                      .where(EvidenceArtifact.tenant_id == t)).all()
    lcs, checked = evd.lifecycles(db, t, arts), evd.integrities(db, t, arts)
    ev_cond = {}
    for a in arts:
        c = evd.condition_from(a, lcs[a.evidence_id], now, integrity=checked[a.evidence_id])
        ev_cond[c] = ev_cond.get(c, 0) + 1
    head = db.get(TenantLedgerHead, t)
    issues = _open_issue_counts(db, t)  # severity -> count, counted in the database (T1)
    # Recorded obligation occurrences (ZA-STA-001 timeliness) of the ADOPTED obligations above that have no fulfilment
    # yet, and how many of those are past their due time, the same boundary the assurance engine treats as missed.
    # Counts of records, not an assurance state: a late fulfilment's effect on assurance is the snapshot's to decide.
    adopted_lineages = {o.lineage_id for o in obls if o.lifecycle == "ADOPTED"}
    unfulfilled = [due for lineage, due in db.execute(
        select(ObligationOccurrence.obligation_lineage_id, ObligationOccurrence.due_at)
        .where(ObligationOccurrence.tenant_id == t, ObligationOccurrence.fulfilled_at.is_(None))).all()
        if lineage in adopted_lineages]
    return utc_instants({  # every instant on the wire as a UTC instant with "Z" (ZA-API-001 §03)
        # ZA-TIM-001 §03 / §16: the operational dashboard answers "What is the current obligation state?" in the CURRENT
        # perspective (valid_at now, known_at the latest committed watermark), echoing both resolved values and the
        # perspective; each derived state names its own source and its coordinates in `provenance`.
        "as_of": {**watermark, "valid_at": now, "perspective": "CURRENT"},
        "denominator_rule": DENOMINATOR_RULE,
        "assurance_totals": totals, "by_entity": by_entity,
        "determinations": {s: sum(n for state, _, n in det_counts if state == s)
                           for s in ("PROPOSED", "IN_REVIEW", "ADOPTED", "REJECTED")}
        | {"needs_review": sum(n for _, flagged, n in det_counts if flagged)},
        "open_fact_requests": db.query(FactRequest).filter(*_open_fact_requests(t)).count(),
        "obligation_occurrences": {
            "unfulfilled": len(unfulfilled), "overdue": sum(1 for due in unfulfilled if ensure_utc(due) <= now),
            "rule": "Recorded occurrences of ADOPTED obligations with no fulfilment recorded; overdue = due time has "
                    "passed. Counts of records, not an assurance state."},
        "evidence_conditions": ev_cond,
        "ledger": {"head_seq": head.current_seq if head else 0, "last_checkpointed_seq": head.last_checkpointed_seq if head else 0,
                   "last_verified_seq": head.last_verified_seq if head else 0},
        "open_issues": {"total": sum(issues.values()), "by_severity": {s: issues.get(s, 0) for s in SEVERITIES}},
        "connectors": [{"name": c.name, "certification": c.certification, "release": c.release_availability,
                        "runtime_health": c.runtime_health} for c in db.execute(select(ConnectorDefinition)).scalars()],
        **_trends(db, t, arts, obls, current, evaluations),
        "language_note": LANGUAGE_NOTE,
        "provenance": _provenance(obls, current, evaluations),
    })


def _provenance(obls: list[ObligationInstance], current: CurrentByLineage, evaluations: list) -> dict:
    """The authoritative records the derived states above were computed from (ZA-STA-001 STA-REQ-028: "Current-state
    caches MUST reference the authoritative immutable evaluation/snapshot ID and watermark and MUST NOT become independent
    authority"; §12 "carries its ID/watermark"; ZA-TIM-001 TIM-REQ-030: the temporal model's own coordinates, no local
    "as of"). Read from exactly the rows the figures used, so every reference is the record behind a displayed state:

      * assurance_states: one entry per current obligation (obligations[].state / period / period_split_pct, and, for the
        ADOPTED ones, by_entity[].assurance_counts and assurance_totals): its status, and the newest snapshot of current
        knowledge of the period containing as_of.valid_at (engines/current_assurance.py) with the snapshot's ID, record
        cutoff (its knowledge watermark, a record_seq of this cell), stored perspective, valid period and creation time,
        or null with state null when there is none (status NO_SNAPSHOT) or several such periods (PERIOD_AMBIGUOUS). Where
        that snapshot is no longer current, state is null too (NOT_CURRENT). not_current_because says why.
      * applicability_outcomes: the latest evaluation of each subject and obligation definition (_latest_evaluations),
        which applicability_outcomes counts and by_entity[].uncertain_evaluations counts when UNCERTAIN, with its ID,
        effective instant (valid time), record cutoff and own record_seq.

    Nothing is inferred: a value the record does not hold is not shown (a snapshot stores its cutoff as a sequence, not as
    a recorded_at). Ordered by lineage, and by subject then definition."""
    def snapshot_ref(s: AssuranceSnapshot | None) -> dict | None:
        return None if s is None else {
            "snapshot_id": s.snapshot_id, "record_cutoff_seq": s.record_cutoff_seq, "perspective": s.perspective,
            "period_from": s.period_from, "period_to": s.period_to, "created_at": s.created_at}
    return {
        "assurance_states": [{"obligation_lineage_id": o.lineage_id, "entity_id": o.entity_id, "lifecycle": o.lifecycle,
                              "status": current[o.lineage_id].status, "state": current[o.lineage_id].state,
                              "not_current_because": current[o.lineage_id].not_current_because,
                              "snapshot": snapshot_ref(current[o.lineage_id].snapshot)}
                             for o in sorted(obls, key=lambda o: (o.lineage_id, o.revision_id))],
        "applicability_outcomes": [{"evaluation_id": ev.evaluation_id, "subject_id": ev.subject_id,
                                    "obligation_definition_id": ev.obligation_definition_id, "entity_id": ev.entity_id,
                                    "outcome": ev.outcome, "effective_at": ev.effective_at,
                                    "record_cutoff_seq": ev.record_cutoff_seq, "record_seq": ev.record_seq}
                                   for ev in evaluations],
    }


@router.get("/dashboard/attention")
def attention(ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    """The two open-work counts the header bell shows on every page, counted as /dashboard counts them, without the
    rest of the dashboard aggregation."""
    db, t = ctx.db, ctx.tenant
    return {"open_issues": db.query(Issue).filter(*_open_issues(t)).count(),
            "open_fact_requests": db.query(FactRequest).filter(*_open_fact_requests(t)).count()}


# ------------------------------------------------------------------------------------------------ dashboard summary
ITEM_LIMIT = 20  # records listed per kind of open work; every count covers all of them
DECISION_RULE = ("Decisions to attest: current applicability determinations that are PROPOSED or IN_REVIEW, or ADOPTED and "
                 "flagged for review, on which an attestation can rest now: the evaluation it would rest on is the latest "
                 "for the subject and obligation (for a flagged determination, the latest evaluation) and is not "
                 "UNCERTAIN. The others are counted as not eligible, never dropped.")
EVIDENCE_RULE = ("Evidence gaps: missing (in-force controls whose latest valid evaluation records MISSING_EVIDENCE: "
                 "required evidence does not exist or is not retrievable), stale (current evidence past its valid_until) "
                 "and invalid (current evidence invalidated, or whose latest integrity check failed). Current: lifecycle "
                 "neither SUPERSEDED nor ERASED. "
                 "Superseded evidence is excluded and counted separately.")
OCCURRENCE_RULE = ("Outstanding: recorded occurrences of ADOPTED obligations with no fulfilment recorded. Overdue: the due "
                   "time has passed. Due: the required window has opened and the due time has not passed. Upcoming: the "
                   "window has not opened yet. Counts of records, not an assurance state.")
APPROVAL_RULE = ("Pending approvals: every exception request and compensating-control proposal awaiting a decision, the "
                 "viewer's own included. Awaiting your decision: those the viewer may decide now (holds the approval "
                 "permission; an exception's requester cannot approve it). Awaiting others: the rest.")


def _rank(column, order: tuple[str, ...]):
    """A sort key putting `order`'s values first, in that order, then any other value."""
    return case(*[(column == v, i) for i, v in enumerate(order)], else_=len(order))


def _rows(result) -> list[dict]:
    return [dict(r._mapping) for r in result]


@router.get("/dashboard/summary")
def summary(ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    """The organisation dashboard in one read (T1 dashboard API readiness): every figure the Overview shows, counted in the
    database at one instant (`as_of.valid_at`) and one record watermark (`as_of.record_seq`), and for each kind of open
    work a bounded list of its records (at most `item_limit`, most urgent first; the counts cover all of them). The
    Overview read GET /dashboard plus six full lists (/controls, /ipe/anomalies, /issues, /exceptions, /compensations,
    /fact-requests) and counted in the browser; those reads and their responses are unchanged.

    The figures follow the product owner's approved definitions (T1), each stated in the response's `rule`:
      1. evidence.gaps = missing + stale + invalid current evidence; superseded evidence is excluded.
      2. obligation_occurrences: upcoming, due and overdue outstanding occurrences, apart.
      3. controls.needs_action: from each control's latest valid evaluation (engines/control_status), not a 24-hour window.
      4. decisions.awaiting_attestation: proposed, in review, and adopted-but-flagged determinations eligible for
         attestation, as the attestation itself checks them (engines/applicability).
      5. approvals: all pending exceptions and compensations, the viewer's own included, split by whose decision it is.

    Same guard and organisation scope as GET /dashboard: `read` or `audit_read`, organisation-wide roles only, and every
    query is filtered to the caller's organisation (PostgreSQL row-level security applies as well). Each listed field is
    one the list read behind it already serves to the same roles; fact requests are listed only for `read`, which
    GET /fact-requests requires (their counts are in GET /dashboard for both). Nothing is written."""
    db, t = ctx.db, ctx.tenant
    now = datetime.now(timezone.utc)
    wm = current_watermark(db)
    cutoff = wm["record_seq"]
    perms = ctx.perms()
    human = ctx.actor.actor_type == "HUMAN"
    controls = _control_figures(db, t, now, cutoff)
    months = _months(6)
    tr = _test_runs_by_month(db, t, months)
    return utc_instants({
        "as_of": {"cell_id": wm["cell_id"], "record_seq": cutoff, "valid_at": now, "perspective": "CURRENT"},
        "item_limit": ITEM_LIMIT,
        "decisions": _decision_figures(db, t),
        "controls": controls,
        "evidence": _evidence_figures(db, t, now, controls["missing_evidence"]),
        "obligation_occurrences": _occurrence_figures(db, t, now),
        "approvals": _approval_figures(db, t, ctx.actor.actor_id, perms, human),
        "issues": _issue_figures(db, t, now),
        "fact_requests": _fact_request_figures(db, t, now, with_items="read" in perms),
        "ipe_anomalies": _anomaly_figures(db, t),
        "assurance": _assurance_figures(db, t, now, cutoff),
        "entities": _rows(db.execute(select(LegalEntity.entity_id, LegalEntity.legal_name, LegalEntity.country,
                                            LegalEntity.home_cell_id).where(LegalEntity.tenant_id == t)
                                     .order_by(LegalEntity.legal_name, LegalEntity.entity_id))),
        "test_runs_by_month": [{"month": m, **tr[m]} for m in months],
        "recent_events": _recent_events(db, t),
        "language_note": LANGUAGE_NOTE,
    })


def _decision_figures(db, t: str) -> dict:
    """Approved rule 4. Eligibility is what the attestation (engines/applicability, ATTESTABLE and its checks) requires
    before it records anything: a PROPOSED or IN_REVIEW determination rests on its own evaluation, which must still be the
    latest for its subject and obligation definition (otherwise "a newer evaluation exists"); a flagged ADOPTED one rests
    on the latest evaluation; and neither may rest on an UNCERTAIN outcome (DOM-INV-03)."""
    D, E = ApplicabilityDetermination, ApplicabilityEvaluation
    dets = db.execute(select(D.subject_id, D.obligation_definition_id, D.evaluation_id, D.state)
                      .where(D.tenant_id == t, D.record_to_seq.is_(None),
                             or_(D.state.in_(("PROPOSED", "IN_REVIEW")),
                                 and_(D.state == "ADOPTED", D.needs_review.is_(True))))).all()
    eligible = {"PROPOSED": 0, "IN_REVIEW": 0, "ADOPTED": 0}
    blocked = {"newer_evaluation": 0, "uncertain_outcome": 0}
    if dets:
        latest = {(e.subject_id, e.obligation_definition_id): e
                  for e in _latest_evaluations(db, t, {d.subject_id for d in dets})}
        own = dict(db.execute(select(E.evaluation_id, E.outcome).where(
            E.tenant_id == t, E.evaluation_id.in_(sorted({d.evaluation_id for d in dets})))).all())
        for d in dets:
            newest = latest.get((d.subject_id, d.obligation_definition_id))
            if d.state == "ADOPTED":
                outcome = newest.outcome if newest is not None else own.get(d.evaluation_id)
                why = "uncertain_outcome" if outcome == "UNCERTAIN" else None
            elif newest is not None and newest.evaluation_id != d.evaluation_id:
                why = "newer_evaluation"
            else:
                why = "uncertain_outcome" if own.get(d.evaluation_id) == "UNCERTAIN" else None
            if why:
                blocked[why] += 1
            else:
                eligible[d.state] += 1
    return {"awaiting_attestation": sum(eligible.values()), "proposed": eligible["PROPOSED"],
            "in_review": eligible["IN_REVIEW"], "flagged_for_review": eligible["ADOPTED"],
            "not_eligible": {"total": sum(blocked.values()), **blocked}, "rule": DECISION_RULE}


def _control_figures(db, t: str, now: datetime, cutoff: int) -> dict:
    """Approved rule 3 (engines/control_status): the implementations recorded by the watermark, those in force now by
    the state of their latest valid evaluation, and the ones that need action, most urgent first."""
    CI, CD = ControlImplementation, ControlDefinition
    cis = db.execute(select(CI.control_implementation_id, CI.control_definition_id, CI.subject_id, CI.valid_from,
                            CI.valid_to).where(CI.tenant_id == t, CI.record_seq <= cutoff)).all()
    latest = cs.latest_valid_evaluations(db, t, now, cutoff)
    by_state = dict.fromkeys(cs.STATES, 0)
    needing, not_in_force, missing = [], 0, 0
    for ci in cis:
        if not cs.in_force(ci, now):
            not_in_force += 1
            continue
        row = latest.get(ci.control_implementation_id)
        state = cs.state_of(row)
        by_state[state] = by_state.get(state, 0) + 1
        if state != cs.OPERATING:
            needing.append((ci, row))
            if row is not None and "MISSING_EVIDENCE" in (row.reason_codes or []):
                missing += 1
    defs = {d.control_definition_id: d for d in db.execute(
        select(CD.control_definition_id, CD.key, CD.title)
        .where(CD.control_definition_id.in_(sorted({ci.control_definition_id for ci, _ in needing})))).all()} if needing else {}
    needing.sort(key=lambda p: (cs.PRIORITY.get(cs.state_of(p[1]), len(cs.PRIORITY)),
                                getattr(defs.get(p[0].control_definition_id), "title", "") or "",
                                p[0].control_implementation_id))
    shown = needing[:ITEM_LIMIT]
    subjects = dict(db.execute(select(Subject.subject_id, Subject.display_name).where(
        Subject.tenant_id == t, Subject.subject_id.in_(sorted({ci.subject_id for ci, _ in shown})))).all()) if shown else {}
    items = []
    for ci, row in shown:
        d = defs.get(ci.control_definition_id)
        items.append({"control_implementation_id": ci.control_implementation_id, "key": d.key if d else None,
                      "title": d.title if d else None, "subject": subjects.get(ci.subject_id), "state": cs.state_of(row),
                      "reason_codes": list(row.reason_codes or []) if row is not None else [],
                      "latest_evaluation": cs.view(row)})
    return {"in_force": len(cis) - not_in_force, "not_in_force": not_in_force, "needs_action": len(needing),
            "by_state": by_state, "missing_evidence": missing, "rule": cs.RULE, "items": items}


def _evidence_figures(db, t: str, now: datetime, missing: int) -> dict:
    """Approved rule 1. An artifact's lifecycle is the strongest of its SUPERSEDED, INVALIDATED and PAYLOAD_ERASED ledger
    events, whatever their order, as engines/evidence folds it (ACTIVE without one), and its condition follows
    engines/evidence.condition_from (INVALID before STALE: an artifact that is invalidated, or whose latest integrity check
    failed, is invalid whatever its validity). Counted in the database."""
    A, L = EvidenceArtifact, EvidenceLedgerEvent
    strength = case(*[(L.event_type == e, i) for i, e in enumerate(evd.LIFECYCLE_EVENT_TYPES)])
    lifecycle = select(L.evidence_id, func.max(strength).label("ending")).where(
        L.tenant_id == t, L.event_type.in_(evd.LIFECYCLE_EVENT_TYPES)).group_by(L.evidence_id).subquery()
    folded = {evd.LIFECYCLE_EVENT_TYPES[i]: n for i, n in db.execute(
        select(lifecycle.c.ending, func.count()).select_from(A)
        .join(lifecycle, lifecycle.c.evidence_id == A.evidence_id)
        .where(A.tenant_id == t).group_by(lifecycle.c.ending)).all()}
    # The latest check of each artifact (engines/evidence.integrities): a damaged one that was restored is intact again.
    check = select(L.evidence_id, L.canonical_event_body["result"].as_string().label("result"),
                   func.row_number().over(partition_by=L.evidence_id, order_by=L.ledger_seq.desc()).label("newest")).where(
        L.tenant_id == t, L.event_type == "VERIFIED").subquery()
    damaged = select(check.c.evidence_id).where(check.c.newest == 1, check.c.result == evd.INTEGRITY_FAILED)
    live = (select(func.count()).select_from(A).outerjoin(lifecycle, lifecycle.c.evidence_id == A.evidence_id)
            .where(A.tenant_id == t, lifecycle.c.evidence_id.is_(None)))
    stale = db.execute(live.where(A.valid_until < now, A.evidence_id.not_in(damaged))).scalar_one()
    invalid = folded.get("INVALIDATED", 0) + db.execute(live.where(A.evidence_id.in_(damaged))).scalar_one()
    return {"gaps": missing + stale + invalid, "missing": missing, "stale": stale, "invalid": invalid,
            "superseded_excluded": folded.get("SUPERSEDED", 0), "rule": EVIDENCE_RULE}


def _occurrence_figures(db, t: str, now: datetime) -> dict:
    """Approved rule 2. The occurrences GET /dashboard counts as `unfulfilled` (`outstanding` here), split by where `now`
    falls in their required window [window_from, due_at): overdue at or after due_at (the boundary GET /dashboard and the
    assurance engine use), due inside the window, upcoming before it. Due and overdue ones are listed, earliest due first."""
    O, OI, OD = ObligationOccurrence, ObligationInstance, ObligationDefinition
    adopted = select(OI.lineage_id).where(*_adopted_obligations(t))
    outstanding = (O.tenant_id == t, O.fulfilled_at.is_(None), O.obligation_lineage_id.in_(adopted))
    overdue, due = O.due_at <= now, and_(O.due_at > now, O.window_from <= now)
    n, n_overdue, n_due = db.execute(select(func.count(), func.coalesce(func.sum(case((overdue, 1), else_=0)), 0),
                                            func.coalesce(func.sum(case((due, 1), else_=0)), 0))
                                     .select_from(O).where(*outstanding)).one()
    rows = db.execute(select(O.occurrence_id, O.obligation_lineage_id, O.window_from, O.due_at, O.disputed,
                             OD.key, OD.title, Subject.display_name.label("subject"))
                      .select_from(O)
                      .join(OI, and_(OI.lineage_id == O.obligation_lineage_id, *_adopted_obligations(t)))
                      .join(OD, OD.obligation_definition_id == OI.obligation_definition_id)
                      .outerjoin(Subject, and_(Subject.subject_id == OI.subject_id, Subject.tenant_id == t))
                      .where(O.tenant_id == t, O.fulfilled_at.is_(None), O.window_from <= now)
                      .order_by(O.due_at, O.occurrence_id).limit(ITEM_LIMIT)).all()
    items = [{**dict(r._mapping), "phase": "OVERDUE" if ensure_utc(r.due_at) <= now else "DUE"} for r in rows]
    return {"outstanding": n, "overdue": n_overdue, "due": n_due, "upcoming": n - n_overdue - n_due,
            "rule": OCCURRENCE_RULE, "items": items}


def _pending_exceptions(t: str) -> tuple:
    return ExceptionRecord.tenant_id == t, ExceptionRecord.state == "PENDING_APPROVAL"


def _pending_compensations(t: str) -> tuple:
    return Compensation.tenant_id == t, Compensation.status == "PENDING_APPROVAL"


def _compensation_proposers(t: str):
    """Each pending compensation's proposer: the actor of its SUBMITTED event (none for one recorded before that history
    began)."""
    C, CE = Compensation, CompensationEvent
    return (select(CE.compensation_id, func.min(CE.actor_id).label("proposed_by"))
            .where(CE.tenant_id == t, CE.event_type == "SUBMITTED",
                   CE.compensation_id.in_(select(C.compensation_id).where(*_pending_compensations(t))))
            .group_by(CE.compensation_id).subquery())


def _exception_approvals(db, t: str, viewer: str, decide: bool) -> dict:
    """Approved rule 5's counts for exception requests: every pending one, the viewer's own included; awaiting the
    viewer's decision when they may decide (`decide`) and did not request it. GET /dashboard/summary and
    GET /dashboard/tab-counts both count with this."""
    X = ExceptionRecord
    own = case((X.requested_by == viewer, 1), else_=0)
    n, mine = db.execute(select(func.count(), func.coalesce(func.sum(own), 0)).select_from(X)
                         .where(*_pending_exceptions(t))).one()
    yours = n - mine if decide else 0
    return {"pending": n, "awaiting_your_decision": yours, "requested_by_you": mine, "awaiting_others": n - yours}


def _compensation_approvals(db, t: str, viewer: str, decide: bool) -> dict:
    """Approved rule 5's counts for compensating-control proposals: every pending one, the viewer's own included; all
    awaiting the viewer's decision when they may decide (`decide`). Shared by the summary and the tab counts."""
    C, proposer = Compensation, _compensation_proposers(t)
    own = case((proposer.c.proposed_by == viewer, 1), else_=0)
    n, mine = db.execute(select(func.count(), func.coalesce(func.sum(own), 0)).select_from(C)
                         .outerjoin(proposer, proposer.c.compensation_id == C.compensation_id)
                         .where(*_pending_compensations(t))).one()
    yours = n if decide else 0
    return {"pending": n, "awaiting_your_decision": yours, "proposed_by_you": mine, "awaiting_others": n - yours}


def _may_decide(perms: set[str], human: bool) -> tuple[bool, bool]:
    """Whether the viewer may decide exception requests and compensation proposals, as the decision routes require:
    POST /exceptions/{id}/decide needs approve_exception and a human (and refuses the requester's own approval,
    engines/governance.decide_exception); POST /compensations/{id}/decide needs approve_compensation and a human."""
    return human and "approve_exception" in perms, human and "approve_compensation" in perms


def _approval_figures(db, t: str, viewer: str, perms: set[str], human: bool) -> dict:
    """Approved rule 5: the counts (_exception_approvals, _compensation_approvals) and the most urgent records of each,
    saying whose decision each one is."""
    X, C = ExceptionRecord, Compensation
    decide_exception, decide_compensation = _may_decide(perms, human)
    x = _exception_approvals(db, t, viewer, decide_exception)
    c = _compensation_approvals(db, t, viewer, decide_compensation)
    own_x = case((X.requested_by == viewer, 1), else_=0)
    order_x = (own_x, X.record_seq, X.exception_id) if decide_exception else (X.record_seq, X.exception_id)
    exceptions = []
    for r in db.execute(select(X.exception_id, X.target_type, X.target_id, X.reason, X.requested_by, X.valid_from,
                               X.valid_to).where(*_pending_exceptions(t)).order_by(*order_x).limit(ITEM_LIMIT)).all():
        mine = r.requested_by == viewer
        exceptions.append({**dict(r._mapping), "requested_by_you": mine,
                           "your_action": "AWAITING_ANOTHER_APPROVER" if mine
                           else "DECIDE" if decide_exception else "AWAITING_APPROVER"})
    proposer = _compensation_proposers(t)
    compensations = []
    for r in db.execute(select(C.compensation_id, C.obligation_lineage_id, C.primary_control_key, C.equivalence_rationale,
                               C.valid_from, C.valid_to, proposer.c.proposed_by).select_from(C)
                        .outerjoin(proposer, proposer.c.compensation_id == C.compensation_id)
                        .where(*_pending_compensations(t))
                        .order_by(C.record_seq, C.compensation_id).limit(ITEM_LIMIT)).all():
        compensations.append({**dict(r._mapping), "proposed_by_you": r.proposed_by == viewer,
                              "your_action": "DECIDE" if decide_compensation else "AWAITING_APPROVER"})
    return {"pending": x["pending"] + c["pending"],
            "awaiting_your_decision": x["awaiting_your_decision"] + c["awaiting_your_decision"],
            "awaiting_others": x["awaiting_others"] + c["awaiting_others"],
            "exceptions": {**x, "items": exceptions}, "compensations": {**c, "items": compensations},
            "rule": APPROVAL_RULE}


def _issue_figures(db, t: str, now: datetime) -> dict:
    """Open issues (not CLOSED or CANCELLED, as GET /dashboard counts them) by severity, how many are past their due
    date, and the most urgent: overdue first, then by severity, then the earliest due date (none last), newest first."""
    I = Issue
    counts = _open_issue_counts(db, t)
    late = and_(I.due_at.is_not(None), I.due_at <= now)
    overdue = db.execute(select(func.count()).select_from(I).where(*_open_issues(t), late)).scalar_one()
    rows = db.execute(select(I.issue_id, I.title, I.issue_type, I.severity, I.priority, I.state, I.due_at, I.created_at)
                      .where(*_open_issues(t))
                      .order_by(case((late, 0), else_=1), _rank(I.severity, SEVERITIES),
                                case((I.due_at.is_(None), 1), else_=0), I.due_at, I.created_at.desc(), I.issue_id)
                      .limit(ITEM_LIMIT)).all()
    return {"open": sum(counts.values()), "overdue": overdue,
            "by_severity": {**dict.fromkeys(SEVERITIES, 0), **counts}, "items": _rows(rows)}


def _fact_request_figures(db, t: str, now: datetime, with_items: bool) -> dict:
    """Open fact requests (OPEN or IN_PROGRESS, as GET /dashboard counts them) and how many are past their due time;
    listed, overdue first then the earliest due, only when `with_items` (the caller holds `read`)."""
    F = FactRequest
    n, overdue = db.execute(select(func.count(), func.coalesce(func.sum(case((F.due_at <= now, 1), else_=0)), 0))
                            .select_from(F).where(*_open_fact_requests(t))).one()
    items = None
    if with_items:
        items = _rows(db.execute(
            select(F.request_id, F.owner_role, F.due_at, F.status, F.created_at, FactDefinition.key.label("fact_key"),
                   FactDefinition.label.label("fact_label"), Subject.display_name.label("subject"))
            .select_from(F)
            .outerjoin(FactDefinition, FactDefinition.fact_definition_id == F.fact_definition_id)
            .outerjoin(Subject, and_(Subject.subject_id == F.subject_id, Subject.tenant_id == t))
            .where(*_open_fact_requests(t))
            .order_by(case((F.due_at <= now, 0), else_=1), F.due_at, F.request_id).limit(ITEM_LIMIT)))
    return {"open": n, "overdue": overdue, "items": items}


def _undecided_anomalies(t: str) -> tuple:
    return IPEAnomaly.tenant_id == t, IPEAnomaly.disposition_code.is_(None)


def _undecided_anomaly_counts(db, t: str) -> dict[str, int]:
    """IPE anomalies with no disposition recorded, by recorded severity, counted in the database (the summary's and the
    IPE tab's count)."""
    A = IPEAnomaly
    return {s: n for s, n in db.execute(select(A.severity, func.count()).where(*_undecided_anomalies(t))
                                        .group_by(A.severity)).all()}


def _anomaly_figures(db, t: str) -> dict:
    """IPE anomalies with no disposition recorded, by severity, most severe then oldest first."""
    A = IPEAnomaly
    counts = _undecided_anomaly_counts(db, t)
    rows = db.execute(select(A.anomaly_id, A.anomaly_class, A.severity, A.created_at).where(*_undecided_anomalies(t))
                      .order_by(_rank(A.severity, SEVERITIES), A.created_at, A.anomaly_id).limit(ITEM_LIMIT)).all()
    return {"undecided": sum(counts.values()), "by_severity": {**dict.fromkeys(SEVERITIES, 0), **counts},
            "items": _rows(rows)}


def _assurance_figures(db, t: str, now: datetime, cutoff: int) -> dict:
    """GET /dashboard's assurance_totals (adopted obligations of the organisation's legal entities by their current
    assurance status) and the periods containing `now` that the adopted obligations have a snapshot of (what the Overview
    derived from GET /dashboard `obligations`). The selection is engines/current_assurance's, at the summary's own instant
    and watermark, as the dashboard, the register and the dossier use it: never the latest snapshot of another period."""
    OI = ObligationInstance
    entity_ids = set(db.execute(select(LegalEntity.entity_id).where(LegalEntity.tenant_id == t)).scalars())
    adopted = db.execute(select(OI.lineage_id, OI.entity_id).where(*_adopted_obligations(t))).all()
    current = current_assurance(db, t, valid_at=now, known_at=cutoff)
    totals = dict.fromkeys(ASSURANCE_STATUSES, 0)
    periods: dict[tuple, int] = {}
    for o in adopted:
        a = current[o.lineage_id]
        if o.entity_id in entity_ids:
            totals[a.status] += 1
        if a.snapshot is not None:
            key = (ensure_utc(a.snapshot.period_from), ensure_utc(a.snapshot.period_to))
            periods[key] = periods.get(key, 0) + 1
    distinct = [{"period_from": f, "period_to": to, "obligations": n} for (f, to), n in sorted(periods.items())]
    return {"totals": totals, "adopted": sum(totals.values()), "denominator_rule": DENOMINATOR_RULE,
            "snapshot_periods": {"adopted": len(adopted), "covered": sum(periods.values()), "distinct": distinct,
                                 "earliest": min((f for f, _ in periods), default=None),
                                 "latest": max((to for _, to in periods), default=None)}}


def _latest_evaluations(db, t: str, subject_ids: set[str] | None = None) -> list:
    """The latest evaluation of each subject and obligation definition of the tenant (its ID, subject, definition,
    entity, outcome, effective_at, record cutoff and record_seq), from one query that returns those rows only, ordered
    by subject then definition.

    The latest is the evaluation made with the newest knowledge, ordered exactly as engines/applicability.latest_evaluation
    orders it for the determination, the fact-change impact and the rule-publication impact: the highest record cutoff,
    then the highest record_seq (each persisted evaluation takes its own value from the cell's record sequence, so there is
    no tie). An evaluation requested later at an earlier record cutoff is history ("what did Assure know then?",
    TIM-REQ-006), never the current applicability.

    `subject_ids`: only those subjects' pairs (each pair's latest is unaffected, as a pair belongs to one subject)."""
    rank = func.row_number().over(
        partition_by=(ApplicabilityEvaluation.subject_id, ApplicabilityEvaluation.obligation_definition_id),
        order_by=(ApplicabilityEvaluation.record_cutoff_seq.desc(), ApplicabilityEvaluation.record_seq.desc()))
    E = ApplicabilityEvaluation
    q = select(E.evaluation_id, E.subject_id, E.obligation_definition_id, E.entity_id, E.outcome, E.effective_at,
               E.record_cutoff_seq, E.record_seq, rank.label("latest_rank")).where(E.tenant_id == t)
    if subject_ids is not None:
        q = q.where(E.subject_id.in_(sorted(subject_ids)))
    ranked = q.subquery()
    return db.execute(select(ranked.c.evaluation_id, ranked.c.subject_id, ranked.c.obligation_definition_id,
                             ranked.c.entity_id, ranked.c.outcome, ranked.c.effective_at, ranked.c.record_cutoff_seq,
                             ranked.c.record_seq).where(ranked.c.latest_rank == 1)
                      .order_by(ranked.c.subject_id, ranked.c.obligation_definition_id)).all()


def _months(n: int) -> list[str]:
    now = datetime.now(timezone.utc)
    y, m = now.year, now.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def _trends(db, t: str, arts: list, obls: list[ObligationInstance], current: CurrentByLineage, evaluations: list) -> dict:
    """Chart series for the overview. Counts only — never a blended compliance score. Reuses the artifacts, current
    obligations, current assurance and latest evaluations the dashboard already read, and reads only the columns the
    charts count."""
    months = _months(6)
    ev = {m: 0 for m in months}
    for a in arts:
        k = ensure_utc(a.coverage_from).strftime("%Y-%m") if a.coverage_from else None
        if k in ev:
            ev[k] += 1
    tr = _test_runs_by_month(db, t, months)
    outcomes = {"APPLIES": 0, "DOES_NOT_APPLY": 0, "UNCERTAIN": 0}
    for latest_ev in evaluations:  # the latest evaluation of each subject and definition (_latest_evaluations)
        outcomes[latest_ev.outcome] = outcomes.get(latest_ev.outcome, 0) + 1
    defs = {d.obligation_definition_id: d for d in db.execute(select(ObligationDefinition).where(
        ObligationDefinition.obligation_definition_id.in_({o.obligation_definition_id for o in obls}))).scalars()}
    subjects = {s.subject_id: s for s in db.execute(select(Subject).where(Subject.subject_id.in_({o.subject_id for o in obls}))).scalars()}
    obligations = []
    for o in obls:
        od = defs[o.obligation_definition_id]
        a = current[o.lineage_id]
        s = a.snapshot
        split = None
        if a.state:  # the states of the period's segments, only while they are the current ones
            total = (ensure_utc(s.period_to) - ensure_utc(s.period_from)).total_seconds() or 1
            split = {}
            for seg in s.segments:
                start, end = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in seg["segment_range"])
                split[seg["assurance_state"]] = split.get(seg["assurance_state"], 0) + round((end - start).total_seconds() / total * 100, 1)
        obligations.append({"lineage_id": o.lineage_id, "title": od.title, "key": od.key,
                            "subject": subjects[o.subject_id].display_name, "lifecycle": o.lifecycle,
                            "status": a.status, "state": a.state, "period": [s.period_from, s.period_to] if s else None,
                            "period_split_pct": split, "not_current_because": a.not_current_because})
    return {"evidence_by_coverage_month": [{"month": m, "count": ev[m]} for m in months],
            "test_runs_by_month": [{"month": m, **tr[m]} for m in months],
            "applicability_outcomes": outcomes, "obligations": obligations, "recent_events": _recent_events(db, t)}


def _test_runs_by_month(db, t: str, months: list[str]) -> dict[str, dict[str, int]]:
    """Control test runs per calendar month (UTC) of `months`: PASS, FAIL (FAIL or ERROR) and OTHER. Only runs from the
    first of those months on are read (T1): earlier runs fall in no bucket, so the figures are as before."""
    tr = {m: {"PASS": 0, "FAIL": 0, "OTHER": 0} for m in months}
    y, m = (int(x) for x in months[0].split("-"))
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    for occurred_at, result in db.execute(select(TestRun.occurred_at, TestRun.result)
                                          .where(TestRun.tenant_id == t, TestRun.occurred_at >= start)):
        k = ensure_utc(occurred_at).strftime("%Y-%m")
        if k in tr:
            tr[k]["PASS" if result == "PASS" else "FAIL" if result in ("FAIL", "ERROR") else "OTHER"] += 1
    return tr


def _recent_events(db, t: str) -> list[dict]:
    """The organisation's eight newest outbox events, newest first, without who acted. Security events are left out, as
    from GET /outbox (ZA-EVT-001 §04 visibility)."""
    return [{"event_type": e.event_type, "aggregate_type": e.aggregate_type, "aggregate_id": e.aggregate_id,
             "record_seq": e.record_seq, "at": e.recorded_at}
            for e in db.execute(select(OutboxEvent).where(
                OutboxEvent.tenant_id == t, OutboxEvent.event_type.not_in(sorted(events.security_types())))
                                .order_by(OutboxEvent.record_seq.desc()).limit(8)).scalars()]


# ------------------------------------------------------------------------------------------------ tab counts (T2)
TabSection = Literal["exceptions", "compensations", "issues", "risk_acceptances", "evidence_conflicts", "ipe_anomalies",
                     "legal_holds", "decisions", "obligations", "people", "invitations"]
# Each count and the list its tab shows. A count is given only to a caller whom that list's own route guard admits
# (_readable reads the guard from the route table), so it follows the list's access rule by construction.
TAB_LISTS: dict[str, str] = {
    "exceptions": "/exceptions", "compensations": "/compensations", "issues": "/issues",
    "risk_acceptances": "/risk-acceptances", "evidence_conflicts": "/evidence-conflicts", "ipe_anomalies": "/ipe/anomalies",
    "legal_holds": "/evidence", "decisions": "/applicability/determinations", "obligations": "/obligations",
    "people": "/actors", "invitations": "/invitations"}
# The organisation permissions those lists' guards accept: who may ask for tab counts at all. Zoiko content and platform
# staff hold none of them and are refused, as by every organisation read (tests/test_dashboard_tab_counts.py pins this to
# the guards).
TAB_COUNT_READERS = ("read", "audit_read", "manage_role_assignments", "delegate_admin")
TAB_RULES = {
    "exceptions": "Exception requests awaiting approval, the viewer's own included (approved rule 5, as Pending approvals "
                  "counts them). awaiting_your_decision leaves out the viewer's own requests, which another approver "
                  "must decide, and is 0 for a viewer who may not decide exception requests.",
    "compensations": "Compensating-control proposals awaiting approval, the viewer's own included (approved rule 5).",
    "issues": "Open issues: not CLOSED or CANCELLED, as the Overview and the alerts count them.",
    "risk_acceptances": "Risk acceptances in force now: valid from now or earlier, and open-ended or valid until a later "
                        "time.",
    "evidence_conflicts": "Open evidence conflicts (status OPEN); resolved conflicts are not counted.",
    "ipe_anomalies": "IPE anomalies with no disposition recorded, as the Overview counts them.",
    "legal_holds": "Evidence records under a legal hold in force: the Retention & Legal Holds list.",
    "decisions": DECISION_RULE,
    "obligations": "Current obligations whose lifecycle is ADOPTED: the obligations register's Adopted figure.",
    "people": "People whose account is active: the organisation's principals that sign in (human and external auditor). "
              "Agents, services and deactivated accounts are not counted.",
    "invitations": "Open invitations: not yet accepted or withdrawn, expired links included (they can still be resent or "
                   "withdrawn), as the Invitations list's Open view lists them.",
}


@router.get("/dashboard/tab-counts")
def tab_counts(section: list[TabSection] | None = Query(default=None),
               ctx: Ctx = Depends(authorize(*TAB_COUNT_READERS))):
    """The counts the organisation's page tabs show (T2 tab counts), in one read per page view: for each `section` named
    (repeat the parameter; every section when none is named) a count made in the database, with the rule it follows.
    The product owner's definitions:

      exceptions, compensations  pending approvals, the viewer's own included (T1 approved rule 5), with whose decision
                                 they await (awaiting_your_decision, requested_by_you / proposed_by_you)
      issues                     open issues                    risk_acceptances  in force now
      evidence_conflicts         open conflicts                 ipe_anomalies     undecided anomalies
      legal_holds                evidence under a hold in force decisions         eligible for attestation (T1 rule 4)
      obligations                adopted obligations            people            active people; invitations apart

    A count the summary also shows is counted by the summary's own function (_exception_approvals,
    _compensation_approvals, _open_issue_counts, _undecided_anomaly_counts, _decision_figures), so the two always agree.

    Access: the caller needs one of the organisation permissions the counted lists' guards accept (TAB_COUNT_READERS),
    held organisation-wide; anyone else is refused, and the refusal is recorded. A section is given only when the list
    its tab shows would be served to the caller (that list's route guard): one the caller may not read is left out,
    never refused, so asking for a page's counts never records a refusal. Every query is filtered to the caller's
    organisation (PostgreSQL row-level security applies as well). Nothing is listed and nothing is written."""
    wanted = set(section or TAB_LISTS)
    return tab_count_figures(ctx.db, ctx.tenant, ctx.actor, ctx.perms(),
                             [s for s in _readable(ctx) if s in wanted])


@cache
def _list_guards() -> dict[str, Requirement | None]:
    """Each counted list's route guard, by section, read once from the route table the application mounts (app/main.py
    ROUTERS, read when first needed, as app/copilot/tools.py reads it; the operation registry's own reading of it). A
    list missing from the table has no guard here, so it is never counted."""
    from ..main import ROUTERS
    guards = {op.path: op.requirement for op in operations(ROUTERS) if op.method == "GET"}
    return {name: guards.get(f"/api{path}") for name, path in TAB_LISTS.items()}


def _readable(ctx: Ctx) -> list[str]:
    """The counts this caller may be given, in TAB_LISTS order: those whose list's route guard admits the caller's
    organisation-wide permissions, and a named human where the guard asks for one. Decided without recording anything."""
    perms, human = ctx.perms(), ctx.actor.actor_type == "HUMAN"

    def admits(req: Requirement | None) -> bool:
        return req is not None and not req.platform and (human or not req.human) and bool(perms & set(req.permissions))
    return [name for name, req in _list_guards().items() if admits(req)]


def _count(db, model, *where) -> int:
    return db.execute(select(func.count()).select_from(model).where(*where)).scalar_one()


def tab_count_figures(db, t: str, actor, perms: set[str], sections: list[str]) -> dict:
    """The tab counts `sections` names for the organisation `t`, as `actor` (holding the organisation-wide `perms`) is
    given them, at one instant and one record watermark: GET /dashboard/tab-counts below its access decision. Each count
    takes a fixed number of queries (one, or up to three for decisions), whatever the number of records."""
    now = datetime.now(timezone.utc)
    wm = current_watermark(db)
    decide_exception, decide_compensation = _may_decide(perms, actor.actor_type == "HUMAN")

    def decisions() -> dict:
        d = _decision_figures(db, t)
        return {"awaiting_attestation": d["awaiting_attestation"], "not_eligible": d["not_eligible"]["total"]}
    count = {
        "exceptions": lambda: _exception_approvals(db, t, actor.actor_id, decide_exception),
        "compensations": lambda: _compensation_approvals(db, t, actor.actor_id, decide_compensation),
        "issues": lambda: {"open": sum(_open_issue_counts(db, t).values())},
        "risk_acceptances": lambda: {"in_force": _count(db, RiskAcceptance, RiskAcceptance.tenant_id == t,
                                                        governance.in_force(RiskAcceptance, now))},
        "evidence_conflicts": lambda: {"open": _count(db, EvidenceConflict, EvidenceConflict.tenant_id == t,
                                                      EvidenceConflict.status == "OPEN")},
        "ipe_anomalies": lambda: {"undecided": sum(_undecided_anomaly_counts(db, t).values())},
        "legal_holds": lambda: {"active": evd.held_evidence_count(db, t)},
        "decisions": decisions,
        "obligations": lambda: {"adopted": _count(db, ObligationInstance, *_adopted_obligations(t))},
        "people": lambda: {"active": _count(db, Actor, Actor.tenant_id == t, Actor.status == ACCOUNT_ACTIVE,
                                            Actor.actor_type.in_(sorted(INTERACTIVE_TYPES)))},
        "invitations": lambda: {"open": _count(db, Invitation, Invitation.tenant_id == t,
                                               Invitation.status == INVITATION_PENDING)},
    }
    return utc_instants({
        "as_of": {"cell_id": wm["cell_id"], "record_seq": wm["record_seq"], "valid_at": now, "perspective": "CURRENT"},
        "counts": {s: count[s]() for s in sections},
        "rules": {s: TAB_RULES[s] for s in sections},
    })
