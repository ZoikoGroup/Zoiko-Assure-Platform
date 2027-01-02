// Reason codes in words (lib/codes.ts reasonLabel and reasonTitle; components/ui.tsx ReasonList and ReasonBadge). The
// technical tables of control evaluations, applicability traces and IPE show a reason code of the backend's controlled
// dictionary in words, with the recorded code as its tooltip, and any other code exactly as recorded, never given a
// label. Display only: records, links and requests keep the code exactly as the backend sends it.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { codeLabel, IPE_REASON_CODES, isDictionaryReason, REASON_CODES, reasonLabel, reasonTitle } from "./codes.ts";

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const backend = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies

/** The keys of a dict literal in backend/app/codes.py, in order. */
function dictKeys(name) {
  const m = backend("app/codes.py").match(new RegExp(`^${name}(?:: [^=]+)? = \\{\\n([\\s\\S]*?)\\n\\}`, "m"));
  assert.ok(m, `${name} was found in backend/app/codes.py`);
  return [...m[1].matchAll(/^\s+"([A-Z0-9_]+)":/gm)].map((x) => x[1]);
}

test("the reason codes put into words are exactly the backend dictionary's", () => {
  assert.deepEqual([...REASON_CODES], dictKeys("REASON_CODES"));
  assert.deepEqual([...IPE_REASON_CODES], dictKeys("IPE_REASON_CODES"));
  assert.equal(REASON_CODES.length, 32);
  assert.equal(IPE_REASON_CODES.length, 12);
});

test("a dictionary reason code reads as its own words, with the recorded code as its tooltip", () => {
  const seen = {
    STALE_EVIDENCE: "Stale evidence", MISSING_EVIDENCE: "Missing evidence", TEST_NOT_RUN: "Test not run", TEST_FAIL: "Test failed",
    COVERAGE_GAP: "Coverage gap", SOURCE_CONFLICT: "Source conflict", IPE_FAILED: "IPE failed", CONTROL_NOT_IMPLEMENTED: "Control not implemented",
    MISSING_REQUIRED_FACT: "Missing required fact", FACT_CONFLICT: "Fact conflict", RULE_GAP: "Rule gap", LOW_PROVENANCE: "Low provenance",
    IPE_COUNT_MISMATCH: "IPE count mismatch", IPE_SCOPE_INSUFFICIENT: "IPE scope insufficient", IPE_ZERO_ROWS_UNPROVEN: "IPE zero rows unproven",
  };
  for (const [code, words] of Object.entries(seen)) {
    assert.equal(reasonLabel(code), words, code);
    assert.equal(reasonTitle(code), `Recorded as ${code}`, code);
  }
  // Every label is the code's own words in its own order: only "Test fail" is reworded, to "Test failed".
  for (const code of [...REASON_CODES, ...IPE_REASON_CODES]) {
    assert.ok(isDictionaryReason(code), code);
    assert.doesNotMatch(reasonLabel(code), /_/, code);
    if (code !== "TEST_FAIL") assert.equal(reasonLabel(code).toLowerCase().replace(/ /g, "_"), code.toLowerCase(), code);
  }
});

test("any other code is shown exactly as recorded and never given a label", () => {
  for (const code of ["EVIDENCE_HISTORY_UNRESOLVED", "OCCURRENCE_HISTORY_MISSING", "SCOPE_AUTH", "stale_evidence", "Stale evidence", "STALE_EVIDENCE ", "NEW_ENGINE_REASON"]) {
    assert.equal(isDictionaryReason(code), false, code);
    assert.equal(reasonLabel(code), code, code);
    assert.equal(reasonTitle(code), `Shown as recorded: “${code}” is not a reason code of the Controlled Dictionary.`, code);
  }
  assert.equal(isDictionaryReason(undefined), false);
  assert.equal(isDictionaryReason(null), false);
  // codeLabel itself still puts any code into words (audit finding 1); reason codes are the exception.
  assert.equal(codeLabel("EVIDENCE_HISTORY_UNRESOLVED"), "Evidence history unresolved");
});

test("the shared list and pill word reasons this way and keep the recorded code", () => {
  const UI = read("components/ui.tsx");
  assert.match(UI, /export function ReasonList\(\{ codes, empty = "—" \}/);
  // Round 6: the recorded code is the reason's explanation, shown on hover, keyboard focus and press (Explained), not
  // a mouse-only title; a code outside the dictionary keeps code type.
  assert.ok(UI.includes('<Explained explain={reasonTitle(c)} attrs={{ "data-reason": c }} className={`${isDictionaryReason(c) ? "" : "mono "}${REASON_TRIGGER}`}>{reasonLabel(c)}</Explained>'));
  assert.ok(UI.includes('const REASON_TRIGGER = "cursor-help text-left underline decoration-dotted decoration-1 underline-offset-2";'));
  // Each reason and the comma after it stay on one line (a button is an inline block); the text still reads "A, B".
  assert.match(UI, /\{i > 0 && " "\}\s*\{\/\*[\s\S]*?\*\/\}\s*<span className="whitespace-nowrap">\s*<Explained [^\n]*<\/Explained>\{i < list\.length - 1 && ","\}\s*<\/span>/);
  assert.doesNotMatch(UI, /\{i > 0 && ", "\}\s*<Explained/);
  assert.match(UI, /export function ReasonBadge\(\{ reason, code = "WARN" \}: \{ reason: string; code\?: string \}\) \{\n\s+return <StatusPill code=\{code\} label=\{reasonLabel\(reason\)\} explain=\{reasonTitle\(reason\)\} \/>;/);
  assert.doesNotMatch(UI, /<span data-reason=\{c\} title=\{reasonTitle\(c\)\}/);
});

/** Where each technical table shows reasons, and how. */
const SCREENS = {
  "app/controls/[id]/page.tsx": ["<ReasonBadge key={r} reason={r} />", "<ReasonList codes={t.reason_codes} />", "<ReasonList codes={e.reason_codes} />"],
  "app/controls/[id]/evaluations/[evaluationId]/page.tsx": ["<ReasonBadge key={r} reason={r} />", "<ReasonList codes={t.reasonCodes} />", '<ReasonList codes={w.reasonCodes} empty="none" />'],
  "app/controls/page.tsx": ["<ReasonList codes={c.current_state.reason_codes} />"],
  "components/Trace.tsx": ["<ReasonList codes={[node.reason_code]} />", "<ReasonList codes={[reason]} />", "<ReasonList codes={node.reason_codes} />",
    // Round 6: an expression trace's compensation and occurrence reasons (engines/assurance.py: COMPENSATION_EXPIRED,
    // OCCURRENCE_MISSED, OCCURRENCE_PENDING and SOURCE_CONFLICT are dictionary codes; any other stays as recorded).
    "<ReasonList codes={[node.compensation.reason]} />", "<ReasonList codes={[node.compensation_invalid.reason]} />", "<ReasonList codes={[o.reason]} />"],
  // Round 6: the obligation dossier's assurance (summary, whole period, segments, leaf evaluations, segment history),
  // a historical reconstruction's unknown facts and an entity's unknown facts.
  "app/obligations/[lineage]/page.tsx": ["<ReasonList codes={latest.reason_codes} />", "<ReasonList codes={view.reason_codes} />",
    "<ReasonList codes={x.reason_codes} />", "<ReasonList codes={l.reason_codes} empty={null} />", "<ReasonList codes={s.reason_codes} />"],
  "components/audit-reporting/HistoricalReconstruction.tsx": ["<ReasonList codes={[node.reason_code]} />"],
  "app/entities/[subjectId]/page.tsx": ['<ReasonBadge code="UNKNOWN" reason={f.resolution.reason} />'],
  "app/applicability/[id]/page.tsx": ["<MissingFacts facts={e.missing_facts} />", '<ReasonBadge code="UNKNOWN" reason={f.reason_code} />'],
  "components/decisions/ApplicabilityTrace.tsx": ["<MissingFacts facts={e.missing_facts} />"],
  "app/ipe/[id]/page.tsx": ['<ReasonBadge key={x} code="FAIL" reason={x} />', "<ReasonList codes={[c.reason_code]} />", "<ReasonList codes={[x.anomaly_class]} />"],
  "components/evidence/IpeChecks.tsx": ["<ReasonList codes={[x.anomaly_class]} />"],
  "components/evidence/SourceRuns.tsx": ["<ReasonList codes={r.ipe?.reason_codes} />"],
};

test("evaluation history, applicability traces and IPE show reasons through them, never as raw joined codes", () => {
  for (const [file, uses] of Object.entries(SCREENS)) {
    const src = read(file);
    for (const u of uses) assert.ok(src.includes(u), `${file}: ${u}`);
    assert.doesNotMatch(src, /reason_?[cC]odes\??\.join\(/, file);
    assert.doesNotMatch(src, /reason_code \?\? "—"/, file);
    assert.doesNotMatch(src, /label=\{(?:r|x|f\.reason_code)\} \/>/, file);
    assert.doesNotMatch(src, /codeLabel\(x\.anomaly_class\)/, file);
    assert.doesNotMatch(src, /\{(?:node\.reason_code|x\.anomaly_class)\}/, file);
    assert.doesNotMatch(src, /`\$\{m\.fact_definition \?\? m\.fact\} \(\$\{m\.reason_code \?\? m\.reason\}\)`/, file);
    // Nor one raw code per span, nor a reason as a pill's label.
    assert.doesNotMatch(src, /reason_codes\??\.map\(\(\w+(?:: string)?\) => <span[^>]*>\{\w+\}<\/span>\)/, file);
    assert.doesNotMatch(src, /label=\{f\.resolution\.reason/, file);
    // Nor a compensation's or an occurrence's reason written into the text as recorded.
    assert.doesNotMatch(src, /\$\{(?:node\.compensation\.reason|o\.reason)\}|\{node\.compensation_invalid\.reason\}/, file);
  }
  // What acts on a reason still tests the recorded code itself, and the one request here is unchanged.
  const CONTROL = read("app/controls/[id]/page.tsx");
  assert.match(CONTROL, /\{ce\.reason_codes\.includes\("SOURCE_CONFLICT"\) && /);
  assert.match(CONTROL, /\{t\.reason_codes\.includes\("SOURCE_CONFLICT"\) && /);
  assert.match(read("components/evidence/IpeChecks.tsx"),
    /await api\(`\/ipe\/anomalies\/\$\{sel\.anomaly_id\}\/dispositions`, \{ method: "POST", json: \{ disposition_code: code, rationale: why\.trim\(\) \} \}\);/);
});

test("Fact Requests and the Overview's IPE anomalies word reasons the same strict way", () => {
  const FACTS = read("app/fact-requests/page.tsx");
  assert.ok(FACTS.includes('{r.reason_code ? <ReasonBadge code="UNKNOWN" reason={r.reason_code} /> : "—"}'), "fact request reason");
  // Not the lenient helper, which gives any code words, nor a tooltip made by hand.
  assert.doesNotMatch(FACTS, /codeLabel\(r\.reason_code\)/);
  assert.doesNotMatch(FACTS, /title=\{`Recorded as \$\{r\.reason_code\}`\}/);
  // The list it reads, now a page at a time (T3), and the count it shows: still the requests OPEN or IN_PROGRESS, now
  // counted by the server (the total of a one-row page of the same list with those two statuses).
  assert.match(FACTS, /const list = usePagedList<any>\("\/fact-requests"\);/);
  assert.match(FACTS, /^const OPEN_FACT_REQUESTS = "\/fact-requests\?status=OPEN&status=IN_PROGRESS&limit=1&include_total=true";$/m);
  assert.match(FACTS, /const openCount = open\.loading \|\| open\.error \? undefined : asPage\(open\.data\)\?\.page\.total;/);
  assert.match(FACTS, /value=\{openCount\}/);

  // The Overview's rows are made in figures.ts (from GET /dashboard/summary) and shown by OutstandingWork.tsx.
  const WORK = read("app/_overview/OutstandingWork.tsx");
  const ITEMS = read("app/_overview/figures.ts");
  assert.match(ITEMS, /const what = `IPE anomaly: \$\{reasonLabel\(a\.anomaly_class\)\}`;/);
  assert.match(ITEMS, /what, title: `\$\{what\} · \$\{reasonTitle\(a\.anomaly_class\)\}`,/);
  assert.doesNotMatch(ITEMS, /codeWords\(a\.anomaly_class\)/);
  assert.doesNotMatch(WORK, /codeWords\(a\.anomaly_class\)/);
  // Both forms of a row (a link, or text when the screen is not open to the person) carry the tooltip.
  assert.equal((WORK.match(/title=\{item\.title \?\? item\.what\}/g) || []).length, 2);
  // Which anomalies are listed, and how urgent each is, are unchanged: those with no disposition, now selected by the
  // server (GET /dashboard/summary `ipe_anomalies`), each listed with its severity's urgency.
  assert.match(ITEMS, /items\.push\(\{ key: `ipe-\$\{a\.anomaly_id\}`, level: HIGH_SEVERITY\.includes\(a\.severity\) \? "high" : "medium",/);
  assert.match(ITEMS, /for \(const a of s\.ipe_anomalies\.items\) \{/);
  // That rule is in one function, which the summary uses for both its count and its list (the IPE tab count uses it too).
  const DASHBOARD = read("../backend/app/routers/dashboard.py");
  assert.match(DASHBOARD, /\ndef _undecided_anomalies\(t: str\) -> tuple:\n    return IPEAnomaly\.tenant_id == t, IPEAnomaly\.disposition_code\.is_\(None\)\n/);
  assert.equal((DASHBOARD.match(/\.where\(\*_undecided_anomalies\(t\)\)/g) || []).length, 2);
  // What a row says, for a dictionary class and for a class the dictionary does not define.
  assert.equal(`IPE anomaly: ${reasonLabel("IPE_DUPLICATE_KEYS")} · ${reasonTitle("IPE_DUPLICATE_KEYS")}`, "IPE anomaly: IPE duplicate keys · Recorded as IPE_DUPLICATE_KEYS");
  assert.equal(`IPE anomaly: ${reasonLabel("LEGACY_ROW_FLAG")}`, "IPE anomaly: LEGACY_ROW_FLAG");
});
