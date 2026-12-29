// Shared list layout (frontend UX audit, T9) and the content-staff Rules pages: source checks that the layout is shared,
// that it changed only presentation (the screens' own reads, deep links and permission checks are kept as they were),
// and that unavailable actions explain themselves. Display only: the backend authorises every request either way.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const UI = read("components/ui.tsx");

test("the list card family lives in the shared UI kit", () => {
  for (const name of ["ListCard", "ListTitle", "ToolbarSearch", "ToolbarSelect", "RefreshButton", "ListRefresh", "useRetrievedAt"]) {
    assert.match(UI, new RegExp(`export (function|const) ${name}\\b`), name);
  }
  // A second press while a read is in flight is ignored rather than queued.
  assert.match(UI, /onClick=\{\(\) => \{ if \(!loading\) onRefresh\(\); \}\}/);
  // The retrieval time is named as such, in UTC like every other time, and only a successful read sets it.
  assert.match(UI, /data-za="retrieved-at"/);
  assert.match(UI, /Retrieved <time dateTime=\{at\}>/);
  assert.match(UI, /timeZone: "UTC" \}\)\} UTC`/);
  assert.match(UI, /const ok = reads\.every\(\(r\) => !r\.error && r\.data != null\);/);
  // The count is left out until the list has loaded, so a list still loading never reads as empty.
  assert.match(UI, /if \(total === undefined\) return <span>\{label\}<\/span>;/);
});

const LIST_SCREENS = {
  "app/controls/page.tsx": [/params\.get\("state"\)/],
  "components/evidence/EvidenceRecords.tsx": [/params\.get\("condition"\)/],
  "components/decisions/ApplicabilityReview.tsx": [/params\.get\("state"\)/],
  "components/decisions/ApplicabilityTrace.tsx": [],
  "app/fact-requests/page.tsx": [],
  "components/obligations/AssurancePeriods.tsx": [],
  "app/governance/page.tsx": [/params\.get\("tab"\)/],
  "app/rules/page.tsx": [],
};

test("list screens use the shared list card and keep their deep links", () => {
  for (const [path, links] of Object.entries(LIST_SCREENS)) {
    const src = read(path);
    assert.match(src, /<ListCard\b/, `${path} uses ListCard`);
    assert.match(src, /useRetrievedAt\(/, `${path} shows when its list was retrieved`);
    for (const link of links) assert.match(src, link, `${path} still reads ${link}`);
  }
});

test("Assurance Periods: filters sit in the list's toolbar and states read as words", () => {
  const src = read("components/obligations/AssurancePeriods.tsx");
  assert.match(src, /<ToolbarSelect label="Filter by legal entity"/);
  assert.match(src, /<ToolbarSelect label="Filter by state"/);
  assert.match(src, /<AssuranceStatus current=\{o\.current_assurance\}/);  // the shared badge says "Not assessed"
  assert.match(read("lib/currentAssurance.ts"), /NOT_ASSESSED = "Not assessed"/);
  assert.match(src, /label=\{`\$\{o\.open_exceptions\} approved`\}/);
  assert.doesNotMatch(src, /NOT ASSESSED|APPROVED`|end exclusive/);
  assert.match(src, /codeLabel\(o\.current_assurance\.perspective\)/);
});

const RULES = read("app/rules/page.tsx");
const DRAFT = read("app/rules/[id]/page.tsx");
const BENCH = read("app/rules/workbench/page.tsx");
const TESTING = read("components/RuleTesting.tsx");

test("Rules: every action a role cannot take explains itself, with the permission checks unchanged", () => {
  assert.match(RULES, /<GuardedButton className="btn-primary" blocked=\{why\("content_author"\)\} onClick=\{\(\) => setOpen\(true\)\}>New draft<\/GuardedButton>/);
  for (const [step, perm] of [["validate", "content_author"], ["test", "content_author"], ["submit-review", "content_author"],
    ["peer-approve", "content_peer_review"], ["legal-approve", "content_legal_review"]]) {
    assert.match(DRAFT, new RegExp(`<GuardedButton className="btn-ghost" disabled=\\{a\\.busy\\} blocked=\\{why\\("${perm}"\\)\\} onClick=\\{\\(\\) => step\\("${step}"\\)\\}>`), step);
  }
  assert.match(DRAFT, /const canShadow = can\("content_author"\) \|\| can\("content_release"\) \|\| can\("content_legal_review"\);/);
  assert.match(DRAFT, /blocked=\{canShadow \? undefined : whyAny\(\["content_author", "content_release", "content_legal_review"\]\)\} onClick=\{\(\) => step\("shadow"\)\}/);
  assert.match(DRAFT, /<GuardedButton className="btn-accent" disabled=\{busy \|\| !label \|\| !cl\} blocked=\{why\("content_release"\)\}/);
  assert.match(DRAFT, /<GuardedButton className="btn-primary" disabled=\{frozen \|\| a\.busy\} blocked=\{why\("content_author"\)\} onClick=\{save\}>Save revision/);
  // No plain disabled button is left whose reason lives only in a hover title.
  for (const [name, src] of [["rules", RULES], ["draft", DRAFT], ["workbench", BENCH]]) {
    assert.doesNotMatch(src, /disabled=\{[^}]*!can(Author)?\b/, name);
    assert.doesNotMatch(src, /title=\{why\(/, name);
  }
  assert.match(BENCH, /const canAuthor = !!useAuth\(\)\.me\?\.permissions\?\.includes\("content_author"\);/);
  assert.match(BENCH, /blocked=\{!canAuthor \? \(why\("content_author"\) \?\? "Requires the content authoring permission"\) : frozen \?/);
  assert.match(BENCH, /onSaveVector=\{frozen \|\| !canAuthor \? undefined : setPending\}/);
});

test("Rules: codes read as words, while request values and stored non-canonical codes stay exact", () => {
  // Form values are unchanged: only the words people read differ.
  assert.match(DRAFT, /<option value="AST">Typed AST<\/option><option value="DECISION_TABLE">Decision table<\/option>/);
  assert.match(DRAFT, /<option key=\{x\} value=\{x\}>\{codeLabel\(x\)\}<\/option>/);
  assert.match(DRAFT, /<option value=\{d\.change_class\}>\{d\.change_class\} \(stored, non-canonical\)<\/option>/);
  assert.match(BENCH, /<option key=\{c\} value=\{c\}>\{codeLabel\(c\)\}<\/option>/);
  assert.match(TESTING, /<option key=\{o\} value=\{o\}>\{codeLabel\(o\)\}<\/option>/);
  // The request bodies the backend tests describe are untouched.
  assert.match(DRAFT, /decision_table \?\? \{ table_mode: "ANY_MATCH", columns: \[\], rows: \[\] \}/);
  assert.match(BENCH, /golden_vectors: \[\.\.\.existing, vector\]/);
  for (const [name, src] of [["rules", RULES], ["draft", DRAFT], ["workbench", BENCH], ["testing", TESTING]]) {
    assert.doesNotMatch(src, /is not a ZA-RUL-001 §14|\(RUL-REQ-016\)|MATCHES EXPECTED|EXPECTED \$\{|evaluation\(s\)|Would become UNCERTAIN|IN_REVIEW or VERIFIED/, name);
  }
});
