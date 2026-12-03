// SA2 · FE-01 (one platform guard) and FE-02 (Super Admin Change password). No test framework is installed in this
// frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/platformAccess.test.mjs
// lib/platformAccess.ts is imported as the app imports it. components/nav.ts is imported too, through an in-thread
// resolve hook for its "@/" alias and JSON import, so the Shell's real routeAccess is tested, not a copy. Components
// (.tsx) cannot run here, so their wiring is checked in their source, and the backend's password contract is read from
// backend/app/auth.py. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  PLATFORM_PERMISSION, PLATFORM_RECORD_PATH, PLATFORM_SCREEN_PATHS, isPlatformPath, personaOf, platformGate, platformRouteAccess,
} from "./platformAccess.ts";
import { ApiError, errText, isAccessDenied } from "./errors.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const BACKEND_AUTH = read("../backend/app/auth.py");
const ACCESS = JSON.parse(read("lib/screen-access.json"));

/* ------------------------------------------------------------------------------------- components/nav.ts, for real */
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith("@/")) {
      const base = path.join(FRONTEND, specifier.slice(2));
      const file = [`${base}.ts`, base].find((f) => existsSync(f) && statSync(f).isFile());
      if (file) return { url: pathToFileURL(file).href, shortCircuit: true };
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

/* ------------------------------------------------------------------------------------------------------ fixtures */
/** Sessions as GET /auth/session reports them (`actor`): organisation- or platform-wide permissions only. */
const SESSIONS = {
  superAdmin: { tenant_id: null, permissions: [PLATFORM_PERMISSION] },
  cco: { tenant_id: "tenant-a", permissions: ACCESS.roles.CCO },
  orgAdmin: { tenant_id: "tenant-a", permissions: ACCESS.roles.TENANT_OWNER },
  securityAdmin: { tenant_id: "tenant-a", permissions: ACCESS.roles.TENANT_SECURITY_ADMIN },
  contentStaff: { tenant_id: null, permissions: ["content_author"] },
  certificationManager: { tenant_id: null, permissions: ["certify_connectors"] },
};
const NOT_PLATFORM = ["cco", "orgAdmin", "securityAdmin", "contentStaff", "certificationManager"];
const RECORD = "/organisations/0f7c2b9e-1d4a-4c55-9a7e-3b1f2a6c8d90";
/** The eight platform routes: the seven linked platform screens and an organisation's registry record. */
const PLATFORM_ROUTES = [...PLATFORM_SCREEN_PATHS, RECORD];

/** The screens the Shell treats as platform screens: components/PlatformShell.tsx PLATFORM_NAV's links but "/". */
const PLATFORM_SHELL = read("components/PlatformShell.tsx");
const NAV_BLOCK = PLATFORM_SHELL.slice(PLATFORM_SHELL.indexOf("const PLATFORM_NAV"), PLATFORM_SHELL.indexOf("\n];", PLATFORM_SHELL.indexOf("const PLATFORM_NAV")));
const NAV_LINKS = [...NAV_BLOCK.matchAll(/href: "(\/[^"]*)"/g)].map((m) => m[1]);
const SHELL_PLATFORM_SCREENS = new Set(NAV_LINKS.filter((h) => h !== "/"));

const access = (who, p) => nav.routeAccess(personaOf(SESSIONS[who]), p, SESSIONS[who].permissions, SHELL_PLATFORM_SCREENS);

/** The page file serving `route` (app/<route>/page.tsx; the record route is app/organisations/[id]/page.tsx). */
const pageFile = (route) => (route === RECORD ? "app/organisations/[id]/page.tsx" : `app${route}/page.tsx`);

/** The source of `name`'s top-level function (to the next line that starts a declaration). */
function fn(src, name) {
  const start = src.search(new RegExp(`^(export )?function ${name}\\b`, "m"));
  assert.ok(start >= 0, `${name} is defined`);
  const rest = src.slice(start + 1);
  const end = rest.search(/^(export |const |function |type |\/\*\*? )/m);
  return src.slice(start, end < 0 ? undefined : start + 1 + end);
}

/* --------------------------------------------------------------------------------------------------------- FE-01 */
test("the persona of the Super Admin, an organisation CCO and content staff, from the session the server reports", () => {
  assert.equal(personaOf(SESSIONS.superAdmin), "platform");
  assert.equal(personaOf(SESSIONS.cco), "tenant");
  assert.equal(personaOf(SESSIONS.orgAdmin), "tenant");
  assert.equal(personaOf(SESSIONS.securityAdmin), "tenant");
  assert.equal(personaOf(SESSIONS.contentStaff), "content");
  assert.equal(personaOf(SESSIONS.certificationManager), "content");
  // A member of an organisation is never the platform persona, whatever it holds (the API refuses it platform routes).
  assert.equal(personaOf({ tenant_id: "tenant-a", permissions: [PLATFORM_PERMISSION] }), "tenant");
  // The Super Admin's one permission is the backend's: no organisation role confers it.
  for (const [role, perms] of Object.entries(ACCESS.roles)) assert.ok(!perms.includes(PLATFORM_PERMISSION), role);
});

test("lib/actor.tsx re-exports this persona rule rather than keeping a second one", () => {
  const actor = read("lib/actor.tsx");
  assert.match(actor, /export \{ personaOf, type Persona \} from "\.\/platformAccess";/);
  assert.doesNotMatch(actor, /function personaOf/);
});

test("a platform page renders nothing before the session is known, the page for the Super Admin, Access denied otherwise", () => {
  assert.equal(platformGate(null), "pending");
  assert.equal(platformGate(undefined), "pending");
  assert.equal(platformGate(SESSIONS.superAdmin), "allowed");
  for (const who of NOT_PLATFORM) assert.equal(platformGate(SESSIONS[who]), "denied", who);
  // A session without permissions yet is not the Super Admin.
  assert.equal(platformGate({ tenant_id: null }), "denied");
});

test("the eight platform routes: allowed to the Super Admin, denied to everyone else", () => {
  assert.equal(PLATFORM_ROUTES.length, 8);
  for (const route of PLATFORM_ROUTES) {
    assert.ok(isPlatformPath(route), route);
    assert.equal(platformRouteAccess("platform", route), "allowed", route);
    assert.equal(platformRouteAccess("tenant", route), "denied", route);
    assert.equal(platformRouteAccess("content", route), "denied", route);
  }
});

test("sub-paths and neighbouring addresses are not platform routes (they are left to the other rules and the 404 page)", () => {
  for (const p of ["/organisations/abc/edit", "/organisations/", "/tenant-metadata/x", "/action-queue/1", "/organisationsx",
    "/service-health-old", "/", "/login", "/obligations", "/admin/users", "/admin/identity"]) {
    assert.equal(isPlatformPath(p), false, p);
    assert.equal(platformRouteAccess("tenant", p), null, p);
  }
  assert.ok(PLATFORM_RECORD_PATH.test("/organisations/x"));
  assert.ok(!PLATFORM_RECORD_PATH.test("/organisations/x/y"));
});

test("the Shell's platform screens are exactly PLATFORM_SCREEN_PATHS (components/PlatformShell.tsx PLATFORM_NAV)", () => {
  assert.ok(NAV_LINKS.includes("/"), "the Command Center is linked");
  assert.deepEqual([...SHELL_PLATFORM_SCREENS].sort(), [...PLATFORM_SCREEN_PATHS].sort());
  // The Shell derives PLATFORM_SCREENS from PLATFORM_NAV and hands them to routeAccess.
  assert.match(PLATFORM_SHELL, /export const PLATFORM_SCREENS[^;]*PLATFORM_NAV\.flatMap/s);
  assert.match(read("components/Shell.tsx"), /routeAccess\(personaOf\(me\), path, me\.permissions, PLATFORM_SCREENS\)/);
});

test("the Shell's routeAccess (components/nav.ts) applies the same rule to every persona on all eight routes", () => {
  for (const route of PLATFORM_ROUTES) {
    assert.equal(access("superAdmin", route), "allowed", route);
    for (const who of NOT_PLATFORM) assert.equal(access(who, route), "denied", `${who} ${route}`);
  }
  // Deeper addresses below a platform route are no page for anyone (the 404 page), never platform content.
  for (const who of ["superAdmin", ...NOT_PLATFORM]) {
    for (const p of ["/organisations/abc/edit", "/tenant-metadata/x", "/jit-access/x/y"]) assert.equal(access(who, p), "server", `${who} ${p}`);
  }
});

test("organisation, content-staff and Super Admin routes keep their current access", () => {
  // Organisation users: every entry and tab their own sidebar offers opens (CCO, the Organisation Admin, a security admin).
  for (const who of ["cco", "orgAdmin", "securityAdmin"]) {
    const perms = SESSIONS[who].permissions;
    const entries = nav.orgNav(perms).flatMap((g) => g.items);
    assert.ok(entries.length > 0, who);
    for (const item of entries) {
      assert.equal(access(who, item.href), "allowed", `${who} ${item.href}`);
      const tabs = nav.offeredTabs(item, nav.openableScreens("tenant", perms));
      for (const tab of tabs) assert.equal(access(who, tab.screen), "allowed", `${who} ${tab.screen}`);
    }
  }
  // The CCO keeps its full workspace; the security admin (no business read) keeps Team & Access only.
  for (const p of ["/", "/obligations", "/controls", "/evidence", "/governance", "/applicability", "/entities", "/audit-reporting", "/admin/users"]) {
    assert.equal(access("cco", p), "allowed", p);
  }
  assert.equal(access("securityAdmin", "/admin/users"), "allowed");
  assert.equal(access("securityAdmin", "/obligations"), "denied");
  // An organisation user's record pages stay with the page and the server (entity-scoped roles).
  assert.equal(access("cco", "/obligations/lineage-1"), "server");
  assert.equal(access("cco", "/controls/control-1"), "server");
  // Content staff keep their tools and are refused customer and platform screens.
  for (const p of ["/regulatory", "/sources", "/rules", "/rules/workbench", "/admin/releases"]) assert.equal(access("contentStaff", p), "allowed", p);
  for (const p of ["/obligations", "/evidence", "/controls", ...PLATFORM_ROUTES]) assert.equal(access("contentStaff", p), "denied", p);
  // The Super Admin keeps its home and Administration pages, and is refused customer screens.
  for (const p of ["/", "/admin/users", "/admin/identity", "/design-system"]) assert.equal(access("superAdmin", p), "allowed", p);
  for (const p of ["/obligations", "/controls", "/evidence", "/governance", "/regulatory", "/rules"]) assert.equal(access("superAdmin", p), "denied", p);
});

test("every platform route's page renders through the shared PlatformOnly guard and keeps no check of its own", () => {
  for (const route of PLATFORM_ROUTES) {
    const file = pageFile(route);
    assert.ok(existsSync(path.join(FRONTEND, file)), `${file} exists`);
    const src = read(file);
    assert.match(src, /import \{ PlatformOnly \} from "@\/components\/PlatformOnly";/, file);
    const start = src.indexOf("export default function");
    const page = src.slice(start, src.indexOf("\n}", start) + 2);
    assert.match(page, /^export default function \w+\(\) \{\n  return <PlatformOnly>.*<\/PlatformOnly>;\n\}$/, `${file}: the whole page is wrapped`);
    assert.doesNotMatch(src, /personaOf\(/, `${file}: no persona check of its own`);
  }
  // No other page re-implements a platform check.
  const pages = [];
  const walk = (dir) => {
    for (const name of readdirSync(path.join(FRONTEND, dir))) {
      const rel = `${dir}/${name}`;
      if (statSync(path.join(FRONTEND, rel)).isDirectory()) walk(rel);
      else if (/\.tsx?$/.test(name)) pages.push(rel);
    }
  };
  walk("app");
  const own = pages.filter((f) => /personaOf\(me\) !== "platform"/.test(read(f)));
  assert.deepEqual(own, [], "persona checks copied into pages");
});

test("PlatformOnly decides from the session already held: nothing before it is known, Access denied for others, no request", () => {
  const src = read("components/PlatformOnly.tsx");
  assert.match(src, /const gate = platformGate\(me\);/);
  assert.match(src, /if \(gate === "pending"\) return null;/);
  assert.match(src, /if \(gate === "denied"\) return <AccessDenied \/>;/);
  assert.doesNotMatch(src, /\b(useApi|api|fetch)\s*[<(]/, "the guard makes no request");
  // The Shell renders no page before the session is known, and checks the route before rendering one.
  const shell = fn(read("components/Shell.tsx"), "Frame");
  const skeleton = shell.indexOf("if (!ready || !me) return <ShellSkeleton");
  const check = shell.indexOf("routeAccess(");
  assert.ok(skeleton > 0 && check > skeleton, "session first, then the route check");
});

/* --------------------------------------------------------------------------------------------------------- FE-02 */
test("the Super Admin account menu offers Change password through the shared dialog", () => {
  const menu = fn(PLATFORM_SHELL, "AccountMenu");
  assert.match(PLATFORM_SHELL, /import \{ ChangePassword, [^}]*\} from "\.\/Shell";/);
  assert.match(menu, /<DropdownItem icon=\{KeyRound\} onClick=\{\(\) => \{ close\(\); setPw\(true\); \}\}>Change password<\/DropdownItem>/);
  assert.match(menu, /\{pw && <ChangePassword onClose=\{\(\) => setPw\(false\)\} \/>\}/);
  // Placed as it was in the shared menu: after "My access & permissions", before the design system.
  assert.ok(menu.indexOf("My access & permissions") < menu.indexOf("Change password"));
  assert.ok(menu.indexOf("Change password") < menu.indexOf("Design system"));
  // No second password implementation in the platform chrome: no request of its own and no password field.
  assert.doesNotMatch(PLATFORM_SHELL, /\b(api|useApi|fetch)\s*\(|type="password"/);
});

test("the shared dialog cannot close or resend while the change runs, and confirms the new password", () => {
  const shell = read("components/Shell.tsx");
  const dialog = fn(shell, "ChangePassword");
  const form = fn(shell, "PasswordForm");
  assert.match(dialog, /^export function ChangePassword/);
  assert.match(dialog, /<Modal open onClose=\{onClose\} title="Change password" size="sm" busy=\{action\.busy\}>/);
  assert.match(dialog, /<PasswordForm action=\{action\}/);
  assert.match(dialog, /role="status"[^>]*>Password changed\. Your other sessions have been signed out\.</);
  // One run at a time (components/ui.tsx useAction), Cancel and submit disabled while it runs.
  assert.match(form, /const a = action \?\? own;/);
  assert.match(form, /disabled=\{a\.busy\} onClick=\{onCancel\}>Cancel</);
  assert.match(form, /disabled=\{!cur \|\| !nw \|\| nw !== conf \|\| a\.busy\}/);
  assert.match(form, /Passwords don&apos;t match\./);
  // The existing API client and contract: POST /auth/password with the current and the new password.
  assert.match(form, /api\("\/auth\/password", \{ method: "POST", json: \{ current_password: cur, new_password: nw \} \}\)/);
  // Passwords are never stored, logged or put in a toast.
  for (const src of [dialog, form]) {
    assert.doesNotMatch(src, /localStorage|sessionStorage|console\./);
    assert.doesNotMatch(src, /toast\([^)]*\b(cur|nw|conf)\b/);
  }
  // The forced first change keeps its own labels (no busy label, no Cancel).
  assert.match(fn(shell, "ForcedPasswordChange"), /<PasswordForm currentLabel="Temporary password" submitLabel="Set password and continue" onChanged=\{refresh\} \/>/);
});

test("the backend's password contract: the form's hint states its policy, and its refusals keep their own words", () => {
  // backend/app/auth.py: POST /auth/password {current_password, new_password}; 403 for a wrong current password; 422 for
  // the policy (at least MIN_PASSWORD characters, upper and lower case, a digit) and for reusing the current password.
  assert.match(BACKEND_AUTH, /@router\.post\("\/password"\)/);
  assert.match(BACKEND_AUTH, /class PasswordIn\(BaseModel\):[\s\S]*?current_password: str\n\s+new_password: str/);
  const min = Number(BACKEND_AUTH.match(/^MIN_PASSWORD = (\d+)$/m)[1]);
  assert.match(BACKEND_AUTH, /pw\.lower\(\) != pw and pw\.upper\(\) != pw and any\(c\.isdigit\(\) for c in pw\)/);
  assert.match(read("components/Shell.tsx"), new RegExp(`hint="At least ${min} characters, with upper- and lower-case letters and a digit\\."`));
  const wrong = BACKEND_AUTH.match(/HTTPException\(403, "(Current password is incorrect)"\)/)[1];
  const policy = BACKEND_AUTH.match(/HTTPException\(422, f"Use at least \{MIN_PASSWORD\} (characters with upper- and lower-case letters and a digit)"\)/);
  assert.ok(policy, "the policy refusal");
  // A wrong current password is a business refusal, not a lack of access: its message is shown as the server wrote it.
  const e403 = new ApiError(403, wrong, undefined, "POST");
  assert.equal(isAccessDenied(e403), false);
  assert.equal(errText(e403), "Current password is incorrect");
  const policyText = `Use at least ${min} ${policy[1]}`;
  assert.equal(errText(new ApiError(422, policyText, undefined, "POST")), policyText);
  const reuse = "Choose a new password that differs from the current one";
  assert.match(BACKEND_AUTH, new RegExp(`HTTPException\\(422, "${reuse}"\\)`));
  assert.equal(errText(new ApiError(422, reuse, undefined, "POST")), reuse);
});
