/* What went wrong, in words people can act on (H15). The application's one classification of failures and their
   wording: lib/api.ts raises ApiError and re-exports everything here, so callers keep importing from "@/lib/api".
   No React and no imports, so lib/errors.test.mjs can check it against the backend (Node's runner strips the types).

   Kinds of failure, and what each tells the person:
     offline       no answer: the connection failed (status 0, "network")
     timeout       no answer in time (status 0, "timeout", or HTTP 408)
     malformed     an answer that could not be read (status 0, "malformed": a success whose body is not JSON)
     session       HTTP 401: the session is over (lib/actor.tsx signs out)
     denied        a permission refusal (isAccessDenied)
     not-found     HTTP 404
     conflict      HTTP 409: the record's current state does not allow it
     validation    HTTP 400 or 422: the values were not accepted
     rate-limited  HTTP 429
     unavailable   HTTP 502, 503, 504: the service (or a gateway) is temporarily unavailable
     server        any other 5xx
     refused       any other 4xx (a business rule, for example a 403 for separation of duties)
     cancelled     the request was aborted on purpose
     unexpected    anything else: a fault in the page itself, never shown in its own technical words
   For a write (POST, PUT, PATCH, DELETE) whose answer never arrived or was a server fault, the outcome is unknown: the
   server may have saved it. The wording says so and asks the person to check before trying again, because most write
   endpoints take no idempotency key and repeating one may duplicate it. The exceptions are the Super Admin's four
   organisation registry writes (create, rename, status change, appointment: SA5 BE-04, lib/registryRetry.ts), which
   carry an Idempotency-Key; their own dialogs say that trying again cannot apply a change twice. */

/** A troubleshooting identifier the server sent with a response. */
export type ErrorReference = { label: string; value: string };

/** Why a request has no usable answer (status 0). */
export type NoAnswer = "network" | "timeout" | "malformed";

export class ApiError extends Error {
  status: number;
  detail: unknown;
  reference?: ErrorReference;
  /** The request's HTTP method, when known: a refused read and a refused action are described differently (errText). */
  method?: string;
  /** Status 0 only: why no usable answer arrived. */
  noAnswer?: NoAnswer;
  constructor(status: number, detail: unknown, reference?: ErrorReference, method?: string, noAnswer?: NoAnswer) {
    super(typeof detail === "string" ? detail : status === 0 ? `No usable answer (${noAnswer ?? "network"})` : JSON.stringify(detail));
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.reference = reference;
    this.method = method;
    this.noAnswer = status === 0 ? noAnswer ?? "network" : undefined;
  }
}

/* ------------------------------------------------------------------------------------------- failures by kind */
const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
/** Whether `method` changes something on the server. */
export const isWriteMethod = (method: string | undefined) => !!method && WRITE_METHODS.has(method.toUpperCase());

const OFFLINE = /failed to fetch|networkerror|load failed|network request failed/i;
/** JavaScript's own error types: a fault in the page, whose message is technical ("Cannot read properties of undefined"). */
const TECHNICAL = new Set(["TypeError", "SyntaxError", "RangeError", "ReferenceError", "EvalError", "URIError"]);

/** The ApiError for a request that got no usable answer: a network failure (fetch rejects with a TypeError) or the
 *  client's own time limit (a TimeoutError). Anything else, an abort the caller asked for included, is returned as it
 *  was, so the caller's own handling of it is unchanged. */
export function noAnswerError(e: unknown, method: string): unknown {
  const name = (e as { name?: unknown } | null)?.name;
  if (name === "TimeoutError") return new ApiError(0, null, undefined, method, "timeout");
  if (e instanceof TypeError) return new ApiError(0, null, undefined, method, "network");
  return e;
}

/** A failed read that says nothing final about the resource: no answer at all (the request itself failed, or status
 *  0), a timeout (408), too many requests (429) or a server fault (5xx). Any other answer (401, 403, 404, 409, 422 …)
 *  is definite. Also: a failed write whose outcome is unknown, for the same reasons. */
export function temporaryFailure(e: unknown): boolean {
  if (e instanceof ApiError) return e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500;
  return e instanceof TypeError;  // fetch rejected: the server did not answer
}

/* The backend's permission refusals (`deny` in backend/app/security.py and app/iam.py: MISSING_PERMISSION,
   NOT_DELEGABLE_BY_ACTOR, NO_TENANT_SCOPE, PLATFORM_FUNCTION, HUMAN_REQUIRED, AGENT_WITHOUT_GRANT). They are written for
   the audit trail (actor names, permission codes), so they are never shown; refusals that state a rule a person can act
   on (a role assigned to oneself, a role that cannot be granted or revoked here) are not among them and keep their text. */
export const PERMISSION_REFUSALS = [
  /\blacks permission\b/, /\bneeds permission '/, /no standing tenant data access/, /organisation roles cannot perform it/,
  /requires a named HUMAN actor/, /^AGENT actors cannot perform/,
];
const isRead = (e: ApiError) => e.method === "GET" || e.method === "HEAD";
const READ_REFUSED = "You don't have access to this information.";

/** Whether `e` is the server refusing this account access: a 403 for a read (the backend refuses reads only for want of
 *  permission), or a 403 whose text is one of its permission refusals. Not every 403 is: a business rule (a wrong
 *  current password, approving one's own exception, separation of duties) is a 403 too, and keeps its message. A 404
 *  stays "not found" and a 401 is a session that ended (lib/actor.tsx). */
export function isAccessDenied(e: unknown): boolean {
  if (!(e instanceof ApiError) || e.status !== 403) return false;
  if ((e.detail as { error?: unknown } | null)?.error === "PASSWORD_CHANGE_REQUIRED") return false;
  return isRead(e) || (typeof e.detail === "string" && PERMISSION_REFUSALS.some((re) => re.test(e.detail as string)));
}

/** Whether `e` is the server answering that it has no such record for this account (HTTP 404). It answers alike for a
 *  record that does not exist and one outside the account's legal entities, so the two are never told apart: a record
 *  page shows Page not found for either (components/NotFound.tsx). A refusal (403), an ended session (401) and server or
 *  network failures are not. */
export function isNotFound(e: unknown): boolean {
  return e instanceof ApiError && e.status === 404;
}

export type ErrorKind =
  | "offline" | "timeout" | "malformed" | "session" | "denied" | "not-found" | "conflict" | "validation" | "rate-limited"
  | "unavailable" | "server" | "refused" | "cancelled" | "unexpected";

export function errorKind(e: unknown): ErrorKind {
  if (e instanceof ApiError) {
    if (e.status === 0) return e.noAnswer === "timeout" ? "timeout" : e.noAnswer === "malformed" ? "malformed" : "offline";
    if (e.status === 401) return "session";
    if (isAccessDenied(e)) return "denied";
    if (e.status === 404) return "not-found";
    if (e.status === 409) return "conflict";
    if (e.status === 400 || e.status === 422) return "validation";
    if (e.status === 408) return "timeout";
    if (e.status === 429) return "rate-limited";
    if (e.status === 502 || e.status === 503 || e.status === 504) return "unavailable";
    if (e.status >= 500) return "server";
    return "refused";
  }
  const name = (e as { name?: unknown } | null)?.name;
  if (e instanceof TypeError && OFFLINE.test(e.message)) return "offline";
  if (name === "AbortError") return "cancelled";
  if (name === "TimeoutError") return "timeout";
  return "unexpected";
}

/** A short heading for each kind, for error states that have a title. */
export const ERROR_TITLE: Record<ErrorKind, string> = {
  offline: "Can't reach the server",
  timeout: "The server took too long to answer",
  malformed: "The server's answer couldn't be read",
  session: "Your session has ended",
  denied: "You don't have access",
  "not-found": "Not found",
  conflict: "This conflicts with the current state",
  validation: "Not accepted",
  "rate-limited": "Too many requests",
  unavailable: "Service temporarily unavailable",
  server: "The server had a problem",
  refused: "The request was refused",
  cancelled: "Cancelled",
  unexpected: "Something went wrong",
};

/** Whether trying the same read again could help (a passing condition), as opposed to an answer that will not change. */
export const retryHelps = (e: unknown) => ["offline", "timeout", "malformed", "rate-limited", "unavailable", "server", "unexpected"].includes(errorKind(e));

/* ------------------------------------------------------------------------------------------------------ wording */
const LOCATIONS = new Set(["body", "query", "path", "header", "cookie"]);
/** Codes left out after their message: a security-key confirmation that did not happen (lib/api.ts confirmAction) or
 *  was not accepted, whose message says all there is to do; the code would only read as something still required (T6). */
const UNSHOWN_CODES = new Set(["STEP_UP_REQUIRED", "STEP_UP_FAILED"]);

/** Readable text for an API `detail`: server sentences as written (but never an HTML error page), validation lists as
 *  "field: message" (without echoing the submitted input), and coded objects as their message plus a short summary of
 *  any report they carry. Never raw JSON. */
export function describeDetail(d: unknown): string {
  if (d == null) return "";
  if (typeof d === "string") return /^\s*</.test(d) ? "" : d.trim();
  if (Array.isArray(d)) {
    return d.map((x: any) => {
      if (!x || typeof x !== "object") return String(x ?? "");
      const field = Array.isArray(x.loc) ? x.loc.filter((p: unknown) => !LOCATIONS.has(String(p))).join(".") : "";
      const msg = typeof x.msg === "string" ? x.msg : typeof x.message === "string" ? x.message : "";
      return field && msg ? `${field}: ${msg}` : msg || field;
    }).filter(Boolean).join("; ");
  }
  if (typeof d === "object") {
    const o = d as Record<string, any>;
    const parts: string[] = [];
    if (typeof o.message === "string") parts.push(o.message);
    if (Array.isArray(o.failing) && o.failing.length) parts.push(`Failing: ${o.failing.join(", ")}`);
    const issues = Array.isArray(o.validation?.issues) ? o.validation.issues.filter((i: any) => i?.severity === "ERROR") : [];
    if (issues.length) parts.push(`${issues.length} validation error(s): ${issues.slice(0, 3).map((i: any) => i.message).join("; ")}${issues.length > 3 ? "; …" : ""}`);
    if (typeof o.vectors?.failed === "number" && typeof o.vectors?.total === "number") parts.push(`${o.vectors.failed} of ${o.vectors.total} golden vectors failed`);
    const text = parts.join(". ");
    const code = typeof o.error === "string" && !(text && UNSHOWN_CODES.has(o.error)) ? o.error : "";
    return code ? (text ? `${text} (${code})` : code) : text;
  }
  return String(d);
}

const FALLBACK: Record<number, string> = {
  400: "The request was not accepted. Check the values and try again.",
  401: "Your session has ended. Sign in again to continue.",
  403: "You don't have permission to do this.",
  404: "The requested record was not found.",
  408: "The server took too long to answer. Try again in a moment.",
  409: "This conflicts with the record's current state. Reload the page and try again.",
  413: "The upload is too large.",
  422: "Some values were not accepted. Check the form and try again.",
  429: "Too many requests. Wait a moment and try again.",
};
const OFFLINE_TEXT = "Couldn't reach the Zoiko Assure server. Check your connection and try again.";
/** Said after a write whose outcome is unknown. */
export const CHECK_BEFORE_RETRY = "It isn't known whether this was saved, so check before trying again.";

/** User-facing text for an error. A refusal of access never shows the server's wording (a refused read: "You don't have
 *  access to this information"; a refused action: "You don't have permission to do this"); other API refusals keep the
 *  server's own explanation, which is written for people; validation lists name their fields; server faults and
 *  unreachable servers get a short message, not raw output; a write whose outcome is unknown says so. A fault in the
 *  page itself is never described in its own technical words. */
export function errText(e: unknown): string {
  if (!e) return "";
  if (e instanceof ApiError) {
    const write = isWriteMethod(e.method);
    if (e.status === 0) {
      if (e.noAnswer === "timeout") return write ? `The server took too long to answer. ${CHECK_BEFORE_RETRY}` : FALLBACK[408];
      if (e.noAnswer === "malformed") {
        return write ? `The server's answer couldn't be read. ${CHECK_BEFORE_RETRY}`
          : "The server's answer couldn't be read. Try again; if it keeps happening, report it.";
      }
      return write ? `The connection to the Zoiko Assure server failed before it answered. ${CHECK_BEFORE_RETRY}` : OFFLINE_TEXT;
    }
    if (e.status >= 500) {
      const code = typeof (e.detail as any)?.error === "string" ? ` Reference code: ${(e.detail as any).error}.` : "";
      const ref = e.reference ? ` with the ${e.reference.label.replace(/^\w/, (c) => c.toLowerCase())} shown` : "";
      const head = e.status === 502 || e.status === 503 || e.status === 504
        ? `The service is temporarily unavailable (HTTP ${e.status}).` : `The server couldn't complete this request (HTTP ${e.status}).`;
      return write ? `${head} ${CHECK_BEFORE_RETRY}${code}` : `${head} Try again shortly; if it keeps happening, report it${ref}.${code}`;
    }
    if (isAccessDenied(e)) return isRead(e) ? READ_REFUSED : FALLBACK[403];
    const d = describeDetail(e.detail);
    if (e.status === 422 && Array.isArray(e.detail) && d) return `Some values were not accepted. ${d}`;
    // FastAPI's own wording for a 404 that names nothing (HTTPException(404) without a detail, or an unknown API
    // address): say what it means. A 404 that names its record ("control not found") keeps that text.
    if (e.status === 404 && d === "Not Found") return FALLBACK[404];
    return d || (FALLBACK[e.status] ?? `The request could not be completed (HTTP ${e.status}).`);
  }
  const name = (e as { name?: unknown } | null)?.name;
  if (e instanceof TypeError && OFFLINE.test(e.message)) return OFFLINE_TEXT;
  if (name === "AbortError") return "The request was cancelled.";
  if (name === "TimeoutError") return FALLBACK[408];
  if (e instanceof Error) {
    return TECHNICAL.has(e.name) ? "Something went wrong on this page. Try again; if it keeps happening, reload the page." : e.message;
  }
  return typeof e === "string" && e.trim() ? e : "Something went wrong. Try again.";
}
