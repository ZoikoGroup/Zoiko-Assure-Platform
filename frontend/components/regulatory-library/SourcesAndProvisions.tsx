"use client";

import { useId } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useApi } from "@/lib/api";
import { VIEWS, listParams, readListContext, type ListContext, type View } from "@/lib/contentOps";
import { Card, CoverageBadge, ErrorBox, PageHeader, Table, TabPanel, Tabs } from "@/components/ui";
import { DefinitionList, LinkCheck, RequirementList } from "@/components/content/CatalogLists";
import { useContentRole } from "@/components/content/ContentShared";

/* Requirements & Provisions (organization users: a tab of the Regulatory Library; Zoiko content staff: /sources).
   Requirement versions, obligation definitions and the catalog, each row opening its record page; content staff
   also author, link and check the catalog there. The view and the list filters live in the address (?view=,
   ?lifecycle=, …), next to the Regulatory Library's own ?tab=, so record pages return to the same list. */

const LABEL: Record<View, string> = { requirements: "Requirements", definitions: "Obligation definitions", catalog: "Catalog & coverage", "link-check": "Link check" };

export function SourcesAndProvisions() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const role = useContentRole();
  const ctx = readListContext(params);
  const tabsId = useId();
  const views = VIEWS.filter((v) => v !== "link-check" || role.canCheck);
  const view = views.includes(ctx.view) ? ctx.view : "requirements";
  /** The list context into the address, keeping every parameter it does not own (the Regulatory Library's tab). */
  const setCtx = (next: ListContext) => {
    const q = new URLSearchParams(window.location.search);
    for (const k of ["view", "lifecycle", "origin", "jurisdiction", "instrument"]) q.delete(k);
    listParams(next).forEach((v, k) => q.set(k, v));
    const s = q.toString();
    router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
  };
  return (
    <>
      <PageHeader spec="WF-DOM-01 · ZA-DOM-001 §4 · ZA-RUL-001" title="Sources & Provisions"
        subtitle="Requirement versions, their provisions, the obligation definitions linked to them, and catalog coverage."
        help="Traceability runs source snapshot → requirement version → provisions → obligation definitions → rule releases. Extraction stays a non-binding proposal until a qualified legal reviewer encodes and verifies it; content binds organizations only through a signed release." />
      <Tabs id={tabsId} tabs={views.map((v) => LABEL[v])} value={LABEL[view]} onChange={(label) => setCtx({ ...ctx, view: views.find((v) => LABEL[v] === label) ?? "requirements" })} />
      <TabPanel id={tabsId} value={LABEL[view]}>
        {view === "requirements" && <RequirementList ctx={{ ...ctx, view }} setCtx={setCtx} />}
        {view === "definitions" && <DefinitionList ctx={{ ...ctx, view }} />}
        {view === "catalog" && <Catalog />}
        {view === "link-check" && <LinkCheck ctx={{ ...ctx, view }} />}
      </TabPanel>
    </>
  );
}

function Catalog() {
  const { data, error } = useApi<any[]>("/catalog/instruments");
  const { data: fds } = useApi<any[]>("/catalog/fact-definitions");
  const { data: ctl } = useApi<any[]>("/catalog/controls");
  return (
    <div className="space-y-4">
      <ErrorBox error={error} />
      <Card title="Instruments & coverage mode" subtitle="MONITORING_ONLY instruments are tracked for change but carry no executable applicability rules.">
        <Table head={["Instrument", "Jurisdiction", "Coverage", "Requirements", "Obligation definitions"]} loading={!data && !error}>
          {data?.map((i) => (
            <tr key={i.instrument_id}>
              <td className="td"><div className="font-medium">{i.title}</div><div className="mono text-[11px] text-slate-500">{i.identifier}</div></td>
              <td className="td mono">{i.jurisdiction}</td>
              <td className="td"><CoverageBadge mode={i.coverage_mode} /></td>
              <td className="td">{i.requirements.length}</td>
              <td className="td">{i.obligation_definitions.map((o: any) => <div key={o.obligation_definition_id} className="mono text-xs">{o.key}</div>)}</td>
            </tr>
          ))}
        </Table>
      </Card>
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Fact definitions" className="min-w-0">
          <Table head={["Key", "Type", "Attaches to", "Sensitivity", "Manual attestation"]}>
            {fds?.map((f) => (
              <tr key={f.fact_definition_id}>
                <td className="td"><div className="mono text-xs">{f.key}</div><div className="text-[11px] text-slate-500">{f.label}</div></td>
                <td className="td mono text-xs">{f.data_type}</td><td className="td mono text-xs">{f.subject_type}</td>
                <td className="td text-xs">{f.sensitivity}</td><td className="td text-xs">{f.manual_attestation_policy}</td>
              </tr>
            ))}
          </Table>
        </Card>
        <Card title="Control library & framework mappings" subtitle="One implementation per control/scope; frameworks are mappings, not clones (INV-08)." className="min-w-0">
          <Table head={["Control", "Category", "Mappings"]}>
            {ctl?.map((c) => (
              <tr key={c.control_definition_id}>
                <td className="td"><div className="mono text-xs">{c.key}</div><div className="text-[11px] text-slate-500">{c.title}</div></td>
                <td className="td text-xs">{c.category}</td>
                <td className="td">{c.framework_mappings.map((m: any) => <div key={m.id} className="text-[11px]"><span className="mono">{m.framework}</span> {m.reference}{m.rights_note && <span className="text-slate-500"> · {m.rights_note}</span>}</div>)}</td>
              </tr>
            ))}
          </Table>
        </Card>
      </div>
    </div>
  );
}
