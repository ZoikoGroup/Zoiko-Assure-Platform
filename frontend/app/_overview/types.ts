/* Organisation Overview: the response shapes it reads and the small pure helpers its sections share.
   Each type lists the fields the Overview uses, as the named backend handler returns them. Nothing here computes a
   figure the backend does not record, and nothing here is demonstration data. */

import type { ApiError } from "@/lib/api";

/* ------------------------------------------------------------------------------------------------ response shapes */

export type AssuranceState = "PROVEN" | "NOT_PROVEN" | "FAILING" | "REQUIRES_REVIEW" | "NOT_CURRENT" | "NO_SNAPSHOT" | "PERIOD_AMBIGUOUS";

/** One of the organisation's eight latest outbox events (`recent_events`). Events record no actor. */
export type RecentEvent = { event_type: string; aggregate_type: string; aggregate_id: string; record_seq: number; at: string };

/** A stored control evaluation, as GET /dashboard/summary and GET /controls report it (engines/control_status.view). */
export type EvaluationView = {
  evaluation_id: string; state: string; reason_codes: string[]; window_from: string; window_to: string;
  record_cutoff_seq: number; created_at: string;
};

/** Whose decision a pending approval waits on, as the decision routes decide it: DECIDE, the viewer may decide it now;
 *  AWAITING_ANOTHER_APPROVER, the viewer requested it (a requester cannot approve their own exception);
 *  AWAITING_APPROVER, the viewer's roles do not decide it. */
export type YourAction = "DECIDE" | "AWAITING_ANOTHER_APPROVER" | "AWAITING_APPROVER";

export type SummaryControl = {
  control_implementation_id: string; key: string | null; title: string | null; subject: string | null;
  state: string; reason_codes: string[]; latest_evaluation: EvaluationView | null;
};
export type SummaryOccurrence = {
  occurrence_id: string; obligation_lineage_id: string; window_from: string; due_at: string; disputed: boolean;
  key: string | null; title: string | null; subject: string | null; phase: "OVERDUE" | "DUE";
};
export type SummaryException = {
  exception_id: string; target_type: string; target_id: string; reason: string; requested_by: string | null;
  valid_from: string; valid_to: string; requested_by_you: boolean; your_action: YourAction;
};
export type SummaryCompensation = {
  compensation_id: string; obligation_lineage_id: string; primary_control_key: string; equivalence_rationale: string;
  valid_from: string; valid_to: string | null; proposed_by: string | null; proposed_by_you: boolean;
  your_action: "DECIDE" | "AWAITING_APPROVER";
};
export type SummaryIssue = {
  issue_id: string; title: string; issue_type: string; severity: string; priority: string; state: string;
  due_at: string | null; created_at: string;
};
export type SummaryFactRequest = {
  request_id: string; owner_role: string; due_at: string; status: string; created_at: string;
  fact_key: string | null; fact_label: string | null; subject: string | null;
};
export type SummaryAnomaly = { anomaly_id: string; anomaly_class: string; severity: string; created_at: string };

/** GET /dashboard/summary (backend/app/routers/dashboard.py; read or audit_read): every figure the Overview shows,
 *  counted by the database, with the most urgent records of each kind (at most `item_limit` each). Each of the five
 *  approved definitions carries the rule it counts by (`rule`). */
export type Summary = {
  as_of: { cell_id: string; record_seq: number; valid_at: string; perspective: string };
  item_limit: number;
  /** Approved rule 4: PROPOSED, IN_REVIEW and flagged ADOPTED determinations an attestation can rest on now. */
  decisions: {
    awaiting_attestation: number; proposed: number; in_review: number; flagged_for_review: number;
    not_eligible: { total: number; newer_evaluation: number; uncertain_outcome: number }; rule: string;
  };
  /** Approved rule 3: the latest valid control evaluation, not a 24-hour window. */
  controls: {
    in_force: number; not_in_force: number; needs_action: number; by_state: Record<string, number>;
    missing_evidence: number; rule: string; items: SummaryControl[];
  };
  /** Approved rule 1: missing, stale and invalid current evidence; superseded evidence excluded. */
  evidence: { gaps: number; missing: number; stale: number; invalid: number; superseded_excluded: number; rule: string };
  /** Approved rule 2: outstanding occurrences split into overdue, due and upcoming; items list overdue and due only. */
  obligation_occurrences: { outstanding: number; overdue: number; due: number; upcoming: number; rule: string; items: SummaryOccurrence[] };
  /** Approved rule 5: every pending exception and compensation, the viewer's own included, and whose decision each is. */
  approvals: {
    pending: number; awaiting_your_decision: number; awaiting_others: number;
    exceptions: { pending: number; awaiting_your_decision: number; requested_by_you: number; awaiting_others: number; items: SummaryException[] };
    compensations: { pending: number; awaiting_your_decision: number; proposed_by_you: number; awaiting_others: number; items: SummaryCompensation[] };
    rule: string;
  };
  issues: { open: number; overdue: number; by_severity: Record<string, number>; items: SummaryIssue[] };
  /** `items` is null for a role not served the fact-request list (GET /fact-requests needs `read`). */
  fact_requests: { open: number; overdue: number; items: SummaryFactRequest[] | null };
  ipe_anomalies: { undecided: number; by_severity: Record<string, number>; items: SummaryAnomaly[] };
  /** Adopted obligations by current assurance, of the period containing `as_of.valid_at`, by the rules GET /obligations
   *  uses. NO_SNAPSHOT: no snapshot of such a period; NOT_CURRENT: newer records have overtaken it; PERIOD_AMBIGUOUS:
   *  several different periods contain it. `snapshot_periods`: the periods containing today that have a snapshot. */
  assurance: {
    totals: Record<AssuranceState, number>; adopted: number; denominator_rule: string;
    snapshot_periods: {
      adopted: number; covered: number; distinct: { period_from: string; period_to: string; obligations: number }[];
      earliest: string | null; latest: string | null;
    };
  };
  entities: { entity_id: string; legal_name: string; country: string; home_cell_id: string }[];
  test_runs_by_month: { month: string; PASS: number; FAIL: number; OTHER: number }[];
  recent_events: RecentEvent[];
  language_note: string;
};

/** GET /org/tenant (backend/app/routers/core.py; read). `cells` lists every cell of the deployment, not only this
 *  organisation's: an entity's home cell is looked up in it. */
export type OrgRecord = {
  tenant: { tenant_id: string; legal_name: string; contracting_region: string; isolation_tier: string; status: string; created_at: string };
  entities: { entity_id: string; legal_name: string; country: string; home_cell_id: string; status: string }[];
  cells: { cell_id: string; region: string }[];
};

/* ------------------------------------------------------------------------------------------------ reads */

/** One read the Overview makes, as useApi reports it, and whether it was made at all: a read this person's roles are
 *  not served is never made, because every refusal is an audit record. */
export type Read<T> = { requested: boolean; data: T | null; error: ApiError | null; reload: () => void };

/** The Overview's two reads: the summary behind every figure, and the organisation record (for `read` holders). */
export type Reads = {
  summary: Read<Summary>;
  org: Read<OrgRecord>;
};

export const toRead = <T,>(requested: boolean, r: { data: T | null; error: ApiError | null; reload: () => void }): Read<T> =>
  ({ requested, data: r.data, error: r.error, reload: r.reload });

/** skipped: not made for this role · loading · denied: refused (403) · failed: any other error · ready. */
export type ReadState = "skipped" | "loading" | "denied" | "failed" | "ready";

export function stateOf(r: Read<unknown>): ReadState {
  if (!r.requested) return "skipped";
  if (r.error) return r.error.status === 403 ? "denied" : "failed";
  return r.data === null ? "loading" : "ready";
}

/** The organisation's legal entities: the organisation record's when it is read, otherwise the summary's (the same
 *  entities either way). Undefined while neither is read. */
export const entitiesOf = (r: Reads) => r.org.data?.entities ?? r.summary.data?.entities;
/** The jurisdictions (entity countries) those entities are registered in, once each. */
export const countriesOf = (entities?: { country: string }[]) => (entities ? [...new Set(entities.map((e) => e.country))].sort() : []);

/* ------------------------------------------------------------------------------------------------ wording */

export const holds = (perms: readonly string[], mine?: readonly string[]) => perms.some((p) => !!mine?.includes(p));
export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const list = (pairs: [string, number][]) => pairs.map(([k, v]) => `${v} ${k}`).join(" · ");
/** The pairs with a count, as `list` words them; "" when none has one. */
export const listSome = (pairs: [string, number][]) => list(pairs.filter(([, v]) => v > 0));
export const utcTime = (v: string) => { const t = new Date(v); return isNaN(t.getTime()) ? v : t.toISOString().slice(11, 16); };
export const sentence = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s);
export const isPast = (iso: string | null | undefined, now: number) => {
  if (!iso) return false;
  const t = Date.parse(iso);
  return !isNaN(t) && t <= now;
};

const ACRONYMS: Record<string, string> = { ai: "AI", id: "ID", ipe: "IPE" };
/** A backend code in words: "IN_REMEDIATION" → "in remediation", "evidence.package_signed" → "evidence package signed". */
export const codeWords = (code: string) =>
  code.replace(/[._]+/g, " ").trim().toLowerCase().split(" ").map((w) => ACRONYMS[w] ?? w).join(" ");
/** The recorded event type as a sentence: "exception.requested" → "Exception requested". Words only, nothing added. */
export const describeEvent = (type: string) => sentence(codeWords(type));
/** An aggregate type in words: "EvidenceArtifact" → "Evidence artifact", "IPEEvaluation" → "IPE evaluation". */
export function describeAggregate(type: string) {
  const words = type.replace(/_/g, " ").replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2").split(/\s+/).filter(Boolean);
  return words.map((w, i) => (w.length > 1 && w === w.toUpperCase() ? w : i === 0 ? sentence(w.toLowerCase()) : w.toLowerCase())).join(" ");
}
/** "2026-06" → "Jun 2026". */
export function monthLabel(m: string) {
  const [y, mo] = m.split("-").map(Number);
  if (!y || !mo) return m;
  return new Date(Date.UTC(y, mo - 1, 1)).toLocaleDateString("en-GB", { month: "short", year: "numeric", timeZone: "UTC" });
}

/** The Overview's panel surface (the application kit's card: white surface, slate hairline, both themes). */
export const PANEL = "rounded-xl border border-slate-200 bg-white shadow-[0_1px_3px_rgba(15,23,42,0.06)]";
/** A panel's heading. */
export const PANEL_TITLE = "text-[18px] font-semibold leading-7 text-slate-900";
/** An inline link in the Overview's accent, with the same hover and keyboard focus everywhere on the page. */
export const LINK = "rounded font-semibold text-teal-700 underline-offset-2 transition-colors duration-150 hover:text-teal-800 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-600";
