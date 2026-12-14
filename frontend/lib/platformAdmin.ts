/* Super Admin workspace rules (H14): how the organisation registry, an organisation's record and Users & Roles read the
   platform API's answers and their own addresses. Pure functions only (no React, no requests), so
   lib/platformAdmin.test.mjs can check them against the backend source they depend on: backend/app/routers/platform.py
   (the registry and its changes), routers/core.py (GET /actors) and security.py (who is served what).

   The Super Admin holds one permission, manage_organisations. With it the server serves the organisation registry and
   its changes (/platform/organisations…), the Zoiko staff directory (GET /actors: tenant-less accounts only), and every
   account's own session and sign-in routes. Nothing here assumes more than that. */

/* --------------------------------------------------------------------------------------------- registry filters */
/** The organisation statuses the registry knows (routers/platform.py STATUSES, the list's status filter). A
 *  self-registered organisation starts PENDING_REVIEW; the review makes it ACTIVE or REJECTED (final). */
export const ORG_STATUSES = ["PENDING_REVIEW", "ACTIVE", "SUSPENDED", "REJECTED"] as const;
export type OrgStatus = (typeof ORG_STATUSES)[number];
/** The statuses Suspend and Reactivate set (routers/platform.py StatusIn). Never PENDING_REVIEW or REJECTED. */
export const SWITCHABLE_STATUSES = ["ACTIVE", "SUSPENDED"] as const;
export type SwitchableStatus = (typeof SWITCHABLE_STATUSES)[number];
/** The review of a PENDING_REVIEW organisation (routers/platform.py ReviewIn): approve (ACTIVE) or reject (REJECTED). */
export const REVIEW_DECISIONS = ["APPROVE", "REJECT"] as const;
export type ReviewDecision = (typeof REVIEW_DECISIONS)[number];
export const reviewOutcome = (d: ReviewDecision): OrgStatus => (d === "APPROVE" ? "ACTIVE" : "REJECTED");
/** GET /platform/organisations `q` accepts 1 to 100 characters. */
export const REGISTRY_SEARCH_MAX = 100;

export type RegistryFilters = { q: string; status: OrgStatus | "" };
export const NO_REGISTRY_FILTERS: RegistryFilters = { q: "", status: "" };

type Params = { get(name: string): string | null };

const isStatus = (v: string): v is OrgStatus => (ORG_STATUSES as readonly string[]).includes(v);

/** The registry filters an address carries (`?q=&status=`). A status the API does not know, or a blank search, is left
 *  out rather than sent (the server would refuse it with HTTP 422); a longer search is cut to what the API accepts. */
export function readRegistryFilters(params: Params): RegistryFilters {
  const q = (params.get("q") ?? "").trim().slice(0, REGISTRY_SEARCH_MAX).trim();
  const status = params.get("status") ?? "";
  return { q, status: isStatus(status) ? status : "" };
}

/** The registry's own query string for `f`: only the filters applied, always in the same order (q, then status), so one
 *  view has one address. Empty when nothing is applied. */
export function registryQuery(f: RegistryFilters): string {
  const qs = new URLSearchParams();
  if (f.q) qs.set("q", f.q);
  if (f.status) qs.set("status", f.status);
  return qs.toString();
}

/** A page address's query string with `f` applied, keeping every parameter the registry filters do not own. */
export function withRegistryFilters(search: string, f: RegistryFilters): string {
  const qs = new URLSearchParams(search);
  qs.delete("q");
  qs.delete("status");
  new URLSearchParams(registryQuery(f)).forEach((v, k) => qs.set(k, v));
  return qs.toString();
}

/* ------------------------------------------------------------------------------------- administrative history */
/** What one entry of an organisation's administrative history records. The record (GET /platform/organisations/{id},
 *  routers/platform.py `_detail`) lists the organisation.* actions and account.bootstrap_created; any other action is
 *  "other" and is still shown as recorded. */
export type HistoryKind = "review" | "status" | "admin" | "renamed" | "created" | "bootstrap" | "other";
const KIND_BY_ACTION: Record<string, HistoryKind> = {
  "organisation.approved": "review",
  "organisation.rejected": "review",
  "organisation.self_registered": "created",
  "organisation.status_changed": "status",
  "organisation.admin_appointed": "admin",
  "organisation.admin_revoked": "admin",
  // An appointment to an organisation that already has an active Organisation Admin is requested by one Super Admin and
  // approved or rejected by another (security review D1).
  "organisation.admin_appointment_requested": "admin",
  "organisation.admin_appointment_approved": "admin",
  "organisation.admin_appointment_rejected": "admin",
  "organisation.updated": "renamed",
  "organisation.created": "created",
  "account.bootstrap_created": "bootstrap",
};
/** The history filter's order and labels. */
export const HISTORY_KINDS: readonly HistoryKind[] = ["review", "status", "admin", "renamed", "created", "bootstrap", "other"];
export const HISTORY_KIND_LABEL: Record<HistoryKind, string> = {
  review: "Registration reviews",
  status: "Suspensions and reactivations",
  admin: "Organisation Admin appointments and removals",
  renamed: "Name changes",
  created: "Creation",
  bootstrap: "Accounts created at start-up",
  other: "Other recorded actions",
};

export const historyKind = (action: string): HistoryKind => KIND_BY_ACTION[action] ?? "other";

/** How many entries of each kind `events` holds; kinds with none are left out, so a filter offers only what is there. */
export function historyCounts(events: readonly { action: string }[]): Map<HistoryKind, number> {
  const out = new Map<HistoryKind, number>();
  for (const e of events) out.set(historyKind(e.action), (out.get(historyKind(e.action)) ?? 0) + 1);
  return new Map(HISTORY_KINDS.filter((k) => out.has(k)).map((k) => [k, out.get(k) as number]));
}

/** The entries of one kind ("": all of them), in the order given (the record's: newest first). */
export function filterHistory<T extends { action: string }>(events: readonly T[], kind: HistoryKind | ""): T[] {
  return kind ? events.filter((e) => historyKind(e.action) === kind) : [...events];
}

/* --------------------------------------------------------------------------------------------------- actor names */
/** Display names for Zoiko staff account IDs, from GET /actors. The Super Admin is served tenant-less accounts only, so
 *  that is all this keeps: a row naming an organisation, or without an ID or a name, is skipped, never guessed at. */
export function staffNames(rows: unknown): Map<string, string> {
  const out = new Map<string, string>();
  if (!Array.isArray(rows)) return out;
  for (const r of rows) {
    if (!r || typeof r !== "object") continue;
    const { actor_id, display_name, tenant_id } = r as Record<string, unknown>;
    if (typeof actor_id === "string" && actor_id && typeof display_name === "string" && display_name.trim() && tenant_id == null) {
      out.set(actor_id, display_name.trim());
    }
  }
  return out;
}

/** Whether any history entry names an actor, so the staff directory is worth reading for names. */
export const namesActors = (events: readonly { actor_id: string | null }[]) => events.some((e) => !!e.actor_id);

/* ------------------------------------------------------------------------------------------ changes and outcomes */
/** How a failed registry change (rename, suspend, reactivate) ended, which decides what the dialog does next:
 *  - "unknown": no answer arrived (status 0, or the request itself failed) or the server failed (HTTP 5xx), possibly
 *    after it had saved. The record is read again to see.
 *  - "stale": HTTP 409. For a status change the server answers this when the organisation already has the status asked
 *    for, so the page was showing an older state; the record is read again.
 *  - "refused": any other answer (403, 404, 422 …): the server refused it and nothing was changed. */
export type ChangeOutcome = "unknown" | "stale" | "refused";
export function changeOutcome(e: unknown): ChangeOutcome {
  if (e instanceof TypeError) return "unknown";
  const status = e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
  if (typeof status !== "number") return "refused";
  if (status === 0 || status >= 500) return "unknown";
  return status === 409 ? "stale" : "refused";
}

/** Whether an organisation's record still lists `actorId` among its Organisation Admins (SA5 BE-01: a removal is made
 *  once it no longer does). */
export const holdsAdmin = (record: { admins: readonly { actor_id: string }[] }, actorId: string) => record.admins.some((a) => a.actor_id === actorId);

/** Whether removing `actorId` would leave an ACTIVE organisation without an active Organisation Admin, which the server
 *  refuses (routers/platform.py `_keep_an_admin`: 409; appoint the replacement first). An admin whose account status is
 *  not given counts as active, so the server stays the judge whenever the record is silent. */
export function lastActiveAdmin(org: { status: string; admins: readonly { actor_id: string; status?: string }[] }, actorId: string): boolean {
  return org.status === "ACTIVE" && !org.admins.some((a) => a.actor_id !== actorId && (a.status ?? "ACTIVE") === "ACTIVE");
}

/** Whether a record read again shows the change as made. */
export const statusApplied = (record: { status: string }, target: OrgStatus) => record.status === target;
/** Whether a record read again shows the review decided as asked. */
export const reviewApplied = (record: { status: string }, decision: ReviewDecision) => record.status === reviewOutcome(decision);
export const nameApplied = (record: { legal_name: string }, name: string) => record.legal_name === name.trim();

/** The status a Suspend or Reactivate asks for: the other one. */
export const targetStatus = (current: string): SwitchableStatus => (current === "SUSPENDED" ? "ACTIVE" : "SUSPENDED");

/** Whether the organisation has no active Organisation Admin: none listed, or none whose account is ACTIVE. The server
 *  refuses to reactivate such an organisation (routers/platform.py set_status, ZA-BE02-ZA1: 409, nothing written); an
 *  admin can be appointed, or a listed admin's account reactivated, first. A status not given counts as active, as in
 *  lastActiveAdmin, so the server stays the judge whenever the record is silent. */
export const noActiveAdmin = (org: { admins: readonly { status?: string }[] }) => !org.admins.some((a) => (a.status ?? "ACTIVE") === "ACTIVE");

/* ---------------------------------------------------------------------------------- account status (SA5 BE-02) */
/** The statuses an account has (org_actor.status: migration 0015's CHECK; app/iam.py ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED).
 *  A DEACTIVATED account is refused at sign-in and on every request, and its sessions were ended when it was deactivated. */
export const ACCOUNT_STATUSES = ["ACTIVE", "DEACTIVATED"] as const;
export type AccountStatus = (typeof ACCOUNT_STATUSES)[number];

/** An account's status as the API gave it, or null when it is missing or a code this screen does not know: such an
 *  account is shown as recorded and is never offered a change. */
export const accountStatus = (v: unknown): AccountStatus | null =>
  (ACCOUNT_STATUSES as readonly unknown[]).includes(v) ? (v as AccountStatus) : null;

/** The status a Deactivate or Reactivate asks for: the other one. */
export const accountTarget = (current: AccountStatus): AccountStatus => (current === "ACTIVE" ? "DEACTIVATED" : "ACTIVE");

/** Where that change is sent (routers/platform.py: POST /platform/principals/{id}/deactivate or /reactivate, {reason}).
 *  One route for an Organisation Admin and a Zoiko staff account; the server tells them apart. */
export const accountChangePath = (actorId: string, target: AccountStatus) =>
  `/platform/principals/${encodeURIComponent(actorId)}/${target === "DEACTIVATED" ? "deactivate" : "reactivate"}`;

/** The principal types that sign in (app/auth.py INTERACTIVE_TYPES). Only their staff accounts can be deactivated or
 *  reactivated: the server answers 404 for a service or agent principal, as for an unknown ID. */
export const SIGN_IN_TYPES = ["HUMAN", "EXTERNAL_AUDITOR"] as const;

/** Whether the Super Admin can change this Zoiko staff account's status from Users & Roles: a staff account (no
 *  organisation) of a type that signs in, with a status this screen knows, and not the Super Admin's own (the server
 *  refuses that with 403 SELF_DEACTIVATION, so the caller always stays an active Super Admin). */
export function staffAccountChangeable(row: { actor_id: string; actor_type: string; tenant_id: string | null; status?: unknown },
  ownId: string | null | undefined): boolean {
  return row.tenant_id == null && (SIGN_IN_TYPES as readonly string[]).includes(row.actor_type) && accountStatus(row.status) !== null
    && row.actor_id !== ownId;
}

/** Whether an organisation's record, read again, lists the Organisation Admin with an account in `target` status. */
export const adminAccountApplied = (record: { admins: readonly { actor_id: string; status?: string }[] }, actorId: string, target: AccountStatus) =>
  record.admins.some((a) => a.actor_id === actorId && a.status === target);

/** The status the staff directory (GET /actors), read again, gives the account; null when it does not list it. */
export function staffAccountStatus(rows: unknown, actorId: string): AccountStatus | null {
  if (!Array.isArray(rows)) return null;
  for (const r of rows) {
    if (r && typeof r === "object" && (r as Record<string, unknown>).actor_id === actorId) return accountStatus((r as Record<string, unknown>).status);
  }
  return null;
}

/* ------------------------------------------------------------------------------------------------ Users & Roles */
export const USERS_TABS = ["access", "staff", "admins", "roles"] as const;
export type UsersTab = (typeof USERS_TABS)[number];
/** The Users & Roles tab an address names (`?tab=`); anything else opens Your Access. */
export const readUsersTab = (v: string | null): UsersTab => ((USERS_TABS as readonly string[]).includes(v ?? "") ? (v as UsersTab) : "access");

/** Whether an organisation matches the Organisation Admins search: its name or ID, or one of its admins' names or
 *  email addresses, contains the text (case-insensitive). Blank text matches everything. */
export function matchesAdminSearch(
  org: { legal_name: string; tenant_id: string; admins: readonly { display_name: string; email: string | null }[] }, text: string,
): boolean {
  const t = text.trim().toLocaleLowerCase();
  if (!t) return true;
  const has = (v: string | null | undefined) => !!v && v.toLocaleLowerCase().includes(t);
  return has(org.legal_name) || has(org.tenant_id) || org.admins.some((a) => has(a.display_name) || has(a.email));
}

/* --------------------------------------------------------------------------- the shared registry snapshot (SA4) */
/** The organisations a Tenants & Entities view shows for `f`, filtered in the browser on the registry snapshot exactly as
 *  GET /platform/organisations filters on the server (routers/platform.py list_organisations): `status` equal, `q` a
 *  case-insensitive substring of the legal name once trimmed. The registry's own order (by creation) is kept. SA4 · FE-04:
 *  a filtered view no longer makes a second registry read. */
export function filterRegistry<T extends { legal_name: string; status: string }>(orgs: readonly T[], f: RegistryFilters): T[] {
  const q = f.q.trim().toLowerCase();
  return orgs.filter((o) => (!f.status || o.status === f.status) && (!q || o.legal_name.toLowerCase().includes(q)));
}

/** What a record carries that a registry row does not: its administrative history and appointment requests, and what a
 *  change says about itself (the enrolment link sent, the appointment requested). A one-time password is listed too,
 *  although the server no longer sends one (security review D1), so none could ever enter the shared snapshot. */
type RecordOnly = "admin_events" | "admin_appointments" | "admin_enrolment" | "appointment" | "initial_admin_password";

/** A registry row from an organisation's record as a change returns it (routers/platform.py `_detail`): everything but
 *  what only the record carries (RecordOnly), which never enters the shared snapshot. */
export function registryRow<T extends object>(record: T): Omit<T, RecordOnly> {
  const {
    admin_events: _history, admin_appointments: _requests, admin_enrolment: _link, appointment: _requested,
    initial_admin_password: _password, ...row
  } = record as T & Partial<Record<RecordOnly, unknown>>;
  return row as Omit<T, RecordOnly>;
}

/** The registry with `row` in it: the organisation's row replaced where it is, or a new one placed in the registry's
 *  order (routers/platform.py orders the registry by creation time). */
export function upsertRegistry<T extends { tenant_id: string; created_at: string }>(orgs: readonly T[], row: T): T[] {
  const at = orgs.findIndex((o) => o.tenant_id === row.tenant_id);
  if (at >= 0) return orgs.map((o, i) => (i === at ? row : o));
  const before = orgs.findIndex((o) => o.created_at > row.created_at);
  return before < 0 ? [...orgs, row] : [...orgs.slice(0, before), row, ...orgs.slice(before)];
}

/** The Super Admin header's "Search organisations for …" (SA4 · FE-10): the name search as the registry accepts it
 *  (trimmed and cut, readRegistryFilters) and where it goes, Tenants & Entities with that search applied. The header
 *  reads nothing itself: the registry screen applies the search. Null when there is nothing to search. */
export function organisationSearch(text: string): { q: string; href: string } | null {
  const { q } = readRegistryFilters({ get: (name) => (name === "q" ? text : null) });
  return q ? { q, href: `/organisations?${registryQuery({ q, status: "" })}` } : null;
}
