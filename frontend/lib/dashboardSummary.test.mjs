// T1 Dashboard API readiness: the Organisation Overview reads GET /dashboard/summary alone (plus the organisation
// record for `read` holders) and words the five approved definitions the backend counts by. app/_overview/figures.ts
// and lib/dashboardRules.ts are imported as the app imports them (an in-thread resolve hook serves "@/" and
// extensionless relative imports), so these tests exercise the real wording, ordering and filters, not a copy.
// Run: node --test "lib/**/*.test.mjs"

import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies

registerHooks({
  resolve(specifier, context, next) {
    const asTs = (base) => [`${base}.ts`, base].find((f) => existsSync(f) && statSync(f).isFile());
    if (specifier.startsWith("@/")) {
      const file = asTs(path.join(FRONTEND, specifier.slice(2)));
      if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
    }
    if (specifier.startsWith(".") && context.parentURL?.startsWith("file:") && !path.extname(specifier)) {
      const file = asTs(path.join(path.dirname(fileURLToPath(context.parentURL)), specifier));
      if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
    }
    return next(specifier, context);
  },
});
const F = await import(pathToFileURL(path.join(FRONTEND, "app", "_overview", "figures.ts")).href);
const R = await import(pathToFileURL(path.join(FRONTEND, "lib", "dashboardRules.ts")).href);

/* ------------------------------------------------------------------------------------------------------ fixtures */
const NOW = "2026-12-23T12:00:00Z";
const RULE = (n) => `Rule ${n} as the server states it.`;

/** A GET /dashboard/summary response in its served shape, with nothing outstanding. */
function summary(over = {}) {
  const base = {
    as_of: { cell_id: "eu-west-cell-a", record_seq: 120, valid_at: NOW, perspective: "CURRENT" },
    item_limit: 20,
    decisions: { awaiting_attestation: 0, proposed: 0, in_review: 0, flagged_for_review: 0,
      not_eligible: { total: 0, newer_evaluation: 0, uncertain_outcome: 0 }, rule: RULE(4) },
    controls: { in_force: 0, not_in_force: 0, needs_action: 0, missing_evidence: 0, rule: RULE(3), items: [],
      by_state: { OPERATING: 0, DEGRADED: 0, REQUIRES_REVIEW: 0, FAILING: 0, NOT_EVALUATED: 0, NO_VALID_EVALUATION: 0 } },
    evidence: { gaps: 0, missing: 0, stale: 0, invalid: 0, superseded_excluded: 0, rule: RULE(1) },
    obligation_occurrences: { outstanding: 0, overdue: 0, due: 0, upcoming: 0, rule: RULE(2), items: [] },
    approvals: { pending: 0, awaiting_your_decision: 0, awaiting_others: 0, rule: RULE(5),
      exceptions: { pending: 0, awaiting_your_decision: 0, requested_by_you: 0, awaiting_others: 0, items: [] },
      compensations: { pending: 0, awaiting_your_decision: 0, proposed_by_you: 0, awaiting_others: 0, items: [] } },
    issues: { open: 0, overdue: 0, by_severity: { CRITICAL: 0, HIGH: 0, MEDIUM: 0, LOW: 0 }, items: [] },
    fact_requests: { open: 0, overdue: 0, items: [] },
    ipe_anomalies: { undecided: 0, by_severity: { CRITICAL: 0, HIGH: 0, MEDIUM: 0, LOW: 0 }, items: [] },
    assurance: { totals: { PROVEN: 0, NOT_PROVEN: 0, FAILING: 0, REQUIRES_REVIEW: 0, NOT_CURRENT: 0, NO_SNAPSHOT: 0, PERIOD_AMBIGUOUS: 0 }, adopted: 0,
      denominator_rule: "Denominator.", snapshot_periods: { adopted: 0, covered: 0, distinct: [], earliest: null, latest: null } },
    entities: [], test_runs_by_month: [], recent_events: [], language_note: "Not a compliance claim.",
  };
  return { ...base, ...over };
}
const ready = (s) => ({ requested: true, data: s, error: null, reload() {} });
const fig = (s, key) => {
  const { key: k, more } = F.keyFigures(ready(s));
  return [...k, ...more].find((x) => x.key === key);
};
const rows = (s, roleName) => F.workItems(s, Date.parse(NOW), roleName);
const control = (id, state, reason_codes = [], extra = {}) => ({
  control_implementation_id: id, key: `C_${id}`, title: `Control ${id}`, subject: "Zoiko Europe B.V.", state, reason_codes,
  latest_evaluation: state === "NO_VALID_EVALUATION" ? null : { evaluation_id: `ev-${id}`, state, reason_codes,
    window_from: "2026-12-01T00:00:00Z", window_to: "2026-12-02T00:00:00Z", record_cutoff_seq: 100, created_at: "2026-12-02T01:00:00Z" },
  ...extra,
});

/* ------------------------------------------------------------------------------------------------ 1. evidence gaps */
test("Evidence gaps: missing, stale and invalid current evidence, superseded excluded", () => {
  const s = summary({ evidence: { gaps: 5, missing: 1, stale: 1, invalid: 3, superseded_excluded: 3, rule: RULE(1) } });
  const k = fig(s, "evidence");
  assert.equal(k.value, 5, "the server's gaps: missing + stale + invalid");
  assert.equal(k.hint, "1 missing · 1 stale · 3 invalid");
  assert.equal(k.href, "/evidence?condition=GAPS");
  assert.match(k.detail, /Superseded evidence is not counted \(3\)\./);
  assert.match(k.detail, /IPE anomalies are counted separately\./);
  assert.ok(k.detail.endsWith(RULE(1)), "the figure states its rule");
  // A figure made only of missing evidence (a control's, with no evidence record) opens the controls instead.
  assert.equal(fig(summary({ evidence: { gaps: 2, missing: 2, stale: 0, invalid: 0, superseded_excluded: 9, rule: RULE(1) } }), "evidence").href,
    "/controls?state=attention");

  // Rows: invalid (high) and stale (medium) evidence, both opening the Evidence list's gap filter; nothing for superseded.
  const ev = rows(s).filter((r) => r.key.startsWith("ev-"));
  assert.deepEqual(ev.map((r) => [r.key, r.level, r.what, r.href]), [
    ["ev-invalid", "high", "3 evidence records invalid", "/evidence?condition=GAPS"],
    ["ev-stale", "medium", "1 evidence record stale", "/evidence?condition=GAPS"],
  ]);
  assert.ok(!rows(s).some((r) => /supersed/i.test(`${r.what} ${r.detail}`)));
  // Next actions: the evidence records to replace are the stale and invalid ones (missing evidence is on its control).
  assert.deepEqual(F.nextActions(s, ["submit_evidence"]).mine.find((a) => a.key === "evidence"),
    { key: "evidence", text: "Replace 4 evidence records that are stale or invalid", href: "/evidence?condition=GAPS" });

  // The Evidence list's filter selects the same records as the server: stale or invalid, never superseded.
  const gap = (condition, lifecycle) => R.isEvidenceGap({ condition, lifecycle });
  assert.equal(R.EVIDENCE_GAPS, "GAPS");
  assert.equal(gap("STALE", "ACTIVE"), true);
  assert.equal(gap("INVALID", "INVALIDATED"), true);
  assert.equal(gap("STALE", "SUPERSEDED"), false, "superseded evidence past its validity date is not a gap");
  assert.equal(gap("CURRENT", "SUPERSEDED"), false);
  assert.equal(gap("CURRENT", "ACTIVE"), false);
  assert.equal(gap("ERASED", "ERASED"), false);
});

/* ------------------------------------------------------------------------------------------------ 2. obligations */
test("Obligations due: overdue, due and upcoming outstanding occurrences are kept apart", () => {
  const occ = (id, phase, due_at) => ({ occurrence_id: id, obligation_lineage_id: `lin/${id}`, window_from: "2026-12-01T00:00:00Z",
    due_at, disputed: id === "b", key: `O_${id}`, title: `Obligation ${id}`, subject: "Zoiko Tech UK Ltd", phase });
  const s = summary({ obligation_occurrences: { outstanding: 33, overdue: 2, due: 1, upcoming: 30, rule: RULE(2),
    items: [occ("a", "DUE", "2026-12-30T00:00:00Z"), occ("b", "OVERDUE", "2026-12-20T00:00:00Z")] } });
  const k = fig(s, "obligations");
  assert.equal(k.value, 3, "overdue + due: upcoming occurrences are not due yet");
  assert.equal(k.hint, "2 overdue · 1 due");
  assert.equal(k.tone, "bad");
  assert.match(k.detail, /2 overdue .* 1 due .* 30 upcoming \(the window has not opened, so not counted here\)/);
  assert.ok(k.detail.endsWith(RULE(2)));
  assert.equal(fig(s, "upcoming").value, 30, "upcoming occurrences are their own figure");

  const occRows = F.ordered(rows(s), Date.parse(NOW)).filter((r) => r.key.startsWith("occ"));
  assert.deepEqual(occRows.map((r) => [r.key, r.level, !!r.overdue, r.due ?? null, r.href]), [
    ["occ-b", "high", true, "2026-12-20T00:00:00Z", "/obligations/lin%2Fb"],
    ["occ-a", "medium", false, "2026-12-30T00:00:00Z", "/obligations/lin%2Fa"],
    ["occ-more", "medium", false, null, "/obligations"],
  ]);
  assert.match(occRows[0].detail, /^Obligation occurrence overdue · Zoiko Tech UK Ltd · disputed · /);
  assert.equal(occRows[2].what, "1 more obligation occurrence due or overdue", "the overdue and due beyond those listed");
  assert.ok(!occRows.some((r) => /upcoming/i.test(r.what)), "upcoming occurrences are never listed as work");
});

/* ------------------------------------------------------------------------------------------------ 3. controls */
test("Controls needing action: the latest valid evaluation, not a 24-hour window", () => {
  const items = [control("f", "FAILING"), control("n", "NO_VALID_EVALUATION"), control("m", "NOT_EVALUATED", ["MISSING_EVIDENCE"])];
  const s = summary({ controls: { in_force: 7, not_in_force: 1, needs_action: 25, missing_evidence: 1, rule: RULE(3), items,
    by_state: { OPERATING: 1, DEGRADED: 0, REQUIRES_REVIEW: 0, FAILING: 1, NOT_EVALUATED: 1, NO_VALID_EVALUATION: 4 } } });
  const k = fig(s, "controls");
  assert.equal(k.value, 25, "the server's needs_action count, never the listed items");
  assert.equal(k.hint, "of 7 in force");
  assert.equal(k.tone, "bad", "a failing control makes the figure red");
  assert.match(k.detail, /^1 failing · 1 not evaluated · 4 no valid evaluation, of 7 controls in force\. /);
  assert.ok(k.detail.endsWith(RULE(3)));
  assert.equal(fig(summary({ controls: { ...s.controls, needs_action: 0, items: [], by_state: { OPERATING: 7 } } }), "controls").hint, "all 7 operating");

  const ctl = rows(s).filter((r) => r.key.startsWith("ctl"));
  assert.deepEqual(ctl.map((r) => [r.key, r.level, r.detail, r.href]), [
    ["ctl-f", "high", "Control failing · Zoiko Europe B.V.", "/controls/f"],
    ["ctl-n", "medium", "No valid evaluation · Zoiko Europe B.V.", "/controls/n"],
    ["ctl-m", "medium", "Not evaluated · required evidence missing · Zoiko Europe B.V.", "/controls/m"],
    ["ctl-more", "medium", "Listed where they are worked", "/controls?state=attention"],
  ]);
  assert.equal(ctl[3].what, "22 more controls need action");

  // The Controls list's "Need action" is the server's needs_action, whatever the 24-hour current state says.
  assert.equal(R.controlNeedsAction({ needs_action: true, current_state: { state: "OPERATING" } }), true);
  assert.equal(R.controlNeedsAction({ needs_action: false, current_state: { state: "FAILING" } }), false);
  assert.equal(R.controlNeedsAction({ current_state: { state: "FAILING" } }), false, "no judgement served, none made");
});

/* ------------------------------------------------------------------------------------------------ 4. decisions */
test("Decisions to attest: proposed, in review and flagged adoptions eligible for attestation", () => {
  const s = summary({ decisions: { awaiting_attestation: 3, proposed: 1, in_review: 1, flagged_for_review: 1,
    not_eligible: { total: 2, newer_evaluation: 1, uncertain_outcome: 1 }, rule: RULE(4) } });
  const k = fig(s, "decisions");
  assert.equal(k.value, 3, "eligible decisions only, flagged adoptions included");
  assert.equal(k.hint, "1 proposed · 1 in review · 1 flagged for review");
  assert.equal(k.href, "/applicability?state=awaiting");
  assert.match(k.detail, /Not counted, because an attestation cannot rest on them yet: 1 with a newer evaluation · 1 with an uncertain outcome\./);
  assert.ok(k.detail.endsWith(RULE(4)));
  const row = rows(s).find((r) => r.key === "det");
  assert.equal(row.what, "3 decisions awaiting attestation");
  assert.match(row.detail, /not yet eligible: 1 with a newer evaluation · 1 with an uncertain outcome/);

  // Nothing eligible, but some are blocked: said, never dropped.
  const blocked = summary({ decisions: { ...s.decisions, awaiting_attestation: 0, proposed: 0, in_review: 0, flagged_for_review: 0 } });
  assert.equal(fig(blocked, "decisions").value, 0);
  assert.equal(fig(blocked, "decisions").hint, "2 not yet eligible");
  assert.equal(rows(blocked).find((r) => r.key === "det").what, "2 decisions not yet eligible for attestation");

  // Whose action: an attester attests; anyone else sees who can.
  assert.deepEqual(F.nextActions(s, ["attest"]).mine[0], { key: "decisions", text: "Attest 3 decisions", href: "/applicability?state=awaiting" });
  assert.deepEqual(F.nextActions(s, ["read"]).theirs[0], { key: "decisions", text: "3 decisions awaiting attestation", perm: "attest", href: "/applicability?state=awaiting" });

  // Applicability Review's "Awaiting attestation" lists every candidate the rule names.
  assert.equal(R.awaitsAttestation({ state: "PROPOSED" }), true);
  assert.equal(R.awaitsAttestation({ state: "IN_REVIEW" }), true);
  assert.equal(R.awaitsAttestation({ state: "ADOPTED", needs_review: true }), true);
  assert.equal(R.awaitsAttestation({ state: "ADOPTED", needs_review: false }), false);
  assert.equal(R.awaitsAttestation({ state: "REJECTED", needs_review: true }), false);
});

/* ------------------------------------------------------------------------------------------------ 5. approvals */
test("Pending approvals include the viewer's own requests and say whose decision each is", () => {
  const exc = (id, your_action) => ({ exception_id: id, target_type: "CONTROL_IMPLEMENTATION", target_id: "t", reason: `Reason ${id}`,
    requested_by: your_action === "AWAITING_ANOTHER_APPROVER" ? "me" : "other", valid_from: "2026-12-01T00:00:00Z",
    valid_to: "2027-01-01T00:00:00Z", requested_by_you: your_action === "AWAITING_ANOTHER_APPROVER", your_action });
  const comp = (id, your_action, proposed_by_you) => ({ compensation_id: id, obligation_lineage_id: "lin", primary_control_key: "C_MFA",
    equivalence_rationale: "Equivalent", valid_from: "2026-12-01T00:00:00Z", valid_to: null, proposed_by: proposed_by_you ? "me" : null,
    proposed_by_you, your_action });
  // A Chief Compliance Officer: approves exceptions (not their own), does not approve compensations.
  const cco = summary({ approvals: { pending: 3, awaiting_your_decision: 1, awaiting_others: 2, rule: RULE(5),
    exceptions: { pending: 2, awaiting_your_decision: 1, requested_by_you: 1, awaiting_others: 1,
      items: [exc("x1", "DECIDE"), exc("x2", "AWAITING_ANOTHER_APPROVER")] },
    compensations: { pending: 1, awaiting_your_decision: 0, proposed_by_you: 0, awaiting_others: 1, items: [comp("c1", "AWAITING_APPROVER", false)] } } });
  const k = fig(cco, "approvals");
  assert.equal(k.value, 3, "every pending approval, the viewer's own request included");
  assert.equal(k.hint, "1 awaiting you");
  assert.match(k.detail, /^Pending, your own requests included: 2 exception requests and 1 compensating-control proposal\. Awaiting your decision: 1\. Awaiting another approver: 2\. Of these, 1 exception request you made\. A requester cannot approve their own exception\. /);
  assert.ok(k.detail.endsWith(RULE(5)));
  const ap = rows(cco).filter((r) => r.key.startsWith("exc") || r.key.startsWith("cmp"));
  assert.deepEqual(ap.map((r) => [r.key, r.detail.split(" · ").slice(0, r.key === "exc-x2" ? 2 : 1).join(" · ")]), [
    ["exc-x1", "Awaiting your decision"],
    ["exc-x2", "Your request · awaiting another approver"],
    ["cmp-c1", "Awaiting an approver"],
  ]);
  // T2 (assessment item 5): an exception request opens the Exceptions tab; a compensating control, and the row for those
  // not listed, the Compensations tab.
  assert.deepEqual(ap.map((r) => [r.key, r.href]),
    [["exc-x1", "/governance"], ["exc-x2", "/governance"], ["cmp-c1", "/governance?tab=compensations"]]);
  const more = summary({ approvals: { ...cco.approvals, compensations: { ...cco.approvals.compensations, pending: 3 } } });
  assert.deepEqual(rows(more).filter((r) => r.more).map((r) => [r.key, r.href]), [["cmp-more", "/governance?tab=compensations"]]);
  const ccoNext = F.nextActions(cco, ["approve_exception", "attest", "read", "request_exception"]);
  assert.deepEqual(ccoNext.mine.find((a) => a.key === "exceptions"), { key: "exceptions", text: "Decide 1 exception request", href: "/governance" });
  assert.deepEqual(ccoNext.theirs.filter((a) => a.key === "exceptions" || a.key === "compensations"), [
    { key: "exceptions", perm: "approve_exception", href: "/governance", text: "1 exception request awaiting another approver · 1 requested by you" },
    { key: "compensations", perm: "approve_compensation", href: "/governance?tab=compensations", text: "1 compensating control awaiting approval" },
  ]);

  // A Risk Approver decides every pending compensation, their own proposal included (the server has no SoD there).
  const risk = summary({ approvals: { pending: 1, awaiting_your_decision: 1, awaiting_others: 0, rule: RULE(5),
    exceptions: { pending: 0, awaiting_your_decision: 0, requested_by_you: 0, awaiting_others: 0, items: [] },
    compensations: { pending: 1, awaiting_your_decision: 1, proposed_by_you: 1, awaiting_others: 0, items: [comp("c2", "DECIDE", true)] } } });
  assert.equal(rows(risk).find((r) => r.key === "cmp-c2").detail.split(" · ")[0], "Your proposal");
  assert.match(rows(risk).find((r) => r.key === "cmp-c2").detail, /^Your proposal · awaiting your decision · /);
  assert.deepEqual(F.nextActions(risk, ["approve_compensation", "approve_exception", "read"]).mine,
    [{ key: "compensations", href: "/governance?tab=compensations", text: "Decide 1 compensating control (1 proposed by you)" }]);

  // A Control Owner who requested an exception decides nothing: it waits on an approver, and is said to be theirs.
  const owner = summary({ approvals: { pending: 2, awaiting_your_decision: 0, awaiting_others: 2, rule: RULE(5),
    exceptions: { pending: 2, awaiting_your_decision: 0, requested_by_you: 1, awaiting_others: 2,
      items: [exc("x3", "AWAITING_ANOTHER_APPROVER"), exc("x4", "AWAITING_APPROVER")] },
    compensations: { pending: 0, awaiting_your_decision: 0, proposed_by_you: 0, awaiting_others: 0, items: [] } } });
  assert.equal(fig(owner, "approvals").value, 2);
  assert.equal(fig(owner, "approvals").hint, "awaiting other approvers");
  const ownerNext = F.nextActions(owner, ["manage_controls", "read", "request_exception", "submit_evidence"]);
  assert.deepEqual(ownerNext.mine, []);
  assert.deepEqual(ownerNext.theirs, [{ key: "exceptions", perm: "approve_exception", href: "/governance", text: "2 exception requests awaiting approval · 1 requested by you" }]);
  assert.equal(fig(summary(), "approvals").hint, "exceptions & compensations");
});

/* ------------------------------------------------------------------------------------------------ the rest */
test("open work is listed most urgent first, and a role not served fact requests gets their count", () => {
  const s = summary({
    issues: { open: 1, overdue: 1, by_severity: { CRITICAL: 0, HIGH: 0, MEDIUM: 1, LOW: 0 }, items: [{ issue_id: "i1", title: "Late issue",
      issue_type: "PROOF_GAP", severity: "MEDIUM", priority: "P2", state: "OPEN", due_at: "2026-12-01T00:00:00Z", created_at: "2026-11-01T00:00:00Z" }] },
    fact_requests: { open: 3, overdue: 1, items: [{ request_id: "f1", owner_role: "REGULATORY_ANALYST", due_at: "2027-01-02T00:00:00Z",
      status: "OPEN", created_at: NOW, fact_key: "ai.basis", fact_label: "High-risk basis", subject: "Copilot" }] },
    ipe_anomalies: { undecided: 1, by_severity: { CRITICAL: 0, HIGH: 1, MEDIUM: 0, LOW: 0 }, items: [{ anomaly_id: "a1",
      anomaly_class: "IPE_DUPLICATE_KEYS", severity: "HIGH", created_at: NOW }] },
  });
  const list = F.ordered(rows(s, (c) => `role:${c}`), Date.parse(NOW));
  assert.deepEqual(list.map((r) => r.key), ["iss-i1", "ipe-a1", "fact-f1", "fact-more"]);
  assert.equal(list.find((r) => r.key === "fact-f1").detail, "Copilot · owner role:REGULATORY_ANALYST");
  assert.equal(list.find((r) => r.key === "ipe-a1").title, "IPE anomaly: IPE duplicate keys · Recorded as IPE_DUPLICATE_KEYS");
  // An auditor is served the count, not the list (GET /fact-requests needs `read`).
  const auditor = rows(summary({ fact_requests: { open: 3, overdue: 1, items: null } }));
  assert.deepEqual(auditor.map((r) => [r.key, r.level, r.what]), [["facts", "high", "3 fact requests open"]]);
  assert.equal(fig(s, "ipe").value, 1, "IPE anomalies are their own figure");
  assert.equal(fig(s, "facts").hint, "1 past due");
  assert.deepEqual(rows(summary()), [], "nothing outstanding, nothing listed");
});

test("a summary that could not be read shows no figure, never zero", () => {
  const failed = F.keyFigures({ requested: true, data: null, error: { status: 500 }, reload() {} });
  assert.ok([...failed.key, ...failed.more].every((k) => k.value === undefined && k.failed && !k.denied));
  const denied = F.keyFigures({ requested: true, data: null, error: { status: 403 }, reload() {} });
  assert.ok([...denied.key, ...denied.more].every((k) => k.value === undefined && k.failed && k.denied));
  const loading = F.keyFigures({ requested: true, data: null, error: null, reload() {} });
  assert.ok([...loading.key, ...loading.more].every((k) => k.value === undefined && !k.failed));
  assert.deepEqual(F.keyFigures(ready(summary())).key.map((k) => [k.key, k.value]),
    [["decisions", 0], ["controls", 0], ["evidence", 0], ["issues", 0], ["obligations", 0], ["approvals", 0]]);
});

/* ------------------------------------------------------------------------------------------------ source checks */
const filesUnder = (dir) => readdirSync(path.join(FRONTEND, dir)).map((f) => `${dir}/${f}`).filter((f) => /\.tsx?$/.test(f));

test("the Overview makes one summary read (and the organisation record), not a list read per figure", () => {
  const calls = filesUnder("app/_overview").flatMap((f) => [...read(f).matchAll(/\b(?:useApi|api)\s*(?:<[^>]*>)?\s*\(\s*([^,)]+)/g)].map((m) => m[1].trim()));
  assert.deepEqual(calls.sort(), ['"/dashboard/summary"', 'orgReader ? "/org/tenant" : null']);
  const access = JSON.parse(read("lib/screen-access.json"));
  assert.deepEqual(access.panels.overview.reads, ["/dashboard/summary"]);
  assert.equal(access.panels.overview_fact_requests, undefined, "the fact-request list is no longer read by the Overview");
  // Every top-level field the Overview's Summary type names is one the backend handler returns.
  const types = read("app/_overview/types.ts");
  const shape = types.slice(types.indexOf("export type Summary = {"), types.indexOf("/** GET /org/tenant"));
  const keys = [...shape.matchAll(/^  ([a-z_]+): /gm)].map((m) => m[1]);
  assert.ok(keys.length >= 15, `found only ${keys.length} summary fields`);
  const handler = read("../backend/app/routers/dashboard.py");
  const body = handler.slice(handler.indexOf('@router.get("/dashboard/summary")'), handler.indexOf("def _decision_figures("));
  for (const k of keys) assert.ok(body.includes(`"${k}":`), `GET /dashboard/summary returns ${k}`);
});

test("the lists the figures open filter by the same approved definitions", () => {
  const CONTROLS = read("app/controls/page.tsx");
  assert.match(CONTROLS, /stateFilter === ATTENTION \? controlNeedsAction\(c\)/);
  assert.match(CONTROLS, /Need action\{data \? ` \(\$\{all\.filter\(controlNeedsAction\)\.length\}\)` : ""\}/);
  assert.doesNotMatch(CONTROLS, /stateOf\(c\) !== "OPERATING"/, "no longer the 24-hour current state");
  assert.match(CONTROLS, /<LatestEvaluation e=\{c\.latest_evaluation\} \/>/);
  const EVIDENCE = read("components/evidence/EvidenceRecords.tsx");
  assert.match(EVIDENCE, /cond === EVIDENCE_GAPS \? isEvidenceGap\(e\)/);
  assert.match(EVIDENCE, /<option value=\{EVIDENCE_GAPS\}>/);
  const DECISIONS = read("components/decisions/ApplicabilityReview.tsx");
  assert.match(DECISIONS, /\{ value: "awaiting", label: "Awaiting attestation", match: awaitsAttestation \}/);
  // Every link a figure or row opens exists as a filter on its screen.
  assert.equal(F.CONTROLS_HREF, "/controls?state=attention");
  assert.match(CONTROLS, /const ATTENTION = "attention";/);
  assert.equal(F.DECISIONS_HREF, "/applicability?state=awaiting");
  assert.equal(F.EVIDENCE_GAPS_HREF, "/evidence?condition=GAPS");
});
