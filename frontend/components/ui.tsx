"use client";

import Link from "next/link";
import { Fragment, cloneElement, createContext, isValidElement, useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type {
  ButtonHTMLAttributes, DependencyList, HTMLAttributes, InputHTMLAttributes, KeyboardEvent as ReactKeyboardEvent, ReactNode, RefObject, SelectHTMLAttributes,
} from "react";
import type { LucideIcon } from "lucide-react";
import {
  AlertCircle, ArrowDown, ArrowUp, ArrowUpDown, Building2, CheckCircle2, ChevronLeft, ChevronRight, CircleDashed, Flag, HelpCircle, Inbox, Info, Loader2,
  Lock, MinusCircle, RefreshCw, Search, ShieldAlert, X, XCircle,
} from "lucide-react";
import { useAuth } from "@/lib/actor";
import { ApiError, errText } from "@/lib/api";
import { codeLabel, isDictionaryReason, reasonLabel, reasonTitle } from "@/lib/codes";
import { fmtDate, short } from "@/lib/format";
import { heldByText, permissionText, roleLabels, rolesShown, rolesSubject } from "@/lib/roles";
import type { TabCount } from "@/lib/tabCounts";
import { summaryText } from "@/lib/pagedList";
import type { PagerView } from "@/lib/usePagedList";

/* ================================================================ controlled status
   State semantics are conveyed by icon + text + colour — never colour alone (ZA-GLS-001 §11). */
type Tone = "good" | "warn" | "bad" | "review" | "neutral" | "info" | "exception" | "unknown";
const TONE: Record<Tone, { cls: string; icon: LucideIcon; iconCls: string }> = {
  good: { cls: "bg-emerald-50 text-emerald-800 ring-emerald-200", icon: CheckCircle2, iconCls: "text-emerald-600" },
  warn: { cls: "bg-amber-50 text-amber-800 ring-amber-200", icon: CircleDashed, iconCls: "text-amber-600" },
  bad: { cls: "bg-red-50 text-red-800 ring-red-200", icon: XCircle, iconCls: "text-red-600" },
  review: { cls: "bg-violet-50 text-violet-800 ring-violet-200", icon: Flag, iconCls: "text-violet-600" },
  neutral: { cls: "bg-slate-100 text-slate-700 ring-slate-200", icon: MinusCircle, iconCls: "text-slate-500" },
  info: { cls: "bg-navy-50 text-navy-800 ring-navy-200", icon: Info, iconCls: "text-navy-600" },
  exception: { cls: "bg-brand-50 text-brand-800 ring-brand-200", icon: ShieldAlert, iconCls: "text-brand-600" },
  // A code this interface has no meaning for (ZA-GLS-001 GLS-REQ-015): neutral, dashed and marked, never mapped to a known state.
  unknown: { cls: "bg-white text-slate-700 ring-transparent outline-1 outline-dashed outline-slate-400 -outline-offset-1", icon: HelpCircle, iconCls: "text-slate-500" },
};

const GOOD = ["PROVEN", "OPERATING", "VERIFIED", "IPE_VERIFIED", "CURRENT", "PASS", "ADOPTED", "CERTIFIED", "SATISFIED",
  "PERMIT", "SUCCESS", "HEALTHY", "RESOLVED", "CLOSED", "ACTIVE", "ATTESTED", "PUBLISHED", "GENERAL_AVAILABILITY", "ENCODED", "OK", "PASSED", "KNOWN", "APPROVED"];
const WARN = ["NOT_PROVEN", "NOT_EVALUATED", "UNCERTAIN", "INCONCLUSIVE", "IPE_INCONCLUSIVE", "STALE", "UNKNOWN", "DEGRADED", "PARTIAL",
  "PENDING_APPROVAL", "OPEN", "MISSING", "UNVERIFIED", "TSA_PENDING", "PRIVATE_BETA", "MONITORING_ONLY", "PENDING_VERIFICATION",
  "VALIDATION_FAILED", "UNASSESSED", "PENDING_REVIEW", "PAYLOAD_NOT_AVAILABLE", "UNAVAILABLE", "DRAFT", "PROPOSED", "AI_EXTRACTED", "TRIAGED", "IN_REMEDIATION", "IN_PROGRESS", "PASS_WITH_WARNINGS", "WARN", "NEVER_RUN"];
const BAD = ["FAILING", "FAIL", "FAILED", "IPE_FAILED", "INVALID", "REJECTED", "DENY", "UNSATISFIED", "ERROR", "REVOKED",
  "SUSPENDED", "INTEGRITY_FAILED", "CRITICAL", "INVALIDATED", "MISSED"];
const REVIEW = ["REQUIRES_REVIEW", "CONFLICTING", "IN_REVIEW", "CONFLICT", "REVIEW", "REVIEW_REQUIRED", "SOURCE_CONFLICT"];
const NEUTRAL = ["DOES_NOT_APPLY", "NOT_REQUIRED", "IPE_NOT_REQUIRED", "SUPERSEDED", "ERASED", "NOT_BINDING",
  "WITHDRAWN", "EXPIRED", "CANCELLED", "RETIRED", "DISABLED", "PLANNED", "NOT_COVERED", "DEPRECATED", "RESTRICTED",
  "FALSE"];  // a predicate evaluating false is logic, not a failure
/* Recognised codes with no success/failure meaning. An applicability outcome is not a health result (it is shown beside
   the determination state, which carries the workflow colour), nor is a trace predicate evaluating true. The rest are
   backend codes that render with informational styling: content lifecycle steps, test SKIPPED, rule RELEASE_READY,
   package SIGNED, source-run RECONCILING, change class CORRECTION, rights classes and semantic origins. */
const INFO = ["APPLIES", "TRUE", "DISCOVERED", "INGESTED", "CLASSIFIED", "SKIPPED", "RELEASE_READY", "SIGNED", "RECONCILING", "CORRECTION",
  "OFFICIAL_REUSE_PERMITTED", "REFERENCE_ONLY", "AI_PROPOSED", "ZOIKO_ENCODED", "CUSTOMER_ATTESTED"];

export function toneOf(code?: string | null): Tone {
  if (!code) return "neutral";
  if (GOOD.includes(code)) return "good";
  if (WARN.includes(code)) return "warn";
  if (BAD.includes(code)) return "bad";
  if (REVIEW.includes(code)) return "review";
  if (NEUTRAL.includes(code)) return "neutral";
  if (INFO.includes(code)) return "info";
  return "unknown";
}

export function toneIcon(code?: string | null, tone?: Tone) {
  const t = TONE[tone ?? toneOf(code)];
  return { Icon: t.icon, iconCls: t.iconCls };
}

/** A value with a short explanation of what it means (frontend UX audit, round 6), for a pill or a reason whose meaning
 *  a mouse tooltip alone would hide. The value is a button, so the explanation is reachable without a mouse: it is the
 *  button's accessible description, and it shows in a bubble on hover, on keyboard focus, and when the value is pressed
 *  (click, tap, Enter or Space), which keeps it open until it is pressed again. Escape, moving focus away or pressing
 *  elsewhere hides it; the pointer can move onto it, since it sits inside the button. Pressing runs nothing and is not
 *  stopped, so a selectable table row around it still selects. The bubble is fixed to the viewport, so a table's scroll
 *  container cannot clip it, and follows the value when the page scrolls. Display only. */
function Explained({ explain, className, attrs, children }:
  { explain: string; className: string; attrs?: Record<`data-${string}`, string | undefined>; children: ReactNode }) {
  const [open, setOpen] = useState<"" | "hover" | "focus" | "pinned">("");
  const [pos, setPos] = useState<{ top: number; left?: number; right?: number; above: boolean } | null>(null);
  const btn = useRef<HTMLButtonElement>(null);
  const tipId = useId();
  // Below the value, or above it near the bottom edge; aligned to its right edge where its left edge would run past
  // the viewport (scrollbar excluded). False when the value is out of view, so the bubble closes instead of floating.
  const place = useCallback(() => {
    const r = btn.current?.getBoundingClientRect();
    if (!r || r.bottom < 0 || r.top > window.innerHeight) return false;
    const above = r.bottom + 96 > window.innerHeight;
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const top = above ? r.top - 6 : r.bottom + 6;
    setPos(r.left + 320 > vw - 8 ? { top, right: Math.max(8, vw - r.right), above } : { top, left: Math.max(8, r.left), above });
    return true;
  }, []);
  useEffect(() => {
    if (!open) return;
    const follow = () => { if (!place()) setOpen(""); };
    const outside = (e: PointerEvent) => { if (!btn.current?.contains(e.target as Node)) setOpen(""); };
    window.addEventListener("scroll", follow, true);
    window.addEventListener("resize", follow);
    document.addEventListener("pointerdown", outside, true);
    return () => {
      window.removeEventListener("scroll", follow, true);
      window.removeEventListener("resize", follow);
      document.removeEventListener("pointerdown", outside, true);
    };
  }, [open, place]);
  const show = (how: "hover" | "focus" | "pinned") => { if (place()) setOpen(how); };
  // Keyboard focus shows it; focus that comes with a click or tap does not, as the press itself decides then.
  const keyboardFocus = (el: HTMLElement) => { try { return el.matches(":focus-visible"); } catch { return true; } };
  return (
    <button ref={btn} type="button" {...attrs} aria-describedby={tipId} className={className}
      onClick={() => { if (open === "pinned") setOpen(""); else show("pinned"); }}
      onMouseEnter={() => { if (!open) show("hover"); }} onMouseLeave={() => { if (open === "hover") setOpen(""); }}
      onFocus={(e) => { if (!open && keyboardFocus(e.currentTarget)) show("focus"); }}
      onBlur={() => setOpen("")}
      // Escape closes only the bubble when it is open: a dialog around it (which listens on the document, where React
      // listens too) stays open until the next Escape.
      onKeyDown={(e) => { if (e.key === "Escape" && open) { e.stopPropagation(); e.nativeEvent.stopImmediatePropagation(); setOpen(""); } }}>
      {children}
      <span id={tipId} hidden>{explain}</span>
      {open && pos && (
        <span aria-hidden className="za-fade-in fixed z-[75] w-max max-w-[min(320px,calc(100vw-16px))] cursor-default whitespace-normal rounded-md bg-slate-900 px-2.5 py-1.5 text-left font-sans text-[12px] font-medium normal-case leading-4 tracking-normal text-white no-underline shadow-md"
          style={{ top: pos.top, left: pos.left, right: pos.right, transform: pos.above ? "translateY(-100%)" : undefined }}>
          {explain}
        </span>
      )}
    </button>
  );
}

/** A recognised code reads as words (lib/codes.ts codeLabel: "NOT_EVALUATED" → "Not evaluated"), with the recorded code
 *  in its tooltip so it can still be matched to policies and audit records. An unrecognised code is shown exactly as
 *  received and marked, since this interface has no meaning for it. `label` replaces the words. `explain` says what the
 *  shown value means where its words and colour alone could mislead: the pill then explains itself on hover, keyboard
 *  focus and press (Explained) in place of the mouse-only tooltip. */
export function StatusPill({ code, tone, label, title, explain }: { code?: string | null; tone?: Tone; label?: string; title?: string; explain?: string }) {
  const resolved = tone ?? toneOf(code);
  const t = TONE[resolved];
  const Icon = t.icon;
  const unknown = resolved === "unknown";
  const text = label ?? (code ? (unknown ? code : codeLabel(code)) : "—");
  const cls = `inline-flex h-5 items-center gap-1 whitespace-nowrap rounded-[5px] px-1.5 text-[11px] font-semibold leading-4 tracking-[0.01em] ring-1 ring-inset ${t.cls}`;
  const body = (
    <>
      <Icon size={12} aria-hidden className={`shrink-0 ${t.iconCls}`} />
      <span>{text}</span>
      {unknown && <span className="sr-only"> (unrecognised code)</span>}
    </>
  );
  if (explain) return <Explained explain={explain} attrs={{ "data-code": code ?? undefined }} className={`${cls} cursor-help`}>{body}</Explained>;
  return (
    <span data-code={code ?? undefined}
      title={title ?? (unknown ? `Unrecognised code “${code}”: shown as received, because this version of the interface has no meaning for it.` : code && code !== text ? `Recorded as ${code}` : code ?? "")}
      className={cls}>
      {body}
    </span>
  );
}
/** Back-compatible name used across pages. */
export const Badge = StatusPill;

/** Recorded reason codes as a list, for a table cell or a sentence: each in words where the backend dictionary defines
 *  it (lib/codes.ts reasonLabel), with the recorded code as its explanation, shown on hover, keyboard focus and press
 *  (Explained); the dotted underline marks that it has one. A code outside the dictionary is shown exactly as recorded,
 *  in code type, and never given a label. `empty` stands in when there are none. */
export function ReasonList({ codes, empty = "—" }: { codes?: readonly (string | null | undefined)[] | null; empty?: ReactNode }) {
  const list = (codes ?? []).filter((c): c is string => typeof c === "string" && c !== "");
  if (!list.length) return <>{empty}</>;
  return (
    <>
      {list.map((c, i) => (
        <Fragment key={`${i}:${c}`}>
          {i > 0 && " "}
          {/* Each reason keeps its words and the comma after it on one line: a button is an inline block, so a line
              could otherwise start with the comma in a narrow table cell. */}
          <span className="whitespace-nowrap">
            <Explained explain={reasonTitle(c)} attrs={{ "data-reason": c }} className={`${isDictionaryReason(c) ? "" : "mono "}${REASON_TRIGGER}`}>{reasonLabel(c)}</Explained>{i < list.length - 1 && ","}
          </span>
        </Fragment>
      ))}
    </>
  );
}
const REASON_TRIGGER = "cursor-help text-left underline decoration-dotted decoration-1 underline-offset-2";

/** One recorded reason code as a pill, worded and explained as ReasonList words it. `code` sets the pill's tone. */
export function ReasonBadge({ reason, code = "WARN" }: { reason: string; code?: string }) {
  return <StatusPill code={code} label={reasonLabel(reason)} explain={reasonTitle(reason)} />;
}

/** `state`: an exception's effective state (the backend's `effective_state`: EXPIRED once its approved interval has ended), or
 *  the state a frozen snapshot recorded for it, with `until`, the end of that interval: "ended" once it has passed. */
export function ExceptionBadge({ state, until }: { state: string; until?: string }) {
  const end = until && ` · ${new Date(until).getTime() <= Date.now() ? "ended" : "until"} ${until.slice(0, 10)}`;
  return <StatusPill tone="exception" title={`Exception ${state}`} label={`Exception ${codeLabel(state).toLowerCase()}${end || ""}`} />;
}

/* Content coverage mode (ZA-GLS-001 coverage_mode; meanings from the backend dictionary). Binding applicability needs
   both the obligation definition and its rule version to be ENCODED, so monitoring-only content must stay visible
   (GLS-REQ-018). Shown exactly as recorded: a missing value says so and is never defaulted or inferred. */
const COVERAGE_MEANING: Record<string, string> = {
  ENCODED: "Provision-level content and applicability logic maintained.",
  MONITORING_ONLY: "Change monitoring only; must not produce binding applicability.",
  NOT_COVERED: "No supported coverage commitment.",
  RETIRED: "Previously supported coverage no longer maintained.",
};

export function CoverageBadge({ mode, showMeaning = false }: { mode?: string | null; showMeaning?: boolean }) {
  if (!mode) return <span className="text-xs text-slate-500">Not provided</span>;
  const meaning = COVERAGE_MEANING[mode];
  const badge = <StatusPill code={mode} title={meaning ? `Coverage mode ${mode}: ${meaning}` : undefined} />;
  return showMeaning && meaning ? <span className="inline-flex flex-col items-start gap-0.5">{badge}<span className="text-[11px] text-slate-500">{meaning}</span></span> : badge;
}

/* ================================================================ buttons & form controls */
type Variant = "primary" | "secondary" | "accent" | "danger" | "ghost";
const VARIANT: Record<Variant, string> = {
  primary: "btn-primary", secondary: "btn-ghost", accent: "btn-accent", danger: "btn-danger",
  ghost: "btn text-slate-700 hover:bg-slate-100 hover:text-slate-900",
};

export function Button({ variant = "secondary", icon: Icon, loading, className = "", children, type, ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; icon?: LucideIcon; loading?: boolean }) {
  return (
    <button type={type ?? "button"} {...rest} disabled={rest.disabled || loading} className={`${VARIANT[variant]} ${className}`}>
      {loading ? <Loader2 size={14} className="animate-spin" aria-hidden /> : Icon ? <Icon size={14} aria-hidden /> : null}
      {children}
    </button>
  );
}

export function IconButton({ label, icon: Icon, className = "", ...rest }: ButtonHTMLAttributes<HTMLButtonElement> & { label: string; icon: LucideIcon }) {
  return (
    <button type="button" aria-label={label} title={label} {...rest}
      className={`inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 disabled:opacity-50 ${className}`}>
      <Icon size={16} aria-hidden />
    </button>
  );
}

export function Input({ className = "", ...rest }: InputHTMLAttributes<HTMLInputElement>) {
  return <input {...rest} className={`input ${className}`} />;
}

export function SearchInput({ className = "", inputClassName = "", ...rest }: InputHTMLAttributes<HTMLInputElement> & { inputClassName?: string }) {
  return (
    <div className={`relative ${className}`}>
      <Search size={14} aria-hidden className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
      <input type="search" {...rest} className={`input pl-8 ${inputClassName}`} />
    </div>
  );
}

type Opt = string | { value: string; label: string };
export function Select({ options, className = "", ...rest }: SelectHTMLAttributes<HTMLSelectElement> & { options: Opt[] }) {
  return (
    <select {...rest} className={`input pr-8 ${className}`}>
      {options.map((o) => typeof o === "string" ? <option key={o} value={o}>{o}</option> : <option key={o.value} value={o.value}>{o.label}</option>)}
    </select>
  );
}

export function Field({ label, htmlFor, hint, children, className = "" }: { label: string; htmlFor?: string; hint?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <div className={className}>
      <label className="label" htmlFor={htmlFor}>{label}</label>
      {children}
      {hint && <p id={htmlFor ? `${htmlFor}-hint` : undefined} className="mt-1.5 text-[12px] leading-4 text-slate-500">{hint}</p>}
    </div>
  );
}

/** Reason for a governed action. A required reason must contain text: after a submit attempt with only blanks the field
 *  is marked invalid and linked to the message. Callers trim the value before sending it and never substitute a default. */
export function ReasonField({ id, label, required, value, onChange, showError, inputRef, rows = 2, className = "" }: {
  id: string; label: string; required: boolean; value: string; onChange: (v: string) => void; showError: boolean;
  inputRef?: RefObject<HTMLTextAreaElement | null>; rows?: number; className?: string;
}) {
  return (
    <div className={className}>
      <label className="label" htmlFor={id}>{label}</label>
      <textarea ref={inputRef} id={id} className="input" rows={rows} value={value} onChange={(e) => onChange(e.target.value)}
        required={required} aria-invalid={showError} aria-describedby={showError ? `${id}-error` : undefined} />
      {showError && <p id={`${id}-error`} className="mt-1.5 text-[12px] leading-5 text-red-700">Enter a reason. Blank or whitespace-only text is not accepted.</p>}
    </div>
  );
}

/** Field-level validation message in the ReasonField style. The control points at it with
 *  aria-describedby={`${id}-error`} and sets aria-invalid while a message is shown; nothing renders without one. */
export function FieldError({ id, message }: { id: string; message?: string | false | null }) {
  return message ? <p id={`${id}-error`} className="mt-1.5 text-[12px] leading-5 text-red-700">{message}</p> : null;
}

/** Legal-entity filter. "" means all entities in the tenant. */
export function EntitySelector({ entities, value, onChange, allLabel = "All legal entities", className = "" }:
  { entities: { entity_id: string; legal_name: string }[]; value: string; onChange: (v: string) => void; allLabel?: string; className?: string }) {
  const id = useId();
  return (
    <div className={`relative ${className}`}>
      <label htmlFor={id} className="sr-only">Legal entity</label>
      <Building2 size={14} aria-hidden className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)} className="input pl-8 pr-8">
        <option value="">{allLabel}</option>
        {entities.map((e) => <option key={e.entity_id} value={e.entity_id}>{e.legal_name}</option>)}
      </select>
    </div>
  );
}

/** Half-open period [from, to): the end date is exclusive, matching the assurance period model. */
export function PeriodSelector({ from, to, onChange, fromLabel = "Period from", toLabel = "Period to (day not included)", required = false }:
  { from: string; to: string; onChange: (from: string, to: string) => void; fromLabel?: string; toLabel?: string; required?: boolean }) {
  const id = useId();
  const invalid = !!from && !!to && to <= from;
  const req = required ? " (required)" : "";
  return (
    <fieldset className="contents">
      <legend className="sr-only">Assurance period</legend>
      <Field label={fromLabel + req} htmlFor={`${id}-from`}><input id={`${id}-from`} type="date" required={required} className="input" value={from} onChange={(e) => onChange(e.target.value, to)} /></Field>
      <Field label={toLabel + req} htmlFor={`${id}-to`} hint={invalid ? <span className="text-red-700">The end must be after the start.</span> : undefined}>
        <input id={`${id}-to`} type="date" required={required} className="input" value={to} aria-invalid={invalid} aria-describedby={invalid ? `${id}-to-hint` : undefined} onChange={(e) => onChange(from, e.target.value)} />
      </Field>
    </fieldset>
  );
}

/* ================================================================ layout primitives */
export function Card({ title, actions, toolbar, children, className = "", subtitle, footer, bodyClassName = "p-4" }:
  { title?: ReactNode; actions?: ReactNode; toolbar?: ReactNode; children: ReactNode; className?: string; subtitle?: ReactNode; footer?: ReactNode; bodyClassName?: string }) {
  // The default body is marked so that a table it holds can run from edge to edge of the card (app/globals.css).
  // `toolbar`: a list's search, filters and refresh (ListCard), on a row of their own across the card on phones.
  return (
    <section className={`card ${className}`}>
      {(title || actions || toolbar) && (
        <header className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-slate-200 px-4 py-3.5">
          <div className="min-w-0">
            {title && <h2 className="text-[14px] font-semibold leading-5 text-slate-900">{title}</h2>}
            {subtitle && <p className="mt-0.5 text-[13px] leading-5 text-slate-500">{subtitle}</p>}
          </div>
          {toolbar && <div className="flex w-full flex-wrap items-center gap-2 text-[13px] sm:w-auto">{toolbar}</div>}
          {actions && <div className="flex flex-wrap items-center gap-2 text-[13px]">{actions}</div>}
        </header>
      )}
      <div className={bodyClassName} data-card-body={bodyClassName === "p-4" ? "" : undefined}>{children}</div>
      {footer && <footer className="border-t border-slate-200 px-4 py-2.5 text-[12px] leading-5 text-slate-500">{footer}</footer>}
    </section>
  );
}

/* ================================================================ list screens
   The organisation workspace's list screens share one layout (frontend UX audit, T9), from the top:
     1-3  PageHeader: the title, a one-line description and the screen's primary action (the longer help one click away).
     4    Tabs: a consolidated page's (components/WorkspaceHub.tsx) or the screen's own (Tabs).
          The role chip (PermissionNote), errors and notices come next, then the ListCard:
     5-7  its header: the title with the record count, then the toolbar: search, filters, and Refresh with the time the
          list was retrieved;
     8    the list itself (Table or DataTable, with their loading, empty and error states).
   A screen whose work has another shape (a record, a form, a feed, a server-side search) keeps it. Each part is
   presentation only: the reads, their deduplication and the permission checks are the screen's own, as before. */

/** A list's title with its record count: "Controls · 3", or "Controls · 2 of 3" while a search or filter hides some.
 *  The count is left out until the list has loaded, so a list still loading is never shown as empty. */
export function ListTitle({ label, shown, total }: { label: ReactNode; shown?: number; total?: number }) {
  if (total === undefined) return <span>{label}</span>;
  const count = shown !== undefined && shown !== total ? `${shown} of ${total}` : `${total}`;
  return <span>{label}<span className="font-normal text-slate-500"><span aria-hidden="true"> · </span><span className="sr-only">, </span>{count}</span></span>;
}

/** The search box of a list's toolbar: across the card on phones, a fixed width beside the filters from `sm`. */
export function ToolbarSearch({ label, className = "", ...rest }: Omit<InputHTMLAttributes<HTMLInputElement>, "aria-label"> & { label: string }) {
  return <SearchInput aria-label={label} className={`w-full sm:w-56 ${className}`} inputClassName="py-1 text-xs" {...rest} />;
}

/** A filter of a list's toolbar: a native select (every option reachable by keyboard and screen reader), across the card
 *  on phones and `className`'s width from `sm` (default 12rem). */
export function ToolbarSelect({ label, className = "sm:w-48", children, ...rest }:
  Omit<SelectHTMLAttributes<HTMLSelectElement>, "aria-label"> & { label: string }) {
  return <select aria-label={label} className={`input w-full py-1 text-xs ${className}`} {...rest}>{children}</select>;
}

/** Reads a list again. Busy while a read is in flight (a second press is ignored rather than queued). */
export function RefreshButton({ loading, onRefresh }: { loading: boolean; onRefresh: () => void }) {
  return (
    <button type="button" className="btn-ghost" aria-busy={loading || undefined} onClick={() => { if (!loading) onRefresh(); }}>
      <RefreshCw size={14} aria-hidden className={loading ? "motion-safe:animate-spin" : ""} />Refresh
    </button>
  );
}

/** "22 Dec, 10:42 UTC": a retrieval time short enough for a toolbar (UTC, as the app shows every time). */
const retrievedText = (iso: string) =>
  `${new Date(iso).toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC" })} UTC`;

/** Refresh, with the time this browser last retrieved the list. The lists carry no as-of time of their own, so the time
 *  claimed is only when the answer arrived here. */
export function ListRefresh({ loading, onRefresh, at }: { loading: boolean; onRefresh: () => void; at: string | null }) {
  return (
    <div className="flex items-center gap-2 max-sm:w-full max-sm:justify-between">
      {at && (
        <span data-za="retrieved-at" className="whitespace-nowrap text-[12px] leading-4 text-slate-500" title={`Retrieved from the server at ${fmtDate(at, true)}. Refresh reads it again.`}>
          Retrieved <time dateTime={at}>{retrievedText(at)}</time>
        </span>
      )}
      <RefreshButton loading={loading} onRefresh={onRefresh} />
    </div>
  );
}

type ReadStatus = { loading: boolean; error?: unknown; data?: unknown };

/** When this browser last finished reading `reads` successfully (an ISO time): set each time they have all settled with
 *  data and no error, so on the first load and after each refresh. A refresh that fails keeps the earlier time, so it
 *  always names the last good read; a local update (useApi setData) is not a read and leaves it alone. */
export function useRetrievedAt(...reads: ReadStatus[]): string | null {
  const [at, setAt] = useState<string | null>(null);
  const settled = reads.every((r) => !r.loading);
  const ok = reads.every((r) => !r.error && r.data != null);
  useEffect(() => { if (settled && ok) setAt(new Date().toISOString()); }, [settled, ok]);
  return at;
}

/** A list screen's card (items 5 to 8 above): the title with its count, the toolbar (`toolbar`: search and filters; then
 *  `refresh`), and the list. The card's default body lets a Table or DataTable run from edge to edge with rounded
 *  corners (app/globals.css [data-card-body]), while anything else in it keeps the card's padding. */
export function ListCard({ title, subtitle, shown, total, toolbar, refresh, footer, children }: {
  title: ReactNode; subtitle?: ReactNode; shown?: number; total?: number; toolbar?: ReactNode;
  refresh?: { loading: boolean; onRefresh: () => void; at: string | null }; footer?: ReactNode; children: ReactNode;
}) {
  return (
    <Card footer={footer} subtitle={subtitle} title={<ListTitle label={title} shown={shown} total={total} />}
      toolbar={toolbar || refresh ? <>{toolbar}{refresh && <ListRefresh {...refresh} />}</> : undefined}>
      {children}
    </Card>
  );
}

/* ================================================================ server-paged lists (T3)
   A list read one page at a time (lib/usePagedList.ts) has a pager in its card's footer: Previous and Next, and where the
   rows shown sit in the whole list. The server counts the list's total under the same filters as the rows, so no list
   is downloaded whole to number its pages. Pages are walked in order (each cursor leads to the next page only). */

/** Previous and next pages of a server-paged list, with "Page 2 of 5 · Showing 26–50 of 112" (a polite status, so the
 *  page reached is announced). The buttons stay focusable while a page loads and at either end (aria-disabled, not
 *  disabled), so keyboard focus is never lost from under the person; a press then does nothing. When the new page arrives
 *  with the top of the list scrolled out of view, the list is brought back into view below the shell's header.
 *  `notice`: why the list started again from the first page (an expired place in it), said beside the pager. */
export function ListPager({ pager, label, notice }: { pager: PagerView; label: string; notice?: string | null }) {
  const nav = useRef<HTMLDivElement>(null);
  const moved = useRef(false);
  const page = pager.summary?.page;
  useEffect(() => {
    if (!moved.current || pager.busy) return;
    moved.current = false;
    const list = nav.current?.closest<HTMLElement>("[data-za-paged], section");
    if (!list || list.getBoundingClientRect().top >= 64) return;
    list.style.scrollMarginTop = "80px";  // below the sticky header (h-16) of the organisation shell
    list.scrollIntoView({ block: "start", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  }, [pager.busy, page]);
  const go = (step: () => void, allowed: boolean) => () => { if (allowed) { moved.current = true; step(); } };
  const button = "btn-ghost aria-disabled:cursor-not-allowed aria-disabled:opacity-50 aria-disabled:hover:border-slate-300 aria-disabled:hover:bg-white";
  return (
    <div ref={nav} className="space-y-2">
      {notice && <Notice>{notice}</Notice>}
      {pager.visible && (
        <nav aria-label={`${label} pages`} className="flex flex-wrap items-center justify-between gap-2">
          <p role="status" className="text-[12px] leading-5 tabular-nums text-slate-500">
            {pager.busy ? `Loading page ${pager.loadingPage}…` : pager.summary ? summaryText(pager.summary) : `Page ${pager.loadingPage} could not be read`}
          </p>
          <div className="flex items-center gap-2">
            <button type="button" className={button} aria-disabled={!pager.canPrevious || undefined} onClick={go(pager.previous, pager.canPrevious)}>
              <ChevronLeft size={14} aria-hidden />Previous<span className="sr-only"> page</span>
            </button>
            <button type="button" className={button} aria-disabled={!pager.canNext || undefined} onClick={go(pager.next, pager.canNext)}>
              Next<span className="sr-only"> page</span><ChevronRight size={14} aria-hidden />
            </button>
          </div>
        </nav>
      )}
    </div>
  );
}

/** A paged list's card footer (Card or ListCard `footer`): its pager, and the notice when it started again from the first
 *  page. Nothing while the list has one page and nothing to say, so a short list keeps its card as it was. */
export function pagerFooter(list: { pager: PagerView; notice: string | null }, label: string): ReactNode | undefined {
  return list.pager.visible || list.notice ? <ListPager pager={list.pager} label={label} notice={list.notice} /> : undefined;
}

/* Summary figures shown together sit in one strip divided by hairlines (MetricGroup) instead of a row of separate cards.
   A MetricCard on its own keeps its card. The strip's columns are set by the caller (grid-cols-*); choose counts that
   fill every row, since an empty cell would show the divider colour. */
const MetricGroupCtx = createContext(false);
export const METRIC_GROUP = "grid gap-px overflow-hidden rounded-xl border border-slate-200 bg-slate-200 shadow-[0_1px_3px_rgba(15,23,42,0.06)]";

export function MetricGroup({ as: Tag = "div", className = "", children, ...rest }:
  HTMLAttributes<HTMLElement> & { as?: "div" | "section" | "ul" }) {
  return (
    <Tag {...rest} className={`${METRIC_GROUP} ${className}`}>
      <MetricGroupCtx.Provider value>{children}</MetricGroupCtx.Provider>
    </Tag>
  );
}

export function MetricCard({ label, value, hint, code, tone, href }:
  { label: string; value: ReactNode; hint?: ReactNode; code?: string; tone?: Tone; href?: string }) {
  const grouped = useContext(MetricGroupCtx);
  const show = code || tone;
  const { Icon, iconCls } = toneIcon(code, tone);
  const surface = grouped ? "bg-white" : `card ${href ? "hover:border-slate-300 hover:shadow-[0_2px_8px_rgba(15,23,42,0.08)]" : ""}`;
  const body = (
    <div className={`${surface} flex h-full flex-col px-4 py-3.5 ${href ? `transition-[background-color,border-color,box-shadow] duration-150 ${grouped ? "hover:bg-slate-50" : ""}` : ""}`}>
      <div className="flex items-center justify-between gap-2">
        <span className="text-[13px] font-medium leading-5 text-slate-600">{label}</span>
        {show && <Icon size={15} aria-hidden className={iconCls} />}
      </div>
      <div className="mt-1.5 text-[24px] font-semibold leading-8 tracking-[-0.01em] tabular-nums text-slate-900">{value}</div>
      {hint && <div className="mt-1 text-[12px] leading-4 text-slate-500">{hint}</div>}
    </div>
  );
  return href ? <Link href={href} className={`block h-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 ${grouped ? "focus-visible:ring-inset" : "rounded-xl"}`}>{body}</Link> : body;
}

export function KV({ items, cols = 2 }: { items: [ReactNode, ReactNode][]; cols?: number }) {
  return (
    <dl className={`grid gap-x-6 gap-y-3 ${cols === 3 ? "sm:grid-cols-3" : cols === 4 ? "sm:grid-cols-2 lg:grid-cols-4" : "sm:grid-cols-2"}`}>
      {items.map(([k, v], i) => (
        <div key={i} className="min-w-0">
          <dt className="text-[12px] font-medium leading-4 text-slate-500">{k}</dt>
          <dd className="mt-1 break-words text-[13px] leading-5 text-slate-900">{v ?? "—"}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Breadcrumb({ items }: { items: { label: string; href?: string }[] }) {
  // On phones, unlinked section labels give way so the current page's name stays readable.
  const phoneHidden = (i: number) => i < items.length - 1 && !items[i].href;
  return (
    <nav aria-label="Breadcrumb" className="min-w-0">
      <ol className="flex min-w-0 items-center gap-1 text-[13px]">
        {items.map((c, i) => {
          const last = i === items.length - 1;
          const firstShown = items.slice(0, i).every((_, j) => phoneHidden(j));
          return (
            <li key={`${c.label}-${i}`} className={`min-w-0 items-center gap-1 ${last ? "" : "shrink-0"} ${phoneHidden(i) ? "hidden sm:flex" : "flex"}`}>
              {i > 0 && <ChevronRight size={13} aria-hidden className={`shrink-0 text-slate-300 ${firstShown ? "hidden sm:block" : ""}`} />}
              {last ? <span aria-current="page" className="truncate font-medium text-slate-900">{c.label}</span>
                : c.href ? <Link href={c.href} className="text-slate-500 hover:text-navy-700">{c.label}</Link>
                : <span className="text-slate-500">{c.label}</span>}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

/* Page title is shared with the header breadcrumb so detail pages show their own name there. */
const PageTitleCtx = createContext<{ title: string; setTitle: (t: string) => void }>({ title: "", setTitle: () => {} });
export function PageTitleProvider({ children }: { children: ReactNode }) {
  const [title, setTitle] = useState("");
  return <PageTitleCtx.Provider value={{ title, setTitle }}>{children}</PageTitleCtx.Provider>;
}
export const usePageTitle = () => useContext(PageTitleCtx);

/* A screen shown as a tab of a consolidated page (components/WorkspaceHub.tsx). The consolidated page owns the heading
   and the document title, so the screen's own PageHeader becomes the tab's introduction: its subtitle, "About <tab>"
   and its actions, without repeating a heading. Null everywhere else. */
const PageSectionCtx = createContext<{ label: string } | null>(null);
export function PageSection({ label, children }: { label: string; children: ReactNode }) {
  return <PageSectionCtx.Provider value={{ label }}>{children}</PageSectionCtx.Provider>;
}

/** `kicker`: what kind of record or workspace the page shows (e.g. "Obligation dossier"), above the title.
 *  `subtitle`: one short sentence saying what the page is for. `help`: the longer explanation (how records behave,
 *  regulatory and control rules), shown on request under "About this page" together with the governing `spec`, so the
 *  working area starts right below the header without losing that context. `documentTitle`: the browser tab's title
 *  when it should say more than `title` (a consolidated page names its open tab). */
export function PageHeader({ title, subtitle, actions, spec, kicker, help, documentTitle }:
  { title: string; subtitle?: string; actions?: ReactNode; spec?: string; kicker?: ReactNode; help?: ReactNode; documentTitle?: string }) {
  const section = useContext(PageSectionCtx);
  const { setTitle } = usePageTitle();
  const page = section ? null : documentTitle ?? title;
  useEffect(() => { if (page === null) return; setTitle(page); return () => setTitle(""); }, [page, setTitle]);
  // Text on the page canvas is slate-600 or darker: slate-500 on the organisation canvas (slate-100) is below 4.5:1.
  if (section) {
    return (subtitle || help || spec || actions) ? (
      <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          {subtitle && <p className="max-w-3xl text-[14px] leading-6 text-slate-600">{subtitle}</p>}
          {(help || spec) && <PageHelp spec={spec} label={`About ${section.label}`}>{help}</PageHelp>}
        </div>
        {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
      </div>
    ) : null;
  }
  return (
    <div className="mb-6">
      <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="min-w-0">
          {kicker && <div data-za="page-context" className="mb-1.5 text-[12px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-600">{kicker}</div>}
          <h1 className="text-[24px] font-semibold leading-8 tracking-[-0.015em] text-slate-900">{title}</h1>
          {subtitle && <p className="mt-1 max-w-3xl text-[14px] leading-6 text-slate-600">{subtitle}</p>}
          {(help || spec) && <PageHelp spec={spec}>{help}</PageHelp>}
        </div>
        {actions && <div className="flex flex-wrap items-center gap-2 sm:pt-0.5">{actions}</div>}
      </div>
    </div>
  );
}

/** "About this page": contextual explanation kept one click away instead of in front of the working area. The internal
 *  specification reference is shown to Zoiko staff only (no organisation): customers read the explanation, not our
 *  document numbers. */
export function PageHelp({ children, spec, label = "About this page" }: { children?: ReactNode; spec?: string; label?: string }) {
  const { me } = useAuth();
  const showSpec = !!spec && !!me && !me.tenant_id;
  if (!children && !showSpec) return null;
  return (
    <details className="group mt-2 max-w-3xl text-[13px]">
      <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded text-[13px] font-medium text-navy-700 transition-colors hover:text-navy-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 [&::-webkit-details-marker]:hidden">
        <HelpCircle size={14} aria-hidden />{label}
        <ChevronRight size={13} aria-hidden className="transition-transform duration-150 group-open:rotate-90" />
      </summary>
      <div className="za-pop-in mt-2 space-y-1.5 rounded-lg border border-slate-200 bg-white px-4 py-3 leading-5 text-slate-600 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
        {children}
        {showSpec && <p className="text-[11px] text-slate-500">Specification: <span className="mono">{spec}</span></p>}
      </div>
    </details>
  );
}

/* Tabs and their panel share an `id` (from useId) so the selected tab points at the panel and the panel is labelled by
   the tab. Only the selected tab's panel is rendered, so only that tab carries aria-controls. */
const tabId = (id: string, t: string) => `${id}-tab-${t.replace(/[^A-Za-z0-9]+/g, "-")}`;

/** Roving focus for a tab list (WAI-ARIA tabs): Arrow keys move and select, Home and End jump, disabled tabs are skipped.
 *  Shared by these Tabs and the design-system Tabs (components/ds). */
export function useRovingTabs(tabs: string[], onChange: (t: string) => void, isDisabled?: (t: string) => boolean) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const move = (from: number, step: number) => {
    for (let k = 1; k <= tabs.length; k++) {
      const n = (((from + step * k) % tabs.length) + tabs.length) % tabs.length;
      if (!isDisabled?.(tabs[n])) { onChange(tabs[n]); refs.current[n]?.focus(); return; }
    }
  };
  const keys: Record<string, (i: number) => void> = { ArrowRight: (i) => move(i, 1), ArrowLeft: (i) => move(i, -1), Home: () => move(-1, 1), End: () => move(tabs.length, -1) };
  const onKeyDown = (i: number) => (e: ReactKeyboardEvent) => { const k = keys[e.key]; if (k) { e.preventDefault(); k(i); } };
  return { refs, onKeyDown };
}

/** Underline tabs, shared with the consolidated pages' tabs (components/WorkspaceHub.tsx). `overlap`: the underline
 *  sits on the tab list's own bottom border (a list whose baseline is drawn inside it passes false). */
export const TAB_CLASS = (on: boolean, overlap = true) =>
  `${overlap ? "-mb-px " : ""}inline-flex h-10 items-center whitespace-nowrap border-b-2 text-[14px] font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-navy-400 ${
    on ? "border-navy-700 text-navy-800" : "border-transparent text-slate-500 hover:border-slate-300 hover:text-slate-800"}`;

/** A tab's count (T2 tab counts, lib/tabCounts.ts): a small pill after the tab's name, and its meaning in the tab's
 *  accessible name ("Exceptions, 2 awaiting approval"). Nothing while the count is unknown or zero. `tone` "secondary": a
 *  second count kept apart from the first (People's open invitations), with its words visible. */
export function TabCountPill({ count, on, tone = "primary" }: { count?: TabCount; on?: boolean; tone?: "primary" | "secondary" }) {
  if (!count || count.n <= 0) return null;
  const look = tone === "secondary" ? "border border-slate-300 text-slate-600"
    : on ? "bg-navy-50 text-navy-700" : "bg-slate-100 text-slate-600";
  return (
    <>
      <span aria-hidden="true" title={count.text}
        className={`ml-1.5 inline-flex h-[18px] min-w-[18px] items-center justify-center rounded-full px-1.5 text-[11px] font-semibold tabular-nums leading-none ${look}`}>
        {tone === "secondary" ? count.text : count.n}
      </span>
      <span className="sr-only">, {count.text}</span>
    </>
  );
}

/** `counts`: each tab's count by its name (TabCountPill); a tab without one shows none. `secondaryCounts`: a second count
 *  shown apart, after the first (People's open invitations). */
export function Tabs({ id, tabs, value, onChange, counts, secondaryCounts }:
  { id?: string; tabs: string[]; value: string; onChange: (t: string) => void; counts?: Record<string, TabCount | undefined>;
    secondaryCounts?: Record<string, TabCount | undefined> }) {
  const { refs, onKeyDown } = useRovingTabs(tabs, onChange);
  return (
    <div role="tablist" className="mb-5 flex flex-wrap gap-x-6 border-b border-slate-200">
      {tabs.map((t, i) => (
        <button key={t} ref={(el) => { refs.current[i] = el; }} role="tab" type="button" aria-selected={value === t} tabIndex={value === t ? 0 : -1}
          id={id ? tabId(id, t) : undefined} aria-controls={id && value === t ? `${id}-panel` : undefined}
          onClick={() => onChange(t)}
          onKeyDown={onKeyDown(i)}
          className={TAB_CLASS(value === t)}>
          {t}<TabCountPill count={counts?.[t]} on={value === t} /><TabCountPill count={secondaryCounts?.[t]} tone="secondary" />
        </button>
      ))}
    </div>
  );
}

/** A short fade on `ref`'s element when `deps` change after the first render: content replaced in place (another tab,
 *  another page) is acknowledged without remounting anything, so no component state is lost. Opacity only, so the
 *  element never becomes a containing block for fixed-position dialogs inside it. Off for reduced motion. */
export function useEnterAnimation(ref: RefObject<HTMLElement | null>, deps: DependencyList) {
  const first = useRef(true);
  useEffect(() => {
    if (first.current) { first.current = false; return; }
    const el = ref.current;
    if (!el?.animate || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    el.animate([{ opacity: 0.25 }, { opacity: 1 }], { duration: 180, easing: "cubic-bezier(0.2, 0, 0, 1)" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
}

/** The selected tab's content. Focusable so keyboard users can move from the tab list straight into the panel. */
export function TabPanel({ id, value, children }: { id: string; value: string; children: ReactNode }) {
  const panel = useRef<HTMLDivElement>(null);
  useEnterAnimation(panel, [value]);
  return <div ref={panel} role="tabpanel" id={`${id}-panel`} aria-labelledby={tabId(id, value)} tabIndex={0}>{children}</div>;
}

/* ================================================================ tables */
/** A column header: its text, or its text and classes (a column shown only from some width, `hidden sm:table-cell`, whose
 *  cells carry the same classes). */
export type TableHead = string | { label: string; className?: string };

/** `loading` shows placeholder rows until the first response arrives, so a list that is still loading is never shown
 *  as an empty one or as a bare header. Pass an `emptyTitle` that names the records ("No exceptions recorded").
 *  `busy`: the rows shown belong to a page being replaced (a server-paged list moving to another page, T3); they stay,
 *  dimmed and marked busy, until the new page arrives. */
export function Table({ head, children, empty, loading, busy, emptyTitle = "No records to show", emptyDescription, emptyAction }:
  { head: TableHead[]; children: ReactNode; empty?: boolean; loading?: boolean; busy?: boolean; emptyTitle?: string; emptyDescription?: ReactNode; emptyAction?: ReactNode }) {
  return (
    <div data-za-table aria-busy={busy || undefined} className={`scroll-thin overflow-x-auto transition-opacity duration-150 ${busy ? "opacity-60" : ""}`.trimEnd()}>
      <table className="min-w-full border-separate border-spacing-0">
        <thead><tr>{head.map((x, i) => {
          const h = typeof x === "string" ? { label: x, className: "" } : x;
          return <th key={`${h.label}-${i}`} className={`th border-b border-slate-200 ${h.className ?? ""}`.trimEnd()}>{h.label}</th>;
        })}</tr></thead>
        <tbody className="[&>tr]:transition-colors [&>tr]:duration-150 [&>tr:hover]:bg-slate-50/70 [&>tr>td]:border-b [&>tr>td]:border-slate-100">{children}</tbody>
      </table>
      {loading ? <LoadingSkeleton rows={4} /> : empty && <EmptyState title={emptyTitle} description={emptyDescription} action={emptyAction} compact />}
    </div>
  );
}

export type Column<T> = { key: string; header: string; render: (row: T) => ReactNode; sortValue?: (row: T) => string | number | null | undefined; className?: string };
export type SortState = { key: string; dir: "asc" | "desc" };

/** Client-side sorting by a column's `sortValue`; `toggle` sorts ascending first, then flips. Shared by these tables
 *  and the design-system DataTable (components/ds). */
export function useSortedRows<T>(rows: T[], columns: { key: string; sortValue?: (row: T) => string | number | null | undefined }[], defaultSort?: SortState) {
  const [sort, setSort] = useState<SortState | null>(defaultSort ?? null);
  const sorted = useMemo(() => {
    const col = sort && columns.find((c) => c.key === sort.key);
    if (!col?.sortValue) return rows;
    const v = col.sortValue;
    return [...rows].sort((a, b) => {
      const x = v(a) ?? "", y = v(b) ?? "";
      const r = x < y ? -1 : x > y ? 1 : 0;
      return sort!.dir === "asc" ? r : -r;
    });
  }, [rows, columns, sort]);
  const toggle = (key: string) => setSort((s) => ({ key, dir: s?.key === key && s.dir === "asc" ? "desc" : "asc" }));
  return { sorted, sort, toggle };
}

export function DataTable<T>({ columns, rows, rowKey, empty, defaultSort }:
  { columns: Column<T>[]; rows: T[]; rowKey: (r: T) => string; empty?: ReactNode; defaultSort?: SortState }) {
  const { sorted, sort, toggle } = useSortedRows(rows, columns, defaultSort);
  return (
    <div data-za-table className="scroll-thin overflow-x-auto">
      <table className="min-w-full border-separate border-spacing-0">
        <thead>
          <tr>
            {columns.map((c) => {
              const active = sort?.key === c.key;
              return (
                <th key={c.key} scope="col" className={`th border-b border-slate-200 ${c.className ?? ""}`}
                  aria-sort={active ? (sort!.dir === "asc" ? "ascending" : "descending") : undefined}>
                  {c.sortValue ? (
                    <button type="button" className="inline-flex items-center gap-1 rounded uppercase tracking-[inherit] transition-colors hover:text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400"
                      onClick={() => toggle(c.key)}>
                      {c.header}
                      {active ? (sort!.dir === "asc" ? <ArrowUp size={11} aria-hidden /> : <ArrowDown size={11} aria-hidden />) : <ArrowUpDown size={11} aria-hidden className="opacity-40" />}
                    </button>
                  ) : c.header}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {sorted.map((r) => (
            <tr key={rowKey(r)} className="transition-colors duration-150 hover:bg-slate-50/70">
              {columns.map((c) => <td key={c.key} className={`td border-b border-slate-100 ${c.className ?? ""}`}>{c.render(r)}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length === 0 && (empty ?? <EmptyState title="No records to show" compact />)}
    </div>
  );
}

/* ================================================================ feedback states */
export function EmptyState({ title, description, icon: Icon = Inbox, action, compact }:
  { title: string; description?: ReactNode; icon?: LucideIcon; action?: ReactNode; compact?: boolean }) {
  return (
    <div className={`flex flex-col items-center justify-center text-center ${compact ? "px-4 py-8" : "px-6 py-14"}`}>
      <span aria-hidden className={`flex items-center justify-center rounded-full bg-slate-100 text-slate-500 ${compact ? "h-9 w-9" : "h-11 w-11"}`}>
        <Icon size={compact ? 17 : 20} />
      </span>
      <p className="mt-3 text-[14px] font-medium leading-5 text-slate-800">{title}</p>
      {description && <p className="mt-1 max-w-md text-[13px] leading-5 text-slate-500">{description}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function LoadingSkeleton({ rows = 3, className = "" }: { rows?: number; className?: string }) {
  return (
    <div role="status" aria-busy="true" aria-label="Loading" className={`space-y-2.5 p-4 ${className}`}>
      {Array.from({ length: rows }, (_, i) => <div key={i} className="skeleton h-3.5" style={{ width: `${92 - (i % 3) * 14}%` }} />)}
    </div>
  );
}

/** Back-compatible loading indicator used across pages. */
export function Loading({ show }: { show: boolean }) {
  return show ? <LoadingSkeleton /> : null;
}

export function ErrorState({ error, title = "Something went wrong" }: { error: unknown; title?: string }) {
  if (!error) return null;
  return (
    <div role="alert" className="mb-4 flex items-start gap-2.5 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2.5 text-[13px] leading-5 text-red-800">
      <AlertCircle size={16} aria-hidden className="mt-0.5 shrink-0 text-red-600" />
      <div className="min-w-0">
        <span className="sr-only">{title}: </span>{errText(error)}
        {error instanceof ApiError && error.reference && (
          <div className="mt-0.5 text-[12px]">{error.reference.label}: <span className="mono select-all break-all">{error.reference.value}</span></div>
        )}
      </div>
    </div>
  );
}
/** Back-compatible name used across pages. */
export function ErrorBox({ error }: { error: unknown }) {
  return <ErrorState error={error} />;
}

/** Polite live region for the result of an action (WCAG 4.1.3). It stays mounted, so a result rendered into it later is
 *  announced once. Static explanatory notices stay outside it so they are not re-announced; errors use ErrorState's alert. */
export function LiveRegion({ children }: { children?: ReactNode }) {
  return <div role="status">{children}</div>;
}

/** What the person's roles cannot do on this page, as a compact chip under the page heading ("View only · Why?", or
 *  "Some actions unavailable · Why?") instead of a banner above the working area (frontend UX audit, finding 5). The chip
 *  is a disclosure: it opens the full explanation, keyboard and touch alike, without relying on a `title` tooltip. Each
 *  entry is a permission, or a list of which any one is enough; `actions` names, per entry (keyed by its permissions
 *  joined with "|"), what it blocks on this page. Each line says which roles can do it, so the person knows whom to ask.
 *  The buttons it explains say the same when pressed (GuardedButton). Display only; the backend decides. */
export function PermissionNote({ perms, actions, className = "-mt-2 mb-4" }:
  { perms: (string | string[])[]; actions?: Record<string, string>; className?: string }) {
  const { me } = useAuth();
  const missing = perms.map((p) => (Array.isArray(p) ? p : [p])).filter((any) => !any.some((p) => me?.permissions?.includes(p)));
  if (!me || !missing.length) return null;
  const viewOnly = missing.length === perms.length;
  // Someone without an organisation-wide role may still hold entity-scoped roles: never "none". The roles follow a colon,
  // with no brackets inside brackets (lib/roleWording.ts).
  const labels = roleLabels(me);
  const yourRole = rolesSubject(labels);
  return (
    <details data-za="permission-note" className={`${className} group max-w-3xl text-[13px]`}>
      <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-full border border-slate-200 bg-white px-2.5 py-1 text-[12px] font-medium leading-4 text-slate-700 transition-colors duration-150 hover:border-slate-300 hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 [&::-webkit-details-marker]:hidden">
        <Lock size={12} aria-hidden className="shrink-0 text-slate-500" />
        <span>{viewOnly ? "View only" : "Some actions unavailable"}<span className="sr-only"> for {yourRole}</span></span>
        <span aria-hidden className="text-slate-400">·</span>
        <span className="text-navy-700 group-open:hidden">Why?</span>
        <span className="hidden text-navy-700 group-open:inline">Hide</span>
      </summary>
      <div role="note" className="za-pop-in mt-2 rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 leading-5 text-slate-700">
        <span className="font-medium text-slate-800">{viewOnly ? `This page is view only for ${yourRole}:` : `Some actions here aren't available to ${yourRole}:`}</span> {rolesShown(labels)}.
        <ul className="mt-0.5 space-y-0.5">
          {missing.map((any) => {
            const key = any.join("|");
            const held = heldByText(any);
            return (
              <li key={key}>
                {actions?.[key] ? <><span className="font-medium">{actions[key]}: </span>needs</> : "Needs"} “{any.map(permissionText).join("” or “")}”{held ? <> — ask {/^[AEIOU]/i.test(held) ? "an" : "a"} {held}</> : <> — done by Zoiko&apos;s platform and content teams, not by an organisation role</>}.
              </li>
            );
          })}
        </ul>
      </div>
    </details>
  );
}

/** An action button the person's roles may not allow (frontend UX audit, finding 6). `blocked`: why it is unavailable
 *  (useCan().why or whyAny), undefined when it is allowed. A blocked button is aria-disabled, not disabled: it stays in
 *  the tab order, its reason is its accessible description, and pressing it (click, tap, Enter or Space) shows the
 *  reason instead of running the action; hovering shows it too, and Escape or moving away hides it. `disabled` keeps its
 *  native meaning for everything else (a request running, a form not complete). The action never runs while blocked.
 *  Display only: the backend refuses the request either way. */
export function GuardedButton({ blocked, disabled, onClick, className = "", children, type, ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { blocked?: string }) {
  const [open, setOpen] = useState<"" | "hover" | "pinned">("");
  const [pos, setPos] = useState<{ top: number; left?: number; right?: number; above: boolean } | null>(null);
  const btn = useRef<HTMLButtonElement>(null);
  const tipId = useId();
  useEffect(() => {
    if (!open) return;
    const hide = () => setOpen("");
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => { window.removeEventListener("scroll", hide, true); window.removeEventListener("resize", hide); };
  }, [open]);
  if (!blocked) {
    return <button type={type ?? "button"} {...rest} disabled={disabled} onClick={onClick} className={className}>{children}</button>;
  }
  // Placed in the viewport (fixed), so a table's scroll container cannot clip it; above the button near the bottom edge,
  // and aligned to the button's right edge where its left edge would run past the viewport (scrollbar excluded).
  const show = (how: "hover" | "pinned") => {
    const r = btn.current?.getBoundingClientRect();
    if (!r) return;
    const above = r.bottom + 96 > window.innerHeight;
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const top = above ? r.top - 6 : r.bottom + 6;
    setPos(r.left + 320 > vw - 8 ? { top, right: Math.max(8, vw - r.right), above } : { top, left: Math.max(8, r.left), above });
    setOpen(how);
  };
  return (
    <>
      <button ref={btn} type="button" {...rest} aria-disabled="true"
        aria-describedby={[rest["aria-describedby"], tipId].filter(Boolean).join(" ")}
        className={`${className} cursor-not-allowed opacity-50`}
        onClick={(e) => { e.preventDefault(); if (open === "pinned") setOpen(""); else show("pinned"); }}
        onMouseEnter={() => { if (!open) show("hover"); }} onMouseLeave={() => { if (open === "hover") setOpen(""); }}
        onBlur={() => setOpen("")}
        onKeyDown={(e) => { if (e.key === "Escape" && open) { e.stopPropagation(); setOpen(""); } }}>
        {children}
      </button>
      <span id={tipId} className="sr-only">{blocked}</span>
      {open && pos && (
        <span aria-hidden className="za-fade-in fixed z-[75] w-max max-w-[min(320px,calc(100vw-16px))] rounded-md bg-slate-900 px-2.5 py-1.5 text-left text-[12px] font-medium leading-4 text-white shadow-md"
          style={{ top: pos.top, left: pos.left, right: pos.right, transform: pos.above ? "translateY(-100%)" : undefined }}>
          {blocked}
        </span>
      )}
    </>
  );
}

/** Status colours match the badges: info is navy, warning amber, success emerald (errors are ErrorState's red). */
export function Notice({ children, tone = "info" }: { children: ReactNode; tone?: "info" | "warn" | "good" }) {
  const c = tone === "warn" ? "border-amber-200 bg-amber-50 text-amber-900" : tone === "good" ? "border-emerald-200 bg-emerald-50 text-emerald-900" : "border-navy-100 bg-navy-50 text-navy-950";
  const ic = tone === "warn" ? "text-amber-600" : tone === "good" ? "text-emerald-600" : "text-navy-600";
  const Icon = tone === "warn" ? AlertCircle : tone === "good" ? CheckCircle2 : Info;
  return (
    <div className={`flex items-start gap-2.5 rounded-lg border px-3.5 py-2.5 text-[13px] leading-5 ${c}`}>
      <Icon size={16} aria-hidden className={`mt-0.5 shrink-0 ${ic}`} />
      <div className="min-w-0">{children}</div>
    </div>
  );
}

/* ================================================================ small display helpers */
/** Abbreviated digest or identifier. The toggle reports its expanded state; the full value can then be copied, with the
 *  outcome announced through a status message. Used for IDs as well as digests, so its name stays neutral. */
export function Hash({ value, n = 12 }: { value?: string | null; n?: number }) {
  const [full, setFull] = useState(false);
  const [copied, setCopied] = useState<"" | "ok" | "fail">("");
  useEffect(() => {
    if (!copied) return;
    const t = setTimeout(() => setCopied(""), 4000);
    return () => clearTimeout(t);
  }, [copied]);
  if (!value) return <span>—</span>;
  const shown = full ? value : short(value, n);
  const copy = async () => {
    try { await navigator.clipboard.writeText(value); setCopied("ok"); } catch { setCopied("fail"); }
  };
  return (
    <>
      <button type="button" onClick={() => setFull(!full)} aria-expanded={full} aria-label={`${full ? "Full value" : "Abbreviated value"} ${shown}`}
        title="Show full digest (a digest alone does not prove completeness or legal truth)"
        className="mono rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-700 hover:bg-slate-200">
        {shown}
      </button>
      {full && <>
        <button type="button" onClick={copy} aria-label="Copy full value" className="ml-1 rounded px-1 text-[11px] font-medium text-navy-700 hover:underline">Copy</button>
        <span role="status" className="ml-1 text-[11px] text-slate-500">{copied === "ok" ? "Copied" : copied === "fail" ? "Copy failed. Select the value and copy it manually." : ""}</span>
      </>}
    </>
  );
}

export function Json({ value, max = 380 }: { value: unknown; max?: number }) {
  return <pre className="scroll-thin mono overflow-auto rounded-md border border-slate-200 bg-slate-50 p-3 text-[11px] leading-relaxed text-slate-800" style={{ maxHeight: max }}>{JSON.stringify(value, null, 2)}</pre>;
}

export function A({ href, children }: { href: string; children: ReactNode }) {
  return <Link href={href} className="font-medium text-navy-700 underline-offset-2 hover:text-navy-900 hover:underline">{children}</Link>;
}

/** Shown on hover or focus (WCAG 1.4.13): Escape dismisses it without moving focus or the pointer, and the gap to the
 *  bubble is padding, so the pointer can move onto it without it closing. It never takes focus. `bubbleClassName`
 *  replaces the bubble's look (the design-system Tooltip themes it); `describe` points a single child element at the
 *  bubble with aria-describedby, for triggers whose name does not already say what the tooltip says. */
export function Tooltip({ content, children, side = "top", bubbleClassName = "whitespace-nowrap rounded-md bg-slate-900 px-2 py-1 text-[12px] font-medium leading-4 text-white shadow-md", describe = false }:
  { content: ReactNode; children: ReactNode; side?: "top" | "right" | "bottom"; bubbleClassName?: string; describe?: boolean }) {
  const [open, setOpen] = useState(false);
  const tipId = useId();
  const trigger = describe && isValidElement<{ "aria-describedby"?: string }>(children)
    ? cloneElement(children, { "aria-describedby": [children.props["aria-describedby"], tipId].filter(Boolean).join(" ") })
    : children;
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);
  const pos = side === "right" ? "left-full top-1/2 pl-2 -translate-y-1/2" : side === "bottom" ? "left-1/2 top-full pt-1.5 -translate-x-1/2" : "bottom-full left-1/2 pb-1.5 -translate-x-1/2";
  return (
    <span className="relative inline-flex" onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)} onFocus={() => setOpen(true)} onBlur={() => setOpen(false)}>
      {trigger}
      <span role="tooltip" id={tipId} className={`absolute z-50 ${open ? "za-fade-in block" : "hidden"} ${pos}`}>
        <span className={`block ${bubbleClassName}`}>{content}</span>
      </span>
    </span>
  );
}

/* ================================================================ overlays (focus-trapped, Escape closes) */
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Open overlays in opening order. Only the topmost one handles Escape and the Tab trap, so closing a modal nested in a
// drawer leaves the drawer open (every open overlay listens on `document`).
const openDialogs: object[] = [];

/** Dialog behaviour shared by every modal surface here and in components/ds: initial focus in the body, a Tab trap,
 *  Escape for the topmost overlay only, and focus returned to where it was. The panel needs tabIndex={-1}.
 *  Escape calls the dialog's current `onClose` (H15). It used to keep the one given when the dialog opened, so a close
 *  that checks state (for example "not while saving") was bypassed by Escape; refs that dialogs use for this still work. */
export function useDialog(open: boolean, onClose: () => void, panel: RefObject<HTMLDivElement | null>) {
  const close = useRef(onClose);
  useLayoutEffect(() => { close.current = onClose; });
  useEffect(() => {
    if (!open) return;
    const token = {};
    openDialogs.push(token);
    const prev = document.activeElement as HTMLElement | null;
    // Start in the content, not on the header's Close button: the first field of a form, or the first button of a
    // confirmation, which is always Cancel, the least destructive choice. Content with nothing focusable focuses the panel.
    const first = panel.current?.querySelector("[data-dialog-body]")?.querySelector<HTMLElement>(FOCUSABLE);
    (first ?? panel.current)?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (openDialogs[openDialogs.length - 1] !== token) return;
      if (e.key === "Escape") { e.stopPropagation(); close.current(); return; }
      if (e.key !== "Tab" || !panel.current) return;
      const els = Array.from(panel.current.querySelectorAll<HTMLElement>(FOCUSABLE));
      if (!els.length) return;
      const [a, z] = [els[0], els[els.length - 1]];
      if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
      else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      openDialogs.splice(openDialogs.indexOf(token), 1);
      prev?.focus?.();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
}

/** `busy` (H15): a request the dialog sent is still running, so Escape, the backdrop and the Close button do nothing
 *  (the Close button is disabled). Closing then would hide the outcome of a write that may still be saved, and reopening
 *  would allow it to be sent again. Pass the dialog's own busy state; its Cancel button should be disabled with it. */
export function Modal({ open, onClose, title, children, size = "md", busy = false }:
  { open: boolean; onClose: () => void; title: string; children: ReactNode; size?: "sm" | "md" | "lg"; busy?: boolean }) {
  const panel = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const close = () => { if (!busy) onClose(); };
  useDialog(open, close, panel);
  if (!open) return null;
  const w = size === "sm" ? "max-w-md" : size === "lg" ? "max-w-4xl" : "max-w-2xl";
  return (
    <div className="za-overlay-in fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-slate-900/40 p-4 pt-[10vh] dark:bg-scrim" onMouseDown={close}>
      <div ref={panel} role="dialog" aria-modal="true" aria-labelledby={titleId} aria-busy={busy || undefined} tabIndex={-1}
        className={`za-dialog-in w-full ${w} rounded-xl border border-slate-200 bg-white shadow-xl focus:outline-none`} onMouseDown={(e) => e.stopPropagation()}>
        <header className="flex items-center justify-between gap-3 border-b border-slate-200 py-3.5 pl-5 pr-3">
          <h3 id={titleId} className="text-[15px] font-semibold leading-6 text-slate-900">{title}</h3>
          <IconButton label="Close" icon={X} onClick={close} disabled={busy} />
        </header>
        <div className="p-5" data-dialog-body>{children}</div>
      </div>
    </div>
  );
}

/** `busy`: as for Modal. */
export function Drawer({ open, onClose, title, children, side = "right", width = "max-w-2xl", busy = false }:
  { open: boolean; onClose: () => void; title: string; children: ReactNode; side?: "left" | "right"; width?: string; busy?: boolean }) {
  const panel = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const close = () => { if (!busy) onClose(); };
  useDialog(open, close, panel);
  if (!open) return null;
  return (
    <div className="za-overlay-in fixed inset-0 z-50 bg-slate-900/30 dark:bg-scrim" onMouseDown={close}>
      <div ref={panel} role="dialog" aria-modal="true" aria-labelledby={titleId} aria-busy={busy || undefined} tabIndex={-1} onMouseDown={(e) => e.stopPropagation()}
        className={`absolute inset-y-0 ${side === "left" ? "za-drawer-left left-0 border-r" : "za-drawer-right right-0 border-l"} flex w-full ${width} flex-col border-slate-200 bg-white shadow-xl focus:outline-none`}>
        <header className="flex shrink-0 items-center justify-between border-b border-slate-200 px-4 py-3">
          <h3 id={titleId} className="text-[15px] font-semibold leading-5 text-slate-900">{title}</h3>
          <IconButton label="Close" icon={X} onClick={close} disabled={busy} />
        </header>
        <div className="scroll-thin flex-1 overflow-y-auto p-4" data-dialog-body>{children}</div>
      </div>
    </div>
  );
}

/** Confirmation step for a consequential action. Cancel, Escape, the close button and the backdrop send nothing. While
 *  the request runs, both buttons are disabled and the dialog stays open; an API error is shown in place for a retry. */
export function ConfirmDialog({ title, children, confirm, busyLabel = "Submitting…", danger = false, onConfirm, onClose }: {
  title: string; children: ReactNode; confirm: string; busyLabel?: string; danger?: boolean;
  onConfirm: () => Promise<unknown>; onClose: () => void;
}) {
  const a = useAction();
  const busy = useRef(false);  // blocks a second confirm in the same tick, before `a.busy` disables the button
  const close = () => { if (!busy.current) onClose(); };
  const submit = () => {
    if (busy.current) return;
    busy.current = true;
    a.run(async () => {
      try { await onConfirm(); } finally { busy.current = false; }
      onClose();
    });
  };
  return (
    <Modal open onClose={close} title={title} size="sm">
      <div className="space-y-2 text-[13px] text-slate-700">{children}</div>
      {!!a.error && <div className="mt-3"><ErrorBox error={a.error} /></div>}
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={a.busy} onClick={close}>Cancel</button>
        <button type="button" className={danger ? "btn-danger" : "btn-primary"} disabled={a.busy} aria-busy={a.busy} onClick={submit}>{a.busy ? busyLabel : confirm}</button>
      </div>
    </Modal>
  );
}

/** Disclosure pattern: a button showing a panel of ordinary links and buttons reached with Tab, so no menu role or
 *  arrow keys. Escape closes and returns focus to the button; tabbing out or clicking outside closes it too. Shared by
 *  Dropdown and the design-system DropdownMenu (components/ds). */
export function useDisclosure() {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const btn = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const close = useCallback(() => { setOpen(false); btn.current?.focus(); }, []);
  useEffect(() => {
    if (!open) return;
    const outside = (e: Event) => { if (root.current && !root.current.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") close(); };
    document.addEventListener("mousedown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", outside); document.removeEventListener("focusin", outside); document.removeEventListener("keydown", onKey); };
  }, [open, close]);
  return { open, setOpen, root, btn, panelId, close };
}

export function Dropdown({ button, label, children, align = "right", buttonClassName = "", menuClassName = "w-64" }:
  { button: ReactNode; label: string; children: ReactNode | ((close: () => void) => ReactNode); align?: "left" | "right"; buttonClassName?: string; menuClassName?: string }) {
  const { open, setOpen, root, btn, panelId, close } = useDisclosure();
  return (
    <div ref={root} className="relative">
      <button ref={btn} type="button" aria-label={label} aria-expanded={open} aria-controls={open ? panelId : undefined} onClick={() => setOpen(!open)} className={buttonClassName}>{button}</button>
      {open && (
        <div id={panelId} className={`za-pop-in absolute z-40 mt-2 overflow-hidden rounded-lg border border-slate-200 bg-white py-1 shadow-lg ${align === "right" ? "right-0 origin-top-right" : "left-0 origin-top-left"} ${menuClassName}`}>
          {typeof children === "function" ? children(close) : children}
        </div>
      )}
    </div>
  );
}

export function DropdownItem({ icon: Icon, children, onClick, href, danger }: { icon?: LucideIcon; children: ReactNode; onClick?: () => void; href?: string; danger?: boolean }) {
  const cls = `flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13px] leading-5 transition-colors duration-100 focus-visible:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-navy-400 ${danger ? "text-red-700 hover:bg-red-50" : "text-slate-700 hover:bg-slate-50 hover:text-slate-900"}`;
  const inner = <>{Icon && <Icon size={15} aria-hidden className={danger ? "" : "text-slate-500"} />}{children}</>;
  return href ? <Link href={href} onClick={onClick} className={cls}>{inner}</Link> : <button type="button" onClick={onClick} className={cls}>{inner}</button>;
}

/* ================================================================ toasts */
export type ToastTone = "info" | "good" | "warn" | "bad";
export type ToastItem = { id: number; text: string; tone: ToastTone };
/** What useToast() returns. A provider (this one, or the design-system ToastProvider) supplies `push`, so callers work
 *  under either. */
export const ToastContext = createContext<(text: string, tone?: ToastTone) => void>(() => {});
const ToastCtx = ToastContext;

/** The queue behind a toast viewport: `push` adds a message that leaves after 4.5 s; `dismiss` removes one early. A
 *  message identical to one already showing (same text and tone) is not added again, so a repeated outcome is not
 *  stacked or announced twice. */
export function useToastQueue() {
  const [items, setItems] = useState<ToastItem[]>([]);
  const dismiss = useCallback((id: number) => setItems((x) => x.filter((t) => t.id !== id)), []);
  const push = useCallback((text: string, tone: ToastTone = "info") => {
    const id = Date.now() + Math.random();
    setItems((x) => (x.some((t) => t.text === text && t.tone === tone) ? x : [...x, { id, text, tone }]));
    setTimeout(() => dismiss(id), 4500);  // a no-op when the message was already showing
  }, [dismiss]);
  return { items, push, dismiss };
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const { items, push } = useToastQueue();
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div aria-live="polite" className="fixed bottom-4 right-4 z-[70] flex w-80 flex-col gap-2">
        {items.map((t) => {
          const c = t.tone === "good" ? "border-emerald-200" : t.tone === "warn" ? "border-amber-200" : t.tone === "bad" ? "border-red-200" : "border-slate-200";
          const ic = t.tone === "good" ? "text-emerald-600" : t.tone === "warn" ? "text-amber-600" : t.tone === "bad" ? "text-red-600" : "text-navy-600";
          const Icon = t.tone === "good" ? CheckCircle2 : t.tone === "bad" ? XCircle : t.tone === "warn" ? AlertCircle : Info;
          return (
            <div key={t.id} className={`za-toast-in flex items-start gap-2.5 rounded-lg border bg-white px-3.5 py-3 text-[13px] leading-5 text-slate-800 shadow-lg ${c}`}>
              <Icon size={16} aria-hidden className={`mt-0.5 shrink-0 ${ic}`} />{t.text}
            </div>
          );
        })}
      </div>
    </ToastCtx.Provider>
  );
}
export const useToast = () => useContext(ToastCtx);

/* ================================================================ async action state */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [result, setResult] = useState<any>(null);
  // One run at a time (H15): a second activation before the first has finished (a double click, Enter pressed again in a
  // form, another button sharing this hook) is ignored rather than sent again, because no write endpoint takes an
  // idempotency key. A ref, because `busy` is state and only takes effect on the next render.
  const running = useRef(false);
  const run = async (fn: () => Promise<any>) => {
    if (running.current) return undefined;
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      const r = await fn();
      setResult(r);
      return r;
    } catch (e) {
      setError(e);
    } finally {
      running.current = false;
      setBusy(false);
    }
  };
  return { busy, error, result, run, setError };
}
