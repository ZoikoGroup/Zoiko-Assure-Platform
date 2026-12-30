"use client";

import { useId, useRef, useState } from "react";
import { ApiError, api, useApi } from "@/lib/api";
import { usePagedList } from "@/lib/usePagedList";
import { singleFlight } from "@/lib/issues";
import { codeLabel, countOf, possessive } from "@/lib/codes";
import { useCan } from "@/lib/roles";
import { A, Badge, Card, EmptyState, ErrorBox, GuardedButton, Hash, LiveRegion, LoadingSkeleton, Modal, Notice, PageHeader, PermissionNote, Table, pagerFooter, useAction } from "@/components/ui";

const TYPES = ["BUSINESS_UNIT", "REGULATED_ACTIVITY", "PRODUCT_SERVICE", "ENVIRONMENT", "AI_ASSET", "CONTRACT_THIRD_PARTY"];

/* The subjects are read a page at a time (T3, lib/usePagedList.ts), by type then name, and grouped by legal entity on the
   page shown. A subject registered here, which may sort onto any page, reads the first page again. A parent subject on
   another page is shown by its ID, as one that cannot be named always was. */
export default function Entities() {
  const { data: org } = useApi<any>("/org/tenant");
  const list = usePagedList<any>("/org/subjects");
  const { items: data, error } = list;
  const footer = pagerFooter(list, "Subjects");
  const [open, setOpen] = useState(false);
  // The last registration confirmed: said on the page, as the dialog closes, until the dialog is opened again.
  const [saved, setSaved] = useState<string | null>(null);
  const { can, why } = useCan();
  const ents: Record<string, any> = Object.fromEntries((org?.entities || []).map((e: any) => [e.entity_id, e]));
  const names: Record<string, string> = Object.fromEntries((data || []).map((s) => [s.subject_id, s.display_name]));
  const groups = new Map<string, any[]>();
  (data || []).forEach((s) => groups.set(s.entity_id, [...(groups.get(s.entity_id) || []), s]));
  return (
    <>
      <PageHeader spec="ZA-DOM-001 §5 · ZA-APP-001" title="Entities & Facts"
        subtitle={`${possessive(org?.tenant.legal_name ?? "Your organisation")} legal entities and the subjects obligations attach to.`}
        help="Subjects are business units, activities, products and AI assets within a legal entity. Open a subject to see its facts and which requirements apply."
        actions={<GuardedButton className="btn-primary" blocked={why("manage_facts")} onClick={() => { setSaved(null); setOpen(true); }}>Register subject</GuardedButton>} />
      <PermissionNote perms={["manage_facts"]} />
      <ErrorBox error={error} />
      <LiveRegion>{saved && <div className="mb-4"><Notice tone="good">{saved}</Notice></div>}</LiveRegion>
      <div data-za-paged className={`space-y-4 transition-opacity duration-150 ${data && !list.onPage ? "opacity-60" : ""}`.trimEnd()} aria-busy={(!!data && !list.onPage) || undefined}>
        {!data && !error && <Card><LoadingSkeleton rows={4} /></Card>}
        {data?.length === 0 && (
          <Card><EmptyState title="No subjects registered yet"
            description={can("manage_facts") ? "Register a business unit, activity, product or AI asset to start evaluating which obligations apply." : "Subjects appear here once someone who manages facts registers them."} /></Card>
        )}
        {[...groups.entries()].map(([eid, subs]) => (
          <Card key={eid} title={<>{ents[eid]?.legal_name ?? eid} <span className="text-xs font-normal text-slate-500">· legal entity</span></>}
            subtitle={`${ents[eid] ? `${ents[eid].country} · data held in ${ents[eid].home_cell_id} · ` : ""}${countOf(subs.length, "subject")}${list.pager.visible ? " on this page" : ""}`}>
            <Table head={["Subject", "Type", "Within", "Status"]}>
              {subs.map((s) => (
                <tr key={s.subject_id}>
                  <td className="td"><A href={`/entities/${s.subject_id}`}>{s.display_name}</A><div className="mt-0.5 text-[11px] text-slate-500">ID <Hash value={s.subject_id} n={8} /></div></td>
                  <td className="td"><Badge code={s.subject_type} tone="info" /></td>
                  <td className="td text-xs">{s.parent_subject_id ? names[s.parent_subject_id] ?? <Hash value={s.parent_subject_id} n={8} /> : "—"}</td>
                  <td className="td text-[13px]">{s.active ? "Active" : "Inactive"}</td>
                </tr>
              ))}
            </Table>
          </Card>
        ))}
        {footer && <div className="card px-4 py-2.5 text-[12px] leading-5 text-slate-500">{footer}</div>}
      </div>
      <NewSubject open={open} onClose={() => setOpen(false)} entities={org?.entities || []} onRefresh={list.restart}
        onDone={(message) => { setOpen(false); setSaved(message); list.restart(); }} />
    </>
  );
}

function NewSubject({ open, onClose, entities, onDone, onRefresh }: { open: boolean; onClose: () => void; entities: any[]; onDone: (message: string) => void; onRefresh: () => void }) {
  const [f, setF] = useState({ entity_id: "", subject_type: "PRODUCT_SERVICE", display_name: "" });
  const a = useAction();
  const fid = useId();
  // One registration at a time, also against two activations before the button re-renders as disabled. Its outcome is
  // said plainly: registered (the form cleared, so the same subject is not sent again by accident; the dialog closes and
  // the page says so), refused (the values kept, the error shown), or unknown: no answer, 408, 429 or 5xx, when it may
  // have been registered. Then the subjects are read again and the dialog warns, keeping the values; nothing is retried.
  const once = useRef(singleFlight()).current;
  const [unsure, setUnsure] = useState(false);
  const mayHaveBeenSaved = (e: unknown) => (e instanceof ApiError ? e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500 : e instanceof TypeError);
  const register = () => once(() => a.run(async () => {
    setUnsure(false);
    const name = f.display_name.trim();
    try {
      await api("/org/subjects", { method: "POST", json: f });
    } catch (e) {
      if (mayHaveBeenSaved(e)) { onRefresh(); setUnsure(true); }
      throw e;
    }
    setF({ entity_id: "", subject_type: "PRODUCT_SERVICE", display_name: "" });
    onDone(`Subject “${name}” registered.`);
  }));
  return (
    <Modal open={open} onClose={onClose} title="Register subject">
      <ErrorBox error={a.error} />
      <LiveRegion>{unsure && <div className="mb-3"><Notice tone="warn">The subject may have been registered. Check the list of subjects before trying again.</Notice></div>}</LiveRegion>
      <div className="grid gap-3">
        <div><label className="label" htmlFor={`${fid}-entity`}>Legal entity (required)</label><select id={`${fid}-entity`} required className="input" value={f.entity_id} onChange={(e) => setF({ ...f, entity_id: e.target.value })}>
          <option value="">Select…</option>{entities.map((e) => <option key={e.entity_id} value={e.entity_id}>{e.legal_name}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-type`}>Subject type</label><select id={`${fid}-type`} className="input" value={f.subject_type} onChange={(e) => setF({ ...f, subject_type: e.target.value })}>
          {TYPES.map((t) => <option key={t} value={t}>{codeLabel(t)}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-name`}>Display name (required)</label><input id={`${fid}-name`} required className="input" value={f.display_name} onChange={(e) => setF({ ...f, display_name: e.target.value })} /></div>
      </div>
      <div className="mt-4 flex justify-end"><button className="btn-primary" disabled={a.busy || !f.entity_id || !f.display_name}
        aria-busy={a.busy || undefined} onClick={register}>{a.busy ? "Registering…" : "Register"}</button></div>
    </Modal>
  );
}
