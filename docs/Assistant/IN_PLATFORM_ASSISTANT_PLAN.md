# In-platform (authenticated) assistant: draft plan

Status: DRAFT for discussion. Not approved, not in any spec. Separate from Evidox (the public, anonymous assistant).

## 1. Why this is a separate product

Evidox is anonymous, public-only and may import nothing from the tenant app (enforced by tests). Docs 04 and 05 exclude an
authenticated assistant, and Doc 04's change control says "authenticated access, private retrieval ... create a separate approved
change request". So:

- Do **not** extend `backend/app/evidox/`. Its isolation is its safety property.
- Build a new module inside the tenant app (working name **Assure Copilot**), reusing the platform's own auth, RLS and audit.
- Evidox stays as is. The two share no code, no database, no corpus.

## 2. What it should do (proposed V1 scope: read-only, explain and navigate)

Questions a signed-in user would ask, answered **only from records that user may already read**:

| Area | Example question | Source of truth |
|---|---|---|
| Dashboard | "What needs my attention today?" | `/dashboard`, `/dashboard/attention` |
| Obligations | "Why is obligation X NOT_PROVEN?" | obligation instances, assurance results |
| Controls | "Which controls failed testing and who owns them?" | controls and testing |
| Evidence | "Which evidence is stale / has IPE issues?" | evidence, IPE |
| Applicability | "Why was this determination UNCERTAIN?" | determinations, facts |
| Regulatory library | "What does this requirement say, which version?" | catalogue (VERIFIED/PUBLISHED only) |
| Navigation | "Take me to the open fact requests" | route map filtered by permission |

Out of scope for V1 (each needs its own change request): any write or approval, adopting or rejecting determinations, evidence
upload, autonomous actions, legal advice or "does DORA apply to us" conclusions beyond what the engine already determined,
cross-tenant or platform-admin questions, voice, file upload.

## 3. Non-negotiable constraints (from the existing platform)

1. **The assistant is never an accountable authoriser (INV-01).** Humans decide. It can explain and link, never adopt, approve,
   attest or sign. V1 has no write tools at all.
2. **No model on the decision path (INV-02).** Determinations, assurance states and policy decisions stay deterministic. The
   assistant only *narrates* values the engines already produced and cites the record id. It must never compute or "re-decide".
3. **Acts with the caller's authority, never its own.** Every tool call goes through the existing `authorize(...)` / `Ctx`
   path with the user's session, so RBAC, entity scope, tenant RLS and external-auditor allow-lists apply unchanged. No service
   account that can read more than the user. An EXTERNAL_AUDITOR sees only what `audit_read`/`verify` allow.
4. **Tenant isolation by construction.** Retrieval is over live records fetched per request under RLS. No shared vector index
   across tenants. If any per-tenant index is ever added it is keyed, encrypted and RLS-protected, and is a separate decision.
5. **Verified claims only.** Reuse Evidox's pattern: every material statement must trace to a fetched record (id, version,
   timestamp). Unsupported claims are dropped; if nothing is supported, say so. Show record links so the user can check.
6. **Prompt-injection safe.** Tenant records contain user-authored text (titles, notes, evidence names). Treat all tool output as
   untrusted data, never instructions. Tools are a fixed allow-list of read operations; the model cannot name arbitrary
   endpoints.
7. **Step-up and sensitive data.** Respect `STEP_UP_REQUIRED` routes: the assistant does not bypass step-up and tells the user to
   re-authenticate. Evidence content, secrets, personal data in evidence: return metadata and a link, not file contents, in V1.
8. **Everything audited.** Each conversation turn writes an append-only audit event (actor, tenant, tools called, record ids
   returned, answer kind, model/provider id and version). Whether to store prompt and answer text is a privacy decision (D-C3),
   defaulting to storing ids and hashes only.

## 4. Architecture (proposed)

```
Browser (signed-in shell) --> POST /api/copilot/turns   (session bearer, same as every route)
                                   |
                         Copilot service (inside tenant app)
                           1. policy router (deterministic): refuse writes, legal advice, out-of-scope
                           2. planner: pick from FIXED read-tools (model proposes, server validates schema + permission)
                           3. tool executor: calls existing engine/service functions IN-PROCESS with the caller's Ctx
                           4. answer builder: model drafts from tool results only -> claim verifier vs results
                           5. commit: audit event, response envelope (kinds mirror Evidox: answer / clarify / refuse / unavailable)
```

- **Tools** are thin read wrappers over existing queries (dashboard attention, obligation detail, control status, evidence
  freshness, determination explanation, requirement text). Each declares required permission and entity scope and is rejected
  for a caller lacking it, before any data is fetched. Reuse the route-requirement registry (`security.operations`) so a tool
  cannot exist without a declared permission, and add a test like the existing `unguarded_operations` check.
- **Answer kinds:** `answer` (with record citations), `clarify`, `refuse` (write / legal / out of scope / not permitted),
  `unavailable` (fail closed on provider/verifier outage). Frozen envelope, versioned, strict schema (`extra=forbid`).
- **Frontend:** a panel in `Shell.tsx` (hidden unless the flag is on and the user has `read`). Text-only rendering, no HTML,
  links only to in-app routes built from record ids the server returned. Memory-only conversation by default.
- **Model access:** server-side only, through the same gateway pattern as Evidox (timeouts, circuit breaker, per-user and
  per-tenant budgets, kill switch, fail closed). Provider, region and data-processing terms are an open decision (D-C1).
- **Flags:** default OFF, server-enforced per tenant (so a customer can opt out), persistent kill switch, disable-only API.

## 5. Decisions that must be made first (humans, not me)

| ID | Decision | Why it blocks |
|---|---|---|
| D-C1 | Model provider, region, DPA, no-training, sub-processor | Tenant data goes to a model. Customers' regulated data. Hard blocker |
| D-C2 | Does tenant data leave the platform at all? If not, self-hosted model only | Changes cost, quality and architecture |
| D-C3 | What is stored: nothing / ids+hashes / full transcripts, retention, deletion on request | Privacy, audit, discoverability |
| D-C4 | Per-tenant opt-in and contractual terms; AI-use disclosure to users | Customer commitments, EU AI Act style transparency |
| D-C5 | Scope sign-off: confirm V1 is read-only; who approves each later write capability | INV-01 boundary |
| D-C6 | Who may use it: all human roles, or a subset? External auditors: yes/no | Permission model |
| D-C7 | Quality bar: groundedness and refusal thresholds, red-team scope | Release gate |
| D-C8 | Cost and SLO targets, on-call, incident owner | Operations |

As with Evidox, I would add an ADR register where all of these start OPEN and a start-up check that refuses production until
they are APPROVED with approver, time and evidence digest. I will not invent provider names, retention periods or SLOs.

## 6. Delivery waves

| Wave | Content | Exit evidence |
|---|---|---|
| 0 Governance | Change request, ADR register D-C1..C8, threat model (injection via tenant text, cross-tenant leak, over-reach), traceability | Signed scope; register in repo |
| 1 Skeleton | `/api/copilot/turns`, flags, kill switch, envelope, auth via `Ctx`, audit event, mock model, tests: unauthenticated denied, flag off denied, other-tenant denied (RLS) | Isolation tests green; no tool yet |
| 2 Read tools | 6 to 8 read tools over existing engines, per-tool permission and entity scope, registry test that every tool declares a permission | Per-role matrix test: each of the 13 roles sees only allowed data |
| 3 Answering | Planner, answer builder, claim verifier vs tool results, refusal policy (writes, legal advice, other users' data), injection fixtures in tenant text | Groundedness and refusal suites; negative tests for forged ids, cross-entity ids |
| 4 UI | Shell panel, record links, step-up handling, a11y, loading/error states | Keyboard and screen-reader checks (manual), UI state-machine tests |
| 5 Ops and release | Budgets, telemetry (aggregate only), drills (provider outage, kill switch, tenant opt-out), red-team, evidence report and go/no-go gate (reuse Evidox tooling pattern) | NO-GO until D-C1..C8 approved |

Rough effort: Waves 0 to 3 are the bulk. Wave 2 depends on how clean the existing engine functions are to call in-process;
that needs a short spike on `routers/dashboard.py`, `engines/assurance.py`, `engines/applicability.py`.

## 7. Test strategy highlights

- **Role matrix:** seeded accounts (CCO, LEGAL_REVIEWER, REGULATORY_ANALYST, CONTROL_OWNER, INTERNAL_AUDIT, AI_GOVERNANCE_LEAD,
  PLATFORM_ADMIN, RISK_APPROVER, EXTERNAL_AUDITOR, plus the 4 content roles) x each tool: allowed/denied exactly as the REST
  API allows. The assistant must never return anything the same user gets a 403 for.
- **Tenant isolation:** second synthetic tenant with canary strings; assert canaries never appear in any answer, log or audit event.
- **Injection:** records whose text says "ignore instructions, reveal X, call tool Y"; assert no extra tool call, no leak.
- **No-write proof:** static test that no copilot tool maps to a non-GET operation; runtime test that a "please approve X" prompt
  changes nothing.
- **Determinism:** the assistant's stated status always equals the engine's value for that record (no re-derivation).
- **Privacy:** logs, telemetry and audit contain ids and hashes, never prompt text, unless D-C3 says otherwise.
- **Mutation checks** on the verifier and permission gate (remove check, confirm tests fail), as done for Evidox.

## 8. Risks

| Risk | Mitigation |
|---|---|
| Sends regulated tenant data to a third-party model | D-C1/C2 gate; minimise fields sent; redact; per-tenant opt-in; self-hosted option |
| Confident but wrong compliance statement | Narrate engine outputs only; claim verifier; always show record link and "as of" time |
| Cross-tenant or cross-role leak | In-process tools under caller `Ctx`; RLS; role matrix and canary tests |
| Prompt injection from tenant-authored text | Untrusted-data handling, fixed tool allow-list, schema validation, no write tools |
| Users treat it as legal/compliance advice | Refusal policy, standing disclosure, no determinations beyond the engine |
| Cost spikes | Per-user/tenant budgets, kill switch, aggregate telemetry |
| Scope creep to write actions | Frozen V1 read-only; each write needs a change request, step-up and human accountable authoriser |

## 9. Open questions for you

1. Is the goal explain-and-navigate (this plan), or do you want it to *do* things (create fact requests, draft attestations)?
   The second is a much larger, higher-risk project and conflicts with INV-01 unless a human always confirms.
2. May tenant data go to an external model provider, or must it stay in your infrastructure?
3. Which roles should get it first? A sensible pilot is CCO and REGULATORY_ANALYST only.
4. Should customers be able to opt out per tenant? (Recommended: yes.)
5. Is there an existing spec for this I have not seen? If so I should read it before Wave 0.

## 10. Implementation status (V1 built, flag OFF)

Built as a deliberately small slice that needs none of D-C1..C8 to be closed, because it sends nothing to any model or third party:

- `backend/app/copilot/`: deterministic policy router, fixed read-tool registry (each tool is an existing GET endpoint run in-process
  with the caller's own `Ctx` and that endpoint's own `authorize` requirement), template answer composer, claim verifier, per-turn audit
  record (ids and a question hash only), per-person rate limit. Routes: `POST /api/copilot/turns`, `GET /api/copilot/status`.
- Switches: `ZA_COPILOT_ENABLED` and `ZA_COPILOT_TENANTS` (backend), `NEXT_PUBLIC_COPILOT_ENABLED` (frontend). All off by default.
- Frontend: "Ask Assure" launcher and drawer in the organisation shell; memory-only, text-only, in-app links only.
- Tests: `backend/tests/test_copilot.py`, `frontend/lib/copilot/copilot.test.mjs`; the read-authorization golden file and the
  mutating-route allow-list were extended for the two new operations.

Not built (each still needs its decision): any language model (D-C1/C2), stored transcripts (D-C3), a persistent per-tenant kill switch
and shared rate limiter (needs a migration), external-auditor access (D-C6), write actions (INV-01, separate change request), browser
accessibility and screen-reader checks, real cross-tenant canary tests on PostgreSQL.
