/* Organisation Overview: what its sections say, from GET /dashboard/summary alone. The backend counts every figure and
   applies the five approved definitions (evidence gaps, obligations due, controls needing action, decisions to attest,
   pending approvals); this module words them, orders the work and decides which of it is the signed-in person's.
   Kept apart from the components so the wording and ordering are tested directly (lib/dashboardSummary.test.mjs). */

import { reasonLabel, reasonTitle } from "@/lib/codes";
import { NOT_ASSESSED, NOT_ASSESSED_MEANING, OUT_OF_DATE, PERIOD_UNCLEAR } from "@/lib/currentAssurance";
import { fmtDate } from "@/lib/format";
import { EVIDENCE_GAPS } from "@/lib/dashboardRules";
import {
  codeWords, isPast, list, listSome, monthLabel, plural, sentence, stateOf,
  type AssuranceState, type Read, type Summary,
} from "./types";

/* ------------------------------------------------------------------------------------------------ links */

export const DECISIONS_HREF = "/applicability?state=awaiting";
export const CONTROLS_HREF = "/controls?state=attention";
export const EVIDENCE_GAPS_HREF = `/evidence?condition=${EVIDENCE_GAPS}`;
export const OBLIGATIONS_HREF = "/obligations";
export const APPROVALS_HREF = "/governance";
export const COMPENSATIONS_HREF = "/governance?tab=compensations";
export const ISSUES_HREF = "/governance?tab=issues";
export const FACTS_HREF = "/fact-requests";

/* ------------------------------------------------------------------------------------------------ key figures */

export type Tone = "bad" | "warn" | "info" | "ink";
export type Kpi = {
  key: string; label: string; hint: string; tone: Tone; href: string;
  value?: number; failed?: boolean; denied?: boolean; detail?: string;
};

/** A control state in words, for the states that need action (approved rule 3). */
export const CONTROL_STATE_WORDS: Record<string, string> = {
  FAILING: "failing", REQUIRES_REVIEW: "requires review", NO_VALID_EVALUATION: "no valid evaluation",
  NOT_EVALUATED: "not evaluated", DEGRADED: "degraded",
};
const SEVERITY_WORDS = (by: Record<string, number>) =>
  listSome(Object.entries(by).map(([k, v]): [string, number] => [codeWords(k), v]));
const criticalOrHigh = (by: Record<string, number>) => (by.CRITICAL ?? 0) + (by.HIGH ?? 0);

/** The counts of `assurance.totals` that are not an assurance state, in words. */
export const NO_STATE: Partial<Record<AssuranceState, { label: string; meaning: string }>> = {
  NOT_CURRENT: { label: OUT_OF_DATE, meaning: "Newer records have overtaken the current period's snapshot, so there is no current state until a new one is frozen." },
  NO_SNAPSHOT: { label: NOT_ASSESSED, meaning: NOT_ASSESSED_MEANING },
  PERIOD_AMBIGUOUS: { label: PERIOD_UNCLEAR, meaning: "More than one assessed period contains today, and no rule says which one is current, so there is no current state." },
};

type Decisions = Summary["decisions"];
type Approvals = Summary["approvals"];

/** The decisions an attestation can rest on now, by state (approved rule 4). */
export const decisionParts = (d: Decisions) =>
  listSome([["proposed", d.proposed], ["in review", d.in_review], ["flagged for review", d.flagged_for_review]]);
/** Why the other candidates cannot be attested yet. */
export const notEligibleParts = (d: Decisions) =>
  listSome([["with a newer evaluation", d.not_eligible.newer_evaluation], ["with an uncertain outcome", d.not_eligible.uncertain_outcome]]);

function decisionDetail(d: Decisions) {
  const eligible = d.awaiting_attestation
    ? `Eligible for attestation now: ${decisionParts(d)}.` : "No decision is eligible for attestation now.";
  const blocked = d.not_eligible.total
    ? ` Not counted, because an attestation cannot rest on them yet: ${notEligibleParts(d)}.` : "";
  return `${eligible}${blocked} ${d.rule}`;
}

/** Whose decision the pending approvals wait on (approved rule 5), in one line. */
export function approvalHint(a: Approvals) {
  if (!a.pending) return "exceptions & compensations";
  if (a.awaiting_your_decision) return `${a.awaiting_your_decision} awaiting you`;
  return "awaiting other approvers";
}

function approvalDetail(a: Approvals) {
  const x = a.exceptions, c = a.compensations;
  const own = [x.requested_by_you ? `${plural(x.requested_by_you, "exception request")} you made` : "",
    c.proposed_by_you ? `${plural(c.proposed_by_you, "compensating control")} you proposed` : ""].filter(Boolean).join(" and ");
  return `Pending, your own requests included: ${plural(x.pending, "exception request")} and ${plural(c.pending, "compensating-control proposal")}. `
    + `Awaiting your decision: ${a.awaiting_your_decision}. Awaiting another approver: ${a.awaiting_others}.`
    + `${own ? ` Of these, ${own}.` : ""}${x.requested_by_you ? " A requester cannot approve their own exception." : ""} ${a.rule}`;
}

/** Whether the summary failed to load, or was refused to this role. */
function unread(r: Read<unknown>) {
  const s = stateOf(r);
  return { failed: s === "failed" || s === "denied", denied: s === "denied" };
}

/** Every figure the Overview shows: `key`, the six that open the page, most actionable first, and `more`, its further
 *  counts. A figure that could not be read has no value (shown as "—", never as zero). */
export function keyFigures(read: Read<Summary>): { key: Kpi[]; more: Kpi[] } {
  const s = read.data;
  const st = unread(read);
  const dec = s?.decisions, ctl = s?.controls, ev = s?.evidence, iss = s?.issues, occ = s?.obligation_occurrences;
  const ap = s?.approvals, ipe = s?.ipe_anomalies, facts = s?.fact_requests, assurance = s?.assurance;
  const months = s?.test_runs_by_month ?? [];
  const runs = s ? months.reduce((a, m) => ({ PASS: a.PASS + m.PASS, FAIL: a.FAIL + m.FAIL, OTHER: a.OTHER + m.OTHER }), { PASS: 0, FAIL: 0, OTHER: 0 }) : undefined;
  const span = months.length ? `${monthLabel(months[0].month)} to ${monthLabel(months[months.length - 1].month)}` : "the last six months";
  const offStates = ctl ? Object.entries(ctl.by_state).filter(([k]) => k !== "OPERATING")
    .map(([k, v]): [string, number] => [CONTROL_STATE_WORDS[k] ?? codeWords(k), v]) : [];
  // Missing evidence is a control's (no evidence record exists), so a figure made only of it opens the controls.
  const evidenceHref = ev && ev.missing && !(ev.stale + ev.invalid) ? CONTROLS_HREF : EVIDENCE_GAPS_HREF;

  const key: Kpi[] = [
    { key: "decisions", label: "Decisions to attest", tone: "warn", href: DECISIONS_HREF,
      value: dec?.awaiting_attestation, ...st,
      hint: !dec ? "human sign-off" : decisionParts(dec) || (dec.not_eligible.total ? `${dec.not_eligible.total} not yet eligible` : "none awaiting sign-off"),
      detail: dec ? decisionDetail(dec) : undefined },
    { key: "controls", label: "Controls need action", tone: ctl?.by_state.FAILING ? "bad" : "warn", href: CONTROLS_HREF,
      value: ctl?.needs_action, ...st,
      hint: !ctl ? "latest evaluation"
        : ctl.needs_action ? `of ${ctl.in_force} in force`
        : ctl.in_force ? `all ${ctl.in_force} operating` : "no controls in force",
      detail: ctl ? `${ctl.needs_action ? `${listSome(offStates)}, of ${plural(ctl.in_force, "control")} in force.` : `None of ${plural(ctl.in_force, "control")} in force.`} ${ctl.rule}` : undefined },
    { key: "evidence", label: "Evidence gaps", tone: "warn", href: evidenceHref,
      value: ev?.gaps, ...st,
      hint: (ev && listSome([["missing", ev.missing], ["stale", ev.stale], ["invalid", ev.invalid]])) || "missing, stale or invalid",
      detail: ev ? `Missing: ${plural(ev.missing, "control")} whose latest valid evaluation found required evidence missing · `
        + `stale: ${plural(ev.stale, "evidence record")} past ${ev.stale === 1 ? "its" : "their"} validity date · invalid: ${plural(ev.invalid, "evidence record")} invalidated. `
        + `Superseded evidence is not counted (${ev.superseded_excluded}). IPE anomalies are counted separately. ${ev.rule}` : undefined },
    { key: "issues", label: "Open issues", tone: iss && criticalOrHigh(iss.by_severity) ? "bad" : "warn", href: ISSUES_HREF,
      value: iss?.open, ...st,
      hint: iss ? `${criticalOrHigh(iss.by_severity)} critical or high` : "findings in remediation",
      detail: iss ? `Open issues by severity: ${SEVERITY_WORDS(iss.by_severity) || "none"} · past their due date: ${iss.overdue}.` : undefined },
    { key: "obligations", label: "Obligations due / late", tone: occ?.overdue ? "bad" : "warn", href: OBLIGATIONS_HREF,
      value: occ ? occ.overdue + occ.due : undefined, ...st,
      hint: occ ? `${occ.overdue} overdue · ${occ.due} due` : "awaiting fulfilment",
      detail: occ ? `Outstanding obligation occurrences: ${occ.overdue} overdue (the due time has passed) · ${occ.due} due (the window is open) · `
        + `${occ.upcoming} upcoming (the window has not opened, so not counted here). ${occ.rule}` : undefined },
    { key: "approvals", label: "Approvals pending", tone: "info", href: APPROVALS_HREF,
      value: ap?.pending, ...st,
      hint: ap ? approvalHint(ap) : "awaiting a decision",
      detail: ap ? approvalDetail(ap) : undefined },
  ];

  // Further counts, listed in "More figures" below the page's opening view.
  const more: Kpi[] = [
    { key: "upcoming", label: "Upcoming obligations", hint: "window not open yet", tone: "ink", href: OBLIGATIONS_HREF,
      value: occ?.upcoming, ...st,
      detail: occ ? `Outstanding obligation occurrences whose window has not opened yet: ${occ.upcoming}. ${occ.rule}` : undefined },
    { key: "ipe", label: "IPE anomalies", tone: "info", href: "/evidence?tab=ipe",
      value: ipe?.undecided, ...st,
      hint: ipe ? (criticalOrHigh(ipe.by_severity) ? `${criticalOrHigh(ipe.by_severity)} critical or high` : "awaiting a decision") : "awaiting a decision",
      detail: ipe ? `IPE anomalies awaiting a disposition, by severity: ${SEVERITY_WORDS(ipe.by_severity) || "none"}. Not counted as evidence gaps.` : undefined },
    { key: "facts", label: "Fact requests", tone: "info", href: FACTS_HREF,
      value: facts?.open, ...st,
      hint: facts?.overdue ? `${facts.overdue} past due` : "facts needed to decide",
      detail: facts ? `Open fact requests raised by evaluations that could not decide applicability (uncertain): ${facts.open} · past due: ${facts.overdue}.` : undefined },
    { key: "adopted", label: "Adopted obligations", hint: "applicable, in scope", tone: "ink", href: OBLIGATIONS_HREF,
      value: assurance?.adopted, ...st,
      detail: assurance ? `By current assurance: ${list(Object.entries(assurance.totals).map(([k, v]): [string, number] => [NO_STATE[k as AssuranceState]?.label.toLowerCase() ?? codeWords(k), v]))}. ${assurance.denominator_rule}` : undefined },
    { key: "tests", label: "Test runs (6 months)", tone: "ink", href: "/controls",
      value: runs ? runs.PASS + runs.FAIL + runs.OTHER : undefined, ...st,
      hint: runs ? `${runs.PASS} pass · ${runs.FAIL} fail${runs.OTHER ? ` · ${runs.OTHER} other` : ""}` : "control tests",
      detail: runs ? `Control test runs recorded ${span}: ${runs.PASS} passed, ${runs.FAIL} failed or errored, ${runs.OTHER} other. Counts of runs, not a pass rate.` : undefined },
  ];
  return { key, more };
}

/* ------------------------------------------------------------------------------------------------ needs attention */

/** `due`: undefined when the kind of record has no due date, null when this record has none. `state`: a recorded state
 *  the row's words do not already give, shown as a badge. `title`: the row's tooltip when it says more than `what` (the
 *  recorded code behind words). `more`: a row standing for the records of a kind beyond those listed. */
export type WorkItem = {
  key: string; level: "high" | "medium"; what: string; detail: string; title?: string;
  state?: string; due?: string | null; overdue?: boolean; more?: boolean; href: string;
};

export const HIGH_SEVERITY = ["CRITICAL", "HIGH"];
const CONTROL_TEXT: Record<string, string> = {
  FAILING: "Control failing", REQUIRES_REVIEW: "Control requires review", NOT_EVALUATED: "Not evaluated",
  DEGRADED: "Control degraded", NO_VALID_EVALUATION: "No valid evaluation",
};
const EXCEPTION_ACTION: Record<string, string> = {
  DECIDE: "Awaiting your decision", AWAITING_ANOTHER_APPROVER: "Your request · awaiting another approver",
  AWAITING_APPROVER: "Awaiting an approver",
};

/** The summary lists at most `item_limit` records of each kind; the rest of a count is one row that opens the list. */
function addMore(items: WorkItem[], key: string, listed: number, total: number, one: string, many: string, href: string) {
  const rest = total - listed;
  if (rest > 0) items.push({ key: `${key}-more`, level: "medium", more: true, what: `${rest} more ${rest === 1 ? one : many}`, detail: "Listed where they are worked", href });
}

/** What needs someone now, from the summary's records. `roleName` words a role code (lib/roles roleLabel). */
export function workItems(s: Summary, now: number, roleName: (code: string) => string = (c) => c): WorkItem[] {
  const items: WorkItem[] = [];

  // Approved rule 2: overdue and due occurrences are listed; upcoming ones (window not open) are a figure, not work.
  const occ = s.obligation_occurrences;
  for (const o of occ.items) {
    const late = o.phase === "OVERDUE";
    items.push({ key: `occ-${o.occurrence_id}`, level: late ? "high" : "medium", overdue: late, what: o.title || o.key || "Obligation",
      detail: [`Obligation occurrence ${late ? "overdue" : "due"}`, o.subject ?? "", o.disputed ? "disputed" : "", "record fulfilment with evidence"].filter(Boolean).join(" · "),
      due: o.due_at, href: `/obligations/${encodeURIComponent(o.obligation_lineage_id)}` });
  }
  addMore(items, "occ", occ.items.length, occ.overdue + occ.due, "obligation occurrence due or overdue", "obligation occurrences due or overdue", OBLIGATIONS_HREF);

  // Approved rule 3: from each control's latest valid evaluation.
  for (const c of s.controls.items) {
    items.push({ key: `ctl-${c.control_implementation_id}`, level: c.state === "FAILING" ? "high" : "medium", what: c.title || c.key || "Control",
      detail: [CONTROL_TEXT[c.state] ?? "Not operating", c.reason_codes.includes("MISSING_EVIDENCE") ? "required evidence missing" : "", c.subject ?? ""].filter(Boolean).join(" · "),
      state: CONTROL_TEXT[c.state] ? undefined : c.state, href: `/controls/${encodeURIComponent(c.control_implementation_id)}` });
  }
  addMore(items, "ctl", s.controls.items.length, s.controls.needs_action, "control needs action", "controls need action", CONTROLS_HREF);

  for (const i of s.issues.items) {
    items.push({ key: `iss-${i.issue_id}`, level: HIGH_SEVERITY.includes(i.severity) || isPast(i.due_at, now) ? "high" : "medium",
      what: i.title, detail: `${sentence(codeWords(i.issue_type))} · ${codeWords(i.severity)} severity · ${i.priority}`,
      state: i.state, due: i.due_at, href: ISSUES_HREF });
  }
  addMore(items, "iss", s.issues.items.length, s.issues.open, "open issue", "open issues", ISSUES_HREF);

  // Approved rule 5: every pending approval, the viewer's own included, saying whose decision it is.
  const x = s.approvals.exceptions;
  for (const e of x.items) {
    items.push({ key: `exc-${e.exception_id}`, level: "medium", what: `Exception request: ${e.reason}`,
      detail: `${EXCEPTION_ACTION[e.your_action] ?? "Awaiting approval"} · ${sentence(codeWords(e.target_type))} · requested for ${fmtDate(e.valid_from)} → ${fmtDate(e.valid_to)}`,
      href: APPROVALS_HREF });
  }
  addMore(items, "exc", x.items.length, x.pending, "exception request awaiting approval", "exception requests awaiting approval", APPROVALS_HREF);
  const comp = s.approvals.compensations;
  for (const c of comp.items) {
    const whose = c.your_action === "DECIDE" ? "Awaiting your decision" : "Awaiting an approver";
    items.push({ key: `cmp-${c.compensation_id}`, level: "medium", what: `Compensating control proposed for ${c.primary_control_key}`,
      detail: `${c.proposed_by_you ? `Your proposal · ${whose.toLowerCase()}` : whose} · ${c.equivalence_rationale} · from ${fmtDate(c.valid_from)}`,
      href: COMPENSATIONS_HREF });
  }
  addMore(items, "cmp", comp.items.length, comp.pending, "compensating control awaiting approval", "compensating controls awaiting approval", COMPENSATIONS_HREF);

  // Approved rule 4: eligible decisions, and those that cannot be attested yet, which are said, never dropped.
  const dec = s.decisions;
  if (dec.awaiting_attestation || dec.not_eligible.total) {
    items.push({ key: "det", level: "medium",
      what: dec.awaiting_attestation ? `${plural(dec.awaiting_attestation, "decision")} awaiting attestation` : `${plural(dec.not_eligible.total, "decision")} not yet eligible for attestation`,
      detail: [dec.awaiting_attestation ? `Applicability determinations: ${decisionParts(dec)}` : "",
        dec.not_eligible.total ? `not yet eligible: ${notEligibleParts(dec)}` : "", "needs an authorised person"].filter(Boolean).join(" · "),
      href: DECISIONS_HREF });
  }

  const facts = s.fact_requests;
  if (facts.items) {
    for (const f of facts.items) {
      items.push({ key: `fact-${f.request_id}`, level: isPast(f.due_at, now) ? "high" : "medium", what: `Fact needed: ${f.fact_label ?? f.fact_key ?? "unnamed fact"}`,
        detail: `${f.subject ?? "Subject not recorded"} · owner ${roleName(f.owner_role)}`, state: f.status, due: f.due_at, href: FACTS_HREF });
    }
    addMore(items, "fact", facts.items.length, facts.open, "fact request open", "fact requests open", FACTS_HREF);
  } else if (facts.open) {  // the list is not served to this role: the recorded count stands in for it
    items.push({ key: "facts", level: facts.overdue ? "high" : "medium", what: `${plural(facts.open, "fact request")} open`,
      detail: `${facts.overdue ? `${facts.overdue} past due · ` : ""}Missing facts keep applicability uncertain`, href: FACTS_HREF });
  }

  for (const a of s.ipe_anomalies.items) {
    // The class is the failed check's reason code, or its check ID when it has none (engines/ipe.py): words only for a
    // Controlled Dictionary reason code, any other value exactly as recorded, and the recorded value in the tooltip.
    const what = `IPE anomaly: ${reasonLabel(a.anomaly_class)}`;
    items.push({ key: `ipe-${a.anomaly_id}`, level: HIGH_SEVERITY.includes(a.severity) ? "high" : "medium",
      what, title: `${what} · ${reasonTitle(a.anomaly_class)}`, detail: `${codeWords(a.severity)} severity · awaiting disposition · raised ${fmtDate(a.created_at)}`,
      href: "/ipe" });
  }
  addMore(items, "ipe", s.ipe_anomalies.items.length, s.ipe_anomalies.undecided, "IPE anomaly awaiting a decision", "IPE anomalies awaiting a decision", "/ipe");

  // Approved rule 1: stale and invalid current evidence (superseded excluded); missing evidence is on its control's row.
  const ev = s.evidence;
  if (ev.invalid) {
    items.push({ key: "ev-invalid", level: "high", what: `${plural(ev.invalid, "evidence record")} invalid`,
      detail: "Invalidated · cannot support current-period proof", href: EVIDENCE_GAPS_HREF });
  }
  if (ev.stale) {
    items.push({ key: "ev-stale", level: "medium", what: `${plural(ev.stale, "evidence record")} stale`,
      detail: "Past the validity date · cannot support current-period proof", href: EVIDENCE_GAPS_HREF });
  }
  return items;
}

/** Past due first, then high, then medium; within each, the earliest due date first, then records without one. The rows
 *  standing for records beyond those listed come last. */
export function ordered(items: WorkItem[], now: number) {
  const key = (i: WorkItem): [number, number] => {
    const due = i.due ? Date.parse(i.due) : NaN;
    const late = i.overdue || isPast(i.due, now);
    return [i.more ? 3 : late ? 0 : i.level === "high" ? 1 : 2, isNaN(due) ? Infinity : due];
  };
  return [...items].sort((a, b) => { const [ta, da] = key(a), [tb, db] = key(b); return ta - tb || da - db; });
}

/* ------------------------------------------------------------------------------------------------ next actions */

/** `perm`: the permission the work needs, so the component can name the roles that hold it. */
export type Action = { key: string; text: string; href: string };
export type Waiting = Action & { perm: string };

/** The work the signed-in person's roles can do now, and the work waiting on other roles, most important first.
 *  Approvals follow the server's judgement of whose decision each is (approved rule 5): the viewer's own exception
 *  requests wait on another approver, and are said to be theirs. */
export function nextActions(s: Summary, perms?: readonly string[]): { mine: Action[]; theirs: Waiting[] } {
  const has = (p: string) => !!perms?.includes(p);
  const mine: Action[] = [];
  const theirs: Waiting[] = [];
  const work = (key: string, n: number, perm: string, href: string, yours: string, others: string) => {
    if (n <= 0) return;
    if (has(perm)) mine.push({ key, text: yours, href }); else theirs.push({ key, text: others, perm, href });
  };
  const dec = s.decisions.awaiting_attestation;
  work("decisions", dec, "attest", DECISIONS_HREF, `Attest ${plural(dec, "decision")}`, `${plural(dec, "decision")} awaiting attestation`);
  const ctl = s.controls.needs_action;
  work("controls", ctl, "submit_evidence", CONTROLS_HREF, `Record test results for ${plural(ctl, "control")}`,
    `${plural(ctl, "control")} ${ctl === 1 ? "needs" : "need"} action`);
  const ev = s.evidence.stale + s.evidence.invalid;
  work("evidence", ev, "submit_evidence", EVIDENCE_GAPS_HREF, `Replace ${plural(ev, "evidence record")} that ${ev === 1 ? "is" : "are"} stale or invalid`,
    `${plural(ev, "evidence record")} stale or invalid`);
  const ipe = s.ipe_anomalies.undecided;
  work("ipe", ipe, "assurance_review", "/evidence?tab=ipe", `Decide ${plural(ipe, "IPE anomaly", "IPE anomalies")}`,
    `${plural(ipe, "IPE anomaly", "IPE anomalies")} awaiting a decision`);
  const issues = s.issues.open;
  work("issues", issues, "manage_issues", ISSUES_HREF, `Work ${plural(issues, "open issue")}`, `${plural(issues, "open issue")} in remediation`);

  const x = s.approvals.exceptions;
  if (x.awaiting_your_decision && has("approve_exception")) {
    mine.push({ key: "exceptions", text: `Decide ${plural(x.awaiting_your_decision, "exception request")}`, href: APPROVALS_HREF });
  }
  if (x.awaiting_others) {
    theirs.push({ key: "exceptions", perm: "approve_exception", href: APPROVALS_HREF,
      text: `${plural(x.awaiting_others, "exception request")} awaiting ${has("approve_exception") ? "another approver" : "approval"}${x.requested_by_you ? ` · ${x.requested_by_you} requested by you` : ""}` });
  }
  const c = s.approvals.compensations;
  if (c.awaiting_your_decision && has("approve_compensation")) {
    mine.push({ key: "compensations", href: COMPENSATIONS_HREF,
      text: `Decide ${plural(c.awaiting_your_decision, "compensating control")}${c.proposed_by_you ? ` (${c.proposed_by_you} proposed by you)` : ""}` });
  }
  if (c.awaiting_others) {
    theirs.push({ key: "compensations", perm: "approve_compensation", href: COMPENSATIONS_HREF,
      text: `${plural(c.awaiting_others, "compensating control")} awaiting approval${c.proposed_by_you ? ` · ${c.proposed_by_you} proposed by you` : ""}` });
  }

  const facts = s.fact_requests.open;
  work("facts", facts, "manage_facts", FACTS_HREF, `Provide ${plural(facts, "requested fact")}`, `${plural(facts, "fact request")} open`);
  return { mine, theirs };
}
