# APP-ADR-07: Identity of the applicability evaluator build

> Draft written by an AI assistant. It decides nothing. Status, owners and history are in [register.yaml](register.yaml).

## Context

Every applicability evaluation stores the evaluator build it ran on (APP-REQ-003). ZA-APP-001 calls it a "reproducible build identifier; release-gated" and requires the same build, rule version and input to give a byte-equivalent result. A replay reports `BUILD_CHANGED` when the builds differ, and the build is part of the evaluation key.

The code uses a fixed label, `za-applicability-evaluator:1.0.0`, in `backend/app/codes.py`. It has not changed since the first commit of the engine on 7 October 2026.

On 30 December 2026 nine versions of the evaluator, all with that label, were run on the same 2,616 well-formed synthetic cases and 432 cases on the four seeded rules:

| Change | Different answers |
|---|---|
| 14 November 2026, commit `f30fe80` | 124 synthetic cases, for two reasons: the legal date of an instant ([TIM-ADR-07](TIM-ADR-07.md)), and a single-match table with one matching row beside one that cannot be decided. That was `APPLIES` and is now refused |
| Every other version | None |
| Seeded rules, every version | None |

The date change did not reach live evaluations, because the live path already converted the instant to UTC. It changed the sandbox and golden vectors. The single-match change applies to live evaluations too. None of the four seeded rules has such a table; whether a customer's installation held one is not known.

The strict rule schema of December 2026 (BR-07, not committed when this was written) refuses malformed rules that the evaluator used to answer. It changes no well-formed case.

The step before the evaluator, which resolves the facts, changed under the same label too. Since 30 December 2026 (ASR-03) a value that expires keeps its age when a write about other days splits it. Before, the surviving slice counted as new. A replay runs on the inputs the evaluation froze (ZA-TIM-001 section 06). It verifies them with today's rule and, only when that does not give the recorded hash exactly, with the earlier one, which it then names (`fact_age_rule`).

## Decision drivers

- A replay must be able to say truthfully that it ran on the same evaluator.
- An auditor must be able to find the exact code behind a result.
- A new build makes new evaluation keys. An unchanged subject is then evaluated and stored again.

## Options considered

- **A. Keep a label set by hand, checked by a conformance corpus.** The label changes when an answer to the corpus changes. It is simple and keeps keys stable. It misses a change that no corpus case shows.
- **B. Hash the evaluator's source files.** It never misses a change. It also changes for a comment, so most releases make new keys without a new answer.
- **C. Use the release's commit or image digest.** It names the exact software, as ZA-APP-001 asks. Every release then makes new keys, and builds must be reproducible first.
- **D. Do nothing.** A changed evaluator can keep its old label, as happened on 14 November.

## Decision

Not decided. The code follows none of the options fully: the label is set by hand, and since this draft a test fails when the answers to a fixed corpus change under the same label. That test is option A's check. It enforces the byte-equivalence ZA-APP-001 already requires and does not choose the option.

The label stays `1.0.0` until the owners decide.

## Rationale

None is on record for the fixed label. The owners give the rationale with the decision.

## Positive consequences

- With the check in place, an unnoticed change to an answer in the corpus is no longer possible.
- Stored evaluation keys stay valid while the label stays.

## Negative consequences

- Evaluations stored before and after 14 November 2026 carry one label for two behaviours.
- Until B or C is chosen, the label does not identify the exact code.

## Scope

Every new applicability evaluation, golden-vector run and replay, in every environment. Stored evaluations keep the label they were made with.

## Revisit triggers

- A change alters the answer or trace of any case in the conformance corpus.
- The evaluator moves to another runtime (ARCH-ADR-003).

## Evidence

- `backend/app/codes.py`: `EVALUATOR_BUILD`
- `backend/app/engines/applicability.py`: `EVALUATION_KEY_FIELDS`, `replay`
- `backend/tests/test_evaluator_build_conformance.py`: the corpus and the check

## Open points for the owners

1. Which option, and does a new refusal of a malformed rule count as a changed answer?
2. Should the behaviour before 14 November 2026 get a label of its own for the record?
3. Does a change in how facts are resolved, such as the one of 30 December 2026, need a new build label?
