"use client";

/* Form parts of the public account pages (sign in, register, verify, onboarding, password reset), drawn as the sign-in
   card was designed: navy text, the brand orange for the primary action and links, fluid sizes from AuthLayout's
   --lg-* variables so a card fits a laptop viewport. */

import { useState } from "react";
import type { LucideIcon } from "lucide-react";
import { AlertCircle, Check, CheckCircle2, Clock3, Eye, EyeOff, Info, Loader2, Lock, TriangleAlert } from "lucide-react";

// Orange text on white uses #b05d12 (4.7:1, WCAG AA for small text); the brand orange itself is too light for text.
export const ORANGE_LINK = "rounded text-[14px] font-medium leading-[1.4] text-[#b05d12] hover:text-brand-800 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 disabled:opacity-50 md:text-(length:--lg-text)";
export const LINK = "inline-flex items-center gap-1.5 rounded text-[14px] font-medium text-navy-700 hover:text-navy-900 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 disabled:opacity-50";
// White bold 19px text is large text; the gradient behind it stays above 3:1.
export const PRIMARY = "mt-(--lg-gap-xs) inline-flex h-(--lg-btn-h) w-full items-center justify-center gap-2.5 rounded-[10px] bg-linear-to-r from-[#e0842c] to-[#c4651a] text-[19px] font-bold text-white shadow-[0_12px_24px_-12px_rgba(196,101,26,0.8)] transition-[filter] hover:brightness-95 active:brightness-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-500 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:brightness-100";
export const SECONDARY = "inline-flex h-(--lg-sso-h) w-full items-center justify-center gap-2 rounded-lg border border-[#cfd7e0] bg-white px-4 text-(length:--lg-text) font-semibold text-navy-900 transition-colors hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 disabled:cursor-not-allowed disabled:opacity-60";
export const LABEL = "mb-(--lg-gap-xs) block text-[14px] font-medium leading-[1.4] text-[#172b3a] md:text-(length:--lg-text)";
const INPUT = "input h-(--lg-field-h) rounded-lg text-(length:--lg-text) placeholder:text-slate-500 read-only:bg-slate-50 read-only:text-slate-700";
const FIELD_ICON = "pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-slate-400";
const fieldBorder = (error?: string) => (error ? "border-red-500 focus:border-red-600 focus:ring-red-100" : "border-[#8494a7]");

export function ViewHeading({ title, subtitle }: { title: string; subtitle?: React.ReactNode }) {
  return (
    <div className="text-center">
      <h1 className="text-(length:--lg-h1) font-bold leading-[1.2] tracking-[-0.02em] text-navy-950">{title}</h1>
      {subtitle && <p className="mt-0.5 text-(length:--lg-sub) leading-[1.4] text-slate-600">{subtitle}</p>}
    </div>
  );
}

export function FieldError({ id, className = "mt-1", children }: { id: string; className?: string; children: React.ReactNode }) {
  return (
    <p id={id} className={`flex items-start gap-1.5 text-[12px] leading-5 text-red-700 ${className}`}>
      <AlertCircle size={14} aria-hidden className="mt-0.5 shrink-0" />{children}
    </p>
  );
}

const TONES = {
  error: { box: "border-red-200 bg-red-50 text-red-800", icon: AlertCircle, iconCls: "text-red-600" },
  warning: { box: "border-amber-200 bg-amber-50 text-amber-900", icon: TriangleAlert, iconCls: "text-amber-700" },
  info: { box: "border-slate-200 bg-slate-50 text-slate-700", icon: Info, iconCls: "text-navy-600" },
  success: { box: "border-emerald-200 bg-emerald-50 text-emerald-900", icon: CheckCircle2, iconCls: "text-emerald-700" },
} as const;

/** A message in the card. Errors are alerts (announced at once); the others are status messages. */
export function Notice({ tone, id, className = "mb-(--lg-gap-sm)", children }:
  { tone: keyof typeof TONES; id?: string; className?: string; children: React.ReactNode }) {
  const t = TONES[tone];
  const Icon = t.icon;
  return (
    <div id={id} role={tone === "error" ? "alert" : "status"} className={`flex gap-2 rounded-lg border px-3 py-2 text-[12.5px] leading-[1.45] ${t.box} ${className}`}>
      <Icon size={15} aria-hidden className={`mt-px shrink-0 ${t.iconCls}`} />
      <div className="min-w-0 flex-1">{children}</div>
    </div>
  );
}

export function RevealButton({ shown, onToggle, controls, label, disabled }: { shown: boolean; onToggle: () => void; controls: string; label: string; disabled?: boolean }) {
  return (
    <button type="button" onClick={onToggle} aria-pressed={shown} aria-controls={controls} aria-label={`Show ${label}`} disabled={disabled}
      className="absolute right-2 top-1/2 flex h-9 w-9 -translate-y-1/2 items-center justify-center rounded-md text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 disabled:opacity-50">
      {shown ? <EyeOff size={19} strokeWidth={1.6} aria-hidden /> : <Eye size={19} strokeWidth={1.6} aria-hidden />}
    </button>
  );
}

type InputProps = {
  id: string; label: string; value: string; onChange: (e: React.ChangeEvent<HTMLInputElement>) => void; error?: string;
  hint?: string; disabled?: boolean; inputRef?: React.Ref<HTMLInputElement>; optional?: boolean;
};

const describedBy = (id: string, error?: string, hint?: string, extra?: string | false) =>
  [error ? `${id}-error` : hint ? `${id}-hint` : null, extra || null].filter(Boolean).join(" ") || undefined;

export function TextField({ id, label, error, hint, icon: Icon, type = "text", inputRef, optional, readOnly, ...input }:
  InputProps & { icon: LucideIcon; type?: "text" | "email" | "tel" | "url"; autoComplete: string; placeholder?: string; maxLength?: number; readOnly?: boolean }) {
  const email = type === "email";
  const literal = email || type === "url";  // typed exactly: no capitalisation or spelling correction
  return (
    <div>
      <label htmlFor={id} className={LABEL}>{label}{optional && <span className="font-normal text-slate-500"> (optional)</span>}</label>
      <div className="relative">
        <Icon size={18} strokeWidth={1.6} aria-hidden className={FIELD_ICON} />
        <input ref={inputRef} id={id} type={type} inputMode={type === "text" ? undefined : type} autoCapitalize={literal ? "none" : undefined} spellCheck={literal ? false : undefined}
          required={!optional} aria-required={optional ? undefined : true} aria-invalid={!!error} aria-describedby={describedBy(id, error, hint)}
          readOnly={readOnly} {...input}
          className={`${INPUT} pl-11 pr-3 ${fieldBorder(error)}`} />
      </div>
      {hint && !error && <p id={`${id}-hint`} className="mt-1 text-[12px] leading-5 text-slate-600">{hint}</p>}
      {error && <FieldError id={`${id}-error`}>{error}</FieldError>}
    </div>
  );
}

/** A password input with show/hide and a Caps Lock warning. `after` sits on the row under the field (sign-in puts
 *  "Forgot password?" there), beside the error, hint and warning, so they don't add to the card's height. */
export function PasswordField({ id, label, error, hint, autoComplete = "new-password", inputRef, after, placeholder, hintId, ...input }:
  Omit<InputProps, "optional"> & { autoComplete?: "new-password" | "current-password"; after?: React.ReactNode; placeholder?: string;
    /** A hint drawn elsewhere (under a pair of fields) that describes this one while it has no error. */
    hintId?: string }) {
  const [show, setShow] = useState(false);
  const [capsLock, setCapsLock] = useState(false);
  const hintShown = !!hint && !error;  // the policy error repeats the hint, so only one shows
  const caps = (e: React.KeyboardEvent) => setCapsLock(e.getModifierState("CapsLock"));
  const below = error || hintShown || capsLock || after;
  return (
    <div>
      <label htmlFor={id} className={LABEL}>{label}</label>
      <div className="relative">
        <Lock size={18} strokeWidth={1.6} aria-hidden className={FIELD_ICON} />
        <input ref={inputRef} id={id} type={show ? "text" : "password"} autoComplete={autoComplete} required aria-required="true" aria-invalid={!!error}
          aria-describedby={[error ? `${id}-error` : hintShown ? `${id}-hint` : hintId, capsLock ? `${id}-caps` : null].filter(Boolean).join(" ") || undefined}
          placeholder={placeholder}
          onKeyDown={caps} onKeyUp={caps} onBlur={() => setCapsLock(false)} {...input}
          className={`${INPUT} pl-11 pr-12 ${fieldBorder(error)}`} />
        <RevealButton shown={show} onToggle={() => setShow(!show)} controls={id} label={label.toLowerCase()} disabled={input.disabled} />
      </div>
      {below && (
        <div className="mt-(--lg-gap-xs) flex items-start justify-between gap-3">
          <div className="min-w-0">
            {error && <FieldError id={`${id}-error`} className="mt-0">{error}</FieldError>}
            {hintShown && <p id={`${id}-hint`} className="text-[12px] leading-5 text-slate-600">{hint}</p>}
            {capsLock && <p id={`${id}-caps`} className="text-[12px] leading-5 text-amber-800">Caps Lock is on.</p>}
          </div>
          {after}
        </div>
      )}
    </div>
  );
}

export function SelectField({ id, label, value, onChange, error, disabled, icon: Icon, placeholder, options }: {
  id: string; label: string; value: string; onChange: (e: React.ChangeEvent<HTMLSelectElement>) => void; error?: string; disabled?: boolean;
  icon: LucideIcon; placeholder: string; options: { value: string; label: string }[];
}) {
  return (
    <div>
      <label htmlFor={id} className={LABEL}>{label}</label>
      <div className="relative">
        <Icon size={18} strokeWidth={1.6} aria-hidden className={FIELD_ICON} />
        <select id={id} value={value} onChange={onChange} disabled={disabled} required aria-required="true" aria-invalid={!!error}
          aria-describedby={error ? `${id}-error` : undefined}
          className={`${INPUT} pl-11 ${value ? "" : "text-slate-500"} ${fieldBorder(error)}`}>
          {/* The chevron is the `input` utility's own (app/globals.css), drawn in place of the browser's. */}
          <option value="" disabled>{placeholder}</option>
          {options.map((o) => <option key={o.value} value={o.value} className="text-slate-900">{o.label}</option>)}
        </select>
      </div>
      {error && <FieldError id={`${id}-error`}>{error}</FieldError>}
    </div>
  );
}

export function Checkbox({ id, checked, onChange, error, disabled, children }:
  { id: string; checked: boolean; onChange: (checked: boolean) => void; error?: string; disabled?: boolean; children: React.ReactNode }) {
  return (
    <div>
      <div className="flex items-start gap-2.5">
        <input id={id} type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} disabled={disabled}
          aria-invalid={!!error} aria-describedby={error ? `${id}-error` : undefined} required aria-required="true"
          className={`mt-0.5 size-4.5 shrink-0 cursor-pointer rounded border accent-[#c4651a] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 focus-visible:ring-offset-1 ${error ? "border-red-500" : "border-[#8494a7]"}`} />
        <label htmlFor={id} className="cursor-pointer text-[13px] leading-[1.45] text-slate-700 md:text-[13.5px]">{children}</label>
      </div>
      {error && <FieldError id={`${id}-error`}>{error}</FieldError>}
    </div>
  );
}

export function SubmitButton({ busy, disabled, label, busyLabel, icon: Icon }:
  { busy: boolean; disabled?: boolean; label: string; busyLabel: string; icon?: LucideIcon }) {
  return (
    <button type="submit" disabled={busy || disabled} aria-busy={busy} className={PRIMARY}>
      {busy
        ? <><Loader2 size={18} aria-hidden className="motion-safe:animate-spin" />{busyLabel}</>
        : <>{label}{Icon && <Icon size={21} strokeWidth={2.25} aria-hidden />}</>}
    </button>
  );
}

/** The registration journey's steps (app/register, app/verify-email): the progress indicator's labels. */
export const REGISTRATION_STEPS = ["Account", "Organisation", "Verify email", "Review"] as const;

/** A progress indicator for a multi-step form: completed steps are ticked, the current one is ringed in the brand
 *  orange and marked aria-current="step"; colour is never the only cue (each step is numbered or ticked and named). */
export function StepIndicator({ steps = REGISTRATION_STEPS, current, className = "mb-(--lg-gap-md)" }:
  { steps?: readonly string[]; current: number; className?: string }) {
  return (
    <nav aria-label="Registration progress" className={className}>
      <p className="sr-only">Step {Math.min(current + 1, steps.length)} of {steps.length}: {steps[Math.min(current, steps.length - 1)]}</p>
      <ol className="flex items-start">
        {steps.map((label, i) => {
          const done = i < current, here = i === current;
          return (
            <li key={label} aria-current={here ? "step" : undefined} className="relative flex min-w-0 flex-1 flex-col items-center">
              {i > 0 && <span aria-hidden className={`absolute left-0 right-1/2 top-[13px] h-0.5 ${i <= current ? "bg-navy-700" : "bg-slate-200"}`} />}
              {i < steps.length - 1 && <span aria-hidden className={`absolute left-1/2 right-0 top-[13px] h-0.5 ${done ? "bg-navy-700" : "bg-slate-200"}`} />}
              <span aria-hidden className={`relative z-10 flex size-7 items-center justify-center rounded-full text-[12px] font-semibold ${done
                ? "bg-navy-700 text-white" : here ? "bg-white text-[#b05d12] ring-2 ring-[#c4651a]" : "bg-white text-slate-500 ring-1 ring-slate-300"}`}>
                {done ? <Check size={14} strokeWidth={3} /> : i + 1}
              </span>
              <span className={`mt-1.5 truncate px-0.5 text-[11.5px] leading-4 md:text-[12px] ${here ? "font-semibold text-navy-900" : done ? "text-navy-800" : "text-slate-500"}`}>
                {label}<span className="sr-only">{done ? " (completed)" : here ? " (current step)" : ""}</span>
              </span>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

/** An organisation's "Pending review" status as a labelled chip: icon and text, never colour alone. */
export function PendingChip() {
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-300 bg-amber-50 px-2.5 py-0.5 text-[12px] font-semibold text-amber-900">
      <Clock3 size={13} strokeWidth={2.25} aria-hidden />Pending review
    </span>
  );
}

/** "or continue with email" and similar dividers between the provider buttons and the form. */
export function Divider({ children }: { children: React.ReactNode }) {
  return (
    <div className="my-(--lg-gap-sm) flex items-center gap-3 text-[13px] leading-5 text-slate-500 xl:text-[14px]">
      <span aria-hidden className="h-px flex-1 bg-[#dde3ea]" />{children}<span aria-hidden className="h-px flex-1 bg-[#dde3ea]" />
    </div>
  );
}
