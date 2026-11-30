"use client";

import { type SetStateAction, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useActor } from "./actor";

export const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api";

/** A troubleshooting identifier the server sent with a response. */
export type ErrorReference = { label: string; value: string };

export class ApiError extends Error {
  status: number;
  detail: unknown;
  reference?: ErrorReference;
  /** The request's HTTP method, when known: a refused read and a refused action are described differently (errText). */
  method?: string;
  constructor(status: number, detail: unknown, reference?: ErrorReference, method?: string) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
    this.reference = reference;
    this.method = method;
  }
}

/* Request and correlation IDs (ZA-API-001 §04/§12) are only ever read from the response, never generated here. The
   current backend sends neither, and a cross-origin response header is readable only when the API exposes it via CORS. */
function referenceOf(headers: Headers | null, body: any): ErrorReference | undefined {
  const request = headers?.get("x-assure-request-id") ?? headers?.get("x-request-id") ?? (typeof body?.request_id === "string" ? body.request_id : null);
  if (request) return { label: "Request ID", value: request };
  const correlation = headers?.get("x-correlation-id") ?? (typeof body?.correlation_id === "string" ? body.correlation_id : null);
  return correlation ? { label: "Correlation ID", value: correlation } : undefined;
}

/** The ApiError for a failed `fetch` response: its JSON `detail` (or text), any reference the server supplied, and the
 *  request's `method` when the caller knows it. */
export async function responseError(res: Response, method?: string): Promise<ApiError> {
  const text = await res.text().catch(() => "");
  let data: any = text;
  try { data = text ? JSON.parse(text) : null; } catch {}
  return new ApiError(res.status, data?.detail ?? data, referenceOf(res.headers, data), method);
}

/** The localStorage key of this browser's session token. Every tab shares it; lib/actor.tsx notices other tabs changing it. */
export const TOKEN_KEY = "za-session";

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
}
export function setToken(t: string) { try { localStorage.setItem(TOKEN_KEY, t); } catch {} }
export function clearToken() { try { localStorage.removeItem(TOKEN_KEY); } catch {} }

const bearer = (t: string | null): Record<string, string> => (t ? { Authorization: `Bearer ${t}` } : {});

export function authHeaders(): Record<string, string> {
  return bearer(getToken());
}

/** A 401 means the session a request was sent with is over, so the app signs out (lib/actor.tsx). Only while that is
 *  still the stored session: a late 401 for a session that has since been replaced (a newer sign-in or sign-out, here or
 *  in another tab) must not end the newer one. `sentWith` is the token the request carried; the event carries nothing. */
function unauthorized(status: number, sentWith: string | null) {
  if (status === 401 && typeof window !== "undefined" && getToken() === sentWith) window.dispatchEvent(new Event("za-unauthorized"));
}

type Raw = { ok: boolean; status: number; text: string; headers: Headers };

/* Identical plain GETs that are already in flight share one network request: React StrictMode mounts every page twice
   in development, and the header and a page can ask for the same resource at the same moment. The key includes the
   session token, so nothing is shared across identities, and an entry lives only until its request settles, so no
   response is ever reused later (no caching, no stale data). Each caller still parses its own copy. A `fresh` read
   (useApi's reload(), asked for after something changed) never joins one, since a request already in flight may be
   answered from before that change; nor is it offered for sharing, so ordinary reads share exactly as before. */
const inFlight = new Map<string, Promise<Raw>>();

/** `json`: a body to send as JSON. `fresh`: the read must reach the server itself, not share an identical one already
 *  in flight (see inFlight). */
export async function api<T = any>(path: string, opts: RequestInit & { json?: unknown; fresh?: boolean } = {}): Promise<T> {
  const sent = getToken();  // the session this request is made in (see unauthorized)
  const headers: Record<string, string> = { ...bearer(sent), ...(opts.headers as Record<string, string>) };
  let body = opts.body;
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.json);
  }
  const plainGet = opts.method === undefined && opts.body === undefined && opts.json === undefined && opts.headers === undefined && !opts.signal;
  const key = plainGet && !opts.fresh ? `${sent ?? ""} ${path}` : null;
  let pending = key ? inFlight.get(key) : undefined;
  if (!pending) {
    pending = fetch(`${API}${path}`, { ...opts, headers, body, cache: "no-store" })
      .then(async (res): Promise<Raw> => ({ ok: res.ok, status: res.status, text: await res.text(), headers: res.headers }));
    if (key) {
      inFlight.set(key, pending);
      pending.finally(() => inFlight.delete(key)).catch(() => {});
    }
  }
  const res = await pending;
  const text = res.text;
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    unauthorized(res.status, sent);
    throw new ApiError(res.status, data?.detail ?? data, referenceOf(res.headers, data), (opts.method ?? "GET").toUpperCase());
  }
  return data as T;
}

/** POSTs multipart `form` to `path`, reporting the share of bytes sent through `onProgress` (0–1). `fetch` cannot
 *  report upload progress, so this uses XMLHttpRequest. Resolves with the server's JSON body only on a 2xx response;
 *  otherwise rejects with the same ApiError `api()` would (status 0 = the server could not be reached). */
export function uploadForm<T = any>(path: string, form: FormData, onProgress?: (sent: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const sent = getToken();
    xhr.open("POST", `${API}${path}`);
    Object.entries(bearer(sent)).forEach(([k, v]) => xhr.setRequestHeader(k, v));
    if (onProgress) xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onerror = () => reject(new ApiError(0, null));
    xhr.onload = () => {
      let data: any = xhr.responseText;
      try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null; } catch {}
      if (xhr.status >= 200 && xhr.status < 300) return resolve(data as T);
      unauthorized(xhr.status, sent);
      const request = xhr.getResponseHeader("x-assure-request-id") ?? xhr.getResponseHeader("x-request-id");
      reject(new ApiError(xhr.status, data?.detail ?? data, request ? { label: "Request ID", value: request } : undefined, "POST"));
    };
    xhr.send(form);
  });
}

export async function download(path: string, filename: string) {
  const sent = getToken();
  const res = await fetch(`${API}${path}`, { headers: bearer(sent) });
  if (!res.ok) {
    unauthorized(res.status, sent);
    throw await responseError(res, "GET");
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

/** A failed read that says nothing final about the resource: no answer at all (the request itself failed, or status
 *  0), a timeout (408), too many requests (429) or a server fault (5xx). Any other answer (401, 403, 404, 409, 422 …)
 *  is definite. */
function temporaryFailure(e: unknown): boolean {
  if (e instanceof ApiError) return e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500;
  return e instanceof TypeError;  // fetch rejected: the server did not answer
}

/** What a useApi read last produced. `key`: the address and account it is for (being read, or read). `from`: the
 *  address its `data` was read for; the two differ only while another view of the same resource loads (useApi). */
type Held<T> = { key: string | null; from: string | null; data: T | null; error: ApiError | null; loading: boolean };
const NOTHING: Held<never> = { key: null, from: null, data: null, error: null, loading: false };
/** Whether two useApi keys name the same resource for the same account: the same path, whatever its query (a filter, an
 *  as-of time, a window). */
const sameResource = (a: string | null, b: string | null) => !!a && !!b && a.split("?")[0] === b.split("?")[0];

export type UseApiOptions = {
  /** Whether a refresh that fails for now (no answer, 408, 429, 5xx) keeps the data already shown, beside its error.
   *  Default true. A page that shows a read's error only while it has no data passes false, so that a failed refresh
   *  there still shows the error rather than the earlier data. */
  keepOnFailure?: boolean;
};

/** Reads `path` (null: nothing to read) for the signed-in account, again when `deps` change, and on `reload()`.
 *  - Only the newest read counts. Each read takes a number, and its answer is used only while it is still the newest: a
 *    later read, a new address, leaving the page and a local `setData` all retire earlier reads, so an answer that
 *    arrives late never replaces a newer one or a local update.
 *  - Another record's data is never shown: when the path changes (or the account), `data` is null and `loading` true
 *    until the new path answers. When only the query changes (a filter, an as-of time, a window: another view of the
 *    same record or list), the view already shown stays while the new one loads, as pages keep their filter inputs
 *    inside that view; it is never kept as the new view's data: the new answer replaces it and a failure clears it.
 *  - A refresh of the same address that fails for now keeps the data already shown, beside its error (UseApiOptions).
 *    A definite failure (401, 403, 404 …) clears it, and so does any failure of a first read or of a new view.
 *  - `reload()` always reads the current address, and asks the server itself (api `fresh`) rather than joining an
 *    identical read already in flight, which may be answered from before whatever prompted the reload. */
export function useApi<T = any>(path: string | null, deps: unknown[] = [], options: UseApiOptions = {}) {
  const { actorId } = useActor();
  const key = path && actorId ? `${actorId} ${path}` : null;
  const keepOnFailure = options.keepOnFailure ?? true;
  const [held, setHeld] = useState<Held<T>>(NOTHING);
  const newest = useRef(0);
  const read = useCallback(async (fresh: boolean) => {
    const mine = ++newest.current;
    if (!path || !key) { setHeld(NOTHING); return; }
    // While it is read, the data already shown stays only if it is this resource's (this address read again, or another
    // view of the same record or list); another record's data never does.
    setHeld((h) => (sameResource(h.from, key) ? { ...h, key, error: null, loading: true } : { key, from: null, data: null, error: null, loading: true }));
    try {
      const data = await api<T>(path, fresh ? { fresh: true } : undefined);
      if (mine === newest.current) setHeld({ key, from: key, data, error: null, loading: false });
    } catch (e) {
      if (mine !== newest.current) return;
      // Only this address's own data survives a failure, and only a failure for now; anything else clears it, so earlier
      // data is never shown as this address's.
      const keep = keepOnFailure && temporaryFailure(e);
      setHeld((h) => (keep && h.from === key ? { ...h, key, error: e as ApiError, loading: false } : { key, from: null, data: null, error: e as ApiError, loading: false }));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, key, keepOnFailure, ...deps]);
  // reload() goes through the latest `read`, so a reload function kept from an earlier render reads the current address.
  const latest = useRef(read);
  useLayoutEffect(() => { latest.current = read; }, [read]);
  useEffect(() => {
    void read(false);
    return () => { newest.current++; };  // a new address or deps, or leaving the page: this read's answer is not wanted
  }, [read]);
  const reload = useCallback(() => latest.current(true), []);
  const setData = useCallback((next: SetStateAction<T | null>) => {
    newest.current++;  // a local update is newer than any read still in flight
    setHeld((h) => {
      const shown = sameResource(h.from, key) ? h.data : null;
      const data = typeof next === "function" ? (next as (prev: T | null) => T | null)(shown) : next;
      return { key, from: key, data, error: h.key === key ? h.error : null, loading: false };
    });
  }, [key]);
  const current = held.key === key;
  return {
    data: sameResource(held.from, key) ? held.data : null,
    error: current ? held.error : null,
    // Loading from the first render of an address that will be read, so the frame before its read starts is not shown
    // as empty.
    loading: current ? held.loading : !!key,
    reload,
    setData,
  };
}

const LOCATIONS = new Set(["body", "query", "path", "header", "cookie"]);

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
    const code = typeof o.error === "string" ? o.error : "";
    return code ? (text ? `${text} (${code})` : code) : text;
  }
  return String(d);
}

const FALLBACK: Record<number, string> = {
  401: "Your session has ended. Sign in again to continue.",
  403: "You don't have permission to do this.",
  404: "The requested record was not found.",
  409: "This conflicts with the record's current state. Reload the page and try again.",
  413: "The upload is too large.",
  422: "Some values were not accepted. Check the form and try again.",
  429: "Too many requests. Wait a moment and try again.",
};
const OFFLINE = /failed to fetch|networkerror|load failed|network request failed/i;

/* The backend's permission refusals (`deny` in backend/app/security.py and app/iam.py: MISSING_PERMISSION,
   NOT_DELEGABLE_BY_ACTOR, NO_TENANT_SCOPE, PLATFORM_FUNCTION, HUMAN_REQUIRED, AGENT_WITHOUT_GRANT). They are written for
   the audit trail (actor names, permission codes), so they are never shown; refusals that state a rule a person can act
   on (a role assigned to oneself, a role that cannot be granted or revoked here) are not among them and keep their text. */
const PERMISSION_REFUSALS = [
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

/** User-facing text for an error. A refusal of access never shows the server's wording (a refused read: "You don't have
 *  access to this information"; a refused action: "You don't have permission to do this"); other API refusals keep the
 *  server's own explanation, which is written for people; validation lists name their fields; server faults and
 *  unreachable servers get a short message, not raw output. */
export function errText(e: unknown): string {
  if (!e) return "";
  if (e instanceof ApiError) {
    if (e.status === 0) return "Couldn't reach the Zoiko Assure server. Check your connection and try again.";
    if (e.status >= 500) {
      const code = typeof (e.detail as any)?.error === "string" ? ` Reference code: ${(e.detail as any).error}.` : "";
      return `The server couldn't complete this request (HTTP ${e.status}). Try again shortly; if it keeps happening, report it${e.reference ? ` with the ${e.reference.label.replace(/^\w/, (c) => c.toLowerCase())} shown` : ""}.${code}`;
    }
    if (isAccessDenied(e)) return isRead(e) ? READ_REFUSED : FALLBACK[403];
    const d = describeDetail(e.detail);
    if (e.status === 422 && Array.isArray(e.detail) && d) return `Some values were not accepted. ${d}`;
    // FastAPI's own wording for a 404 that names nothing (HTTPException(404) without a detail, or an unknown API
    // address): say what it means. A 404 that names its record ("control not found") keeps that text.
    if (e.status === 404 && d === "Not Found") return FALLBACK[404];
    return d || (FALLBACK[e.status] ?? `The request could not be completed (HTTP ${e.status}).`);
  }
  if (e instanceof TypeError && OFFLINE.test(e.message)) return "Couldn't reach the Zoiko Assure server. Check your connection and try again.";
  if (e instanceof Error) return e.name === "AbortError" ? "The request was cancelled." : e.message;
  return String(e);
}
