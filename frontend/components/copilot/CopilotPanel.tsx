"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { useEffect, useReducer, useRef, useState } from "react";
import { ArrowRight, BadgeCheck, ExternalLink, FileText, Database, Loader2, History, MessageCircle, Minus, Send, ShieldCheck, SquarePen, Trash2, X } from "lucide-react";
import { ZoikoTile } from "@/components/evidox/ZoikoMark";
import { usePathname } from "next/navigation";
import { ApiError, api } from "@/lib/api";
import { useSpeechInput, useSpeechOutput } from "@/lib/voice/voice";
import { ListenButton, MicButton, VoiceStatus } from "@/components/voice/VoiceControls";
import { MAX_TEXT, chatsKey, errorCopy, initial, newRequestId, normaliseTurn, parseChats, reduce, titleOf, upsertChat, type Chat } from "@/lib/copilot/copilot";

/* Assure Copilot: the signed-in, read-only assistant. It restates records the person can already open, cites them with in-app
   links, and cannot change anything. Shown only when the server says it is enabled for this person (GET /copilot/status).
   Chat history lives in this browser tab only (sessionStorage, per person): closing the tab forgets it, and nothing is sent to or kept by the server. Text only: the answer is never interpreted as markup. */
const STARTERS = [
  { label: "What needs my attention today?", q: "What needs my attention today?", icon: ShieldCheck },
  { label: "Which obligations are failing or need review?", q: "Which obligations are failing or need review?", icon: FileText },
  { label: "Which evidence is stale?", q: "Which evidence is stale?", icon: Database },
  { label: "Show open issues and fact requests", q: "What open issues and fact requests do we have?", icon: ShieldCheck },
] as const;

export default function CopilotPanel({ actorId }: { actorId: string }) {
  const path = usePathname();
  const [enabled, setEnabled] = useState(false);
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [state, dispatch] = useReducer(reduce, initial);
  const logRef = useRef<HTMLDivElement>(null);
  const [view, setView] = useState<"chat" | "history">("chat");
  const [chats, setChats] = useState<Chat[]>([]);
  const [chatId, setChatId] = useState<string | null>(null);
  const dictBase = useRef("");
  const mic = useSpeechInput({ lang: "en-GB", onText: (t) => setText((dictBase.current ? dictBase.current + " " : "") + t) });
  const voice = useSpeechOutput("en-GB");
  // Whichever way the panel is hidden (minimise, close, Escape, following a citation), listening and reading aloud stop with it.
  useEffect(() => { if (!open) { mic.stop(); voice.cancel(); } }, [open]);   // eslint-disable-line react-hooks/exhaustive-deps
  const toggleMic = () => { if (!mic.listening) { voice.cancel(); dictBase.current = text.trim(); } mic.toggle(); };
  const persist = (next: Chat[]) => { setChats(next); try { sessionStorage.setItem(chatsKey(actorId), JSON.stringify(next)); } catch { /* storage unavailable: history just won't survive a reload */ } };
  useEffect(() => { try { setChats(parseChats(sessionStorage.getItem(chatsKey(actorId)))); } catch { /* none */ } }, [actorId]);
  // keep the current conversation in the history once an answer (or error) has landed
  useEffect(() => {
    if (state.pending || state.msgs.length === 0) return;
    const id = chatId ?? newRequestId();
    if (!chatId) setChatId(id);
    persist(upsertChat(chats, { id, title: titleOf(state.msgs), updated: Date.now(), msgs: state.msgs }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.msgs, state.pending]);
  // Minimise keeps the conversation; Close ends it (it stays in Chat history) so the next open is the welcome screen.
  const closeChat = () => { dispatch({ type: "clear" }); setChatId(null); setText(""); setView("chat"); setOpen(false); };
  const newChat = () => { if (state.pending) return; dispatch({ type: "clear" }); setChatId(null); setView("chat"); setText(""); };
  const openChat = (c: Chat) => { if (state.pending) return; dispatch({ type: "load", msgs: c.msgs }); setChatId(c.id); setView("chat"); };
  const removeChat = (id: string) => { persist(chats.filter((c) => c.id !== id)); if (id === chatId) { dispatch({ type: "clear" }); setChatId(null); } };

  useEffect(() => {
    let live = true;
    api("/copilot/status").then((s) => { if (live) setEnabled(s?.enabled === true); }).catch(() => { if (live) setEnabled(false); });
    return () => { live = false; };
  }, []);
  useEffect(() => { logRef.current?.scrollTo({ top: logRef.current.scrollHeight }); }, [state.msgs.length, state.pending]);

  // On the home page (wide screens) the assistant opens beside the overview, once per browser session.
  useEffect(() => {
    if (!enabled || path !== "/") return;
    try {
      if (sessionStorage.getItem("za-copilot-home") === "1" || !window.matchMedia("(min-width: 1024px)").matches) return;
      sessionStorage.setItem("za-copilot-home", "1");
      setOpen(true);
    } catch { /* storage unavailable: stay closed */ }
  }, [enabled, path]);

  if (!enabled) return null;

  async function send(preset?: string) {
    const q = (preset ?? text).trim();
    if (!q || state.pending) return;
    mic.stop(); voice.cancel();
    const id = newRequestId();
    dispatch({ type: "ask", id, text: q });
    setText("");
    try {
      const raw = await api("/copilot/turns", { method: "POST", json: { request_id: id, text: q, history: state.msgs.slice(-6).map((m) => ({ role: m.from === "you" ? "user" : "assistant", text: m.text.slice(0, MAX_TEXT) })) } });
      const turn = normaliseTurn(raw);
      dispatch({ type: "answered", id, turn });
      if (voice.auto) voice.speak(id + "-a", turn.text);
    } catch (e) {
      dispatch({ type: "failed", id, text: errorCopy(e instanceof ApiError ? e.status : undefined) });
    }
  }

  const welcome = state.msgs.length === 0;
  const ring = "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-300";
  return (
    <>
      {!open && (
        <button data-theme="light" type="button" onClick={() => setOpen(true)} aria-haspopup="dialog" aria-label="Open Zoiko Assure assistant" title="Ask Assure"
          className={`za-ring za-launch group fixed bottom-5 right-5 z-40 grid h-[68px] w-[68px] place-items-center rounded-full bg-white shadow-xl ring-1 ring-slate-200 transition duration-300 hover:scale-110 hover:shadow-2xl active:scale-95 ${ring}`}>
          <span className="za-float transition-transform duration-500 group-hover:rotate-[12deg]"><ZoikoTile className="h-14 w-14" /></span>
        </button>
      )}
      {open && (
        <div data-theme="light" role="dialog" aria-modal="false" aria-labelledby="copilot-title" onKeyDown={(e) => { if (e.key === "Escape") setOpen(false); }}
          className="za-panel-in fixed inset-0 z-50 flex flex-col bg-white text-slate-900 shadow-2xl sm:inset-auto sm:bottom-4 sm:right-4 sm:top-20 sm:w-[27rem] sm:rounded-2xl sm:border sm:border-slate-200">
          <header className="flex items-center gap-3 border-b border-slate-200 px-4 py-3">
            <span className={state.pending ? "za-think" : ""}><ZoikoTile className="h-12 w-12" /></span>
            <div className="min-w-0 flex-1">
              <h2 id="copilot-title" className="truncate text-base font-semibold text-navy-900">Zoiko Assure Copilot</h2>
              <p className="text-xs text-slate-600">AI assistant · Your organisation&apos;s records</p>
            </div>
            <button type="button" onClick={newChat} disabled={!!state.pending} aria-label="New chat" title="New chat" className={`grid h-10 w-10 place-items-center rounded-lg text-slate-700 hover:bg-slate-100 disabled:opacity-40 ${ring}`}><SquarePen className="h-5 w-5" aria-hidden /></button>
            <button type="button" onClick={() => setView(view === "history" ? "chat" : "history")} aria-pressed={view === "history"} aria-label="Chat history" title="Chat history" className={`grid h-10 w-10 place-items-center rounded-lg text-slate-700 hover:bg-slate-100 ${view === "history" ? "bg-slate-100" : ""} ${ring}`}><History className="h-5 w-5" aria-hidden /></button>
            <button type="button" onClick={() => setOpen(false)} aria-label="Minimise assistant" className={`grid h-10 w-10 place-items-center rounded-lg text-slate-700 hover:bg-slate-100 ${ring}`}><Minus className="h-5 w-5" aria-hidden /></button>
            <button type="button" onClick={closeChat} aria-label="Close assistant" title="Close and start fresh next time" className={`grid h-10 w-10 place-items-center rounded-lg text-slate-700 hover:bg-slate-100 ${ring}`}><X className="h-5 w-5" aria-hidden /></button>
          </header>
          {view === "history" && (
            <section aria-label="Chat history" className="scroll-thin flex-1 overflow-y-auto px-4 py-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold text-navy-900">Chat history</h3>
                {chats.length > 0 && <button type="button" onClick={() => { persist([]); dispatch({ type: "clear" }); setChatId(null); }} className={`text-xs text-slate-600 underline hover:text-slate-900 ${ring}`}>Clear all</button>}
              </div>
              <p className="mt-1 text-xs text-slate-600">Kept in this browser tab only, and forgotten when you close it.</p>
              {chats.length === 0 ? <p className="mt-4 text-sm text-slate-600">No earlier chats yet.</p> : (
                <ul className="mt-3 space-y-2">
                  {chats.map((c) => (
                    <li key={c.id} className="flex items-center gap-1 rounded-xl border border-slate-200 bg-white hover:border-navy-300">
                      <button type="button" onClick={() => openChat(c)} className={`min-w-0 flex-1 rounded-xl p-3 text-left ${ring}`}>
                        <span className="block truncate text-[13px] font-medium text-slate-900">{c.title}</span>
                        <span className="block text-[11px] text-slate-500">{new Date(c.updated).toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })} · {c.msgs.filter((m) => m.from === "you").length} question(s)</span>
                      </button>
                      <button type="button" onClick={() => removeChat(c.id)} aria-label={`Delete chat: ${c.title}`} className={`mr-1 grid h-9 w-9 place-items-center rounded-lg text-slate-500 hover:bg-slate-100 hover:text-red-700 ${ring}`}><Trash2 className="h-4 w-4" aria-hidden /></button>
                    </li>
                  ))}
                </ul>
              )}
              <button type="button" onClick={newChat} className={`mt-4 inline-flex min-h-10 items-center gap-2 rounded-lg bg-navy-700 px-4 text-[13px] font-medium text-white hover:bg-navy-800 ${ring}`}><SquarePen className="h-4 w-4" aria-hidden /> New chat</button>
            </section>
          )}
          <div ref={logRef} hidden={view === "history"} role="log" aria-live="polite" aria-label="Conversation" className="scroll-thin flex-1 space-y-3 overflow-y-auto px-4 py-3">
            {welcome && (
              <section aria-label="Welcome">
                <p className="za-rise text-3xl font-bold leading-tight text-navy-900">Welcome to Zoiko Assure.</p>
                <p className="za-rise text-3xl font-bold leading-tight text-[#d46c00]" style={{ "--d": "90ms" } as React.CSSProperties}>How can I help?</p>
                <p className="mt-2 text-sm text-slate-700">Ask about your obligations, controls, evidence, issues and fact requests. Answers restate records you can already open, with links to check them. I can&apos;t approve or change anything, and I don&apos;t give legal advice.</p>
                <ul className="mt-3 grid grid-cols-2 gap-2">
                  {STARTERS.map(({ label, q, icon: Icon }, i) => (
                    <li key={label} className="za-rise" style={{ "--d": `${120 + i * 90}ms` } as React.CSSProperties}>
                      <button type="button" onClick={() => void send(q)} className={`flex h-full min-h-24 w-full flex-col items-start gap-2 rounded-xl border border-slate-200 bg-white p-3 text-left text-[13px] font-medium text-slate-900 hover:-translate-y-1 hover:border-navy-300 hover:bg-slate-50 hover:shadow-md ${ring}`}>
                        <Icon className="h-6 w-6 text-navy-700" aria-hidden />{label}<ArrowRight className="mt-auto h-4 w-4 text-[#b45f12]" aria-hidden />
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {state.msgs.map((m, idx) => m.from === "you" ? (
              <div key={m.id} className="za-msg-in ml-auto max-w-[85%] rounded-2xl rounded-br-sm bg-[#e3ecfb] px-3 py-2 text-sm text-slate-900"><span className="sr-only">You said: </span><p className="whitespace-pre-line break-words">{m.text}</p></div>
            ) : (
              <div key={m.id} className="za-msg-in flex gap-2">
                <span className="za-avatar-in mt-1"><ZoikoTile className="h-9 w-9" /></span>
                <div className="min-w-0 max-w-[92%] rounded-2xl rounded-bl-sm border border-slate-200 bg-slate-50 px-3 py-2 text-sm text-slate-900">
                  <RichText text={m.text} />
                  <ListenButton supported={voice.supported} speaking={voice.speakingId === m.id} onSpeak={() => voice.speak(m.id, m.text)} onStop={voice.cancel} />
                  {m.turn && m.turn.citations.length > 0 && (
                    <ul className="mt-2 space-y-1 border-t border-slate-200 pt-2">
                      {m.turn.citations.map((c) => (
                        <li key={c.kind + c.id}><Link href={c.path} onClick={() => setOpen(false)} className="inline-flex items-center gap-1 text-[12px] text-navy-700 underline underline-offset-2 hover:text-navy-900"><ExternalLink className="h-3 w-3" aria-hidden />{c.label}</Link></li>
                      ))}
                    </ul>
                  )}
                  {m.turn?.asOf && <p className="mt-2 flex items-center gap-1 text-[11px] text-slate-600"><BadgeCheck className="h-3.5 w-3.5 text-navy-700" aria-hidden />Verified against your records as of {m.turn.asOf.replace("T", " ").slice(0, 16)} UTC</p>}
                  {idx === state.msgs.length - 1 && !state.pending && m.turn && (m.turn.suggestions?.length ?? 0) > 0 && (
                    <div className="mt-3 border-t border-slate-200 pt-2">
                      <p className="text-[11px] font-medium text-slate-600">You could also ask</p>
                      <ul className="mt-1.5 flex flex-col items-start gap-1.5">
                        {m.turn.suggestions.map((q, i) => (
                          <li key={q} className="za-rise" style={{ "--d": `${i * 80}ms` } as React.CSSProperties}>
                            <button type="button" onClick={() => void send(q)} className={`inline-flex items-center gap-1.5 rounded-full border border-navy-200 bg-white px-3 py-1.5 text-left text-[12px] font-medium text-navy-800 transition hover:-translate-y-0.5 hover:border-navy-400 hover:bg-navy-50 hover:shadow-sm ${ring}`}>
                              {q}<ArrowRight className="h-3 w-3 shrink-0 text-[#b45f12]" aria-hidden />
                            </button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </div>
            ))}
            {state.pending && <p role="status" className="za-msg-in flex items-center gap-3 text-[12px] text-slate-600"><span className="za-think"><ZoikoTile className="h-8 w-8" /></span><span aria-hidden className="inline-flex items-center gap-1 rounded-2xl bg-slate-100 px-3 py-2 text-navy-700"><span className="za-dot" /><span className="za-dot" style={{ "--d": "150ms" } as React.CSSProperties} /><span className="za-dot" style={{ "--d": "300ms" } as React.CSSProperties} /></span>Reading your records…</p>}
          </div>
          <form hidden={view === "history"} onSubmit={(e) => { e.preventDefault(); void send(); }} className="border-t border-slate-200 p-3">
            <label htmlFor="copilot-q" className="sr-only">Your question</label>
            <div className="flex items-end gap-2">
              <textarea id="copilot-q" value={text} onChange={(e) => setText(e.target.value)} maxLength={MAX_TEXT} rows={2} placeholder="Ask about obligations, evidence or what needs attention…"
                onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); void send(); } }}
                className="min-h-11 flex-1 resize-none rounded-xl border border-slate-300 bg-white p-3 text-sm text-slate-900 focus:border-navy-500 focus:outline-none focus:ring-2 focus:ring-navy-100" />
              <MicButton supported={mic.supported} listening={mic.listening} onToggle={toggleMic} disabled={!!state.pending} />
              <button type="submit" disabled={!text.trim() || !!state.pending} aria-label="Send"
                className={`grid h-11 w-11 shrink-0 place-items-center rounded-full bg-[#b45f12] text-white transition duration-200 hover:scale-110 hover:bg-[#9a500e] active:scale-90 disabled:opacity-50 disabled:hover:scale-100 ${ring}`}><Send className="h-5 w-5" aria-hidden /></button>
            </div>
            <VoiceStatus listening={mic.listening} error={mic.error} />
            <p className="mt-2 text-center text-[11px] text-slate-600">AI-assisted · Read-only · Not legal advice · {text.length}/{MAX_TEXT}</p>
          </form>
        </div>
      )}
    </>
  );
}

/** Minimal, safe rendering of the assistant's text: paragraphs, "- " bullets and **bold**. Never interprets HTML. */
function RichText({ text }: { text: string }) {
  const inline = (t: string) => t.split(/(\*\*[^*]+\*\*)/g).map((p, i) => (p.startsWith("**") && p.endsWith("**") && p.length > 4 ? <strong key={i}>{p.slice(2, -2)}</strong> : p));
  const blocks: ReactNode[] = [];
  let list: string[] = [];
  const flush = () => { if (list.length) { blocks.push(<ul key={`u${blocks.length}`} className="my-1 list-disc space-y-0.5 pl-5">{list.map((l, i) => <li key={i}>{inline(l)}</li>)}</ul>); list = []; } };
  for (const line of text.split("\n")) {
    const m = /^\s*[-*]\s+(.*)$/.exec(line);
    if (m) { list.push(m[1]); continue; }
    flush();
    if (line.trim()) blocks.push(<p key={`p${blocks.length}`} className="break-words">{inline(line)}</p>);
  }
  flush();
  return <div className="space-y-1.5">{blocks}</div>;
}
