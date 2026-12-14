"""SA5 BE-04: Idempotency-Key for the four organisation registry writes (platform scope, no tenant).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-10

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); the new table carries FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026), item 4 "Add Idempotency-Key support to
the four identified platform write operations"; decision A13 approved as recommended by the project head on 10 December
2026 for implementation (the Data Architect's, API/Platform Engineering Lead's and Security Architect's own sign-off is
still open: SA5 decision record). A13 field 1: a separate platform-scope table, scope = operation + principal + key
(not a nullable tenant_id or a sentinel tenant in platform_idempotency_record, whose policy is per tenant). Field 11:
the next free number, 0021 when written; renumbered 0022 on 14 December 2026, after main's 0020 (PR #25, Super Admin
step-up and admin enrolment) and the platform staff account status revision, now 0021 (MIG-SA5-01 to ratify).

This revision adds one table, ``platform_registry_retry``:

* unique on (operation_code, principal_id, idempotency_key); the request fingerprint, the result reference (the
  organisation) and the original status code; created_at and expires_at (A13 field 9: a 24-hour replay window, rows
  kept, never deleted). No response body and no credential (fields 5 and 12).
* ENABLE + FORCE RLS. ``retry_owner`` (runtime role ``assure_app_rw``): only inside the signed ``platform_retry``
  capability, and only rows whose principal_id is the actor the verified context names, for reading and writing alike
  (A13 field 3: another principal's key is never visible, so it can never answer with that principal's result).
  ``migrator_all`` as on every table. Owner ``assure_table_owner``; no grant to ``assure_app_ro``.
* Runtime grants: SELECT, INSERT, and UPDATE of request_hash, result_ref, response_status, created_at and expires_at
  only (a key whose window has passed is taken by its next request: "after expiry a retry is a new request"). The key,
  operation and principal never change, and nothing is deleted at runtime.

No IN_PROGRESS row is ever stored: the record is written in the action's own transaction, and a concurrent request with
the same key waits on a transaction-level advisory lock (up to 10 seconds, then 409 idempotency_in_progress; A13 fields
6 and 7). A failed request leaves no record, so its retry runs again.

No backfill. Downgrade drops the table (recorded keys are lost; a retry after a downgrade is a new request, and the
email rule still stops a duplicate organisation or admin).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

TABLE, CAPABILITY = "platform_registry_retry", "platform_retry"
OWNER, MIGRATOR, APP_RW = "assure_table_owner", "assure_migrator", "assure_app_rw"
UPDATABLE = ("request_hash", "result_ref", "response_status", "created_at", "expires_at")


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0017 and 0021
        cur.execute(sql)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("operation_code", sa.String(length=64), nullable=False),
        sa.Column("principal_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("result_ref", sa.String(length=64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("response_status BETWEEN 200 AND 299", name="ck_platform_registry_retry_status"),
        sa.CheckConstraint("expires_at > created_at", name="ck_platform_registry_retry_expiry"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("operation_code", "principal_id", "idempotency_key", name="uq_platform_registry_retry_key"),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    rule = (f"(SELECT {s}.assure_context_has('{CAPABILITY}')) "
            f"AND principal_id = (SELECT ({s}.assure_context()).actor_id)")
    _execute("\n".join([
        f"ALTER TABLE {s}.{TABLE} OWNER TO {OWNER};",
        f"ALTER TABLE {s}.{TABLE} ENABLE ROW LEVEL SECURITY;",
        f"ALTER TABLE {s}.{TABLE} FORCE ROW LEVEL SECURITY;",
        f"CREATE POLICY retry_owner ON {s}.{TABLE} TO {APP_RW} USING ({rule}) WITH CHECK ({rule});",
        f"CREATE POLICY migrator_all ON {s}.{TABLE} TO {MIGRATOR} USING (true) WITH CHECK (true);",
        f"GRANT SELECT, INSERT ON TABLE {s}.{TABLE} TO {APP_RW};",
        f"GRANT UPDATE ({', '.join(UPDATABLE)}) ON TABLE {s}.{TABLE} TO {APP_RW};",
    ]))


def downgrade() -> None:
    # The table's policies and grants go with it.
    op.drop_table(TABLE)
