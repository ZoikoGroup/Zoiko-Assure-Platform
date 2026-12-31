"""Which assurance result is an obligation's current one: one selection for every screen that shows a status (dashboard,
obligation register, assurance periods, obligation dossier, package builder and the assistant).

"Current" means current on both time axes (ZA-TIM-001 §01 CURRENT: "valid_at = now/today; known_at = latest committed
record watermark"; decision of 29 December 2026). The two are resolved independently, once per answer, and every answer
echoes them (TIM §16, TIM-REQ-017):

  * Which period? The one that contains today: period_from <= valid_at < period_to, in UTC (TIM §02, half-open). Never the
    period frozen last, the one with the newest records, the one that ends last or the last completed one. A period that
    has ended is history and one that has not begun is not in effect yet; neither is ever taken instead. An obligation
    with no snapshot of a period containing today has no current status: it is not assessed (NO_SNAPSHOT).
  * Which snapshot of it? The newest frozen one, by the knowledge it was computed from (record cutoff), that states what
    Assure knows now (asr.CURRENT_PERSPECTIVES). A look-back (AS_KNOWN_THEN, CUSTOM_BITEMPORAL) answers what was known
    at another moment and is never taken, however recently it was made (TIM-REQ-006).
  * Is it still true at the latest watermark? A snapshot keeps its answer for ever; records made since can overtake it
    (STA §15 SUPERSEDED_FOR_CURRENT_VIEW "Newer knowledge or recalculation exists; old snapshot remains historical"). One
    that is overtaken, altered, or made by an earlier engine states no current status: the status is then unknown until a
    new snapshot is frozen, and is never the old snapshot's (STA-REQ-028: "MUST NOT become independent authority").

Different periods can contain today, such as a quarter and its year. Neither the documents nor the decision say which one
is then the current period, so none is chosen: there is no current status, and the answer names the periods
(PERIOD_AMBIGUOUS; TIM §16 "FAIL CLOSED ON TIME AMBIGUITY").

Nothing is written: the snapshots stay as they are, and stay listed as history (TIM §10 stale_indicator "MUST NOT mutate
historical snapshot contents").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import BigInteger, and_, cast, func, or_, select, union_all
from sqlalchemy.orm import Session

from .. import codes
from ..db import CELL_ID
from ..models import (AssuranceSnapshot, Compensation, CompensationEvent, ControlDefinition, ControlEvaluation,
                      ControlImplementation, ControlTestPolicy, EvidenceArtifact, EvidenceConflictEvent, ExceptionEvent,
                      ExceptionRecord, ObligationInstance, ObligationOccurrence, ObligationOccurrenceEvent, OutboxEvent,
                      SatisfactionExpressionVersion, Subject, TestDefinition, TestRun)
from ..platform import current_watermark, ensure_utc, utc_instants
from . import assurance as asr
from .satisfaction import hash_intact

# Counted beside the four assurance states; never one of them.
NOT_CURRENT, NO_SNAPSHOT, PERIOD_AMBIGUOUS = "NOT_CURRENT", "NO_SNAPSHOT", "PERIOD_AMBIGUOUS"
ALTERED = "its content no longer matches its recorded hash"
OVERTAKEN = "records it rests on have changed since"
_BATCH = 1000  # IDs in one statement
_ACTOR = "system"  # who a persisted snapshot would name; nothing is stored here


@dataclass(frozen=True)
class CurrentAssurance:
    """An obligation's assurance at ``valid_at``, as known at record sequence ``known_at``: the newest snapshot of the
    period containing ``valid_at`` (None: there is none, or ``periods`` lists the several that do), and why there is no
    current state to read from it (None: there is one, or nothing was assessed)."""
    valid_at: datetime
    known_at: int
    snapshot: AssuranceSnapshot | None = None
    not_current_because: str | None = None
    periods: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def state(self) -> str | None:
        """The current assurance state, or None when there is none to state."""
        return self.snapshot.state if self.snapshot is not None and self.not_current_because is None else None

    @property
    def status(self) -> str:
        """The state, or why there is none: NOT_CURRENT, NO_SNAPSHOT or PERIOD_AMBIGUOUS."""
        if self.periods:
            return PERIOD_AMBIGUOUS
        return NO_SNAPSHOT if self.snapshot is None else self.state or NOT_CURRENT

    def view(self) -> dict:
        """As every endpoint answers it, its instants in UTC (ZA-API-001 §03)."""
        s = self.snapshot
        return utc_instants({
            "status": self.status, "state": self.state, "snapshot_id": s and s.snapshot_id, "period_from": s and s.period_from,
            "period_to": s and s.period_to, "perspective": s and s.perspective, "record_cutoff_seq": s and s.record_cutoff_seq,
            "created_at": s and s.created_at, "not_current_because": self.not_current_because, "valid_at": self.valid_at,
            "record_watermark": {"cell_id": CELL_ID, "record_seq": self.known_at}})


class CurrentByLineage(dict):
    """{lineage: CurrentAssurance}. A lineage with no snapshot of a period containing ``valid_at`` is not a key; asking for
    it answers that it is not assessed. ``last_frozen``: each lineage's newest snapshot of what Assure knows now, of
    whatever period: the last thing frozen, a record. It is never an obligation's status."""

    def __init__(self, valid_at: datetime, known_at: int):
        super().__init__()
        self.valid_at, self.known_at = valid_at, known_at
        self.last_frozen: dict[str, AssuranceSnapshot] = {}

    def __missing__(self, lineage: str) -> CurrentAssurance:
        return CurrentAssurance(self.valid_at, self.known_at)


def current_assurance(db: Session, tenant_id: str, lineage_ids: list[str] | None = None, explain: bool = False,
                      valid_at: datetime | None = None, known_at: int | None = None) -> CurrentByLineage:
    """Each obligation lineage's current assurance, for the whole organisation or ``lineage_ids``. ``valid_at`` and
    ``known_at``: now and the latest committed record sequence, unless the caller has already resolved them.

    Whether a snapshot is still true is asr.not_current_because's to say, which computes the period again: far too slow
    for every obligation of a register. So the records made since the snapshots are read once for all of them. A snapshot
    that none of them can affect is current; one whose own records changed is overtaken; only where neither is certain is
    it computed again. ``explain``: compute an overtaken one again too, for the exact reason (one obligation's dossier)."""
    valid_at = ensure_utc(valid_at) if valid_at is not None else datetime.now(timezone.utc)
    # Read before the snapshots, and they before the records made since: one committed in between is then seen, never missed.
    known_at = known_at if known_at is not None else current_watermark(db)["record_seq"]
    out = CurrentByLineage(valid_at, known_at)
    of_period: dict[str, list[AssuranceSnapshot]] = {}
    for s, last in _newest(db, tenant_id, lineage_ids, valid_at, known_at):
        if last == 1:
            out.last_frozen[s.obligation_lineage_id] = s
        if ensure_utc(s.period_from) <= valid_at < ensure_utc(s.period_to):
            of_period.setdefault(s.obligation_lineage_id, []).append(s)
    for lineage, found in of_period.items():
        if len(found) > 1:
            periods = tuple(sorted((ensure_utc(s.period_from), ensure_utc(s.period_to)) for s in found))
            out[lineage] = CurrentAssurance(valid_at, known_at, None, "more than one assessed period contains today ("
                                            + "; ".join(f"{a:%Y-%m-%d} to {b:%Y-%m-%d}" for a, b in periods) + ")", periods)
    newest = [found[0] for found in of_period.values() if len(found) == 1]
    why = {s.snapshot_id: _not_current_by_itself(db, s) for s in newest}
    candidates = [s for s in newest if why[s.snapshot_id] is None]
    if candidates:
        overtaken, unclear = _affected(db, tenant_id, candidates, lineage_ids, valid_at)
        for s in candidates:
            if s.snapshot_id in overtaken:
                why[s.snapshot_id] = (asr.not_current_because(db, s, _ACTOR, valid_at) if explain else None) or OVERTAKEN
            elif s.snapshot_id in unclear:
                why[s.snapshot_id] = asr.not_current_because(db, s, _ACTOR, valid_at)
    out.update({s.obligation_lineage_id: CurrentAssurance(valid_at, known_at, s, why[s.snapshot_id]) for s in newest})
    return out


def _newest(db: Session, tenant_id: str, lineage_ids: list[str] | None, valid_at: datetime, known_at: int) -> list:
    """(snapshot, its place among all of its lineage's, newest first) of each lineage's newest snapshot of every period
    that contains ``valid_at`` and of its newest of all, among the frozen ones of current knowledge."""
    S = AssuranceSnapshot
    scope = [S.tenant_id == tenant_id, S.lifecycle == "FROZEN", S.perspective.in_(asr.CURRENT_PERSPECTIVES),
             S.record_cutoff_seq <= known_at]
    if lineage_ids is not None:
        scope.append(S.obligation_lineage_id.in_(lineage_ids))

    def place(*per):
        return func.row_number().over(partition_by=per, order_by=(
            S.record_cutoff_seq.desc(), S.created_at.desc(), S.snapshot_id.desc()))
    ranked = select(S.snapshot_id, place(S.obligation_lineage_id).label("of_all"),
                    place(S.obligation_lineage_id, S.period_from, S.period_to).label("of_period")).where(*scope).subquery()
    return db.execute(select(S, ranked.c.of_all).join(ranked, ranked.c.snapshot_id == S.snapshot_id).where(
        S.tenant_id == tenant_id, or_(ranked.c.of_all == 1, and_(
            ranked.c.of_period == 1, S.period_from <= valid_at, S.period_to > valid_at)))
        .order_by(S.snapshot_id)).all()


def not_current_because(db: Session, s: AssuranceSnapshot) -> str | None:
    """Why this snapshot is not the obligation's current assurance for its period, exactly (None: it is). For one that is
    about to be relied on; the caller holds the record sequence (platform.lock_record_seq)."""
    return asr.not_current_because(db, s, _ACTOR) if asr.snapshot_intact(s) else ALTERED


def control_not_current_because(db: Session, e: ControlEvaluation) -> str | None:
    """The same for a control evaluation and its window: it is evaluated again from everything recorded now, and stands
    when the answer is the same one from the same test runs and evidence."""
    if e.evaluator_version != codes.CONTROL_EVALUATOR_VERSION:
        return f"it was computed by an earlier evaluator ({e.evaluator_version})"
    ci = db.get(ControlImplementation, e.control_implementation_id)
    try:
        now = asr.evaluate_control(db, ci, e.window_from, e.window_to, current_watermark(db)["record_seq"], persist=False)
    except HTTPException:  # the control's configuration is invalid
        return "its result cannot be computed from the records as they are now"
    if now["state"] != e.state:
        return f"the control is {now['state']} now, not {e.state}"
    same = now["policy_version_id"] == e.policy_version_id and asr._jsonable(now["tests"]) == (e.inputs or {}).get("tests")
    return None if same else OVERTAKEN


def _not_current_by_itself(db: Session, s: AssuranceSnapshot) -> str | None:
    if s.rollup_engine_version != codes.ROLLUP_ENGINE_VERSION:
        return asr.not_current_because(db, s, _ACTOR)  # says so without computing anything
    return None if asr.snapshot_intact(s) else ALTERED


def _affected(db: Session, tenant_id: str, snaps: list[AssuranceSnapshot], lineage_ids: list[str] | None,
              now: datetime) -> tuple[set[str], set[str]]:
    """(overtaken, unclear) among ``snaps``, by the records made after each one's cutoff, over everything
    asr.compute_snapshot reads. In a fixed number of statements, however many snapshots there are.

    Overtaken: a record the snapshot names changed, one it would name was added (its dependency manifest differs), or a
    new boundary splits one of its segments. Unclear: a record that can, but need not, change the answer, such as a
    decision on an exception. A snapshot in neither set gives the same answer from the same records now. Test runs, control
    implementations, their policies and expressions are only ever added, so they matter when they are new; what happens
    to an evidence item, a compensation, an exception or an occurrence afterwards is read from its events."""
    since = min(s.record_cutoff_seq for s in snaps)
    of_lineage = {s.obligation_lineage_id: s for s in snaps}
    overtaken: set[str] = set()
    unclear: set[str] = set()

    def lineages(column) -> list:
        return [] if lineage_ids is None else [column.in_(lineage_ids)]

    # ---- the obligation's own records
    O, E, C, CE, OC, OE = (ObligationInstance, SatisfactionExpressionVersion, Compensation, CompensationEvent,
                           ObligationOccurrence, ObligationOccurrenceEvent)
    own = [(O.lineage_id, O.record_from_seq, O), (O.lineage_id, O.record_to_seq, O), (E.obligation_lineage_id, E.record_seq, E),
           (C.obligation_lineage_id, C.record_seq, C), (OC.obligation_lineage_id, OC.record_seq, OC)]
    events = [(CE.obligation_lineage_id, CE.record_seq, CE), (OE.obligation_lineage_id, OE.record_seq, OE)]
    for rows, found in ((own, overtaken), (events, unclear)):
        for lineage, seq in db.execute(union_all(*(
                select(lin.label("lineage"), cast(at, BigInteger).label("seq")).where(
                    model.tenant_id == tenant_id, at > since, *lineages(lin)) for lin, at, model in rows))):
            s = of_lineage.get(lineage)
            if s is not None and seq > s.record_cutoff_seq:
                found.add(s.snapshot_id)
    # The one answer that time alone changes: an unfulfilled occurrence is pending until it is due, then missed; one whose
    # fulfilment was recorded with a date still to come is pending until then.
    oldest = min(ensure_utc(s.created_at) for s in snaps)
    for lineage, *instants in db.execute(select(OC.obligation_lineage_id, OC.due_at, OC.fulfilled_at).where(
            OC.tenant_id == tenant_id, or_(*(and_(t <= now, t > oldest) for t in (OC.due_at, OC.fulfilled_at))),
            *lineages(OC.obligation_lineage_id))):
        s = of_lineage.get(lineage)
        if s is not None and any(t is not None and ensure_utc(s.created_at) < ensure_utc(t) <= now for t in instants):
            unclear.add(s.snapshot_id)

    # ---- the controls its expressions name
    keys: dict[str, set[str]] = {s.snapshot_id: set() for s in snaps}
    for e in db.execute(select(E).where(E.tenant_id == tenant_id, *lineages(E.obligation_lineage_id))).scalars():
        s = of_lineage.get(e.obligation_lineage_id)
        if s is None:
            continue
        if not hash_intact(e):
            unclear.add(s.snapshot_id)
            continue
        keys[s.snapshot_id] |= asr._control_keys(e.ast)
    users: dict[str, list[AssuranceSnapshot]] = {}
    for s in snaps:
        for k in keys[s.snapshot_id]:
            users.setdefault(k, []).append(s)
    impls = {s.snapshot_id: set((s.dependency_manifest or {}).get("control_implementations") or []) for s in snaps}
    subjects = {rev: subject for rev, subject in db.execute(select(O.revision_id, O.subject_id).where(
        O.tenant_id == tenant_id, *lineages(O.lineage_id)))}

    segments = {s.snapshot_id: [(*(_instant(x) for x in seg["segment_range"]), seg) for seg in s.segments or []] for s in snaps}

    def inside(s, *instants) -> list[datetime]:
        """Those that fall inside one of its segments (ZA-TIM-001 §9: every boundary creates a segment)."""
        at = [ensure_utc(t) for t in instants if t is not None]
        return [t for t in at if any(a < t < b for a, b, _ in segments[s.snapshot_id])]
    # snapshot -> control key -> instants inside its segments that a new record of another subject's control adds
    splits: dict[str, dict[str, set[datetime]]] = {}

    def split(s, key: str, *instants) -> None:
        if found := inside(s, *instants):
            splits.setdefault(s.snapshot_id, {}).setdefault(key, set()).update(found)

    CI, CP, CD, TD, R, X, XE = (ControlImplementation, ControlTestPolicy, ControlDefinition, TestDefinition, TestRun,
                                ExceptionRecord, ExceptionEvent)
    of_control = and_(CD.control_definition_id == CI.control_definition_id, CI.tenant_id == tenant_id)
    for ci, key, subject_type, entity in db.execute(
            select(CI, CD.key, Subject.subject_type, Subject.entity_id).select_from(CI).join(CD, of_control)
            .outerjoin(Subject, and_(Subject.subject_id == CI.subject_id, Subject.tenant_id == tenant_id))
            .where(CI.tenant_id == tenant_id, CI.record_seq > since)):
        for s in users.get(key, ()):
            # Its subject's own, or its legal entity's (asr._leaf_subject_ids): a leaf may evaluate it from now on.
            candidate = ci.subject_id == subjects.get(s.obligation_revision_id) or (
                subject_type == "LEGAL_ENTITY" and entity == s.entity_id)
            if ci.record_seq > s.record_cutoff_seq:
                split(s, key, ci.valid_from, ci.valid_to)
                if candidate:
                    unclear.add(s.snapshot_id)
    for impl, key, seq in db.execute(select(CP.control_implementation_id, CD.key, CP.record_seq).select_from(CP).join(
            CI, CI.control_implementation_id == CP.control_implementation_id).join(CD, of_control).where(
            CP.tenant_id == tenant_id, CP.record_seq > since)):
        for s in users.get(key, ()):
            if seq > s.record_cutoff_seq and impl in impls[s.snapshot_id]:
                unclear.add(s.snapshot_id)

    # ---- the test runs of those controls, and the evidence they name
    def runs_of(*where):
        return db.execute(select(R.window_from, R.window_to, R.evidence_ids, R.record_seq, CI.control_implementation_id, CD.key)
                          .select_from(R).join(TD, TD.test_definition_id == R.test_definition_id)
                          .join(CP, CP.policy_version_id == TD.policy_version_id)
                          .join(CI, CI.control_implementation_id == CP.control_implementation_id).join(CD, of_control)
                          .where(R.tenant_id == tenant_id, *where)).all()

    def spans_of(runs) -> dict[str, tuple]:
        """The instants at which each evidence item of ``runs`` starts and ends to prove something."""
        A, out = EvidenceArtifact, {}
        ids = sorted({ev for r in runs for ev in r.evidence_ids or []})
        for i in range(0, len(ids), _BATCH):
            for ev, *span in db.execute(select(A.evidence_id, A.valid_until, A.coverage_from, A.coverage_to).where(
                    A.tenant_id == tenant_id, A.evidence_id.in_(ids[i:i + _BATCH]))):
                out[ev] = span
        return out

    def boundaries(r, spans) -> list:
        return [r.window_from, r.window_to, *(t for ev in r.evidence_ids or [] for t in spans.get(ev, ()))]
    added: list[tuple] = []  # (snapshot, run) of runs it would not name
    for r in runs_of(R.record_seq > since):
        for s in users.get(r.key, ()):
            if r.record_seq <= s.record_cutoff_seq or s.snapshot_id in overtaken:
                continue
            # A run of its own control in a segment that evaluated it: the snapshot would name it now
            # (asr.evaluate_control takes every run whose window overlaps the segment).
            if r.control_implementation_id in impls[s.snapshot_id] and any(
                    ensure_utc(r.window_from) < b and ensure_utc(r.window_to) > a and any(
                        leaf.get("control_implementation_id") == r.control_implementation_id
                        for leaf in seg.get("leaf_evaluations") or []) for a, b, seg in segments[s.snapshot_id]):
                overtaken.add(s.snapshot_id)
            else:
                added.append((s, r))
    added = [(s, r) for s, r in added if s.snapshot_id not in overtaken]
    spans = spans_of({id(r): r for _, r in added}.values())
    for s, r in added:
        split(s, r.key, *boundaries(r, spans))

    # A new instant splits the segment it falls in, unless the segment was split there already. Two such parts with the
    # same result are stored as one segment that says how many it was made from; the controls' earlier records say where.
    of_snapshot = {s.snapshot_id: s for s in snaps if s.snapshot_id in splits and s.snapshot_id not in overtaken}
    if of_snapshot:
        used = sorted({k for sid in of_snapshot for k in keys[sid]})
        upto = max(s.record_cutoff_seq for s in of_snapshot.values())
        earlier = runs_of(R.record_seq <= upto, CD.key.in_(used))
        spans = spans_of(earlier)
        known: dict[str, list[tuple[int, list]]] = {}  # control key -> (record sequence, instants) of its records
        for r in earlier:
            known.setdefault(r.key, []).append((r.record_seq, boundaries(r, spans)))
        for key, seq, *valid in db.execute(select(CD.key, CI.record_seq, CI.valid_from, CI.valid_to).select_from(CI).join(
                CD, of_control).where(CI.record_seq <= upto, CD.key.in_(used))):
            known.setdefault(key, []).append((seq, valid))
        for sid, s in of_snapshot.items():
            before = {t for k in keys[sid] for seq, at in known.get(k, ()) if seq <= s.record_cutoff_seq for t in inside(s, *at)}
            for t in set().union(*splits[sid].values()) - before:
                [(a, b, seg)] = [x for x in segments[sid] if x[0] < t < x[1]]
                hidden = sum(a < x < b for x in before)
                # Fewer than the segment was made from: something else split it too, perhaps at this very instant.
                (overtaken if hidden == seg.get("coalesced_from", 1) - 1 else unclear).add(sid)

    # ---- exceptions on the obligation or on a control its leaves can evaluate
    for made in (X, XE):  # the exception itself, and what was decided about it
        q = select(X.target_id, CD.key, X.valid_from, X.valid_to, made.record_seq).select_from(X)
        if made is XE:
            q = q.join(XE, and_(XE.exception_id == X.exception_id, XE.tenant_id == tenant_id))
        q = q.outerjoin(CI, and_(CI.control_implementation_id == X.target_id, CI.tenant_id == tenant_id)).outerjoin(
            CD, CD.control_definition_id == CI.control_definition_id)
        for ref, key, valid_from, valid_to, seq in db.execute(q.where(X.tenant_id == tenant_id, made.record_seq > since)):
            s = of_lineage.get(ref)
            for s in ([s] if s is not None else users.get(key, ())):
                if seq > s.record_cutoff_seq and (ref == s.obligation_lineage_id or ref in impls[s.snapshot_id]
                                                  or (made is X and inside(s, valid_from, valid_to))):
                    unclear.add(s.snapshot_id)

    # ---- the evidence it rests on: withdrawn, erased, checked or disputed since
    rests_on: dict[str, list[AssuranceSnapshot]] = {}
    for s in snaps:
        for ev in (s.dependency_manifest or {}).get("evidence") or []:
            rests_on.setdefault(ev, []).append(s)
    V = EvidenceConflictEvent
    changed = [(ev, seq) for ev, seq in db.execute(select(OutboxEvent.aggregate_id, OutboxEvent.record_seq).where(
        OutboxEvent.tenant_id == tenant_id, OutboxEvent.aggregate_type == "EvidenceArtifact",
        OutboxEvent.event_type.in_(sorted([*asr.LIFECYCLE_OUTBOX_EVENTS.values(), asr.INTEGRITY_OUTBOX_EVENT])),
        OutboxEvent.record_seq > since))]
    changed += [(ev, seq) for members, seq in db.execute(select(V.member_evidence_ids, V.record_seq).where(
        V.tenant_id == tenant_id, V.record_seq > since)) for ev in members or []]
    for ev, seq in changed:
        for s in rests_on.get(ev, ()):
            if seq > s.record_cutoff_seq:
                unclear.add(s.snapshot_id)
    return overtaken, unclear - overtaken


def _instant(v: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(v.replace("Z", "+00:00")))
