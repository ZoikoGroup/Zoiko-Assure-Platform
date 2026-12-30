// T2 tab counts: the organisation pages' tabs show counts read from GET /dashboard/tab-counts (one read per page view)
// or, on an obligation dossier, from the dossier already loaded. lib/tabCounts.ts is imported as the app imports it (an
// in-thread resolve hook serves "@/" and extensionless relative imports), so these tests exercise the real rules and
// wording; the components that render them (TSX, which Node cannot load) are pinned by their source.
// Run: node --test "lib/**/*.test.mjs"

import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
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
const T = await import(pathToFileURL(path.join(FRONTEND, "lib", "tabCounts.ts")).href);

/** A GET /dashboard/tab-counts response in its served shape, with the counts given. */
const served = (counts) => ({ as_of: { cell_id: "c", record_seq: 9, valid_at: "2026-12-23T12:00:00Z", perspective: "CURRENT" },
  counts, rules: Object.fromEntries(Object.keys(counts).map((k) => [k, `Rule for ${k}.`])) });
const NOW = Date.parse("2026-12-23T12:00:00Z");
const DAY = 86_400_000;
const iso = (ms) => new Date(ms).toISOString();

/* ------------------------------------------------------------------------------------------------ what a count shows */
test("a count is shown only when it is known and above zero: never while loading, after a failure, as 0 or when left out", () => {
  const data = served({ exceptions: { pending: 2, awaiting_your_decision: 1, requested_by_you: 1, awaiting_others: 1 },
    issues: { open: 0 }, evidence_conflicts: { open: 3 } });
  assert.deepEqual(T.tabCount(data, "exceptions"), { n: 2, text: "2 awaiting approval" });
  assert.deepEqual(T.tabCount(data, "evidence_conflicts"), { n: 3, text: "3 open" });
  assert.equal(T.tabCount(data, "issues"), undefined, "a zero count is hidden");
  assert.equal(T.tabCount(data, "people"), undefined, "a section the server left out (its list is not served) shows nothing");
  assert.equal(T.tabCount(null, "exceptions"), undefined, "nothing while the read loads or after it failed");
  assert.equal(T.tabCount(undefined, "exceptions"), undefined);
  assert.equal(T.tabCount(served({ issues: { open: 1.5 } }), "issues"), undefined, "never a figure that is not a count");
  assert.equal(T.tabCount(served({ issues: { open: "4" } }), "issues"), undefined);
  assert.equal(T.tabCount(served({ issues: {} }), "issues"), undefined);
});

test("each section counts the approved figure, in words that say what it counts", () => {
  const one = served({
    exceptions: { pending: 1, awaiting_your_decision: 0, requested_by_you: 1, awaiting_others: 1 },
    compensations: { pending: 1, awaiting_your_decision: 1, proposed_by_you: 0, awaiting_others: 0 },
    issues: { open: 1 }, risk_acceptances: { in_force: 1 }, evidence_conflicts: { open: 1 }, ipe_anomalies: { undecided: 1 },
    legal_holds: { active: 1 }, decisions: { awaiting_attestation: 1, not_eligible: 4 }, obligations: { adopted: 1 },
    people: { active: 1 }, invitations: { open: 1 } });
  const words = Object.fromEntries(Object.keys(T.SECTION_COUNTS).map((s) => [s, T.tabCount(one, s)?.text]));
  assert.deepEqual(words, {
    exceptions: "1 awaiting approval", compensations: "1 awaiting approval", issues: "1 open", risk_acceptances: "1 in force",
    evidence_conflicts: "1 open", ipe_anomalies: "1 undecided", legal_holds: "1 on legal hold",
    decisions: "1 awaiting attestation", obligations: "1 adopted", people: "1 active", invitations: "1 open invitation",
  });
  // Pending approvals include the viewer's own (T1 rule 5); decisions count only those eligible (T1 rule 4).
  assert.equal(T.tabCount(one, "exceptions").n, 1);
  assert.equal(T.tabCount(one, "decisions").n, 1, "the not-eligible decisions are not in the Decisions count");
  assert.equal(T.tabCount(served({ invitations: { open: 2 } }), "invitations").text, "2 open invitations");
  assert.deepEqual(Object.keys(T.SECTION_COUNTS),
    ["exceptions", "compensations", "issues", "risk_acceptances", "evidence_conflicts", "ipe_anomalies", "legal_holds",
      "decisions", "obligations", "people", "invitations"]);
});

test("a page's counts are one read whose address does not change from render to render", () => {
  assert.equal(T.tabCountsPath(["issues", "exceptions", "issues"]), "/dashboard/tab-counts?section=exceptions&section=issues");
  assert.equal(T.tabCountsPath(["exceptions", "issues"]), T.tabCountsPath(["issues", "exceptions"]));
  assert.equal(T.tabCountsPath(["people", "invitations"]), "/dashboard/tab-counts?section=people&section=invitations");
});

/* ------------------------------------------------------------------------------------------------ which tabs count */
test("only the approved tabs have counts, and every counted tab exists", () => {
  assert.deepEqual(T.HUB_TAB_COUNTS, {
    "/evidence": { conflicts: "evidence_conflicts", ipe: "ipe_anomalies", retention: "legal_holds" },
    "/applicability": { decisions: "decisions" },
    "/obligations": { current: "obligations" },
  });
  // Evidence Records, Source Runs, Evaluation Trace, Assurance Periods, Audit & Reporting, the Regulatory Library and
  // Integrations have none (approved T2 scope).
  for (const [hub, tab] of [["/evidence", "records"], ["/evidence", "source-runs"], ["/applicability", "evaluation-trace"],
    ["/obligations", "assurance-periods"]]) assert.equal(T.HUB_TAB_COUNTS[hub][tab], undefined, `${hub} ${tab}`);
  for (const hub of ["/audit-reporting", "/regulatory-library", "/connectors"]) assert.equal(T.HUB_TAB_COUNTS[hub], undefined, hub);
  const nav = read("components/nav.ts");
  for (const [hub, tabs] of Object.entries(T.HUB_TAB_COUNTS)) {
    const start = nav.indexOf(`{ href: "${hub}", label:`, nav.indexOf("const ORG_NAV"));
    const entry = nav.slice(start, nav.indexOf('\n    { href: "', start + 1));  // the organisation entry and its tabs
    assert.ok(start > 0 && entry.includes("tabs: ["), hub);
    for (const id of Object.keys(tabs)) assert.match(entry, new RegExp(`\\{ id: "${id}", label:`), `${hub} ${id}`);
  }
  const gov = read("app/governance/page.tsx");
  assert.deepEqual(T.GOVERNANCE_TAB_COUNTS, { Exceptions: "exceptions", Compensations: "compensations", Issues: "issues", "Risk acceptances": "risk_acceptances" });
  assert.match(gov, /<Tabs id=\{tabsId\} tabs=\{\["Exceptions", "Compensations", "Issues", "Risk acceptances"\]\} value=\{tab\} onChange=\{setTab\} counts=\{counts\} \/>/,
    "the tab labels, their order and their navigation are unchanged");
});

/* ------------------------------------------------------------------------------------------------ My Work (items 1, 2) */
test("My Work counts decisions by T1 rule 4 and leaves the viewer's own exception requests out", () => {
  const data = served({ decisions: { awaiting_attestation: 3, not_eligible: 2 },
    exceptions: { pending: 5, awaiting_your_decision: 3, requested_by_you: 2, awaiting_others: 2 } });
  assert.deepEqual(T.workQueues(data), { decisions: 3, exceptions: 3 }, "eligible decisions; pending requests not your own");
  // A viewer who may not decide still sees the requests that are not theirs (the tile then says view only).
  assert.deepEqual(T.workQueues(served({ exceptions: { pending: 4, awaiting_your_decision: 0, requested_by_you: 1, awaiting_others: 4 } })),
    { decisions: undefined, exceptions: 3 });
  assert.deepEqual(T.workQueues(null), { decisions: undefined, exceptions: undefined }, "nothing while loading or after a failure");
  assert.deepEqual(T.workQueues(served({})), { decisions: undefined, exceptions: undefined }, "a section left out is unknown, not 0");
  assert.deepEqual(T.workQueues(served({ decisions: { awaiting_attestation: 0, not_eligible: 0 },
    exceptions: { pending: 1, awaiting_your_decision: 0, requested_by_you: 1, awaiting_others: 1 } })), { decisions: 0, exceptions: 0 });
});

test("My Work no longer downloads the determinations and exceptions lists to count them", () => {
  const src = read("app/fact-requests/page.tsx");
  assert.doesNotMatch(src, /useApi[^(]*\(\s*"\/applicability\/determinations"/);
  assert.doesNotMatch(src, /useApi[^(]*\(\s*"\/exceptions"/);
  assert.match(src, /const QUEUES = tabCountsPath\(\["decisions", "exceptions"\]\);/);
  assert.match(src, /const queues = workQueues\(counts\.loading \|\| counts\.error \? null : counts\.data\);/);
  assert.match(src, /value=\{queues\.decisions\}/);
  assert.match(src, /value=\{queues\.exceptions\}/);
  assert.match(src, /hint="Approve or reject; not your own requests" failed=\{!!counts\.error \|\| missing\(queues\.exceptions\)\}/);
  assert.match(src, /failed=\{!!counts\.error \|\| missing\(queues\.decisions\)\}/);
  const access = JSON.parse(read("lib/screen-access.json"));
  assert.deepEqual(access.screens["/fact-requests"].reads, ["/fact-requests", "/dashboard/tab-counts"]);
  assert.deepEqual(access.screens["/fact-requests"].perms, ["read"], "who may open My Work is unchanged");
});

/* ------------------------------------------------------------------------------------------------ the dossier */
test("a dossier's tab counts come from the dossier itself: outstanding, active or pending, and every revision", () => {
  const d = {
    obligation: { lifecycle: "ADOPTED" },
    occurrences: [{ fulfilled_at: null }, { fulfilled_at: iso(NOW - DAY) }, {}],
    exceptions: [
      { state: "APPROVED", valid_from: iso(NOW - 10 * DAY), valid_to: iso(NOW + 10 * DAY) },   // in force: counted
      { state: "APPROVED", valid_from: iso(NOW - 30 * DAY), valid_to: iso(NOW - DAY) },        // expired
      { state: "APPROVED", valid_from: iso(NOW + DAY), valid_to: iso(NOW + 10 * DAY) },        // not started
      { state: "PENDING_APPROVAL", valid_from: iso(NOW + DAY), valid_to: iso(NOW + 9 * DAY) }, // pending: counted
      { state: "REVOKED", valid_from: iso(NOW - 10 * DAY), valid_to: iso(NOW + 10 * DAY) },
      { state: "REJECTED", valid_from: iso(NOW - 10 * DAY), valid_to: iso(NOW + 10 * DAY) },
    ],
    compensations: [
      { status: "APPROVED", valid_from: iso(NOW - DAY), valid_to: null },                      // open-ended: counted
      { status: "PENDING_APPROVAL", valid_from: iso(NOW - DAY), valid_to: null },              // counted
      { status: "APPROVED", valid_from: iso(NOW - 9 * DAY), valid_to: iso(NOW) },              // ended at now (half-open)
    ],
    revisions: [{}, {}, {}],
  };
  assert.deepEqual(T.dossierTabCounts(d, NOW), {
    Occurrences: { n: 2, text: "2 outstanding" },
    "Exceptions & compensation": { n: 4, text: "4 active or awaiting approval" },
    Revisions: { n: 3, text: "3 revisions" },
  });
  // An obligation that is not adopted has nothing outstanding (T1 approved rule 2); zero counts are hidden.
  const closed = T.dossierTabCounts({ ...d, obligation: { lifecycle: "CLOSED" }, exceptions: [], compensations: [], revisions: [{}] }, NOW);
  assert.deepEqual(closed, { Occurrences: undefined, "Exceptions & compensation": undefined, Revisions: { n: 1, text: "1 revision" } });
  assert.deepEqual(T.dossierTabCounts(null, NOW), {}, "nothing before the dossier has loaded");
  const src = read("app/obligations/[lineage]/page.tsx");
  assert.match(src, /counts=\{dossierTabCounts\(d, Date\.now\(\)\)\} \/>/);
  assert.match(src, /<Tabs tabs=\{\["Overview", "Period assurance", "Expression & controls", "Occurrences", "Exceptions & compensation", "Legal basis", "Revisions"\]\}/);
  assert.doesNotMatch(src, /tab-counts/, "the dossier makes no extra read for its counts");
});

test("in force is half-open: from valid_from, until (not at) valid_to, open-ended without one", () => {
  assert.equal(T.inForce({ valid_from: iso(NOW), valid_to: null }, NOW), true);
  assert.equal(T.inForce({ valid_from: iso(NOW + 1), valid_to: null }, NOW), false);
  assert.equal(T.inForce({ valid_from: iso(NOW - DAY), valid_to: iso(NOW) }, NOW), false);
  assert.equal(T.inForce({ valid_from: iso(NOW - DAY), valid_to: iso(NOW + 1) }, NOW), true);
  assert.equal(T.inForce({ valid_from: null, valid_to: null }, NOW), false, "no start recorded: not in force");
  assert.equal(T.inForce({ valid_from: "not a time", valid_to: null }, NOW), false);
});

/* ------------------------------------------------------------------------------------------------ freshness */
test("a change made on the page asks every count shown to be read again", () => {
  const calls = [];
  const off = T.onTabCountsChanged(() => calls.push("a"));
  const offB = T.onTabCountsChanged(() => calls.push("b"));
  T.tabCountsChanged();
  off();
  T.tabCountsChanged();
  offB();
  T.tabCountsChanged();
  assert.deepEqual(calls, ["a", "b", "b"]);
  // The panels whose actions change a count signal it after the change and on their list's Refresh.
  const gov = read("app/governance/page.tsx");
  assert.equal(gov.match(/const reload = \(\) => \{ list\.reload\(\); tabCountsChanged\(\); \};/g)?.length, 3, "exceptions, compensations, risks");
  assert.match(gov, /const refresh = \(\) => \{ reload\(\); setVersion\(\(v\) => v \+ 1\); tabCountsChanged\(\); \};/);
  assert.match(read("components/EvidenceConflicts.tsx"), /const reread = async \(\) => \{ tabCountsChanged\(\); await conflicts\.reload\(\);/);
  assert.match(read("components/evidence/IpeChecks.tsx"), /reload\(\); tabCountsChanged\(\);/);
  assert.match(read("components/decisions/ApplicabilityReview.tsx"), /onDone=\{\(\) => \{ setAtt\(null\); dets\.reload\(\); evals\.reload\(\); tabCountsChanged\(\); \}\}/);
  const users = read("app/admin/users/page.tsx");
  assert.match(users, /onSent=\{\(\) => \{ setSent\(\(n\) => n \+ 1\); tabCountsChanged\(\); \}\}/);
  // (T4.10 also reads the directory's names again there: lib/actorDirectory.test.mjs.)
  assert.match(users, /onChanged=\{\(\) => \{ reload\(\); tabCountsChanged\(\);(?: \w+\(\);)* \}\}/);
  assert.match(users, /const reload = \(\) => \{ setLocal\(\(n\) => n \+ 1\); tabCountsChanged\(\); \};/);
});

/* ------------------------------------------------------------------------------------------------ the read itself */
test("the counts read is made once per page view, only for those it is served to, and shown only when it succeeded", () => {
  const hook = read("lib/useTabCounts.ts");
  assert.match(hook, /const READERS: readonly string\[\] = SCREEN_ACCESS\.panels\.tab_counts\.perms;/);
  assert.match(hook, /const path = allowed && sections\.length \? tabCountsPath\(sections\) : null;/);
  assert.match(hook, /useApi<TabCountsResponse>\(path, \[\], \{ keepOnFailure: false \}\)/, "a failed refresh never keeps an old count");
  assert.match(hook, /const known = loading \|\| error \? null : data;/, "no count while loading or after a failure");
  assert.match(hook, /useEffect\(\(\) => onTabCountsChanged\(reload\), \[reload\]\);/);
  const access = JSON.parse(read("lib/screen-access.json"));
  assert.deepEqual(access.panels.tab_counts, { reads: ["/dashboard/tab-counts"], perms: ["audit_read", "delegate_admin", "manage_role_assignments", "read"] });
  for (const screen of ["/governance", "/evidence", "/applicability", "/obligations"]) {
    assert.ok(access.screens[screen].reads.includes("/dashboard/tab-counts"), screen);
    assert.deepEqual(access.screens[screen].perms, ["audit_read", "read"], `${screen}: who may open it is unchanged`);
  }
  // The consolidated pages read their counts when they open; the page stays mounted while the tab changes.
  const hub = read("components/WorkspaceHub.tsx");
  assert.match(hub, /const counts = useHubTabCounts\(href, offered\.map\(\(t\) => t\.id\)\);\n  if \(!item\?\.tabs\) return null;/);
  assert.match(hub, /\{t\.label\}<TabCountPill count=\{counts\[t\.id\]\} on=\{on\} \/>/);
  // Team & Access: active people on the People tab, open invitations apart; nothing asked for without the directory.
  const users = read("app/admin/users/page.tsx");
  assert.match(users, /const counted: TabSection\[\] = tenant && directory \? \["people", \.\.\.\(canInvite \? \["invitations" as const\] : \[\]\)\] : \[\];/);
  assert.match(users, /counts=\{\{ \[PEOPLE\]: count\("people"\) \}\} secondaryCounts=\{\{ \[PEOPLE\]: count\("invitations"\) \}\}/);
});

test("a count is part of the tab's accessible name and is not shown when unknown or zero", () => {
  const ui = read("components/ui.tsx");
  const pill = ui.slice(ui.indexOf("export function TabCountPill"), ui.indexOf("export function Tabs("));
  assert.match(pill, /if \(!count \|\| count\.n <= 0\) return null;/);
  assert.match(pill, /<span aria-hidden="true" title=\{count\.text\}/, "the pill is decoration; its words are read instead");
  assert.match(pill, /<span className="sr-only">, \{count\.text\}<\/span>/, "read with the tab: \"Exceptions, 2 awaiting approval\"");
  assert.match(pill, /\{tone === "secondary" \? count\.text : count\.n\}/, "a second count says what it is");
  assert.match(ui, /\{t\}<TabCountPill count=\{counts\?\.\[t\]\} on=\{value === t\} \/><TabCountPill count=\{secondaryCounts\?\.\[t\]\} tone="secondary" \/>/);
});

/* ------------------------------------------------------------------------------------------------ items 3 and 4 */
test("Retention & Legal Holds shows no count until its list has loaded (assessment item 4)", () => {
  const src = read("components/evidence/RetentionAndLegalHolds.tsx");
  assert.doesNotMatch(src, /· \$\{held\.length\}|· \$\{erased\.length\}/, "never \"· 0\" while loading or after a failure");
  assert.match(src, /<ListTitle label="Active legal holds" total=\{data \? held\.length : undefined\} \/>/);
  assert.match(src, /<ListTitle label="Erased evidence" total=\{data \? erased\.length : undefined\} \/>/);
});

test("Evaluation Trace says when its list is the newest 200 rather than a total (assessment item 3)", () => {
  const src = read("components/decisions/ApplicabilityTrace.tsx");
  assert.match(src, /export const EVALUATIONS_LISTED = 200;/);
  assert.match(src, /const capped = all\.length >= EVALUATIONS_LISTED;/);
  assert.match(src, /title=\{capped \? "Newest evaluations" : "Evaluations"\}/);
  assert.match(src, /Only the newest \$\{EVALUATIONS_LISTED\} evaluations are listed, so this is not the total recorded\./);
  assert.doesNotMatch(src, /tab-counts|useTabCounts/, "no server count on this tab (approved T2 scope)");
  // The cap is the backend's: GET /applicability/evaluations returns the newest 200.
  const api = readFileSync(path.join(FRONTEND, "..", "backend", "app", "routers", "applicability.py"), "utf8").replace(/\r\n/g, "\n");
  const route = api.slice(api.indexOf('@router.get("/applicability/evaluations")'));
  assert.match(route.slice(0, route.indexOf("\n@router")), /\.limit\(200\)\)/);
});

test("the tabs left without a count by the approved scope make no counts read", () => {
  for (const file of ["components/evidence/EvidenceRecords.tsx", "components/evidence/SourceRuns.tsx",
    "components/decisions/ApplicabilityTrace.tsx", "components/obligations/AssurancePeriods.tsx"]) {
    assert.doesNotMatch(read(file), /tab-counts|useTabCounts|useHubTabCounts/, file);
  }
});
