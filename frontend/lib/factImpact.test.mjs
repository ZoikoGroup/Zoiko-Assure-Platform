// lib/factImpact.ts against the backend it mirrors. No test framework is installed in this frontend, so this uses Node's
// built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/factImpact.test.mjs
// The backend source is only read: the write's request model and guard, the preview route, the write rules (change
// kinds, reason, valid range), the re-evaluation and re-attestation rules the dialog describes, and the fields of the
// preview's answer are compared with backend/app/routers/applicability.py, engines/applicability.py, engines/facts.py
// and security.py, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  ASSERT_PERMISSION, PREVIEW_PERMISSION, CHANGE_KINDS, SOURCE_REF_MAX, REDACTED, valueChoices, chosenValue, parseValue, dateToIso, isSetType,
  assertProblems, hasProblems, assertBody, impactQuery, proposedValueText, reevaluation, attestation, outcomeUnknown,
  findRecordedRevision, reevaluationMessage,
} from "./factImpact.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/applicability.py");
const ENGINE = read("app/engines/applicability.py");
const FACTS = read("app/engines/facts.py");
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
const fields = (model) => [...model.matchAll(/^ {4}(\w+)\s*:/gm)].map((m) => m[1]).filter((n) => n !== "model_config");

const FACT_IN = block(ROUTER, "class FactIn(BaseModel):");
const WRITE = block(ROUTER, '@router.post("/subjects/{subject_id}/facts")');
const PREVIEW = block(ROUTER, '@router.get("/subjects/{subject_id}/facts/impact")');
const ASSERT_FACT = block(FACTS, "def assert_fact(");
const PLAN = block(ENGINE, "def fact_impact_plan(");
const REEVALUATE = block(ENGINE, "def reevaluate_for_fact(");
const DERIVE = block(ENGINE, "def _derive(");
const FLAG = block(ENGINE, "def _flag_review(");
const DEPENDENTS = block(ENGINE, "def fact_change_dependents(");

/* ------------------------------------------------------------------ contract */

test("the write body has exactly FactIn's fields, which refuses unknown ones; source_ref limit", () => {
  assert.match(FACT_IN, /extra="forbid"/);
  const body = assertBody("k", { value: "x", validFrom: "2026-01-01", validTo: "", kind: "CREATE", reason: "", source: "" }, "TEXT", null);
  assert.deepEqual(Object.keys(body).sort(), fields(FACT_IN).sort());
  assert.equal(Number(FACT_IN.match(/source_ref: str \| None = Field\(default=None, max_length=(\d+)\)/)?.[1]), SOURCE_REF_MAX);
});

test("the write: manage_facts, no Idempotency-Key, answers its revisions and its re-evaluations", () => {
  assert.match(WRITE, new RegExp(`authorize\\("${ASSERT_PERMISSION}"\\)`));
  assert.doesNotMatch(WRITE, /Idempotency-Key|IdempotencyKey/);  // why a lost answer is checked against the history
  assert.match(WRITE, /return \{"revisions": \[.*\], "impact_reevaluations": reeval\}/);
  assert.match(WRITE, /plan = appl\.fact_impact_plan\(/);
  assert.match(WRITE, /reeval = appl\.reevaluate_for_fact\(/);
});

test("the preview: the fact profile's read, the fact and the valid interval, dependencies only", () => {
  assert.match(PREVIEW, /def fact_change_impact\(subject_id: str, fact_key: str \| None = None, valid_from: Instant \| None = None,\s*\n\s*valid_to: Instant \| None = None, ctx: Ctx = Depends\(authorize\(\*READ, entity=SUBJECT\)\)\)/);
  const reads = SECURITY.match(/^READ = \(([^)]*)\)/m);
  assert.ok(reads);
  assert.deepEqual([...reads[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [PREVIEW_PERMISSION]);
  assert.match(PREVIEW, /"Dependencies only: nothing was evaluated or written and no outcome is predicted/);
  for (const k of ["perspective", "proposed_change", "overlapping_revisions", "dependents", "counts", "note"]) assert.match(PREVIEW, new RegExp(`"${k}":`), k);
});

test("the write rules the form checks first: change kinds, a reason for non-CREATE, a non-empty range", () => {
  const kinds = [...ASSERT_FACT.match(/if change_kind not in \{([^}]*)\}/)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]);
  assert.deepEqual([...kinds].sort(), [...CHANGE_KINDS].sort());
  assert.match(ASSERT_FACT, /if change_kind != "CREATE" and not reason:\n\s+raise HTTPException\(422/);
  assert.match(ASSERT_FACT, /if valid_to is not None and valid_to <= valid_from:\n\s+raise HTTPException\(422, "Empty\/negative valid range prohibited"\)/);
  assert.ok(FACTS.includes(`\nREDACTED = "${REDACTED}"\n`), "engines/facts.REDACTED");
});

test("the re-evaluation rule the dialog states: planned scopes evaluated before, as of today, FACT_CHANGED", () => {
  assert.match(PLAN, /RuleVersion\.status == "PUBLISHED"/);
  assert.match(PLAN, /if fd\.key in required/);
  assert.match(REEVALUATE, /if not had:\n\s+continue/);
  assert.match(REEVALUATE, /effective_at=datetime\.now\(timezone\.utc\)/);
  assert.match(REEVALUATE, /trigger="FACT_CHANGED"/);
});

test("the re-attestation rule: an ADOPTED determination is flagged on a different or UNCERTAIN outcome, with an issue", () => {
  assert.match(DERIVE, /if ev\.outcome == "UNCERTAIN":[\s\S]*?if cur and cur\.state == "ADOPTED":\n\s+_flag_review\(/);
  assert.match(DERIVE, /if cur\.state == "ADOPTED" and cur\.outcome != ev\.outcome:\n\s+_flag_review\(/);
  assert.match(FLAG, /needs_review=True/);
  assert.match(FLAG, /issue_type="DETERMINATION_REVIEW"/);
});

test("the preview answer carries the fields the dialog shows", () => {
  for (const k of ['"subject"', '"obligation_definition"', '"rule_versions"', '"evaluations"', '"determination"', '"obligation"', '"assurance_snapshots"',
    '"recorded_outcome"', '"needs_review"', '"rests_on_listed_evaluation"', '"valid_period_overlaps_change"', '"lifecycle"', '"trigger"', '"effective_at"',
    '"period_from"', '"period_to"', '"record_cutoff_seq"', '"state"', '"version"', '"lineage_id"']) {
    assert.ok(DEPENDENTS.includes(`${k}:`), k);
  }
});

/* ------------------------------------------------------------------ set-valued facts */

test("the backend's set types are SET<T>, sent as a JSON list of strings; the seed defines SET<COUNTRY>", () => {
  const typed = block(FACTS, "def typed_columns(");
  assert.match(typed, /elif t\.startswith\("SET<"\):\n\s+if not isinstance\(value, list\) or not all\(isinstance\(x, str\) for x in value\):/);
  assert.match(read("app/seed.py"), /\("entity\.operating_countries", "Operating countries", "SET<COUNTRY>"/);
  assert.equal(isSetType("SET<COUNTRY>"), true);
});

test("set detection: SET and every SET<...> type, nothing else", () => {
  for (const t of ["SET", "SET<COUNTRY>", "SET<STRING>", "SET<JURISDICTION>"]) assert.equal(isSetType(t), true, t);
  for (const t of ["BOOLEAN", "INTEGER", "DECIMAL", "DATE", "TIMESTAMP", "ENUM", "STRING", "COUNTRY", "JURISDICTION", "SETTLEMENT", "set<country>", "", null, undefined, 7]) {
    assert.equal(isSetType(t), false, String(t));
  }
});

test("a set type's value is sent as the list of its comma-separated members", () => {
  assert.deepEqual(parseValue("SET", " a, b ,,c "), ["a", "b", "c"]);
  assert.deepEqual(parseValue("SET<COUNTRY>", "DE, FR ,NL"), ["DE", "FR", "NL"]);
  assert.deepEqual(parseValue("SET<STRING>", "only"), ["only"]);
  assert.deepEqual(parseValue("SET<COUNTRY>", " , ,"), []);
  const f = (value) => ({ value, validFrom: "2026-01-01", validTo: "", kind: "CREATE", reason: "", source: "" });
  for (const t of ["SET", "SET<COUNTRY>"]) {
    assert.ok(assertProblems(f(" , ,"), t, null).value, `${t}: no member is refused`);
    assert.equal(hasProblems(assertProblems(f("DE, FR"), t, null)), false, t);
  }
  const body = assertBody("entity.operating_countries", f("DE, FR"), "SET<COUNTRY>", null);
  assert.deepEqual(body.value, ["DE", "FR"]);
  assert.ok(Array.isArray(body.value) && body.value.every((x) => typeof x === "string"), "a JSON list of strings, as typed_columns requires");
  // The payload's shape is unchanged: the same seven fields; only a set's value is a list instead of a string.
  assert.deepEqual(Object.keys(body).sort(), fields(FACT_IN).sort());
  // A set with an enumerated domain is still offered as a single choice, now sent as a one-member list.
  assert.deepEqual(assertBody("k", f("DE"), "SET<COUNTRY>", ["DE", "FR"]).value, ["DE"]);
  assert.equal(proposedValueText(body.value, "CREATE"), "DE, FR");
});

test("every other type is converted exactly as before (commas stay part of the text)", () => {
  assert.equal(parseValue("BOOLEAN", "true"), true);
  assert.equal(parseValue("BOOLEAN", "false"), false);
  assert.equal(parseValue("INTEGER", "42"), 42);
  assert.equal(parseValue("DECIMAL", "4.5"), 4.5);
  for (const t of ["ENUM", "STRING", "COUNTRY", "JURISDICTION", "DATE", "TIMESTAMP"]) assert.equal(parseValue(t, "DE, FR"), "DE, FR", t);
  assert.equal(parseValue("SETTLEMENT", "a, b"), "a, b");
  const f = (value) => ({ value, validFrom: "2026-01-01", validTo: "", kind: "CREATE", reason: "", source: "" });
  assert.equal(assertProblems(f(" , ,"), "STRING", null).value, undefined, "a non-set text value is not split");
});

/* ------------------------------------------------------------------ the form (unchanged conversions) */

test("choices and conversions are the modal's as before", () => {
  assert.deepEqual(valueChoices("BOOLEAN", null), ["true", "false"]);
  assert.deepEqual(valueChoices("TEXT", ["A", "B"]), ["A", "B"]);
  assert.equal(valueChoices("TEXT", null), null);
  assert.equal(chosenValue("maybe", ["true", "false"]), "");
  assert.equal(chosenValue("true", ["true", "false"]), "true");
  assert.equal(parseValue("BOOLEAN", "true"), true);
  assert.equal(parseValue("BOOLEAN", "false"), false);
  assert.equal(parseValue("INTEGER", "42"), 42);
  assert.equal(parseValue("DECIMAL", "4.5"), 4.5);
  assert.deepEqual(parseValue("SET", " a, b ,,c "), ["a", "b", "c"]);
  assert.equal(parseValue("TEXT", "  as typed "), "  as typed ");
  assert.equal(dateToIso("2026-03-01"), "2026-03-01T00:00:00.000Z");
  assert.equal(dateToIso(""), null);
  assert.equal(dateToIso("2026-13-45"), null);
});

test("form checks: value of the fact's type, valid range, reason for non-CREATE, source length", () => {
  const f = (o = {}) => ({ value: "x", validFrom: "2026-01-01", validTo: "", kind: "CREATE", reason: "", source: "", ...o });
  assert.equal(hasProblems(assertProblems(f(), "TEXT", null)), false);
  assert.ok(assertProblems(f({ value: "  " }), "TEXT", null).value);
  assert.ok(assertProblems(f({ value: "maybe" }), "BOOLEAN", ["true", "false"]).value);
  assert.equal(hasProblems(assertProblems(f({ value: "true" }), "BOOLEAN", ["true", "false"])), false);
  assert.ok(assertProblems(f({ value: "4.5" }), "INTEGER", null).value);
  assert.equal(hasProblems(assertProblems(f({ value: "-12" }), "INTEGER", null)), false);
  assert.ok(assertProblems(f({ value: "abc" }), "DECIMAL", null).value);
  assert.ok(assertProblems(f({ value: "1e999" }), "DECIMAL", null).value);
  assert.equal(hasProblems(assertProblems(f({ value: "0.25" }), "DECIMAL", null)), false);
  assert.ok(assertProblems(f({ value: " , ," }), "SET", null).value);
  assert.ok(assertProblems(f({ validFrom: "" }), "TEXT", null).validFrom);
  assert.ok(assertProblems(f({ validTo: "2026-01-01" }), "TEXT", null).validTo);  // empty range
  assert.ok(assertProblems(f({ validTo: "2025-12-31" }), "TEXT", null).validTo);  // negative range
  assert.equal(hasProblems(assertProblems(f({ validTo: "2026-01-02" }), "TEXT", null)), false);
  for (const kind of CHANGE_KINDS.filter((k) => k !== "CREATE")) {
    assert.ok(assertProblems(f({ kind, reason: "  " }), "TEXT", null).reason, kind);
    assert.equal(hasProblems(assertProblems(f({ kind, reason: "audit finding" }), "TEXT", null)), false, kind);
  }
  assert.ok(assertProblems(f({ source: "s".repeat(301) }), "TEXT", null).source);
});

test("body and preview query describe the same change", () => {
  const form = { value: "true", validFrom: "2026-02-01", validTo: "2026-03-01", kind: "CORRECTION", reason: "  wrong before  ", source: " ticket-7 " };
  const body = assertBody("dora.in_scope", form, "BOOLEAN", ["true", "false"]);
  assert.deepEqual(body, { fact_key: "dora.in_scope", value: true, valid_from: "2026-02-01T00:00:00.000Z", valid_to: "2026-03-01T00:00:00.000Z",
    change_kind: "CORRECTION", reason: "wrong before", source_ref: "ticket-7" });
  assert.equal(impactQuery(body), "fact_key=dora.in_scope&valid_from=2026-02-01T00%3A00%3A00.000Z&valid_to=2026-03-01T00%3A00%3A00.000Z");
  const open = assertBody("k", { ...form, validTo: "", reason: "", kind: "CREATE", source: "" }, "BOOLEAN", ["true", "false"]);
  assert.equal(open.valid_to, null);
  assert.equal(open.reason, null);
  assert.equal(open.source_ref, null);
  assert.equal(impactQuery(open), "fact_key=k&valid_from=2026-02-01T00%3A00%3A00.000Z");
  assert.equal(proposedValueText(["a", "b"], "CREATE"), "a, b");
  assert.equal(proposedValueText(true, "CREATE"), "true");
  assert.match(proposedValueText("x", "WITHDRAWAL"), /Not used/);
});

/* ------------------------------------------------------------------ reading the preview */

test("re-evaluation and re-attestation per scope, from what the preview lists", () => {
  const rv = [{ rule_version_id: "r", version: 1 }];
  const det = (state, needs_review = false) => ({ state, needs_review });
  const ev = [{ evaluation_id: "e" }];
  assert.equal(reevaluation({ rule_versions: [], determination: det("ADOPTED"), evaluations: ev }), "no");
  assert.equal(reevaluation({ rule_versions: rv, determination: det("PROPOSED"), evaluations: [] }), "yes");
  assert.equal(reevaluation({ rule_versions: rv, determination: null, evaluations: ev }), "yes");
  assert.equal(reevaluation({ rule_versions: rv, determination: null, evaluations: [] }), "unknown");
  assert.equal(attestation({ rule_versions: rv, determination: det("ADOPTED"), evaluations: [] }), "may-require");
  assert.equal(attestation({ rule_versions: rv, determination: det("ADOPTED", true), evaluations: [] }), "already-flagged");
  assert.equal(attestation({ rule_versions: [], determination: det("ADOPTED"), evaluations: ev }), "none");  // not re-evaluated
  assert.equal(attestation({ rule_versions: rv, determination: det("PROPOSED"), evaluations: ev }), "none");
  assert.equal(attestation({ rule_versions: rv, determination: null, evaluations: ev }), "none");
});

/* ------------------------------------------------------------------ the write's answer */

test("uncertain outcomes, and finding the revision a lost answer recorded", () => {
  for (const e of [{ status: 0 }, { status: 408 }, { status: 429 }, { status: 502 }, new TypeError("Failed to fetch")]) assert.equal(outcomeUnknown(e), true);
  for (const e of [{ status: 403 }, { status: 404 }, { status: 409 }, { status: 422 }, null, new Error("x")]) assert.equal(outcomeUnknown(e), false);
  const R = (id, o) => ({ revision_id: id, fact_key: "f", actor_id: "me", change_kind: "CORRECTION", valid_from: "2026-02-01T00:00:00Z", record_from_seq: 10, ...o });
  const history = [R("old", { record_from_seq: 5 }), R("other-actor", { actor_id: "you", record_from_seq: 12 }), R("other-kind", { change_kind: "CREATE", record_from_seq: 13 }),
    R("other-from", { valid_from: "2026-03-01T00:00:00Z", record_from_seq: 14 }), R("other-fact", { fact_key: "g", record_from_seq: 15 }), R("mine", { record_from_seq: 11 })];
  const want = { factKey: "f", actorId: "me", changeKind: "CORRECTION", validFrom: "2026-02-01T00:00:00.000Z", afterSeq: 9 };
  assert.equal(findRecordedRevision(history, want).revision_id, "mine");
  assert.equal(findRecordedRevision(history, { ...want, afterSeq: 11 }), null);
  assert.equal(findRecordedRevision([], want), null);
});

test("the message after recording: identical to My Work's for a normal answer; honest when the answer was lost", () => {
  const describe = (d) => (typeof d === "string" ? d : "refused");
  // The format app/fact-requests/page.tsx built inline before (Re-evaluated: … · Not re-evaluated: …).
  assert.equal(reevaluationMessage({ impact_reevaluations: [{ obligation: "A", outcome: "APPLIES" }, { obligation: "B", error: "rule missing" }] }, describe),
    "Fact recorded. Re-evaluated: A → APPLIES. Not re-evaluated: B: rule missing");
  assert.equal(reevaluationMessage({ impact_reevaluations: [] }, describe), "Fact recorded. Re-evaluated: none.");
  assert.match(reevaluationMessage({ impact_reevaluations: null }, describe), /confirmed from the revision history/);
  assert.match(reevaluationMessage(null, describe), /did not arrive/);
});
