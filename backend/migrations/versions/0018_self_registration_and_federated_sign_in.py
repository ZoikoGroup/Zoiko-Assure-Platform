"""Self-service registration, email verification, password reset and federated (OpenID Connect) sign-in.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-09

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); new tables carry FORCE RLS and explicit
runtime-role grants; downgrade tested.

Authority: the project's instruction of 9 December 2026 to implement a registration-first authentication flow (register,
verify email, onboard, sign in; forgot/reset password; Microsoft, Google, Apple and company SSO with automatic account
creation and no duplicate accounts). Federated identities follow docs/frontend-backend-build-plan.md ("identity keyed by
issuer + subject, never email; no auto-linking"; IAM-REQ-003/004/005).

This revision adds:
1. ``org_actor.job_title``: nullable, descriptive only. It sits under the table's existing policies and the runtime
   role's existing table privileges.
2. Four identity tables, like ``auth_session`` and ``auth_credential`` in 0007 and the WebAuthn tables in 0016/0017:
   ENABLE + FORCE RLS, the ``auth_access`` policy (signed ``auth`` capability only), ``migrator_all``, owner
   ``assure_table_owner``, and no grant to ``assure_app_ro``. The runtime role never deletes from any of them.
   * ``auth_registration``: a registration before it becomes an account. SELECT, INSERT; UPDATE of every column but
     its id, email and creation time.
   * ``auth_token``: single-use email/onboarding tokens (SHA-256 only). SELECT, INSERT; UPDATE (used_at).
   * ``auth_identity``: federated identity -> account. SELECT, INSERT; UPDATE (last_used_at): a link's account,
     issuer and subject never change at runtime.
   * ``auth_federation_flow``: one OpenID Connect sign-in attempt. SELECT, INSERT; UPDATE of its outcome columns only:
     the provider, state, browser binding, PKCE verifier and nonce never change.

No backfill. Downgrade refuses while any federated identity exists (accounts that sign in only through a provider would
lose their only way in), then drops the four tables (pending registrations and unused tokens are lost) and the column
(job titles are lost).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

ACTOR = "org_actor"
REGISTRATION, TOKEN, IDENTITY, FLOW = "auth_registration", "auth_token", "auth_identity", "auth_federation_flow"
OWNER, MIGRATOR, APP_RW = "assure_table_owner", "assure_migrator", "assure_app_rw"

REGISTRATION_UPDATABLE = ("display_name", "company_name", "job_title", "password_hash", "provider", "identity_issuer",
                          "identity_subject", "terms_version", "terms_accepted_at", "updated_at", "email_verified_at",
                          "failed_attempts", "locked_until", "completed_at", "actor_id")
FLOW_UPDATABLE = ("callback_at", "outcome", "reason", "actor_id", "registration_id", "identity_issuer",
                  "identity_subject", "identity_email", "handoff_hash", "handoff_expires_at", "exchanged_at",
                  "link_ticket_hash", "linked_at")


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0017
        cur.execute(sql)


def upgrade() -> None:
    op.add_column(ACTOR, sa.Column("job_title", sa.String(length=120), nullable=True))
    op.create_table(
        REGISTRATION,
        sa.Column("registration_id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(length=200), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("company_name", sa.String(length=200), nullable=True),
        sa.Column("job_title", sa.String(length=120), nullable=True),
        sa.Column("password_hash", sa.String(length=300), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("identity_issuer", sa.String(length=300), nullable=True),
        sa.Column("identity_subject", sa.String(length=255), nullable=True),
        sa.Column("terms_version", sa.String(length=64), nullable=True),
        sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor_id", sa.String(length=36), nullable=True),
        sa.CheckConstraint("(completed_at IS NULL) = (actor_id IS NULL)", name="ck_auth_registration_completion"),
        sa.CheckConstraint("password_hash IS NOT NULL OR identity_subject IS NOT NULL",
                           name="ck_auth_registration_method"),
        sa.CheckConstraint("(identity_issuer IS NULL) = (identity_subject IS NULL)",
                           name="ck_auth_registration_identity"),
        sa.UniqueConstraint("identity_issuer", "identity_subject", name="uq_auth_registration_identity"),
        sa.PrimaryKeyConstraint("registration_id"),
    )
    op.create_index(op.f("ix_auth_registration_email"), REGISTRATION, ["email"], unique=True)
    op.create_table(
        TOKEN,
        sa.Column("token_id", sa.String(length=36), nullable=False),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("registration_id", sa.String(length=36), nullable=True),
        sa.Column("actor_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("purpose IN ('VERIFY_EMAIL', 'ONBOARDING', 'RESET_PASSWORD')", name="ck_auth_token_purpose"),
        sa.CheckConstraint("(registration_id IS NULL) <> (actor_id IS NULL)", name="ck_auth_token_subject"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_token_expiry"),
        sa.PrimaryKeyConstraint("token_id"),
    )
    op.create_index(op.f("ix_auth_token_token_hash"), TOKEN, ["token_hash"], unique=True)
    op.create_index(op.f("ix_auth_token_registration_id"), TOKEN, ["registration_id"], unique=False)
    op.create_index(op.f("ix_auth_token_actor_id"), TOKEN, ["actor_id"], unique=False)
    op.create_table(
        IDENTITY,
        sa.Column("identity_id", sa.String(length=36), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("issuer", sa.String(length=300), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("email_at_link", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("issuer", "subject", name="uq_auth_identity_issuer_subject"),
        sa.PrimaryKeyConstraint("identity_id"),
    )
    op.create_index(op.f("ix_auth_identity_actor_id"), IDENTITY, ["actor_id"], unique=False)
    op.create_table(
        FLOW,
        sa.Column("flow_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("binding_hash", sa.String(length=64), nullable=False),
        sa.Column("code_verifier", sa.String(length=128), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("next_path", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("callback_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("actor_id", sa.String(length=36), nullable=True),
        sa.Column("registration_id", sa.String(length=36), nullable=True),
        sa.Column("identity_issuer", sa.String(length=300), nullable=True),
        sa.Column("identity_subject", sa.String(length=255), nullable=True),
        sa.Column("identity_email", sa.String(length=200), nullable=True),
        sa.Column("handoff_hash", sa.String(length=64), nullable=True),
        sa.Column("handoff_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("exchanged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("link_ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("outcome IS NULL OR outcome IN ('SIGNED_IN', 'ONBOARDING', 'VERIFY_EMAIL', 'LINK_REQUIRED', "
                           "'REFUSED')", name="ck_auth_federation_flow_outcome"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_federation_flow_expiry"),
        sa.UniqueConstraint("handoff_hash"),
        sa.UniqueConstraint("link_ticket_hash"),
        sa.PrimaryKeyConstraint("flow_id"),
    )
    op.create_index(op.f("ix_auth_federation_flow_state_hash"), FLOW, ["state_hash"], unique=True)

    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    auth = "(SELECT assure_context_has('auth'))"
    statements = []
    for t in (REGISTRATION, TOKEN, IDENTITY, FLOW):
        statements += [
            f"ALTER TABLE {s}.{t} OWNER TO {OWNER};",
            f"ALTER TABLE {s}.{t} ENABLE ROW LEVEL SECURITY;",
            f"ALTER TABLE {s}.{t} FORCE ROW LEVEL SECURITY;",
            f"CREATE POLICY auth_access ON {s}.{t} TO {APP_RW} USING ({auth}) WITH CHECK ({auth});",
            f"CREATE POLICY migrator_all ON {s}.{t} TO {MIGRATOR} USING (true) WITH CHECK (true);",
            f"GRANT SELECT, INSERT ON TABLE {s}.{t} TO {APP_RW};",
        ]
    statements += [
        f"GRANT UPDATE ({', '.join(REGISTRATION_UPDATABLE)}) ON TABLE {s}.{REGISTRATION} TO {APP_RW};",
        f"GRANT UPDATE (used_at) ON TABLE {s}.{TOKEN} TO {APP_RW};",
        f"GRANT UPDATE (last_used_at) ON TABLE {s}.{IDENTITY} TO {APP_RW};",
        f"GRANT UPDATE ({', '.join(FLOW_UPDATABLE)}) ON TABLE {s}.{FLOW} TO {APP_RW};",
    ]
    _execute("\n".join(statements))


def downgrade() -> None:
    if not op.get_context().as_sql:
        n = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {IDENTITY}")).scalar()
        if n:
            raise RuntimeError(f"Refusing to downgrade 0018: {n} federated identit{'y' if n == 1 else 'ies'} exist, "
                               "and accounts that sign in only through a provider would lose their only way in. "
                               "Give those accounts a password first, or restore a pre-0018 backup.")
    # The tables' policies and grants go with them.
    op.drop_index(op.f("ix_auth_federation_flow_state_hash"), table_name=FLOW)
    op.drop_table(FLOW)
    op.drop_index(op.f("ix_auth_identity_actor_id"), table_name=IDENTITY)
    op.drop_table(IDENTITY)
    op.drop_index(op.f("ix_auth_token_actor_id"), table_name=TOKEN)
    op.drop_index(op.f("ix_auth_token_registration_id"), table_name=TOKEN)
    op.drop_index(op.f("ix_auth_token_token_hash"), table_name=TOKEN)
    op.drop_table(TOKEN)
    op.drop_index(op.f("ix_auth_registration_email"), table_name=REGISTRATION)
    op.drop_table(REGISTRATION)
    op.drop_column(ACTOR, "job_title")
