"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useId, useRef, useState } from "react";
import { api, useApi } from "@/lib/api";
import { IMPLEMENT_PERMISSION, controlHref, controlsReturnHref, dossierHref, readShortcut } from "@/lib/controlShortcut";
import { codeLabel } from "@/lib/codes";
import { controlNeedsAction } from "@/lib/dashboardRules";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { A, Badge, ErrorBox, GuardedButton, ListCard, Modal, Notice, PageHeader, PermissionNote, ReasonList, Table, ToolbarSearch, ToolbarSelect, useAction, useRetrievedAt } from "@/components/ui";

/* Controls & Testing. Reached from an obligation dossier's "Implement control" (lib/controlShortcut.ts), the address
   carries the control to implement, the obligation's subject and the dossier: the Implement control form opens once,
   prefilled, for someone allowed to implement, and the page keeps a way back to the dossier. The address is read under
   a Suspense boundary, as useSearchParams requires on a statically rendered page. */
export default function ControlsPage() {
  return <Suspense fallback={null}><Controls /></Suspense>;
}

type Initial = { control_key: string; subject_id: string };
/** "attention": every control the server says needs action (GET /controls `needs_action`: in force, and its latest valid
 *  evaluation is not operating or there is none), as the Overview's "Controls need action" counts them. */
const ATTENTION = "attention";
type Created = { id: string; key: string; subject: string };

function Controls() {
  const params = useSearchParams();
  const ctx = readShortcut(params);
  const router = useRouter();
  const pathname = usePathname();
  const { data, error, loading, reload } = useApi<any[]>("/controls");
  const retrievedAt = useRetrievedAt({ loading, error, data });
  // The state filter is kept in the address (?state=), beside the dossier shortcut's parameters, so the Overview's
  // "Controls need action" opens this list filtered. The search is this page's own.
  const stateFilter = params.get("state") ?? "";
  const [q, setQ] = useState("");
  const setStateFilter = (value: string) => {
    const next = new URLSearchParams(window.location.search);
    if (value) next.set("state", value); else next.delete("state");
    const qs = next.toString();
    router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
  };
  const all = data ?? [];
  const states = [...new Set(all.map((c) => c.current_state.state).filter(Boolean) as string[])].sort();
  const stateOf = (c: any) => c.current_state.state as string | null;
  const rows = all.filter((c) => (!stateFilter || (stateFilter === ATTENTION ? controlNeedsAction(c) : stateOf(c) === stateFilter))
    && (!q || `${c.definition.title} ${c.definition.key} ${c.subject} ${c.method}`.toLowerCase().includes(q.toLowerCase())));
  const filtered = !!(stateFilter || q);
  const [form, setForm] = useState<{ initial?: Initial } | null>(null);
  const [created, setCreated] = useState<Created | null>(null);
  const name = useActorNames();
  const { can, why } = useCan();
  const canImplement = can(IMPLEMENT_PERMISSION);
  // Open the prefilled form once per request in the address; Cancel does not reopen it.
  const ask = ctx.implement ? `${ctx.implement}|${ctx.subject ?? ""}` : null;
  const asked = useRef<string | null>(null);
  useEffect(() => {
    if (!ask || asked.current === ask || !canImplement) return;
    asked.current = ask;
    setCreated(null);
    setForm({ initial: { control_key: ctx.implement!, subject_id: ctx.subject ?? "" } });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ask, canImplement]);
  const back = ctx.from ? <A href={dossierHref(ctx.from)}>← Back to the obligation dossier</A> : null;
  return (
    <>
      <PageHeader spec="ZA-STA-001 §§6-9 · WF-STA-02" title="Controls & Testing"
        subtitle="The controls that satisfy your obligations, and whether they are operating."
        help={<>
          <p>Each control is implemented once per scope and reused by every obligation that references it. Its tests and their evidence show whether it operated.</p>
          <p>The current state is a convenience view, refreshed within 24 hours. The formal record is each control evaluation: it is fixed to its test window and to the records known when it was made, and it never changes afterwards.</p>
          <p>&ldquo;Need action&rdquo; uses each control&apos;s latest valid evaluation: one made under its current test policy by the current evaluator, for a window that has ended. A control in force needs action when that evaluation is not operating, or when it has none.</p>
        </>}
        actions={<GuardedButton className="btn-primary" blocked={canImplement ? undefined : why(IMPLEMENT_PERMISSION)} onClick={() => { setCreated(null); setForm({}); }}>Implement control</GuardedButton>} />
      <PermissionNote perms={[IMPLEMENT_PERMISSION]} />
      {ctx.from && !created && (
        <div className="mb-4"><Notice>
          {ctx.implement ? <>Opened from an obligation dossier to implement <span className="mono text-xs">{ctx.implement}</span>. </> : <>Opened from an obligation dossier. </>}
          {back}
        </Notice></div>
      )}
      {created && (
        <div className="mb-4"><Notice tone="good">
          Control implemented: <span className="mono text-xs">{created.key}</span> for {created.subject}. <A href={controlHref(created.id, ctx.from)}>Open the control</A> to record its test results and evidence.
          {back && <> {back}</>}
        </Notice></div>
      )}
      <ErrorBox error={error} />
      <ListCard title="Controls" shown={rows.length} total={data ? all.length : undefined}
        toolbar={<>
          <ToolbarSearch label="Search controls by name, scope or method" placeholder="Search controls" value={q} onChange={(e) => setQ(e.target.value)} />
          <ToolbarSelect label="Filter by current state" value={stateFilter} onChange={(e) => setStateFilter(e.target.value)}>
            <option value="">All states{data ? ` (${all.length})` : ""}</option>
            <option value={ATTENTION}>Need action{data ? ` (${all.filter(controlNeedsAction).length})` : ""}</option>
            {states.map((x) => <option key={x} value={x}>{codeLabel(x)}{data ? ` (${all.filter((c) => stateOf(c) === x).length})` : ""}</option>)}
            {stateFilter && stateFilter !== ATTENTION && !states.includes(stateFilter) && <option value={stateFilter}>{codeLabel(stateFilter)} (0)</option>}
          </ToolbarSelect>
        </>}
        refresh={{ loading, onRefresh: reload, at: retrievedAt }}>
        <Table head={["Control", "Scope", "Method", "Owner", "Since", "Current state", "Reasons", "Latest evaluation"]} empty={!!data && rows.length === 0} loading={!data && !error}
          emptyTitle={all.length ? "No controls match these filters" : "No controls implemented yet"}
          emptyDescription={all.length ? undefined : canImplement ? "Implement a control to start recording its tests and evidence." : "Controls appear here once a Control Owner implements them."}
          emptyAction={filtered && all.length ? <button type="button" className="btn-ghost" onClick={() => { setQ(""); setStateFilter(""); }}>Clear filters</button> : undefined}>
          {rows.map((c) => (
            <tr key={c.control_implementation_id} className={c.control_implementation_id === created?.id ? "bg-emerald-50/70" : undefined}>
              <td className="td"><A href={controlHref(c.control_implementation_id, ctx.from)}>{c.definition.title}</A><div className="mono text-[11px] text-slate-500">{c.definition.key}</div></td>
              <td className="td text-sm">{c.subject}</td>
              <td className="td max-w-xs text-xs"><span className="line-clamp-3" title={c.method}>{c.method}</span></td>
              <td className="td text-xs">{name(c.owner_actor_id)}</td>
              <td className="td text-xs">{fmtDate(c.valid_from)}</td>
              <td className="td"><Badge code={c.current_state.state} /></td>
              <td className="td text-xs text-slate-600"><ReasonList codes={c.current_state.reason_codes} /></td>
              <td className="td"><LatestEvaluation e={c.latest_evaluation} /></td>
            </tr>
          ))}
        </Table>
      </ListCard>
      {form && <NewControl initial={form.initial} onClose={() => setForm(null)} onDone={(r) => {
        setForm(null);
        setCreated(r);
        reload();
        // Keep only the way back, so reloading does not open the form for a control that is now implemented.
        if (ctx.implement) router.replace(controlsReturnHref(ctx.from), { scroll: false });
      }} />}
    </>
  );
}

/** The control's latest valid evaluation (GET /controls `latest_evaluation`), which "Need action" is judged on: its state
 *  and the end of its test window, or that there is none. */
function LatestEvaluation({ e }: { e?: { state: string; window_from: string; window_to: string } | null }) {
  if (!e) return <span className="whitespace-nowrap text-xs text-slate-500">None valid</span>;
  return (
    <span title={`Evaluation window ${fmtDate(e.window_from, true)} → ${fmtDate(e.window_to, true)}`}>
      <Badge code={e.state} />
      <span className="mt-0.5 block whitespace-nowrap text-[11px] text-slate-500">to {fmtDate(e.window_to)}</span>
    </span>
  );
}

function NewControl({ initial, onClose, onDone }: { initial?: Initial; onClose: () => void; onDone: (r: Created) => void }) {
  const defsRead = useApi<any[]>("/catalog/controls");
  const subsRead = useApi<any[]>("/org/subjects");
  const defs = defsRead.data, subs = subsRead.data;
  const [f, setF] = useState({ control_key: initial?.control_key ?? "", subject_id: initial?.subject_id ?? "", method: "", valid_from: new Date().toISOString().slice(0, 10), aggregation_mode: "ALL_REQUIRED", automation_requirement: "PREFERRED" });
  const [tests, setTests] = useState([{ name: "", source_class: "CONNECTOR", cadence_days: 30, required: true, primary: true, ipe_required: false }]);
  const a = useAction();
  const fid = useId();
  // A prefilled control or scope this person's reads do not list cannot be chosen here: say so rather than fail later.
  const unknownKey = !!initial?.control_key && !!defs && !defs.some((d) => d.key === initial.control_key);
  const unknownSubject = !!initial?.subject_id && !!subs && !subs.some((s) => s.subject_id === initial.subject_id);
  return (
    <Modal open onClose={onClose} title="Implement control">
      <ErrorBox error={a.error || defsRead.error || subsRead.error} />
      {initial && (
        <p className="mb-3 text-[12px] leading-5 text-slate-600">
          Prefilled from the obligation dossier: the control it references and the obligation&apos;s subject as the scope. The dossier uses an implementation for that subject, or else for its legal entity. You can change both.
        </p>
      )}
      {unknownKey && <div className="mb-3"><Notice tone="warn">The control <span className="mono text-xs">{initial!.control_key}</span> is not in the control catalogue available to you, so it cannot be implemented here.</Notice></div>}
      {unknownSubject && <div className="mb-3"><Notice tone="warn">The obligation&apos;s subject is not among the subjects available to you. Choose the scope.</Notice></div>}
      <div className="grid gap-3 sm:grid-cols-2">
        <div><label className="label" htmlFor={`${fid}-def`}>Control definition (required)</label><select id={`${fid}-def`} required className="input" value={f.control_key} onChange={(e) => setF({ ...f, control_key: e.target.value })}>
          <option value="">{defs ? "Select…" : defsRead.error ? "Unavailable" : "Loading control definitions…"}</option>{defs?.map((d) => <option key={d.key} value={d.key}>{d.title ? `${d.title} (${d.key})` : d.key}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-scope`}>Scope (subject, required)</label><select id={`${fid}-scope`} required className="input" value={f.subject_id} onChange={(e) => setF({ ...f, subject_id: e.target.value })}>
          <option value="">{subs ? "Select…" : subsRead.error ? "Unavailable" : "Loading subjects…"}</option>{subs?.map((s) => <option key={s.subject_id} value={s.subject_id}>{s.display_name}</option>)}</select></div>
        <div className="sm:col-span-2"><label className="label" htmlFor={`${fid}-method`}>Method (required)</label><input id={`${fid}-method`} required className="input" value={f.method} onChange={(e) => setF({ ...f, method: e.target.value })} /></div>
        <div><label className="label" htmlFor={`${fid}-from`}>Valid from</label><input id={`${fid}-from`} type="date" className="input" value={f.valid_from} onChange={(e) => setF({ ...f, valid_from: e.target.value })} /></div>
        <div><label className="label" htmlFor={`${fid}-agg`}>Aggregation</label><select id={`${fid}-agg`} className="input" value={f.aggregation_mode} onChange={(e) => setF({ ...f, aggregation_mode: e.target.value })}>
          {["ALL_REQUIRED", "K_OF_N_TESTS", "PRIMARY_PLUS_CORROBORATION"].map((x) => <option key={x} value={x}>{codeLabel(x)}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-auto`}>Automation</label><select id={`${fid}-auto`} className="input" value={f.automation_requirement} onChange={(e) => setF({ ...f, automation_requirement: e.target.value })}>
          {["REQUIRED", "PREFERRED", "NOT_REQUIRED"].map((x) => <option key={x} value={x}>{codeLabel(x)}</option>)}</select></div>
      </div>
      <div className="mt-4 text-sm font-semibold text-navy-800">Tests</div>
      {tests.map((t, i) => (
        <fieldset key={i} className="mt-2 grid gap-2 rounded border border-navy-100 p-2 sm:grid-cols-4">
          <legend className="sr-only">Test {i + 1}</legend>
          <input aria-label="Test name" className="input sm:col-span-2" placeholder="Test name" value={t.name} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} />
          <select aria-label="Source class" className="input" value={t.source_class} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, source_class: e.target.value } : x)))}>
            {["CONNECTOR", "EXTERNAL_GRC", "MANUAL"].map((x) => <option key={x} value={x}>{codeLabel(x)}</option>)}</select>
          <input aria-label="Cadence (days)" type="number" className="input" value={t.cadence_days} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, cadence_days: Number(e.target.value) } : x)))} title="Cadence days" />
          <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={t.required} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, required: e.target.checked } : x)))} />required</label>
          <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={t.ipe_required} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, ipe_required: e.target.checked } : x)))} />IPE required</label>
        </fieldset>
      ))}
      <button className="btn-ghost mt-2" onClick={() => setTests([...tests, { name: "", source_class: "MANUAL", cadence_days: 30, required: true, primary: false, ipe_required: false }])}>+ Add test</button>
      <div className="mt-4 flex justify-end"><button className="btn-primary" disabled={a.busy || !f.control_key || !f.subject_id || !f.method || unknownKey}
        onClick={() => a.run(async () => {
          const ci = await api<any>("/controls", { method: "POST", json: { ...f, valid_from: new Date(f.valid_from).toISOString(), tests } });
          onDone({ id: ci.control_implementation_id, key: f.control_key, subject: subs?.find((s) => s.subject_id === f.subject_id)?.display_name ?? f.subject_id });
        })}>Create</button></div>
    </Modal>
  );
}
