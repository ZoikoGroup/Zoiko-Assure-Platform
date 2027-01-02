# STA-ADR-07: Roll-up engine 1.1: closed obligations and evidence coverage

> Draft written by an AI assistant. It decides nothing. Status, owners and history are in [register.yaml](register.yaml).

## Context

STA-REQ-032 requires an ADR for a change of the roll-up engine. Engine 1.1 (`ZA-STA-001:rollup-1.1`, with `control-eval-1.1`) was built on 28 December 2026 and committed in `cdb38d1` without one. It changed two answers of engine 1.0:

- **Closed obligations.** After an obligation was closed, engine 1.0 no longer assessed the periods before the closure. The request failed with `NO_ACTIVE_ASSURANCE`. After a re-adoption the first interval stayed lost.
- **Evidence coverage.** In engine 1.0 a passed test proved its whole window, even where its evidence covered only part of it.

ZA-STA-001 says a roll-up "covers only the active obligation valid range" and does not say whether a closed obligation's past range counts.

## Decision drivers

- Closing a duty does not say that it never existed. History has to stay assessable.
- Missing proof must not become proven (STA-REQ-006).
- A stored snapshot must stay reproducible (TIM-REQ-015).

## Options considered

- **A. Keep engine 1.0.** Nothing to migrate. Closing an obligation removes its past from every new report, and a test proves time nobody looked at.
- **B. Count every range in which the obligation applied, and only the time evidence covers.** This is engine 1.1.
- **C. Count the closed range only on request.** Two answers for one period, depending on who asks. Not built.

## Decision

1. An obligation's past range counts for the periods in which it applied, also after a closure or a later re-adoption. A closed revision without an end date states no range, and none is assumed.
2. A passed test proves its window only where its evidence covers it. A failed test stands whatever its evidence covers.
3. The new rules have a new engine version. A snapshot of an earlier engine is reproduced by that engine's own rules, which the code keeps. An earlier engine never stores a result.

## Rationale

For point 1 the technical recommendation ZA-CTO-RESP-2026-12-14, item D8, reads "PRESERVE PRIOR APPLICABLE SEGMENTS". It is a recommendation. Open decision DEC-24, owned by the Applicability owner and the Data Architect, is not confirmed. For point 2 the basis is STA-REQ-006. No other rationale is on record.

## Positive consequences

- A closed or re-adopted obligation keeps its history in new reports.
- A gap in the evidence shows as `NOT_PROVEN`.
- Snapshots of 1.0 still reproduce.

## Negative consequences

- A period can now read `NOT_PROVEN` where engine 1.0 said `PROVEN`. Both can be in a customer's records for the same period.
- Every earlier engine has to stay in the code and be tested. No end date for that is set.

## Scope

Every assurance result computed by roll-up 1.1 or later, in every environment. Stored results of 1.0 are not changed.

## Revisit triggers

- The owners of DEC-24 answer it differently.
- The reviewed golden set of ZA-QA-001 gives another result for one of its vectors.

## Evidence

- `backend/app/engines/assurance.py`: `applicable_ranges`, `evaluate_control`; `backend/app/codes.py`: `EARLIER_ROLLUP_ENGINES`
- `backend/tests/test_closed_period_assurance_gap.py`, `backend/tests/test_evidence_period_coverage.py`, `backend/tests/test_snapshot_engine_version.py`

## Open points for the owners

1. Confirm DEC-24.
2. Set how long an earlier engine is kept.
3. Say whether customers are told when a new report differs from an older one because of the engine.
