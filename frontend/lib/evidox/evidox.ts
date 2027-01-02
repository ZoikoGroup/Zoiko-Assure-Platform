// Evidox public assistant: contract types, output hardening and the HTTP client (BLD-016/018/019/020/022).
//
// SELF-CONTAINED ON PURPOSE (a test enforces it): this file and everything under components/evidox import nothing from the
// tenant application (lib/api.ts, lib/actor.tsx, Shell, ...). The public assistant has no tenant identity, sends no
// cookies and keeps its session token in memory only. Contract: docs/Assistant (Docs 05/12); frozen paths and enums.

export const ANSWER_KINDS = ["approved_faq", "cited_answer", "clarify", "boundary", "handoff", "unavailable"] as const;
export type AnswerKind = (typeof ANSWER_KINDS)[number];
export const SAFE_ACTIONS = ["show_contact_details", "offer_handoff"] as const;
export type SafeAction = (typeof SAFE_ACTIONS)[number];
export const MAX_QUESTION_CHARS = 2000;
export const MAX_HANDOFF_MESSAGE_CHARS = 500;
export const HANDOFF_TOPICS = [
  { value: "demo_request", label: "Request a demonstration" },
  { value: "product_enquiry", label: "Product enquiry" },
  { value: "general_contact", label: "General contact" },
] as const;
export type HandoffTopic = (typeof HANDOFF_TOPICS)[number]["value"];

export type Citation = { citation_id: string; label: string; url: string; source_revision: string; verified_at: string };
export type Answer = {
  response_id: string | null;
  answer_kind: AnswerKind;
  answer_text: string;
  citations: Citation[];
  safe_actions: SafeAction[];
  suggestions: string[];       // follow-up questions: plain text, at most three, each sent back as an ordinary question
  degraded: boolean;           // true when the client replaced an unusable server payload with the safe fallback
};
export type HandoffInput = { contact_email: string; name?: string; topic: HandoffTopic; visitor_message?: string; privacy_notice_version: string };
export type HandoffReceipt = { case_reference: string; state: "accepted"; correlation_id: string };

/** Fixed fallback copy: what the visitor sees when a payload cannot be trusted. Never built from server text. */
export const FALLBACK_TEXT = "I can't answer that right now. Please use the contact details published on the Zoiko Assure website to reach a person.";

// ---- output hardening ------------------------------------------------------------------------------------------------
/** A citation URL is shown as a link only if it is a plain public https URL (no credentials, IP literal, odd characters). */
export function safeCitationUrl(raw: unknown, allowedHosts: readonly string[] = []): string | null {
  if (typeof raw !== "string" || raw.length > 2048 || /[\s\u0000-\u001f\\<>"']/.test(raw)) return null;
  let u: URL;
  try { u = new URL(raw); } catch { return null; }
  if (u.protocol !== "https:" || u.username || u.password || u.hash) return null;
  const host = u.hostname.toLowerCase();
  if (!host.includes(".") || /^[0-9.]+$/.test(host) || host.startsWith("[")) return null;
  if (allowedHosts.length && !allowedHosts.some((h) => host === h || host.endsWith("." + h))) return null;
  return u.href;
}

const isStr = (v: unknown, max: number): v is string => typeof v === "string" && v.length <= max;
const fallback = (): Answer => ({ response_id: null, answer_kind: "unavailable", answer_text: FALLBACK_TEXT, citations: [], safe_actions: ["show_contact_details"], suggestions: [], degraded: true });

/** Turn an untrusted server payload into something safe to render. Unknown answer kinds, missing text or any structural
 *  doubt become the fixed fallback, never an exception and never raw server text. Text is returned as a string to be
 *  rendered as TEXT (React escapes it); nothing here is ever passed to innerHTML. */
export function normaliseAnswer(raw: unknown, allowedHosts: readonly string[] = []): Answer {
  if (!raw || typeof raw !== "object") return fallback();
  const r = raw as Record<string, unknown>;
  if (!ANSWER_KINDS.includes(r.answer_kind as AnswerKind) || !isStr(r.answer_text, 6000) || !r.answer_text.trim()) return fallback();
  const citations: Citation[] = [];
  if (Array.isArray(r.citations)) {
    for (const c of r.citations.slice(0, 8)) {
      if (!c || typeof c !== "object") continue;
      const x = c as Record<string, unknown>;
      const url = safeCitationUrl(x.url, allowedHosts);
      if (url && isStr(x.citation_id, 120) && isStr(x.label, 200) && isStr(x.source_revision, 40)) {
        citations.push({ citation_id: x.citation_id, label: x.label.trim() || new URL(url).hostname, url, source_revision: x.source_revision, verified_at: isStr(x.verified_at, 40) ? x.verified_at : "" });
      }
    }
  }
  const actions = Array.isArray(r.safe_actions) ? (r.safe_actions.filter((a) => SAFE_ACTIONS.includes(a as SafeAction)) as SafeAction[]) : [];
  const id = typeof r.response_id === "string" && /^evx_r_[A-Za-z0-9]{8,40}$/.test(r.response_id) ? r.response_id : null;
  const suggestions: string[] = [];
  for (const q of Array.isArray(r.suggestions) ? r.suggestions : []) {
    const t = typeof q === "string" ? q.trim() : "";
    if (t && t.length <= 200 && !suggestions.includes(t) && suggestions.length < 3) suggestions.push(t);
  }
  return { response_id: id, answer_kind: r.answer_kind as AnswerKind, answer_text: r.answer_text.trim(), citations, safe_actions: actions, suggestions, degraded: false };
}

// ---- errors ----------------------------------------------------------------------------------------------------------
export type ErrorCode = "network" | "timeout" | "session_invalid" | "rate_limited" | "text_too_long" | "handoff_unavailable" | "handoff_not_confirmed" |
  "notice_outdated" | "idempotency_conflict" | "invalid_email" | "invalid_request" | "sensitive_input_detected" | "handoff_limit" | "assistant_disabled" | "unknown";

/** Visitor-facing copy, chosen by code only. DRAFT wording: Legal/Privacy/Product approve the final copy under D-08. */
export const ERROR_COPY: Record<ErrorCode, string> = {
  network: "We couldn't reach the assistant. Check your connection and try again.",
  timeout: "That took too long. Your message is still here. Please try again.",
  session_invalid: "Your conversation has expired. Please try again.",
  rate_limited: "You're sending messages too quickly. Please wait a moment and try again.",
  text_too_long: `Questions are limited to ${MAX_QUESTION_CHARS.toLocaleString("en-GB")} characters. Please shorten yours.`,
  handoff_unavailable: "Contact requests aren't available right now. Please use the contact details published on the Zoiko Assure website.",
  handoff_not_confirmed: "We could not confirm your request was received. Please try again or use the published contact details.",
  notice_outdated: "The privacy notice has been updated. Please reload the page and review it before sending.",
  idempotency_conflict: "That request was already used for different details. Please reload and try again.",
  invalid_email: "Please enter a valid email address.",
  invalid_request: "Something in that request wasn't valid. Please check it and try again.",
  sensitive_input_detected: "Please remove passwords, keys or card numbers from your message. Nothing has been stored.",
  handoff_limit: "You've reached the limit for contact requests in this conversation. Please use the published contact details.",
  assistant_disabled: "The assistant isn't available right now. Please use the contact details published on the Zoiko Assure website.",
  unknown: "Something went wrong. Please try again.",
};
const KNOWN = new Set<string>(Object.keys(ERROR_COPY));

export class EvidoxError extends Error {
  readonly code: ErrorCode;
  readonly status: number;
  readonly retryAfterSec: number | null;
  /** "unknown": the request may or may not have reached the server (timeout / dropped connection). */
  readonly outcome: "rejected" | "unknown";
  constructor(code: ErrorCode, status: number, outcome: "rejected" | "unknown" = "rejected", retryAfterSec: number | null = null) {
    super(ERROR_COPY[code]);
    this.code = code; this.status = status; this.outcome = outcome; this.retryAfterSec = retryAfterSec;
  }
  get retryable() { return ["network", "timeout", "rate_limited", "handoff_not_confirmed", "unknown"].includes(this.code); }
}

// ---- client ----------------------------------------------------------------------------------------------------------
export type ClientOptions = { base: string; fetchImpl?: typeof fetch; timeoutMs?: number; locale?: string; page?: string; allowedHosts?: readonly string[] };

export function validateBase(base: string): string {
  const u = new URL(base);
  const local = ["localhost", "127.0.0.1"].includes(u.hostname);
  if (u.protocol !== "https:" && !(local && u.protocol === "http:")) throw new Error("Evidox API base must be https");
  return u.origin;
}

export class EvidoxClient {
  private base: string;
  private f: typeof fetch;
  private token: string | null = null;      // memory only: never localStorage, never a cookie, never logged
  private starting: Promise<void> | null = null;
  private o: ClientOptions;
  constructor(o: ClientOptions) { this.o = o; this.base = validateBase(o.base); this.f = o.fetchImpl ?? ((...a) => fetch(...a)); }

  private async send(path: string, body: unknown, extra: Record<string, string> = {}): Promise<{ status: number; json: any; retryAfter: number | null }> {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), this.o.timeoutMs ?? 25000);
    try {
      const res = await this.f(this.base + path, { method: "POST", credentials: "omit", cache: "no-store", signal: ctl.signal,
        headers: { "Content-Type": "application/json", ...extra }, body: JSON.stringify(body) });
      let json: any = null;
      try { json = await res.json(); } catch { /* non-JSON error page: handled by status */ }
      const ra = Number(res.headers.get("Retry-After"));
      return { status: res.status, json, retryAfter: Number.isFinite(ra) && ra > 0 ? ra : null };
    } catch (e: any) {
      throw new EvidoxError(e?.name === "AbortError" ? "timeout" : "network", 0, "unknown");
    } finally { clearTimeout(timer); }
  }

  private fail(r: { status: number; json: any; retryAfter: number | null }): never {
    const code = r.json?.error?.code;
    throw new EvidoxError(typeof code === "string" && KNOWN.has(code) ? (code as ErrorCode) : r.status === 429 ? "rate_limited" : r.status >= 500 ? "unknown" : "invalid_request", r.status, "rejected", r.retryAfter);
  }

  private ensureSession(): Promise<void> {
    if (this.token) return Promise.resolve();
    this.starting ??= (async () => {
      try {
        const r = await this.send("/public/v1/evidox/sessions", { locale: this.o.locale ?? "en-GB", ui_context: { page: this.o.page ?? "public-other" } });
        if (r.status !== 201 || typeof r.json?.session_token !== "string") this.fail(r);
        this.token = r.json.session_token;
      } finally { this.starting = null; }
    })();
    return this.starting;
  }

  /** `requestId` is chosen by the caller and reused on retry, so a retry can never produce a second answer (A-01 idempotency). */
  async ask(text: string, requestId: string): Promise<Answer> {
    for (let attempt = 0; attempt < 2; attempt++) {
      await this.ensureSession();
      const r = await this.send("/public/v1/evidox/answers", { session_token: this.token, request_id: requestId, text, locale: this.o.locale ?? "en-GB", ui_context: { page: this.o.page ?? "public-other" } });
      if (r.status === 200) return normaliseAnswer(r.json, this.o.allowedHosts);
      if (r.status === 401 && attempt === 0) { this.token = null; continue; }   // expired session: start a new one once
      this.fail(r);
    }
    throw new EvidoxError("session_invalid", 401);
  }

  async feedback(responseId: string, rating: "helpful" | "not_helpful", reason?: string): Promise<void> {
    await this.ensureSession();
    const r = await this.send("/public/v1/evidox/feedback", { session_token: this.token, response_id: responseId, rating, ...(reason ? { reason_code: reason } : {}) });
    if (r.status !== 202) this.fail(r);
  }

  /** Resolves ONLY for a 202 with state "accepted" and a case reference. Anything else throws: the UI can never show
   *  success without the server's durable acceptance (D-05). A timeout is outcome "unknown": retry with the SAME key. */
  async handoff(input: HandoffInput, requestId: string, idempotencyKey: string): Promise<HandoffReceipt> {
    await this.ensureSession();
    const r = await this.send("/public/v1/evidox/handoffs", { session_token: this.token, request_id: requestId, ...input }, { "Idempotency-Key": idempotencyKey });
    const j = r.json;
    if (r.status === 202 && j?.state === "accepted" && typeof j.case_reference === "string" && /^EVX-CASE-[A-Z0-9]+$/.test(j.case_reference))
      return { case_reference: j.case_reference, state: "accepted", correlation_id: String(j.correlation_id ?? "") };
    if (r.status === 202) throw new EvidoxError("handoff_not_confirmed", 202, "unknown");
    this.fail(r);
  }
}

export const newId = (prefix: string) => `${prefix}${(globalThis.crypto?.randomUUID?.() ?? `${Date.now()}${Math.random()}`).replace(/[^A-Za-z0-9]/g, "").slice(0, 24)}`;
