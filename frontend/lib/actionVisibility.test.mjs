// T7: Super Admin Action Queue and pending-review visibility. No test framework is installed in this frontend, so this
// uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/actionVisibility.test.mjs
// The rules are run as the app runs them: lib/registryFigures.ts (organisationCondition, the counts by status) and
// lib/platformAdmin.ts (the appointment requests still awaiting a decision). lib/registryFigures.ts imports
// lib/platformAdmin.ts extensionless, as Next's bundler resolves it; an in-thread resolve hook adds the ".ts" for Node,
// so the real modules are tested, not copies. The backend's router is read (never changed) to pin what the API serves,
// and the .tsx screens, which Node cannot run, are read to pin that they use these rules and nothing of their own.
// Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const { incomplete, needsAdmin, organisationCondition, registryFigures, statusBreakdown } = await import("./registryFigures.ts");
const { ORG_STATUSES, appointmentState, nextAppointmentExpiry, pendingAppointments, readRegistryFilters, registryRow } = await import("./platformAdmin.ts");

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PLATFORM_PY = read("../backend/app/routers/platform.py");
const QUEUE = read("components/platformQueue.tsx");
const ACTION_QUEUE = read("components/PlatformActionQueue.tsx");
const COMMAND = read("components/PlatformCommandCenter.tsx");
const ADMIN = read("components/PlatformAdmin.tsx");
const USERS = read("components/PlatformUsers.tsx");
const RECORD = read("app/organisations/[id]/page.tsx");

/** The source of one top-level function, up to the next top-level declaration or doc comment. */
function fn(src, name) {
  const at = src.search(new RegExp(`\\n(?:export )?function ${name}[(<]`));
  assert.ok(at >= 0, `function ${name}`);
  const rest = src.slice(at + 1);
  const end = rest.slice(1).search(/\n(?:export )?(?:function |const |type |\/\*)/);
  return end < 0 ? rest : rest.slice(0, end + 1);
}
/** The body of one Python function in the router, up to the next top-level definition. */
const py = (name) => {
  const at = PLATFORM_PY.indexOf(`def ${name}(`);
  assert.ok(at >= 0, `def ${name}`);
  return PLATFORM_PY.slice(at, PLATFORM_PY.indexOf("\ndef ", at + 1));
};

const NOW = Date.parse("2026-12-15T12:00:00Z");
const HOUR = 3_600_000;
const iso = (ms) => new Date(ms).toISOString();
const request = (id, over = {}) => ({
  appointment_id: id, email: `${id}@example.test`, display_name: `Person ${id}`, status: "PENDING", requested_by: "sa-other",
  requested_at: iso(NOW - HOUR), expires_at: iso(NOW + 71 * HOUR), decided_by: null, decided_at: null, decision_reason: null, actor_id: null,
  ...over,
});
const admin = (id, status) => ({ actor_id: id, display_name: id, email: `${id}@example.test`, ...(status ? { status } : {}) });
const org = (id, over = {}) => ({
  tenant_id: id, legal_name: `Org ${id}`, status: "ACTIVE", contracting_region: "UK", isolation_tier: "STANDARD",
  created_at: "2026-01-01T00:00:00Z", entities: [], cells: [], admins: [admin(`admin-${id}`, "ACTIVE")], ...over,
});
const NONE = { toDecide: [], yours: [] };
const ids = (list) => list.map((r) => r.appointment_id);

/* ---------------------------------------------------------------------------------- what the backend serves */
test("the registry rows carry each organisation's pending appointment requests (SA-04); the record keeps its 20 most recent", () => {
  // SA-04 option A (T11 reads it): every registry row, the Action Queue's and every registry screen's source, and every
  // record carry `pending_appointments`, from one implementation, with the seven approved fields only.
  assert.match(py("_view"), /"pending_appointments": pending,/);
  assert.match(py("list_organisations"), /pending = _pending_appointments\(db, ids, now\)/);
  assert.match(py("list_organisations"), /out = \[_view\(t, by_tenant\.get\(t\.tenant_id, \[\]\), admins\[t\.tenant_id\], cells, pending\[t\.tenant_id\]\)/);
  assert.doesNotMatch(py("list_organisations"), /_detail\(/);
  assert.match(py("_detail"), /_pending_appointments\(db, \[t\.tenant_id\], now\)\[t\.tenant_id\]\)/);
  assert.match(PLATFORM_PY, /PENDING_APPOINTMENT_FIELDS = \("appointment_id", "display_name", "email", "status", "requested_by", "requested_at",\n\s+"expires_at"\)/);
  // Only PENDING requests whose window is still open when the server answers, soonest expiry first, then by ID; the
  // instants in UTC, ending "Z", as in every appointment view.
  const pending = py("_pending_appointments");
  assert.match(pending, /AdminAppointment\.status == APPOINTMENT_PENDING\)/);
  assert.match(pending, /\.scalars\(\) if ensure_utc\(a\.expires_at\) > now\]/);
  assert.match(pending, /sorted\(rows, key=lambda a: \(ensure_utc\(a\.expires_at\), a\.appointment_id\)\)/);
  assert.match(py("_appointment_view"), /return utc_instants\(\{/);
  // The record (GET /platform/organisations/{id}) still adds the 20 most recent, newest first, decided ones included.
  const detail = py("_detail");
  assert.match(detail, /view\["admin_appointments"\] = \[_appointment_view\(a, now\) for a in db\.execute\(/);
  assert.match(detail, /\.order_by\(AdminAppointment\.requested_at\.desc\(\)\)\.limit\(20\)/);
  assert.match(PLATFORM_PY, /@router\.get\("\/organisations\/\{tenant_id\}"\)\ndef get_organisation\([^\n]*\):\n\s+out = _detail\(ctx, /);
  // No endpoint of its own lists appointment requests: the registry list carries them, so the queue reads nothing more.
  const gets = [...PLATFORM_PY.matchAll(/@router\.get\("([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(gets.sort(), ["/organisations", "/organisations/{tenant_id}"]);
  // The server's own expiry rule, which appointmentState mirrors.
  const view = py("_appointment_view");
  assert.match(view, /expired = a\.status == APPOINTMENT_PENDING and ensure_utc\(a\.expires_at\) <= now/);
  assert.match(view, /"status": "EXPIRED" if expired else a\.status/);
  // The snapshot every registry screen shares drops what only a record carries (its recent requests, decided ones
  // included) and keeps the pending requests, which every registry row carries.
  const row = registryRow({ ...org("a"), pending_appointments: [request("ap-1")], admin_events: [], admin_appointments: [request("ap-1")] });
  assert.equal("admin_appointments" in row, false);
  assert.deepEqual(row.pending_appointments, [request("ap-1")]);
});

/* ------------------------------------------------------------------------- pending appointment visibility */
test("pending appointment visibility: a record's PENDING requests are shown, split by who can decide them", () => {
  const list = [request("ap-1"), request("ap-2", { requested_by: "sa-me" }), request("ap-3", { requested_by: "sa-third" })];
  const p = pendingAppointments(list, "sa-me", NOW);
  assert.deepEqual(ids(p.toDecide), ["ap-1", "ap-3"], "requested by another Super Admin: this one can decide them, in the record's order");
  assert.deepEqual(ids(p.yours), ["ap-2"], "requested by this Super Admin: another must decide it (SELF_APPROVAL_FORBIDDEN)");
  // The very objects the record holds, so the name, email, requested and decide-by dates shown are the server's.
  assert.equal(p.toDecide[0], list[0]);
  // A signed-in identity not yet known offers what the list offers then: every request as decidable by someone else.
  assert.deepEqual(ids(pendingAppointments(list, null, NOW).toDecide), ["ap-1", "ap-2", "ap-3"]);
  assert.deepEqual(ids(pendingAppointments(list, undefined, NOW).yours), []);
});

test("approved, rejected, expired and unknown requests are never pending", () => {
  const list = [
    request("approved", { status: "APPROVED", decided_by: "sa-x", decided_at: iso(NOW - HOUR) }),
    request("rejected", { status: "REJECTED", decided_by: "sa-x", decided_at: iso(NOW - HOUR) }),
    request("expired", { status: "EXPIRED", expires_at: iso(NOW - HOUR) }),
    request("window-closed", { expires_at: iso(NOW - 1) }),
    request("closes-now", { expires_at: iso(NOW) }),
    request("lowercase", { status: "pending" }),
    request("blank", { status: "  " }),
    request("missing", { status: undefined }),
    request("number", { status: 7 }),
    request("open"),
  ];
  const p = pendingAppointments(list, "sa-me", NOW);
  assert.deepEqual(ids(p.toDecide), ["open"]);
  assert.deepEqual(p.yours, []);
  // Each state as the record shows it at NOW: the server's status, with its own expiry rule applied to a PENDING one.
  const state = (r) => appointmentState(r, NOW);
  assert.deepEqual(list.map(state), ["APPROVED", "REJECTED", "EXPIRED", "EXPIRED", "EXPIRED", "pending", null, null, null, "PENDING"]);
  // An expiry that cannot be read is no reason to call a request expired: the server's PENDING stands.
  for (const expires_at of [undefined, null, "", "not a date", 42]) {
    assert.equal(appointmentState(request("x", { expires_at }), NOW), "PENDING", String(expires_at));
  }
  // A decided request whose window has passed keeps its decision; only a PENDING one becomes EXPIRED.
  assert.equal(appointmentState(request("x", { status: "APPROVED", expires_at: iso(NOW - HOUR) }), NOW), "APPROVED");
});

test("no fabricated appointment entries when the data is unavailable", () => {
  for (const list of [undefined, null, [], {}, "PENDING", 3, [null, 7, "x", {}, { status: "PENDING" }, { appointment_id: "", status: "PENDING" }]]) {
    assert.deepEqual(pendingAppointments(list, "sa-me", NOW), NONE, JSON.stringify(list) ?? String(list));
    assert.equal(nextAppointmentExpiry(list, NOW), null, JSON.stringify(list) ?? String(list));
  }
  // A registry row has no record's list of recent requests, so none can be derived from it that way.
  const row = registryRow({ ...org("a"), admin_events: [], admin_appointments: [request("ap-1")] });
  assert.deepEqual(pendingAppointments(row.admin_appointments, "sa-me", NOW), NONE);
  // The queue and the Command Center never read a record's list: their appointment items come only from the registry
  // rows' pending_appointments (T11, lib/platformAdmin.ts registryAppointments; lib/crossOrgAppointments.test.mjs).
  for (const [name, src] of [["platformQueue.tsx", QUEUE], ["PlatformCommandCenter.tsx", COMMAND], ["PlatformActionQueue.tsx", ACTION_QUEUE]]) {
    assert.doesNotMatch(src, /admin_appointments|pendingAppointments\(|AdminAppointment\b/, name);
  }
  // The organisation rules are still the three registry conditions; an appointment request is a rule of its own.
  const conditions = new Set();
  for (const status of [...ORG_STATUSES, "ARCHIVED", undefined]) {
    for (const admins of [[], [admin("x", "ACTIVE")], [admin("x", "DEACTIVATED")], undefined]) conditions.add(organisationCondition(org("a", { status, admins })));
  }
  assert.deepEqual([...conditions].sort(), ["no-active-admin", "pending-review", "suspended", null].sort());
  // Where the registry rows do not carry them (a server from before SA-04), the gap is still said, not hidden: the Action
  // Queue names it among the areas it does not monitor, as before; where every row carries them, it is monitored.
  const area = fn(ACTION_QUEUE, "appointmentArea");
  assert.match(area, /if \(monitoring === "all"\) return null;/);
  assert.match(area, /title: "Organisation Admin appointment requests", icon: Hourglass, text: monitoring === "none"\n\s+\? "Requests awaiting a second Super Admin's decision are shown on each organisation's own record\. The registry list this queue reads \(GET \/api\/platform\/organisations\) does not include them on this deployment, so they add no items here\."/);
});

test("each appointment request is counted once, however often the record repeats it", () => {
  const p = pendingAppointments([request("ap-1"), request("ap-1"), request("ap-2", { requested_by: "sa-me" }), request("ap-2", { requested_by: "sa-me" })], "sa-me", NOW);
  assert.deepEqual(ids(p.toDecide), ["ap-1"]);
  assert.deepEqual(ids(p.yours), ["ap-2"]);
  // The first listing decides: a repeat cannot bring back a request the record first shows as decided.
  assert.deepEqual(pendingAppointments([request("ap-1", { status: "REJECTED" }), request("ap-1")], "sa-me", NOW), NONE);
});

test("a request's window closing is noticed: the record re-reads its clock at the next expiry", () => {
  const list = [request("late", { expires_at: iso(NOW + 5 * HOUR) }), request("soon", { expires_at: iso(NOW + HOUR) }),
    request("done", { status: "APPROVED", expires_at: iso(NOW + 30 * 60_000) }), request("gone", { expires_at: iso(NOW - HOUR) })];
  assert.equal(nextAppointmentExpiry(list, NOW), NOW + HOUR, "the earliest window still open; decided and closed ones are ignored");
  assert.deepEqual(ids(pendingAppointments(list, "sa-me", NOW + HOUR).toDecide), ["late"], "at that moment the request is no longer pending");
  assert.equal(nextAppointmentExpiry(list, NOW + HOUR), NOW + 5 * HOUR);
  assert.equal(nextAppointmentExpiry(list, NOW + 5 * HOUR), null);
  // The record's clock: when the page opens, and again just after the next window closes. It makes no request.
  const clock = fn(RECORD, "useAppointmentClock");
  assert.match(clock, /const next = nextAppointmentExpiry\(requests, now\);/);
  assert.match(clock, /setTimeout\(\(\) => setNow\(Date\.now\(\)\), /);
  assert.match(clock, /return \(\) => clearTimeout\(timer\);/);
  assert.doesNotMatch(clock, /\bapi\s*[<(]|reload\(|fetch\(/);
});

/* --------------------------------------------------------------------------- Pending Review and Rejected counts */
test("Pending Review and Rejected counts: each organisation under its own status, exactly once", () => {
  const rows = [
    org("p1", { status: "PENDING_REVIEW" }), org("p2", { status: "PENDING_REVIEW", admins: [] }),
    org("r1", { status: "REJECTED" }),
    org("a1"), org("a2"), org("a3", { admins: [] }),
    org("s1", { status: "SUSPENDED" }),
    // Not statuses the API defines: never counted as pending review, rejected or anything else named.
    org("x1", { status: "ARCHIVED" }), org("x2", { status: "pending_review" }), org("x3", { status: "Rejected" }),
    org("x4", { status: "" }), org("x5", { status: undefined }), org("x6", { status: null }), org("x7", { status: 1 }),
  ];
  const f = registryFigures(rows);
  assert.deepEqual(f.byStatus, { active: 3, pendingReview: 2, suspended: 1, rejected: 1, other: 7 });
  assert.equal(Object.values(f.byStatus).reduce((a, b) => a + b, 0), f.organisations, "every organisation in exactly one status");
  assert.equal(f.activeWithoutAdmin, 1, "a registration awaiting review is not an active organisation without an admin");
  assert.equal(incomplete(f), false, "an unknown status is counted as other, not as unreadable");
  // The same counts however the rows are ordered.
  assert.deepEqual(registryFigures([...rows].reverse()).byStatus, f.byStatus);
});

test("no duplicate counting: a row repeating an organisation is counted once, and said", () => {
  const f = registryFigures([
    org("a", { status: "PENDING_REVIEW" }), org("a", { status: "PENDING_REVIEW" }), org(" a ", { status: "REJECTED" }),
    org("b", { status: "REJECTED", entities: [{ entity_id: "e1", home_cell_id: "c1" }] }), org("b", { status: "REJECTED", entities: [{ entity_id: "e1", home_cell_id: "c1" }] }),
  ]);
  assert.equal(f.organisations, 2);
  assert.deepEqual(f.byStatus, { active: 0, pendingReview: 1, suspended: 0, rejected: 1, other: 0 }, "the first row decides");
  assert.equal(f.legalEntities, 1);
  assert.equal(f.skipped.repeated, 3);
  assert.equal(incomplete(f), true, "the figures say rows were left out");
  // The queue lists an organisation once too, and the Command Center names repeated rows among those left out.
  assert.match(fn(QUEUE, "organisationItems"), /if \(seen\.has\(o\.tenant_id\)\) continue;\n\s+seen\.add\(o\.tenant_id\);/);
  assert.match(COMMAND, /f\.skipped\.repeated && `\$\{count\(f\.skipped\.repeated, "row"\)\} repeating an organisation already counted`/);
});

test("the queue's conditions and the figures agree, organisation by organisation", () => {
  const rows = [];
  for (const status of [...ORG_STATUSES, "ARCHIVED", undefined]) {
    for (const admins of [[], [admin("x", "ACTIVE")], [admin("x", "DEACTIVATED")], [admin("x", "DEACTIVATED"), admin("y")], "unreadable"]) {
      rows.push(org(`o${rows.length}`, { status, admins }));
    }
  }
  const f = registryFigures(rows);
  const by = (c) => rows.filter((o) => organisationCondition(o) === c).length;
  assert.equal(by("pending-review"), f.byStatus.pendingReview);
  assert.equal(by("no-active-admin"), f.activeWithoutAdmin);
  assert.equal(by("suspended"), f.byStatus.suspended);
  assert.equal(rows.filter((o) => o.status === "REJECTED").every((o) => organisationCondition(o) === null), true, "a rejected registration is final: never queued");
});

/* ------------------------------------------------------------------------------- Action required indicators */
test("Action required, no active Organisation Admin: none appointed, or every one deactivated", () => {
  assert.equal(organisationCondition(org("a", { admins: [] })), "no-active-admin");
  assert.equal(organisationCondition(org("a", { admins: [admin("x", "DEACTIVATED")] })), "no-active-admin");
  assert.equal(organisationCondition(org("a", { admins: [admin("x", "DEACTIVATED"), admin("y", "DEACTIVATED")] })), "no-active-admin",
    "deactivated accounts are not active administrators");
  assert.equal(organisationCondition(org("a", { admins: [admin("x", "DEACTIVATED"), admin("y", "ACTIVE")] })), null);
  assert.equal(organisationCondition(org("a", { admins: [admin("x")] })), null, "an account status not given counts as active: the server judges");
  assert.equal(organisationCondition(org("a", { admins: "?" })), null, "a list that cannot be read is not 'none'");
  assert.equal(organisationCondition(org("a", { status: "SUSPENDED", admins: [] })), "suspended", "Review, not a missing admin");
  // The queue item's facts say the listed admins are inactive, never a bare count that reads as active administrators.
  assert.match(fn(QUEUE, "organisationItems"), /: o\.admins\.length \? `\$\{count\(o\.admins\.length, "appointed", "appointed"\)\}, none active` : "None appointed";/);
});

test("Action required, pending review: flagged as its own condition, never as a missing Organisation Admin", () => {
  for (const admins of [[admin("x", "ACTIVE")], [], [admin("x", "DEACTIVATED")], [admin("x")]]) {
    const o = org("a", { status: "PENDING_REVIEW", admins });
    assert.equal(organisationCondition(o), "pending-review", JSON.stringify(admins));
    assert.equal(needsAdmin(o), false, "the two conditions exclude one another");
  }
  // In the queue: its own item, rule and reason, still Action required.
  const items = fn(QUEUE, "organisationItems");
  assert.match(items, /if \(condition === "pending-review"\) \{\n\s+out\.push\(\{\n\s+key: `review:\$\{o\.tenant_id\}`, reason: condition, classification: "ACTION_REQUIRED"/);
  assert.match(items, /\} else if \(condition === "no-active-admin"\) \{[^\n]*\n\s+out\.push\(\{\n\s+key: `no-admin:\$\{o\.tenant_id\}`, reason: condition, classification: "ACTION_REQUIRED"/);
  assert.match(items, /key: `suspended:\$\{o\.tenant_id\}`, reason: condition, classification: "REVIEW"/);
  assert.match(fn(QUEUE, "sessionItems"), /reason: "other-session", classification: "REVIEW"/);
});

test("the marks beside an organisation's admins are asked for by rule: a registration awaiting review is never one", () => {
  // The one helper, filtering the queue's own items by reason.
  assert.match(fn(ADMIN, "queuedByOrganisation"), /for \(const item of organisationItems\(orgs\)\) if \(item\.reason === reason && item\.organisation\) out\.set\(item\.organisation\.id, item\);/);
  assert.match(ADMIN, /const flagged = useMemo\(\(\) => queuedByOrganisation\(shown, "no-active-admin"\), \[shown\]\);/);
  assert.match(USERS, /const flagged = useMemo\(\(\) => queuedByOrganisation\(orgs, "no-active-admin"\), \[orgs\]\);/);
  assert.match(RECORD, /queuedByOrganisation\(\[o\], "no-active-admin"\)\.get\(o\.tenant_id\)/);
  // The helper that took every Action required item (so a pending review read as "none active") is gone everywhere.
  for (const [name, src] of [["PlatformAdmin.tsx", ADMIN], ["PlatformUsers.tsx", USERS], ["record", RECORD]]) {
    assert.doesNotMatch(src, /actionRequiredByOrganisation/, name);
  }
  // Tenants & Entities explains a Pending review status apart from the Action required mark.
  assert.match(ADMIN, /\{awaitingReview > 0 && <> <span className="font-semibold text-fg">Pending review<\/span> is a self-registration awaiting your Approve or/);
});

/* ---------------------------------------------------------------- the counts on the Command Center and the queue */
test("the status breakdown says each status once, and another status only when there is one", () => {
  const zero = { active: 0, pendingReview: 0, suspended: 0, rejected: 0, other: 0 };
  assert.equal(statusBreakdown(zero), "0 active · 0 pending review · 0 suspended · 0 rejected");
  assert.equal(statusBreakdown({ ...zero, active: 3, pendingReview: 2, rejected: 1, other: 4 }),
    "3 active · 2 pending review · 0 suspended · 1 rejected · 4 with another status");
  // The Command Center's Organisations figure, and Tenants & Entities' cards, take the same counts.
  assert.match(fn(COMMAND, "organisationsKpi"), /hint: q\.loading \? "Refreshing…" : statusBreakdown\(f\.byStatus\)/);
  assert.doesNotMatch(COMMAND, /the two the API defines/);
  assert.match(ADMIN, /<KpiCard label="Pending review" [^\n]*\n\s+value=\{rows \? figures\.byStatus\.pendingReview : "—"\}/);
  assert.match(ADMIN, /<KpiCard label="Rejected" [^\n]*value=\{rows \? figures\.byStatus\.rejected : "—"\}/);
});

test("Action required is broken down by rule on the queue and the Command Center, and both say everything they check", () => {
  assert.match(ACTION_QUEUE, /\$\{reasonCount\(items, "pending-review"\)\} awaiting registration review · \$\{reasonCount\(items, "no-active-admin"\)\} active without an active Organisation Admin/);
  assert.match(ACTION_QUEUE, /count\(reasonCount\(items, "suspended"\), "suspended organisation"\)/);
  assert.match(ACTION_QUEUE, /count\(reasonCount\(items, "other-session"\), "other session"\)/);
  assert.doesNotMatch(ACTION_QUEUE, /hint=\{q\.orgs \? "Active organisations without an active Organisation Admin"/, "the hint that left out pending reviews");
  assert.match(fn(COMMAND, "queueKpi"), /\$\{reasonCount\(q\.items, "pending-review"\)\} awaiting registration review, `\n\s+\+ `\$\{reasonCount\(q\.items, "no-active-admin"\)\} without an active Organisation Admin, `\n\s+\+ `\$\{appointmentCount\(q, q\.items\)\}, `\n\s+\+ `\$\{count\(reasonCount\(q\.items, "key-recovery"\), "key-recovery request"\)\}`/);
  // T8: key-recovery requests are Action required too, and counted as their own rule on the queue page.
  assert.match(ACTION_QUEUE, /q\.recovery \? count\(reasonCount\(items, "key-recovery"\), "key-recovery request"\) : "recovery requests not loaded"/);
  // T11: so are other Super Admins' appointment requests, on both screens, by the same words.
  assert.match(ACTION_QUEUE, /active without an active Organisation Admin · \$\{appointmentCount\(q, items\)\}`/);
  // What a refresh checked, in one place, every rule included; appointment requests only where every registry row
  // carried them (never claimed as checked where the server does not send them).
  const checks = fn(QUEUE, "queueChecks");
  assert.match(checks, /const appointments = !!q\.appointments && appointmentMonitoring\(q\.appointments\) === "all";/);
  assert.match(checks, /return "organisation registrations awaiting review, active organisations without an active Organisation Admin, "\n\s+\+ \(appointments \? "Organisation Admin appointment requests awaiting your decision, " : ""\)\n\s+\+ "suspended organisations, other sessions on your account and security-key recovery requests awaiting your decision";/);
  for (const [name, src] of [["PlatformActionQueue.tsx", ACTION_QUEUE], ["PlatformCommandCenter.tsx", COMMAND]]) {
    assert.match(src, /title="Nothing needs attention" description=\{`Checked on the last refresh: \$\{queueChecks\(q\)\}\.`\}/, name);
    assert.doesNotMatch(src, /Checked on the last refresh: active organisations without/, name);
  }
  // Registry at a glance: pending review, a missing admin and rejections, each its own figure.
  const glance = fn(COMMAND, "RegistryAtAGlance");
  assert.match(glance, /<Figure label="Registrations awaiting review" value=\{f\.byStatus\.pendingReview\}/);
  assert.match(glance, /<Figure label="Active organisations without an active Organisation Admin" value=\{f\.activeWithoutAdmin\}/);
  assert.match(glance, /<Figure label="Rejected registrations" value=\{f\.byStatus\.rejected\}/);
  // Their links open Tenants & Entities filtered to that status, a filter the page reads.
  for (const status of ["PENDING_REVIEW", "REJECTED"]) {
    assert.match(glance, new RegExp(`<FigureLink href="/organisations\\?status=${status}" `));
    assert.equal(readRegistryFilters(new URLSearchParams(`status=${status}`)).status, status);
  }
});

test("loading and empty data: nothing is counted before the registry is read, and an empty one is zero, not missing", () => {
  const f = registryFigures([]);
  assert.deepEqual(f.byStatus, { active: 0, pendingReview: 0, suspended: 0, rejected: 0, other: 0 });
  assert.equal(f.organisations, 0);
  assert.equal(incomplete(f), false);
  assert.deepEqual(pendingAppointments([], "sa-me", NOW), NONE);
  // The queue's figures before (or without) a registry read: no number, the source named as not loaded.
  assert.match(ACTION_QUEUE, /const actionHint = \[q\.orgs\n\s+\? `/);
  assert.match(ACTION_QUEUE, /: "Registry not loaded",\n/);
  assert.match(ACTION_QUEUE, /: "recovery requests not loaded"\]\.join\(" · "\);/);
  assert.match(ACTION_QUEUE, /q\.orgs \? count\(reasonCount\(items, "suspended"\), "suspended organisation"\) : "registry not loaded"/);
  assert.match(ACTION_QUEUE, /q\.sessions \? count\(reasonCount\(items, "other-session"\), "other session"\) : "your sessions not loaded"/);
  // Action required has two sources since T8 (the registry and the recovery requests): a number once either has loaded,
  // with the hint naming any that has not; a dash while neither has.
  assert.match(ACTION_QUEUE, /<KpiCard label="Action required" [^\n]*loading=\{firstLoad\}\n\s+value=\{q\.orgs \|\| q\.recovery \? action : "—"\} hint=\{actionHint\} \/>/);
  // Tenants & Entities: a dash, not a zero, until the registry is read.
  for (const card of ["Pending review", "Rejected"]) assert.match(ADMIN, new RegExp(`<KpiCard label="${card}" [^\\n]*loading=\\{firstLoad\\}`), card);
  // Registry at a glance: loading, unavailable and empty are each said.
  const glance = fn(COMMAND, "RegistryAtAGlance");
  assert.match(glance, /const f = useMemo\(\(\) => \(q\.orgs \? registryFigures\(q\.orgs\) : null\), \[q\.orgs\]\);/);
  assert.match(glance, /\{!f \? \(\n\s+q\.loading \? \(\n\s+<div role="status" aria-label="Loading the registry figures"/);
  assert.match(glance, /title="Registry figures unavailable"/);
  assert.match(glance, /\) : f\.organisations === 0 \? \(\n\s+<EmptyState compact icon=\{Building2\} title="No organisations registered"/);
  assert.match(glance, /hint=\{f\.byStatus\.pendingReview \? [^\n]* : "None awaiting review"\}/);
  assert.match(glance, /hint=\{f\.byStatus\.rejected \? [^\n]* : "None rejected"\}/);
});

/* ------------------------------------------------------------------------ the organisation's own record */
test("the record shows its pending requests from its own data only, and offers no decision on an expired one", () => {
  // A REJECTED organisation's own requests are not pending (pre-push audit M4; lib/crossOrgAppointments.test.mjs M4).
  assert.match(RECORD, /const pendingRequests = useMemo\(\(\) => pendingAppointments\(rejected \? null : o\?\.admin_appointments, me\?\.actor_id, requestsNow\),/);
  assert.match(RECORD, /\{pendingRequests\.toDecide\.length \+ pendingRequests\.yours\.length > 0 && <PendingAppointments pending=\{pendingRequests\} \/>\}/);
  // The summary decides nothing and requests nothing: it points to the existing list and its dialog.
  const summary = fn(RECORD, "PendingAppointments");
  assert.doesNotMatch(summary, /\bapi\s*[<(]|onClick|<Button|onDecide/);
  assert.match(summary, /<a href="#appointments" /);
  assert.match(summary, /tone=\{n \? "warning" : "info"\}/, "Action required of this Super Admin only when they can decide one");
  // The list: the state judged now, its badge, and a decision offered only while it is pending.
  const list = fn(RECORD, "AppointmentRequests");
  assert.match(list, /<div id="appointments" /);
  assert.match(list, /const state = appointmentState\(r, now\);/);
  assert.match(list, /\{state && <StateBadge code=\{state\} size="sm" \/>\}/);
  assert.match(list, /\{state === "PENDING" && \(final \? \([\s\S]*?\) : mine \? \(/);
  assert.doesNotMatch(list, /r\.status === "PENDING"/, "the raw status is never what offers a decision");
  // Distinct from the review alert and the missing-admin mark: each has its own place on the record.
  assert.match(RECORD, /\{pending && \(\n\s+<Alert tone="warning" title="This organisation's registration is awaiting your review\.">/);
  assert.match(RECORD, /No active Organisation Admin/);
});
