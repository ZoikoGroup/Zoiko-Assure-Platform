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

/** A row of GET /actors (backend/app/routers/core.py: the org_actor row, plus its organisation's name). */
export type DirectoryRow = Principal & {
  display_name: string; email?: string | null; roles?: string[] | null; authority_basis?: string | null;
  tenant_id?: string | null; tenant_name?: string | null;
};

/** GET /principals/{id}/effective-access (backend/app/iam.py effective_access): no credential material. */
export type EffectiveAccess = {
  principal_id: string; policy_version: string; evaluated_at: string; assignments: Assignment[];
  tenant_permissions: string[]; entity_permissions: Record<string, string[]>;
};

/** One event of GET /role-assignments/{id}/events (backend/app/models.py RoleAssignmentEvent): the assignment as it was
 *  recorded at that event, who recorded it, when and why. Append-only. */
export type AssignmentEvent = {
  event_id: string; assignment_id: string; principal_id: string; event_type: string; role_code: string;
  scope_type: string; scope_id: string | null; valid_from: string; valid_to: string | null; source: string;
  actor_id: string | null; reason: string | null; policy_version: string; recorded_at: string;
  record_seq?: number; tenant_id?: string | null; authorized_by?: string[] | null;
};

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
                                     roles: readonly CatalogueRole[], inForce: readonly Assignment[],
                                     label: (roleCode: string) => string = (c) => c): string | null {
  if (!perms?.includes("manage_role_assignments")) return "Only a security administrator changes an account's status.";
  if (principal.actor_id === selfId) return "Nobody can deactivate or reactivate their own account.";
  const held = inForce.filter((a) => a.status === "ACTIVE" && a.in_force !== false);
  const unmanageable = held.find((a) => !canRevoke(roles, perms, a.role_code));
  if (unmanageable) {
    return unmanageable.role_code === "TENANT_OWNER"
      ? "An Organisation Admin's account is managed by the Zoiko Super Admin."
      : `They hold ${label(unmanageable.role_code)}, which you cannot revoke, so you cannot change their account.`;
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

/* ------------------------------------------------------------------ reasons */
// Every change here records a reason: AssignIn, RevokeIn and AccountStatusIn (backend/app/routers/iam.py) each take 3 to
// 500 characters once trimmed, and refuse anything else with 422.
export const REASON_MIN = 3;
export const REASON_MAX = 500;

/** What stops `text` being sent as a reason of at most `max` characters, or null when the server will take it. */
export function reasonProblem(text: string, max: number = REASON_MAX): string | null {
  const n = text.trim().length;
  if (n < REASON_MIN) return `Give a reason of at least ${REASON_MIN} characters. It is recorded in the audit trail.`;
  if (n > max) return `Shorten the reason to ${max} characters or fewer (it has ${n}).`;
  return null;
}

/** The longest reason a change to `roleCode` can take: the revocation records `Replaced by {roleCode}: {reason}`, which
 *  must fit RevokeIn's 500 characters whole, so nothing of the reason is cut from the audit trail. */
export const changeReasonMax = (roleCode: string): number => REASON_MAX - replacedReason(roleCode, "").length;

/* ------------------------------------------------------------------ retrying the revocation of a partial change */
/** The HTTP status of an error from lib/api.ts (ApiError.status), if it has one. */
export function statusOf(error: unknown): number | undefined {
  const s = error && typeof error === "object" ? (error as { status?: unknown }).status : undefined;
  return typeof s === "number" ? s : undefined;
}

export type Read = <T>(path: string) => Promise<T>;

/** How a retried revocation ended.
 *  - revoked: read again, the earlier assignment was still open; it is now revoked.
 *  - already_closed: read again, it was already closed (revoked, or past its end), or the server answered 409 (already
 *    revoked meanwhile): nothing more is needed.
 *  - still_open: it was still open and the revocation was refused again (`error`): they hold both roles.
 *  - unchecked: the assignments could not be read again (`error`), or the earlier one was not among them: nothing was
 *    sent, so nothing is known to have changed. */
export type RetryOutcome =
  | { kind: "revoked"; revoked: Assignment }
  | { kind: "already_closed" }
  | { kind: "still_open"; error: unknown }
  | { kind: "unchecked"; error: unknown };

/** After a partial change: read the principal's assignments from the server again, and revoke `current` only if it is
 *  still open there. Never assigns anything (the replacement is already held), so a retry cannot add a duplicate. */
export async function retryRevocation(read: Read, send: Send, current: Assignment, nextRoleCode: string, reason: string,
                                      now: () => Date = () => new Date()): Promise<RetryOutcome> {
  let fresh: Assignment | undefined;
  try {
    const list = await read<Assignment[]>(
      `/role-assignments?principal_id=${encodeURIComponent(current.principal_id)}&include_closed=true`);
    fresh = Array.isArray(list) ? list.find((a) => a.assignment_id === current.assignment_id) : undefined;
  } catch (error) {
    return { kind: "unchecked", error };
  }
  if (!fresh) return { kind: "unchecked", error: "The earlier assignment could not be found when the assignments were read again." };
  if (!isOpen(fresh, now())) return { kind: "already_closed" };
  try {
    const revoked = await send<Assignment>(`/role-assignments/${encodeURIComponent(current.assignment_id)}/revoke`,
      { method: "POST", json: { reason: replacedReason(nextRoleCode, reason) } });
    return { kind: "revoked", revoked };
  } catch (error) {
    return statusOf(error) === 409 ? { kind: "already_closed" } : { kind: "still_open", error };
  }
}

/* ------------------------------------------------------------------ an assignment's history */
/** The events of `assignmentId` in a GET /role-assignments/{id}/events answer, in the server's order (record_seq), or
 *  null when the answer is not a list. Only that assignment's events are kept. */
export function historyEvents(answer: unknown, assignmentId: string): AssignmentEvent[] | null {
  if (!Array.isArray(answer)) return null;
  return answer.filter((e): e is AssignmentEvent => !!e && typeof e === "object" && (e as AssignmentEvent).assignment_id === assignmentId);
}

/** What an event did to the assignment's status. ASSIGNED records a new ACTIVE assignment and REVOKED closes an ACTIVE one
 *  (backend/app/iam.py assign_role, revoke_role: nothing else is revoked). An event type this screen does not know is
 *  shown as recorded, with no status change claimed. */
export function eventChange(eventType: string): { label: string; from: string | null; to: string | null } {
  if (eventType === "ASSIGNED") return { label: "Assigned", from: null, to: "ACTIVE" };
  if (eventType === "REVOKED") return { label: "Revoked", from: "ACTIVE", to: "REVOKED" };
  return { label: eventType || "Unrecorded event type", from: null, to: null };
}

/* ------------------------------------------------------------------ account status refusals */
// The server's refusals of an account change, as it words them (backend/app/iam.py account_target, set_account_status;
// app/security.py's permission check). Its 403 answer carries the message only, not the reason code, so the message is
// matched as written; lib/teamAccess.test.mjs reads these from the backend source.
const SELF_REFUSAL = /cannot deactivate or reactivate its own account/;
const ROLE_REFUSAL = /holds ([A-Z_]+), which this actor cannot revoke, so it cannot change that account's status/;
const PERMISSION_REFUSAL = /lacks permission/;
const ALREADY = /^Account is already (ACTIVE|DEACTIVATED)\b/;

/** Clear wording for a refused account change, or null for any other failure (the page then shows lib/errors.ts errText).
 *  `label` names a role code. */
export function accountRefusal(error: unknown, label: (roleCode: string) => string = (c) => c): string | null {
  const status = statusOf(error);
  const detail = error && typeof error === "object" ? (error as { detail?: unknown }).detail : undefined;
  const text = typeof detail === "string" ? detail : "";
  if (status === 403 && SELF_REFUSAL.test(text)) {
    return "You cannot deactivate or reactivate your own account. Another security administrator has to do it.";
  }
  const role = status === 403 ? ROLE_REFUSAL.exec(text)?.[1] : undefined;
  if (role === "TENANT_OWNER") return "They are an Organisation Admin, so only the Zoiko Super Admin can change their account.";
  if (role) return `They hold ${label(role)}, which you cannot revoke, so you cannot change their account.`;
  if (status === 403 && PERMISSION_REFUSAL.test(text)) return "Only a security administrator can change an account's status.";
  const already = status === 409 ? ALREADY.exec(text)?.[1] : undefined;
  if (already) {
    return `${already === "DEACTIVATED" ? "The account was already deactivated" : "The account was already active"}, by someone else or an `
      + "earlier attempt. Its status has been read again.";
  }
  if (status === 404) return "This person is not in your organisation's directory. The directory has been read again.";
  return null;
}

/* ------------------------------------------------------------------ role assignment refusals */
// The server's refusals of an assignment or a revocation, as it words them (backend/app/iam.py assign_role, revoke_role;
// app/security.py's permission check on the registry's routes). They are written for the audit trail: role and permission
// codes, specification references and, for an overlap, the ID of the assignment overlapped. The screen says each in its
// own words, naming roles as it names them and no identifier; lib/teamAccess.test.mjs reads them from the backend source.
const ROLE_CODE = "([A-Z][A-Z0-9_]*)";
const UNKNOWN_ROLE = /^Unknown role '/;
const NOT_ASSIGNABLE = new RegExp(`^Role ${ROLE_CODE} cannot be granted through the organisation's role registry\\b`);
const NOT_REVOCABLE = new RegExp(`^Role ${ROLE_CODE} is not managed through the organisation's role registry\\b`);
const NOT_DELEGABLE = new RegExp(`^(Assigning|Revoking) ${ROLE_CODE} needs permission '([a-z_]+)' held organisation-wide\\b`);
const SELF_ASSIGNMENT = /^A principal cannot assign a role to itself\b/;
const WRONG_PRINCIPAL = new RegExp(`^Role ${ROLE_CODE} can be held only by \\[([^\\]]*)\\] principals; this principal is ([A-Z_]+)\\.`);
const WRONG_SCOPE = new RegExp(`^Role ${ROLE_CODE} can be assigned only at scope \\[([^\\]]*)\\]\\.`);
const OWN_ORGANISATION_SCOPE = /^A TENANT-scope assignment is for the caller's own organisation\b/;
const PAST_START = /^valid_from cannot be in the past\b/;
const END_NOT_AFTER_START = /^valid_to must be later than valid_from\b/;
const OVERLAP = new RegExp(`^${ROLE_CODE} is already assigned to this principal at this scope for an overlapping period\\b`);
const ALREADY_CLOSED = /^Role assignment is already ([A-Z_]+)\./;
const NOT_FOUND: Record<string, string> = {
  "principal not found": "This person is not in your organisation's directory.",
  "entity not found": "That legal entity is not one of your organisation's. Reload the page and choose the scope again.",
  "role assignment not found": "This role assignment is not one of your organisation's records.",
};
// Who holds each assigning permission (backend/app/security.py ROLE_PERMISSIONS), and the registry routes' guard
// (backend/app/routers/iam.py ROLE_ADMIN: either permission).
const HOLDER: Record<string, string> = { manage_role_assignments: "a security administrator", delegate_admin: "the Organisation Admin" };
const PRINCIPALS: Record<string, string> = { HUMAN: "people", EXTERNAL_AUDITOR: "external auditors", AGENT: "agents", SERVICE: "service accounts" };
const SCOPES: Record<string, string> = { TENANT: "for the whole organisation", LEGAL_ENTITY: "for one legal entity" };
const listed = (python: string, words: Record<string, string>) =>
  [...python.matchAll(/'([A-Z_]+)'/g)].map((m) => words[m[1]] ?? m[1]).join(" or ");

/** Clear wording for a refused assignment or revocation, or null for any other failure (the page then shows lib/errors.ts
 *  errText). Never repeats an identifier, code or specification reference from the server's text. `label` names a role
 *  code. */
export function roleChangeRefusal(error: unknown, label: (roleCode: string) => string = (c) => c): string | null {
  const status = statusOf(error);
  const detail = error && typeof error === "object" ? (error as { detail?: unknown }).detail : undefined;
  if (typeof detail !== "string" || status === undefined) return null;
  let m: RegExpExecArray | null;
  if (status === 403) {
    if ((m = NOT_ASSIGNABLE.exec(detail))) {
      return m[1] === "TENANT_OWNER" ? "An Organisation Admin is appointed by the Zoiko Super Admin, not here."
        : `${label(m[1])} cannot be assigned here: it is not granted through your organisation's role registry.`;
    }
    if ((m = NOT_REVOCABLE.exec(detail))) {
      return m[1] === "TENANT_OWNER" ? "An Organisation Admin is removed by the Zoiko Super Admin, not here."
        : `${label(m[1])} cannot be revoked here: it is not managed through your organisation's role registry.`;
    }
    if ((m = NOT_DELEGABLE.exec(detail))) {
      return `You cannot ${m[1] === "Assigning" ? "assign" : "revoke"} ${label(m[2])}. Only ${HOLDER[m[3]] ?? "an administrator whose role allows it"} `
        + "can, with that role held for the whole organisation.";
    }
    if (SELF_ASSIGNMENT.test(detail)) return "You cannot assign a role to yourself. Another administrator has to do it.";
    if (/\blacks permission\b/.test(detail)) return "Only a security administrator or the Organisation Admin can change role assignments.";
    return null;
  }
  if (status === 422) {
    if (UNKNOWN_ROLE.test(detail)) return "That role is not in the role registry. Reload the page and choose a role from the list.";
    if ((m = WRONG_PRINCIPAL.exec(detail))) {
      return `${label(m[1])} can be held only by ${listed(m[2], PRINCIPALS)}, so it cannot be assigned to this principal (${m[3]}).`;
    }
    if ((m = WRONG_SCOPE.exec(detail))) return `${label(m[1])} can be assigned only ${listed(m[2], SCOPES)}. Choose that scope.`;
    if (OWN_ORGANISATION_SCOPE.test(detail)) return "An assignment for the whole organisation is always for your own organisation.";
    if (PAST_START.test(detail)) {
      return "Valid from is in the past. An assignment cannot start before now: leave Valid from empty to start it now, or choose a later time.";
    }
    if (END_NOT_AFTER_START.test(detail)) return "Valid until must be later than when the assignment starts (Valid from, or now if that is empty).";
    return null;
  }
  if (status === 409) {
    if ((m = OVERLAP.exec(detail))) {
      return `They already hold ${label(m[1])} at this scope for an overlapping period. Choose dates that do not overlap it, or revoke it first.`;
    }
    if ((m = ALREADY_CLOSED.exec(detail))) {
      return `This assignment was already ${m[1] === "REVOKED" ? "revoked" : "closed"}, by someone else or an earlier attempt.`;
    }
    return null;
  }
  if (status === 404) return NOT_FOUND[detail] ?? null;
  return null;
}
