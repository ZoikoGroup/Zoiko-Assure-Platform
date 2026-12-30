"""Read-path indexes measured on PostgreSQL 17 (performance tasks T4.11 and T4.12): six non-unique b-tree indexes.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-29

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table, so no new RLS or grants;
downgrade tested.

Authority: the T4.12 instruction to add only the indexes that measured PostgreSQL query plans show are needed, and the
Team Lead's confirmation, relayed on 29 December 2026, that revision 0025 is reassigned to T4.12. 0024's docstring
had recorded that the Commercial Estate migrations and T15's take the numbers after 0024; they take numbers after
this one, as the Team Lead assigns them.

Each index removes a scan whose cost grows with the table from a request the screens make. Measured on a private
PostgreSQL 17.11 cluster with 400,000 audit events, 100,000 control evaluations, 100,000 determination revisions,
50,000 ledger checkpoints, 40,000 source runs and 40,000 obligation revisions (half of each the measured organisation's,
the rest forty others'), per request, database time on the table, before -> with the index (responses identical):

* ``ix_obligation_instance_subject`` on assurance_obligation_instance_revision (tenant_id, subject_id): an
  organisation's obligations for a subject (routers/ai.py assets, engines/applicability current_obligation_for_scope).
  GET /ai/assets 15.6 -> 0.43 ms (sequential scan removed).
* ``ix_source_run_installation_started`` on evidence_source_run (installation_id, started_at): an installation's
  latest runs (routers/integration.py GET /connectors). 91 -> 0.40 ms (33,411 -> 19 blocks). An installation belongs
  to one organisation; the query still filters on tenant_id, and row-level security still applies.
* ``ix_control_evaluation_digest`` on assurance_control_evaluation (tenant_id, dependency_digest): the evaluation a
  dependency digest names (engines/assurance authoritative_evaluation, control_states_at). GET /controls 35 -> 0.48 ms,
  a control 26.7 -> 0.32 ms, its state over a window 26.0 -> 0.03 ms.
* ``ix_audit_event_tenant_seq`` on platform_audit_event (tenant_id, record_seq, id): an organisation's audit trail
  newest first, in the list's total order (record_seq DESC, id DESC; read backwards, so no sort). GET /audit-events
  first page 73.6 -> 0.32 ms, a later page 78.1 -> 0.38 ms, a category 78.0 -> 0.45 ms, GET /audit 61.8 -> 0.34 ms.
  record_seq is not unique (a caller may pass one sequence for several events), so id stays in the key.
* ``ix_determination_current`` on applicability_determination_revision (tenant_id, subject_id,
  obligation_definition_id, record_to_seq): the current determination of an obligation for a subject, as
  ``ix_fact_current`` serves facts (engines/applicability current_determination, current_determinations, an
  evaluation's history). An evaluation 26.4 -> 0.05 ms, the determinations list 13.0 -> 0.53 ms, the evaluations
  summary 13.0 -> 0.17 ms, GET /dashboard/summary 14.6 -> 0.54 ms.
* ``ix_ledger_checkpoint_tenant`` on evidence_ledger_checkpoint (((leaves -> 0) ->> 'tenant_id'), created_at),
  PostgreSQL only: an organisation's own checkpoints, newest first. The table has no tenant column and no RLS (open
  finding EIP-26); an organisation's checkpoint is the one whose single leaf names it, and app/engines/evidence.py
  tenant_checkpoints filters on exactly this expression (T4.11). GET /ledger 155 -> 0.22 ms, an evidence record
  132 -> 0.22 ms, POST /ledger/checkpoint 140 -> 0.10 ms. A row whose leaves are not an array, or whose first leaf
  has no string tenant_id, has a NULL or non-matching key and is never selected. JSON extraction is immutable, so the
  index is valid; the build fails, and the whole upgrade changes nothing, if a first leaf's tenant_id holds a \\u0000
  escape, which the application never writes and the T4.11 read would refuse in the same way.

None is unique: revisions, retries and ties legitimately share keys. NULL keys are indexed (b-tree) and none of the
queries above compares NULL by equality: record_to_seq IS NULL (the current revision) is an index condition, and audit
events with no tenant (platform events) are never read through tenant_id equality.

Cost, at the volumes above: index sizes 0.39, 2.2, 11.3, 36.2, 2.7 and 2.1 MB; inserting 20,000 rows took +5, +12,
+0 (within noise), +30, +15 and +13 microseconds per row longer. No measured query's plan became worse: every
endpoint was measured with each index alone and with all six, and again after they were dropped.

Locking: the upgrade is one transaction (app/migrate.py), so these are plain CREATE INDEX statements (not
CONCURRENTLY). Each blocks writes to its table (reads continue) until the transaction commits; at the volumes above
the whole upgrade took 3.7 seconds and the downgrade 0.8. Upgrade a large database in a quiet window.

No data changes. No grant, policy or trigger changes: an index changes how a permitted query finds its rows, never which
rows a role may read. Downgrade drops the six indexes and nothing else.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

# (table, index, columns): created in this order, dropped in reverse.
INDEXES = (
    ("assurance_obligation_instance_revision", "ix_obligation_instance_subject", ["tenant_id", "subject_id"]),
    ("evidence_source_run", "ix_source_run_installation_started", ["installation_id", "started_at"]),
    ("assurance_control_evaluation", "ix_control_evaluation_digest", ["tenant_id", "dependency_digest"]),
    ("platform_audit_event", "ix_audit_event_tenant_seq", ["tenant_id", "record_seq", "id"]),
    ("applicability_determination_revision", "ix_determination_current",
     ["tenant_id", "subject_id", "obligation_definition_id", "record_to_seq"]),
)
CHECKPOINT, CHECKPOINT_INDEX = "evidence_ledger_checkpoint", "ix_ledger_checkpoint_tenant"
CHECKPOINT_TENANT = "((leaves -> 0) ->> 'tenant_id')"  # app/engines/evidence.py _OWN_CHECKPOINT_SQL["postgresql"]


def _postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    for table, name, columns in INDEXES:
        op.create_index(name, table, columns, unique=False)
    if _postgresql():
        op.create_index(CHECKPOINT_INDEX, CHECKPOINT, [sa.text(CHECKPOINT_TENANT), "created_at"], unique=False)


def downgrade() -> None:
    if _postgresql():
        op.drop_index(CHECKPOINT_INDEX, table_name=CHECKPOINT)
    for table, name, _columns in reversed(INDEXES):
        op.drop_index(name, table_name=table)
