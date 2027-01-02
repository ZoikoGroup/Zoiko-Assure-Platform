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
 *  routers/platform.py `_detail`) lists the organisation.* actions, account.bootstrap_created and, when a platform
 *  principal took them, the SA5 actions it shares with the organisation's own security administration
 *  (SHARED_ADMIN_ACTIONS: an Organisation Admin's account deactivated or reactivated, a TENANT_OWNER role revoked); any
 *  other action is "other" and is still shown as recorded. */
export type HistoryKind = "review" | "status" | "admin" | "account" | "renamed" | "created" | "bootstrap" | "other";
const KIND_BY_ACTION: Record<string, HistoryKind> = {
  "organisation.approved": "review",
  "organisation.rejected": "review",
  "organisation.self_registered": "created",
  "organisation.status_changed": "status",
  "organisation.admin_appointed": "admin",
  "organisation.admin_revoked": "admin",
  // A removal's own role record (SA5 BE-01); normally folded into its organisation.admin_revoked entry (foldRevocations).
  "role.revoked": "admin",
  // An appointment to an organisation that already has an active Organisation Admin is requested by one Super Admin and
  // approved or rejected by another (security review D1).
  "organisation.admin_appointment_requested": "admin",
  "organisation.admin_appointment_approved": "admin",
  "organisation.admin_appointment_rejected": "admin",
  // An Organisation Admin's account status (SA5 BE-02): the role is kept; the person cannot sign in while deactivated.
  "account.deactivated": "account",
  "account.reactivated": "account",
  "organisation.updated": "renamed",
  "organisation.created": "created",
  "account.bootstrap_created": "bootstrap",
};
/** The history filter's order and labels. */
export const HISTORY_KINDS: readonly HistoryKind[] = ["review", "status", "admin", "account", "renamed", "created", "bootstrap", "other"];
export const HISTORY_KIND_LABEL: Record<HistoryKind, string> = {
  review: "Registration reviews",
  status: "Suspensions and reactivations",
  admin: "Organisation Admin appointments and removals",
  account: "Organisation Admin account deactivations and reactivations",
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

/** The role a removal ends (backend/app/accounts.py ORG_ADMIN_ROLE, which routers/platform.py uses). */
const ORG_ADMIN_ROLE = "TENANT_OWNER";
/** The reason the Super Admin gave for a removal, from its organisation.admin_revoked record (routers/platform.py
 *  revoke_org_admin: "{reason} ({n} session(s) revoked); session {id}"), or null when the record is not in that form. */
function removalReason(reason: string | null): string | null {
  const m = reason?.match(/^([\s\S]+) \(\d+ session\(s\) revoked\); session [\s\S]*$/);
  return m ? m[1] : null;
}

/** One removal of an Organisation Admin is recorded twice over (SA5 BE-01, routers/platform.py revoke_org_admin): a
 *  role.revoked record for each TENANT_OWNER assignment it closes (app/iam.py close_assignment), then one
 *  organisation.admin_revoked record, by the same actor in one transaction, so its records are consecutive. The record
 *  lists both, which would show the one removal twice. This keeps the organisation.admin_revoked entry and carries its
 *  role.revoked records on it (`revocations`, oldest first), so the removal is one entry and every record is still
 *  shown. A role.revoked record is carried only when it plainly belongs to that removal: it comes right before it in
 *  the record (only other such records between), by the same actor, revoking TENANT_OWNER for the reason the removal
 *  gives. Any other record stays an entry of its own, so nothing is lost when the records are not in that form.
 *  `events` are in the record's order (newest first); so is the answer. */
export function foldRevocations<T extends { action: string; actor_id: string | null; reason: string | null }>(
  events: readonly T[],
): (T & { revocations?: T[] })[] {
  const out: (T & { revocations?: T[] })[] = [];
  for (let i = 0; i < events.length; i++) {
    const e = events[i];
    const why = e.action === "organisation.admin_revoked" && e.actor_id ? removalReason(e.reason) : null;
    if (why === null) { out.push(e); continue; }
    const revocations: T[] = [];
    while (i + 1 < events.length) {
      const r = events[i + 1];
      if (r.action !== "role.revoked" || r.actor_id !== e.actor_id || !r.reason?.startsWith(`${ORG_ADMIN_ROLE} for `)
        || !r.reason.endsWith(`; ${why}`)) break;
      revocations.unshift(r);
      i++;
    }
    out.push(revocations.length ? { ...e, revocations } : e);
  }
  return out;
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
/** The server's answer when it cannot send email (backend/app/registration.py `_require_mail`: HTTP 503 with this
 *  code). Creating an organisation, appointing an Organisation Admin and approving an appointment each email someone,
 *  so each checks this before it writes anything: a definite refusal, never an outcome in doubt. */
export const EMAIL_UNAVAILABLE = "EMAIL_UNAVAILABLE";
/** The server's refusal of an email another account already uses (routers/platform.py EMAIL_TAKEN: HTTP 409, before
 *  anything is written). */
export const EMAIL_TAKEN = "An account with this email already exists";

type ErrorParts = { status?: unknown; detail?: unknown };
const errorParts = (e: unknown): ErrorParts => (e && typeof e === "object" ? e as ErrorParts : {});

export function isEmailUnavailable(e: unknown): boolean {
  const { status, detail } = errorParts(e);
  return status === 503 && !!detail && typeof detail === "object" && (detail as { error?: unknown }).error === EMAIL_UNAVAILABLE;
}
export function isEmailTaken(e: unknown): boolean {
  const { status, detail } = errorParts(e);
  return status === 409 && typeof detail === "string" && detail.trim() === EMAIL_TAKEN;
}

/** The text for an EMAIL_UNAVAILABLE refusal: the server's own message, and that nothing was saved; null for any other
 *  error. */
export function emailUnavailableText(e: unknown): string | null {
  if (!isEmailUnavailable(e)) return null;
  const message = (errorParts(e).detail as { message?: unknown }).message;
  const said = typeof message === "string" && message.trim() ? message.trim() : "Email can't be sent right now, so this step isn't available. Try again later.";
  return `${said} Nothing was saved.`;
}

/** How a failed registry change (rename, suspend, reactivate, a review or an appointment decision) ended, which decides
 *  what the dialog does next:
 *  - "unknown": no answer arrived (status 0, or the request itself failed) or the server failed (HTTP 5xx), possibly
 *    after it had saved. The record is read again to see.
 *  - "stale": HTTP 409. For a status change the server answers this when the organisation already has the status asked
 *    for, so the page was showing an older state; the record is read again.
 *  - "refused": any other answer (403, 404, 422 …): the server refused it and nothing was changed. So are the server's
 *    EMAIL_UNAVAILABLE (a 503) and EMAIL_TAKEN (a 409) answers, both given before anything is written: neither says the
 *    record moved on, so neither is read again. (The key refusals of lib/registryRetry.ts are told apart by the dialog.) */
export type ChangeOutcome = "unknown" | "stale" | "refused";
export function changeOutcome(e: unknown): ChangeOutcome {
  if (e instanceof TypeError) return "unknown";
  const status = e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
  if (typeof status !== "number") return "refused";
  if (isEmailUnavailable(e) || isEmailTaken(e)) return "refused";
  if (status === 0 || status >= 500) return "unknown";
  return status === 409 ? "stale" : "refused";
}

/** What an answer says about the enrolment link it emailed an appointee (`admin_enrolment`: routers/platform.py, from
 *  app/registration.py send_admin_enrolment, which gives where the link went and when it expires, never the link): the
 *  recipient and the expiry, either of which may be missing; null when the answer carries no sent link to describe. */
export function sentEnrolment(v: unknown): { email: string | null; expiresAt: string | null } | null {
  if (!v || typeof v !== "object") return null;
  const { status, email, expires_at } = v as { status?: unknown; email?: unknown; expires_at?: unknown };
  if (status !== "LINK_SENT") return null;
  const text = (x: unknown) => (typeof x === "string" && x.trim() ? x.trim() : null);
  const sent = { email: text(email), expiresAt: text(expires_at) };
  return sent.email || sent.expiresAt ? sent : null;
}

/** The success message of an approved appointment request (security review D1): the enrolment link's recipient and
 *  expiry, as far as the approval's answer gives them (sentEnrolment). Without them (the approval confirmed only by
 *  reading the record again after its answer was lost, or an answer that omits them) it says only that the link was
 *  emailed. `when` formats the expiry. */
export function approvedAppointmentText(who: string, organisation: string, enrolment: unknown, when: (iso: string) => string): string {
  const told = "The organisation's active Organisation Admins were told.";
  const sent = sentEnrolment(enrolment);
  if (!sent) return `${who} is now an Organisation Admin of ${organisation} and was emailed a single-use link to choose their own password. ${told}`;
  return `${who} is now an Organisation Admin of ${organisation}. Enrolment link ${sent.email ? `sent to ${sent.email}` : "emailed to them"}`
    + `${sent.expiresAt ? `; it expires ${when(sent.expiresAt)}` : ""}. They choose their own password through it; no password is shown to you`
    + ` or anyone else. If the link expires unused, they can use “Forgot password” on the sign-in page. ${told}`;
}

/* ------------------------------------------------------ a change checked by reading the record again (SA5 T4) */
/** Why a change's dialog cannot say the change was made, when the record read again shows something more specific
 *  than "not shown": its actual state, or that its outcome cannot be established from it. */
export type NotShown = { title: string; text: string };

/** What the record read again after an answer that may hide a change (none arrived, a server fault: "unknown"; or a
 *  409: "stale") means for the dialog. Only a record that shows the change (`applied`) closes it as made; anything else
 *  keeps it open with the reason, which `say.otherwise` may make specific. The change is never taken as made because
 *  the request was sent. */
export function recheckOutcome<R>(record: R, cause: "unknown" | "stale", applied: (r: R) => boolean,
  say: { saved: (r: R) => string; already: (r: R) => string; otherwise?: (r: R) => NotShown | null }):
  { done: string } | { problem: "unconfirmed" | "stale"; explained: NotShown | null } {
  if (applied(record)) {
    return { done: cause === "stale" ? say.already(record)
      : `The connection failed before the server answered, but the record read again shows the change was saved. ${say.saved(record)}` };
  }
  return { problem: cause === "stale" ? "stale" : "unconfirmed", explained: say.otherwise?.(record) ?? null };
}

/* ---------------------------------------------------- an appointment request's decision (security review D1) */
export type AppointmentDecision = "APPROVE" | "REJECT";
type AppointmentsRecord = { admin_appointments?: readonly unknown[] | null } | null | undefined;

/** What an organisation's record shows of one appointment request (routers/platform.py `_appointment_view`: PENDING,
 *  APPROVED, REJECTED, or EXPIRED once still pending past its window), for a decision sent about it:
 *  - "decided": the decision asked for (APPROVED for an approval, REJECTED for a rejection);
 *  - "pending": still PENDING, so the decision was not recorded;
 *  - "other": it ended another way (decided the other way, EXPIRED, or a status this page does not know), given as is;
 *  - "unknown": the record does not list it readably. The record lists an organisation's 20 most recent requests only,
 *    so an older one is absent, and then nothing about its outcome can be concluded. */
export type AppointmentOutcome = { kind: "decided" | "pending" | "unknown" } | { kind: "other"; status: string };
export function appointmentOutcome(record: AppointmentsRecord, appointmentId: string, decision: AppointmentDecision): AppointmentOutcome {
  const list = record && Array.isArray(record.admin_appointments) ? record.admin_appointments : [];
  const found = list.find((a) => !!a && typeof a === "object" && (a as { appointment_id?: unknown }).appointment_id === appointmentId);
  const status = found ? (found as { status?: unknown }).status : undefined;
  if (typeof status !== "string" || !status.trim()) return { kind: "unknown" };
  if (status === (decision === "APPROVE" ? "APPROVED" : "REJECTED")) return { kind: "decided" };
  if (status === "PENDING") return { kind: "pending" };
  return { kind: "other", status: status.trim() };
}

/** The ending states the record can show, as words (`_appointment_view`). */
const APPOINTMENT_ENDED: Record<string, string> = { APPROVED: "was approved", REJECTED: "was rejected", EXPIRED: "expired before it was decided" };

/** What to say when the record read again does not show the decision (appointmentOutcome): the request's actual state,
 *  or that its outcome could not be confirmed. null while it is still pending: the dialog's usual "not confirmed"
 *  applies, and sending again is safe (the server refuses a request already decided). */
export function appointmentNotDecidedText(outcome: AppointmentOutcome, decision: AppointmentDecision, who: string): NotShown | null {
  const verb = decision === "APPROVE" ? "approved" : "rejected";
  const yours = decision === "APPROVE" ? "your approval" : "your rejection";
  if (outcome.kind === "other") {
    const ended = APPOINTMENT_ENDED[outcome.status] ?? `is recorded as ${outcome.status}`;
    // Only the states the server defines say who was appointed: an approved request created the account, a rejected or
    // expired one none. A status this page does not know says nothing about it.
    const appointed = outcome.status === "APPROVED" ? ` ${who} was appointed.`
      : outcome.status === "REJECTED" || outcome.status === "EXPIRED" ? " Nobody was appointed through it." : "";
    return {
      title: `Not ${verb}: the request ${ended}`,
      text: `The organisation's record, read again just now, shows that the request to appoint ${who} ${ended}, so ${yours} was not `
        + `recorded.${appointed} The page behind this dialog shows the current record; nothing more was changed.`,
    };
  }
  if (outcome.kind === "unknown") {
    return {
      title: "The outcome could not be confirmed",
      text: `The organisation's record, read again just now, does not list the request to appoint ${who} (it lists the 20 most recent `
        + `requests), so whether it was ${verb} is not known. Check this record's Organisation Admins and administrative history before `
        + "doing anything else.",
    };
  }
  return null;
}

/** An appointment decision sent from the organisation's record (DecideAppointment): what confirms it, and what the
 *  dialog says, for the shared change hook. Success is said only when the server's answer, or the record read again,
 *  shows this very decision; `enrolment()` is what this attempt's own answer said about the enrolment link (nothing
 *  when no answer arrived, so the link's recipient and expiry are then not given). */
export function appointmentDecision(o: { appointmentId: string; decision: AppointmentDecision; who: string; organisation: string;
  enrolment: () => unknown; when: (iso: string) => string }) {
  const approving = o.decision === "APPROVE";
  const outcome = (r: AppointmentsRecord) => appointmentOutcome(r, o.appointmentId, o.decision);
  return {
    applied: (r: AppointmentsRecord) => outcome(r).kind === "decided",
    saved: () => (approving
      ? approvedAppointmentText(o.who, o.organisation, o.enrolment(), o.when)
      : `The appointment of ${o.who} was rejected; no account was created. The organisation's active Organisation Admins were told.`),
    already: () => (approving
      ? `${o.who} had already been appointed: an earlier attempt or another Super Admin approved the request. The page now shows the current record; nothing more was changed.`
      : `The appointment of ${o.who} had already been rejected: an earlier attempt or another Super Admin decided it. The page now shows the current record; nothing more was changed.`),
    otherwise: (r: AppointmentsRecord) => appointmentNotDecidedText(outcome(r), o.decision, o.who),
  };
}

/* ------------------------------------------- appointment requests awaiting a decision (security review D1, T7) */
/** An appointment request's state as the organisation's record shows it, judged at `now` (ms since the epoch): the
 *  status the server gave, except that a PENDING request whose decision window has closed is EXPIRED. That is the
 *  server's own rule (routers/platform.py `_appointment_view`: PENDING and expires_at <= now), which it applies when the
 *  record is read, so a page left open past the window does not keep showing as pending a request the server would
 *  refuse to decide (APPOINTMENT_EXPIRED). An expiry that cannot be read leaves the given status as it is, and a missing or
 *  blank status is null: no state is inferred from a missing field. */
export function appointmentState(a: { status?: unknown; expires_at?: unknown }, now: number): string | null {
  const status = typeof a.status === "string" ? a.status.trim() : "";
  if (!status) return null;
  if (status === "PENDING") {
    const ends = typeof a.expires_at === "string" ? Date.parse(a.expires_at) : NaN;
    if (Number.isFinite(ends) && ends <= now) return "EXPIRED";
  }
  return status;
}

type PendingLike = { appointment_id: string; requested_by: string; status?: unknown; expires_at?: unknown };
/** The appointment requests an organisation's record lists that still await a decision at `now` (appointmentState
 *  PENDING), split by who can decide them: `toDecide`, requested by another Super Admin, which `me` can approve or reject;
 *  `yours`, requested by `me`, which only another Super Admin can decide (the server refuses SELF_APPROVAL_FORBIDDEN).
 *  Approved, rejected and expired requests, and any whose status is missing or not one the server defines, are never
 *  pending; each request is counted once, however often the list repeats it. The record lists an organisation's 20 most
 *  recent requests (routers/platform.py `_detail`). The registry screens read the pending ones from the registry rows
 *  instead (`pending_appointments`, SA-04: registryAppointments below). */
export function pendingAppointments<T extends PendingLike>(list: readonly T[] | null | undefined, me: string | null | undefined,
  now: number): { toDecide: T[]; yours: T[] } {
  const out = { toDecide: [] as T[], yours: [] as T[] };
  if (!Array.isArray(list)) return out;
  const seen = new Set<string>();
  for (const a of list as readonly unknown[]) {
    if (!a || typeof a !== "object") continue;
    const r = a as T;
    if (typeof r.appointment_id !== "string" || !r.appointment_id || seen.has(r.appointment_id)) continue;
    seen.add(r.appointment_id);
    if (appointmentState(r, now) !== "PENDING") continue;
    (me && r.requested_by === me ? out.yours : out.toDecide).push(r);
  }
  return out;
}

/** When the first of these requests' decision windows still open at `now` closes (ms since the epoch), or null if none is
 *  open: the record re-reads its clock then, so no request is shown as pending past its window. */
export function nextAppointmentExpiry(list: readonly { status?: unknown; expires_at?: unknown }[] | null | undefined, now: number): number | null {
  if (!Array.isArray(list)) return null;
  let next: number | null = null;
  for (const a of list as readonly unknown[]) {
    if (!a || typeof a !== "object") continue;
    const r = a as { status?: unknown; expires_at?: unknown };
    if (appointmentState(r, now) !== "PENDING" || typeof r.expires_at !== "string") continue;
    const ends = Date.parse(r.expires_at);
    if (Number.isFinite(ends) && (next === null || ends < next)) next = ends;
  }
  return next;
}

/* --------------------------------------------- appointment requests across the registry (SA-04 option A, T11) */
/** One appointment request still awaiting a second Super Admin's decision, as every registry row and every organisation
 *  record carries it since SA-04 (`pending_appointments`: routers/platform.py PENDING_APPOINTMENT_FIELDS, with the names
 *  and formats of the record's `admin_appointments`, instants in UTC ending "Z"). The server lists only PENDING requests
 *  whose decision window was still open when it answered, soonest expiry first; [] for an organisation with none, and
 *  for a REJECTED one (pre-push audit M4: approving its requests is refused). A server from before SA-04 sends no such
 *  field. */
export type PendingAppointment = {
  appointment_id: string; display_name: string; email: string; status: string; requested_by: string; requested_at: string;
  expires_at: string;
};

/** A pending request with the organisation whose row lists it. `request` is the very object the row holds (never a copy,
 *  never changed); the rest is read from it safely for the screens: when its decision window closes (`expiresAt`, ms
 *  since the epoch), the appointee's name ("" when not given) and email (null when not given), and when it was requested
 *  (null when missing or unreadable). */
export type OrganisationAppointment<O> = {
  org: O; request: PendingAppointment; expiresAt: number; name: string; email: string | null; requestedAt: string | null;
};

export type RegistryAppointments<O> = {
  /** Requested by another Super Admin: `me` can approve or reject them, on the organisation's record. */
  toDecide: OrganisationAppointment<O>[];
  /** Requested by `me`: only another Super Admin can decide them (the server refuses SELF_APPROVAL_FORBIDDEN). */
  yours: OrganisationAppointment<O>[];
  /** Organisations whose row carries the list ([] included: none pending), and those whose row does not (a server from
   *  before SA-04, or a value that is not a list): the latter's requests are not known, and never taken as none. */
  monitored: number;
  unmonitored: number;
  /** Entries that cannot be read as a request (no appointment or requester ID, no readable expiry, or a status the
   *  server does not define): never listed, and counted so a screen can say so. */
  unreadable: number;
  /** When the first listed request's decision window closes (ms since the epoch), whoever asked; null when none is
   *  listed. The screens judge the requests again then (no request is made). */
  nextExpiry: number | null;
};

/** The ending states an appointment request can have (`_appointment_view`). The registry lists none of them, but one
 *  listed is simply not pending, never unreadable. */
const ENDED_APPOINTMENT: readonly unknown[] = ["APPROVED", "REJECTED", "EXPIRED"];

/** An instant as the API writes one (ISO 8601 with "Z", or an explicit offset), in ms since the epoch; NaN for anything
 *  else. A date-time without an offset is not read at all: JavaScript would take it as the browser's own local time,
 *  which says nothing about when the server's window closes. */
const ISO_INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/;
export const apiInstant = (v: unknown): number => (typeof v === "string" && ISO_INSTANT.test(v) ? Date.parse(v) : NaN);
const byWindow = (a: OrganisationAppointment<unknown>, b: OrganisationAppointment<unknown>) => a.expiresAt - b.expiresAt
  || (a.request.appointment_id < b.request.appointment_id ? -1 : a.request.appointment_id > b.request.appointment_id ? 1 : 0);

/** The Organisation Admin appointment requests the registry rows carry (`pending_appointments`), judged at `now` (ms since
 *  the epoch) for the signed-in Super Admin `me`, by account ID (never a name or an address). A request is listed only
 *  while its decision window is open: its expires_at, read as an instant (apiInstant), is after `now`, so one whose
 *  window has closed since the registry was read drops out here, without a request, as the server would leave it out;
 *  one whose expiry cannot be read is never listed. The 72-hour window itself is the server's: nothing here sets or
 *  extends it. Each organisation is taken once, from its first row (as the registry figures and the queue take it), and
 *  each request once, however often the rows repeat it (its first listing decides). Without a known `me`, whose request
 *  each one is cannot be told, so none is listed. A REJECTED organisation's requests are never listed (pre-push audit
 *  M4): its rejection is final and the server refuses to approve them (REJECTED_FINAL), so they ask nothing of anyone;
 *  the server lists none for it, and a row that still carries some is read as monitored with none to decide. Both lists
 *  are in the server's order: soonest expiry first, then by appointment ID. The rows are only read, never changed. */
export function registryAppointments<O extends { tenant_id: string; status?: unknown; pending_appointments?: unknown }>(
  rows: readonly O[] | null | undefined, me: string | null | undefined, now: number): RegistryAppointments<O> {
  const out: RegistryAppointments<O> = { toDecide: [], yours: [], monitored: 0, unmonitored: 0, unreadable: 0, nextExpiry: null };
  if (!Array.isArray(rows)) return out;
  const orgs = new Set<string>();
  const seen = new Set<string>();
  const open: OrganisationAppointment<O>[] = [];
  for (const row of rows as readonly unknown[]) {
    if (!row || typeof row !== "object") continue;
    const org = row as O;
    if (typeof org.tenant_id !== "string" || !org.tenant_id || orgs.has(org.tenant_id)) continue;
    orgs.add(org.tenant_id);
    const list = org.pending_appointments;
    if (!Array.isArray(list)) { out.unmonitored++; continue; }
    out.monitored++;
    if (org.status === "REJECTED") continue;  // final: nothing it lists can be approved, so nothing is asked of anyone
    for (const entry of list as readonly unknown[]) {
      const r = (entry && typeof entry === "object" ? entry : {}) as Partial<Record<keyof PendingAppointment, unknown>>;
      const id = r.appointment_id;
      const ends = apiInstant(r.expires_at);
      const known = r.status === "PENDING" || ENDED_APPOINTMENT.includes(r.status);
      if (typeof id !== "string" || !id || typeof r.requested_by !== "string" || !r.requested_by || !Number.isFinite(ends) || !known
        || (r.display_name != null && typeof r.display_name !== "string") || (r.email != null && typeof r.email !== "string")) {
        out.unreadable++;
        continue;
      }
      if (seen.has(id)) continue;
      seen.add(id);
      if (r.status !== "PENDING" || ends <= now) continue;  // decided, or its decision window has closed
      const requested = typeof r.requested_at === "string" && Number.isFinite(apiInstant(r.requested_at)) ? r.requested_at : null;
      open.push({ org, request: entry as PendingAppointment, expiresAt: ends, name: typeof r.display_name === "string" ? r.display_name.trim() : "",
        email: typeof r.email === "string" && r.email.trim() ? r.email.trim() : null, requestedAt: requested });
    }
  }
  open.sort(byWindow);
  out.nextExpiry = open.length ? open[0].expiresAt : null;
  if (!me) return out;
  for (const a of open) (a.request.requested_by === me ? out.yours : out.toDecide).push(a);
  return out;
}

/** When the first appointment request the registry rows list still open at `now` closes (ms since the epoch), or null:
 *  the registry screens read their clock again then, so no request is shown as pending past its window. */
export const nextRegistryAppointmentExpiry = (rows: readonly { tenant_id: string; pending_appointments?: unknown }[] | null | undefined,
  now: number): number | null => registryAppointments(rows, null, now).nextExpiry;

/** Whether the registry rows say which appointment requests await a decision: "all" (every organisation's row carries the
 *  list; an empty registry too, as it can hold no request), "none" (no row carries it: a server from before SA-04) or
 *  "some". Where they do not, the requests are not known, never taken as none. */
export type AppointmentMonitoring = "all" | "some" | "none";
export const appointmentMonitoring = (a: { monitored: number; unmonitored: number }): AppointmentMonitoring =>
  (a.unmonitored === 0 ? "all" : a.monitored === 0 ? "none" : "some");

/** How many of the listed requests each organisation has, by organisation ID: those `me` can decide and those `me` made.
 *  An organisation with none listed is absent. */
export function appointmentsByOrganisation(a: RegistryAppointments<{ tenant_id: string }>): Map<string, { toDecide: number; yours: number }> {
  const out = new Map<string, { toDecide: number; yours: number }>();
  const add = (x: OrganisationAppointment<{ tenant_id: string }>, k: "toDecide" | "yours") => {
    const c = out.get(x.org.tenant_id) ?? { toDecide: 0, yours: 0 };
    c[k]++;
    out.set(x.org.tenant_id, c);
  };
  for (const x of a.toDecide) add(x, "toDecide");
  for (const x of a.yours) add(x, "yours");
  return out;
}

/** The Appointment requests section of an organisation's record (app/organisations/[id]/page.tsx, `#appointments`), where
 *  every request is approved or rejected. The ID is encoded once, as recordReadPath expects of the address it reads. */
export const organisationAppointmentsHref = (tenantId: string) => `/organisations/${encodeURIComponent(tenantId)}#appointments`;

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

/** Where the record page reads its organisation (routers/platform.py: GET /platform/organisations/{tenant_id}), from the
 *  ID in its address. Next.js hands useParams() its values already percent-encoded (15.5 encodes them for the router
 *  tree: next/dist/shared/lib/router/utils/get-dynamic-param.js), so the ID is decoded once and encoded once: the path
 *  carries exactly one encoding, never two and never none. A value that does not decode (a stray "%") is encoded as it
 *  stands. */
export function recordReadPath(routeId: string): string {
  let id = routeId;
  try { id = decodeURIComponent(routeId); } catch { /* not percent-encoded text: taken as it stands */ }
  return `/platform/organisations/${encodeURIComponent(id)}`;
}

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

/** What a record carries that a registry row does not: its administrative history and its 20 most recent appointment
 *  requests (`admin_appointments`, decided ones included), and what a change says about itself (the enrolment link sent,
 *  the appointment requested). The requests still pending (`pending_appointments`, SA-04) are on every registry row too,
 *  so they stay in it. A one-time password is listed too, although the server no longer sends one (security review D1),
 *  so none could ever enter the shared snapshot. */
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
