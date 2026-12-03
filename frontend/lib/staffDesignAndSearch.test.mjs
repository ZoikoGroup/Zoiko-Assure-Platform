// SA4 · FE-09 (Super Admin Planes for Zoiko staff only) and FE-10 (the Super Admin header's organisation search). No
// test framework is installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types
// (Node 22.18 or later). From frontend/:
//     node --test lib/staffDesignAndSearch.test.mjs
// components/nav.ts is imported for real, through an in-thread resolve hook for its "@/" alias and JSON import (as in
// lib/platformAccess.test.mjs), so the Shell's own routeAccess, canOpen and Jump-to targets are tested. Components
// (.tsx) cannot run here, so their wiring is checked in their source; the browser check exercises them. Nothing is
// written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { PLATFORM_PERMISSION, PLATFORM_SCREEN_PATHS } from "./platformAccess.ts";
import { REGISTRY_SEARCH_MAX, organisationSearch, readRegistryFilters } from "./platformAdmin.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ACCESS = JSON.parse(read("lib/screen-access.json"));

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

const PLANES = "/design-system/super-admin";
const OTHER_DESIGN_PAGES = ["/design-system", "/design-system/components", "/design-system/flows", "/design-system/org-workspace", "/design-system/brand-kit"];
const SCREENS = new Set(PLATFORM_SCREEN_PATHS);
/** Every organisation role (lib/screen-access.json, generated from the backend's guards). */
const TENANT_ROLES = Object.entries(ACCESS.roles);
const STAFF = [
  ["content staff", "content", ["content_author"]],
  ["certification manager", "content", ["certify_connectors"]],
  ["Super Admin", "platform", [PLATFORM_PERMISSION]],
];

/* ---------------------------------------------------------------------------------------------------- FE-09 */
test("FE-09: no organisation role may open Super Admin Planes (the Shell shows Access denied, the page never renders)", () => {
  for (const [role, permissions] of TENANT_ROLES) {
    assert.equal(nav.routeAccess("tenant", PLANES, permissions, SCREENS), "denied", role);
    assert.equal(nav.canOpen("tenant", PLANES, permissions), false, `${role}: not followed after sign-in either`);
  }
});

test("FE-09: Zoiko staff keep Super Admin Planes", () => {
  for (const [who, persona, permissions] of STAFF) {
    assert.equal(nav.routeAccess(persona, PLANES, permissions, SCREENS), "allowed", who);
    assert.equal(nav.canOpen(persona, PLANES, permissions), true, who);
  }
});

test("FE-09: every other Design Governance page stays open to everyone signed in", () => {
  for (const page of OTHER_DESIGN_PAGES) {
    for (const [role, permissions] of TENANT_ROLES) assert.equal(nav.routeAccess("tenant", page, permissions, SCREENS), "allowed", `${role} at ${page}`);
    for (const [who, persona, permissions] of STAFF) assert.equal(nav.routeAccess(persona, page, permissions, SCREENS), "allowed", `${who} at ${page}`);
  }
});

test("FE-09: page search and Jump to offer Super Admin Planes to staff only", () => {
  for (const [role, permissions] of TENANT_ROLES) {
    const hrefs = nav.orgSearchTargets(permissions).map((t) => t.href);
    assert.ok(!hrefs.includes(PLANES), `${role}: not in the organisation page search`);
    for (const page of OTHER_DESIGN_PAGES) assert.ok(hrefs.includes(page), `${role}: ${page} still offered`);
    assert.ok(!nav.jumpTargets("tenant", permissions).some((t) => t.href === PLANES), `${role}: not in Jump to`);
  }
  for (const [who, persona, permissions] of STAFF) {
    const targets = nav.jumpTargets(persona, permissions);
    assert.ok(targets.some((t) => t.href === PLANES), `${who}: in Jump to`);
    for (const t of targets) assert.deepEqual(Object.keys(t).sort(), ["group", "href", "label"], "targets carry no access field");
  }
  // Its breadcrumb is unchanged for those who may open it.
  assert.deepEqual(nav.routeMeta(PLANES), { group: "Design Governance", item: { href: PLANES, label: "Super Admin Planes", group: "Design Governance" }, isDetail: false });
});

test("FE-09: the Design Governance sidebar and its phone row leave it out for organisation users; the page refuses them too", () => {
  const dg = read("components/DesignGovernance.tsx");
  assert.match(dg, /\{ id: "super-admin", label: "Super Admin Planes", icon: FileText, href: "\/design-system\/super-admin", staffOnly: true \}/);
  assert.equal((dg.match(/staffOnly: true/g) ?? []).length, 1, "only Super Admin Planes is staff-only");
  assert.match(dg, /const staff = personaOf\(me\) !== "tenant";/);
  assert.equal((dg.match(/const sections = useSections\(\);/g) ?? []).length, 2, "the sidebar and the phone row both use the filtered sections");
  assert.doesNotMatch(dg.slice(dg.indexOf("function Sidebar")), /SECTIONS\.(map|flatMap)/, "nothing renders the unfiltered list");

  const page = read("app/design-system/super-admin/page.tsx");
  assert.match(page, /const allowed = !!me && canOpen\(personaOf\(me\), "\/design-system\/super-admin", me\.permissions\);/);
  assert.match(page, /if \(!allowed\) return <AccessDenied \/>;/);
  // The guard comes before the Design Governance shell, so the sample planes are never rendered for them.
  assert.ok(page.indexOf("if (!allowed) return <AccessDenied />;") < page.indexOf("return <GovernanceShell"));

  // The Shell decides before rendering a standalone page.
  const shell = read("components/Shell.tsx");
  assert.ok(shell.indexOf('routeAccess(personaOf(me), path, me.permissions, PLATFORM_SCREENS) === "denied"') < shell.indexOf("if (isStandalone(path)) return <>{page}"));
});

/* ---------------------------------------------------------------------------------------------------- FE-10 */
test("FE-10: the organisation search takes the text as the registry's own name search does", () => {
  assert.equal(organisationSearch(""), null);
  assert.equal(organisationSearch("   "), null);
  assert.deepEqual(organisationSearch("  acme  "), { q: "acme", href: "/organisations?q=acme" });
  assert.deepEqual(organisationSearch("A&B Ltd #1"), { q: "A&B Ltd #1", href: "/organisations?q=A%26B+Ltd+%231" });
  const long = `${"x".repeat(REGISTRY_SEARCH_MAX - 1)} yyyy`;
  const cut = organisationSearch(long);
  assert.equal(cut.q, "x".repeat(REGISTRY_SEARCH_MAX - 1), "cut to what the API accepts, then trimmed");
  for (const text of ["acme", "  Northwind  ", "100% Real_Name", "Société Générale", long]) {
    const s = organisationSearch(text);
    const landed = readRegistryFilters(new URLSearchParams(s.href.split("?")[1]));
    assert.deepEqual(landed, { q: s.q, status: "" }, `${text}: Tenants & Entities applies exactly the search offered`);
    assert.ok(s.href.startsWith("/organisations?"));
  }
});

test("FE-10: the header offers it after the matching pages, hands off by navigation only, and reads nothing", () => {
  const shell = read("components/PlatformShell.tsx");
  const header = shell.slice(shell.indexOf("function PlatformHeader"));
  assert.match(header, /targets\.some\(\(t\) => t\.href === "\/organisations"\) \? organisationSearch\(q\) : null/, "only with the registry screen");
  assert.match(header, /\.\.\.hits\.map\([^\n]*\n\s*\.\.\.\(orgSearch \? \[\{ href: orgSearch\.href, label: `Search organisations for “\$\{orgSearch\.q\}”`/, "after the pages");
  assert.match(header, /const target = options\[current >= 0 \? current : 0\];\s*if \(target\) \{ e\.preventDefault\(\); reset\(\); router\.push\(target\.href\); \}/);
  assert.match(header, /role="listbox"/);
  assert.match(header, /role="option" aria-selected=\{i === current\}/);
  // No request from the chrome: no API import, no fetch.
  assert.doesNotMatch(shell, /from "@\/lib\/api"|\bfetch\s*\(|useApi/);
});
