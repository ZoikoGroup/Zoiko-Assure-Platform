// The authority a legal hold needs (lib/legalHold.ts) and the form that asks for it (app/evidence/[id]/page.tsx), checked
// against the backend rule it repeats. The .tsx file cannot run under node --test, so its text is read from source.
// From frontend/:  node --test lib/legalHold.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { HOLD_AUTHORITY_MAX, holdAuthority, holdAuthorityProblem } from "./legalHold.ts";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PAGE = read("../app/evidence/[id]/page.tsx");
const ROUTE = read("../../backend/app/routers/evidence.py");
const FORM = PAGE.slice(PAGE.indexOf("function ActionModal"));

test("no authority, or one of spaces, is a problem that says what to enter", () => {
  for (const typed of ["", " ", "\t\n  "]) assert.match(holdAuthorityProblem(typed), /who or what orders this hold/);
  for (const typed of ["General Counsel", "  Court order 17/2026  ", "x"]) assert.equal(holdAuthorityProblem(typed), null);
});

test("the longest authority is the server's, counted without the spaces around it", () => {
  assert.equal(holdAuthorityProblem("x".repeat(HOLD_AUTHORITY_MAX)), null);
  assert.equal(holdAuthorityProblem(` ${"x".repeat(HOLD_AUTHORITY_MAX)} `), null);
  assert.equal(holdAuthorityProblem("⚖️".repeat(HOLD_AUTHORITY_MAX / 2)), null);  // two characters each, as Python counts
  assert.match(holdAuthorityProblem("x".repeat(HOLD_AUTHORITY_MAX + 1)), /at most 200 characters/);
  assert.equal(holdAuthority("  General Counsel "), "General Counsel");
});

test("the server still decides: it strips the authority and refuses an empty or longer one", () => {
  const hold = ROUTE.slice(ROUTE.indexOf('@router.post("/evidence/{evidence_id}/hold")')).split("\n@router.")[0];
  assert.match(hold, /authority = \(body\.authority or ""\)\.strip\(\)/);
  assert.match(hold, new RegExp(`if not 0 < len\\(authority\\) <= ${HOLD_AUTHORITY_MAX}:`));
  assert.match(hold, /raise HTTPException\(422, "authority must name who or what orders this hold/);
});

test("the form marks the authority as required and says what is wrong with it, to a screen reader too", () => {
  assert.match(FORM, /kind === "hold" \? "Authority \(required\)"/);
  const input = FORM.slice(FORM.indexOf("<input id={`${fid}-extra`}")).split("/>")[0];
  assert.match(input, /required=\{kind === "hold"\}/);
  assert.match(input, /aria-invalid=\{Boolean\(showAuthority\)\}/);
  assert.match(input, /aria-describedby=\{showAuthority \? `\$\{fid\}-extra-error` : undefined\}/);
  assert.match(FORM, /<FieldError id=\{`\$\{fid\}-extra`\} message=\{showAuthority\} \/>/);
});

test("a hold without a valid authority is not sent, and what is sent is the authority without spaces around it", () => {
  const submit = FORM.slice(FORM.indexOf("const submit = () => {"));
  const guard = submit.indexOf("if (authorityProblem || reasonMissing)");
  assert.ok(guard > 0 && guard < submit.indexOf("a.run("), "checked before anything is sent");
  assert.match(submit, /if \(authorityProblem \|\| reasonMissing\) \{ setTried\(true\); \(authorityProblem \? extraRef : reasonRef\)\.current\?\.focus\(\); return; \}/);
  assert.match(FORM, /const authorityProblem = kind === "hold" \? holdAuthorityProblem\(extra\) : null;/);
  assert.match(submit, /authority: kind === "hold" \? holdAuthority\(extra\) : null/);
});
