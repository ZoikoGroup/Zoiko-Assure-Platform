// lib/governanceHistory.ts against the backend it reads. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/governanceHistory.test.mjs
// The backend source is only read: the three history routes and their guards (routers/assurance.py, routers/evidence.py,
// security.py), the event tables (models.py), what the engine writes into them and event_view's provenance
// (engines/governance.py) are compared with what the history view maps, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  COMPENSATION_REASON_NOTE, EVENT_TITLES, FIRST_EVENT, KIND_LABEL, historyPath, historyRows, historyView, holdIds, startMissing,
} from "./governanceHistory.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ASSURANCE = read("app/routers/assurance.py");
const EVIDENCE = read("app/routers/evidence.py");
const MODELS = read("app/models.py");
const GOV = read("app/engines/governance.py");
const SECURITY = read("app/security.py");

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

/** The mapped columns of a SQLAlchemy model (`name: Mapped[...]`). */
const columns = (model) => [...model.matchAll(/^ {4}(\w+)\s*:\s*Mapped\[/gm)].map((m) => m[1]);
/** The event types a model's event_type column lists in its comment. */
const commentTypes = (model) => model.match(/event_type: Mapped\[str\][^#\n]*#\s*([A-Z_, ]+)/)[1].split(",").map((s) => s.trim());

const EXC_MODEL = block(MODELS, "class ExceptionEvent(Base):");
const COMP_MODEL = block(MODELS, "class CompensationEvent(Base):");
const HOLD_MODEL = block(MODELS, "class LegalHoldEvent(Base):");
const ROUTES = {
  exception: block(ASSURANCE, '@router.get("/exceptions/{exception_id}/events")'),
  compensation: block(ASSURANCE, '@router.get("/compensations/{comp_id}/events")'),
  hold: block(EVIDENCE, '@router.get("/evidence/{evidence_id}/holds/events")'),
};

/* ------------------------------------------------------------------ contract with the backend */

test("each kind reads its backend history route, with the id path-encoded", () => {
  assert.equal(historyPath("exception", "x-1"), "/exceptions/x-1/events");
  assert.equal(historyPath("compensation", "c-1"), "/compensations/c-1/events");
  assert.equal(historyPath("hold", "e-1"), "/evidence/e-1/holds/events");
  assert.equal(historyPath("exception", "a/b"), "/exceptions/a%2Fb/events");
  for (const [kind, route] of Object.entries(ROUTES)) {
    const path = route.match(/@router\.get\("([^"]+)"\)/)[1].replace(/\{\w+\}/, "ID");
    assert.equal(historyPath(kind, "ID"), path, kind);
  }
});

test("the routes are read with the dossier read (read or audit_read), scoped to the record, oldest first", () => {
  assert.match(SECURITY, /^DOSSIER_READ = \("read", "audit_read"\)/m);
  assert.match(ROUTES.exception, /authorize\(\*DOSSIER_READ, entity=EXCEPTION\)/);
  assert.match(ROUTES.compensation, /authorize\(\*DOSSIER_READ, entity=COMPENSATION\)/);
  assert.match(ROUTES.hold, /authorize\(\*DOSSIER_READ, entity=EVIDENCE\)/);
  for (const route of Object.values(ROUTES)) {
    assert.match(route, /ctx\.scoped\(/);
    assert.match(route, /record_seq\.asc\(\)/);
    assert.match(route, /governance\.event_view\(e\)/);
  }
  // A hold history is per evidence item: every hold on it.
  assert.match(ROUTES.hold, /LegalHoldEvent\.evidence_id == evidence_id/);
});

test("every event type the tables declare has a title, and nothing else does", () => {
  assert.deepEqual(Object.keys(EVENT_TITLES.exception).sort(), commentTypes(EXC_MODEL).sort());
  assert.deepEqual(Object.keys(EVENT_TITLES.compensation).sort(), commentTypes(COMP_MODEL).sort());
  assert.deepEqual(Object.keys(EVENT_TITLES.hold).sort(), commentTypes(HOLD_MODEL).sort());
  // The engine writes the opening events the view expects, and the baseline type event_view labels.
  assert.match(GOV, /ExceptionEvent\([\s\S]*?event_type="REQUESTED",\s*from_state=None,\s*to_state="PENDING_APPROVAL"/);
  assert.match(GOV, /CompensationEvent\([\s\S]*?event_type="SUBMITTED",\s*from_status=None,\s*to_status="PENDING_APPROVAL"/);
  assert.match(GOV, /LegalHoldEvent\([\s\S]*?event_type="HOLD_PLACED",\s*status="ACTIVE"/);
  assert.match(GOV, /LegalHoldEvent\([\s\S]*?event_type="HOLD_RELEASED",\s*status="RELEASED"/);
  assert.match(GOV, /^MIGRATION_BASELINE_EVENT = "BASELINE"$/m);
  assert.deepEqual(FIRST_EVENT, { exception: "REQUESTED", compensation: "SUBMITTED", hold: "HOLD_PLACED" });
});

test("the status columns read are the tables' own; a hold event has no previous-status column", () => {
  for (const c of ["event_id", "event_type", "actor_id", "reason", "record_seq", "created_at"]) {
    for (const m of [EXC_MODEL, COMP_MODEL, HOLD_MODEL]) assert.ok(columns(m).includes(c), c);
  }
  assert.ok(["from_state", "to_state", "target_type", "target_id", "valid_from", "valid_to"].every((c) => columns(EXC_MODEL).includes(c)));
  assert.ok(["from_status", "to_status", "obligation_lineage_id", "primary_control_key"].every((c) => columns(COMP_MODEL).includes(c)));
  assert.ok(["hold_id", "evidence_id", "status", "authority"].every((c) => columns(HOLD_MODEL).includes(c)));
  assert.ok(!columns(HOLD_MODEL).some((c) => /^from_|^prior|^previous/.test(c)), "legal_hold_event records no prior status");
});

test("event_view labels migration baselines, and the view shows the server's own note", () => {
  const view = block(GOV, "def event_view(e) -> dict:");
  assert.match(view, /"kind": "MIGRATION_BASELINE"/);
  assert.match(view, /"kind": "RECORDED"/);
  const note = "Created by migration 0008 from the record's state at migration time; not observed.";
  const [row] = historyRows("exception", [ev({ event_type: "BASELINE", actor_id: "system:migration:0008", from_state: null, to_state: "APPROVED", provenance: { kind: "MIGRATION_BASELINE", note } })]);
  assert.equal(row.baselineNote, note);
  assert.equal(row.title, "State at migration");
  const [recorded] = historyRows("exception", [ev({ provenance: { kind: "RECORDED" } })]);
  assert.equal(recorded.baselineNote, null);
});

/* ------------------------------------------------------------------ mapping */

function ev(over = {}) {
  return { event_id: "e1", event_type: "REQUESTED", actor_id: "actor-owner", reason: "Vendor migration window", record_seq: 10,
    created_at: "2026-11-30T10:00:00Z", provenance: { kind: "RECORDED" }, exception_id: "x1", from_state: null, to_state: "PENDING_APPROVAL",
    target_type: "OBLIGATION", target_id: "lin-1", valid_from: "2026-12-01T00:00:00Z", valid_to: "2027-01-01T00:00:00Z", ...over };
}

test("an exception's events map to title, own status change, actor, reason, time, record and related records", () => {
  const rows = historyRows("exception", [
    ev(),
    ev({ event_id: "e2", event_type: "APPROVED", actor_id: "actor-cco", reason: null, record_seq: 11, from_state: "PENDING_APPROVAL", to_state: "APPROVED", created_at: "2026-11-30T11:00:00Z" }),
  ]);
  assert.deepEqual(rows.map((r) => [r.title, r.from, r.to, r.actorId, r.reason, r.recordSeq, r.at]), [
    ["Requested", null, "PENDING_APPROVAL", "actor-owner", "Vendor migration window", 10, "2026-11-30T10:00:00Z"],
    ["Approved", "PENDING_APPROVAL", "APPROVED", "actor-cco", null, 11, "2026-11-30T11:00:00Z"],
  ]);
  assert.deepEqual(rows[0].refs, [
    { label: "Obligation", id: "lin-1", href: "/obligations/lin-1" },
    { label: "Validity", range: { from: "2026-12-01T00:00:00Z", to: "2027-01-01T00:00:00Z" } },
  ]);
  assert.equal(rows[0].reasonLabel, "Reason");
  assert.equal(historyRows("exception", [ev({ target_type: "CONTROL", target_id: "ci-1" })])[0].refs[0].href, "/controls/ci-1");
  assert.equal(historyRows("exception", [ev({ target_type: "OTHER", target_id: "z" })])[0].refs[0].href, undefined);
  assert.equal(historyRows("exception", [ev({ target_id: "../x?y" })])[0].refs[0].href, undefined, "an id unsafe in a path gets no link");
});

test("rows keep the server's order and never fill in what an event does not record", () => {
  const rows = historyRows("exception", [ev({ event_id: "b", record_seq: 9 }), ev({ event_id: "a", record_seq: 3 })]);
  assert.deepEqual(rows.map((r) => r.id), ["b", "a"]);
  const [bare] = historyRows("exception", [{ event_id: "z", event_type: "FUTURE_TYPE", actor_id: "actor-x", reason: "  ", record_seq: 1, created_at: "t" }]);
  assert.deepEqual([bare.title, bare.from, bare.to, bare.reason, bare.refs, bare.baselineNote], ["FUTURE_TYPE", null, null, null, [], null]);
});

test("a compensation proposal's reason is its rationale; a decision repeating it is marked, another reason is not", () => {
  // What the engine writes: the proposal records the rationale as its reason, a decision `reason or c.equivalence_rationale`.
  assert.match(GOV, /event_type="SUBMITTED",[\s\S]*?reason=equivalence_rationale,/);
  assert.match(GOV, /reason=reason or c\.equivalence_rationale,/);
  const base = { actor_id: "actor-owner", created_at: "t", provenance: { kind: "RECORDED" }, compensation_id: "c1", obligation_lineage_id: "lin-1", primary_control_key: "C_KEY" };
  const rows = historyRows("compensation", [
    { ...base, event_id: "s", event_type: "SUBMITTED", from_status: null, to_status: "PENDING_APPROVAL", reason: "Equivalent manual review", record_seq: 1 },
    { ...base, event_id: "a", event_type: "APPROVED", actor_id: "actor-risk", from_status: "PENDING_APPROVAL", to_status: "APPROVED", reason: "Equivalent manual review", record_seq: 2 },
    { ...base, event_id: "r", event_type: "REVOKED", actor_id: "actor-risk", from_status: "APPROVED", to_status: "REVOKED", reason: "Control replaced", record_seq: 3 },
  ]);
  assert.deepEqual(rows.map((r) => [r.title, r.from, r.to, r.reasonLabel, r.reasonNote]), [
    ["Proposed", null, "PENDING_APPROVAL", "Equivalence rationale", null],
    ["Approved", "PENDING_APPROVAL", "APPROVED", "Reason", COMPENSATION_REASON_NOTE],
    ["Revoked", "APPROVED", "REVOKED", "Reason", null],
  ]);
  assert.deepEqual(rows[0].refs, [{ label: "Obligation", id: "lin-1", href: "/obligations/lin-1" }, { label: "Primary control", value: "C_KEY", code: true }]);
  // Without a recorded proposal event there is nothing to compare with, so nothing is marked.
  assert.equal(historyRows("compensation", [{ ...base, event_id: "a", event_type: "APPROVED", reason: "x", record_seq: 2 }])[0].reasonNote, null);
});

test("a hold event shows its resulting status only, with the hold and authority it names", () => {
  const hold = (over) => ({ event_id: "h", event_type: "HOLD_PLACED", actor_id: "actor-gc", reason: "Litigation", record_seq: 1, created_at: "t",
    provenance: { kind: "RECORDED" }, hold_id: "hold-1", evidence_id: "ev-1", status: "ACTIVE", authority: "General Counsel", ...over });
  const rows = historyRows("hold", [hold(), hold({ event_id: "h2", event_type: "HOLD_RELEASED", status: "RELEASED", reason: "Matter closed", record_seq: 2, from_state: "ACTIVE" })]);
  assert.deepEqual(rows.map((r) => [r.title, r.from, r.to, r.reason]), [["Hold placed", null, "ACTIVE", "Litigation"], ["Hold released", null, "RELEASED", "Matter closed"]]);
  assert.deepEqual(rows[0].refs, [{ label: "Hold", id: "hold-1" }, { label: "Authority", value: "General Counsel" }]);
  assert.deepEqual(holdIds([hold(), hold({ hold_id: "hold-2" }), hold()]), ["hold-1", "hold-2"]);
});

test("a history that does not open with the record's first event says so (per hold for holds)", () => {
  assert.equal(startMissing("exception", []), false);
  assert.equal(startMissing("exception", [ev()]), false);
  assert.equal(startMissing("exception", [ev({ event_type: "BASELINE" })]), false);
  assert.equal(startMissing("exception", [ev({ event_type: "APPROVED" })]), true);
  assert.equal(startMissing("compensation", [ev({ event_type: "SUBMITTED" })]), false);
  const h = (id, type) => ({ ...ev(), event_type: type, hold_id: id });
  assert.equal(startMissing("hold", [h("1", "HOLD_PLACED"), h("1", "HOLD_RELEASED"), h("2", "HOLD_PLACED")]), false);
  assert.equal(startMissing("hold", [h("1", "HOLD_PLACED"), h("2", "HOLD_RELEASED")]), true);
});

/* ------------------------------------------------------------------ view states */

test("a failed read is an error (or a refusal of access), never an empty history, even with earlier data held", () => {
  const denied = (e) => e?.status === 403;
  const events = [ev()];
  assert.deepEqual(historyView("exception", { data: events, error: { status: 500 }, loading: false }, denied), { state: "error" });
  assert.deepEqual(historyView("exception", { data: null, error: { status: 403 }, loading: false }, denied), { state: "denied" });
  assert.deepEqual(historyView("exception", { data: null, error: null, loading: true }, denied), { state: "loading" });
  assert.deepEqual(historyView("exception", { data: null, error: null, loading: false }, denied), { state: "idle" });
  assert.deepEqual(historyView("exception", { data: [], error: null, loading: false }, denied), { state: "empty" });
  assert.deepEqual(historyView("exception", { data: { detail: "x" }, error: null, loading: false }, denied), { state: "malformed" });
  const shown = historyView("hold", { data: [{ ...ev(), event_type: "HOLD_PLACED", hold_id: "a", status: "ACTIVE" }], error: null, loading: false }, denied);
  assert.equal(shown.state, "events");
  assert.equal(shown.rows.length, 1);
  assert.equal(shown.holdCount, 1);
  assert.equal(shown.startMissing, false);
});

test("each kind is named for its titles and messages", () => {
  assert.deepEqual(Object.keys(KIND_LABEL).sort(), ["compensation", "exception", "hold"]);
  for (const k of Object.values(KIND_LABEL)) assert.ok(k.title.endsWith("history") && k.noun.length > 0);
});
