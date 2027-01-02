// Conversation and handoff state machine (Doc 01 flow; WF-01 welcome, WF-02 answer, WF-03 boundary/handoff). Pure: no I/O,
// so the truthfulness rules are testable. The handoff UI may say "received" ONLY after ACCEPTED carries a case reference.
import type { Answer, ErrorCode } from "./evidox";

export type Msg =
  | { id: string; role: "user"; text: string }
  | { id: string; role: "assistant"; answer: Answer };

export type HandoffStep = "closed" | "form" | "submitting" | "accepted" | "failed" | "unknown";
export type Chat = { id: string; title: string; messages: Msg[] };
export type State = {
  messages: Msg[];
  history: Chat[];                                         // earlier chats, newest first; memory only, gone on reload
  phase: "idle" | "sending" | "error";
  pending: { requestId: string; text: string } | null;     // the question in flight, kept so a retry resends the SAME request
  error: { code: ErrorCode; retryable: boolean; retryAfterSec: number | null } | null;
  handoff: { step: HandoffStep; caseRef: string | null; error: ErrorCode | null; idempotencyKey: string | null; requestId: string | null };
  rated: Record<string, "helpful" | "not_helpful">;
};

export type Action =
  | { type: "SEND"; id: string; requestId: string; text: string }
  | { type: "ANSWER"; id: string; requestId: string; answer: Answer }
  | { type: "FAIL"; requestId: string; code: ErrorCode; retryable: boolean; retryAfterSec?: number | null }
  | { type: "RETRY" }
  | { type: "HANDOFF_OPEN"; idempotencyKey: string; requestId: string }
  | { type: "HANDOFF_SUBMIT" }
  | { type: "HANDOFF_ACCEPTED"; caseRef: string }
  | { type: "HANDOFF_FAILED"; code: ErrorCode; unknownOutcome: boolean }
  | { type: "HANDOFF_CLOSE" }
  | { type: "RESET" }
  | { type: "NEW_CHAT" }
  | { type: "OPEN_CHAT"; chatId: string }
  | { type: "DELETE_CHAT"; chatId: string }
  | { type: "RATED"; responseId: string; rating: "helpful" | "not_helpful" };

export const MAX_MESSAGES = 60;
export const MAX_CHATS = 20;
export const initial: State = { messages: [], history: [], phase: "idle", pending: null, error: null,
  handoff: { step: "closed", caseRef: null, error: null, idempotencyKey: null, requestId: null }, rated: {} };

const cap = (m: Msg[]) => (m.length > MAX_MESSAGES ? m.slice(m.length - MAX_MESSAGES) : m);

const unconfirmed = (s: State) => s.handoff.step === "submitting" || s.handoff.step === "unknown";

/** The history with the current chat (if it has one) filed at the top, titled by its first question. */
function filed(s: State): Chat[] {
  const first = s.messages.find((m) => m.role === "user");
  if (!first || first.role !== "user") return s.history;
  return [{ id: s.messages[0].id, title: first.text.trim(), messages: s.messages }, ...s.history].slice(0, MAX_CHATS);
}
const fresh = (s: State, history: Chat[]): State => ({ ...initial, history, rated: s.rated });

export function reduce(s: State, a: Action): State {
  switch (a.type) {
    case "RESET":                                   // the visitor closed the assistant: next time it opens on the welcome screen
      return unconfirmed(s) ? s : fresh(s, filed(s));             // never drop the key of an unconfirmed contact request
    case "NEW_CHAT":                                // not while a reply or a contact request is in flight
      return s.phase === "sending" || unconfirmed(s) || !s.messages.length ? s : fresh(s, filed(s));
    case "OPEN_CHAT": {
      const chat = s.history.find((c) => c.id === a.chatId);
      if (!chat || s.phase === "sending" || unconfirmed(s)) return s;
      return { ...fresh(s, filed(s).filter((c) => c.id !== a.chatId)), messages: chat.messages };
    }
    case "DELETE_CHAT":
      return { ...s, history: s.history.filter((c) => c.id !== a.chatId) };
    case "SEND":
      if (s.phase === "sending" || !a.text.trim()) return s;                       // one question in flight at a time
      return { ...s, phase: "sending", error: null, pending: { requestId: a.requestId, text: a.text }, messages: cap([...s.messages, { id: a.id, role: "user", text: a.text }]) };
    case "ANSWER":
      if (s.phase !== "sending" || s.pending?.requestId !== a.requestId) return s;  // a stale or duplicate reply is ignored
      return { ...s, phase: "idle", pending: null, error: null, messages: cap([...s.messages, { id: a.id, role: "assistant", answer: a.answer }]) };
    case "FAIL":
      if (s.phase !== "sending" || s.pending?.requestId !== a.requestId) return s;
      return { ...s, phase: "error", error: { code: a.code, retryable: a.retryable, retryAfterSec: a.retryAfterSec ?? null } };
    case "RETRY":
      return s.phase === "error" && s.pending && s.error?.retryable ? { ...s, phase: "sending", error: null } : s;
    case "HANDOFF_OPEN":
      return s.handoff.step === "accepted" ? s : { ...s, handoff: { step: "form", caseRef: null, error: null, idempotencyKey: a.idempotencyKey, requestId: a.requestId } };
    case "HANDOFF_SUBMIT":
      return s.handoff.step === "form" || s.handoff.step === "failed" || s.handoff.step === "unknown" ? { ...s, handoff: { ...s.handoff, step: "submitting", error: null } } : s;
    case "HANDOFF_ACCEPTED":
      if (s.handoff.step !== "submitting" || !a.caseRef) return s;                 // success needs a real reference AND an in-flight submit
      return { ...s, handoff: { ...s.handoff, step: "accepted", caseRef: a.caseRef, error: null } };
    case "HANDOFF_FAILED":
      if (s.handoff.step !== "submitting") return s;
      return { ...s, handoff: { ...s.handoff, step: a.unknownOutcome ? "unknown" : "failed", error: a.code } };   // key kept: a retry is idempotent
    case "HANDOFF_CLOSE":
      // An unconfirmed (timed-out) or in-flight submit keeps its idempotency key: reopening and resending cannot create a second case.
      return s.handoff.step === "submitting" || s.handoff.step === "unknown" ? s : { ...s, handoff: { ...initial.handoff } };
    case "RATED":
      return s.rated[a.responseId] ? s : { ...s, rated: { ...s.rated, [a.responseId]: a.rating } };
  }
}
