// SA4 · FE-04: one shared read of the organisation registry for the Super Admin screens. No test framework is installed
// in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From
// frontend/:
//     node --test lib/registrySnapshot.test.mjs
// The pure helpers the snapshot relies on (lib/platformAdmin.ts filterRegistry, registryRow, upsertRegistry) are run
// and compared with the backend routes they mirror (backend/app/routers/platform.py, read here). The React provider
// (components/RegistrySnapshot.tsx) and the screens cannot run here, so their wiring is checked in their source; the
// browser check counts the actual reads. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { filterRegistry, registryRow, upsertRegistry } from "./platformAdmin.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PLATFORM_PY = read("../backend/app/routers/platform.py");

/** The frontend's own source files (.ts/.tsx), as paths relative to frontend/. */
function sources(dir = "") {
  const out = [];
  for (const name of readdirSync(path.join(FRONTEND, dir))) {
    if (["node_modules", ".next", ".git"].includes(name)) continue;
    const rel = path.posix.join(dir, name);
    if (statSync(path.join(FRONTEND, rel)).isDirectory()) out.push(...sources(rel));
    else if (/\.tsx?$/.test(name) && !name.endsWith(".d.ts")) out.push(rel);
  }
  return out;
}

const row = (id, name, status, created_at, extra = {}) => ({ tenant_id: id, legal_name: name, status, created_at, entities: [], admins: [], ...extra });
const ROWS = [
  row("t1", "Acme Holdings", "ACTIVE", "2026-01-01T00:00:00Z"),
  row("t2", "Northwind ACME Ltd", "SUSPENDED", "2026-02-01T00:00:00Z"),
  row("t3", "Globex", "ACTIVE", "2026-03-01T00:00:00Z"),
  row("t4", "100% Real_Name", "ACTIVE", "2026-04-01T00:00:00Z"),
];

/* --------------------------------------------------------------------------------------- the filters, as the API */
test("the API's registry filters are the ones filterRegistry applies (routers/platform.py list_organisations)", () => {
  const route = PLATFORM_PY.slice(PLATFORM_PY.indexOf('@router.get("/organisations")'), PLATFORM_PY.indexOf('@router.get("/organisations/{tenant_id}")'));
  assert.match(route, /query\.where\(Tenant\.status == status\)/, "status: equality");
  assert.match(route, /func\.lower\(Tenant\.legal_name\)\.contains\(q\.strip\(\)\.lower\(\), autoescape=True\)/,
    "q: a case-insensitive substring of the legal name, trimmed, with % and _ taken literally");
  assert.match(route, /order_by\(Tenant\.created_at\)/, "rows in creation order");
});

test("filterRegistry: status equality, trimmed case-insensitive name substring, wildcards literal, order kept", () => {
  assert.deepEqual(filterRegistry(ROWS, { q: "", status: "" }).map((o) => o.tenant_id), ["t1", "t2", "t3", "t4"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "acme", status: "" }).map((o) => o.tenant_id), ["t1", "t2"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "  ACME ", status: "" }).map((o) => o.tenant_id), ["t1", "t2"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "acme", status: "ACTIVE" }).map((o) => o.tenant_id), ["t1"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "", status: "SUSPENDED" }).map((o) => o.tenant_id), ["t2"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "100%", status: "" }).map((o) => o.tenant_id), ["t4"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "_", status: "" }).map((o) => o.tenant_id), ["t4"], "an underscore is a character, not a wildcard");
  assert.deepEqual(filterRegistry(ROWS, { q: "%", status: "" }).map((o) => o.tenant_id), ["t4"]);
  assert.deepEqual(filterRegistry(ROWS, { q: "zzz", status: "" }), []);
  assert.deepEqual(filterRegistry([], { q: "acme", status: "ACTIVE" }), []);
});

/* ----------------------------------------------------------------------------------- changes into the snapshot */
test("every registry change answers with the organisation's record (_detail), which the snapshot takes as it is", () => {
  for (const marker of ['@router.post("/organisations"', '@router.patch("/organisations/{tenant_id}")',
    '@router.post("/organisations/{tenant_id}/status")', '@router.post("/organisations/{tenant_id}/admins"']) {
    const at = PLATFORM_PY.indexOf(marker);
    assert.ok(at >= 0, `${marker} exists`);
    const end = PLATFORM_PY.indexOf("\n@router.", at + 1);
    const body = PLATFORM_PY.slice(at, end < 0 ? undefined : end);
    assert.match(body, /_detail\(ctx, /, `${marker} returns the organisation's record`);
  }
  // _detail is _view (the registry row) plus the administrative history.
  const detail = PLATFORM_PY.slice(PLATFORM_PY.indexOf("def _detail"), PLATFORM_PY.indexOf("\ndef ", PLATFORM_PY.indexOf("def _detail") + 1));
  assert.match(detail, /view = _view\(/);
  assert.match(detail, /admin_events/);
});

test("registryRow keeps the registry row and drops the history and any one-time password, without changing the record", () => {
  const record = { ...ROWS[0], admin_events: [{ action: "organisation.created" }], initial_admin_password: "Once-Only-1!" };
  const r = registryRow(record);
  assert.deepEqual(r, ROWS[0]);
  assert.equal("initial_admin_password" in r, false);
  assert.equal("admin_events" in r, false);
  assert.equal(record.initial_admin_password, "Once-Only-1!", "the caller's record is not modified");
});

test("registryRow also drops what an appointment answers (security review D1): requests, the link notice, the request", () => {
  const record = {
    ...ROWS[0], admin_events: [], admin_appointments: [{ appointment_id: "a-1", status: "PENDING" }],
    admin_enrolment: { email: "ada@acme.example", status: "LINK_SENT", expires_at: "2026-12-14T00:00:00Z" },
    appointment: { appointment_id: "a-1", status: "PENDING" },
  };
  const r = registryRow(record);
  assert.deepEqual(r, ROWS[0]);
  for (const k of ["admin_appointments", "admin_enrolment", "appointment"]) assert.equal(k in r, false, k);
});

test("upsertRegistry replaces an organisation in place, or inserts a new one in creation order, never mutating", () => {
  const frozen = Object.freeze([...ROWS]);
  const renamed = { ...ROWS[1], legal_name: "Northwind Group" };
  assert.deepEqual(upsertRegistry(frozen, renamed).map((o) => o.legal_name), ["Acme Holdings", "Northwind Group", "Globex", "100% Real_Name"]);
  const newest = row("t5", "Initech", "ACTIVE", "2026-05-01T00:00:00Z");
  assert.deepEqual(upsertRegistry(frozen, newest).map((o) => o.tenant_id), ["t1", "t2", "t3", "t4", "t5"]);
  const between = row("t6", "Umbrella", "ACTIVE", "2026-02-15T00:00:00Z");
  assert.deepEqual(upsertRegistry(frozen, between).map((o) => o.tenant_id), ["t1", "t2", "t6", "t3", "t4"]);
  assert.deepEqual(upsertRegistry([], newest), [newest]);
  assert.equal(frozen.length, 4);
});

/* ----------------------------------------------------------------------------------------------------- wiring */
test("the registry is read in one place only: the shared snapshot", () => {
  const listRead = /\b(?:api|useApi)\s*(?:<[^>]*>)?\s*\(\s*["'`]\/platform\/organisations["'`]\s*[,)]/;
  const reads = [];
  for (const f of sources()) {
    for (const m of read(f).matchAll(new RegExp(`${listRead.source}[^\\n]*`, "g"))) {
      if (!/method:\s*"POST"/.test(m[0])) reads.push(f);  // CreateOrganisation's POST to the same path is a change
    }
  }
  assert.deepEqual(reads, ["components/RegistrySnapshot.tsx"]);
});

test("the snapshot: one provider per signed-in account inside the Super Admin chrome, nothing kept in browser storage", () => {
  const shell = read("components/PlatformShell.tsx");
  assert.match(shell, /<main [^>]*key=\{me\?\.actor_id\}[^>]*>\s*<RegistrySnapshotProvider>\{children\}<\/RegistrySnapshotProvider>\s*<\/main>/);
  const snap = read("components/RegistrySnapshot.tsx");
  assert.doesNotMatch(snap, /localStorage|sessionStorage|indexedDB|document\.cookie/);
  // A read only when none has succeeded since the last change of unknown outcome, or a Refresh.
  assert.match(snap, /if \(inFlight\.current\) return inFlight\.current;\s*if \(current\.current\) return Promise\.resolve\(rowsRef\.current\);\s*return refresh\(\);/);
  // A change applied, or made uncertain, during a read is not lost when that read answers.
  assert.match(snap, /later\.reduce\(\(acc, row\) => upsertRegistry\(acc, row\)/);
  assert.match(snap, /current\.current = !invalidatedDuringRead\.current;/);
  // No password ever enters the snapshot.
  assert.match(snap, /const row = registryRow\(record\)/);
});

test("the five registry screens use the shared snapshot, and say when it was read", () => {
  for (const file of ["components/PlatformAdmin.tsx", "components/platformQueue.tsx", "components/PlatformTenantMetadata.tsx", "components/PlatformUsers.tsx"]) {
    const src = read(file);
    assert.match(src, /useRegistrySnapshot\(\)/, `${file} uses the snapshot`);
    assert.match(src, /const \{ ensure\b/, `${file} asks for it (read only if needed)`);
  }
  assert.match(read("components/PlatformCommandCenter.tsx"), /usePlatformQueue\(\)/, "the Command Center reads through the queue");
  assert.match(read("components/PlatformAdmin.tsx"), /<RegistryReadStamp snapshot=\{snapshot\} \/>/);
  assert.match(read("components/PlatformUsers.tsx"), /RegistryReadStamp/);
  assert.match(read("components/platformQueue.tsx"), /export function QueueReadTimes/);
});

test("changes keep the snapshot current: the server's record is applied; an unknown outcome reads again", () => {
  const admin = read("components/PlatformAdmin.tsx");
  assert.match(admin, /<CreateOrganisation [^\n]*onCreated=\{snapshot\.apply\} onUncertain=\{\(\) => void snapshot\.refresh\(\)\}/);
  const record = read("app/organisations/[id]/page.tsx");
  assert.match(record, /const saved = \(data: RegistryRecord\) => \{ org\.setData\(data\); registry\.apply\(data\); \};/);
  assert.match(record, /onRefresh=\{\(\) => \{ org\.reload\(\); registry\.invalidate\(\); \}\}/);
  assert.match(record, /catch \(again\) \{[^}]*registry\.invalidate\(\);/);
});
