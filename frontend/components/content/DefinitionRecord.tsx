"use client";

import Link from "next/link";
import { useId, useState } from "react";
import { api, useApi } from "@/lib/api";
import { AUTHOR, linked, linkReasonProblems, linksEditable, requirementHref, unlinkProblems, type ListContext } from "@/lib/contentOps";
import { shownText } from "@/lib/sourceRights";
import { fmtDate } from "@/lib/format";
import { Badge, Card, CoverageBadge, Hash, KV, Modal, Notice, Table, useToast } from "@/components/ui";
import { SectionRead } from "@/components/ControlRecords";
import { MissingPermission, OrganizationReadOnlyNote, RuleStatus, TextField, WriteProblem, useContentRole, useGuardedWrite } from "@/components/content/ContentShared";
import { LinkPicker, type PickedLink } from "@/components/content/LinkPicker";

/* One obligation definition (GET /catalog/obligation-definitions/{id}): its explicit provision links, each resolved to
   its requirement version and source snapshot, its control roles and rule, and its reverse trace (…/trace). Content
   staff add and remove links while no rule of it is published (POST …/links, …/links/{provision_id}/remove). */

type Read = ReturnType<typeof useApi<any>>;
const linkCls = "font-medium text-navy-700 underline-offset-2 hover:text-navy-900 hover:underline";

export function DefinitionRecord({ id, read, ctx }: { id: string; read: Read; ctx: ListContext }) {
  const trace = useApi<any>(`/catalog/obligation-definitions/${id}/trace`);
  const role = useContentRole();
  const toast = useToast();
  const [removing, setRemoving] = useState<any>(null);
  const d = read.data;
  if (!d || !Array.isArray(d.links)) return null;
  const editable = linksEditable(d);
  const refresh = () => { read.reload(); trace.reload(); };
  const done = (msg: string) => { refresh(); toast(msg, "good"); };
  return (
    <div className="space-y-4">
      {role.isOrganization && <OrganizationReadOnlyNote />}
      <Card title="Obligation definition" subtitle="Reusable obligation semantics derived from the provisions linked below. It binds organisations only through a published rule in a signed release.">
        <KV cols={4} items={[
          ["Key", <span key="k" className="mono text-xs">{d.key}</span>], ["Instrument", <span key="i" className="mono text-xs">{d.instrument?.identifier ?? d.instrument_id}</span>],
          ["Subject type", <span key="s" className="mono text-xs">{d.subject_type}</span>], ["Coverage mode", <CoverageBadge key="c" mode={d.coverage_mode} showMeaning />],
          ["Schedule", <span key="sc" className="mono text-xs">{d.schedule_kind}{d.recurrence_days ? ` · every ${d.recurrence_days} days` : ""}</span>], ["Material", d.material ? "Yes" : "No"],
          ["Released", d.released ? <Badge key="r" tone="good" label="RELEASED" explain="A rule version of this definition is published, so it is part of a signed content release." />
            : <Badge key="r" tone="review" label="NOT RELEASED" explain="No rule version of this definition is published yet, so it is not part of a signed content release." />],
          ["Current rule", d.current_rule_version ? <span key="cr" className="text-xs">v{d.current_rule_version.version} · <RuleStatus code={d.current_rule_version.effective_status} /></span> : <span key="cr" className="text-xs text-slate-500">No published rule</span>],
        ]} />
        {d.effective_rule_version && <p className="mt-2 text-xs text-slate-600">In force on {fmtDate(d.effective_rule_version.effective_on)}: rule v{d.effective_rule_version.version}, valid {fmtDate(d.effective_rule_version.valid_from)} → {d.effective_rule_version.valid_to ? fmtDate(d.effective_rule_version.valid_to) : "open"}.</p>}
        <p className="mt-2 text-xs text-slate-500">ID <span className="mono select-all break-all">{d.obligation_definition_id}</span></p>
      </Card>

      <Card title={`Linked provisions · ${d.links.length}`} subtitle="Each link names one provision of one requirement version; together they are what this definition derives from.">
        {d.released && <div className="mb-3"><Notice>This definition is part of a signed release, so its links are released content and cannot change in place. Definition versioning is not available yet.</Notice></div>}
        <Table head={["Provision", "Requirement version", "Source snapshot", "State", ""]} empty={!d.links.length}>
          {d.links.map((l: any) => (
            <tr key={l.provision_id}>
              <td className="td">{l.missing ? <span className="text-xs text-amber-800">Provision {l.provision_id} not found</span>
                : <><div className="mono text-xs">{l.provision.locator}</div><div className="text-xs text-slate-700">{shownText(l.provision.duty_bearer)} {l.provision.modality} {shownText(l.provision.action)}</div></>}</td>
              <td className="td">{l.requirement_version ? <><Link href={requirementHref(l.requirement_version.requirement_version_id, ctx)} className={linkCls}>{l.requirement_version.title}</Link>
                <div className="mono text-[11px] text-slate-500">{l.requirement_version.requirement_key} v{l.requirement_version.version_number}</div></> : "—"}</td>
              <td className="td text-xs">{l.source ? <Hash value={l.source.fingerprint} n={8} /> : "—"}</td>
              <td className="td">{l.provision && <Badge code={l.provision.lifecycle} />}</td>
              <td className="td">{role.canAuthor && editable && d.links.length > 1 && (
                <button type="button" className="btn-ghost" aria-haspopup="dialog" aria-label={`Remove the link to provision ${l.provision?.locator ?? l.provision_id}`} onClick={() => setRemoving(l)}>Remove</button>
              )}</td>
            </tr>
          ))}
        </Table>
        {role.canAuthor && editable && d.links.length === 1 && <p className="mt-2 text-xs text-slate-600">The last link cannot be removed: a definition derives from one or more provisions.</p>}
        {role.canAuthor && editable && <AddLink definition={d} onDone={(confirmed) => done(confirmed ? "No answer arrived, but the link is recorded." : "Provision linked.")} onFailed={refresh} />}
        {!role.isOrganization && !role.canAuthor && editable && <div className="mt-2"><MissingPermission perm={AUTHOR} what="Adding or removing a link" /></div>}
      </Card>

      <Card title="Traceability" subtitle="Back from this definition to the requirement versions and source snapshots it derives from.">
        <SectionRead read={trace} what="this definition's traceability">
          {() => <Trace trace={trace.data} ctx={ctx} />}
        </SectionRead>
      </Card>

      <Card title="Control roles" subtitle="The controls its default satisfaction template maps this obligation to.">
        {Array.isArray(d.control_roles) && d.control_roles.length ? (
          <Table head={["Control", "Binding", "Known"]}>
            {d.control_roles.map((c: any, k: number) => (
              <tr key={`${c.path}-${k}`}><td className="td"><div className="mono text-xs">{c.control_key}</div>{c.title && <div className="text-[11px] text-slate-500">{c.title}</div>}</td>
                <td className="td mono text-xs">{c.binding}</td><td className="td">{c.known ? "Yes" : <Badge tone="warn" label="NOT IN CATALOGUE" explain="No control definition with this key is in the control catalogue." />}</td></tr>
            ))}
          </Table>
        ) : <p className="text-[13px] text-slate-600">No satisfaction template is recorded, so no control role is mapped.</p>}
      </Card>

      {removing && <RemoveLinkDialog definition={d} link={removing} onClose={() => setRemoving(null)}
        onDone={(confirmed) => { setRemoving(null); done(confirmed ? "No answer arrived, but the link is removed." : "Link removed."); }} onFailed={refresh} />}
    </div>
  );
}

function Trace({ trace, ctx }: { trace: any; ctx: ListContext }) {
  const reqs: any[] = Array.isArray(trace?.requirements) ? trace.requirements : [];
  const missing: string[] = Array.isArray(trace?.missing_provision_ids) ? trace.missing_provision_ids : [];
  return (
    <>
      {missing.length > 0 && <div className="mb-3"><Notice tone="warn">{missing.length} linked provision{missing.length === 1 ? " is" : "s are"} not in the catalog: {missing.join(", ")}.</Notice></div>}
      {reqs.length === 0 ? <p className="text-[13px] text-slate-600">No requirement version could be traced from its links.</p> : (
        <Table head={["Requirement version", "Lifecycle", "Source snapshot", "Provisions linked"]}>
          {reqs.map((r, k) => (
            <tr key={r.requirement?.requirement_version_id ?? k}>
              <td className="td">{r.requirement ? <><Link href={requirementHref(r.requirement.requirement_version_id, ctx)} className={linkCls}>{r.requirement.title}</Link>
                <div className="mono text-[11px] text-slate-500">{r.requirement.requirement_key} v{r.requirement.version_number}</div></> : <span className="text-xs text-amber-800">Requirement version not found</span>}</td>
              <td className="td">{r.requirement && <Badge code={r.requirement.lifecycle} />}</td>
              <td className="td text-xs">{r.source ? <><div>{r.source.authority} · {r.source.title}</div><div className="flex flex-wrap items-center gap-1"><Hash value={r.source.fingerprint} n={8} />{r.source.fingerprint_intact === false && <Badge tone="bad" label="TEXT CHANGED" title="The stored fingerprint no longer matches the stored text" />}<Badge code={r.source.lifecycle} /></div></> : "—"}</td>
              <td className="td text-xs">{(r.provision_ids ?? []).length}</td>
            </tr>
          ))}
        </Table>
      )}
    </>
  );
}

/** POST /catalog/obligation-definitions/{id}/links: one more explicit link, with an optional reason. */
function AddLink({ definition, onDone, onFailed }: { definition: any; onDone: (confirmed: boolean) => void; onFailed: () => void }) {
  const fid = useId();
  const [reason, setReason] = useState("");
  const w = useGuardedWrite();
  const problems = linkReasonProblems(reason);
  const add = async (l: PickedLink) => {
    if (Object.keys(problems).length) return;
    const r = await w.run(() => api(`/catalog/obligation-definitions/${definition.obligation_definition_id}/links`, { method: "POST",
      json: { requirement_version_id: l.requirement_version_id, provision_id: l.provision_id, reason: reason.trim() || null } }), async () => {
      const now = await api<any>(`/catalog/obligation-definitions/${definition.obligation_definition_id}`, { fresh: true });
      return linked(now, l.provision_id);
    });
    if (r.kind === "done") { setReason(""); onDone(r.confirmed); } else if (r.kind !== "dropped") onFailed();
  };
  return (
    <section aria-labeledby={`${fid}-h`} className="mt-4 border-t border-slate-200 pt-4">
      <h3 id={`${fid}-h`} className="mb-2 text-[13px] font-semibold text-slate-900">Link another provision</h3>
      <WriteProblem outcome={w.outcome} what="the link" />
      <div className="mb-3"><TextField id={`${fid}-reason`} label="Reason" value={reason} onChange={setReason} error={problems.reason} hint="Optional. Recorded with the link." /></div>
      <LinkPicker instrument={definition.instrument?.identifier ?? ""} exclude={definition.provision_ids ?? []} onPick={(l) => void add(l)} pickLabel={w.busy ? "Linking…" : "Link provision"} busy={w.busy} />
    </section>
  );
}

/** POST /catalog/obligation-definitions/{id}/links/{provision_id}/remove, with the reason the route requires. */
function RemoveLinkDialog({ definition, link, onClose, onDone, onFailed }: { definition: any; link: any; onClose: () => void; onDone: (confirmed: boolean) => void; onFailed: () => void }) {
  const fid = useId();
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const w = useGuardedWrite();
  const problems = unlinkProblems(reason);
  const submit = async () => {
    if (Object.keys(problems).length) { setTried(true); return; }
    const r = await w.run(() => api(`/catalog/obligation-definitions/${definition.obligation_definition_id}/links/${link.provision_id}/remove`, { method: "POST", json: { reason: reason.trim() } }), async () => {
      const now = await api<any>(`/catalog/obligation-definitions/${definition.obligation_definition_id}`, { fresh: true });
      return !linked(now, link.provision_id);
    });
    if (r.kind === "done") onDone(r.confirmed); else if (r.kind !== "dropped") onFailed();
  };
  return (
    <Modal open onClose={() => { if (!w.busyRef.current) onClose(); }} title="Remove provision link">
      <form noValidate onSubmit={(e) => { e.preventDefault(); void submit(); }}>
        <p className="text-[13px] text-slate-700">{definition.key} will no longer derive from provision <span className="mono text-xs">{link.provision?.locator ?? link.provision_id}</span>{link.requirement_version ? <> of {link.requirement_version.requirement_key} v{link.requirement_version.version_number}</> : null}. The removal and your reason are recorded.</p>
        <div className="mt-3"><WriteProblem outcome={w.outcome} what="the removal" /></div>
        <div className="mt-3"><TextField id={`${fid}-reason`} label="Reason" required textarea rows={2} value={reason} onChange={setReason} error={tried ? problems.reason : undefined} /></div>
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" className="btn-ghost" disabled={w.busy} onClick={onClose}>Cancel</button>
          <button type="submit" className="btn-danger" disabled={w.busy} aria-busy={w.busy}>{w.busy ? "Removing…" : "Remove link"}</button>
        </div>
      </form>
    </Modal>
  );
}
