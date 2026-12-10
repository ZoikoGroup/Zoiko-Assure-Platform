// SA3 · FE-03: the Organisation Admin appointment acknowledgement (lib/appointmentSafeguard.ts and its two dialogs).
// No test framework is installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript
// types (Node 22.18 or later). From frontend/:
//     node --test lib/appointmentSafeguard.test.mjs
// Each statement the dialogs make is checked against the backend source it describes, so a backend change that makes
// one untrue (as the endpoint that removes an Organisation Admin, SA1 BE-01, did) fails here. The dialogs' wiring is
// read from their source (.tsx cannot run here); their behaviour is covered in the browser. Nothing is written.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { acknowledgementLabel, appointmentFacts, isAcknowledged, normaliseEmail, plausibleEmail } from "./appointmentSafeguard.ts";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PLATFORM = read("../../backend/app/routers/platform.py");
const SECURITY = read("../../backend/app/security.py");
const IAM = read("../../backend/app/iam.py");
const IAM_ROUTES = read("../../backend/app/routers/iam.py");
const ADMIN = read("../components/PlatformAdmin.tsx");
const RECORD = read("../app/organisations/[id]/page.tsx");
const facts = appointmentFacts("Acme Bank plc");

/** The source of `name`'s top-level function (to the next line that starts a declaration). */
function fn(src, name) {
  const start = src.search(new RegExp(`^(export )?function ${name}\\b`, "m"));
  assert.ok(start >= 0, `${name} is defined`);
  const rest = src.slice(start + 1);
  const end = rest.search(/^(export |const |function |type |\/\*\*? )/m);
  return src.slice(start, end < 0 ? undefined : start + 1 + end);
}

test("four statements, each naming the organisation where it applies", () => {
  assert.equal(facts.length, 4);
  assert.match(facts[0], /^The person you appoint can read all of Acme Bank plc's regulatory records/);
  assert.match(facts[1], /recorded in Acme Bank plc's own audit trail/);
  assert.match(facts[2], /appointing an email address you control, or signing in with that password yourself, is not permitted/);
  assert.match(facts[3], /^Only a Super Admin can later remove an Organisation Admin \(confirmed with a security key\) or deactivate their account/);
  assert.match(facts[3], /only active Organisation Admin: their replacement must be appointed first\./);
});

test("access: an Organisation Admin holds read, manage_tenant and delegate_admin (security.py TENANT_OWNER)", () => {
  assert.match(SECURITY, /"TENANT_OWNER": \{"read", "manage_tenant", "delegate_admin"\}/);
  // The account appointed holds TENANT_OWNER (accounts.py ORG_ADMIN_ROLE), at the organisation's own scope.
  assert.match(read("../../backend/app/accounts.py"), /ORG_ADMIN_ROLE = "TENANT_OWNER"/);
  assert.match(PLATFORM, /provision_roles\(ctx\.db, admin, \[ORG_ADMIN_ROLE\]/);
  // delegate_admin appoints TENANT_SECURITY_ADMIN ("its security administrators").
  assert.match(IAM, /"TENANT_SECURITY_ADMIN": Assignability\(frozenset\(\{"HUMAN"\}\), frozenset\(\{TENANT\}\), by_permission="delegate_admin"\)/);
  assert.match(facts[0], /evidence, facts and assurance, administer the organisation and appoint its security administrators\.$/);
});

test("audit: the appointment is recorded in the organisation's own trail with the Super Admin and the email, and its people can read it", () => {
  const appoint = PLATFORM.slice(PLATFORM.indexOf("def _appoint_admin"), PLATFORM.indexOf("class EntitySpec"));
  assert.match(appoint, /audit\(ctx\.db, action="organisation\.admin_appointed", object_type="Actor", object_id=admin\.actor_id, actor=ctx\.actor,\n\s+tenant_id=tenant_id, new=ORG_ADMIN_ROLE, reason=f"Organisation Admin \{email\}"\)/);
  // The organisation's people with read access see it: GET /audit-events is the organisation's own trail ...
  assert.match(read("../../backend/app/routers/core.py"), /def audit_events\([\s\S]*?ctx: Ctx = Depends\(authorize\(\*READ\)\)/);
  // ... and its Access Log offers the platform's administration of the organisation as a category.
  assert.match(read("../components/audit-reporting/AccessLog.tsx"), /\{ value: "organisation", label: "Platform administration of this organisation" \}/);
});

test("password: both appointment routes return the temporary password to the Super Admin", () => {
  assert.equal((PLATFORM.match(/out\["initial_admin_password"\] = temp/g) ?? []).length, 2);
  assert.match(facts[2], /^You will see their temporary password once\./);
});

test("removal: only a Super Admin removes an Organisation Admin or deactivates their account, never the last active one", () => {
  // The organisation's own role registry manages only the roles in ASSIGNABILITY, and TENANT_OWNER is not one of them,
  // so nobody in the organisation can revoke the role ...
  const assignability = IAM.slice(IAM.indexOf("ASSIGNABILITY: dict"), IAM.indexOf("def _now"));
  assert.doesNotMatch(assignability, /"TENANT_OWNER"/);
  assert.match(IAM, /rule = ASSIGNABILITY\.get\(a\.role_code\)\n\s+if rule is None:\n\s+raise ctx\.deny\("ROLE_NOT_REVOCABLE"/);
  // ... or deactivate the account: the organisation's own deactivation refuses anyone holding a role the caller could not
  // revoke (SA5 BE-02).
  for (const route of ['@router.post("/principals/{principal_id}/deactivate")', '@router.post("/principals/{principal_id}/reactivate")']) {
    assert.match(IAM_ROUTES.slice(IAM_ROUTES.indexOf(route), IAM_ROUTES.indexOf("\n\n\n", IAM_ROUTES.indexOf(route))), /p = iam\.account_target\(ctx, principal_id\)/, route);
  }
  assert.match(IAM, /rule = ASSIGNABILITY\.get\(a\.role_code\)\n\s+if rule is None or not _grantor_holds\(ctx, rule\):\n\s+raise ctx\.deny\("ACCOUNT_NOT_MANAGEABLE"/);
  // The platform registry removes the role (SA5 BE-01, only after a security-key step-up) and deactivates the account (BE-02).
  const routes = [...PLATFORM.matchAll(/@router\.(get|post|patch|put|delete)\("([^"]+)"/g)].map((m) => `${m[1].toUpperCase()} ${m[2]}`);
  assert.deepEqual(routes.sort(), ["GET /organisations", "GET /organisations/{tenant_id}", "PATCH /organisations/{tenant_id}",
    "POST /organisations", "POST /organisations/{tenant_id}/admins", "POST /organisations/{tenant_id}/admins/{actor_id}/revoke",
    "POST /organisations/{tenant_id}/review", "POST /organisations/{tenant_id}/status", "POST /principals/{principal_id}/deactivate",
    "POST /principals/{principal_id}/reactivate"]);
  assert.match(PLATFORM, /def review_organisation\([^)]*ctx: Ctx = Depends\(SUPER_ADMIN_ONLY\)\)/);
  assert.match(PLATFORM, /def revoke_organisation_admin\([^)]*ctx: Ctx = Depends\(SUPER_ADMIN_STEPPED_UP\)\)/);
  assert.match(PLATFORM, /^SUPER_ADMIN_STEPPED_UP = authorize\("manage_organisations", human=True, platform=True, step_up=True\)$/m);
  // Neither leaves an ACTIVE organisation with no active Organisation Admin: the replacement is appointed first.
  assert.match(PLATFORM, /def revoke_org_admin\([\s\S]*?\n    _keep_an_admin\(db, t, p\.actor_id\)\n/);
  assert.match(PLATFORM, /def deactivate_principal\([\s\S]*?if p\.status == ACCOUNT_ACTIVE:\n\s+_keep_an_admin\(ctx\.db, t, p\.actor_id\)/);
  assert.match(PLATFORM, /if t\.status != "ACTIVE":\n\s+return\n\s+if not _has_active_admin\(db, t\.tenant_id, leaving\):\n\s+raise HTTPException\(409, LAST_ADMIN\)/);
  // Suspension also ends their access (sessions revoked, sign-in refused while suspended), as rejecting a registration does.
  assert.match(PLATFORM, /revoked = _end_organisation_sessions\(db, tenant_id\) if body\.status == "SUSPENDED" else 0/);
  assert.match(PLATFORM, /revoked = 0 if approve else _end_organisation_sessions\(db, tenant_id\)/);
  assert.match(PLATFORM, /def _end_organisation_sessions\([\s\S]*?AuthSession\.revoked_at\.is_\(None\)\)\)\.scalars\(\):\n\s+s\.revoked_at, revoked = now, revoked \+ 1/);
});

test("the acknowledgement is not sent: the API refuses unknown fields, and the dialogs' requests are unchanged", () => {
  for (const model of ["class OrganisationIn(BaseModel):", "class AdminSpec(BaseModel):"]) {
    assert.match(PLATFORM.slice(PLATFORM.indexOf(model)), /^class \w+\(BaseModel\):\n(?:\s+#[^\n]*\n)?\s+model_config = ConfigDict\(extra="forbid"(?:, \w+=\w+)*\)/, model);
  }
  assert.match(ADMIN, /api\("\/platform\/organisations", \{ method: "POST", json: \{\n\s+legal_name: f\.legal_name\.trim\(\),\n\s+entity: \{ legal_name: f\.entity_name\.trim\(\), country: f\.country\.trim\(\)\.toUpperCase\(\), registration_ref: f\.registration_ref\.trim\(\) \|\| null \},\n\s+admin: \{ display_name: f\.admin_name\.trim\(\), email: f\.admin_email\.trim\(\) \},\n\s+\} \}\)/);
  assert.match(RECORD, /\/admins`, \{ method: "POST", json: \{ display_name: name\.trim\(\), email: email\.trim\(\) \} \}\)/);
});

test("the acknowledgement is given for one address: changing it withdraws the acknowledgement", () => {
  assert.equal(isAcknowledged(null, "ada@acme.example"), false);
  const given = normaliseEmail(" Ada@Acme.Example ");
  assert.equal(given, "ada@acme.example");
  assert.equal(isAcknowledged(given, "ada@acme.example"), true);
  assert.equal(isAcknowledged(given, "  ADA@acme.example "), true, "as the server compares addresses (trimmed, lower case)");
  assert.equal(isAcknowledged(given, "ada@acme.example.com"), false, "another address");
  assert.equal(isAcknowledged(given, "ada@acme"), false, "not an address yet");
  assert.equal(isAcknowledged("", ""), false);
  assert.equal(plausibleEmail("a@b.c"), true);
  assert.equal(plausibleEmail("a@b"), false);
  assert.match(acknowledgementLabel("ada@acme.example"), /^I confirm that ada@acme\.example belongs to the person being appointed, that I do not control it/);
  assert.match(acknowledgementLabel(""), /^I confirm that this email address belongs/);
});

test("Create organisation and Appoint cannot be submitted without the acknowledgement for the address entered", () => {
  const create = fn(ADMIN, "CreateOrganisation");
  assert.match(create, /const ready = [\s\S]*?&& isAcknowledged\(ackFor, f\.admin_email\);/);
  assert.match(create, /if \(!ready \|\| busy\.current\) return;/, "Enter in a field submits nothing either");
  assert.match(create, /<Button type="submit" form=\{formId\} variant="primary" disabled=\{!ready\}/);
  const appoint = fn(RECORD, "AppointAdmin");
  assert.match(appoint, /const valid = [\s\S]*?&& isAcknowledged\(ackFor, email\);/);
  assert.match(appoint, /if \(!valid \|\| busy\.current\) return;/);
  assert.match(appoint, /<Button type="submit" form=\{formId\} variant="primary" disabled=\{!valid\}/);
  // Shown inside each form, after the admin's details and before its buttons; unavailable while the request runs.
  for (const [src, email] of [[create, "f.admin_email"], [appoint, "email"]]) {
    const form = src.slice(src.indexOf("<form id={formId}"), src.indexOf("</form>"));
    assert.ok(form.indexOf("<AppointmentAcknowledgement") > form.indexOf('type="email"'), "after the email field");
    assert.match(form, new RegExp(`<AppointmentAcknowledgement [^>]*email=\\{${email.replace(".", "\\.")}\\} ackFor=\\{ackFor\\}[\\s\\S]*?disabled=\\{a\\.busy\\} \\/>`));
  }
  // The component: the statements, then the checkbox, available once an address is entered.
  const ack = fn(ADMIN, "AppointmentAcknowledgement");
  assert.match(ack, /appointmentFacts\(organisation\)/);
  assert.match(ack, /<Checkbox checked=\{isAcknowledged\(ackFor, email\)\} disabled=\{disabled \|\| !entered\}/);
  assert.match(ack, /onChange=\{\(e\) => onAck\(e\.target\.checked \? normaliseEmail\(email\) : null\)\}/);
});
