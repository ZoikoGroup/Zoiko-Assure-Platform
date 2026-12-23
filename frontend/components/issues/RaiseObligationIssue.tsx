"use client";

import { useId, useRef, useState } from "react";
import { API, authHeaders, errText, getToken, responseError } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { singleFlight, type Issue } from "@/lib/issues";
import {
  RAISE_REASON_MAX, computedForCurrentRevision, coveringIssue, initialSnapshotId, newRequestKey, obligationIssueRule,
  raisableSnapshots, raiseIssueBody, raiseIssueFailure, raiseIssueProblems, type RaiseFailure, type RaisableSnapshot,
} from "@/lib/obligationIssues";
import { Badge, ErrorBox, FieldError, Modal, Notice, useAction } from "@/components/ui";
import { SeverityBadge } from "./IssueLifecycle";
import { codeLabel } from "@/lib/codes";

/* Raise issue from the Obligation Dossier (ZA-PRD-001 §13 WF-03 "request remediation", WF-05 "create issue"):
   POST /obligations/{lineage}/issues with the assurance snapshot, the obligation revision it was computed for and a
   reason (lib/obligationIssues.ts). The server answers 201 with a new OPEN issue, or 200 with the open issue that already
   covers the condition, to which it links the request. The new issue then follows the existing lifecycle in Findings &
   Actions (components/issues/IssueLifecycle.tsx). */

/** The parts of GET /obligations/{lineage} the dialog reads. */
export type RaiseIssueDossier = {
  obligation: { revision_id: string };
  definition: { title: string };
  revisions: { revision_id: string; valid_from: string; valid_to: string | null }[];
  snapshots: RaisableSnapshot[];
  issues: Issue[];
};

/** The issue the server answered with, and whether it raised it (201) or linked the request to it (200). */
export type RaiseIssueResult = { issue: Issue; created: boolean };

/** POST /obligations/{lineage}/issues. Only the status tells a raised issue (201) from a linked request (200), and api()
 *  returns the body alone, so this sends it with fetch the way api() does: the session's bearer token, no caching, a
 *  refusal as the ApiError api() would throw, and a 401 for the session still stored ends it (lib/actor.tsx signs out). */
async function postRaise(lineage: string, body: ReturnType<typeof raiseIssueBody>, key: string): Promise<RaiseIssueResult> {
  const sent = getToken();
  const res = await fetch(`${API}/obligations/${lineage}/issues`, {
    method: "POST", cache: "no-store", body: JSON.stringify(body),
    headers: { ...authHeaders(), "Content-Type": "application/json", "Idempotency-Key": key },
  });
  if (!res.ok) {
    if (res.status === 401 && getToken() === sent) window.dispatchEvent(new Event("za-unauthorized"));
    throw await responseError(res, "POST");
  }
  const text = await res.text();
  try {
    return { issue: JSON.parse(text) as Issue, created: res.status === 201 };
  } catch {
    // A 2xx was recorded but its answer cannot be read: treated as an uncertain outcome (lib/obligationIssues.ts).
    throw new TypeError("The server's answer could not be read.");
  }
}

/** The dialog. `preselect`: the snapshot it was opened from (Period assurance), if any. The dossier passed in is the
 *  page's current read, so after a refusal or an uncertain outcome (`onReread`) its choices show what the server holds
 *  now. Typed values are kept on every failure; Escape, the close button and the backdrop do nothing while sending. */
export function RaiseObligationIssueDialog({ lineage, dossier, preselect, onClose, onDone, onReread }: {
  lineage: string; dossier: RaiseIssueDossier; preselect?: string | null;
  onClose: () => void; onDone: (r: RaiseIssueResult) => void; onReread: () => Promise<void> | void;
}) {
  const raisable = raisableSnapshots(dossier.snapshots);
  const others = dossier.snapshots.length - raisable.length;
  const [snapshotId, setSnapshotId] = useState(() => initialSnapshotId(dossier.snapshots, preselect));
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const [failure, setFailure] = useState<RaiseFailure | null>(null);
  const key = useRef(newRequestKey());
  const once = useRef(singleFlight()).current;
  const sending = useRef(false);
  const snapRef = useRef<HTMLSelectElement>(null);
  const reasonRef = useRef<HTMLTextAreaElement>(null);
  const a = useAction();
  const id = useId();
  // A snapshot chosen before the dossier was read again may no longer be offered; it is then no longer selected.
  const selected = raisable.find((s) => s.snapshot_id === snapshotId) ?? null;
  const problems = raiseIssueProblems(selected ? selected.snapshot_id : "", reason);
  const rule = selected ? obligationIssueRule(selected.state) : null;
  const covering = selected ? coveringIssue(dossier.issues, lineage, selected.state) : null;
  const current = selected ? computedForCurrentRevision(selected, dossier.obligation.revision_id) : true;
  const revision = selected ? dossier.revisions.find((r) => r.revision_id === selected.obligation_revision_id) : undefined;
  const snapshotError = tried ? problems.snapshot : undefined;
  const reasonError = tried ? problems.reason : undefined;
  const close = () => { if (!sending.current) onClose(); };
  const send = () => {
    setTried(true);
    if (problems.snapshot) { (snapRef.current ?? reasonRef.current)?.focus(); return; }
    if (problems.reason) { reasonRef.current?.focus(); return; }
    const target = selected!;
    void once(() => a.run(async () => {
      sending.current = true;
      setFailure(null);
      try {
        onDone(await postRaise(lineage, raiseIssueBody(target.snapshot_id, target.obligation_revision_id, reason), key.current));
      } catch (e) {
        const f = raiseIssueFailure(e);
        setFailure(f);
        if (f !== "other") await onReread();
        throw e;
      } finally {
        sending.current = false;
      }
    }));
  };
  return (
    <Modal open onClose={close} title="Raise issue">
      <form noValidate onSubmit={(e) => { e.preventDefault(); send(); }}>
        <p className="text-[13px] leading-5 text-slate-700">
          Raise the issue for an assurance result of <span className="font-medium">{dossier.definition.title}</span>. Its type, severity and priority follow the result, and it starts OPEN with no owner or due date. Raising it never changes assurance, control or obligation state.
        </p>
        {raisable.length === 0 ? (
          <div className="mt-3"><Notice tone="warn">No snapshot of this obligation has a FAILING, NOT_PROVEN or REQUIRES_REVIEW result, so there is no result to raise an issue for. Freeze a snapshot under Period assurance first.</Notice></div>
        ) : (
          <div className="mt-3">
            <label className="label" htmlFor={`${id}-snapshot`}>Assurance result (required)</label>
            <select ref={snapRef} id={`${id}-snapshot`} className="input" disabled={a.busy} value={selected ? selected.snapshot_id : ""}
              onChange={(e) => setSnapshotId(e.target.value)} aria-invalid={!!snapshotError || undefined}
              aria-describedby={[snapshotError ? `${id}-snapshot-error` : "", `${id}-snapshot-hint`].filter(Boolean).join(" ")}>
              {!selected && <option value="">Choose a result…</option>}
              {raisable.map((s) => (
                <option key={s.snapshot_id} value={s.snapshot_id}>
                  {fmtDate(s.period_from)} → {fmtDate(s.period_to)} · {s.state} · cutoff #{s.record_cutoff_seq} · frozen {fmtDate(s.created_at, true)}
                </option>
              ))}
            </select>
            <FieldError id={`${id}-snapshot`} message={snapshotError} />
            <p id={`${id}-snapshot-hint`} className="mt-1 text-[11px] text-slate-500">
              Only failing, not proven and requires review results can raise an issue.{others > 0 ? ` ${others} other snapshot${others === 1 ? " is" : "s are"} not listed.` : ""}
            </p>
            {selected && rule && (
              <div className="mt-2 space-y-1.5 rounded-md border border-slate-200 px-3 py-2.5 text-[13px] text-slate-700">
                <p className="flex flex-wrap items-center gap-1.5"><Badge code={selected.state} /><span>{fmtDate(selected.period_from)} → {fmtDate(selected.period_to)} (end exclusive) · record cutoff #{selected.record_cutoff_seq}</span></p>
                <p className="text-xs text-slate-600">
                  {current ? "Computed for the obligation revision this page shows."
                    : <>Computed for an earlier revision of this obligation{revision ? <> (valid {fmtDate(revision.valid_from)} → {revision.valid_to ? fmtDate(revision.valid_to) : "open"})</> : null}. The issue will reference that result and that revision.</>}
                </p>
                {covering ? (
                  <p>An open issue already covers this condition: <span className="font-medium">{covering.title}</span> <Badge code={covering.state} />. The server links your request to it and records your reason in its audit trail; it does not create a second issue.</p>
                ) : (
                  <p className="flex flex-wrap items-center gap-1.5">Raises a new <span title={rule.issue_type}>{codeLabel(rule.issue_type).toLowerCase()}</span> issue · severity <SeverityBadge severity={rule.severity} title={`The issue is raised with severity ${rule.severity}`} /> · priority {rule.priority}.</p>
                )}
              </div>
            )}
          </div>
        )}
        <div className="mt-3">
          <label className="label" htmlFor={`${id}-reason`}>Reason (required)</label>
          <textarea ref={reasonRef} id={`${id}-reason`} rows={3} maxLength={RAISE_REASON_MAX} className="input" required disabled={a.busy}
            value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Proof gap persists after the Q3 review; remediate before the audit."
            aria-invalid={!!reasonError || undefined} aria-describedby={[reasonError ? `${id}-reason-error` : "", `${id}-reason-count`].filter(Boolean).join(" ")} />
          <FieldError id={`${id}-reason`} message={reasonError} />
          <p id={`${id}-reason-count`} className="mt-1 text-right text-[11px] text-slate-500">{reason.trim().length} / {RAISE_REASON_MAX} characters</p>
        </div>
        {!!a.error && (
          <div className="mt-3">
            {failure === "uncertain" ? (
              <Notice tone="warn">The server&apos;s answer did not arrive ({errText(a.error)}), so the issue may have been raised or linked. The dossier has been read again: check this obligation&apos;s issues before trying again. Trying again from this form without changing it is safe: the server answers with the outcome of the first request instead of raising again.</Notice>
            ) : failure === "idempotency" ? (
              <ErrorBox error="This form already sent the server a different request (or one that is still being processed), so nothing new was recorded. The dossier has been read again: check this obligation's issues. To raise an issue with different details, close this form and open a new one." />
            ) : (
              <>
                <ErrorBox error={a.error} />
                {failure === "reread" && <p className="-mt-2 text-[12px] text-slate-600">The dossier has been read again, so the choices above show what the server holds now.</p>}
              </>
            )}
          </div>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" className="btn-ghost" disabled={a.busy} onClick={close}>Cancel</button>
          <button type="submit" className="btn-primary" disabled={a.busy || raisable.length === 0} aria-busy={a.busy}>{a.busy ? "Raising…" : "Raise issue"}</button>
        </div>
      </form>
    </Modal>
  );
}
