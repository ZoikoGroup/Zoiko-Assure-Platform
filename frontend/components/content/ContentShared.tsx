"use client";

import { type ReactNode, useRef, useState } from "react";
import { personaOf, useAuth } from "@/lib/actor";
import { AUTHOR, CONTENT_READERS, LEGAL_REVIEW, outcomeUncertain, ruleStatusTone } from "@/lib/contentOps";
import { singleFlight } from "@/lib/issues";
import { permissionText, useCan } from "@/lib/roles";
import { Badge, ErrorBox, FieldError, Notice } from "@/components/ui";

/* Shared by the content-operations screens (components/content, app/sources/…): who may author, verify and check
   catalog content, and one guarded way to send a catalog write. The backend guards decide; these only decide what
   is offered (lib/contentOps.ts lists them). */

export function useContentRole() {
  const { me } = useAuth();
  const { can, canAny } = useCan();
  const persona = personaOf(me);
  const platform = persona !== "tenant";
  return {
    persona,
    /** Organization users read the catalog; every catalog write is a Zoiko platform function. */
    isOrganization: persona === "tenant",
    canAuthor: platform && can(AUTHOR),
    canVerify: platform && can(LEGAL_REVIEW),
    canCheck: platform && canAny(CONTENT_READERS),
  };
}

/** Said once to organization users, in place of buttons they could never use. */
export function OrganizationReadOnlyNote() {
  return (
    <Notice>
      Requirements, provisions and obligation definitions are authored, verified and linked by Zoiko content operations.
      Your organization reads them here; changes reach you through signed content releases.
    </Notice>
  );
}

/** Which content permission a Zoiko staff member lacks for an action, said plainly (no disabled button without why). */
export function MissingPermission({ perm, what }: { perm: string; what: string }) {
  return <p className="text-xs text-slate-600">{what} needs “{permissionText(perm)}”.</p>;
}

export type WriteOutcome<T> =
  | { kind: "done"; value: T; confirmed: boolean }
  | { kind: "refused"; error: unknown }
  | { kind: "not_recorded"; error: unknown }
  | { kind: "unknown"; error: unknown }
  | { kind: "dropped" };

/** One catalog write at a time (a second click in the same tick is dropped). A refusal is definite. When no answer
 *  arrived (or a server fault), `check` reads the record again and says whether the change is recorded; nothing is
 *  ever sent twice on its own. */
export function useGuardedWrite() {
  const guard = useRef(singleFlight()).current;
  const [busy, setBusy] = useState(false);
  // Read when a dialog is asked to close: the shared dialog hook keeps the close handler of its first render for Escape,
  // so a state value read there would be stale; the ref is current.
  const busyRef = useRef(false);
  const [outcome, setOutcome] = useState<WriteOutcome<unknown> | null>(null);
  async function run<T>(send: () => Promise<T>, check: () => Promise<boolean>): Promise<WriteOutcome<T>> {
    const r = await guard(async (): Promise<WriteOutcome<T>> => {
      busyRef.current = true;
      setBusy(true);
      setOutcome(null);
      try {
        return { kind: "done", value: await send(), confirmed: false };
      } catch (e) {
        if (!outcomeUncertain(e)) return { kind: "refused", error: e };
        try {
          return (await check()) ? { kind: "done", value: undefined as T, confirmed: true } : { kind: "not_recorded", error: e };
        } catch {
          return { kind: "unknown", error: e };
        }
      } finally {
        busyRef.current = false;
        setBusy(false);
      }
    });
    const out: WriteOutcome<T> = r ?? { kind: "dropped" };
    if (out.kind !== "dropped") setOutcome(out as WriteOutcome<unknown>);
    return out;
  }
  return { busy, busyRef, outcome, run, clear: () => setOutcome(null) };
}

/** A published rule's standing on today's date (engines/catalog.py rule_effective_status), with its own tone: these
 *  codes are not in the shared status lists, and an unrecognized-code badge would misstate them. */
export function RuleStatus({ code }: { code: string | null | undefined }) {
  const tone = ruleStatusTone(code);
  return <Badge code={code ?? undefined} tone={tone ?? undefined} label={code ?? "—"} />;
}

/** What a failed write means for the person: refused (as the server said), not recorded, or not known. */
export function WriteProblem({ outcome, what }: { outcome: WriteOutcome<unknown> | null; what: string }) {
  if (!outcome) return null;
  if (outcome.kind === "refused") return <ErrorBox error={outcome.error} />;
  if (outcome.kind === "not_recorded") {
    return <div role="alert"><Notice tone="warn">No answer arrived, and reading the record again shows {what} was not recorded. Your entries are kept; you can try again.</Notice></div>;
  }
  if (outcome.kind === "unknown") {
    return <div role="alert"><Notice tone="warn">No answer arrived, and the record could not be read to check whether {what} was recorded. Check before trying again.</Notice></div>;
  }
  return null;
}

/** A labeled text input or textarea with its own error, wired for assistive technology. */
export function TextField({ id, label, value, onChange, error, required, textarea, rows = 3, maxLength, hint, placeholder, type = "text" }: {
  id: string; label: ReactNode; value: string; onChange: (v: string) => void; error?: string; required?: boolean; textarea?: boolean;
  rows?: number; maxLength?: number; hint?: string; placeholder?: string; type?: string;
}) {
  const described = [error ? `${id}-error` : null, hint ? `${id}-hint` : null].filter(Boolean).join(" ") || undefined;
  const common = { id, className: "input", value, maxLength, placeholder, "aria-invalid": error ? true : undefined, "aria-describedby": described, "aria-required": required || undefined };
  return (
    <div className="min-w-0">
      <label className="label" htmlFor={id}>{label}{required && <span className="text-red-700"> *</span>}</label>
      {textarea ? <textarea {...common} rows={rows} onChange={(e) => onChange(e.target.value)} /> : <input {...common} type={type} onChange={(e) => onChange(e.target.value)} />}
      {hint && <p id={`${id}-hint`} className="mt-1 text-[11px] text-slate-500">{hint}</p>}
      <FieldError id={id} message={error} />
    </div>
  );
}

/** A labeled select with its own error. */
export function SelectField({ id, label, value, onChange, options, error, required, placeholder = "Select…" }: {
  id: string; label: ReactNode; value: string; onChange: (v: string) => void; options: { value: string; label: string }[];
  error?: string; required?: boolean; placeholder?: string | null;
}) {
  return (
    <div className="min-w-0">
      <label className="label" htmlFor={id}>{label}{required && <span className="text-red-700"> *</span>}</label>
      <select id={id} className="input" value={value} onChange={(e) => onChange(e.target.value)} aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-error` : undefined} aria-required={required || undefined}>
        {placeholder !== null && <option value="">{placeholder}</option>}
        {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
      <FieldError id={id} message={error} />
    </div>
  );
}
