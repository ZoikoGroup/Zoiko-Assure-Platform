// T11: Super Admin cross-organisation appointment visibility. No test framework is installed in this frontend, so this
// uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/crossOrgAppointments.test.mjs
// The rules are run as the app runs them: lib/platformAdmin.ts (registryAppointments and its helpers, the real module)
// and lib/registryFigures.ts, which imports lib/platformAdmin.ts extensionless as Next's bundler resolves it (an
// in-thread resolve hook adds the ".ts" for Node). The .tsx screens, which Node cannot run, are read to pin that they use
// these rules and nothing of their own, and the backend router is read (never changed) to pin the contract it serves
// (SA-04). Each numbered test is one of the twelve cases the T11 brief asks for. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const A = await import("./platformAdmin.ts");
const { organisationCondition, registryFigures } = await import("./registryFigures.ts");

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const QUEUE = read("components/platformQueue.tsx");
const ACTION_QUEUE = read("components/PlatformActionQueue.tsx");
const COMMAND = read("components/PlatformCommandCenter.tsx");
const ADMIN = read("components/PlatformAdmin.tsx");
const USERS = read("components/PlatformUsers.tsx");
const RECORD = read("app/organisations/[id]/page.tsx");
const SNAPSHOT = read("components/RegistrySnapshot.tsx");
const PLATFORM_PY = read("../backend/app/routers/platform.py");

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

const NOW = Date.parse("2026-12-17T12:00:00Z");
const HOUR = 3_600_000;
const z = (ms) => new Date(ms).toISOString();  // UTC ending "Z", as the server writes instants (utc_instants)
const ME = "sa-me";
/** A pending request with the seven fields the registry rows carry (PENDING_APPOINTMENT_FIELDS). */
const request = (id, over = {}) => ({
  appointment_id: id, display_name: `Person ${id}`, email: `${id}@example.test`, status: "PENDING", requested_by: "sa-other",
  requested_at: z(NOW - HOUR), expires_at: z(NOW + 71 * HOUR), ...over,
});
/** A registry row; `pending` undefined leaves the field out, as a server from before SA-04 does. */
const org = (id, pending, over = {}) => ({
  tenant_id: id, legal_name: `Org ${id}`, status: "ACTIVE", contracting_region: "UK", isolation_tier: "STANDARD",
  created_at: "2026-01-01T00:00:00Z", entities: [], cells: [],
  admins: [{ actor_id: `admin-${id}`, display_name: "Admin", email: `admin-${id}@example.test`, status: "ACTIVE" }],
  ...(pending === undefined ? {} : { pending_appointments: pending }), ...over,
});
const ids = (list) => list.map((a) => a.request.appointment_id);
const freeze = (v) => { if (v && typeof v === "object") { Object.values(v).forEach(freeze); Object.freeze(v); } return v; };

/* ------------------------------------------------------------------------------------ the contract it reads */
test("the registry rows carry the seven-field pending requests this reads; no further endpoint or read is used", () => {
  assert.match(PLATFORM_PY, /PENDING_APPOINTMENT_FIELDS = \("appointment_id", "display_name", "email", "status", "requested_by", "requested_at",\n\s+"expires_at"\)/);
  assert.match(py("_view"), /"pending_appointments": pending,/);
  assert.match(py("list_organisations"), /pending = _pending_appointments\(db, ids, now\)/);
  assert.match(py("_pending_appointments"), /\.scalars\(\) if ensure_utc\(a\.expires_at\) > now\]/);
  assert.match(py("_appointment_view"), /return utc_instants\(\{/);
  // The queue screens read the registry only through the shared snapshot (one read for every screen), never an
  // organisation's record, so no read is added for the requests; nor do the registry screens' marks read anything.
  for (const [name, src] of [["platformQueue.tsx", QUEUE], ["PlatformActionQueue.tsx", ACTION_QUEUE], ["PlatformCommandCenter.tsx", COMMAND],
    ["usePendingAppointmentsByOrganisation", fn(ADMIN, "usePendingAppointmentsByOrganisation")], ["PendingAppointmentsNote", fn(ADMIN, "PendingAppointmentsNote")]]) {
    assert.doesNotMatch(src, /\bapi\s*<[^>]*>\(\s*[`"']\/platform\/organisations|\bapi\(\s*[`"']\/platform\/organisations|useApi\(|fetch\(/, name);
  }
  assert.match(SNAPSHOT, /const body = await api<unknown>\("\/platform\/organisations"\);/);
  // The one other read: the staff directory, to name who asked, only when a request awaits your decision and the
  // recovery read (which reads the same directory when one of its own requests waits) gave no names.
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.ok(hook.includes("if (orgs && !recovery?.names && registryAppointments(orgs, actorId, Date.now()).toDecide.length) void readStaff(fresh);"));
  assert.equal((QUEUE.match(/api<unknown>\(STAFF_DIRECTORY, /g) ?? []).length, 1);
  assert.doesNotMatch(QUEUE, /setInterval/);
});

/* ------------------------------------------------------------------------------------------------ 1. actionable */
test("1. another Super Admin's pending request is Action required in the queue, naming organisation, appointee, requester and expiry", () => {
  const rows = [org("a", [request("ap-1"), request("ap-2", { requested_by: "sa-third" })]), org("b", [request("ap-3")])];
  const r = A.registryAppointments(rows, ME, NOW);
  assert.deepEqual(ids(r.toDecide), ["ap-1", "ap-2", "ap-3"]);
  assert.deepEqual(r.yours, []);
  const [first] = r.toDecide;
  assert.equal(first.org, rows[0], "the registry row itself, for its name and ID");
  assert.equal(first.request, rows[0].pending_appointments[0], "the very object the row holds");
  assert.deepEqual([first.name, first.email, first.requestedAt, first.expiresAt],
    ["Person ap-1", "ap-1@example.test", rows[0].pending_appointments[0].requested_at, NOW + 71 * HOUR]);
  // In the queue: one item per request yours to decide, Action required, under Tenant governance, from the registry read.
  const items = fn(QUEUE, "appointmentItems");
  assert.match(items, /return list\.map\(\(\{ org, request: r, name, email, requestedAt \}\) => \(\{\n\s+key: `appointment:\$\{r\.appointment_id\}`, reason: "appointment-request", classification: "ACTION_REQUIRED", category: "tenant",/);
  assert.match(items, /organisation: \{ id: org\.tenant_id, name: org\.legal_name \},/);
  for (const fact of ['["Appointee", ', '["Requested by", <span key="w" className="break-words">{requesterLabel(r.requested_by, names)}</span>]',
    '["Requested", ', '["Decide by", fmtDate(r.expires_at, true)]']) assert.ok(items.includes(fact), fact);
  // The address wraps whole, as "Requested by" does (break-words breaks it only when it is longer than its column).
  assert.ok(items.includes('["Appointee", <span key="a" className="break-words">{name || "Name not recorded"}{email && ` (${email})`}</span>]'));
  assert.match(items, /source: REGISTRY,/);
  assert.ok(fn(QUEUE, "queueItems").includes("...(orgs ? appointmentItems(registryAppointments(orgs, me, now).toDecide, recovery?.names ?? staff) : []),"));
  // Counted as its own rule on the Action Queue page.
  assert.match(ACTION_QUEUE, /active without an active Organisation Admin · \$\{appointmentCount\(q, items\)\}`/);
});

/* -------------------------------------------------------------------------------------- 2. own requests apart */
test("2. your own pending requests are listed apart, for information, told apart by account ID only", () => {
  const rows = [org("a", [request("ap-1", { requested_by: ME }), request("ap-2")]), org("b", [request("ap-3", { requested_by: ME })])];
  const r = A.registryAppointments(rows, ME, NOW);
  assert.deepEqual(ids(r.yours), ["ap-1", "ap-3"]);
  assert.deepEqual(ids(r.toDecide), ["ap-2"]);
  // Never guessed from a name or an address: only the stable account ID says whose request it is.
  const lookalike = A.registryAppointments([org("c", [request("ap-4", { display_name: ME, email: `${ME}@example.test` })])], ME, NOW);
  assert.deepEqual([ids(lookalike.toDecide), lookalike.yours], [["ap-4"], []]);
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.match(hook, /const \{ actorId \} = useActor\(\);/);
  assert.ok(hook.includes("const appointments = useMemo(() => (orgs ? registryAppointments(orgs, actorId, now) : null), [orgs, actorId, now]);"));
  // The Action Queue: its own panel after the queue, shown only while there is one, saying it was submitted and awaits
  // another Super Admin, with the organisation, the appointee and the expiry.
  assert.match(ACTION_QUEUE, /<QueuePanel items=\{items\} q=\{q\} firstLoad=\{firstLoad\} \/>\n\s+<YourAppointmentRequests yours=\{q\.appointments\?\.yours \?\? \[\]\} \/>/);
  const panel = fn(ACTION_QUEUE, "YourAppointmentRequests");
  assert.match(panel, /if \(yours\.length === 0\) return null;/);
  assert.match(panel, />Your appointment requests<\/h2>/);
  assert.match(panel, /Listed for information only: they are\n\s+not in the queue or its figures/);
  const one = fn(ACTION_QUEUE, "YourRequest");
  assert.match(one, /Submitted · awaiting another Super Admin&apos;s decision/);
  assert.match(one, /Appointment of \{a\.name \|\| "an appointee whose name was not recorded"\}/);
  assert.match(one, /Organisation: <span className="font-semibold text-fg">\{a\.org\.legal_name\}<\/span>/);
  assert.ok(one.includes('["Expires", fmtDate(a.request.expires_at, true)]'));
  // The Command Center says them apart, uncounted.
  const attention = fn(COMMAND, "NeedsAttention");
  assert.match(attention, /const yours = q\.appointments\?\.yours\.length \?\? 0;/);
  assert.match(attention, /\{yours > 0 && \(\n\s+<p [^>]*>\n\s+Not counted here: \{count\(yours, "Organisation Admin appointment request"\)\} you made/);
});

/* -------------------------------------------------------------------------- 3. never approvable from the queue */
test("3. your own requests can never be approved or rejected from the queue: no item, no decision, nothing written", () => {
  const queueItems = fn(QUEUE, "queueItems");
  assert.ok(queueItems.includes("registryAppointments(orgs, me, now).toDecide"));
  assert.doesNotMatch(queueItems, /\.yours/);
  // Without a known identity, whose request each one is cannot be told, so none is listed as yours to decide.
  const rows = [org("a", [request("ap-1", { requested_by: ME }), request("ap-2")])];
  for (const me of [null, undefined, ""]) {
    const r = A.registryAppointments(rows, me, NOW);
    assert.deepEqual([r.toDecide, r.yours], [[], []], String(me));
    assert.equal(r.nextExpiry, NOW + 71 * HOUR, "the clock still knows when they close");
  }
  // The list of your own requests decides nothing: no button, no handler, no request.
  const panel = fn(ACTION_QUEUE, "YourAppointmentRequests") + fn(ACTION_QUEUE, "YourRequest");
  assert.doesNotMatch(panel, /<Button|onClick|onDecide|\bapi\s*[<(]|fetch\(|"APPROVE"|"REJECT"/);
  // No queue screen writes anything: every decision is the record's existing dialog.
  for (const [name, src] of [["platformQueue.tsx", QUEUE], ["PlatformActionQueue.tsx", ACTION_QUEUE], ["PlatformCommandCenter.tsx", COMMAND]]) {
    assert.doesNotMatch(src, /method: "POST"|admin-appointments\//, name);
  }
  // The record offers no decision on your own request either (unchanged), and the server refuses one. (A rejected
  // organisation's requests are answered first, by the final branch: test M4.)
  assert.match(fn(RECORD, "AppointmentRequests"), /\{state === "PENDING" && \(final \? \([\s\S]*?\) : mine \? \(\n\s+<p className="w-full type-caption text-fg-secondary">You requested this: another Super Admin must decide it\.<\/p>/);
  assert.match(PLATFORM_PY, /"error": "SELF_APPROVAL_FORBIDDEN"/);
});

/* ------------------------------------------------------------------------------------------- 4. expiry excluded */
test("4. expired requests are excluded: gone from every list and count once the window closes, on the page's clock", () => {
  const list = [request("soon", { expires_at: z(NOW + HOUR) }), request("late", { expires_at: z(NOW + 5 * HOUR) }),
    request("closed", { expires_at: z(NOW - 1) }), request("closes-now", { expires_at: z(NOW) }),
    request("expired", { status: "EXPIRED", expires_at: z(NOW - HOUR) }), request("approved", { status: "APPROVED" }),
    request("rejected", { status: "REJECTED" })];
  const rows = [org("a", list)];
  const at = (now) => ids(A.registryAppointments(rows, ME, now).toDecide);
  assert.deepEqual(at(NOW), ["soon", "late"]);
  assert.equal(A.registryAppointments(rows, ME, NOW).unreadable, 0, "a decided or expired request is not unreadable");
  assert.equal(A.nextRegistryAppointmentExpiry(rows, NOW), NOW + HOUR);
  assert.deepEqual(at(NOW + HOUR), ["late"], "gone the moment its window closes (expires_at <= now), as the server judges");
  assert.equal(A.nextRegistryAppointmentExpiry(rows, NOW + HOUR), NOW + 5 * HOUR);
  assert.deepEqual(at(NOW + 5 * HOUR), []);
  assert.equal(A.nextRegistryAppointmentExpiry(rows, NOW + 5 * HOUR), null);
  const mine = [org("m", [request("mine", { requested_by: ME, expires_at: z(NOW + HOUR) })])];
  assert.deepEqual(ids(A.registryAppointments(mine, ME, NOW).yours), ["mine"]);
  assert.deepEqual(A.registryAppointments(mine, ME, NOW + HOUR).yours, [], "your own too");
  // The clock: read when the rows change and again just after the next window closes. It makes no request.
  const clock = fn(QUEUE, "useRegistryAppointmentClock");
  assert.match(clock, /useEffect\(\(\) => \{ setNow\(Date\.now\(\)\); \}, \[orgs\]\);/);
  assert.match(clock, /const next = nextRegistryAppointmentExpiry\(orgs, now\);/);
  assert.match(clock, /setTimeout\(\(\) => setNow\(Date\.now\(\)\), Math\.min\(Math\.max\(next - Date\.now\(\), 0\) \+ 500, 2_147_483_647\)\)/);
  assert.match(clock, /return \(\) => clearTimeout\(timer\);/);
  assert.doesNotMatch(clock, /\bapi\s*[<(]|refresh\(|fetch\(|setInterval/);
  // The queue judges every rule by the later reading of its two clocks; the registry screens use the same clock.
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.ok(hook.includes("const appointmentsNow = useRegistryAppointmentClock(orgs);"));
  assert.ok(hook.includes("const now = Math.max(recoveryNow, appointmentsNow);"));
  assert.match(fn(ADMIN, "usePendingAppointmentsByOrganisation"), /const now = useRegistryAppointmentClock\(orgs\);/);
  // The 72-hour window is the server's: no screen computes one.
  for (const src of [QUEUE, ACTION_QUEUE, COMMAND, ADMIN, USERS]) assert.doesNotMatch(src, /72 \* |259_?200_?000/);
});

/* ------------------------------------------------------------------------------------------- 5. counted once */
test("5. each request is counted once, however often the rows repeat it or its organisation", () => {
  const dup = request("ap-1");
  const rows = [org("a", [dup, { ...dup }, request("ap-2")]), org("a", [request("ap-9")]),
    org("b", [request("ap-1"), request("ap-3", { requested_by: ME })]), org("c", [request("ap-3", { requested_by: ME })])];
  const r = A.registryAppointments(rows, ME, NOW);
  assert.deepEqual(ids(r.toDecide), ["ap-1", "ap-2"], "a repeated organisation row is read once: its first row decides");
  assert.deepEqual(ids(r.yours), ["ap-3"]);
  assert.equal(r.toDecide[0].org.tenant_id, "a", "a request listed under two organisations is shown under the first");
  assert.equal(r.monitored, 3, "each organisation once");
  // The first listing decides: a repeat cannot bring back a request first listed as decided.
  assert.deepEqual(A.registryAppointments([org("a", [request("ap-1", { status: "REJECTED" }), request("ap-1")])], ME, NOW).toDecide, []);
  // Per organisation, as the registry screens mark them.
  assert.deepEqual([...A.appointmentsByOrganisation(r)], [["a", { toDecide: 2, yours: 0 }], ["b", { toDecide: 0, yours: 1 }]]);
  // One queue item (and one React key) per appointment.
  assert.match(fn(QUEUE, "appointmentItems"), /key: `appointment:\$\{r\.appointment_id\}`/);
  assert.match(ACTION_QUEUE, /\{yours\.map\(\(a\) => <li key=\{a\.request\.appointment_id\}><YourRequest a=\{a\} \/><\/li>\)\}/);
});

/* -------------------------------------------------------------------------------------- 6. Command Center counts */
test("6. the Command Center counts what the queue lists: others' requests as Action required, yours in no count, none twice", () => {
  const rows = [org("a", [request("x1"), request("x2", { requested_by: ME })]), org("b", [request("x3"), request("x4", { expires_at: z(NOW - 1) })]),
    org("c", [])];
  const r = A.registryAppointments(rows, ME, NOW);
  assert.deepEqual([ids(r.toDecide), ids(r.yours)], [["x1", "x3"], ["x2"]], "x2 is yours, x4 has expired");
  // The Action Queue figure is the queue's own items (one per request yours to decide, from the same rows, identity and
  // clock as `appointments`), Action required counted by classification, and the appointment rule named in its caption.
  const kpi = fn(COMMAND, "queueKpi");
  assert.match(kpi, /const action = q\.items\.filter\(\(i\) => i\.classification === "ACTION_REQUIRED"\)\.length;/);
  assert.match(kpi, /value: String\(q\.items\.length\)/);
  assert.match(kpi, /\+ `\$\{appointmentCount\(q, q\.items\)\}, `/);
  assert.match(fn(QUEUE, "appointmentCount"), /const n = count\(reasonCount\(items, "appointment-request"\), "appointment request"\);/);
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.ok(hook.includes("const items = useMemo(() => queueItems(orgs, own.sessions, rec.recovery, actorId, now, staff),"));
  // Your own requests are said apart and added to no figure.
  assert.doesNotMatch(COMMAND, /yours\.length \+|\+ q\.appointments|items\.length \+/);
  // The other figures are unchanged: organisations by status, service health and Registry at a glance.
  assert.match(fn(COMMAND, "organisationsKpi"), /hint: q\.loading \? "Refreshing…" : statusBreakdown\(f\.byStatus\)/);
  assert.match(fn(COMMAND, "RegistryAtAGlance"), /<Figure label="Registrations awaiting review" value=\{f\.byStatus\.pendingReview\}/);
  assert.doesNotMatch(fn(COMMAND, "RegistryAtAGlance"), /appointment/i);
  assert.match(COMMAND, /const kpis = \[queueKpi\(q\), organisationsKpi\(q\), healthKpi\(health\)\];/);
});

/* ---------------------------------------------------------------------------------- 7. legacy: field missing */
test("7. without pending_appointments the 'not monitored' fallback stays: nothing thrown, fabricated or taken as none", () => {
  const r = A.registryAppointments([org("a"), org("b", undefined, { status: "SUSPENDED" })], ME, NOW);
  assert.deepEqual({ ...r, toDecide: r.toDecide.length, yours: r.yours.length },
    { toDecide: 0, yours: 0, monitored: 0, unmonitored: 2, unreadable: 0, nextExpiry: null });
  assert.equal(A.appointmentMonitoring(r), "none");
  // A value that is not a list is not a list of none either.
  for (const v of [null, {}, "[]", 0, true, { length: 1, 0: request("x") }]) {
    const one = A.registryAppointments([org("a", v)], ME, NOW);
    assert.deepEqual([one.monitored, one.unmonitored, one.toDecide.length], [0, 1, 0], JSON.stringify(v));
  }
  // Some rows with it and some without: the listed requests count, the rest is said.
  const mixed = A.registryAppointments([org("a", [request("ap-1")]), org("b")], ME, NOW);
  assert.deepEqual([mixed.monitored, mixed.unmonitored, ids(mixed.toDecide)], [1, 1, ["ap-1"]]);
  assert.equal(A.appointmentMonitoring(mixed), "some");
  for (const rows of [undefined, null, "x", 3, {}, [null, 7, "x", {}, { tenant_id: 5 }, { tenant_id: "" }]]) {
    assert.doesNotThrow(() => A.registryAppointments(rows, ME, NOW), String(rows));
    assert.equal(A.registryAppointments(rows, ME, NOW).toDecide.length, 0);
  }
  // The screens: the area stays under Not monitored yet while any row lacks them, the counts say "not monitored", and an
  // empty queue never claims they were checked.
  const area = fn(ACTION_QUEUE, "appointmentArea");
  assert.match(area, /const monitoring = a \? appointmentMonitoring\(a\) : "all";/);
  assert.ok(area.includes("The registry list this queue reads (GET /api/platform/organisations) does not include them on this deployment, so they add no items here."));
  assert.ok(area.includes("did not include them for some organisations, so those organisations' requests add no items here"));
  assert.match(ACTION_QUEUE, /<NotMonitored appointments=\{q\.appointments\} \/>/);
  const words = fn(QUEUE, "appointmentCount");
  assert.match(words, /if \(monitoring === "none"\) return "appointment requests not monitored";/);
  assert.match(words, /return monitoring === "some" \? `\$\{n\} \(\$\{count\(q\.appointments\.unmonitored, "organisation"\)\} not monitored\)` : n;/);
  assert.match(fn(QUEUE, "queueChecks"), /const appointments = !!q\.appointments && appointmentMonitoring\(q\.appointments\) === "all";/);
  assert.match(fn(ACTION_QUEUE, "appointmentSource"), /if \(appointmentMonitoring\(a\) === "none"\) return "not included in this deployment's registry list";/);
});

/* --------------------------------------------------------------------------------- 8. empty list: none pending */
test("8. an empty list means monitored, with none pending", () => {
  const r = A.registryAppointments([org("a", []), org("b", [])], ME, NOW);
  assert.deepEqual([r.monitored, r.unmonitored, r.toDecide.length, r.yours.length, r.unreadable, r.nextExpiry], [2, 0, 0, 0, 0, null]);
  assert.equal(A.appointmentMonitoring(r), "all");
  assert.equal(A.appointmentMonitoring(A.registryAppointments([], ME, NOW)), "all", "an empty registry can hold no request");
  // So no Not monitored area, and an empty queue says appointment requests were checked.
  assert.match(fn(ACTION_QUEUE, "appointmentArea"), /if \(monitoring === "all"\) return null;/);
  assert.match(fn(QUEUE, "queueChecks"), /\+ \(appointments \? "Organisation Admin appointment requests awaiting your decision, " : ""\)/);
  // Before the registry has been read nothing is claimed either way.
  assert.match(fn(QUEUE, "appointmentCount"), /if \(!q\.appointments\) return "appointment requests not loaded";/);
  assert.match(fn(ACTION_QUEUE, "Sources"), /q\.appointments \? appointmentSource\(q\.appointments\) : "loading"/);
});

/* ------------------------------------------------------------------------------------ 9. unreadable timestamps */
test("9. invalid or missing timestamps are handled safely: an unreadable expiry is never listed, nothing shows 'Invalid Date'", () => {
  for (const expires_at of [undefined, null, "", "not a date", 42, "2026-12-17", "2026-12-17T12:00:00", "2026-12-17T12:00:00.354418",
    "2026-13-45T99:00:00Z", "17/12/2026 12:00"]) {
    const r = A.registryAppointments([org("a", [request("x", { expires_at })])], ME, NOW);
    assert.deepEqual([r.toDecide.length, r.yours.length, r.unreadable, r.nextExpiry], [0, 0, 1, null], String(expires_at));
  }
  // The server's own forms are read exactly: UTC "Z" with microseconds (SA-04 review), or an explicit offset. A
  // date-time without an offset is not read: the browser would take it as its own local time.
  assert.equal(A.apiInstant("2026-12-17T04:22:20.354418Z"), Date.UTC(2026, 11, 17, 4, 22, 20, 354));
  assert.equal(A.apiInstant("2026-12-17T09:52:20.354418+05:30"), Date.UTC(2026, 11, 17, 4, 22, 20, 354));
  assert.equal(A.apiInstant("2026-12-17T04:22:20Z"), Date.UTC(2026, 11, 17, 4, 22, 20));
  assert.ok(Number.isNaN(A.apiInstant("2026-12-17T04:22:20.354418")));
  const real = A.registryAppointments([org("a", [request("x", { expires_at: "2026-12-20T04:22:20.354418Z" })])], ME, NOW);
  assert.equal(real.toDecide[0].expiresAt, Date.UTC(2026, 11, 20, 4, 22, 20, 354));
  // A readable expiry with an unreadable request time is still listed; its request time is "not recorded".
  for (const requested_at of [undefined, null, "", "garbage", 7, "2026-12-17T11:00:00"]) {
    const [a] = A.registryAppointments([org("a", [request("x", { requested_at })])], ME, NOW).toDecide;
    assert.equal(a.requestedAt, null, String(requested_at));
  }
  // Rule fields that cannot be read make the entry unreadable (never listed); a missing name or address is said as such.
  for (const over of [{ appointment_id: "" }, { appointment_id: 7 }, { requested_by: "" }, { requested_by: null }, { status: "pending" },
    { status: undefined }, { display_name: 7 }, { email: {} }]) {
    const r = A.registryAppointments([org("a", [request("x", over)])], ME, NOW);
    assert.deepEqual([r.toDecide.length, r.unreadable], [0, 1], JSON.stringify(over));
  }
  for (const entry of [null, 7, "x", []]) assert.equal(A.registryAppointments([org("a", [entry])], ME, NOW).unreadable, 1);
  const [unnamed] = A.registryAppointments([org("a", [request("x", { display_name: undefined, email: "  " })])], ME, NOW).toDecide;
  assert.deepEqual([unnamed.name, unnamed.email], ["", null]);
  // The screens format only readable instants and say "Not recorded" otherwise; unreadable entries are said.
  assert.ok(fn(QUEUE, "appointmentItems").includes('["Requested", requestedAt ? fmtDate(requestedAt, true) : "Not recorded"]'));
  assert.ok(fn(ACTION_QUEUE, "YourRequest").includes('["Submitted", a.requestedAt ? fmtDate(a.requestedAt, true) : "Not recorded"]'));
  assert.match(fn(ACTION_QUEUE, "appointmentSource"), /a\.unreadable > 0 && `\$\{count\(a\.unreadable, "entry", "entries"\)\} could not be read`/);
});

/* -------------------------------------------------------------------------------------- 10. links #appointments */
test("10. every link goes to the record's #appointments, the ID encoded once, which the record reads back exactly", () => {
  for (const id of ["t-1", "acme ltd", "a/b", "50%", "x#y?z", "ä"]) {
    const href = A.organisationAppointmentsHref(id);
    assert.equal(href, `/organisations/${encodeURIComponent(id)}#appointments`);
    const url = new URL(href, "https://assure.example");
    assert.equal(url.hash, "#appointments", id);
    // The record's route parameter is that path segment as it stands; it reads exactly this organisation (T12).
    assert.equal(A.recordReadPath(url.pathname.slice("/organisations/".length)), `/platform/organisations/${encodeURIComponent(id)}`, id);
  }
  // Every T11 link uses it: the queue's item, your own request, and the registry screens' marks.
  assert.match(fn(QUEUE, "appointmentItems"), /action: \{ label: "Go to appointment request", href: organisationAppointmentsHref\(org\.tenant_id\),/);
  assert.match(fn(ACTION_QUEUE, "YourRequest"), /<Link href=\{organisationAppointmentsHref\(a\.org\.tenant_id\)\} /);
  assert.match(fn(ADMIN, "PendingAppointmentsNote"), /<Link href=\{organisationAppointmentsHref\(org\.tenant_id\)\}/);
  // The section is on the record, and the record follows the link once it has loaded (the section is drawn only then).
  assert.match(fn(RECORD, "AppointmentRequests"), /<div id="appointments" className="mt-4 scroll-mt-24 /);
  assert.match(RECORD, /useSectionFromAddress\(!!o\);/);
  const follow = fn(RECORD, "useSectionFromAddress");
  assert.match(follow, /if \(!ready \|\| done\.current\) return;\n\s+done\.current = true;/);
  assert.match(follow, /if \(id\) document\.getElementById\(id\)\?\.scrollIntoView\(\{ block: "start" \}\);/);
  assert.doesNotMatch(follow, /\bapi\s*[<(]|fetch\(|reload\(/);
});

/* ------------------------------------------------------------------------------------- 11. refresh: no duplicates */
test("11. a refresh never duplicates: requests are worked out afresh from the rows, never added to what was shown", () => {
  const first = [org("a", [request("ap-1")]), org("b", [request("ap-2")])];
  const again = structuredClone(first);  // the same registry, read again
  assert.deepEqual(ids(A.registryAppointments(again, ME, NOW).toDecide), ids(A.registryAppointments(first, ME, NOW).toDecide));
  // A change's record replaces its organisation's row in the snapshot, pending list and all: never merged with the old.
  const record = { ...first[0], pending_appointments: [request("ap-3")], admin_events: [], admin_appointments: [request("ap-1", { status: "APPROVED" })] };
  const rows = A.upsertRegistry(first, A.registryRow(record));
  assert.deepEqual(ids(A.registryAppointments(rows, ME, NOW).toDecide), ["ap-2", "ap-3"]);
  // The rows are only read, never changed: frozen rows work, and nothing in them changes.
  const frozen = freeze(structuredClone(first));
  const before = JSON.stringify(frozen);
  assert.doesNotThrow(() => A.registryAppointments(frozen, ME, NOW));
  assert.equal(JSON.stringify(frozen), before);
  // In the hook, derived from the snapshot's current rows with useMemo, never accumulated; a refresh replaces the rows.
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.doesNotMatch(hook, /setItems|items\.concat|\[\.\.\.items|\.push\(/);
  assert.match(SNAPSHOT, /const rows = later\.reduce\(\(acc, row\) => upsertRegistry\(acc, row\), body as RegistryOrg\[\]\);/);
  assert.match(SNAPSHOT, /const row = registryRow\(record\) as RegistryOrg;/);
});

/* ---------------------------------------------------------------------------------- 12. existing rules as before */
test("12. the existing rules are unaffected: registrations, missing admins, suspensions, sessions and key recovery as before", () => {
  const items = fn(QUEUE, "organisationItems");
  assert.match(items, /key: `review:\$\{o\.tenant_id\}`, reason: condition, classification: "ACTION_REQUIRED", category: "tenant", organisation,/);
  assert.match(items, /key: `no-admin:\$\{o\.tenant_id\}`, reason: condition, classification: "ACTION_REQUIRED", category: "tenant", organisation,/);
  assert.match(items, /key: `suspended:\$\{o\.tenant_id\}`, reason: condition, classification: "REVIEW", category: "tenant", organisation,/);
  assert.doesNotMatch(items, /pending_appointments|registryAppointments/);
  assert.match(fn(QUEUE, "sessionItems"), /key: `session:\$\{s\.session_id\}`, reason: "other-session", classification: "REVIEW", category: "account",/);
  assert.match(fn(QUEUE, "recoveryItems"), /key: `recovery:\$\{r\.request_id\}`, reason: "key-recovery", classification: "ACTION_REQUIRED", category: "staff",/);
  const queueItems = fn(QUEUE, "queueItems");
  for (const part of ["...(orgs ? organisationItems(orgs) : []),", "...(sessions ? sessionItems(sessions) : []),",
    "...(recovery ? recoveryItems(recovery.list, recovery.names, me, now) : [])].sort(byQueueOrder);"]) assert.ok(queueItems.includes(part), part);
  // The classifications, categories and order are as they were; the new rule is one more Reason.
  assert.match(QUEUE, /export type Classification = "ACTION_REQUIRED" \| "REVIEW";/);
  assert.match(QUEUE, /export type Reason = OrganisationCondition \| "other-session" \| "key-recovery" \| "appointment-request";/);
  assert.match(QUEUE, /tenant: \{ label: "Tenant governance", icon: Building2 \},\n\s+staff: \{ label: "Staff access", icon: KeyRound \},\n\s+account: \{ label: "Your account", icon: UserRound \},/);
  assert.match(QUEUE, /export const byQueueOrder = \(a: QueueItem, b: QueueItem\) => ORDER\[a\.classification\] - ORDER\[b\.classification\]\n\s+\|\| \(a\.organisation\?\.name \?\? "￿"\)\.localeCompare\(b\.organisation\?\.name \?\? "￿"\) \|\| a\.key\.localeCompare\(b\.key\);/);
  // The registry figures and an organisation's condition read nothing of the requests: the same with or without them.
  const plain = [org("a"), org("b", undefined, { status: "PENDING_REVIEW" }), org("c", undefined, { admins: [] }), org("d", undefined, { status: "SUSPENDED" })];
  const withRequests = plain.map((o, i) => ({ ...o, pending_appointments: [request(`ap-${i}`)] }));
  assert.deepEqual(registryFigures(withRequests), registryFigures(plain));
  assert.deepEqual(withRequests.map(organisationCondition), plain.map(organisationCondition));
  // The marks beside an organisation's admins still ask for the missing-admin rule only; the appointment mark is its own.
  assert.match(fn(ADMIN, "queuedByOrganisation"), /for \(const item of organisationItems\(orgs\)\) if \(item\.reason === reason && item\.organisation\) out\.set\(item\.organisation\.id, item\);/);
  // The other figures' wording on the queue page is unchanged.
  assert.match(ACTION_QUEUE, /q\.recovery \? count\(reasonCount\(items, "key-recovery"\), "key-recovery request"\) : "recovery requests not loaded"/);
  assert.match(ACTION_QUEUE, /q\.orgs \? count\(reasonCount\(items, "suspended"\), "suspended organisation"\) : "registry not loaded"/);
  assert.match(ACTION_QUEUE, /q\.sessions \? count\(reasonCount\(items, "other-session"\), "other session"\) : "your sessions not loaded"/);
});

/* -------------------------------------------------------- Tenants & Entities and Users & Roles: the small mark */
test("Tenants & Entities and Users & Roles mark an organisation's pending requests beside its Organisation Admins, linking to them", () => {
  const note = fn(ADMIN, "PendingAppointmentsNote");
  assert.match(note, /if \(!pending \|\| pending\.toDecide \+ pending\.yours === 0\) return null;/);
  assert.match(note, /`\$\{count\(pending\.toDecide, "appointment request"\)\} awaiting your decision`/);
  assert.match(note, /`\$\{count\(pending\.yours, "appointment request"\)\} you made, awaiting another Super Admin`/);
  assert.match(fn(ADMIN, "usePendingAppointmentsByOrganisation"), /return useMemo\(\(\) => appointmentsByOrganisation\(registryAppointments\(orgs, actorId, now\)\), \[orgs, actorId, now\]\);/);
  assert.match(ADMIN, /const pendingAppointments = usePendingAppointmentsByOrganisation\(list\);/);
  assert.match(USERS, /const pendingAppointments = usePendingAppointmentsByOrganisation\(orgs\);/);
  // In both branches of each list (no admin listed, or some), and on both layouts (table and cards).
  const summary = ADMIN.slice(ADMIN.indexOf("function AdminSummary("), ADMIN.indexOf("function OrganisationCard("));
  const adminList = USERS.slice(USERS.indexOf("function AdminList("), USERS.indexOf("function OpenOrganisation("));
  for (const [name, src] of [["Tenants & Entities", summary], ["Users & Roles", adminList]]) {
    assert.equal((src.match(/<PendingAppointmentsNote org=\{org\} pending=\{pending\} \/>/g) ?? []).length, 2, name);
  }
  assert.equal((ADMIN.match(/pending=\{pendingAppointments\.get\(o\.tenant_id\)\}/g) ?? []).length, 2);
  assert.equal((USERS.match(/pending=\{pendingAppointments\.get\(o\.tenant_id\)\}/g) ?? []).length, 2);
  // Nothing is said for an organisation whose row does not carry them: absent from the map, so no mark.
  const counts = A.appointmentsByOrganisation(A.registryAppointments([org("a"), org("b", [])], ME, NOW));
  assert.equal(counts.size, 0);
});

/* ------------------------------------------------- M4. a rejected organisation (pre-push audit, 21 December 2026) */
test("M4: a REJECTED organisation leaves no actionable request: not in the queue, a count, a mark or its record's decisions", () => {
  // The server: a REJECTED organisation's requests are left out of pending_appointments (read side only), approving one
  // is still refused as final, and rejecting the registration decides no request for anyone.
  const pending = py("_pending_appointments");
  assert.match(pending, /rejected_org = exists\(\)\.where\(Tenant\.tenant_id == AdminAppointment\.tenant_id, Tenant\.status == ORG_REJECTED\)/);
  assert.match(pending, /AdminAppointment\.tenant_id\.in_\(tenant_ids\),\n\s+~rejected_org,\n\s+AdminAppointment\.status == APPOINTMENT_PENDING\)\)/);
  assert.match(py("approve_admin_appointment"), /t, a = _decidable_appointment\(ctx, tenant_id, appointment_id\)\n\s+if t\.status == ORG_REJECTED:\n\s+raise HTTPException\(409, REJECTED_FINAL\)/);
  const review = PLATFORM_PY.slice(PLATFORM_PY.indexOf("def review_organisation("), PLATFORM_PY.indexOf("\nAPPOINTMENT_PENDING_ALREADY = "));
  assert.match(review, /prior, t\.status = t\.status, ORG_ACTIVE if approve else ORG_REJECTED/);
  assert.doesNotMatch(review, /AdminAppointment|APPOINTMENT_(?:APPROVED|REJECTED|PENDING)|decided_by/);

  // The registry rows, read by every screen through registryAppointments: a rejected organisation whose row still
  // carries requests (a server from before M4), one of them yours and closing first, beside organisations of every other
  // status. Only the others' requests are listed; the rejected one is monitored, with none to decide, and moves no clock.
  const rows = [
    org("r", [request("ap-r1", { expires_at: z(NOW + HOUR) }), request("ap-r2", { requested_by: ME })], { status: "REJECTED" }),
    org("a", [request("ap-a")]), org("p", [request("ap-p")], { status: "PENDING_REVIEW" }),
    org("s", [request("ap-s", { requested_by: ME })], { status: "SUSPENDED" }), org("r2", [], { status: "REJECTED" })];
  const r = A.registryAppointments(rows, ME, NOW);
  assert.deepEqual([ids(r.toDecide), ids(r.yours)], [["ap-a", "ap-p"], ["ap-s"]], "other statuses are unchanged");
  assert.deepEqual([r.monitored, r.unmonitored, r.unreadable], [5, 0, 0], "monitored, never unmonitored or unreadable");
  assert.equal(A.appointmentMonitoring(r), "all");
  assert.equal(r.nextExpiry, NOW + 71 * HOUR, "its request closing first moves no screen's clock");
  assert.equal(A.nextRegistryAppointmentExpiry(rows, NOW), NOW + 71 * HOUR);
  // No mark beside it on Tenants & Entities or Users & Roles, and nothing in the Command Center or the queue, which
  // count and list exactly this `toDecide` (test 6, and test 1's queueItems pin).
  assert.deepEqual([...A.appointmentsByOrganisation(r)].map(([id]) => id), ["a", "p", "s"]);
  assert.ok(fn(QUEUE, "queueItems").includes("...(orgs ? appointmentItems(registryAppointments(orgs, me, now).toDecide, recovery?.names ?? staff) : []),"));
  assert.ok(fn(QUEUE, "appointmentItems").includes("registry row (pending_appointments) of an organisation that is not REJECTED"));
  // Only the organisation's status decides it: the same requests on an ACTIVE row are listed as before.
  const active = A.registryAppointments([{ ...rows[0], status: "ACTIVE" }], ME, NOW);
  assert.deepEqual([ids(active.toDecide), ids(active.yours)], [["ap-r1"], ["ap-r2"]]);

  // Its record: nothing pending above it, and Appointment requests shows each one still PENDING as final, with no
  // decision offered and the window it lapses with, never a "decide by".
  assert.match(RECORD, /const rejected = o\?\.status === "REJECTED";/);
  assert.match(RECORD, /const pendingRequests = useMemo\(\(\) => pendingAppointments\(rejected \? null : o\?\.admin_appointments, me\?\.actor_id, requestsNow\),\n\s+\[rejected, o\?\.admin_appointments, me\?\.actor_id, requestsNow\]\);/);
  assert.deepEqual(A.pendingAppointments(null, ME, NOW), { toDecide: [], yours: [] });
  assert.match(RECORD, /<AppointmentRequests requests=\{o\.admin_appointments \?\? \[\]\} now=\{requestsNow\} final=\{rejected\} onDecide=\{openDecision\} \/>/);
  const list = fn(RECORD, "AppointmentRequests");
  assert.match(list, /\{ requests: AdminAppointment\[\]; now: number; final: boolean; onDecide:/);
  const finalBranch = list.slice(list.indexOf('{state === "PENDING" && (final ? ('), list.indexOf(") : mine ? ("));
  assert.ok(finalBranch.length > 0, "the final branch comes first");
  assert.doesNotMatch(finalBranch, /<Button|onDecide|onClick|"APPROVE"|"REJECT"/);
  assert.match(finalBranch, /registration was rejected, so this request can&apos;t be\n\s+approved and nobody is appointed\. It lapses when its decision window closes\./);
  assert.ok(list.includes('` · ${final ? "lapses" : "decide by"} ${fmtDate(r.expires_at, true)}`'));
  assert.match(list, /\{final\n\s+\? "This organisation's registration was rejected, which is final: none of these requests can be approved, and nobody is appointed by one\."/);
  // Decisions are still offered as before on every other organisation's record.
  assert.match(list, /\) : mine \? \([\s\S]*?\) : \(\n\s+<div className="flex gap-2">\n\s+<Button variant="secondary" size="sm" onClick=\{\(\) => onDecide\(r, "REJECT"\)\}/);
});
