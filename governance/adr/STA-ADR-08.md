# STA-ADR-08: Roll-up engine 1.2: only admissible proof counts

> Draft written by an AI assistant. It decides nothing. Status, owners and history are in [register.yaml](register.yaml).

## Context

STA-REQ-032 requires an ADR for a change of the roll-up engine. Engine 1.2 (`ZA-STA-001:rollup-1.2`, with `control-eval-1.2`) was built on 29 December 2026 as task ASR-01. It was not committed when this was written. An audit that day found that engine 1.1 could report `PROVEN` on proof the specification does not admit:

- evidence whose latest integrity check had failed;
- a deadline fulfilled with evidence that a test could not have used, or by an act dated in the future;
- manual uploads that filled days for which a control requires automation.

## Decision drivers

- Invalid, stale or unverified proof must not give `OPERATING` (STA-REQ-006).
- A control that requires automation must not become `OPERATING` on manual evidence alone (STA-REQ-025).
- A stored snapshot must stay reproducible (TIM-REQ-015).

## Options considered

- **A. Keep engine 1.1.** Known false `PROVEN` results stay possible.
- **B. Refuse such evidence when it is recorded, and leave the roll-up as it is.** It does not help evidence that fails its check later, or records already stored.
- **C. Judge the evidence in the roll-up, with one rule for tests and deadlines.** This is engine 1.2. New fulfilments are also checked when they are recorded.

## Decision

1. Evidence whose latest integrity check failed is invalid and proves nothing. Evidence never checked is not treated as failed.
2. The evidence of a deadline has to be admissible as a test's has. Its reasons are reported and it is a dependency of the result. An act dated after the evaluation is not done yet.
3. Where automation is `REQUIRED`, manual evidence covers no part of the period.
4. Snapshots of 1.0 and 1.1 are reproduced by their own rules, as [STA-ADR-07](STA-ADR-07.md) describes.

## Rationale

Points 1 to 3 apply STA-REQ-006, STA-REQ-025 and ZA-STA-001 §05, §13 and §14. The evidence owner has not reviewed the reading. No other rationale is on record.

## Positive consequences

- Damaged, inadmissible or future-dated proof no longer gives `PROVEN`.
- The result names the evidence and the reason.

## Negative consequences

- Some obligations that read `PROVEN` under 1.1 now read `NOT_PROVEN` or `REQUIRES_REVIEW`.
- A control that requires automation shows a gap for each day its system did not report, even with a manual record of that day.
- A third set of rules has to be kept and tested.

## Scope

Every assurance result computed by roll-up 1.2 or later, in every environment. Stored results of 1.0 and 1.1 are not changed.

## Revisit triggers

- The evidence review finds a kind of evidence that should count and does not, or the reverse.
- The reviewed golden set of ZA-QA-001 gives another result for one of its vectors.

## Evidence

- `backend/app/engines/assurance.py`: `evidence_standing`, `automated_rows`; `backend/app/codes.py`: `ROLLUP_ENGINE_VERSION`
- `backend/tests/test_admissible_proof.py`

## Open points for the owners

1. Review of the evidence rules by the Evidence Lead.
2. Should evidence that was never checked count?
3. Should a comparison of two results name a failed integrity check as the cause? It does not today.
