// Team & Access (app/admin/users/page.tsx): what the screen offers role administrators, and the role change it composes.
// Node's built-in runner (Node 22.18 or later strips the TypeScript types). From frontend/:
//     node --test lib/teamAccess.test.mjs
// lib/teamAccess.ts is imported as the page imports it. The rules it mirrors are read from the backend's own source
// (backend/app/iam.py ASSIGNABILITY, account_target; backend/app/routers/iam.py), so a change there fails here instead of
// the screen offering what the server refuses. Components (.tsx) cannot run here, so the page's wiring is checked in its
// source. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  accountChangeBlocked, accountRefusal, accountTarget, assignableRoles, canRevoke, changeReasonMax, changeRole, eventChange,
  filterAssignments, filterByStatus, historyEvents, isOpen, REASON_MAX, REASON_MIN, reasonProblem, replacedReason,
  retryRevocation, roleChangeRefusal, sameAssignment, statusOf,
} from "./teamAccess.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const IAM = read("../backend/app/iam.py");
const ROUTES = read("../backend/app/routers/iam.py");
const SECURITY_PY = read("../backend/app/security.py");
const CORE = read("../backend/app/routers/core.py");
const MODELS = read("../backend/app/models.py");
const PAGE = read("app/admin/users/page.tsx");

/* ------------------------------------------------------------------ the catalogue GET /roles serves, from the backend */
// backend/app/iam.py ASSIGNABILITY, read as written: role -> (principal types, scope types, assigning permission,
// assignable). GET /roles adds TENANT_OWNER with no assigning permission (the Zoiko Super Admin appoints it).
function assignability() {
  const block = IAM.slice(IAM.indexOf("ASSIGNABILITY: dict"), IAM.indexOf("\n}\n", IAM.indexOf("ASSIGNABILITY: dict")));
  const business = /_BUSINESS = Assignability\(frozenset\(\{"HUMAN"\}\), frozenset\(\{TENANT, LEGAL_ENTITY\}\), by_permission="manage_role_assignments"\)/;
  assert.match(IAM, business);
  const out = {};
  for (const m of block.matchAll(/"([A-Z_]+)": _BUSINESS/g)) {
    out[m[1]] = { principal_types: ["HUMAN"], scope_types: ["LEGAL_ENTITY", "TENANT"], by: "manage_role_assignments", assignable: true };
  }
  for (const m of block.matchAll(/"([A-Z_]+)": Assignability\(frozenset\(\{"([A-Z_]+)"\}\), frozenset\(\{TENANT\}\),\s*by_permission="([a-z_]+)"(,\s*assignable=False)?\)/g)) {
    out[m[1]] = { principal_types: [m[2]], scope_types: ["TENANT"], by: m[3], assignable: !m[4] };
  }
  return out;
}
const RULES = assignability();
const ROLES = [
  ...Object.entries(RULES).map(([role_code, r]) => ({ role_code, permissions: [], assignable: r.assignable,
    assigned_by_permission: r.by, principal_types: r.principal_types, scope_types: r.scope_types })),
  { role_code: "TENANT_OWNER", permissions: [], assignable: false, assigned_by_permission: null, principal_types: ["HUMAN"], scope_types: ["TENANT"] },
];
const OWNER = ["read", "manage_tenant", "delegate_admin"];
const SECURITY = ["manage_role_assignments"];
const CCO = ["read", "attest"];

test("the backend's role rules are the ones this screen applies", () => {
  assert.deepEqual(Object.keys(RULES).sort(), ["AI_GOVERNANCE_LEAD", "CCO", "CONTROL_OWNER", "EXTERNAL_AUDITOR", "INTERNAL_AUDIT",
    "LEGAL_REVIEWER", "PLATFORM_ADMIN", "REGULATORY_ANALYST", "RISK_APPROVER", "SERVICE", "TENANT_SECURITY_ADMIN"]);
  assert.equal(RULES.TENANT_SECURITY_ADMIN.by, "delegate_admin");
  assert.equal(RULES.EXTERNAL_AUDITOR.assignable, false);
  // GET /roles serves exactly the fields lib/teamAccess.ts reads, and TENANT_OWNER with no assigning permission.
  for (const field of ['"assignable"', '"assigned_by_permission"', '"principal_types"', '"scope_types"', '"entities"']) assert.ok(ROUTES.includes(field), field);
  assert.match(ROUTES, /"assigned_by_permission": rule\.by_permission if rule else None/);
  assert.match(ROUTES, /set\(iam\.ASSIGNABILITY\) \| \{"TENANT_OWNER"\}/);
});

test("who may assign what: an Organisation Admin appoints security administrators, a security administrator every business role", () => {
  assert.deepEqual(assignableRoles(ROLES, OWNER, "HUMAN").map((r) => r.role_code), ["TENANT_SECURITY_ADMIN"]);
  const sec = assignableRoles(ROLES, SECURITY, "HUMAN").map((r) => r.role_code).sort();
  assert.deepEqual(sec, ["AI_GOVERNANCE_LEAD", "CCO", "CONTROL_OWNER", "INTERNAL_AUDIT", "LEGAL_REVIEWER", "PLATFORM_ADMIN",
    "REGULATORY_ANALYST", "RISK_APPROVER"]);
  assert.deepEqual(assignableRoles(ROLES, CCO, "HUMAN"), []);
  assert.deepEqual(assignableRoles(ROLES, undefined, "HUMAN"), []);
  // never a role the principal's type cannot hold, and never one granted through another path
  assert.deepEqual(assignableRoles(ROLES, SECURITY, "EXTERNAL_AUDITOR"), []);
  assert.deepEqual(assignableRoles(ROLES, SECURITY, "SERVICE"), []);
  assert.ok(!assignableRoles(ROLES, [...OWNER, ...SECURITY], "HUMAN").some((r) => r.role_code === "TENANT_OWNER"));
});

test("who may revoke what: whoever could assign the role; an Organisation Admin's appointment never", () => {
  assert.equal(canRevoke(ROLES, SECURITY, "CCO"), true);
  assert.equal(canRevoke(ROLES, SECURITY, "EXTERNAL_AUDITOR"), true);  // IAM §24: revocable locally, not assignable
  assert.equal(canRevoke(ROLES, SECURITY, "TENANT_SECURITY_ADMIN"), false);
  assert.equal(canRevoke(ROLES, OWNER, "TENANT_SECURITY_ADMIN"), true);
  assert.equal(canRevoke(ROLES, OWNER, "CCO"), false);
  for (const perms of [OWNER, SECURITY, [...OWNER, ...SECURITY]]) assert.equal(canRevoke(ROLES, perms, "TENANT_OWNER"), false);
  assert.equal(canRevoke(ROLES, SECURITY, "NO_SUCH_ROLE"), false);
  // the backend refuses the same: a role outside ASSIGNABILITY is ROLE_NOT_REVOCABLE, and the assigning permission is required
  assert.match(IAM, /if rule is None:\n\s+raise ctx\.deny\("ROLE_NOT_REVOCABLE"/);
});

const NOW = new Date("2026-12-16T12:00:00Z");
const A = (over) => ({ assignment_id: "a", principal_id: "p", role_code: "CCO", scope_type: "TENANT", scope_id: "t", valid_from: "2026-01-01T00:00:00Z",
  valid_to: null, status: "ACTIVE", in_force: true, ...over });

test("open and closed assignments: revoked or past their end are closed; in force or starting later are open", () => {
  const list = [A({ assignment_id: "now" }), A({ assignment_id: "later", valid_from: "2027-01-01T00:00:00Z", in_force: false }),
    A({ assignment_id: "ended", valid_to: "2026-06-01T00:00:00Z", in_force: false }), A({ assignment_id: "revoked", status: "REVOKED", in_force: false })];
  assert.deepEqual(filterAssignments(list, "active", NOW).map((a) => a.assignment_id), ["now", "later"]);
  assert.deepEqual(filterAssignments(list, "closed", NOW).map((a) => a.assignment_id), ["ended", "revoked"]);
  assert.deepEqual(filterAssignments(list, "all", NOW).map((a) => a.assignment_id), ["now", "later", "ended", "revoked"]);
  assert.equal(isOpen(A({ valid_to: "2026-12-16T12:00:00Z" }), NOW), false);  // half-open: ends at valid_to
});

test("account status: a security administrator, never on themselves, only for someone whose roles they could all revoke", () => {
  const p = { actor_id: "p", actor_type: "HUMAN", status: "ACTIVE" };
  const business = [A({ role_code: "CCO" }), A({ role_code: "CONTROL_OWNER", scope_type: "LEGAL_ENTITY", scope_id: "e1" })];
  assert.equal(accountChangeBlocked(p, "me", SECURITY, ROLES, business), null);
  assert.match(accountChangeBlocked(p, "me", OWNER, ROLES, business), /Only a security administrator/);
  assert.match(accountChangeBlocked(p, "p", SECURITY, ROLES, business), /their own account/);
  assert.match(accountChangeBlocked(p, "me", SECURITY, ROLES, [A({ role_code: "TENANT_OWNER" })]), /Zoiko Super Admin/);
  assert.match(accountChangeBlocked(p, "me", SECURITY, ROLES, [A({ role_code: "TENANT_SECURITY_ADMIN" })]), /cannot revoke/);
  // the role is named as the screen names it (the page passes roleLabel), as the server's refusal is (accountRefusal)
  const named = (c) => (c === "TENANT_SECURITY_ADMIN" ? "Security Administrator" : c);
  assert.equal(accountChangeBlocked(p, "me", SECURITY, ROLES, [A({ role_code: "TENANT_SECURITY_ADMIN" })], named),
    "They hold Security Administrator, which you cannot revoke, so you cannot change their account.");
  assert.match(PAGE, /accountChangeBlocked\(\{ actor_id: actor\.actor_id, actor_type: actor\.actor_type, status \}, me\?\.actor_id, me\?\.permissions, roles, assignments\.data, roleLabel\)/);
  // only roles in force count, as the server's account_target reads them (active_assignments)
  assert.equal(accountChangeBlocked(p, "me", SECURITY, ROLES, [A({ role_code: "TENANT_OWNER", status: "REVOKED", in_force: false })]), null);
  assert.equal(accountChangeBlocked(p, "me", SECURITY, ROLES, [A({ role_code: "TENANT_SECURITY_ADMIN", in_force: false })]), null);
  assert.match(IAM, /def account_target\(ctx, principal_id: str\) -> Actor:[\s\S]*?SELF_DEACTIVATION[\s\S]*?for a in active_assignments\(ctx\.db, p\):[\s\S]*?ACCOUNT_NOT_MANAGEABLE/);
  assert.equal(accountTarget("ACTIVE"), "DEACTIVATED");
  assert.equal(accountTarget(undefined), "DEACTIVATED");
  assert.equal(accountTarget("DEACTIVATED"), "ACTIVE");
});

test("a change to the role and scope already held is not a change", () => {
  const cur = A({ role_code: "CCO", scope_type: "TENANT", scope_id: "t" });
  assert.equal(sameAssignment(cur, { role_code: "CCO", scope_type: "TENANT", scope_id: null }), true);
  assert.equal(sameAssignment(cur, { role_code: "RISK_APPROVER", scope_type: "TENANT", scope_id: null }), false);
  assert.equal(sameAssignment(cur, { role_code: "CCO", scope_type: "LEGAL_ENTITY", scope_id: "e1" }), false);
  const ent = A({ role_code: "CCO", scope_type: "LEGAL_ENTITY", scope_id: "e1" });
  assert.equal(sameAssignment(ent, { role_code: "CCO", scope_type: "LEGAL_ENTITY", scope_id: "e1" }), true);
  assert.equal(sameAssignment(ent, { role_code: "CCO", scope_type: "LEGAL_ENTITY", scope_id: "e2" }), false);
});

/* ------------------------------------------------------------------ the role change: assign, then revoke */
function recorder(answers) {
  const calls = [];
  const send = async (p, init) => {
    calls.push({ path: p, body: init.json });
    const next = answers.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  return { calls, send };
}
const err = (status) => Object.assign(new Error(`HTTP ${status}`), { status });
const CURRENT = A({ assignment_id: "cur 1", role_code: "CCO" });
const NEXT = { role_code: "RISK_APPROVER", scope_type: "LEGAL_ENTITY", scope_id: "e1", valid_from: null, valid_to: "2027-01-01T00:00:00.000Z" };

test("a change assigns the replacement first, then revokes the current assignment with the same reason", async () => {
  const { calls, send } = recorder([{ assignment_id: "new" }, { assignment_id: "cur 1", status: "REVOKED" }]);
  const r = await changeRole(send, "p", CURRENT, NEXT, "Moved to risk approvals");
  assert.equal(r.kind, "changed");
  assert.deepEqual(calls, [
    { path: "/role-assignments", body: { principal_id: "p", role_code: "RISK_APPROVER", scope_type: "LEGAL_ENTITY", scope_id: "e1",
      valid_from: null, valid_to: "2027-01-01T00:00:00.000Z", reason: "Moved to risk approvals" } },
    { path: "/role-assignments/cur%201/revoke", body: { reason: "Replaced by RISK_APPROVER: Moved to risk approvals" } },
  ]);
  // a TENANT-scope replacement names no scope id (the server takes the caller's organisation)
  const t = recorder([{ assignment_id: "n" }, { assignment_id: "c" }]);
  await changeRole(t.send, "p", CURRENT, { ...NEXT, scope_type: "TENANT", scope_id: "ignored" }, "x y z");
  assert.equal(t.calls[0].body.scope_id, null);
  assert.equal(replacedReason("CCO", "r".repeat(600)).length, 500);  // the revocation reason's limit (RevokeIn)
});

test("a refused replacement changes nothing; a revocation that fails after it is reported, never hidden", async () => {
  const refused = recorder([err(403)]);
  const r1 = await changeRole(refused.send, "p", CURRENT, NEXT, "reason");
  assert.equal(r1.kind, "refused");
  assert.equal(refused.calls.length, 1);  // nothing revoked
  const closed = recorder([{ assignment_id: "new" }, err(409)]);
  const r2 = await changeRole(closed.send, "p", CURRENT, NEXT, "reason");
  assert.equal(r2.kind, "already_closed");  // someone else revoked it first: the end state is the one asked for
  for (const status of [500, 0, 403, 404]) {
    const partial = recorder([{ assignment_id: "new" }, err(status)]);
    const r = await changeRole(partial.send, "p", CURRENT, NEXT, "reason");
    assert.equal(r.kind, "partial", String(status));
    assert.equal(r.assigned.assignment_id, "new");
  }
});

test("the directory's account-status filter", () => {
  const rows = [{ actor_id: "a", status: "ACTIVE" }, { actor_id: "b", status: "DEACTIVATED" }, { actor_id: "c" }];
  assert.deepEqual(filterByStatus(rows, "").map((r) => r.actor_id), ["a", "b", "c"]);
  assert.deepEqual(filterByStatus(rows, "ACTIVE").map((r) => r.actor_id), ["a", "c"]);
  assert.deepEqual(filterByStatus(rows, "DEACTIVATED").map((r) => r.actor_id), ["b"]);
});

/* ------------------------------------------------------------------ the page's wiring, read from its source */
test("the page uses the registry's own routes, with the guards the backend declares", () => {
  assert.match(PAGE, /changeRole\(send, actor\.actor_id, current, choice, reason\.trim\(\)\)/);
  assert.match(PAGE, /`\/principals\/\$\{encodeURIComponent\(actor\.actor_id\)\}\/\$\{deactivating \? "deactivate" : "reactivate"\}`/);
  assert.match(PAGE, /`\/role-assignments\/\$\{encodeURIComponent\(assignmentId\)\}\/events`/);
  assert.match(PAGE, /api\("\/role-assignments", \{ method: "POST"/);
  assert.match(PAGE, /accountManager = !!me\?\.permissions\.includes\("manage_role_assignments"\)/);
  // the backend routes the page calls, and who they are served to
  assert.match(ROUTES, /@router\.post\("\/role-assignments", status_code=201\)\ndef assign\(body: AssignIn, ctx: Ctx = Depends\(authorize\(\*ROLE_ADMIN, human=True\)\)\)/);
  assert.match(ROUTES, /@router\.post\("\/role-assignments\/\{assignment_id\}\/revoke"\)\ndef revoke\(assignment_id: str, body: RevokeIn, ctx: Ctx = Depends\(authorize\(\*ROLE_ADMIN, human=True\)\)\)/);
  assert.match(ROUTES, /@router\.get\("\/role-assignments\/\{assignment_id\}\/events"\)\ndef role_assignment_events\(assignment_id: str, ctx: Ctx = Depends\(authorize\(\*ROLE_ADMIN\)\)\)/);
  assert.match(ROUTES, /ACCOUNT_ADMIN = \("manage_role_assignments",\)/);
  assert.match(ROUTES, /@router\.post\("\/principals\/\{principal_id\}\/deactivate"\)\ndef deactivate_principal\(principal_id: str, body: AccountStatusIn,\n\s+ctx: Ctx = Depends\(authorize\(\*ACCOUNT_ADMIN, human=True\)\)\)/);
  assert.match(ROUTES, /@router\.post\("\/principals\/\{principal_id\}\/reactivate"\)/);
  // a change and an account change each need a reason, as the routes do (3 to 500 characters)
  assert.match(ROUTES, /class RevokeIn\(BaseModel\):[\s\S]*?reason: str = Field\(min_length=3, max_length=500\)/);
  assert.match(ROUTES, /class AccountStatusIn\(BaseModel\):[\s\S]*?reason: str = Field\(min_length=3, max_length=500\)/);
});

test("the page offers each action only where the server would allow it, and adds people only by invitation", () => {
  assert.match(PAGE, /const revocable = a\.status === "ACTIVE" && !self && canRevoke\(roles, me\?\.permissions, a\.role_code\)/);
  assert.match(PAGE, /const changeable = revocable && assignable\.length > 0/);
  assert.match(PAGE, /const assignable = assignableRoles\(roles, me\?\.permissions, actor\.actor_type\)/);
  assert.match(PAGE, /Manage access/);
  // Organisation Admins stay the Zoiko Super Admin's: nothing on this page appoints or removes one. People are added by
  // invitation only (migration 0024, lib/invitations.test.mjs), never through the Super Admin's appointment workflow.
  assert.doesNotMatch(PAGE, /\/platform\/|admin-appointments|\/organisations\//i);
  assert.match(PAGE, /People are added by invitation/);
  // Said in plain words (frontend UX audit): no internal specification numbers or protocol names in the note.
  assert.match(PAGE, /Enterprise sign-in and automatic provisioning are not available yet\./);
  const note = /const ADMIN_NOTE = "([^"]*)";/.exec(PAGE);
  assert.ok(note, "the note to administrators");
  assert.match(note[1], /People are added by invitation/);
  assert.doesNotMatch(note[1], /SCIM|ZA-IAM|§/);
});

test("a person's own drawer says plainly that nobody assigns a role to themselves, with no requirement number", () => {
  // The button is still disabled for oneself, and for someone none of your roles can assign anything to.
  assert.match(PAGE, /disabled=\{self \|\| assignable\.length === 0\}\n\s+title=\{self \? "Nobody can assign a role to themselves\." : assignable\.length === 0 \? "None of your roles can assign a role to this principal" : undefined\}/);
  // No requirement number reaches the screen. The server's refusal still carries its own and is matched and said
  // plainly (role refusals, below).
  assert.doesNotMatch(PAGE, /IAM-REQ-\d+/);
});

/* ------------------------------------------------------------------ retrying the revocation after a partial change */
function server({ list, readError, revokeAnswer }) {
  const calls = [];
  const readFn = async (p) => { calls.push({ method: "GET", path: p }); if (readError) throw readError; return list; };
  const sendFn = async (p, init) => {
    calls.push({ method: init.method, path: p, body: init.json });
    if (revokeAnswer instanceof Error) throw revokeAnswer;
    return revokeAnswer;
  };
  return { calls, read: readFn, send: sendFn };
}
const LISTED = (over) => A({ assignment_id: "cur 1", principal_id: "p 1", ...over });

test("retrying the revocation reads the assignments again first and revokes only one still open; it never assigns", async () => {
  const cur = LISTED({});
  const s = server({ list: [LISTED({}), A({ assignment_id: "new", role_code: "RISK_APPROVER" })], revokeAnswer: { assignment_id: "cur 1", status: "REVOKED" } });
  const r = await retryRevocation(s.read, s.send, cur, "RISK_APPROVER", "Moved to risk approvals", () => NOW);
  assert.equal(r.kind, "revoked");
  assert.deepEqual(s.calls, [
    { method: "GET", path: "/role-assignments?principal_id=p%201&include_closed=true" },
    { method: "POST", path: "/role-assignments/cur%201/revoke", body: { reason: "Replaced by RISK_APPROVER: Moved to risk approvals" } },
  ]);
  // closed on the server meanwhile (revoked by someone else, or past its end): nothing is sent
  for (const closed of [LISTED({ status: "REVOKED", in_force: false }), LISTED({ valid_to: "2026-12-01T00:00:00Z", in_force: false })]) {
    const c = server({ list: [closed] });
    assert.equal((await retryRevocation(c.read, c.send, cur, "RISK_APPROVER", "x y z", () => NOW)).kind, "already_closed");
    assert.deepEqual(c.calls.map((x) => x.method), ["GET"]);
  }
  // revoked between the read and the revocation: the server's 409 (already revoked) is the end state asked for
  const raced = server({ list: [LISTED({})], revokeAnswer: err(409) });
  assert.equal((await retryRevocation(raced.read, raced.send, cur, "RISK_APPROVER", "x y z", () => NOW)).kind, "already_closed");
  assert.ok(![s, raced].some((x) => x.calls.some((c) => c.method === "POST" && c.path === "/role-assignments")));
});

test("a retry that cannot read, or is refused again, says so with the server's own error and claims nothing", async () => {
  const cur = LISTED({});
  const down = err(0);
  const unread = server({ readError: down });
  const r1 = await retryRevocation(unread.read, unread.send, cur, "RISK_APPROVER", "x y z", () => NOW);
  assert.equal(r1.kind, "unchecked");
  assert.equal(r1.error, down);
  assert.equal(unread.calls.length, 1);  // nothing sent
  for (const list of [[], [A({ assignment_id: "other" })], { not: "a list" }]) {
    const odd = server({ list });
    const r = await retryRevocation(odd.read, odd.send, cur, "RISK_APPROVER", "x y z", () => NOW);
    assert.equal(r.kind, "unchecked");
    assert.equal(odd.calls.length, 1);  // nothing sent
  }
  for (const status of [403, 500, 0]) {
    const e = err(status);
    const refused = server({ list: [LISTED({})], revokeAnswer: e });
    const r = await retryRevocation(refused.read, refused.send, cur, "RISK_APPROVER", "x y z", () => NOW);
    assert.equal(r.kind, "still_open", String(status));
    assert.equal(r.error, e);  // the error shown is the server's own, not a rewording
  }
  // the role change keeps the server's error as it came, too
  const e = err(403);
  assert.equal((await changeRole(recorder([e]).send, "p", CURRENT, NEXT, "reason")).error, e);
});

/* ------------------------------------------------------------------ reasons */
test("reasons: 3 to 500 characters once trimmed, as the server's request models take them", () => {
  for (const model of ["AssignIn", "RevokeIn", "AccountStatusIn"]) {
    const body = ROUTES.slice(ROUTES.indexOf(`class ${model}(BaseModel):`), ROUTES.indexOf("\n\n\n", ROUTES.indexOf(`class ${model}(BaseModel):`)));
    assert.match(body, new RegExp(`reason: [^\\n]*Field\\(min_length=${REASON_MIN}, max_length=${REASON_MAX}\\)`), model);
    assert.match(body, /strip_whitespace=True/, model);  // trimmed before the length check
  }
  assert.match(reasonProblem(""), /at least 3 characters/);
  assert.match(reasonProblem("  ab  "), /at least 3 characters/);
  assert.equal(reasonProblem(" abc "), null);
  assert.equal(reasonProblem("x".repeat(500)), null);
  assert.match(reasonProblem("x".repeat(501)), /500 characters or fewer \(it has 501\)/);
  assert.match(reasonProblem("x".repeat(40), 30), /30 characters or fewer/);
  // a change's reason is sized so that its revocation record keeps all of it
  for (const code of Object.keys(RULES)) {
    const reason = "r".repeat(changeReasonMax(code));
    assert.equal(replacedReason(code, reason), `Replaced by ${code}: ${reason}`, code);
    assert.equal(replacedReason(code, reason).length, REASON_MAX, code);
  }
  assert.equal(changeReasonMax("CCO"), 500 - "Replaced by CCO: ".length);
});

/* ------------------------------------------------------------------ an assignment's history */
test("an assignment's history: only that assignment's events, in the server's order; a status change only where the event type says it", () => {
  const ev = (over) => ({ event_id: "e", assignment_id: "a1", principal_id: "p", event_type: "ASSIGNED", role_code: "CCO", scope_type: "TENANT",
    scope_id: "t", valid_from: "2026-01-01T00:00:00Z", valid_to: null, source: "ADMIN", actor_id: "sec", reason: "r", policy_version: "v",
    recorded_at: "2026-01-01T00:00:00Z", ...over });
  const answer = [ev({ event_id: "1" }), ev({ event_id: "x", assignment_id: "a2" }), ev({ event_id: "2", event_type: "REVOKED" }), null, "junk"];
  assert.deepEqual(historyEvents(answer, "a1").map((e) => e.event_id), ["1", "2"]);
  assert.deepEqual(historyEvents([], "a1"), []);
  for (const notList of [null, undefined, {}, "x", { events: [] }]) assert.equal(historyEvents(notList, "a1"), null);
  assert.deepEqual(eventChange("ASSIGNED"), { label: "Assigned", from: null, to: "ACTIVE" });
  assert.deepEqual(eventChange("REVOKED"), { label: "Revoked", from: "ACTIVE", to: "REVOKED" });
  assert.deepEqual(eventChange("SUSPENDED"), { label: "SUSPENDED", from: null, to: null });  // shown as recorded, no change claimed
  assert.deepEqual(eventChange(""), { label: "Unrecorded event type", from: null, to: null });
  // the event types and fields the backend records, and the order it serves them in
  const model = MODELS.slice(MODELS.indexOf("class RoleAssignmentEvent(Base):"), MODELS.indexOf("\nclass ", MODELS.indexOf("class RoleAssignmentEvent(Base):") + 1));
  assert.match(model, /event_type: Mapped\[str\] = mapped_column\(String\(16\)\)  # ASSIGNED, REVOKED/);
  for (const field of ["assignment_id", "event_type", "role_code", "scope_type", "scope_id", "valid_from", "valid_to", "source", "actor_id",
    "reason", "policy_version", "recorded_at"]) assert.match(model, new RegExp(`\\n    ${field}: Mapped`), field);
  assert.match(ROUTES, /\.order_by\(RoleAssignmentEvent\.record_seq, RoleAssignmentEvent\.event_id\)/);
  // a new assignment is ACTIVE, and only an ACTIVE one is revoked (anything else answers 409), as eventChange says
  assert.match(IAM, /status=ACTIVE, source="ADMIN"/);
  assert.match(IAM, /def revoke_role[\s\S]*?if a\.status != ACTIVE:\n\s+raise HTTPException\(409, f"Role assignment is already \{a\.status\}\."\)/);
});

/* ------------------------------------------------------------------ account status refusals */
test("account refusals are said plainly, and the messages matched are the server's own", () => {
  const e = (status, detail) => ({ status, detail });
  assert.match(accountRefusal(e(403, "A principal cannot deactivate or reactivate its own account.")), /your own account/);
  assert.match(accountRefusal(e(403, "Principal p holds TENANT_OWNER, which this actor cannot revoke, so it cannot change that account's status.")),
    /Organisation Admin, so only the Zoiko Super Admin/);
  assert.equal(accountRefusal(e(403, "Principal p holds TENANT_SECURITY_ADMIN, which this actor cannot revoke, so it cannot change that account's status."),
    (c) => `<${c}>`), "They hold <TENANT_SECURITY_ADMIN>, which you cannot revoke, so you cannot change their account.");
  assert.match(accountRefusal(e(403, "Actor Cora lacks permission 'manage_role_assignments'.")), /Only a security administrator/);
  assert.match(accountRefusal(e(409, "Account is already DEACTIVATED")), /already deactivated/);
  assert.match(accountRefusal(e(409, "Account is already ACTIVE")), /already active/);
  assert.match(accountRefusal(e(404, "principal not found")), /not in your organisation/);
  for (const other of [e(500, { error: "X" }), e(422, [{ msg: "x" }]), e(403, "Something else"), e(409, "Role assignment is already REVOKED."),
    new Error("x"), null, "text"]) assert.equal(accountRefusal(other), null);
  // the server's wording, read from its source; a refusal's body is its message (HTTPException(status, public or message))
  assert.match(IAM, /raise ctx\.deny\("SELF_DEACTIVATION", "A principal cannot deactivate or reactivate its own account\."\)/);
  assert.match(IAM, /raise ctx\.deny\("ACCOUNT_NOT_MANAGEABLE", f"Principal \{p\.actor_id\} holds \{a\.role_code\}, which this actor "\n\s+"cannot revoke, so it cannot change that account's status\."\)/);
  assert.match(IAM, /raise HTTPException\(409, f"Account is already \{status\}"\)/);
  assert.match(SECURITY_PY, /raise self\.deny\("MISSING_PERMISSION", f"Actor \{self\.actor\.display_name\} lacks permission/);
  assert.match(SECURITY_PY, /return HTTPException\(status, public or message\)/);
  assert.equal(statusOf({ status: 409 }), 409);
  assert.equal(statusOf(new Error("x")), undefined);
  assert.equal(statusOf(null), undefined);
});

/* ------------------------------------------------------------------ more of the page's wiring */
test("the directory sends the account status filter to the server, which reads no status as active as the screen did (T3)", () => {
  // The directory is read a page at a time, so the status is filtered and counted by the server, not on the rows of a page.
  assert.deepEqual([...PAGE.matchAll(/qs\.set\("([a-z_]+)"/g)].map((m) => m[1]), ["q", "actor_type", "role", "status"]);
  const actors = CORE.slice(CORE.indexOf("def actors("), CORE.indexOf("def me("));
  assert.match(actors, /^def actors\(actor_type: PRINCIPAL_TYPES \| None = None,/);
  // GET /actors takes exactly the statuses the filter offers (any other value is refused with 422).
  assert.match(actors, /^\s+status: Literal\["ACTIVE", "DEACTIVATED"\] \| None = None,$/m);
  const offered = [...PAGE.match(/^const ACCOUNT_STATUSES = \[(.*)\];$/m)[1].matchAll(/value: "(\w*)"/g)].map((m) => m[1]);
  assert.deepEqual(offered, ["", "ACTIVE", "DEACTIVATED"]);
  // An account with no status recorded is ACTIVE, on the server as in the screen's own rule (filterByStatus).
  assert.match(MODELS, /^ACCOUNT_ACTIVE, ACCOUNT_DEACTIVATED = "ACTIVE", "DEACTIVATED"$/m);
  assert.match(actors, /if status == ACCOUNT_ACTIVE:\n\s+query = query\.where\(or_\(Actor\.status == ACCOUNT_ACTIVE, Actor\.status\.is_\(None\)\)\)\n\s+elif status:\n\s+query = query\.where\(Actor\.status == status\)/);
  assert.deepEqual(filterByStatus([{ actor_id: "n" }, { actor_id: "d", status: "DEACTIVATED" }], "ACTIVE").map((r) => r.actor_id), ["n"]);
  assert.match(actors, /d = to_dict\(a\)/);  // each row is the whole org_actor row, status included
  assert.match(MODELS, /status: Mapped\[str\] = mapped_column\(String\(16\), default=ACCOUNT_ACTIVE, server_default=ACCOUNT_ACTIVE\)/);
  // The rows shown are the server's page as answered: no second filter over them, and the count is the server's total.
  assert.doesNotMatch(PAGE, /filterByStatus\(/);
  assert.match(PAGE, /const list = usePagedList<DirectoryRow>\(`\/actors\$\{query \? `\?\$\{query\}` : ""\}`\);\n\s+const \{ items: rows, error, loading, reload \} = list;/);
  assert.match(PAGE, /\{filtered && list\.total !== undefined && <p className="mt-2 text-\[12px\] text-slate-500">\{list\.total\} matching/);
  // the status cell positions the badge's screen-reader label, so it cannot widen the page past a 320px screen
  assert.match(PAGE, /<td className="td relative"><AccountStatusBadge status=\{a\.status\} size="sm" \/><\/td>/);
});

test("the change dialog: one request at a time, nothing assigned again after a partial change, the revocation retried after a fresh read", () => {
  const change = PAGE.slice(PAGE.indexOf("function ChangeRole("), PAGE.indexOf("function RevokeRole("));
  assert.match(change, /const submit = async \(\) => \{\n\s+if \(running\.current\) return;\n\s+running\.current = true;/);
  assert.match(change, /const retryNow = async \(\) => \{\n\s+if \(running\.current \|\| outcome\?\.kind !== "partial"\) return;\n\s+running\.current = true;/);
  assert.match(change, /retryRevocation\(read, send, current, outcome\.assigned\.role_code, reason\.trim\(\)\)/);
  assert.match(change, /const done = outcome\?\.kind === "partial";/);
  assert.match(change, /<fieldset disabled=\{done \|\| busy\}/);
  assert.match(change, /\{!done && <button type="button" className="btn-primary" disabled=\{!ready\}/);
  assert.match(change, /const ready = complete && !same && !reasonProblem\(reason, max\) && !busy && !done;/);
  assert.match(change, /const max = changeReasonMax\(choice\.role_code\);/);
  assert.match(PAGE, /const read: Read = <T,>\(path: string\) => api<T>\(path, \{ fresh: true \}\);/);
});

test("the drawer reads everything again after a change, history included, and never shows one person's state for another's", () => {
  assert.match(PAGE, /const refresh = \(\) => \{ assignments\.reload\(\); access\.reload\(\); setVersion\(\(v\) => v \+ 1\); onChanged\(\); \};/);
  assert.match(PAGE, /useApi<unknown>\(`\/role-assignments\/\$\{encodeURIComponent\(assignmentId\)\}\/events`, \[version\]\)/);
  assert.match(PAGE, /<Principal key=\{openRow\.actor_id\} actor=\{openRow\}/);
  assert.match(PAGE, /historyEvents\(events\.data, assignmentId\)/);
  assert.match(PAGE, /\{access\.loading && !access\.data && <LoadingSkeleton rows=\{2\} \/>\}/);
  // account changes: refusals said plainly, and a drawer found out of date read again
  assert.match(PAGE, /const refusal = a\.error \? accountRefusal\(a\.error, roleLabel\) : null;/);
  assert.match(PAGE, /<ErrorState error=\{refusal \?\? a\.error\} title=\{refusal \? "Not changed" : undefined\} \/>/);
  assert.match(PAGE, /if \(\[403, 404, 409\]\.includes\(statusOf\(e\) \?\? 0\)\) onStale\(\);\n\s+throw e;/);
  // every reason is checked as the server checks it, and the page types its data
  for (const id of ["assign-reason", "change-reason", "revoke-reason", "account-reason"]) assert.match(PAGE, new RegExp(`<ReasonField id="${id}"`), id);
  assert.doesNotMatch(PAGE, /: any\b|as any\b|<any\b/);
});

/* ------------------------------------------------------------------ role assignment refusals */
// Every refusal assign_role and revoke_role raise, rendered from the backend source as the server sends it: the adjacent
// string literals joined and each {placeholder} filled with a sample value. A refusal reworded there no longer matches,
// and fails here, instead of reaching people in the audit trail's wording.
const SAMPLE = {
  "role_code": "RISK_APPROVER", "a.role_code": "RISK_APPROVER", "role_code!r": "'NOT_A_ROLE'",
  "rule.by_permission": "manage_role_assignments", "sorted(rule.principal_types)": "['HUMAN']",
  "principal.actor_type": "SERVICE", "sorted(rule.scope_types)": "['TENANT']",
  "a.assignment_id": "4b1f0c2e-9d1a-4f53-a8c6-0e7d2f9a1b3c", "a.status": "REVOKED",
};
function serverRefusals() {
  const body = IAM.slice(IAM.indexOf("def assign_role("), IAM.indexOf("\ndef ", IAM.indexOf("def revoke_role(") + 1));
  return [...body.matchAll(/raise (?:HTTPException\((\d+)|ctx\.deny\("([A-Z_]+)"), ((?:f?"[^"\n]*"\s*)+)\)/g)].map((m) => {
    const literal = [...m[3].matchAll(/(f?)"([^"\n]*)"/g)].map((x) => (x[1] ? x[2].replace(/\{([^}]+)\}/g, (_, k) => {
      assert.ok(k in SAMPLE, `a placeholder this test does not know: {${k}}`);
      return SAMPLE[k];
    }) : x[2])).join("");
    return { status: m[1] ? Number(m[1]) : 403, code: m[2] ?? null, detail: literal };  // ctx.deny: 403 unless told otherwise
  });
}

test("role refusals are said plainly, every one the server words, with no identifier, code or reference", () => {
  const refusals = serverRefusals();
  // assign_role: unknown role, not assignable, not delegable, self, principal type, scope, own organisation, entity,
  // past start, end before start, overlap; revoke_role: not found, not revocable, not delegable, already closed (twice)
  assert.equal(refusals.length, 16, JSON.stringify(refusals.map((r) => r.detail)));
  assert.ok(refusals.every((r) => !r.code || !/status=/.test(r.detail)));
  const label = (c) => `‹${c.toLowerCase().replace(/_/g, " ")}›`;
  for (const r of refusals) {
    const text = roleChangeRefusal({ status: r.status, detail: r.detail }, label);
    assert.equal(typeof text, "string", `not worded: ${r.status} ${r.detail}`);
    for (const raw of [SAMPLE["a.assignment_id"], "RISK_APPROVER", "manage_role_assignments", "ZA-IAM", "IAM-REQ", "§", "scope_id",
      "valid_from", "valid_to", "principal not found", "TENANT-scope", "['"]) {
      assert.ok(!text.includes(raw), `${JSON.stringify(text)} repeats ${raw}`);
    }
    // never worded as one of lib/errors.ts's permission refusals, which it would hide behind its generic text
    for (const re of [/\blacks permission\b/, /\bneeds permission '/]) assert.doesNotMatch(text, re);
  }
  const e = (status, detail) => ({ status, detail });
  const say = (status, detail) => roleChangeRefusal(e(status, detail), label);
  assert.equal(say(409, `RISK_APPROVER is already assigned to this principal at this scope for an overlapping period (assignment ${SAMPLE["a.assignment_id"]}).`),
    "They already hold ‹risk approver› at this scope for an overlapping period. Choose dates that do not overlap it, or revoke it first.");
  assert.equal(say(403, "Assigning TENANT_SECURITY_ADMIN needs permission 'delegate_admin' held organisation-wide."),
    "You cannot assign ‹tenant security admin›. Only the Organisation Admin can, with that role held for the whole organisation.");
  assert.equal(say(403, "Revoking CCO needs permission 'manage_role_assignments' held organisation-wide."),
    "You cannot revoke ‹cco›. Only a security administrator can, with that role held for the whole organisation.");
  assert.match(say(403, "Role TENANT_OWNER cannot be granted through the organisation's role registry (ZA-IAM-001 §08, §14, §15)."), /appointed by the Zoiko Super Admin/);
  assert.match(say(403, "Role TENANT_OWNER is not managed through the organisation's role registry."), /removed by the Zoiko Super Admin/);
  assert.match(say(403, "Role EXTERNAL_AUDITOR cannot be granted through the organisation's role registry (ZA-IAM-001 §08, §14, §15)."), /^‹external auditor› cannot be assigned here/);
  assert.equal(say(422, "Role CCO can be held only by ['HUMAN'] principals; this principal is SERVICE."),
    "‹cco› can be held only by people, so it cannot be assigned to this principal (SERVICE).");
  assert.equal(say(422, "Role SERVICE can be assigned only at scope ['TENANT']."), "‹service› can be assigned only for the whole organisation. Choose that scope.");
  assert.match(say(422, "Role X can be assigned only at scope ['LEGAL_ENTITY', 'TENANT']."), /only for one legal entity or for the whole organisation\./);
  assert.match(say(409, "Role assignment is already REVOKED."), /already revoked, by someone else or an earlier attempt/);
  assert.match(say(403, "A principal cannot assign a role to itself (ZA-IAM-001 IAM-REQ-021)."), /^You cannot assign a role to yourself/);
  assert.match(say(404, "principal not found"), /not in your organisation's directory/);
  assert.match(say(404, "role assignment not found"), /not one of your organisation's records/);
  // the registry routes' own guard (either role-administration permission), without the actor's name
  assert.equal(say(403, "Actor Cora Quinn lacks permission 'manage_role_assignments'."),
    "Only a security administrator or the Organisation Admin can change role assignments.");
  assert.match(ROUTES, /^ROLE_ADMIN = \("manage_role_assignments", "delegate_admin"\)$/m);
  assert.match(SECURITY_PY, /"TENANT_OWNER": \{"read", "manage_tenant", "delegate_admin"\}/);
  assert.match(SECURITY_PY, /"TENANT_SECURITY_ADMIN": \{"manage_role_assignments"\}/);
  assert.match(IAM, /def _target\(ctx, principal_id: str\)[\s\S]*?raise HTTPException\(404, "principal not found"\)/);
  assert.match(SECURITY_PY, /def deny\(self, reason_code: str, message: str, \*, status: int = 403,/);
  // anything else is left to lib/errors.ts: server faults, validation lists, a step-up challenge, other texts, other statuses
  for (const other of [e(500, "principal not found"), e(422, [{ msg: "x" }]), e(403, { error: "STEP_UP_REQUIRED" }), e(403, "Something else"),
    e(404, "Not Found"), e(401, "Not authenticated"), e(409, "Account is already ACTIVE"), { detail: "principal not found" }, new Error("x"), null, "text"]) {
    assert.equal(roleChangeRefusal(other), null, JSON.stringify(other));
  }
});

test("the role dialogs show refusals plainly and keep the server's request reference; a stale drawer is read again", () => {
  assert.match(PAGE, /^import \{ ApiError \} from "@\/lib\/errors";$/m);
  assert.match(PAGE, /const text = e instanceof ApiError \? roleChangeRefusal\(e, roleLabel\) : null;\n\s+return text && e instanceof ApiError \? new ApiError\(e\.status, text, e\.reference, e\.method\) : e;/);
  assert.match(PAGE, /const stale = \(e: unknown\) => \[404, 409\]\.includes\(statusOf\(e\) \?\? 0\);/);
  const assign = PAGE.slice(PAGE.indexOf("function AssignRole("), PAGE.indexOf("function ChangeRole("));
  const change = PAGE.slice(PAGE.indexOf("function ChangeRole("), PAGE.indexOf("function RevokeRole("));
  const revoke = PAGE.slice(PAGE.indexOf("function RevokeRole("), PAGE.indexOf("function AccountStatusChange("));
  for (const [name, part, errors] of [["assign", assign, ["a.error"]], ["revoke", revoke, ["a.error"]],
    ["change", change, ["outcome.error", "outcome.error", "retry.error"]]]) {
    const shown = [...part.matchAll(/<ErrorBox error=\{([^}]+)\} \/>/g)].map((m) => m[1]);
    assert.deepEqual(shown, errors.map((x) => `plainly(${x})`), name);
  }
  for (const part of [assign, revoke]) assert.match(part, /\} catch \(e\) \{\n\s+if \(stale\(e\)\) onDone\(\);\n\s+throw e;\n\s+\}/);
  assert.match(change, /if \(r\.kind === "refused"\) \{\n\s+if \(stale\(r\.error\)\) onDone\(\);\n\s+return;\n\s+\}/);
  // nothing about a failure is written to the browser console from this screen
  assert.doesNotMatch(PAGE, /console\./);
});

test("on a narrow screen the drawer's assignments keep every detail in two columns, each read once", () => {
  const UI = read("components/ui.tsx");
  // the shared table takes a header's classes, so a column and its cells are hidden together
  assert.match(UI, /export type TableHead = string \| \{ label: string; className\?: string \};/);
  assert.match(UI, /const h = typeof x === "string" \? \{ label: x, className: "" \} : x;\n\s+return <th key=\{`\$\{h\.label\}-\$\{i\}`\} className=\{`th border-b border-slate-200 \$\{h\.className \?\? ""\}`\.trimEnd\(\)\}>\{h\.label\}<\/th>;/);
  assert.match(PAGE, /^const WIDE = "hidden sm:table-cell";$/m);
  assert.match(PAGE, /<Table head=\{\["Role", \.\.\.\["Scope", "Valid", "Status"\]\.map\(\(label\) => \(\{ label, className: WIDE \}\)\), ""\]\}/);
  const row = PAGE.slice(PAGE.indexOf("const changeable = revocable && assignable.length > 0;"), PAGE.indexOf("<AssignmentHistory assignmentId="));
  // below sm: scope, validity and status listed in the Role cell, and nowhere else visible; from sm: their own columns
  assert.match(row, /<dl className="mt-2 space-y-1 text-xs sm:hidden">\n\s+<div><dt className="inline font-medium text-slate-600">Scope: <\/dt><dd className="inline">\{scopeText\(a\)\}<\/dd><\/div>\n\s+<div><dt className="inline font-medium text-slate-600">Valid: <\/dt><dd className="inline">\{valid\}<\/dd><\/div>\n\s+<div><dt className="font-medium text-slate-600">Status<\/dt><dd className="mt-0\.5">\{statusInfo\}<\/dd><\/div>/);
  assert.match(row, /<td className=\{`td text-xs \$\{WIDE\}`\}>\{scopeText\(a\)\}<\/td>\n\s+<td className=\{`td text-xs \$\{WIDE\}`\}>\{valid\}<\/td>\n\s+<td className=\{`td \$\{WIDE\}`\}>\{statusInfo\}<\/td>/);
  // every detail the status column shows is in statusInfo, which both places render
  const status = row.slice(row.indexOf("const statusInfo = ("), row.indexOf("return ["));
  for (const detail of ["<Badge code={a.status} />", "not in force now", "Revoked{a.revoked_by", "a.revoke_reason", "Managed by the Zoiko Super Admin"]) {
    assert.ok(status.includes(detail), detail);
  }
  assert.equal([...row.matchAll(/\{statusInfo\}/g)].length, 2);
  // a long code or reason wraps inside the cell; the actions stack, in the same order, each still a labelled button
  assert.match(row, /<td className="td text-\[13px\] \[overflow-wrap:anywhere\]">/);
  assert.match(row, /<div className="flex flex-col items-end gap-1 sm:flex-row sm:flex-wrap sm:justify-end">/);
  assert.deepEqual([...row.matchAll(/aria-label=\{`(History of|Change|Revoke) /g)].map((m) => m[1]), ["History of", "Change", "Revoke"]);
  // no id inside a row's repeated details, so rendering them in two places never duplicates one
  assert.doesNotMatch(status, /\bid=/);
});
