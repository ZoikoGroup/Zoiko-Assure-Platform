"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useApi } from "@/lib/api";
import { codeLabel } from "@/lib/codes";
import { fmtDate } from "@/lib/format";
import { Badge, DataTable, EmptyState, ErrorBox, ListCard, LoadingSkeleton, PageHeader, ToolbarSelect, useRetrievedAt } from "@/components/ui";
import type { Column } from "@/components/ui";

type Obl = any;
const STATES = ["PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW"];

/* Period assurance per adopted obligation, read from the backend's latest frozen snapshot.
   The period and perspective are always shown beside the state (ZA-STA-001 STA-REQ-030). */
export function AssurancePeriods() {
  const obls = useApi<Obl[]>("/obligations");
  const org = useApi<any>("/org/tenant");
  const [entity, setEntity] = useState("");
  const [state, setState] = useState("");
  // The time names the obligations read; the organisation read only fills the legal-entity filter.
  const retrievedAt = useRetrievedAt(obls);

  const adopted = useMemo(() => (obls.data ?? []).filter((o) => o.lifecycle === "ADOPTED"), [obls.data]);
  const rows = useMemo(() => adopted.filter((o) => (!entity || o.entity_id === entity)
    && (!state || (state === "NONE" ? !o.latest_snapshot : o.latest_snapshot?.state === state))), [adopted, entity, state]);
  const filtered = !!(entity || state);

  const columns: Column<Obl>[] = [
    { key: "obl", header: "Obligation", sortValue: (o) => o.definition.title,
      render: (o) => <><Link href={`/obligations/${o.lineage_id}`} className="font-medium text-slate-900 hover:text-navy-700">{o.definition.title}</Link><div className="mono text-[11px] text-slate-500">{o.definition.key}</div></> },
    { key: "subject", header: "Subject", sortValue: (o) => o.subject.display_name, render: (o) => <span className="text-slate-600">{o.subject.display_name}</span> },
    { key: "state", header: "State", sortValue: (o) => o.latest_snapshot?.state ?? "~",
      render: (o) => o.latest_snapshot ? <Badge code={o.latest_snapshot.state} />
        : <Badge code="NOT_EVALUATED" label="Not assessed" title="No period snapshot has been frozen for this obligation yet" /> },
    { key: "period", header: "Period", sortValue: (o) => o.latest_snapshot?.period_from ?? "",
      render: (o) => o.latest_snapshot ? <span className="whitespace-nowrap text-xs text-slate-600" title="The period runs up to, but not including, its end date">{fmtDate(o.latest_snapshot.period_from)} → {fmtDate(o.latest_snapshot.period_to)}</span> : "—" },
    { key: "perspective", header: "Perspective",
      render: (o) => o.latest_snapshot?.perspective
        ? <span className="text-xs text-slate-600" title={`Recorded as ${o.latest_snapshot.perspective}`}>{codeLabel(o.latest_snapshot.perspective)}</span> : "—" },
    { key: "cutoff", header: "Record cutoff", render: (o) => <span className="mono text-[11px] text-slate-600">{o.latest_snapshot?.record_cutoff_seq != null ? `#${o.latest_snapshot.record_cutoff_seq}` : o.latest_snapshot ? "Not recorded" : "—"}</span> },
    { key: "exc", header: "Exceptions", sortValue: (o) => o.open_exceptions ?? 0,
      render: (o) => o.open_exceptions ? <Badge tone="exception" label={`${o.open_exceptions} approved`} title="Approved exceptions are shown beside the state and never change it" /> : <span className="text-xs text-slate-500">None</span> },
    { key: "snap", header: "Snapshot frozen", render: (o) => o.latest_snapshot ? <span className="text-xs text-slate-500">{fmtDate(o.latest_snapshot.created_at, true)}</span> : "—" },
  ];

  return (
    <>
      <PageHeader spec="WF-STA-05 · WF-TIM-04 · ZA-STA-001" title="Assurance Periods"
        subtitle="The latest frozen period assurance state for each adopted obligation."
        help="Each row can cover a different period and reflect records up to a different point. States are calculated from frozen inputs and cannot be edited here. They describe the evidence (proven, not proven, failing, requires review), never ‘compliant’." />
      <ErrorBox error={obls.error || org.error} />
      <ListCard title="Adopted obligations" shown={rows.length} total={obls.data ? adopted.length : undefined}
        toolbar={<>
          <ToolbarSelect label="Filter by legal entity" className="sm:w-56" value={entity} onChange={(e) => setEntity(e.target.value)}>
            <option value="">All legal entities</option>
            {(org.data?.entities ?? []).map((e: { entity_id: string; legal_name: string }) => <option key={e.entity_id} value={e.entity_id}>{e.legal_name}</option>)}
          </ToolbarSelect>
          <ToolbarSelect label="Filter by state" className="sm:w-44" value={state} onChange={(e) => setState(e.target.value)}>
            <option value="">All states</option>
            {STATES.map((s) => <option key={s} value={s}>{codeLabel(s)}</option>)}
            <option value="NONE">Not assessed</option>
          </ToolbarSelect>
        </>}
        refresh={{ loading: obls.loading || org.loading, onRefresh: () => { obls.reload(); org.reload(); }, at: retrievedAt }}
        footer="A period runs up to, but not including, its end date.">
        {!obls.data ? (!obls.error && <div data-za-table><LoadingSkeleton rows={5} /></div>) : (
          <DataTable columns={columns} rows={rows} rowKey={(o) => o.lineage_id} defaultSort={{ key: "obl", dir: "asc" }}
            empty={<EmptyState compact title={filtered ? "No adopted obligations match these filters" : "No adopted obligations yet"}
              description={filtered ? undefined : "Obligations appear here once they are adopted. Each then shows its latest frozen period snapshot."}
              action={filtered ? <button type="button" className="btn-ghost" onClick={() => { setEntity(""); setState(""); }}>Clear filters</button> : undefined} />} />
        )}
      </ListCard>
      <p className="mt-3 text-[11px] text-slate-500">Open an obligation dossier to generate a new period snapshot, explain a result or reproduce it. Use Historical reconstruction to compare what was known at an earlier record time.</p>
    </>
  );
}
