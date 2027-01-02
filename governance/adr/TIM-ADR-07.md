# TIM-ADR-07: Legal date of an instant

> Draft written by an AI assistant. It decides nothing. Status, owners and history are in [register.yaml](register.yaml).

## Context

Rules and releases take effect on legal dates. An evaluation is asked for an instant. ZA-TIM-001 §02 requires an explicit conversion rule wherever the two are compared, and TIM-REQ-003 prohibits an implicit one.

Until 14 November 2026 the sandbox and golden vectors read the date as written, so `2027-01-01T23:30:00-05:00` was 1 January there and 2 January in a live evaluation. Commit `f30fe80` gave every path one conversion.

The code comment calls it "Option U" and an "owner decision (TIM owner and RUL owner)". It names no person, date or document, so this draft does not count it as an approval.

## Decision drivers

- One instant must select one rule version and give one answer on every path.
- The result must not depend on the server's or the caller's time zone.
- A legal date given as a date must stay the date that was written.

## Options considered

- **A. The UTC calendar date of the instant.** One answer for one instant, however it is written. It can be a day off the local legal date near midnight.
- **B. The date as written, whatever the offset.** Matches what a person typed. Two spellings of one instant then give two answers.
- **C. The date in the obligation's or entity's own time zone.** Closest to the law. It needs a time zone on each rule or entity, which the data model does not have.

Which options the owners compared is not on record.

## Decision

An instant with an offset denotes its UTC calendar date wherever a rule or release is selected or compared by date. A date is itself. A date-time without an offset keeps its written date. An instant with no UTC date (outside years 1 to 9999) is refused.

This is option A, and it is what the code does today.

## Rationale

The code comment gives one reason: ZA-TIM-001 requires an explicit rule, and every path must use the same one. Why UTC was preferred over the entity's own time zone is not on record.

## Positive consequences

- Live evaluation, replay, sandbox, golden vectors, shadow and publication agree.
- Two spellings of one instant are one evaluation.

## Negative consequences

- Near midnight, the UTC date can differ from the legal date in the entity's country. A rule can then start or stop a day early or late for a subject there.
- It covers comparisons only. Obligations still store legal dates as instants (TIM-ADR-03).

## Scope

Rule selection, rule evaluation, golden vectors, shadow and publication impact, and catalogue selection.

## Revisit triggers

- An encoded obligation defines its effective date in a named local time zone.
- TIM-ADR-03 is superseded or its daterange columns are introduced.

## Evidence

- `backend/app/engines/rules.py`: `legal_date`
- `backend/tests/test_effective_date_utc.py`, `backend/tests/test_effective_date_utc_consistency.py`
- `backend/tests/test_legal_date_input_compatibility.py`

## Open points for the owners

1. Confirm or replace option A, with names and a date.
2. Is a day's difference near midnight acceptable for the jurisdictions in the first release?
