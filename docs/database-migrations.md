# Database migrations

> **Scope:** how the Zoiko Assure PostgreSQL schema is created, changed, verified and recovered. Stage 1 (M-01) of [backend-architecture-roadmap.md](backend-architecture-roadmap.md).
> **Requirements:** ZA-DAT-001 DAT-REQ-023 (versioned migrations), DAT-REQ-039/040 (reviewed, reproducible schema changes), DAT-REQ-004 (least-privilege roles), QA-REQ-035 (fresh install and upgrade tested).
> **Not covered:** this is the migration foundation, plus database-enforced immutability of completed results (Stage 2c). It does not make the backend production-ready; see [What is not enforced yet](#what-is-not-enforced-yet).

## Contents

1. [How the schema is managed](#how-the-schema-is-managed)
2. [Database states](#database-states)
3. [Commands](#commands)
4. [Procedures](#procedures): local development, [automatic migration of a disposable development database](#automatic-migration-of-a-disposable-development-database), new database, deployment
5. [Rollback and forward recovery](#rollback-and-forward-recovery)
6. [Writing a new migration](#writing-a-new-migration)
7. [Troubleshooting](#troubleshooting)
8. [What is not enforced yet](#what-is-not-enforced-yet)

---

## How the schema is managed

### Before Stage 1 (for reference)

Every API start-up on PostgreSQL ran `pg_bootstrap.bootstrap()` with the owner role (`DATABASE_ADMIN_URL`), holding advisory lock `724501`:

1. Created or updated the runtime role `assure_app` and checked that it was least-privilege.
2. Ran `Base.metadata.create_all`, which creates missing tables but never alters an existing one.
3. Ran `backend/db/postgres_rls.sql` through a raw cursor: the `tenant_isolation` policies on 41 tables, the `assure_current_tenant()` and `assure_system()` functions, the runtime-role grants, and the append-only triggers on `evidence_ledger_event` and `platform_audit_event`.

The consequences:
- There was no schema version.
- A model change never reached an existing database.
- Every start ran DDL.
- The deploy pipeline stopped before any schema change ("BLOCKED — VERSIONED MIGRATION SYSTEM REQUIRED").

### Now

| Part | Where | Role |
|---|---|---|
| Migration tool | `backend/app/migrate.py` (`python -m app.migrate`) | Owner/migration role (`DATABASE_ADMIN_URL`) |
| Revisions | `backend/migrations/versions/` | Applied in order. Each has a revision ID and a `down_revision` |
| Revision 0001 | `0001_baseline_schema.py` | The 63 tables, exactly as `create_all` built them. Irreversible |
| Revision 0002 | `0002_rls_grants_and_append_only_triggers.py` | The former `db/postgres_rls.sql`, byte for byte, plus one `REVOKE` on `alembic_version` |
| Revision 0003 | `0003_immutable_completed_results.py` | Completed results are immutable (audit I-02). The runtime role loses `UPDATE`/`DELETE` on 11 tables, keeping column-level `UPDATE` only for source-run completion and IPE anomaly disposition. Row triggers also stop the owner role's `UPDATE`/`DELETE`; the owner can still disable a trigger with DDL (audit finding A10). Reversible |
| Revision 0004 | `0004_immutable_published_catalogue.py` | Published catalogue artefacts are immutable (DAT-REQ-012): rule versions, content releases, set versions and released fact definitions. The runtime role keeps `SELECT`/`INSERT` only, and the same row trigger stops `UPDATE`/`DELETE` by every role (the owner can still disable it with DDL; A10). Publication writes each row once. Reversible |
| Revision 0005 | `0005_platform_rows_platform_scope_only.py` | No-tenant (platform) rows of `platform_audit_event` and `platform_outbox_event` are visible and insertable only while a transaction carries no tenant scope, and no ordinary scope can update or delete them; tenants see and write only their own rows (Task 2 outbox remediation). `assure_system()` and the missing `FORCE` are unchanged (Task 1). Reversible |
| Revision 0006 | `0006_auth_session_token_hash.py` | `auth_session.token_hash` (unique): sessions are found by the SHA-256 of an opaque random token, which is never stored. Sessions created before the upgrade can no longer be used (sign in again). Reversible |
| Revision 0010 | `0010_governance_projection_guards.py` | The six Stage 3c state projections (exceptions, compensations, issues, legal holds, evidence conflicts, occurrences): the runtime role loses table-wide `UPDATE`/`DELETE` and keeps `UPDATE` on each table's lifecycle columns only; `immutable_columns` (all other columns, and `DELETE`) and `lifecycle_final` (terminal states frozen) triggers apply to every role. Privileges and triggers only, no data change. Reversible |
| Revision 0011 | `0011_authority_grant_events.py` | Agent authority grants (Stage 3c): new append-only `ai_authority_grant_event` (FORCE RLS, tenant policy, runtime SELECT/INSERT only). `ai_authority_grant` keeps runtime `UPDATE` on `status` only, with `immutable_columns` and `lifecycle_final` (REVOKED is final) for every role. `ai_policy_decision_receipt` becomes append-only. CHECK: `authority_level` in A0–A4 (ZA-DOM-001; DAT-REQ-039 review R039-02). No backfill: existing grants have no recorded history. Reversible (downgrade drops post-migration grant history) |
| Revision 0012 | `0012_connector_certification_history.py` | Global connector certification registry (Stage 3c). New append-only `integration_connector_certification_event`. RLS (FORCE) on the registry and its history: every runtime context may read the registry; updates, and history reads and inserts, are allowed only in a verified platform-principal context (0007 predicates; not system scope). The runtime role cannot INSERT registry rows (review R039-03). The runtime role may UPDATE only `certification` and `runtime_health`, and DELETE is refused for every role. No backfill. Reversible. Design: [connector-certification-history-design.md](connector-certification-history-design.md) |
| Revision 0013 | `0013_contract_version_certification.py` | Version-level certification (D2). Extraction and mapping contract versions become certification subjects: `UNIQUE (connector_id, version)`, a foreign key to the connector, GLS certification codes only (CHECK), FORCE RLS as in 0012 (read all; update only as a verified platform principal), runtime UPDATE on `status` only, no INSERT (review R039-03), no DELETE. `evidence_source_run` references them by foreign key. The 0012 history gains `subject_type` / `subject_id` (expand only; existing rows default to the connector). No backfill. Downgrade refuses if contract-level history exists. Design: [connector-version-certification-design.md](connector-version-certification-design.md) |
| Revision 0009 | `0009_scoped_role_registry.py` | Scoped role registry (Stage 4b): `iam_role_assignment` (explicit TENANT / LEGAL_ENTITY / PLATFORM scope, validity window; only the closure columns can change) and append-only `iam_role_assignment_event`, both FORCE RLS. Backfills every `org_actor.roles` entry as an assignment valid from the migration (no invented history); `org_actor.roles` becomes a cache. Reversible (downgrade drops entity-scoped assignments; the cache keeps organisation-wide roles) |
| Baseline fingerprint | `backend/migrations/baseline_schema.json` | Normalised description of the schema at 0002. Used only to validate databases created before Stage 1 |
| Version record | table `alembic_version` | One row: the current revision. The runtime role has no privilege on it |
| API start-up | `backend/app/main.py` | **Read-only.** Checks that both roles connect, the server does not record the database as one of another environment ([Environment name](ci-cd.md#environment-name)), the schema is at this build's head revision, and the runtime role is least-privilege. Otherwise it refuses to start |

Every `upgrade` runs as **one transaction** holding the same advisory lock (`724501`). That transaction covers provisioning the runtime role, validating the database, any stamp, and every pending revision. PostgreSQL DDL is transactional, so a failure anywhere rolls the whole run back.

The baseline is not a reconstruction. On an empty PostgreSQL 17 database, revisions 0001 and 0002 produce the same schema as the old start-up code:
- `pg_dump --schema-only`: 382 normalised statements, identical (`alembic_version` excluded).
- Catalogue fingerprint: identical, digest `663cea6c…`.

`tests/test_migrations.py` re-checks this in CI.

SQLite exists only for isolated test runs (`ZA_ALLOW_SQLITE=1`). There, start-up still calls `create_all`, and migrations do not apply.

---

## Database states

`python -m app.migrate status` classifies the database without changing it.

| State | Meaning | `status` exit | `upgrade` does |
|---|---|---|---|
| `EMPTY` | No tables | 1 | Builds 0001 → head |
| `CURRENT` | At this build's head revision | 0 | Nothing (no-op) |
| `BEHIND` | At an earlier known revision | 1 | Applies the pending revisions in order |
| `UNVERSIONED_BASELINE` | Created by the pre-Stage-1 start-up, and every table, column, constraint, index, policy, trigger, function and runtime-role grant matches `baseline_schema.json` | 1 | Records 0002 (no object is re-created), then continues to head |
| `UNVERSIONED_MISMATCH` | Tables without a version, **not** matching the baseline (drift, a partial schema, another application) | 2 | **Refuses**, lists the differences, changes nothing |
| `UNKNOWN_REVISION` | The recorded revision is not in this build's history (a newer build ran, or a branch) | 2 | **Refuses**, changes nothing |
| `INCONSISTENT` | A version table with no revision, next to existing tables | 2 | **Refuses**, changes nothing |

**A version is never recorded without validation.** The only automatic stamp is `UNVERSIONED_BASELINE`, and it runs only after the full comparison has passed, inside the same transaction as the upgrade. The raw `alembic upgrade`, `alembic downgrade` and `alembic stamp` commands are refused by `migrations/env.py`.

---

## Commands

Run from `backend/` with the virtualenv's Python. Every command reads `DATABASE_ADMIN_URL` and `DATABASE_URL` from the environment or `backend/.env`. Output names `user@host:port/database` and never a password. A refusal for the recorded environment (below) names neither.

`upgrade` needs `ZA_ENVIRONMENT` (`development`, `test`, `staging` or `production`) and changes nothing without it. In staging and production it also refuses `ZA_DEMO_MODE=1`, and a missing `ZA_DB_CONTEXT_KEY` or key file: it never generates a key there. If the database already holds another context key, it refuses before anything is changed ([Database context key](ci-cd.md#database-context-key)).

`upgrade` and `downgrade` also compare `ZA_ENVIRONMENT` with the environment that the PostgreSQL server records for the database (`zoiko_assure.environment`). If the record names another environment or none of the four, holds two different values, or cannot be read, they exit 2 before anything is changed, the runtime role and the version table included. A database without a record is migrated as before: whether each must have one is not decided. Neither command writes the record. The usual cause is another installation's `DATABASE_ADMIN_URL`: use that installation's settings, and do not change the record to get past the refusal.

| Command | Changes the database? | Purpose |
|---|---|---|
| `python -m app.migrate status` | No | Report the state. Exit 0 current, 1 work due, 2 refused |
| `python -m app.migrate upgrade` | Yes | Validate, then migrate to head (or `--to REV`), in one transaction |
| `python -m app.migrate check` | No | At head; no drift between `app/models.py` and the database (an autogenerate comparison); row-level security and a policy on every table carrying `tenant_id` (except `org_actor`, by design) |
| `python -m app.migrate check-context-key` | No | Before a deployment's backup. Exit 0: the database holds the context key given here, or none yet; 2: another one; 1: could not be checked |
| `python -m app.migrate downgrade REV --confirm` | Yes | **Disposable databases and rehearsals only.** 0002 → 0001 turns tenant isolation off. 0001 cannot be downgraded |
| `python -m app.migrate provision-evidence-key --operator NAME`, `provision-signing-key --operator NAME` | Yes (one audit record) | Once per installation: create its evidence master key and its signing key. They never replace a key ([Keys of an installation](ci-cd.md#keys-of-an-installation)), and refuse an installation that these settings do not belong to ([Commands on an installation](ci-cd.md#commands-on-an-installation)) |
| the same two with `--check` | No | Report only. Exit 0: provisioned; 2: not, or refused; 1: could not be checked |
| `python -m app.migrate fingerprint` | No | Print the normalised schema description (maintainers) |

The plain `alembic` command remains available for authoring and read-only commands: `revision --autogenerate`, `check`, `history`, `heads`, `current`.

---

## Procedures

### Local development: the first time after Stage 1

Your existing development database (`assure` on `127.0.0.1:5433`) was created by the old start-up. Until it is migrated, the API refuses to start with `Database schema is not at the revision this build requires`.

1. **Stop the backend.**
2. **Back up the database and the evidence store together.** Payloads in `backend/var/` can't be decrypted without their keys, and they belong to this database.

   ```powershell
   $stamp = Get-Date -Format yyyyMMdd-HHmmss
   New-Item -ItemType Directory -Force "$env:USERPROFILE\zoiko-assure-backups" | Out-Null
   # prompts for the owner (assure) password
   & "C:\Program Files\PostgreSQL\17\bin\pg_dump.exe" -h 127.0.0.1 -p 5433 -U assure -d assure --format=custom `
       --enable-row-security --file "$env:USERPROFILE\zoiko-assure-backups\assure-$stamp.dump"
   & "C:\Program Files\PostgreSQL\17\bin\pg_restore.exe" --list "$env:USERPROFILE\zoiko-assure-backups\assure-$stamp.dump" | Select-Object -First 5
   Copy-Item -Recurse backend\var "$env:USERPROFILE\zoiko-assure-backups\var-$stamp"
   ```

   `pg_restore --list` must print the archive header. If it doesn't, the backup is unusable: stop here.

   From revision 0007, every tenant table has `FORCE ROW LEVEL SECURITY`. Without `--enable-row-security`, `pg_dump` stops with "query would be affected by row-level security policy". With it, the owner login reads every row through its explicit `migrator_all` policy (`USING (true)`). A dump taken without the flag is incomplete: delete it.
3. **Check, migrate, verify:**

   ```powershell
   Set-Location backend
   .\.venv\Scripts\python.exe -m app.migrate status    # expect UNVERSIONED_BASELINE ("matching the 0002 baseline exactly"), exit 1
   .\.venv\Scripts\python.exe -m app.migrate upgrade
   .\.venv\Scripts\python.exe -m app.migrate check     # expect "check passed"
   ```

   If `status` reports `UNVERSIONED_MISMATCH`, read [Troubleshooting](#troubleshooting). Never stamp the database by hand.
4. **Start the backend as usual.** The start-up log names the schema revision.

After a pull that adds a revision, `status` reports `BEHIND`. Back up, then run `upgrade` and `check` again.

### Automatic migration of a disposable development database

**Creating a migration** (writing a revision; see [Writing a new migration](#writing-a-new-migration)) is never automatic. **Executing** reviewed revisions can be automatic, but only on a local database you have explicitly approved as disposable. Everything else is migrated by a person with `python -m app.migrate upgrade`, after a backup.

**How it works.** With `ZA_AUTO_MIGRATE` set, API start-up (`app/main.py`) runs `python -m app.devmigrate` as a separate operator process before its usual read-only checks. That child process:
1. refuses unless every condition below holds, and changes nothing when it refuses;
2. checks the database's identity and approval marker over a read-only connection;
3. applies the pending revisions with the existing runner (`migrate.upgrade`: one transaction, the migration advisory lock, full rollback on failure);
4. verifies the result (`status` must be current, and `check` must pass), then runs the same idempotent account bootstrap as `upgrade`.

The API then performs its normal checks (head revision, least-privilege runtime role, context key). It starts only if they pass.

The API process itself still never reads the migration credential (DAT-REQ-004; ZA-DAT-001 §13). Only the child does, as `python -m app.migrate` does.

**All of these are required.** If any is missing, nothing is migrated:

| Condition | Setting or check |
|---|---|
| Development environment | `ZA_ENVIRONMENT=development`, exactly. `production`, `staging`, `test`, unset or anything else is refused |
| Opt-in | `ZA_AUTO_MIGRATE=true` (or `1`, `yes`) |
| One identifiable target | `DATABASE_ADMIN_URL` and `DATABASE_URL` both PostgreSQL, on the same host, port and database |
| Local only | Host `127.0.0.1`, `localhost` or `::1`; shared and remote databases are always refused |
| Allowlisted | `ZA_AUTO_MIGRATE_DATABASES` lists `host:port/database` exactly (comma-separated) |
| Not protected | The name `assure` (the canonical local database) is protected on every host; so is anything in `ZA_PROTECTED_DATABASES` (names or `host:port/database`) |
| Identity and approval in the database | The server reports that database name, and the database's comment is the approval marker, which only its owner can set |

**Approve a disposable database.** Do this once, as the database owner. Never do it for `assure`.

```sql
-- psql -h 127.0.0.1 -p 5433 -U assure -d postgres   (owner role; example name)
CREATE DATABASE assure_dev_scratch OWNER assure;
COMMENT ON DATABASE assure_dev_scratch IS 'zoiko-assure:auto-migrate-approved';
```

```ini
# backend/.env: example values only, never real credentials
ZA_ENVIRONMENT=development
ZA_AUTO_MIGRATE=true
ZA_AUTO_MIGRATE_DATABASES=127.0.0.1:5433/assure_dev_scratch
DATABASE_ADMIN_URL=postgresql+psycopg://assure:<owner-password>@127.0.0.1:5433/assure_dev_scratch
DATABASE_URL=postgresql+psycopg://assure_app:<runtime-password>@127.0.0.1:5433/assure_dev_scratch
# optional: further databases never to migrate automatically
# ZA_PROTECTED_DATABASES=assure_shared,127.0.0.1:5433/assure_demo
```

**What start-up does in each case:**

| Situation | Start-up |
|---|---|
| `ZA_AUTO_MIGRATE` unset or false | Exactly as before: if revisions are pending, start-up stops with `Database schema is not at the revision this build requires` |
| Enabled, approved database, revisions pending | The revisions are applied and verified, then the API starts. The log shows `AUTO-MIGRATE user@host:port/db: applied; before: …; after: …` |
| Enabled, approved database, nothing pending | Starts normally (`nothing to apply`) |
| Enabled, but the database is refused (protected, not allowlisted, no marker, wrong identity) | Warns `AUTO-MIGRATE REFUSED: <reason>`. Starts if the schema is already current; otherwise stops with the schema-version error plus the refusal reason |
| Enabled while `ZA_ENVIRONMENT` is `production`, `staging`, unset or unknown | Refuses to start (`ZA_AUTO_MIGRATE is set but …`); no migration process is started and no migration credential is read |
| A revision fails | The transaction rolls back, the database stays at its previous revision, and the API does not start (`automatic development migration failed: …`) |
| Several processes start together | The migration advisory lock serialises them: one applies the revisions, the others find the database current |

Logs name `user@host:port/database` only; URL passwords are removed from every message.

**Disable it.** Remove `ZA_AUTO_MIGRATE`, or set it to `false`. To withdraw a database's approval, run `COMMENT ON DATABASE <name> IS NULL`.

**Run it by hand.** `python -m app.devmigrate` (from `backend/`) applies the same checks without starting the API. Exit codes: 0 applied or nothing to do, 3 refused, 1 failed. `python -m app.migrate upgrade` remains the manual runner for every database.

**Production, staging and protected databases.**
- Production and staging are migrated only by the deployment workflow's migration step, after a backup (see [Deployment](#deployment)).
- `assure` and any protected database are migrated only by a person, following [Local development: the first time after Stage 1](#local-development-the-first-time-after-stage-1).

**After a failure.**
1. Read the `AUTO-MIGRATE FAILED` line.
2. Run `python -m app.migrate status`. The database is still at its previous revision, because the failed run rolled back completely.
3. Fix the revision, in a new revision if it was ever applied anywhere else.
4. Restart the API.

Never stamp the database, skip a revision or downgrade to get past a failure. A disposable database can instead be dropped and re-created, which is a manual decision.

**Limitations.**
- Revisions are applied when the API process starts. With `uvicorn --reload`, a pulled revision is applied on the next worker start, since every reload starts a fresh worker.
- The check takes about a second, plus `check` time when there is something to apply.

### A new, empty database

Create the owner role and the database as in the README (step 2), then run `upgrade` and `check`, and provision the two keys ([README](../README.md), step 4). `upgrade` also creates the runtime role `assure_app` with the password in `DATABASE_URL`. Roles belong to the whole PostgreSQL server, so use the same `assure_app` password everywhere on one server.

### Deployment

`.github/workflows/deploy-environment.yml` runs, in order:

1. **Validate configuration.**
2. **Verify the release bundle** (checksums and commit).
3. **Build the frontend.**
4. **Prepare the migration tool** from the release bundle's own `backend-src.tar.gz` and dependency lock, never a fresh dependency resolution.
5. **Validate the environment and its key storage**, the CORS origins and the WebAuthn configuration, with the release's own checks.
6. **Check the database context key**, read-only. If the database already holds another key, the deployment stops here.
7. **Back up the database before migrating.** Target-specific; fails closed until a hosting target exists (G-10). It must produce a restorable backup and record its identifier.
8. **Apply approved database migrations.** Only this step and the two key checks receive the migration credential (`ZA_MIGRATION_DATABASE_URL` as `DATABASE_ADMIN_URL`). It also receives `ZA_DATABASE_URL`, so that it can provision and verify the runtime role, and `ZA_DB_CONTEXT_KEY`, the API's own context key. It runs:
   - `status`: exit 2 stops the deployment, with nothing changed.
   - `upgrade`: one transaction; a failure stops the deployment. It checks the context key again, under its lock.
   - `check`: read-only verification.
9. **Check that the installation's keys are provisioned**, read-only. A missing key stops the deployment.
10. **Deploy the backend**, then verify it. The API refuses to start unless the schema is at the release's head revision.

There is no reset, `DROP`, test seed or Customer Zero seed anywhere in this path.

---

## Rollback and forward recovery

| Situation | What happens / what to do |
|---|---|
| A migration fails during `upgrade` | The transaction rolls back automatically: the database stays at its previous revision, with no partial objects or rows. The deployment stops before the backend step, and the previous release keeps serving. Fix the revision in a new release. |
| A migration succeeded but is wrong, and data written since matters | **Forward recovery:** write a new, reviewed revision that corrects it, and deploy it through the normal path. This is the default for staging and production. |
| A migration succeeded and must be undone completely | Restore the pre-migration backup into a **new** database, verify it (`status`, `check`, start the previous release against it), then point the environment's URLs at it. Anything written after the backup is lost, so that is a business decision. Do not restore over the live database in place. |
| The application code must go back one release after a migration | The previous build refuses to start on a schema it doesn't know (`UNKNOWN_REVISION`). Use forward recovery, or restore the backup taken before that migration. A tested `downgrade` is for rehearsals and disposable databases; using it on a real database is an exception that needs its own reviewed decision. |
| **Reverting Stage 1 itself** | Stage 1 changed no table, column, policy or grant; the only addition is the `alembic_version` table. Revert the code, then, with a backup, run as the owner role: `DROP TABLE alembic_version;`. The old start-up code would otherwise grant `assure_app` DML on that table on its next start. The database is then exactly as before Stage 1. |

**Restoring a backup into a new database** (example for the development server):

```powershell
# as the owner role; prompts for its password
& "C:\Program Files\PostgreSQL\17\bin\createdb.exe" -h 127.0.0.1 -p 5433 -U assure assure_restored
& "C:\Program Files\PostgreSQL\17\bin\pg_restore.exe" -h 127.0.0.1 -p 5433 -U assure -d assure_restored --exit-on-error <backup>.dump
```

Do not add `--no-owner`: it makes the sign-in role `assure` the owner of every table again, which `check` reports. Then set both URLs to `assure_restored`, restore the matching `backend/var` copy, and run `python -m app.recovery verify`. [Backup and recovery](backup-and-recovery.md) is the whole procedure, also for a new server.

---

## Writing a new migration

1. Change `app/models.py`.
2. Against a **development** database at head, generate a draft:

   ```
   cd backend
   .venv\Scripts\alembic.exe revision --autogenerate --rev-id 0003 -m "short description"
   ```

   Revision IDs are four-digit, sequential, and never reused.
3. **Review it by hand.** Autogenerate drafts; it does not decide. Check for:
   - Renames: autogenerate drops and re-adds, losing data. Use `op.alter_column` or a copy.
   - Server defaults, enum and type changes.
   - Data backfills, which must never fabricate history (DAT-REQ-024).
4. **New tables:**
   - **Grant the runtime role explicitly.** 0002's `GRANT … ON ALL TABLES` covered only the tables that existed then.
   - **New tenant tables need RLS:** `ENABLE ROW LEVEL SECURITY` plus a `tenant_isolation` policy. `check` fails without them.
   - **Decide whether rows are mutable**, and record it in `tests/test_immutability.py`.
     - A completed result (an evaluation, snapshot, attestation, package or integrity artefact) gets `SELECT, INSERT` only, plus the `append_only` trigger, in the same migration.
     - A row that a code path still completes in place gets column-level `UPDATE` and the `immutable_columns` trigger listing those columns.
     - The generated test fails for any table whose grants match no classification.
5. **Write and test `downgrade()`.** If a step can't be reversed without losing data, make `downgrade()` raise with an explanation, as 0001 does.
6. Test on a disposable database: `upgrade`, then `downgrade <previous> --confirm`, then `upgrade` and `check`. CI does the same for the newest revision, plus the no-drift and RLS-coverage gates.
7. Never edit a revision that has been applied anywhere outside your machine. Correct it with a new revision. Never regenerate `baseline_schema.json`: it describes 0002 permanently. Its `fingerprint --write` refuses any revision other than 0002.

**Completed results are never corrected in place** (DAT-REQ-011, STA-REQ-019, IPE-REQ-025, EVD-REQ-026). A correction is a new evaluation, snapshot or package. Only the owner role can get past the triggers, and only by `ALTER TABLE … DISABLE TRIGGER` inside a reviewed migration's transaction, where it is visible and attributable.

**Destructive changes** (dropping a column or table, narrowing a type) go in two releases. First stop writing and reading the old thing; then remove it in a later revision, after a backup.

---

## Troubleshooting

**`UNVERSIONED_MISMATCH` on a database created by the old start-up.** Each difference is listed as `missing from database` or `not in baseline`:
- If the drift is accidental (a manual change), restore from a backup or revert the manual change, then retry.
- If the extra objects are intentional, they need a reviewed decision and a corrective migration.

Either way, do not stamp by hand: that would hide the drift from every later check.

**`UNKNOWN_REVISION`.** The database has been migrated by a newer build, or by a branch. Deploy that build, or restore the matching backup.

**`INCONSISTENT`.** Someone created or emptied `alembic_version` by hand. Investigate before doing anything else.

**`Cannot connect to PostgreSQL with DATABASE_ADMIN_URL`.** Check the service, the owner role's password and the database name. The message never contains the password.

**The API says `Runtime role 'assure_app' does not exist`.** The database has not been migrated yet. Run `upgrade`, which provisions the role.

**`Refusing to start: runtime role 'assure_app' is not least-privilege (…)`** (`RuntimeRoleError`, from the API or the migration tool). The runtime role has gained a privilege such as `CREATEROLE` or `BYPASSRLS`, or owns objects. Remove it as a superuser, then retry. The tool never grants it.

---

## What is not enforced yet

These are tracked in [backend-architecture-audit.md](backend-architecture-audit.md) and the roadmap ([§6 gap matrix](backend-architecture-roadmap.md#6-stage-2-gap-matrix)):

- **Isolation (Stage 2a/2b, blocked on the system-job design decision):**
  - RLS is `ENABLE`d, not `FORCE`d.
  - The `assure_system()` bypass is a session variable the runtime role can set (I-01, Critical).
- **Done in Stage 2c (revision 0003):** completed results are immutable to the runtime role and, through triggers, to the owner role (I-02).
- **Done (revision 0004):** the published catalogue (rule versions, content releases, set versions, released fact definitions) is immutable the same way (DAT-REQ-012). Catalogue rows whose lifecycle still changes in place (source records, provisions, requirement versions) are not covered yet (I-04).
- **Still in place:** revision and governance rows are overwritten in place (I-04). They stay writable until Stage 3 replaces those writes with events.
- **The API and the owner credential.** API start-up no longer runs the one-time account bootstrap or the demo seed: `python -m app.migrate upgrade` runs both, as the owner role, and the start-up checks run as the runtime role. The API skips `DATABASE_ADMIN_URL` in `backend/.env`, but one set in its process environment is still used for the start-up role check, so a deployment must give the API `DATABASE_URL` only (`docs/ci-cd.md`, deployment blockers).
- **Deployment:** no hosting target is chosen (G-10), and the pre-migration backup step is target-specific.
- **Governance:** G-01 (Python or Go runtime) is unresolved.
  - It does not block Stage 1: migrations are SQL schema history, and this tool can stay an operations tool whichever runtime is chosen.
  - A Go runtime would need to read the same `alembic_version` record, or adopt an equivalent check, before it could take over start-up.
