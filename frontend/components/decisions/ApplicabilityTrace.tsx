"use client";

import { useState } from "react";
import { useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { A, Badge, ErrorBox, ListCard, PageHeader, Table, ToolbarSelect, useRetrievedAt } from "@/components/ui";
import { codeLabel } from "@/lib/codes";
import { MissingFacts } from "@/components/Trace";

const OUTCOMES = ["APPLIES", "DOES_NOT_APPLY", "UNCERTAIN"];
/* GET /applicability/evaluations returns the newest 200 evaluations at most (backend routers/applicability.py
   list_evaluations, .limit(200)). A full list is therefore said to be the newest 200, never a total (T2, assessment
   item 3); the approved T2 scope gives this tab no server count. The list reads summary rows (view=summary, T4.5):
   every column below is in them; an evaluation's trace and inputs open on its own page. */
export const EVALUATIONS_LISTED = 200;

export function ApplicabilityTrace() {
  const evals = useApi<any[]>("/applicability/evaluations?view=summary");
  const retrievedAt = useRetrievedAt(evals);
  const [subject, setSubject] = useState("");
  const [obligation, setObligation] = useState("");
  const [outcome, setOutcome] = useState("");
  const all = evals.data ?? [];
  const subjects = [...new Set(all.map((e) => e.subject.display_name))].sort();
  const obligations = [...new Set(all.map((e) => e.obligation_definition.key))].sort();
  const rows = all.filter((e) => (!subject || e.subject.display_name === subject)
    && (!obligation || e.obligation_definition.key === obligation) && (!outcome || e.outcome === outcome));
  const capped = all.length >= EVALUATIONS_LISTED;

  return (
    <>
      <PageHeader spec="WF-DOM-03 · ZA-APP-001 §7" title="Applicability Trace"
        subtitle="Every applicability evaluation and the inputs it used."
        help="Each evaluation is an immutable record bound to a frozen input bundle, rule version and record cutoff. Open one to see each predicate, the exact fact revision it used, and the tri-valued result." />
      <ErrorBox error={evals.error} />
      <ListCard title={capped ? "Newest evaluations" : "Evaluations"} shown={rows.length} total={evals.data ? all.length : undefined}
        subtitle={capped ? `Only the newest ${EVALUATIONS_LISTED} evaluations are listed, so this is not the total recorded. Filters apply to these ${EVALUATIONS_LISTED}.` : undefined}
        toolbar={<>
          <ToolbarSelect label="Filter by subject" className="sm:w-44" value={subject} onChange={(e) => setSubject(e.target.value)}>
            <option value="">All subjects</option>{subjects.map((s) => <option key={s} value={s}>{s}</option>)}
          </ToolbarSelect>
          <ToolbarSelect label="Filter by obligation" className="sm:w-52" value={obligation} onChange={(e) => setObligation(e.target.value)}>
            <option value="">All obligations</option>{obligations.map((o) => <option key={o} value={o}>{o}</option>)}
          </ToolbarSelect>
          <ToolbarSelect label="Filter by outcome" className="sm:w-40" value={outcome} onChange={(e) => setOutcome(e.target.value)}>
            <option value="">All outcomes</option>{OUTCOMES.map((o) => <option key={o} value={o}>{codeLabel(o)}</option>)}
          </ToolbarSelect>
        </>}
        refresh={{ loading: evals.loading, onRefresh: evals.reload, at: retrievedAt }}>
        <Table head={["Subject", "Obligation", "Outcome", "Current determination", "Effective at", "Cutoff", "Rule", "Trigger", "Missing facts"]} empty={evals.data !== null && rows.length === 0} loading={!evals.data && !evals.error}
          emptyTitle={all.length ? "No evaluations match these filters" : "No applicability evaluations yet"}
          emptyDescription={all.length ? undefined : "Evaluations appear here when applicability rules are run for your subjects."}
          emptyAction={all.length && (subject || obligation || outcome) ? <button type="button" className="btn-ghost" onClick={() => { setSubject(""); setObligation(""); setOutcome(""); }}>Clear filters</button> : undefined}>
          {rows.map((e) => (
            <tr key={e.evaluation_id}>
              <td className="td">{e.subject.display_name}</td>
              <td className="td"><A href={`/applicability/${e.evaluation_id}`}>{e.obligation_definition.key}</A></td>
              <td className="td"><Badge code={e.outcome} /></td>
              <td className="td">{e.current_determination ? <><Badge code={e.current_determination.state} />
                {e.current_determination.evaluation_id !== e.evaluation_id && <div className="text-[11px] text-slate-500">based on another evaluation</div>}</> : "—"}</td>
              <td className="td text-xs">{fmtDate(e.effective_at, true)}</td>
              <td className="td mono text-xs">#{e.record_cutoff_seq}</td>
              <td className="td mono text-xs">v{e.rule_version.version}</td>
              <td className="td text-xs" title={e.trigger ? `Recorded as ${e.trigger}` : undefined}>{e.trigger ? codeLabel(e.trigger) : "—"}</td>
              <td className="td text-xs"><MissingFacts facts={e.missing_facts} /></td>
            </tr>
          ))}
        </Table>
      </ListCard>
    </>
  );
}
