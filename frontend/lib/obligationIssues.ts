/* Raising the obligation-level issue for an assurance result from the Obligation Dossier (ZA-PRD-001 §13 WF-03 "request
   remediation", WF-05 "create issue"): POST /obligations/{lineage}/issues (backend/app/routers/assurance.py IssueRaiseIn
   and raise_obligation_issue; engines/governance.py raise_obligation_issue).

   The request names the persisted assurance snapshot, the obligation revision it was computed for and a reason, and
   nothing else: issue type, severity and priority follow the snapshot's result (engines/assurance.py
   OBLIGATION_ISSUE_RULES), and the issue starts OPEN with no owner or due date. When an active issue already covers the
   condition (issue type + obligation lineage) the server links the request to it (HTTP 200) instead of creating one
   (HTTP 201). Raising never changes assurance, control or obligation state.

   Pure functions, so lib/obligationIssues.test.mjs runs them under Node's built-in test runner and checks them against
   the backend source. They decide only what the dialog offers and sends; the backend decides every request. */
import type { Issue } from "./issues";

/** authorize("manage_issues"), organisation-wide (the route resolves no legal entity): CCO and Control Owner. */
export const RAISE_ISSUE_PERMISSION = "manage_issues";
/** IssueRaiseIn.reason: max_length=2000 (and blank after trimming is refused, REASON_REQUIRED). */
export const RAISE_REASON_MAX = 2000;
/** The error code engines/idempotency.py answers (HTTP 409) for a key used with another request. */
export const IDEMPOTENCY_CONFLICT = "idempotency_conflict";
/** governance.TERMINAL_ISSUE_STATES: an issue in one of these no longer covers its condition. */
export const ENDED_ISSUE_STATES: readonly string[] = ["CLOSED", "CANCELLED"];

export type ObligationIssueRule = { title: string; issue_type: string; severity: string; priority: string };

/** engines/assurance.py OBLIGATION_ISSUE_RULES: the snapshot results that raise an obligation-level issue (ZA-STA-001
 *  §17), and the issue each raises. Any other result is refused (409 ISSUE_NOT_ELIGIBLE). */
export const OBLIGATION_ISSUE_RULES: Readonly<Record<string, ObligationIssueRule>> = {
  FAILING: { title: "Obligation FAILING", issue_type: "OBLIGATION_FAILING", severity: "HIGH", priority: "P1" },
  NOT_PROVEN: { title: "Proof gap", issue_type: "PROOF_GAP", severity: "MEDIUM", priority: "P2" },
  REQUIRES_REVIEW: { title: "Assurance requires review", issue_type: "ASSURANCE_REVIEW", severity: "HIGH", priority: "P1" },
};
export const obligationIssueRule = (state?: string | null): ObligationIssueRule | null => (state ? OBLIGATION_ISSUE_RULES[state] ?? null : null);

/** The fields of a dossier snapshot row the dialog uses (GET /obligations/{lineage} `snapshots`, newest first). */
export type RaisableSnapshot = {
  snapshot_id: string; state: string; obligation_revision_id: string; period_from: string; period_to: string;
  record_cutoff_seq: number; created_at: string;
};

/** The snapshots an issue can be raised from, in the order given (the dossier lists them newest first). */
export function raisableSnapshots<T extends Pick<RaisableSnapshot, "state">>(snapshots: readonly T[]): T[] {
  return snapshots.filter((s) => obligationIssueRule(s.state) !== null);
}

/** The snapshot the dialog starts with: `preferred` when an issue can be raised from it, else the newest that can. */
export function initialSnapshotId(snapshots: readonly Pick<RaisableSnapshot, "snapshot_id" | "state">[], preferred?: string | null): string {
  const raisable = raisableSnapshots(snapshots);
  return raisable.find((s) => s.snapshot_id === preferred)?.snapshot_id ?? raisable[0]?.snapshot_id ?? "";
}

/** The issue the server would link the request to: the earliest active issue (created_at, then issue_id, as the server
 *  orders them) whose dedupe key is "<issue type>:<lineage>". Null when none is known here; the server still decides. */
export function coveringIssue<T extends Pick<Issue, "issue_id" | "dedupe_key" | "state" | "created_at">>(
  issues: readonly T[], lineage: string, state: string,
): T | null {
  const rule = obligationIssueRule(state);
  if (!rule) return null;
  const key = `${rule.issue_type}:${lineage}`;
  const active = issues.filter((i) => i.dedupe_key === key && !ENDED_ISSUE_STATES.includes(i.state));
  active.sort((a, b) => (a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.issue_id < b.issue_id ? -1 : a.issue_id > b.issue_id ? 1 : 0));
  return active[0] ?? null;
}

export type RaiseIssueProblems = { snapshot?: string; reason?: string };

/** What IssueRaiseIn and the route would refuse (422): no snapshot, a blank reason, a reason over 2000 characters. */
export function raiseIssueProblems(snapshotId: string, reason: string): RaiseIssueProblems {
  const out: RaiseIssueProblems = {};
  const text = reason.trim();
  if (!snapshotId) out.snapshot = "Choose the assurance result to raise the issue for.";
  if (!text) out.reason = "Enter a reason. Blank or whitespace-only text is not accepted.";
  else if (text.length > RAISE_REASON_MAX) out.reason = `The reason is ${text.length} characters; the limit is ${RAISE_REASON_MAX}.`;
  return out;
}

export const hasProblems = (p: object) => Object.values(p).some(Boolean);

/** A new Idempotency-Key for one Raise issue form: a retry or double click from that form is answered with the outcome
 *  of its first request (API-001 §08), and the same key with a changed request is refused (409 idempotency_conflict). */
export const newRequestKey = () => (typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);

/** POST /obligations/{lineage}/issues body (IssueRaiseIn; unknown fields are refused): exactly these three fields. The
 *  revision is the one the snapshot was computed for, which the dialog shows: the server refuses any other
 *  (409 OBLIGATION_REVISION_MISMATCH). */
export const raiseIssueBody = (snapshotId: string, obligationRevisionId: string, reason: string) => ({
  assurance_snapshot_id: snapshotId, obligation_revision_id: obligationRevisionId, reason: reason.trim(),
});

/** How a failed raise is handled:
 *  uncertain    no answer (status 0 or fetch rejected), 408, 429 or 5xx: the issue may have been raised or linked
 *  idempotency  409 idempotency_conflict: this form's key was used with another request
 *  reread       404 (obligation, revision or snapshot not found) or another 409 (ISSUE_NOT_ELIGIBLE,
 *               OBLIGATION_REVISION_MISMATCH): what the dialog showed is out of date, so the dossier is read again
 *  other        any other definite refusal (403, 422 …): nothing was recorded; shown as the server gave it */
export type RaiseFailure = "uncertain" | "idempotency" | "reread" | "other";

const statusOf = (e: unknown): number | null => (e && typeof e === "object" && typeof (e as { status?: unknown }).status === "number" ? (e as { status: number }).status : null);

export function raiseIssueFailure(e: unknown): RaiseFailure {
  if (e instanceof TypeError) return "uncertain";
  const s = statusOf(e);
  if (s === null) return "other";
  if (s === 0 || s === 408 || s === 429 || s >= 500) return "uncertain";
  const d = (e as { detail?: unknown }).detail;
  if (s === 409 && !!d && typeof d === "object" && (d as { error?: unknown }).error === IDEMPOTENCY_CONFLICT) return "idempotency";
  if (s === 404 || s === 409) return "reread";
  return "other";
}

/** Whether the snapshot was computed for the obligation revision the dossier shows now. */
export const computedForCurrentRevision = (s: Pick<RaisableSnapshot, "obligation_revision_id">, currentRevisionId?: string | null) =>
  !!currentRevisionId && s.obligation_revision_id === currentRevisionId;
