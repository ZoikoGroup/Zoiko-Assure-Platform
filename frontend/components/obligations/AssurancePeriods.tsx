"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useApi } from "@/lib/api";
import { codeLabel } from "@/lib/codes";
import { fmtDate } from "@/lib/format";
import { Badge, DataTable, EmptyState, ErrorBox, ListCard, LoadingSkeleton, PageHeader, ToolbarSelect, useRetrievedAt } from "@/components/ui";
import type { Column } from "@/components/ui";
import { AssurancePeriod, AssuranceStatus } from "@/components/obligations/AssuranceStatus";
import { NOT_ASSESSED, NOT_CURRENT, NO_SNAPSHOT, OUT_OF_DATE, PERIOD_AMBIGUOUS, PERIOD_UNCLEAR, assuranceStatus } from "@/lib/currentAssurance";

type Obl = any;
const STATES = ["PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW"];
const statusOf = (o: Obl) => assuranceStatus(o.current_assurance, !!o.latest_snapshot);

/* Each adopted obligation's current assurance, with the snapshot of the period containing today that it is read from
   (lib/currentAssurance.ts). Earlier periods are history: their results are in the obligation's dossier.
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
    && (!state || statusOf(o) === state)), [adopted, entity, state]);
  const filtered = !!(entity || state);

  const columns: Column<Obl>[] = [
    { key: "obl", header: "Obligation", sortValue: (o) => o.definition.title,
      render: (o) => <><Link href={`/obligations/${o.lineage_id}`} className="font-medium text-slate-900 hover:text-navy-700">{o.definition.title}</Link><div className="mono text-[11px] text-slate-500">{o.definition.key}</div></> },
    { key: "subject", header: "Subject", sortValue: (o) => o.subject.display_name, render: (o) => <span className="text-slate-600">{o.subject.display_name}</span> },
    { key: "state", header: "State", sortValue: (o) => (statusOf(o) === NO_SNAPSHOT ? "~" : statusOf(o)),
      render: (o) => <AssuranceStatus current={o.current_assurance} hasSnapshot={!!o.latest_snapshot} /> },
    { key: "period", header: "Period", sortValue: (o) => o.current_assurance?.period_from ?? "",
      render: (o) => <span className="whitespace-nowrap text-xs text-slate-600"><AssurancePeriod current={o.current_assurance} last={o.latest_snapshot} /></span> },
    { key: "perspective", header: "Perspective",
      render: (o) => o.current_assurance?.perspective
        ? <span className="text-xs text-slate-600" title={`Recorded as ${o.current_assurance.perspective}`}>{codeLabel(o.current_assurance.perspective)}</span> : "—" },
    { key: "cutoff", header: "Record cutoff", render: (o) => <span className="mono text-[11px] text-slate-600">{o.current_assurance?.record_cutoff_seq != null ? `#${o.current_assurance.record_cutoff_seq}` : "—"}</span> },
    { key: "exc", header: "Exceptions", sortValue: (o) => o.open_exceptions ?? 0,
      render: (o) => o.open_exceptions ? <Badge tone="exception" label={`${o.open_exceptions} approved`} title="Approved exceptions in force now. They are shown beside the state and never change it" /> : <span className="text-xs text-slate-500">None</span> },
    { key: "snap", header: "Snapshot frozen", render: (o) => o.current_assurance?.created_at ? <span className="text-xs text-slate-500">{fmtDate(o.current_assurance.created_at, true)}</span> : "—" },
  ];

  return (
    <>
      <PageHeader spec="WF-STA-05 · WF-TIM-04 · ZA-STA-001" title="Assurance Periods"
        subtitle="The current period assurance state of each adopted obligation."
        help="Each row shows the period that contains today (UTC). Rows can cover different periods and reflect records up to a different point. An obligation with no snapshot of such a period reads Not assessed: an earlier period's result is history and is never shown in its place. A snapshot that newer records have overtaken reads Out of date until a new one is frozen. States are calculated from frozen inputs and cannot be edited here. States describe the evidence (proven, not proven, failing, requires review), never ‘compliant’." />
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
            <option value={NOT_CURRENT}>{OUT_OF_DATE}</option>
            <option value={PERIOD_AMBIGUOUS}>{PERIOD_UNCLEAR}</option>
            <option value={NO_SNAPSHOT}>{NOT_ASSESSED}</option>
          </ToolbarSelect>
        </>}
        refresh={{ loading: obls.loading || org.loading, onRefresh: () => { obls.reload(); org.reload(); }, at: retrievedAt }}
        footer="A period runs up to, but not including, its end date.">
        {!obls.data ? (!obls.error && <div data-za-table><LoadingSkeleton rows={5} /></div>) : (
          <DataTable columns={columns} rows={rows} rowKey={(o) => o.lineage_id} defaultSort={{ key: "obl", dir: "asc" }}
            empty={<EmptyState compact title={filtered ? "No adopted obligations match these filters" : "No adopted obligations yet"}
              description={filtered ? undefined : "Obligations appear here once they are adopted. Each then shows its current assurance."}
              action={filtered ? <button type="button" className="btn-ghost" onClick={() => { setEntity(""); setState(""); }}>Clear filters</button> : undefined} />} />
        )}
      </ListCard>
      <p className="mt-3 text-[11px] text-slate-500">Open an obligation dossier to generate a new period snapshot, explain a result or reproduce it. Use Historical reconstruction to compare what was known at an earlier record time.</p>
    </>
  );
}
