"use client";

// Voice for the assistants, using the browser's Web Speech API only: no server component, nothing stored by us.
// Input: speech-to-text fills the question box (the person still reviews and presses Send).
// Output: text-to-speech reads answers aloud, either per answer or automatically when "Read replies aloud" is on.
// Note: in some browsers (e.g. Chrome) the browser itself sends dictation audio to its speech service; the UI says so.
import { useCallback, useEffect, useRef, useState } from "react";

type Rec = {
  lang: string; continuous: boolean; interimResults: boolean;
  onresult: ((e: any) => void) | null; onerror: ((e: any) => void) | null; onend: (() => void) | null;
  start(): void; stop(): void; abort(): void;
};

const recognitionCtor = (): (new () => Rec) | null =>
  typeof window === "undefined" ? null : (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition || null;

/** Plain speakable text: drops markdown markers and bare URLs so they are not read out symbol by symbol. */
export function speakable(text: string): string {
  return text
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/^\s*[-*]\s+/gm, "")
    .replace(/https?:\/\/\S+/g, "")
    .replace(/\s*\n+\s*/g, ". ")
    .replace(/\.\s*\./g, ".")
    .trim();
}

export function useSpeechInput(opts: { lang: string; onText: (text: string) => void }) {
  const [supported, setSupported] = useState(false);
  const [listening, setListening] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rec = useRef<Rec | null>(null);
  const cb = useRef(opts.onText);
  cb.current = opts.onText;
  useEffect(() => { setSupported(!!recognitionCtor()); return () => rec.current?.abort(); }, []);

  const stop = useCallback(() => { rec.current?.stop(); }, []);
  const start = useCallback(() => {
    const Ctor = recognitionCtor();
    if (!Ctor || rec.current) return;
    setError(null);
    const r = new Ctor();
    r.lang = opts.lang; r.continuous = false; r.interimResults = true;
    r.onresult = (e: any) => {
      let t = "";
      for (let i = 0; i < e.results.length; i++) t += e.results[i][0].transcript;
      cb.current(t.trim());
    };
    r.onerror = (e: any) => {
      const c = String(e?.error || "");
      if (c === "not-allowed" || c === "service-not-allowed") setError("Microphone access is blocked. Allow it in your browser settings to dictate.");
      else if (c === "no-speech") setError("I didn't hear anything. Try again.");
      else if (c !== "aborted") setError("Voice input isn't available right now.");
    };
    r.onend = () => { rec.current = null; setListening(false); };
    rec.current = r;
    try { r.start(); setListening(true); } catch { rec.current = null; setListening(false); }
  }, [opts.lang]);

  return { supported, listening, error, start, stop, toggle: () => (listening ? stop() : start()) };
}

const KEY = "za-voice-readaloud";

export function useSpeechOutput(lang: string) {
  const [supported, setSupported] = useState(false);
  const [auto, setAutoState] = useState(false);
  const [speakingId, setSpeakingId] = useState<string | null>(null);
  useEffect(() => {
    setSupported(typeof window !== "undefined" && "speechSynthesis" in window);
    try { setAutoState(localStorage.getItem(KEY) === "1"); } catch { /* preference just won't persist */ }
    return () => { if (typeof window !== "undefined" && "speechSynthesis" in window) window.speechSynthesis.cancel(); };
  }, []);

  const cancel = useCallback(() => { if ("speechSynthesis" in window) window.speechSynthesis.cancel(); setSpeakingId(null); }, []);
  const speak = useCallback((id: string, text: string) => {
    if (!("speechSynthesis" in window)) return;
    const s = speakable(text);
    if (!s) return;
    window.speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(s);
    u.lang = lang;
    u.onend = () => setSpeakingId((cur) => (cur === id ? null : cur));
    u.onerror = () => setSpeakingId((cur) => (cur === id ? null : cur));
    setSpeakingId(id);
    window.speechSynthesis.speak(u);
  }, [lang]);
  const setAuto = (v: boolean) => {
    setAutoState(v);
    try { localStorage.setItem(KEY, v ? "1" : "0"); } catch { /* ignore */ }
    if (!v) cancel();
  };
  return { supported, auto, setAuto, speakingId, speak, cancel };
}
