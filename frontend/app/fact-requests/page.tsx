"use client";

import { useState } from "react";
import { describeDetail, useApi } from "@/lib/api";
import { asPage } from "@/lib/pagedList";
import { usePagedList } from "@/lib/usePagedList";
import { fmtDate } from "@/lib/format";
import { roleLabel, useCan } from "@/lib/roles";
import Link from "next/link";
import { A, Badge, ErrorBox, GuardedButton, ListCard, LiveRegion, METRIC_GROUP, Notice, PageHeader, PermissionNote, ReasonBadge, Table, pagerFooter, useRetrievedAt } from "@/components/ui";
import { AssertModal } from "@/components/AssertModal";
import { reevaluationMessage } from "@/lib/factImpact";
import { tabCountsPath, workQueues, type TabCountsResponse } from "@/lib/tabCounts";

/* "My Work & Approvals": the decisions waiting on someone in this organisation (determinations to adopt, exception
   requests to decide) and the facts requested to finish applicability decisions. Each queue opens the screen where the
   decision is made, and says whether the signed-in person's role can make it.

   The two approval queues are counted by the server (GET /dashboard/tab-counts, T2), never by downloading the
   determinations and exceptions lists: the decisions eligible for attestation, as the Overview's Decisions to attest
   (T1 approved rule 4), and the exception requests awaiting a decision that the viewer did not make (a requester cannot
   approve their own, T1 approved rule 5). The fact-request queue is counted by the server too (T3): the total of the
   requests still open (OPEN or IN_PROGRESS), read as a one-row page of the same list, which is itself read a page at a
   time below (lib/usePagedList.ts). */
const QUEUES = tabCountsPath(["decisions", "exceptions"]);
const OPEN_FACT_REQUESTS = "/fact-requests?status=OPEN&status=IN_PROGRESS&limit=1&include_total=true";

export default function FactRequests() {
  const list = usePagedList<any>("/fact-requests");
  const { items: data, error, loading, reload } = list;
  const counts = useApi<TabCountsResponse>(QUEUES, [], { keepOnFailure: false });
  // Shown only once read, never while loading or after a failure, like the queue figures beside it.
  const open = useApi<unknown>(OPEN_FACT_REQUESTS, [], { keepOnFailure: false });
  const openCount = open.loading || open.error ? undefined : asPage(open.data)?.page.total;
  const queues = workQueues(counts.loading || counts.error ? null : counts.data);
  // A section the server left out (its list is not served to the viewer) is unavailable, never "still loading".
  const missing = (n: number | undefined) => !counts.loading && !counts.error && !!counts.data && n === undefined;
  // Refresh reads them all, so the queue figures above the list and the list itself are from the same moment.
  const retrievedAt = useRetrievedAt({ loading, error, data }, counts, open);
  const refresh = () => { reload(); counts.reload(); open.reload(); };
  const [target, setTarget] = useState<any>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const { can, why } = useCan();
  return (
    <>
      <PageHeader spec="ZA-APP-001 §9 · WF-APP-04" title="My Work & Approvals"
        subtitle="Decisions waiting for sign-off, and facts needed to finish applicability decisions."
        help="An evaluation whose outcome is uncertain raises owned, due-dated requests for the material facts that are missing, stale, conflicting or of insufficient provenance." />
      <PermissionNote perms={["manage_facts"]} actions={{ manage_facts: "Provide facts" }} />
      <ErrorBox error={error || counts.error || open.error} />
      <LiveRegion>{msg && <div className="mb-4"><Notice tone="good">{msg}</Notice></div>}</LiveRegion>
      <ul aria-label="Approvals waiting" className={`mb-6 ${METRIC_GROUP} sm:grid-cols-3`}>
        <WorkTile label="Determinations to adopt" href="/applicability" perm="attest" can={can}
          value={queues.decisions}
          hint="Attest or challenge applicability" failed={!!counts.error || missing(queues.decisions)} />
        <WorkTile label="Exception requests to decide" href="/governance" perm="approve_exception" can={can}
          value={queues.exceptions}
          hint="Approve or reject; not your own requests" failed={!!counts.error || missing(queues.exceptions)} />
        <WorkTile label="Fact requests open" href="#fact-requests" perm="manage_facts" can={can}
          value={openCount}
          hint="Facts keeping decisions uncertain" failed={!!open.error || (!open.loading && !!open.data && openCount === undefined)} />
      </ul>
      <ListCard title={<span id="fact-requests">Fact requests</span>} total={list.total}
        refresh={{ loading: loading || counts.loading || open.loading, onRefresh: refresh, at: retrievedAt }} footer={pagerFooter(list, "Fact requests")}>
        <Table head={["Subject", "Fact", "Reason", "Owner role", "Due", "Status", "Linked evaluations", ""]} empty={data?.length === 0} loading={!data && !error} busy={!!data && !list.onPage}
          emptyTitle="No fact requests" emptyDescription="Requests appear when an applicability evaluation is uncertain because a material fact is missing or stale.">
          {data?.map((r) => {
            return (
              <tr key={r.request_id}>
                <td className="td font-medium">{r.subject}</td>
                <td className="td"><div className="mono text-xs">{r.fact_key}</div><div className="text-[11px] text-slate-500">{r.fact_label}</div></td>
                {/* Words only for a Controlled Dictionary reason code; any other value exactly as recorded (lib/codes.ts). */}
                <td className="td">{r.reason_code ? <ReasonBadge code="UNKNOWN" reason={r.reason_code} /> : "—"}</td>
                <td className="td text-xs">{roleLabel(r.owner_role)}</td>
                <td className="td text-xs">{fmtDate(r.due_at)}</td>
                <td className="td"><Badge code={r.status} /></td>
                <td className="td">{r.linked_evaluation_ids.map((e: string) => <div key={e}><A href={`/applicability/${e}`}>{e.slice(0, 8)}…</A></div>)}</td>
                <td className="td">{["OPEN", "IN_PROGRESS"].includes(r.status) && <GuardedButton className="btn-primary" blocked={why("manage_facts")} onClick={() => setTarget(r)}>Provide fact</GuardedButton>}</td>
              </tr>
            );
          })}
        </Table>
      </ListCard>
      {target && <AssertModal key={target.fact_key} subjectId={target?.subject_id} fact={target} onClose={() => setTarget(null)}
        onDone={(r) => {
          setTarget(null);
          // The re-evaluations the write ran (same message as before), or, after a lost answer the history confirmed,
          // that their results are not known here (lib/factImpact.ts).
          setMsg(reevaluationMessage(r, describeDetail));
          refresh();  // a fact can change which decisions are eligible for attestation
        }} />}
    </>
  );
}

/** One queue: how many records wait, whether this person's role can act on them, and where they are worked. */
function WorkTile({ label, value, hint, href, perm, can, failed }:
  { label: string; value?: number; hint: string; href: string; perm: string; can: (p: string) => boolean; failed: boolean }) {
  const mine = can(perm);
  return (
    <li className="bg-white">
      <Link href={href} className="flex h-full flex-col px-4 py-3.5 transition-colors duration-150 hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-navy-400 sm:px-5">
        <span className="text-[13px] font-medium leading-5 text-slate-600">{label}</span>
        <span className="mt-1.5 text-[24px] font-semibold leading-8 tracking-[-0.01em] tabular-nums text-slate-900">{failed ? "—" : value ?? "…"}</span>
        <span className="mt-1 text-[12px] leading-4 text-slate-500">{failed ? "Unavailable" : hint}</span>
        <span className={`mt-2 inline-flex items-center gap-1.5 text-[12px] font-medium leading-4 ${mine ? "text-emerald-700" : "text-slate-500"}`}>
          <span aria-hidden className={`h-1.5 w-1.5 rounded-full ${mine ? "bg-emerald-500" : "bg-slate-400"}`} />{mine ? "You can act on these" : "View only for your role"}
        </span>
      </Link>
    </li>
  );
}
