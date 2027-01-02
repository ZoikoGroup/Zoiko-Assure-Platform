// Registration-first account access (lib/authFlow.ts, lib/redirect.ts): which pages are public, where a signed-out
// visitor is sent, early validation, the wording of refusals and the hand-offs between pages. No test framework is
// installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later;
// on 22.6-22.17 add --experimental-strip-types). From frontend/:
//     node --test lib/authFlow.test.mjs
// An in-thread resolve hook adds ".ts" to the extensionless relative imports the app uses (Next's bundler resolves
// them). The backend source and the pages' sources are only read, to check that both sides agree. Nothing is written
// and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { register } from "node:module";

register("data:text/javascript," + encodeURIComponent(`
export async function resolve(specifier, context, next) {
  if (/^\\.\\.?\\//.test(specifier) && !/\\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
    try { return await next(specifier + ".ts", context); } catch {}
  }
  return next(specifier, context);
}`));

const flow = await import("./authFlow.ts");
const { safeNextPath } = await import("./redirect.ts");
const { ApiError } = await import("./errors.ts");

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const REGISTRATION_PY = read("../../backend/app/registration.py");
const FEDERATION_PY = read("../../backend/app/federation.py");
const AUTH_PY = read("../../backend/app/auth.py");
const SECURITY_PY = read("../../backend/app/security.py");
const INVITATIONS_PY = read("../../backend/app/invitations.py");

/* ---------------------------------------------------------------------------------------------- public pages */
test("the public account pages are exactly these, each has a page, and nothing else is public", () => {
  assert.deepEqual([...flow.PUBLIC_AUTH_PATHS].sort(), [
    "/accept-invitation", "/admin-enrolment", "/forgot-password", "/legal/privacy", "/legal/terms", "/login", "/login/sso", "/onboarding", "/register",
    "/reset-password", "/verify-email",
  ]);
  for (const p of flow.PUBLIC_AUTH_PATHS) {
    assert.ok(flow.isPublicAuthPath(p), p);
    assert.ok(flow.isPublicAuthPath(`${p}/`), `${p}/`);
    assert.ok(existsSync(new URL(`../app${p}/page.tsx`, import.meta.url)), `app${p}/page.tsx`);
    assert.ok(flow.publicPageTitle(p), `title of ${p}`);
  }
  for (const p of ["/", "/obligations", "/admin/users", "/loginx", "/login/sso/x", "/register/x", "/legal", "/organisations", "", null, undefined]) {
    assert.equal(flow.isPublicAuthPath(p), false, String(p));
  }
});

test("every link the backend emails or redirects to opens a public page", () => {
  for (const [source, page] of [
    [REGISTRATION_PY, "/verify-email?token="], [REGISTRATION_PY, "/reset-password?token="], [REGISTRATION_PY, "/forgot-password"],
    [REGISTRATION_PY, "/admin-enrolment?token="], [INVITATIONS_PY, "/accept-invitation?token="],
    [REGISTRATION_PY, "/login"], [FEDERATION_PY, "/login/sso?"],
  ]) {
    assert.ok(source.includes(`{app_url()}${page}`), `backend links to ${page}`);
    assert.ok(flow.isPublicAuthPath(page.split("?")[0]), page);
  }
});

test("every endpoint the account pages call is a public route on the backend", () => {
  for (const path of ["/register", "/register/resend", "/register/verify", "/onboarding", "/password-reset/request",
    "/password-reset/confirm", "/admin-enrolment/confirm", "/invitations/lookup", "/invitations/accept",
    "/sso/{provider_id}/start", "/sso/exchange"]) {
    assert.ok(SECURITY_PY.includes(`"/api/auth${path}"`), `PUBLIC_MUTATIONS lists /api/auth${path}`);
  }
  assert.ok(SECURITY_PY.includes('"/api/auth/options"'), "GET /auth/options is a public read");
});

test("a signed-out visitor: registration on a device that never signed in, sign-in on one that has", () => {
  assert.equal(flow.signedOutDestination("/obligations", false), "/register?next=%2Fobligations");
  assert.equal(flow.signedOutDestination("/obligations", true), "/login?next=%2Fobligations");
  assert.equal(flow.signedOutDestination("/", false), "/register");
  assert.equal(flow.signedOutDestination("/", true), "/login");
  assert.equal(flow.signedOutDestination("/admin/users", true), "/login?next=%2Fadmin%2Fusers");
});

test("after sign-in nobody is sent back to an account page; other same-origin pages are kept", () => {
  const origin = "https://assure.example";
  for (const p of flow.PUBLIC_AUTH_PATHS) {
    assert.equal(safeNextPath(p, origin), "/", p);
    assert.equal(safeNextPath(`${p}?x=1`, origin), "/", `${p}?x=1`);
  }
  assert.equal(safeNextPath("/obligations?tab=open#top", origin), "/obligations?tab=open#top");
  for (const bad of ["//evil.example", "https://evil.example/", "/\\evil.example", "javascript:alert(1)", "obligations", null]) {
    assert.equal(safeNextPath(bad, origin), "/", String(bad));
  }
});

test("lib/actor.tsx and the Shell use these rules (no page but the public ones is shown signed out)", () => {
  const actor = read("./actor.tsx");
  assert.match(actor, /if \(!me && !isPublicAuthPath\(path\)\) router\.replace\(signedOutDestination\(`\$\{path\}\$\{window\.location\.search\}\$\{window\.location\.hash\}`, isReturningDevice\(\)\)\)/);
  assert.match(actor, /if \(actor\) markReturningDevice\(\)/);
  const shell = read("../components/Shell.tsx");
  assert.match(shell, /if \(isPublicAuthPath\(path\)\) return <div data-theme="light" className="contents">\{children\}<\/div>;/);
  assert.doesNotMatch(shell, /path === "\/login"/);
});

/* ------------------------------------------------------------------------------- an organisation under review */
test("a signed-in person whose organisation awaits review sees only its status page; nobody else does", () => {
  assert.equal(flow.isPendingReview({ tenant_status: "PENDING_REVIEW" }), true);
  for (const me of [{ tenant_status: "ACTIVE" }, { tenant_status: null }, {}, null, undefined]) assert.equal(flow.isPendingReview(me), false);
  for (const p of ["/", "/obligations", "/admin/users", "/organisations/t-1"]) {
    assert.equal(flow.reviewRedirect(p, true), flow.APPROVAL_STATUS_PATH, p);
    assert.equal(flow.reviewRedirect(p, false), null, p);
  }
  assert.equal(flow.reviewRedirect(flow.APPROVAL_STATUS_PATH, true), null, "the status page itself is kept");
  assert.equal(flow.reviewRedirect(`${flow.APPROVAL_STATUS_PATH}/`, true), null);
  assert.equal(flow.reviewRedirect(flow.APPROVAL_STATUS_PATH, false), "/", "once approved, the status page sends them on");
  assert.equal(flow.isPublicAuthPath(flow.APPROVAL_STATUS_PATH), false, "signed-in only");
  assert.ok(existsSync(new URL(`../app${flow.APPROVAL_STATUS_PATH}/page.tsx`, import.meta.url)));
  // The status the redirect relies on is the one the backend reports, and the backend refuses every guarded route
  // while it lasts (app/security.py get_ctx); the browser rules are only the route, not the restriction.
  assert.match(AUTH_PY, /d\["tenant_status"\] = t\.status if t else None/);
  // What is checked is the refusal, not how the status is read or what it is called: the backend's own tests prove its
  // answers with real requests (backend/tests/test_tenant_status_read_once.py, test_self_registration.py).
  const getCtx = (SECURITY_PY.match(/^def get_ctx\([\s\S]*?(?=^\S)/m)?.[0] ?? "").replace(/\s*#.*$/gm, "");  // without comments
  const refusal = getCtx.match(/^( +)if (.+) == ORG_PENDING_REVIEW:\n +raise HTTPException\(403, ORGANISATION_PENDING_REVIEW\)$/m);
  assert.ok(refusal, "get_ctx refuses an organisation under review: 403 ORGANISATION_PENDING_REVIEW");
  const [, indent, status] = refusal;
  const before = getCtx.slice(0, refusal.index);
  assert.doesNotMatch(before, /^ +return\b/m, "nobody is let through before the refusal");
  assert.match(before.split("\n").findLast((l) => l.trim() && l.search(/\S/) < indent.length), /^(?:def| {4}with) /,
    "the refusal is under no other condition, so it applies however the person signed in");
  // Compared is the organisation's status: read in the condition itself, or into a name that is never given anything else.
  const values = /^\w+$/.test(status) ? [...before.matchAll(new RegExp(`\\b${status}(?:, \\w+)* = (.+)$`, "gm"))].map((m) => m[1]) : [status];
  assert.ok(values.length && values.every((v) => /^\w*status\w*\(/.test(v)), `the organisation's status is what is compared: ${values}`);
  assert.match(read("./actor.tsx"), /reviewRedirect\(path, isPendingReview\(me\)\)/);
  assert.match(read("./redirect.ts"), /if \(isPendingReview\(me\)\) return APPROVAL_STATUS_PATH;/);
  assert.match(read("../components/auth/hooks.ts"), /return signInDestination\(me, next, window\.location\.origin,/);
  assert.match(read("../components/Shell.tsx"), /pending && path === APPROVAL_STATUS_PATH \? <div/);
});

/* ------------------------------------------------------------------------------------------------- validation */
test("the password policy matches the backend's (app/auth.py password_policy_ok)", () => {
  assert.match(AUTH_PY, /^MIN_PASSWORD = 10$/m);
  assert.match(AUTH_PY, /len\(pw\) >= MIN_PASSWORD and pw\.lower\(\) != pw and pw\.upper\(\) != pw and any\(c\.isdigit\(\) for c in pw\)/);
  for (const ok of ["Correct1Horse", "ABCDEFGHi9", "Zoiko-Assure-2026"]) assert.ok(flow.meetsPasswordPolicy(ok), ok);
  for (const bad of ["Short1Aa", "alllowercase1", "ALLUPPERCASE1", "NoDigitsHereAtAll", ""]) assert.equal(flow.meetsPasswordPolicy(bad), false, bad);
  assert.equal(flow.newPasswordError("Correct1Horse"), undefined);
  assert.match(flow.newPasswordError("weak"), /at least 10 characters/);
  assert.match(flow.newPasswordError("Name@Company1.com", "name@company1.com"), /can't be your email/);
  assert.match(flow.newPasswordError("A".repeat(250) + "bcdef1x"), /at most 256/);
});

const ACCOUNT = { display_name: "Jane Smith", email: "jane@acme.example", password: "Correct1Horse", confirm: "Correct1Horse",
  accept_terms: true, accept_privacy: true };
const ORGANISATION = { name: "Acme Ltd", website: "acme.example", country: "GB", industry: "BANKING", size: "50-249",
  phone: "+44 20 7946 0000", address: "" };

test("registration step 1: every account field is checked, in the order the form shows them", () => {
  const empty = { display_name: "", email: "", password: "", confirm: "", accept_terms: false, accept_privacy: false };
  assert.deepEqual(Object.keys(flow.accountErrors(empty)), ["display_name", "email", "password", "confirm", "accept_terms", "accept_privacy"]);
  assert.deepEqual(flow.accountErrors(ACCOUNT), {});
  assert.deepEqual(Object.keys(flow.accountErrors({ ...ACCOUNT, confirm: "Correct1Hors" })), ["confirm"]);
  assert.deepEqual(Object.keys(flow.accountErrors({ ...ACCOUNT, email: "jane@" })), ["email"]);
  assert.deepEqual(Object.keys(flow.accountErrors({ ...ACCOUNT, display_name: "J" })), ["display_name"]);
  assert.deepEqual(Object.keys(flow.accountErrors({ ...ACCOUNT, password: "weak", confirm: "weak" })), ["password"]);
  assert.equal(flow.accountErrors({ ...ACCOUNT, accept_terms: false }).accept_terms, flow.TERMS_REQUIRED_TEXT);
  assert.equal(flow.accountErrors({ ...ACCOUNT, accept_privacy: false }).accept_privacy, flow.PRIVACY_REQUIRED_TEXT);
  assert.equal(flow.emailError("  name@company.com "), undefined);
  assert.ok(flow.emailError(`${"a".repeat(195)}@x.com`));
});

test("registration step 2: the organisation's details are checked as the backend checks them", () => {
  const empty = { ...flow.EMPTY_ORGANISATION };
  assert.deepEqual(Object.keys(flow.organisationErrors(empty)), ["name", "country", "industry", "size", "phone"],
    "website and address are optional");
  assert.deepEqual(flow.organisationErrors(ORGANISATION), {});
  for (const [field, value] of [["name", "A"], ["name", "x".repeat(201)], ["country", "gbr"], ["industry", "MINING"],
    ["size", "10"], ["phone", "12345"], ["phone", "call me"], ["phone", "(020) 7946 0000"], ["website", "ftp://acme.example"], ["website", "https://a:b@acme.example"],
    ["website", "not a url"], ["address", "x".repeat(301)]]) {
    assert.deepEqual(Object.keys(flow.organisationErrors({ ...ORGANISATION, [field]: value })), [field], `${field}=${value}`);
  }
  for (const ok of ["", "acme.example", "https://www.acme.example/about", "http://acme.co.uk"]) assert.equal(flow.websiteError(ok), undefined, ok);
  for (const ok of ["+44 20 7946 0000", "020 7946-0000", "+1 (415) 555.0100"]) assert.equal(flow.phoneError(ok), undefined, ok);
  // What is sent: trimmed, blanks as null, exactly the backend's fields (OrganisationDetails forbids any other).
  const body = flow.registrationBody({ ...ACCOUNT, display_name: "  Jane Smith " }, { ...ORGANISATION, name: " Acme Ltd ", phone: "+44  20 7946 0000" });
  assert.deepEqual(body, { display_name: "Jane Smith", email: "jane@acme.example", password: "Correct1Horse", accept_terms: true,
    accept_privacy: true, organisation: { name: "Acme Ltd", website: "acme.example", country: "GB", industry: "BANKING", size: "50-249",
      phone: "+44 20 7946 0000", address: null } });
  assert.equal("confirm" in body, false, "the confirmation never leaves the browser");
  const fields = (cls) => [...REGISTRATION_PY.slice(REGISTRATION_PY.indexOf(`class ${cls}(BaseModel):`)).split("\n\n\n")[0]
    .matchAll(/^    ([a-z_]+): /gm)].map((m) => m[1]).sort();
  assert.deepEqual(Object.keys(body.organisation).sort(), fields("OrganisationDetails"));
  assert.deepEqual(Object.keys(body).sort(), fields("RegisterIn").filter((f) => f !== "job_title"));
});

test("the industries and organisation sizes offered are exactly the backend's", () => {
  const tuple = (name) => [...REGISTRATION_PY.match(new RegExp(`^${name} = \\(([^)]*)\\)`, "m"))[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(flow.INDUSTRIES.map((i) => i.code), tuple("INDUSTRIES"));
  assert.deepEqual(flow.ORGANISATION_SIZES.map((s) => s.code), tuple("ORGANISATION_SIZES"));
  for (const { code, label } of [...flow.INDUSTRIES, ...flow.ORGANISATION_SIZES]) assert.ok(label && label !== code || /^\d/.test(code), code);
  assert.equal(flow.industryLabel("BANKING"), flow.INDUSTRIES[0].label);
  assert.equal(flow.industryLabel("UNKNOWN_CODE"), "UNKNOWN_CODE", "an unknown code is shown as it is");
  assert.equal(flow.sizeLabel(null), "");
  assert.match(REGISTRATION_PY, /_PHONE = re\.compile\(r"\^\\\+\?\[0-9\]\[0-9 \(\)\.\\-\/\]\*\[0-9\]\$"\)/,
    "the phone pattern is the browser's (lib/authFlow.ts phoneError)");
});

/* ---------------------------------------------------------------------------------------------- server answers */
test("refusals are worded by reason code; the server's text is never shown", () => {
  const refused = (status, error, message = "server text") => new ApiError(status, { error, message }, undefined, "POST");
  assert.equal(flow.errorCode(refused(400, "TOKEN_INVALID")), "TOKEN_INVALID");
  assert.equal(flow.errorCode(new ApiError(401, "Invalid credentials")), null);
  assert.equal(flow.errorCode(new Error("x")), null);
  assert.equal(flow.authErrorText(refused(400, "TOKEN_INVALID"), "fallback"), "This link has expired or has already been used.");
  assert.doesNotMatch(flow.authErrorText(refused(403, "REGISTRATION_DISABLED"), "fallback"), /server text/);
  assert.match(flow.authErrorText(new ApiError(0, null, undefined, "POST", "network"), "fallback"), /Couldn't reach/);
  assert.match(flow.authErrorText(new ApiError(429, { error: "RATE_LIMITED" }), "fallback"), /Too many attempts/);
  assert.match(flow.authErrorText(new ApiError(503, null), "fallback"), /server problem/);
  assert.equal(flow.authErrorText(new ApiError(400, { error: "SOMETHING_NEW" }), "fallback"), "fallback");
});

test("every reason code the backend refuses with has fixed wording", () => {
  const codes = new Set();
  for (const src of [REGISTRATION_PY, FEDERATION_PY]) for (const m of src.matchAll(/"error": "([A-Z_]+)"/g)) codes.add(m[1]);
  for (const m of FEDERATION_PY.matchAll(/^\s+"([A-Z_]+)": "/gm)) codes.add(m[1]);  // REFUSALS
  for (const m of FEDERATION_PY.matchAll(/Refused\("([A-Z_]+)"\)/g)) codes.add(m[1]);
  for (const m of FEDERATION_PY.matchAll(/error="([A-Z_]+)"/g)) codes.add(m[1]);
  assert.ok(codes.size >= 15, `found ${codes.size} codes`);
  for (const code of ["PRIVACY_REQUIRED", "ORGANISATION_REQUIRED"]) assert.ok(codes.has(code), code);
  // Sign-in refusals for an organisation under review or rejected (app/security.py, app/auth.py).
  for (const [src, code] of [[SECURITY_PY, "ORGANISATION_PENDING_REVIEW"], [AUTH_PY, "ORGANISATION_REJECTED"]]) {
    assert.ok(src.includes(`"error": "${code}"`), code);
    codes.add(code);
  }
  for (const code of codes) assert.ok(flow.messageFor(code), `wording for ${code}`);
});

test("verifying sends the link's token with the registration's password, exactly the backend's VerifyIn", () => {
  const page = read("../app/verify-email/page.tsx");
  assert.match(page, /publicPost<VerifyResult>\("\/auth\/register\/verify", \{ token, password \}\)/);
  const fields = [...REGISTRATION_PY.slice(REGISTRATION_PY.indexOf("class VerifyIn(BaseModel):")).split("\n\n\n")[0]
    .matchAll(/^    ([a-z_]+): /gm)].map((m) => m[1]).sort();
  assert.deepEqual(fields, ["password", "token"]);
  // These refusals leave the link usable, so the page keeps its form for them (and only them) to try again.
  for (const code of ["PASSWORD_REQUIRED", "PASSWORD_MISMATCH", "REGISTRATION_LOCKED"]) {
    assert.ok(page.includes(`"${code}"`), code);
    assert.ok(REGISTRATION_PY.includes(`"error": "${code}"`), code);
  }
  assert.match(flow.messageFor("REGISTRATION_LOCKED"), /15 minutes/);
  assert.match(AUTH_PY, /^LOCK_MINUTES = 15$/m, "the lockout the wording names (app/auth.py)");
});

test("only a well-formed onboarding hand-off is taken for one", () => {
  const reg = { email: "a@b.co", display_name: "A B", company_name: null, job_title: null, terms_accepted: true, method: "provider", provider: "google" };
  assert.ok(flow.isOnboardingHandoff({ onboarding_required: true, onboarding_token: "t".repeat(40), registration: reg }));
  assert.equal(flow.isOnboardingHandoff({ token: "x", actor: {} }), false);
  assert.equal(flow.isOnboardingHandoff({ onboarding_required: true, registration: reg }), false);
  assert.equal(flow.isOnboardingHandoff(null), false);
});

/* ------------------------------------------------------------------------------------ hand-offs between pages */
function fakeStorage() {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k), m };
}

test("the returning-device flag, the onboarding hand-off and a pending connection live in the browser's storage", () => {
  const local = fakeStorage();
  const session = fakeStorage();
  globalThis.window = { localStorage: local, sessionStorage: session };
  try {
    assert.equal(flow.isReturningDevice(), false);
    flow.markReturningDevice();
    assert.equal(flow.isReturningDevice(), true);
    assert.equal(local.m.get(flow.RETURNING_KEY), "1");

    const reg = { email: "a@b.co", display_name: "A B", company_name: "Acme", job_title: "Lead", terms_accepted: true, method: "password", provider: null };
    flow.saveOnboarding({ onboarding_required: true, onboarding_token: "tok-123456789", registration: reg });
    assert.deepEqual(flow.readOnboarding(), { token: "tok-123456789", registration: reg });
    assert.equal(local.m.has(flow.ONBOARDING_KEY), false, "the hand-off stays in this tab (sessionStorage)");
    // Older than the onboarding token's own lifetime (one hour): forgotten.
    const saved = JSON.parse(session.m.get(flow.ONBOARDING_KEY));
    session.m.set(flow.ONBOARDING_KEY, JSON.stringify({ ...saved, saved_at: Date.now() - 61 * 60 * 1000 }));
    assert.equal(flow.readOnboarding(), null);
    assert.equal(session.m.has(flow.ONBOARDING_KEY), false);

    flow.savePendingLink({ ticket: "ticket-1", email: "a@b.co", provider_label: "Google" });
    assert.deepEqual(flow.readPendingLink(), { ticket: "ticket-1", email: "a@b.co", provider_label: "Google" });
    flow.clearPendingLink();
    assert.equal(flow.readPendingLink(), null);

    session.m.set(flow.ONBOARDING_KEY, "{not json");
    assert.equal(flow.readOnboarding(), null);
  } finally {
    delete globalThis.window;
  }
});

test("the federated sign-in binding: 32 random bytes, of which the server keeps only the SHA-256", async () => {
  const a = flow.randomHex(32);
  const b = flow.randomHex(32);
  assert.match(a, /^[0-9a-f]{64}$/);
  assert.notEqual(a, b);
  assert.equal(await flow.sha256Hex(a), createHash("sha256").update(a).digest("hex"));
  // The backend accepts exactly this shape (app/federation.py StartIn / ExchangeIn).
  assert.match(FEDERATION_PY, /binding_hash: str = Field\(pattern=r"\^\[0-9a-f\]\{64\}\$"\)/);
  assert.match(FEDERATION_PY, /binding: str = Field\(min_length=16, max_length=128\)/);
});

test("countries: every ISO 3166-1 alpha-2 code once, named and sorted by name", () => {
  assert.equal(flow.COUNTRY_CODES.length, 249);
  assert.equal(new Set(flow.COUNTRY_CODES).size, 249);
  for (const c of flow.COUNTRY_CODES) assert.match(c, /^[A-Z]{2}$/);
  const list = flow.countryOptions("en");
  assert.equal(list.length, 249);
  assert.equal(list.find((c) => c.code === "GB")?.name, "United Kingdom");
  const names = list.map((c) => c.name);
  assert.deepEqual(names, [...names].sort((x, y) => x.localeCompare(y, "en")));
});

/* --------------------------------------------------------------------------------------------- demo accounts */
test("the demo account list is development-only, on both sides", () => {
  const login = read("../app/login/page.tsx");
  assert.match(login, /const DEMO_LIST = process\.env\.NEXT_PUBLIC_ZA_DEMO_MODE === "1" && process\.env\.NODE_ENV !== "production";/);
  assert.equal((login.match(/fetch\([^)]*demo-accounts/g) ?? []).length, 1, "requested in one place");
  assert.match(login, /if \(!DEMO_LIST\) return;\n\s+fetch\(`\$\{API\}\/auth\/demo-accounts`\)/);
  assert.doesNotMatch(read("../app/register/page.tsx"), /demo/i);
  assert.match(AUTH_PY, /DEMO_LIST_ENVIRONMENTS/);
});

/* ------------------------------------------------------------------------- Organisation Admin enrolment (D1) */
test("an appointed admin's enrolment link: a public page that sets the first password and keeps the token out of the address bar", () => {
  const page = read("../app/admin-enrolment/page.tsx");
  assert.match(page, /publicPost\("\/auth\/admin-enrolment\/confirm", \{ token, new_password: password \}\)/);
  assert.match(page, /window\.history\.replaceState\(null, "", "\/admin-enrolment"\)/, "the token leaves the address bar once read");
  assert.equal(flow.publicPageTitle("/admin-enrolment"), "Set up your account");
  // The backend half: the link is single-use, expiring and stored only as a hash (app/registration.py).
  assert.match(REGISTRATION_PY, /link = f"\{app_url\(\)\}\/admin-enrolment\?token=\{raw\}"/);
  assert.match(REGISTRATION_PY, /_live_token\(db, body\.token, "ADMIN_ENROLMENT"\)/);
  assert.match(REGISTRATION_PY, /tok\.used_at = now/);
});
