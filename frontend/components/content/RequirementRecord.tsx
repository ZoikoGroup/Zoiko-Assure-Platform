"use client";

import Link from "next/link";
import { useId, useState } from "react";
import { api, useApi } from "@/lib/api";
import {
  AUTHOR, LEGAL_REVIEW, PROVISION_FIELDS, UNREVIEWED, canEncode, definitionHref, provisionEditBody, provisionHolds, provisionProblems,
  requirementHref, verifyBlockers, type ListContext, type ProvisionDraft,
} from "@/lib/contentOps";
import { fmtDate } from "@/lib/format";
import { shownText } from "@/lib/sourceRights";
import { useActorNames } from "@/lib/people";
import { A, Badge, Card, CoverageBadge, Hash, KV, LoadingSkeleton, Modal, Notice, Table, useToast } from "@/components/ui";
import { SectionRead } from "@/components/ControlRecords";
import { MissingPermission, OrganizationReadOnlyNote, RuleStatus, TextField, WriteProblem, useContentRole, useGuardedWrite } from "@/components/content/ContentShared";

/* One requirement version (GET /catalog/requirements/{id}), with its traceability (…/trace) and every version of the
   same requirement (…/history). Content staff encode provisions (PUT /catalog/provisions/{id}) and a qualified legal
   reviewer verifies the version (POST …/verify); organization users read. */

type Read = ReturnType<typeof useApi<any>>;
const linkCls = "font-medium text-navy-700 underline-offset-2 hover:text-navy-900 hover:underline";

/** `read`: the page's own read of the version (its states shown by the page); without it the record reads and shows
 *  its own loading and error states (the Regulatory Inbox drawer). */
export function RequirementRecord({ id, ctx, compact = false, read: given }: { id: string; ctx: ListContext; compact?: boolean; read?: Read }) {
  const own = useApi<any>(given ? null : `/catalog/requirements/${id}`);
  const read = given ?? own;
  const trace = useApi<any>(`/catalog/requirements/${id}/trace`);
  const role = useContentRole();
  const name = useActorNames();
  const toast = useToast();
  const [encode, setEncode] = useState<any>(null);
  const [verifying, setVerifying] = useState(false);
  const d = read.data;
  if (!given && read.error) return <SectionRead read={read} what="this requirement version">{() => null}</SectionRead>;
  if (!d || !Array.isArray(d.provisions)) return !given && read.loading ? <Card><LoadingSkeleton rows={5} /></Card> : null;
  const blockers = verifyBlockers(d);
  const refresh = () => { read.reload(); trace.reload(); };
  const inst = trace.data?.requirement?.instrument;
  return (
    <div className="space-y-4">
      {role.isOrganization && <OrganizationReadOnlyNote />}
      <Card title="Requirement version" subtitle="As recorded. A changed requirement is a new version; this one is never edited in place."
        actions={d.lifecycle === "REVIEW_REQUIRED" && role.canVerify ? <button type="button" className="btn-primary" aria-haspopup="dialog" disabled={blockers.length > 0} onClick={() => setVerifying(true)}>Verify</button> : undefined}>
        <KV cols={4} items={[
          ["Lifecycle", <Badge key="l" code={d.lifecycle} />], ["Origin", <Badge key="o" code={d.origin} />],
          ["Version", `${d.version_number} of ${d.versions_total}`], ["Reviewed by", d.reviewed_by ? name(d.reviewed_by) : <span key="r" className="text-xs text-slate-500">Not yet verified</span>],
          ["Key", <span key="k" className="mono text-xs">{d.requirement_key}</span>], ["Instrument", inst ? <span key="i"><span className="mono text-xs">{inst.identifier}</span> · {inst.jurisdiction}</span> : <span key="i" className="mono text-xs">{d.instrument_id}</span>],
          ["Locator", <span key="lc" className="mono text-xs">{d.locator}</span>], ["Valid", `${fmtDate(d.valid_from)} → ${d.valid_to ? fmtDate(d.valid_to) : "open"}`],
        ]} />
        {d.summary && <p className="mt-3 whitespace-pre-wrap break-words text-[13px] text-slate-700">{d.summary}</p>}
        {d.lifecycle === "REVIEW_REQUIRED" && role.canVerify && blockers.length > 0 && (
          <div className="mt-3"><Notice tone="warn">Not ready to verify: {blockers.join(" ")}</Notice></div>
        )}
        {d.lifecycle === "REVIEW_REQUIRED" && !role.isOrganization && !role.canVerify && <div className="mt-3"><MissingPermission perm={LEGAL_REVIEW} what="Verifying a requirement version" /></div>}
        <p className="mt-3 text-xs text-slate-500">Record #{d.record_seq}{d.content_release_id && <> · released in <span className="mono">{String(d.content_release_id).slice(0, 8)}…</span></>} · ID <span className="mono select-all break-all">{d.requirement_version_id}</span></p>
      </Card>

      <SourceCard source={d.source} trace={trace} />

      <Card title={`Provisions · ${d.provisions.length}`} subtitle="The atomic duties this version states. AI proposals are encoded by a content author before the version can be verified.">
        <Table head={["Locator", "Duty bearer", "Modality", "Action", "Regulated object", "Timing", "Origin", "State", ""]} empty={!d.provisions.length}
          emptyTitle="No provisions" emptyDescription="This version records no provisions, so it cannot be verified or linked.">
          {d.provisions.map((p: any) => (
            <tr key={p.provision_id}>
              <td className="td mono text-xs">{p.locator}</td>
              <td className="td text-xs">{p.duty_bearer === UNREVIEWED ? <Badge code={UNREVIEWED} tone="warn" label="TO REVIEW" explain={`Recorded as ${UNREVIEWED}: the duty bearer is not yet reviewed and encoded.`} /> : shownText(p.duty_bearer)}</td>
              <td className="td mono text-xs">{p.modality}</td>
              <td className="td max-w-xs text-xs">{shownText(p.action)}</td>
              <td className="td text-xs">{p.regulated_object === UNREVIEWED ? <Badge code={UNREVIEWED} tone="warn" label="TO REVIEW" explain={`Recorded as ${UNREVIEWED}: the regulated object is not yet reviewed and encoded.`} /> : shownText(p.regulated_object)}</td>
              <td className="td text-xs">{p.timing ?? "—"}</td>
              <td className="td"><Badge code={p.semantic_origin} /></td>
              <td className="td"><Badge code={p.lifecycle} /></td>
              <td className="td">{role.canAuthor && canEncode(p, d) && <button type="button" className="btn-ghost" aria-haspopup="dialog" aria-label={`Encode provision ${p.locator}`} onClick={() => setEncode(p)}>Encode</button>}</td>
            </tr>
          ))}
        </Table>
        {!role.isOrganization && !role.canAuthor && d.provisions.some((p: any) => canEncode(p, d)) && <div className="mt-2"><MissingPermission perm={AUTHOR} what="Encoding a provision" /></div>}
      </Card>

      <Card title="Linked obligation definitions" subtitle="Definitions that link provisions of this version, with the rule each one is released under.">
        <SectionRead read={trace} what="this requirement's traceability">
          {() => <Downstream trace={trace.data} total={d.provisions.length} ctx={ctx} />}
        </SectionRead>
      </Card>

      {!compact && <History id={id} ctx={ctx} name={name} />}

      {encode && <EncodeDialog provision={encode} requirementId={id} onClose={() => setEncode(null)}
        onDone={(confirmed) => { setEncode(null); refresh(); toast(confirmed ? "No answer arrived, but the encoding is recorded." : "Provision encoded.", "good"); }} onFailed={refresh} />}
      {verifying && <VerifyDialog rv={d} onClose={() => setVerifying(false)}
        onDone={(confirmed) => { setVerifying(false); refresh(); toast(confirmed ? "No answer arrived, but the version is verified." : "Requirement version verified.", "good"); }} onFailed={refresh} />}
    </div>
  );
}

function SourceCard({ source, trace }: { source: any; trace: Read }) {
  const ref = trace.data?.source;
  const newer: any[] = Array.isArray(trace.data?.newer_source_snapshots) ? trace.data.newer_source_snapshots : [];
  if (!source) return <Card title="Source snapshot"><Notice tone="warn">The source snapshot this version names was not returned.</Notice></Card>;
  return (
    <Card title="Source snapshot" subtitle="The exact snapshot this version rests on.">
      <KV cols={4} items={[
        ["Title", source.title], ["Authority", source.authority], ["Jurisdiction", <span key="j" className="mono text-xs">{source.jurisdiction}</span>],
        ["Lifecycle", <Badge key="l" code={source.lifecycle} />], ["Locator", <span key="lc" className="break-all text-xs">{source.locator}</span>],
        ["Fingerprint", <span key="f"><Hash value={source.fingerprint} n={10} />{ref && (ref.fingerprint_intact ? <span className="ml-1 text-[11px] text-slate-500">intact</span> : <Badge tone="bad" label="TEXT CHANGED" title="The stored fingerprint no longer matches the stored text" />)}</span>],
        ["Rights", <span key="r" className="mono text-xs">{source.rights_class}</span>], ["Effective", source.effective_date ? fmtDate(source.effective_date) : "—"],
      ]} />
      {source.display_note && <div className="mt-3"><Notice tone="warn">{source.display_note}</Notice></div>}
      {newer.length > 0 && <div className="mt-3"><Notice tone="warn">A newer snapshot of this source exists ({newer.map((s) => fmtDate(s.publication_date ?? s.effective_date) ).join(", ")}); this version still rests on the one above.</Notice></div>}
    </Card>
  );
}

function Downstream({ trace, total, ctx }: { trace: any; total: number; ctx: ListContext }) {
  const defs: any[] = Array.isArray(trace?.obligation_definitions) ? trace.obligation_definitions : [];
  const issues: any[] = Array.isArray(trace?.issues) ? trace.issues : [];
  const linked = new Set(defs.flatMap((d) => d.provision_ids ?? []));
  return (
    <>
      <p className="mb-2 text-[13px] text-slate-700">{total === 0 ? "This version has no provisions." : `${linked.size} of ${total} provision${total === 1 ? "" : "s"} linked to an obligation definition.`}</p>
      {defs.length === 0 ? <p className="text-[13px] text-slate-600">No obligation definition links this version&apos;s provisions.</p> : (
        <Table head={["Definition", "Coverage", "Provisions linked", "Current rule"]}>
          {defs.map((o) => (
            <tr key={o.obligation_definition_id}>
              <td className="td"><Link href={definitionHref(o.obligation_definition_id, ctx)} className={linkCls}>{o.title}</Link><div className="mono text-[11px] text-slate-500">{o.key}</div></td>
              <td className="td"><CoverageBadge mode={o.coverage_mode} /></td>
              <td className="td text-xs">{(o.provision_ids ?? []).length}</td>
              <td className="td text-xs">{o.current_rule_version
                ? <span>v{o.current_rule_version.version} · <RuleStatus code={o.current_rule_version.effective_status} /> <span className="text-[11px] text-slate-500">{o.current_rule_version.binding_basis === "RELEASE_BOUND" ? "release-bound" : "derived from the definition"}{o.current_rule_version.links_match_release === false && " · links differ from the release"}</span></span>
                : <span className="text-slate-500">No published rule</span>}</td>
            </tr>
          ))}
        </Table>
      )}
      {issues.length > 0 && (
        <div className="mt-3">
          <h3 className="mb-1 text-[13px] font-semibold text-slate-900">Link check findings</h3>
          {/* Each finding's own severity (ERROR or WARNING), in the colour of FAIL or WARN: the tooltip names the severity. */}
          <ul className="space-y-1 text-xs">{issues.map((i, k) => <li key={k}><Badge code={i.severity} tone={i.severity === "ERROR" ? "bad" : "warn"} label={i.severity} title={`Link check severity: ${i.severity}`} /> <span className="mono">{i.code}</span> — {i.message}</li>)}</ul>
        </div>
      )}
    </>
  );
}

function History({ id, ctx, name }: { id: string; ctx: ListContext; name: (id?: string | null) => string }) {
  const history = useApi<any>(`/catalog/requirements/${id}/history`);
  return (
    <Card title="Version history" subtitle="Every version of this requirement, oldest first, each on its own source snapshot.">
      <SectionRead read={history} what="this requirement's version history">
        {() => {
          const versions: any[] = Array.isArray(history.data?.versions) ? history.data.versions : [];
          const events: any[] | null = Array.isArray(history.data?.events) ? history.data.events : null;
          return (
            <>
              <Table head={["Version", "Lifecycle", "Valid", "Source snapshot", "Provisions"]} empty={!versions.length}>
                {versions.map((v) => (
                  <tr key={v.requirement_version_id}>
                    <td className="td whitespace-nowrap">{v.requirement_version_id === id ? <span className="font-semibold">v{v.version_number} (this version)</span>
                      : <Link href={requirementHref(v.requirement_version_id, ctx)} className={linkCls}>v{v.version_number}</Link>}</td>
                    <td className="td"><Badge code={v.lifecycle} /></td>
                    <td className="td whitespace-nowrap text-xs">{fmtDate(v.valid_from)} → {v.valid_to ? fmtDate(v.valid_to) : "open"}</td>
                    <td className="td text-xs">{v.source ? <><Hash value={v.source.fingerprint} n={8} /> <Badge code={v.source.lifecycle} /></> : <span className="text-slate-500">not found</span>}</td>
                    <td className="td text-xs">{Array.isArray(v.provisions) ? v.provisions.length : "—"}</td>
                  </tr>
                ))}
              </Table>
              {events === null ? <p className="mt-2 text-xs text-slate-500">Lifecycle and edit records of catalog content are kept for Zoiko content operations; they are not shown to organizations.</p> : (
                <div className="mt-3">
                  <h3 className="mb-1 text-[13px] font-semibold text-slate-900">Recorded changes <span className="font-normal text-slate-500">(oldest first)</span></h3>
                  {events.length === 0 ? <p className="text-xs text-slate-600">No change is recorded for these versions.</p> : (
                    <ol className="divide-y divide-slate-100 rounded-md border border-slate-200">
                      {events.map((e, k) => (
                        <li key={k} className="px-3 py-2 text-xs">
                          <div className="flex flex-wrap items-center gap-1.5"><span className="mono font-medium">{e.action}</span>{e.prior_state && <><Badge code={e.prior_state} /><span aria-hidden>→</span><span className="sr-only">to</span></>}{e.new_state && <Badge code={e.new_state} />}
                            <span className="text-slate-500">{e.object_type}</span></div>
                          <p className="mt-0.5 text-[11px] text-slate-500">{e.actor_id ? name(e.actor_id) : "System"} · {fmtDate(e.recorded_at, true)} · record #{e.record_seq}</p>
                          {e.reason && <p className="mt-0.5 whitespace-pre-wrap break-words text-[11px] text-slate-600">{e.reason}</p>}
                        </li>
                      ))}
                    </ol>
                  )}
                </div>
              )}
            </>
          );
        }}
      </SectionRead>
    </Card>
  );
}

const FIELD_LABEL: Record<string, string> = {
  duty_bearer: "Duty bearer", modality: "Modality", action: "Action", regulated_object: "Regulated object", timing: "Timing",
  normalized_meaning: "Normalized meaning", evidence_expectation: "Evidence expectation",
};

/** PUT /catalog/provisions/{id}: a content author's structured encoding of one provision, with an optional reason. */
function EncodeDialog({ provision, requirementId, onClose, onDone, onFailed }: {
  provision: any; requirementId: string; onClose: () => void; onDone: (confirmed: boolean) => void; onFailed: () => void;
}) {
  const fid = useId();
  const [f, setF] = useState<ProvisionDraft & { reason: string }>(() => ({
    ...Object.fromEntries(PROVISION_FIELDS.map((k) => [k, provision[k] ?? ""])) as unknown as ProvisionDraft, reason: "",
  }));
  const [tried, setTried] = useState(false);
  const w = useGuardedWrite();
  const problems = provisionProblems(f, false);
  const show = (k: string) => (tried ? problems[k] : undefined);
  const submit = async () => {
    if (Object.keys(problems).length) { setTried(true); return; }
    const body = provisionEditBody(f);
    const r = await w.run(() => api(`/catalog/provisions/${provision.provision_id}`, { method: "PUT", json: body }), async () => {
      const rv = await api<any>(`/catalog/requirements/${requirementId}`, { fresh: true });
      const p = (rv.provisions ?? []).find((x: any) => x.provision_id === provision.provision_id);
      return !!p && provisionHolds(p, body);
    });
    if (r.kind === "done") onDone(r.confirmed);
    else if (r.kind !== "dropped") onFailed();
  };
  return (
    <Modal open onClose={() => { if (!w.busyRef.current) onClose(); }} title={`Encode provision ${provision.locator}`} size="lg">
      <form noValidate onSubmit={(e) => { e.preventDefault(); void submit(); }}>
        <p className="mb-3 text-[12px] text-slate-600">The structured meaning a content author records for this provision. Each edit is recorded with the values it replaces.</p>
        <WriteProblem outcome={w.outcome} what="the encoding" />
        <div className="grid gap-3 sm:grid-cols-2">
          {(["duty_bearer", "modality", "action", "regulated_object", "timing"] as const).map((k) => (
            <TextField key={k} id={`${fid}-${k}`} label={FIELD_LABEL[k]} required={k !== "timing"} value={f[k]} onChange={(v) => setF({ ...f, [k]: v })} error={show(k)} />
          ))}
          <div className="sm:col-span-2"><TextField id={`${fid}-meaning`} label={FIELD_LABEL.normalized_meaning} required textarea value={f.normalized_meaning} onChange={(v) => setF({ ...f, normalized_meaning: v })} error={show("normalized_meaning")} /></div>
          <div className="sm:col-span-2"><TextField id={`${fid}-evidence`} label={FIELD_LABEL.evidence_expectation} textarea rows={2} value={f.evidence_expectation} onChange={(v) => setF({ ...f, evidence_expectation: v })} error={show("evidence_expectation")} /></div>
          <div className="sm:col-span-2"><TextField id={`${fid}-reason`} label="Reason for the edit" textarea rows={2} value={f.reason} onChange={(v) => setF({ ...f, reason: v })} error={show("reason")} hint="Optional. Recorded with the edit." /></div>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" className="btn-ghost" disabled={w.busy} onClick={onClose}>Cancel</button>
          <button type="submit" className="btn-primary" disabled={w.busy} aria-busy={w.busy}>{w.busy ? "Saving…" : "Save encoding"}</button>
        </div>
      </form>
    </Modal>
  );
}

/** POST /catalog/requirements/{id}/verify: a qualified legal reviewer moves the version and its provisions to VERIFIED. */
function VerifyDialog({ rv, onClose, onDone, onFailed }: { rv: any; onClose: () => void; onDone: (confirmed: boolean) => void; onFailed: () => void }) {
  const w = useGuardedWrite();
  const submit = async () => {
    const r = await w.run(() => api(`/catalog/requirements/${rv.requirement_version_id}/verify`, { method: "POST" }), async () => {
      const now = await api<any>(`/catalog/requirements/${rv.requirement_version_id}`, { fresh: true });
      return now.lifecycle === "VERIFIED";
    });
    if (r.kind === "done") onDone(r.confirmed);
    else if (r.kind !== "dropped") onFailed();
  };
  return (
    <Modal open onClose={() => { if (!w.busyRef.current) onClose(); }} title="Verify requirement version">
      <p className="text-[13px] text-slate-700"><span className="mono text-xs">{rv.requirement_key}</span> v{rv.version_number}: {rv.title}</p>
      <p className="mt-2 text-[13px] text-slate-700">The version and its {rv.provisions.length} provision{rv.provisions.length === 1 ? "" : "s"} move from REVIEW_REQUIRED to VERIFIED, recorded under your identity as the qualified legal reviewer. Verified content is immutable; a change after this is a new version. It becomes binding for organizations only through a signed content release.</p>
      <div className="mt-3"><WriteProblem outcome={w.outcome} what="the verification" /></div>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={w.busy} onClick={onClose}>Cancel</button>
        <button type="button" className="btn-primary" disabled={w.busy} aria-busy={w.busy} onClick={() => void submit()}>{w.busy ? "Verifying…" : "Verify version"}</button>
      </div>
    </Modal>
  );
}

/** For drawers that show a requirement briefly: the record and a way to its own page. */
export function RequirementSummaryLink({ id, ctx }: { id: string; ctx: ListContext }) {
  return <p className="text-xs"><A href={requirementHref(id, ctx)}>Open the requirement page →</A></p>;
}
