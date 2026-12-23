// Codes in words (lib/codes.ts codeLabel, possessive, countOf): the one label map the interface uses to show backend
// codes as words (frontend UX audit, 21 Dec 2026, finding 1). Display only: the code itself is never changed.
import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { codeLabel, codeText, codeWords, countOf, isCode, possessive, RULE_CHANGE_CLASSES } from "./codes.ts";

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const backend = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // only read

test("the codes the audit found on screen read as words", () => {
  const seen = {
    DOES_NOT_APPLY: "Does not apply", PROPOSED: "Proposed", NOT_EVALUATED: "Not evaluated", TEST_NOT_RUN: "Test not run",
    P4_MANUAL_UNATTESTED: "Manual, unattested (P4)", BUSINESS_UNIT: "Business unit", "evidence.captured": "Evidence captured",
    NOT_PROVEN: "Not proven", REQUIRES_REVIEW: "Requires review", IN_REVIEW: "In review",
  };
  for (const [code, words] of Object.entries(seen)) assert.equal(codeLabel(code), words, code);
});

test("acronyms stay in capitals and provenance classes keep their level", () => {
  assert.equal(codeLabel("IPE_VERIFIED"), "IPE verified");
  assert.equal(codeLabel("AI_ASSET"), "AI asset");
  assert.equal(codeLabel("DORA_ICT_RISK_FRAMEWORK"), "DORA ICT risk framework");
  assert.equal(codeLabel("C_MFA_STANDARD"), "C MFA standard");
  assert.equal(codeLabel("ipe.anomaly_raised"), "IPE anomaly raised");
});

test("codes with a curated wording use it", () => {
  assert.equal(codeLabel("PENDING_APPROVAL"), "Awaiting approval");
  assert.equal(codeLabel("K_OF_N_TESTS"), "K of N tests");
  assert.equal(codeLabel("PRODUCT_SERVICE"), "Product or service");
});

test("words, empty values and short capitals are left alone", () => {
  assert.equal(codeLabel("Manual upload"), "Manual upload");
  assert.equal(codeLabel("Meridian Technologies UK Ltd."), "Meridian Technologies UK Ltd.");
  assert.equal(codeLabel("OK"), "OK");
  assert.equal(codeLabel("GB"), "GB");
  assert.equal(codeLabel(""), "");
  assert.equal(codeLabel(null), "");
  assert.equal(codeLabel(undefined), "");
  assert.equal(isCode("Standard MFA"), false);
  assert.equal(isCode("NOT_EVALUATED"), true);
  assert.equal(isCode("OPERATING"), true);
});

test("an unknown code is put into words the same way, never shown raw", () => {
  assert.equal(codeLabel("SOME_FUTURE_STATE"), "Some future state");
  assert.equal(codeLabel("connector.health_degraded"), "Connector health degraded");
});

test("snapshot perspectives and rule authoring modes read as words", () => {
  assert.equal(codeLabel("CURRENT"), "Current");
  assert.equal(codeLabel("AS_KNOWN_THEN"), "As known then");
  assert.equal(codeLabel("RECONSTRUCTED_NOW"), "Reconstructed with current records");
  assert.equal(codeLabel("AS_OF_RECORD_SEQ"), "As of a record cutoff");
  assert.equal(codeLabel("CUSTOM_BITEMPORAL"), "Custom valid and record time");
  assert.equal(codeLabel("AST"), "Typed AST");
  assert.equal(codeLabel("DECISION_TABLE"), "Decision table");
  assert.equal(codeLabel("AST_HASH_MISMATCH"), "AST hash mismatch");
});

test("a controlled code reads as words, but a value outside its set is still shown as stored and marked", () => {
  assert.equal(codeWords("EXECUTABLE_OUTCOME", RULE_CHANGE_CLASSES), "Executable outcome");
  assert.equal(codeWords("EDITORIAL_METADATA", RULE_CHANGE_CLASSES), "Editorial metadata");
  assert.equal(codeWords("MAJOR", RULE_CHANGE_CLASSES), "MAJOR (non-canonical)");
  assert.equal(codeWords("MAJOR", RULE_CHANGE_CLASSES), codeText("MAJOR", RULE_CHANGE_CLASSES));
  assert.equal(codeWords("", RULE_CHANGE_CLASSES), "Not set");
  assert.equal(codeWords(null, RULE_CHANGE_CLASSES), "Not set");
});

test("possessives and counts read correctly", () => {
  assert.equal(possessive("Meridian Global Technologies"), "Meridian Global Technologies'");
  assert.equal(possessive("Meridian Ltd"), "Meridian Ltd's");
  assert.equal(possessive("Your organisation"), "Your organisation's");
  assert.equal(countOf(1, "subject"), "1 subject");
  assert.equal(countOf(3, "subject"), "3 subjects");
  assert.equal(countOf(0, "entity", "entities"), "0 entities");
});

test("an IPE anomaly's severity pill names the recorded severity, not the status whose colour it borrows", () => {
  const IPE = read("components/evidence/IpeChecks.tsx");
  assert.ok(IPE.includes('<td className="td"><Severity value={x.severity} /></td>'), "the queue's severity cell");
  assert.match(IPE, /return <Badge code=\{value\} tone=\{value === "CRITICAL" \|\| value === "HIGH" \? "bad" : "warn"\} title=\{`Severity recorded as \$\{value\}`\} \/>;/);
  assert.doesNotMatch(IPE, /\? "FAIL" : "WARN"\} label=\{x\.severity\}/);
  // The colours are the ones FAIL and WARN gave it, and a tone given outright decides the pill (components/ui.tsx).
  const UI = read("components/ui.tsx");
  assert.match(UI, /const BAD = \[[^\]]*"FAIL"/);
  assert.match(UI, /const WARN = \[[^\]]*"WARN"/);
  assert.match(UI, /const resolved = tone \?\? toneOf\(code\);/);
  // The words it shows for each severity the backend records.
  assert.deepEqual(["CRITICAL", "HIGH", "MEDIUM"].map(codeLabel), ["Critical", "High", "Medium"]);
});

test("pills that take only their colour from a status say what they show, never “Recorded as FAIL”, “WARN” or “PASS”", () => {
  // A tone given outright decides a pill's colour and icon, and a title given outright replaces "Recorded as <code>"
  // (components/ui.tsx). So each pill below keeps the colour of the status it used to borrow.
  const UI = read("components/ui.tsx");
  assert.match(UI, /const resolved = tone \?\? toneOf\(code\);/);
  assert.match(UI, /const unknown = resolved === "unknown";/);
  assert.match(UI, /title=\{title \?\? \(unknown \?/);
  for (const [list, code] of [["GOOD", "PASS"], ["GOOD", "OK"], ["GOOD", "CLOSED"], ["WARN", "WARN"], ["BAD", "FAIL"]])
    assert.match(UI, new RegExp(`const ${list} = \\[[^\\]]*"${code}"`), `${code} is in ${list}`);

  // Issue severity (CRITICAL, HIGH, MEDIUM): red for CRITICAL or HIGH, amber otherwise, as severityCode's status gave it.
  const ISSUES = read("components/issues/IssueLifecycle.tsx");
  assert.ok(ISSUES.includes("export function SeverityBadge({ severity, title }: { severity: string; title?: string }) {\n"
    + "  return <Badge code={severity} tone={toneOf(severityCode(severity))} label={severity} title={title ?? `Severity recorded as ${severity}`} />;"));
  assert.ok(ISSUES.includes("<Badge code={issue.state} /><SeverityBadge severity={issue.severity} />"), "the issue drawer");
  for (const p of ["app/governance/page.tsx", "app/obligations/[lineage]/page.tsx"])
    assert.ok(read(p).includes('<td className="td"><SeverityBadge severity={i.severity} /></td>'), p);
  // A severity not recorded yet (the issue a rule would raise) is not called recorded.
  assert.ok(read("components/issues/RaiseObligationIssue.tsx").includes(
    "issue · severity <SeverityBadge severity={rule.severity} title={`The issue is raised with severity ${rule.severity}`} /> · priority {rule.priority}."));
  for (const p of ["components/issues/IssueLifecycle.tsx", "app/governance/page.tsx", "app/obligations/[lineage]/page.tsx", "components/issues/RaiseObligationIssue.tsx"])
    assert.doesNotMatch(read(p), /<Badge code=\{severityCode\(/, p);

  // A link-check finding's severity, ERROR or WARNING (backend/app/engines/catalog.py), in the colour of FAIL or WARN.
  assert.match(backend("app/engines/catalog.py"), /def _issue\(code: str, severity: str, message: str/);
  assert.match(backend("app/engines/catalog.py"), /_issue\("SOURCE_NOT_GROUNDED", "ERROR" if released else "WARNING"/);
  for (const p of ["components/content/CatalogLists.tsx", "components/content/RequirementRecord.tsx"]) {
    assert.ok(read(p).includes('<Badge code={i.severity} tone={i.severity === "ERROR" ? "bad" : "warn"} label={i.severity} title={`Link check severity: ${i.severity}`} />'), p);
    assert.doesNotMatch(read(p), /code=\{i\.severity === "ERROR" \? "FAIL" : "WARN"\}/, p);
  }

  // A source whose stored text no longer matches its stored fingerprint (fingerprint_intact false).
  assert.match(backend("app/engines/catalog.py"), /def fingerprint_intact\(s: RegulatorySource\) -> bool:\n    """The stored fingerprint still matches the stored text/);
  for (const p of ["components/content/RequirementRecord.tsx", "components/content/DefinitionRecord.tsx"]) {
    assert.ok(read(p).includes('<Badge tone="bad" label="TEXT CHANGED" title="The stored fingerprint no longer matches the stored text" />'), p);
    assert.doesNotMatch(read(p), /code="FAIL" label="TEXT CHANGED"/, p);
  }

  // An IPE run's missing scopes: required minus actual, worked out when the run is read.
  assert.match(backend("app/routers/integration.py"), /"missing": sorted\(set\(ext\.required_scopes\) - set\(r\.actual_scopes\)\)/);
  const IPE = read("app/ipe/[id]/page.tsx");
  assert.ok(IPE.includes(`<Badge key="m" tone="bad" label={d.scope_check.missing.join(", ")} title="Required scopes that are not among the run's actual scopes" />`));
  assert.ok(IPE.includes(`<Badge key="m" tone="good" label="none" title="Every required scope is among the run's actual scopes" />`));
  assert.doesNotMatch(IPE, /<Badge key="m" code="(?:FAIL|PASS)"/);

  // Legal holds: a hold's status (ACTIVE, RELEASED) and the evidence's legal_hold flag.
  assert.match(backend("app/engines/governance.py"), /prior="ACTIVE", new="RELEASED"/);
  const HISTORY = read("components/GovernanceHistory.tsx");
  assert.ok(HISTORY.includes('export function HoldStatusBadge({ status }: { status: string }) {\n'
    + '  return <Badge code={status} tone={status === "ACTIVE" ? "warn" : "good"} label={status} title={`Recorded as ${status}`} />;'));
  assert.ok(HISTORY.includes('if (kind === "hold" && (code === "ACTIVE" || code === "RELEASED")) return <HoldStatusBadge status={code} />;'));
  const EVIDENCE = read("app/evidence/[id]/page.tsx");
  assert.ok(EVIDENCE.includes('<div key={h.hold_id} className="text-xs"><HoldStatusBadge status={h.status} /> {h.authority} — {h.reason}</div>'));
  assert.ok(EVIDENCE.includes('["Legal hold now", e.legal_hold ? <Badge key="h" tone="warn" label="ACTIVE" title="A legal hold is active. Erasure and retention expiry are blocked." />'));
  assert.equal(EVIDENCE.split("A legal hold is active. Erasure and retention expiry are blocked.").length - 1, 2, "the words of the page's own notice");
  for (const [p, src] of [["GovernanceHistory", HISTORY], ["evidence page", EVIDENCE]])
    assert.doesNotMatch(src, /code=\{(?:code|h\.status) === "ACTIVE" \? "WARN" : "CLOSED"\}|code="WARN" label="ACTIVE"/, p);

  // An expression whose stored text does not match its recorded hash, in the words of the page's own notice.
  const EXPRESSION = read("app/obligations/[lineage]/expressions/[versionId]/page.tsx");
  assert.ok(EXPRESSION.includes("The stored expression of this version does not match its recorded hash (or its integrity was not reported)."));
  assert.ok(EXPRESSION.includes('<Badge tone="bad" label="MISMATCH" title="The stored expression does not match its recorded hash (or its integrity was not reported)" />'));
  assert.doesNotMatch(EXPRESSION, /code="FAIL" label="MISMATCH"/);

  // A content release's two verification marks: the hash in the backend's words, the signature in the meaning Source
  // Integrity gives the answer's signature status, which is VALID exactly when signature_ok is true.
  const VERIFY = backend("app/engines/release_verification.py");
  assert.match(VERIFY, /"manifest_hash_ok": hash_ok, "signature_ok": signature\["status"\] == VALID,/);
  for (const words of ["The manifest re-hashes to the recorded manifest hash.", "The manifest does not re-hash to the recorded manifest hash.",
    "The signature verifies over the exact canonical manifest."]) assert.ok(VERIFY.includes(words), words);
  const SIGNATURE_STATUS = read("lib/sourceIntegrity.ts").split("export const SIGNATURE_STATUS: Record<string, Term> = {")[1].split("\n};")[0];
  for (const status of ["VALID", "INVALID", "MISSING", "MALFORMED", "UNSUPPORTED_ALGORITHM", "KEY_UNAVAILABLE"])
    assert.match(SIGNATURE_STATUS, new RegExp(`\\n  ${status}: \\{ label: "[^"]+", tone: "\\w+",\\s+meaning: "`), status);
  const RELEASES = read("components/regulatory-library/ContentReleases.tsx");
  assert.ok(RELEASES.includes('import { SIGNATURE_STATUS, termOf } from "@/lib/sourceIntegrity";'));
  assert.ok(RELEASES.includes("<VerificationMarks v={ver[r.content_release_id]} />"));
  assert.ok(RELEASES.includes('<Badge tone={v.manifest_hash_ok ? "good" : "bad"} label="hash"\n'
    + '        title={v.manifest_hash_ok ? "The manifest re-hashes to the recorded manifest hash." : "The manifest does not re-hash to the recorded manifest hash."} />'));
  assert.ok(RELEASES.includes("const signature = (status && termOf(SIGNATURE_STATUS, status)?.meaning)\n"
    + '    || (v.signature_ok ? "The signature verifies over the exact canonical manifest." : "The signature did not verify over the canonical manifest.");'));
  assert.ok(RELEASES.includes('<Badge tone={v.signature_ok ? "good" : "bad"} label="signature" title={signature} />'));
  assert.doesNotMatch(RELEASES, /\? "PASS" : "FAIL"/);

  // Two expression versions compared: the marks are worked out from both versions, so each says how they differ.
  const VERSIONS = read("components/ExpressionVersions.tsx");
  assert.ok(VERSIONS.includes("const earlier = `v${base.version}`, later = `v${target.version}`;"));
  assert.ok(VERSIONS.includes("const onlyLater = `In ${later}, not in ${earlier}`, onlyEarlier = `In ${earlier}, not in ${later}`;"));
  for (const [badge, count] of [['<Badge tone="good" label="ADDED" title={onlyLater} />', 2], ['<Badge tone="bad" label="RETIRED" title={onlyEarlier} />', 1],
    ['<Badge tone="warn" label="REBOUND" title={`Mapped differently in ${later} than in ${earlier}`} />', 1],
    ['<Badge tone="bad" label="REMOVED" title={onlyEarlier} />', 1],
    ['<Badge tone="warn" label="CHANGED" title={`In both versions, changed between ${earlier} and ${later}`} />', 1]])
    assert.equal(VERSIONS.split(badge).length - 1, count, badge);
  assert.doesNotMatch(VERSIONS, /<Badge code="(?:OK|FAIL|WARN)" label="(?:ADDED|RETIRED|REBOUND|REMOVED|CHANGED)" \/>/);
});

test("round 6: a pill that borrowed a status code says what its value means, on hover, keyboard focus and press", () => {
  // The shared mechanism (components/ui.tsx Explained): a button described by its explanation, a bubble on hover, on
  // keyboard focus and on press (click, tap, Enter or Space; pressed again it closes), and Escape, blur or a press
  // elsewhere close it. Nothing is prevented, so a selectable row around it still selects.
  const UI = read("components/ui.tsx");
  const explained = UI.split("function Explained(")[1].split("\n}\n")[0];
  assert.ok(explained.includes('<button ref={btn} type="button" {...attrs} aria-describedby={tipId} className={className}'));
  assert.ok(explained.includes("<span id={tipId} hidden>{explain}</span>"));
  assert.ok(explained.includes('onClick={() => { if (open === "pinned") setOpen(""); else show("pinned"); }}'));
  assert.ok(explained.includes('onMouseEnter={() => { if (!open) show("hover"); }} onMouseLeave={() => { if (open === "hover") setOpen(""); }}'));
  assert.ok(explained.includes('onFocus={(e) => { if (!open && keyboardFocus(e.currentTarget)) show("focus"); }}'));
  assert.ok(explained.includes('onBlur={() => setOpen("")}'));
  assert.ok(explained.includes('if (e.key === "Escape" && open) { e.stopPropagation(); e.nativeEvent.stopImmediatePropagation(); setOpen(""); }'));
  assert.ok(explained.includes('document.addEventListener("pointerdown", outside, true);'));
  assert.ok(explained.includes('<span aria-hidden className="za-fade-in fixed z-[75]'));
  assert.doesNotMatch(explained, /preventDefault/);
  // A pill given `explain` explains itself that way; without it, the pill and its tooltip are exactly as before.
  assert.ok(UI.includes('if (explain) return <Explained explain={explain} attrs={{ "data-code": code ?? undefined }} className={`${cls} cursor-help`}>{body}</Explained>;'));

  // Each pill keeps its words and colour; it no longer borrows a status code whose tooltip would say "Recorded as …".
  const pills = {
    "app/applicability/[id]/page.tsx": [
      ['<Badge key="rp" tone={e.replay.matches ? "good" : "bad"} label={e.replay.matches ? `reproduced ${e.replay.reproduced_outcome}` : "MISMATCH"} explain={replayMeaning(e.replay)} />',
        '<Badge code={c.challenge_class} tone="review" label={c.challenge_class} explain={`The class of challenge raised, recorded as ${c.challenge_class}. How it is handled is stated below.`} />'],
      /code=\{e\.replay\.matches \? "PASS" : "FAIL"\}|code="REVIEW" label=\{c\.challenge_class\}/],
    "app/connectors/page.tsx": [
      ['<Badge tone="bad" label={`missing scopes: ${i.scope_shortfall.join(", ")}`}', 'explain="Scopes that this connector\'s extraction contracts require and that this installation has not been granted." />'],
      /code="FAIL" label=\{`missing scopes/],
    "app/controls/[id]/evaluations/[evaluationId]/page.tsx": [
      ['<Badge tone="good" label="LATEST" explain="The most recently recorded evaluation of this control." />',
        '<Badge tone="info" label="EARLIER RECORD" explain="Not the most recently recorded evaluation of this control: a later one has been recorded." />'],
      /code="OK" label="LATEST"|code="INFO" tone="info" label="EARLIER RECORD"/],
    "app/obligations/[lineage]/page.tsx": [
      ['<Badge tone="warn" label={`${missing} MISSING`}', 'explain={`${countOf(missing, "required control has", "required controls have")} no implementation for this obligation\'s subject or its legal entity.`} />',
        '<Badge tone="warn" label="Missing" explain="No implementation of this control was found for this obligation\'s subject, or for its legal entity." />'],
      /code="MISSING" label=\{`\$\{missing\} MISSING`\}|<Badge code="MISSING" \/>/],
    "components/content/CatalogLists.tsx": [
      ['<Badge tone={c.kind === "full" ? "good" : "warn"} label={c.kind === "full" ? "ALL LINKED" : c.kind === "partial" ? "PARTLY LINKED" : "NOT LINKED"} explain={coverageMeaning(c)} />',
        '<Badge tone="good" label="NO ERRORS" explain="The link check found no finding of severity ERROR. Any warnings are listed below." />',
        '<Badge tone="bad" label={`${d?.errors ?? "?"} ERROR${d?.errors === 1 ? "" : "S"}`}'],
      /code=\{c\.kind === "full" \? "OK"|code="OK" label="NO ERRORS"|code="FAIL" label=\{`\$\{d\?\.errors/],
    "components/content/DefinitionRecord.tsx": [
      ['<Badge key="r" tone="good" label="RELEASED" explain="A rule version of this definition is published, so it is part of a signed content release." />',
        '<Badge key="r" tone="review" label="NOT RELEASED" explain="No rule version of this definition is published yet, so it is not part of a signed content release." />',
        '<Badge tone="warn" label="NOT IN CATALOGUE" explain="No control definition with this key is in the control catalogue." />'],
      /code="PUBLISHED" label="RELEASED"|code="REVIEW_REQUIRED" label="NOT RELEASED"|code="MISSING" label="NOT IN CATALOGUE"/],
    "components/content/RequirementRecord.tsx": [
      ['<Badge code={UNREVIEWED} tone="warn" label="TO REVIEW" explain={`Recorded as ${UNREVIEWED}: the duty bearer is not yet reviewed and encoded.`} />',
        '<Badge code={UNREVIEWED} tone="warn" label="TO REVIEW" explain={`Recorded as ${UNREVIEWED}: the regulated object is not yet reviewed and encoded.`} />'],
      /code="MISSING" label="TO REVIEW"/],
    "components/evidence/IpeChecks.tsx": [
      ['<Badge code={x.disposition_code} tone="good" label={x.disposition_code} explain={`Disposition recorded as ${x.disposition_code}. A disposition is a governed record; it never edits the original check result.`} />'],
      /code="CLOSED" label=\{x\.disposition_code\}/],
    "components/assistant-admin/OpsConsole.tsx": [
      ['<Badge code={r.action} tone="neutral" label={r.action.replace(/_/g, " ")}',
        'explain={r.action === "disable_generation" ? "Recorded as disable_generation: model-generated answers were disabled (reviewed answers keep working)." : `Recorded as ${r.action}`} />'],
      /code="DISABLED" label=\{r\.action/],
    "components/ExpressionVersions.tsx": [
      ['<Badge tone="info" label="NOT IN FORCE" explain="Not the version the evaluator uses for the present instant." />',
        '<Badge code="OK" label="IN FORCE NOW" title="The version the evaluator uses for the present instant" />'],
      /code="INFO" tone="info" label="NOT IN FORCE"/],
    "app/ai/page.tsx": [
      ['const levelMeaning = (level: string) => `Authority level recorded as ${level}${LEVEL_NAME[level] ? `: ${LEVEL_NAME[level]}` : ""}.`;',
        '<Badge code={g.status} tone="neutral" label="Expired" explain={`Recorded as ${g.status}, but its expiry (${fmtDate(g.expires_at)}) has passed.`} />'],
      /code="ACTIVE" tone="info" label=\{g\.authority_level\}|code=\{expired\(g\) \? "EXPIRED" : g\.status\}/],
    "app/rules/[id]/page.tsx": [
      ['<Badge tone={rep.ok ? "good" : "bad"} label={codeLabel(rep.ok ? "PASS" : "FAIL")}'],
      /<Badge code=\{rep\.ok \? "PASS" : "FAIL"\} \/>/],
    "components/RuleTesting.tsx": [
      ['<Badge tone={rep.all_passed ? "good" : "bad"} label={codeLabel(rep.all_passed ? "PASS" : "FAIL")} explain={vectorsMeaning(rep)} />',
        '<Badge tone={r.passed ? "good" : "bad"} label={codeLabel(r.passed ? "PASS" : "FAIL")} explain={vectorMeaning(r)} />'],
      /<Badge code=\{(?:rep\.all_passed|r\.passed) \? "PASS" : "FAIL"\} \/>/],
    "components/regulatory-library/ContentReleases.tsx": [
      ['{r.correction_of_release_id && <Badge tone="info" label="Correction"',
        'explain={`This release corrects release ${data.find((x) => x.content_release_id === r.correction_of_release_id)?.label ?? `${String(r.correction_of_release_id).slice(0, 8)}…`}.`} />}'],
      /<Badge code="CORRECTION" \/>/],
    "app/ipe/[id]/page.tsx": [
      ['<Badge tone="bad" label="TERMINAL NOT REACHED"', 'explain="The enumeration was not shown to reach its last page: the source did not report reaching it, or a page cursor repeated. The Enumeration check records this as IPE_CURSOR_INCOMPLETE." />'],
      /code="IPE_CURSOR_INCOMPLETE" label="TERMINAL NOT REACHED"/],
  };
  for (const [file, [uses, borrowed]] of Object.entries(pills)) {
    const src = read(file);
    for (const u of uses) assert.ok(src.includes(u), `${file}: ${u}`);
    assert.doesNotMatch(src, borrowed, file);
  }
  // The authority level pill in both places, and the borrowed words still read as they did ("Pass", "Fail", "Correction").
  assert.equal(read("app/ai/page.tsx").split('<Badge code={g.authority_level} tone="info" label={g.authority_level} explain={levelMeaning(g.authority_level)} />').length - 1, 2);
  for (const [code, words] of [["PASS", "Pass"], ["FAIL", "Fail"], ["CORRECTION", "Correction"], ["MISSING", "Missing"], ["EXPIRED", "Expired"]])
    assert.equal(codeLabel(code), words, code);

  // What each explanation says, against the backend that decides the value (read only).
  const RULES = backend("app/engines/rules.py");
  assert.ok(RULES.includes('"passed": ok and not mism, "trace_mismatches": mism})'), "a vector passes on its outcome and trace");
  assert.ok(RULES.includes('"all_passed": bool(results) and passed == len(results)'), "the report passes when every vector ran and passed");
  assert.ok(RULES.includes('return {"ok": not errors, "issues": issues, "error_count": len(errors),'), "validation is ok with no ERROR issue");
  const REPLAY = backend("app/routers/applicability.py");
  assert.ok(REPLAY.includes('"matches": out["outcome"] == e.outcome and out["input_bundle_hash"] == e.input_bundle_hash,'), "replay matches on outcome and bundle hash");
  const IPE = backend("app/engines/ipe.py");
  assert.ok(IPE.includes('terminal = bool(payload.get("terminal_reached")) and not loop'), "terminal state is reached and loop-free");
  assert.ok(IPE.includes('chk("ENUMERATION", "Enumeration", "COMPLETENESS", terminal, "IPE_CURSOR_INCOMPLETE",'), "the Enumeration check records the reason");
  assert.match(backend("app/routers/integration.py"), /scope_shortfall/);
});

test("round 6: the design system's ordinary help names no internal requirement identifier", () => {
  // /design-system is open to every signed-in person, so its help is customer-facing; the Super Admin Planes page is
  // staff-only (lib/staffDesignAndSearch.test.mjs) and keeps its references. Comments are not shown, so they are left out.
  const root = new URL("../app/design-system/", import.meta.url);
  const files = [];
  const walk = (dir, rel) => {
    for (const name of readdirSync(dir)) {
      const url = new URL(`${name}${statSync(new URL(name, dir)).isDirectory() ? "/" : ""}`, dir);
      const path = `${rel}${name}`;
      if (path === "super-admin") continue;
      if (url.href.endsWith("/")) walk(url, `${path}/`);
      else if (/\.tsx?$/.test(name)) files.push(path);
    }
  };
  walk(root, "");
  assert.ok(files.length > 20, `${files.length} design-system files read`);
  const shown = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "").replace(/\s\/\/ .*$/gm, "");
  for (const f of files) assert.doesNotMatch(shown(read(`app/design-system/${f}`)), /\b(?:SA|ORG|INV)-\d{1,3}\b/, f);

  const HOME = read("app/design-system/page.tsx");
  assert.ok(HOME.includes('<Plane tone="secondary" title="Platform Control Plane" chip="Super Admin"'));
  assert.ok(HOME.includes('<Plane tone="accent" title="Customer Assurance Workspace" chip="Organization"'));
  assert.ok(read("app/design-system/org-workspace/page.tsx").includes(
    "Super Admin have no standing access to any of it. Registry administration is done by the Super Admin, never here."));
  const SETTINGS = read("app/design-system/org-workspace/_areas/Settings.tsx");
  assert.ok(SETTINGS.includes('"Reading the record needs an organization account; Zoiko staff are refused (403)"'));
  assert.ok(SETTINGS.includes("Off by default. Zoiko staff and the Super Admin are refused, which shows as an error here."));
  // The verifier in the words of the real Audit Packages screen, not a repository path; its result codes are unchanged.
  const PACKAGE = read("app/design-system/flows/_flows/PackageFlow.tsx");
  assert.ok(PACKAGE.includes("An auditor can verify the package offline with the open verifier or the public upload check. The result is PASS,"));
  assert.ok(PACKAGE.includes("PASS_WITH_WARNINGS or FAIL; HISTORICAL_HMAC_NOT_EXTERNALLY_RECOMPUTED is always listed"));
  assert.doesNotMatch(PACKAGE, /backend\/verifier\/verify_package\.py/);
  assert.match(read("components/audit-reporting/AuditPackages.tsx"), /the open verifier/);
});
