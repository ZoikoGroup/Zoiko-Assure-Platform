// Assure Copilot (signed-in assistant) contract and output hardening. Pure TypeScript, no React, so Node can test it.
// The server is authoritative; this file only refuses to render anything outside the frozen envelope.

export const ANSWER_KINDS = ["answer", "clarify", "refuse", "unavailable"] as const;
export type CopilotKind = (typeof ANSWER_KINDS)[number];
export type CopilotCitation = { kind: string; id: string; label: string; path: string };
export type CopilotTurn = { kind: CopilotKind; text: string; citations: CopilotCitation[]; asOf: string | null; disclosure: string; degraded: boolean; suggestions: string[] };

export const MAX_TEXT = 1000;
export const FALLBACK_TEXT = "The assistant could not give a reliable answer just now. Please open the screens directly.";
const MAX_ANSWER = 6000;
const MAX_CITATIONS = 12;
const MAX_SUGGESTIONS = 3;

/** In-app links only: one leading slash, plain path characters, no scheme, host, backslash, dot-segment or query. */
export function safeAppPath(p: unknown): string | null {
  if (typeof p !== "string" || p.length === 0 || p.length > 200) return null;
  if (!/^\/[A-Za-z0-9_\-./%]*$/.test(p) || p.startsWith("//") || p.includes("..")) return null;
  return p;
}

const str = (v: unknown, max: number): string | null => (typeof v === "string" && v.trim().length > 0 && v.length <= max ? v : null);

export function normaliseTurn(raw: any): CopilotTurn {
  const bad: CopilotTurn = { kind: "unavailable", text: FALLBACK_TEXT, citations: [], asOf: null, disclosure: "", degraded: true, suggestions: [] };
  if (!raw || typeof raw !== "object") return bad;
  const kind = (ANSWER_KINDS as readonly string[]).includes(raw.answer_kind) ? (raw.answer_kind as CopilotKind) : null;
  const text = str(raw.answer_text, MAX_ANSWER);
  if (!kind || !text) return bad;
  const citations: CopilotCitation[] = [];
  for (const c of Array.isArray(raw.citations) ? raw.citations.slice(0, MAX_CITATIONS) : []) {
    const path = safeAppPath(c?.path), label = str(c?.label, 200), id = str(c?.id, 80), k = str(c?.kind, 40);
    if (path && label && id && k) citations.push({ kind: k, id, label, path });   // an unsafe or malformed citation is dropped, not shown
  }
  const asOf = typeof raw.as_of?.recorded_at === "string" ? raw.as_of.recorded_at.slice(0, 40) : null;
  const suggestions: string[] = [];
  for (const q of Array.isArray(raw.suggestions) ? raw.suggestions : []) {
    const t = typeof q === "string" ? q.trim() : "";
    if (t && t.length <= MAX_TEXT && !suggestions.includes(t) && suggestions.length < MAX_SUGGESTIONS) suggestions.push(t);   // plain text only; sent back as an ordinary question
  }
  return { kind, text, citations, asOf, disclosure: typeof raw.disclosure === "string" ? raw.disclosure.slice(0, 400) : "", degraded: false, suggestions };
}

export function newRequestId(): string {
  const c = (globalThis as any).crypto;
  const rnd = c?.randomUUID ? c.randomUUID().replace(/-/g, "") : Array.from({ length: 32 }, () => Math.floor(Math.random() * 16).toString(16)).join("");
  return "cpl_req_" + rnd;
}

export function errorCopy(status: number | undefined): string {
  if (status === 429) return "You are asking quickly. Please wait a moment and try again.";
  if (status === 404 || status === 403) return "The assistant is not available for your account.";
  return FALLBACK_TEXT;
}

// ---- conversation state: one question in flight, bounded, memory only --------------------------------------------------------------
export type Msg = { id: string; from: "you" | "assistant"; text: string; turn?: CopilotTurn };
export type State = { msgs: Msg[]; pending: string | null };
export const MAX_MESSAGES = 40;
export const initial: State = { msgs: [], pending: null };
export type Action = { type: "ask"; id: string; text: string } | { type: "answered"; id: string; turn: CopilotTurn } | { type: "failed"; id: string; text: string } | { type: "clear" } | { type: "load"; msgs: Msg[] };

export function reduce(s: State, a: Action): State {
  const cap = (m: Msg[]) => m.slice(-MAX_MESSAGES);
  switch (a.type) {
    case "ask":
      if (s.pending || !a.text.trim() || a.text.length > MAX_TEXT) return s;
      return { msgs: cap([...s.msgs, { id: a.id, from: "you", text: a.text }]), pending: a.id };
    case "answered":
      if (s.pending !== a.id) return s;                                   // stale or duplicate answer
      return { msgs: cap([...s.msgs, { id: a.id + "-a", from: "assistant", text: a.turn.text, turn: a.turn }]), pending: null };
    case "failed":
      if (s.pending !== a.id) return s;
      return { msgs: cap([...s.msgs, { id: a.id + "-e", from: "assistant", text: a.text }]), pending: null };
    case "clear":
      return initial;
    case "load":
      return s.pending ? s : { msgs: cap(a.msgs), pending: null };      // never swap the conversation under a question in flight
  }
}

// ---- chat history: this browser tab only (sessionStorage), per signed-in person, bounded --------------------------------------------
export type Chat = { id: string; title: string; updated: number; msgs: Msg[] };
export const MAX_CHATS = 20;
export const chatsKey = (actorId: string) => `za-copilot-chats:${actorId}`;
export const titleOf = (msgs: Msg[]) => { const t = (msgs.find((m) => m.from === "you")?.text ?? "New chat").replace(/\s+/g, " ").trim(); return t.length > 60 ? t.slice(0, 59) + "…" : t; };

/** Insert or replace a chat, newest first, bounded. A chat with no messages is never kept. */
export function upsertChat(chats: Chat[], c: Chat): Chat[] {
  const rest = chats.filter((x) => x.id !== c.id);
  return c.msgs.length === 0 ? rest : [c, ...rest].sort((a, b) => b.updated - a.updated).slice(0, MAX_CHATS);
}

/** Tolerant read: anything malformed is dropped, so a corrupted store can never break the panel. */
export function parseChats(raw: string | null): Chat[] {
  try {
    const v = JSON.parse(raw ?? "[]");
    if (!Array.isArray(v)) return [];
    return v.filter((c) => c && typeof c.id === "string" && typeof c.title === "string" && typeof c.updated === "number" && Array.isArray(c.msgs)
      && c.msgs.every((m: any) => m && typeof m.id === "string" && (m.from === "you" || m.from === "assistant") && typeof m.text === "string")).slice(0, MAX_CHATS);
  } catch { return []; }
}
