// lib/evidenceConflicts.ts against the backend it mirrors. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/evidenceConflicts.test.mjs
// The backend source is only read: the request models, route guards, lifecycle statuses, event types and error codes
// are compared with backend/app/routers/evidence.py, engines/governance.py, engines/idempotency.py and security.py, so a
// change there fails here; the backend's own refusal vectors (tests/test_evidence_conflict_integrity.py) are replayed
// against the form checks.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  OPEN, RESOLVED, BASELINE, RAISE_PERMISSION, RESOLVE_PERMISSION, RESOLVE_REQUIRES_HUMAN, LIST_READ_PERMISSIONS, IDEMPOTENCY_CONFLICT,
  STATUS_FILTERS, isStatusFilter, statusCounts, filterConflicts, openMemberIds, raiseProblems, hasProblems, openBody,
  resolveProblem, resolveBody, newRequestKey, outcomeUnknown, isIdempotencyConflict, raiseRefusalText, resolveRefusalText,
  resolutionCheck, conflictEventTitle, conflictEventReasonLabel, isMigrationBaseline, lifecycleEvents,
} from "./evidenceConflicts.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/evidence.py");
const GOV = read("app/engines/governance.py");
const IDEM = read("app/engines/idempotency.py");
const SECURITY = read("app/security.py");
const BACKEND_TESTS = read("tests/test_evidence_conflict_integrity.py");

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
function fields(model) {
  return [...model.matchAll(/^ {4}(\w+)\s*:/gm)].map((m) => m[1]).filter((n) => n !== "model_config");
}

const OPEN_ROUTE = block(ROUTER, '@router.post("/evidence-conflicts")');
const RESOLVE_ROUTE = block(ROUTER, '@router.post("/evidence-conflicts/{conflict_id}/resolve")');
const EVENTS_ROUTE = block(ROUTER, '@router.get("/evidence-conflicts/{conflict_id}/events")');
const LIST_ROUTE = block(ROUTER, '@router.get("/evidence-conflicts")');
const CONFLICT_IN = block(ROUTER, "class ConflictIn(BaseModel):");
const RESOLVE_IN = block(ROUTER, "class ConflictResolveIn(BaseModel):");

/* ------------------------------------------------------------------ contract with the backend */

test("the open body has exactly ConflictIn's fields, and ConflictIn refuses unknown fields", () => {
  assert.match(CONFLICT_IN, /extra="forbid"/);
  assert.deepEqual(Object.keys(openBody(["a"], "d")).sort(), fields(CONFLICT_IN).sort());
  assert.deepEqual(fields(CONFLICT_IN).sort(), ["description", "member_evidence_ids"]);
  assert.match(CONFLICT_IN, /member_evidence_ids: list\[str\] = Field\(min_length=1\)/, "at least one member");
  assert.match(OPEN_ROUTE, /def open_conflict\(body: ConflictIn,/);
});

test("the resolve body is exactly ConflictResolveIn's single field: no successor, authority or disposition code", () => {
  assert.match(RESOLVE_IN, /extra="forbid"/);
  assert.deepEqual(fields(RESOLVE_IN), ["reason"]);
  assert.deepEqual(Object.keys(resolveBody("x")), ["reason"]);
  for (const f of ["successor_evidence_id", "authority", "disposition_code", "authoritative_evidence_id"]) {
    assert.ok(!fields(RESOLVE_IN).includes(f), f);
    assert.ok(!(f in resolveBody("x")), f);
  }
  assert.match(RESOLVE_ROUTE, /def resolve_conflict\(conflict_id: str, body: ConflictResolveIn,/);
});

test("the route guards are the permissions this UI checks", () => {
  assert.match(OPEN_ROUTE, new RegExp(`authorize\\("${RAISE_PERMISSION}"\\)`));
  assert.match(RESOLVE_ROUTE, new RegExp(`authorize\\("${RESOLVE_PERMISSION}", human=True\\)`));
  assert.equal(RESOLVE_REQUIRES_HUMAN, true);
  assert.match(LIST_ROUTE, /authorize\(\*DOSSIER_READ\)/);
  assert.match(EVENTS_ROUTE, /authorize\(\*DOSSIER_READ\)/);
  const dossier = SECURITY.match(/^DOSSIER_READ = \(([^)]*)\)/m);
  assert.ok(dossier, "DOSSIER_READ not found");
  assert.deepEqual([...dossier[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [...LIST_READ_PERMISSIONS]);
});

test("only opening takes an Idempotency-Key; resolving takes none", () => {
  assert.match(OPEN_ROUTE, /Header\(default=None, alias="Idempotency-Key"\)/);
  assert.doesNotMatch(RESOLVE_ROUTE, /Idempotency-Key|Header\(/);
  assert.match(IDEM, new RegExp(`\\{"error": "${IDEMPOTENCY_CONFLICT}"`));
  assert.match(IDEM, /raise HTTPException\(409, \{"error": "idempotency_conflict"/);
});

test("the lifecycle is OPEN -> RESOLVED only, refused with 409 from any other state", () => {
  const opening = block(GOV, "def open_evidence_conflict(");
  const resolving = block(GOV, "def resolve_evidence_conflict(");
  assert.match(opening, new RegExp(`status="${OPEN}"`));
  assert.match(opening, /event_type="OPENED"/);
  assert.match(resolving, new RegExp(`if c.status != "${OPEN}":\\n\\s+raise HTTPException\\(409`));
  assert.match(resolving, new RegExp(`c.status = "${RESOLVED}"`));
  assert.match(resolving, /c.disposition = reason/);
  assert.match(resolving, /event_type="RESOLVED"/);
  assert.match(GOV, new RegExp(`^MIGRATION_BASELINE_EVENT = "${BASELINE}"`, "m"));
  // No route withdraws, cancels, reopens or edits a conflict.
  const routes = [...ROUTER.matchAll(/@router\.(\w+)\("(\/evidence-conflicts[^"]*)"\)/g)].map((m) => `${m[1].toUpperCase()} ${m[2]}`).sort();
  assert.deepEqual(routes, [
    "GET /evidence-conflicts", "GET /evidence-conflicts/{conflict_id}/events",
    "POST /evidence-conflicts", "POST /evidence-conflicts/{conflict_id}/resolve",
  ]);
});

/* ------------------------------------------------------------------ the form checks replay the backend's refusals */

test("raise checks refuse what ConflictIn refuses (the backend's own vectors)", () => {
  // tests/test_evidence_conflict_integrity.py::test_opening_refuses_malformed_member_sets_and_blank_descriptions
  assert.match(BACKEND_TESTS, /ids=\["empty", "duplicate", "blank-description"\]/);
  assert.ok(raiseProblems([], "no member at all").members);
  assert.ok(raiseProblems(["e1", "e1"], "the same artifact twice").members);
  assert.match(raiseProblems(["e1", "e1"], "x").members, /e1/);
  assert.ok(raiseProblems(["e1"], "   ").description);
  assert.ok(raiseProblems(["e1"], "\n\t ").description);
  assert.equal(hasProblems(raiseProblems(["e1"], "Two sources disagree")), false, "one member is accepted, as the backend accepts it");
  assert.equal(hasProblems(raiseProblems(["e1", "e2"], "x")), false);
  assert.equal(hasProblems(raiseProblems([], "")), true);
});

test("resolve checks refuse a blank reason only (the backend's vector)", () => {
  assert.match(BACKEND_TESTS, /ids=\["unknown-successor", "member-successor", "authority", "blank-reason"\]/);
  assert.ok(resolveProblem("   "));
  assert.ok(resolveProblem(""));
  assert.equal(resolveProblem("Source A re-extracted; B was a partial export"), null);
});

test("bodies are trimmed and copy the member list", () => {
  const members = ["e1", "e2"];
  const body = openBody(members, "  Two sources disagree \n");
  assert.deepEqual(body, { member_evidence_ids: ["e1", "e2"], description: "Two sources disagree" });
  assert.notEqual(body.member_evidence_ids, members);
  assert.deepEqual(resolveBody("  reviewed  "), { reason: "reviewed" });
});

test("request keys are distinct per form and within the server's length limit", () => {
  const a = newRequestKey(), b = newRequestKey();
  assert.ok(a && b && a !== b);
  const max = Number(IDEM.match(/^MAX_KEY = (\d+)/m)?.[1]);
  assert.ok(max > 0, "MAX_KEY not found");
  assert.ok(a.length >= 1 && a.length <= max);
});

/* ------------------------------------------------------------------ list helpers */

const C = (id, status, members) => ({ conflict_id: id, status, member_evidence_ids: members, description: id, disposition: null, created_at: "2026-11-01T00:00:00Z" });
const LIST = [C("c1", "OPEN", ["a", "b"]), C("c2", "RESOLVED", ["b", "c"]), C("c3", "OPEN", ["d"]), C("c4", "SOMETHING_NEW", ["a"])];

test("counts are exact, and ALL includes statuses this UI does not know", () => {
  assert.deepEqual(statusCounts(LIST), { ALL: 4, OPEN: 2, RESOLVED: 1 });
  assert.deepEqual(statusCounts([]), { ALL: 0, OPEN: 0, RESOLVED: 0 });
});

test("filters keep the server's order and never re-sort", () => {
  assert.deepEqual(filterConflicts(LIST, "ALL").map((c) => c.conflict_id), ["c1", "c2", "c3", "c4"]);
  assert.deepEqual(filterConflicts(LIST, "OPEN").map((c) => c.conflict_id), ["c1", "c3"]);
  assert.deepEqual(filterConflicts(LIST, "RESOLVED").map((c) => c.conflict_id), ["c2"]);
  assert.deepEqual(filterConflicts(LIST, "ALL", "b").map((c) => c.conflict_id), ["c1", "c2"]);
  assert.deepEqual(filterConflicts(LIST, "OPEN", "b").map((c) => c.conflict_id), ["c1"]);
  assert.deepEqual(filterConflicts(LIST, "OPEN", "zzz"), []);
  assert.deepEqual([...STATUS_FILTERS], ["ALL", "OPEN", "RESOLVED"]);
  assert.ok(isStatusFilter("OPEN") && !isStatusFilter("open") && !isStatusFilter(null));
});

test("only members of OPEN conflicts count as in open conflict", () => {
  assert.deepEqual([...openMemberIds(LIST)].sort(), ["a", "b", "d"]);
  assert.equal(openMemberIds(LIST).has("c"), false);
});

/* ------------------------------------------------------------------ answers */

const err = (status, detail = null) => ({ status, detail });

test("unknown outcomes: no answer, timeout, 429 and server faults; definite answers are not", () => {
  for (const e of [err(0), err(408), err(429), err(500), err(503), new TypeError("Failed to fetch")]) assert.equal(outcomeUnknown(e), true);
  for (const e of [err(400), err(401), err(403), err(404), err(409), err(422), null, undefined, "x", new Error("x")]) assert.equal(outcomeUnknown(e), false);
});

test("idempotency conflicts and other 409s are told apart", () => {
  const idem = err(409, { error: "idempotency_conflict", message: "This Idempotency-Key was used with a different request." });
  assert.equal(isIdempotencyConflict(idem), true);
  assert.equal(isIdempotencyConflict(err(409, "Conflict is RESOLVED; only an OPEN conflict can be resolved")), false);
  assert.equal(isIdempotencyConflict(err(422, { error: "idempotency_conflict" })), false);
  assert.match(raiseRefusalText(idem), /nothing new was raised/);
  assert.match(raiseRefusalText(err(404, "evidence not found")), /not found/);
  assert.equal(raiseRefusalText(err(422, [])), null);
  assert.equal(raiseRefusalText(err(403, "x")), null);
  assert.match(resolveRefusalText(err(409, "Conflict is RESOLVED; only an OPEN conflict can be resolved")), /already been resolved/);
  assert.match(resolveRefusalText(err(404, "conflict not found")), /not found/);
  assert.equal(resolveRefusalText(err(422, [])), null);
  assert.equal(resolveRefusalText(err(500)), null);
});

test("a conflict read again after an uncertain resolution is classified", () => {
  assert.equal(resolutionCheck(null, "r"), "missing");
  assert.equal(resolutionCheck({ status: "OPEN", disposition: null }, "r"), "still-open");
  assert.equal(resolutionCheck({ status: "RESOLVED", disposition: "Source A is right" }, "  Source A is right "), "resolved-as-entered");
  assert.equal(resolutionCheck({ status: "RESOLVED", disposition: "someone else's" }, "mine"), "resolved-otherwise");
});

/* ------------------------------------------------------------------ history */

test("event titles and reason labels cover every event type the backend writes", () => {
  assert.equal(conflictEventTitle({ event_type: "OPENED" }), "Opened");
  assert.equal(conflictEventTitle({ event_type: "RESOLVED" }), "Resolved");
  assert.equal(conflictEventTitle({ event_type: "BASELINE" }), "State recorded by migration");
  assert.equal(conflictEventTitle({ event_type: "FUTURE" }), "FUTURE");
  assert.equal(conflictEventReasonLabel({ event_type: "OPENED" }), "Description");
  assert.equal(conflictEventReasonLabel({ event_type: "RESOLVED" }), "Disposition");
  assert.equal(conflictEventReasonLabel({ event_type: "BASELINE" }), "Reason");
  assert.ok(isMigrationBaseline({ event_type: "BASELINE" }));
  assert.ok(isMigrationBaseline({ event_type: "OPENED", provenance: { kind: "MIGRATION_BASELINE" } }));
  assert.ok(!isMigrationBaseline({ event_type: "OPENED", provenance: { kind: "RECORDED" } }));
  // The model comment names the event types the table holds.
  assert.match(read("app/models.py"), /event_type: Mapped\[str\] = mapped_column\(String\(32\)\)  # OPENED, RESOLVED, BASELINE/);
});

test("the recorded opening and resolution are found", () => {
  const ev = (event_type, record_seq) => ({ event_type, record_seq });
  assert.deepEqual(lifecycleEvents([ev("OPENED", 1), ev("RESOLVED", 2)]), { opened: ev("OPENED", 1), resolved: ev("RESOLVED", 2) });
  assert.deepEqual(lifecycleEvents([ev("BASELINE", 1)]), { opened: null, resolved: null });
  assert.deepEqual(lifecycleEvents([]), { opened: null, resolved: null });
});
