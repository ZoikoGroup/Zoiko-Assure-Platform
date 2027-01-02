"use client";

// Voice for the assistants, using the browser's Web Speech API only: no server component, nothing stored by us.
// Input: speech-to-text fills the question box. A caller that passes onDone gets the finished sentence and may send it at once
// (the public assistant does); without it the person reviews and presses Send.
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

// Speech recognition does not know the product name and writes a similar-sounding word ("psycho assure", "loyco assure", "Zoic").
// The name is put back where that word is followed by "assure"; on its own only a z- spelling is changed, so ordinary words
// such as "psycho", "like" or "so sure" are left alone.
const HEARD_FIRST = "(?:ps|[zsjxlntc])(?:oy|oi|y|ai|uy)\\s?(?:ck|ch|c|k|q)(?:oh|oe|o|a)?|(?:z|j)(?:i|ee|u|or)(?:c|k)o|so\\s?eco|zo\\s?eco";
const HEARD_NAME = new RegExp(`\\b(?:${HEARD_FIRST})[\\s-]?(?:assured?|a\\s?sure|ashore|azure|ensure|insure|sure)\\b`, "gi");
const HEARD_ALONE = /\bz(?:oi|oy|y|ai)\s?(?:ck|c|k|q)(?:oh|o|a)?\b/gi;

export function fixProductName(text: string): string {
  return text.replace(HEARD_NAME, "Zoiko Assure").replace(HEARD_ALONE, "Zoiko");
}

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

/** `onDone` fires once, when the person stops speaking (or presses stop), never after cancel() or an error. */
export function useSpeechInput(opts: { lang: string; onText: (text: string) => void; onDone?: (text: string) => void }) {
  const [supported, setSupported] = useState(false);
  const [listening, setListening] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rec = useRef<Rec | null>(null);
  const cb = useRef(opts.onText);
  cb.current = opts.onText;
  const done = useRef(opts.onDone);
  done.current = opts.onDone;
  const dropped = useRef(false);
  useEffect(() => { setSupported(!!recognitionCtor()); return () => rec.current?.abort(); }, []);

  const stop = useCallback(() => { rec.current?.stop(); }, []);
  const cancel = useCallback(() => { dropped.current = true; rec.current?.abort(); }, []);   // throw away what was heard
  const start = useCallback(() => {
    const Ctor = recognitionCtor();
    if (!Ctor || rec.current) return;
    setError(null);
    const r = new Ctor();
    r.lang = opts.lang; r.continuous = false; r.interimResults = true;
    dropped.current = false;
    let heard = "";
    r.onresult = (e: any) => {
      let t = "";
      for (let i = 0; i < e.results.length; i++) t += e.results[i][0].transcript;
      heard = fixProductName(t.trim());
      cb.current(heard);
    };
    r.onerror = (e: any) => {
      const c = String(e?.error || "");
      dropped.current = true;
      if (c === "not-allowed" || c === "service-not-allowed") setError("Microphone access is blocked. Allow it in your browser settings to dictate.");
      else if (c === "no-speech") setError("I didn't hear anything. Try again.");
      else if (c !== "aborted") setError("Voice input isn't available right now.");
    };
    r.onend = () => { rec.current = null; setListening(false); if (!dropped.current && heard) done.current?.(heard); };
    rec.current = r;
    try { r.start(); setListening(true); } catch { rec.current = null; setListening(false); }
  }, [opts.lang]);

  return { supported, listening, error, start, stop, cancel, toggle: () => (listening ? stop() : start()) };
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
    const parts = s.match(/[^.!?]+[.!?]*/g) || [s];
    const finished = () => setSpeakingId((cur) => (cur === id ? null : cur));
    setSpeakingId(id);
    parts.forEach((part, i) => {
      const u = new SpeechSynthesisUtterance(part.trim());
      u.lang = lang;
      if (i === parts.length - 1) u.onend = finished;
      u.onerror = finished;
      window.speechSynthesis.speak(u);
    });
  }, [lang]);
  const setAuto = (v: boolean) => {
    setAutoState(v);
    try { localStorage.setItem(KEY, v ? "1" : "0"); } catch { /* ignore */ }
    if (!v) cancel();
  };
  return { supported, auto, setAuto, speakingId, speak, cancel };
}
