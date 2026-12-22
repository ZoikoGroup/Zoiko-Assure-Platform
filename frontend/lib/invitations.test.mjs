// Organisation employee invitations (lib/invitations.ts; backend app/invitations.py): early validation, the request
// body, which invitations an administrator may resend or withdraw, the wording of delivery and of refused links, and that
// the frontend and backend agree on codes, limits and routes. From frontend/:
//     node --test lib/invitations.test.mjs
// Node's built-in runner strips the TypeScript types (Node 22.18 or later). The backend source and the pages' sources are
// only read. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { register } from "node:module";

register("data:text/javascript," + encodeURIComponent(`
export async function resolve(specifier, context, next) {
  if (/^\\.\\.?\\//.test(specifier) && !/\\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
    try { return await next(specifier + ".ts", context); } catch {}
  }
  return next(specifier, context);
}`));

const inv = await import("./invitations.ts");
const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const BACKEND = read("../../backend/app/invitations.py");
const PAGE = read("../app/admin/users/page.tsx");
const ACCEPT = read("../app/accept-invitation/page.tsx");
const ACCESS = JSON.parse(read("./screen-access.json"));

const OPTIONS = {
  roles: [
    { role_code: "CCO", scope_types: ["LEGAL_ENTITY", "TENANT"], permissions: [], assigned_by_permission: "manage_role_assignments" },
    { role_code: "TENANT_SECURITY_ADMIN", scope_types: ["TENANT"], permissions: [], assigned_by_permission: "delegate_admin" },
  ],
  entities: [{ entity_id: "e1", legal_name: "Entity One", country: "DE" }],
};
const NOW = new Date("2026-12-22T10:00:00Z");
const draft = (over = {}) => ({ display_name: "Pat Example", email: "pat@example.com", principal_type: "HUMAN", roles: [], reason: "Joining the team", ...over });
const role = (over = {}) => ({ role_code: "CCO", scope_type: "TENANT", scope_id: "", valid_from: "", valid_to: "", ...over });

test("a complete invitation passes; each missing or wrong field is named", () => {
  assert.equal(inv.inviteProblem(draft(), OPTIONS, NOW), null);
  assert.equal(inv.inviteProblem(draft({ roles: [role(), role({ role_code: "TENANT_SECURITY_ADMIN" })] }), OPTIONS, NOW), null);
  assert.match(inv.inviteProblem(draft({ display_name: " P " }), OPTIONS, NOW), /full name/);
  assert.match(inv.inviteProblem(draft({ email: "" }), OPTIONS, NOW), /work email/);
  assert.match(inv.inviteProblem(draft({ email: "not-an-address" }), OPTIONS, NOW), /valid email/);
  assert.match(inv.inviteProblem(draft({ principal_type: "SERVICE" }), OPTIONS, NOW), /Only people/);
  assert.match(inv.inviteProblem(draft({ reason: "  " }), OPTIONS, NOW), /reason/);
  assert.match(inv.inviteProblem(draft({ reason: "x".repeat(501) }), OPTIONS, NOW), /at most 500/);
});

test("only roles the server offered, at a scope they allow, once each, with a sensible validity", () => {
  assert.match(inv.inviteProblem(draft({ roles: [role({ role_code: "TENANT_OWNER" })] }), OPTIONS, NOW), /role you can grant/);
  assert.match(inv.inviteProblem(draft({ roles: [role()] }), null, NOW), /role you can grant/);
  assert.match(inv.inviteProblem(draft({ roles: [role({ role_code: "TENANT_SECURITY_ADMIN", scope_type: "LEGAL_ENTITY", scope_id: "e1" })] }), OPTIONS, NOW), /scope/);
  assert.match(inv.inviteProblem(draft({ roles: [role({ scope_type: "LEGAL_ENTITY" })] }), OPTIONS, NOW), /legal entity/);
  assert.match(inv.inviteProblem(draft({ roles: [role(), role()] }), OPTIONS, NOW), /twice/);
  assert.equal(inv.inviteProblem(draft({ roles: [role(), role({ scope_type: "LEGAL_ENTITY", scope_id: "e1" })] }), OPTIONS, NOW), null);
  assert.match(inv.inviteProblem(draft({ roles: [role({ valid_from: "2026-12-21T10:00" })] }), OPTIONS, NOW), /past/);
  assert.match(inv.inviteProblem(draft({ roles: [role({ valid_from: "2026-12-30T10:00", valid_to: "2026-12-29T10:00" })] }), OPTIONS, NOW), /after its start/);
  assert.match(inv.inviteProblem(draft({ roles: Array.from({ length: 21 }, () => role()) }), OPTIONS, NOW), /at most 20/);
});

test("the request body: trimmed text, entity only for an entity scope, instants for local dates", () => {
  const body = inv.inviteBody(draft({ display_name: "  Pat  ", email: " pat@example.com ", reason: " Why ",
    roles: [role({ scope_id: "e1" }), role({ role_code: "CCO", scope_type: "LEGAL_ENTITY", scope_id: "e1", valid_to: "2027-01-01T09:00" })] }));
  assert.equal(body.display_name, "Pat");
  assert.equal(body.email, "pat@example.com");
  assert.equal(body.reason, "Why");
  assert.equal(body.principal_type, "HUMAN");
  assert.deepEqual(body.roles[0], { role_code: "CCO", scope_type: "TENANT", scope_id: null, valid_from: null, valid_to: null });
  assert.equal(body.roles[1].scope_id, "e1");
  assert.equal(body.roles[1].valid_to, new Date("2027-01-01T09:00").toISOString());
  assert.deepEqual(Object.keys(body).sort(), ["display_name", "email", "principal_type", "reason", "roles"]);  // no server-owned fields
});

test("resend and withdraw: open invitations whose every role the administrator may grant", () => {
  const sa = { status: "PENDING", roles: [{ role_code: "TENANT_SECURITY_ADMIN" }] };
  assert.equal(inv.canManage(sa, ["TENANT_SECURITY_ADMIN"]), true);
  assert.equal(inv.canManage(sa, ["CCO"]), false);
  assert.equal(inv.canManage({ status: "EXPIRED", roles: [] }, []), true);
  assert.equal(inv.canManage({ status: "ACCEPTED", roles: [] }, ["CCO"]), false);
  assert.equal(inv.canManage({ status: "REVOKED", roles: [] }, ["CCO"]), false);
});

test("delivery is never described as delivered; the development outbox says nothing was sent", () => {
  assert.match(inv.deliveryText("DEVELOPMENT_OUTBOX"), /not sent to anyone/);
  assert.match(inv.deliveryText("SMTP"), /handed to/);
  assert.match(inv.deliveryText("UNAVAILABLE"), /can't be sent/);
  for (const d of ["SMTP", "DEVELOPMENT_OUTBOX", "UNAVAILABLE", undefined]) assert.doesNotMatch(inv.deliveryText(d), /\bdelivered\b/);
  for (const channel of ["SMTP", "DEVELOPMENT_OUTBOX", "UNAVAILABLE"]) assert.ok(BACKEND.includes(`"${channel}"`), channel);
});

test("a refused link: every error code the backend answers has its own wording", () => {
  const codes = { TOKEN_INVALID: "invalid", INVITATION_EXPIRED: "expired", INVITATION_REVOKED: "revoked", INVITATION_USED: "used",
                  INVITATION_UNAVAILABLE: "unavailable", INVITATION_ACCOUNT_EXISTS: "account_exists" };
  for (const [code, state] of Object.entries(codes)) {
    assert.ok(BACKEND.includes(`"${code}"`), `backend answers ${code}`);
    assert.equal(inv.linkState(code), state);
    assert.ok(inv.LINK_TEXT[state].title && inv.LINK_TEXT[state].text, state);
  }
  assert.equal(inv.linkState("RATE_LIMITED", 429), "rate_limited");
  assert.equal(inv.linkState("SOMETHING_ELSE", 500), "error");
  assert.equal(inv.LINK_TEXT.used.signIn, true);
  assert.match(inv.LINK_TEXT.account_exists.text, /administrator/);
});

test("validity in words", () => {
  const fmt = (v) => v.slice(0, 10);
  assert.equal(inv.validityText({ valid_from: null, valid_to: null }, fmt), "from acceptance, open-ended");
  assert.equal(inv.validityText({ valid_from: "2027-01-01T00:00:00Z", valid_to: "2027-06-30T00:00:00Z" }, fmt), "from 2027-01-01, until 2027-06-30");
});

test("limits and routes agree with the backend; the pages call only its invitation routes", () => {
  assert.ok(BACKEND.includes(`MAX_ROLES = ${inv.MAX_ROLES}`));
  assert.ok(BACKEND.includes("min_length=2, max_length=120"), "name limits");
  assert.ok(BACKEND.includes("min_length=3, max_length=500"), "reason limits");
  assert.ok(BACKEND.includes("INVITATION_TTL = timedelta(hours=24)"), "A13 lifetime");
  for (const route of ['"/invitations/options"', '"/invitations"', '"/invitations/{invitation_id}/resend"', '"/invitations/{invitation_id}/revoke"',
                       '"/invitations/lookup"', '"/invitations/accept"']) {
    assert.ok(BACKEND.includes(route), route);
  }
  assert.match(PAGE, /api<Invitation>\("\/invitations", \{ method: "POST", json: inviteBody\(draft\) \}\)/);
  assert.match(PAGE, /\/invitations\/\$\{encodeURIComponent\(inv\.invitation_id\)\}\/resend/);
  assert.match(PAGE, /\/invitations\/\$\{encodeURIComponent\(invitation\.invitation_id\)\}\/revoke/);
  assert.match(ACCEPT, /publicPost<LinkView>\("\/auth\/invitations\/lookup", \{ token \}\)/);
  assert.match(ACCEPT, /publicPost<Accepted>\("\/auth\/invitations\/accept", \{ token, new_password: password \}\)/);
  assert.match(ACCEPT, /window\.history\.replaceState\(null, "", "\/accept-invitation"\)/, "the token leaves the address bar once read");
});

test("the invitation panel is shown to the role administrators the backend serves it to", () => {
  assert.deepEqual(ACCESS.panels.invitations.reads, ["/invitations/options", "/invitations"]);
  assert.deepEqual([...ACCESS.panels.invitations.perms].sort(), ["delegate_admin", "manage_role_assignments"]);
  assert.match(PAGE, /holds\(PANELS\.invitations\.perms, me\?\.permissions\)/);
  assert.match(PAGE, /Invite member/);
  assert.doesNotMatch(PAGE, /invitations, enterprise sign-in and SCIM provisioning, ZA-IAM-001 §03–§04\) is not available yet/);
  assert.match(PAGE, /Enterprise sign-in and SCIM provisioning \(ZA-IAM-001 §03–§04\) are not available yet/);
});
