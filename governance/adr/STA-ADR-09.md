# STA-ADR-09: Which assurance result is the current one

> Draft written by an AI assistant. It decides nothing. Status, owners and history are in [register.yaml](register.yaml).

## Context

An obligation has many frozen snapshots, of different periods and made at different times. The dashboard, the register, the dossier and the package builder each need one answer to "what is its status now?". Before 29 December 2026 screens could show the newest snapshot, even when it was a look-back or covered a period that had ended.

ZA-TIM-001 §01 defines CURRENT as valid now and known at the latest record. STA-REQ-028 says a cached state must not become an authority of its own. Neither says how to choose among periods.

The rule below was built on 29 December 2026 (commit `cdb38d1`) on the project team's instruction. No approval by the owners is on record.

## Decision drivers

- Every screen must state the same status.
- An old result must not look like a present one.
- Where the documents give no rule, the answer must say so instead of guessing.

## Options considered

- **A. The newest snapshot.** Simple. A look-back made today would hide the real status.
- **B. The last completed period.** Always has complete proof. It says nothing about today.
- **C. The period that contains now, at the latest record.** This is what was built. During a running period most results are `NOT_PROVEN`, because tests cannot cover days that have not happened.

## Decision

1. The current period contains the instant of the read, start included and end excluded, in UTC.
2. Within it the newest frozen snapshot that states present knowledge counts. A look-back never does.
3. If later records have overtaken that snapshot, or it was altered or made by an earlier engine, there is no current status until a new one is frozen.
4. Without a snapshot of such a period the obligation is not assessed. An older period is never shown instead.
5. If several periods contain now, none is chosen and the answer names them.

## Rationale

Points 1 and 2 follow ZA-TIM-001 §01. Points 3 to 5 follow STA-REQ-028 and the "fail closed on time ambiguity" rule of ZA-TIM-001 §16. Why option C was preferred over B is not on record beyond that.

## Positive consequences

- Dashboard, register, dossier and packages agree.
- An out-of-date result is shown as out of date.

## Negative consequences

- The number of proven obligations is low until a period ends, which can look like a failure.
- Customers who report by quarter and by year at once get no status until point 5 has a rule.

## Scope

Every screen and answer that states a current assurance status, in every environment. Stored snapshots are not changed.

## Revisit triggers

- Two different periods of one obligation contain now, for example a quarter and its year.
- A customer's reporting day is set in a time zone other than UTC.

## Evidence

- `backend/app/engines/current_assurance.py`: `current_assurance`
- `backend/tests/test_current_period.py`, `backend/tests/test_current_assurance.py`

## Open points for the owners

1. Which period counts when several contain now?
2. Is the UTC day right for customers who report by a local day?
3. Is this one ADR, or part of ARCH-ADR-008?
