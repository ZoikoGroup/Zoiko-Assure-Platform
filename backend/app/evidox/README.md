# Evidox public assistant (backend)

Plan: `docs/Assistant/IMPLEMENTATION_PLAN.md`. Controlling specs: `docs/Assistant/*.docx` (all DRAFT).

Run locally (mock mode, synthetic only):

    set ZA_ENVIRONMENT=development
    set EVIDOX_PUBLIC_V1_ENABLED=true & set EVIDOX_ALLOWED_ORIGINS=http://localhost:5173
    uvicorn app.evidox.main:app --port 8081

Test: `python -m pytest tests/evidox tests/test_evidox_cli_isolation.py tests/test_evidox_startup_environment_guard.py tests/test_evidox_startup_configuration_guard.py -q`

The service, and every command below that changes something (the drills too), needs `ZA_ENVIRONMENT`, which must fit
`EVIDOX_MODE`: mock belongs to development, test or staging, integrated to staging, production to production. Both are
refused on a database that is not Evidox's own, and on one that the server records as another environment's. The checks are
in `installation.py`; "Evidox commands" and "Evidox API start-up" in `docs/ci-cd.md` list them.

Rules that tests enforce: no import from the tenant app (own process and database); flags default OFF and are checked
server-side; the kill switch can only disable and survives restarts; production refuses to start while any ADR
(`governance/adr_register.json`) is not APPROVED with approver, UTC time and evidence digest; no visitor text is stored.

Status per ticket: `governance/traceability.json` ("implemented" means code + tests, never release acceptance).

## Wave 2: source governance (no new HTTP endpoints)

    python -m app.evidox.editorial_cli --actor erin --role editor import-seed        # 18 Doc 06 drafts, all DRAFT
    python -m app.evidox.editorial_cli --actor erin --role editor source-add src.json
    python -m app.evidox.editorial_cli --actor rae  --role reviewer source-approve ZA-PUB-001 r1 --reason "..."
    python -m app.evidox.editorial_cli --actor max  --role release_manager release-build REL-1
    python -m app.evidox.editorial_cli --actor max  --role release_manager release-activate REL-1

Flow: source revision (draft -> in_review -> published | revoked) -> FAQ record bound to spans + explicit capability
stage (AVAILABLE/PILOT/PLANNED/TARGET) -> independent approval (HIGH-RISK: two reviewers) -> signed release -> atomic
activation. Retrieval must only use `corpus.servable_records()` and must call `corpus.recheck_at_commit()` before issuing
an answer. CLI identity is asserted, not authenticated: see the module docstring.

## Wave 3: answer pipeline

`pipeline.run`: policy (no model) -> pinned active release -> reviewed FAQ (exact title match) or, only if
`EVIDOX_GENERATION_ENABLED` + kill switch clear + provider configured + budget left + breaker closed, structured claims from
the model -> verifier -> source recheck at commit -> one of six answer kinds. Anything else returns approved fixed text.
Only a synthetic mock model exists: set `EVIDOX_PROVIDER_ID=mock` (mock mode only; `EVIDOX_MOCK_MODEL_MODE` injects faults).
Real provider = D-04. Before any real model: extend the golden set, red-team the policy regexes, and get verifier acceptance.

## Wave 4: handoff, outbox, widget

Backend (H-01) is OFF unless `EVIDOX_HANDOFF_ENABLED=true` AND a destination exists (`EVIDOX_HANDOFF_DESTINATION=mock`, mock mode
only; a real adapter needs D-05) AND `EVIDOX_NOTICE_VERSION` is set. Deliver queued cases with
`python -m app.evidox.outbox_cli run-once` (also `status`, `redrive CASE_REF --actor NAME --reason TEXT`).

Frontend: `frontend/components/evidox/EvidoxWidget.tsx` renders nothing unless `NEXT_PUBLIC_EVIDOX_ENABLED=true` and
`NEXT_PUBLIC_EVIDOX_API_BASE` is set. Optional: `NEXT_PUBLIC_EVIDOX_NAME`, `_NOTICE_VERSION` (must equal the backend's), `_NOTICE_URL`,
`_CONTACT_URL`, `_CITATION_HOSTS`, `_ENV=production` + `_COPY_APPROVED=true` (a production build hides the draft wording until set).
Staging preview route: `/public-assistant` (404 unless enabled). Run its tests: `node --test lib/evidox/evidox.test.mjs` from `frontend/`.

## Wave 5: operations, privacy, evidence, release gate

- Ops: `python -m app.evidox.ops_cli health|disable-generation|metrics` (uses the real internal API; `EVIDOX_OPS_KEY`). The admin screens are built: WF-OPS-01 at `/admin/assistant` and WF-KB-01 / 01B at `/admin/assistant/sources` in the frontend. They reach Evidox through the frontend's server-side bridge (`frontend/app/api/assistant-admin`), which checks the signed-in person's role and holds the service keys (`EVIDOX_ADMIN_*`, see `frontend/.env.example`). Evidox side: `admin_api.py` (internal, service-key only, no browser Origin; needs `EVIDOX_EDITORIAL_KEY_SHA256`). This adds internal endpoints beyond the six in Doc 10, under the change request that README line referred to.
- Privacy: `governance/data_map.json`, `governance/retention_schedule.json` (OPEN, no periods invented), `retention.purge()` (library function, no CLI yet) refuses until D-06 approves a complete schedule.
- Evidence: `python -m app.evidox.evidence --pytest-junit X.xml [--node-junit Y.xml] --check-merge --out report.json`. `governance/test_mapping.json` maps 96 catalogue ids to tests; manual cases count only with a record in `manual_evidence.json`. CI runs the merge gate.
- Drills: `python -m app.evidox.drills --out DIR` runs RB-01..07 on a synthetic mock environment. Packets say `staging_evidence: false`.
- Release gate: `python -m app.evidox.release_gate --evidence report.json --drills DIR [--digests]` prints GO/NO-GO and blockers. As shipped it is **NO-GO** (all D-01..D-08 OPEN, no approvals, no manual evidence). It cannot approve anything; approvals are records a named human adds to `governance/approvals.json`.
