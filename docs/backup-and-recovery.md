# Backup and recovery

How to back up a Zoiko Assure installation so that it can be restored, how to restore it, and how to prove that the result is whole. For the Docker development stack, use the commands in [docker.md](docker.md#backup-and-restore).

**Status: rehearsed on throwaway databases only**, with demo data, never on a real installation. CI has a job for it (`restore`, [Rehearsal](#rehearsal)). As of 28 December 2026 that job has not yet run on GitHub: the rehearsal has passed on a developer's machine only. No hosting target is chosen (G-10), so there is no automated backup, and the deployment's backup step still fails on purpose. [Open decisions](#open-decisions) lists what is missing before production.

## What belongs together

| Part | Where | Without it |
|---|---|---|
| Database | PostgreSQL | Everything is lost |
| Evidence, checkpoints, packages | `ZA_DATA_DIR`: `objects`, `worm`, `packages` | The records remain, but their evidence is gone |
| Evidence master key | `ZA_DATA_DIR/keys/master.key` | **No evidence can ever be read again** |
| Signing key | `ZA_DATA_DIR/keys/cell-signing-ed25519.pem` | Nothing new can be signed; new packages and releases need it |
| Database context key | `ZA_DATA_DIR/keys/db_context.key`, or `ZA_DB_CONTEXT_KEY` | The API does not start |

- A lost key is never replaced by a new one ([Keys of an installation](ci-cd.md#keys-of-an-installation)).
- Whoever holds both the evidence and the master key can read all evidence. Keep the keys apart from the rest of the backup, encrypted, with as few people as possible.
- The Evidox assistant has a database of its own, which this page and `verify` do not cover.
- A dump contains personal data. Never put a backup in this repository or in a synchronised folder such as OneDrive.

## Back up

Run these from `backend/`, with the settings of the API and the migration role (`DATABASE_ADMIN_URL`). The API may keep running, but **the order matters**:

1. **Write the manifest.** It records how far every organisation's evidence ledger has come. It holds identifiers, counts and hashes, but no key, name or content.

   ```
   python -m app.recovery manifest --out <a new file>
   ```

   Keep the file, or the SHA-256 it prints, apart from the backup. Whoever can change both can hide a loss.
2. **Dump the database.**

   ```
   pg_dump -h <host> -p <port> -U assure -d <database> --format=custom --enable-row-security --file <backup>.dump
   pg_restore --list <backup>.dump
   ```

   `--enable-row-security` is required: without it `pg_dump` stops at the first protected table, and the file is incomplete. The second command must print a list of contents.
3. **Copy the data folder** (`ZA_DATA_DIR`), after the dump. Files are only ever added, so every file the dump mentions is then in the copy. If someone erases evidence between steps 2 and 3, the check after a restore reports that item as missing.

Without step 1, a backup that is too old or was cut off cannot be told from a good one.

## Restore

Never restore over an existing database. Restore into a new one, verify it, and only then point the API at it.

1. **Stop the API** that used the installation, or make sure it is gone. Two running copies of one installation would each go on with its own history.
2. **Restore the data folder** to its new place, keys included. Do this first: in development and test, the next step would otherwise create a new context key. On Linux, only the API's own account may read the key files (`chmod 600`).
3. **Create the roles**, on a server that has never run Zoiko Assure. A dump does not contain them.
   - Create the owner role `assure` as in the [README](../README.md) (step 2).
   - With both URLs on an empty scratch database, and with the `assure_app` password that the API will use, run:

   ```
   python -m app.migrate upgrade
   ```

   Set `ZA_DEMO_MODE=0` for this command. The scratch database can be dropped at the end.
4. **Create the new database and restore into it.**

   ```
   createdb -h <host> -p <port> -U <administrator> -O assure <new database>
   pg_restore -h <host> -p <port> -U assure -d <new database> --exit-on-error <backup>.dump
   ```

   If the server records which environment the original database belongs to ([README](../README.md#tests-on-postgresql)), record it for the new one as well: a dump does not contain that setting.

   **Do not use `--no-owner`.** It makes the sign-in role `assure` the owner of every table, which revision 0007 took away from it.
5. **Point both URLs at the new database, and `ZA_DATA_DIR` at the restored folder. Then verify:**

   ```
   python -m app.recovery verify --manifest <the manifest>
   ```

   It changes nothing. Go on only with exit code 0.
6. **Repeat the erasures** made after the backup. The restored copy contains that evidence again.
7. **Start the API**, and check `GET /api/health`: `status` must be `ok`.

Everything recorded after the backup is lost. Whether to accept that, or to try something else first, is a business decision.

## What `verify` checks

| Check | Passes when |
|---|---|
| schema | The database is at this build's revision, every organisation's table has row-level security, and no table belongs to a role that can sign in |
| runtime role | The API's role can sign in and has no more rights than it needs |
| keys | Both keys are on record and are this installation's own |
| evidence ledgers | Every organisation's chain of hashes holds from its first event to its last |
| evidence | Every item matches its ledger entry, and its stored content is there, opens with the key and is what was captured |
| checkpoints | Every signature and Merkle root holds, the write-once copy is the same, and the ledger contains exactly what was signed |
| evidence packages | Every package is the one that was signed |
| content releases | Every signature holds and the content is unchanged |
| manifest | Everything that was there when the backup began is here |
| evidence storage | The folders can be written and have room |

It first refuses settings that do not belong together: another environment's database, two URLs that lead to different databases, or a context key that is not the database's.

| Exit code | Meaning |
|---|---|
| 0 | Whole |
| 2 | Not whole, or refused: do not start the API |
| 1 | It could not be checked, for example because the database cannot be reached |

A `NOTE` about files that the database does not know is normal when the files were copied after the dump. If the `manifest` check fails as well, the database is older than the files.

It reads and decrypts every item, so it takes longer the more evidence there is. It can also run on a live installation, for example to test a backup regularly.

## If it is not whole

| Result | Do this |
|---|---|
| `KEY_LOST`, `KEY_CONFLICT`, "does not open it" | The wrong key folder was restored. Find the right one. Never create a new key |
| "stored object is missing" or "was altered" | Copy those files from another backup and verify again |
| `manifest` fails | The backup is too old or incomplete. Look for a newer one |
| "the ledger does not hold", "does not record its capture", "as it was signed", "signature does not hold" | Someone or something changed the records. Keep this copy unchanged, restore an earlier backup elsewhere, and treat it as a security incident |
| "owned by login role assure" | It was restored with `--no-owner`. Restore again without it |

Never correct a record to make the check pass.

## Rehearsal

The `restore` job of [ci.yml](ci-cd.md#ci-jobs) carries out the steps of this page on every pull request, and on every push to `main`, `develop` or a `release/` branch. A push to another branch without a pull request does not start it. Whether it passed for a commit is shown by that commit's `restore` check on GitHub, not by this page. To do the same by hand, with Docker running, from `backend/`:

```
python ../.github/scripts/restore_rehearsal.py
```

It takes no database and no folder. It starts two PostgreSQL 17 servers of its own, fills one with the demo organisation, backs it up while evidence is still being captured, restores it on the other, and removes everything at the end. It passes only if:

- the restored copy is whole, and the API works on it: earlier evidence opens, the signed package verifies, and new evidence is captured and sealed;
- `verify` refuses a copy with a missing or altered evidence file, a rewritten ledger event, a database older than the manifest, a missing evidence key, or tables restored with `--no-owner`;
- a dump without `--enable-row-security` and a dump that was cut off stop with an error.

It says nothing about how long a restore of a real amount of data takes, about real backup storage, about the commands for the [Docker stack](docker.md#backup-and-restore), or about the Evidox database. The tests of each single check are in `backend/tests/test_recovery_verification.py`.

## Open decisions

| Decision | Who decides |
|---|---|
| How much data may be lost and how long a restore may take. This sets how often to back up, and whether continuous archiving is needed | Business owner, CTO |
| Where backups are kept, for how long, and who may read them | CTO, Security Architect |
| How the keys are backed up apart from the evidence, and with which provider (ZA-ADR-001 OPEN-01) | Security Architect, CTO |
| Which record names the evidence erased after a backup, so that the erasures can be repeated | Data Architect, Security Architect |
| Whether the manifest must be signed, and with which key | Security Architect |
| How often a restore is rehearsed, and by whom | CTO |
