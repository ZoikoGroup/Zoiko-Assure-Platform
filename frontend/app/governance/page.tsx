"use client";

import { type ReactNode, Suspense, useId, useRef, useState } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { ApiError, api } from "@/lib/api";
import { usePagedList } from "@/lib/usePagedList";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { useAuth } from "@/lib/actor";
import { closureKind, singleFlight, type Issue, type IssueAction } from "@/lib/issues";
import { A, Badge, Card, ConfirmDialog, ErrorBox, GuardedButton, ExceptionBadge, KV, ListCard, LiveRegion, Modal, Notice, PageHeader, PermissionNote, ReasonField, Table, TabPanel, Tabs, pagerFooter, useAction, useRetrievedAt, useToast } from "@/components/ui";
import { CompensationSoDNote } from "@/components/CompensationSoD";
import { AssignOwnerDialog, IssueActionButtons, IssueDrawer, SeverityBadge, TransitionDialog, VerifiedCloseDialog } from "@/components/issues/IssueLifecycle";
import { GovernanceHistoryDrawer, HistoryButton } from "@/components/GovernanceHistory";
import { codeLabel } from "@/lib/codes";
import { GOVERNANCE_TAB_COUNTS, tabCountsChanged, type TabCount } from "@/lib/tabCounts";
import { useTabCounts } from "@/lib/useTabCounts";

/* The open tab is part of the address (?tab=compensations|issues|risks; none for Exceptions), so the links that lead to
   the Issues tab (an obligation's dossier, a control evaluation, an evidence integrity failure, the Overview) open it,
   and Back returns to it (H16). Other parameters in the address are kept. */
const GOV_TABS = [["exceptions", "Exceptions"], ["compensations", "Compensations"], ["issues", "Issues"], ["risks", "Risk acceptances"]] as const;
/* Each tab's count (T2): pending approvals (the viewer's own included), open issues, risk acceptances in force; one read
   when the page opens, again after a change made here or a list's Refresh (lib/tabCounts.ts). */
/* Each list is read a page at a time (T3, lib/usePagedList.ts), in the server's order (newest validity or creation
   first), with its total counted by the server. A decision re-reads the page on screen; a new risk acceptance, which may
   sort onto any page, reads the first page again. */
const COUNTED = Object.values(GOVERNANCE_TAB_COUNTS);

export default function Governance() {
  return <Suspense fallback={null}><GovernanceView /></Suspense>;
}

function GovernanceView() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const tab: string = GOV_TABS.find(([slug]) => slug === params.get("tab"))?.[1] ?? "Exceptions";
  const setTab = (label: string) => {
    const slug = GOV_TABS.find(([, l]) => l === label)?.[0] ?? "exceptions";
    const q = new URLSearchParams(window.location.search);
    if (slug === "exceptions") q.delete("tab"); else q.set("tab", slug);
    const s = q.toString();
    router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
  };
  const tabsId = useId();
  const count = useTabCounts(COUNTED);
  const counts: Record<string, TabCount | undefined> = Object.fromEntries(
    Object.entries(GOVERNANCE_TAB_COUNTS).map(([label, section]) => [label, count(section)]));
  return (
    <>
      <PageHeader spec="WF-STA-04 · ZA-STA-001 §§12-15" title="Findings & Actions"
        subtitle="Exceptions, compensating controls, issues and risk acceptances."
        help="Governance treatments are recorded beside assurance state and never rewrite it. Approval needs an authorised human, and an exception cannot be approved by the person who requested it. New exceptions and compensating controls are requested from an obligation's dossier." />
      <PermissionNote perms={["approve_exception", "approve_compensation", "manage_issues"]}
        actions={{ approve_exception: "Decide exceptions and risk acceptances", approve_compensation: "Decide compensating controls", manage_issues: "Assign, move and close issues" }} />
      <Tabs id={tabsId} tabs={["Exceptions", "Compensations", "Issues", "Risk acceptances"]} value={tab} onChange={setTab} counts={counts} />
      <TabPanel id={tabsId} value={tab}>
        {tab === "Exceptions" && <Exceptions />}
        {tab === "Compensations" && <Compensations />}
        {tab === "Issues" && <Issues />}
        {tab === "Risk acceptances" && <Risks />}
      </TabPanel>
    </>
  );
}

function Exceptions() {
  const list = usePagedList<any>("/exceptions");
  const { items: data, error, loading } = list;
  const reload = () => { list.reload(); tabCountsChanged(); };  // the tab counts are read again with the list
  const retrievedAt = useRetrievedAt({ loading, error, data });
  const { can, why } = useCan();
  // The server refuses an approval by the person who requested the exception (engines/governance.py decide_exception:
  // "Requester cannot approve own exception"); rejecting or revoking it is allowed. So their Approve is disabled, with the
  // reason beside it, rather than offered and then refused (H16).
  const { me } = useAuth();
  const ownRequest = (x: any) => !!me?.actor_id && x.requested_by === me.actor_id;
  const [approveFor, setApproveFor] = useState<any>(null);
  const [pending, setPending] = useState<{ x: any; decision: "REJECT" | "REVOKE" } | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const send = async (id: string, decision: string, reason: string | null) => {
    await api(`/exceptions/${id}/decide`, { method: "POST", json: { decision, reason } }); reload();
  };
  const shown = historyId ? data?.find((x) => x.exception_id === historyId) ?? null : null;
  const about = (x: any) => (
    <p>Exception on {x.target_type.toLowerCase()} <span className="mono text-xs">{x.target_id.slice(0, 8)}…</span>, valid {fmtDate(x.valid_from)} → {fmtDate(x.valid_to)}. Requested because: &ldquo;{x.reason}&rdquo;</p>
  );
  return (
    <ListCard title="Exceptions" total={list.total} refresh={{ loading, onRefresh: reload, at: retrievedAt }} footer={pagerFooter(list, "Exceptions")}>
      <ErrorBox error={error} />
      <Table head={["Target", "Reason", "Validity", "State", "Requested by", "Approved by", ""]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}
        emptyTitle="No exceptions recorded" emptyDescription="Exceptions are requested from an obligation's dossier.">
        {data?.map((x) => (
          <tr key={x.exception_id}>
            <td className="td">{x.target_type === "OBLIGATION" ? <A href={`/obligations/${x.target_id}`}>obligation {x.target_id.slice(0, 8)}…</A> : <span className="mono text-xs">{x.target_type} {x.target_id.slice(0, 8)}</span>}</td>
            <td className="td text-sm">{x.reason}</td>
            <td className="td text-xs">{fmtDate(x.valid_from)} → {fmtDate(x.valid_to)}</td>
            <td className="td"><ExceptionBadge state={x.effective_state ?? x.state} /></td>
            <td className="td text-xs">{x.requested_by}</td><td className="td text-xs">{x.approved_by ?? "—"}</td>
            <td className="td whitespace-nowrap">
              <HistoryButton label={`History of exception ${x.exception_id.slice(0, 8)}`} onClick={() => setHistoryId(x.exception_id)} />{" "}
              {x.state === "PENDING_APPROVAL" && <><GuardedButton className="btn-primary" disabled={ownRequest(x)}
                blocked={why("approve_exception")} title={ownRequest(x) && can("approve_exception") ? "You requested this exception, so another approver must approve it." : undefined}
                aria-describedby={ownRequest(x) && can("approve_exception") ? `own-${x.exception_id}` : undefined} onClick={() => setApproveFor(x)}>Approve</GuardedButton> <GuardedButton className="btn-ghost" blocked={why("approve_exception")} onClick={() => setPending({ x, decision: "REJECT" })}>Reject</GuardedButton>
                {ownRequest(x) && can("approve_exception") && <span id={`own-${x.exception_id}`} className="mt-1 block whitespace-normal text-[11px] leading-4 text-slate-500">You requested this exception, so another approver must approve it.</span>}</>}
              {x.state === "APPROVED" && <GuardedButton className="btn-danger" blocked={why("approve_exception")} onClick={() => setPending({ x, decision: "REVOKE" })}>Revoke</GuardedButton>}
            </td>
          </tr>
        ))}
      </Table>
      {historyId && (
        <GovernanceHistoryDrawer kind="exception" id={historyId} onClose={() => setHistoryId(null)}
          summary={<ExceptionSummary x={shown} id={historyId} />} />
      )}
      {approveFor && (
        <ConfirmDialog title="Approve exception request" confirm="Approve exception" busyLabel="Approving…"
          onConfirm={() => send(approveFor.exception_id, "APPROVE", null)} onClose={() => setApproveFor(null)}>
          {about(approveFor)}
          <p>The request moves from awaiting approval to approved, and the approval is recorded under your identity in the audit trail. An approved exception is a governance treatment shown beside the assurance state; it never changes that state. You cannot approve an exception you requested yourself.</p>
        </ConfirmDialog>
      )}
      {pending && (
        <ReasonDialog title={pending.decision === "REJECT" ? "Reject exception request" : "Revoke approved exception"} label="Reason" required={false}
          confirm={pending.decision === "REJECT" ? "Reject exception" : "Revoke exception"}
          onSubmit={(reason) => send(pending.x.exception_id, pending.decision, reason)} onClose={() => setPending(null)}>
          {about(pending.x)}
          <p>{pending.decision === "REJECT" ? "The request moves from awaiting approval to rejected." : "The exception moves from approved to revoked."} This cannot be undone. Exception decisions never change assurance state. Any reason you give is recorded in the audit trail.</p>
        </ReasonDialog>
      )}
    </ListCard>
  );
}

function Compensations() {
  const list = usePagedList<any>("/compensations");
  const { items: data, error, loading } = list;
  const reload = () => { list.reload(); tabCountsChanged(); };  // the tab counts are read again with the list
  const retrievedAt = useRetrievedAt({ loading, error, data });
  const a = useAction();
  const { can, why } = useCan();
  const [pending, setPending] = useState<{ c: any; decision: "REJECT" | "REVOKE" } | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const name = useActorNames();
  const sodId = useId();
  const send = async (id: string, decision: string) => { await api(`/compensations/${id}/decide`, { method: "POST", json: { decision } }); reload(); };
  const decide = (id: string, decision: string) => a.run(() => send(id, decision));
  const compensating = (c: any) => c.compensating_expression.control_key ?? c.compensating_expression.children?.map((k: any) => k.control_key).join(" AND ");
  return (
    <ListCard title="Compensations" total={list.total} refresh={{ loading, onRefresh: reload, at: retrievedAt }} footer={pagerFooter(list, "Compensations")}>
      <Notice>Approving a compensation creates a new versioned satisfaction expression with an explicit compensation branch. The trace then shows “satisfied via approved compensation”.</Notice>
      <div className="mt-3"><CompensationSoDNote id={sodId} stage="approve" /></div>
      <ErrorBox error={error || a.error} />
      <div className="mt-3">
        <Table head={["Obligation", "Primary control", "Compensating expression", "Rationale", "Validity", "Status", "Proposed / approved by", ""]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}
          emptyTitle="No compensating controls proposed" emptyDescription="Compensating controls are proposed from an obligation's dossier.">
          {data?.map((c) => (
            <tr key={c.compensation_id}>
              <td className="td"><A href={`/obligations/${c.obligation_lineage_id}`}>{c.obligation_lineage_id.slice(0, 8)}…</A></td>
              <td className="td mono text-xs">{c.primary_control_key}</td>
              <td className="td mono text-[11px]">{compensating(c)}</td>
              <td className="td max-w-sm text-xs">{c.equivalence_rationale}</td>
              <td className="td text-xs">{fmtDate(c.valid_from)} → {c.valid_to ? fmtDate(c.valid_to) : "open"}</td>
              <td className="td"><Badge code={c.status} /></td>
              <td className="td text-xs"><span className="text-slate-500">not recorded</span> / {c.approved_by ? name(c.approved_by) : "—"}</td>
              <td className="td whitespace-nowrap">
                <HistoryButton label={`History of compensation ${c.compensation_id.slice(0, 8)}`} onClick={() => setHistoryId(c.compensation_id)} />{" "}
                {c.status === "PENDING_APPROVAL" && <><GuardedButton className="btn-primary" blocked={why("approve_compensation")} aria-describedby={sodId} onClick={() => decide(c.compensation_id, "APPROVE")}>Approve</GuardedButton> <GuardedButton className="btn-ghost" blocked={why("approve_compensation")} onClick={() => setPending({ c, decision: "REJECT" })}>Reject</GuardedButton></>}
                {c.status === "APPROVED" && <GuardedButton className="btn-danger" blocked={why("approve_compensation")} onClick={() => setPending({ c, decision: "REVOKE" })}>Revoke</GuardedButton>}
              </td>
            </tr>
          ))}
        </Table>
      </div>
      {historyId && (
        <GovernanceHistoryDrawer kind="compensation" id={historyId} name={name} onClose={() => setHistoryId(null)}
          summary={<CompensationSummary c={data?.find((c) => c.compensation_id === historyId) ?? null} id={historyId} compensating={compensating} name={name} />} />
      )}
      {pending && (
        <ConfirmDialog danger title={pending.decision === "REJECT" ? "Reject compensation proposal" : "Revoke approved compensation"}
          confirm={pending.decision === "REJECT" ? "Reject compensation" : "Revoke compensation"} busyLabel={pending.decision === "REJECT" ? "Rejecting…" : "Revoking…"}
          onConfirm={() => send(pending.c.compensation_id, pending.decision)} onClose={() => setPending(null)}>
          <p>Compensation for obligation <span className="mono text-xs">{pending.c.obligation_lineage_id.slice(0, 8)}…</span>: primary control <span className="mono text-xs">{pending.c.primary_control_key}</span>,
            compensating <span className="mono text-xs">{compensating(pending.c)}</span>, valid {fmtDate(pending.c.valid_from)} → {pending.c.valid_to ? fmtDate(pending.c.valid_to) : "open"}.</p>
          <p>{pending.decision === "REJECT"
            ? "The proposal moves from awaiting approval to rejected. The obligation's satisfaction expression is not changed."
            : "The compensation moves from approved to revoked. Later assurance evaluations no longer accept its compensation branch; snapshots already frozen are not changed."}
            {" "}This cannot be undone here; a new compensation would have to be proposed.</p>
        </ConfirmDialog>
      )}
    </ListCard>
  );
}

/* The record as the list last read it, above its recorded history (components/GovernanceHistory.tsx). The history
   itself comes only from the record's event route; nothing in it is derived from these current values. */
function ExceptionSummary({ x, id }: { x: any; id: string }) {
  if (!x) return <Notice tone="warn">This exception is no longer in the organisation&apos;s exception list. Its recorded events are shown as the server holds them.</Notice>;
  return (
    <KV cols={2} items={[
      ["Target", x.target_type === "OBLIGATION" ? <A key="t" href={`/obligations/${x.target_id}`}>obligation {x.target_id.slice(0, 8)}…</A> : <span key="t" className="mono text-xs">{x.target_type} {x.target_id}</span>],
      ["Current state", <ExceptionBadge key="s" state={x.effective_state ?? x.state} />],
      ["Validity", `${fmtDate(x.valid_from)} → ${fmtDate(x.valid_to)}`],
      ["Exception ID", <span key="i" className="mono text-xs">{id}</span>],
    ]} />
  );
}

function CompensationSummary({ c, id, compensating, name }: { c: any; id: string; compensating: (c: any) => string; name: (id?: string | null) => string }) {
  if (!c) return <Notice tone="warn">This compensating control is no longer in the organisation&apos;s compensation list. Its recorded events are shown as the server holds them.</Notice>;
  return (
    <KV cols={2} items={[
      ["Obligation", <A key="o" href={`/obligations/${c.obligation_lineage_id}`}>{c.obligation_lineage_id.slice(0, 8)}…</A>],
      ["Current status", <Badge key="s" code={c.status} />],
      ["Primary control", <span key="p" className="mono text-xs">{c.primary_control_key}</span>],
      ["Compensating", <span key="c" className="mono text-[11px]">{compensating(c)}</span>],
      ["Validity", `${fmtDate(c.valid_from)} → ${c.valid_to ? fmtDate(c.valid_to) : "open"}`],
      ["Approved by", c.approved_by ? name(c.approved_by) : "—"],
      ["Compensation ID", <span key="i" className="mono text-xs">{id}</span>],
    ]} />
  );
}

/* Issues (WF-STA-04; ZA-STA-001 §17): assignment, the workflow moves, verified closure and the recorded history, each
   through its backend route (components/issues/IssueLifecycle.tsx). What is shown always comes from the backend: a
   successful request shows the issue it returned and re-reads the list and history; a refused one re-reads them too,
   so no state the backend no longer holds stays on screen. */
function Issues() {
  const list = usePagedList<Issue>("/issues");
  const { items: data, error, loading, reload } = list;
  const retrievedAt = useRetrievedAt({ loading, error, data });
  const { can, why } = useCan();
  const name = useActorNames();
  const toast = useToast();
  const [openId, setOpenId] = useState<string | null>(null);
  const [pending, setPending] = useState<{ action: IssueAction; issue: Issue } | null>(null);
  const [version, setVersion] = useState(0);  // bumped after every request, so open history and candidate reads refresh
  const allowed = can("manage_issues");
  const find = (id: string) => data?.find((i) => i.issue_id === id);
  const refresh = () => { reload(); setVersion((v) => v + 1); tabCountsChanged(); };
  const done = (result: Issue, message: string) => {
    list.setItems((rows) => rows.map((r) => (r.issue_id === result.issue_id ? result : r)));
    setPending(null);
    refresh();
    toast(message, "good");
  };
  const act = (issue: Issue) => (action: IssueAction) => setPending({ action, issue });
  const buttons = (i: Issue) => <IssueActionButtons issue={i} allowed={allowed} deniedWhy={why("manage_issues")} onAction={act(i)} />;
  const opened = openId ? find(openId) ?? null : null;
  // A dialog follows the issue as last read from the backend; the row it was opened from only stands in if the list is gone.
  const target = pending ? find(pending.issue.issue_id) ?? pending.issue : null;
  const verified = target ? ["SNAPSHOT", "EVALUATION"].includes(closureKind(target.issue_type)) : false;
  const common = target ? { issue: target, name, onClose: () => setPending(null), onDone: done, onFailed: refresh } : null;
  return (
    <ListCard title="Issues" subtitle="Closing an issue never changes assurance state. A new evaluation has to prove the remediation."
      total={list.total} refresh={{ loading, onRefresh: refresh, at: retrievedAt }} footer={pagerFooter(list, "Issues")}>
      <ErrorBox error={error} />
      <Table head={["Issue", "Type", "Severity", "Priority", "State", "Owner", "Source", "Created", "Actions"]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}
        emptyTitle="No issues raised" emptyDescription="Issues are raised from an obligation's dossier, a control evaluation or an evidence record.">
        {data?.map((i) => (
          <tr key={i.issue_id}>
            <td className="td">
              <button type="button" className="text-left font-medium text-navy-700 underline-offset-2 hover:text-navy-900 hover:underline" aria-haspopup="dialog"
                title="Open details and history" onClick={() => setOpenId(i.issue_id)}>{i.title}</button>
            </td>
            <td className="td text-xs" title={i.issue_type}>{codeLabel(i.issue_type)}</td>
            <td className="td"><SeverityBadge severity={i.severity} /></td>
            <td className="td">{i.priority}</td><td className="td"><Badge code={i.state} /></td>
            <td className="td text-xs">{i.owner_actor_id ? name(i.owner_actor_id) : <span className="text-slate-500">Not assigned</span>}</td>
            <td className="td mono text-[11px]">{i.source_ref_type} {i.source_ref_id?.slice(0, 8)}</td>
            <td className="td text-xs">{fmtDate(i.created_at)}</td>
            <td className="td">{buttons(i)}</td>
          </tr>
        ))}
      </Table>
      {openId && (
        <IssueDrawer issue={opened} listError={error} version={version} name={name} onClose={() => setOpenId(null)}
          actions={opened ? buttons(opened) : null} />
      )}
      {pending && common && (
        pending.action.kind === "assign" ? <AssignOwnerDialog {...common} />
          : pending.action.kind === "close" && verified ? <VerifiedCloseDialog {...common} version={version} />
          : <TransitionDialog {...common} action={pending.action} />
      )}
    </ListCard>
  );
}

/* Collects the reason for a governed decision in place of window.prompt. Cancel, Escape and the close button submit
   nothing; whitespace-only text counts as no reason. */
function ReasonDialog({ title, children, label, required, confirm, dismiss = "Cancel", onSubmit, onClose }: {
  title: string; children: ReactNode; label: string; required: boolean; confirm: string; dismiss?: string;
  onSubmit: (reason: string | null) => Promise<void>; onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const field = useRef<HTMLTextAreaElement>(null);
  const a = useAction();
  const id = useId();
  const text = reason.trim();
  const invalid = required && !text;
  const submit = () => {
    setTried(true);
    if (invalid) { field.current?.focus(); return; }
    a.run(async () => { await onSubmit(text || null); onClose(); });
  };
  return (
    <Modal open onClose={onClose} title={title} size="sm">
      <div className="space-y-2 text-[13px] text-slate-700">{children}</div>
      <ErrorBox error={a.error} />
      <ReasonField className="mt-3" id={id} label={`${label} (${required ? "required" : "optional"})`} required={required} rows={3}
        value={reason} onChange={setReason} showError={tried && invalid} inputRef={field} />
      <div className="mt-4 flex justify-end gap-2">
        <button className="btn-ghost" onClick={onClose}>{dismiss}</button>
        <button className="btn-danger" disabled={a.busy} onClick={submit}>{a.busy ? "Submitting…" : confirm}</button>
      </div>
    </Modal>
  );
}

function Risks() {
  const list = usePagedList<any>("/risk-acceptances");
  const { items: data, error, loading } = list;
  const reload = () => { list.reload(); tabCountsChanged(); };  // the tab counts are read again with the list
  // After a new acceptance (or one that may have been recorded): the first page again, as it may sort onto any page.
  const restart = () => { list.restart(); tabCountsChanged(); };
  const retrievedAt = useRetrievedAt({ loading, error, data });
  // Today on this computer's calendar, as the date input holds it (YYYY-MM-DD): never empty, and never the previous day
  // as the UTC date would be shortly after midnight east of Greenwich.
  const today = () => { const n = new Date(); return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, "0")}-${String(n.getDate()).padStart(2, "0")}`; };
  const [f, setF] = useState({ scope_ref: "", residual_risk_statement: "", valid_from: today(), valid_to: "" });
  const a = useAction();
  const { can, why } = useCan();
  const fid = useId();
  // One acceptance at a time, also against two activations before the button re-renders as disabled. Its outcome is
  // said plainly: recorded (the form cleared, so the same acceptance is not sent again by accident), refused (the values
  // kept, the error shown), or unknown: no answer, 408, 429 or 5xx, when it may have been saved. Then the list is read
  // again and the person warned; nothing is retried.
  const once = useRef(singleFlight()).current;
  const [outcome, setOutcome] = useState<{ tone: "good" | "warn"; text: string } | null>(null);
  const mayHaveBeenSaved = (e: unknown) => (e instanceof ApiError ? e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500 : e instanceof TypeError);
  const accept = () => once(() => a.run(async () => {
    setOutcome(null);
    try {
      await api("/risk-acceptances", { method: "POST", json: { ...f, valid_from: new Date(f.valid_from).toISOString(), valid_to: f.valid_to ? new Date(f.valid_to).toISOString() : null } });
    } catch (e) {
      if (mayHaveBeenSaved(e)) { restart(); setOutcome({ tone: "warn", text: "The risk acceptance may have been recorded. Check the list before trying again." }); }
      throw e;
    }
    setF({ scope_ref: "", residual_risk_statement: "", valid_from: today(), valid_to: "" });
    setOutcome({ tone: "good", text: "Risk acceptance recorded." });
    restart();
  }));
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <ListCard title="Risk acceptances" total={list.total} refresh={{ loading, onRefresh: reload, at: retrievedAt }} footer={pagerFooter(list, "Risk acceptances")}>
        <ErrorBox error={error} />
        <Table head={["Scope", "Residual risk", "Approver", "Validity"]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}
          emptyTitle="No risk acceptances recorded">
          {data?.map((r) => (
            <tr key={r.risk_acceptance_id}><td className="td mono text-xs">{r.scope_ref}</td><td className="td text-sm">{r.residual_risk_statement}</td>
              <td className="td text-xs">{r.approver_id}</td><td className="td text-xs">{fmtDate(r.valid_from)} → {r.valid_to ? fmtDate(r.valid_to) : "open"}</td></tr>
          ))}
        </Table>
      </ListCard>
      <Card title="Record risk acceptance" subtitle="A human, authorised act. It does not change any assurance state.">
        <ErrorBox error={a.error} />
        <LiveRegion>{outcome && <div className="mb-3"><Notice tone={outcome.tone}>{outcome.text}</Notice></div>}</LiveRegion>
        <div className="grid gap-3">
          <div><label className="label" htmlFor={`${fid}-scope`}>Scope reference (required)</label><input id={`${fid}-scope`} required className="input" value={f.scope_ref} onChange={(e) => setF({ ...f, scope_ref: e.target.value })} /></div>
          <div><label className="label" htmlFor={`${fid}-risk`}>Residual risk statement (required)</label><textarea id={`${fid}-risk`} required className="input" rows={3} value={f.residual_risk_statement} onChange={(e) => setF({ ...f, residual_risk_statement: e.target.value })} /></div>
          <div className="grid grid-cols-2 gap-3">
            <div><label className="label" htmlFor={`${fid}-from`}>Valid from</label><input id={`${fid}-from`} type="date" className="input" value={f.valid_from} onChange={(e) => setF({ ...f, valid_from: e.target.value })} /></div>
            <div><label className="label" htmlFor={`${fid}-to`}>Valid to</label><input id={`${fid}-to`} type="date" className="input" value={f.valid_to} onChange={(e) => setF({ ...f, valid_to: e.target.value })} /></div>
          </div>
          <GuardedButton className="btn-primary" disabled={a.busy || !f.scope_ref || !f.residual_risk_statement} aria-busy={a.busy || undefined} blocked={why("approve_exception")} onClick={accept}>{a.busy ? "Recording…" : "Accept risk"}</GuardedButton>
        </div>
      </Card>
    </div>
  );
}
