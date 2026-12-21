"use client";

import { type SetStateAction, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useActor } from "./actor";

import { ApiError, isWriteMethod, noAnswerError, temporaryFailure, type ErrorReference } from "./errors";
import {
  KEY_NOT_ACCEPTED, STEP_UP_HEADER, actionConfirmation, actionKeyProblem, actionToConfirm, assertionJSON, bodyDigestHex,
  confirmationWindowMs, isStepUpFailed, requestOptions, statedWindowMs, stepUpProof, webauthnAvailable, type ActionToConfirm,
  type Challenge, type RequestOptionsJSON,
} from "./webauthn";
import { CONFIRMATION_CANCELLED, askToConfirm, confirmTargetName, expiredText, type ConfirmSubject } from "./actionConfirmation";

/* The error class and every classification and wording of failures live in lib/errors.ts (no React, so they can be
   tested in Node). They are re-exported here, so callers keep importing them from "@/lib/api". */
export {
  ApiError, CHECK_BEFORE_RETRY, ERROR_TITLE, describeDetail, errText, errorKind, isAccessDenied, isNotFound, isWriteMethod, retryHelps,
  temporaryFailure,
} from "./errors";
export type { ErrorKind, ErrorReference, NoAnswer } from "./errors";

export const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api";

/** How long a request may go unanswered before the browser stops waiting (H15), so no loading state lasts for ever.
 *  A read that times out is a temporary failure (lib/errors.ts): Try again reads it again, and data already shown is
 *  kept. A write is given longer, and its timeout is an unknown outcome, never a refusal: the server may still have
 *  saved it, so the person is asked to check before trying again (errText). A caller that passes its own `signal`
 *  keeps its own limit. Uploads (uploadForm) and downloads have none, because their size sets their duration. */
export const READ_TIMEOUT_MS = 45_000;
export const WRITE_TIMEOUT_MS = 90_000;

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
 *  in another tab) must not end the newer one. `sentWith` is the token the request carried; the event carries nothing.
 *  Nor while that session is being replaced (replaceSession). */
function unauthorized(status: number, sentWith: string | null) {
  if (status === 401 && typeof window !== "undefined" && getToken() === sentWith && sentWith !== replacing) {
    window.dispatchEvent(new Event("za-unauthorized"));
  }
}

/** The session a security-key step-up is replacing, while its answer is awaited (replaceSession). */
let replacing: string | null = null;

/** Sends a request that replaces the current session with a new one for the same account (POST /auth/step-up), then
 *  `adopt`s the new token. The server ends the old session the moment it issues the new one, so a 401 that another
 *  request gets for the old token in between is that replacement, not the session ending, and does not sign out. */
export async function replaceSession<T extends { token: string }>(send: () => Promise<T>, adopt: (r: T) => void): Promise<T> {
  replacing = getToken();
  try {
    const r = await send();
    adopt(r);
    return r;
  } finally {
    replacing = null;
  }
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
 *  in flight (see inFlight). `confirmSubject`: for a platform write that may need a security-key confirmation, the
 *  page's own name for its target, which the confirmation shows instead of the target's ID (lib/actionConfirmation.ts).
 *  Failures are always ApiErrors carrying the method (lib/errors.ts): an HTTP error answer with its status; no answer
 *  (status 0, "network"); no answer within READ_TIMEOUT_MS / WRITE_TIMEOUT_MS (status 0, "timeout"); and a success whose
 *  body is not JSON, for example a proxy's or captive portal's HTML page (status 0, "malformed"), which is never handed
 *  to the page as if it were data. Every endpoint read through api() answers JSON or nothing (downloads use download()).
 *  An abort the caller asked for (its own `signal`) is rethrown unchanged. */
export async function api<T = any>(path: string, opts: RequestInit & { json?: unknown; fresh?: boolean; confirmSubject?: ConfirmSubject } = {}): Promise<T> {
  const sent = getToken();  // the session this request is made in (see unauthorized)
  const method = (opts.method ?? "GET").toUpperCase();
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
    const signal = opts.signal ?? AbortSignal.timeout(isWriteMethod(method) ? WRITE_TIMEOUT_MS : READ_TIMEOUT_MS);
    pending = fetch(`${API}${path}`, { ...opts, headers, body, cache: "no-store", signal })
      .then(async (res): Promise<Raw> => ({ ok: res.ok, status: res.status, text: await res.text(), headers: res.headers }))
      .catch((e: unknown) => { throw noAnswerError(e, method); });
    if (key) {
      inFlight.set(key, pending);
      pending.finally(() => inFlight.delete(key)).catch(() => {});
    }
  }
  const res = await pending;
  const text = res.text;
  let data: any = null;
  let readable = true;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
    readable = false;
  }
  if (!res.ok) {
    unauthorized(res.status, sent);
    const error = new ApiError(res.status, data?.detail ?? data, referenceOf(res.headers, readable ? data : null), method);
    // A platform write the server refused for want of a security-key confirmation of exactly this action (security
    // review D2): the person is shown what it confirms, their key is asked once, then the very same bytes are sent again
    // with it (the confirmation is bound to the exact body). Never for a request that already carried one
    // (STEP_UP_FAILED is shown as it is), and only for a body that can be sent twice.
    const wanted = isWriteMethod(method) ? actionToConfirm(error) : null;
    if (wanted && !carriesConfirmation(opts.headers) && resendable(opts)) {
      const text = typeof body === "string" ? body : "";
      const proof = await confirmAction(wanted, error, text, opts.confirmSubject);
      const again: Record<string, string> = { ...(opts.headers as Record<string, string>), [STEP_UP_HEADER]: proof };
      if (opts.json !== undefined) again["Content-Type"] = "application/json";
      return api<T>(path, { ...opts, json: undefined, body: text || undefined, headers: again }).catch((e: unknown) => {
        // The server did not accept the confirmation (403 STEP_UP_FAILED): said in words, never asked again (T6).
        throw isStepUpFailed(e) && e instanceof ApiError
          ? new ApiError(e.status, { ...(e.detail as Record<string, unknown>), message: KEY_NOT_ACCEPTED }, e.reference, e.method)
          : e;
      });
    }
    throw error;
  }
  if (!readable) throw new ApiError(0, null, referenceOf(res.headers, null), method, "malformed");
  return data as T;
}

const carriesConfirmation = (headers: RequestInit["headers"]) =>
  !!headers && Object.keys(headers as Record<string, string>).some((k) => k.toLowerCase() === STEP_UP_HEADER.toLowerCase());
const resendable = (opts: RequestInit) => opts.body === undefined || opts.body === null || typeof opts.body === "string";

/** Has the person confirm `want`, a platform write the server refused with 403 STEP_UP_REQUIRED (`refused`), whose
 *  body is exactly `text`, and returns the X-Step-Up value to send it again with: a challenge for exactly that action,
 *  target and body (POST /auth/step-up/action-options, bound by the server to this session and lasting as long as its
 *  options' relative timeout says); what it confirms, shown to the person (lib/actionConfirmation.ts) with the target
 *  named as the page names it (`subject`), never by its ID, after checking that the server bound the body this browser
 *  will send; then the browser's key prompt, and its answer. Cancelling, a browser that cannot use security keys, a
 *  prompt closed or timed out, or a challenge that ran out before it was answered, ends with the refusal itself, worded
 *  for the person (T6): nothing was changed, and sending the write again asks again. Nothing is retried by itself. */
async function confirmAction(want: ActionToConfirm, refused: ApiError, text: string, subject?: ConfirmSubject): Promise<string> {
  const refusal = (message: string) =>
    new ApiError(403, { ...(refused.detail as Record<string, unknown>), message }, refused.reference, refused.method);
  if (typeof window === "undefined" || !webauthnAvailable(window)) {
    throw refusal("This change must be confirmed with your security key, and this browser cannot use security keys. Nothing was changed. Open Zoiko Assure in a current version of Chrome, Edge, Firefox or Safari, then try again.");
  }
  const o = await api<Challenge<RequestOptionsJSON>>("/auth/step-up/action-options", { method: "POST", json: { ...want, body: text } });
  // The challenge's lifetime, counted from now with its relative timeout (lib/webauthn.ts confirmationWindowMs; never
  // expires_at against this browser's clock). When it runs out the dialog closes and the key prompt is withdrawn, so the
  // page never waits on an answer the server would refuse. The server checks the expiry itself.
  const issued = performance.now();
  const expiry = AbortSignal.timeout(confirmationWindowMs(o?.public_key));
  // What the dialog may say about that limit (T6): only the lifetime the server stated, and the time left by this page's
  // monotonic clock; with none stated, no duration at all (the fallback above still ends the wait).
  const stated = statedWindowMs(o?.public_key);
  const what = actionConfirmation(o);
  if (!what || what.action !== want.action || what.body_sha256 !== await bodyDigestHex(text)) {
    throw refusal("What this change would confirm could not be shown, so your security key was not asked. Nothing was changed; try again.");
  }
  const view = { targetName: confirmTargetName(what.target, subject), windowMs: stated, deadline: stated === null ? null : issued + stated };
  if (!(await askToConfirm(what, expiry, view))) {
    throw refusal(expiry.aborted ? expiredText(stated) : CONFIRMATION_CANCELLED);
  }
  let got: Credential | null;
  try {
    got = await navigator.credentials.get({ publicKey: requestOptions(o.public_key), signal: expiry });
  } catch (e) {
    // Withdrawn because the challenge ran out, or ended in the browser (cancelled, timed out, no key, refused).
    throw refusal(expiry.aborted ? expiredText(stated) : actionKeyProblem(e));
  }
  if (!got) throw refusal(actionKeyProblem(new DOMException("No credential", "NotAllowedError")));
  return stepUpProof(o.challenge_id, assertionJSON(got as unknown as Parameters<typeof assertionJSON>[0]));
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
    xhr.onerror = () => reject(new ApiError(0, null, undefined, "POST", "network"));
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
  const res = await fetch(`${API}${path}`, { headers: bearer(sent) }).catch((e: unknown) => { throw noAnswerError(e, "GET"); });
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
