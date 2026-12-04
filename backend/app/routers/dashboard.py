"""Executive exposure & readiness views (PRD §12, ZA-STA-001 §22 anti-misrepresentation rules)."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from ..engines import evidence as evd
from ..models import (ApplicabilityDetermination, ApplicabilityEvaluation, AssuranceSnapshot, ConnectorDefinition,
                      EvidenceArtifact, FactRequest, Issue, LegalEntity, ObligationDefinition, ObligationInstance,
                      ObligationOccurrence, OutboxEvent, Subject, TenantLedgerHead, TestRun)
from ..platform import current_watermark, ensure_utc, utc_instants
from ..security import DOSSIER_READ, Ctx, authorize

router = APIRouter()


def _open_issues(t: str) -> tuple:
    return Issue.tenant_id == t, Issue.state.notin_(["CLOSED", "CANCELLED"])


def _open_fact_requests(t: str) -> tuple:
    return FactRequest.tenant_id == t, FactRequest.status.in_(["OPEN", "IN_PROGRESS"])


@router.get("/dashboard")
def dashboard(ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    # Each table is read once for the whole view rather than once per entity, obligation or evidence artifact (which
    # grew with the tenant's data); every figure is computed as before.
    db, t = ctx.db, ctx.tenant
    now = datetime.now(timezone.utc)
    obls = db.execute(select(ObligationInstance).where(ObligationInstance.tenant_id == t,
                                                       ObligationInstance.record_to_seq.is_(None))).scalars().all()
    latest = _latest_snapshots(db, t)
    # UNCERTAIN applicability (STA-REQ-031) is each subject and definition whose latest evaluation is UNCERTAIN, counted
    # once, from the same latest evaluations as applicability_outcomes below; never every UNCERTAIN evaluation recorded.
    evaluations = _latest_evaluations(db, t)
    uncertain: dict[str | None, int] = {}
    for ev in evaluations:
        if ev.outcome == "UNCERTAIN":
            uncertain[ev.entity_id] = uncertain.get(ev.entity_id, 0) + 1
    ents = db.execute(select(LegalEntity).where(LegalEntity.tenant_id == t)).scalars().all()
    by_entity = []
    totals = {"PROVEN": 0, "NOT_PROVEN": 0, "FAILING": 0, "REQUIRES_REVIEW": 0, "NO_SNAPSHOT": 0}
    for e in ents:
        counts = {k: 0 for k in totals}
        adopted = [o for o in obls if o.entity_id == e.entity_id and o.lifecycle == "ADOPTED"]
        for o in adopted:
            s = latest.get(o.lineage_id)
            counts[s.state if s else "NO_SNAPSHOT"] += 1
        for k, v in counts.items():
            totals[k] += v
        by_entity.append({"entity_id": e.entity_id, "legal_name": e.legal_name, "country": e.country, "home_cell_id": e.home_cell_id,
                          "denominator": len(adopted), "assurance_counts": counts, "uncertain_evaluations": uncertain.get(e.entity_id, 0)})
    dets = db.execute(select(ApplicabilityDetermination).where(ApplicabilityDetermination.tenant_id == t,
                                                               ApplicabilityDetermination.record_to_seq.is_(None))).scalars().all()
    # The evidence figures need three columns, not whole artifact rows.
    arts = db.execute(select(EvidenceArtifact.evidence_id, EvidenceArtifact.valid_until, EvidenceArtifact.coverage_from)
                      .where(EvidenceArtifact.tenant_id == t)).all()
    lcs = evd.lifecycles(db, t, arts)
    ev_cond = {}
    for a in arts:
        c = evd.condition_from(a, lcs[a.evidence_id], now)
        ev_cond[c] = ev_cond.get(c, 0) + 1
    head = db.get(TenantLedgerHead, t)
    issues = db.execute(select(Issue).where(*_open_issues(t))).scalars().all()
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
        "as_of": {**current_watermark(db), "valid_at": now, "perspective": "CURRENT"},
        "denominator_rule": "Counts cover ADOPTED applicable obligations for the tenant; UNCERTAIN applicability is reported separately, never silently excluded.",
        "assurance_totals": totals, "by_entity": by_entity,
        "determinations": {s: sum(1 for d in dets if d.state == s) for s in ("PROPOSED", "IN_REVIEW", "ADOPTED", "REJECTED")}
        | {"needs_review": sum(1 for d in dets if d.needs_review)},
        "open_fact_requests": db.query(FactRequest).filter(*_open_fact_requests(t)).count(),
        "obligation_occurrences": {
            "unfulfilled": len(unfulfilled), "overdue": sum(1 for due in unfulfilled if ensure_utc(due) <= now),
            "rule": "Recorded occurrences of ADOPTED obligations with no fulfilment recorded; overdue = due time has "
                    "passed. Counts of records, not an assurance state."},
        "evidence_conditions": ev_cond,
        "ledger": {"head_seq": head.current_seq if head else 0, "last_checkpointed_seq": head.last_checkpointed_seq if head else 0,
                   "last_verified_seq": head.last_verified_seq if head else 0},
        "open_issues": {"total": len(issues), "by_severity": {s: sum(1 for i in issues if i.severity == s)
                                                              for s in ("CRITICAL", "HIGH", "MEDIUM", "LOW")}},
        "connectors": [{"name": c.name, "certification": c.certification, "release": c.release_availability,
                        "runtime_health": c.runtime_health} for c in db.execute(select(ConnectorDefinition)).scalars()],
        **_trends(db, t, arts, obls, latest, evaluations),
        "language_note": "Assure reports evidential states against named requirement versions and periods — never an unqualified compliance claim.",
        "provenance": _provenance(obls, latest, evaluations),
    })


def _provenance(obls: list[ObligationInstance], latest: dict[str, AssuranceSnapshot], evaluations: list) -> dict:
    """The authoritative records the derived states above were computed from (ZA-STA-001 STA-REQ-028: "Current-state
    caches MUST reference the authoritative immutable evaluation/snapshot ID and watermark and MUST NOT become independent
    authority"; §12 "carries its ID/watermark"; ZA-TIM-001 TIM-REQ-030: the temporal model's own coordinates, no local
    "as of"). Read from exactly the rows the figures used, so every reference is the record behind a displayed state:

      * assurance_states: one entry per current obligation (obligations[].state / period / period_split_pct, and, for the
        ADOPTED ones, by_entity[].assurance_counts and assurance_totals): its latest snapshot (_latest_snapshots) with
        the snapshot's ID, record cutoff (its knowledge watermark, a record_seq of this cell), stored perspective, valid
        period and creation time, or null with state null when it has none (counted NO_SNAPSHOT when ADOPTED).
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
                              "state": latest[o.lineage_id].state if o.lineage_id in latest else None,
                              "snapshot": snapshot_ref(latest.get(o.lineage_id))}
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


def _latest_evaluations(db, t: str) -> list:
    """The latest evaluation of each subject and obligation definition of the tenant (its ID, subject, definition,
    entity, outcome, effective_at, record cutoff and record_seq), from one query that returns those rows only, ordered
    by subject then definition.

    The latest is the evaluation made with the newest knowledge, ordered exactly as engines/applicability.latest_evaluation
    orders it for the determination, the fact-change impact and the rule-publication impact: the highest record cutoff,
    then the highest record_seq (each persisted evaluation takes its own value from the cell's record sequence, so there is
    no tie). An evaluation requested later at an earlier record cutoff is history ("what did Assure know then?",
    TIM-REQ-006), never the current applicability."""
    rank = func.row_number().over(
        partition_by=(ApplicabilityEvaluation.subject_id, ApplicabilityEvaluation.obligation_definition_id),
        order_by=(ApplicabilityEvaluation.record_cutoff_seq.desc(), ApplicabilityEvaluation.record_seq.desc()))
    E = ApplicabilityEvaluation
    ranked = select(E.evaluation_id, E.subject_id, E.obligation_definition_id, E.entity_id, E.outcome, E.effective_at,
                    E.record_cutoff_seq, E.record_seq, rank.label("latest_rank")).where(E.tenant_id == t).subquery()
    return db.execute(select(ranked.c.evaluation_id, ranked.c.subject_id, ranked.c.obligation_definition_id,
                             ranked.c.entity_id, ranked.c.outcome, ranked.c.effective_at, ranked.c.record_cutoff_seq,
                             ranked.c.record_seq).where(ranked.c.latest_rank == 1)
                      .order_by(ranked.c.subject_id, ranked.c.obligation_definition_id)).all()


def _latest_snapshots(db, t: str) -> dict[str, AssuranceSnapshot]:
    """Each obligation lineage's newest assurance snapshot, from one query, in the order the obligation register and the
    assurance engine use for "latest" (routers/assurance register; engines/assurance prior snapshot): created_at, then
    snapshot ID, both descending. Ordered on created_at alone, two snapshots of one lineage created at the same instant
    were chosen by physical row order."""
    latest: dict[str, AssuranceSnapshot] = {}
    for s in db.execute(select(AssuranceSnapshot).where(AssuranceSnapshot.tenant_id == t)
                        .order_by(AssuranceSnapshot.created_at.desc(), AssuranceSnapshot.snapshot_id.desc())).scalars():
        latest.setdefault(s.obligation_lineage_id, s)
    return latest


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


def _trends(db, t: str, arts: list, obls: list[ObligationInstance], latest: dict[str, AssuranceSnapshot],
            evaluations: list) -> dict:
    """Chart series for the overview. Counts only — never a blended compliance score. Reuses the artifacts, current
    obligations, newest snapshots and latest evaluations the dashboard already read, and reads only the columns the
    charts count."""
    months = _months(6)
    ev = {m: 0 for m in months}
    for a in arts:
        k = ensure_utc(a.coverage_from).strftime("%Y-%m") if a.coverage_from else None
        if k in ev:
            ev[k] += 1
    tr = {m: {"PASS": 0, "FAIL": 0, "OTHER": 0} for m in months}
    for occurred_at, result in db.execute(select(TestRun.occurred_at, TestRun.result).where(TestRun.tenant_id == t)):
        k = ensure_utc(occurred_at).strftime("%Y-%m")
        if k in tr:
            tr[k]["PASS" if result == "PASS" else "FAIL" if result in ("FAIL", "ERROR") else "OTHER"] += 1
    outcomes = {"APPLIES": 0, "DOES_NOT_APPLY": 0, "UNCERTAIN": 0}
    for latest_ev in evaluations:  # the latest evaluation of each subject and definition (_latest_evaluations)
        outcomes[latest_ev.outcome] = outcomes.get(latest_ev.outcome, 0) + 1
    defs = {d.obligation_definition_id: d for d in db.execute(select(ObligationDefinition).where(
        ObligationDefinition.obligation_definition_id.in_({o.obligation_definition_id for o in obls}))).scalars()}
    subjects = {s.subject_id: s for s in db.execute(select(Subject).where(Subject.subject_id.in_({o.subject_id for o in obls}))).scalars()}
    obligations = []
    for o in obls:
        od = defs[o.obligation_definition_id]
        s = latest.get(o.lineage_id)
        split = None
        if s:
            total = (ensure_utc(s.period_to) - ensure_utc(s.period_from)).total_seconds() or 1
            split = {}
            for seg in s.segments:
                a, b = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in seg["segment_range"])
                split[seg["assurance_state"]] = split.get(seg["assurance_state"], 0) + round((b - a).total_seconds() / total * 100, 1)
        obligations.append({"lineage_id": o.lineage_id, "title": od.title, "key": od.key,
                            "subject": subjects[o.subject_id].display_name, "lifecycle": o.lifecycle,
                            "state": s.state if s else None, "period": [s.period_from, s.period_to] if s else None,
                            "period_split_pct": split})
    recent = [{"event_type": e.event_type, "aggregate_type": e.aggregate_type, "aggregate_id": e.aggregate_id,
               "record_seq": e.record_seq, "at": e.available_at}
              for e in db.execute(select(OutboxEvent).where(OutboxEvent.tenant_id == t)
                                  .order_by(OutboxEvent.record_seq.desc()).limit(8)).scalars()]
    return {"evidence_by_coverage_month": [{"month": m, "count": ev[m]} for m in months],
            "test_runs_by_month": [{"month": m, **tr[m]} for m in months],
            "applicability_outcomes": outcomes, "obligations": obligations, "recent_events": recent}
