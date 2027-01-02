"""SA5 BE-01 F1: security-key enrolment that a copied session cannot complete on its own.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-07

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); new tables carry FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: the project head's instruction of 7 December 2026 ("approval given for all tasks") to implement the
recommendation of the F1 decision record (https://claude.ai/artifact/QBQeaoVstNoujC8LWACWFq): a single-use enrolment
code issued by an operator for the first key (option C), an assertion from an enrolled key for every later key (A), and
an independent approver for lost-key recovery (D). The record's per-owner approval fields are still blank.

This revision adds:
1. ``auth_webauthn_challenge.subject_id`` and three more purposes. ADD_KEY, REVOKE_KEY and APPROVE_RECOVERY
   challenges are answered with an enrolled key to authorise one operation; ``subject_id`` names what that operation
   acts on (the key to revoke, the recovery request to approve), so an answer cannot be used for anything else.
2. ``auth_webauthn_credential``: the runtime role may now set ``revoked_at`` (the key-revocation and recovery routes).
   Keys still cannot be deleted, and their key material and owner still cannot be changed.
3. ``auth_enrolment_code``: single-use enrolment codes. Only a SHA-256 hash of each code is held. The runtime role
   reads, inserts (a recovery approval issues one) and records the use (used_at, used_session_id, used_credential_id);
   it cannot delete, re-arm or revoke a code. Codes are revoked by the operator command (migration role).
4. ``auth_recovery_request``: a principal's request to replace lost keys and its decision. A CHECK keeps the decider
   from being the requester (ZA-IAM-001 §18: "cannot self-approve"). The runtime role records the decision columns
   only and cannot delete a request.

Both new tables are identity tables, as 0016's: ENABLE + FORCE RLS, the ``auth_access`` policy (signed ``auth``
capability only), ``migrator_all``, owner ``assure_table_owner``, and no grant to ``assure_app_ro``.

No backfill. Downgrade drops the two tables (every code and request is lost), withdraws the ``revoked_at`` grant,
deletes challenges of the new purposes (each lives 120 seconds) and restores 0016's purpose check.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

CREDENTIAL, CHALLENGE = "auth_webauthn_credential", "auth_webauthn_challenge"
CODE, REQUEST = "auth_enrolment_code", "auth_recovery_request"
OWNER, MIGRATOR, APP_RW = "assure_table_owner", "assure_migrator", "assure_app_rw"
PURPOSE_CHECK_0016 = "purpose IN ('REGISTER', 'STEP_UP')"
PURPOSE_CHECK = "purpose IN ('REGISTER', 'STEP_UP', 'ADD_KEY', 'REVOKE_KEY', 'APPROVE_RECOVERY')"
PURPOSE_NAME = "ck_auth_webauthn_challenge_purpose"


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0016
        cur.execute(sql)


def upgrade() -> None:
    with op.batch_alter_table(CHALLENGE) as b:
        b.add_column(sa.Column("subject_id", sa.String(length=36), nullable=True))
        b.drop_constraint(PURPOSE_NAME, type_="check")
        b.create_check_constraint(PURPOSE_NAME, PURPOSE_CHECK)
    op.create_table(
        CODE,
        sa.Column("code_id", sa.String(length=36), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("issued_by", sa.String(length=300), nullable=False),
        sa.Column("issuer_actor_id", sa.String(length=36), nullable=True),
        sa.Column("request_id", sa.String(length=36), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_session_id", sa.String(length=36), nullable=True),
        sa.Column("used_credential_id", sa.String(length=36), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("purpose IN ('FIRST_KEY', 'RECOVERY')", name="ck_auth_enrolment_code_purpose"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_enrolment_code_expiry"),
        sa.CheckConstraint("(used_at IS NULL) = (used_session_id IS NULL AND used_credential_id IS NULL)",
                           name="ck_auth_enrolment_code_use"),
        sa.PrimaryKeyConstraint("code_id"),
    )
    op.create_index(op.f("ix_auth_enrolment_code_code_hash"), CODE, ["code_hash"], unique=True)
    op.create_index(op.f("ix_auth_enrolment_code_actor_id"), CODE, ["actor_id"], unique=False)
    op.create_table(
        REQUEST,
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(length=36), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_session_id", sa.String(length=36), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_auth_recovery_request_status"),
        sa.CheckConstraint("(status = 'PENDING') = (decided_at IS NULL)", name="ck_auth_recovery_request_decided"),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> actor_id", name="ck_auth_recovery_request_independent"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_recovery_request_expiry"),
        sa.PrimaryKeyConstraint("request_id"),
    )
    op.create_index(op.f("ix_auth_recovery_request_actor_id"), REQUEST, ["actor_id"], unique=False)

    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    auth = "(SELECT assure_context_has('auth'))"
    statements = []
    for t in (CODE, REQUEST):
        statements += [
            f"ALTER TABLE {s}.{t} OWNER TO {OWNER};",
            f"ALTER TABLE {s}.{t} ENABLE ROW LEVEL SECURITY;",
            f"ALTER TABLE {s}.{t} FORCE ROW LEVEL SECURITY;",
            f"CREATE POLICY auth_access ON {s}.{t} TO {APP_RW} USING ({auth}) WITH CHECK ({auth});",
            f"CREATE POLICY migrator_all ON {s}.{t} TO {MIGRATOR} USING (true) WITH CHECK (true);",
        ]
    statements += [
        f"GRANT UPDATE (revoked_at) ON TABLE {s}.{CREDENTIAL} TO {APP_RW};",
        f"GRANT SELECT, INSERT ON TABLE {s}.{CODE} TO {APP_RW};",
        f"GRANT UPDATE (used_at, used_session_id, used_credential_id) ON TABLE {s}.{CODE} TO {APP_RW};",
        f"GRANT SELECT, INSERT ON TABLE {s}.{REQUEST} TO {APP_RW};",
        f"GRANT UPDATE (status, decided_by, decided_at, decided_session_id, decision_reason) ON TABLE {s}.{REQUEST} "
        f"TO {APP_RW};",
    ]
    _execute("\n".join(statements))


def downgrade() -> None:
    # The new tables' policies and grants go with them.
    op.drop_index(op.f("ix_auth_recovery_request_actor_id"), table_name=REQUEST)
    op.drop_table(REQUEST)
    op.drop_index(op.f("ix_auth_enrolment_code_actor_id"), table_name=CODE)
    op.drop_index(op.f("ix_auth_enrolment_code_code_hash"), table_name=CODE)
    op.drop_table(CODE)
    if op.get_bind().dialect.name == "postgresql":
        s = '"' + _schema().replace('"', '""') + '"'
        _execute(f"REVOKE UPDATE (revoked_at) ON TABLE {s}.{CREDENTIAL} FROM {APP_RW};")
    op.execute(sa.text(f"DELETE FROM {CHALLENGE} WHERE purpose NOT IN ('REGISTER', 'STEP_UP')"))
    with op.batch_alter_table(CHALLENGE) as b:
        b.drop_constraint(PURPOSE_NAME, type_="check")
        b.create_check_constraint(PURPOSE_NAME, PURPOSE_CHECK_0016)
        b.drop_column("subject_id")
