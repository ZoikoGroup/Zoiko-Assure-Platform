"""Versioned schema migrations for Zoiko Assure (ZA-DAT-001 DAT-REQ-023/039/040; docs/database-migrations.md).

The API never creates or alters its schema. Schema history is the ordered Alembic revisions in ``backend/migrations``,
applied by this tool with the owner/migration role (``DATABASE_ADMIN_URL``) in ONE transaction that holds the
migration lock, so a failed run leaves the database exactly as it was:

    python -m app.migrate status                     read-only: what state is the database in?
    python -m app.migrate upgrade                    bring it to the head revision
    python -m app.migrate check                      read-only: at head, no drift from the models, RLS coverage
    python -m app.migrate check-context-key          read-only, before a deployment's backup: exit 2 if the database
                                                     holds another context key than the one given here
    python -m app.migrate downgrade REV --confirm    disposable databases and rehearsals, in development and test only
    python -m app.migrate provision-evidence-key --operator NAME | --check
                                                     once per installation, where the API keeps its data: its evidence
                                                     master key (app/key_provisioning.py); --check only reports, exit 0
                                                     if it is provisioned
    python -m app.migrate provision-signing-key --operator NAME | --check
                                                     the same for its signing key
    python -m app.migrate fingerprint [--write]      maintainers: the normalised schema description

Database states (``inspect``):

* EMPTY                 no tables: ``upgrade`` builds the schema from revision 0001.
* CURRENT / BEHIND      under version control: ``upgrade`` applies the pending revisions in order.
* UNVERSIONED_BASELINE  created by the old API start-up (``create_all`` + RLS SQL) and identical to the baseline
                        recorded in ``migrations/baseline_schema.json``: ``upgrade`` records revision 0002 (the
                        baseline) and continues from there. Nothing is re-created.
* UNVERSIONED_MISMATCH  tables exist without version control and do NOT match the baseline (drift, a partial schema,
                        another application): refused, nothing is changed. Reconcile with a reviewed corrective
                        migration or restore, then retry.
* UNKNOWN_REVISION      the recorded revision is not one this build knows (a newer build ran, or a branch): refused.
* INCONSISTENT          a version table with no revision next to existing tables: refused.

``upgrade`` and ``downgrade`` first make sure of two things, and refuse otherwise with nothing changed:

* the server does not record the database as one of another environment than ZA_ENVIRONMENT, or of one this build does not
  know (``_refuse_another_environment``). It is not refused for having no record: whether each must have one is not
  decided. Without one, two URLs that both lead to production agree with each other whatever ZA_ENVIRONMENT says;
* DATABASE_URL leads to the very database that DATABASE_ADMIN_URL is about to change (app/pg_bootstrap.py
  ``refuse_other_database``): the settings of one environment are then not applied to the database of another.

The two key commands, and the operator commands outside this module that change an installation (`python -m app.enrolment`
and tools/migrate_sqlite_to_postgres.py), make sure of more: ``refuse_wrong_installation``.

The runtime role (``assure_app``) is provisioned and checked here, as the API start-up used to do, and never holds DDL
rights (DAT-REQ-004). The password of a role that exists already is replaced in development and test only, with a
warning. From revision 0007 the role holds its privileges through ``assure_app_rw`` (ZA-DAT-001 §13), and
``upgrade`` also provisions the database copy of the context key that the API signs each transaction's tenant context
with; in a deployed environment it refuses, with nothing changed, if the database already holds another one.
``upgrade`` from the command line then runs ``provision_data``: the one-time bootstrap accounts and, with
ZA_DEMO_MODE=1 in development or test, the demo fixture. It changes nothing unless ZA_ENVIRONMENT names the environment
(app/environment.py), and it never generates a key for a deployed one. The API itself holds no migration credential.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import environment

BACKEND_DIR = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = BACKEND_DIR / "migrations"
VERSIONS_DIR = MIGRATIONS_DIR / "versions"
BASELINE_FILE = MIGRATIONS_DIR / "baseline_schema.json"
BASELINE_REVISION = "0002"   # the schema the old API start-up produced: create_all (0001) + postgres_rls.sql (0002)
MIGRATION_LOCK = 724501      # the advisory lock the old start-up bootstrap held, so the two can never interleave
RUNTIME_ROLE = "assure_app"  # named by the RLS policies and grants in revision 0002
RLS_EXEMPT: set[str] = set()  # none since 0007 (org_actor: identity discovery is the signed `auth` capability)
OWNER_ROLE = "assure_table_owner"  # migration 0007: the non-login owner of every object in the schema (ZA-DAT-001 §13)
NOT_MODELLED = {"alembic_version", "assure_context_key"}  # tables the migrations own outside app/models.py

EMPTY, CURRENT, BEHIND = "EMPTY", "CURRENT", "BEHIND"
UNVERSIONED_BASELINE, UNVERSIONED_MISMATCH = "UNVERSIONED_BASELINE", "UNVERSIONED_MISMATCH"
UNVERSIONED, UNKNOWN_REVISION, INCONSISTENT = "UNVERSIONED", "UNKNOWN_REVISION", "INCONSISTENT"
REFUSED = {UNVERSIONED_MISMATCH, UNKNOWN_REVISION, INCONSISTENT}


class SchemaVersionError(RuntimeError):
    """The database is not at the schema revision this build requires; the API must not start."""


class MigrationRefused(RuntimeError):
    """The database is in a state the tool will not migrate automatically; nothing was changed."""

    def __init__(self, state: "DbState"):
        self.state = state
        super().__init__(state.describe())


class OperationRefused(RuntimeError):
    """The command may not run here, or not on this database; nothing was changed."""


class AnotherEnvironment(OperationRefused):
    """What the server records for the database is not ZA_ENVIRONMENT, or cannot be read; nothing was changed."""


class ContextKeyMismatch(RuntimeError):
    """The database holds another context key than the one given here; nothing was changed."""

    def __init__(self):
        super().__init__("the database already holds a context key, and it is not the one given here (ZA_DB_CONTEXT_KEY, or "
                         "the key file in ZA_DATA_DIR). Nothing was changed. The API signs with the key the database holds: "
                         "with another one in its place, every signed-in user and every sign-in would be refused. Supply "
                         "the key that this installation's API uses; it is never replaced here.")


@dataclass
class DbState:
    kind: str
    head: str
    revision: str | None = None
    pending: list[str] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)
    tables: int = 0

    def describe(self, limit: int = 25) -> str:
        msg = {
            EMPTY: f"empty database ({self.tables} tables); `upgrade` builds the schema up to {self.head}",
            CURRENT: f"at the head revision {self.head}",
            BEHIND: f"at revision {self.revision}; pending {', '.join(self.pending)} (head {self.head})",
            UNVERSIONED_BASELINE: (f"not under version control, {self.tables} tables matching the {BASELINE_REVISION} "
                                   f"baseline exactly; `upgrade` records {BASELINE_REVISION} without re-creating anything"
                                   + ("" if self.head == BASELINE_REVISION else f", then continues to {self.head}")),
            UNVERSIONED_MISMATCH: (f"not under version control and NOT matching the {BASELINE_REVISION} baseline "
                                   f"({len(self.differences)} difference(s)); refused, nothing changed"),
            UNVERSIONED: f"not under version control ({self.tables} tables); run `python -m app.migrate status`",
            UNKNOWN_REVISION: f"recorded revision {self.revision!r} is unknown to this build (head {self.head}); refused",
            INCONSISTENT: f"version table without a revision next to {self.tables} tables; refused",
        }[self.kind]
        if self.differences:
            shown = self.differences[:limit]
            more = len(self.differences) - len(shown)
            msg += "\n  " + "\n  ".join(shown) + (f"\n  ... and {more} more" if more > 0 else "")
        return msg


# ---------------------------------------------------------------- alembic plumbing
def alembic_config(connection=None, schema: str = "public", extra_version_locations=()) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("version_locations", os.pathsep.join([str(VERSIONS_DIR), *map(str, extra_version_locations)]))
    cfg.attributes.update(connection=connection, schema=schema, za_migrate_tool=True)
    return cfg


def head_revision(cfg: Config | None = None) -> str:
    return ScriptDirectory.from_config(cfg or alembic_config()).get_current_head()


def _qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scoped(conn, schema: str) -> None:
    """Introspection and migrations resolve unqualified names in `schema` only, for the rest of this transaction."""
    conn.exec_driver_sql(f"SET LOCAL search_path TO {_qi(schema)}")


def app_tables(conn, schema: str = "public") -> set[str]:
    rows = conn.execute(text("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                             "WHERE n.nspname = :s AND c.relkind IN ('r', 'p') AND c.relname <> 'alembic_version'"),
                        {"s": schema}).scalars()
    return set(rows)


def _recorded_revisions(conn, schema: str) -> tuple[bool, list[str]]:
    exists = conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"{_qi(schema)}.alembic_version"}).scalar()
    if not exists:
        return False, []
    revs = conn.execute(text(f"SELECT version_num FROM {_qi(schema)}.alembic_version")).scalars().all()
    return True, list(revs)


# ---------------------------------------------------------------- schema fingerprint (read-only)
_FINGERPRINT_SQL = {
    "tables": """SELECT c.relname || '|kind=' || c.relkind::text || '|rls=' || c.relrowsecurity::text
                        || '|force=' || c.relforcerowsecurity::text
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = :s AND c.relkind IN ('r', 'p', 'v', 'm', 'S') AND c.relname <> 'alembic_version'""",
    "columns": """SELECT c.relname || '.' || a.attname || '|' || format_type(a.atttypid, a.atttypmod)
                        || CASE WHEN a.attnotnull THEN '|NOT NULL' ELSE '|NULL' END
                        || '|default=' || coalesce(pg_get_expr(d.adbin, d.adrelid), '')
                 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
                 LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                 WHERE n.nspname = :s AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
                   AND c.relname <> 'alembic_version'""",
    "constraints": """SELECT c.relname || '|' || con.conname || '|' || con.contype::text || '|' || pg_get_constraintdef(con.oid)
                      FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid
                      JOIN pg_namespace n ON n.oid = c.relnamespace
                      WHERE n.nspname = :s AND c.relname <> 'alembic_version'""",
    "indexes": """SELECT t.relname || '|' || i.relname || '|' || pg_get_indexdef(i.oid)
                  FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid
                  JOIN pg_namespace n ON n.oid = t.relnamespace
                  WHERE n.nspname = :s AND t.relname <> 'alembic_version'""",
    "policies": """SELECT tablename || '|' || policyname || '|' || permissive || '|' || array_to_string(roles, ',')
                          || '|' || cmd || '|' || coalesce(qual, '') || '|' || coalesce(with_check, '')
                   FROM pg_policies WHERE schemaname = :s""",
    "triggers": """SELECT c.relname || '|' || t.tgname || '|' || pg_get_triggerdef(t.oid)
                   FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = :s AND NOT t.tgisinternal""",
    "functions": """SELECT p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')|' || pg_get_functiondef(p.oid)
                    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :s""",
    "grants": """SELECT c.relname || '|' || a.privilege_type
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 CROSS JOIN LATERAL aclexplode(c.relacl) a JOIN pg_roles r ON r.oid = a.grantee
                 WHERE n.nspname = :s AND r.rolname = :role AND c.relname <> 'alembic_version'""",
    "schema_grants": """SELECT a.privilege_type FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) a
                        JOIN pg_roles r ON r.oid = a.grantee WHERE n.nspname = :s AND r.rolname = :role""",
}


def fingerprint(conn, schema: str = "public") -> dict[str, list[str]]:
    """A normalised, order-independent description of every object in `schema` that the migrations own (tables, RLS
    flags, columns, constraints, indexes, policies, triggers, functions, runtime-role grants). Read-only. The schema
    name is removed from object definitions so a throwaway test schema and `public` compare equal."""
    _scoped(conn, schema)
    out = {}
    for key, sql in _FINGERPRINT_SQL.items():
        rows = conn.execute(text(sql), {"s": schema, "role": RUNTIME_ROLE}).scalars().all()
        out[key] = sorted(r.replace(f"{_qi(schema)}.", "").replace(f"{schema}.", "") for r in rows)
    return out


def fingerprint_digest(fp: dict) -> str:
    return hashlib.sha256(json.dumps(fp, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_baseline() -> dict:
    return json.loads(BASELINE_FILE.read_text(encoding="utf-8"))


def compare_fingerprints(expected: dict, actual: dict) -> list[str]:
    diffs = []
    for key in sorted(set(expected) | set(actual)):
        exp, act = set(expected.get(key, [])), set(actual.get(key, []))
        diffs += [f"{key}: missing from database: {x}" for x in sorted(exp - act)]
        diffs += [f"{key}: not in baseline: {x}" for x in sorted(act - exp)]
    return diffs


# ---------------------------------------------------------------- state detection
def inspect(conn, schema: str = "public", cfg: Config | None = None, validate: bool = True) -> DbState:
    """Classify the database. Read-only. `validate` compares an unversioned schema with the baseline fingerprint."""
    cfg = cfg or alembic_config(schema=schema)
    script = ScriptDirectory.from_config(cfg)
    head = script.get_current_head()
    tables = app_tables(conn, schema)
    has_vt, revs = _recorded_revisions(conn, schema)
    if has_vt and revs:
        if len(revs) != 1:
            return DbState(UNKNOWN_REVISION, head, ",".join(revs), tables=len(tables))
        rev = revs[0]
        try:
            ancestors = {r.revision for r in script.iterate_revisions(head, "base")}
        except CommandError:
            ancestors = set()
        if rev not in ancestors:
            return DbState(UNKNOWN_REVISION, head, rev, tables=len(tables))
        if rev == head:
            return DbState(CURRENT, head, rev, tables=len(tables))
        pending = [r.revision for r in script.iterate_revisions(head, rev)][::-1]
        return DbState(BEHIND, head, rev, pending=pending, tables=len(tables))
    if has_vt:
        return DbState(EMPTY if not tables else INCONSISTENT, head, tables=len(tables))
    if not tables:
        return DbState(EMPTY, head)
    if not validate:
        return DbState(UNVERSIONED, head, tables=len(tables))
    diffs = compare_fingerprints(load_baseline()["fingerprint"], fingerprint(conn, schema))
    return DbState(UNVERSIONED_MISMATCH if diffs else UNVERSIONED_BASELINE, head, differences=diffs, tables=len(tables))


# ---------------------------------------------------------------- operations
def _admin_engine():
    from .db import IS_POSTGRES, admin_engine
    if not IS_POSTGRES:
        raise SystemExit("Migrations run on PostgreSQL only (SQLite exists for isolated test runs).")
    return admin_engine


def upgrade(target: str = "head", *, schema: str = "public", engine=None, extra_version_locations=(),
            provision_role: bool = True) -> tuple[DbState, DbState]:
    """Validate, then migrate to `target` in one transaction under the migration lock. Returns (before, after).
    Raises, with nothing changed: MigrationRefused for any state it will not migrate automatically, AnotherEnvironment if
    the server records the database as another environment's, OperationRefused if DATABASE_URL leads to another database,
    and in a deployed environment ContextKeyMismatch if the database holds another context key, or OperationRefused if the
    runtime role has another password."""
    engine = engine or _admin_engine()
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MIGRATION_LOCK})
            # first: nothing is known about the database yet, and nothing is touched
            _refuse_another_environment(conn)
            _refuse_other_database(conn)
            if environment.deployed():  # before the runtime role, the schema and the key: nothing is touched
                refuse_other_context_key(conn, schema)
            if provision_role:
                from .pg_bootstrap import RuntimePasswordMismatch, ensure_runtime_role
                try:
                    ensure_runtime_role(conn)
                except RuntimePasswordMismatch as e:
                    raise OperationRefused(str(e)) from None
            cfg = alembic_config(conn, schema, extra_version_locations)
            before = inspect(conn, schema, cfg)
            if before.kind in REFUSED:
                raise MigrationRefused(before)
            if before.kind == UNVERSIONED_BASELINE:
                command.stamp(cfg, BASELINE_REVISION)
            command.upgrade(cfg, target)
            provision_context_key(conn, schema)
            after = inspect(conn, schema, cfg, validate=False)
    return before, after


def _refuse_another_environment(conn) -> None:
    """Raises AnotherEnvironment if the server records the database that `conn` is on as one of another environment than
    ZA_ENVIRONMENT, or of one this build does not know, or does not let the record be read: that is not the same as having
    none, with which the command goes on as before. The one rule is app/environment.py `another_environment`. Read-only.
    Neither the message nor `main` names the database or where it is."""
    from .pg_bootstrap import recorded_environment
    try:
        another = environment.another_environment(recorded_environment(conn))
    except SQLAlchemyError:  # what it says is not passed on: it may name the server
        raise AnotherEnvironment(f"the environment that the server records for this database ({environment.RECORD}) could "
                                 "not be read, so it cannot be told whose it is. Nothing was changed. The migration role "
                                 "must be able to read pg_catalog.pg_db_role_setting.") from None
    if another:
        raise AnotherEnvironment(f"{another}. Nothing was changed. Use the settings of the installation this command is "
                                 "meant for.")


def _refuse_other_database(conn) -> None:
    from .pg_bootstrap import DifferentDatabaseError, refuse_other_database
    try:
        refuse_other_database(conn)
    except DifferentDatabaseError as e:
        raise OperationRefused(str(e)) from None


def refuse_wrong_installation(conn) -> None:
    """For a command that works on an installation that is there already: provisioning its keys (below), its enrolment codes
    (app/enrolment.py) and the SQLite import (tools/migrate_sqlite_to_postgres.py). `conn` is the very connection that is
    about to change it. Raises, with nothing changed, unless the settings given here are that installation's own:

    * ZA_ENVIRONMENT names an environment, and the server records no other one for the database (`recorded_environment`);
    * DATABASE_URL leads to the same database;
    * the database holds the context key given here, as it does the API's. An empty database, or anything that `upgrade`
      has not set up, holds none.

    Whether every database must have its environment on record, and where, is not decided: one without a record is not
    refused for that. Then a restored copy that both URLs lead to cannot be told from its original. Read-only."""
    if unknown := environment.problem():
        raise OperationRefused(f"{unknown}. Nothing was changed.")
    from .db import IS_POSTGRES, context_key, context_key_id
    if not IS_POSTGRES:
        return  # an isolated test run: one SQLite file, and both URLs are the same
    _refuse_another_environment(conn)
    _refuse_other_database(conn)
    try:
        ours = _held_context_key(conn) == context_key_id(context_key())
    except RuntimeError:  # none given here, or an unusable one
        ours = False
    if not ours:
        raise RuntimeError("The API could not start here: this environment does not hold the database's context key "
                           "(ZA_DATA_DIR or ZA_DB_CONTEXT_KEY), or the database holds none. Run this with the settings of "
                           "the API of the installation it is meant for. Nothing was changed.")


def _held_context_key(conn, schema: str = "public") -> str | None:
    """Which context key the database verifies: its non-secret identifier (db.context_key_id), or None while it holds
    none (a new database, or one below revision 0007). Read-only."""
    t = f"{_qi(schema)}.assure_context_key"
    if not conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": t}).scalar():
        return None
    return conn.execute(text(f"SELECT key_id FROM {t} WHERE id = 1")).scalar()


def refuse_other_context_key(conn, schema: str = "public") -> bool:
    """Raises ContextKeyMismatch if the database holds another context key than the one given here. Otherwise: whether it
    holds one at all (False: `upgrade` provisions the first). Read-only. The API that is running signs every transaction
    with the key the database holds, so replacing that key ends every session and every sign-in at once, while /health
    still answers."""
    from .db import context_key, context_key_id
    held = _held_context_key(conn, schema)
    if held is None:
        return False
    if held != context_key_id(context_key()):
        raise ContextKeyMismatch()
    return True


def provision_context_key(conn, schema: str = "public") -> None:
    """The database copy of the API's context key (migration 0007), as HMAC pads only. Creates the key file on first use
    (in development and test: db.context_key). A key the database already holds is replaced in development and test only,
    and says so; anywhere else another one is refused. No-op below revision 0007."""
    if not conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"{_qi(schema)}.assure_context_key"}).scalar():
        return
    from .db import context_key, context_key_id, context_key_pads
    key = context_key(create=True)
    held = _held_context_key(conn, schema)
    if held == context_key_id(key):
        return
    ipad, opad = context_key_pads(key)
    t = f"{_qi(schema)}.assure_context_key"
    new = {"i": context_key_id(key), "a": ipad, "b": opad}
    if held is None:  # a plain INSERT: a key that is there after all is a conflict, which undoes the run
        conn.execute(text(f"INSERT INTO {t} (id, key_id, k_ipad, k_opad) VALUES (1, :i, :a, :b)"), new)
        return
    if environment.deployed():
        raise ContextKeyMismatch()
    logging.getLogger(__name__).warning(
        "The database context key is replaced by the one held here (ZA_DB_CONTEXT_KEY or ZA_DATA_DIR): the database "
        "refuses an API that still signs with the earlier one until it is restarted with this one.")
    conn.execute(text(f"UPDATE {t} SET key_id = :i, k_ipad = :a, k_opad = :b, provisioned_at = now() WHERE id = 1"), new)


def _refuse_deployed_demo() -> None:
    from . import auth
    if auth.DEMO_MODE and environment.deployed():
        raise RuntimeError("ZA_DEMO_MODE=1 is for development and test only: the demo organisation, its accounts and its "
                           "keys are never set up in any other environment (ZA_ENVIRONMENT). Set ZA_DEMO_MODE=0.")


def provision_data(env=None) -> list[str]:
    """Operator step after migrating (not API start-up): the one-time bootstrap accounts from the environment and, with
    ZA_DEMO_MODE=1, the synthetic demo fixture. Runs as the migration role (or the one SQLite test database)."""
    _refuse_deployed_demo()
    from . import auth
    from .accounts import bootstrap_accounts
    from .db import AdminSession
    from .seed import seed_if_empty
    if auth.DEMO_MODE:
        with AdminSession() as db:
            seed_if_empty(db)
            auth.ensure_demo_credentials(db)
    with AdminSession() as db:
        return bootstrap_accounts(db, env if env is not None else os.environ)


def _refuse_deployed_downgrade() -> None:
    if environment.deployed():
        raise OperationRefused("a downgrade runs in development and test only: it drops tables with their data and, "
                               "below revision 0002, turns tenant isolation off. " +
                               (environment.problem() or f"{environment.SETTING} is {os.environ[environment.SETTING]}") +
                               ". Nothing was changed. Recovery is forward or a restore from backup "
                               "(docs/database-migrations.md).")


def downgrade(target: str, *, confirm: bool = False, schema: str = "public", engine=None) -> DbState:
    """Disposable databases and rehearsals only. 0002 → 0001 removes RLS and the runtime grants; 0001 is irreversible.
    Raises OperationRefused, with nothing changed, outside development and test, if the server records the database as
    another environment's (AnotherEnvironment) or if DATABASE_URL leads to another database."""
    _refuse_deployed_downgrade()
    if not confirm:
        raise SystemExit("Refusing to downgrade without --confirm. Production recovery is forward or a restore from "
                         "backup (docs/database-migrations.md).")
    engine = engine or _admin_engine()
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MIGRATION_LOCK})
            _refuse_another_environment(conn)
            _refuse_other_database(conn)
            cfg = alembic_config(conn, schema)
            before = inspect(conn, schema, cfg, validate=False)
            if before.kind not in (CURRENT, BEHIND):
                raise MigrationRefused(before)
            command.downgrade(cfg, target)
            return inspect(conn, schema, cfg, validate=False)


def status(*, schema: str = "public", engine=None) -> DbState:
    engine = engine or _admin_engine()
    with engine.connect() as conn:
        try:
            return inspect(conn, schema)
        finally:
            conn.rollback()


def require_current(*, schema: str = "public", engine=None) -> str:
    """API start-up gate. Read-only and quick: the database must be at this build's head revision. Never creates,
    alters or stamps anything."""
    from sqlalchemy.exc import DBAPIError
    engine = engine or _admin_engine()
    with engine.connect() as conn:
        try:
            st = inspect(conn, schema, validate=False)
        except DBAPIError as e:  # the runtime role reads the version table only from revision 0007 on
            if getattr(e.orig, "sqlstate", None) != "42501":
                raise
            raise SchemaVersionError("The runtime role cannot read the schema version, so the database predates revision "
                                     "0007 (or the role lacks access). Start-up does not create or change the schema. "
                                     "Take a backup, then run `python -m app.migrate upgrade` "
                                     "(docs/database-migrations.md).") from None
        finally:
            conn.rollback()
    if st.kind == CURRENT:
        return st.revision
    raise SchemaVersionError(f"Database schema is not at the revision this build requires: {st.describe()}. "
                             "Start-up does not create or change the schema. Take a backup, then run "
                             "`python -m app.migrate upgrade` (docs/database-migrations.md).")


def rls_gaps(conn, schema: str = "public") -> list[str]:
    """Tables carrying tenant_id without row-level security or without a policy (generated coverage check)."""
    rows = conn.execute(text("""
        SELECT c.relname, c.relrowsecurity, EXISTS (SELECT 1 FROM pg_policies p WHERE p.schemaname = n.nspname
                                                     AND p.tablename = c.relname)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = :s AND c.relkind IN ('r', 'p') AND EXISTS (
            SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
        ORDER BY 1"""), {"s": schema}).all()
    return [f"{name}: rls={'on' if rls else 'OFF'}, policy={'yes' if pol else 'NONE'}"
            for name, rls, pol in rows if name not in RLS_EXEMPT and not (rls and pol)]


def security_gaps(conn, schema: str = "public") -> list[str]:
    """Revision 0007 invariants (ZA-DAT-001 §12/§13, DAT-REQ-003): FORCE on every RLS table, no object owned by a role
    that can log in, and the context key provisioned."""
    s = {"s": schema}
    out = [f"{t}: RLS without FORCE" for t in conn.execute(text(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s "
        "AND c.relkind IN ('r', 'p') AND c.relrowsecurity AND NOT c.relforcerowsecurity ORDER BY 1"), s).scalars()]
    out += [f"{name}: owned by login role {owner}" for name, owner in conn.execute(text(
        "SELECT c.relname, r.rolname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_roles r ON r.oid = c.relowner WHERE n.nspname = :s AND c.relkind IN ('r', 'p', 'v', 'm', 'S') "
        "AND r.rolcanlogin UNION ALL SELECT p.proname, r.rolname FROM pg_proc p JOIN pg_namespace n "
        "ON n.oid = p.pronamespace JOIN pg_roles r ON r.oid = p.proowner WHERE n.nspname = :s AND r.rolcanlogin "
        "UNION ALL SELECT n.nspname, r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner "
        "WHERE n.nspname = :s AND r.rolcanlogin ORDER BY 1"), s).all()]
    if conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"{_qi(schema)}.assure_context_key"}).scalar():
        if not conn.execute(text(f"SELECT count(*) FROM {_qi(schema)}.assure_context_key")).scalar():
            out.append("assure_context_key: not provisioned (run `python -m app.migrate upgrade`)")
    else:
        out.append("assure_context_key: missing (revision 0007 not applied)")
    return out


def model_drift(conn) -> list[str]:
    """Differences between app/models.py and the `public` schema, as `alembic revision --autogenerate` would see them.
    A non-empty result means a model changed without a migration (or the database drifted)."""
    from alembic.autogenerate import compare_metadata
    from . import models  # noqa: F401
    from .db import Base
    mc = MigrationContext.configure(conn, opts={"compare_type": True, "include_object":
                                                lambda o, n, t, r, c: not (t == "table" and n in NOT_MODELLED)})
    return [str(d) for d in compare_metadata(mc, Base.metadata)]


def check(*, schema: str = "public", engine=None) -> list[str]:
    """Read-only post-migration verification: head revision, no model drift, RLS on every tenant table."""
    engine = engine or _admin_engine()
    problems = []
    with engine.connect() as conn:
        try:
            st = inspect(conn, schema, validate=False)
            if st.kind != CURRENT:
                problems.append(f"schema version: {st.describe()}")
            if schema == "public":
                problems += [f"model drift: {d}" for d in model_drift(conn)]
            problems += [f"RLS coverage: {g}" for g in rls_gaps(conn, schema)]
            problems += [f"security: {g}" for g in security_gaps(conn, schema)]
        finally:
            conn.rollback()
    return problems


# ---------------------------------------------------------------- CLI
def _where() -> str:
    from .db import ADMIN_DATABASE_URL, describe_url
    return describe_url(ADMIN_DATABASE_URL)  # never contains the password


def _provision_key(command: str, operator: str | None) -> int:
    """`operator` None: report only (--check)."""
    import getpass
    from .db import CELL_ID, DATA_DIR, AdminSession
    from .engines.evidence import OBJECT_DIR
    from .engines.keys import require_provider
    from .key_provisioning import (CREATED, EVIDENCE_KEY, NOT_PROVISIONED, NOT_RECORDED, READY, SIGNING_KEY,
                                   ProvisioningRefused, provision, state)
    key = {"provision-evidence-key": EVIDENCE_KEY, "provision-signing-key": SIGNING_KEY}[command]
    if operator is not None and len(operator := operator.strip()) < 2:
        raise RuntimeError("--operator must name who runs this.")
    require_provider()  # a deployed environment has no key storage yet: nothing is read or created there
    # Which installation this is, before anything is done to it: the operator sees a wrong folder or database here.
    print(f"Installation: {os.environ[environment.SETTING]}; cell {CELL_ID}; database {_where()}; data folder "
          f"{DATA_DIR.resolve()} ({'ZA_DATA_DIR' if os.environ.get('ZA_DATA_DIR') else 'the default: ZA_DATA_DIR is not set'}), "
          f"{sum(1 for _ in OBJECT_DIR.glob('*.bin'))} evidence object(s) in it; system account {getpass.getuser()}",
          flush=True)
    with AdminSession() as db:
        # The API starts only where its database context key is (app/main.py). Without it here, this is not where the API
        # keeps its data, and a key created here would be recorded for good and out of the API's reach. Recorded in
        # another database, a copy of this one included, the API would never know of it. Asked first, and in the
        # transaction itself: "upgrade it" is no advice for the database of another installation.
        refuse_wrong_installation(db.connection())
        if (st := status()).kind != CURRENT:
            raise RuntimeError(f"The database is not at the head revision ({st.describe(limit=0)}). Upgrade it first.")
        if operator is None:
            found = state(db, key)
        else:
            try:
                outcome = provision(db, by=f"operator {operator}", key=key)
            except ProvisioningRefused as e:
                print(f"REFUSED {_where()}: {e}", file=sys.stderr)
                return 2
    if operator is None:
        text_ = {NOT_PROVISIONED: f"Not provisioned: {key.without}.",
                 NOT_RECORDED: "A key is stored, but it is not on record: provision it.",
                 READY: "Provisioned."}.get(found) or key.reason(found)
        print(f"{_where()}: {key.name}: {found}: {text_}")
        return 0 if found == READY else 2
    print(f"{_where()}: {key.name}: " +
          (f"created and recorded. Back it up now: without it, {key.without}, and no other key can take its place."
           if outcome == CREATED else "the stored key is now on record."))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.migrate", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="read-only: report the database state")
    up = sub.add_parser("upgrade", help="validate, then migrate to the head (or --to REV) in one transaction")
    up.add_argument("--to", default="head", metavar="REV")
    sub.add_parser("check", help="read-only: head revision, no model drift, RLS coverage")
    sub.add_parser("check-context-key", help="read-only, before a deployment's backup: exit 0 if the database holds the "
                                             "context key given here or none yet, 2 if it holds another")
    down = sub.add_parser("downgrade", help="disposable databases and rehearsals, in development and test only")
    down.add_argument("target")
    down.add_argument("--confirm", action="store_true")
    for command, name in (("provision-evidence-key", "evidence master key"), ("provision-signing-key", "signing key")):
        pk = sub.add_parser(command, help="once per installation, where the API's ZA_DATA_DIR is mounted: create and "
                                          f"record the {name}")
        who = pk.add_mutually_exclusive_group(required=True)
        who.add_argument("--operator", help="who runs this; kept in the audit record")
        who.add_argument("--check", action="store_true", help="read-only: exit 0 if the key is provisioned, 2 if not")
    fp = sub.add_parser("fingerprint", help="maintainers: print or write the normalised schema description")
    fp.add_argument("--write", action="store_true", help=f"write {BASELINE_FILE.name} (only for a reviewed baseline)")
    args = ap.parse_args(argv)
    os.environ.setdefault("ZA_ADMIN_TOOL", "1")  # an operator tool: backend/.env may supply DATABASE_ADMIN_URL

    try:
        from .db import check_database, context_key  # reads backend/.env
        if args.cmd in ("upgrade", "check-context-key"):  # an installation starts here: refused before any change
            if unknown := environment.problem():
                raise RuntimeError(f"{unknown}. Nothing was changed.")
            _refuse_deployed_demo()
            if environment.deployed():
                context_key()  # the API's own, or refused
        if args.cmd == "downgrade":
            _refuse_deployed_downgrade()
        _admin_engine()                 # PostgreSQL only
        check_database(runtime=False)   # owner role only: the runtime role may not exist yet; message has no password
        if args.cmd == "status":
            st = status()
            print(f"{_where()}: {st.describe()}")
            return 0 if st.kind == CURRENT else 2 if st.kind in REFUSED else 1
        if args.cmd == "check-context-key":
            with _admin_engine().connect() as conn:
                try:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                    same = refuse_other_context_key(conn)
                    st = inspect(conn, validate=False)
                finally:
                    conn.rollback()
            print(f"{_where()}: context key: " + ("the database holds the one given here" if same else
                                                  "the database holds none; `upgrade` provisions the first")
                  + f" ({st.describe(limit=0)})")
            return 0
        if args.cmd == "upgrade":
            before, after = upgrade(args.to)
            print(f"{_where()}: before: {before.describe(limit=0)}")
            print(f"{_where()}: after:  {after.describe()}")
            if after.kind == CURRENT:
                for line in provision_data():
                    print(f"{_where()}: account bootstrap: {line}")
                # Never created here: this may run on a machine whose disk does not last (a deployment job).
                from .db import AdminSession
                from .key_provisioning import EVIDENCE_KEY, SIGNING_KEY, recorded
                with AdminSession() as db:
                    for command, key in (("provision-evidence-key", EVIDENCE_KEY), ("provision-signing-key", SIGNING_KEY)):
                        if not recorded(db, key):
                            print(f"{_where()}: {key.name}: not on record. Run `python -m app.migrate {command}` where "
                                  f"the API keeps its data; without a key, {key.without}.")
            return 0
        if args.cmd == "check":
            problems = check()
            for p in problems:
                print(f"FAIL {p}")
            print(f"{_where()}: " + ("check passed" if not problems else f"{len(problems)} problem(s)"))
            return 0 if not problems else 1
        if args.cmd == "downgrade":
            st = downgrade(args.target, confirm=args.confirm)
            print(f"{_where()}: {st.describe()}")
            return 0
        if args.cmd in ("provision-evidence-key", "provision-signing-key"):
            return _provision_key(args.cmd, None if args.check else args.operator)
        if args.cmd == "fingerprint":
            with _admin_engine().connect() as conn:
                try:
                    st = inspect(conn, validate=False)
                    fp = fingerprint(conn)
                finally:
                    conn.rollback()
            doc = {"revision": st.revision or BASELINE_REVISION, "runtime_role": RUNTIME_ROLE,
                   "digest": fingerprint_digest(fp), "fingerprint": fp}
            if args.write:
                if st.kind != CURRENT or st.revision != BASELINE_REVISION:
                    raise SystemExit(f"--write needs a database at the baseline revision {BASELINE_REVISION} "
                                     f"(state: {st.describe(limit=0)})")
                BASELINE_FILE.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
                print(f"wrote {BASELINE_FILE.name} (digest {doc['digest'][:16]})")
            else:
                print(json.dumps(doc, indent=1, sort_keys=True))
            return 0
    except AnotherEnvironment as e:  # without `_where()`: it names the host and the database
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except (MigrationRefused, OperationRefused, ContextKeyMismatch) as e:
        print(f"REFUSED {_where()}: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:  # SchemaVersionError, RuntimeRoleError, connection failures: operator-facing messages
        print(f"ERROR {e}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
