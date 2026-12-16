/* Team & Access (app/admin/users/page.tsx): what the screen offers an organisation's role administrators before it sends
   anything, and the role change it composes from the registry's own two operations.

   The server decides every rule again (backend/app/iam.py ASSIGNABILITY, assign_role, revoke_role, account_target;
   backend/app/routers/iam.py), so these functions only keep the screen from offering what it would refuse:

   * a role is assigned by whoever holds its `assigned_by_permission` organisation-wide (GET /roles), to a principal of a
     type the role allows, never to themselves (IAM-REQ-021);
   * an assignment is revoked by whoever could assign its role; an Organisation Admin (TENANT_OWNER) is appointed and
     removed by the Zoiko Super Admin only, so its assignment is never revocable here;
   * an account is deactivated or reactivated by a security administrator (manage_role_assignments), never their own,
     and only when they could revoke every role it holds in force (so an Organisation Admin's account stays the Super
     Admin's, and a security administrator's the Organisation Admin's).

   A role change is not an operation of its own (ZA-IAM-001 §22: assignments are closed, never edited). It is the
   replacement assigned first (POST /role-assignments), then the current assignment revoked (POST
   /role-assignments/{id}/revoke): both are recorded with their reasons and the history of both stays. Assigning first
   means a refused replacement changes nothing; if the revocation then fails, the person holds both roles until it is
   revoked, and the screen says so. */

export type CatalogueRole = {
  role_code: string; permissions: string[]; assignable: boolean; assigned_by_permission: string | null;
  principal_types: string[]; scope_types: string[];
};

export type Assignment = {
  assignment_id: string; principal_id: string; role_code: string; scope_type: string; scope_id: string | null;
  valid_from: string; valid_to: string | null; status: string; in_force?: boolean; source?: string | null;
  granted_by?: string | null; reason?: string | null; revoked_at?: string | null; revoked_by?: string | null;
  revoke_reason?: string | null;
};

export type Principal = { actor_id: string; actor_type: string; status?: string | null };

/** The roles `perms` may assign to a principal of `principalType` (never to oneself: the caller checks `self`). */
export function assignableRoles(roles: readonly CatalogueRole[], perms: readonly string[] | undefined,
                                principalType: string): CatalogueRole[] {
  return roles.filter((r) => r.assignable && !!r.assigned_by_permission && !!perms?.includes(r.assigned_by_permission)
    && r.principal_types.includes(principalType));
}

/** Whether `perms` may revoke an assignment of `roleCode`: the role is managed by the organisation's registry (an
 *  Organisation Admin is not) and its assigning permission is held. */
export function canRevoke(roles: readonly CatalogueRole[], perms: readonly string[] | undefined, roleCode: string): boolean {
  const rule = roles.find((r) => r.role_code === roleCode);
  return !!rule?.assigned_by_permission && !!perms?.includes(rule.assigned_by_permission);
}

export type AssignmentView = "active" | "closed" | "all";

/** An assignment still open (ACTIVE: in force now, or starting later) or closed (revoked, or past its end). */
export function isOpen(a: Assignment, now: Date = new Date()): boolean {
  return a.status === "ACTIVE" && (!a.valid_to || new Date(a.valid_to) > now);
}

export function filterAssignments(list: readonly Assignment[], view: AssignmentView, now: Date = new Date()): Assignment[] {
  return view === "all" ? [...list] : list.filter((a) => isOpen(a, now) === (view === "active"));
}

/** Why the account of `principal` cannot be deactivated or reactivated by someone holding `perms`, or null when it can
 *  (the server's account_target). `inForce`: the principal's assignments, of which those in force are checked. */
export function accountChangeBlocked(principal: Principal, selfId: string | undefined, perms: readonly string[] | undefined,
                                     roles: readonly CatalogueRole[], inForce: readonly Assignment[]): string | null {
  if (!perms?.includes("manage_role_assignments")) return "Only a security administrator changes an account's status.";
  if (principal.actor_id === selfId) return "Nobody can deactivate or reactivate their own account.";
  const held = inForce.filter((a) => a.status === "ACTIVE" && a.in_force !== false);
  const unmanageable = held.find((a) => !canRevoke(roles, perms, a.role_code));
  if (unmanageable) {
    return unmanageable.role_code === "TENANT_OWNER"
      ? "An Organisation Admin's account is managed by the Zoiko Super Admin."
      : `They hold ${unmanageable.role_code}, which you cannot revoke, so you cannot change their account.`;
  }
  return null;
}

/** The status a change of `current` asks for: a deactivated account is reactivated, any other is deactivated. */
export const accountTarget = (current: string | null | undefined): "ACTIVE" | "DEACTIVATED" =>
  current === "DEACTIVATED" ? "ACTIVE" : "DEACTIVATED";

export type Replacement = {
  role_code: string; scope_type: string; scope_id: string | null; valid_from: string | null; valid_to: string | null;
};

/** Whether `next` is the very assignment `current` already is (the same role at the same scope): not a change, and the
 *  server would refuse it as an overlapping duplicate. A TENANT-scope assignment is always the caller's own
 *  organisation, so only an entity scope is compared by its ID. */
export function sameAssignment(current: Pick<Assignment, "role_code" | "scope_type" | "scope_id">,
                               next: Pick<Replacement, "role_code" | "scope_type" | "scope_id">): boolean {
  const key = (a: { role_code: string; scope_type: string; scope_id: string | null }) =>
    `${a.role_code}|${a.scope_type}|${a.scope_type === "TENANT" ? "" : a.scope_id ?? ""}`;
  return key(current) === key(next);
}

/** How a role change ended.
 *  - changed: the replacement was assigned and the earlier assignment revoked.
 *  - refused: the replacement was refused; nothing changed (`error`).
 *  - already_closed: the replacement was assigned; the earlier assignment had already been closed by someone else.
 *  - partial: the replacement was assigned but the earlier assignment could not be revoked (`error`): the person holds
 *    both until it is revoked. */
export type ChangeOutcome =
  | { kind: "changed"; assigned: Assignment; revoked: Assignment }
  | { kind: "refused"; error: unknown }
  | { kind: "already_closed"; assigned: Assignment; error: unknown }
  | { kind: "partial"; assigned: Assignment; error: unknown };

export type Send = <T>(path: string, init: { method: "POST"; json: unknown }) => Promise<T>;

/** The text recorded with the revocation of the replaced assignment. */
export const replacedReason = (roleCode: string, reason: string) => `Replaced by ${roleCode}: ${reason}`.slice(0, 500);

/** Change `current` to `next` for `principalId`: assign `next`, then revoke `current`, each recorded with `reason`. */
export async function changeRole(send: Send, principalId: string, current: Assignment, next: Replacement,
                                 reason: string): Promise<ChangeOutcome> {
  let assigned: Assignment;
  try {
    assigned = await send<Assignment>("/role-assignments", { method: "POST", json: {
      principal_id: principalId, role_code: next.role_code, scope_type: next.scope_type,
      scope_id: next.scope_type === "LEGAL_ENTITY" ? next.scope_id : null,
      valid_from: next.valid_from, valid_to: next.valid_to, reason,
    } });
  } catch (error) {
    return { kind: "refused", error };
  }
  try {
    const revoked = await send<Assignment>(`/role-assignments/${encodeURIComponent(current.assignment_id)}/revoke`,
      { method: "POST", json: { reason: replacedReason(next.role_code, reason) } });
    return { kind: "changed", assigned, revoked };
  } catch (error) {
    const status = error && typeof error === "object" ? (error as { status?: unknown }).status : undefined;
    return status === 409 ? { kind: "already_closed", assigned, error } : { kind: "partial", assigned, error };
  }
}

/** Directory rows with the account status asked for ("" = any). */
export function filterByStatus<T extends { status?: string | null }>(rows: readonly T[], status: string): T[] {
  return status ? rows.filter((r) => (r.status ?? "ACTIVE") === status) : [...rows];
}
