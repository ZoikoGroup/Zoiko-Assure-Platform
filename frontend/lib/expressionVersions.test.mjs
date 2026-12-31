// lib/expressionVersions.ts against the backend it reads. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/expressionVersions.test.mjs
// The backend source is only read: the version route and its view (routers/assurance.py, engines/satisfaction.py), the
// in-force rule, the audit record a release writes and the routes that create versions without one (engines/
// applicability.py, engines/governance.py), the audit read (routers/core.py) and the snapshot segments the dossier
// returns (engines/assurance.py) are compared with what the pages map, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  CREATION_ACTION, DOSSIER_TABS, astNodes, compareVersions, controlKeysOf, creationPath, creationRecord, currentVersion, defaultPair,
  dossierTabHref, historyHref, integrityIntact, isVersionList, latestVersion, mappingDiff, newestFirst, nodeDiff, readCompare,
  snapshotsUsing, tabFromParam, versionHref, versionStanding,
} from "./expressionVersions.ts";
import { recordState } from "./controlRecords.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/assurance.py");
const CORE = read("app/routers/core.py");
const SAT = read("app/engines/satisfaction.py");
const ENGINE = read("app/engines/assurance.py");
const APPL = read("app/engines/applicability.py");
const GOV = read("app/engines/governance.py");
const SECURITY = read("app/security.py");
const DOSSIER_PAGE = readFileSync(new URL("../app/obligations/[lineage]/page.tsx", import.meta.url), "utf8");

/** The source of a top-level Python block starting at `marker` (a class, a def, or a decorator and its def). */
function block(src, marker) {
  const start = src.indexOf(marker);
  assert.ok(start >= 0, `${marker} not found in the backend source`);
  const lines = src.slice(start).split("\n");
  let i = 0;
  if (marker.startsWith("@")) while (i < lines.length && !/^(async )?def /.test(lines[i])) i++;
  for (let depth = 0; i < lines.length; i++) {
    for (const ch of lines[i]) depth += "([{".includes(ch) ? 1 : ")]}".includes(ch) ? -1 : 0;
    if (depth === 0) break;
  }
  i++;
  while (i < lines.length && !/^\S/.test(lines[i])) i++;
  return lines.slice(0, i).join("\n");
}
/** The dict literal opening at `open`, as {key: value source}, whatever the order, line breaks or comments of its keys. */
function dictAt(src, open) {
  const out = {};
  let depth = 0, part = "";
  for (const [t] of src.slice(open).matchAll(/#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[\s\S]/g)) {
    if (t.startsWith("#")) continue;
    if ("([{".includes(t) && depth++ === 0) continue;
    if (")]}".includes(t)) depth--;
    if (depth > 1 || (depth === 1 && t !== ",")) { part += t; continue; }
    const m = part.match(/^\s*"(\w+)"\s*:\s*([\s\S]*?)\s*$/);
    if (m) out[m[1]] = m[2].replace(/\s+/g, " ");
    part = "";
    if (depth === 0) break;
  }
  return out;
}
/** The one dict literal in `src` that has all these keys: found by what it holds, not by where it stands. */
function recordWith(src, ...keys) {
  const found = [...src.matchAll(/\{/g)].map((m) => dictAt(src, m.index)).filter((d) => keys.every((k) => k in d));
  assert.equal(found.length, 1, `one record with ${keys.join(", ")} in the backend source`);
  return found[0];
}
/** A record with exactly the keys the engine writes; a key's value is its own name unless `values` gives another. */
const recordOf = (keys, values = {}) => Object.fromEntries(keys.map((k) => [k, values[k] ?? k]));

const LIST_ROUTE = block(ROUTER, '@router.get("/obligations/{lineage}/expression-versions")');
const VIEW = block(SAT, "def view(db, e: SatisfactionExpressionVersion) -> dict:");

/* ------------------------------------------------------------------ contract with the backend */

test("versions are read with the dossier read, oldest first, each marked in force now or not", () => {
  assert.match(SECURITY, /^DOSSIER_READ = \("read", "audit_read"\)/m);
  assert.match(LIST_ROUTE, /authorize\(\*DOSSIER_READ, entity=OBLIGATION\)/);
  assert.match(LIST_ROUTE, /current = satisfaction\.in_force_at\(vs, datetime\.now\(timezone\.utc\)\)/);
  assert.match(LIST_ROUTE, /\{\*\*satisfaction\.view\(ctx\.db, e\), "in_force_now": current is not None and e is current\}/);
  assert.match(block(SAT, "def versions("), /order_by\(SatisfactionExpressionVersion\.version, /);
  for (const k of ["integrity", "ast_hash_matches", "expression_version_id", "obligation_lineage_id", "version", "ast", "ast_hash", "rationale",
    "valid_from", "valid_to", "record_seq", "control_mappings", "path", "node_id", "control_key", "binding", "control_implementation_id"]) {
    assert.match(VIEW, new RegExp(`"${k}":`), k);
  }
  // There is no single-version read: the version page reads the list.
  assert.doesNotMatch(ROUTER, /@router\.get\("\/[^"]*expression-versions\/\{/);
});

test("in force = the highest version whose valid period contains the instant (the rule standing explains)", () => {
  const rule = block(SAT, "def in_force_at(");
  assert.match(rule, /ensure_utc\(v\.valid_from\) <= at and \(v\.valid_to is None or ensure_utc\(v\.valid_to\) > at\)/);
  assert.match(rule, /max\(cands, key=lambda v: v\.version\)/);
});

test("the tree is walked as the backend walks it: children, then primary and compensating", () => {
  assert.match(block(SAT, "def _nodes("), /for i, c in enumerate\(node\.get\("children"\) or \[\]\):[\s\S]*for part in \("primary", "compensating"\):/);
  assert.match(ENGINE, /^EXPRESSION_NODES = \("CONTROL", "ALL", "ANY", "K_OF_N", "COMPENSATION", "OPTIONAL_EVIDENCE", "OCCURRENCES"\)/m);
  // An authored version must give every node a node_id; node matching relies on it and refuses when it is missing.
  assert.match(block(SAT, "def metadata_problems("), /NODE_ID_REQUIRED/);
  assert.match(block(SAT, "def mapping_diff("), /"added": sorted\(set\(after\) - set\(before\)\), "retired": sorted\(set\(before\) - set\(after\)\)/);
});

test("only a release through the API writes an audit record naming the version; adoption and compensation do not", () => {
  const create = block(SAT, "def create_version(");
  assert.match(create, /audit\(db, action="satisfaction_expression\.version_created", object_type="SatisfactionExpressionVersion",\s*object_id=e\.expression_version_id, actor=ctx\.actor/);
  assert.equal(CREATION_ACTION, "satisfaction_expression.version_created");
  assert.doesNotMatch(APPL, /object_type="SatisfactionExpressionVersion"/);
  assert.doesNotMatch(GOV, /object_type="SatisfactionExpressionVersion"/);
  const route = block(CORE, '@router.get("/audit-events")');
  assert.match(route, /authorize\(\*READ\)/);
  assert.match(SECURITY, /^READ = \("read",\)/m);
  for (const f of ["action", "object_type", "object_id"]) assert.match(route, new RegExp(`if ${f}:\\n\\s+q = q\\.where\\(AuditEvent\\.${f} == ${f}\\)`), f);
  assert.match(read("app/pagination.py"), /return \{"items": items, "page": \{/);
});

test("the dossier's snapshots carry each segment's version and its leaves' control evaluations", () => {
  const dossier = block(ROUTER, '@router.get("/obligations/{lineage}")');
  assert.match(dossier, /"snapshots": snapshots/);
  assert.match(dossier, /k != "dependency_manifest"/);
  assert.match(dossier, /"expression_pins": _expression_pins\(s, by_id\)/);
  const is = (record, want) => { for (const [k, v] of Object.entries(want)) assert.equal(record[k], v, k); };
  const segment = recordWith(ENGINE, "segment_range", "leaf_evaluations");
  is(segment, { segment_range: "[a, b]", expression_version_id: "expr.expression_version_id", expression_result: 'trace["result"]', assurance_state: "state", leaf_evaluations: "leaves" });
  const leaf = recordWith(ENGINE, "control_evaluation_id", "control_state");
  is(leaf, { control_implementation_id: "ci.control_implementation_id", control_state: 'ce["state"]', reason_codes: 'ce["reason_codes"]', control_evaluation_id: 'ce.get("evaluation_id")' });
  // A key the engine keeps for itself ("_…") is taken off before the segments are stored, so no snapshot carries it.
  const [own, stored] = [true, false].map((mine) => Object.keys(segment).filter((k) => k.startsWith("_") === mine));
  for (const k of own) assert.match(block(ENGINE, "def _coalesce("), new RegExp(`s\\.pop\\("${k}"\\)`), k);

  // The segment those keys make, read by the page's own mapping: a key either side renames comes out null or unmatched.
  const range = ["2026-07-01T00:00:00Z", "2026-10-01T00:00:00Z"];
  const segments = [recordOf(stored, { segment_range: range, leaf_evaluations: [{ control_key: "C_A", ...recordOf(Object.keys(leaf)) }] })];
  assert.deepEqual(snapshotsUsing("expression_version_id", [{ snapshot_id: "s1", segments }]).map((u) => [u.snapshotId, u.pinnedOnly, u.segments]), [["s1", false, [
    { range, state: "assurance_state", leaves: [{ controlKey: "C_A", state: "control_state", evaluationId: "control_evaluation_id", controlImplementationId: "control_implementation_id" }] },
  ]]]);
});

/* ------------------------------------------------------------------ fixtures */

const ctl = (id, key, extra = {}) => ({ node_type: "CONTROL", node_id: id, control_key: key, required: true, rationale: `${key} rationale`, ...extra });
const V = (n, over = {}) => ({
  expression_version_id: `ev-${n}`, obligation_lineage_id: "lin-1", version: n, ast_hash: `h${n}`, rationale: `r${n}`,
  valid_from: "2026-01-01T00:00:00Z", valid_to: null, record_seq: 100 + n, integrity: { ast_hash_matches: true }, in_force_now: false,
  ast: { node_type: "ALL", node_id: "root", rationale: "all", children: [ctl("a", "C_A"), ctl("b", "C_B")] },
  control_mappings: [
    { path: "$.children[0]", node_id: "a", control_key: "C_A", binding: "SELECTOR", control_implementation_id: null },
    { path: "$.children[1]", node_id: "b", control_key: "C_B", binding: "SELECTOR", control_implementation_id: null },
  ],
  ...over,
});
const NOW = Date.parse("2026-11-30T12:00:00Z");

/* ------------------------------------------------------------------ history: current and historical */

test("current, latest and each version's standing, from the server's flag and the version's own period", () => {
  const vs = [V(1), V(2, { in_force_now: true }), V(3, { valid_from: "2027-01-01T00:00:00Z" }), V(4, { valid_from: "2025-01-01T00:00:00Z", valid_to: "2025-06-01T00:00:00Z" })];
  assert.equal(currentVersion(vs).version, 2);
  assert.equal(latestVersion(vs).version, 4);
  assert.deepEqual(newestFirst(vs).map((v) => v.version), [4, 3, 2, 1]);
  assert.deepEqual(vs.map((v) => v.version), [1, 2, 3, 4], "the server's list is not reordered");
  assert.deepEqual(versionStanding(vs[1], vs, NOW), { kind: "in_force" });
  assert.deepEqual(versionStanding(vs[2], vs, NOW), { kind: "scheduled", from: "2027-01-01T00:00:00Z" });
  assert.deepEqual(versionStanding(vs[3], vs, NOW), { kind: "ended", to: "2025-06-01T00:00:00Z" });
  assert.deepEqual(versionStanding(vs[0], vs, NOW), { kind: "superseded", by: 2 });
  // Nothing in force: a version whose period contains now but is not flagged is only "not in force".
  const none = [V(1)];
  assert.equal(currentVersion(none), null);
  assert.deepEqual(versionStanding(none[0], none, NOW), { kind: "not_in_force" });
  assert.equal(latestVersion([]), null);
});

test("only a list of identified versions is shown; loading, empty, malformed, error, refusal and 404 are told apart", () => {
  const is = { denied: (e) => e?.status === 403, notFound: (e) => e?.status === 404 };
  const st = (r) => recordState(r, is, isVersionList);
  assert.equal(st({ data: null, error: null, loading: true }), "loading");
  assert.equal(st({ data: [], error: null, loading: false }), "ready", "an empty list is a real answer: no versions");
  assert.equal(st({ data: [V(1)], error: null, loading: false }), "ready");
  assert.equal(st({ data: { detail: "x" }, error: null, loading: false }), "malformed");
  assert.equal(st({ data: [{ version: 1 }], error: null, loading: false }), "malformed");
  assert.equal(st({ data: [V(1)], error: { status: 500 }, loading: false }), "error");
  assert.equal(st({ data: null, error: { status: 403 }, loading: false }), "denied");
  assert.equal(st({ data: null, error: { status: 404 }, loading: false }), "notfound");
  assert.equal(integrityIntact(V(1)), true);
  assert.equal(integrityIntact(V(1, { integrity: { ast_hash_matches: false } })), false);
  assert.equal(integrityIntact(V(1, { integrity: undefined })), false, "an unreported integrity is not assumed intact");
});

/* ------------------------------------------------------------------ the expression */

test("nodes, paths and parents; referenced control keys", () => {
  const ast = { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A"), { node_type: "COMPENSATION", node_id: "comp", compensation_id: "c1",
    primary: ctl("p", "C_P"), compensating: { node_type: "ALL", node_id: "cx", children: [ctl("d", "C_D"), ctl("a2", "C_A")] } }] };
  assert.deepEqual(astNodes(ast).map((n) => [n.path, n.node.node_id, n.parentId, n.role]), [
    ["$", "root", null, "root"], ["$.children[0]", "a", "root", "child"], ["$.children[1]", "comp", "root", "child"],
    ["$.children[1].primary", "p", "comp", "primary"], ["$.children[1].compensating", "cx", "comp", "compensating"],
    ["$.children[1].compensating.children[0]", "d", "cx", "child"], ["$.children[1].compensating.children[1]", "a2", "cx", "child"],
  ]);
  assert.deepEqual(controlKeysOf(ast), ["C_A", "C_D", "C_P"]);
  assert.deepEqual(astNodes(null), []);
});

/* ------------------------------------------------------------------ comparison */

test("node differences: added, removed, changed fields and a new parent, matched by node_id", () => {
  const before = { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A"), ctl("b", "C_B"), { node_type: "ANY", node_id: "any", rationale: "x", children: [ctl("c", "C_C")] }] };
  const after = { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A", { rationale: "new reason" }), { node_type: "ANY", node_id: "any", rationale: "x", children: [ctl("c", "C_C"), ctl("b", "C_B")] }, ctl("e", "C_E")] };
  const d = nodeDiff(before, after);
  assert.equal(d.reliable, true);
  assert.deepEqual(d.added.map((n) => [n.nodeId, n.controlKey]), [["e", "C_E"]]);
  assert.deepEqual(d.removed, []);
  assert.deepEqual(d.changed.map((c) => [c.node.nodeId, c.fields.map((f) => f.field), c.moved]), [
    ["a", ["rationale"], null], ["b", [], { from: "root", to: "any" }],
  ]);
  assert.deepEqual(d.changed[0].fields[0], { field: "rationale", before: "C_A rationale", after: "new reason" });
  const r = nodeDiff(before, { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A")] });
  assert.deepEqual(r.removed.map((n) => n.nodeId).sort(), ["any", "b", "c"]);
});

test("no node comparison when nodes cannot be matched (a node without node_id, or a repeated one)", () => {
  const ok = { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A")] };
  const noId = { node_type: "ALL", children: [ctl("a", "C_A")] };
  const dup = { node_type: "ALL", node_id: "root", children: [ctl("a", "C_A"), ctl("a", "C_B")] };
  assert.deepEqual(nodeDiff(noId, ok), { reliable: false, reason: "In the earlier version a node at $ has no node_id, so its nodes cannot be matched." });
  assert.deepEqual(nodeDiff(ok, dup), { reliable: false, reason: "In the later version node_id a is used more than once, so its nodes cannot be matched." });
  assert.equal(nodeDiff(null, ok).reliable, false);
});

test("control mappings: added, retired and rebound by control key, as the backend's mapping_diff", () => {
  const sel = (k) => ({ path: "$", node_id: k, control_key: k, binding: "SELECTOR", control_implementation_id: null });
  const exact = (k, id) => ({ path: "$", node_id: k, control_key: k, binding: "EXACT", control_implementation_id: id });
  const d = mappingDiff([sel("C_A"), sel("C_B"), exact("C_C", "ci-1")], [sel("C_A"), exact("C_B", "ci-2"), exact("C_C", "ci-3"), sel("C_D")]);
  assert.deepEqual(d.added.map((m) => m.control_key), ["C_D"]);
  assert.deepEqual(d.removed, []);
  assert.deepEqual(d.rebound.map((r) => [r.controlKey, r.before[0].control_implementation_id, r.after[0].control_implementation_id]), [["C_B", null, "ci-2"], ["C_C", "ci-1", "ci-3"]]);
  assert.deepEqual(mappingDiff([sel("C_A")], []).removed.map((m) => m.control_key), ["C_A"]);
  assert.deepEqual(mappingDiff(undefined, undefined), { added: [], removed: [], rebound: [] });
});

test("a comparison uses the recorded data only, leaves it unchanged, and is refused when it would not be reliable", () => {
  const a = V(1);
  const b = V(2, { rationale: "r2", valid_from: "2026-06-01T00:00:00Z", ast: { node_type: "ALL", node_id: "root", rationale: "all", children: [ctl("a", "C_A"), ctl("b", "C_B"), ctl("c", "C_C")] },
    control_mappings: [...V(1).control_mappings, { path: "$.children[2]", node_id: "c", control_key: "C_C", binding: "SELECTOR", control_implementation_id: null }] });
  const snapshot = JSON.stringify([a, b]);
  const c = compareVersions(a, b);
  assert.equal(c.kind, "compared");
  assert.equal(c.identicalExpression, false);
  assert.deepEqual(c.metadata.map((m) => m.field), ["valid_from", "rationale"]);
  assert.deepEqual(c.mappings.added.map((m) => m.control_key), ["C_C"]);
  assert.deepEqual(c.nodes.reliable && c.nodes.added.map((n) => n.nodeId), ["c"]);
  assert.equal(JSON.stringify([a, b]), snapshot, "the versions are not modified");
  assert.equal(compareVersions(a, V(2, { ast_hash: "h1" })).identicalExpression, true);
  assert.equal(compareVersions(a, a).kind, "blocked");
  const altered = compareVersions(a, V(2, { integrity: { ast_hash_matches: false } }));
  assert.equal(altered.kind, "blocked");
  assert.match(altered.reason, /v2 does not match its recorded hash/);
});

test("the pair to compare comes from the address, earlier first; anything else compares nothing", () => {
  const vs = [V(1), V(2, { in_force_now: true }), V(3)];
  const p = (q) => new URLSearchParams(q);
  assert.deepEqual(Object.values(readCompare(p("base=ev-3&target=ev-1"), vs)).map((v) => v.version), [1, 3]);
  assert.equal(readCompare(p("base=ev-1&target=ev-1"), vs), null);
  assert.equal(readCompare(p("base=ev-1&target=other"), vs), null);
  assert.equal(readCompare(p(""), vs), null);
  assert.deepEqual(Object.values(defaultPair(vs)).map((v) => v.version), [1, 2], "the version in force and the one before it");
  assert.deepEqual(Object.values(defaultPair([V(1, { in_force_now: true }), V(2)])).map((v) => v.version), [1, 2]);
  assert.equal(defaultPair([V(1)]), null);
});

/* ------------------------------------------------------------------ use by snapshots; release record */

test("snapshots that used a version: its segments with their leaves' evaluations; pinned-only kept apart", () => {
  const snaps = [
    { snapshot_id: "s1", period_from: "2026-07-01", period_to: "2026-10-01", perspective: "AS_KNOWN_THEN", state: "PROVEN", created_at: "t1", record_cutoff_seq: 50,
      expression_pins: { pinned: ["ev-1"] },
      segments: [{ segment_range: ["2026-07-01", "2026-08-01"], expression_version_id: "ev-1", assurance_state: "PROVEN",
        leaf_evaluations: [{ control_key: "C_A", control_state: "OPERATING", control_evaluation_id: "ce-1", control_implementation_id: "ci-1" },
          { control_key: "C_B", control_state: "NOT_EVALUATED", reason_codes: ["CONTROL_NOT_IMPLEMENTED"] }] },
        { segment_range: ["2026-08-01", "2026-10-01"], expression_version_id: "ev-2", assurance_state: "GAP", leaf_evaluations: [] }] },
    { snapshot_id: "s2", expression_pins: { pinned: ["ev-1"] }, segments: [] },
    { snapshot_id: "s3", expression_pins: { pinned: ["ev-9"] }, segments: [] },
  ];
  const u = snapshotsUsing("ev-1", snaps);
  assert.deepEqual(u.map((x) => [x.snapshotId, x.pinnedOnly, x.segments.length]), [["s1", false, 1], ["s2", true, 0]]);
  assert.deepEqual(u[0].segments[0].leaves, [
    { controlKey: "C_A", state: "OPERATING", evaluationId: "ce-1", controlImplementationId: "ci-1" },
    { controlKey: "C_B", state: "NOT_EVALUATED", evaluationId: null, controlImplementationId: null },
  ]);
  assert.deepEqual(snapshotsUsing("ev-1", null), []);
  assert.deepEqual(snapshotsUsing("ev-7", snaps), []);
});

test("the release record is the audit record of that action naming that version, or none", () => {
  assert.equal(creationPath("ev 1"), "/audit-events?action=satisfaction_expression.version_created&object_type=SatisfactionExpressionVersion&object_id=ev+1&limit=5");
  const page = { items: [
    { action: "satisfaction_expression.version_created", object_id: "ev-2", actor_id: "actor-cco", recorded_at: "2026-11-30T10:00:00Z", reason: "obligation lin-1 version 2", record_seq: 102 },
    { action: "compensation.decide", object_id: "ev-1", actor_id: "actor-risk" },
  ], page: {} };
  assert.deepEqual(creationRecord(page, "ev-2"), { actorId: "actor-cco", recordedAt: "2026-11-30T10:00:00Z", reason: "obligation lin-1 version 2", recordSeq: 102 });
  assert.equal(creationRecord(page, "ev-1"), null, "another action naming the ID is not a release record");
  assert.equal(creationRecord({ detail: "x" }, "ev-2"), null);
});

/* ------------------------------------------------------------------ addresses */

test("dossier tabs in the address, version and history links", () => {
  assert.deepEqual(DOSSIER_TABS.map(([n]) => n), ["Overview", "Period assurance", "Expression & controls", "Occurrences", "Exceptions & compensation", "Legal basis", "Revisions"]);
  // The tab names are the dossier's own (app/obligations/[lineage]/page.tsx).
  assert.ok(DOSSIER_PAGE.includes(`tabs={${JSON.stringify(DOSSIER_TABS.map(([n]) => n)).replace(/,/g, ", ")}}`));
  for (const [name, slug] of DOSSIER_TABS) assert.equal(tabFromParam(slug), name);
  assert.equal(tabFromParam("nope"), "Overview");
  assert.equal(tabFromParam(null), "Overview");
  assert.equal(dossierTabHref("lin-1", "Overview"), "/obligations/lin-1");
  assert.equal(dossierTabHref("lin-1", "Expression & controls"), "/obligations/lin-1?tab=expression");
  assert.equal(historyHref("lin 1"), "/obligations/lin%201/expressions");
  assert.equal(historyHref("lin-1", { base: "ev-1", target: "ev-2" }), "/obligations/lin-1/expressions?base=ev-1&target=ev-2");
  assert.equal(versionHref("lin-1", "ev/1"), "/obligations/lin-1/expressions/ev%2F1");
});
