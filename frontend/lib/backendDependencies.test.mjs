// SA4 · FE-11: the "Backend required" panels on the Super Admin demonstration screens. No test framework is installed
// in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From
// frontend/:
//     node --test lib/backendDependencies.test.mjs
// Each screen's dependencies (lib/backendDependencies.ts) are checked against the backend source they describe, which
// is only read: if the backend gains the capability, or changes what it offers, this fails and the panel must change.
// The screens' wiring is checked in their source: each shows its panel and still takes its data from its own data hook
// (the seam a live read will replace). Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { BACKEND_DEPENDENCIES } from "./backendDependencies.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const backend = (p) => read(`../backend/${p}`);
const backendTree = (dir) => readdirSync(path.join(FRONTEND, "../backend", dir), { recursive: true })
  .filter((f) => String(f).endsWith(".py")).map((f) => backend(path.posix.join(dir, String(f).replace(/\\/g, "/"))));

const SCREENS = {
  "/source-integrity": { file: "components/source-integrity/SourceIntegrity.tsx", hook: "useSourceIntegrityData()", ids: ["BE-18"] },
  "/jit-access": { file: "components/jit-access/JitAccess.tsx", hook: "useJitAccessData()", ids: ["BE-19"] },
  "/administrative-audit": { file: "components/administrative-audit/AdministrativeAudit.tsx", hook: "useAdministrativeAuditData(preview)", ids: ["BE-09", "BE-10"] },
};

test("every demonstration screen names its SA1 backend items, each with what is needed and what exists today", () => {
  assert.deepEqual(Object.keys(BACKEND_DEPENDENCIES).sort(), Object.keys(SCREENS).sort());
  for (const [screen, { ids }] of Object.entries(SCREENS)) {
    const items = BACKEND_DEPENDENCIES[screen];
    assert.deepEqual(items.map((d) => d.id), ids, screen);
    for (const d of items) {
      assert.match(d.id, /^BE-\d\d$/);
      assert.ok(d.title.trim().length > 0, `${d.id} title`);
      for (const field of ["needs", "today"]) assert.ok(d[field].length > 40, `${d.id} ${field}`);
    }
  }
});

test("each screen shows its panel and keeps its data-hook seam; the panel itself makes no request", () => {
  for (const [screen, { file, hook }] of Object.entries(SCREENS)) {
    const src = read(file);
    assert.ok(src.includes(`<BackendRequired screen="${screen}" />`), `${file} shows the panel`);
    assert.ok(src.includes(hook), `${file} still reads through ${hook}`);
    // errText (a message formatter) is all a screen may take from lib/api.ts: no api() call, no fetch.
    assert.doesNotMatch(src, /\bapi\s*[<(]|\bfetch\s*\(|useApi/, `${file} makes no request`);
  }
  const demo = read("components/platformDemo.tsx");
  assert.match(demo, /export function BackendRequired\(\{ screen \}: \{ screen: DemoScreen \}\)/);
  assert.doesNotMatch(demo, /from "@\/lib\/api"|\bfetch\s*\(|useApi/);
  assert.doesNotMatch(read("lib/backendDependencies.ts"), /^import /m, "plain data");
});

/* --------------------------------------------------------------------------- each "today" against the backend */
test("BE-18: the catalogue release reads are not served to the Super Admin, and an intact release cannot verify as VALID", () => {
  const catalog = backend("app/routers/catalog.py");
  const security = backend("app/security.py");
  assert.match(catalog, /^CATALOG_READ = \(\*DOSSIER_READ, \*CONTENT_READERS\)$/m);
  const tuple = (name) => security.match(new RegExp(`^${name} = \\(([^)]*)\\)`, "m"))[1];
  assert.ok(!`${tuple("DOSSIER_READ")} ${tuple("CONTENT_READERS")}`.includes("manage_organisations"), "the Super Admin's permission is not a catalogue reader");
  assert.match(catalog, /@router\.get\("\/releases"\)\ndef releases\(ctx: Ctx = Depends\(authorize\(\*CATALOG_READ\)\)\)/);
  assert.match(catalog, /@router\.get\("\/releases\/\{release_id\}\/verify"\)\ndef verify_release\([^)]*authorize\(\*CATALOG_READ\)/);
  assert.match(catalog, /while no content-release trust anchor exists \(RUL-ADR-06, C-07\) an intact release is\s+UNVERIFIABLE, never VALID/);
});

test("BE-19: the backend has no just-in-time, break-glass or support-access model or route", () => {
  // "jit" at the start of any identifier or word (JitGrant, platform_jit_grant, jit-access), but not "jitter".
  for (const src of backendTree("app")) assert.doesNotMatch(src, /(?<![a-z])jit(?!ter)|just[-_ ]in[-_ ]time|break[-_ ]?glass|support[-_ ]access/i);
});

test("BE-09: the audit read serves organisation users within their own organisation, never platform records", () => {
  const core = backend("app/routers/core.py");
  const route = core.slice(core.indexOf('@router.get("/audit-events")'), core.indexOf("\n@router.", core.indexOf('@router.get("/audit-events")') + 1));
  assert.match(route, /ctx: Ctx = Depends\(authorize\(\*READ\)\)/);
  assert.match(route, /platform rows \(no tenant\) are never included/);
  assert.doesNotMatch(backend("app/routers/platform.py"), /audit-events|audit_events/, "no platform audit read yet");
  // What the Super Admin has instead: an organisation's record carries its 50 most recent platform changes.
  assert.match(backend("app/routers/platform.py"), /limit\(50\)/);
});

test("BE-10: audit records are written without a correlation ID or request context; renames and appointments take no reason", () => {
  const platformCore = backend("app/platform.py");
  const auditFn = platformCore.slice(platformCore.indexOf("def audit("), platformCore.indexOf("\ndef ", platformCore.indexOf("def audit(") + 1));
  assert.match(backend("app/models.py"), /correlation_id: Mapped\[str \| None\]/, "the field exists");
  assert.doesNotMatch(auditFn, /correlation_id|request|user_agent/, "audit() leaves it empty and records no request context");
  const routes = backend("app/routers/platform.py");
  const model = (name) => routes.slice(routes.indexOf(`class ${name}(`), routes.indexOf("\n\n", routes.indexOf(`class ${name}(`)));
  assert.doesNotMatch(model("OrganisationEdit"), /reason/);
  assert.doesNotMatch(model("AdminSpec"), /reason/);
  assert.match(model("StatusIn"), /reason: str = Field\(min_length=3/, "status changes do record a reason");
});
