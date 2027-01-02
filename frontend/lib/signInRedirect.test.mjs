// T5 · Platform sign-in deep links: a signed-out visitor's `?next=` page survives sign-in (and registration, and a reload),
// is followed only when it is a safe same-origin address the account may open, and otherwise falls back to the
// account's own dashboard. No test framework is installed in this frontend, so this uses Node's built-in runner, which
// strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/signInRedirect.test.mjs
// lib/redirect.ts and lib/authFlow.ts are imported as the app imports them, and components/nav.ts through an in-thread
// resolve hook for its "@/" alias and JSON import, so the real canOpen and routeAccess are tested, not copies. The
// sign-in pages (.tsx) cannot run here, so their wiring is checked in their source. Nothing is written and no request is
// made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies

registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith("@/")) {
      const base = path.join(FRONTEND, specifier.slice(2));
      const file = [`${base}.ts`, base].find((f) => existsSync(f) && statSync(f).isFile());
      if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
    }
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (url.startsWith("file:") && url.endsWith(".json")) {
      return { format: "json", source: readFileSync(fileURLToPath(url), "utf8"), shortCircuit: true };
    }
    return next(url, context);
  },
});
const nav = await import(pathToFileURL(path.join(FRONTEND, "components", "nav.ts")).href);
const { safeNextPath, signInDestination } = await import("./redirect.ts");
const flow = await import("./authFlow.ts");
const { PLATFORM_PERMISSION, PLATFORM_SCREEN_PATHS, personaOf } = await import("./platformAccess.ts");

/* ------------------------------------------------------------------------------------------------------ fixtures */
const ORIGIN = "https://assure.example";
const ACCESS = JSON.parse(read("lib/screen-access.json"));
/** Sessions as GET /auth/session reports them (`actor`). */
const SESSIONS = {
  superAdmin: { tenant_id: null, tenant_status: null, permissions: [PLATFORM_PERMISSION] },
  cco: { tenant_id: "tenant-a", tenant_status: "ACTIVE", permissions: ACCESS.roles.CCO },
  orgAdmin: { tenant_id: "tenant-a", tenant_status: "ACTIVE", permissions: ACCESS.roles.TENANT_OWNER },
  contentStaff: { tenant_id: null, tenant_status: null, permissions: ["content_author"] },
  certificationManager: { tenant_id: null, tenant_status: null, permissions: ["certify_connectors"] },
};
/** Every organisation role the backend defines (lib/screen-access.json, generated from its guards). */
const TENANT_ROLES = Object.entries(ACCESS.roles)
  .map(([role, permissions]) => [role, { tenant_id: "tenant-a", tenant_status: "ACTIVE", permissions }]);
const RECORD = "/organisations/0f7c2b9e-1d4a-4c55-9a7e-3b1f2a6c8d90";
/** The eight platform routes: the Super Admin's seven linked screens and an organisation's registry record. */
const PLATFORM_ROUTES = [...PLATFORM_SCREEN_PATHS, RECORD];
/** The five platform screens NAV does not list, which the post-sign-in check refused the Super Admin before T5. */
const UNLISTED = ["/tenant-metadata", "/source-integrity", "/jit-access", "/administrative-audit", "/service-health"];

/** components/auth/hooks.ts destinationFor, exactly as the sign-in pages run it (its source is checked below). */
const destination = (me, next) =>
  signInDestination(me, next, ORIGIN, (p) => nav.canOpen(personaOf(me), p, me.permissions));
/** The Shell's own decision for an address (components/Shell.tsx; PLATFORM_SCREENS equals PLATFORM_SCREEN_PATHS,
 *  lib/platformAccess.test.mjs). */
const shellAccess = (me, p) => nav.routeAccess(personaOf(me), p, me.permissions, new Set(PLATFORM_SCREEN_PATHS));
const everyone = () => [...Object.entries(SESSIONS), ...TENANT_ROLES];
const nextOf = (href) => new URL(href, ORIGIN).searchParams.get("next");

/* ------------------------------------------------------------------------------------------- valid deep links */
test("a valid platform deep link: the Super Admin lands on each of its screens and on a registry record", () => {
  assert.equal(PLATFORM_ROUTES.length, 8);
  for (const route of PLATFORM_ROUTES) {
    assert.equal(destination(SESSIONS.superAdmin, route), route, route);
    assert.equal(shellAccess(SESSIONS.superAdmin, route), "allowed", `${route}: the Shell renders it`);
  }
  // The screens most of the platform chrome links are not in NAV: the post-sign-in check now opens them as the Shell does.
  for (const route of UNLISTED) assert.equal(nav.canOpen("platform", route, [PLATFORM_PERMISSION]), true, route);
  // The query and fragment travel with it: the registry's filters (components/PlatformAdmin.tsx readRegistryFilters),
  // a place on a record.
  for (const deep of ["/organisations?status=SUSPENDED&q=acme%20ltd", `${RECORD}#appointments`, `${RECORD}?from=action-queue#history`,
    "/administrative-audit?actor=x#row-3", "/action-queue?status=ACTIVE"]) {
    assert.equal(destination(SESSIONS.superAdmin, deep), deep, deep);
  }
  // The Super Admin's other screens keep their earlier rule.
  assert.equal(destination(SESSIONS.superAdmin, "/admin/users"), "/admin/users");
  assert.equal(destination(SESSIONS.superAdmin, "/design-system/super-admin"), "/design-system/super-admin");
  // A normalised address is the one returned, so what is navigated to is what was checked.
  assert.equal(destination(SESSIONS.superAdmin, "/x/../organisations"), "/organisations");
});

test("missing next: every account goes to its own dashboard; an organisation under review to its status page", () => {
  for (const next of [null, undefined, ""]) {
    for (const [who, me] of everyone()) assert.equal(destination(me, next), "/", `${who}: ${String(next)}`);
  }
  // The bare dashboard is never asked for as `next`: both account pages lead there anyway.
  assert.equal(flow.signedOutDestination("/", true), "/login");
  assert.equal(flow.signedOutDestination("/", false), "/register");
  assert.equal(nextOf("/login"), null);
  const pending = { tenant_id: "tenant-p", tenant_status: flow.PENDING_REVIEW, permissions: ACCESS.roles.TENANT_OWNER };
  for (const next of [null, "/obligations", RECORD, "https://evil.example/"]) {
    assert.equal(destination(pending, next), flow.APPROVAL_STATUS_PATH, String(next));
  }
});

/* ----------------------------------------------------------------------------------------------- refused targets */
test("an external URL is never followed, for any account", () => {
  for (const next of ["https://evil.example/", "https://evil.example/organisations", "http://evil.example", "HTTPS://EVIL.EXAMPLE/",
    `${ORIGIN}.evil.example/organisations`, `https://user@evil.example${RECORD}`, "https:evil.example", "ftp://evil.example/x",
    `${ORIGIN}/organisations`]) {  // even this site's own absolute address: only a path within the site is accepted
    for (const [who, me] of everyone()) assert.equal(destination(me, next), "/", `${who}: ${next}`);
  }
});

test("a protocol-relative URL, or one disguised as a path, is never followed", () => {
  for (const next of ["//evil.example", "//evil.example/organisations", "///evil.example", `//evil.example${RECORD}`,
    "/\\evil.example", "\\\\evil.example", "/\\/evil.example", "\\/evil.example",
    "/\t/evil.example", "/\n/evil.example", "/\r/evil.example", " //evil.example",  // a URL parser drops tabs and newlines
    "%2F%2Fevil.example", "/%2F%2Fevil.example", "/%5C%5Cevil.example"]) {
    for (const [who, me] of everyone()) {
      const d = destination(me, next);
      assert.equal(d, "/", `${who}: ${JSON.stringify(next)}`);
      assert.equal(new URL(d, ORIGIN).origin, ORIGIN);
    }
    assert.equal(safeNextPath(next, ORIGIN).startsWith("//"), false, JSON.stringify(next));
  }
});

test("M1: a path whose dot segments normalise to another site is never followed; valid internal paths still are", () => {
  // Each passes the raw-text checks (one leading "/", no backslash or control character), and the URL parser then
  // removes its dot segment ("." , ".." or an encoded "%2e"), leaving "//evil.example": a protocol-relative address.
  const DOTTED = ["/.//evil.example", "/..//evil.example", "/%2e//evil.example", "/%2E//evil.example", "/%2e%2e//evil.example",
    "/.//evil.example/organisations", "/././/evil.example", "/x/..//evil.example", "/.//evil.example?next=/organisations#x",
    `/.//evil.example${RECORD}`];
  for (const next of DOTTED) {
    // The unguarded normalisation really does leave another site's address (so each case tests the guard, not luck).
    const raw = new URL(next, ORIGIN);
    assert.ok(raw.pathname.startsWith("//") && new URL(`${raw.pathname}${raw.search}${raw.hash}`, ORIGIN).origin !== ORIGIN,
      `${next}: normalises to another site without the guard`);
    assert.equal(safeNextPath(next, ORIGIN), "/", JSON.stringify(next));
    for (const [who, me] of everyone()) {
      const d = destination(me, next);
      assert.equal(d, "/", `${who}: ${JSON.stringify(next)}`);
      assert.equal(new URL(d, ORIGIN).origin, ORIGIN);
    }
  }
  // External URLs, absolute or protocol-relative, still fall back to the dashboard.
  for (const next of ["https://evil.example/", "http://evil.example/organisations", "//evil.example", "///evil.example"]) {
    assert.equal(safeNextPath(next, ORIGIN), "/", next);
    for (const [who, me] of everyone()) assert.equal(destination(me, next), "/", `${who}: ${next}`);
  }
  // Valid internal paths are unchanged, dot segments that stay on this site included, and every result stays here.
  for (const [next, expected] of [["/organisations", "/organisations"], [RECORD, RECORD], [`${RECORD}#appointments`, `${RECORD}#appointments`],
    ["/organisations?status=SUSPENDED&q=acme%20ltd", "/organisations?status=SUSPENDED&q=acme%20ltd"],
    ["/x/../organisations", "/organisations"], ["/./organisations", "/organisations"], ["/%2e/organisations", "/organisations"],
    ["/x/%2e%2e/action-queue", "/action-queue"]]) {
    assert.equal(safeNextPath(next, ORIGIN), expected, next);
    assert.equal(destination(SESSIONS.superAdmin, next), expected, next);
    assert.equal(new URL(safeNextPath(next, ORIGIN), ORIGIN).origin, ORIGIN, next);
  }
  assert.equal(destination(SESSIONS.cco, "/obligations"), "/obligations");
});

test("a malformed address, or one that is no page, falls back to the dashboard", () => {
  for (const next of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,<p>x</p>", "organisations", "./organisations",
    "../organisations", "?next=/organisations", "#/organisations", "/organisations\u0000", "/organisations\u007f", "/%", "/nope",
    "/organisations/", `${RECORD}/edit`, "/action-queue/1", "/tenant-metadata/x", "/organisationsx"]) {
    for (const [who, me] of everyone()) assert.equal(destination(me, next), "/", `${who}: ${JSON.stringify(next)}`);
  }
  // Below a platform screen is no page: the Shell shows the 404 page there, so sign-in does not lead to it.
  for (const p of [`${RECORD}/edit`, "/action-queue/1"]) assert.equal(shellAccess(SESSIONS.superAdmin, p), "server", p);
  // The account pages themselves are never a destination, whatever they carry, so sign-in cannot loop back to sign-in.
  for (const p of flow.PUBLIC_AUTH_PATHS) {
    for (const [who, me] of everyone()) assert.equal(destination(me, `${p}?next=${encodeURIComponent(RECORD)}`), "/", `${who}: ${p}`);
  }
});

test("an unauthorized destination falls back to the dashboard: no organisation user or content staff reaches a platform page", () => {
  for (const route of [...PLATFORM_ROUTES, `${RECORD}#appointments`, "/organisations?status=SUSPENDED"]) {
    for (const [role, me] of TENANT_ROLES) assert.equal(destination(me, route), "/", `${role}: ${route}`);
    assert.equal(destination(SESSIONS.contentStaff, route), "/", `content staff: ${route}`);
    assert.equal(destination(SESSIONS.certificationManager, route), "/", `certification manager: ${route}`);
  }
  // Nor the Super Admin an organisation's own screens (no standing tenant-data access, INV-14).
  for (const route of ["/obligations", "/obligations/abc", "/controls", "/evidence", "/entities"]) {
    assert.equal(destination(SESSIONS.superAdmin, route), "/", route);
  }
});

test("no account is ever sent to a page the Shell would refuse it, nor to an account page (every persona, every screen)", () => {
  const candidates = new Set([...PLATFORM_ROUTES, ...UNLISTED.map((p) => `${p}/x`), `${RECORD}/edit`, "/obligations/abc", "/rules/abc",
    "/approval-status", "/nope"]);
  for (const [, me] of everyone()) for (const t of nav.jumpTargets(personaOf(me), me.permissions)) candidates.add(t.href);
  for (const persona of ["tenant", "content", "platform"]) for (const t of nav.jumpTargets(persona)) candidates.add(t.href);
  assert.ok(candidates.size > 20);
  for (const [who, me] of everyone()) {
    for (const asked of candidates) {
      const d = new URL(destination(me, asked), ORIGIN);
      assert.equal(d.origin, ORIGIN);
      assert.notEqual(shellAccess(me, d.pathname), "denied", `${who}: ${asked} → ${d.pathname}`);
      assert.equal(flow.isPublicAuthPath(d.pathname), false, `${who}: ${asked}`);
    }
  }
});

/* ------------------------------------------------------------------------------------------- through the flow */
test("a deep link survives the sign-in flow: guard → sign-in ⇄ registration → reload → the page asked for", () => {
  const asked = `${RECORD}?from=action-queue#appointments`;
  // The links the account pages build (app/login, app/register, components/auth/AuthLayout; checked below).
  const toRegister = (next) => (next ? `/register?next=${encodeURIComponent(next)}` : "/register");
  const toLogin = (next) => (next ? `/login?next=${encodeURIComponent(next)}` : "/login");
  for (const returning of [true, false]) {
    let at = flow.signedOutDestination(asked, returning);
    assert.equal(new URL(at, ORIGIN).pathname, returning ? "/login" : "/register");
    assert.equal(nextOf(at), asked, "the whole address, its query and fragment included");
    for (let i = 0; i < 3; i++) {  // back and forth between the two pages
      at = toRegister(nextOf(at));
      assert.equal(nextOf(at), asked);
      at = toLogin(nextOf(at));
      assert.equal(nextOf(at), asked);
    }
    // A reload reads `next` from the page's own address again: the same page.
    assert.equal(nextOf(new URL(at, ORIGIN).href), asked);
    // Signed in: the Super Admin opens the record as asked; an organisation user and content staff go to their dashboards.
    assert.equal(destination(SESSIONS.superAdmin, nextOf(at)), asked);
    assert.equal(destination(SESSIONS.cco, nextOf(at)), "/");
    assert.equal(destination(SESSIONS.contentStaff, nextOf(at)), "/");
  }
  // Each of the Super Admin's screens, filters included.
  for (const route of [...UNLISTED, "/organisations?status=SUSPENDED&q=acme%20ltd"]) {
    assert.equal(destination(SESSIONS.superAdmin, nextOf(flow.signedOutDestination(route, true))), route, route);
  }
  assert.equal(flow.signedOutDestination("/organisations?status=SUSPENDED", true), "/login?next=%2Forganisations%3Fstatus%3DSUSPENDED");
  // An organisation user's and content staff's own deep links survive the same way, as before.
  assert.equal(destination(SESSIONS.cco, nextOf(flow.signedOutDestination("/obligations?tab=open", true))), "/obligations?tab=open");
  assert.equal(destination(SESSIONS.cco, nextOf(flow.signedOutDestination("/obligations/abc", true))), "/obligations/abc");
  assert.equal(destination(SESSIONS.contentStaff, nextOf(flow.signedOutDestination("/rules/abc", true))), "/rules/abc");
  assert.equal(destination(SESSIONS.contentStaff, nextOf(flow.signedOutDestination("/regulatory", false))), "/regulatory");
});

test("the guard, the account pages and federated sign-in carry next and apply this one rule", () => {
  const actor = read("lib/actor.tsx");
  // The guard sends the whole address, and not while the session is still being checked (a reload of the page itself
  // stays on it until the session answers).
  assert.match(actor, /if \(!ready \|\| sessionProblem\) return;\n\s+if \(!me && !isPublicAuthPath\(path\)\) router\.replace\(signedOutDestination\(`\$\{path\}\$\{window\.location\.search\}\$\{window\.location\.hash\}`, isReturningDevice\(\)\)\);/);
  // components/auth/hooks.ts: one rule, lib/redirect.ts signInDestination with the Shell's canOpen.
  const hooks = read("components/auth/hooks.ts");
  assert.match(hooks, /return signInDestination\(me, next, window\.location\.origin, \(path\) => canOpen\(personaOf\(me\), path, me\.permissions\)\);/);
  assert.doesNotMatch(hooks, /safeNextPath/);
  // Sign-in and registration read `next` from their address, keep it in each other's links and the tabs, and leave for
  // the checked destination once signed in (registration too, for a session that arrives while it is open).
  const login = read("app/login/page.tsx");
  const register = read("app/register/page.tsx");
  for (const [name, src] of [["login", login], ["register", register]]) {
    assert.match(src, /const next = useQueryParam\("next"\);/, name);
    assert.match(src, /if \(ready && me && next !== undefined\) router\.replace\(destinationFor\(me, next\)\)/, name);
    assert.doesNotMatch(src, /router\.replace\("\/"\)/, name);
  }
  assert.ok(login.includes('href={next ? `/register?next=${encodeURIComponent(next)}` : "/register"}'));
  assert.ok(register.includes('href={next ? `/login?next=${encodeURIComponent(next)}` : "/login"}'));
  assert.ok(read("components/auth/AuthLayout.tsx").includes('const query = next ? `?next=${encodeURIComponent(next)}` : "";'));
  // Federated sign-in sends `next` with the request and checks what comes back by the same rule.
  assert.match(read("components/auth/SsoButtons.tsx"), /next: next \|\| null/);
  assert.match(read("app/login/sso/page.tsx"), /router\.replace\(destinationFor\(me, r\.next \?\? null\)\)/);
  // After sign-in the forced password change and the Super Admin's security-key confirmation are shown in place, at the
  // address asked for, so that page opens once they are done (and after a reload); the Shell itself never navigates.
  const shell = read("components/Shell.tsx");
  assert.match(shell, /if \(me\.must_change_password\) return <ForcedPasswordChange \/>;/);
  assert.match(shell, /if \(needsKeyConfirmation\(mfa\)\) return <SignInKeyConfirmation \/>;/);
  assert.doesNotMatch(shell, /router\.replace\(/);
});

test("canOpen decides platform addresses by the Shell's platform rule, for every persona", () => {
  for (const [who, me] of everyone()) {
    for (const route of PLATFORM_ROUTES) {
      assert.equal(nav.canOpen(personaOf(me), route, me.permissions), shellAccess(me, route) === "allowed", `${who}: ${route}`);
    }
  }
  const src = read("components/nav.ts");
  const body = src.slice(src.indexOf("export function canOpen("), src.indexOf("export function jumpTargets("));
  assert.match(body, /const platform = platformRouteAccess\(persona, path\);\n\s+if \(platform\) return platform === "allowed";/);
});
