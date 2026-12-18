"use client";

import { Fragment, useState } from "react";
import { Check, FileText, RefreshCw, RotateCcw, Send, Undo2, Ban } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { REVOKE_REASONS, canReviewSources, editorialRoles, isOwnWork, type EditorialRole } from "@/lib/assistantAdmin";
import { adminCall, useAdmin } from "@/lib/assistantAdminClient";
import { fmtDate } from "@/lib/format";
import { AccessDenied } from "@/components/AccessDenied";
import { Badge, Button, Card, Drawer, ErrorBox, Field, KV, Notice, PageHeader, ReasonField, Select, TabPanel, Table, Tabs, useAction } from "@/components/ui";

/* WF-KB-01 / 01B: what the public assistant may say. Sources (and each revision of them) and the approved answers built on
   them are reviewed here by Zoiko content staff. Every control is offered only to a role that may use it, but the
   assistant service enforces the same rules itself: the person who wrote or submitted something cannot approve it,
   a reason is always required, and approving a high-risk answer needs two different reviewers. Revoking a source takes it
   out of service at once, including answers that rest on it. */
const TABS = ["Sources", "Answers", "Releases", "Audit"] as const;
type Tab = (typeof TABS)[number];
const REVOKE_LABEL: Record<string, string> = { source_withdrawn: "Source withdrawn", licence_ended: "Licence ended", inaccurate_content: "Inaccurate content", legal_request: "Legal request", other: "Other" };
const STATE_CODE: Record<string, string> = { draft: "DRAFT", in_review: "IN_REVIEW", published: "PUBLISHED", revoked: "REVOKED", DRAFT: "DRAFT", IN_REVIEW: "IN_REVIEW", APPROVED: "APPROVED", REVOKED: "REVOKED" };
const label = (s: string) => s.replace(/_/g, " ").toLowerCase();

export function SourceReview() {
  const { me } = useAuth();
  if (!me) return null;
  if (!canReviewSources(me)) return <AccessDenied />;
  return <Review />;
}

function Review() {
  const { me } = useAuth();
  const roles = editorialRoles(me);
  const [tab, setTab] = useState<Tab>("Sources");
  const [done, setDone] = useState<string | null>(null);
  const sources = useAdmin<any>("editorial/sources");
  const faqs = useAdmin<any>("editorial/faqs");
  const refresh = () => { void sources.reload(); void faqs.reload(); };
  const finished = (msg: string) => { setDone(msg); refresh(); };
  return (
    <>
      <PageHeader spec="WF-KB-01 / 01B" title="Assistant Sources" subtitle="Review what the public assistant is allowed to say."
        actions={<Button icon={RefreshCw} onClick={refresh} loading={sources.loading || faqs.loading}>Refresh</Button>}
        help="Only published source revisions and approved answers can reach visitors. The person who wrote or submitted something cannot approve it, and a reason is recorded for every decision." />
      <p className="mb-4 text-[13px] text-slate-600">You are acting as <strong>{roles.map((r) => r.replace("_", " ")).join(", ")}</strong>.</p>
      {done && <div className="mb-4"><Notice tone="good">{done}</Notice></div>}
      <Tabs id="assist-kb" tabs={[...TABS]} value={tab} onChange={(t) => setTab(t as Tab)} />
      <TabPanel id="assist-kb" value={tab}>
        {tab === "Sources" && <Sources q={sources} roles={roles} onDone={finished} />}
        {tab === "Answers" && <Answers q={faqs} roles={roles} onDone={finished} />}
        {tab === "Releases" && <Releases />}
        {tab === "Audit" && <Audit />}
      </TabPanel>
    </>
  );
}

// ---- sources (WF-KB-01) and the revision drawer (WF-KB-01B) ------------------------------------------------------------
function Sources({ q, roles, onDone }: { q: ReturnType<typeof useAdmin<any>>; roles: EditorialRole[]; onDone: (m: string) => void }) {
  const [sel, setSel] = useState<{ id: string; rev: string } | null>(null);
  const rows = (q.data?.sources ?? []).flatMap((s: any) => s.revisions.map((r: any) => ({ s, r })));
  const needs = rows.filter((x: any) => x.r.state === "in_review").length;
  return (
    <>
      <ErrorBox error={q.error} />
      {needs > 0 && <div className="mb-3"><Notice>{needs} source revision{needs === 1 ? " is" : "s are"} waiting for review.</Notice></div>}
      <Card title="Source revisions" subtitle="Select one to read its text and decide.">
        <Table head={["Source", "Revision", "State", "Licence", "Written by", "Valid until", ""]} empty={q.data && rows.length === 0} loading={q.loading && !q.data}
          emptyTitle="No sources yet" emptyDescription="Sources are added by an editor through the editorial tools, then reviewed here.">
          {rows.map(({ s, r }: any) => (
            <tr key={`${s.source_id}:${r.revision}`}>
              <td className="td"><div className="font-medium">{s.title}</div><div className="mono text-[11px] text-slate-500">{s.source_id}</div></td>
              <td className="td mono text-xs">{r.revision}</td>
              <td className="td"><Badge code={STATE_CODE[r.state]} label={label(r.state)} /></td>
              <td className="td text-xs">{label(r.licence)}</td>
              <td className="td text-xs">{r.created_by}</td>
              <td className="td text-xs">{fmtDate(r.valid_to)}</td>
              <td className="td text-right"><Button icon={FileText} onClick={() => setSel({ id: s.source_id, rev: r.revision })}>Open</Button></td>
            </tr>
          ))}
        </Table>
      </Card>
      {sel && <RevisionDrawer id={sel.id} rev={sel.rev} roles={roles} onClose={() => setSel(null)} onDone={(m) => { setSel(null); onDone(m); }} />}
    </>
  );
}

function RevisionDrawer({ id, rev, roles, onClose, onDone }: { id: string; rev: string; roles: EditorialRole[]; onClose: () => void; onDone: (m: string) => void }) {
  const { me } = useAuth();
  const q = useAdmin<any>(`editorial/sources/${id}/${rev}`);
  const a = useAction();
  const [reason, setReason] = useState("");
  const [code, setCode] = useState<string>(REVOKE_REASONS[0]);
  const [tried, setTried] = useState(false);
  const r = q.data?.revision, src = q.data?.source;
  const own = r ? isOwnWork(me, r.created_by, r.submitted_by) : false;
  const canApprove = roles.includes("reviewer") && r?.state === "in_review" && !own;
  const canRevoke = (roles.includes("reviewer") || roles.includes("release_manager")) && r?.state === "published";
  const canSubmit = roles.includes("editor") && r?.state === "draft";
  const act = async (action: "submit" | "approve" | "revoke", body: unknown, ok: string) => {
    setTried(true);
    if (action === "approve" && !reason.trim()) return;
    const res = await a.run(() => adminCall("POST", `editorial/sources/${id}/${rev}/${action}`, body));
    if (res) onDone(ok);
  };
  return (
    <Drawer open onClose={onClose} title={src ? `${src.title} · ${rev}` : "Source revision"} busy={a.busy}>
      <div className="space-y-4 p-5">
        <ErrorBox error={q.error || a.error} />
        {!r ? <p className="text-[13px] text-slate-500">{q.loading ? "Loading…" : ""}</p> : (
          <>
            <div className="flex items-center gap-2"><Badge code={STATE_CODE[r.state]} label={label(r.state)} />{r.revocation_reason && <span className="text-xs text-slate-600">Reason: {label(r.revocation_reason)}</span>}</div>
            <KV cols={2} items={[
              ["Source", <span key="s" className="mono text-xs">{src.source_id}</span>], ["Owner", src.owner_role],
              ["Page", <a key="u" className="break-all underline" href={src.canonical_url} target="_blank" rel="noreferrer noopener">{src.canonical_url}</a>], ["Licence", label(r.licence)],
              ["Written by", r.created_by], ["Submitted by", r.submitted_by ?? "—"],
              ["Approved by", r.approved_by ? `${r.approved_by} · ${fmtDate(r.approved_at, true)}` : "—"], ["Valid", `${fmtDate(r.valid_from)} to ${fmtDate(r.valid_to)}`],
              ["Provenance", r.provenance], ["Content hash", <span key="h" className="mono break-all text-[11px]">{r.content_sha256}</span>],
            ]} />
            <section aria-label="Text the assistant may quote">
              <h4 className="mb-1.5 text-[12px] font-semibold uppercase tracking-wide text-slate-500">Text the assistant may quote ({q.data.spans.length})</h4>
              <ol className="space-y-2">{q.data.spans.map((s: any) => <li key={s.ordinal} className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-[13px] leading-5"><span className="mr-2 mono text-[11px] text-slate-500">{s.ordinal}</span>{s.text}</li>)}</ol>
            </section>

            {own && r.state === "in_review" && <Notice tone="warn">You wrote or submitted this revision, so you cannot approve it. Another reviewer must.</Notice>}
            {canSubmit && <Button variant="primary" icon={Send} loading={a.busy} onClick={() => void act("submit", undefined, `${id} ${rev} sent for review.`)}>Send for review</Button>}
            {canApprove && (
              <div className="space-y-2 rounded-lg border border-slate-200 p-3">
                <ReasonField id="kb-approve-reason" label="Reason for approving (recorded)" required value={reason} onChange={setReason} showError={tried && !reason.trim()} />
                <Button variant="primary" icon={Check} loading={a.busy} onClick={() => void act("approve", { reason }, `${id} ${rev} published.`)}>Approve and publish</Button>
              </div>
            )}
            {canRevoke && (
              <div className="space-y-2 rounded-lg border border-red-200 bg-red-50/40 p-3">
                <Field label="Revoke this revision" htmlFor="kb-revoke-code" hint="Takes it out of service at once, including answers that rest on it. This cannot be undone.">
                  <Select id="kb-revoke-code" value={code} onChange={(e) => setCode(e.target.value)} options={REVOKE_REASONS.map((c) => ({ value: c, label: REVOKE_LABEL[c] }))} />
                </Field>
                <Button variant="danger" icon={Ban} loading={a.busy} onClick={() => void act("revoke", { reason_code: code }, `${id} ${rev} revoked and taken out of service.`)}>Revoke now</Button>
              </div>
            )}
          </>
        )}
      </div>
    </Drawer>
  );
}

// ---- approved answers ------------------------------------------------------------------------------------------------------
function Answers({ q, roles, onDone }: { q: ReturnType<typeof useAdmin<any>>; roles: EditorialRole[]; onDone: (m: string) => void }) {
  const { me } = useAuth();
  const [open, setOpen] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const a = useAction();
  const faqs: any[] = q.data?.faqs ?? [];
  const act = async (f: any, action: "submit" | "approve" | "reject" | "withdraw") => {
    setTried(true);
    if (action !== "submit" && !reason.trim()) return;
    const res = await a.run(() => adminCall("POST", `editorial/faqs/${f.kb_id}/${action}`, action === "submit" ? undefined : { reason }));
    if (res) { setReason(""); setTried(false); setOpen(null); onDone(`${f.kb_id}: ${action === "approve" ? (res.state === "APPROVED" ? "approved" : "approval recorded, a second reviewer is still needed") : action === "reject" ? "sent back to draft" : action === "withdraw" ? "withdrawn from service" : "sent for review"}.`); }
  };
  return (
    <>
      <ErrorBox error={q.error || a.error} />
      <Card title="Approved answers" subtitle="Reviewed wording the assistant may give word for word, each resting on published sources.">
        <Table head={["Answer", "State", "Stage", "Approvals", "Written by", ""]} empty={q.data && faqs.length === 0} loading={q.loading && !q.data} emptyTitle="No answers yet">
          {faqs.map((f) => {
            const own = isOwnWork(me, f.created_by, f.submitted_by, ...f.approvals.map((x: any) => x.actor));
            const isOpen = open === f.kb_id;
            return (
              <Fragment key={f.kb_id}>
                <tr className="align-top">
                  <td className="td"><div className="font-medium">{f.title}</div><div className="mono text-[11px] text-slate-500">{f.kb_id} · revision {f.revision}{f.high_risk ? " · high risk" : ""}</div></td>
                  <td className="td"><Badge code={STATE_CODE[f.state]} label={label(f.state)} /></td>
                  <td className="td text-xs">{f.capability_stage ?? "—"}</td>
                  <td className="td text-xs tabular-nums">{f.approvals.length} of {f.needed_approvals}</td>
                  <td className="td text-xs">{f.created_by}</td>
                  <td className="td text-right"><Button onClick={() => { setOpen(isOpen ? null : f.kb_id); setReason(""); setTried(false); }}>{isOpen ? "Close" : "Open"}</Button></td>
                </tr>
                {isOpen && (
                  <tr key={`${f.kb_id}-d`}><td className="td bg-slate-50" colSpan={6}>
                    <div className="space-y-3 py-1">
                      <p className="whitespace-pre-line rounded-lg border border-slate-200 bg-white p-3 text-[13px] leading-5">{f.draft_text}</p>
                      <p className="text-xs text-slate-600">Rests on: {f.span_ids.length ? f.span_ids.join(", ") : "no source text yet"}</p>
                      {f.blockers.length > 0 && <Notice tone="warn"><ul className="list-disc pl-4">{f.blockers.map((b: string) => <li key={b}>{b}</li>)}</ul></Notice>}
                      {f.approvals.length > 0 && <p className="text-xs text-slate-600">Approved by: {f.approvals.map((x: any) => x.actor).join(", ")}</p>}
                      {f.state === "DRAFT" && roles.includes("editor") && <Button variant="primary" icon={Send} loading={a.busy} onClick={() => void act(f, "submit")} disabled={f.blockers.length > 0}>Send for review</Button>}
                      {f.state === "IN_REVIEW" && roles.includes("reviewer") && (
                        own ? <Notice tone="warn">You wrote, submitted or already approved this answer, so another reviewer must decide.</Notice> : (
                          <div className="space-y-2 rounded-lg border border-slate-200 bg-white p-3">
                            <ReasonField id={`faq-reason-${f.kb_id}`} label="Reason (recorded)" required value={reason} onChange={setReason} showError={tried && !reason.trim()} />
                            <div className="flex gap-2">
                              <Button variant="primary" icon={Check} loading={a.busy} onClick={() => void act(f, "approve")}>Approve</Button>
                              <Button icon={Undo2} loading={a.busy} onClick={() => void act(f, "reject")}>Send back</Button>
                            </div>
                          </div>)
                      )}
                      {f.state === "APPROVED" && (roles.includes("reviewer") || roles.includes("release_manager")) && (
                        <div className="space-y-2 rounded-lg border border-red-200 bg-red-50/40 p-3">
                          <ReasonField id={`faq-wd-${f.kb_id}`} label="Reason for withdrawing (recorded)" required value={reason} onChange={setReason} showError={tried && !reason.trim()} />
                          <Button variant="danger" icon={RotateCcw} loading={a.busy} onClick={() => void act(f, "withdraw")}>Withdraw from service now</Button>
                        </div>
                      )}
                    </div>
                  </td></tr>
                )}
              </Fragment>
            );
          })}
        </Table>
      </Card>
    </>
  );
}

// ---- read-only context -------------------------------------------------------------------------------------------------------
function Releases() {
  const q = useAdmin<any>("editorial/releases");
  return (
    <>
      <ErrorBox error={q.error} />
      <Notice>Corpus releases are built and activated by a release manager with the editorial command-line tool. This view is read only.</Notice>
      <div className="mt-4 grid gap-5 lg:grid-cols-2">
        <Card title="Active release">
          {q.data ? <KV cols={1} items={[["Release", <span key="r" className="mono text-xs">{q.data.active.release_id ?? "none active"}</span>], ["Epoch", String(q.data.active.epoch)]]} /> : <p className="text-[13px] text-slate-500">Loading…</p>}
        </Card>
        <Card title="Activation history">
          <Table head={["When", "Action", "Release", "By"]} empty={q.data?.activations.length === 0} loading={q.loading && !q.data} emptyTitle="Nothing activated yet">
            {q.data?.activations.map((x: any, i: number) => <tr key={i}><td className="td text-xs">{fmtDate(x.at, true)}</td><td className="td text-xs">{x.action}</td><td className="td mono text-xs">{x.release_id}</td><td className="td text-xs">{x.actor}</td></tr>)}
          </Table>
        </Card>
      </div>
      <div className="mt-5">
        <Card title="Signed releases" subtitle="Newest first.">
          <Table head={["Release", "Answers", "Built by", "Built", "Digest"]} empty={q.data?.releases.length === 0} loading={q.loading && !q.data} emptyTitle="No releases yet">
            {q.data?.releases.map((x: any) => <tr key={x.release_id}><td className="td mono text-xs">{x.release_id}</td><td className="td text-xs">{x.records}</td><td className="td text-xs">{x.created_by}</td><td className="td text-xs">{fmtDate(x.created_at, true)}</td><td className="td mono text-[11px]">{x.digest.slice(0, 16)}…</td></tr>)}
          </Table>
        </Card>
      </div>
    </>
  );
}

function Audit() {
  const q = useAdmin<any>("editorial/audit");
  return (
    <>
      <ErrorBox error={q.error} />
      <Card title="Editorial audit" subtitle="Who did what to which record, with the reason. Newest first; the record is append only.">
        <Table head={["When", "Who", "Role", "Action", "Record", "Reason"]} empty={q.data?.records.length === 0} loading={q.loading && !q.data} emptyTitle="No editorial activity yet">
          {q.data?.records.map((x: any, i: number) => <tr key={i} className="align-top"><td className="td text-xs">{fmtDate(x.at, true)}</td><td className="td text-xs">{x.actor}</td><td className="td text-xs">{x.role.replace("_", " ")}</td><td className="td mono text-xs">{x.action}</td><td className="td mono text-xs">{x.target}</td><td className="td text-xs">{x.reason || "—"}</td></tr>)}
        </Table>
      </Card>
    </>
  );
}
