"use client";

import { Mic, Square, Volume2, VolumeX } from "lucide-react";

const ring = "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-300";

/** Dictation button next to the send button. Renders nothing where the browser has no speech recognition. */
export function MicButton({ supported, listening, onToggle, disabled }: { supported: boolean; listening: boolean; onToggle: () => void; disabled?: boolean }) {
  if (!supported) return null;
  return (
    <button type="button" onClick={onToggle} disabled={disabled} aria-pressed={listening}
      aria-label={listening ? "Stop voice input" : "Speak your question"} title={listening ? "Stop listening" : "Speak your question"}
      className={`grid h-11 w-11 shrink-0 place-items-center rounded-full border transition duration-200 disabled:opacity-50 ${listening ? "animate-pulse border-red-600 bg-red-600 text-white" : "border-slate-300 bg-white text-slate-700 hover:bg-slate-100"} ${ring}`}>
      {listening ? <Square className="h-4 w-4 fill-current" aria-hidden /> : <Mic className="h-5 w-5" aria-hidden />}
    </button>
  );
}

/** Header toggle: read each new reply aloud automatically. */
export function ReadAloudToggle({ supported, on, onChange }: { supported: boolean; on: boolean; onChange: (v: boolean) => void }) {
  if (!supported) return null;
  return (
    <button type="button" onClick={() => onChange(!on)} aria-pressed={on} aria-label="Read replies aloud" title={on ? "Reading replies aloud: on" : "Read replies aloud: off"}
      className={`grid h-10 w-10 place-items-center rounded-lg text-slate-700 hover:bg-slate-100 ${on ? "bg-slate-100 text-navy-700" : ""} ${ring}`}>
      {on ? <Volume2 className="h-5 w-5" aria-hidden /> : <VolumeX className="h-5 w-5" aria-hidden />}
    </button>
  );
}

/** Per-answer "listen" button. */
export function ListenButton({ supported, speaking, onSpeak, onStop }: { supported: boolean; speaking: boolean; onSpeak: () => void; onStop: () => void }) {
  if (!supported) return null;
  return (
    <button type="button" onClick={speaking ? onStop : onSpeak} aria-label={speaking ? "Stop reading answer" : "Read answer aloud"} title={speaking ? "Stop" : "Listen"}
      className={`mt-2 inline-flex min-h-8 items-center gap-1 rounded-lg px-2 text-[11px] font-medium text-slate-700 hover:bg-slate-200 ${ring}`}>
      {speaking ? <><Square className="h-3 w-3 fill-current" aria-hidden />Stop</> : <><Volume2 className="h-4 w-4" aria-hidden />Listen</>}
    </button>
  );
}

/** Live status line for dictation (also announced to screen readers). */
export function VoiceStatus({ listening, error }: { listening: boolean; error: string | null }) {
  if (!listening && !error) return null;
  return <p role="status" className={`mt-1 text-[11px] ${error && !listening ? "text-red-700" : "text-slate-600"}`}>{listening ? "Listening… speak now. Your browser may process the audio in its speech service." : error}</p>;
}
