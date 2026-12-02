"use client";

import type { ReactNode, RefObject } from "react";
import { fmtDate } from "@/lib/format";
import { REDACTED, attestation, reevaluation, type FactImpact, type FactRevision, type ImpactScope } from "@/lib/factImpact";
import { A, Badge, ErrorBox, KV, LoadingSkeleton, Notice } from "./ui";

/* The impact preview of a proposed fact change, as GET /subjects/{id}/facts/impact answered it (lib/factImpact.ts).
   Everything listed is a record the server returned: the current values the write would close, and per (subject,
   obligation definition) scope its rule versions, evaluations, determination, obligation and assurance snapshots. The
   only derived labels are "re-evaluated" and "may need re-attestation", from the backend's own write rules, and they
   say "may": no outcome is predicted. What the preview cannot tell is listed separately, never filled in. */

export type ProposedChange = {
  factKey: string; label?: string | null; dataType: string; valueText: string; validFrom: string; validTo: string | null;
  kind: string; reason: string | null; source: string | null;
};

const interval = (from: string | null | undefined, to: string | null | undefined) => `${from ? fmtDate(from) : "—"} → ${to ? fmtDate(to) : "open"}`;
const showValue = (v: unknown) => (v === REDACTED ? <span>{REDACTED} <span className="font-sans text-[11px] text-slate-500">(sensitive: value withheld)</span></span>
  : Array.isArray(v) ? v.join(", ") : v === null || v === undefined ? "—" : String(v));

export function FactImpactPreview({ read, proposed, onRetry, headingRef }: {
  read: { data: FactImpact | null; error: unknown; loading: boolean };
  proposed: ProposedChange; onRetry: () => void; headingRef: RefObject<HTMLHeadingElement | null>;
}) {
  const d = read.data;
  return (
    <div className="space-y-4 text-[13px] text-slate-700">
      <h4 ref={headingRef} tabIndex={-1} className="text-[13px] font-semibold text-slate-900 focus:outline-none">Step 2 of 2 · Review the impact, then record</h4>
      <section aria-label="Proposed change" className="rounded-md border border-slate-200 p-3">
        <KV cols={2} items={[
          ["Fact", <span key="f"><span className="mono text-xs font-semibold">{proposed.factKey}</span>{proposed.label ? <span className="text-slate-500"> · {proposed.label}</span> : null}</span>],
          ["Proposed value", <span key="v" className="mono break-all text-xs">{proposed.valueText}</span>],
          ["Valid", interval(proposed.validFrom, proposed.validTo)], ["Change kind", <Badge key="k" code={proposed.kind} tone="info" />],
          ["Reason", proposed.reason ?? <span key="r" className="text-slate-500">None</span>], ["Source reference", proposed.source ?? <span key="s" className="text-slate-500">None</span>],
        ]} />
      </section>

      {!!read.error && (
        <div>
          <p className="mb-1 text-[12px] font-medium text-slate-700">The impact preview could not be read{d ? " again; the answer below is the earlier one" : ""}:</p>
          <ErrorBox error={read.error} />
          <div className="-mt-2 flex flex-wrap items-center gap-2">
            <button type="button" className="btn-ghost" onClick={onRetry}>Try the preview again</button>
            {!d && <span className="text-xs text-slate-600">You can also record without a preview: nothing about the write depends on it.</span>}
          </div>
        </div>
      )}
      {!d && !read.error && <div role="status" aria-label="Reading the impact"><LoadingSkeleton rows={4} /></div>}

      {d && (
        <>
          <section aria-labelledby="fip-current">
            <h5 id="fip-current" className="mb-1.5 font-semibold text-slate-900">Current value{d.overlapping_revisions.length === 1 ? "" : "s"} this change closes <span className="font-normal text-slate-500">({d.overlapping_revisions.length})</span></h5>
            {d.overlapping_revisions.length === 0
              ? <p className="text-xs text-slate-600">No current value of this fact overlaps the interval: this would be its first value there.</p>
              : <ul className="space-y-1.5">{d.overlapping_revisions.map((r) => <CurrentRevision key={r.revision_id} r={r} />)}</ul>}
          </section>

          <section aria-labelledby="fip-dependents">
            <h5 id="fip-dependents" className="mb-1 font-semibold text-slate-900">Decisions and assurance that depend on this fact over the interval</h5>
            <p className="mb-2 text-xs text-slate-600">
              {d.counts.scopes} obligation scope{d.counts.scopes === 1 ? "" : "s"} · {d.counts.evaluations} evaluation{d.counts.evaluations === 1 ? "" : "s"} · {d.counts.determinations} determination{d.counts.determinations === 1 ? "" : "s"} · {d.counts.obligations} obligation{d.counts.obligations === 1 ? "" : "s"} · {d.counts.assurance_snapshots} assurance snapshot{d.counts.assurance_snapshots === 1 ? "" : "s"}, as recorded.
            </p>
            {d.dependents.length === 0
              ? <p className="text-xs text-slate-600">No obligation definition, evaluation, determination, obligation or assurance snapshot depends on this fact over this interval.</p>
              : <ul className="space-y-2">{d.dependents.map((s) => <Scope key={`${s.subject.subject_id}:${s.obligation_definition.obligation_definition_id}`} s={s} />)}</ul>}
          </section>

          <Notice>
            <span className="font-medium">Not shown by the preview.</span>
            <ul className="mt-1 list-disc space-y-0.5 pl-4">
              <li>Whether any applicability outcome changes: nothing is predicted. Recording re-evaluates, as of today, each scope marked “Re-evaluated on record” (so with the value valid today), and then shows the actual outcomes.</li>
              <li>An adopted determination whose re-evaluated outcome differs, or is UNCERTAIN, is flagged for review and must be re-attested; a DETERMINATION_REVIEW issue is raised. Which ones, if any, is known only after recording.</li>
              <li>Controls: the fact-impact preview does not list them. An obligation&apos;s controls are on its dossier.</li>
              <li>The regulatory requirements and provisions behind each obligation definition: see the obligation&apos;s Legal basis.</li>
              <li>Evaluations effective outside this valid interval are not listed.</li>
            </ul>
          </Notice>
          <p className="text-[11px] text-slate-500">Read at record #{d.perspective.known_seq} ({d.perspective.cell_id}). {d.note}</p>
        </>
      )}
    </div>
  );
}

function CurrentRevision({ r }: { r: FactRevision }) {
  return (
    <li className="rounded-md border border-slate-200 px-3 py-2 text-xs">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1"><span className="mono text-[13px] text-slate-900">{showValue(r.value)}</span><Badge code={r.change_kind} tone="info" /></div>
      <p className="mt-0.5 text-slate-600">Valid {interval(r.valid_from, r.valid_to)} · <span className="mono">{r.provenance_class}</span> · recorded #{r.record_from_seq} · revision <span className="mono">{r.revision_id.slice(0, 8)}</span></p>
    </li>
  );
}

const Row = ({ term, children }: { term: string; children: ReactNode }) => (
  <><dt className="mt-1 text-slate-500 sm:mt-0">{term}</dt><dd className="min-w-0 text-slate-800">{children}</dd></>
);

function Scope({ s }: { s: ImpactScope }) {
  const re = reevaluation(s);
  const at = attestation(s);
  const det = s.determination, obl = s.obligation;
  return (
    <li className="rounded-md border border-slate-200 p-3">
      <div className="flex flex-wrap items-baseline gap-x-2"><span className="mono text-xs font-semibold text-slate-900">{s.obligation_definition.key}</span><span className="text-slate-800">{s.obligation_definition.title}</span></div>
      <p className="text-[11px] text-slate-500">For {s.subject.display_name} · {s.subject.subject_type}</p>
      <div className="mt-1.5 flex flex-wrap gap-1.5">
        {re === "yes" && <Badge tone="info" label="RE-EVALUATED ON RECORD" title="A published rule version needs this fact and the scope has been evaluated before." />}
        {re === "no" && <Badge tone="neutral" label="NOT RE-EVALUATED" title="No published rule version needs this fact now, so recording does not re-evaluate this scope." />}
        {re === "unknown" && <Badge tone="unknown" label="RE-EVALUATION UNKNOWN" title="Re-evaluated only if it has been evaluated before; no evaluation in this interval and no determination are recorded here." />}
        {at === "may-require" && <Badge tone="review" label="MAY NEED RE-ATTESTATION" title="Adopted: flagged for review if the re-evaluated outcome differs or is UNCERTAIN." />}
        {at === "already-flagged" && <Badge tone="warn" label="ALREADY FLAGGED FOR REVIEW" />}
      </div>
      <p className="mt-1 text-[11px] text-slate-600">
        {re === "yes" ? "Recording re-evaluates this scope as of today." : re === "no" ? "No published rule version needs this fact now: recording does not re-evaluate this scope." : "Recording re-evaluates this scope only if it has been evaluated before, which the preview cannot show (no evaluation in this interval and no determination are recorded)."}
        {at === "may-require" && " Its determination is ADOPTED: if the new outcome differs or is UNCERTAIN, it is flagged for review and must be re-attested."}
        {at === "already-flagged" && " Its adopted determination is already flagged for review."}
      </p>
      <dl className="mt-2 grid gap-x-4 gap-y-1 text-xs sm:grid-cols-[11rem_minmax(0,1fr)]">
        <Row term="Rule versions needing it">{s.rule_versions.length ? s.rule_versions.map((v) => `v${v.version} (valid ${interval(v.valid_from, v.valid_to)})`).join("; ") : <span className="text-slate-500">None published now</span>}</Row>
        <Row term="Evaluations that used it">
          {s.evaluations.length ? (
            <ul className="space-y-0.5">{s.evaluations.map((e) => (
              <li key={e.evaluation_id} className="flex flex-wrap items-center gap-1.5"><A href={`/applicability/${e.evaluation_id}`}>{fmtDate(e.effective_at, true)}</A><span className="text-slate-500">recorded outcome</span><Badge code={e.recorded_outcome} /><span className="mono text-[11px] text-slate-500">{e.trigger}</span></li>
            ))}</ul>
          ) : <span className="text-slate-500">None effective in this interval</span>}
        </Row>
        <Row term="Determination">
          {det ? (
            <span className="flex flex-wrap items-center gap-1.5"><Badge code={det.state} />recorded <Badge code={det.recorded_outcome} />
              <span className="text-slate-600">valid {interval(det.valid_from, det.valid_to)} · {det.valid_period_overlaps_change ? "overlaps the change" : "does not overlap the change"} · {det.rests_on_listed_evaluation ? "rests on a listed evaluation" : "rests on an evaluation not listed"}{det.needs_review ? " · flagged for review" : ""}</span>
              <A href={`/applicability/${det.evaluation_id}`}>trace</A></span>
          ) : <span className="text-slate-500">None</span>}
        </Row>
        <Row term="Obligation">
          {obl ? (
            <span className="flex flex-wrap items-center gap-1.5"><Badge code={obl.lifecycle} /><span className="text-slate-600">valid {interval(obl.valid_from, obl.valid_to)} · {obl.valid_period_overlaps_change ? "overlaps the change" : "does not overlap the change"}</span>
              <A href={`/obligations/${obl.lineage_id}`}>dossier</A></span>
          ) : <span className="text-slate-500">None</span>}
        </Row>
        <Row term="Assurance snapshots">
          {s.assurance_snapshots.length ? (
            <>
              <ul className="space-y-0.5">{s.assurance_snapshots.map((x) => (
                <li key={x.snapshot_id} className="flex flex-wrap items-center gap-1.5"><span>{interval(x.period_from, x.period_to)}</span><Badge code={x.state} /><span className="mono text-[11px] text-slate-500">cutoff #{x.record_cutoff_seq}</span></li>
              ))}</ul>
              <p className="mt-0.5 text-[11px] text-slate-500">Frozen snapshots are never changed by a fact write; only a snapshot frozen afterwards uses the new knowledge.</p>
            </>
          ) : <span className="text-slate-500">None overlapping the interval</span>}
        </Row>
      </dl>
    </li>
  );
}
