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
  ACCOUNT_STATUSES, HISTORY_KINDS, HISTORY_KIND_LABEL, NO_REGISTRY_FILTERS, ORG_STATUSES, REGISTRY_SEARCH_MAX, REVIEW_DECISIONS, SIGN_IN_TYPES,
  SWITCHABLE_STATUSES, USERS_TABS,
  accountChangePath, accountStatus, accountTarget, adminAccountApplied, changeOutcome, filterHistory, reviewApplied, reviewOutcome,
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
  assert.match(actors, /d = to_dict\(a\)/, "each row carries the actor's own columns (actor_id, display_name, tenant_id)");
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
  assert.match(block(CORE, '@router.get("/actors")'), /d = to_dict\(a\)/, "the staff directory serialises every column, status included");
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
    assert.match(src, /api<\w+>\(accountChangePath\(\w+\.actor_id, target\), \{ method: "POST", json: \{ reason \} \}\)/, name);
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
