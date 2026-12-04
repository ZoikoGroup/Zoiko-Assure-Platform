"""SA5 BE-03: email uniqueness enforced by the database, case-insensitively, across every organisation and the platform.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-03

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table, policy, function or grant;
downgrade tested.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026), item 3 "BE-03 - Email Uniqueness: enforce
unique, case-insensitive email addresses at the database level", which directs the team to the SA1 audit's detailed
requirements. SA1 section 6, BE-03: "Unique index on lower(org_actor.email), with an IntegrityError mapped to 409";
expected behaviour "Concurrent create or appoint can't produce duplicate emails" (finding S-05).

This revision adds exactly that index: UNIQUE (lower(email)) on org_actor. One index over the whole table, so the rule
spans every organisation and the Zoiko platform staff (tenant_id NULL); NULL emails are not compared (several accounts
may have none). An index is enforced below row-level security: it sees every row whatever the inserting role may read.

Existing data: the index cannot be built over duplicates. Before building it, the upgrade counts addresses held by more
than one account (as the migration role, which reads every row through the ``migrator_all`` policy) and refuses with the
count only, never an address, so nothing is changed and the duplicates can be remediated under an approved, audited
procedure first. Accounts are never merged, renamed or deleted here.

Not decided here: lower() applies the database's default collation (its case mapping for non-ASCII letters), and the
stored value is not trimmed by the index (the API trims and lower-cases before it writes).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

TABLE, INDEX = "org_actor", "uq_org_actor_email_lower"


def upgrade() -> None:
    bind = op.get_bind()
    if not op.get_context().as_sql:
        shared = bind.execute(sa.text(
            f"SELECT count(*) FROM (SELECT 1 FROM {TABLE} WHERE email IS NOT NULL GROUP BY lower(email) "
            "HAVING count(*) > 1) d")).scalar()
        if shared:
            raise RuntimeError(f"Refusing to apply 0014: {shared} email address(es) are each used by more than one account "
                               "(compared case-insensitively). Nothing was changed. Resolve them under an approved, "
                               "audited remediation first; this migration never merges or deletes accounts.")
    op.create_index(INDEX, TABLE, [sa.text("lower(email)")], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
