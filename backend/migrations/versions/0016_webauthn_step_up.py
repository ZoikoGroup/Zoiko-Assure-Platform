"""SA5 BE-01 / SA1 BE-07 minimal slice: WebAuthn step-up for platform principals.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-07

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); new tables carry FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: the project head's instruction of 7 December 2026 to proceed with BE-01 under option (a) of the BE-01
decision request (a minimal BE-07 step-up, then the revocation route). SA1 BE-01: permission "manage_organisations +
step-up". SA1 BE-07: "a step-up claim on the session". ZA-IAM-001 (Proposed): IAM-REQ-006 phishing-resistant privileged
step-up; §03 "New authenticated session ID after login/step-up/privilege elevation"; IAM-ADR-05 WebAuthn for AAL3.

This revision adds:
1. ``auth_session.step_up_at``: when the session passed a step-up. Nullable; every existing session has none. The
   column sits under the table's existing policies and the runtime role's existing table privileges.
2. ``auth_webauthn_credential`` and ``auth_webauthn_challenge``: identity tables, like ``auth_session`` and
   ``auth_credential`` in 0007. ENABLE + FORCE RLS, the ``auth_access`` policy (signed ``auth`` capability only),
   ``migrator_all``, owner ``assure_table_owner``, and no grant to ``assure_app_ro``. Runtime grants: credentials
   SELECT, INSERT and UPDATE (sign_count, last_used_at) only, so the API can neither delete an authenticator nor change
   its key or owner; challenges SELECT, INSERT, UPDATE (used_at) and DELETE (spent challenges are cleared).

No backfill. Downgrade drops the two tables (every enrolled authenticator is lost) and the column.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

SESSION, CREDENTIAL, CHALLENGE = "auth_session", "auth_webauthn_credential", "auth_webauthn_challenge"
OWNER, MIGRATOR, APP_RW = "assure_table_owner", "assure_migrator", "assure_app_rw"
PURPOSE_CHECK = "purpose IN ('REGISTER', 'STEP_UP')"


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0011
        cur.execute(sql)


def upgrade() -> None:
    op.add_column(SESSION, sa.Column("step_up_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        CREDENTIAL,
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("credential_id", sa.String(length=1400), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_auth_webauthn_credential_credential_id"), CREDENTIAL, ["credential_id"], unique=True)
    op.create_index(op.f("ix_auth_webauthn_credential_actor_id"), CREDENTIAL, ["actor_id"], unique=False)
    op.create_table(
        CHALLENGE,
        sa.Column("challenge_id", sa.String(length=36), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("challenge", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(PURPOSE_CHECK, name="ck_auth_webauthn_challenge_purpose"),
        sa.PrimaryKeyConstraint("challenge_id"),
    )
    op.create_index(op.f("ix_auth_webauthn_challenge_actor_id"), CHALLENGE, ["actor_id"], unique=False)

    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    auth = "(SELECT assure_context_has('auth'))"
    statements = []
    for t in (CREDENTIAL, CHALLENGE):
        statements += [
            f"ALTER TABLE {s}.{t} OWNER TO {OWNER};",
            f"ALTER TABLE {s}.{t} ENABLE ROW LEVEL SECURITY;",
            f"ALTER TABLE {s}.{t} FORCE ROW LEVEL SECURITY;",
            f"CREATE POLICY auth_access ON {s}.{t} TO {APP_RW} USING ({auth}) WITH CHECK ({auth});",
            f"CREATE POLICY migrator_all ON {s}.{t} TO {MIGRATOR} USING (true) WITH CHECK (true);",
        ]
    statements += [
        f"GRANT SELECT, INSERT ON TABLE {s}.{CREDENTIAL} TO {APP_RW};",
        f"GRANT UPDATE (sign_count, last_used_at) ON TABLE {s}.{CREDENTIAL} TO {APP_RW};",
        f"GRANT SELECT, INSERT, DELETE ON TABLE {s}.{CHALLENGE} TO {APP_RW};",
        f"GRANT UPDATE (used_at) ON TABLE {s}.{CHALLENGE} TO {APP_RW};",
    ]
    _execute("\n".join(statements))


def downgrade() -> None:
    # The tables' policies and grants go with them.
    op.drop_index(op.f("ix_auth_webauthn_challenge_actor_id"), table_name=CHALLENGE)
    op.drop_table(CHALLENGE)
    op.drop_index(op.f("ix_auth_webauthn_credential_actor_id"), table_name=CREDENTIAL)
    op.drop_index(op.f("ix_auth_webauthn_credential_credential_id"), table_name=CREDENTIAL)
    op.drop_table(CREDENTIAL)
    op.drop_column(SESSION, "step_up_at")
