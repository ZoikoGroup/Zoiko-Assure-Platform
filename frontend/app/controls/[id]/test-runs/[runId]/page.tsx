"use client";

import { useParams, useSearchParams } from "next/navigation";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import {
  controlPageHref, evaluationHref, evaluationsReadingRun, evidenceHref, isMissing, isTestRunRecord, missingLinks, readControlContext,
  recordState, sourceRunHref, testFlags, type RecentEvaluation,
} from "@/lib/controlRecords";
import { A, Badge, Card, Json, KV, Notice, PageHeader, Table } from "@/components/ui";
import { RecordBody, SectionRead, recordGate } from "@/components/ControlRecords";

/* One stored TestRun (GET /test-runs/{id}): its result as recorded, with the test definition, policy version and control
   it was recorded against. Evidence and the source run are referenced by ID and open on their own pages, under their
   own access. A run is immutable: a correction or retest is a new run. */
export default function TestRunPage() {
  const { id, runId } = useParams<{ id: string; runId: string }>();
  const ctx = readControlContext(useSearchParams());
  const read = useApi<any>(`/test-runs/${runId}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isTestRunRecord);
  const d = state === "ready" ? read.data : null;
  const ciId: string = (!isMissing(d?.implementation) && d?.implementation?.control_implementation_id) || id;
  const name = !isMissing(d?.test_definition) ? d?.test_definition?.name : null;
  const gate = recordGate(state);
  if (gate) return gate;
  return (
    <>
      <PageHeader kicker={<A href={controlPageHref(ciId, ctx)}>← Back to the control</A>} spec="WF-STA-03 Evidence trace · TestRun (DOM §7.1)"
        title={name ? `Test run · ${name}` : "Test run"}
        subtitle={d ? [d.definition?.key, d.subject?.display_name && `scope ${d.subject.display_name}`].filter(Boolean).join(" · ") || undefined : undefined}
        help="One recorded test result. External tool results are inputs with provenance; they never set the control state directly — a control evaluation does. A run is never edited: a correction or retest is recorded as a new run." />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="test run">
        {() => <Run d={d} urlControlId={id} ctx={ctx} />}
      </RecordBody>
    </>
  );
}

function Run({ d, urlControlId, ctx }: { d: any; urlControlId: string; ctx: ReturnType<typeof readControlContext> }) {
  const r = d.test_run;
  const td = isMissing(d.test_definition) ? null : d.test_definition;
  const ci = isMissing(d.implementation) ? null : d.implementation;
  const missing = missingLinks(d);
  const evidence: unknown[] = Array.isArray(r.evidence_ids) ? r.evidence_ids : [];
  const sourceRun = sourceRunHref(r.source_run_id);
  return (
    <div className="space-y-4">
      {missing.length > 0 && <Notice tone="warn">This run names a {missing.join(" and a ")} that could not be found, so what it was recorded against is shown only as far as it can be followed.</Notice>}
      {ci && ci.control_implementation_id !== urlControlId && (
        <Notice tone="warn">This test run belongs to another control implementation. <A href={controlPageHref(ci.control_implementation_id, ctx)}>Open that control</A>.</Notice>
      )}
      <Card title="Result" subtitle="As recorded with the run.">
        <KV cols={4} items={[
          ["Result", <Badge key="r" code={r.result} />],
          ["Ran", fmtDate(r.occurred_at, true)],
          ["Window tested", `${fmtDate(r.window_from)} → ${fmtDate(r.window_to)}`],
          ["Source system", <span key="s" className="mono text-xs">{r.source_system}</span>],
          ["External tool status", r.external_status ? <span key="x"><span className="mono text-xs">{r.external_status}</span> <span className="text-[11px] text-slate-500">(input only)</span></span> : "—"],
          ["Source run", r.source_run_id ? (sourceRun ? <A key="sr" href={sourceRun}>{String(r.source_run_id).slice(0, 8)}…</A> : <span key="sr" className="mono text-xs">{r.source_run_id}</span>) : "—"],
          ["Record", <span key="q" className="mono text-xs">#{r.record_seq}</span>],
          ["Test run ID", <span key="i" className="mono select-all break-all text-xs">{r.test_run_id}</span>],
        ]} />
      </Card>

      <Card title="Recorded detail" subtitle="The observations or reason recorded with the result.">
        {r.detail ? <p className="whitespace-pre-wrap break-words text-[13px] text-slate-800">{r.detail}</p>
          : <p className="text-[13px] text-slate-600">No detail was recorded with this run.</p>}
        <p className="mt-2 text-xs text-slate-500">A run records one result for its test; individual test steps are not recorded.</p>
      </Card>

      <Card title="Test definition" subtitle="The test this run was recorded for, in its policy version.">
        {!td ? <p className="text-[13px] text-amber-800">Test definition {r.test_definition_id} could not be found.</p> : (
          <>
            <KV cols={4} items={[
              ["Test", td.name],
              ["Flags", testFlags({ required: td.required, primary: td.primary, ipeRequired: td.ipe_required, degradesOnFail: td.degrades_on_fail }).join(" · ") || "—"],
              ["Source class", <span key="c" className="mono text-xs">{td.source_class ?? "—"}</span>],
              ["Cadence", td.cadence_days != null ? `every ${td.cadence_days} days` : "—"],
              ["Test policy", d.policy && !isMissing(d.policy) ? <span key="p" className="mono text-xs">v{d.policy.version} · {d.policy.aggregation_mode}</span> : <span key="p" className="text-xs text-slate-500">not found</span>],
              ["Control", d.definition ? <span key="d"><span className="mono text-xs">{d.definition.key}</span> {d.definition.title}</span> : "—"],
              ["Scope", d.subject?.display_name ?? "—"],
              ["Implementation", ci ? <span key="i">{ci.method ? <span className="mono text-xs">{ci.method}</span> : null} <A href={controlPageHref(ci.control_implementation_id, ctx)}>Open the control</A></span> : <span key="i" className="text-xs text-slate-500">not found</span>],
            ]} />
            {td.criterion && <details className="mt-3"><summary className="cursor-pointer text-xs text-navy-700">Pass criterion</summary><Json value={td.criterion} max={200} /></details>}
          </>
        )}
      </Card>

      <Card title="Evidence" subtitle="Recorded with the run, by ID. Each opens under your own access to it.">
        {evidence.length === 0 ? <p className="text-[13px] text-slate-600">No evidence was recorded with this run.</p> : (
          <ul className="space-y-1 text-[13px]">
            {evidence.map((x, i) => {
              const href = evidenceHref(x);
              return <li key={`${String(x)}-${i}`}>{href ? <A href={href}><span className="mono text-xs">{String(x)}</span></A> : <span className="mono text-xs">{String(x)}</span>}</li>;
            })}
          </ul>
        )}
      </Card>

      {ci && <ReadBy runId={r.test_run_id} ciId={ci.control_implementation_id} ctx={ctx} />}
    </div>
  );
}

/** Which of the control's recorded evaluations depended on this run (GET /controls/{id}: its 20 most recent). */
function ReadBy({ runId, ciId, ctx }: { runId: string; ciId: string; ctx: ReturnType<typeof readControlContext> }) {
  const control = useApi<any>(`/controls/${ciId}`);
  return (
    <Card title="Evaluations that read this run" subtitle="Among the control's 20 most recently recorded evaluations.">
      <SectionRead read={control} what="this control's recorded evaluations">
        {() => {
          const recent: RecentEvaluation[] = Array.isArray(control.data?.evaluations) ? control.data.evaluations : [];
          const readers = evaluationsReadingRun(runId, recent);
          return readers.length === 0 ? (
            <p className="text-[13px] text-slate-600">None of them read this run. An evaluation reads a run only when the run&apos;s window overlaps its own and the run is within its record cutoff.</p>
          ) : (
            <Table head={["Recorded", "Window", "State", ""]}>
              {readers.map((e) => (
                <tr key={e.evaluation_id}>
                  <td className="td text-xs">{fmtDate(e.created_at, true)}</td>
                  <td className="td text-xs">{fmtDate(e.window_from)} → {fmtDate(e.window_to)}</td>
                  <td className="td"><Badge code={e.state} /></td>
                  <td className="td"><A href={evaluationHref(ciId, e.evaluation_id, ctx)}>Open evaluation</A></td>
                </tr>
              ))}
            </Table>
          );
        }}
      </SectionRead>
    </Card>
  );
}
