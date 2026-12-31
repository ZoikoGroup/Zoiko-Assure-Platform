// lib/contentOps.ts against the backend it mirrors. No test framework is installed in this frontend, so this uses Node's
// built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/contentOps.test.mjs
// The backend source is only read: the catalog routes, their guards and request models (routers/catalog.py), the
// content rules (engines/catalog.py), the code lists (codes.py) and the content roles (security.py) are compared with
// what the content-operations screens check and send, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  AUTHOR, CONTENT_READERS, COVERAGE_MODES, DERIVABLE_SOURCE, EDITABLE_PROVISION, LEGAL_REVIEW, LIFECYCLES, LINKABLE, ORIGINS, PROVISION_FIELDS,
  SCHEDULE_KINDS, SUBJECT_TYPES, UNREVIEWED, VIEWS, canEncode, coverageOf, createdVersion, definitionBody, definitionHref, definitionProblems, linkIndex,
  linkReasonProblems, linked, linksEditable, listHref, listParams, outcomeUncertain, provisionEditBody, provisionHolds, provisionProblems, readListContext,
  refusalCode, requirementBody, requirementHref, requirementProblems, requirementsPath, unlinkProblems, verifyBlockers, RULE_STATUSES, ruleStatusTone,
} from "./contentOps.ts";
import { RIGHTS_CLASSES, RIGHTS_NOTE, extractionBlocked, shownText } from "./sourceRights.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/catalog.py");
const ENGINE = read("app/engines/catalog.py");
const CODES = read("app/codes.py");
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
/** A pydantic model's fields: name -> {min, max, optional}. A subclass's own block plus its base's. */
function model(name) {
  const src = block(ROUTER, `class ${name}(`);
  const base = src.match(new RegExp(`class ${name}\\((\\w+)\\)`))[1];
  const out = base !== "BaseModel" ? model(base) : {};
  for (const m of src.matchAll(/^ {4}(\w+): ([^=\n]+?)(?: = (.+))?$/gm)) {
    if (m[1] === "model_config") continue;
    const f = m[3] ?? "";
    out[m[1]] = { type: m[2].trim(), min: Number(f.match(/min_length=(\d+)/)?.[1] ?? 0), max: Number(f.match(/max_length=(\d+)/)?.[1] ?? Infinity), optional: /None/.test(m[2]) || /default=/.test(f) };
  }
  return out;
}
const set = (src, name) => [...src.match(new RegExp(`^${name}[^=]*= frozenset\\(\\{([^}]*)\\}\\)`, "m"))[1].matchAll(/"([A-Z_]+)"/g)].map((m) => m[1]).sort();
const route = (marker) => block(ROUTER, marker);

/* ------------------------------------------------------------------ contract with the backend */

test("code lists and content rules are the backend's own", () => {
  const lc = ROUTER.match(/^LIFECYCLES = Literal\[([\s\S]*?)\]/m)[1];
  assert.deepEqual([...LIFECYCLES], [...lc.matchAll(/"([A-Z_]+)"/g)].map((m) => m[1]));
  assert.deepEqual([...SUBJECT_TYPES].sort(), set(ENGINE, "DEFINITION_SUBJECT_TYPES"));
  assert.deepEqual([...SCHEDULE_KINDS].sort(), set(ENGINE, "SCHEDULE_KINDS"));
  assert.deepEqual([...LINKABLE].sort(), set(ENGINE, "LINKABLE"));
  assert.deepEqual([...EDITABLE_PROVISION].sort(), set(ENGINE, "EDITABLE_PROVISION"));
  assert.deepEqual([...DERIVABLE_SOURCE].sort(), set(ENGINE, "DERIVABLE_SOURCE"));
  assert.match(ENGINE, new RegExp(`^UNREVIEWED = "${UNREVIEWED}"$`, "m"));
  assert.deepEqual([...PROVISION_FIELDS], [...ENGINE.match(/^PROVISION_FIELDS = \(([\s\S]*?)\)/m)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]));
  const cov = CODES.match(/"coverage_mode": \{([\s\S]*?)\n    \}/)[1];
  assert.deepEqual([...COVERAGE_MODES].sort(), [...cov.matchAll(/"([A-Z_]+)":/g)].map((m) => m[1]).sort());
  // The origins the catalog writes for requirement versions.
  for (const o of ORIGINS) assert.match(ROUTER + ENGINE, new RegExp(`origin="${o}"`), o);
  assert.match(SECURITY, new RegExp(`^CONTENT_READERS = \\(${CONTENT_READERS.map((p) => `"${p}"`).join(", ")}\\)`, "m"));
});

test("reads are open to the dossier read and content roles; every write is a Zoiko platform content function", () => {
  assert.match(ROUTER, /^CATALOG_READ = \(\*DOSSIER_READ, \*CONTENT_READERS\)/m);
  for (const r of ['@router.get("/requirements")', '@router.get("/requirements/{rv_id}")', '@router.get("/requirements/{rv_id}/history")',
    '@router.get("/requirements/{rv_id}/trace")', '@router.get("/obligation-definitions")', '@router.get("/obligation-definitions/{odef_id}")',
    '@router.get("/obligation-definitions/{odef_id}/trace")', '@router.get("/instruments")', '@router.get("/sources")']) {
    assert.match(route(r), /authorize\(\*CATALOG_READ\)/, r);
  }
  assert.match(route('@router.get("/traceability/validation")'), /authorize\(\*CONTENT_READERS\)/);
  for (const r of ['@router.post("/requirements", status_code=201)', '@router.put("/provisions/{provision_id}")', '@router.post("/obligation-definitions", status_code=201)',
    '@router.post("/obligation-definitions/{odef_id}/links", status_code=201)', '@router.post("/obligation-definitions/{odef_id}/links/{provision_id}/remove")']) {
    assert.match(route(r), new RegExp(`authorize\\("${AUTHOR}", platform=True\\)`), r);
    assert.doesNotMatch(route(r), /Idempotency-Key|Header\(/, `${r} takes no Idempotency-Key`);
  }
  assert.match(route('@router.post("/requirements/{rv_id}/verify")'), new RegExp(`authorize\\("${LEGAL_REVIEW}", human=True, platform=True\\)`));
  assert.match(SECURITY, /if req\.platform and self\.actor\.tenant_id is not None:\s*\n\s*raise self\.deny\("PLATFORM_FUNCTION"/);
  // Organization users never get Zoiko content history records.
  assert.match(route('@router.get("/requirements/{rv_id}/history")'), /if ctx\.actor\.tenant_id is None:/);
});

test("form checks use the request models' exact limits, and bodies carry exactly their fields", () => {
  const prov = model("ProvisionIn"), edit = model("ProvisionEdit"), req = model("RequirementIn"), def = model("DefinitionIn"), add = model("LinkAddIn"), un = model("UnlinkIn");
  const fill = (n) => "x".repeat(n);
  const base = { locator: "Art 1", duty_bearer: "Provider", modality: "MUST", action: "notify", regulated_object: "users", timing: "", normalized_meaning: "Providers must notify users.", evidence_expectation: "" };
  for (const [k, f] of Object.entries(prov)) {
    if (f.min > 0) assert.ok(provisionProblems({ ...base, [k]: fill(f.min - 1) })[k], `${k} below ${f.min}`);
    if (Number.isFinite(f.max)) { assert.ok(provisionProblems({ ...base, [k]: fill(f.max + 1) })[k], `${k} above ${f.max}`); assert.equal(provisionProblems({ ...base, [k]: fill(f.max) })[k], undefined, `${k} at ${f.max}`); }
  }
  assert.deepEqual(provisionProblems(base), {});
  assert.deepEqual(Object.keys(provisionEditBody({ ...base, reason: "" })).sort(), Object.keys(edit).sort());
  assert.ok(provisionProblems({ ...base, reason: fill(edit.reason.max + 1) }, false).reason);
  assert.ok(provisionProblems({ ...base, duty_bearer: UNREVIEWED }, false).duty_bearer, "an unreviewed placeholder is not an encoding");
  const draft = { source_id: "s1", instrument_identifier: "EU-2022-2554", requirement_key: "REQ_A", title: "A title", locator: "Art 5", summary: "", valid_from: "2026-01-01", valid_to: "", provisions: [base] };
  assert.deepEqual(requirementProblems(draft), {});
  assert.deepEqual(Object.keys(requirementBody(draft)).sort(), Object.keys(req).sort());
  assert.deepEqual(Object.keys(requirementBody(draft).provisions[0]).sort(), Object.keys(prov).sort());
  for (const k of ["requirement_key", "title", "locator"]) {
    assert.ok(requirementProblems({ ...draft, [k]: fill(req[k].min - 1) })[k], `${k} below ${req[k].min}`);
    assert.ok(requirementProblems({ ...draft, [k]: fill(req[k].max + 1) })[k], `${k} above ${req[k].max}`);
  }
  assert.match(req.provisions.type + JSON.stringify(req.provisions), /list\[ProvisionIn\]/);
  assert.ok(requirementProblems({ ...draft, provisions: [] }).provisions);
  assert.ok(requirementProblems({ ...draft, provisions: Array(51).fill(base) }).provisions);
  assert.ok(requirementProblems({ ...draft, valid_to: "2026-01-01" }).valid_to, "valid_to must be later than valid_from");
  assert.ok(requirementProblems({ ...draft, provisions: [{ ...base, action: "" }] })["provisions.0.action"]);
  const ddraft = { key: "OD_KEY", title: "A definition", instrument_identifier: "EU-2022-2554", subject_type: "LEGAL_ENTITY", coverage_mode: "ENCODED", schedule_kind: "CONTINUOUS", recurrence_days: "", material: true, template: "", links: [{ requirement_version_id: "rv", provision_id: "p" }], reason: "" };
  assert.deepEqual(definitionProblems(ddraft), {});
  assert.deepEqual(Object.keys(definitionBody(ddraft)).sort(), Object.keys(def).filter((k) => k !== "satisfaction_template").concat("satisfaction_template").sort());
  assert.ok(definitionProblems({ ...ddraft, schedule_kind: "RECURRING" }).recurrence_days, "RECURRING needs recurrence_days");
  assert.equal(definitionBody({ ...ddraft, schedule_kind: "CONTINUOUS", recurrence_days: "30" }).recurrence_days, null, "and only RECURRING has them");
  assert.match(route('@router.post("/obligation-definitions", status_code=201)'), /\(body\.schedule_kind == "RECURRING"\) != \(body\.recurrence_days is not None\)/);
  assert.ok(definitionProblems({ ...ddraft, recurrence_days: "3661", schedule_kind: "RECURRING" }).recurrence_days);
  assert.match(block(ROUTER, "class DefinitionIn("), /recurrence_days: int \| None = Field\(default=None, ge=1, le=3660\)/);
  assert.ok(definitionProblems({ ...ddraft, links: [] }).links);
  assert.ok(definitionProblems({ ...ddraft, links: [{ requirement_version_id: "a", provision_id: "p" }, { requirement_version_id: "b", provision_id: "p" }] }).links, "DUPLICATE_LINK");
  assert.ok(definitionProblems({ ...ddraft, template: "[1]" }).template);
  assert.ok(definitionProblems({ ...ddraft, template: "{" }).template);
  assert.deepEqual(definitionBody({ ...ddraft, template: '{"node_type":"CONTROL","control_key":"C"}' }).satisfaction_template, { node_type: "CONTROL", control_key: "C" });
  assert.ok(unlinkProblems("ab").reason, `an unlink reason needs ${un.reason.min} characters`);
  assert.equal(un.reason.min, 3);
  assert.deepEqual(unlinkProblems("abc"), {});
  assert.ok(linkReasonProblems(fill(add.reason.max + 1)).reason);
  assert.deepEqual(linkReasonProblems(""), {});
});

test("the list's filters are the route's own parameters; the page envelope is items + page.next_cursor", () => {
  const list = route('@router.get("/requirements")');
  for (const p of ["instrument", "lifecycle", "origin", "jurisdiction", "limit", "cursor"]) assert.match(list, new RegExp(`\\b${p}: `), p);
  assert.match(list, /limit: int = Query\(REQ_PAGE_DEFAULT, ge=1, le=REQ_PAGE_MAX\)/);
  assert.match(ROUTER, /^REQ_PAGE_DEFAULT, REQ_PAGE_MAX = 50, 200$/m);
  assert.match(read("app/pagination.py"), /return \{"items": items, "page": \{"next_cursor": next_cursor/);
  assert.equal(requirementsPath({ lifecycle: "VERIFIED", origin: null, jurisdiction: "EU", instrument: null }, "c1"), "/catalog/requirements?lifecycle=VERIFIED&jurisdiction=EU&limit=50&cursor=c1");
  assert.equal(requirementsPath({ lifecycle: null, origin: null, jurisdiction: null, instrument: "EU-2022-2554" }, null, 200), "/catalog/requirements?instrument=EU-2022-2554&limit=200");
});

/* ------------------------------------------------------------------ addresses */

test("list context: only known values are read; links carry it; Back goes to the persona's list", () => {
  const p = (q) => new URLSearchParams(q);
  assert.deepEqual(readListContext(p("view=definitions&lifecycle=VERIFIED&origin=AI_PROPOSED&jurisdiction=EU&instrument=EU-2022-2554")),
    { view: "definitions", lifecycle: "VERIFIED", origin: "AI_PROPOSED", jurisdiction: "EU", instrument: "EU-2022-2554" });
  assert.deepEqual(readListContext(p("view=evil&lifecycle=nope&origin=X&jurisdiction=<b>&instrument=" + "x".repeat(121))),
    { view: "requirements", lifecycle: null, origin: null, jurisdiction: null, instrument: null });
  assert.deepEqual([...VIEWS], ["requirements", "definitions", "catalog", "link-check"]);
  const ctx = { view: "definitions", lifecycle: "VERIFIED", origin: null, jurisdiction: null, instrument: null };
  assert.equal(listParams({ ...ctx, view: "requirements", lifecycle: null }).toString(), "");
  assert.equal(listHref("tenant", ctx), "/regulatory-library?tab=requirements&view=definitions&lifecycle=VERIFIED");
  assert.equal(listHref("content", ctx), "/sources?view=definitions&lifecycle=VERIFIED");
  assert.equal(listHref("content", { ...ctx, view: "requirements", lifecycle: null }), "/sources");
  assert.equal(requirementHref("rv 1", ctx), "/sources/requirements/rv%201?view=definitions&lifecycle=VERIFIED");
  assert.equal(definitionHref("od-1", { ...ctx, view: "requirements", lifecycle: null }), "/sources/obligation-definitions/od-1");
});

/* ------------------------------------------------------------------ traceability coverage */

test("coverage: the provisions of a version some definition links, from the definitions' recorded links", () => {
  const defs = [
    { obligation_definition_id: "d1", key: "D1", provisions: [{ provision_id: "p1", requirement_version_id: "rv1" }, { provision_id: "p2", requirement_version_id: "rv1" }] },
    { obligation_definition_id: "d2", key: "D2", provisions: [{ provision_id: "p1", requirement_version_id: "rv1" }, { provision_id: "p9", requirement_version_id: "rv2" }] },
  ];
  const idx = linkIndex(defs);
  assert.deepEqual(coverageOf({ requirement_version_id: "rv1", provision_count: 2 }, idx), { linked: 2, total: 2, kind: "full" });
  assert.deepEqual(coverageOf({ requirement_version_id: "rv2", provision_count: 3 }, idx), { linked: 1, total: 3, kind: "partial" });
  assert.deepEqual(coverageOf({ requirement_version_id: "rv3", provision_count: 1 }, idx), { linked: 0, total: 1, kind: "none" });
  assert.deepEqual(coverageOf({ requirement_version_id: "rv4", provision_count: 0 }, idx), { linked: 0, total: 0, kind: "no_provisions" });
  assert.deepEqual(idx.defs.get("rv1").map((d) => d.key), ["D1", "D2"]);
  assert.equal(linkIndex(null).provisions.size, 0);
  // The definitions list carries each definition's linked provisions, as provision rows (with requirement_version_id).
  // Each row comes from source_rights.provision_records: the whole row (to_dict), only its protected wording withheld.
  const list = route('@router.get("/obligation-definitions")');
  assert.match(list, /records = \{d\["provision_id"\]: d for d in source_rights\.provision_records\(/);
  assert.match(list, /d\["provisions"\] = \[records\[p\.provision_id\] for p in provisions\[o\.obligation_definition_id\]\]/);
  assert.match(read("app/engines/source_rights.py"), /def provision_records\([\s\S]*?withhold\(to_dict\(p\), /);
  assert.match(read("app/models.py"), /class Provision\(Base\):[\s\S]*?requirement_version_id: Mapped\[str\]/);
});

/* ------------------------------------------------------------------ what can be done now */

test("encode, verify and link rules mirror the engine's", () => {
  assert.equal(canEncode({ lifecycle: "AI_EXTRACTED" }, { lifecycle: "REVIEW_REQUIRED" }), true);
  assert.equal(canEncode({ lifecycle: "REVIEW_REQUIRED" }, { lifecycle: "VERIFIED" }), false);
  assert.equal(canEncode({ lifecycle: "VERIFIED" }, { lifecycle: "REVIEW_REQUIRED" }), false);
  assert.match(block(ENGINE, "def revise_provision("), /if p\.lifecycle not in EDITABLE_PROVISION or \(rv is not None and rv\.lifecycle != "REVIEW_REQUIRED"\)/);
  const verify = block(ENGINE, "def verify(");
  for (const code of ["CONTENT_TRANSITION_NOT_ALLOWED", "SOURCE_NOT_GROUNDED", "REQUIREMENT_HAS_NO_PROVISIONS", "PROVISIONS_NOT_REVIEWED"]) assert.match(verify, new RegExp(code), code);
  const good = { lifecycle: "REVIEW_REQUIRED", provisions: [{ provision_id: "p", lifecycle: "REVIEW_REQUIRED", duty_bearer: "Provider", regulated_object: "users" }], source: { lifecycle: "CLASSIFIED", fingerprint: "f", locator: "l" } };
  assert.deepEqual(verifyBlockers(good), []);
  assert.equal(verifyBlockers({ ...good, lifecycle: "VERIFIED" }).length, 1);
  assert.equal(verifyBlockers({ ...good, provisions: [] }).length, 1);
  assert.equal(verifyBlockers({ ...good, provisions: [{ ...good.provisions[0], duty_bearer: UNREVIEWED }] }).length, 1);
  assert.equal(verifyBlockers({ ...good, provisions: [{ ...good.provisions[0], lifecycle: "AI_EXTRACTED" }] }).length, 1);
  assert.equal(verifyBlockers({ ...good, source: { ...good.source, lifecycle: "WITHDRAWN" } }).length, 1);
  assert.equal(verifyBlockers({ ...good, source: null }).length, 1);
  // Links change only while unreleased: the view's `released` is "a rule of it is published".
  assert.match(block(ENGINE, "def definition_view("), /"released": rule is not None/);
  assert.match(block(ENGINE, "def _require_unreleased("), /OBLIGATION_DEFINITION_RELEASED/);
  assert.match(block(ENGINE, "def remove_link("), /LAST_LINK/);
  assert.equal(linksEditable({ released: false }), true);
  assert.equal(linksEditable({ released: true }), false);
  assert.equal(linksEditable({}), false, "not stated: not offered");
});

test("a published rule's standing: every code the engine returns has its own tone, and only those", () => {
  const codes = [...block(ENGINE, "def rule_effective_status(").matchAll(/return "([A-Z_]+)"/g)].map((m) => m[1]).sort();
  assert.deepEqual([...RULE_STATUSES].sort(), codes);
  assert.deepEqual(RULE_STATUSES.map(ruleStatusTone), ["good", "info", "neutral", "neutral"]);
  assert.equal(ruleStatusTone("SOMETHING_NEW"), null, "an unknown code keeps the badge's unrecognized-code styling");
  // The definition views report it as effective_status (rule_currency's head_status).
  assert.match(block(ENGINE, "def definition_view("), /"effective_status": cur\["head_status"\]/);
});

/* ------------------------------------------------------------------ outcomes after a lost answer */

test("after a lost answer, the record decides: same version identity, saved values, link membership", () => {
  assert.match(block(ENGINE, "def check_identity("), /r\.source_id == source\.source_id and r\.locator == locator and r\.valid_from == valid_from\s*and r\.lifecycle != "WITHDRAWN"/);
  const body = { requirement_key: "K", source_id: "s1", locator: "Art 1", valid_from: "2026-01-01" };
  const v = (o) => ({ requirement_key: "K", locator: "Art 1", valid_from: "2026-01-01", lifecycle: "REVIEW_REQUIRED", source: { source_id: "s1" }, ...o });
  assert.ok(createdVersion([v({})], body));
  assert.equal(createdVersion([v({ lifecycle: "WITHDRAWN" })], body), null);
  assert.equal(createdVersion([v({ locator: "Art 2" })], body), null);
  assert.equal(createdVersion([v({ source: { source_id: "s2" } })], body), null);
  assert.equal(createdVersion([v({ valid_from: "2026-02-01" })], body), null);
  const b = provisionEditBody({ duty_bearer: " Provider ", modality: "MUST", action: "notify", regulated_object: "users", timing: "", normalized_meaning: "m m", evidence_expectation: "", reason: "why" });
  assert.equal(b.duty_bearer, "Provider");
  assert.equal(b.timing, null);
  assert.equal(provisionHolds({ duty_bearer: "Provider", modality: "MUST", action: "notify", regulated_object: "users", timing: null, normalized_meaning: "m m", evidence_expectation: null }, b), true);
  assert.equal(provisionHolds({ duty_bearer: "Other", modality: "MUST", action: "notify", regulated_object: "users", timing: null, normalized_meaning: "m m", evidence_expectation: null }, b), false);
  assert.equal(linked({ provision_ids: ["a", "b"] }, "b"), true);
  assert.equal(linked({ provision_ids: ["a"] }, "b"), false);
  assert.equal(linked({}, "b"), false);
  assert.match(block(ENGINE, "def create_definition("), /OBLIGATION_DEFINITION_KEY_EXISTS/);
  for (const e of [new TypeError("Failed to fetch"), { status: 0 }, { status: 408 }, { status: 429 }, { status: 500 }, { status: 503 }]) assert.equal(outcomeUncertain(e), true, JSON.stringify(e));
  for (const e of [{ status: 400 }, { status: 403 }, { status: 404 }, { status: 409 }, { status: 422 }, null]) assert.equal(outcomeUncertain(e), false, JSON.stringify(e));
  assert.equal(refusalCode({ status: 409, detail: { error: "DUPLICATE_LINK", message: "x" } }), "DUPLICATE_LINK");
  assert.equal(refusalCode({ status: 409, detail: "plain" }), null);
});

/* ------------------------------------------------------------------ source rights (lib/sourceRights.ts) */

test("the form offers exactly the classes the backend accepts, each with its meaning", () => {
  const accepted = read("app/engines/source_rights.py").match(/RightsClass = Literal\[([^\]]+)\]/)[1].match(/[A-Z_]+/g);
  assert.deepEqual([...RIGHTS_CLASSES], accepted);
  assert.deepEqual(Object.keys(RIGHTS_NOTE), accepted);
});

test("extraction is offered only with the permissions the backend asks for", () => {
  const asked = read("app/engines/catalog.py").match(/for op in \(([^)]+)\) if not source_rights\.permits/)[1].match(/[a-z_]+/g);
  const all = Object.fromEntries(asked.map((op) => [op, true]));
  assert.equal(extractionBlocked({ permissions: all }), undefined);
  for (const op of asked) assert.match(extractionBlocked({ permissions: { ...all, [op]: false } }), /own words/, op);
  assert.equal(extractionBlocked({}), undefined);  // an answer without permissions: the server decides
});

test("a withheld field says so and an empty one is not mistaken for it", () => {
  assert.equal(shownText(null), "Withheld under source rights");
  assert.equal(shownText("maintain a register"), "maintain a register");
  assert.equal(shownText(""), "");
});
