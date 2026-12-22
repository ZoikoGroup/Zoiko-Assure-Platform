"""Organisation employee invitations: one organisation-scoped table, ``org_invitation``.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-22

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); the new table carries FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: the Team Lead's instruction of 22 December 2026 ("Implement organisation employee invitations locally"), and
the Team Lead's answer the same day assigning this revision number and approving the schema change ("Approve, use 0024").
docs/T15_D3_Security_Approval.md had recorded that the Commercial Estate workstream planned 0024 and 0025; its
migrations, and T15's, take the numbers after this one. The Data Architect's own sign-off is not recorded.

This revision adds one table, ``org_invitation`` (app/models.py Invitation; app/invitations.py):

* an invitation of one person by email to one organisation, with the role assignments the inviter proposes (JSON: role,
  scope, validity), its status (PENDING, ACCEPTED, REVOKED; EXPIRED is derived from ``expires_at``), the inviter, the
  SHA-256 of the current single-use link (unique; a resend replaces it), and the acceptance or revocation. CHECKs: the
  status is one of the three; principal type HUMAN; an accepted invitation names when and the account it created; a
  revoked one when and by whom; it expires after it was created. A partial unique index allows one PENDING invitation
  per address per organisation.
* Organisation-scoped like every tenant table: ENABLE + FORCE RLS, ``tenant_isolation`` and ``migrator_all`` exactly as
  0007/0009 define them, owner ``assure_table_owner``; ``assure_app_ro`` reads, as on every tenant table.
* ``invitation_lookup`` (SELECT only, runtime role ``assure_app_rw``): inside the signed ``auth`` capability, the
  public invitation link finds its invitation before any organisation scope exists, as sign-in finds an account
  (0007 ``identity_lookup`` on org_actor). Every write, and every locking read, still needs the organisation's scope.
* Runtime grants: SELECT, INSERT, and UPDATE of the lifecycle columns only (status, expiry, link, sends, acceptance,
  revocation). Who was invited, by whom, for which roles and why never changes, and nothing is deleted at runtime.

No backfill. Downgrade drops the table: pending invitations are lost (their links stop working; nothing was granted by
them), accepted ones already created their accounts and role assignments, which stay.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

INVITATION = "org_invitation"
PENDING_INDEX = "uq_org_invitation_pending_email"
OWNER, MIGRATOR, APP_RW, APP_RO = "assure_table_owner", "assure_migrator", "assure_app_rw", "assure_app_ro"
LIFECYCLE_COLUMNS = ("status", "expires_at", "token_hash", "send_count", "last_sent_at", "last_sent_by", "accepted_at",
                     "accepted_actor_id", "revoked_at", "revoked_by", "revoke_reason")
TENANT_PREDICATE = "tenant_id = (SELECT assure_current_tenant()) OR (SELECT assure_system())"  # as 0007/0009
AUTH_PREDICATE = "(SELECT assure_context_has('auth'))"  # as 0007 identity_lookup


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0023
        cur.execute(sql)


def upgrade() -> None:
    op.create_table(
        INVITATION,
        sa.Column("invitation_id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(length=200), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("principal_type", sa.String(length=32), nullable=False),
        sa.Column("roles", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("invited_by", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("send_count", sa.Integer(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_sent_by", sa.String(length=36), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_actor_id", sa.String(length=36), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(length=36), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('PENDING', 'ACCEPTED', 'REVOKED')", name="ck_org_invitation_status"),
        sa.CheckConstraint("principal_type IN ('HUMAN')", name="ck_org_invitation_principal_type"),
        sa.CheckConstraint("(status = 'ACCEPTED') = (accepted_at IS NOT NULL AND accepted_actor_id IS NOT NULL)",
                           name="ck_org_invitation_accepted"),
        sa.CheckConstraint("(status = 'REVOKED') = (revoked_at IS NOT NULL AND revoked_by IS NOT NULL)",
                           name="ck_org_invitation_revoked"),
        sa.CheckConstraint("expires_at > created_at", name="ck_org_invitation_expiry"),
        sa.ForeignKeyConstraint(["tenant_id"], ["org_tenant.tenant_id"]),
        sa.PrimaryKeyConstraint("invitation_id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(op.f("ix_org_invitation_tenant_id"), INVITATION, ["tenant_id"], unique=False)
    op.create_index(PENDING_INDEX, INVITATION, ["tenant_id", "email"], unique=True,
                    postgresql_where=sa.text("status = 'PENDING'"), sqlite_where=sa.text("status = 'PENDING'"))

    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    tenant = TENANT_PREDICATE
    _execute("\n".join([
        f"ALTER TABLE {s}.{INVITATION} OWNER TO {OWNER};",
        f"ALTER TABLE {s}.{INVITATION} ENABLE ROW LEVEL SECURITY;",
        f"ALTER TABLE {s}.{INVITATION} FORCE ROW LEVEL SECURITY;",
        f"CREATE POLICY tenant_isolation ON {s}.{INVITATION} TO {APP_RW}, {APP_RO} USING ({tenant}) "
        f"WITH CHECK ({tenant});",
        f"CREATE POLICY migrator_all ON {s}.{INVITATION} TO {MIGRATOR} USING (true) WITH CHECK (true);",
        f"CREATE POLICY invitation_lookup ON {s}.{INVITATION} FOR SELECT TO {APP_RW} USING ({AUTH_PREDICATE});",
        f"GRANT SELECT, INSERT ON TABLE {s}.{INVITATION} TO {APP_RW};",
        f"GRANT UPDATE ({', '.join(LIFECYCLE_COLUMNS)}) ON TABLE {s}.{INVITATION} TO {APP_RW};",
        f"GRANT SELECT ON TABLE {s}.{INVITATION} TO {APP_RO};",
    ]))


def downgrade() -> None:
    op.drop_index(PENDING_INDEX, table_name=INVITATION)
    op.drop_index(op.f("ix_org_invitation_tenant_id"), table_name=INVITATION)
    op.drop_table(INVITATION)
