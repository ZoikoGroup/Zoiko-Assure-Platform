"use client";

import { useId, useState } from "react";
import type { ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { Alert, DescriptionList } from "@/components/ds";
import { count } from "@/components/platformQueue";
import { errText } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import {
  DIMENSIONS, DIMENSION_LABEL, INTEGRITY, KEY_PURPOSE, OUTCOME, SIGNATURE_STATUS, TRUST_STATUS, codeLabel, outcomeReasons, termOf,
  type ReportCheck, type Run, type VerificationReport,
} from "@/lib/sourceIntegrity";
import { CheckStatusBadge, IntegrityBadge, Missing, OutcomeBadge, SignatureBadge, TrustBadge } from "./shared";

/* One verification's report, exactly as GET /catalog/releases/{id}/verify returned it: the backend's outcome and its
   explanation (the checks that failed or could not be decided, in its own words, and why trust in the signer is or is
   not established), then every check. Nothing here is computed or inferred: the outcome is never derived from the
   signature or from the older manifest_hash_ok / signature_ok fields, so a valid signature without a trust anchor stays
   UNVERIFIABLE. */

/** What the outcome rests on, in one sentence, from the report's own counts. */
function tally(r: VerificationReport): string {
  const { pass, fail, unverifiable } = r.summary;
  if (r.outcome === "INVALID") return `${count(fail, "check")} failed, ${unverifiable} could not be decided and ${pass} passed.`;
  if (r.outcome === "UNVERIFIABLE") return `${count(pass, "check")} passed, none failed and ${unverifiable} could not be decided.`;
  return `All ${count(pass, "check")} passed.`;
}

/** The result in words, in the outcome's own family: red for Invalid, amber for Unverifiable, green for Valid. */
export function OutcomeCallout({ report }: { report: VerificationReport }) {
  const o = OUTCOME[report.outcome];
  return (
    <Alert tone={o.tone === "verified" ? "verified" : o.tone === "critical" ? "critical" : "warning"} title={`Result: ${o.label}`}>
      {o.meaning} {tally(report)}
    </Alert>
  );
}

const meaning = (text: string | undefined) => text && <span className="type-caption text-fg-muted">{text}</span>;
const code = (value: string | null, none = "Not reported") =>
  value ? <code className="break-all type-code">{value}</code> : <Missing>{none}</Missing>;

/** A verification's full result. `release` names the release when the result is shown away from it (a dialog), as
 *  the page names it; when it is a button, it is the dialog's first control, so the dialog opens at its top. */
export function VerificationResult({ run, release }: { run: Run & { ok: true }; release?: ReactNode }) {
  const r = run.report;
  const reasons = outcomeReasons(r);
  const items: [ReactNode, ReactNode][] = [
    ...(release ? [["Release", release] as [ReactNode, ReactNode]] : []),
    ["Result", <OutcomeBadge key="o" outcome={r.outcome} labelled />],
    ["Integrity", <span key="i" className="grid justify-items-start gap-1"><IntegrityBadge code={r.integrity} labelled />{meaning(termOf(INTEGRITY, r.integrity)?.meaning)}</span>],
    ["Signature", <span key="s" className="grid justify-items-start gap-1"><SignatureBadge code={r.signature.status} labelled />{meaning(termOf(SIGNATURE_STATUS, r.signature.status)?.meaning)}</span>],
    ["Trust in the signer", <span key="t" className="grid justify-items-start gap-1"><TrustBadge code={r.trust.status} labelled />{meaning(termOf(TRUST_STATUS, r.trust.status)?.meaning)}</span>],
    ["Checks", <span key="c" className="tabular-nums">{r.summary.pass} passed · {r.summary.fail} failed · {r.summary.unverifiable} could not be decided</span>],
    ["Signing key", <span key="k" className="grid justify-items-start gap-0.5">{code(r.signature.key_id)}{r.signature.algorithm && <span className="type-caption text-fg-muted">Algorithm {r.signature.algorithm}</span>}</span>],
    ["Verification key", code(r.signature.verification_key_id, "None available to this cell")],
    ["Key purpose", r.signature.key_purpose ? (KEY_PURPOSE[r.signature.key_purpose] ?? codeLabel(r.signature.key_purpose)) : <Missing key="p">Not reported</Missing>],
    ["Answer received", <time key="a" dateTime={run.at} className="tabular-nums">{fmtDate(run.at, true)}</time>],
    ["Verifier", code(r.verifier_version)],
  ];
  return (
    <div className="space-y-4">
      <OutcomeCallout report={r} />
      <DescriptionList columns={2} items={items} />
      <div className="min-w-0">
        <p className="type-caption text-fg-muted">Manifest hash (SHA-256, as the release records it)</p>
        <div className="mt-1">{r.manifest_hash
          ? <code className="block break-all rounded-control border border-line bg-surface-raised px-2 py-1.5 type-code text-fg">{r.manifest_hash}</code>
          : <Missing>Not reported</Missing>}</div>
      </div>
      {reasons.length > 0 && (
        <div>
          <p className="type-secondary font-semibold text-fg">{r.outcome === "INVALID" ? "Why it is Invalid" : "Why it is not Valid"}</p>
          <p className="type-caption text-fg-muted">The checks that {r.outcome === "INVALID" ? "failed, then those that " : ""}could not be decided, in the verifier&apos;s words.</p>
          <ul className="mt-2 space-y-2">{reasons.map((c, i) => <CheckLine key={`${c.check}-${i}`} check={c} />)}</ul>
        </div>
      )}
      {(r.trust.reason || r.trust.required_decisions.length > 0 || r.trust.references.length > 0) && <TrustExplanation report={r} />}
      <AllChecks checks={r.checks} />
    </div>
  );
}

/** Why trust in the signer is not established, as the backend states it, and what would have to be decided. */
function TrustExplanation({ report }: { report: VerificationReport }) {
  const t = report.trust;
  return (
    <div className="rounded-card border border-dashed border-line-strong p-3.5">
      <p className="type-secondary font-semibold text-fg">Trust in the signer</p>
      {t.reason && <p className="mt-1 type-secondary text-fg-secondary">{t.reason}</p>}
      {t.required_decisions.length > 0 && (
        <>
          <p className="mt-3 type-caption font-semibold text-fg-secondary">Decisions required before a release can verify as Valid</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 type-caption text-fg-secondary">{t.required_decisions.map((d) => <li key={d}>{d}</li>)}</ul>
        </>
      )}
      {t.references.length > 0 && (
        <p className="mt-3 type-caption text-fg-muted">References: {t.references.join(" · ")}</p>
      )}
    </div>
  );
}

/** One check: its status, its code and the verifier's reason, with the identifiers and hashes it names. */
function CheckLine({ check }: { check: ReportCheck }) {
  return (
    <li className="rounded-card border border-line bg-surface-card px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <CheckStatusBadge status={check.status} size="sm" />
        <code className="type-code text-fg-secondary">{check.check}</code>
      </div>
      {check.message && <p className="mt-1 type-secondary text-fg">{check.message}</p>}
      {check.ids.length > 0 && (
        <dl className="mt-1.5 grid gap-x-3 gap-y-0.5 type-caption sm:grid-cols-[minmax(0,10rem)_minmax(0,1fr)]">
          {check.ids.map(([k, v]) => (
            <div key={k} className="contents">
              <dt className="text-fg-muted">{codeLabel(k)}</dt>
              <dd className="break-all type-code text-fg-secondary">{v}</dd>
            </div>
          ))}
        </dl>
      )}
    </li>
  );
}

/** Every check of the report, by dimension, collapsed until asked for. */
function AllChecks({ checks }: { checks: ReportCheck[] }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const known = new Set<string>(DIMENSIONS);
  const groups = [...DIMENSIONS, ...new Set(checks.map((c) => c.dimension).filter((d) => !known.has(d)))]
    .map((d) => ({ d, checks: checks.filter((c) => c.dimension === d) }))
    .filter((g) => g.checks.length > 0);
  return (
    <div className="rounded-card border border-line bg-surface-card">
      <button type="button" aria-expanded={open} aria-controls={`${id}-checks`} onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-3 rounded-card px-3.5 py-3 text-left transition-colors hover:bg-fg/3">
        <span className="min-w-0 flex-1 type-secondary font-semibold text-fg">All checks ({checks.length})</span>
        <ChevronDown size={16} aria-hidden className={`shrink-0 text-fg-muted transition-transform ${open ? "rotate-180" : ""}`} />
      </button>
      <div id={`${id}-checks`} hidden={!open} className="space-y-4 border-t border-line px-3.5 py-4">
        {open && groups.map((g) => (
          <section key={g.d} aria-label={DIMENSION_LABEL[g.d] ?? codeLabel(g.d || "other")}>
            <p className="type-caption font-semibold uppercase tracking-[0.06em] text-fg-muted">{DIMENSION_LABEL[g.d] ?? codeLabel(g.d || "other")}</p>
            <ul className="mt-2 space-y-2">{g.checks.map((c, i) => <CheckLine key={`${c.check}-${i}`} check={c} />)}</ul>
          </section>
        ))}
      </div>
    </div>
  );
}

/** A verification that got no usable answer: why, in words (lib/errors.ts). It says nothing about the release. */
export function RunProblem({ run }: { run: Run & { ok: false } }) {
  return (
    <Alert tone="critical" title="The verification could not be completed">
      {errText(run.error)} Nothing is known about this release from this attempt.{" "}
      <span className="whitespace-nowrap">(<time dateTime={run.at}>{fmtDate(run.at, true)}</time>)</span>
    </Alert>
  );
}
