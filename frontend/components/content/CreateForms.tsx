"use client";

import { useId, useState } from "react";
import { api, useApi } from "@/lib/api";
import {
  COVERAGE_MODES, DERIVABLE_SOURCE, SCHEDULE_KINDS, SUBJECT_TYPES, createdVersion, definitionBody, definitionProblems, requirementBody,
  requirementProblems, type DefinitionDraft, type ProvisionDraft, type RequirementDraft,
} from "@/lib/contentOps";
import { Drawer, Notice } from "@/components/ui";
import { SectionRead } from "@/components/ControlRecords";
import { SelectField, TextField, WriteProblem, useGuardedWrite } from "@/components/content/ContentShared";
import { LinkPicker, type PickedLink } from "@/components/content/LinkPicker";

/* Content staff's create forms (content_author, Zoiko platform only): a requirement version with its provisions
   (POST /catalog/requirements) and an obligation definition with its provision links (POST
   /catalog/obligation-definitions). Each body carries exactly the route's fields; the limits are checked before sending
   and the backend checks everything again. Neither route takes an Idempotency-Key: after a lost answer the catalog is
   read again and the outcome is decided from what is recorded (lib/contentOps.ts). */

const emptyProvision = (): ProvisionDraft => ({ locator: "", duty_bearer: "", modality: "", action: "", regulated_object: "", timing: "", normalized_meaning: "", evidence_expectation: "" });
const PROVISION_LABEL: Record<keyof ProvisionDraft, string> = {
  locator: "Locator", duty_bearer: "Duty bearer", modality: "Modality", action: "Action", regulated_object: "Regulated object",
  timing: "Timing", normalized_meaning: "Normalized meaning", evidence_expectation: "Evidence expectation",
};

export function CreateRequirement({ onClose, onCreated }: { onClose: () => void; onCreated: (id: string | null, confirmed: boolean) => void }) {
  const fid = useId();
  const sources = useApi<any[]>("/catalog/sources");
  const instruments = useApi<any[]>("/catalog/instruments");
  const [f, setF] = useState<RequirementDraft>({ source_id: "", instrument_identifier: "", requirement_key: "", title: "", locator: "", summary: "", valid_from: "", valid_to: "", provisions: [emptyProvision()] });
  const [tried, setTried] = useState(false);
  const w = useGuardedWrite();
  const problems = requirementProblems(f);
  const show = (k: string) => (tried ? problems[k] : undefined);
  const setP = (i: number, k: keyof ProvisionDraft, v: string) => setF({ ...f, provisions: f.provisions.map((p, j) => (j === i ? { ...p, [k]: v } : p)) });
  const derivable = (sources.data ?? []).filter((s) => (DERIVABLE_SOURCE as readonly string[]).includes(s.lifecycle));
  const submit = async () => {
    if (Object.keys(problems).length) { setTried(true); return; }
    const body = requirementBody(f);
    let found: string | null = null;
    const r = await w.run(() => api<any>("/catalog/requirements", { method: "POST", json: body }), async () => {
      const page = await api<any>(`/catalog/requirements?${new URLSearchParams({ requirement_key: body.requirement_key, source_id: body.source_id, limit: "200" })}`, { fresh: true });
      const v = createdVersion<any>(Array.isArray(page.items) ? page.items : [], body);
      found = v?.requirement_version_id ?? null;
      return !!v;
    });
    if (r.kind === "done") onCreated(r.confirmed ? found : (r.value as any)?.requirement_version_id ?? null, r.confirmed);
  };
  return (
    <Drawer open onClose={() => { if (!w.busyRef.current) onClose(); }} title="New requirement version" width="max-w-3xl">
      <form noValidate onSubmit={(e) => { e.preventDefault(); void submit(); }} className="space-y-4">
        <p className="text-[13px] text-slate-600">A Zoiko-encoded requirement version with its atomic provisions. It is created as REVIEW_REQUIRED and binds no one until a qualified legal reviewer verifies it and it is published in a signed release. A new version of an existing requirement uses the same key under the same instrument.</p>
        <WriteProblem outcome={w.outcome} what="the requirement version" />
        <SectionRead read={sources} what="the regulatory sources">{() => (
          <SectionRead read={instruments} what="the instruments">{() => (
            <div className="grid gap-3 sm:grid-cols-2">
              <SelectField id={`${fid}-src`} label="Source snapshot" required value={f.source_id} onChange={(v) => setF({ ...f, source_id: v })} error={show("source_id")}
                options={derivable.map((s) => ({ value: s.source_id, label: `${s.authority} · ${s.title} (${s.lifecycle})`.slice(0, 120) }))} />
              <SelectField id={`${fid}-inst`} label="Instrument" required value={f.instrument_identifier} onChange={(v) => setF({ ...f, instrument_identifier: v })} error={show("instrument_identifier")}
                options={(instruments.data ?? []).map((i) => ({ value: i.identifier, label: `${i.identifier} · ${i.title}`.slice(0, 120) }))} />
              {derivable.length === 0 && <div className="sm:col-span-2"><Notice tone="warn">No source snapshot can ground new content: a source must be classified, and not withdrawn or superseded.</Notice></div>}
              <TextField id={`${fid}-key`} label="Requirement key" required value={f.requirement_key} onChange={(v) => setF({ ...f, requirement_key: v })} error={show("requirement_key")} maxLength={120} />
              <TextField id={`${fid}-loc`} label="Locator within the source" required value={f.locator} onChange={(v) => setF({ ...f, locator: v })} error={show("locator")} maxLength={200} />
              <div className="sm:col-span-2"><TextField id={`${fid}-title`} label="Title" required value={f.title} onChange={(v) => setF({ ...f, title: v })} error={show("title")} maxLength={300} /></div>
              <div className="sm:col-span-2"><TextField id={`${fid}-sum`} label="Summary" textarea rows={2} value={f.summary} onChange={(v) => setF({ ...f, summary: v })} error={show("summary")} /></div>
              <TextField id={`${fid}-from`} label="Applies from" type="date" required value={f.valid_from} onChange={(v) => setF({ ...f, valid_from: v })} error={show("valid_from")} />
              <TextField id={`${fid}-to`} label="Applies until" type="date" value={f.valid_to} onChange={(v) => setF({ ...f, valid_to: v })} error={show("valid_to")} hint="Optional. The day after the last day it applies." />
            </div>
          )}</SectionRead>
        )}</SectionRead>
        <fieldset className="space-y-3">
          <legend className="text-[13px] font-semibold text-slate-900">Provisions ({f.provisions.length})</legend>
          {show("provisions") && <p className="text-[12px] text-red-700">{problems.provisions}</p>}
          {f.provisions.map((p, i) => (
            <div key={i} className="rounded-md border border-slate-200 p-3">
              <div className="mb-2 flex items-center justify-between"><span className="text-[12px] font-medium text-slate-700">Provision {i + 1}</span>
                {f.provisions.length > 1 && <button type="button" className="btn-ghost" aria-label={`Remove provision ${i + 1}`} onClick={() => setF({ ...f, provisions: f.provisions.filter((_, j) => j !== i) })}>Remove</button>}</div>
              <div className="grid gap-3 sm:grid-cols-2">
                {(["locator", "duty_bearer", "modality", "action", "regulated_object", "timing"] as const).map((k) => (
                  <TextField key={k} id={`${fid}-p${i}-${k}`} label={PROVISION_LABEL[k]} required={k !== "timing"} value={p[k] ?? ""} onChange={(v) => setP(i, k, v)} error={show(`provisions.${i}.${k}`)} />
                ))}
                <div className="sm:col-span-2"><TextField id={`${fid}-p${i}-meaning`} label={PROVISION_LABEL.normalized_meaning} required textarea rows={2} value={p.normalized_meaning} onChange={(v) => setP(i, "normalized_meaning", v)} error={show(`provisions.${i}.normalized_meaning`)} /></div>
                <div className="sm:col-span-2"><TextField id={`${fid}-p${i}-ev`} label={PROVISION_LABEL.evidence_expectation} textarea rows={2} value={p.evidence_expectation} onChange={(v) => setP(i, "evidence_expectation", v)} error={show(`provisions.${i}.evidence_expectation`)} /></div>
              </div>
            </div>
          ))}
          {f.provisions.length < 50 && <button type="button" className="btn-ghost" onClick={() => setF({ ...f, provisions: [...f.provisions, emptyProvision()] })}>Add provision</button>}
        </fieldset>
        {tried && Object.keys(problems).length > 0 && <p role="alert" className="text-[12px] text-red-700">Check the highlighted fields ({Object.keys(problems).length}).</p>}
        <div className="flex justify-end gap-2 border-t border-slate-200 pt-3">
          <button type="button" className="btn-ghost" disabled={w.busy} onClick={onClose}>Cancel</button>
          <button type="submit" className="btn-primary" disabled={w.busy || !sources.data || !instruments.data} aria-busy={w.busy}>{w.busy ? "Creating…" : "Create requirement version"}</button>
        </div>
      </form>
    </Drawer>
  );
}

export function CreateDefinition({ onClose, onCreated }: { onClose: () => void; onCreated: (id: string | null, confirmed: boolean) => void }) {
  const fid = useId();
  const instruments = useApi<any[]>("/catalog/instruments");
  const [f, setF] = useState<DefinitionDraft>({ key: "", title: "", instrument_identifier: "", subject_type: "", coverage_mode: "ENCODED", schedule_kind: "CONTINUOUS", recurrence_days: "", material: true, template: "", links: [], reason: "" });
  const [labels, setLabels] = useState<Record<string, string>>({});
  const [tried, setTried] = useState(false);
  const w = useGuardedWrite();
  const problems = definitionProblems(f);
  const show = (k: string) => (tried ? problems[k] : undefined);
  const pick = (l: PickedLink) => { setF({ ...f, links: [...f.links, { requirement_version_id: l.requirement_version_id, provision_id: l.provision_id }] }); setLabels({ ...labels, [l.provision_id]: `${l.requirementLabel} · ${l.provisionLabel}` }); };
  const submit = async () => {
    if (Object.keys(problems).length) { setTried(true); return; }
    const body = definitionBody(f);
    let found: string | null = null;
    const r = await w.run(() => api<any>("/catalog/obligation-definitions", { method: "POST", json: body }), async () => {
      const all = await api<any[]>("/catalog/obligation-definitions", { fresh: true });
      const d = (Array.isArray(all) ? all : []).find((x) => x.key === body.key);
      found = d?.obligation_definition_id ?? null;
      return !!d;
    });
    if (r.kind === "done") onCreated(r.confirmed ? found : (r.value as any)?.obligation_definition_id ?? null, r.confirmed);
  };
  return (
    <Drawer open onClose={() => { if (!w.busyRef.current) onClose(); }} title="New obligation definition" width="max-w-3xl">
      <form noValidate onSubmit={(e) => { e.preventDefault(); void submit(); }} className="space-y-4">
        <p className="text-[13px] text-slate-600">A Zoiko-authored obligation definition derived from one or more provisions of one instrument. It stays unreleased, and non-binding, until a rule for it is published in a signed release; until then its links can change.</p>
        <WriteProblem outcome={w.outcome} what="the obligation definition" />
        <SectionRead read={instruments} what="the instruments">{() => (
          <div className="grid gap-3 sm:grid-cols-2">
            <TextField id={`${fid}-key`} label="Definition key" required value={f.key} onChange={(v) => setF({ ...f, key: v })} error={show("key")} maxLength={120} hint="Unique across the catalog." />
            <SelectField id={`${fid}-inst`} label="Instrument" required value={f.instrument_identifier} onChange={(v) => { setF({ ...f, instrument_identifier: v, links: [] }); setLabels({}); }} error={show("instrument_identifier")}
              options={(instruments.data ?? []).map((i) => ({ value: i.identifier, label: `${i.identifier} · ${i.title}`.slice(0, 120) }))} />
            <div className="sm:col-span-2"><TextField id={`${fid}-title`} label="Title" required value={f.title} onChange={(v) => setF({ ...f, title: v })} error={show("title")} maxLength={300} /></div>
            <SelectField id={`${fid}-subject`} label="Subject type" required value={f.subject_type} onChange={(v) => setF({ ...f, subject_type: v })} error={show("subject_type")} options={SUBJECT_TYPES.map((s) => ({ value: s, label: s }))} />
            <SelectField id={`${fid}-cov`} label="Coverage mode" required value={f.coverage_mode} onChange={(v) => setF({ ...f, coverage_mode: v })} error={show("coverage_mode")} options={COVERAGE_MODES.map((s) => ({ value: s, label: s }))} placeholder={null} />
            <SelectField id={`${fid}-sched`} label="Schedule" required value={f.schedule_kind} onChange={(v) => setF({ ...f, schedule_kind: v })} error={show("schedule_kind")} options={SCHEDULE_KINDS.map((s) => ({ value: s, label: s }))} placeholder={null} />
            {f.schedule_kind === "RECURRING" && <TextField id={`${fid}-every`} label="Recurs every (days)" required type="number" value={f.recurrence_days} onChange={(v) => setF({ ...f, recurrence_days: v })} error={show("recurrence_days")} />}
            <label className="flex items-center gap-2 text-[13px] sm:col-span-2"><input type="checkbox" checked={f.material} onChange={(e) => setF({ ...f, material: e.target.checked })} /> Material obligation</label>
          </div>
        )}</SectionRead>
        <fieldset>
          <legend className="text-[13px] font-semibold text-slate-900">Provision links ({f.links.length})</legend>
          {show("links") && <p className="mt-1 text-[12px] text-red-700" role="alert">{problems.links}</p>}
          {f.links.length > 0 && (
            <ul className="my-2 space-y-1">
              {f.links.map((l) => (
                <li key={l.provision_id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-slate-200 px-2 py-1 text-xs">
                  <span className="min-w-0 break-words">{labels[l.provision_id] ?? l.provision_id}</span>
                  <button type="button" className="btn-ghost" aria-label={`Remove link ${labels[l.provision_id] ?? l.provision_id}`} onClick={() => setF({ ...f, links: f.links.filter((x) => x.provision_id !== l.provision_id) })}>Remove</button>
                </li>
              ))}
            </ul>
          )}
          <div className="mt-2"><LinkPicker instrument={f.instrument_identifier} exclude={f.links.map((l) => l.provision_id)} onPick={pick} /></div>
        </fieldset>
        <TextField id={`${fid}-template`} label="Satisfaction template (JSON)" textarea rows={4} value={f.template} onChange={(v) => setF({ ...f, template: v })} error={show("template")}
          hint="Optional. An expression over control roles (CONTROL, ALL, ANY, K_OF_N, OCCURRENCES, OPTIONAL_EVIDENCE); the backend validates it." />
        <TextField id={`${fid}-reason`} label="Reason" value={f.reason} onChange={(v) => setF({ ...f, reason: v })} error={show("reason")} hint="Optional. Recorded with the definition." />
        {tried && Object.keys(problems).length > 0 && <p role="alert" className="text-[12px] text-red-700">Check the highlighted fields ({Object.keys(problems).length}).</p>}
        <div className="flex justify-end gap-2 border-t border-slate-200 pt-3">
          <button type="button" className="btn-ghost" disabled={w.busy} onClick={onClose}>Cancel</button>
          <button type="submit" className="btn-primary" disabled={w.busy || !instruments.data} aria-busy={w.busy}>{w.busy ? "Creating…" : "Create obligation definition"}</button>
        </div>
      </form>
    </Drawer>
  );
}
