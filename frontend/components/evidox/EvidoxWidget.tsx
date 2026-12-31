"use client";

// Public Evidox assistant widget: WF-01 welcome, WF-02 verified answer with citations, WF-03 boundary / human handoff,
// WF-04 narrow-screen reflow (the panel becomes full-width below 640px). BLD-018 / BLD-019 / BLD-020 (UI) / BLD-022 (UI).
// Self-contained: imports nothing from the tenant application. Renders nothing unless explicitly enabled by build config.
import { useCallback, useEffect, useId, useMemo, useReducer, useRef, useState } from "react";
import { AlertCircle, ArrowRight, BadgeCheck, CalendarCheck, CheckCircle2, Copy, History, Maximize2, Minimize2, SquarePen, Trash2, ExternalLink, FileText, Info, Loader2, MessageCircle, Minus, Send, ShieldCheck, Database, ThumbsDown, ThumbsUp, X } from "lucide-react";
import { ZoikoTile } from "./ZoikoMark";
import { useSpeechInput, useSpeechOutput } from "@/lib/voice/voice";
import { ListenButton, MicButton, VoiceStatus } from "@/components/voice/VoiceControls";
import { initial, reduce, type Msg } from "@/lib/evidox/conversation";
import {
  EvidoxClient, EvidoxError, ERROR_COPY, HANDOFF_TOPICS, MAX_HANDOFF_MESSAGE_CHARS, MAX_QUESTION_CHARS, newId,
  type Answer, type HandoffTopic,
} from "@/lib/evidox/evidox";

// Next.js inlines NEXT_PUBLIC_* only where the literal `process.env.NAME` appears: never alias process.env (it is undefined in the browser).
const ENABLED = process.env.NEXT_PUBLIC_EVIDOX_ENABLED === "true" && !!process.env.NEXT_PUBLIC_EVIDOX_API_BASE;
const NAME = process.env.NEXT_PUBLIC_EVIDOX_NAME || "Zoiko Assure Assistant";                // D-02: neutral label until the Evidox name is cleared
const NOTICE_VERSION = process.env.NEXT_PUBLIC_EVIDOX_NOTICE_VERSION || "";
const NOTICE_URL = process.env.NEXT_PUBLIC_EVIDOX_NOTICE_URL || "";
const CONTACT_URL = process.env.NEXT_PUBLIC_EVIDOX_CONTACT_URL || "";
const HOSTS = (process.env.NEXT_PUBLIC_EVIDOX_CITATION_HOSTS || "").split(",").map((h) => h.trim().toLowerCase()).filter(Boolean);
/** The visitor-facing wording below is DRAFT until Legal/Privacy/Product approve it (D-08). A production build refuses to
 *  show it unless NEXT_PUBLIC_EVIDOX_COPY_APPROVED=true is set by the release process. */
const COPY_APPROVED = process.env.NEXT_PUBLIC_EVIDOX_COPY_APPROVED === "true";
const PRODUCTION = process.env.NEXT_PUBLIC_EVIDOX_ENV === "production";

const STARTERS = [
  { label: "Find applicable obligations", q: "How does applicability get assessed?", icon: FileText },
  { label: "Explore verifiable evidence", q: "How is evidence traceability intended to work?", icon: Database },
  { label: "Govern AI & agents", q: "How does Zoiko Assure use AI?", icon: ShieldCheck },
  { label: "Book a guided demo", q: "How can I request a product demonstration?", icon: CalendarCheck },   // the answer offers the contact form only if the server can take it
] as const;
const REASONS = [["missing_detail", "Missing detail"], ["incorrect", "Incorrect"], ["unclear", "Unclear"], ["unrelated", "Unrelated"]] as const;

// Reserved example domains are stand-ins in a draft corpus: name the source, but never send a visitor to a dead link.
const PLACEHOLDER_URL = /^https:\/\/([^/]*\.)?example\.(com|org|net)(\/|$)/;
const focusRing = "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0f766e]";
const btn = `inline-flex min-h-11 items-center justify-center gap-2 rounded-lg px-4 text-sm font-medium ${focusRing} disabled:cursor-not-allowed disabled:opacity-60`;
const primary = `${btn} bg-navy-700 text-white hover:bg-navy-800`;
const accent = `${btn} bg-[#b45f12] text-white hover:bg-[#9a500e]`;   // darker than the brand orange so white text stays above 4.5:1
const secondary = `${btn} border border-slate-300 bg-white text-slate-800 hover:bg-slate-50`;

/** `docked` (the public home page): the panel opens beside the page on wide screens instead of waiting behind the launcher. */
export default function EvidoxWidget({ docked = false }: { docked?: boolean }) {
  if (!ENABLED || (PRODUCTION && !COPY_APPROVED)) return null;
  return <Panel docked={docked} />;
}

function Panel({ docked }: { docked: boolean }) {
  const [open, setOpen] = useState(false);
  const [wide, setWide] = useState(false);
  const [big, setBig] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  useEffect(() => { if (docked && window.matchMedia("(min-width: 1024px)").matches) { setOpen(true); setWide(true); } }, [docked]);
  const [s, dispatch] = useReducer(reduce, initial);
  const [draft, setDraft] = useState("");
  const dictBase = useRef("");
  const spoken = (t: string) => (dictBase.current ? dictBase.current + " " : "") + t;
  const voiceAsk = useRef<string | null>(null);                 // the request asked by voice: its answer is read aloud
  const hidden = useRef(true);
  hidden.current = !open;
  // a spoken question is sent as soon as the person stops talking
  const mic = useSpeechInput({ lang: "en-GB", onText: (t) => setDraft(spoken(t)), onDone: (t) => send(spoken(t), true) });
  const voice = useSpeechOutput("en-GB");
  const autoRef = useRef(false);
  autoRef.current = voice.auto;
  const toggleMic =() => { if (!mic.listening) { voice.cancel(); dictBase.current = draft.trim(); } mic.toggle(); };
  const launcher = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const client = useMemo(() => new EvidoxClient({ base: process.env.NEXT_PUBLIC_EVIDOX_API_BASE!, locale: "en-GB", page: "public-other", allowedHosts: HOSTS }), []);

  useEffect(() => { if (open) input.current?.focus(); }, [open]);
  useEffect(() => { log.current?.scrollTo({ top: log.current.scrollHeight }); }, [s.messages.length, s.phase]);
  const minimise = () => { mic.cancel(); voice.cancel(); voiceAsk.current = null; setOpen(false); launcher.current?.focus(); };      // keeps the conversation
  const close = () => { mic.cancel(); voice.cancel(); voiceAsk.current = null; dispatch({ type: "RESET" }); setDraft(""); setShowHistory(false); setOpen(false); launcher.current?.focus(); };   // next open: welcome screen
  /** Leave the current chat (for a new one, or an earlier one): stop voice, clear the draft, return to the conversation. */
  const switchTo = (action: { type: "NEW_CHAT" } | { type: "OPEN_CHAT"; chatId: string }) => {
    mic.cancel(); voice.cancel(); dispatch(action); setDraft(""); setShowHistory(false); input.current?.focus();
  };

  // A press anywhere outside the panel minimises it (the conversation is kept). Not while a contact form holds typed details,
  // which minimising would lose. The page's own scrollbar does not count.
  const panel = useRef<HTMLDivElement>(null);
  const minimiseRef = useRef(minimise);
  minimiseRef.current = minimise;
  const formOpen = s.handoff.step !== "closed" && s.handoff.step !== "accepted";
  useEffect(() => {
    if (!open || formOpen) return;
    const outside = (e: PointerEvent) => {
      if (e.clientX >= document.documentElement.clientWidth || (panel.current && e.composedPath().includes(panel.current))) return;
      minimiseRef.current();
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open, formOpen]);

  // Scrolling over the panel never moves the page behind it: the wheel or finger only scrolls a list or box inside the panel
  // that still has somewhere to go; otherwise (header, footer, short chat, top or bottom reached) it does nothing.
  useEffect(() => {
    const root = panel.current;
    if (!open || !root) return;
    const canScroll = (from: EventTarget | null, dy: number) => {
      for (let el = from instanceof Element ? from : null; el && el !== root; el = el.parentElement) {
        if (el.scrollHeight <= el.clientHeight || !/auto|scroll/.test(getComputedStyle(el).overflowY)) continue;
        if (dy < 0 ? el.scrollTop > 0 : el.scrollTop + el.clientHeight < el.scrollHeight - 1) return true;
      }
      return false;
    };
    const wheel = (e: WheelEvent) => { if (!e.ctrlKey && e.deltaY && !canScroll(e.target, e.deltaY)) e.preventDefault(); };   // ctrl = zoom
    let y = 0;
    const start = (e: TouchEvent) => { y = e.touches[0].clientY; };
    const move = (e: TouchEvent) => {
      if (e.touches.length !== 1) return;                                                                                      // pinch zoom
      const dy = y - e.touches[0].clientY;
      y = e.touches[0].clientY;
      if (dy && e.cancelable && !canScroll(e.target, dy)) e.preventDefault();
    };
    root.addEventListener("wheel", wheel, { passive: false });
    root.addEventListener("touchstart", start, { passive: true });
    root.addEventListener("touchmove", move, { passive: false });
    return () => { root.removeEventListener("wheel", wheel); root.removeEventListener("touchstart", start); root.removeEventListener("touchmove", move); };
  }, [open]);

  const run = useCallback(async (requestId: string, text: string) => {
    try {
      const answer = await client.ask(text, requestId);
      const id = newId("m_");
      dispatch({ type: "ANSWER", id, requestId, answer });
      if (!hidden.current && (autoRef.current || voiceAsk.current === requestId)) voice.speak(id, answer.answer_text);
    } catch (e) {
      const err = e instanceof EvidoxError ? e : new EvidoxError("unknown", 0);
      dispatch({ type: "FAIL", requestId, code: err.code, retryable: err.retryable, retryAfterSec: err.retryAfterSec });
    }
  }, [client, voice.speak]);   // eslint-disable-line react-hooks/exhaustive-deps

  const send = (text: string, byVoice = false) => {
    const t = text.trim();
    if (!t || t.length > MAX_QUESTION_CHARS || s.phase === "sending") return;
    mic.cancel(); voice.cancel(); setShowHistory(false);
    const requestId = newId("evx_req_");
    voiceAsk.current = byVoice ? requestId : null;
    dispatch({ type: "SEND", id: newId("m_"), requestId, text: t });
    setDraft("");
    void run(requestId, t);
  };
  const retry = () => { if (s.pending) { dispatch({ type: "RETRY" }); void run(s.pending.requestId, s.pending.text); } };   // same request id

  if (!open) {
    return (
      <button ref={launcher} type="button" onClick={() => setOpen(true)} aria-label={`Open ${NAME}`} aria-haspopup="dialog"
        className={`za-ring fixed bottom-5 right-5 z-50 inline-flex h-16 w-16 items-center justify-center rounded-full bg-white shadow-xl ring-1 ring-slate-200 transition hover:-translate-y-0.5 hover:shadow-2xl ${focusRing}`}>
        <span className="za-float"><ZoikoTile className="h-12 w-12" /></span>
      </button>
    );
  }
  const welcome = s.messages.length === 0;
  const over = draft.length > MAX_QUESTION_CHARS;
  const busy = s.phase === "sending" || s.handoff.step === "submitting" || s.handoff.step === "unknown";
  const tool = `${btn} w-9 shrink-0 !px-0 text-slate-700 hover:bg-slate-100`;   // five of these share the top bar
  const shell = docked && wide
    ? `za-panel-in fixed bottom-4 right-4 top-[93px] z-[var(--za-chat-z,50)] flex flex-col rounded-2xl border border-slate-200 bg-white text-slate-900 shadow-2xl ${big ? "w-[min(62vw,56rem)]" : "w-[min(40vw,38rem)]"}`
    : `za-panel-in fixed inset-0 z-[var(--za-chat-z,50)] flex flex-col bg-white text-slate-900 shadow-2xl sm:inset-auto sm:bottom-4 sm:right-4 sm:rounded-2xl sm:border sm:border-slate-200 ${big ? "sm:h-[calc(100vh-2rem)] sm:w-[min(56rem,calc(100vw-2rem))]" : "sm:h-[min(40rem,calc(100vh-2rem))] sm:w-[24rem]"}`;
  return (
    <div ref={panel} role="dialog" aria-modal="false" aria-labelledby={titleId}
      onKeyDown={(e) => { if (e.key !== "Escape") return; if (showHistory) setShowHistory(false); else minimise(); }}
      className={shell}>
      <header className="flex items-center gap-0.5 border-b border-slate-200 py-3 pl-3 pr-2 sm:rounded-t-2xl">
        <ZoikoTile className="mr-1.5 h-10 w-10 shrink-0" />
        <div className="min-w-0 flex-1">
          <h2 id={titleId} className="break-words text-base font-semibold leading-tight text-navy-900">{NAME}</h2>
          <p className="text-xs text-slate-600">AI assistant · Public guidance</p>
        </div>
        <button type="button" onClick={() => switchTo({ type: "NEW_CHAT" })} disabled={busy || (welcome && !showHistory)} aria-label="New chat" title="New chat" className={tool}><SquarePen className="h-5 w-5" aria-hidden /></button>
        <button type="button" onClick={() => setShowHistory((v) => !v)} aria-expanded={showHistory} aria-label={showHistory ? "Back to chat" : "Chat history"} title={showHistory ? "Back to chat" : "Chat history"} className={`${tool} ${showHistory ? "bg-slate-100 text-navy-700" : ""}`}><History className="h-5 w-5" aria-hidden /></button>
        <button type="button" onClick={minimise} aria-label="Minimise assistant" className={tool}><Minus className="h-5 w-5" aria-hidden /></button>
        {/* below 640px the panel already fills the screen, so there is nothing to maximise */}
        <button type="button" onClick={() => setBig((v) => !v)} aria-label={big ? "Restore assistant size" : "Maximise assistant"} title={big ? "Restore size" : "Maximise"} className={`${tool} max-sm:hidden`}>{big ? <Minimize2 className="h-5 w-5" aria-hidden /> : <Maximize2 className="h-5 w-5" aria-hidden />}</button>
        <button type="button" onClick={close} aria-label="Close assistant" className={tool}><X className="h-5 w-5" aria-hidden /></button>
      </header>

      {showHistory && (
        <section aria-label="Chat history" className="flex-1 overscroll-contain overflow-y-auto px-4 py-3">
          <p className="text-xs text-slate-600">Earlier chats are kept only while this page stays open. Reloading or closing the page removes them.</p>
          {s.history.length === 0 ? <p className="mt-3 text-sm text-slate-700">No earlier chats yet.</p> : (
            <ul className="mt-3 space-y-2">
              {s.history.map((c) => (
                <li key={c.id} className="flex items-center gap-1 rounded-xl border border-slate-200">
                  <button type="button" onClick={() => switchTo({ type: "OPEN_CHAT", chatId: c.id })} disabled={busy} className={`min-h-11 min-w-0 flex-1 truncate rounded-xl px-3 py-2 text-left text-sm text-slate-900 hover:bg-slate-50 disabled:opacity-60 ${focusRing}`}>{c.title}</button>
                  <button type="button" onClick={() => dispatch({ type: "DELETE_CHAT", chatId: c.id })} aria-label={`Delete chat: ${c.title}`} title="Delete chat" className={`${btn} min-w-11 !px-0 text-slate-600 hover:bg-slate-100`}><Trash2 className="h-4 w-4" aria-hidden /></button>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      <div ref={log} role="log" aria-live="polite" aria-relevant="additions" aria-label="Conversation" className={showHistory ? "hidden" : "flex-1 overscroll-contain space-y-3 overflow-y-auto px-4 py-3"}>
        {welcome && (
          <section aria-label="Welcome">
            <p className="za-rise text-3xl font-bold leading-tight text-navy-900">Welcome to Zoiko Assure.</p>
            <p className="za-rise text-3xl font-bold leading-tight text-[#d46c00]" style={{ "--d": "90ms" } as React.CSSProperties}>How can I help?</p>
            <p className="mt-2 text-sm text-slate-700">Explore regulatory applicability, evidence-backed assurance and AI governance, using approved public information. I can&apos;t access any organisation&apos;s records or decide whether a regulation applies to you.</p>
            <ul className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
              {STARTERS.map(({ label, q, icon: Icon }) => (
                <li key={label} className="za-rise" style={{ "--d": `${120 + STARTERS.findIndex((x) => x.label === label) * 90}ms` } as React.CSSProperties}>
                  <button type="button" onClick={() => send(q)} className={`flex h-full min-h-28 w-full flex-col items-start gap-2 rounded-xl border border-slate-200 bg-white p-3 text-left text-[13px] font-medium text-slate-900 hover:-translate-y-1 hover:border-navy-300 hover:bg-slate-50 hover:shadow-md ${focusRing}`}>
                    <Icon className="h-6 w-6 text-navy-700" aria-hidden />{label}<ArrowRight className="mt-auto h-4 w-4 text-[#b45f12]" aria-hidden />
                  </button>
                </li>
              ))}
            </ul>
            <p className="mt-3 flex gap-2 rounded-lg bg-slate-50 p-2 text-xs text-slate-700"><Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden /><span>Please don&apos;t share passwords, keys or confidential data.{!COPY_APPROVED && " (Draft wording pending approval.)"}</span></p>
          </section>
        )}
        {s.messages.map((m, i) => <Message key={m.id} voice={voice} m={m} s={s} client={client} dispatch={dispatch} latest={i === s.messages.length - 1 && s.phase !== "sending"} onAsk={send} onHandoff={() => dispatch({ type: "HANDOFF_OPEN", idempotencyKey: newId("idem-") + newId("k"), requestId: newId("evx_req_") })} />)}
        {s.phase === "sending" && <p className="za-msg-in flex items-center gap-3 text-sm text-slate-600" role="status"><ZoikoTile className="h-8 w-8" /><span className="inline-flex items-center gap-1 rounded-2xl bg-slate-100 px-3 py-2 text-navy-700" aria-hidden><span className="za-dot" /><span className="za-dot" style={{ "--d": "150ms" } as React.CSSProperties} /><span className="za-dot" style={{ "--d": "300ms" } as React.CSSProperties} /></span><span>Checking approved sources…</span></p>}
        {s.phase === "error" && s.error && (
          <div role="alert" className="rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-900">
            <p className="flex gap-2"><AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />{ERROR_COPY[s.error.code]}</p>
            {s.error.retryable && <button type="button" onClick={retry} className={`${secondary} mt-2`}>Try again</button>}
            <ContactLine />
          </div>
        )}
        {s.handoff.step !== "closed" && <HandoffPanel s={s} client={client} dispatch={dispatch} />}
      </div>

      <form onSubmit={(e) => { e.preventDefault(); send(draft); }} className="border-t border-slate-200 p-3">
        <label htmlFor={`${titleId}-q`} className="sr-only">Your question</label>
        <textarea id={`${titleId}-q`} ref={input} value={draft} onChange={(e) => setDraft(e.target.value)} rows={2} aria-describedby={`${titleId}-count`} aria-invalid={over}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(draft); } }}
          placeholder="Ask about compliance, evidence or AI governance…" className={`w-full resize-none rounded-xl border border-slate-300 p-3 text-sm ${focusRing}`} />
        <div className="mt-2 flex items-center justify-between gap-2">
          <span id={`${titleId}-count`} className={`text-xs ${over ? "font-medium text-red-700" : "text-slate-600"}`}>{draft.length.toLocaleString("en-GB")} / {MAX_QUESTION_CHARS.toLocaleString("en-GB")}{over && " – too long"}</span>
          <div className="flex items-center gap-2">
            <MicButton supported={mic.supported} listening={mic.listening} onToggle={toggleMic} disabled={s.phase === "sending"} />
            <button type="submit" disabled={!draft.trim() || over || s.phase === "sending"} aria-label="Send" className={`${accent} !rounded-full !px-0 h-12 w-12 transition hover:scale-105`}><Send className="h-5 w-5" aria-hidden /></button>
          </div>
        </div>
        <VoiceStatus listening={mic.listening} error={mic.error} />
        <p className="mt-2 text-center text-[11px] text-slate-600">AI-generated guidance · Not legal advice · Human support available</p>
      </form>
    </div>
  );
}

function ContactLine() {
  return CONTACT_URL ? <p className="mt-2"><a className={`underline ${focusRing}`} href={CONTACT_URL} rel="noopener noreferrer">Contact the Zoiko Assure team</a></p>
    : <p className="mt-2">Please use the contact details published on the Zoiko Assure website.</p>;
}

function Message({ m, s, client, dispatch, onHandoff, latest, onAsk, voice }: { voice: ReturnType<typeof useSpeechOutput>; latest: boolean; onAsk: (q: string) => void; m: Msg; s: ReturnType<typeof reduce>; client: EvidoxClient; dispatch: React.Dispatch<any>; onHandoff: () => void }) {
  if (m.role === "user") return <div className="za-msg-in ml-auto max-w-[85%] rounded-2xl rounded-br-sm bg-[#e3ecfb] px-3 py-2 text-sm text-slate-900"><span className="sr-only">You said: </span><p className="whitespace-pre-wrap break-words">{m.text}</p></div>;
  const a: Answer = m.answer;
  const tone = a.answer_kind === "boundary" ? "border-amber-400 bg-amber-50" : a.answer_kind === "unavailable" ? "border-slate-300 bg-slate-50" : "border-slate-200 bg-white";
  return (
    <div className="za-msg-in flex gap-2">
    <ZoikoTile className="mt-1 h-9 w-9" />
    <article className={`min-w-0 max-w-[92%] rounded-2xl rounded-bl-sm border px-3 py-2 text-sm ${tone}`} aria-label={`${NAME} reply`}>
      <p className="whitespace-pre-wrap break-words">{a.answer_text}</p>
      <ListenButton supported={voice.supported} speaking={voice.speakingId === m.id} onSpeak={() => voice.speak(m.id, a.answer_text)} onStop={voice.cancel} />
      {a.citations.length > 0 && (
        <div className="mt-2 border-t border-slate-200 pt-2">
          <p className="text-xs font-medium text-slate-700">Sources</p>
          <ul className="mt-1 space-y-1">
            {a.citations.map((c) => (
              <li key={c.citation_id} className="text-xs">
                {PLACEHOLDER_URL.test(c.url) ? <span className="text-slate-700">{c.label} (revision {c.source_revision})</span> : <a href={c.url} target="_blank" rel="noopener noreferrer nofollow" className={`inline-flex min-h-6 items-center gap-1 break-all text-navy-700 underline ${focusRing}`}>
                  {c.label}<span className="text-slate-600"> (revision {c.source_revision})</span><ExternalLink className="h-3 w-3 shrink-0" aria-hidden /><span className="sr-only"> opens in a new tab</span>
                </a>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {a.citations.length > 0 && <p className="mt-2 flex items-center gap-1 text-xs text-slate-700"><BadgeCheck className="h-4 w-4 text-navy-700" aria-hidden />Verified source: {a.citations[0].label}</p>}
      {a.safe_actions.includes("offer_handoff") && NOTICE_VERSION && s.handoff.step === "closed" &&
        <button type="button" onClick={onHandoff} className={`${accent} mt-2 min-h-11`}>Speak to an expert <ArrowRight className="h-4 w-4" aria-hidden /></button>}
      {a.safe_actions.includes("show_contact_details") && <div className="mt-2 text-xs text-slate-800"><ContactLine /></div>}
      {latest && a.suggestions.length > 0 && (
        <div className="mt-3 border-t border-slate-200 pt-2">
          <p className="text-xs font-medium text-slate-700">You could also ask</p>
          <ul className="mt-1.5 flex flex-col items-start gap-1.5">
            {a.suggestions.map((q, i) => (
              <li key={q} className="za-rise" style={{ "--d": `${i * 80}ms` } as React.CSSProperties}>
                <button type="button" onClick={() => onAsk(q)} className={`inline-flex min-h-11 items-center gap-1.5 rounded-full border border-navy-200 bg-white px-3 py-1.5 text-left text-xs font-medium text-navy-800 transition hover:-translate-y-0.5 hover:border-navy-400 hover:bg-navy-50 hover:shadow-sm ${focusRing}`}>
                  {q}<ArrowRight className="h-3 w-3 shrink-0 text-[#b45f12]" aria-hidden />
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {a.response_id && <Feedback id={a.response_id} s={s} client={client} dispatch={dispatch} text={a.answer_text} />}
    </article>
    </div>
  );
}

function Feedback({ id, s, client, dispatch, text }: { text: string; id: string; s: ReturnType<typeof reduce>; client: EvidoxClient; dispatch: React.Dispatch<any> }) {
  const [asking, setAsking] = useState(false);
  const [err, setErr] = useState(false);
  const done = s.rated[id];
  const rate = async (rating: "helpful" | "not_helpful", reason?: string) => {
    setErr(false);
    try { await client.feedback(id, rating, reason); dispatch({ type: "RATED", responseId: id, rating }); setAsking(false); } catch { setErr(true); }
  };
  const [copied, setCopied] = useState(false);
  const copy = async () => { try { await navigator.clipboard.writeText(text); setCopied(true); setTimeout(() => setCopied(false), 1500); } catch { /* clipboard unavailable */ } };
  if (done) return <p className="mt-2 text-xs text-slate-700" role="status">Thanks for your feedback.</p>;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-1 text-xs text-slate-700">
      <span id={`fb-${id}`}>Was this helpful?</span>
      <button type="button" aria-labelledby={`fb-${id} fb-y-${id}`} id={`fb-y-${id}`} onClick={() => rate("helpful")} className={`${secondary} min-h-11 px-3`}><ThumbsUp className="h-4 w-4" aria-hidden /><span className="sr-only">Yes</span></button>
      <button type="button" aria-labelledby={`fb-${id} fb-n-${id}`} id={`fb-n-${id}`} aria-expanded={asking} onClick={() => setAsking((v) => !v)} className={`${secondary} min-h-11 px-3`}><ThumbsDown className="h-4 w-4" aria-hidden /><span className="sr-only">No</span></button>
      <button type="button" onClick={copy} aria-label={copied ? "Copied" : "Copy answer"} className={`${secondary} min-h-11 px-3`}>{copied ? <CheckCircle2 className="h-4 w-4 text-emerald-700" aria-hidden /> : <Copy className="h-4 w-4" aria-hidden />}</button>
      {asking && <div role="group" aria-label="What was wrong?" className="flex w-full flex-wrap gap-1">{REASONS.map(([v, l]) => <button key={v} type="button" onClick={() => rate("not_helpful", v)} className={`${secondary} min-h-11 px-3`}>{l}</button>)}</div>}
      {err && <span role="alert" className="text-red-700">Couldn&apos;t send feedback. Try again.</span>}
    </div>
  );
}

function HandoffPanel({ s, client, dispatch }: { s: ReturnType<typeof reduce>; client: EvidoxClient; dispatch: React.Dispatch<any> }) {
  const h = s.handoff;
  const id = useId();
  const [f, setF] = useState({ email: "", name: "", topic: "demo_request" as HandoffTopic, message: "", ack: false });
  const first = useRef<HTMLInputElement>(null);
  useEffect(() => { if (h.step === "form") first.current?.focus(); }, [h.step]);
  const emailOk = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(f.email.trim());
  const canSend = emailOk && f.ack && f.message.length <= MAX_HANDOFF_MESSAGE_CHARS && !!NOTICE_VERSION;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSend || !h.idempotencyKey || !h.requestId) return;
    dispatch({ type: "HANDOFF_SUBMIT" });
    try {
      const r = await client.handoff({ contact_email: f.email.trim(), ...(f.name.trim() ? { name: f.name.trim() } : {}), topic: f.topic,
        ...(f.message.trim() ? { visitor_message: f.message.trim() } : {}), privacy_notice_version: NOTICE_VERSION }, h.requestId, h.idempotencyKey);
      dispatch({ type: "HANDOFF_ACCEPTED", caseRef: r.case_reference });
    } catch (e) {
      const err = e instanceof EvidoxError ? e : new EvidoxError("handoff_not_confirmed", 0, "unknown");
      dispatch({ type: "HANDOFF_FAILED", code: err.code, unknownOutcome: err.outcome === "unknown" });
    }
  };

  if (h.step === "accepted")
    return (
      <section role="status" aria-label="Contact request" className="rounded-lg border border-emerald-400 bg-emerald-50 p-3 text-sm text-emerald-950">
        <p className="flex gap-2 font-medium"><CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />Request received</p>
        <p className="mt-1">Your reference is <strong className="font-mono">{h.caseRef}</strong>. This confirms we have received your request; a member of the team will follow up.</p>
        <button type="button" onClick={() => dispatch({ type: "HANDOFF_CLOSE" })} className={`${secondary} mt-2`}>Close</button>
      </section>
    );
  const busy = h.step === "submitting";
  return (
    <section aria-label="Contact the team" className="rounded-lg border border-slate-300 bg-white p-3 text-sm">
      <h3 className="font-semibold">Contact the team</h3>
      <p className="mt-1 text-xs text-slate-700">Only share what the team needs to reply. Please don&apos;t include passwords, keys, card numbers or confidential records.</p>
      {h.error && <p role="alert" className="mt-2 flex gap-2 rounded bg-red-50 p-2 text-red-900"><AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />{ERROR_COPY[h.error]}{h.step === "unknown" && " Sending again is safe: it will not create a second request."}</p>}
      <form onSubmit={submit} className="mt-2 space-y-2" noValidate>
        <div><label htmlFor={`${id}-e`} className="block font-medium">Email address <span aria-hidden>*</span></label>
          <input ref={first} id={`${id}-e`} type="email" autoComplete="email" required value={f.email} onChange={(e) => setF({ ...f, email: e.target.value })} disabled={busy}
            aria-invalid={f.email !== "" && !emailOk} className={`mt-1 min-h-11 w-full rounded-lg border border-slate-400 px-2 ${focusRing}`} /></div>
        <div><label htmlFor={`${id}-n`} className="block font-medium">Name (optional)</label>
          <input id={`${id}-n`} type="text" autoComplete="name" maxLength={80} value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} disabled={busy} className={`mt-1 min-h-11 w-full rounded-lg border border-slate-400 px-2 ${focusRing}`} /></div>
        <div><label htmlFor={`${id}-t`} className="block font-medium">Topic</label>
          <select id={`${id}-t`} value={f.topic} onChange={(e) => setF({ ...f, topic: e.target.value as HandoffTopic })} disabled={busy} className={`mt-1 min-h-11 w-full rounded-lg border border-slate-400 px-2 ${focusRing}`}>
            {HANDOFF_TOPICS.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}</select></div>
        <div><label htmlFor={`${id}-m`} className="block font-medium">Message (optional)</label>
          <textarea id={`${id}-m`} rows={3} value={f.message} onChange={(e) => setF({ ...f, message: e.target.value })} disabled={busy} aria-describedby={`${id}-mc`} className={`mt-1 w-full rounded-lg border border-slate-400 p-2 ${focusRing}`} />
          <span id={`${id}-mc`} className={`text-xs ${f.message.length > MAX_HANDOFF_MESSAGE_CHARS ? "font-medium text-red-700" : "text-slate-600"}`}>{f.message.length} / {MAX_HANDOFF_MESSAGE_CHARS}</span></div>
        <div className="flex items-start gap-2"><input id={`${id}-a`} type="checkbox" checked={f.ack} onChange={(e) => setF({ ...f, ack: e.target.checked })} disabled={busy} className={`mt-1 h-5 w-5 ${focusRing}`} />
          <label htmlFor={`${id}-a`}>I have read the {NOTICE_URL ? <a href={NOTICE_URL} target="_blank" rel="noopener noreferrer" className={`underline ${focusRing}`}>privacy notice<span className="sr-only"> (opens in a new tab)</span></a> : "privacy notice"} (version {NOTICE_VERSION || "unavailable"}) and want the team to contact me at this address.</label></div>
        <div className="flex gap-2">
          <button type="submit" disabled={!canSend || busy} className={primary}>{busy ? <><Loader2 className="h-4 w-4 animate-spin" aria-hidden /> Sending…</> : h.step === "unknown" || h.step === "failed" ? "Send again" : "Send request"}</button>
          <button type="button" onClick={() => dispatch({ type: "HANDOFF_CLOSE" })} disabled={busy || h.step === "unknown"} className={secondary}>Cancel</button>
        </div>
      </form>
    </section>
  );
}
