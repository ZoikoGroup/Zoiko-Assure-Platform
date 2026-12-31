// lib/currentAssurance.ts and the screens that show an obligation's current assurance: the dashboard card, the register,
// Assurance Periods, Obligation Dossiers, the dossier page, the package builder and the dialog that closes an issue. A
// snapshot keeps the state it was frozen with for ever, so none of them may read that state as the obligation's status:
// they show the server's `current_assurance`, which is the result of the period containing today: "Out of date" when newer
// records have overtaken its snapshot, "Not assessed" when it has none, and never an earlier period's result, nor PROVEN
// when the answer is missing. From frontend/: node --test lib/currentAssurance.test.mjs (Node 22.18 or later).
// The register's model is run as the app runs it; its "@/" imports are resolved here as tsconfig.json does.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier.startsWith("@/") ? new URL(`../${specifier.slice(2)}.ts`, import.meta.url).href : specifier, context);
  },
});
const { NOT_ASSESSED, NOT_ASSESSED_MEANING, NOT_CURRENT, NO_SNAPSHOT, OUT_OF_DATE, PERIOD_AMBIGUOUS, PERIOD_UNCLEAR, assuranceStatus, exceptionInForce, isLookBack,
  notCurrentReason, outOfDateMeaning, periodUnclearMeaning, snapshotStanding } = await import("./currentAssurance.ts");
const { partitionVerification } = await import("./issues.ts");
const register = await import("../app/obligations/_register/model.ts");

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const ENGINE = read("../backend/app/engines/current_assurance.py");
const ASSURANCE = read("../backend/app/engines/assurance.py");

// The server's answers on 15 November 2026: this quarter's result, one that newer records overtook, none, or two periods.
const Q3 = { period_from: "2026-07-01T00:00:00Z", period_to: "2026-10-01T00:00:00Z" };
const Q4 = { period_from: "2026-10-01T00:00:00Z", period_to: "2027-01-01T00:00:00Z" };
const Q1 = { period_from: "2027-01-01T00:00:00Z", period_to: "2027-04-01T00:00:00Z" };
const answer = (status, id, why = null) => ({
  status, state: why || !id ? null : status, snapshot_id: id, ...(id ? Q4 : { period_from: null, period_to: null }), not_current_because: why,
  perspective: id && "RECONSTRUCTED_NOW", record_cutoff_seq: id && 20, created_at: id && "2026-11-02T00:00:00Z",
  valid_at: "2026-11-15T12:00:00Z", record_watermark: { cell_id: "cell", record_seq: 30 } });
const now = (state, id = "s1") => answer(state, id);
const overtaken = (id = "s1", why = "the obligation is FAILING now, not PROVEN") => answer("NOT_CURRENT", id, why);
const none = answer("NO_SNAPSHOT", null);
const TWO = "more than one assessed period contains today (2026-01-01 to 2027-01-01; 2026-10-01 to 2027-01-01)";
const ambiguous = answer("PERIOD_AMBIGUOUS", null, TWO);

test("the status is the server's current state, out of date, not assessed, or unclear", () => {
  for (const state of ["PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW"]) assert.equal(assuranceStatus(now(state), true), state);
  assert.equal(assuranceStatus(overtaken(), true), NOT_CURRENT);
  assert.equal(assuranceStatus(none, false), NO_SNAPSHOT);
  assert.equal(assuranceStatus(none, true), NO_SNAPSHOT);  // only look-backs or other periods are listed
  assert.equal(assuranceStatus(ambiguous, true), PERIOD_AMBIGUOUS);
  assert.match(periodUnclearMeaning(ambiguous), /^There is no current state: more than one assessed period contains today \(2026-01-01 to 2027-01-01; /);
  assert.match(NOT_ASSESSED_MEANING, /earlier period is history and is not shown in its place/);
});

test("a missing, empty or contradictory answer is never read as a state", () => {
  assert.equal(assuranceStatus(undefined, true), NOT_CURRENT);
  assert.equal(assuranceStatus(null, true), NOT_CURRENT);
  assert.equal(assuranceStatus(undefined, false), NO_SNAPSHOT);
  assert.equal(assuranceStatus({ ...now("PROVEN"), state: null }, true), NOT_CURRENT);
  assert.equal(assuranceStatus({ ...now("PROVEN"), not_current_because: "records it rests on have changed since" }, true), NOT_CURRENT);
  assert.equal(assuranceStatus({ ...now("PROVEN"), snapshot_id: null }, true), NO_SNAPSHOT);
  assert.equal(assuranceStatus({ ...now("PROVEN"), status: PERIOD_AMBIGUOUS }, true), PERIOD_AMBIGUOUS);
  assert.match(outOfDateMeaning(undefined), /^The snapshot of the current period is no longer up to date: the server did not confirm that it still is\. Freeze a new snapshot/);
  assert.match(outOfDateMeaning(overtaken()), /: the obligation is FAILING now, not PROVEN\. Freeze a new snapshot/);
});

test("the names and perspectives are the backend's", () => {
  assert.match(ENGINE, new RegExp(`NOT_CURRENT, NO_SNAPSHOT, PERIOD_AMBIGUOUS = "${NOT_CURRENT}", "${NO_SNAPSHOT}", "${PERIOD_AMBIGUOUS}"`));
  // The answer's fields are the ones declared here, in the same order.
  const sent = [...ENGINE.match(/return utc_instants\(\{([\s\S]*?)\}\)\n/)[1].replace(/\{[^}]*\}/g, "").matchAll(/"(\w+)":/g)].map((m) => m[1]);
  const declared = [...read("lib/currentAssurance.ts").match(/export type CurrentAssurance = \{([\s\S]*?)\n\};/)[1].replace(/\{[^}]*\}/g, "").matchAll(/(\w+):/g)].map((m) => m[1]);
  assert.equal(sent.length, 11);
  assert.deepEqual(sent, declared);
  const listed = ASSURANCE.match(/^CURRENT_PERSPECTIVES = [([{]([^)\]}]*)[)\]}]/m)[1].match(/\w+/g);
  assert.ok(listed.length >= 2);
  for (const p of listed) assert.equal(isLookBack(p), false, p);
  for (const p of ["AS_KNOWN_THEN", "CUSTOM_BITEMPORAL", "SOMETHING_NEW", "", null, undefined]) assert.equal(isLookBack(p), true, String(p));
});

test("a listed snapshot says whether it is current, out of date, a look-back or history", () => {
  const s = (id, perspective = "RECONSTRUCTED_NOW") => ({ snapshot_id: id, perspective, ...Q4 });
  assert.equal(snapshotStanding(s("s1"), now("PROVEN")).kind, "current");
  const old = snapshotStanding(s("s1"), overtaken());
  assert.deepEqual([old.kind, old.label], ["out-of-date", OUT_OF_DATE]);
  assert.match(old.meaning, /FAILING now, not PROVEN/);
  assert.equal(snapshotStanding(s("s0"), now("FAILING")).kind, "history");
  for (const current of [now("PROVEN"), overtaken(), none, null]) assert.equal(snapshotStanding(s("s1", "AS_KNOWN_THEN"), current).kind, "look-back");
  assert.notEqual(snapshotStanding(s("s1"), null).kind, "current");
  assert.equal(notCurrentReason(s("s1"), now("PROVEN")), null);
  assert.equal(notCurrentReason(s("s0"), now("FAILING")), null);  // it may still be current for its own period: the server decides
  assert.match(notCurrentReason(s("s1"), overtaken()), /^no longer current: the obligation is FAILING now/);
  assert.match(notCurrentReason(s("s0", "CUSTOM_BITEMPORAL"), now("FAILING")), /^a look-back/);
});

test("a listed snapshot of another period says so, by the server's date and not this computer's", () => {
  const s = (period, id = "old") => ({ snapshot_id: id, perspective: "RECONSTRUCTED_NOW", state: "PROVEN", ...period });
  for (const current of [now("FAILING"), overtaken(), none, ambiguous]) {
    assert.deepEqual([snapshotStanding(s(Q3), current).kind, snapshotStanding(s(Q3), current).label], ["past", "Past period"], current.status);
    assert.equal(snapshotStanding(s(Q1), current).kind, "future", current.status);
  }
  // Half-open: on the first instant of a quarter the last one has ended and this one has begun.
  const first = { ...none, valid_at: Q4.period_from };
  assert.deepEqual([snapshotStanding(s(Q3), first).kind, snapshotStanding(s(Q4), first).kind], ["past", "history"]);
  assert.deepEqual([snapshotStanding(s(Q4), ambiguous).kind, snapshotStanding(s(Q4), ambiguous).label], ["unclear", PERIOD_UNCLEAR]);
  assert.equal(snapshotStanding(s(Q3), null).kind, "history");  // no answer, no date: never "current"
  assert.doesNotMatch(read("lib/currentAssurance.ts"), /Date\.now|new Date/);
  // Whether an ended period can still verify a closure is the server's to say (VERIFICATION_WRONG_PERIOD).
  assert.equal(notCurrentReason(s(Q3), now("FAILING")), null);
});

test("closing an issue: an overtaken snapshot or a look-back is not offered, and says why", () => {
  const row = (snapshot_id, perspective = "RECONSTRUCTED_NOW") => ({ snapshot_id, perspective, state: "PROVEN", record_cutoff_seq: 20, ...Q4 });
  const rows = [row("s2"), row("s1"), row("look", "AS_KNOWN_THEN")];
  const split = (current) => partitionVerification(rows, "SNAPSHOT", 9, (r) => notCurrentReason(r, current));
  const stale = split(overtaken("s2"));
  assert.deepEqual(stale.eligible.map((r) => r.snapshot_id), ["s1"]);
  assert.deepEqual(stale.excluded.map((x) => x.row.snapshot_id), ["s2", "look"]);
  assert.match(stale.excluded[0].reasons[0], /no longer current/);
  assert.match(stale.excluded[1].reasons[0], /look-back/);
  assert.deepEqual(split(now("PROVEN", "s2")).eligible.map((r) => r.snapshot_id), ["s2", "s1"]);
  const dialog = read("components/issues/IssueLifecycle.tsx");
  assert.match(dialog, /its \{snapshotKind \? "period" : "window"\} reaches past the condition this issue was raised for/);
  assert.match(dialog, /partitionVerification\(rows, kind, started,\n\s*\(r\) => \("snapshot_id" in r \? notCurrentReason\(r, dossier\.data\?\.current_assurance\) : null\)\)/);
});

const row = (id, current, snapshot = current?.snapshot_id ? { snapshot_id: current.snapshot_id, state: "PROVEN" } : null) => ({
  lineage_id: id, subject_id: "sub", lifecycle: "ADOPTED", open_exceptions: 0, latest_snapshot: snapshot, current_assurance: current,
  definition: { key: id, title: id, schedule_kind: "CONTINUOUS" }, subject: { subject_id: "sub", display_name: "Subject" },
});

test("register: rows are filtered, counted and sorted by the current assurance, never by the stored snapshot", () => {
  const rows = [row("proven", now("PROVEN")), row("stale", overtaken()), row("failing", now("FAILING")), row("review", now("REQUIRES_REVIEW")),
    row("new", none), row("unanswered", undefined, { snapshot_id: "s9", state: "PROVEN" }), row("two", ambiguous),
    row("last quarter only", none, { snapshot_id: "s8", state: "PROVEN", ...Q3 })];
  const ids = (state) => rows.filter((o) => register.matches(o, { ...register.NO_FILTERS, state })).map((o) => o.lineage_id);
  assert.deepEqual(ids("PROVEN"), ["proven"]);
  assert.deepEqual(ids(NOT_CURRENT), ["stale", "unanswered"]);
  assert.deepEqual(ids(register.NONE), ["new", "last quarter only"]);
  assert.deepEqual(ids(PERIOD_AMBIGUOUS), ["two"]);
  const options = register.facet(rows, register.NO_FILTERS, "state");
  assert.deepEqual(options.map((o) => [o.label, o.count]), [["FAILING", 1], ["REQUIRES_REVIEW", 1], ["NOT_PROVEN", 0], ["PROVEN", 1], [OUT_OF_DATE, 2], [PERIOD_UNCLEAR, 1],
    [NOT_ASSESSED, 2]]);
  assert.equal(register.figures(rows).requiresReview, 1);
  // A snapshot frozen REQUIRES_REVIEW that has been overtaken is no longer counted as requiring review.
  assert.equal(register.figures([row("x", overtaken(), { snapshot_id: "s1", state: "REQUIRES_REVIEW" })]).requiresReview, 0);
  assert.deepEqual([...rows].sort((a, b) => register.assessmentRank(a) - register.assessmentRank(b)).map((o) => o.lineage_id),
    ["failing", "review", "proven", "stale", "unanswered", "two", "new", "last quarter only"]);
});

test("every status screen shows the shared status and no snapshot's own state in its place", () => {
  const screens = ["app/obligations/_register/RegisterTable.tsx", "app/obligations/_register/model.ts", "components/obligations/AssurancePeriods.tsx",
    "components/obligations/ObligationDossiers.tsx", "components/audit-reporting/AuditPackages.tsx", "app/obligations/[lineage]/page.tsx"];
  for (const path of screens) {
    const src = read(path);
    assert.doesNotMatch(src, /latest_snapshot\??\.state/, path);
    if (path.endsWith(".tsx")) assert.match(src, /<AssuranceStatus current=\{(o|d)\.current_assurance\}/, path);
  }
  assert.match(read("app/obligations/_register/types.ts"), /current_assurance: CurrentAssurance;/);
  // The register's column, filter and explanation name the same thing.
  assert.match(read("app/obligations/_register/RegisterTable.tsx"), /header: "Current assurance"/);
  assert.match(read("app/obligations/_register/RegisterToolbar.tsx"), /state: \{ label: "Current assurance"/);
  assert.match(read("app/obligations/_register/ObligationsRegister.tsx"), /the state of the period that contains today \(UTC\)[\s\S]*It reads Out of date once newer records have overtaken/);
});

test("the period shown beside a status is the current one, and an earlier one is said to be the last frozen", () => {
  const badge = read("components/obligations/AssuranceStatus.tsx");
  assert.match(badge, /if \(current\?\.snapshot_id\) return [^\n]*fmtDate\(current\.period_from\)\} → \{fmtDate\(current\.period_to\)/);
  assert.match(badge, /Last frozen: \{fmtDate\(last\.period_from\)\} → \{fmtDate\(last\.period_to\)\}/);
  assert.match(badge, /status === NO_SNAPSHOT\) return <Badge code="NOT_EVALUATED" label=\{NOT_ASSESSED\} title=\{NOT_ASSESSED_MEANING\} \/>/);
  for (const path of ["app/obligations/_register/RegisterTable.tsx", "components/obligations/AssurancePeriods.tsx",
    "components/obligations/ObligationDossiers.tsx", "components/audit-reporting/AuditPackages.tsx"]) {
    const src = read(path);
    assert.match(src, /<AssurancePeriod current=\{(o\.current_assurance|now)\}/, path);
    // Only the package builder, which packages past periods too, shows the last snapshot frozen, and says that it is that.
    if (!path.endsWith("AuditPackages.tsx")) assert.doesNotMatch(src, /latest_snapshot\??\.(period_|perspective|record_cutoff|created_at)/, path);
    else assert.match(src, /last frozen \{fmtDate\(o\.latest_snapshot\.period_from\)/);
  }
});

test("dossier: the overview and the first snapshot shown come from the current assurance, not from the last one frozen", () => {
  const src = read("app/obligations/[lineage]/page.tsx");
  assert.match(src, /const latest = d\.snapshots\.find\(\(x: any\) => x\.snapshot_id === d\.current_assurance\?\.snapshot_id\);/);
  assert.doesNotMatch(src, /const latest = d\.snapshots\[0\]/);
  assert.match(src, /useState<string \| null>\(d\.current_assurance\?\.snapshot_id \?\? /);
  // The snapshot shown is marked when it is not the current assurance, and look-backs are marked in the list.
  assert.match(src, /const standing = snap\.data && !preview \? snapshotStanding\(snap\.data, d\.current_assurance\) : null;/);
  assert.match(src, /standing\.kind !== "current" && <Notice/);
  assert.match(src, /isLookBack\(x\.perspective\) && " · look-back"/);
});

test("an exception applies only inside its approved interval, by the server's date and not this computer's", () => {
  const x = { state: "APPROVED", valid_from: "2026-10-01T00:00:00Z", valid_to: "2026-10-16T00:00:00Z" };
  const at = (valid_at) => exceptionInForce(x, { valid_at });
  assert.deepEqual(["2026-09-30T23:59:59.999Z", "2026-10-01T00:00:00Z", "2026-10-15T23:59:59.999Z"].map(at), [false, true, true]);
  // It has ended at the very instant valid_to, however that instant is written.
  assert.deepEqual(["2026-10-16T00:00:00Z", "2026-10-16T02:00:00+02:00", "2026-12-30T00:00:00Z"].map(at), [false, false, false]);
  for (const state of ["PENDING_APPROVAL", "REJECTED", "REVOKED", "SUPERSEDED", "EXPIRED", null]) {
    assert.equal(exceptionInForce({ ...x, state }, { valid_at: "2026-10-10T00:00:00Z" }), false, String(state));
  }
  for (const missing of [null, undefined]) assert.equal(exceptionInForce(x, missing), false);
});

test("the dossier and the exception list show an exception as it stands now, not as it was once decided", () => {
  const dossier = read("app/obligations/[lineage]/page.tsx");
  assert.ok(dossier.includes("d.exceptions.filter((x: any) => exceptionInForce(x, d.current_assurance))"));
  for (const page of [dossier, read("app/governance/page.tsx")]) {
    // Every badge of a listed exception takes the server's effective state: EXPIRED once the interval has ended. (The
    // badges of a snapshot's treatments, `t`, show what was frozen with it.)
    assert.deepEqual([...page.matchAll(/<ExceptionBadge [^/]*state=\{x\.[^/]*\/>/g)].map((m) => m[0].replace(' key="s"', "")),
      Array(2).fill("<ExceptionBadge state={x.effective_state ?? x.state} />"));
  }
  const governance = read("../backend/app/engines/governance.py");
  assert.match(governance, /return ExceptionRecord\.state == "APPROVED", in_force\(ExceptionRecord, at\)/);
  assert.match(governance, /return and_\(model\.valid_from <= at, or_\(model\.valid_to\.is_\(None\), model\.valid_to > at\)\)/);
  assert.match(read("../backend/app/routers/assurance.py"), /"effective_state": governance\.effective_exception_state\(/);
});

test("dashboard: overtaken snapshots have a count of their own, beside the states", () => {
  const types = read("app/_overview/types.ts"), card = read("app/_overview/SummaryCards.tsx"), figures = read("app/_overview/figures.ts");
  assert.match(types, /export type AssuranceState = .*"NOT_CURRENT" \| "NO_SNAPSHOT" \| "PERIOD_AMBIGUOUS";/);
  assert.match(card, /\["PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW", "NOT_CURRENT", "NO_SNAPSHOT", "PERIOD_AMBIGUOUS"\]/);
  assert.match(figures, /NOT_CURRENT: \{ label: OUT_OF_DATE,/);
  assert.match(card, /import \{ NO_STATE, .*\} from "\.\/figures";/);
  // The number of adopted obligations is the server's own, the sum of every count it sends, so the new one is included.
  assert.match(figures, /value: assurance\?\.adopted/);
  assert.match(read("../backend/app/routers/dashboard.py"), /"adopted": sum\(totals\.values\(\)\)/);
  assert.match(read("../backend/app/routers/dashboard.py"), /ASSURANCE_STATUSES = \("PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW", NOT_CURRENT, NO_SNAPSHOT, PERIOD_AMBIGUOUS\)/);
});
