// SA4 · FE-11: the "Backend required" panels on the Super Admin demonstration screens. No test framework is installed
// in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From
// frontend/:
//     node --test lib/backendDependencies.test.mjs
// Each screen's dependencies (lib/backendDependencies.ts) are checked against the backend source they describe, which
// is only read: if the backend gains the capability, or changes what it offers, this fails and the panel must change.
// The screens' wiring is checked in their source: each demonstration screen shows its panel and still takes its data
// from its own data hook (the seam a live read will replace). Source Integrity is live since T20 (its own checks are in
// lib/sourceIntegrity.test.mjs) and still shows the item it waits for. Nothing is written and no request is made.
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
  // Live since T20: it reads and verifies the content releases, and BE-18 is what it still waits for.
  "/source-integrity": { file: "components/source-integrity/SourceIntegrity.tsx", hook: "useSourceIntegrityData()", ids: ["BE-18"], live: true },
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

test("each demonstration screen shows its panel and keeps its data-hook seam; the panel itself makes no request", () => {
  for (const [screen, { file, hook, live }] of Object.entries(SCREENS)) {
    if (live) continue;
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

test("Source Integrity is live (T20) and still shows BE-18, without the demonstration panel or markers", () => {
  const { file, hook } = SCREENS["/source-integrity"];
  const src = read(file);
  assert.ok(src.includes(hook), `${file} reads through ${hook}`);
  assert.ok(src.includes('BACKEND_DEPENDENCIES["/source-integrity"]'), "it lists what it still waits for");
  // BackendRequired says the screen shows demonstration data, which is no longer so.
  assert.doesNotMatch(src, /<BackendRequired\b|useSyntheticDataBadge|DemoTag/);
});

/* --------------------------------------------------------------------------- each "today" against the backend */
test("BE-18: the Super Admin may list and verify content releases (T14), but no trust anchor exists, so an intact release cannot verify as VALID", () => {
  const catalog = backend("app/routers/catalog.py");
  const security = backend("app/security.py");
  // The catalogue read itself is unchanged and still excludes the Super Admin's permission...
  assert.match(catalog, /^CATALOG_READ = \(\*DOSSIER_READ, \*CONTENT_READERS\)$/m);
  const tuple = (name) => security.match(new RegExp(`^${name} = \\(([^)]*)\\)`, "m"))[1];
  assert.ok(!`${tuple("DOSSIER_READ")} ${tuple("CONTENT_READERS")}`.includes("manage_organisations"), "the Super Admin's permission is not a catalogue reader");
  // ...and only the two release routes add it, for a named HUMAN platform principal (security owner decision D2).
  assert.match(catalog, /^RELEASE_READ = \(\*CATALOG_READ, "manage_organisations"\)$/m);
  assert.match(catalog, /^_SUPER_ADMIN_READER = authorize\("manage_organisations", human=True, platform=True\)/m);
  assert.match(catalog, /@router\.get\("\/releases"\)\ndef releases\(ctx: Ctx = Depends\(RELEASE_READER\)\)/);
  assert.match(catalog, /@router\.get\("\/releases\/\{release_id\}\/verify"\)\ndef verify_release\([^)]*Depends\(RELEASE_READER\)\)/);
  assert.equal(catalog.match(/Depends\(RELEASE_READER\)/g).length, 2, "no other catalogue route");
  // "Today" says what is recorded: a result new for the caller, not every repeat.
  assert.match(catalog, /A result is recorded \(content\.verify; ZA-SEC-001 §18\) when it is new for the\s+caller: the first verification and every change of result\. An identical repeat is a plain read and writes nothing\./);
  // The remaining dependency: no trust anchor.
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

test("BE-10: audit records carry the request's ID and no other request context; renames and appointments take no reason", () => {
  const platformCore = backend("app/platform.py");
  const auditFn = platformCore.slice(platformCore.indexOf("def audit("), platformCore.indexOf("\ndef ", platformCore.indexOf("def audit(") + 1));
  assert.match(backend("app/models.py"), /correlation_id: Mapped\[str \| None\]/, "the field exists");
  // Since 28 December 2026 (IAM-REQ-037): it used to stay empty.
  assert.match(auditFn, /correlation_id=logs\.request_id\(\)/, "audit() fills it with the request's own ID");
  assert.doesNotMatch(auditFn, /user_agent|client_ip|headers/, "and records no other request context");
  const routes = backend("app/routers/platform.py");
  const model = (name) => routes.slice(routes.indexOf(`class ${name}(`), routes.indexOf("\n\n", routes.indexOf(`class ${name}(`)));
  assert.doesNotMatch(model("OrganisationEdit"), /reason/);
  assert.doesNotMatch(model("AdminSpec"), /reason/);
  assert.match(model("StatusIn"), /reason: str = Field\(min_length=3/, "status changes do record a reason");
});
