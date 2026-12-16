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
  accountChangeBlocked, accountTarget, assignableRoles, canRevoke, changeRole, filterAssignments, filterByStatus, isOpen,
  replacedReason, sameAssignment,
} from "./teamAccess.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const IAM = read("../backend/app/iam.py");
const ROUTES = read("../backend/app/routers/iam.py");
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
  assert.match(PAGE, /changeRole\(api as any, actor\.actor_id, current, choice, reason\.trim\(\)\)/);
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

test("the page offers each action only where the server would allow it, and nothing to add people", () => {
  assert.match(PAGE, /const revocable = a\.status === "ACTIVE" && !self && canRevoke\(roles, me\?\.permissions, a\.role_code\)/);
  assert.match(PAGE, /const changeable = revocable && assignable\.length > 0/);
  assert.match(PAGE, /const assignable = assignableRoles\(roles, me\?\.permissions, actor\.actor_type\)/);
  assert.match(PAGE, /Manage access/);
  // Organisation Admins stay the Zoiko Super Admin's: nothing on this page appoints, removes or invites anyone
  assert.doesNotMatch(PAGE, /\/platform\/|admin-appointments|\/organisations\/|invit[a-z]*\(/i);
  assert.match(PAGE, /Adding new people \(invitations, enterprise sign-in and SCIM provisioning, ZA-IAM-001 §03–§04\) is not available yet\./);
});
