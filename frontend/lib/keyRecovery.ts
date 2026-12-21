/* Lost-key recovery for Zoiko platform staff (T8, SA-01; backend app/step_up.py "lost-key recovery", D6, migration 0017,
   and app/enrolment.py RECOVERY codes). Pure functions only (no React, no requests, no browser globals), so
   lib/keyRecovery.test.mjs can run them in Node and check them against the backend source.

   The flow, as the server implements it:
   1. A Super Admin who has lost their security key signs in with the password only. That session reaches nothing but the
      key set-up routes (app/security.py MFA_SETUP_ROUTES), which include asking for recovery:
      POST /auth/webauthn/recovery-requests {reason}. One request at a time (409 RECOVERY_ALREADY_REQUESTED), and only
      for an account that has a key (409 NO_KEY_TO_RECOVER: a first key comes from the operator). A request waits for a
      decision until its `expires_at` and cannot be withdrawn.
   2. Another Super Admin decides it (manage_organisations; never the requester: 403 SELF_APPROVAL_FORBIDDEN, also a CHECK
      in the database). Approving is confirmed with the approver's own key, against an APPROVE_RECOVERY challenge naming
      the request (POST .../{id}/approval/options, then POST .../{id}/approve {challenge_id, credential, reason}). Its
      answer carries a single-use RECOVERY code, once (Cache-Control: no-store), which the approver hands over by a
      channel other than the platform. Rejecting takes a reason (POST .../{id}/reject {reason}) and is confirmed with the
      rejecting Super Admin's own key too (T4-11): the server answers 403 STEP_UP_REQUIRED until the request carries an
      X-Step-Up confirmation of REJECT_RECOVERY ("recovery_request.reject") on that request, for that exact body. lib/api.ts
      obtains it through the shared confirmation dialog (components/ActionConfirmation.tsx), which names the request by
      recoveryConfirmSubject, and sends the same body again with it.
   3. The requester registers a new key with that code, through the first-key registration with the code as its
      `enrolment_code` (components/StepUp.tsx). The server then revokes every earlier key and ends the account's other
      sessions, and the new key confirms the sign-in.

   GET /auth/webauthn/recovery-requests answers {own, awaiting_decision}: the caller's own requests (at most 20, newest
   first) and, for a Super Admin, other people's requests still PENDING and not expired. A request's status is PENDING,
   APPROVED, REJECTED or EXPIRED (a PENDING request past its expiry, as the server reports it). No status says whether an
   approved request's code was used: an APPROVED request stays APPROVED. */
import type { ConfirmSubject } from "./actionConfirmation";

/* ------------------------------------------------------------------------------------------------------ the API */
export const RECOVERY_REQUESTS = "/auth/webauthn/recovery-requests";
/** The route that decides one request, with its ID as one path segment. */
export function recoveryPath(requestId: string, step: "approval/options" | "approve" | "reject"): string {
  return `${RECOVERY_REQUESTS}/${encodeURIComponent(requestId)}/${step}`;
}

export type RecoveryStatus = "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
export const RECOVERY_STATUSES: readonly RecoveryStatus[] = ["PENDING", "APPROVED", "REJECTED", "EXPIRED"];
/** One request as the server shows it (app/step_up.py _request_view). */
export type RecoveryRequest = {
  request_id: string; actor_id: string; reason: string; status: RecoveryStatus; created_at: string; expires_at: string;
  decided_by: string | null; decided_at: string | null; decision_reason: string | null;
};
export type RecoveryList = { own: RecoveryRequest[]; awaiting_decision: RecoveryRequest[] };
/** What POST .../{id}/approve answers: the single-use code, as the server shows it (groups of four), and until when it
 *  works. Never stored: it lives only in the approval dialog's own state while that dialog is open. */
export type ApprovedRecovery = { request_id: string; recovery_code: string; code_expires_at: string | null };

const text = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const optionalText = (v: unknown): string | null => (typeof v === "string" ? v : null);

/** `v` as a RecoveryRequest, or null when it is not one (it is then never shown, so nothing is made up). */
export function recoveryRequest(v: unknown): RecoveryRequest | null {
  if (!v || typeof v !== "object") return null;
  const o = v as Record<string, unknown>;
  const request_id = text(o.request_id), actor_id = text(o.actor_id), created_at = text(o.created_at), expires_at = text(o.expires_at);
  const status = o.status as RecoveryStatus;
  if (!request_id || !actor_id || !created_at || !expires_at || !RECOVERY_STATUSES.includes(status)) return null;
  return {
    request_id, actor_id, status, created_at, expires_at, reason: optionalText(o.reason) ?? "",
    decided_by: optionalText(o.decided_by), decided_at: optionalText(o.decided_at), decision_reason: optionalText(o.decision_reason),
  };
}

/** GET /auth/webauthn/recovery-requests's answer, or null when it is not that shape (the caller then says the answer
 *  could not be read). Entries that are not requests are left out. */
export function recoveryList(v: unknown): RecoveryList | null {
  if (!v || typeof v !== "object") return null;
  const { own, awaiting_decision } = v as Record<string, unknown>;
  if (!Array.isArray(own) || !Array.isArray(awaiting_decision)) return null;
  const keep = (xs: unknown[]) => xs.map(recoveryRequest).filter((r): r is RecoveryRequest => r !== null);
  return { own: keep(own), awaiting_decision: keep(awaiting_decision) };
}

/** POST .../{id}/approve's answer for request `requestId`, or null when it is not that (no code is then shown: one is
 *  never made up, and a code is never shown as another request's). */
export function approvedRecovery(v: unknown, requestId: string): ApprovedRecovery | null {
  if (!v || typeof v !== "object") return null;
  const o = v as Record<string, unknown>;
  const code = typeof o.recovery_code === "string" ? o.recovery_code.trim() : "";
  if (o.request_id !== requestId || o.status !== "APPROVED" || !code || code.length > 64) return null;
  return { request_id: requestId, recovery_code: code, code_expires_at: optionalText(o.code_expires_at) };
}

/* ---------------------------------------------------------------------------------------------- reasons */
/** The server's limits for a reason (ReasonIn and ReasonedAssertionIn: whitespace stripped, then 3 to 500 characters). */
export const REASON_MIN = 3;
export const REASON_MAX = 500;
/** The reason as the server will take it, or null while it is not acceptable (the form waits for one). */
export function recoveryReason(input: string): string | null {
  const t = input.trim();
  return t.length >= REASON_MIN && t.length <= REASON_MAX ? t : null;
}

/* ------------------------------------------------------------------------------------------- state over time */
export type RecoveryState = "pending" | "approved" | "rejected" | "expired";
/** A request's state at `now` (ms): PENDING while its expiry is still ahead, and expired from then on, as the server
 *  reports it when it reads the request again. Null for a pending request whose expiry cannot be read: it is then
 *  neither offered a decision nor shown as waiting. */
export function recoveryState(r: Pick<RecoveryRequest, "status" | "expires_at">, now: number): RecoveryState | null {
  switch (r.status) {
    case "APPROVED": return "approved";
    case "REJECTED": return "rejected";
    case "EXPIRED": return "expired";
    case "PENDING": {
      const at = Date.parse(r.expires_at);
      return Number.isNaN(at) ? null : at > now ? "pending" : "expired";
    }
    default: return null;
  }
}

/** Each request once, as first listed: a later repeat never brings back, or changes, one already listed. */
function once(list: readonly RecoveryRequest[]): RecoveryRequest[] {
  const seen = new Set<string>();
  return list.filter((r) => (seen.has(r.request_id) ? false : (seen.add(r.request_id), true)));
}

/** The requests `me` may decide at `now`: other people's (never `me`'s own, which the server never lists either; with
 *  `me` unknown, none), still pending, each once, the soonest to expire first. */
export function requestsToDecide(list: RecoveryList | null | undefined, me: string | null | undefined, now: number): RecoveryRequest[] {
  if (!list || !me) return [];
  return once(list.awaiting_decision)
    .filter((r) => r.actor_id !== me && recoveryState(r, now) === "pending")
    .sort((a, b) => Date.parse(a.expires_at) - Date.parse(b.expires_at) || a.request_id.localeCompare(b.request_id));
}

/** The caller's own requests, each once, newest first. With `me` known, only `me`'s. */
export function ownRequests(list: RecoveryList | null | undefined, me?: string | null): RecoveryRequest[] {
  if (!list) return [];
  return once(list.own)
    .filter((r) => !me || r.actor_id === me)
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || a.request_id.localeCompare(b.request_id));
}

/** Whether the caller may ask for recovery at `now`, as the server judges it: none of their requests still pending. */
export function canAskForRecovery(own: readonly RecoveryRequest[], now: number): boolean {
  return !own.some((r) => recoveryState(r, now) === "pending");
}

/** When (ms) the next of `requests` that is pending at `now` stops being so, or null when none is. A page holding a list
 *  reads its clock again then, so a request is never shown as pending, or offered a decision, past its expiry. */
export function nextRecoveryExpiry(requests: readonly RecoveryRequest[] | null | undefined, now: number): number | null {
  let next: number | null = null;
  for (const r of requests ?? []) {
    if (recoveryState(r, now) !== "pending") continue;
    const at = Date.parse(r.expires_at);
    if (next === null || at < next) next = at;
  }
  return next;
}

/* --------------------------------------------------------------------------------------------- who is asking */
/** A row of the staff directory (GET /actors, served to the Super Admin role: Zoiko staff accounts only). */
export type StaffName = { actor_id: string; display_name?: unknown; email?: unknown };
/** Who made a request, from the staff directory, or null when it does not list them (the account ID is then shown). */
export function requesterName(actorId: string, staff: readonly StaffName[] | null | undefined): { name: string; email: string | null } | null {
  const row = staff?.find((s) => s && s.actor_id === actorId);
  const name = typeof row?.display_name === "string" ? row.display_name.trim() : "";
  if (!row || !name) return null;
  return { name, email: typeof row.email === "string" && row.email ? row.email : null };
}
/** Who made a request, in words: their name and email from the staff directory, else their account ID. */
export function requesterLabel(actorId: string, staff: readonly StaffName[] | null | undefined): string {
  const n = requesterName(actorId, staff);
  return n ? (n.email ? `${n.name} (${n.email})` : n.name) : `Zoiko staff account ${actorId}`;
}

/** How the security-key confirmation of a rejection (REJECT_RECOVERY, whose target the server states as the request,
 *  kind "Recovery request") names that request (lib/api.ts `confirmSubject`): the request's own ID, which the confirmation
 *  shows only when it is the very target the server stated, and who asked, as the list names them. Undefined when the
 *  staff directory does not name them: the confirmation then says "The recovery request you are deciding"
 *  (lib/actionConfirmation.ts), never an account ID. */
export function recoveryConfirmSubject(request: Pick<RecoveryRequest, "request_id" | "actor_id">,
  staff: readonly StaffName[] | null | undefined): ConfirmSubject | undefined {
  return requesterName(request.actor_id, staff) ? { id: request.request_id, name: requesterLabel(request.actor_id, staff) } : undefined;
}

/* ------------------------------------------------------------------------------------------------- wording */
/** The words for each refusal the recovery routes give, by its code. None repeats the server's own text, which is written
 *  for the audit trail and the operator. */
export const RECOVERY_ERRORS: Record<string, string> = {
  RECOVERY_ALREADY_REQUESTED: "You already have a recovery request waiting for a decision, so another was not sent. Another Super Admin "
    + "needs to approve or reject it first; if nobody does, it expires and you can ask again.",
  NO_KEY_TO_RECOVER: "Your account has no security key to recover. A first key is registered with the one-time enrolment code your "
    + "platform operator issues: ask them for one.",
  RECOVERY_REQUEST_NOT_FOUND: "This recovery request no longer exists, so nothing was changed.",
  RECOVERY_REQUEST_DECIDED: "This recovery request has already been decided, so nothing was changed.",
  RECOVERY_REQUEST_EXPIRED: "This recovery request expired before it was decided, so nothing was changed. The person who asked can ask again.",
  SELF_APPROVAL_FORBIDDEN: "You can't decide your own recovery request: another Super Admin must decide it.",
  RECOVERY_APPROVAL_FAILED: "Your security key's confirmation was not accepted (it may have expired or already been used), so the request "
    + "was not approved. Try again.",
  RECOVERY_NOT_POSSIBLE: "A recovery code can't be issued for this account now (for example, it has been deactivated, or it no longer "
    + "has a key to recover), so the request was not approved.",
  MFA_NOT_ENROLLED: "You need a registered security key of your own to approve a recovery.",
  MFA_REQUIRED: "Your sign-in has not been confirmed with your security key, so nothing was changed. Sign in again, confirm it with "
    + "your key, then try again.",
};
/** What the person registering a replacement key is told when the server does not accept their recovery code. The server
 *  answers every reason alike (not this account's, expired, used or withdrawn: 400 ENROLMENT_CODE_INVALID), so this
 *  does not tell them apart either. */
export const RECOVERY_CODE_REFUSED = "The recovery code was not accepted: it is not valid for this account, or it has expired or "
  + "already been used. Check it with the Super Admin who gave it to you. If it has expired, ask for recovery again.";

const errorCode = (e: unknown): string | null => {
  const d = e && typeof e === "object" ? (e as { detail?: unknown }).detail : null;
  const code = d && typeof d === "object" ? (d as { error?: unknown }).error : null;
  return typeof code === "string" ? code : null;
};

/** The words for a recovery route's refusal, or null for anything else (the caller then uses the application's own
 *  wording, lib/errors.ts errText). `registering`: the refusal of a recovery code at registration. */
export function recoveryErrorText(e: unknown, registering = false): string | null {
  const code = errorCode(e);
  if (!code) return null;
  if (registering) return code === "ENROLMENT_CODE_INVALID" ? RECOVERY_CODE_REFUSED : null;
  return RECOVERY_ERRORS[code] ?? null;
}

/** Whether a refusal means the request is no longer awaiting a decision (gone, decided or expired), so the list holding
 *  it is read again. */
export function requestNoLongerPending(e: unknown): boolean {
  const code = errorCode(e);
  return code === "RECOVERY_REQUEST_NOT_FOUND" || code === "RECOVERY_REQUEST_DECIDED" || code === "RECOVERY_REQUEST_EXPIRED";
}

/** Said when an approval's answer did not arrive (no answer, a timeout or a server fault after the key confirmed it):
 *  the request may have been approved, and its one-time code cannot be shown again. */
export const APPROVAL_OUTCOME_UNKNOWN = "The server's answer didn't arrive, so it isn't known whether the request was approved. "
  + "The list has been read again: if the request is no longer waiting, it was decided, and because a recovery code is shown only "
  + "once, the person who asked will need to ask for recovery again.";
/** Said when an approval succeeded but its answer carries no code this page can show. */
export const APPROVAL_WITHOUT_CODE = "The request was approved, but the server's answer did not include a recovery code this page can "
  + "show, so none is shown. The person who asked will need to ask for recovery again.";
