"use client";

import { usePagedList } from "@/lib/usePagedList";
import { fmtDate } from "@/lib/format";
import { A, Badge, Card, ErrorBox, PageHeader, ReasonList, Table, pagerFooter } from "@/components/ui";

/** The organisation's source runs, newest first, a page at a time (T3, lib/usePagedList.ts). */
export function SourceRuns() {
  const runs = usePagedList<any>("/ipe/source-runs");
  return (
    <>
      <PageHeader spec="WF-IPE-01 · ZA-IPE-001" title="Source Runs"
        subtitle="Each connector extraction and its IPE result."
        help="Open a run to inspect its frozen request, coverage window, scope, paging, population manifest and every IPE check." />
      <Card footer={pagerFooter(runs, "Source runs")}>
        <ErrorBox error={runs.error} />
        <Table head={["Run", "Connector", "Coverage", "Run outcome", "Completeness", "Accuracy", "Overall IPE", "Reasons"]} empty={runs.items?.length === 0} loading={!runs.items && !runs.error} busy={!!runs.items && !runs.onPage}>
          {runs.items?.map((r) => (
            <tr key={r.source_run_id}>
              <td className="td"><A href={`/ipe/${r.source_run_id}`}>{r.source_run_id.slice(0, 8)}…</A><div className="text-[11px] text-slate-500">{fmtDate(r.started_at, true)}</div></td>
              <td className="td text-sm">{r.connector}<div className="mono text-[11px] text-slate-500">{r.connector_build}</div></td>
              <td className="td text-xs">{fmtDate(r.coverage_from)} → {fmtDate(r.coverage_to)}</td>
              <td className="td"><Badge code={r.run_outcome} /></td>
              <td className="td"><Badge code={r.ipe?.completeness_result} /></td>
              <td className="td"><Badge code={r.ipe?.accuracy_result} /></td>
              <td className="td"><Badge code={r.ipe?.overall_result} /></td>
              <td className="td text-xs"><ReasonList codes={r.ipe?.reason_codes} /></td>
            </tr>
          ))}
        </Table>
      </Card>
    </>
  );
}
