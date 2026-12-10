"""Self-registered organisations wait for review; organisation profile; registration organisation details.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-10

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table; downgrade tested.

Authority: the project's instruction of 10 December 2026 ("Complete Registration and Login Implementation"): a
self-registered organisation starts as PENDING_REVIEW, its people reach no compliance module until the project owner
approves it, and registration collects the organisation's website, country, industry, size and business contact.

This revision adds:
1. ``org_tenant``: ``website``, ``industry``, ``size_band``, ``business_phone``, ``business_address``, all nullable and
   descriptive only (they confer nothing). They sit under the table's existing ``tenant_isolation`` policy and the runtime
   role's existing table privileges. Existing organisations keep NULL. ``org_tenant.status`` has no CHECK constraint, so
   the review states PENDING_REVIEW and REJECTED need no schema change (app/routers/platform.py STATUSES); existing rows
   keep their status.
2. ``auth_registration``: ``organisation`` (JSON: the organisation details a registrant gave, held until the email is
   verified and the organisation is created) and ``privacy_accepted_at`` (the Privacy Policy acceptance, recorded apart
   from the Terms of Service). The runtime role may update both (they change with the registration, as its other details
   do); the table's 0018 policies are unchanged.

No backfill. Downgrade drops the columns (profiles of organisations created since, held organisation details and privacy
acceptance times are lost). Organisations in PENDING_REVIEW or REJECTED keep that status; the code before this revision
treats any status but ACTIVE as suspended, so their people stay unable to act.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TENANT, REGISTRATION = "org_tenant", "auth_registration"
APP_RW = "assure_app_rw"
TENANT_COLUMNS = (
    ("website", sa.String(length=300)),
    ("industry", sa.String(length=48)),
    ("size_band", sa.String(length=16)),
    ("business_phone", sa.String(length=40)),
    ("business_address", sa.String(length=300)),
)
REGISTRATION_COLUMNS = (
    ("organisation", sa.JSON()),
    ("privacy_accepted_at", sa.DateTime(timezone=True)),
)


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0018
        cur.execute(sql)


def upgrade() -> None:
    for name, type_ in TENANT_COLUMNS:
        op.add_column(TENANT, sa.Column(name, type_, nullable=True))
    for name, type_ in REGISTRATION_COLUMNS:
        op.add_column(REGISTRATION, sa.Column(name, type_, nullable=True))
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    cols = ", ".join(name for name, _ in REGISTRATION_COLUMNS)
    _execute(f"GRANT UPDATE ({cols}) ON TABLE {s}.{REGISTRATION} TO {APP_RW};")


def downgrade() -> None:
    # Column privileges go with the columns.
    for name, _ in reversed(REGISTRATION_COLUMNS):
        op.drop_column(REGISTRATION, name)
    for name, _ in reversed(TENANT_COLUMNS):
        op.drop_column(TENANT, name)
