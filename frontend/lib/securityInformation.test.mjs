// T10: the security information the Super Admin reads, checked against the backend source it describes:
//   * Identity Integrations (components/PlatformIdentity.tsx, /admin/identity for persona "platform");
//   * the TENANT_OWNER entry of the role catalogue (components/PlatformUsers.tsx, Users & Roles > Role catalogue).
// A backend change that makes a statement untrue fails here, and the outdated claims (no OIDC, no MFA, one sign-in method
// for everyone, "No API revokes it yet") cannot return. The .tsx files cannot run under node --test, so their text is read
// from source; the browser check renders them. Nothing is written or requested. From frontend/:
//     node --test lib/securityInformation.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const BACKEND_APP = new URL("../../backend/app/", import.meta.url);
const AUTH = read("../../backend/app/auth.py");
const SECURITY = read("../../backend/app/security.py");
const FEDERATION = read("../../backend/app/federation.py");
const REGISTRATION = read("../../backend/app/registration.py");
const STEP_UP = read("../../backend/app/step_up.py");
const ENROLMENT = read("../../backend/app/enrolment.py");
const PLATFORM = read("../../backend/app/routers/platform.py");
const MFA_PAUSE = read("../../backend/app/mfa_pause.py");
const IAM = read("../../backend/app/iam.py");
const IDENTITY = read("../components/PlatformIdentity.tsx");
const USERS = read("../components/PlatformUsers.tsx");

/** Python source without docstrings and comments, so a statement is matched against code only. */
const pyCode = (src) => src.replace(/("""|''')[\s\S]*?\1/g, "").replace(/#[^\n]*/g, "");

/** Every backend module (backend/app, recursively), as code only. */
const MODULES = readdirSync(BACKEND_APP, { recursive: true })
  .map(String).filter((f) => f.endsWith(".py")).map((f) => f.replace(/\\/g, "/"))
  .map((name) => ({ name, code: pyCode(readFileSync(new URL(name, BACKEND_APP), "utf8").replace(/\r\n/g, "\n")) }));
/** The modules whose code calls `fn` (its definition is not a call). */
const callers = (fn) => MODULES.flatMap(({ name, code }) =>
  Array(code.replace(new RegExp(`def ${fn}\\(`, "g"), "").split(`${fn}(`).length - 1).fill(name));

/** The source of a top-level Python function: its first line, then everything to the next top-level statement. */
function pyFn(src, name) {
  const start = src.search(new RegExp(`^def ${name}\\(`, "m"));
  assert.ok(start >= 0, `${name} is defined`);
  const body = src.indexOf("\n", start) + 1;
  const end = src.slice(body).search(/^(?=\S)(?!\))/m);  // a signature's closing ")" at column 0 is not the end
  return src.slice(start, end < 0 ? undefined : body + end);
}

/** `parts` appear in `src` in this order. */
function ordered(src, parts, what) {
  let at = -1;
  for (const p of parts) {
    const i = src.indexOf(p, at + 1);
    assert.ok(i > at, `${what}: "${p}" follows what precedes it`);
    at = i;
  }
}

/** The capability cards of one of PlatformIdentity's lists, in order. */
function cards(name) {
  const start = IDENTITY.indexOf(`const ${name}: Capability[] = [`);
  assert.ok(start >= 0, `${name} is defined`);
  const list = IDENTITY.slice(start, IDENTITY.indexOf("\n];", start));
  return [...list.matchAll(/\{ title: "([^"]+)", icon: (\w+),\s*detail: "([^"]+)" \}/g)]
    .map(([, title, icon, detail]) => ({ title, icon, detail }));
}
const IN_PLACE = cards("IN_PLACE");
const NOT_AVAILABLE = cards("NOT_AVAILABLE");
const card = (list, title) => {
  const c = list.find((x) => x.title === title);
  assert.ok(c, `card "${title}"`);
  return c;
};

const OIDC = "People in customer organisations can sign in with Microsoft, Google, Apple or a company identity provider, wherever the server has that provider set up; this page does not show which are. A provider is connected to an existing account only after one sign-in with that account's password, never by email address alone. Zoiko staff accounts cannot sign in this way.";
const SUPER_ADMIN_KEYS = "Super Admins confirm every sign-in with a registered security key after their password; there is no password-only fallback. Each change to an organisation, its Organisation Admins or an account's status is confirmed with the key again. The first key needs a single-use code from a Zoiko operator, and a lost key is replaced only through an independently approved recovery. Other Zoiko staff are not asked for a key.";
const ORGANISATION_MFA = "A second step at sign-in for people in customer organisations. Their accounts cannot register security keys, and Zoiko Assure neither requires nor checks a second factor at their identity provider.";
const SAML = "Signing in through an identity provider that uses SAML. Only OpenID Connect providers are supported.";
const SCOPE = /<span className="font-semibold text-fg">Sign-in differs for Zoiko staff and organisation accounts\.<\/span> Zoiko staff sign in with their email\n\s+address and password, and Super Admins also confirm every sign-in with a security key\. People in customer organisations can also use an\n\s+OpenID Connect provider that the server offers\. No organisation has an identity integration of its own: providers are set up for the whole\n\s+platform\./;
const TENANT_OWNER = "The Zoiko Super Admin, when creating an organisation or from its record in Tenants & Entities; self-registration also gives it to the person who registers a new organisation. Only the Super Admin can remove it, from that record, with a reason and a security-key confirmation. Removal ends the person's sessions and is refused if it would leave an active organisation without an active Organisation Admin.";

/* ----------------------------------------------------------------------------------------------- OpenID Connect */
test("OIDC (backend): federated sign-in is implemented and mounted, for organisation accounts only", () => {
  const main = read("../../backend/app/main.py");
  assert.match(main, /^ROUTERS = \(auth\.router, registration\.router, federation\.router,/m);
  assert.match(main, /for r in ROUTERS:\n\s+app\.include_router\(r, prefix="\/api"\)/);
  assert.match(FEDERATION, /^router = APIRouter\(prefix="\/auth"\)$/m);
  for (const route of ['@router.post("/sso/{provider_id}/start")', '@router.get("/sso/{provider_id}/callback")',
    '@router.post("/sso/{provider_id}/callback")', '@router.post("/sso/exchange")']) {
    assert.ok(FEDERATION.includes(route), route);
  }
  // Four providers, a company one among them; each offered only when its settings are present (the page can't know).
  assert.match(FEDERATION, /^PROVIDER_IDS = \("microsoft", "google", "apple", "sso"\)$/m);
  assert.match(FEDERATION, /^LABELS = \{"microsoft": "Microsoft", "google": "Google", "apple": "Apple", "sso": "Company SSO"\}$/m);
  assert.match(pyFn(FEDERATION, "provider_options"), /"enabled": p is not None and links_safe\(\)/);
  assert.match(pyFn(FEDERATION, "provider"), /if not \(cid and secret\):\n\s+return None/);
  assert.match(pyFn(REGISTRATION, "auth_options"), /"providers": provider_options\(\)/);
  // Platform accounts (no organisation) never sign in through a provider.
  const resolve = pyFn(FEDERATION, "_resolve");
  assert.match(resolve, /or not actor\.tenant_id\):\n\s+raise Refused\("ACCOUNT_UNAVAILABLE"\)/);
  assert.match(resolve, /if not actor\.tenant_id:\n\s+raise Refused\("ACCOUNT_NOT_ELIGIBLE"\)/);
  assert.match(FEDERATION, /Zoiko platform accounts \(no organisation\) never sign in through a provider\./);
  // An existing account: never linked by email; connected by link_identity only after the account's password is checked.
  assert.match(resolve, /flow\.outcome = "LINK_REQUIRED"/);
  assert.doesNotMatch(pyCode(resolve), /AuthIdentity\(/, "_resolve never links an identity itself");
  assert.match(pyFn(FEDERATION, "link_identity"), /or ensure_utc\(flow\.exchanged_at\) \+ LINK_TTL < now or not actor\.tenant_id/);
  assert.match(pyFn(AUTH, "login"), /out = _login\(body, request, db\)/);
  ordered(pyFn(AUTH, "_login"), ["if not check_password(body.password, cred.password_hash):", "link_identity(db, actor, body.link_ticket)"],
    "auth.py _login (POST /auth/login)");
  assert.deepEqual(callers("link_identity"), ["auth.py"], "login is the only caller");
  // ... and the frontend already has the flow: buttons from GET /auth/options, the start, and the exchange.
  assert.match(read("./authApi.ts"), /fetch\(`\$\{API\}\/auth\/options`/);
  assert.match(read("../components/auth/SsoButtons.tsx"), /publicPost<\{ authorize_url: string \}>\(`\/auth\/sso\/\$\{p\.id\}\/start`/);
  assert.match(read("../app/login/sso/page.tsx"), /publicPost<Exchange>\("\/auth\/sso\/exchange"/);
});

test("OIDC (page): listed as implemented with its real scope, never as unavailable", () => {
  const c = card(IN_PLACE, "Single sign-on with OpenID Connect");
  assert.equal(c.icon, "Network");
  assert.equal(c.detail, OIDC);
  // Its providers are the backend's labels (the fourth, "Company SSO", is a company's own provider; its label is configurable).
  for (const label of ["Microsoft", "Google", "Apple"]) assert.match(FEDERATION, new RegExp(`"${label}"`), label);
  assert.match(FEDERATION, /_env\("ZA_OIDC_SSO_LABEL"\)\[:40\] or LABELS\["sso"\]/);
  assert.ok(!NOT_AVAILABLE.some((x) => /OIDC|OpenID|single sign-on/i.test(`${x.title} ${x.detail.replace(SAML, "")}`)),
    "OpenID Connect is not offered as unavailable");
  assert.match(IDENTITY, SCOPE);
  assert.match(IDENTITY, /it describes the platform as it is built, not which sign-in providers this server has set up\.<\/p>/);
});

/* ------------------------------------------------------------------------------------------------- SAML, SCIM */
test("SAML and SCIM: no backend code implements either, and the page lists both as not available", () => {
  assert.match(FEDERATION, /SAML is not supported\./);
  assert.ok(MODULES.length > 20 && MODULES.some((m) => m.name === "routers/platform.py"), "the backend's modules were found");
  for (const { name, code } of MODULES) {
    assert.doesNotMatch(name, /saml|scim/i, `no ${name} module`);
    assert.doesNotMatch(code, /saml|scim/i, `${name}: no SAML or SCIM outside comments (no route, no client)`);
  }
  assert.doesNotMatch(read("../../backend/requirements.txt"), /saml|scim/i, "no SAML or SCIM library");
  assert.equal(card(NOT_AVAILABLE, "SAML-based authentication").detail, SAML);
  assert.equal(card(NOT_AVAILABLE, "SCIM user provisioning").detail,
    "Creating, updating and removing accounts automatically from an identity provider.");
  assert.match(IDENTITY, /None of these is implemented in the backend, so there is nothing to configure or connect for them here\./);
});

/* ------------------------------------------------------------------------------------------- MFA, security keys */
test("MFA (backend): a security key at every sign-in, required of Super Admins only, with no password-only path", () => {
  assert.match(AUTH, /^MFA_PERMISSIONS = frozenset\(\{"manage_organisations"\}\)$/m);
  // Whom it applies to (mfa_applies), and that nothing but the local-development pause (the next test) lifts it.
  const applies = pyCode(pyFn(AUTH, "mfa_applies"));
  assert.match(applies, /if actor\.tenant_id is not None or actor\.actor_type != "HUMAN":\n\s+return False/);
  assert.match(applies, /return any\(role_permissions\(a\.role_code\) & MFA_PERMISSIONS for a in active_assignments\(db, actor\)\)/);
  assert.equal(applies.match(/\breturn\b/g).length, 2, "no other way out");
  assert.match(pyCode(pyFn(AUTH, "mfa_required")),
    /-> bool:\n\s+if actor\.tenant_id is not None or actor\.actor_type != "HUMAN" or mfa_pause\.paused\(\):\n\s+return False\n\s+return mfa_applies\(db, actor\)\s*$/);
  // The only role conferring manage_organisations is SUPER_ADMIN: other Zoiko staff roles are not asked for a key.
  const from = SECURITY.indexOf("ROLE_PERMISSIONS: dict[str, set[str]] = {");
  assert.ok(from >= 0, "ROLE_PERMISSIONS is defined");
  const perms = SECURITY.slice(from, SECURITY.indexOf("\n}\n", from));
  const roles = [...perms.matchAll(/"([A-Z_]+)": \{([^}]*)\}/g)];
  assert.ok(roles.length >= 15, "the role permission map was read");
  assert.deepEqual(roles.filter(([, , p]) => /"manage_organisations"/.test(p)).map(([, r]) => r), ["SUPER_ADMIN"]);
  for (const staff of ["CONNECTOR_CERTIFICATION_MANAGER", "CONTENT_ANALYST", "ENCODING_ENGINEER", "CONTENT_LEGAL_REVIEWER", "CONTENT_RELEASE_MANAGER"]) {
    assert.ok(roles.some(([, r]) => r === staff), `${staff} is a platform role without the requirement`);
  }
  // Until confirmed with a key, a password-only session reaches nothing but the routes that set that up.
  assert.match(pyCode(SECURITY), /if sess\.step_up_at is None and route not in MFA_SETUP_ROUTES and mfa_required\(db, actor\):\n\s+raise HTTPException\(403, MFA_REQUIRED if active_key_count\(db, actor\.actor_id\)\n\s+else MFA_ENROLMENT_REQUIRED\)/);
});

test("MFA (backend): its pause is for one developer's own machine: the API refuses to start with it anywhere else", () => {
  assert.match(MFA_PAUSE, /^FLAG = "ZA_DEV_PAUSE_SUPER_ADMIN_MFA"$/m);
  assert.match(MFA_PAUSE, /^ENVIRONMENT = "development"/m);
  const violation = pyCode(pyFn(MFA_PAUSE, "violation"));
  ordered(violation, [
    'if value in ("", "0"):\n        return None',  // off unless asked for
    'if value != "1":\n        return f"Refusing to start:',
    'stage = (env.get("ZA_ENVIRONMENT") or "").strip().lower()\n    if stage != ENVIRONMENT:\n        return (f"Refusing to start:',
    'if not (rp_id == "localhost" or rp_id.endswith(".localhost")):\n        return (f"Refusing to start:',
    "return None",
  ], "violation");
  assert.equal(violation.match(/return None/g).length, 2, "no other setting is accepted");
  assert.match(pyCode(pyFn(MFA_PAUSE, "paused")), /return \(env\.get\(FLAG\) or ""\)\.strip\(\) == "1" and violation\(env\) is None\s*$/);
  assert.match(pyCode(read("../../backend/app/main.py")), /^if _mfa_pause := mfa_pause\.violation\(\):\n\s+raise RuntimeError\(_mfa_pause\)$/m);
  // It wraps the key routes' guards: the guard is applied first, and the pause can then only refuse.
  assert.match(pyCode(pyFn(STEP_UP, "_unless_paused")), /def paused_guard\(ctx: Ctx = Depends\(guard\)\) -> Ctx:\n\s+if mfa_pause\.paused\(\):\n\s+raise HTTPException\(409, mfa_pause\.MFA_PAUSED\)\n\s+return ctx\n/);
});

test("MFA (backend): every Super Admin registry write needs its own security-key confirmation", () => {
  assert.match(pyFn(PLATFORM, "_confirmed"), /return authorize\("manage_organisations", human=True, platform=True, step_up=action, step_up_subject=subject,/);
  const confirmed = new Set([...PLATFORM.matchAll(/^([A-Z_]+) = _confirmed\(/gm)].map((m) => m[1]));
  const writes = [...PLATFORM.matchAll(/^@router\.(post|put|patch|delete)\("([^"]+)"[^\n]*\n(?:@[^\n]*\n)*def \w+\(([\s\S]*?)\)(?: -> [^:\n]+)?:\n/gm)];
  assert.ok(writes.length >= 10, "every write route was read");
  for (const [, method, path, params] of writes) {
    const guards = [...params.matchAll(/Depends\(([A-Z_]+)\)/g)].map((m) => m[1]);
    assert.ok(guards.length > 0 && guards.every((g) => confirmed.has(g)), `${method.toUpperCase()} ${path}: guarded by a key confirmation`);
  }
  // ... covering organisations, their admins and account status, as the page says.
  for (const action of ["organisation.create", "organisation.edit", "organisation.status", "organisation.appoint_admin",
    "organisation.revoke_admin", "principal.deactivate", "principal.reactivate"]) {
    assert.match(PLATFORM, new RegExp(`_confirmed\\(\\s*"${action.replace(".", "\\.")}"`), action);
  }
});

test("security keys (backend): platform accounts only; the first key needs an operator's code; recovery is approved independently", () => {
  assert.match(STEP_UP, /^PLATFORM_SELF = _unless_paused\(authenticated\(human=True, platform=True\)\)$/m);
  for (const fn of ["registration_options", "register", "step_up_options", "step_up", "action_options", "key_revocation_options",
    "revoke_key", "request_recovery"]) {
    assert.match(STEP_UP, new RegExp(`^def ${fn}\\([^\\n]*ctx: Ctx = Depends\\(PLATFORM_SELF\\)\\)`, "m"), fn);
  }
  const status = pyCode(pyFn(STEP_UP, "step_up_status"));
  assert.match(status, /\n    available = ctx\.actor\.tenant_id is None and ctx\.actor\.actor_type == "HUMAN"\n/);
  assert.match(status, /return utc_instants\(\{"credentials": keys, \*\*out, "available": available\}\)/);
  // The first key: a code, and nothing else, authorises it.
  assert.match(pyFn(STEP_UP, "register"), /elif not existing:\n\s+raise _failed\(ctx, failed, "ENROLMENT_CODE_REQUIRED"/);
  const issuers = [...pyCode(STEP_UP).matchAll(/issue_code\([\s\S]*?purpose=(\w+)/g)].map((m) => m[1]);
  assert.deepEqual(issuers, ["RECOVERY"], "the API issues recovery codes only, on an approval");
  assert.deepEqual(callers("issue_code").sort(), ["enrolment.py", "step_up.py"], "no other module issues a code");
  assert.match(pyCode(ENROLMENT), /code, row = issue_code\(db, actor=actor, purpose=RECOVERY if a\.recovery else FIRST_KEY,/);
  // A recovery is decided by another Super Admin, never its requester (or by two operators in an emergency).
  assert.match(STEP_UP, /^RECOVERY_APPROVER = _unless_paused\(authorize\("manage_organisations", human=True, platform=True\)\)$/m);
  assert.match(STEP_UP, /raise ctx\.deny\("SELF_APPROVAL", "A recovery request is decided by someone other than its requester\."/);
  assert.match(ENROLMENT, /if len\(second\) < 2 or second\.casefold\(\) == issued_by\.casefold\(\) or len\(incident\) < 2:/);
});

test("MFA (page): implemented for Super Admins, not available for organisation accounts", () => {
  const keys = card(IN_PLACE, "Security keys for Super Admins (MFA)");
  assert.equal(keys.icon, "Fingerprint");
  assert.equal(keys.detail, SUPER_ADMIN_KEYS);
  const org = card(NOT_AVAILABLE, "Multi-factor authentication for organisation accounts");
  assert.equal(org.icon, "Smartphone");
  assert.equal(org.detail, ORGANISATION_MFA);
  // "neither requires nor checks a second factor at their identity provider": no claim about one is read.
  assert.doesNotMatch(pyCode(FEDERATION), /\bamr\b|\bacr\b/);
});

/* ------------------------------------------------------------------------------------- the outdated claims */
test("the outdated OIDC, MFA and single-method claims do not return", () => {
  for (const stale of [/No OIDC, SAML, SCIM or MFA exists/, /wait on platform identity and security architecture/,
    /pending platform-level identity and security architecture decisions/i, /One sign-in method for everyone/i,
    /Single sign-on \(OIDC\)/, /title: "Multi-factor authentication \(MFA\)"/, /A second verification step at sign-in, in addition to the password/,
    /capabilities that are not enabled yet/i, />Not enabled</, />In use</, /\bno (?:MFA|multi-factor)\b/i, /\bnot yet available\b/i,
    /Identity-provider capabilities that the platform does not offer yet/]) {
    assert.doesNotMatch(IDENTITY, stale, String(stale));
  }
  assert.deepEqual(IN_PLACE.map((c) => c.title), ["Email and password", "Security keys for Super Admins (MFA)",
    "Single sign-on with OpenID Connect", "Temporary lockout", "Revocable server-side sessions", "Enrolment links for Organisation Admins"]);
  assert.deepEqual(NOT_AVAILABLE.map((c) => c.title), ["SAML-based authentication", "SCIM user provisioning",
    "Multi-factor authentication for organisation accounts"]);
  assert.ok(!NOT_AVAILABLE.some((c) => /Super Admin|security key/i.test(c.title)), "Super Admin keys are not listed as unavailable");
  assert.match(IDENTITY, /<CircleCheck size=\{12\} strokeWidth=\{2\.5\} aria-hidden \/>Implemented\n/);
  assert.match(IDENTITY, /<CircleOff size=\{12\} strokeWidth=\{2\.5\} aria-hidden \/>Not implemented\n/);
  // The source comment's account of the backend says the same.
  assert.match(IDENTITY, /every sign-in of a Super Admin \(the only role conferring manage_organisations\) confirmed\n\s+with a registered security key, with no password-only fallback \.+ auth\.py \(MFA_PERMISSIONS, mfa_required\)/);
  assert.match(IDENTITY, /OpenID Connect sign-in \(Microsoft, Google, Apple, a company provider\) for organisation\n\s+accounts only/);
  assert.match(IDENTITY, /Not implemented: SAML \("SAML is not supported", federation\.py\), SCIM provisioning \(no route serves it\) and any second\n\s+factor for organisation accounts/);
});

test("evidence connectors sign nobody in: Entra ID is an evidence connector; Microsoft sign-in is OpenID Connect", () => {
  const seed = read("../../backend/app/seed.py");
  assert.match(seed, /ConnectorDefinition\(key="entra-id", name="Microsoft Entra ID", provider="Microsoft", source_class="IDENTITY",/);
  assert.match(seed, /supported_objects=\["users", "authenticationMethods"\]/);
  for (const [name, src] of [["auth.py", AUTH], ["federation.py", FEDERATION]]) {
    assert.doesNotMatch(pyCode(src), /connector/i, `${name} signs in without any connector`);
  }
  assert.match(FEDERATION, /ZA_OIDC_MICROSOFT_CLIENT_ID/);
  assert.match(IDENTITY, /<Alert tone="info" title="Evidence integrations are not sign-in integrations">\n\s+Evidence integrations, such as the Microsoft Entra ID connector, read workforce and authentication-method records from an\n\s+organisation&apos;s systems so that its controls can be assessed\. They do not sign anyone in to Zoiko Assure\. Signing in with a Microsoft\n\s+account is the separate OpenID Connect sign-in above, set up on the server rather than through a connector\.\n\s+<\/Alert>/);
});

test("layout preserved: the same sections, cards and chips in the same order, and still no request", () => {
  ordered(IDENTITY, [
    '<RegistryHeading kicker="Zoiko platform administration" title="Identity Integrations">',
    "<RegistryScope>",
    '<RegistrySection title="How sign-in works today" aside={<Chip tone="active" />}',
    '<ul aria-label="How sign-in works today" className="grid gap-3 md:grid-cols-2">',
    '{IN_PLACE.map((c) => <li key={c.title} className="min-w-0"><CapabilityCard c={c} /></li>)}',
    '<RegistrySection title="Not available" description="Identity capabilities that Zoiko Assure does not offer.">',
    '<ul aria-label="Not available" className="grid gap-3 md:grid-cols-2">',
    '{NOT_AVAILABLE.map((c) => <li key={c.title} className="min-w-0"><CapabilityCard c={c} status={<Chip tone="off" />} /></li>)}',
    '<Alert tone="info" title="Evidence integrations are not sign-in integrations">',
    '<RegistrySection title="Related administration">',
    "{RELATED.map((r) => (",
  ], "PlatformIdentity");
  assert.match(IDENTITY, /<article aria-label=\{c\.title\} className="flex h-full gap-3 rounded-card border border-line bg-surface-card p-4">/);
  assert.match(IDENTITY, /href: "\/admin\/users", title: "Users & Roles", icon: Users,\n\s+detail: "Your own access, security keys and sessions, the Zoiko staff accounts and every organisation's Organisation Admins\." \}/);
  assert.match(IDENTITY, /href: "\/organisations", title: "Tenants & Entities", icon: Building2,\n\s+detail: "Tenant management: create organisations, change their status, and appoint or remove Organisation Admins\." \}/);
  // Informational only: nothing is fetched.
  const imports = [...IDENTITY.matchAll(/^import (?:type )?[^;]*? from "([^"]+)";$/gm)].map((m) => m[1]);
  assert.deepEqual(imports, ["next/link", "react", "react", "lucide-react", "lucide-react", "./ds", "./PlatformAdmin", "./ui"]);
  assert.doesNotMatch(IDENTITY, /\bfetch\(|\bapi\(|useApi|useEffect\(\(\) => \{ (?!setTitle)/);
  assert.match(read("../app/admin/identity/page.tsx"), /if \(me && personaOf\(me\) === "platform"\) return <PlatformIdentity \/>;/);
});

/* ---------------------------------------------------------------------------------------------- TENANT_OWNER */
test("TENANT_OWNER removal (backend): Super Admin only, key-confirmed, with a reason; ends sessions; keeps an active organisation's last admin", () => {
  assert.match(PLATFORM, /^SUPER_ADMIN_STEPPED_UP = _confirmed\("organisation\.revoke_admin", "actor_id", "Remove an Organisation Admin role", REASON\)$/m);
  assert.match(PLATFORM, /@router\.post\("\/organisations\/\{tenant_id\}\/admins\/\{actor_id\}\/revoke"\)\ndef revoke_organisation_admin\(tenant_id: str, actor_id: str, body: AccountStatusIn,\n\s+ctx: Ctx = Depends\(SUPER_ADMIN_STEPPED_UP\)\):/);
  const revoke = pyCode(pyFn(PLATFORM, "revoke_org_admin"));
  assert.match(revoke, /ctx\.check\(REVOKE_ORG_ADMIN, params=\{"actor_id": principal_id\}\)/);
  assert.match(revoke, /if not 3 <= len\(reason\) <= 500:\n\s+raise HTTPException\(422, "A reason of 3 to 500 characters is required"\)/);
  // The sessions end before the assignments close: the lock order of that person's own requests in flight (the backend's
  // comment there). It is one transaction, committed by the route once both are done, so neither happens without the other.
  ordered(revoke, ["_keep_an_admin(db, t, p.actor_id)", "revoked = end_sessions(db, p.actor_id)",
    "for a in held:\n        close_assignment(db, a, actor=ctx.actor, reason=reason", '"sessions_revoked": revoked}'], "revoke_org_admin");
  assert.doesNotMatch(revoke, /\bcommit\(/);
  assert.match(pyCode(pyFn(PLATFORM, "revoke_organisation_admin")), /out = revoke_org_admin\(ctx, tenant_id, actor_id, body\.reason\)\n\s+ctx\.db\.commit\(\)\n/);
  const keep = pyCode(pyFn(PLATFORM, "_keep_an_admin"));
  assert.match(keep, /if t\.status != "ACTIVE":\n\s+return\n\s+if not _has_active_admin\(db, t\.tenant_id, leaving\):\n\s+raise HTTPException\(409, LAST_ADMIN\)/);
  assert.match(PLATFORM, /^LAST_ADMIN = \("An active organisation must keep at least one active Organisation Admin; appoint a replacement first"\)$/m);
});

test("TENANT_OWNER (backend): the organisation's own role API cannot revoke it; appointment and self-registration grant it", () => {
  const revokeRole = pyCode(pyFn(IAM, "revoke_role"));
  assert.match(revokeRole, /rule = ASSIGNABILITY\.get\(a\.role_code\)\n\s+if rule is None:\n\s+raise ctx\.deny\("ROLE_NOT_REVOCABLE"/);
  const table = IAM.slice(IAM.search(/^ASSIGNABILITY\b/m), IAM.indexOf("\n}\n", IAM.search(/^ASSIGNABILITY\b/m)));
  assert.ok(table.includes('"TENANT_SECURITY_ADMIN": Assignability('), "the organisation-administered table was read");
  assert.doesNotMatch(table, /"TENANT_OWNER"/);
  assert.match(PLATFORM, /provision_roles\(ctx\.db, admin, \[ORG_ADMIN_ROLE\], source="PLATFORM_APPOINTMENT"/);
  assert.match(pyFn(REGISTRATION, "complete_registration"), /provision_roles\(db, actor, \[ORG_ADMIN_ROLE\], source="SELF_REGISTRATION",/);
  // Removal happens nowhere else: close_assignment is the only writer of an assignment's end, and its callers are
  // iam.revoke_role (which refuses TENANT_OWNER, above) and platform.revoke_org_admin.
  assert.deepEqual(callers("close_assignment").sort(), ["iam.py", "routers/platform.py"]);
  assert.match(pyCode(pyFn(IAM, "revoke_role")), /close_assignment\(ctx\.db, a,/);
  assert.match(pyCode(pyFn(PLATFORM, "revoke_org_admin")), /close_assignment\(db, a,/);
  assert.deepEqual(MODULES.filter((m) => /\.valid_to = /.test(m.code)).map((m) => m.name), ["iam.py"]);
  assert.match(pyFn(IAM, "close_assignment"), /a\.valid_to = max\(now, ensure_utc\(a\.valid_from\)\)/);
});

test("TENANT_OWNER (role catalogue): states that behaviour; the outdated \"No API revokes it\" is gone", () => {
  const entry = USERS.match(/ {2}TENANT_OWNER: \{ plane: "organisation", grant: "super-admin",\n {4}assignedBy: "([^"]+)" \},/);
  assert.ok(entry, "the TENANT_OWNER entry");
  assert.equal(entry[1], TENANT_OWNER);
  assert.doesNotMatch(USERS, /No API revokes|no API (?:can )?revoke/i);
  assert.match(USERS, /"super-admin": \{ label: "Appointed by the Super Admin",/);
  assert.match(USERS, /<span className="font-semibold text-fg-secondary">Assigned by: <\/span>\{g\.assignedBy\}/);
  assert.match(USERS, /To appoint, remove, deactivate or reactivate an Organisation Admin, open the organisation\./);
  // "from that record, with a reason and a security-key confirmation": the record's Remove dialog sends the reason (3 to
  // 500 characters, as the API requires) to the revoke route, with the subject its key confirmation names.
  const record = read("../app/organisations/[id]/page.tsx");
  assert.match(record, /const valid = trimmed\.length >= 3 && trimmed\.length <= 500;/);
  assert.match(record, /`\/platform\/organisations\/\$\{encodeURIComponent\(org\.tenant_id\)\}\/admins\/\$\{encodeURIComponent\(admin\.actor_id\)\}\/revoke`,\n\s+\{ method: "POST", json: \{ reason: why \}, confirmSubject: \{ id: admin\.actor_id, name \} \}\);/);
  assert.match(record, /<Modal open onClose=\{close\} title="Remove Organisation Admin"/);
});

/* ------------------------------------------------------------------------------------------ nothing else moved */
test("T8 and T9 are unaffected: Your Access still wires security keys, sessions and key recovery in the same order", () => {
  assert.match(USERS, /^import \{ SecurityKeys, useSecurityKeys \} from "\.\/SecurityKeys";$/m);
  assert.match(USERS, /const securityKeys = useSecurityKeys\(\{ enabled: wanted\("access"\) \}\);/);
  ordered(USERS, [
    '<YourAccess onRefreshed={() => Promise.all([sessions.reload(), securityKeys.reload(), recovery.reload()])} />',
    '<SecurityKeys keys={securityKeys} onSessionsChanged={() => { void sessions.reload(); }} />',
    "<YourSessions sessions={sessions} />",
    "<KeyRecoveryRequests recovery={recovery} />",
  ], "the Access tab");
});
