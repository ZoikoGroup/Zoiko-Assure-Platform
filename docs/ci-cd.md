# CI/CD

How Zoiko Assure is built, tested and (once a target exists) deployed with GitHub Actions.

```
Pull request ──► CI ──► merge to main ──► CI on main ──► Deploy: build-release
                                                          ──► staging: deploy + verify
                                                          ──► production approval
                                                          ──► production: deploy + verify
```

**Current state:** CI is complete. Deploy fails closed because there is no deployment target yet ([blockers](#current-deployment-blockers)). It never deploys, migrates, resets or seeds anything.

## Workflows

| File | Name | Trigger | Purpose |
|---|---|---|---|
| `.github/workflows/ci.yml` | **CI** | every pull request; pushes to `main`, `develop`, `release/**`; manual | Build, test and security checks |
| `.github/workflows/deploy.yml` | **Deploy** | a CI run on `main` completes | Release a CI-verified commit to staging, then production |
| `.github/workflows/deploy-environment.yml` | Deploy environment | called by Deploy | The deployment steps for one environment |

Helper scripts live in `.github/scripts/` and use only the Python standard library:

- `junit_gate.py`: test-report gate. Its rules are tested by `backend/tests/test_junit_gate.py`.
- `pytest_parts.py`: runs the backend suite as several pytest processes at once and joins their reports ([The backend suite in parts](#the-backend-suite-in-parts)). Its rules are tested by `backend/tests/test_pytest_parts.py`.
- `node_test_gate.mjs`: runs and gates the frontend's node:test files. Its rules are tested by `node_test_gate.test.mjs`, which the `frontend` job runs first.
- `repo_hygiene.py`: secret and private-file check.
- `ci_postgres_bootstrap.sql`: disposable test databases.
- `deploy_healthcheck.py`: post-deploy verification.
- `production_gate.py`: stops a production deployment that nobody would have to approve ([Production gating](#deployment-flow-and-gating)).
- `dependency_lock.py`: writes the packages that CI tested, with their hashes, for the release.
- `docker_smoke.py`: builds the container images and checks the Compose stack ([docker.md](docker.md)).
- `restore_rehearsal.py`: backs up, restores and verifies a disposable installation ([backup-and-recovery.md](backup-and-recovery.md#rehearsal)). It runs the backend, so it needs the backend's Python environment.

Older CI runs on the same PR or branch are cancelled when a new commit arrives. On `main`, every merged commit keeps a complete CI run. No path filters are used, so the required checks always report.

## CI jobs

| Job (check name) | Does | Fails on |
|---|---|---|
| `frontend` | Node 22: `npm ci` → `npx tsc --noEmit` → `node_test_gate.mjs` over every `lib/**/*.test.mjs` file, each named with its number of tests → `npm run build` with `NEXT_PUBLIC_API_URL=http://localhost:8000/api` | install, type or build errors; any frontend test failed, skipped or todo; a test file missing, unnamed in the gate or below its number of tests |
| `backend-unit` | Python 3.12 in a fresh venv: `pip install -r backend/requirements.txt` → `pip check` → `pytest tests` in four parts at once, each on the throwaway SQLite database that `conftest.py` creates | install or dependency conflicts; any failure or error; any skip not marked `PostgreSQL-only`; a collected test that did not run |
| `backend-postgres` | PostgreSQL 17 → migration tool on a fresh database → RLS tests → full backend suite in four parts at once (details below) | the database is unavailable; any migration command fails; any RLS test skipped or failed; any failure, error or skip in the full suite |
| `security` | repository hygiene; `npm audit` and `pip-audit` as reports only | committed secrets or private runtime files (advisories never fail it) |
| `docker` | `docker_smoke.py`: validates `docker-compose.yml`, builds both images, runs the stack on a database of its own and removes it ([docker.md](docker.md#checking-the-stack)). Nothing is pushed or deployed | an invalid configuration; a failed build; any of its checks |
| `restore` | `restore_rehearsal.py`: backs up an installation while it works, restores it on a second, new PostgreSQL 17, verifies and uses it, then verifies damaged and incomplete copies ([backup-and-recovery.md](backup-and-recovery.md#rehearsal)). Demo data on servers of its own, all removed at the end | the restored copy is not whole or does not work; a copy that must be refused is accepted |
| `ci-success` | aggregates the six jobs above | any of them not `success` |

`next lint` is deliberately not run. The project has no ESLint configuration, and the command would prompt interactively. Add a lint step once a configuration is committed.

CI references **no** repository or environment secrets. The frontend job sees only public `NEXT_PUBLIC_*` values.

## How the PostgreSQL tests work

1. Four `postgres:17` containers start inside the job, one for each part of the full suite (step 7), listening on the runner's loopback only. They are removed when the job ends.
   - They are started by a step rather than as `services:` containers, because service containers can't receive a password generated during the run.
2. Three passwords are generated per run with `openssl rand` and masked in the log.
   - **Superuser:** reaches only the containers. It is never exported to the backend or the tests.
   - **Owner `assure`:** created by `ci_postgres_bootstrap.sql` as NOSUPERUSER with CREATEROLE (least privilege, as the backend's checks require). The password reaches psql through an environment variable, never a command line.
   - **Runtime `assure_app`:** created by `python -m app.migrate upgrade`, as in a deployment. The RLS policies name this role, so the name is fixed.
3. Two fresh databases are created on each server, `assure_test_rls` and `assure_test`. Each pytest session needs its own database: the suite stores evidence payloads in a per-session temporary directory, so a reused database points at files that no longer exist. Separate databases avoid any reset, and there is no `DROP` anywhere in CI.
   - The superuser records each as a test database as soon as it is made (`ALTER DATABASE … SET zoiko_assure.environment = 'test'`). The suite refuses any other database before the first test, whatever its name, and its own role can't write that record (`backend/tests/database_guard.py`).
4. `ZA_TEST_DATABASE_URL` and `ZA_TEST_DATABASE_ADMIN_URL`, the variables `tests/conftest.py` reads, are written to the job environment, for parts 2 to 4 with `_2` to `_4` at the end. A preflight step refuses to continue unless they are PostgreSQL URLs pointing at server version 17. Otherwise `conftest.py` would silently fall back to SQLite.
5. **Migrations on a fresh database:** the migration tool runs on the empty `assure_test_rls` exactly as the deploy step does ([database-migrations.md](database-migrations.md)). `status` must report an empty database (exit 1), then `upgrade`, `upgrade` again (must change nothing), `status` and `check` (head revision, no drift between the models and the database, RLS and a policy on every table carrying `tenant_id`). Any non-zero exit fails the job.
6. **RLS gate:** `tests/test_rls.py` runs on `assure_test_rls`, which the previous step migrated. pytest exits 0 when tests skip, so `junit_gate.py` requires **5 RLS tests executed and passed, none skipped**. If they skip, the job is red.
7. **Full suite:** the tests are first collected; the gate fails if a collected test did not run or any was deselected, and its summary records every test's result with the commit, PostgreSQL version, both database roles and a fingerprint of the fixtures. The suite runs in four parts at once, each on the `assure_test` of its own server; `conftest.py` first migrates that empty database through the same `upgrade` function. Its gate requires zero failures, errors and skips, the 5 RLS tests, the 8 `test_pg_bootstrap.py` tests (runtime-role provisioning) and the 16 `test_migrations.py` tests:
   - fresh install in order, and a repeat run that changes nothing
   - adoption of a database created before migrations existed
   - refusal of drifted, partial, unknown-revision and inconsistent databases
   - full rollback of a failing revision; downgrade and re-upgrade of the newest revision
   - an API start-up with no DDL, and refusal to start on a database that is not at head
   - the RLS-coverage and no-drift checks

   It also requires the 7 `test_immutability.py` tests (audit I-02 and the published catalogue; migrations 0003 and 0004):
   - a generated check that the runtime role's privileges and the guard triggers on every table match the reviewed classification, including no `TRUNCATE`
   - the runtime role is refused `UPDATE`/`DELETE` on completed results
   - the owner role is stopped by the triggers
   - source runs and IPE anomalies change only in their completion columns
   - a rule published through every gate writes its catalogue rows once, and they cannot be rewritten
   - a publication that fails after its rule version is written leaves no catalogue rows, and a retry succeeds
   - an exact downgrade to 0002

   And the 4 `test_snapshot_determinism.py` tests (roadmap Stage 3a):
   - snapshot and control-evaluation output unchanged after a physical table rewrite
   - the record cutoff, pinned dependencies and the tenant boundary
   - concurrent duplicate evaluations resolving to the earliest
   - repeated requests reproducing exactly

   And the 19 `test_rule_integrity.py` tests (Task 3, audit A9a):
   - every published rule version verifies, and the AST hash binds the declared schema and operator-set versions
   - a tampered AST, schema version, SetVersion, manifest, release reference or effective period is refused with `RUL_SIGNATURE_INVALID`. No evaluation rows survive, and a `security.content_signature_failed` event is committed
   - no fallback to an older rule version; batch evaluation, replay, historical comparison and publication impact re-evaluation all fail closed
   And the 49 `test_tenant_security.py` tests (Task 2, PostgreSQL only):
   - tenant scopes cannot read, write, update or delete no-tenant platform outbox/audit rows, and the platform scope sees no tenant rows (migration 0005); RLS coverage and policy inventory
   - the tenant context does not survive commit, rollback, a rolled-back savepoint or the connection's return to the pool; `row_security = off` is refused
   - the runtime role cannot switch role, take ownership, change RLS, policies, context functions or triggers, create objects or truncate (14 probes), and holds no membership or extra privilege
   - a revocation waits for an in-flight commit, and the next commit under the revoked session is refused

   And the 11 `test_auth_session_security.py` tests (Task 2, also run on SQLite): token-hash-only storage, refused forged/revoked tokens, generic and audited sign-in failures, password-change audit, commit-time revalidation, outbox visibility, `authorization.denied` and Super Admin read records.
8. Reports are scrubbed of the generated passwords before upload.

`ZA_DEMO_MODE=0` is set for the job. `tests/conftest.py` opts its own pytest process into the synthetic Customer Zero fixture, which is seeded only into these throwaway databases.

**Test floors.** Every backend test module has a line `--require <module>=<number of tests>` in the full-suite gate of `ci.yml`: that list is the reference, this page names only a few of them. The gate fails when fewer tests than that ran, or when one of the module's tests failed, was skipped or had an error. When you add or remove tests, update the module's line in the same PR; a new module needs a line of its own. Without one, nothing notices when the module disappears.

## The backend suite in parts

One pytest process uses one processor, and the runner has four (two when the repository is private). As one process the suite outgrew its limits: `backend-unit` was stopped at its 20 minutes on 29 and 30 December 2026, and `backend-postgres` at its 60 on the 30th. Both jobs now run it as four processes at once with `pytest_parts.py`:

- The collected test files keep their order and are cut into four consecutive parts with about as many tests each.
- Every part has a database of its own. On PostgreSQL it is on a server of its own too, because the tests change roles, which belong to a whole server.
- The parts' reports are joined into one, and the job's gate reads that. It compares the report with the list of collected tests, so a test that no part ran fails the job.

In the log, every line starts with the number of its part. The last lines give each part's result and time.

To run the suite this way locally, on SQLite, from `backend/`:
```
python -m pytest tests --collect-only -q > collected.txt
python ../.github/scripts/pytest_parts.py --parts 4 --collected collected.txt --junitxml report.xml
```

More parts than processors gain little. If the suite outgrows this as well, spread the parts over several runners.

## Security checks

`repo_hygiene.py` checks every file Git ships. It prints only paths, line numbers and rule names, never the matched content. It fails on:

- committed `.env` files other than `*.example`, `*.sample` and `*.template`
- private key blocks, key and keystore files (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `id_rsa`…), credential files and `secrets/` directories
- high-confidence token formats: AWS, GitHub, Slack, Stripe, Google and Anthropic keys
- database URLs with a non-placeholder password
- SQLite databases (detected by extension or file header) and anything under `backend/var/`
- committed virtualenvs, `node_modules` or `.next`

Run it locally before committing with `python .github/scripts/repo_hygiene.py`.

**Every tracked env file fails the check, with no exceptions.** `frontend/.env.local` was committed before the `.gitignore` rule existed. Remove it from the index (`git rm --cached frontend/.env.local`, which keeps your local copy) and rely on `frontend/.env.example`. The `.env.*` rule then ignores the local file.

**npm advisories (report only, not blocking):**

| Package | Severity | Direct dependency? | Fix |
|---|---|---|---|
| `postcss` | high | no | Next.js 16 (semver-major) |
| `next` | moderate | yes | Next.js 16 (semver-major) |

Making `npm audit` blocking now would turn every run red until the Next.js 16 upgrade is decided. Revisit that once the upgrade is decided.

**Python advisories (report only, not blocking):** `pip-audit` checks the packages of the backend image, `backend/requirements.lock.txt`. It had none on 28 December 2026. When it reports one, raise that package in the lock ([docker.md](docker.md#updating-the-packages-of-the-backend-image)). Whether an advisory may block a merge, and from which severity, is not decided.

**Recommended GitHub-native features** (repository settings → Code security; may need GitHub Advanced Security on private repositories):

- Dependabot alerts and security updates for npm, pip and GitHub Actions.
  - The action pins in the workflows are commit SHAs with a version comment, which Dependabot can update.
- Secret scanning with push protection.
- Code scanning (CodeQL default setup) for Python and JavaScript/TypeScript.
- Dependency review on pull requests.

## Artifacts

| Artifact | From | Retention | Contents |
|---|---|---|---|
| `frontend-build-metadata` | CI | 14 days | build log, `BUILD_ID`, route and chunk manifests, `build-metadata.json` |
| `backend-unit-reports`, `backend-postgres-reports` | CI | 14 days | JUnit XML plus gate summaries |
| `security-advisories` | CI | 14 days | `npm-audit.json`, `pip-audit.json` |
| `backend-requirements-lock` | CI | 30 days | the packages the PostgreSQL suite passed with, each with the SHA-256 of the file that was installed |
| `release-<sha>` | Deploy | 30 days | `backend-src.tar.gz` (tracked files only, via `git archive`), the lock, `SHA256SUMS`, `release.json` |
| `deployment-record-<env>-<sha>` | Deploy | 90 days | step outcomes and verification results |

Never uploaded: `.env` files, keys, databases, `backend/var/`, credentials, local state, and `.next/prerender-manifest.json` (it holds Next.js preview-mode signing keys).

## Deployment flow and gating

**When Deploy runs.** Deploy starts only when **CI succeeded** for a **push to `main`** of **this repository**. It never runs for pull requests (including a fork branch named `main`), manual CI runs or other branches.

**What gets released.** It releases exactly the commit CI verified (`head_sha`), not whatever `main` points to later.

**Order of steps in each environment** (`deploy-environment.yml`):

1. CI passes; `build-release` packages the immutable backend release.
2. Validate configuration. Fails closed, with **DEPLOYMENT TARGET REQUIRED** when no target is set.
3. Verify the release bundle checksums and commit.
4. Build the frontend for this environment. `NEXT_PUBLIC_API_URL` is compiled into the bundle, so each environment builds its own frontend from the same commit and lockfile.
5. Prepare the migration tool from the release bundle (`backend-src.tar.gz` and the dependency lock, in a fresh virtualenv). `pip` accepts only the files CI tested, by their hashes.
6. Validate the environment and its key storage, then the CORS origins, then the WebAuthn step-up configuration, with the release's own checks: `python -m app.environment`, `python -m app.cors` and `python -m app.webauthn_config` ([Keys of an installation](#keys-of-an-installation), [WebAuthn step-up configuration](#webauthn-step-up-configuration)). A refused configuration stops the deployment before anything is changed.
7. Check the database context key, read-only: `python -m app.migrate check-context-key` ([Database context key](#database-context-key)). If the database already holds another key, the deployment stops here, before the backup.
8. Back up the database. Target-specific; currently **DEPLOYMENT TARGET REQUIRED**. Migrations never run without it.
9. Apply approved migrations. Only this step and the two key checks (steps 7 and 10) receive `ZA_MIGRATION_DATABASE_URL`. It runs:
   - `python -m app.migrate status`: exit 2 (a refused state) stops the deployment, with nothing changed
   - `upgrade`: one transaction under the migration lock
   - `check`: read-only verification
10. Check that the evidence master key and the signing key are provisioned (`python -m app.migrate provision-evidence-key --check` and `provision-signing-key --check`), and that nothing so far has left a key on the runner. A missing key stops the deployment; the workflow never creates one.
11. Deploy the backend. Currently **DEPLOYMENT TARGET REQUIRED**. The API refuses to start unless the schema is at the release's head revision, and never changes it.
12. Verify the backend.
13. Deploy the frontend. Currently **DEPLOYMENT TARGET REQUIRED**.
14. Verify the frontend, and the frontend → backend path.
15. Record the result: the job summary, the `deployment-record` artifact, and the environment's deployment history.

**Production gating.** Production runs only after staging has deployed and verified, and only after a reviewer approves the `production` environment.

That approval is a setting on GitHub, and GitHub creates a missing environment without any rule. The job `production-approval` therefore reads the settings first and stops the deployment unless `production` has all of these ([Environments](#environments)):

- a required reviewer
- self-review prevented
- deployments from `main` only

It approves nothing itself.

**Concurrency.** Deployments run one at a time and are never cancelled midway.

**Failure behaviour.** Any failed step stops the job, so later steps never run. A release is never exposed after a failed backup, migration or health check. A failed migration rolls back completely, so the previous release keeps running against an unchanged database.

**Requirements for the target implementation:**

- Deploy each new revision outside live traffic (an inactive slot or new revision).
- Switch traffic only after its verification step passes.
- Keep the previous revision available as the rollback target.
- Rollback means redeploying the previous `release-<sha>` while it is still retained, or the previous revision.
- Rollback must never involve a database reset or seed.
- After a migration, the previous release refuses to start on the newer schema. Recover forward, or restore the pre-migration backup ([database-migrations.md](database-migrations.md#rollback-and-forward-recovery)).

### Post-deploy verification (`deploy_healthcheck.py`)

The check uses only endpoints that already exist and sends no credentials:

| Check | Request | Expected |
|---|---|---|
| Backend health | `GET /api/health` | 200, `status: ok`; retried while the rollout settles |
| API reachable | `GET /api/dictionary` | 200 |
| Database connectivity | `GET /api/health` | component `postgresql` is `healthy`: the API ran a query for this answer |
| Evidence storage | `GET /api/health` | component `evidence_storage` is `healthy`: both keys are stored and usable, the evidence folders are writable and have room |
| Auth boundary | `GET /api/me` with no token, with a bad token, and with only `X-Actor-Id` | 401 each time; the last must say "Sign in required", proving the dev identity header is off |
| Demo mode off | `GET /api/health`, then `GET /api/auth/demo-accounts` | `demo_mode` is exactly `false` (missing or `true` fails), and the list returns 404. The 404 alone proves nothing: outside development and test the API refuses the list whatever `ZA_DEMO_MODE` says |
| Frontend reachable | `GET /login` | 200 HTML |
| Frontend API config | the `/login` client bundle | contains the expected `NEXT_PUBLIC_API_URL` |
| Frontend → backend | CORS preflight from the frontend origin | allowed |

To run it locally:

```
python .github/scripts/deploy_healthcheck.py --api-base http://localhost:8000/api --frontend-url http://localhost:5173
```

## GitHub settings to configure

These are repository settings. Nothing in the workflows can configure them.

### Environments

Create both under Settings → Environments.

**`staging`**
- Deployment branches: `main` only.

**`production`**
- Required reviewers: at least one person who is not the author.
- Prevent self-review.
- Deployment branches: `main` only.
- Optionally, a wait timer.

Deploy refuses production while any of the first three is missing. On the GitHub Free, Pro and Team plans, required reviewers are available for public repositories only: a private repository needs GitHub Enterprise, or another approval that is agreed on. Also decide whether administrators may bypass the rules. GitHub allows it unless the environment says otherwise, and the job cannot see it.

### Branch protection (or a ruleset) on `main`

- Require a pull request before merging, with at least one approval, and dismiss stale approvals.
- Require these status checks to pass: `frontend`, `backend-unit`, `backend-postgres`, `security`, `docker`, `restore` and `ci-success`.
  - Checks appear in the picker after the first CI run.
- Require branches to be up to date before merging.
- Block force pushes and deletions, and apply the rules to administrators.
- Production can't deploy when checks fail: Deploy only runs after a successful CI run on `main`, and production requires staging to succeed first.

## Required secrets and variables

These are names only. Set values per environment, never in the repository, in workflow YAML or in frontend variables.

**CI:** none.

**Environment secrets** (`staging` and `production`):

| Name | Purpose |
|---|---|
| `ZA_DATABASE_URL` | Runtime role (`assure_app`, NOSUPERUSER, NOBYPASSRLS). Given to the running backend as `DATABASE_URL`, and to the migration step, which provisions the role with this password. |
| `ZA_MIGRATION_DATABASE_URL` | Owner/migration role. Given to the migration step and the two key checks only, as `DATABASE_ADMIN_URL`. |
| `ZA_DB_CONTEXT_KEY` | The key the API signs its database context with: 32 to 64 random bytes in hexadecimal. Given to the running backend and, with the same value, to the migration step and the key checks. Never change it on its own ([Database context key](#database-context-key)). |
| Deployment-target credentials | Named when the target is chosen. Prefer OIDC federation over long-lived keys. |

**Environment variables** (non-secret):

| Name | Purpose |
|---|---|
| `ZA_DEPLOY_TARGET` | The chosen target. Deployment fails closed while it is empty. |
| `ZA_FRONTEND_URL` | https origin of the frontend |
| `NEXT_PUBLIC_API_URL` | https API base ending in `/api`, compiled into that environment's frontend |
| `ZA_CORS` | allowed browser origins: comma-separated `https://host[:port]`, lower case, no path, trailing slash or default port, no wildcard; must include `ZA_FRONTEND_URL`. Checked by `backend/app/cors.py` in the deploy step **Validate CORS origins** and again when the API starts |
| `ZA_CELL_ID` | cell identifier |
| `ZA_DEMO_MODE` | must be `0`: the workflow refuses anything else, and `upgrade` refuses `1` in staging and production |
| `ZA_KEY_PROVIDER` | the managed key provider ([Keys of an installation](#keys-of-an-installation)). None is chosen or built yet, so every value is refused |
| `ZA_WEBAUTHN_RP_ID` | the domain security keys are registered to ([WebAuthn step-up configuration](#webauthn-step-up-configuration)) |
| `ZA_WEBAUTHN_ORIGINS` | origins whose security-key answers the API accepts; must include `ZA_FRONTEND_URL` |

Optional backend runtime settings: the [limits on requests](#limits-on-requests) and the [log format](#logs-and-health), `ZA_TSA_URL`, `ZA_SESSION_HOURS`, `ZA_WEBAUTHN_RP_NAME`, `ZA_STEP_UP_MAX_AGE_SECONDS`, and `ZA_DATA_DIR` on persistent storage (it holds encrypted evidence objects and keys).

**Never set in staging or production:** `ZA_DEV_IDENTITY_HEADER`, `ZA_DEMO_PASSWORD`, or `ZA_DEMO_MODE=1`. The post-deploy checks fail if the dev identity header or demo mode is active.

### Limits on requests

| Setting | Meaning | Default |
|---|---|---|
| `ZA_AUTH_RATE_LIMIT`, `ZA_AUTH_RATE_WINDOW_SECONDS` | requests per client address and public endpoint in that time: registration, verification, reset, invitations, sign-in with a provider, package verification. At sign-in, only failures count. Above it: 429 with `Retry-After` | 30 in 600 seconds |
| `ZA_MAX_REQUEST_BYTES` | largest request body, at least 65536. Above it: 413. Evidence uploads (25 MiB) and package verification (64 MiB) have limits of their own | 5242880 (5 MiB) |
| `FORWARDED_ALLOW_IPS` | uvicorn's own setting: the proxies whose `X-Forwarded-For` names the client | only `127.0.0.1` |

- In staging and production, the API refuses to start with the rate limit turned off, or with `FORWARDED_ALLOW_IPS` trusting everybody (`*`), because a caller could then write any address it likes.
- **Behind a proxy, name the proxy's addresses there.** Otherwise all visitors share the proxy's address, and one limit.
- The limit counts per API process. The proxy should enforce its own, and a time limit for slow requests, which the API does not have.
- Five wrong passwords lock an account for 15 minutes, at sign-in and when changing the password. That is counted in the database.

The figures are the ones the code already had. No specification sets them.

### Logs and health

- `ZA_LOG_FORMAT` is `json` (one object per line, the default in staging and production) or `text` (the default on a local machine). Everything goes to the process's own output. Which service collects it, for how long, and who is alerted is not decided.
- Every answer carries `X-Assure-Request-Id`. The same reference is on the log lines of that request, and in the message of an unexpected error, so the person who saw it can report it.
- Passwords, tokens, keys, email addresses, query strings and the values of failed statements are removed before a line is written (`backend/app/logs.py`). Log identifiers, never content: redaction is the last safeguard, not a reason to log more.
- `GET /api/health` answers 503 when PostgreSQL is not usable, or Redis while `REDIS_REQUIRED=true`. It answers 200 with `status: degraded` when the rest works but optional Redis or the evidence storage does not (a key that cannot be used, or a folder that cannot be written or is full). Alert on `degraded` as well: with the evidence storage down, no evidence can be captured or signed.

### Environment name

`ZA_ENVIRONMENT` is exactly `development`, `test`, `staging` or `production`. It has no default (`backend/app/environment.py`).
- The workflow sets it from the GitHub Environment and deploys only `staging` and `production`. Give the running backend the same value.
- Unset, misspelt, capitalised or with a space, the API refuses to start and `python -m app.migrate upgrade` changes nothing.
- The API also refuses to start if the PostgreSQL server records the database as one of another environment (`zoiko_assure.environment`), or of one this build does not know. If that happens while the API runs, `/api/health` answers 503. A database without a record starts as before: whether each must have one is not decided. The API never writes the record. `python -m app.migrate upgrade` and `downgrade` refuse by the same rule ([Commands](database-migrations.md#commands)).
- On a local machine, set it to `development` in `backend/.env`. The tests set `test` themselves.

### Keys of an installation

An installation has two keys of its own. An operator creates each of them once:

| Key | Command | Without it |
|---|---|---|
| Evidence master key | `python -m app.migrate provision-evidence-key --operator NAME` | no evidence can be captured or read |
| Signing key | `python -m app.migrate provision-signing-key --operator NAME` | no checkpoint, evidence package or content release can be signed |

**Where they are kept**

| Environment | `ZA_KEY_PROVIDER` | Keys |
|---|---|---|
| `development`, `test` | unset, or `file` | local files in `ZA_DATA_DIR/keys` |
| `staging`, `production` | a managed provider, required | none until a provider is chosen and built. The API, both commands and the deployment refuse; they never use local files instead |

**A new installation**, in this order:
1. Set `ZA_ENVIRONMENT`, and `ZA_KEY_PROVIDER` where one is required.
2. Run `python -m app.migrate upgrade`, then `check`.
3. Run both commands with the API's own settings and `ZA_DATA_DIR`. They print which installation they work on before they change anything, and refuse one that these settings do not belong to ([Commands on an installation](#commands-on-an-installation)).
4. Back up both keys.
5. Run both with `--check` in place of `--operator NAME`. Exit 0 means provisioned.

With `ZA_DEMO_MODE=1` in development or test, `upgrade` provisions both keys itself, for the demo organisation's own evidence and releases. No other environment accepts demo mode.

**What the commands never do**
- Replace a key. When a key was lost, they refuse and say so: restore it from the backup.
- Run by themselves. The API, `upgrade` outside demo mode and the deployment never create either key.
- Set up a managed provider. A successful run in development says nothing about staging or production.

### Commands on an installation

Three operator commands change an installation that is there already: the two key commands above, `python -m app.enrolment` and the [import of an old SQLite database](../README.md#importing-the-old-sqlite-demo-database-one-time). Give them all settings of that one installation: `DATABASE_ADMIN_URL`, `DATABASE_URL`, `ZA_ENVIRONMENT` and its context key (`ZA_DB_CONTEXT_KEY`, or `ZA_DATA_DIR`). They refuse, before they change anything, when:

| Refused | Why |
|---|---|
| `ZA_ENVIRONMENT` is missing or not one of the four names | nothing is guessed |
| `DATABASE_URL` and `DATABASE_ADMIN_URL` lead to different databases, or that cannot be told | the settings of two installations are mixed, or one URL leads to a copy |
| the database does not hold the context key given here, or holds none | these are not the settings of its API, or it was never set up |
| the server records another environment for the database (`zoiko_assure.environment`) | today only test databases are recorded ([README](../README.md#tests-on-postgresql)) |

**What they cannot tell:** if both URLs lead to a restored copy and the context key is the original's, nothing distinguishes the two. Whether each database must have its environment on record, and where, is not decided. A database without a record is therefore not refused for that.

`python -m app.event_delivery status` and `release` refuse in the same cases. `status` changes nothing and ends with exit code 3 when an event is held. `release` puts one held event back in the queue and records who did it and why.

### Evidox commands

The operator commands of the public assistant (`python -m app.evidox.editorial_cli`, `outbox_cli` and `ops_cli metrics`) work on Evidox's own database, never on the platform's. They read `EVIDOX_DATABASE_URL`, `EVIDOX_MODE` and `ZA_ENVIRONMENT` from the environment of the process, not from `backend/.env`. The check is in `backend/app/evidox/installation.py`.

| Refused | Commands that change something | Commands that only read (`status`, `faq-show`, `metrics`) |
|---|---|---|
| `ZA_ENVIRONMENT` is missing or not one of the four names | yes | no |
| `EVIDOX_MODE` does not belong to that environment: `mock` to development, test or staging; `integrated` to staging; `production` to production | yes | no |
| `mock` with a PostgreSQL database, or another mode with an SQLite file | yes | no |
| `EVIDOX_DATABASE_URL` is missing outside mock mode, does not name exactly one host and database, or names the same database as `DATABASE_URL` or `DATABASE_ADMIN_URL` | yes | yes |
| the database holds the platform's tables, or an SQLite file holds anything that is not Evidox's | yes | yes |
| the server records another environment for the database | yes | yes, when `ZA_ENVIRONMENT` is given |
| the database has no Evidox tables | yes, except that `editorial_cli` makes a new local mock database | yes |

A refusal exits with 2 and changes nothing. Tables are made only in a local SQLite file, also when the assistant's API starts in mock mode; a shared or production database gets them from reviewed migrations, which do not exist yet.

`ops_cli health` and `disable-generation` open no database: they call the API at `--base`, which authorises them. The key is sent only over `https`, or to exactly `localhost` or `127.0.0.1`.

**What they cannot tell:** nothing in an Evidox database says which installation it belongs to. If `EVIDOX_DATABASE_URL` leads to another installation's Evidox database, and the server has no environment on record for it, the command works there. What should identify it is not decided.

### Evidox API start-up

The assistant's API makes the same checks as a command that changes something, with the same code. They run while the app is being made, so before the process answers any request or writes anything.

| Refused at start-up | In mode |
|---|---|
| `ZA_ENVIRONMENT` is missing or not one of the four names | every mode |
| `EVIDOX_MODE` does not belong to that environment, or is not a mode | every mode |
| `mock` with a PostgreSQL database, or another mode with an SQLite file | every mode |
| `EVIDOX_DATABASE_URL` does not name exactly one host and database, or names the same database as `DATABASE_URL` or `DATABASE_ADMIN_URL` | every mode |
| the database holds the platform's tables, whatever address led there | every mode |
| an SQLite file holds anything that is not Evidox's | `mock` |
| the server records another environment for the database (`zoiko_assure.environment`), or one that is none of the four | `integrated`, `production` |
| the server does not answer, or refuses one of these questions | `integrated`, `production` |

- **Give the service `ZA_ENVIRONMENT` in every mode, also on a local machine** (`development`). The drills start the same API in mock mode, so they need it too.
- **Two things are not refused:** a database whose environment is not on record (whether each must have one is not decided), and one that has no Evidox tables yet.
- **The database must be reachable at start-up.** A server that does not answer is waited for as long as the database driver does: about two minutes for each address of the host. Add `?connect_timeout=5` to `EVIDOX_DATABASE_URL` to wait five seconds instead (the driver's minimum is two). It applies to every later connection too. It limits only connecting, not a server that stops answering afterwards. `ZA_DB_CONNECT_TIMEOUT` is the platform API's setting, and Evidox does not read it.
- **Several worker processes** (`uvicorn --workers`): each one is refused, and no request is answered, but uvicorn itself keeps running and starts new ones. Watch the log or `/health`, not only the process.
- All of this is asked once, at start-up. A change while the service runs is noticed at its next start.

### Database context key

The API signs every database transaction with this key (`ZA_DB_CONTEXT_KEY`), and the database verifies it. It protects no stored data. If the database is given another key than the running API's, every signed-in user and every sign-in is refused at once, while `/health` still answers 200.

What `python -m app.migrate upgrade` does with the key it is given:

| The database holds | `staging`, `production` | `development`, `test` |
|---|---|---|
| no key yet (a new installation) | stores it. Without one it refuses: it never makes a key there | stores it, or makes one |
| the same key | continues | continues |
| another key | **refuses** before anything is changed (exit 2) | replaces it, with a warning |

`python -m app.migrate check-context-key` answers the same question without changing anything. The deployment runs it before the backup. Exit 0: the same key, or none yet. Exit 2: another key. Exit 1: it could not be checked.

**There is no procedure for changing this key in staging or production.** Whether and how to rotate it is a decision for Security. Do not work around the refusal by editing the database.

### WebAuthn step-up configuration

Removing an Organisation Admin (SA5 BE-01) needs a step-up: the Super Admin confirms with a security key registered to their account (`backend/app/step_up.py`). Four variables configure it.

`backend/app/webauthn_config.py` reads and checks them in two places:
- when the API starts;
- in the deploy step **Validate WebAuthn step-up configuration**, before the backup and the migrations.

A refused configuration stops the start-up or the deployment, and the message names the variable.

| Variable | What it controls | Required | Default when unset | Production format |
|---|---|---|---|---|
| `ZA_WEBAUTHN_RP_ID` | The relying-party ID: the domain every security key is registered to. The browser hashes it into each signed answer, and the API checks that hash. | In staging and production | The host of the first accepted origin, else `localhost` | A lower-case domain name with no scheme, port or path, e.g. `assure.example` |
| `ZA_WEBAUTHN_ORIGINS` | The browser origins whose answers the API accepts. Each answer records the page's origin, which must match one of these exactly. | In staging and production | `ZA_CORS`, else `http://localhost:5173` | Comma-separated `https://host[:port]` origins: lower case, no path, no default port. Must include `ZA_FRONTEND_URL`. |
| `ZA_WEBAUTHN_RP_NAME` | The service name the browser shows in its security-key prompt. Display only. | No | `Zoiko Assure` | Any non-blank text |
| `ZA_STEP_UP_MAX_AGE_SECONDS` | How long a session counts as stepped up after a confirmation. | No | `300` (five minutes) | A whole number of seconds, 1 or more |

**How the RP ID, the browser's host name and the origins relate**
- A page can use security keys only for an RP ID equal to its own host name, or to a parent domain of it. A page on `https://app.assure.example` can use `app.assure.example` or `assure.example`, but not `other.example`.
- So every origin in `ZA_WEBAUTHN_ORIGINS` must have a host equal to the RP ID, or ending in `.` followed by the RP ID. The check refuses any other origin.
- Browsers allow WebAuthn over `http` only on `localhost`. Every other origin must use `https`.
- An IP address cannot be an RP ID.
- Keys are bound to the RP ID. Changing it later makes every registered key unusable at once, and each account then needs the emergency recovery procedure below. Choose it once per environment.

**Development (localhost)**
- Leave all four variables unset. The RP ID is then `localhost` and the accepted origins are the API's `ZA_CORS` (default `http://localhost:5173`), as before.
- Open the frontend at `http://localhost:<port>`, not `http://127.0.0.1:<port>`: a page on an IP address cannot use the `localhost` RP ID.
- While `ZA_ENVIRONMENT` is `development` or `test`, these defaults are not checked. Any WebAuthn variable you do set is checked.

**Staging and production**
- Set `ZA_WEBAUTHN_RP_ID` and `ZA_WEBAUTHN_ORIGINS` as Environment variables. Where `ZA_ENVIRONMENT` names any other environment, nothing is derived from `ZA_CORS`. Without both variables, or with a `localhost` RP ID, the API refuses to start and the deploy step fails.
- `ZA_WEBAUTHN_ORIGINS` must list `ZA_FRONTEND_URL`; the deploy step checks this. Normally it is exactly `ZA_FRONTEND_URL`.
- Pass `ZA_ENVIRONMENT` to the running backend as well: without it the API does not start ([Environment name](#environment-name)).
- `ZA_WEBAUTHN_RP_NAME` and `ZA_STEP_UP_MAX_AGE_SECONDS` are optional. An Environment variable that isn't defined is treated as unset.

For example:

```
ZA_FRONTEND_URL=https://app.assure.example
ZA_WEBAUTHN_RP_ID=assure.example
ZA_WEBAUTHN_ORIGINS=https://app.assure.example
```

To run the same check yourself, run `python -m app.webauthn_config --frontend-url <ZA_FRONTEND_URL>` from `backend/` with the variables in the environment. It reads the process environment only, not `backend/.env`.

**A configuration that passes is not an approved security policy.** The check only confirms that browsers can use the configuration. These remain open owner decisions under ZA-IAM-001 and IAM-ADR-05, both still Proposed:
- the window's length (300 seconds is a placeholder pending ratification) and its binding to the session rather than to one action;
- the enrolment and recovery values below (code lifetime, request lifetime, who may approve a recovery), implemented on the project head's instruction of 7 December 2026 while the F1 decision record's owner approvals are blank;
- an independent approver for privileged revocations;
- attestation: none is requested, so any authenticator, including synced passkeys, is accepted.

### Enrolling a platform account's first security key

A signed-in session alone cannot register a security key (BE-01 F1, migration 0017). A copied session token could otherwise register the attacker's key to a keyless Super Admin and then remove Organisation Admins. What each step needs instead:

| Step | What it needs besides the signed-in session | Done by |
|---|---|---|
| First key | A single-use **enrolment code** issued on the server for that account | Operator command, then the account holder in the app |
| Another key | A confirmation with a key the account already has | Account holder (API) |
| Remove a key | A confirmation with another of the account's keys. The last key cannot be removed. | Account holder (API) |
| Replace lost keys | A recovery request, approved by **another** Super Admin with their own key | Both (API) |
| Replace lost keys with no second Super Admin | An emergency code issued by two operators under an incident reference | Operator command |

The app's security-key dialog covers the first key only. The other steps are API routes under `/api/auth/webauthn/` (`backend/app/step_up.py`) with no screen yet.

**Issuing a first-key code.** Run it where the deployment runs migrations, with the installation's own settings: `DATABASE_ADMIN_URL` (the migration role), `DATABASE_URL`, `ZA_ENVIRONMENT` and `ZA_DB_CONTEXT_KEY`. Every subcommand, `status` too, refuses an installation they do not belong to ([Commands on an installation](#commands-on-an-installation)):

```
cd backend
python -m app.enrolment issue --email <account e-mail> --issued-by "<your name>" --reason "<why>" [--minutes N]
```

- The account must be an active HUMAN platform account with no security key. A tenant account, or one that already has a key, is refused (exit 2).
- The code is 32 characters, printed once in groups of four. It is valid for 30 minutes by default (5 to 60), once, for that account only.
- Give it to the account holder yourself, in person or by a channel other than the platform. Never send it to the account's own e-mail address from the platform: whoever holds the session may hold the mailbox too.
- The account holder enters it in the security-key dialog with the new key. Spaces, hyphens and case do not matter.
- Only a SHA-256 hash is stored. The code is never written to the audit trail, logs or any later response. The audit trail records the code's ID, the operator, the reason, its use (session and key) and every refusal.
- To withdraw an unused code: `python -m app.enrolment revoke --code-id <id> --issued-by "<your name>" --reason "<why>"`.

**Lost keys.** The account holder signs in and asks for recovery (`POST /api/auth/webauthn/recovery-requests`, open for 24 hours). Another Super Admin who holds a security key then decides it:
- The approver checks the requester's identity outside the platform.
- They approve with their own key. The response returns a single-use recovery code once; the approver hands it over the same way as a first-key code.
- Or they reject the request.

Nobody can decide their own request: the API refuses it, and so does a database constraint. Registering a key with the recovery code revokes every earlier key of the account and ends its other sessions.

**Emergency recovery.** Use this only when no second Super Admin with a key can approve:

```
python -m app.enrolment issue --email <account e-mail> --recovery --issued-by "<operator 1>" \
    --second-operator "<operator 2>" --incident <reference> --reason "<why>"
```

The two operators must be different people. The audit trail records both names and the incident reference as `auth.emergency_recovery_code_issued`.

**Keep two Super Admins with keys.** `python -m app.enrolment status` lists the platform accounts with their keys and live codes. It exits 3 when fewer than two active Super Admins hold a key: lost-key recovery then depends on the emergency procedure.

**Deploying this change.** Migration 0017 must be applied before the release that contains it starts; the API refuses to start on an older schema. Existing keys keep working. A keyless platform account needs a first-key code from the operator before it can confirm anything.

## Current deployment blockers

1. **DEPLOYMENT TARGET REQUIRED.** The repository defines no hosting target: no infrastructure code or platform config (G-10). It has container images ([docker.md](docker.md)), but no registry to keep them in, and the Compose stack is for development only. Choose a target, then:
   - implement the two deploy steps and the pre-migration backup step in `deploy-environment.yml`
   - provide persistent, backed-up storage for `ZA_DATA_DIR`
   - set the variables and secrets above
2. **KEY PROVIDER REQUIRED.** Staging and production need a managed key provider, and none is chosen (ZA-ADR-001 OPEN-01: CTO, Security, Privacy/Legal). Until one is built, the step **Validate environment and key storage** stops every deployment, and the API refuses to start there. Then:
   - build its operations in `backend/app/engines/keys.py`, and name it in `MANAGED_PROVIDERS` in `backend/app/environment.py`
   - give the workflow access to it, for the step **Check that the installation's keys are provisioned**
   - have an operator provision both keys, once per environment
3. **Resolved by Stage 1 (M-01): versioned migrations.** The schema is now versioned Alembic revisions, applied by `python -m app.migrate` in the deploy's own migration step ([database-migrations.md](database-migrations.md)). The step is implemented, and runs once the backup step before it exists.
4. **Partly resolved: the API and the owner credential.**
   - **Resolved:** API start-up no longer performs DDL. It only checks, read-only, that the schema is at its head revision and that the runtime role is least-privilege.
   - **Still open:** API start-up no longer needs `DATABASE_ADMIN_URL`: its checks run as the runtime role, and `python -m app.migrate upgrade` runs the one-time account bootstrap and the demo seed. The API skips the variable in `backend/.env`, but one set in its process environment is still used for the start-up role check, so a deployment must give the API `DATABASE_URL` only.
   - **Next:** before the first production deployment, a backend change should let the API serve with the runtime role only. This depends on the system-job design in Stage 2 of [backend-architecture-roadmap.md](backend-architecture-roadmap.md).

## Troubleshooting

### frontend

**`npm ci` fails**
- `package-lock.json` is out of sync with `package.json`. Run `npm install` in `frontend/` and commit the lockfile.

**tsc or build errors**
- Reproduce with `cd frontend && npm ci && npx tsc --noEmit && npm run build`.
- A clean checkout has no `next-env.d.ts` or `.next/`. Delete both locally to reproduce exactly.

### backend-unit

**`pip check` fails**
- A requirement conflict. Pin or adjust `backend/requirements.txt`.

**Gate reports an "unexpected reason" skip**
- Only `PostgreSQL-only` skips are allowed outside PostgreSQL.

### backend-postgres

**"did not become healthy"**
- The container log tail is printed in the step.

**"not a PostgreSQL URL"**
- The provisioning step failed or was skipped. Look at it first.

**RLS gate shows skipped tests**
- The tests ran without PostgreSQL. This is the failure the gate exists to catch.

**The migration step fails with "expected an empty database"**
- The RLS database was not fresh. CI creates it in the provisioning step; locally, use a new database.

**Tests of evidence, packages or signing keys fail, and only on a reused local database**
- Use a fresh database per run. A reused database points at evidence files, and holds signatures, from an earlier session whose files and keys are gone.

**Reproduce locally** against a disposable PostgreSQL 17 database, never a shared one:
```
# as the superuser: create role assure (NOSUPERUSER CREATEROLE) and database assure_test owned by it, and record it with
#   ALTER DATABASE assure_test SET zoiko_assure.environment = 'test';
# then:
cd backend
export ZA_ENVIRONMENT=test
export ZA_TEST_DATABASE_ADMIN_URL="postgresql+psycopg://assure:<owner-password>@127.0.0.1:<port>/assure_test"
export ZA_TEST_DATABASE_URL="postgresql+psycopg://assure_app:<app-password>@127.0.0.1:<port>/assure_test"
python -m pytest tests --junitxml=report.xml
python ../.github/scripts/junit_gate.py --report report.xml --no-skips --require test_rls=5 --require test_migrations=16 --require test_immutability=7 --require test_snapshot_determinism=4 --require test_rule_integrity=19
```

### security

**Hygiene failure**
- Remove the file from the repository, and rotate the credential if it was real.
- Deleting it in a later commit doesn't remove it from history.

### Deploy

**DEPLOYMENT TARGET REQUIRED**
- Expected until a hosting target and its backup step are implemented.

**Migrations refused** (the `status` step exited 2)
- The database has drifted from the recorded baseline, has an unknown revision, or has an inconsistent version table. Nothing was changed.
- See [database-migrations.md](database-migrations.md#troubleshooting).

**Configuration errors**
- Each missing or invalid setting is listed by name.

**Production approval** (job `production-approval`)
- Each missing setting of the `production` environment is listed. Set it under Settings → Environments, then run the failed jobs again.

**Environment or key storage refused** (step **Validate environment and key storage**)
- The message names the variable: `ZA_ENVIRONMENT` or `ZA_KEY_PROVIDER`. Nothing was changed.
- Expected for every value of `ZA_KEY_PROVIDER` until a managed provider is built.

**Database context key refused** (step **Check the database context key**)
- `the database already holds a context key, and it is not the one given here`: the secret `ZA_DB_CONTEXT_KEY` is not the key this installation's API uses. Nothing was backed up, migrated or deployed, and the running API is unaffected. Put the right key back in the secret.
- Any other message: the key is missing or malformed, or the database could not be reached.

**Keys not ready** (step **Check that the installation's keys are provisioned**)
- `NOT_PROVISIONED`: a new installation. An operator provisions both keys, then the deployment is run again.
- `KEY_LOST`: restore the key. Never work around this with a new one.
- `KEY_CONFLICT` or `KEY_UNUSABLE`: the stored key is another installation's, or damaged. Restore the right one.
- The migrations are already applied by then. The earlier release keeps running, and running the deployment again applies nothing twice.

**CORS configuration refused** (step **Validate CORS origins**)
- The message gives the position of each refused `ZA_CORS` entry, not its value.
- The API applies the same rules at start-up, apart from the check that `ZA_FRONTEND_URL` is listed. To run the check yourself, run `python -m app.cors --frontend-url <ZA_FRONTEND_URL>` from `backend/` with `ZA_ENVIRONMENT` and `ZA_CORS` in the environment.

**WebAuthn configuration refused** (step **Validate WebAuthn step-up configuration**)
- Each problem is listed with the variable it concerns. See [WebAuthn step-up configuration](#webauthn-step-up-configuration).
- The API applies the same rules at start-up, apart from the check that `ZA_FRONTEND_URL` is listed. A backend started with a refused configuration does not start, and reports the same problems.

**Verification failures**
- The step summary shows each check with its HTTP status.
- A failure after a deploy step means traffic must stay on, or return to, the previous revision.
