"use client";

import { useId, useRef, useState } from "react";
import { API, ApiError, api, download, responseError, useApi } from "@/lib/api";
import { usePagedList } from "@/lib/usePagedList";
import { codeLabel } from "@/lib/codes";
import { fmtDate } from "@/lib/format";
import { useCan } from "@/lib/roles";
import { singleFlight } from "@/lib/issues";
import { Badge, Card, ErrorBox, GuardedButton, Hash, Json, LiveRegion, Notice, PageHeader, PermissionNote, Table, pagerFooter, useAction } from "@/components/ui";
import { AssurancePeriod, AssuranceStatus } from "@/components/obligations/AssuranceStatus";

export function AuditPackages() {
  // Newest first, a page at a time (T3, lib/usePagedList.ts); a package built here is newest, so the first page is read again.
  const list = usePagedList<any>("/packages");
  const { items: data, error, restart } = list;
  const { data: org } = useApi<any>("/org/tenant");
  const { data: obls } = useApi<any[]>("/obligations");
  const { data: pk } = useApi<any>("/trust/public-key");
  const [f, setF] = useState({ entity_id: "", period_from: "", period_to: "", include_payloads: true });
  const [sel, setSel] = useState<string[]>([]);
  const a = useAction();
  const vr = useAction();
  const { can, why } = useCan();
  const fid = useId();
  const [file, setFile] = useState<File | null>(null);
  const entObls = (obls || []).filter((o) => o.entity_id === f.entity_id && o.latest_snapshot);
  // One build at a time, also against two activations before the button re-renders as disabled. Its outcome is said
  // plainly: built (the obligation selection cleared, so the same package is not built again by accident; entity and
  // period kept), refused (everything kept, the error shown), or unknown: no answer, 408, 429 or 5xx, when it may have been
  // built. Then the list is read again and the person warned; nothing is retried.
  const once = useRef(singleFlight()).current;
  const [built, setBuilt] = useState<{ tone: "good" | "warn"; text: string } | null>(null);
  const mayHaveBeenSaved = (e: unknown) => (e instanceof ApiError ? e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500 : e instanceof TypeError);
  const build = () => once(() => a.run(async () => {
    setBuilt(null);
    try {
      await api("/packages", { method: "POST", json: { ...f, period_from: new Date(f.period_from).toISOString(), period_to: new Date(f.period_to).toISOString(), obligation_lineage_ids: sel } });
    } catch (e) {
      if (mayHaveBeenSaved(e)) { restart(); setBuilt({ tone: "warn", text: "The package may have been built. Check the list before trying again." }); }
      throw e;
    }
    setSel([]);
    setBuilt({ tone: "good", text: "Signed package built successfully." });
    restart();
  }));
  // The last verification's report, with the file it was run on. It goes as soon as another file is chosen or a new run
  // starts, so a report is only ever shown for the file it describes, never as the answer to a later attempt.
  const [report, setReport] = useState<{ file: string; r: any } | null>(null);
  const chosen = useRef<File | null>(null);  // the file selected now: a run's answer is kept only while it still is
  const verifying = useRef(false);  // blocks a second run before `vr.busy` disables the button
  const chooseFile = (next: File | null) => { chosen.current = next; setFile(next); setReport(null); vr.setError(null); };
  const verifyUpload = () => {
    const sent = file;
    if (!sent || verifying.current) return;
    verifying.current = true;
    setReport(null);
    void vr.run(async () => {
      try {
        const fd = new FormData(); fd.append("file", sent);
        const res = await fetch(`${API}/packages/verify-upload`, { method: "POST", body: fd });
        if (!res.ok) throw await responseError(res);
        const r = await res.json();
        if (chosen.current === sent) setReport({ file: sent.name, r });
        return r;
      } finally {
        verifying.current = false;
      }
    });
  };
  return (
    <>
      <PageHeader spec="ZA-EVD-001 §12 · WF-EVD-05/06" title="Audit Package Builder"
        subtitle="Build signed audit packages and verify packages you receive."
        help="Packages are signed, self-describing zip files with snapshots, evaluations, IPE statements, evidence, ledger proofs and a manifest. Anyone can verify them offline with the open verifier." />
      <PermissionNote perms={["package"]} />
      <ErrorBox error={error} />
      <div className="grid gap-4 xl:grid-cols-3">
        <Card className="xl:col-span-2" title="Build package">
          <ErrorBox error={a.error} />
          <LiveRegion>{built && <div className="mb-3"><Notice tone={built.tone}>{built.text}</Notice></div>}</LiveRegion>
          <div className="grid gap-3 sm:grid-cols-3">
            <div><label className="label" htmlFor={`${fid}-entity`}>Legal entity (required)</label><select id={`${fid}-entity`} required className="input" value={f.entity_id} onChange={(e) => { setF({ ...f, entity_id: e.target.value }); setSel([]); }}>
              <option value="">Select…</option>{org?.entities.map((e: any) => <option key={e.entity_id} value={e.entity_id}>{e.legal_name}</option>)}</select></div>
            <div><label className="label" htmlFor={`${fid}-from`}>Period from (required)</label><input id={`${fid}-from`} type="date" required className="input" value={f.period_from} onChange={(e) => setF({ ...f, period_from: e.target.value })} /></div>
            <div><label className="label" htmlFor={`${fid}-to`}>Period to (required)</label><input id={`${fid}-to`} type="date" required className="input" value={f.period_to} onChange={(e) => setF({ ...f, period_to: e.target.value })} /></div>
          </div>
          <fieldset className="mt-3"><legend className="label">Obligations (required; each one&apos;s snapshot of the period above is included, if newer records have not overtaken it)</legend>
            {entObls.length > 0 && <p className="mb-1 text-xs text-slate-500">The status beside each obligation is its current one, for the period that contains today. The package states the period you enter above.</p>}
            {f.entity_id && !entObls.length && <p className="text-xs text-slate-500">No obligations with snapshots for this entity.</p>}
            {entObls.map((o) => (
              <label key={o.lineage_id} className="flex items-center gap-2 py-1 text-sm">
                <input type="checkbox" checked={sel.includes(o.lineage_id)} onChange={(e) => setSel(e.target.checked ? [...sel, o.lineage_id] : sel.filter((x) => x !== o.lineage_id))} />
                {o.definition.title} <AssuranceStatus current={o.current_assurance} hasSnapshot inLabel />
                <span className="text-xs text-slate-500">
                  {o.current_assurance?.snapshot_id && <><AssurancePeriod current={o.current_assurance} last={null} /> · </>}
                  last frozen {fmtDate(o.latest_snapshot.period_from)} → {fmtDate(o.latest_snapshot.period_to)} · <span title={`Recorded as ${o.latest_snapshot.perspective}`}>{codeLabel(o.latest_snapshot.perspective)}</span> · cutoff #{o.latest_snapshot.record_cutoff_seq}
                </span>
              </label>
            ))}
          </fieldset>
          <label className="mt-2 flex items-center gap-2 text-sm"><input type="checkbox" checked={f.include_payloads} onChange={(e) => setF({ ...f, include_payloads: e.target.checked })} />Include decrypted evidence payloads</label>
          <div className="mt-4"><GuardedButton className="btn-primary" disabled={!f.entity_id || !f.period_from || !f.period_to || !sel.length || a.busy} aria-busy={a.busy || undefined} blocked={why("package")} onClick={build}>{a.busy ? "Building & signing…" : "Build signed package"}</GuardedButton></div>
        </Card>
        <Card title="Independent verification" subtitle="Upload any package to check its signatures and contents. The check uses the same logic as the standalone verifier given to auditors, and needs no sign-in or organisation secret.">
          <ErrorBox error={vr.error} />
          <input type="file" accept=".zip" aria-label="Package file to verify (.zip)" className="input" disabled={vr.busy} onChange={(e) => chooseFile(e.target.files?.[0] ?? null)} />
          <button className="btn-primary mt-2" disabled={!file || vr.busy} aria-busy={vr.busy || undefined} onClick={verifyUpload}>{vr.busy ? "Verifying…" : "Verify upload"}</button>
          {vr.busy && file && <p role="status" className="mt-2 text-xs text-slate-600">Verifying <span className="mono break-all">{file.name}</span>…</p>}
          {pk && <details className="mt-3"><summary className="cursor-pointer text-xs text-navy-700">Trust anchor: {pk.signer_key_id}</summary><pre className="mono mt-1 whitespace-pre-wrap break-all text-[11px]">{pk.public_key_pem}</pre></details>}
        </Card>
      </div>
      {report && <div className="mt-4"><VerifyReport r={report.r} file={report.file} /></div>}
      <Card className="mt-4" title="Packages" footer={pagerFooter(list, "Packages")}>
        <Table head={["Package", "Entity", "Period", "Cutoff", "Manifest hash", "Status", "Created", ""]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}>
          {data?.map((p) => <PackageRow key={p.package_id} p={p} />)}
        </Table>
      </Card>
    </>
  );
}

function PackageRow({ p }: { p: any }) {
  const a = useAction();
  return (
    <>
      <tr>
        <td className="td"><Hash value={p.package_id} n={8} /></td><td className="td mono text-xs">{p.entity_id}</td>
        <td className="td text-xs">{fmtDate(p.period_from)} → {fmtDate(p.period_to)}</td><td className="td mono text-xs">#{p.record_cutoff_seq}</td>
        <td className="td"><Hash value={p.manifest_hash} /></td><td className="td"><Badge code={p.status} /></td>
        <td className="td text-xs">{fmtDate(p.created_at, true)}<div className="text-slate-500">{p.created_by}</div></td>
        <td className="td whitespace-nowrap">
          <button className="btn-ghost" onClick={() => a.run(() => download(`/packages/${p.package_id}/download`, `zoiko-assure-package-${p.package_id}.zip`))}>Download</button>
          <button className="btn-ghost" disabled={a.busy} onClick={() => a.run(() => api(`/packages/${p.package_id}/verify`, { method: "POST" }))}>Verify</button>
        </td>
      </tr>
      {(a.result?.steps || a.error) && <tr><td colSpan={8} className="px-3 pb-3"><ErrorBox error={a.error} />{a.result?.steps && <VerifyReport r={a.result} />}</td></tr>}
    </>
  );
}

/** `file`: the uploaded file the report describes (a stored package's own check, in its row, has none). */
function VerifyReport({ r, file }: { r: any; file?: string }) {
  const steps: any[] = r.steps || [];
  return (
    <Card title="Verification report" subtitle={file ? <>For <span className="mono break-all">{file}</span></> : undefined} actions={r.result ? <Badge code={r.result} /> : <span className="text-xs text-slate-500">No result returned</span>}>
      {r.warnings?.length > 0 && <Notice tone="warn">{r.warnings.join(" · ")}</Notice>}
      {r.reason_codes?.length > 0 && <p className="my-2 mono text-xs text-red-700">{r.reason_codes.join(", ")}</p>}
      {steps.length ? (
        <Table head={["Step", "Result", "Detail"]}>
          {steps.map((s, i) => <tr key={i}><td className="td text-sm">{s.step}</td><td className="td"><Badge code={s.result} /></td><td className="td break-all text-xs">{s.detail ?? ""}</td></tr>)}
        </Table>
      ) : <Json value={r} />}
    </Card>
  );
}
