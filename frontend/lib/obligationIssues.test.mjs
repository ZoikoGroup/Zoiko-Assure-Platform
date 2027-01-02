// lib/obligationIssues.ts against the backend it mirrors. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/obligationIssues.test.mjs
// The backend source is only read: the request model, route guard and status codes, the issue rules, the link rule and
// the refusals are compared with backend/app/routers/assurance.py, engines/assurance.py, engines/governance.py and
// engines/idempotency.py, and the backend's own vectors (tests/test_manual_issue_creation.py) are replayed, so a change
// there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  RAISE_ISSUE_PERMISSION, RAISE_REASON_MAX, IDEMPOTENCY_CONFLICT, ENDED_ISSUE_STATES, OBLIGATION_ISSUE_RULES, obligationIssueRule,
  raisableSnapshots, initialSnapshotId, coveringIssue, raiseIssueProblems, hasProblems, raiseIssueBody, raiseIssueFailure,
  computedForCurrentRevision,
} from "./obligationIssues.ts";
import { TERMINAL_ISSUE_STATES } from "./issues.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/assurance.py");
const ASSURANCE = read("app/engines/assurance.py");
const GOV = read("app/engines/governance.py");
const IDEM = read("app/engines/idempotency.py");
const VECTORS = read("tests/test_manual_issue_creation.py");

/** The source of a top-level Python block starting at `marker` (a class, a def, or a decorator and its def): its header,
 *  which may span lines until its brackets close, and its indented body. */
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

/** The field names a pydantic model declares (`name: type`), without model_config. */
const fields = (model) => [...model.matchAll(/^ {4}(\w+)\s*:/gm)].map((m) => m[1]).filter((n) => n !== "model_config");

/** The text of a Python dict literal assigned at top level: from `NAME = {` to its closing brace. */
function dict(src, name) {
  const start = src.search(new RegExp(`^${name} = \\{`, "m"));
  assert.ok(start >= 0, `${name} not found`);
  let i = src.indexOf("{", start), depth = 0;
  const from = i;
  for (; i < src.length; i++) { if (src[i] === "{") depth++; if (src[i] === "}" && --depth === 0) break; }
  return src.slice(from, i + 1);
}

const RAISE_IN = block(ROUTER, "class IssueRaiseIn(BaseModel):");
const ROUTE = block(ROUTER, '@router.post("/obligations/{lineage}/issues", status_code=201)');
const ENGINE = block(GOV, "def raise_obligation_issue(");

/* ------------------------------------------------------------------ contract */

test("the body has exactly IssueRaiseIn's fields, which refuses unknown ones; the reason limit matches", () => {
  assert.match(RAISE_IN, /extra="forbid"/);
  assert.deepEqual(fields(RAISE_IN).sort(), ["assurance_snapshot_id", "obligation_revision_id", "reason"]);
  assert.deepEqual(Object.keys(raiseIssueBody("s", "r", "x")).sort(), fields(RAISE_IN).sort());
  const max = Number(RAISE_IN.match(/reason: str = Field\(min_length=1, max_length=(\d+)\)/)?.[1]);
  assert.equal(max, RAISE_REASON_MAX);
  for (const f of ["issue_type", "severity", "priority", "state", "owner_actor_id", "due_at", "title", "dedupe_key"]) {
    assert.ok(!(f in raiseIssueBody("s", "r", "x")), f);
  }
});

test("the route: manage_issues (any principal type), an optional Idempotency-Key, 201 created and 200 linked", () => {
  assert.match(ROUTE, new RegExp(`authorize\\("${RAISE_ISSUE_PERMISSION}"\\)`));
  assert.doesNotMatch(ROUTE, /human=True/);
  assert.match(ROUTE, /Header\(default=None, alias="Idempotency-Key"\)/);
  assert.match(ROUTE, /if not created:\n\s+response\.status_code = 200/);
  assert.match(ROUTE, /"error": "REASON_REQUIRED"/);
  assert.match(ROUTE, /obligation_lineage_id=lineage/);
});

test("the issue rules are engines/assurance.py OBLIGATION_ISSUE_RULES exactly", () => {
  const rows = [...dict(ASSURANCE, "OBLIGATION_ISSUE_RULES").matchAll(/"(\w+)": \("([^"]*)", "(\w+)", "(\w+)", "(\w+)"\)/g)];
  const backend = Object.fromEntries(rows.map((m) => [m[1], { title: m[2], issue_type: m[3], severity: m[4], priority: m[5] }]));
  assert.equal(rows.length, 3);
  assert.deepEqual(OBLIGATION_ISSUE_RULES, backend);
});

test("the issue rules agree with the backend's own vectors (RULES in test_manual_issue_creation.py)", () => {
  const rows = [...dict(VECTORS, "RULES").matchAll(/"(\w+)": \("(\w+)", "(\w+)", "(\w+)"\)/g)];
  assert.equal(rows.length, 3);
  for (const [, state, type, severity, priority] of rows) {
    assert.deepEqual(obligationIssueRule(state), { ...obligationIssueRule(state), issue_type: type, severity, priority });
  }
});

test("an issue in an ended state no longer covers its condition (governance.TERMINAL_ISSUE_STATES)", () => {
  const m = GOV.match(/^TERMINAL_ISSUE_STATES = frozenset\(\{([^}]*)\}\)/m);
  assert.ok(m, "TERMINAL_ISSUE_STATES not found");
  const backend = [...m[1].matchAll(/"(\w+)"/g)].map((x) => x[1]).sort();
  assert.deepEqual([...ENDED_ISSUE_STATES].sort(), backend);
  assert.deepEqual([...ENDED_ISSUE_STATES].sort(), [...TERMINAL_ISSUE_STATES].sort());
});

test("the link rule: dedupe key '<issue type>:<lineage>', earliest active issue first", () => {
  assert.match(ENGINE, /key = f"\{itype\}:\{obligation_lineage_id\}"/);
  assert.match(ENGINE, /Issue\.dedupe_key == key,\s*\n?\s*Issue\.state\.notin_\(sorted\(TERMINAL_ISSUE_STATES\)\)/);
  assert.match(ENGINE, /\.order_by\(Issue\.created_at, Issue\.issue_id\)\)\.scalars\(\)\.first\(\)/);
  assert.match(ENGINE, /return active, False/);
  assert.match(ENGINE, /return iss, True/);
});

test("the refusals the dialog explains are the engine's", () => {
  for (const [status, code] of [[409, "ISSUE_NOT_ELIGIBLE"], [409, "OBLIGATION_REVISION_MISMATCH"], [404, "SNAPSHOT_NOT_FOUND"], [404, "OBLIGATION_REVISION_NOT_FOUND"]]) {
    assert.match(ENGINE, new RegExp(`HTTPException\\(${status}, \\{"error": "${code}"`), code);
  }
  assert.match(ENGINE, /HTTPException\(404, "obligation not found"\)/);
  assert.match(ENGINE, /if snap\.obligation_revision_id != obligation_revision_id:/);
  assert.match(IDEM, new RegExp(`HTTPException\\(409, \\{"error": "${IDEMPOTENCY_CONFLICT}"`));
});

/* ------------------------------------------------------------------ what the dialog offers */

const S = (id, state, rev = "rev-2") => ({ snapshot_id: id, state, obligation_revision_id: rev, period_from: "2026-10-01T00:00:00Z", period_to: "2026-11-01T00:00:00Z", record_cutoff_seq: 1, created_at: "2026-11-01T00:00:00Z" });
const SNAPS = [S("s5", "PROVEN"), S("s4", "NOT_PROVEN"), S("s3", "FAILING", "rev-1"), S("s2", "NOT_EVALUATED"), S("s1", "REQUIRES_REVIEW")];

test("only FAILING, NOT_PROVEN and REQUIRES_REVIEW results are offered, in the dossier's order", () => {
  assert.deepEqual(raisableSnapshots(SNAPS).map((s) => s.snapshot_id), ["s4", "s3", "s1"]);
  assert.equal(obligationIssueRule("PROVEN"), null);
  assert.equal(obligationIssueRule(null), null);
  assert.equal(obligationIssueRule("NOT_EVALUATED"), null);
});

test("the dialog starts on the preferred snapshot when it is raisable, else on the newest raisable one", () => {
  assert.equal(initialSnapshotId(SNAPS, "s1"), "s1");
  assert.equal(initialSnapshotId(SNAPS, "s5"), "s4");  // PROVEN raises nothing
  assert.equal(initialSnapshotId(SNAPS, "gone"), "s4");
  assert.equal(initialSnapshotId(SNAPS), "s4");
  assert.equal(initialSnapshotId([S("p", "PROVEN")]), "");
  assert.equal(initialSnapshotId([]), "");
});

test("the covering issue: same type and lineage, active, earliest first", () => {
  const I = (id, key, state, created) => ({ issue_id: id, dedupe_key: key, state, created_at: created });
  const issues = [
    I("i9", "PROOF_GAP:L1", "TRIAGED", "2026-11-03T00:00:00Z"),
    I("i2", "PROOF_GAP:L1", "OPEN", "2026-11-02T00:00:00Z"),
    I("i1", "PROOF_GAP:L1", "CANCELLED", "2026-11-01T00:00:00Z"),
    I("i3", "OBLIGATION_FAILING:L1", "CLOSED", "2026-11-01T00:00:00Z"),
    I("i4", "PROOF_GAP:L2", "OPEN", "2026-10-01T00:00:00Z"),
    I("i0", "PROOF_GAP:L1", "OPEN", "2026-11-02T00:00:00Z"),
  ];
  assert.equal(coveringIssue(issues, "L1", "NOT_PROVEN").issue_id, "i0");  // tie on created_at: issue_id
  assert.equal(coveringIssue(issues, "L1", "FAILING"), null);              // only a CLOSED one
  assert.equal(coveringIssue(issues, "L1", "REQUIRES_REVIEW"), null);
  assert.equal(coveringIssue(issues, "L2", "NOT_PROVEN").issue_id, "i4");
  assert.equal(coveringIssue(issues, "L1", "PROVEN"), null);
  assert.equal(issues[0].issue_id, "i9", "the caller's list is not reordered");
});

test("validation: a snapshot, a non-blank reason, at most 2000 characters after trimming", () => {
  assert.ok(raiseIssueProblems("", "x").snapshot);
  assert.ok(raiseIssueProblems("s", "").reason);
  assert.ok(raiseIssueProblems("s", " \n\t ").reason);
  assert.ok(raiseIssueProblems("s", "x".repeat(2001)).reason);
  assert.equal(hasProblems(raiseIssueProblems("s", `  ${"x".repeat(2000)}  `)), false);
  assert.equal(hasProblems(raiseIssueProblems("s", "Remediate before the audit")), false);
  assert.deepEqual(raiseIssueBody("s1", "rev-1", "  Remediate \n"), { assurance_snapshot_id: "s1", obligation_revision_id: "rev-1", reason: "Remediate" });
});

test("failures: uncertain, idempotency, out of date (re-read), or a plain refusal", () => {
  const err = (status, detail = null) => ({ status, detail });
  for (const e of [err(0), err(408), err(429), err(500), err(503), new TypeError("Failed to fetch")]) assert.equal(raiseIssueFailure(e), "uncertain");
  assert.equal(raiseIssueFailure(err(409, { error: "idempotency_conflict", message: "This Idempotency-Key was used with a different request." })), "idempotency");
  for (const e of [err(409, { error: "ISSUE_NOT_ELIGIBLE" }), err(409, { error: "OBLIGATION_REVISION_MISMATCH" }), err(404, "obligation not found"), err(404, { error: "SNAPSHOT_NOT_FOUND" })]) assert.equal(raiseIssueFailure(e), "reread");
  for (const e of [err(403, "x"), err(422, []), err(422, { error: "REASON_REQUIRED" }), err(401), null, new Error("x")]) assert.equal(raiseIssueFailure(e), "other");
});

test("whether a snapshot was computed for the revision the dossier shows", () => {
  assert.equal(computedForCurrentRevision(S("a", "FAILING", "rev-2"), "rev-2"), true);
  assert.equal(computedForCurrentRevision(S("a", "FAILING", "rev-1"), "rev-2"), false);
  assert.equal(computedForCurrentRevision(S("a", "FAILING", "rev-1"), null), false);
});
