"""Super Admin hardening: action-bound security-key confirmation, emailed Organisation Admin enrolment, second approval.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-11

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); the new table carries FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: the platform security owner's instruction of 11 December 2026 ("High-Risk Security Remediation (D1 + D2)"):
no initial administrator password in any API response; single-use, expiring enrolment links emailed to the appointee;
a WebAuthn step-up for every platform write, bound to the session, the intended action and a short expiry; and an
independent second Super Admin's approval when the organisation already has an active Organisation Admin.

This revision adds:
1. ``auth_webauthn_challenge.action`` and the PLATFORM_ACTION purpose. A PLATFORM_ACTION challenge is answered with an
   enrolled key to authorise exactly one platform write: ``action`` names the operation, ``subject_id`` (0017) its
   target. A CHECK keeps ``action`` set for that purpose and only for it. The runtime role's grants on the table are
   unchanged (SELECT, INSERT, DELETE; UPDATE (used_at)); the new column is written only at insert.
2. The ADMIN_ENROLMENT purpose of ``auth_token``: the emailed link with which an appointed Organisation Admin chooses
   their first password. Grants unchanged (only the SHA-256 is held; UPDATE (used_at) only).
3. ``org_admin_appointment``: a Super Admin's request to appoint an Organisation Admin to an organisation that already
   has an active one, and another Super Admin's decision on it. CHECKs: the decider is never the requester; a decided
   request has a decision time and only an approved one names the account it created. Organisation-scoped like every
   tenant table: ENABLE + FORCE RLS, ``tenant_isolation`` and ``migrator_all`` exactly as 0007/0009 define them, owner
   ``assure_table_owner``; the runtime role reads and inserts and records the decision columns only, never deletes;
   ``assure_app_ro`` reads, as on every tenant table.

No backfill. Downgrade drops the table (pending requests are lost; approved ones already created their accounts),
deletes unused ADMIN_ENROLMENT tokens (an appointee then sets a password through "Forgot password") and PLATFORM_ACTION
challenges (each lives 120 seconds), drops the column and restores 0017/0018's purpose checks.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

CHALLENGE, TOKEN, APPOINTMENT = "auth_webauthn_challenge", "auth_token", "org_admin_appointment"
OWNER, MIGRATOR, APP_RW, APP_RO = "assure_table_owner", "assure_migrator", "assure_app_rw", "assure_app_ro"
CHALLENGE_PURPOSE = "ck_auth_webauthn_challenge_purpose"
CHALLENGE_PURPOSE_0017 = "purpose IN ('REGISTER', 'STEP_UP', 'ADD_KEY', 'REVOKE_KEY', 'APPROVE_RECOVERY')"
CHALLENGE_PURPOSE_0020 = ("purpose IN ('REGISTER', 'STEP_UP', 'ADD_KEY', 'REVOKE_KEY', 'APPROVE_RECOVERY', "
                          "'PLATFORM_ACTION')")
CHALLENGE_ACTION = "ck_auth_webauthn_challenge_action"
TOKEN_PURPOSE = "ck_auth_token_purpose"
TOKEN_PURPOSE_0018 = "purpose IN ('VERIFY_EMAIL', 'ONBOARDING', 'RESET_PASSWORD')"
TOKEN_PURPOSE_0020 = "purpose IN ('VERIFY_EMAIL', 'ONBOARDING', 'RESET_PASSWORD', 'ADMIN_ENROLMENT')"
DECISION_COLUMNS = ("status", "decided_by", "decided_at", "decided_session_id", "decision_reason", "actor_id")
TENANT_PREDICATE = "tenant_id = (SELECT assure_current_tenant()) OR (SELECT assure_system())"  # as 0007/0009


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0019
        cur.execute(sql)


def upgrade() -> None:
    with op.batch_alter_table(CHALLENGE) as b:
        b.add_column(sa.Column("action", sa.String(length=64), nullable=True))
        b.drop_constraint(CHALLENGE_PURPOSE, type_="check")
        b.create_check_constraint(CHALLENGE_PURPOSE, CHALLENGE_PURPOSE_0020)
        b.create_check_constraint(CHALLENGE_ACTION, "(purpose = 'PLATFORM_ACTION') = (action IS NOT NULL)")
    with op.batch_alter_table(TOKEN) as b:
        b.drop_constraint(TOKEN_PURPOSE, type_="check")
        b.create_check_constraint(TOKEN_PURPOSE, TOKEN_PURPOSE_0020)
    op.create_table(
        APPOINTMENT,
        sa.Column("appointment_id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(length=200), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("requested_by", sa.String(length=36), nullable=False),
        sa.Column("requested_session_id", sa.String(length=36), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(length=36), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_session_id", sa.String(length=36), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("actor_id", sa.String(length=36), nullable=True),
        sa.CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_org_admin_appointment_status"),
        sa.CheckConstraint("(status = 'PENDING') = (decided_at IS NULL)", name="ck_org_admin_appointment_decided"),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> requested_by",
                           name="ck_org_admin_appointment_independent"),
        sa.CheckConstraint("(status = 'APPROVED') = (actor_id IS NOT NULL)", name="ck_org_admin_appointment_account"),
        sa.CheckConstraint("expires_at > requested_at", name="ck_org_admin_appointment_expiry"),
        sa.ForeignKeyConstraint(["tenant_id"], ["org_tenant.tenant_id"]),
        sa.PrimaryKeyConstraint("appointment_id"),
    )
    op.create_index(op.f("ix_org_admin_appointment_tenant_id"), APPOINTMENT, ["tenant_id"], unique=False)

    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    tenant = TENANT_PREDICATE
    _execute("\n".join([
        f"ALTER TABLE {s}.{APPOINTMENT} OWNER TO {OWNER};",
        f"ALTER TABLE {s}.{APPOINTMENT} ENABLE ROW LEVEL SECURITY;",
        f"ALTER TABLE {s}.{APPOINTMENT} FORCE ROW LEVEL SECURITY;",
        f"CREATE POLICY tenant_isolation ON {s}.{APPOINTMENT} TO {APP_RW}, {APP_RO} USING ({tenant}) "
        f"WITH CHECK ({tenant});",
        f"CREATE POLICY migrator_all ON {s}.{APPOINTMENT} TO {MIGRATOR} USING (true) WITH CHECK (true);",
        f"GRANT SELECT, INSERT ON TABLE {s}.{APPOINTMENT} TO {APP_RW};",
        f"GRANT UPDATE ({', '.join(DECISION_COLUMNS)}) ON TABLE {s}.{APPOINTMENT} TO {APP_RW};",
        f"GRANT SELECT ON TABLE {s}.{APPOINTMENT} TO {APP_RO};",
    ]))


def downgrade() -> None:
    # The table's policies and grants go with it.
    op.drop_index(op.f("ix_org_admin_appointment_tenant_id"), table_name=APPOINTMENT)
    op.drop_table(APPOINTMENT)
    op.execute(sa.text(f"DELETE FROM {TOKEN} WHERE purpose = 'ADMIN_ENROLMENT'"))
    with op.batch_alter_table(TOKEN) as b:
        b.drop_constraint(TOKEN_PURPOSE, type_="check")
        b.create_check_constraint(TOKEN_PURPOSE, TOKEN_PURPOSE_0018)
    op.execute(sa.text(f"DELETE FROM {CHALLENGE} WHERE purpose = 'PLATFORM_ACTION'"))
    with op.batch_alter_table(CHALLENGE) as b:
        b.drop_constraint(CHALLENGE_ACTION, type_="check")
        b.drop_constraint(CHALLENGE_PURPOSE, type_="check")
        b.create_check_constraint(CHALLENGE_PURPOSE, CHALLENGE_PURPOSE_0017)
        b.drop_column("action")
