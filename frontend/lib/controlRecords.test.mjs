// lib/controlRecords.ts against the backend it reads. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/controlRecords.test.mjs
// The backend source is only read: the routes and guards (routers/assurance.py, security.py), what they return, the
// inputs the evaluation engine stores (engines/assurance.py), the TestRun table (models.py) and how control issues name
// their evaluation (engines/governance.py) are compared with what the pages map, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  DEFAULT_DAYS, WINDOW_DAYS, controlPageHref, dependedRuns, evaluatedTests, evaluationFindings, evaluationHref, evaluationsReadingRun,
  evidenceHref, isEvaluationRecord, isMissing, isTestRunRecord, missingLinks, plainId, readControlContext, recordState, recordedStanding,
  sourceRunHref, testFlags, testRunHref, windowNow, windowStatePath,
} from "./controlRecords.ts";
import { isPlainId } from "./controlShortcut.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/assurance.py");
const ENGINE = read("app/engines/assurance.py");
const GOV = read("app/engines/governance.py");
const MODELS = read("app/models.py");
const SECURITY = read("app/security.py");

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
/** The top-level functions of `src` that `name` runs, itself included, each as its source. */
function calledFrom(src, name, seen = new Map()) {
  seen.set(name, block(src, `def ${name}(`));
  for (const [, f] of src.matchAll(/^def (\w+)\(/gm)) if (!seen.has(f) && new RegExp(`\\b${f}\\(`).test(seen.get(name))) calledFrom(src, f, seen);
  return [...seen.values()].join("\n");
}
/** A record with exactly the keys the engine writes; a key's value is its own name unless `values` gives another. */
const recordOf = (keys, values = {}) => Object.fromEntries(keys.map((k) => [k, values[k] ?? k]));
const columns = (model) => [...model.matchAll(/^ {4}(\w+)\s*:\s*Mapped\[/gm)].map((m) => m[1]);
/** The keys of the dict a route returns: `return {"a": …, "b": …}`. */
const returnKeys = (route) => [...route.slice(route.lastIndexOf("return {")).matchAll(/"(\w+)":/g)].map((m) => m[1]);

const EVAL_ROUTE = block(ROUTER, '@router.get("/control-evaluations/{control_evaluation_id}")');
const RUN_ROUTE = block(ROUTER, '@router.get("/test-runs/{test_run_id}")');
const DETAIL_ROUTE = block(ROUTER, '@router.get("/controls/{ci_id}")');
const STATE_ROUTE = block(ROUTER, '@router.get("/controls/{ci_id}/state")');
const ISSUES_ROUTE = block(ROUTER, '@router.get("/issues")');
const EVALUATE = block(ENGINE, "def evaluate_control(");

/* ------------------------------------------------------------------ contract with the backend */

test("the record routes are read with the dossier read, scoped to the control's legal entity", () => {
  assert.match(SECURITY, /^DOSSIER_READ = \("read", "audit_read"\)/m);
  assert.match(EVAL_ROUTE, /authorize\(\*DOSSIER_READ, entity=CONTROL_EVALUATION\)/);
  assert.match(RUN_ROUTE, /authorize\(\*DOSSIER_READ, entity=TEST_RUN\)/);
  assert.match(DETAIL_ROUTE, /authorize\(\*DOSSIER_READ, entity=CONTROL\)/);
  assert.match(STATE_ROUTE, /authorize\(\*DOSSIER_READ, entity=CONTROL\)/);
  assert.match(ISSUES_ROUTE, /authorize\(\*DOSSIER_READ\)/);
  assert.match(ROUTER, /def _evaluation_entity[\s\S]*?ci\.entity_id/);
});

test("the answers carry the parts the pages read, and a missing related record is flagged, not substituted", () => {
  assert.deepEqual(returnKeys(EVAL_ROUTE), ["evaluation", "implementation", "definition", "subject", "policy", "test_definitions"]);
  assert.deepEqual(returnKeys(RUN_ROUTE), ["test_run", "test_definition", "policy", "implementation", "definition", "subject"]);
  assert.match(block(ROUTER, "def _missing("), /"missing": True/);
  assert.ok(["test_run_id", "test_definition_id", "occurred_at", "window_from", "window_to", "result", "source_system", "external_status",
    "source_run_id", "evidence_ids", "detail", "record_seq"].every((c) => columns(block(MODELS, "class TestRun(Base):")).includes(c)));
  assert.ok(["evaluation_id", "control_implementation_id", "policy_version_id", "window_from", "window_to", "record_cutoff_seq", "state",
    "reason_codes", "inputs", "precedence_rule", "evaluator_version", "dependency_digest", "created_at"]
    .every((c) => columns(block(MODELS, "class ControlEvaluation(Base):")).includes(c)));
  // No step-level results exist on a run: the page says so instead of showing any.
  assert.ok(!columns(block(MODELS, "class TestRun(Base):")).some((c) => /step/.test(c)));
});

test("the inputs mapped are the ones the engine stores", () => {
  assert.match(EVALUATE, /inputs=_jsonable\(\{"tests": test_rows, "deps": deps\}\)/);
  assert.match(EVALUATE, /deps = \{"control_implementation": [^}]*"runs": \[\], "evidence": \[\]\}/);
  const testKeys = Object.keys(recordWith(EVALUATE, "test_definition_id", "runs", "evidence"));
  for (const k of ["test_definition_id", "name", "required", "primary", "ipe_required", "status", "reason_codes", "runs", "evidence", "degrades_on_fail"]) {
    assert.ok(testKeys.includes(k), k);
  }
  const runKeys = Object.keys(recordWith(EVALUATE, "test_run_id", "result"));
  for (const k of ["test_run_id", "result", "source_system", "external_status", "window"]) assert.ok(runKeys.includes(k), k);
  // An evidence row is started by one function and completed by others: every key any of them gives it.
  const engine = calledFrom(ENGINE, "evaluate_control");
  const evidenceKeys = [...Object.keys(recordWith(engine, "evidence_id", "condition")), ...[...engine.matchAll(/\brow\["(\w+)"\]\s*=(?!=)/g)].map((m) => m[1])];
  for (const k of ["evidence_id", "condition", "origin_class", "provenance_class", "ipe_result", "valid_until", "history_problem"]) assert.ok(evidenceKeys.includes(k), k);

  // The record those keys make, read by the page's own mapping: a key either side renames comes out null.
  const window = ["2026-11-01T00:00:00Z", "2026-11-30T00:00:00Z"];
  const inputs = {
    tests: [recordOf(testKeys, { required: true, primary: false, ipe_required: true, degrades_on_fail: false, reason_codes: ["COVERAGE_GAP"],
      runs: [recordOf(runKeys, { window })], evidence: [recordOf(evidenceKeys)] })],
    deps: { runs: ["run-1"], evidence: ["ev-1"] },
  };
  assert.deepEqual(evaluatedTests(inputs), { recorded: true, tests: [{
    testDefinitionId: "test_definition_id", name: "name", required: true, primary: false, ipeRequired: true, degradesOnFail: false,
    status: "status", reasonCodes: ["COVERAGE_GAP"], definition: null,
    runs: [{ testRunId: "test_run_id", result: "result", sourceSystem: "source_system", externalStatus: "external_status", window }],
    evidence: [{ evidenceId: "evidence_id", condition: "condition", originClass: "origin_class", ipeResult: "ipe_result", validUntil: "valid_until", historyProblem: "history_problem" }],
  }] });
  assert.deepEqual(dependedRuns(inputs), ["run-1"]);
});

test("the control lists its 20 most recent evaluations newest first; its window choice is accepted; /state needs a window", () => {
  assert.match(DETAIL_ROUTE, /order_by\(ControlEvaluation\.created_at\.desc\(\), ControlEvaluation\.evaluation_id\.desc\(\)\)\.limit\(20\)/);
  assert.match(DETAIL_ROUTE, /def control_detail\(ci_id: str, days: int = 30,/);
  assert.equal(DEFAULT_DAYS, 30);
  assert.match(STATE_ROUTE, /window_from: Instant \| None = None, window_to: Instant \| None = None/);
  assert.match(STATE_ROUTE, /"record_watermark": \{[^}]*"record_seq": cutoff/);
  assert.match(block(ENGINE, "def control_state_at("), /out\["evaluation_id"\] = stored\.evaluation_id if stored else None/);
});

test("a control issue names its evaluation as source ControlEvaluation", () => {
  assert.match(GOV, /source_ref_type="ControlEvaluation",\s*source_ref_id=evaluation\.evaluation_id/);
});

/* ------------------------------------------------------------------ addresses */

test("context: only a listed window and a plain dossier ID are carried; the default window is left out", () => {
  const p = (q) => new URLSearchParams(q);
  assert.deepEqual(readControlContext(p("days=90&from=lin-1")), { days: 90, from: "lin-1" });
  assert.deepEqual(readControlContext(p("days=45&from=../x")), { days: null, from: null });
  assert.deepEqual(readControlContext(p("days=1e2")), { days: null, from: null });
  assert.deepEqual(WINDOW_DAYS, [7, 30, 90, 180]);
  assert.equal(controlPageHref("ci-1", { days: 30, from: null }), "/controls/ci-1");
  assert.equal(controlPageHref("ci-1", { days: 7, from: "lin-1" }), "/controls/ci-1?from=lin-1&days=7");
  assert.equal(evaluationHref("ci-1", "ev 1", { days: null, from: null }), "/controls/ci-1/evaluations/ev%201");
  assert.equal(testRunHref("ci-1", "run-1", { days: 180, from: "lin-1" }), "/controls/ci-1/test-runs/run-1?from=lin-1&days=180");
  assert.equal(evidenceHref("ev-1"), "/evidence/ev-1");
  assert.equal(evidenceHref("../x"), null);
  assert.equal(sourceRunHref("sr-1"), "/ipe/sr-1");
  assert.equal(sourceRunHref(null), null);
  assert.equal(windowStatePath("ci-1", "2026-11-01T00:00:00Z", "2026-11-30T00:00:00Z"),
    "/controls/ci-1/state?window_from=2026-11-01T00%3A00%3A00Z&window_to=2026-11-30T00%3A00%3A00Z");
  for (const v of ["a", "ci-1", "C_KEY", "x.y", "..", "a..b", ".a", "-a", "a/b", "", null, 3, "a".repeat(129)]) assert.equal(plainId(v), isPlainId(v), String(v));
});

/* ------------------------------------------------------------------ page states */

test("a record page tells refusal, not found, failure, a wrong answer and loading apart", () => {
  const is = { denied: (e) => e?.status === 403, notFound: (e) => e?.status === 404 };
  const ok = { evaluation: { evaluation_id: "e1" } };
  assert.equal(recordState({ data: null, error: { status: 403 }, loading: false }, is, isEvaluationRecord), "denied");
  assert.equal(recordState({ data: null, error: { status: 404 }, loading: false }, is, isEvaluationRecord), "notfound");
  assert.equal(recordState({ data: ok, error: { status: 503 }, loading: false }, is, isEvaluationRecord), "error", "a failed refresh is never shown as the record");
  assert.equal(recordState({ data: null, error: null, loading: true }, is, isEvaluationRecord), "loading");
  assert.equal(recordState({ data: null, error: null, loading: false }, is, isEvaluationRecord), "idle");
  assert.equal(recordState({ data: { detail: "x" }, error: null, loading: false }, is, isEvaluationRecord), "malformed");
  assert.equal(recordState({ data: ok, error: null, loading: false }, is, isEvaluationRecord), "ready");
  assert.equal(isTestRunRecord({ test_run: { test_run_id: "r1" } }), true);
  assert.equal(isTestRunRecord({ test_run: {} }), false);
});

/* ------------------------------------------------------------------ an evaluation's inputs */

const INPUTS = {
  tests: [{
    test_definition_id: "td-1", name: "MFA coverage", required: true, primary: true, ipe_required: false, degrades_on_fail: false,
    status: "OK", reason_codes: [], runs: [{ test_run_id: "run-1", result: "PASS", source_system: "okta", external_status: null, window: ["2026-11-01T00:00:00Z", "2026-11-30T00:00:00Z"] }],
    evidence: [{ evidence_id: "ev-1", condition: "CURRENT", origin_class: "CONNECTOR", provenance_class: "SYSTEM", ipe_result: null, valid_until: "2027-01-01T00:00:00Z" },
      { evidence_id: "ev-2", condition: null, origin_class: "HUMAN_UPLOAD", history_problem: "EVIDENCE_HISTORY_UNRESOLVED" }],
  }, {
    test_definition_id: "td-2", name: "Access review", required: false, status: "UNKNOWN", reason_codes: ["TEST_NOT_RUN"], runs: [], evidence: [],
  }],
  deps: { control_implementation: "ci-1", policy: "pol-1", runs: ["run-1"], evidence: ["ev-1"] },
};

test("an evaluation's tests are mapped as recorded, with the policy's definitions joined in", () => {
  const { recorded, tests } = evaluatedTests(INPUTS, [{ test_definition_id: "td-1", source_class: "CONNECTOR", cadence_days: 30, criterion: { op: "EQ" } }]);
  assert.equal(recorded, true);
  assert.equal(tests.length, 2);
  assert.deepEqual(tests[0].runs, [{ testRunId: "run-1", result: "PASS", sourceSystem: "okta", externalStatus: null, window: ["2026-11-01T00:00:00Z", "2026-11-30T00:00:00Z"] }]);
  assert.deepEqual(tests[0].evidence[1], { evidenceId: "ev-2", condition: null, originClass: "HUMAN_UPLOAD", ipeResult: null, validUntil: null, historyProblem: "EVIDENCE_HISTORY_UNRESOLVED" });
  assert.deepEqual(tests[0].definition, { sourceClass: "CONNECTOR", cadenceDays: 30, criterion: { op: "EQ" } });
  assert.deepEqual([tests[1].status, tests[1].reasonCodes, tests[1].runs, tests[1].definition], ["UNKNOWN", ["TEST_NOT_RUN"], [], null]);
  // A flag the record does not state is not assumed.
  assert.deepEqual([tests[1].primary, tests[1].ipeRequired], [null, null]);
  assert.deepEqual(testFlags(tests[0]), ["required", "primary"]);
  assert.deepEqual(testFlags(tests[1]), ["optional"]);
  assert.deepEqual(testFlags({ required: null, primary: null, ipeRequired: true, degradesOnFail: true }), ["IPE required", "degrades on fail"]);
});

test("inputs in another form are reported as not readable, never guessed", () => {
  for (const bad of [null, {}, { tests: "x" }, [], "inputs"]) assert.deepEqual(evaluatedTests(bad), { recorded: false, tests: [] });
  const { tests } = evaluatedTests({ tests: [null, { runs: [{ window: ["a"] }, 7], evidence: "x" }] });
  assert.equal(tests.length, 1);
  assert.deepEqual([tests[0].name, tests[0].status, tests[0].runs[0].window, tests[0].runs.length, tests[0].evidence], ["Unnamed test", null, null, 1, []]);
});

test("the runs an evaluation depended on come from deps.runs, else from its tests", () => {
  assert.deepEqual(dependedRuns(INPUTS), ["run-1"]);
  assert.deepEqual(dependedRuns({ tests: INPUTS.tests }), ["run-1"]);
  assert.deepEqual(dependedRuns(null), []);
  const recent = [{ evaluation_id: "e2", created_at: "b", state: "OPERATING", inputs: { deps: { runs: ["run-9"] } } }, { evaluation_id: "e1", created_at: "a", state: "OPERATING", inputs: INPUTS }];
  assert.deepEqual(evaluationsReadingRun("run-1", recent).map((e) => e.evaluation_id), ["e1"]);
  assert.deepEqual(evaluationsReadingRun("run-1", null), []);
});

/* ------------------------------------------------------------------ current or historical */

test("latest, earlier or not known, from the control's recorded list only", () => {
  const me = { evaluation_id: "e1", created_at: "2026-11-30T10:00:00Z" };
  assert.deepEqual(recordedStanding(me, [{ evaluation_id: "e1", created_at: me.created_at, state: "OPERATING" }]), { kind: "latest" });
  assert.deepEqual(recordedStanding(me, [{ evaluation_id: "e2", created_at: "2026-11-30T11:00:00Z", state: "FAILING" }]),
    { kind: "superseded", latest: { evaluationId: "e2", createdAt: "2026-11-30T11:00:00Z", state: "FAILING" } });
  assert.deepEqual(recordedStanding(me, [{ evaluation_id: "e2", created_at: me.created_at, state: "OPERATING" }]), { kind: "unknown" }, "same instant: no order claimed");
  assert.deepEqual(recordedStanding(me, []), { kind: "unknown" });
  assert.deepEqual(recordedStanding(me, null), { kind: "unknown" });
});

test("the same window derived now is compared by state and reason codes (order ignored)", () => {
  const e = { state: "REQUIRES_REVIEW", reason_codes: ["SOURCE_CONFLICT", "TEST_FAIL"] };
  assert.deepEqual(windowNow(e, { state: "REQUIRES_REVIEW", reason_codes: ["TEST_FAIL", "SOURCE_CONFLICT"], record_watermark: { record_seq: 140 }, evaluation_id: null }),
    { kind: "same", state: "REQUIRES_REVIEW", reasonCodes: ["TEST_FAIL", "SOURCE_CONFLICT"], recordSeq: 140, storedId: null });
  assert.equal(windowNow(e, { state: "OPERATING", reason_codes: [], record_watermark: { record_seq: 141 }, evaluation_id: "e9" }).kind, "different");
  assert.equal(windowNow(e, { state: "REQUIRES_REVIEW", reason_codes: ["SOURCE_CONFLICT"] }).kind, "different");
  assert.deepEqual(windowNow(e, { state: null, configuration_error: { message: "policy invalid" } }), { kind: "unavailable", message: "policy invalid" });
  assert.deepEqual(windowNow(e, "x"), { kind: "unavailable", message: null });
});

/* ------------------------------------------------------------------ related records */

test("a test run's unfollowable links are named in chain order", () => {
  assert.deepEqual(missingLinks({ test_definition: { name: "x" }, policy: { version: 1 }, implementation: { control_implementation_id: "c" } }), []);
  assert.deepEqual(missingLinks({ test_definition: { test_definition_id: "td", missing: true }, policy: null, implementation: null }), ["test definition"]);
  assert.deepEqual(missingLinks({ test_definition: { name: "x" }, policy: { policy_version_id: "p", missing: true }, implementation: null }), ["test policy version"]);
  assert.deepEqual(missingLinks({ test_definition: { name: "x" }, policy: { version: 1 }, implementation: { missing: true } }), ["control implementation"]);
  assert.equal(isMissing(null), true);
  assert.equal(isMissing({ a: 1 }), false);
});

test("findings are the issues whose source is this evaluation", () => {
  const issues = [
    { issue_id: "i1", title: "a", issue_type: "CONTROL_FAILING", state: "OPEN", source_ref_type: "ControlEvaluation", source_ref_id: "e1" },
    { issue_id: "i2", title: "b", issue_type: "CONTROL_REVIEW", state: "OPEN", source_ref_type: "ControlEvaluation", source_ref_id: "e2" },
    { issue_id: "i3", title: "c", issue_type: "OBLIGATION_GAP", state: "OPEN", source_ref_type: "AssuranceSnapshot", source_ref_id: "e1" },
  ];
  assert.deepEqual(evaluationFindings("e1", issues).map((i) => i.issue_id), ["i1"]);
  assert.deepEqual(evaluationFindings("e1", null), []);
});
