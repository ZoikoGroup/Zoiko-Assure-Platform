"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useId, useRef, useState } from "react";
import { api, useApi } from "@/lib/api";
import { IMPLEMENT_PERMISSION, controlHref, controlsReturnHref, dossierHref, readShortcut } from "@/lib/controlShortcut";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { A, Badge, Card, ErrorBox, Modal, Notice, PageHeader, PermissionNote, Table, useAction } from "@/components/ui";

/* Controls & Testing. Reached from an obligation dossier's "Implement control" (lib/controlShortcut.ts), the address
   carries the control to implement, the obligation's subject and the dossier: the Implement control form opens once,
   prefilled, for someone allowed to implement, and the page keeps a way back to the dossier. The address is read under
   a Suspense boundary, as useSearchParams requires on a statically rendered page. */
export default function ControlsPage() {
  return <Suspense fallback={null}><Controls /></Suspense>;
}

type Initial = { control_key: string; subject_id: string };
type Created = { id: string; key: string; subject: string };

function Controls() {
  const ctx = readShortcut(useSearchParams());
  const router = useRouter();
  const { data, error, reload } = useApi<any[]>("/controls");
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
        help="Each control is implemented once per scope and reused by every obligation that references it. Its tests and their evidence show whether it operated."
        actions={<button className="btn-primary" disabled={!canImplement} title={why(IMPLEMENT_PERMISSION)} onClick={() => { setCreated(null); setForm({}); }}>Implement control</button>} />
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
      <Notice>The state column is a 24-hour convenience view. Authoritative states are immutable ControlEvaluations pinned to windows and record cutoffs.</Notice>
      <Card className="mt-4">
        <Table head={["Control", "Scope", "Method", "Owner", "Since", "Current state", "Reasons"]} empty={data?.length === 0} loading={!data && !error}>
          {data?.map((c) => (
            <tr key={c.control_implementation_id} className={c.control_implementation_id === created?.id ? "bg-emerald-50/70" : undefined}>
              <td className="td"><A href={controlHref(c.control_implementation_id, ctx.from)}>{c.definition.title}</A><div className="mono text-[11px] text-slate-500">{c.definition.key}</div></td>
              <td className="td text-sm">{c.subject}</td>
              <td className="td max-w-xs text-xs">{c.method}</td>
              <td className="td text-xs">{name(c.owner_actor_id)}</td>
              <td className="td text-xs">{fmtDate(c.valid_from)}</td>
              <td className="td"><Badge code={c.current_state.state} /></td>
              <td className="td mono text-[11px]">{c.current_state.reason_codes.join(", ") || "—"}</td>
            </tr>
          ))}
        </Table>
      </Card>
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
          <option value="">{defs ? "Select…" : defsRead.error ? "Unavailable" : "Loading control definitions…"}</option>{defs?.map((d) => <option key={d.key} value={d.key}>{d.key}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-scope`}>Scope (subject, required)</label><select id={`${fid}-scope`} required className="input" value={f.subject_id} onChange={(e) => setF({ ...f, subject_id: e.target.value })}>
          <option value="">{subs ? "Select…" : subsRead.error ? "Unavailable" : "Loading subjects…"}</option>{subs?.map((s) => <option key={s.subject_id} value={s.subject_id}>{s.display_name}</option>)}</select></div>
        <div className="sm:col-span-2"><label className="label" htmlFor={`${fid}-method`}>Method (required)</label><input id={`${fid}-method`} required className="input" value={f.method} onChange={(e) => setF({ ...f, method: e.target.value })} /></div>
        <div><label className="label" htmlFor={`${fid}-from`}>Valid from</label><input id={`${fid}-from`} type="date" className="input" value={f.valid_from} onChange={(e) => setF({ ...f, valid_from: e.target.value })} /></div>
        <div><label className="label" htmlFor={`${fid}-agg`}>Aggregation</label><select id={`${fid}-agg`} className="input" value={f.aggregation_mode} onChange={(e) => setF({ ...f, aggregation_mode: e.target.value })}>
          {["ALL_REQUIRED", "K_OF_N_TESTS", "PRIMARY_PLUS_CORROBORATION"].map((x) => <option key={x}>{x}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-auto`}>Automation</label><select id={`${fid}-auto`} className="input" value={f.automation_requirement} onChange={(e) => setF({ ...f, automation_requirement: e.target.value })}>
          {["REQUIRED", "PREFERRED", "NOT_REQUIRED"].map((x) => <option key={x}>{x}</option>)}</select></div>
      </div>
      <div className="mt-4 text-sm font-semibold text-navy-800">Tests</div>
      {tests.map((t, i) => (
        <fieldset key={i} className="mt-2 grid gap-2 rounded border border-navy-100 p-2 sm:grid-cols-4">
          <legend className="sr-only">Test {i + 1}</legend>
          <input aria-label="Test name" className="input sm:col-span-2" placeholder="Test name" value={t.name} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} />
          <select aria-label="Source class" className="input" value={t.source_class} onChange={(e) => setTests(tests.map((x, j) => (j === i ? { ...x, source_class: e.target.value } : x)))}>
            {["CONNECTOR", "EXTERNAL_GRC", "MANUAL"].map((x) => <option key={x}>{x}</option>)}</select>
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
