// lib/platformAdmin.ts against the backend it reads. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/platformAdmin.test.mjs
// The backend source is only read: the Super Admin registry routes (routers/platform.py), the staff directory
// (routers/core.py GET /actors), the bootstrap audit action (accounts.py) and the role catalogue (security.py) are
// compared with what the helpers assume, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  ACCOUNT_STATUSES, EMAIL_TAKEN, EMAIL_UNAVAILABLE, HISTORY_KINDS, HISTORY_KIND_LABEL, NO_REGISTRY_FILTERS, ORG_STATUSES, REGISTRY_SEARCH_MAX,
  REVIEW_DECISIONS, SIGN_IN_TYPES, SWITCHABLE_STATUSES, USERS_TABS,
  accountChangePath, accountStatus, accountTarget, adminAccountApplied, appointmentDecision, appointmentNotDecidedText, appointmentOutcome,
  approvedAppointmentText, changeOutcome, emailUnavailableText, filterHistory, foldRevocations, isEmailTaken, isEmailUnavailable, recheckOutcome,
  reviewApplied, reviewOutcome, sentEnrolment,
  historyCounts, historyKind, holdsAdmin, lastActiveAdmin, matchesAdminSearch, nameApplied, namesActors, noActiveAdmin, readRegistryFilters, readUsersTab,
  registryQuery, staffAccountChangeable, staffAccountStatus, staffNames, statusApplied, targetStatus, withRegistryFilters,
} from "./platformAdmin.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PLATFORM = read("app/routers/platform.py");
const CORE = read("app/routers/core.py");
const SECURITY = read("app/security.py");
const ACCOUNTS = read("app/accounts.py");

/** The source of a top-level Python block starting at `marker` (a class, a def, or a decorator and its def): its header,
 *  which may span lines until its brackets close, and its indented body. */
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
const params = (o) => new URLSearchParams(o);

/* ------------------------------------------------------------------------------------------------- backend drift */
test("the statuses match the registry's own list and the status-change body", () => {
  assert.deepEqual([...PLATFORM.match(/^STATUSES = \(([^)]*)\)/m)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [...ORG_STATUSES]);
  assert.deepEqual([...PLATFORM.match(/^StatusFilter = Literal\[([^\]]*)\]/m)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [...ORG_STATUSES]);
  const statusIn = block(PLATFORM, "class StatusIn(BaseModel):");
  assert.deepEqual([...statusIn.match(/status: Literal\[([^\]]*)\]/)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [...SWITCHABLE_STATUSES]);
  assert.match(statusIn, /reason: str = Field\(min_length=3, max_length=500\)/);
});

test("the review decides only a pending organisation, with the decisions and reason the API takes", () => {
  const reviewIn = block(PLATFORM, "class ReviewIn(BaseModel):");
  assert.deepEqual([...reviewIn.match(/decision: Literal\[([^\]]*)\]/)[1].matchAll(/"(\w+)"/g)].map((m) => m[1]), [...REVIEW_DECISIONS]);
  assert.match(reviewIn, /reason: str = Field\(min_length=3, max_length=500\)/);
  const review = block(PLATFORM, '@router.post("/organisations/{tenant_id}/review")');
  assert.match(review, /if t\.status != ORG_PENDING_REVIEW:\n\s+raise HTTPException\(409/);
  assert.match(review, /ORG_ACTIVE if approve else ORG_REJECTED/);
  assert.equal(reviewOutcome("APPROVE"), "ACTIVE");
  assert.equal(reviewOutcome("REJECT"), "REJECTED");
  assert.equal(reviewApplied({ status: "REJECTED" }, "REJECT"), true);
  assert.equal(reviewApplied({ status: "PENDING_REVIEW" }, "APPROVE"), false);
  // Suspend and reactivate refuse a pending or rejected organisation: only the review decides it.
  const status = block(PLATFORM, '@router.post("/organisations/{tenant_id}/status")');
  assert.match(status, /if t\.status == ORG_PENDING_REVIEW:.*\n\s+raise HTTPException\(409, AWAITING_REVIEW\)/);
  assert.match(status, /if t\.status == ORG_REJECTED:\n\s+raise HTTPException\(409, REJECTED_FINAL\)/);
});

test("the registry filters are the list route's own: status and a 1-100 character q", () => {
  const list = block(PLATFORM, '@router.get("/organisations")');
  assert.match(list, /status: StatusFilter \| None = None/);
  const q = list.match(/q: str \| None = Query\(None, min_length=(\d+), max_length=(\d+)\)/);
  assert.ok(q, "q is a bounded query parameter");
  assert.equal(Number(q[1]), 1);
  assert.equal(Number(q[2]), REGISTRY_SEARCH_MAX);
});

test("every registry route is the Super Admin's only (manage_organisations, a human platform principal)", () => {
  assert.match(PLATFORM, /^SUPER_ADMIN_ONLY = authorize\("manage_organisations", human=True, platform=True\)$/m);
  // Security review D2: every write also needs a WebAuthn confirmation of that one action on that one target.
  assert.match(PLATFORM, /^    return authorize\("manage_organisations", human=True, platform=True, step_up=action, step_up_subject=subject,\n\s+step_up_label=label, step_up_shows=shows\)$/m);
  const routes = [...PLATFORM.matchAll(/^@router\.(get|post|patch)\("([^"]+)"/gm)].map((m) => [`${m[1].toUpperCase()} ${m[2]}`, m[0]]);
  const GUARD = {
    "GET /organisations": "SUPER_ADMIN_ONLY",
    "GET /organisations/{tenant_id}": "SUPER_ADMIN_ONLY",
    "POST /organisations": "CREATE_ORGANISATION",
    "PATCH /organisations/{tenant_id}": "EDIT_ORGANISATION",
    "POST /organisations/{tenant_id}/status": "SET_ORGANISATION_STATUS",
    "POST /organisations/{tenant_id}/review": "REVIEW_ORGANISATION",
    "POST /organisations/{tenant_id}/admins": "APPOINT_ADMIN",
    "POST /organisations/{tenant_id}/admin-appointments/{appointment_id}/approve": "APPROVE_APPOINTMENT",
    "POST /organisations/{tenant_id}/admin-appointments/{appointment_id}/reject": "REJECT_APPOINTMENT",
    "POST /principals/{principal_id}/deactivate": "DEACTIVATE_PRINCIPAL",
    "POST /principals/{principal_id}/reactivate": "REACTIVATE_PRINCIPAL",
    "POST /organisations/{tenant_id}/admins/{actor_id}/revoke": "SUPER_ADMIN_STEPPED_UP",
  };
  assert.deepEqual(routes.map(([r]) => r), Object.keys(GUARD));
  for (const [route, decorator] of routes) {
    const guard = block(PLATFORM, decorator).match(/ctx: Ctx = Depends\((\w+)\)/);
    assert.ok(guard, `${route} takes the request's Ctx`);
    assert.equal(guard[1], GUARD[route], route);
    if (route.startsWith("GET ")) continue;
    // Each write's guard confirms its own action, on the target its path names.
    const param = route.match(/\{(\w+)\}(?:\/(?:approve|reject|revoke|status|review|admins|deactivate|reactivate))?$/)?.[1];
    // _confirmed(action, subject parameter or None, what the person is shown, the body values shown ...)
    const def = PLATFORM.match(new RegExp(`^${GUARD[route]} = _confirmed\\(\\s*"([a-z_.]+)",\\s*(?:"(\\w+)"|None),\\s*"([^"]+)"`, "m"));
    assert.ok(def, `${GUARD[route]} is a confirmed guard`);
    assert.equal(def[2], param, `${route}: confirmed on {${param}}`);
    assert.match(def[3], /^[A-Z][^.]+$/, `${route}: says in words what is confirmed`);
  }
  const actions = [...PLATFORM.matchAll(/^\w+ = _confirmed\(\s*"([a-z_.]+)"/gm)].map((m) => m[1]);
  assert.equal(new Set(actions).size, actions.length, "one action per write");
  // The role holds that one permission, so nothing else on the platform is served to it.
  assert.match(SECURITY, /"SUPER_ADMIN": \{"manage_organisations"\}/);
});

test("a status change to the status already held is a 409, and a rename never is", () => {
  const status = block(PLATFORM, '@router.post("/organisations/{tenant_id}/status")');
  assert.match(status, /if body\.status == t\.status:\n\s+raise HTTPException\(409/);
  assert.match(status, /return _detail\(ctx, t\)/, "the answer is the updated record");
  const edit = block(PLATFORM, '@router.patch("/organisations/{tenant_id}")');
  assert.doesNotMatch(edit, /HTTPException/);
  assert.match(edit, /if new_name != t\.legal_name:/, "the same name again changes and records nothing, so a retry is harmless");
  assert.match(edit, /return _detail\(ctx, t\)/);
});

test("reading a record again is recorded in that organisation's audit trail (so a re-check is made once, not polled)", () => {
  const get = block(PLATFORM, '@router.get("/organisations/{tenant_id}")');
  assert.match(get, /action="platform\.organisation_viewed"/);
  assert.match(get, /tenant_id=tenant_id/);
});

test("the history lists exactly the actions the kinds name, and every action written for an organisation has a kind", () => {
  const detail = block(PLATFORM, "def _detail(ctx: Ctx, t: Tenant) -> dict:");
  assert.match(detail, /AuditEvent\.action\.like\("organisation\.%"\)/);
  assert.match(detail, /AuditEvent\.action == "account\.bootstrap_created"/);
  assert.match(detail, /\.limit\(50\)/);
  assert.match(detail, /"actor_id": e\.actor_id/);
  const written = new Set([...PLATFORM.matchAll(/action="(organisation\.\w+)"/g)].map((m) => m[1]));
  assert.ok(written.size >= 4);
  for (const a of written) assert.notEqual(historyKind(a), "other", `${a} has a history kind`);
  assert.match(ACCOUNTS, /action="account\.bootstrap_created"/);
  assert.equal(historyKind("account.bootstrap_created"), "bootstrap");
  assert.equal(historyKind("platform.organisation_viewed"), "other");  // not listed by _detail, but shown as recorded if it ever is
});

test("the staff directory is served to the Super Admin, lists tenant-less accounts only, and records nothing", () => {
  assert.match(SECURITY, /^PLATFORM_READERS = \("manage_organisations", "certify_connectors"\)$/m);
  const actors = block(CORE, '@router.get("/actors")');
  assert.match(actors, /Depends\(authorize\([^)]*\*PLATFORM_READERS/);
  assert.match(actors, /else Actor\.tenant_id\.is_\(None\)/);
  assert.doesNotMatch(actors, /\baudit\(/, "a directory read writes no audit record");
  // Each row carries the actor's own columns (actor_id, display_name, tenant_id): every row, whole list or page (T3), is
  // made by _actor_items from the org_actor row itself.
  assert.match(actors, /return _actor_items\(db, \[a for a in db\.execute\(query\)\.scalars\(\) if holders is None or a\.actor_id in holders\]\)/);
  assert.match(actors, /lambda page: _actor_items\(db, \[a for a, _ in page\]\)/);
  assert.match(block(CORE, "def _actor_items("), /d = to_dict\(a\)/, "each row carries the actor's own columns (actor_id, display_name, tenant_id)");
  assert.doesNotMatch(block(CORE, "def _actor_items("), /\baudit\(/, "a directory read writes no audit record");
});

/* ------------------------------------------------------------------------------------------------------- helpers */
test("registry filters from an address: blank and unknown values are left out, long searches are cut", () => {
  assert.deepEqual(readRegistryFilters(params({})), NO_REGISTRY_FILTERS);
  assert.deepEqual(readRegistryFilters(params({ q: "  Acme  ", status: "SUSPENDED" })), { q: "Acme", status: "SUSPENDED" });
  assert.deepEqual(readRegistryFilters(params({ q: "   ", status: "suspended" })), NO_REGISTRY_FILTERS);
  assert.deepEqual(readRegistryFilters(params({ status: "DELETED" })), NO_REGISTRY_FILTERS);
  assert.equal(readRegistryFilters(params({ q: "x".repeat(150) })).q.length, REGISTRY_SEARCH_MAX);
  assert.equal(readRegistryFilters(params({ q: `${"y".repeat(99)}  z` })).q, "y".repeat(99), "no trailing space after the cut");
});

test("one view has one address, and other parameters are kept", () => {
  assert.equal(registryQuery(NO_REGISTRY_FILTERS), "");
  assert.equal(registryQuery({ status: "ACTIVE", q: "Bank & Co" }), "q=Bank+%26+Co&status=ACTIVE");
  assert.equal(withRegistryFilters("?status=ACTIVE&demo-state=x", { q: "a", status: "" }), "demo-state=x&q=a");
  assert.equal(withRegistryFilters("q=old", NO_REGISTRY_FILTERS), "");
  // Round trip.
  const f = { q: "Zoiko Group", status: "SUSPENDED" };
  assert.deepEqual(readRegistryFilters(params(registryQuery(f))), f);
});

test("history kinds, counts and filters", () => {
  const ev = [
    { action: "organisation.status_changed", actor_id: "sa" },
    { action: "organisation.admin_appointed", actor_id: "sa" },
    { action: "organisation.status_changed", actor_id: "sa" },
    { action: "organisation.created", actor_id: "sa" },
    { action: "account.bootstrap_created", actor_id: null },
    { action: "something.new", actor_id: null },
  ];
  const counts = historyCounts(ev);
  assert.deepEqual([...counts], [["status", 2], ["admin", 1], ["created", 1], ["bootstrap", 1], ["other", 1]]);
  assert.ok(!counts.has("renamed"), "a kind with no entries is not offered");
  assert.deepEqual(filterHistory(ev, "status").map((e) => e.action), ["organisation.status_changed", "organisation.status_changed"]);
  assert.equal(filterHistory(ev, "").length, ev.length);
  assert.notEqual(filterHistory(ev, ""), ev, "a copy, never the record's own array");
  for (const k of HISTORY_KINDS) assert.ok(HISTORY_KIND_LABEL[k], `${k} has a label`);
  assert.equal(namesActors(ev), true);
  assert.equal(namesActors([{ actor_id: null }]), false);
});

test("staff names keep tenant-less rows with an ID and a name only", () => {
  const names = staffNames([
    { actor_id: "sa-1", display_name: " Super Admin ", tenant_id: null },
    { actor_id: "c-1", display_name: "Content Analyst" },
    { actor_id: "org-1", display_name: "Org person", tenant_id: "t-1" },
    { actor_id: "", display_name: "No id", tenant_id: null },
    { actor_id: "x", display_name: "  ", tenant_id: null },
    null, "text", 7,
  ]);
  assert.deepEqual([...names], [["sa-1", "Super Admin"], ["c-1", "Content Analyst"]]);
  assert.equal(staffNames({ not: "a list" }).size, 0);
  assert.equal(staffNames(null).size, 0);
});

test("change outcomes: no answer or a server fault may have saved; 409 is stale; other answers refused", () => {
  assert.equal(changeOutcome(new TypeError("Failed to fetch")), "unknown");
  assert.equal(changeOutcome({ status: 0 }), "unknown");
  assert.equal(changeOutcome({ status: 500 }), "unknown");
  assert.equal(changeOutcome({ status: 503 }), "unknown");
  assert.equal(changeOutcome({ status: 409 }), "stale");
  for (const s of [400, 401, 403, 404, 422, 429]) assert.equal(changeOutcome({ status: s }), "refused", String(s));
  assert.equal(changeOutcome(new Error("other")), "refused");
  assert.equal(changeOutcome(null), "refused");
});

test("applied checks and the status a change asks for", () => {
  assert.equal(targetStatus("ACTIVE"), "SUSPENDED");
  assert.equal(targetStatus("SUSPENDED"), "ACTIVE");
  assert.equal(statusApplied({ status: "SUSPENDED" }, "SUSPENDED"), true);
  assert.equal(statusApplied({ status: "ACTIVE" }, "SUSPENDED"), false);
  assert.equal(nameApplied({ legal_name: "New Name" }, "  New Name "), true);
  assert.equal(nameApplied({ legal_name: "Old" }, "New Name"), false);
});

test("Users & Roles tabs from an address", () => {
  assert.deepEqual([...USERS_TABS], ["access", "staff", "admins", "roles"]);
  assert.equal(readUsersTab("staff"), "staff");
  assert.equal(readUsersTab("admins"), "admins");
  assert.equal(readUsersTab(null), "access");
  assert.equal(readUsersTab("ADMINS"), "access");
  assert.equal(readUsersTab("toString"), "access");
});

test("the Organisation Admins search matches organisation names, IDs and admins' names and emails", () => {
  const org = { legal_name: "Acme Bank plc", tenant_id: "t-123", admins: [{ display_name: "Priya Shah", email: "priya@acme.example" }, { display_name: "No Email", email: null }] };
  for (const t of ["", "  ", "acme", "BANK", "t-12", "priya", "ACME.EXAMPLE", "no email"]) assert.equal(matchesAdminSearch(org, t), true, t);
  for (const t of ["zoiko", "bob@", "t-999"]) assert.equal(matchesAdminSearch(org, t), false, t);
  assert.equal(matchesAdminSearch({ ...org, admins: [] }, "priya"), false);
});

test("removing an Organisation Admin: the record shows it as made once it no longer lists them (SA5 BE-01)", () => {
  const org = { status: "ACTIVE", admins: [{ actor_id: "a1" }, { actor_id: "a2" }] };
  assert.equal(holdsAdmin(org, "a1"), true);
  assert.equal(holdsAdmin({ admins: [{ actor_id: "a2" }] }, "a1"), false);
  assert.equal(holdsAdmin({ admins: [] }, "a1"), false);
  // The revoke route answers with the organisation's record, as GET /platform/organisations/{id} does, plus what it did.
  const revoke = block(PLATFORM, '@router.post("/organisations/{tenant_id}/admins/{actor_id}/revoke")');
  assert.match(revoke, /view = _detail\(ctx, _load\(ctx, tenant_id\)\)\n\s+view\["revocation"\] = out\n\s+return view/);
  const service = block(PLATFORM, "def revoke_org_admin(");
  assert.match(service, /"sessions_revoked": revoked/);
  assert.match(service, /if not 3 <= len\(reason\) <= 500:/, "a reason of 3 to 500 characters, as the dialog asks");
  assert.match(service, /raise HTTPException\(404, "Organisation Admin not found"\)/, "a role no longer held is refused, so a retry removes nothing twice");
  assert.match(service, /action="organisation\.admin_revoked"/);
  assert.equal(historyKind("organisation.admin_revoked"), "admin");
});

test("the last active Organisation Admin of an active organisation: the server's rule, and the page's warning", () => {
  const keep = block(PLATFORM, "def _keep_an_admin(");
  assert.match(keep, /if t\.status != "ACTIVE":\n\s+return/, "only an ACTIVE organisation must keep one");
  assert.match(keep, /raise HTTPException\(409, LAST_ADMIN\)/);
  assert.match(block(PLATFORM, "def _has_active_admin("), /Actor\.status == ACCOUNT_ACTIVE/, "only an ACTIVE account counts");
  assert.match(PLATFORM, /"status": a\.status\}/, "the record gives each admin's account status");
  const org = (status, ...admins) => ({ status, admins: admins.map(([actor_id, s]) => ({ actor_id, status: s })) });
  assert.equal(lastActiveAdmin(org("ACTIVE", ["a1", "ACTIVE"]), "a1"), true);
  assert.equal(lastActiveAdmin(org("ACTIVE", ["a1", "ACTIVE"], ["a2", "ACTIVE"]), "a1"), false);
  assert.equal(lastActiveAdmin(org("ACTIVE", ["a1", "ACTIVE"], ["a2", "DEACTIVATED"]), "a1"), true, "a deactivated admin does not count");
  assert.equal(lastActiveAdmin(org("ACTIVE", ["a1", "DEACTIVATED"], ["a2", "ACTIVE"]), "a1"), false);
  assert.equal(lastActiveAdmin(org("ACTIVE", ["a1", "ACTIVE"], ["a2", undefined]), "a1"), false, "no status given: the server judges");
  assert.equal(lastActiveAdmin(org("SUSPENDED", ["a1", "ACTIVE"]), "a1"), false, "a suspended organisation may lose its last admin");
});

/* ------------------------------------------------------------------------------ account status (SA5 BE-02) */
const MODELS = read("app/models.py");
const AUTH = read("app/auth.py");
const IAM = read("app/iam.py");
const MIGRATION_0015 = read("migrations/versions/0015_org_actor_account_status.py");
const fe = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
// The code and its text, not its comments (which may name what they describe).
const codeOf = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");

test("BE-02: the account statuses are the database's and the model's", () => {
  assert.match(MODELS, /^ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED = "ACTIVE", "DEACTIVATED"$/m);
  assert.match(MIGRATION_0015, /status IN \('ACTIVE', 'DEACTIVATED'\)/);
  assert.deepEqual([...ACCOUNT_STATUSES], ["ACTIVE", "DEACTIVATED"]);
});

test("BE-02: one route pair serves admins and staff, each change key-confirmed, with a 3-500 character reason", () => {
  assert.match(PLATFORM, /^router = APIRouter\(prefix="\/platform"\)$/m);
  for (const [target, verb] of [["DEACTIVATED", "deactivate"], ["ACTIVE", "reactivate"]]) {
    const route = block(PLATFORM, `@router.post("/principals/{principal_id}/${verb}")`);
    assert.match(route, new RegExp(`body: AccountStatusIn, ctx: Ctx = Depends\\(${verb.toUpperCase()}_PRINCIPAL\\)`), verb);
    assert.match(route, /if tenant_id is None:\n\s+return _set_staff_status\(/, `${verb}: a staff account answers the account`);
    assert.match(route, /return _detail\(ctx, t\)/, `${verb}: an Organisation Admin answers the organisation's record`);
    assert.equal(accountChangePath("p-1", target), `/platform/principals/p-1/${verb}`);
  }
  assert.equal(accountChangePath("a/b c", "DEACTIVATED"), "/platform/principals/a%2Fb%20c/deactivate", "the ID is one path segment");
  const body = block(PLATFORM, "class AccountStatusIn(BaseModel):");
  assert.match(body, /extra="forbid", str_strip_whitespace=True/);
  assert.match(body, /reason: str = Field\(min_length=3, max_length=500\)/, "the dialog asks for 3 to 500 characters, trimmed");
  // The staff answer: the fields the Users & Roles list takes.
  const staff = block(PLATFORM, "def _set_staff_status(");
  assert.match(staff, /view = \{"principal_id": p\.actor_id, "display_name": p\.display_name, "actor_type": p\.actor_type,\n\s+"tenant_id": p\.tenant_id, "status": p\.status, "sessions_revoked": revoked\}/);
});

test("BE-02: a repeated change is a 409 that writes nothing, so a retry or a re-check is safe", () => {
  const service = block(IAM, "def set_account_status(");
  assert.match(service, /if prior == status:\n\s+raise HTTPException\(409, f"Account is already \{status\}"\)/);
  assert.match(service, /end_sessions\(db, principal\.actor_id\) if status == ACCOUNT_DEACTIVATED else 0/, "deactivation ends every session");
  assert.match(service, /action="account\.deactivated" if status == ACCOUNT_DEACTIVATED else "account\.reactivated"/);
  assert.equal(changeOutcome({ status: 409 }), "stale", "a 409 is checked by reading the account again");
  assert.equal(changeOutcome({ status: 0 }), "unknown");
  assert.equal(changeOutcome({ status: 503 }), "unknown");
  assert.equal(changeOutcome({ status: 422 }), "refused");
});

test("BE-02: which staff accounts the Super Admin may change: people only, never their own", () => {
  assert.match(AUTH, /^INTERACTIVE_TYPES = \{"HUMAN", "EXTERNAL_AUDITOR"\}$/m);
  assert.deepEqual([...SIGN_IN_TYPES], ["HUMAN", "EXTERNAL_AUDITOR"]);
  const staff = block(PLATFORM, "def _set_staff_status(");
  assert.match(staff, /if principal_id == ctx\.actor\.actor_id:\n\s+raise ctx\.deny\("SELF_DEACTIVATION"/);
  assert.match(staff, /p\.actor_type not in INTERACTIVE_TYPES:  # people, not services\n\s+raise HTTPException\(404/);
  const row = (o) => ({ actor_id: "s1", actor_type: "HUMAN", tenant_id: null, status: "ACTIVE", ...o });
  assert.equal(staffAccountChangeable(row(), "me"), true);
  assert.equal(staffAccountChangeable(row({ status: "DEACTIVATED" }), "me"), true);
  assert.equal(staffAccountChangeable(row({ actor_type: "EXTERNAL_AUDITOR" }), "me"), true);
  assert.equal(staffAccountChangeable(row(), "s1"), false, "never one's own");
  assert.equal(staffAccountChangeable(row({ actor_type: "SERVICE" }), "me"), false);
  assert.equal(staffAccountChangeable(row({ actor_type: "AGENT" }), "me"), false);
  assert.equal(staffAccountChangeable(row({ tenant_id: "t1" }), "me"), false, "an organisation's account is not a staff account");
  assert.equal(staffAccountChangeable(row({ status: undefined }), "me"), false, "no status reported: no change offered");
  assert.equal(staffAccountChangeable(row({ status: "LOCKED" }), "me"), false);
  assert.equal(staffAccountChangeable(row(), undefined), true);
});

test("BE-02: the status the page shows comes from the record or the staff directory", () => {
  assert.match(PLATFORM, /"email": a\.email,\n\s+"status": a\.status\}/, "the record's admins carry their account status");
  // Every row, whole list or page (T3), is made by _actor_items, which serialises every column, status included.
  assert.equal(block(CORE, '@router.get("/actors")').match(/_actor_items\(db, /g)?.length, 2, "the whole list and a page");
  assert.match(block(CORE, "def _actor_items("), /d = to_dict\(a\)/, "the staff directory serialises every column, status included");
  assert.match(MODELS, /status: Mapped\[str\] = mapped_column\(String\(16\), default=ACCOUNT_ACTIVE/);
  assert.equal(accountStatus("ACTIVE"), "ACTIVE");
  assert.equal(accountStatus("DEACTIVATED"), "DEACTIVATED");
  for (const v of [undefined, null, "", "active", "LOCKED", 1]) assert.equal(accountStatus(v), null, String(v));
  assert.equal(accountTarget("ACTIVE"), "DEACTIVATED");
  assert.equal(accountTarget("DEACTIVATED"), "ACTIVE");
  const record = { admins: [{ actor_id: "a1", status: "DEACTIVATED" }, { actor_id: "a2", status: "ACTIVE" }] };
  assert.equal(adminAccountApplied(record, "a1", "DEACTIVATED"), true);
  assert.equal(adminAccountApplied(record, "a1", "ACTIVE"), false);
  assert.equal(adminAccountApplied(record, "a3", "ACTIVE"), false, "no longer listed: not applied");
  const rows = [{ actor_id: "s1", status: "DEACTIVATED" }, { actor_id: "s2" }];
  assert.equal(staffAccountStatus(rows, "s1"), "DEACTIVATED");
  assert.equal(staffAccountStatus(rows, "s2"), null);
  assert.equal(staffAccountStatus(rows, "s3"), null);
  assert.equal(staffAccountStatus({ detail: "x" }, "s1"), null);
});

test("BE-02 / ZA-BE02-ZA1: an organisation without an active admin is not reactivated, and the dialog says so first", () => {
  const status = block(PLATFORM, '@router.post("/organisations/{tenant_id}/status")');
  assert.match(status, /if body\.status == "ACTIVE" and not _has_active_admin\(db, t\.tenant_id\):\n\s+raise HTTPException\(409, NO_ACTIVE_ADMIN\)/);
  const org = (...s) => ({ admins: s.map((status, i) => ({ actor_id: `a${i}`, status })) });
  assert.equal(noActiveAdmin(org()), true, "no admin at all");
  assert.equal(noActiveAdmin(org("DEACTIVATED", "DEACTIVATED")), true);
  assert.equal(noActiveAdmin(org("DEACTIVATED", "ACTIVE")), false);
  assert.equal(noActiveAdmin(org(undefined)), false, "no status given: the server judges");
  // Deactivating an admin is held back by the same last-active-admin rule as a removal.
  const deactivate = block(PLATFORM, '@router.post("/principals/{principal_id}/deactivate")');
  assert.match(deactivate, /if p\.status == ACCOUNT_ACTIVE:\n\s+_keep_an_admin\(ctx\.db, t, p\.actor_id\)/);
  const page = fe("app/organisations/[id]/page.tsx");
  assert.match(page, /const withoutAdmin = !suspending && noActiveAdmin\(org\);/);
  assert.match(page, /&& !withoutAdmin;/, "the reactivation cannot be sent while the record shows no active admin");
  assert.match(page, /const blocked = deactivating && lastActiveAdmin\(org, admin\.actor_id\)/);
});

test("BE-02: the dialog leaves the key confirmation to lib/api.ts and is used for admins and staff alike", () => {
  const dialog = fe("components/AccountStatus.tsx");
  // Security review D2: lib/api.ts asks the key for this very change and sends it again; the dialog shows no panel of its own.
  assert.doesNotMatch(codeOf(dialog), /StepUpPanel|isStepUpRequired/);
  assert.match(dialog, /working \? "Confirm with your security key…"/, "while the change is sent, the person is asked for their key");
  assert.match(dialog, /if \(outcome === "refused" && status !== 404\) \{ setProblem\(\{ kind: "refused", error: err \}\); return; \}/,
    "a 409, a 404 or an unknown outcome is checked by one fresh read");
  assert.match(dialog, /if \(busy\.current\) return;/, "a second submit while one is under way is ignored");
  const shown = dialog.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");  // the code and its text, not its comments
  assert.doesNotMatch(shown, /\brole|TENANT_OWNER/i, "what deactivation does to roles is an open decision (A9): the dialog says nothing either way");
  const page = fe("app/organisations/[id]/page.tsx");
  const users = fe("components/PlatformUsers.tsx");
  for (const [name, src] of [["organisation record", page], ["Users & Roles", users]]) {
    assert.match(src, /<ChangeAccountStatus<\w+>/, name);
    // T6: named for the security-key confirmation by the account's name, not its ID (a client-side option, never sent).
    assert.match(src, /api<\w+>\(accountChangePath\((\w+)\.actor_id, target\), \{ method: "POST", json: \{ reason \}, confirmSubject: \{ id: \1\.actor_id, name \} \}\)/, name);
    assert.doesNotMatch(src, /\/principals\/\$\{[^}]*\}\/(de|re)activate/, `${name}: the address is built in one place (accountChangePath)`);
  }
  assert.match(users, /staffAccountChangeable\(r, me\.actor_id\)/, "the list offers no change for one's own account");
  assert.match(users, /api<unknown>\("\/actors", \{ fresh: true \}\)/, "the staff re-check reads the directory, which writes no audit record");
});

test("BE-01 / BE-02: every account or role action the record's history can hold has a label, not a raw code", () => {
  const shared = PLATFORM.match(/^SHARED_ADMIN_ACTIONS = \(([^)]*)\)$/m);
  assert.ok(shared, "the record's history includes the actions it shares with the organisation's own administration");
  const actions = [...shared[1].matchAll(/"([a-z_.]+)"/g)].map((m) => m[1]);
  assert.deepEqual(actions.sort(), ["account.deactivated", "account.reactivated", "role.revoked"]);
  const page = fe("app/organisations/[id]/page.tsx");
  const labels = page.match(/const EVENT_LABEL: Record<string, string> = \{([\s\S]*?)\n\};/);
  assert.ok(labels, "the history's label map");
  for (const a of actions) assert.match(labels[1], new RegExp(`"${a.replace(/\./g, "\.")}": "[^"]+"`), a);
});

/* ---------------------------------------------------------- SA5 contract fixes (T1): refusals, keys, history */
const REGISTRATION = read("app/registration.py");
const RETRY = read("app/engines/platform_retry.py");
const PLATFORM_CORE = read("app/platform.py");
const UNAVAILABLE = { status: 503, detail: { error: "EMAIL_UNAVAILABLE", message: "Email can't be sent right now, so this step isn't available. Try again later or contact support." } };

test("EMAIL_UNAVAILABLE: the server refuses before it writes anything, so the outcome is never in doubt", () => {
  assert.match(block(REGISTRATION, "def _require_mail("), /raise HTTPException\(503, \{"error": "EMAIL_UNAVAILABLE",/);
  assert.equal(EMAIL_UNAVAILABLE, "EMAIL_UNAVAILABLE");
  assert.ok(REGISTRATION.replace(/"\s*\n\s*"/g, "").includes(`"message": "${UNAVAILABLE.detail.message}"`), "the fixture's message is the server's");
  // Create Organisation, Appoint Admin and Approve Appointment each check first: before the email check and any write.
  for (const [marker, write] of [
    ['@router.post("/organisations", status_code=201)', "provision_organisation("],
    ['@router.post("/organisations/{tenant_id}/admins", status_code=201)', "_appoint_admin("],
    ['@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve")', "_appoint_admin("],
  ]) {
    const route = block(PLATFORM, marker);
    const check = route.indexOf("_require_mail()");
    assert.ok(check > 0, `${marker} checks that email can be sent`);
    assert.ok(check < route.indexOf("_email_taken("), `${marker}: before the email address check`);
    assert.ok(check < route.indexOf(write), `${marker}: before ${write}`);
  }
  // A failed request leaves no Idempotency-Key record, so trying again runs again (it is never "in progress").
  assert.match(RETRY, /The record is written in the action's own transaction: a failed request leaves none and its retry runs again\./);

  assert.equal(isEmailUnavailable(UNAVAILABLE), true);
  assert.equal(changeOutcome(UNAVAILABLE), "refused", "not an unknown outcome: nothing is read again as if it may have been saved");
  assert.equal(changeOutcome({ status: 503 }), "unknown", "any other 503 may still hide a saved change");
  assert.equal(changeOutcome({ status: 503, detail: { error: "OTHER" } }), "unknown");
  assert.equal(isEmailUnavailable({ status: 500, detail: { error: "EMAIL_UNAVAILABLE" } }), false);
  assert.equal(isEmailUnavailable({ status: 503, detail: "EMAIL_UNAVAILABLE" }), false);
  assert.equal(emailUnavailableText(UNAVAILABLE), `${UNAVAILABLE.detail.message} Nothing was saved.`, "the server's own message");
  assert.match(emailUnavailableText({ status: 503, detail: { error: "EMAIL_UNAVAILABLE" } }), /^Email can't be sent right now\b.* Nothing was saved\.$/);
  for (const e of [{ status: 503 }, { status: 409, detail: EMAIL_TAKEN }, null, new TypeError("Failed to fetch")]) assert.equal(emailUnavailableText(e), null);
});

test("EMAIL_TAKEN: a refusal of the address, never a sign that the organisation's record changed", () => {
  assert.match(PLATFORM, /^EMAIL_TAKEN = "An account with this email already exists"$/m);
  assert.equal(EMAIL_TAKEN, "An account with this email already exists");
  const approve = block(PLATFORM, '@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve")');
  assert.match(approve, /if _email_taken\(db, a\.email\):\n\s+raise HTTPException\(409, EMAIL_TAKEN\)/);
  assert.ok(approve.indexOf("_email_taken(") < approve.indexOf("_appoint_admin("), "refused before the account is created");
  const taken = { status: 409, detail: EMAIL_TAKEN };
  assert.equal(isEmailTaken(taken), true);
  assert.equal(changeOutcome(taken), "refused");
  assert.equal(isEmailTaken({ status: 400, detail: EMAIL_TAKEN }), false);
  assert.equal(isEmailTaken({ status: 409, detail: { error: "APPOINTMENT_DECIDED" } }), false);
  // Every other 409 is still checked by one fresh read (a decided or expired appointment, a status already held …).
  assert.equal(changeOutcome({ status: 409, detail: { error: "APPOINTMENT_DECIDED", message: "This appointment has been decided." } }), "stale");
  assert.equal(changeOutcome({ status: 409, detail: "Account is already DEACTIVATED" }), "stale");
});

test("the record's dialogs show a refusal as one: Create Organisation, Appoint Admin and every registry change", () => {
  const admin = fe("components/PlatformAdmin.tsx");
  const page = fe("app/organisations/[id]/page.tsx");
  // One text for a refusal: a key refusal, EMAIL_UNAVAILABLE's own message, or the server's explanation (EMAIL_TAKEN's).
  assert.match(admin, /export function refusalText\(e: unknown\): string \{\n\s+return retryRefusalText\(e\) \?\? emailUnavailableText\(e\) \?\? errText\(e\);\n\}/);
  // EMAIL_UNAVAILABLE is not an unknown outcome: no "may have been created / appointed" warning, no re-read.
  assert.match(admin, /export function outcomeUnknown\(e: unknown\): boolean \{\n\s+if \(isEmailUnavailable\(e\)\) return false;/);
  assert.match(admin, /\) : <Alert tone="critical" live="assertive">\{refusalText\(a\.error\)\}<\/Alert>\)\}/, "Create Organisation");
  assert.match(page, /\) : <Alert tone="critical" live="assertive">\{refusalText\(a\.error\)\}<\/Alert>\)\}/, "Appoint Organisation Admin");
  assert.match(page, /if \(problem\.kind === "refused"\) return <Alert tone="critical" live="assertive">\{refusalText\(problem\.error\)\}<\/Alert>;/,
    "rename, status, review and appointment decisions");
  assert.doesNotMatch(codeOf(admin) + codeOf(page), /retryRefusalText\(a\.error\) \?\? errText/);
  // Approve Appointment goes through the shared change hook, so it takes the same refusal handling.
  const decide = page.slice(page.indexOf("function DecideAppointment("));
  assert.match(decide, /const c = useRegistryChange\(props\);/);
  assert.match(decide, /\{c\.problem && <ChangeProblemAlert problem=\{c\.problem\} \/>\}/);
});

test("SA5 BE-04: an Idempotency-Key refusal of a rename or status change is shown as such, never as a changed record", () => {
  const page = fe("app/organisations/[id]/page.tsx");
  const hook = page.slice(page.indexOf("function useRegistryChange("), page.indexOf("function ChangeProblemAlert("));
  const keyCheck = hook.indexOf("if (retryRefusalText(err) !== null) { registry.invalidate({ inProgress: isRetryInProgress(err) }); setProblem({ kind: \"refused\", error: err }); return; }");
  assert.ok(keyCheck > 0, "the hook tells a key refusal apart");
  assert.ok(keyCheck < hook.indexOf("const outcome = changeOutcome(err);"), "before a 409 is taken as a changed record");
  // Both dialogs send a key, and the comments no longer say these endpoints take none.
  for (const name of ["EditName", "ChangeStatus"]) {
    const dialog = page.slice(page.indexOf(`function ${name}(`), page.indexOf("\n}\n", page.indexOf(`function ${name}(`)));
    assert.match(dialog, /const c = useRegistryChange\(props\);/, name);
    assert.match(dialog, /headers: keys\.headersFor\(\{ org: org\.tenant_id, \.\.\.json \}\)/, name);
  }
  assert.doesNotMatch(page, /Neither endpoint takes an idempotency key/);
  assert.match(page, /A rename and a status change carry an Idempotency-Key/);
  for (const op of ["RENAME", "STATUS"]) assert.match(RETRY, new RegExp(`^${op} = "platform\\.organisation\\.${op.toLowerCase()}"$`, "m"));
});

test("BE-01 / BE-02: the shared account and role actions have kinds of their own, not 'other'", () => {
  assert.equal(historyKind("role.revoked"), "admin");
  assert.equal(historyKind("account.deactivated"), "account");
  assert.equal(historyKind("account.reactivated"), "account");
  const shared = PLATFORM.match(/^SHARED_ADMIN_ACTIONS = \(([^)]*)\)$/m);
  for (const a of [...shared[1].matchAll(/"([a-z_.]+)"/g)].map((m) => m[1])) assert.notEqual(historyKind(a), "other", a);
  assert.ok(HISTORY_KINDS.includes("account") && HISTORY_KIND_LABEL.account, "the filter offers account changes, labelled");
  assert.deepEqual([...historyCounts([{ action: "account.deactivated" }, { action: "account.reactivated" }, { action: "role.revoked" }])],
    [["admin", 1], ["account", 2]]);
});

test("BE-01: one removal writes role.revoked record(s), then organisation.admin_revoked, in the forms foldRevocations reads", () => {
  assert.match(ACCOUNTS, /^ORG_ADMIN_ROLE = "TENANT_OWNER"$/m);
  const service = block(PLATFORM, "def revoke_org_admin(");
  const close = service.indexOf("close_assignment(db, a, actor=ctx.actor, reason=reason, authority=list(ctx.authority))");
  const removal = service.indexOf('audit(db, action="organisation.admin_revoked"');
  assert.ok(close > 0 && removal > close, "the role records first, then the removal's own, by the same actor");
  assert.match(service, /for a in held:\n\s+close_assignment\(/, "one role record per assignment closed");
  assert.match(service, /actor=ctx\.actor,\n\s+tenant_id=tenant_id, prior=ORG_ADMIN_ROLE, new="REVOKED",\n\s+reason=f"\{reason\} \(\{revoked\} session\(s\) revoked\); session \{db\.info\.get\('auth_session_id'\)\}"\[:2000\]\)/);
  const closeFn = block(IAM, "def close_assignment(");
  assert.match(closeFn, /audit\(db, action="role\.revoked", object_type="RoleAssignment", object_id=a\.assignment_id, actor=actor,/);
  assert.match(closeFn, /reason=\(f"\{a\.role_code\} for \{a\.principal_id\} at \{a\.scope_type\} \{a\.scope_id\}; grantor authority "\n\s+f"\{','\.join\(authority\)\}; policy \{AUTHZ_POLICY_VERSION\}; \{a\.revoke_reason\}"\)\[:2000\]\)/);
  assert.match(closeFn, /a\.revoke_reason, a\.revoked_record_seq = \(\n\s+REVOKED, now, actor\.actor_id, reason\.strip\(\), seq\)/, "the role record ends with the removal's reason");
  // One locked counter numbers every record, so one transaction's records are consecutive, with no other change between.
  assert.match(block(PLATFORM_CORE, "def next_record_seq("), /\.values\(current_seq=RecordSequence\.current_seq \+ 1\)/);
  assert.equal([...PLATFORM.matchAll(/\bclose_assignment\(/g)].length, 1, "the platform routes revoke a role only in a removal");
});

test("foldRevocations: a removal is one entry carrying its role records; any other record stays an entry of its own", () => {
  const ev = (seq, action, actor, reason) => ({ action, actor_id: actor, prior_state: null, new_state: null, reason, recorded_at: "2026-12-15T10:00:00Z", record_seq: seq });
  const why = "Left the company";
  const removal = (seq, actor = "sa-1", reason = why) => ev(seq, "organisation.admin_revoked", actor, `${reason} (1 session(s) revoked); session s-9`);
  const role = (seq, actor = "sa-1", reason = why, who = "adm-1") =>
    ev(seq, "role.revoked", actor, `TENANT_OWNER for ${who} at TENANT t-1; grantor authority manage_organisations; policy ZA-AUTHZ-1; ${reason}`);

  const one = foldRevocations([removal(11), role(10), ev(5, "organisation.created", "sa-1", null)]);
  assert.deepEqual(one.map((e) => e.record_seq), [11, 5], "newest first, one entry per change");
  assert.deepEqual(one[0].revocations.map((r) => r.record_seq), [10]);
  assert.equal(one[1].revocations, undefined);
  assert.deepEqual([...historyCounts(one)], [["admin", 1], ["created", 1]], "a removal is counted once");
  assert.equal(filterHistory(one, "admin").length, 1);

  const two = foldRevocations([removal(12), role(11), role(10)]);
  assert.equal(two.length, 1, "every assignment the removal closed");
  assert.deepEqual(two[0].revocations.map((r) => r.record_seq), [10, 11], "oldest first");

  const pair = foldRevocations([removal(21, "sa-1", "B"), role(20, "sa-1", "B", "adm-2"), removal(11, "sa-1", "B"), role(10, "sa-1", "B")]);
  assert.deepEqual(pair.map((e) => [e.record_seq, e.revocations.map((r) => r.record_seq)]), [[21, [20]], [11, [10]]], "each removal keeps its own");

  const odd = "Moved team (2 session(s) revoked); session note";
  assert.equal(foldRevocations([removal(11, "sa-1", odd), role(10, "sa-1", odd)]).length, 1, "a reason that looks like the server's suffix");

  for (const [label, events] of [
    ["another actor", [removal(11), role(10, "sa-2")]],
    ["another reason", [removal(11), role(10, "sa-1", "Something else")]],
    ["another role", [removal(11), ev(10, "role.revoked", "sa-1", `SECURITY_ADMIN for x at TENANT t-1; grantor authority a; policy p; ${why}`)]],
    ["another change between them", [removal(11), ev(10, "organisation.updated", "sa-1", "Renamed"), role(9)]],
    ["no removal", [role(10)]],
    ["a role record newer than the removal", [role(12), removal(11)]],
    ["a removal recorded in another form", [ev(11, "organisation.admin_revoked", "sa-1", why), role(10)]],
    ["a removal without an actor", [removal(11, null), role(10, null)]],
    ["a role record without a reason", [removal(11), ev(10, "role.revoked", "sa-1", null)]],
  ]) {
    const out = foldRevocations(events);
    assert.equal(out.length, events.length, `${label}: nothing folded, nothing lost`);
    assert.ok(out.every((e) => !e.revocations), label);
  }

  const input = [removal(11), role(10)];
  foldRevocations(input);
  assert.equal(input.length, 2);
  assert.equal("revocations" in input[0], false, "the record's own entries are never changed");

  // The page folds before it counts, filters and lists, and still shows each role record with its removal.
  const page = fe("app/organisations/[id]/page.tsx");
  assert.match(page, /const events = useMemo\(\(\) => foldRevocations\(recorded\), \[recorded\]\);\n\s+const counts = useMemo\(\(\) => historyCounts\(events\), \[events\]\);/);
  assert.match(page, /const shown = useMemo\(\(\) => filterHistory\(events, active\), \[events, active\]\);/);
  assert.match(page, /\{e\.revocations\?\.map\(\(r\) => \(/);
});

test("D1: an approval says where the enrolment link went and when it expires, as far as its answer gives them", () => {
  // The approval answers with the record, the decided request and what send_admin_enrolment returned: where the link
  // went and when it expires (never the link). It takes no Idempotency-Key, so its answer is never a replay.
  const approve = block(PLATFORM, '@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve")');
  assert.match(approve, /admin, enrolment = _appoint_admin\(ctx, t, a\.display_name, a\.email, tasks, basis=basis\)/);
  assert.match(approve, /out\["admin_enrolment"\] = enrolment/);
  assert.doesNotMatch(approve, /idempotency_key|IdempotencyKey/);
  assert.match(block(PLATFORM, "def _appoint_admin("), /enrolment = send_admin_enrolment\(ctx\.db, tasks, admin, t\.legal_name\)[\s\S]*return admin, enrolment/);
  assert.match(REGISTRATION, /return \{"email": actor\.email, "status": "LINK_SENT", "expires_at": expires\}/);

  const link = { email: "new.admin@acme.example", status: "LINK_SENT", expires_at: "2026-12-18T10:00:00+00:00" };
  assert.deepEqual(sentEnrolment(link), { email: "new.admin@acme.example", expiresAt: "2026-12-18T10:00:00+00:00" });
  assert.deepEqual(sentEnrolment({ ...link, expires_at: null }), { email: "new.admin@acme.example", expiresAt: null });
  assert.deepEqual(sentEnrolment({ ...link, email: " " }), { email: null, expiresAt: "2026-12-18T10:00:00+00:00" });
  for (const none of [undefined, null, "LINK_SENT", 42, {}, { ...link, status: "FAILED" }, { status: "LINK_SENT" },
    { status: "LINK_SENT", email: "", expires_at: "" }, { status: "LINK_SENT", email: 7, expires_at: {} }]) {
    assert.equal(sentEnrolment(none), null, JSON.stringify(none));
  }

  const who = "Ada Lovelace (ada@acme.example)";
  const when = (iso) => `[${iso}]`;
  const told = "The organisation's active Organisation Admins were told.";
  const full = approvedAppointmentText(who, "Acme", link, when);
  assert.ok(full.startsWith(`${who} is now an Organisation Admin of Acme. Enrolment link sent to new.admin@acme.example; it expires [2026-12-18T10:00:00+00:00].`), full);
  assert.match(full, /They choose their own password through it; no password is shown to you or anyone else\./);
  assert.match(full, /If the link expires unused, they can use “Forgot password” on the sign-in page\./);
  assert.ok(full.endsWith(` ${told}`), full);
  assert.doesNotMatch(full, /undefined|null|\[object/);
  assert.match(approvedAppointmentText(who, "Acme", { ...link, expires_at: undefined }, when), /Enrolment link sent to new\.admin@acme\.example\. They choose/);
  assert.match(approvedAppointmentText(who, "Acme", { ...link, email: null }, when), /Enrolment link emailed to them; it expires \[2026-12-18T10:00:00\+00:00\]\. They choose/);
  // Nothing to name (the approval confirmed only by reading the record again, or an answer without the link): the
  // message the page gave before, unchanged.
  for (const missing of [undefined, null, {}, { ...link, status: "FAILED" }]) {
    assert.equal(approvedAppointmentText(who, "Acme", missing, when),
      `${who} is now an Organisation Admin of Acme and was emailed a single-use link to choose their own password. ${told}`);
  }

  // The page keeps this attempt's own answer about the link for its message (appointmentDecision, T4); an attempt with
  // no answer has none.
  const page = fe("app/organisations/[id]/page.tsx");
  const decide = page.slice(page.indexOf("function DecideAppointment("));
  assert.match(decide, /let enrolment: unknown = null;[^\n]*\n(?:\s*\/\/[^\n]*\n)*\s+const d = appointmentDecision\(\{ appointmentId: appointment\.appointment_id, decision, who, organisation: org\.legal_name,\n\s+enrolment: \(\) => enrolment, when: \(iso\) => fmtDate\(iso, true\) \}\);\n\s+c\.send\(async \(\) => \{\n\s+const \{ admin_enrolment, appointment: _decided, \.\.\.record \} = await api<AppointmentResult>\(url, [^\n]*\n\s+enrolment = admin_enrolment;\n\s+return record;\n\s+\}, d\.applied, d\);/);
  assert.doesNotMatch(decide, /admin_enrolment: _link/);
  const own = appointmentDecision({ appointmentId: "ap-1", decision: "APPROVE", who, organisation: "Acme", enrolment: () => link, when });
  assert.equal(own.saved(), full, "an approval's message is approvedAppointmentText with this attempt's own answer");
  assert.equal(appointmentDecision({ appointmentId: "ap-1", decision: "APPROVE", who, organisation: "Acme", enrolment: () => undefined, when }).saved(),
    `${who} is now an Organisation Admin of Acme and was emailed a single-use link to choose their own password. ${told}`);
  // Rejecting, a refusal, a decision made elsewhere and an unknown outcome stay the shared change hook's, as before.
  assert.match(decide, /const c = useRegistryChange\(props\);/);
  const rejected = appointmentDecision({ appointmentId: "ap-1", decision: "REJECT", who, organisation: "Acme", enrolment: () => link, when });
  assert.equal(rejected.saved(), `The appointment of ${who} was rejected; no account was created. ${told}`);
});

/* ---------------------------------- T4: an approval whose answer was lost is said only as the record shows it */
const T4_WHO = "Ada Lovelace (ada@acme.example)";
const T4_WHEN = (iso) => `[${iso}]`;
const withRequest = (status, id = "ap-1") => ({ tenant_id: "t-1", legal_name: "Acme", admin_appointments: [
  { appointment_id: "ap-0", status: "APPROVED" }, ...(status === undefined ? [] : [{ appointment_id: id, status }])] });
/** What DecideAppointment hands the shared change hook, for a decision whose own answer never arrived (no enrolment). */
const decisionOf = (decision) => appointmentDecision({ appointmentId: "ap-1", decision, who: T4_WHO, organisation: "Acme",
  enrolment: () => null, when: T4_WHEN });
/** What the dialog does once the record has been read again after a lost answer ("unknown") or a 409 ("stale"). */
const afterLost = (decision, record, cause = "unknown") => { const d = decisionOf(decision); return recheckOutcome(record, cause, d.applied, d); };
const LOST = "The connection failed before the server answered, but the record read again shows the change was saved.";

test("T4: the statuses a request can show are the backend's, and the record lists only its 20 most recent", () => {
  assert.match(MODELS, /^APPOINTMENT_PENDING, APPOINTMENT_APPROVED, APPOINTMENT_REJECTED = "PENDING", "APPROVED", "REJECTED"$/m);
  const view = block(PLATFORM, "def _appointment_view(");
  assert.match(view, /expired = a\.status == APPOINTMENT_PENDING and ensure_utc\(a\.expires_at\) <= now/);
  assert.match(view, /"status": "EXPIRED" if expired else a\.status/);
  assert.match(PLATFORM, /\.order_by\(AdminAppointment\.requested_at\.desc\(\)\)\.limit\(20\)\)\.scalars\(\)\]/);
  // The approval writes APPROVED in the transaction that creates the account; a rejection REJECTED; neither runs on a
  // request already decided or expired (409), so a record showing another state means this decision was not made.
  assert.match(block(PLATFORM, '@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/approve")'), /a\.status, a\.decided_by, a\.decided_at = APPOINTMENT_APPROVED,/);
  assert.match(block(PLATFORM, '@router.post("/organisations/{tenant_id}/admin-appointments/{appointment_id}/reject")'), /a\.status, a\.decided_by, a\.decided_at = APPOINTMENT_REJECTED,/);
  assert.match(block(PLATFORM, "def _decidable_appointment("), /if a\.status != APPOINTMENT_PENDING:\n\s+raise HTTPException\(409, \{"error": "APPOINTMENT_DECIDED"/);

  assert.deepEqual(appointmentOutcome(withRequest("APPROVED"), "ap-1", "APPROVE"), { kind: "decided" });
  assert.deepEqual(appointmentOutcome(withRequest("REJECTED"), "ap-1", "REJECT"), { kind: "decided" });
  assert.deepEqual(appointmentOutcome(withRequest("PENDING"), "ap-1", "APPROVE"), { kind: "pending" });
  assert.deepEqual(appointmentOutcome(withRequest("REJECTED"), "ap-1", "APPROVE"), { kind: "other", status: "REJECTED" });
  assert.deepEqual(appointmentOutcome(withRequest("APPROVED"), "ap-1", "REJECT"), { kind: "other", status: "APPROVED" });
  assert.deepEqual(appointmentOutcome(withRequest("EXPIRED"), "ap-1", "APPROVE"), { kind: "other", status: "EXPIRED" });
  assert.deepEqual(appointmentOutcome(withRequest("CANCELLED"), "ap-1", "APPROVE"), { kind: "other", status: "CANCELLED" });
  // Not listed (an older request), or nothing readable: no conclusion. Another request's state is never taken for it.
  for (const record of [withRequest(undefined), withRequest("APPROVED", "ap-9"), { admin_appointments: null }, {}, null, undefined,
    { admin_appointments: "x" }, { admin_appointments: [null, 7, { appointment_id: "ap-1" }] }, withRequest(""), withRequest(42)]) {
    assert.deepEqual(appointmentOutcome(record, "ap-1", "APPROVE"), { kind: "unknown" }, JSON.stringify(record));
  }
});

test("T4: a lost approval answer, then a record showing it approved: success, said as confirmed by the record", () => {
  const next = afterLost("APPROVE", withRequest("APPROVED"));
  assert.ok("done" in next, "the dialog closes as made");
  assert.equal(next.done, `${LOST} ${T4_WHO} is now an Organisation Admin of Acme and was emailed a single-use link to choose their own password. `
    + "The organisation's active Organisation Admins were told.");
  assert.doesNotMatch(next.done, /Enrolment link sent to|expires/, "no recipient or expiry is invented when no answer gave them");
  // A 409 (another attempt or Super Admin approved it first), then the record shows it approved: said as already done.
  const already = afterLost("APPROVE", withRequest("APPROVED"), "stale");
  assert.match(already.done, /^Ada Lovelace \(ada@acme\.example\) had already been appointed: an earlier attempt or another Super Admin approved the request\./);
});

test("T4: a lost approval answer, then a record showing it rejected or expired: that state, never success", () => {
  for (const [status, title, appointed] of [
    ["REJECTED", "Not approved: the request was rejected", "Nobody was appointed through it."],
    ["EXPIRED", "Not approved: the request expired before it was decided", "Nobody was appointed through it."],
    ["CANCELLED", "Not approved: the request is recorded as CANCELLED", null],
  ]) {
    for (const cause of ["unknown", "stale"]) {
      const next = afterLost("APPROVE", withRequest(status), cause);
      assert.ok(!("done" in next), `${status}/${cause}: the dialog stays open`);
      assert.equal(next.problem, cause === "stale" ? "stale" : "unconfirmed");
      assert.equal(next.explained.title, title);
      assert.match(next.explained.text, /shows that the request to appoint Ada Lovelace \(ada@acme\.example\) /);
      assert.match(next.explained.text, /so your approval was not recorded\./);
      if (appointed) assert.ok(next.explained.text.includes(appointed), status);
      else assert.doesNotMatch(next.explained.text, /appointed through it|was appointed\./, "an unknown status says nothing of who was appointed");
      assert.doesNotMatch(`${next.explained.title} ${next.explained.text}`, /is now an Organisation Admin|was saved|password/);
    }
  }
  // A rejection that the record shows approved instead says so, and that they were appointed.
  const reject = afterLost("REJECT", withRequest("APPROVED"));
  assert.equal(reject.explained.title, "Not rejected: the request was approved");
  assert.match(reject.explained.text, /so your rejection was not recorded\. Ada Lovelace \(ada@acme\.example\) was appointed\./);
});

test("T4: a lost approval answer, then a record that cannot settle it: the outcome is said to be unconfirmed", () => {
  // Not listed (older than the 20 the record lists, or nothing readable): the outcome could not be confirmed.
  for (const record of [withRequest(undefined), { tenant_id: "t-1", admin_appointments: null }, withRequest(7)]) {
    const next = afterLost("APPROVE", record);
    assert.equal(next.problem, "unconfirmed");
    assert.equal(next.explained.title, "The outcome could not be confirmed");
    assert.match(next.explained.text, /does not list the request to appoint Ada Lovelace \(ada@acme\.example\) \(it lists the 20 most recent requests\), so whether it was approved is not known\./);
  }
  // Still PENDING: not made; the dialog's usual "not confirmed" (sending again is safe: a decided request is refused).
  const pending = afterLost("APPROVE", withRequest("PENDING"));
  assert.deepEqual(pending, { problem: "unconfirmed", explained: null });
  assert.equal(appointmentNotDecidedText({ kind: "pending" }, "APPROVE", T4_WHO), null);
  assert.equal(appointmentNotDecidedText({ kind: "decided" }, "APPROVE", T4_WHO), null);
  // Success is never said because the request was sent: only a record that shows the change closes the dialog.
  const never = recheckOutcome({}, "unknown", () => false, { saved: () => "saved", already: () => "already" });
  assert.deepEqual(never, { problem: "unconfirmed", explained: null });

  // The page: the shared hook decides through recheckOutcome; a specific reason is shown as such; a record that could
  // not be read again still says the change may have been saved and asks for a reload.
  const page = fe("app/organisations/[id]/page.tsx");
  const hook = page.slice(page.indexOf("function useRegistryChange("), page.indexOf("function ChangeProblemAlert("));
  assert.match(hook, /const next = recheckOutcome\(now, outcome, applied, say\);\n\s+if \("done" in next\) \{\n\s+onDone\(next\.done\);\n\s+onClose\(\);\n\s+return;\n\s+\}\n\s+setProblem\(\{ kind: next\.problem, error: err, explained: next\.explained \?\? undefined \}\);/);
  assert.doesNotMatch(hook, /applied\(now\)/, "no other path takes the change as made");
  assert.match(hook, /catch \(again\) \{[\s\S]*?registry\.invalidate\(\);\n\s+setProblem\(\{ kind, error: err, recheckError: again \}\);/);
  const alert = page.slice(page.indexOf("function ChangeProblemAlert("), page.indexOf("function EditName("));
  assert.match(alert, /if \(problem\.explained\) \{\n\s+return \(\n\s+<Alert tone="warning" live="assertive" title=\{problem\.explained\.title\}>/);
  assert.match(alert, /title=\{problem\.recheckError \? "The change may have been saved" : "The change was not confirmed"\}/);
  assert.match(alert, /could not be read again to check/);
});

test("T4: the rename and status changes keep their own rule: success only when the record shows it", () => {
  const say = { saved: () => "Renamed.", already: () => "Already renamed." };
  assert.deepEqual(recheckOutcome({ legal_name: "B" }, "unknown", (r) => r.legal_name === "B", say), { done: `${LOST} Renamed.` });
  assert.deepEqual(recheckOutcome({ legal_name: "B" }, "stale", (r) => r.legal_name === "B", say), { done: "Already renamed." });
  assert.deepEqual(recheckOutcome({ legal_name: "A" }, "unknown", (r) => r.legal_name === "B", say), { problem: "unconfirmed", explained: null });
  assert.deepEqual(recheckOutcome({ legal_name: "A" }, "stale", (r) => r.legal_name === "B", say), { problem: "stale", explained: null });
});
