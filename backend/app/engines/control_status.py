"""Whether a control needs action: its latest valid control evaluation (T1 dashboard readiness, approved rule 3).

GET /controls also derives a convenience `current_state` over the last 24 hours (routers/assurance.py), unchanged. The
organisation dashboard (GET /dashboard/summary) and the Controls screen's "needs action" filter use the stored, immutable
ControlEvaluation instead (ZA-STA-001 STA-REQ-028: a current-state view references the authoritative evaluation),
chosen as follows.

  * Valid: a ControlEvaluation of the control implementation, in its organisation, made under the implementation's
    current test policy version (the highest version recorded by the record cutoff, as engines/assurance.evaluate_control
    selects it) and by the current control evaluator (codes.CONTROL_EVALUATOR_VERSION, as the engine requires before it
    reuses a stored result), for a valid-time window that has ended by the instant asked about, and known by the record
    cutoff. An evaluation under a superseded policy or an earlier evaluator does not describe the control as it is now
    configured; a window still running cannot yet be covered by evidence.
  * Latest: the most recent window end, then the newest knowledge (record cutoff), then the newest stored, then ID.
  * Needs action: the implementation is in force at the instant (valid_from <= now < valid_to) and its latest valid
    evaluation is not OPERATING (FAILING, REQUIRES_REVIEW, NOT_EVALUATED or DEGRADED), or it has none.

Read-only: one query for the whole organisation (or the given implementations), nothing derived or stored here.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from .. import codes
from ..models import ControlEvaluation, ControlTestPolicy
from ..platform import ensure_utc

OPERATING = "OPERATING"
NO_VALID_EVALUATION = "NO_VALID_EVALUATION"
# Most urgent first: how the dashboard orders the controls that need action.
PRIORITY = {"FAILING": 0, "REQUIRES_REVIEW": 1, NO_VALID_EVALUATION: 2, "NOT_EVALUATED": 3, "DEGRADED": 4}
STATES = ("OPERATING", "DEGRADED", "REQUIRES_REVIEW", "FAILING", "NOT_EVALUATED", NO_VALID_EVALUATION)
RULE = ("A control needs action when it is in force and its latest valid evaluation is not OPERATING, or it has no "
        "valid evaluation. Valid: a stored control evaluation made under the control's current test policy version and "
        "the current evaluator, for a window that has ended. Latest: the most recent window end, then the newest record "
        "cutoff. Not a 24-hour window.")


def in_force(ci, now: datetime) -> bool:
    """Whether the control implementation (a row with valid_from / valid_to) is in force at `now`."""
    return ensure_utc(ci.valid_from) <= now and (ci.valid_to is None or ensure_utc(ci.valid_to) > now)


def latest_valid_evaluations(db: Session, tenant_id: str, now: datetime, cutoff: int,
                             control_ids: Iterable[str] | None = None) -> dict:
    """control_implementation_id -> its latest valid evaluation (a row: evaluation_id, state, reason_codes, window_from,
    window_to, record_cutoff_seq, created_at), for the organisation's implementations or only `control_ids`. An
    implementation with no valid evaluation is absent."""
    P, E = ControlTestPolicy, ControlEvaluation
    ids = None if control_ids is None else sorted(set(control_ids))
    if ids == []:
        return {}
    policy_rank = func.row_number().over(partition_by=P.control_implementation_id,
                                         order_by=(P.version.desc(), P.policy_version_id))
    pq = select(P.control_implementation_id.label("ci_id"), P.policy_version_id.label("pv_id"),
                policy_rank.label("policy_rank")).where(P.tenant_id == tenant_id, P.record_seq <= cutoff)
    if ids is not None:
        pq = pq.where(P.control_implementation_id.in_(ids))
    current_policy = pq.subquery()
    evaluation_rank = func.row_number().over(
        partition_by=E.control_implementation_id,
        order_by=(E.window_to.desc(), E.record_cutoff_seq.desc(), E.created_at.desc(), E.evaluation_id.desc()))
    ranked = (select(E.control_implementation_id, E.evaluation_id, E.state, E.reason_codes, E.window_from, E.window_to,
                     E.record_cutoff_seq, E.created_at, evaluation_rank.label("evaluation_rank"))
              .join(current_policy, and_(current_policy.c.ci_id == E.control_implementation_id,
                                         current_policy.c.pv_id == E.policy_version_id,
                                         current_policy.c.policy_rank == 1))
              .where(E.tenant_id == tenant_id, E.evaluator_version == codes.CONTROL_EVALUATOR_VERSION,
                     E.window_to <= now, E.record_cutoff_seq <= cutoff)).subquery()
    rows = db.execute(select(ranked.c.control_implementation_id, ranked.c.evaluation_id, ranked.c.state,
                             ranked.c.reason_codes, ranked.c.window_from, ranked.c.window_to,
                             ranked.c.record_cutoff_seq, ranked.c.created_at)
                      .where(ranked.c.evaluation_rank == 1)).all()
    return {r.control_implementation_id: r for r in rows}


def view(row) -> dict | None:
    """The latest valid evaluation as the API shows it, or None."""
    if row is None:
        return None
    return {"evaluation_id": row.evaluation_id, "state": row.state, "reason_codes": list(row.reason_codes or []),
            "window_from": row.window_from, "window_to": row.window_to, "record_cutoff_seq": row.record_cutoff_seq,
            "created_at": row.created_at}


def state_of(row) -> str:
    return row.state if row is not None else NO_VALID_EVALUATION


def needs_action(ci, row, now: datetime) -> bool:
    return in_force(ci, now) and state_of(row) != OPERATING
