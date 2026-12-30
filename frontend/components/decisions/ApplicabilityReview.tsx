"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";
import { useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useCan } from "@/lib/roles";
import { awaitsAttestation } from "@/lib/dashboardRules";
import { A, Badge, ErrorBox, GuardedButton, ListCard, PageHeader, PermissionNote, Table, ToolbarSelect, useRetrievedAt } from "@/components/ui";
import { AttestModal } from "@/components/AttestModal";
import { tabCountsChanged } from "@/lib/tabCounts";

/* The state filter, in words. Its value is kept in the address (?state=, beside the page's ?tab=), so the Overview's
   "Decisions to attest" opens this list already filtered, and refresh or Back keep the filter. "awaiting": proposed, in
   review, or adopted and flagged for review (lib/dashboardRules awaitsAttestation). The Overview counts those of them
   an attestation can rest on now and says how many cannot yet (a newer evaluation, or an uncertain outcome). */
const FILTERS: { value: string; label: string; match: (d: any) => boolean }[] = [
  { value: "", label: "All states", match: () => true },
  { value: "awaiting", label: "Awaiting attestation", match: awaitsAttestation },
  { value: "PROPOSED", label: "Proposed", match: (d) => d.state === "PROPOSED" },
  { value: "IN_REVIEW", label: "In review", match: (d) => d.state === "IN_REVIEW" },
  { value: "ADOPTED", label: "Adopted", match: (d) => d.state === "ADOPTED" },
  { value: "REJECTED", label: "Rejected", match: (d) => d.state === "REJECTED" },
  { value: "FLAGGED", label: "Flagged for review", match: (d) => !!d.needs_review },
];

export function ApplicabilityReview() {
  const dets = useApi<any[]>("/applicability/determinations");
  // Summary rows (T4.5): the attestation dialog takes only each evaluation's outcome, so no trace, inputs or rule
  // provenance are read for this list.
  const evals = useApi<any[]>("/applicability/evaluations?view=summary");
  // Refresh reads both: the determinations listed and the evaluations their attestation dialog shows.
  const retrievedAt = useRetrievedAt(dets, evals);
  const [att, setAtt] = useState<any>(null);
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const active = FILTERS.find((f) => f.value === (params.get("state") ?? "")) ?? FILTERS[0];
  const setFilter = (value: string) => {
    const q = new URLSearchParams(window.location.search);
    if (value) q.set("state", value); else q.delete("state");
    const s = q.toString();
    router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
  };
  const { why } = useCan();
  const evalById: Record<string, any> = Object.fromEntries((evals.data || []).map((e) => [e.evaluation_id, e]));
  const all = dets.data || [];
  const queue = all.filter(active.match);
  return (
    <>
      <PageHeader spec="ZA-APP-001 · WF-APP-01" title="Applicability Review"
        subtitle="Applicability determinations waiting for a human decision."
        help="Rule evaluations propose determinations automatically. Only an authorised person can adopt one, and adopting it creates the obligation for that subject." />
      <PermissionNote perms={["attest"]} />
      <ErrorBox error={dets.error || evals.error} />
      <ListCard title="Determinations (current revision)" shown={queue.length} total={dets.data ? all.length : undefined}
        toolbar={
          <ToolbarSelect label="Filter by state" value={active.value} onChange={(e) => setFilter(e.target.value)}>
            {FILTERS.map((f) => <option key={f.value} value={f.value}>{f.label}{dets.data ? ` (${all.filter(f.match).length})` : ""}</option>)}
          </ToolbarSelect>}
        refresh={{ loading: dets.loading || evals.loading, onRefresh: () => { dets.reload(); evals.reload(); tabCountsChanged(); }, at: retrievedAt }}>
        <Table head={["Subject", "Obligation", "Outcome", "State", "Valid from", "Flags", ""]} empty={!!dets.data && queue.length === 0} loading={!dets.data && !dets.error}
          emptyTitle={all.length ? `No determinations are ${active.label.toLowerCase()}` : "No determinations recorded yet"}
          emptyDescription={all.length ? undefined : "Determinations appear here when applicability rules are evaluated for your subjects."}
          emptyAction={all.length && active.value ? <button type="button" className="btn-ghost" onClick={() => setFilter("")}>Show all states</button> : undefined}>
          {queue.map((d) => (
            <tr key={d.lineage_id}>
              <td className="td font-medium">{d.subject}</td>
              <td className="td min-w-[14rem]"><div className="text-[13px] font-medium text-slate-900">{d.obligation_title || d.obligation_definition}</div>{d.obligation_title && <div className="mono text-[11px] text-slate-500">{d.obligation_definition}</div>}</td>
              <td className="td"><Badge code={d.outcome} /></td>
              <td className="td"><Badge code={d.state} /></td>
              <td className="td text-xs">{fmtDate(d.valid_from)}</td>
              <td className="td text-xs">{d.needs_review && <Badge code="REVIEW_REQUIRED" title={d.review_reason ?? ""} />} {d.basis && <span className="text-slate-500">{d.basis}</span>}</td>
              <td className="td whitespace-nowrap">
                <A href={`/applicability/${d.evaluation_id}`}>Trace</A>
                {(["PROPOSED", "IN_REVIEW"].includes(d.state) || (d.state === "ADOPTED" && d.needs_review)) && d.outcome !== "UNCERTAIN" && (
                  <GuardedButton className="btn-ghost ml-2" blocked={why("attest")} onClick={() => setAtt(d)}>Attest</GuardedButton>
                )}
                {d.outcome === "UNCERTAIN" && <A href="/fact-requests"> · Resolve facts</A>}
              </td>
            </tr>
          ))}
        </Table>
      </ListCard>
      {/* Mounted only while open (as on the evaluation page), so each attestation starts empty: no decision, authority
          basis, acknowledgement or error carries over from another determination. */}
      {att && <AttestModal key={att.lineage_id} det={{ ...att, outcome: evalById[att.evaluation_id]?.outcome ?? att.outcome }} onClose={() => setAtt(null)} onDone={() => { setAtt(null); dets.reload(); evals.reload(); tabCountsChanged(); }} />}
    </>
  );
}
