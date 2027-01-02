"""Commercial Estate C0.3 Scope B (S2): a narrow runtime path for granting and revoking Zoiko commercial staff roles.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-08

Renumbered on 14 December 2026 from 0018 (which revised 0017) and on 15 December 2026 from 0021 (which revised
0020), because the team's 0018-0022 were merged first. The upgrade and downgrade are unchanged.

Review checklist (docs/database-migrations.md): expand/contract only; preserves historical reconstruction; RLS, temporal
constraints, controlled codes and immutable tables reviewed (DAT-REQ-039); no new table, column, index or grant;
downgrade tested.

Authority: the C0.3 Scope B decisions approved by Vijay Kumar on 8 December 2026 (the runtime role with a signed
``commercial_access`` capability and no dedicated login; dual-control grantor appointment; no role-cache updates, the
role-assignment registry being authoritative; a lock-only ``org_actor`` policy), on the Scope B architecture that Naveen
independently reviewed and approved. This implementation has not yet had its own independent review (SR-02). Decisions
CD-04 and CD-05: the five commercial staff roles are Zoiko staff roles only, granted for at most 90 days, never by the
Super Admin, never to oneself.

Before this revision the runtime role (``assure_app`` via ``assure_app_rw``) could read Zoiko staff role rows
(``tenant_id`` NULL) but never write or lock them (migration 0009); only the migration role could. This revision opens
exactly one runtime path, for the five commercial staff roles only, and only inside a transaction whose verified context
(migration 0007) carries the signed ``commercial_access`` capability, which the API sets for the grant service alone:

1. ``assure_context_actor()``: the verified context's actor, for the identity checks below (``search_path`` pinned).
2. ``iam_role_assignment``
   * ``commercial_grant_insert`` (permissive INSERT): a new ACTIVE grant of a commercial role at PLATFORM scope, granted
     by the signed actor (an ACTIVE HUMAN staff account) to someone else (an ACTIVE HUMAN staff account), starting now
     (within the API's 5-minute clock skew) and ending after it, at most 90 days (2160 hours) later.
   * ``commercial_grant_close`` (permissive UPDATE): another staff member's ACTIVE commercial grant closed (REVOKED) by the
     signed actor, recording who closed it.
   * ``platform_rows_self_lock`` (permissive UPDATE, WITH CHECK false): a verified staff principal may lock (FOR SHARE /
     FOR UPDATE) its own staff rows, so a later commit-time re-check of its authority can run; it can change nothing
     (as ``session_self_lock`` in 0007).
   * ``commercial_rows_insert_guard`` / ``commercial_rows_update_guard`` (RESTRICTIVE): PostgreSQL ORs permissive
     policies, USING and WITH CHECK separately, so a row reached through one policy could be written under another's
     check. These guards AND the full conditions onto every commercial row whatever permissive policy matched: no
     organisation context, no system scope, no lock-only path and no future permissive policy can write a commercial
     row except through the conditions above. Rows of every other role pass the guards unchanged.
3. ``iam_role_assignment_event``: ``commercial_event_insert`` (permissive INSERT) and ``commercial_event_insert_guard``
   (RESTRICTIVE): a commercial history event only as the signed actor, only ASSIGNED or REVOKED, and only for a grant
   that actor has just made or closed (same assignment, principal, role and record sequence).
4. ``org_actor``: ``commercial_recipient_lock`` (permissive UPDATE, WITH CHECK false): under the capability, the grant
   service may lock a Zoiko staff account row (FOR UPDATE) so its status cannot change while a grant is decided, and
   concurrent grants to one person run one at a time. It can change nothing.
5. ``lifecycle_commercial_closure`` (``assure_commercial_closure_only``): a BEFORE UPDATE trigger on commercial rows, for
   every role including the owner: an ACTIVE grant can only be closed (REVOKED), with who, when (now) and its record
   sequence, and its end only moved earlier, never later; a closed grant never changes again. Named to fire after
   ``immutable_columns`` (0009), so a change to a protected column is reported as such.

Which staff role may grant (the grantor permission) is checked by the application (Scope B S3), as 0012 leaves the
connector registry permission to it. No grant changes: the runtime role already holds INSERT on both tables, UPDATE on
the closure columns (0009) and UPDATE on org_actor. Unrelated organisation and platform role operations are unchanged;
the migration role (``migrator_all``) is unaffected by the policies. The owner can still disable a trigger with DDL
(audit finding A10, open).

Downgrade restores 0022 exactly: existing grants and their history stay, and the runtime role can no longer write them
(fails closed).
"""
from __future__ import annotations

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

APP_RW = "assure_app_rw"
OWNER = "assure_table_owner"
CAPABILITY = "commercial_access"  # the signed context flag the grant service sets (app/db.py capability())
# app/security.py COMMERCIAL_STAFF_ROLES, as of this revision (tests/test_commercial_access_rls.py keeps them equal).
COMMERCIAL_ROLES = ("COMMERCIAL_OPERATIONS", "COMMERCIAL_APPROVER", "FINANCE_CONTROLLER", "PARTNER_MANAGER",
                    "COMMERCIAL_AUDITOR")
CLOCK_SKEW = "5 minutes"  # app/iam.py CLOCK_SKEW
MAX_GRANT = "2160 hours"  # 90 days of elapsed time (an interval in days would follow the session's daylight saving)


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


IS_COMMERCIAL = f"role_code IN ({', '.join(map(_lit, COMMERCIAL_ROLES))})"
SIGNED_ACTOR = "(SELECT assure_context_actor())"
# A verified Zoiko staff principal (no organisation, an actor; migration 0007) whose context carries the capability.
CAPABILITY_CONTEXT = f"(SELECT assure_platform_reader()) AND (SELECT assure_context_has({_lit(CAPABILITY)}))"
OPERATOR_ACTIVE_STAFF = ("EXISTS (SELECT 1 FROM org_actor o WHERE o.actor_id = " + SIGNED_ACTOR + " AND o.tenant_id IS NULL "
                         "AND o.actor_type = 'HUMAN' AND o.status = 'ACTIVE')")

# A new commercial grant, as the grant service writes it.
GRANT_ROW = f"""tenant_id IS NULL AND scope_type = 'PLATFORM' AND scope_id IS NULL AND {IS_COMMERCIAL}
  AND status = 'ACTIVE' AND revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL
  AND revoked_record_seq IS NULL
  AND granted_by = {SIGNED_ACTOR} AND principal_id <> {SIGNED_ACTOR}
  AND valid_from >= now() - interval '{CLOCK_SKEW}' AND valid_from <= clock_timestamp() + interval '{CLOCK_SKEW}'
  AND valid_to > valid_from AND valid_to <= valid_from + interval '{MAX_GRANT}'
  AND EXISTS (SELECT 1 FROM org_actor r WHERE r.actor_id = iam_role_assignment.principal_id AND r.tenant_id IS NULL
              AND r.actor_type = 'HUMAN' AND r.status = 'ACTIVE')
  AND {OPERATOR_ACTIVE_STAFF} AND {CAPABILITY_CONTEXT}"""
# The grant a revocation may target, and the row it must leave (the trigger compares the two).
CLOSE_OLD = f"""tenant_id IS NULL AND {IS_COMMERCIAL} AND status = 'ACTIVE' AND principal_id <> {SIGNED_ACTOR}
  AND {OPERATOR_ACTIVE_STAFF} AND {CAPABILITY_CONTEXT}"""
CLOSE_NEW = f"""tenant_id IS NULL AND {IS_COMMERCIAL} AND status = 'REVOKED' AND revoked_by = {SIGNED_ACTOR}
  AND principal_id <> {SIGNED_ACTOR} AND revoked_at IS NOT NULL AND revoked_record_seq IS NOT NULL
  AND {OPERATOR_ACTIVE_STAFF} AND {CAPABILITY_CONTEXT}"""
# A verified staff principal's own staff rows: lockable, never writable (WITH CHECK false).
OWN_ROWS = f"tenant_id IS NULL AND principal_id = {SIGNED_ACTOR} AND (SELECT assure_platform_reader())"
# A commercial history event: written by the actor who has just made (ASSIGNED) or closed (REVOKED) that grant.
EVENT_ROW = f"""tenant_id IS NULL AND scope_type = 'PLATFORM' AND scope_id IS NULL AND {IS_COMMERCIAL}
  AND actor_id = {SIGNED_ACTOR} AND principal_id <> {SIGNED_ACTOR}
  AND EXISTS (SELECT 1 FROM iam_role_assignment g
              WHERE g.assignment_id = iam_role_assignment_event.assignment_id
                AND g.principal_id = iam_role_assignment_event.principal_id
                AND g.role_code = iam_role_assignment_event.role_code AND g.tenant_id IS NULL
                AND ((iam_role_assignment_event.event_type = 'ASSIGNED' AND g.status = 'ACTIVE'
                      AND g.granted_by = {SIGNED_ACTOR} AND g.record_seq = iam_role_assignment_event.record_seq)
                  OR (iam_role_assignment_event.event_type = 'REVOKED' AND g.status = 'REVOKED'
                      AND g.revoked_by = {SIGNED_ACTOR}
                      AND g.revoked_record_seq = iam_role_assignment_event.record_seq)))
  AND {OPERATOR_ACTIVE_STAFF} AND {CAPABILITY_CONTEXT}"""

ACTOR_FUNCTION = """
CREATE FUNCTION {s}.assure_context_actor() RETURNS text
  LANGUAGE sql STABLE SET search_path = pg_catalog
  AS $f$ SELECT ({s}.assure_context()).actor_id $f$"""

CLOSURE_FUNCTION = r"""
CREATE FUNCTION {s}.assure_commercial_closure_only() RETURNS trigger
  LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  -- A commercial staff grant changes once: ACTIVE to REVOKED. No re-activation, no change to a closed grant, and no
  -- other change to an active one (a renewal is a new grant).
  IF OLD.status IS DISTINCT FROM 'ACTIVE' OR NEW.status IS DISTINCT FROM 'REVOKED' THEN
    RAISE EXCEPTION 'commercial role assignment %: only an ACTIVE grant can change, and only to REVOKED (% to %)',
      OLD.assignment_id, OLD.status, NEW.status;
  END IF;
  -- The closure records who closed it, when (now, within the API's clock skew) and its record sequence number.
  IF NEW.revoked_at IS NULL OR NEW.revoked_by IS NULL OR NEW.revoked_record_seq IS NULL
     OR NEW.revoked_at < now() - interval '{skew}' OR NEW.revoked_at > clock_timestamp() + interval '{skew}' THEN
    RAISE EXCEPTION 'commercial role assignment %: a revocation records who, when (now) and its record sequence',
      OLD.assignment_id;
  END IF;
  -- It ends the grant no later than the revocation (or its start, if not yet begun) and never extends it.
  IF NEW.valid_to IS NULL OR NEW.valid_to > OLD.valid_to OR NEW.valid_to > greatest(NEW.revoked_at, NEW.valid_from) THEN
    RAISE EXCEPTION 'commercial role assignment %: a revocation ends the grant no later than now and never extends it',
      OLD.assignment_id;
  END IF;
  RETURN NEW;
END $$"""

POLICIES = (  # (table, name, PERMISSIVE | RESTRICTIVE, command, USING or None, WITH CHECK or None)
    ("iam_role_assignment", "commercial_grant_insert", "PERMISSIVE", "INSERT", None, GRANT_ROW),
    ("iam_role_assignment", "commercial_grant_close", "PERMISSIVE", "UPDATE", CLOSE_OLD, CLOSE_NEW),
    ("iam_role_assignment", "platform_rows_self_lock", "PERMISSIVE", "UPDATE", OWN_ROWS, "false"),
    ("iam_role_assignment", "commercial_rows_insert_guard", "RESTRICTIVE", "INSERT", None,
     f"NOT ({IS_COMMERCIAL}) OR ({GRANT_ROW})"),
    ("iam_role_assignment", "commercial_rows_update_guard", "RESTRICTIVE", "UPDATE",
     f"NOT ({IS_COMMERCIAL}) OR ({CLOSE_OLD}) OR ({OWN_ROWS})", f"NOT ({IS_COMMERCIAL}) OR ({CLOSE_NEW})"),
    ("iam_role_assignment_event", "commercial_event_insert", "PERMISSIVE", "INSERT", None, EVENT_ROW),
    ("iam_role_assignment_event", "commercial_event_insert_guard", "RESTRICTIVE", "INSERT", None,
     f"NOT ({IS_COMMERCIAL}) OR ({EVENT_ROW})"),
    # No operator check here: a policy on org_actor reading org_actor would recurse. Locking changes nothing.
    ("org_actor", "commercial_recipient_lock", "PERMISSIVE", "UPDATE", f"tenant_id IS NULL AND {CAPABILITY_CONTEXT}",
     "false"),
)


def _schema() -> str:
    return op.get_context().version_table_schema or "public"


def _execute(sql: str) -> None:
    if op.get_context().as_sql:  # `--sql` review output
        op.execute(sql)
        return
    with op.get_bind().connection.cursor() as cur:  # raw DBAPI cursor, as in 0002-0017: `%` stays literal
        cur.execute(sql)


def _policy(s: str, table: str, name: str, kind: str, cmd: str, using: str | None, check: str | None) -> str:
    sql = f"CREATE POLICY {name} ON {s}.{table} AS {kind} FOR {cmd} TO {APP_RW}"
    if using is not None:
        sql += f"\n  USING ({using})"
    if check is not None:
        sql += f"\n  WITH CHECK ({check})"
    return sql


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    stmts = [ACTOR_FUNCTION.format(s=s), f"ALTER FUNCTION {s}.assure_context_actor() OWNER TO {OWNER}",
             CLOSURE_FUNCTION.replace("{s}", s).replace("{skew}", CLOCK_SKEW),
             f"ALTER FUNCTION {s}.assure_commercial_closure_only() OWNER TO {OWNER}"]
    stmts += [_policy(s, *p) for p in POLICIES]
    stmts.append(f"CREATE TRIGGER lifecycle_commercial_closure BEFORE UPDATE ON {s}.iam_role_assignment FOR EACH ROW "
                 f"WHEN (OLD.{IS_COMMERCIAL}) EXECUTE FUNCTION {s}.assure_commercial_closure_only()")
    _execute(";\n".join(stmts) + ";")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    s = '"' + _schema().replace('"', '""') + '"'
    stmts = [f"DROP TRIGGER IF EXISTS lifecycle_commercial_closure ON {s}.iam_role_assignment"]
    stmts += [f"DROP POLICY IF EXISTS {name} ON {s}.{table}" for table, name, *_ in POLICIES]
    stmts += [f"DROP FUNCTION IF EXISTS {s}.assure_commercial_closure_only()",
              f"DROP FUNCTION IF EXISTS {s}.assure_context_actor()"]
    _execute(";\n".join(stmts) + ";")
