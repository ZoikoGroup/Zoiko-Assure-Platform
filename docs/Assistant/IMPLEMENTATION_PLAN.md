# Evidox Public Assistant: Implementation Plan for Zoiko Assure

Derived from Assistant docs 04–12 (`docs/Assistant/*.docx`, all dated 24 Oct 2026, all **PROPOSED / DRAFT**). Mapped onto the existing repo (FastAPI + PostgreSQL/RLS backend in `backend/app`, Next.js 15 frontend in `frontend/`).

---

## 1. What we are building

An **anonymous, public-only, verified-answer chatbot** ("Evidox", name pending D-02) for Zoiko Assure's public pages.

- It answers product and public-source questions **only** from an approved, signed, citation-backed corpus.
- It never touches tenant data, ZoikoSuite identity, or the evidence vault.
- It abstains or hands off to a human rather than guess.

**Frozen surface (do not change paths or enums):**

| ID | Endpoint | Purpose |
|---|---|---|
| S-01 | `POST /public/v1/evidox/sessions` | Anonymous opaque short-TTL session |
| A-01 | `POST /public/v1/evidox/answers` | Verified answer; one of `approved_faq`, `cited_answer`, `clarify`, `boundary`, `handoff`, `unavailable` |
| H-01 | `POST /public/v1/evidox/handoffs` | Idempotent human contact request (`Idempotency-Key` 16–128 chars) |
| F-01 | `POST /public/v1/evidox/feedback` | Bounded rating on a known `response_id` |
| O-01 | `GET /internal/v1/evidox/health` | Internal aggregate health |
| O-02 | `POST /internal/v1/evidox/disable-generation` | Audited server-side kill switch |

**Hard invariants (these become tests, not guidelines):**

1. The public principal has no route, credential or index to tenant or vault data.
2. Policy runs before any model call; every material claim is verified against a current approved span, and revocation is re-checked **at response commit**.
3. H-01 shows "received" only after durable, idempotent case acceptance.
4. Kill switch and source revocation work server-side without model availability.
5. Flags default OFF; the UI never acts as the safety boundary.

---

## 2. Key reality check: what can and cannot be built now

Doc 10 lists eight **OPEN** decisions (D-01…D-08). Engineering may build against **mocks and synthetic data**, but these stay disabled until signed:

| Decision | Blocks | Safe default meanwhile |
|---|---|---|
| D-01 Architecture baseline (ZA-ARCH-001 edition) | Any production topology | Public-only, isolated staging |
| D-02 Name/brand/assets | Public branding | Neutral "Zoiko Assure Assistant" text label |
| D-03 Approved corpus + 18 FAQ sign-off | Real answers | Synthetic `PUBLIC-RELEASE-DEMO-1` |
| D-04 Model provider/region/DPA | Real model calls | Fake model adapter; `generated_answers_enabled=false` |
| D-05 Contact/CRM destination | H-01 | Show published contact details; `contact_handoff_enabled=false` |
| D-06 Retention/deletion | Any persistence of visitor data | Synthetic only; no raw text logging |
| D-07 SLO/cost/on-call | Traffic ramp | Hard caps; internal beta only |
| D-08 Legal notices | Public enablement | Placeholder notices in staging |

**Recommendation:** start the D-01…D-08 sign-off workflow now, in parallel with the build. It is the real critical path, not code.

---

## 3. Proposed technical design (fits the current repo)

> The docs deliberately don't mandate a stack. The choices below are **proposals for the CTO to confirm under D-01**.

### 3.1 Backend

- New package **`backend/app/evidox/`**, isolated from existing tenant code:
  - `public_router.py` (S/A/H/F), `internal_router.py` (O-01/O-02), `schemas.py` (Pydantic, `extra="forbid"`), `session.py`, `policy.py`, `retrieval.py`, `verifier.py`, `model_adapter.py` (mock + real behind a flag), `handoff.py` + outbox, `flags.py`, `events.py`, `telemetry.py`.
- **Boundary options for D-01** (Security to pick; I recommend A):
  - **A (recommended):** a **separate FastAPI app/process** (`evidox_main.py`) with its own DB role and no import of tenant models. This makes "public principal can't reach tenant data" provable at the network/IAM level.
  - B: mounted in the existing `main.py` under `/public` with a dedicated DB role. Faster, but weaker isolation, and it is harder to pass G02/G10.
- The existing `routers/ai.py` is the tenant-facing AI; **do not reuse it or its identity/session code** for Evidox.
- **Own Postgres schema `evidox`** with its own non-owner role (mirrors the existing `assure_app` pattern). Tables:
  - `source_record`, `source_revision`, `corpus_release`, `corpus_span`
  - `public_session`
  - `handoff_case`, `outbox`
  - `feedback`, `audit_receipt`, `flag_state`
  - Add via new Alembic migrations (`0018+`).
- **Retrieval:** start with Postgres FTS (+ optional pgvector) restricted to a pinned `corpus_release_id`. This avoids a new vector service and keeps the index public-only. Decide under D-01.
- **Sessions (S-01):** opaque random token, hashed at rest, short TTL, origin allow-list, per-session/IP quotas via existing `redis_client.py`. Token-in-body vs cookie is an open D-01/Security call; default to HttpOnly cookie + CSRF defence.
- **Guardrails:** 2,000-char limit (413 on 2,001, never truncate), 429 quotas, `Content-Type` check, extend existing `limits.py` `BodyLimit` to the new paths.
- **Answer pipeline** (Doc 11 pseudocode): validate → deterministic policy → pin release → retrieve approved spans → reviewed FAQ **or** (flag-gated) model with spans as untrusted data → claim↔span verifier + URL allow-list → **revocation recheck at commit** → typed envelope. Whole-message delivery only (no streaming in V1).
- **Fail-closed:** a missing verifier, provider timeout, exhausted budget or stale corpus returns approved FAQ or `unavailable`, never a relaxed gate.
- **Handoff:** transactional write of case + outbox row in one commit, then 202 `accepted` with a stable reference. A worker delivers to the CRM adapter (mock until D-05); dedupe by event id; bounded retry + DLQ.
- **Ops (O-01/O-02):** internal-only route (mTLS or service identity + incident role). Reuse existing `iam.py`/`security.py` role checks and the audit pattern. O-02 persists an audit receipt on a real state transition; the flag is read server-side on every request.
- **Config:** `EVIDOX_MODE=mock|integrated|production`, `EVIDOX_GENERATION_ENABLED=false`, `EVIDOX_HANDOFF_ENABLED=false`, `EVIDOX_LOG_PAYLOADS=false`, etc. (Doc 11 §03); secrets via secret refs only. Add to `backend/.env.example`; startup refuses `production` mode unless the D-01…D-08 config IDs are set.

### 3.2 Frontend

- Public widget components in `frontend/components/evidox/`, mounted on **public pages only** (not under the authenticated shell and not on `/admin`).
- Implements the four existing compositions: WF-01 welcome, WF-02 cited answer, WF-03 boundary/handoff, WF-04 mobile/reflow.
- Types **generated from the OpenAPI file** (no hand-written contract types). Unknown `answer_kind` renders a safe fallback; all text is escaped; citation URLs are checked against an allow-list.
- WCAG 2.2 AA: focus management, live-region announcements, 320px reflow, and touch targets.
- **Restricted staff surfaces** (reuse existing admin): source approval list/drawer (WF-KB-01/01B) and WF-OPS-01 health + kill switch, behind the existing role system and step-up. Never routable from the public edge.
- CSP and security headers for the widget, extending `securityHeaders.test.mjs` coverage.

### 3.3 Contracts and CI

- Place the Doc 12 artifacts in `contracts/evidox/`: `evidox.openapi.3.1.2.json`, `evidox.asyncapi.3.1.0.json`, fixtures, validator. **The `.docx` files describe these but do not contain them**, so they must be obtained from the doc authors or regenerated from the Doc 05 and 12 tables.
- CI jobs (Doc 11 §08): `lint_and_schema`, `unit_and_contract` (CT-01–12), `trust_boundary`, `source_and_replay`, `ui_accessibility`, `acceptance_manifest` (52 + 12 + 32 mapped to real results).

---

## 4. Phased delivery (waves from Doc 09, mapped to this repo)

| Wave | Tickets | Deliverable here | Exit gate |
|---|---|---|---|
| **0 Control** | BLD-001–003 | `docs/Assistant/decisions/` ADR register (D-01…D-08 = OPEN), flag manifest, traceability matrix (52/12/32 IDs), commit-linked baseline | Open decisions visible; P0 test mapping enforced in CI |
| **1 Isolation, sessions, contracts** | BLD-004–007 | Evidox package/app + DB role + schema; S-01; guardrails; OpenAPI + generated types + contract CI | Public→tenant/internal denial tests (UAT-01); CT-01/02/11 |
| **2 Source governance** | BLD-008–012 | Source/revision/release tables; reviewer-separation workflow (editor ≠ approver); signed atomic corpus release + rollback; `source.revoked` handling; import 18 FAQs as **DRAFT** | Approve/revoke replay; licence/expiry negatives; CT-10 |
| **3 Answer service** | BLD-013–017 | Policy router, pinned retrieval, claim verifier, answer envelope, fail-closed behaviour, **mock model adapter** | Golden set, injection (FX-05), revocation race (FX-03), timeout (FX-06) |
| **4 UX, handoff, feedback** | BLD-018–022 | Widget WF-01–04, a11y, H-01 with mock sink + outbox, F-01, notice placeholders | Exactly-once case (FX-07/08/09); a11y manual tests; CT-06/07/08 |
| **5 Ops and launch** | BLD-023–027 | WF-OPS-01, O-01/O-02, telemetry minimisation + deletion tests, full UAT/red-team, RB-01–07 drills, go/no-go | All G01–G10 signed; canary + rollback rehearsal |

**Order of work:** Wave 0 and 1 first, because the isolation proof must precede any AI runtime. Do not mark BLD-015 done before BLD-011, or enable H-01 success before BLD-020/021.

**Suggested first slice (about the first 2 waves of effort, demoable):** mock-mode S-01 → A-01 returning `approved_faq` from a synthetic corpus → boundary response for "show tenant X's evidence" → feedback → public widget on one page, all with flags OFF and a negative-access test proving zero private reads.

---

## 5. Test and evidence strategy

- Doc 11 fixtures FX-01…FX-12 become automated tests: private-data refusal, injection inert, revocation race, provider timeout, idempotent/altered handoff, unauthorised O-01/O-02, XSS/unsafe URL, in-flight kill switch.
- Contract negatives from Doc 12: oversize (413), unknown field `tenant_id`, unknown `answer_kind`, `javascript:` URL, `requested_state=enabled`.
- Evidence rules: a test is PASS only with a recorded run (build, corpus, config, correlation ID). Unexecuted or blocked tests remain **BLOCKED**, never "covered".
- Backend tests go beside existing ones in `backend/tests/` (pytest, PostgreSQL); frontend logic tests follow the existing `lib/*.test.mjs` pattern.

---

## 6. Risks and open questions for you

1. **Machine-readable contract files are missing.** Doc 12 references OpenAPI/AsyncAPI/fixtures/validator but only the Word file is in `docs/Assistant`. Can you get them from the author, or should we regenerate them from Docs 05/12?
2. **Isolation model (D-01):** separate process (recommended) vs. mounted in the main API.
3. **Model provider:** none is named in the docs. Until D-04, we ship FAQ-only (Doc 10 option B) with a mock adapter. Is a first release FAQ-only acceptable? It is the fastest defensible launch.
4. **Brand:** the "Evidox" name is not cleared; use a configurable display name.
5. **Doc conflicts:** the docs state the ZA-ARCH-001 baseline wasn't available when they were written. Reconcile it against `ARCHITECTURE.md` before freezing anything.
6. **Dates, owners and estimates** are intentionally absent from the docs. Assign them in your planning tool.

---

## 7. Immediate next steps

1. Confirm the D-01 isolation choice and whether the first release is FAQ-only.
2. Obtain or regenerate the Doc 12 contract files into `contracts/evidox/`.
3. Open the ADR register and flag manifest (Wave 0), and circulate D-01…D-08 to the named owners.
4. Start Wave 1: Evidox schema/role migration, S-01 and guardrails, and the negative-boundary test suite.
