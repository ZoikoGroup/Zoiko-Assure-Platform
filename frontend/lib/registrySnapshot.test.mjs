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
import { registryCurrency } from "./registryCurrency.ts";
import { RETRY_CONFLICT, RETRY_IN_PROGRESS, isRetryInProgress, retryRefusalText } from "./registryRetry.ts";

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
  // A read only when none has succeeded since the last change of unknown outcome, or a Refresh (lib/registryCurrency.ts
  // decides whether it has, and is run in the tests below).
  assert.match(snap, /if \(inFlight\.current\) return inFlight\.current;\s*if \(currency\.isCurrent\(\)\) return Promise\.resolve\(rowsRef\.current\);\s*return refresh\(\);/);
  // A change applied, or made uncertain, during a read is not lost when that read answers.
  assert.match(snap, /later\.reduce\(\(acc, row\) => upsertRegistry\(acc, row\)/);
  assert.match(snap, /const started = currency\.readStarted\(Date\.now\(\)\);/);
  assert.match(snap, /currency\.readSucceeded\(started\);/);
  assert.match(snap, /if \(id === seq\.current\) \{ currency\.readFailed\(started\); setError\(e\); \}/);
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

test("a create or appointment whose key is refused marks the snapshot out of date at once, making no request", () => {
  // invalidate() only marks the snapshot: the next screen's ensure() reads it again. It never reads by itself.
  const snap = read("components/RegistrySnapshot.tsx");
  const invalidate = snap.slice(snap.indexOf("const invalidate = useCallback("), snap.indexOf("const value = useMemo"));
  assert.match(invalidate, /if \(opts\?\.inProgress\) currency\.unsettle\(Date\.now\(\)\);\n\s+else currency\.invalidate\(\);/);
  assert.doesNotMatch(invalidate, /refresh|ensure|api/);

  // Appoint Organisation Admin: an unknown outcome or a key refusal marks the snapshot when it happens, so a screen
  // opened instead of closing the dialog (navigating away) reads it again; closing reads the record once, as before.
  const record = read("app/organisations/[id]/page.tsx");
  const appoint = record.slice(record.indexOf("function AppointAdmin("), record.indexOf("function AdminAccount("));
  assert.match(appoint, /const registry = useRegistrySnapshot\(\);/);
  assert.match(appoint, /\} catch \(err\) \{\n\s+if \(outcomeUnknown\(err\) \|\| retryRefusalText\(err\) !== null\) \{ unconfirmed\.current = true; registry\.invalidate\(\{ inProgress: isRetryInProgress\(err\) \}\); \}\n\s+throw err;/);
  assert.match(appoint, /if \(unconfirmed\.current\) onRefresh\(\);\n\s+onClose\(\);/);
  assert.doesNotMatch(appoint, /registry\.(?:refresh|ensure)\(|\.reload\(|useApi/, "the dialog reads nothing itself");
  assert.match(record, /onRefresh=\{\(\) => \{ org\.reload\(\); registry\.invalidate\(\); \}\}/, "closing reads the record once");

  // Create organisation: a key refusal marks the registry out of date at once and has it read on closing. An unknown
  // outcome still reads it at once and again on closing, as before.
  const admin = read("components/PlatformAdmin.tsx");
  assert.match(admin, /onUncertain=\{\(\) => void snapshot\.refresh\(\)\}\n\s+onStale=\{snapshot\.invalidate\} \/>\}/);
  const create = admin.slice(admin.indexOf("function CreateOrganisation("), admin.indexOf("export function AppointmentAcknowledgement("));
  assert.match(create, /if \(outcomeUnknown\(err\)\) \{ unconfirmed\.current = true; onUncertain\(\); \}[^\n]*\n\s+else if \(retryRefusalText\(err\) !== null\) \{ unconfirmed\.current = true; onStale\(\{ inProgress: isRetryInProgress\(err\) \}\); \}[^\n]*\n\s+throw err;/);
  assert.match(create, /if \(unconfirmed\.current\) onUncertain\(\);\n\s+onClose\(\);/);
  assert.match(create, /onCreated\(r\);/, "a success still puts the new organisation into the snapshot");

  // Both dialogs still show the key refusal as the refusal it is, never as "may have been created / appointed".
  for (const src of [create, appoint]) {
    assert.match(src, /\) : <Alert tone="critical" live="assertive">\{refusalText\(a\.error\)\}<\/Alert>\)\}/);
  }
  assert.match(admin, /export function refusalText\(e: unknown\): string \{\n\s+return retryRefusalText\(e\) \?\?/);
});

/* ------------------------------------ T4: a change still in progress never lets the snapshot pass as current */
const SETTLE = 90_000;
const RETRY_PY = read("../backend/app/engines/platform_retry.py");

test("when the snapshot is current: after a read that nothing has made uncertain since it started", () => {
  const c = registryCurrency(SETTLE);
  assert.equal(c.isCurrent(), false, "nothing read yet");
  let r = c.readStarted(1_000);
  assert.equal(c.readSucceeded(r), true);
  assert.equal(c.isCurrent(), true);
  c.invalidate();  // a change of unknown outcome
  assert.equal(c.isCurrent(), false);
  r = c.readStarted(2_000);
  c.invalidate();  // ... made while a read is under way: that read may not show it
  assert.equal(c.readSucceeded(r), false);
  assert.equal(c.readSucceeded(c.readStarted(3_000)), true, "the next read does");
  // A superseded read decides nothing; the latest one does.
  const first = c.readStarted(4_000);
  const second = c.readStarted(4_100);
  c.readFailed(first);
  assert.equal(c.isCurrent(), true, "an earlier, superseded read failing changes nothing");
  assert.equal(c.readSucceeded(second), true);
  c.readFailed(c.readStarted(5_000));
  assert.equal(c.isCurrent(), false, "a failed read leaves it to be read again");
});

test("T4: closing the dialog after 'still in progress', and every read for a while after, never marks it current", () => {
  // The server answers 409 idempotency_in_progress only after waiting IN_PROGRESS_WAIT_SECONDS for the earlier attempt,
  // which is still running and may land at any moment; nothing tells the browser when.
  assert.match(RETRY_PY, /^IN_PROGRESS_WAIT_SECONDS = 10\.0/m);
  assert.match(RETRY_PY, /after the wait it gets 409 idempotency_in_progress and changes nothing/);
  const c = registryCurrency(SETTLE);
  assert.equal(c.readSucceeded(c.readStarted(0)), true, "the registry was read and current");
  c.unsettle(10_000);  // the dialog is told "still in progress"
  assert.equal(c.isCurrent(), false);
  // Closing Create organisation reads the registry (onUncertain): that read is not taken as current ...
  assert.equal(c.readSucceeded(c.readStarted(12_000)), false, "the read made on closing");
  assert.equal(c.isCurrent(), false, "so the next screen that opens reads it again (ensure)");
  // ... nor is a screen's read, or a Refresh, made before the change can have landed: each shows the latest rows and
  // the next screen reads again, so the change appears once it has landed.
  assert.equal(c.readSucceeded(c.readStarted(60_000)), false);
  assert.equal(c.readSucceeded(c.readStarted(10_000 + SETTLE - 1)), false);
  // A read starting once that time has passed is current again: the snapshot is not read on every screen for ever.
  assert.equal(c.readSucceeded(c.readStarted(10_000 + SETTLE)), true);
  assert.equal(c.unsettledUntil(), 10_000 + SETTLE);

  // A read already under way when the report comes cannot show the change either.
  const d = registryCurrency(SETTLE);
  const under = d.readStarted(10_000 + SETTLE * 3);
  d.unsettle(10_000);
  assert.equal(d.readSucceeded(under), false, "a read under way when told, even one starting after the window");
  // A later report extends the time; a plain invalidate (the record dialog closing) never shortens it.
  const e = registryCurrency(SETTLE);
  e.unsettle(0);
  e.unsettle(50_000);
  e.invalidate();
  e.unsettle(20_000);
  assert.equal(e.unsettledUntil(), 50_000 + SETTLE);
  assert.equal(e.readSucceeded(e.readStarted(SETTLE)), false);
  assert.equal(e.readSucceeded(e.readStarted(50_000 + SETTLE)), true);
});

test("T4: only 'still in progress' holds the snapshot back; every dialog that can be told so says so, and retries nothing", () => {
  const err = (status, error) => ({ status, detail: { error } });
  assert.equal(isRetryInProgress(err(409, RETRY_IN_PROGRESS)), true);
  for (const other of [err(409, RETRY_CONFLICT), err(409, "APPOINTMENT_DECIDED"), err(503, RETRY_IN_PROGRESS), err(400, RETRY_IN_PROGRESS),
    { status: 409, detail: RETRY_IN_PROGRESS }, { status: 409 }, null, undefined, new TypeError("Failed to fetch")]) {
    assert.equal(isRetryInProgress(other), false, JSON.stringify(other));
  }
  assert.notEqual(retryRefusalText(err(409, RETRY_IN_PROGRESS)), null, "and it is still shown as the refusal it is");

  // The provider: told "in progress", it holds every read back for WRITE_TIMEOUT_MS (as long as this app waits for any
  // write); invalidate() otherwise, as before. Neither makes a request.
  const snap = read("components/RegistrySnapshot.tsx");
  assert.match(snap, /^const SETTLE_MS = WRITE_TIMEOUT_MS;$/m);
  assert.match(snap, /const \[currency\] = useState\(\(\) => registryCurrency\(SETTLE_MS\)\);/);
  assert.match(read("lib/api.ts"), /^export const WRITE_TIMEOUT_MS = 90_000;$/m);
  assert.equal(SETTLE, 90_000);
  assert.match(snap, /invalidate: \(opts\?: \{ inProgress\?: boolean \}\) => void;/);
  // The rules make no request and read no clock of their own.
  const rules = read("lib/registryCurrency.ts");
  assert.doesNotMatch(rules, /^import /m);
  assert.doesNotMatch(rules, /\bfetch\s*\(|\bapi\s*[<(]|Date\.now|setTimeout|setInterval/);

  // Every dialog that can be told "in progress": rename and status (the shared hook), appoint and create.
  const record = read("app/organisations/[id]/page.tsx");
  assert.match(record, /if \(retryRefusalText\(err\) !== null\) \{ registry\.invalidate\(\{ inProgress: isRetryInProgress\(err\) \}\); setProblem\(\{ kind: "refused", error: err \}\); return; \}/);
  assert.match(record, /unconfirmed\.current = true; registry\.invalidate\(\{ inProgress: isRetryInProgress\(err\) \}\); \}\n\s+throw err;/);
  const admin = read("components/PlatformAdmin.tsx");
  assert.match(admin, /unconfirmed\.current = true; onStale\(\{ inProgress: isRetryInProgress\(err\) \}\); \}/);
  assert.match(admin, /onStale=\{snapshot\.invalidate\} \/>\}/);
  // Closing reads at most once, as before (Create: the registry; Appoint: the record), and sends nothing again: no
  // automatic retry of a write anywhere in these dialogs.
  const create = admin.slice(admin.indexOf("function CreateOrganisation("), admin.indexOf("export function AppointmentAcknowledgement("));
  const appoint = record.slice(record.indexOf("function AppointAdmin("), record.indexOf("function AdminAccount("));
  for (const [name, src] of [["create", create], ["appoint", appoint]]) {
    const close = src.slice(src.indexOf("const close = () => {"), src.indexOf("const submit = "));
    assert.doesNotMatch(close, /api\(|method:|submit\(|a\.run\(/, `${name}: closing sends no write`);
    assert.equal((src.match(/method: "POST"/g) ?? []).length, 1, `${name}: one write, sent only by Submit`);
  }
});
