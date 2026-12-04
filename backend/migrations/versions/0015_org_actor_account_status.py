"""SA5 BE-02: account status on org_actor (deactivation and reactivation).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-03

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table, policy, function or grant;
downgrade tested.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026), item 2 "BE-02 - Account Lifecycle:
support user account deactivation and reactivation", which directs the team to the SA1 audit's detailed requirements.
SA1 section 6, BE-02: "Account status on org_actor"; "Deactivated accounts are refused at sign-in and in get_ctx;
sessions are revoked at once"; audit account.deactivated / account.reactivated (finding S-02).

This revision adds exactly that: org_actor.status, NOT NULL, default 'ACTIVE' (every existing account stays as it is),
checked to ACTIVE or DEACTIVATED. The column sits under the table's existing row-level security and the runtime role's
existing table privileges; no policy changes. Who may change it, and when, is enforced by the API (app/iam.py).

Downgrade refuses while any account is DEACTIVATED: dropping the column would silently re-enable those accounts.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

TABLE, CHECK = "org_actor", "ck_org_actor_status"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("status", sa.String(length=16), nullable=False, server_default="ACTIVE"))
    op.create_check_constraint(CHECK, TABLE, "status IN ('ACTIVE', 'DEACTIVATED')")


def downgrade() -> None:
    if not op.get_context().as_sql:
        n = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {TABLE} WHERE status <> 'ACTIVE'")).scalar()
        if n:
            raise RuntimeError(f"Refusing to downgrade 0015: {n} account(s) are DEACTIVATED, and removing the status "
                               "column would re-enable them. Reactivate them through the API first, or restore a "
                               "pre-0015 backup.")
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "status")
