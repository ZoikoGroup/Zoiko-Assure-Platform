"""SA5 BE-02: platform staff account status (deactivation and reactivation of tenant-less accounts).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-08

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table, column, function or grant;
downgrade tested.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026), item 2 "BE-02 - Account Lifecycle:
support user account deactivation and reactivation", whose scope includes the "database migrations" the work needs and
which directs the team to the SA1 audit's detailed requirements. SA1 section 6, BE-02: "POST
/platform/principals/{id}/deactivate and /reactivate (staff and Organisation Admins)"; "Deactivated accounts are
refused at sign-in and in get_ctx; sessions are revoked at once". Revision 0015 added the status column; the runtime
role could change it only on rows of the caller's organisation (``tenant_isolation``), so a platform staff account
(tenant_id NULL) could not be deactivated and the API answered 409 instead.

This revision adds exactly one policy: ``platform_account_status``, FOR UPDATE on org_actor, to the runtime role. It
admits a tenant-less row only, only in a platform context that names an actor (``assure_platform_reader``), and only
inside the signed ``platform_account_status`` capability, which the API takes for the one status change of
``routers/platform.py`` (Super Admin, stepped up, row-locked, audited). WITH CHECK repeats the condition, so an update
can never move a staff account into an organisation. The policy is row-scoped: which column changes is the API's
(app/iam.py ``set_account_status`` changes status only). No grant changes: the runtime role's existing table
privileges apply.

Downgrade refuses while any platform staff account is DEACTIVATED: before this revision the API cannot reactivate one,
so the account would be stranded. Reactivate it through the API first, or restore a pre-0021 backup.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

TABLE, POLICY, CAPABILITY, APP_RW = "org_actor", "platform_account_status", "platform_account_status", "assure_app_rw"


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0017
        cur.execute(sql)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    rule = f"tenant_id IS NULL AND (SELECT assure_platform_reader()) AND (SELECT assure_context_has('{CAPABILITY}'))"
    _execute(f"CREATE POLICY {POLICY} ON {s}.{TABLE} FOR UPDATE TO {APP_RW} USING ({rule}) WITH CHECK ({rule});")


def downgrade() -> None:
    if not op.get_context().as_sql:
        n = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {TABLE} WHERE tenant_id IS NULL "
                                          "AND status <> 'ACTIVE'")).scalar()
        if n:
            raise RuntimeError(f"Refusing to downgrade 0021: {n} platform staff account(s) are DEACTIVATED, and before "
                               "0021 the API cannot reactivate them. Reactivate them through the API first, or restore "
                               "a pre-0021 backup.")
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    _execute(f"DROP POLICY {POLICY} ON {s}.{TABLE};")
