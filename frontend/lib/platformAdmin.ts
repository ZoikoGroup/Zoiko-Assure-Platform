/* Super Admin workspace rules (H14): how the organisation registry, an organisation's record and Users & Roles read the
   platform API's answers and their own addresses. Pure functions only (no React, no requests), so
   lib/platformAdmin.test.mjs can check them against the backend source they depend on: backend/app/routers/platform.py
   (the registry and its changes), routers/core.py (GET /actors) and security.py (who is served what).

   The Super Admin holds one permission, manage_organisations. With it the server serves the organisation registry and
   its changes (/platform/organisations…), the Zoiko staff directory (GET /actors: tenant-less accounts only), and every
   account's own session and sign-in routes. Nothing here assumes more than that. */

/* --------------------------------------------------------------------------------------------- registry filters */
/** The organisation statuses the registry knows (routers/platform.py STATUSES and StatusIn). */
export const ORG_STATUSES = ["ACTIVE", "SUSPENDED"] as const;
export type OrgStatus = (typeof ORG_STATUSES)[number];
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
export type HistoryKind = "status" | "admin" | "renamed" | "created" | "bootstrap" | "other";
const KIND_BY_ACTION: Record<string, HistoryKind> = {
  "organisation.status_changed": "status",
  "organisation.admin_appointed": "admin",
  "organisation.updated": "renamed",
  "organisation.created": "created",
  "account.bootstrap_created": "bootstrap",
};
/** The history filter's order and labels. */
export const HISTORY_KINDS: readonly HistoryKind[] = ["status", "admin", "renamed", "created", "bootstrap", "other"];
export const HISTORY_KIND_LABEL: Record<HistoryKind, string> = {
  status: "Suspensions and reactivations",
  admin: "Organisation Admin appointments",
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

/** Whether a record read again shows the change as made. */
export const statusApplied = (record: { status: string }, target: OrgStatus) => record.status === target;
export const nameApplied = (record: { legal_name: string }, name: string) => record.legal_name === name.trim();

/** The status a Suspend or Reactivate asks for: the other one. */
export const targetStatus = (current: string): OrgStatus => (current === "SUSPENDED" ? "ACTIVE" : "SUSPENDED");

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
