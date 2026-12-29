# Running Zoiko Assure in Docker

`docker-compose.yml` runs the whole platform on one machine, for development: the frontend, the API and PostgreSQL 17, and optionally Redis and the Evidox assistant. It has a database, keys and passwords of its own, and never uses the PostgreSQL on `127.0.0.1:5433`, `backend/.env` or `backend/var`.

It is **not** a staging or production set-up ([why](#staging-and-production)).

## Contents

- [First start](#first-start)
- [Everyday commands](#everyday-commands)
- [Signing in](#signing-in)
- [Migrations](#migrations)
- [Redis](#redis)
- [The Evidox assistant](#the-evidox-assistant)
- [Data, evidence and keys](#data-evidence-and-keys)
- [Backup and restore](#backup-and-restore)
- [What runs](#what-runs)
- [Checking the stack](#checking-the-stack)
- [Updating the images](#updating-the-images)
- [Staging and production](#staging-and-production)
- [Troubleshooting](#troubleshooting)

## First start

You need Docker with Compose 2.24 or later. The commands work in PowerShell and in bash, from the repository root. Stop a frontend or API that runs without Docker first: both use ports 5173 and 8000.

1. Copy `.env.example` to `.env` (git ignores it) and set the three passwords. This prints new ones to paste:

   ```
   docker run --rm python:3.12-slim-bookworm python -c "import secrets; [print(n + '=' + secrets.token_hex(32)) for n in ('ZA_DB_SUPERUSER_PASSWORD', 'ZA_DB_OWNER_PASSWORD', 'ZA_DB_APP_PASSWORD')]"
   ```

   Choose the first account here too ([Signing in](#signing-in)).

2. Build the images and set up the database:

   ```
   docker compose build
   docker compose run --rm operator app.migrate upgrade
   docker compose run --rm operator app.migrate check
   ```

3. Create the two keys, once per installation. Skip this with `ZA_DEMO_MODE=1`: `upgrade` has then done it.

   ```
   docker compose run --rm operator app.migrate provision-evidence-key --operator "<your name>"
   docker compose run --rm operator app.migrate provision-signing-key --operator "<your name>"
   ```

4. Start everything, and open **http://localhost:5173**:

   ```
   docker compose up -d --wait
   ```

Steps 2 and 3 are separate on purpose, as they are without Docker: starting the platform never changes the schema and never creates a key.

## Everyday commands

| To | Command |
|---|---|
| start | `docker compose up -d --wait` |
| stop, and keep all data | `docker compose down` |
| see state and health | `docker compose ps`, or http://localhost:8000/api/health |
| follow the logs | `docker compose logs -f backend` (or another service; none for all) |
| run changed code | `docker compose up -d --build --wait` |
| open the database | `docker compose exec postgres psql -U postgres assure_docker` |

- **`docker compose down --volumes` deletes the database, all evidence and the keys.** Nothing brings them back except a [backup](#backup-and-restore).
- After changing a port, or a `NEXT_PUBLIC_` setting, build again: both are compiled into the browser bundle.
- A container that stops with an error is started again up to five times. After a restart of Docker, start the stack yourself.

## Signing in

`operator app.migrate upgrade` creates accounts from `.env`, each time it runs, if they are not there yet:

- **Demo organisation:** `ZA_DEMO_MODE=1` and `ZA_DEMO_PASSWORD`, set before the first `upgrade` of an empty database. The accounts are in the [README](../README.md#6-sign-in).
- **Super Admin:** `ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL` and `_PASSWORD`. The first sign-in asks for a security key and an enrolment code ([procedure](ci-cd.md#enrolling-a-platform-accounts-first-security-key)):

  ```
  docker compose run --rm operator app.enrolment issue --email <address> --issued-by "<your name>" --reason "<why>"
  ```

Or register in the app. Without `ZA_SMTP_HOST`, mail is not sent but written to a file. To read the latest:

```
docker compose exec backend sh -c 'cat $(ls -t /var/lib/zoiko-assure/mail-outbox/*.eml | head -1)'
```

## Migrations

The API refuses to start on a schema that is not its own. After a pull that adds a migration, [back up](#backup-and-restore), then:

```
docker compose build
docker compose run --rm operator app.migrate status
docker compose run --rm operator app.migrate upgrade
docker compose run --rm operator app.migrate check
docker compose up -d --wait
```

The rules are those of the [migrations runbook](database-migrations.md). The `operator` container is the only one with the owner credential, and it reaches this stack's database only.

## Redis

Redis is optional and off without `REDIS_URL`; the API then reports it as `disabled`. In `.env`, choose one:

- **The stack's own:** set `ZA_REDIS_PASSWORD` and the `redis://…@redis:6379/0` line, then `docker compose --profile redis up -d --wait`.
- **An external one over TLS**, such as Upstash: set `REDIS_URL=rediss://…`. No profile is needed.

The catalogue cache stays off until `ZA_CATALOG_CACHE=true`. If Redis fails, the API goes on without it and reports `degraded`. Starting is then slower too, so take the `REDIS_URL` line out when you no longer use Redis.

## The Evidox assistant

The public assistant runs in mock mode, on an SQLite database in a volume of its own. Until someone has approved, built and activated a content release ([how](../backend/app/evidox/README.md)), it answers every question with the contact text only. Set the three Evidox lines in `.env`, then:

```
docker compose build frontend
docker compose --profile evidox up -d --wait
```

Its commands run in its own container, for example:

```
docker compose exec evidox python -m app.evidox.outbox_cli status
```

- It is given no platform credential, does not see the platform's evidence or keys, and shares no network with PostgreSQL, Redis or the API.
- `EVIDOX_MODE` is fixed to `mock`. The other modes need PostgreSQL tables whose migrations do not exist yet ([Evidox commands](ci-cd.md#evidox-commands)).
- Its health check only shows that it answers. For a report, use `ops_cli health` with an operator key.

## Data, evidence and keys

| Volume | Holds |
|---|---|
| `zoiko-assure_postgres-data` | the database |
| `zoiko-assure_assure-data` | encrypted evidence, packages, checkpoints, undelivered mail, and the keys |
| `zoiko-assure_evidox-data` | the assistant's database |

They outlive the containers. The first two belong together: evidence cannot be read without its keys, and the API does not start with a database that holds another context key. A lost key is never replaced ([Keys of an installation](ci-cd.md#keys-of-an-installation)).

## Backup and restore

The backup holds personal data and unencrypted keys. Keep it out of this repository, and off shared or synchronised folders such as OneDrive.

**Back up**, with the API stopped so that the database and the evidence belong to the same moment. The third and fourth command write the backup's **manifest**, `assure-manifest.json`: how far every organisation's evidence ledger has come, so that a restore can prove that nothing is missing ([what it holds](backup-and-recovery.md#back-up)).

```
mkdir "${HOME}/assure-backup"
docker compose stop backend
docker compose run --rm operator app.recovery manifest --out /var/lib/zoiko-assure/assure-manifest.json
docker run --rm -v zoiko-assure_assure-data:/data -v "${HOME}/assure-backup:/backup" postgres:17 mv /data/assure-manifest.json /backup/assure-manifest.json
docker compose exec postgres pg_dump -U postgres -Fc -f /tmp/assure.dump assure_docker
docker compose cp postgres:/tmp/assure.dump "${HOME}/assure-backup/assure.dump"
docker compose exec postgres rm /tmp/assure.dump
docker run --rm -v zoiko-assure_assure-data:/data:ro -v "${HOME}/assure-backup:/backup" postgres:17 tar -C /data -czf /backup/assure-data.tgz .
docker compose start backend
```

Keep the SHA-256 that the third command prints somewhere else than the backup: whoever can change both can hide a loss.

**Restore** into a new, empty stack, with the same `.env`. Restore the evidence and keys first: `upgrade` would otherwise make a new context key. Demo mode is off for that command, so that it adds no demo evidence.

```
docker compose create backend
docker run --rm -v zoiko-assure_assure-data:/data -v "${HOME}/assure-backup:/backup:ro" postgres:17 tar -C /data -xzpf /backup/assure-data.tgz
docker compose run --rm -e ZA_DEMO_MODE=0 operator app.migrate upgrade
docker compose cp "${HOME}/assure-backup/assure.dump" postgres:/tmp/assure.dump
docker compose exec postgres pg_restore -U postgres -d postgres --clean --create --exit-on-error /tmp/assure.dump
docker compose exec postgres rm /tmp/assure.dump
```

Here `upgrade` creates the database roles, which a dump does not contain. `pg_restore` then **replaces** the database with the one in the backup. Check the result before you start it:

```
docker compose run --rm -v "${HOME}/assure-backup:/backup:ro" operator app.recovery verify --manifest /backup/assure-manifest.json
docker compose up -d --wait
```

`verify` checks the schema, the keys, every stored item and every signature, and with the manifest also that everything recorded before the backup is there. It changes nothing. For a backup without a manifest, leave out `-v` and `--manifest`: a backup that is too old or incomplete can then not be told from a good one. Start the stack only after exit code 0 ([what it checks](backup-and-recovery.md#what-verify-checks)).

## What runs

| Service | Image | On this machine | Networks |
|---|---|---|---|
| `frontend` | `frontend/Dockerfile` | `127.0.0.1:5173` | `web`, `assistant` |
| `backend` | `backend/Dockerfile` | `127.0.0.1:8000` | `web`, `data` |
| `postgres` | `postgres:17` | not published | `data` |
| `operator`, run by hand | as `backend` | not published | `data` |
| `redis`, optional | `redis:7` | not published | `data` |
| `evidox`, optional | as `backend` | `127.0.0.1:8081` | `assistant` |

- **`data` has no connection to the outside**, so PostgreSQL and Redis can neither be reached from other machines nor connect to any.
- **Every process runs as an ordinary user**, without Linux capabilities. Except for PostgreSQL's, the containers' own file systems are read-only: only the volumes and `/tmp` can be written.
- **PostgreSQL** starts with an owner role that is no superuser. Its database is recorded as a development database, so the API, the migrations and the operator commands refuse it with the settings of another environment ([Environment name](ci-cd.md#environment-name)).
- **Two development shortcuts are not passed on:** `ZA_DEV_IDENTITY_HEADER` and `ZA_DEV_PAUSE_SUPER_ADMIN_MFA`.
- **All visitors look alike to the API**, because Docker forwards their requests from one address. The limits per address (`ZA_AUTH_RATE_LIMIT`) therefore count them together.

## Checking the stack

```
python .github/scripts/docker_smoke.py
```

It builds the images and tests them in a stack of its own, which it removes at the end: refused start-ups, isolation, health, sign-in, and evidence that survives new containers. CI runs the same script in its `docker` job. Stop your own stack first, or set other ports (`ZA_FRONTEND_PORT`, `ZA_API_PORT`, `ZA_EVIDOX_PORT`).

## Updating the images

### Updating the packages of the backend image

The image installs exactly `backend/requirements.lock.txt`, with hashes. The build stops if that file no longer satisfies `backend/requirements.txt`. After a change there, this updates the lock and keeps every other version. Add `-P NAME` at the end to raise one package, for example after a [security advisory](ci-cd.md#security-checks), or `--upgrade` to take the newest of all:

```
docker run --rm -v "${PWD}/backend:/w" -w /w python:3.12-slim-bookworm sh -c "pip install -q --root-user-action=ignore uv && grep -v ^pytest requirements.txt | tr -d '\r' > /tmp/backend.in && uv pip compile -q /tmp/backend.in -o requirements.lock.txt --python-version 3.12 --python-platform linux --generate-hashes --no-annotate --custom-compile-command 'docs/docker.md, Updating the packages of the backend image'"
```

CI's test jobs install the newest versions that `requirements.txt` allows, not the lock. Run the backend tests with the new versions before you use them.

### Updating the base images

Both Dockerfiles name their base image by digest, so a build does not change by itself, and does not receive security fixes by itself either. To update one, pull its tag, read the digest with `docker images --digests`, and replace it in both `FROM` lines of the file.

## Staging and production

Nothing here deploys anything, and there is no Compose file for production. It would have to answer questions that are still open ([Current deployment blockers](ci-cd.md#current-deployment-blockers)):

- **Key provider.** With `ZA_ENVIRONMENT=staging` or `production` the API refuses to start until a managed key provider is chosen and built (ZA-ADR-001 OPEN-01). Containers do not change that.
- **Hosting target** (G-10): where the images are kept and run, what ends TLS, and where the database, its backups and `ZA_DATA_DIR` live.

The images themselves hold no environment, address, password or key of an installation, so they can serve a deployment once those are decided. Two things to know then:

- The frontend image belongs to the one API address it was built for (`NEXT_PUBLIC_API_URL`).
- Like every Next.js build, it contains preview-mode keys that the build made up. The application does not use preview mode, but keep the image in a private registry.

## Troubleshooting

| Message or symptom | Reason |
|---|---|
| `required variable ZA_DB_… is missing a value` | `.env` is missing, or a password in it is empty |
| `port is already allocated` | a frontend or API without Docker is running; stop it, or choose other ports in `.env` and build again |
| `backend` does not become healthy | read `docker compose logs backend`; the last lines name the reason, most often a missing `operator app.migrate upgrade` |
| `password authentication failed for user "assure"` | the owner or superuser password in `.env` was changed after the database was made; put the first one back |
| the page opens, but signing in says that the API cannot be reached | the frontend was built for another port; run `docker compose build frontend` |
| `The API could not start here: … context key` | the database and the `assure-data` volume are not from the same installation |
