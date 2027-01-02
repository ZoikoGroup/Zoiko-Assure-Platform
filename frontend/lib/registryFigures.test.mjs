// SA4 · FE-06: the figures derived from the organisation registry (lib/registryFigures.ts). No test framework is
// installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or
// later). From frontend/:
//     node --test lib/registryFigures.test.mjs
// The figures are computed from rows shaped as GET /platform/organisations returns them (backend/app/routers/platform.py
// `_view`, read here), including rows that are incomplete or malformed. The screens that show the figures are read to
// check that each takes them from this one module. lib/registryFigures.ts imports lib/platformAdmin.ts as the app does
// (an extensionless "./platformAdmin", which Next's bundler resolves); an in-thread resolve hook adds the ".ts" for
// Node, so the real module is tested, not a copy. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const { incomplete, needsAdmin, registryFigures } = await import("./registryFigures.ts");
const { noActiveAdmin } = await import("./platformAdmin.ts");

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PLATFORM_PY = read("../backend/app/routers/platform.py");

const entity = (id, cell) => ({ entity_id: id, legal_name: `Entity ${id}`, home_cell_id: cell });
const org = (id, over = {}) => ({
  tenant_id: id, legal_name: `Org ${id}`, status: "ACTIVE", contracting_region: "UK", isolation_tier: "STANDARD",
  created_at: "2026-01-01T00:00:00Z", entities: [], admins: [{ actor_id: `admin-${id}` }], ...over,
});

test("the registry rows carry the fields the figures read (routers/platform.py _view)", () => {
  const view = PLATFORM_PY.slice(PLATFORM_PY.indexOf("def _view"), PLATFORM_PY.indexOf("\ndef ", PLATFORM_PY.indexOf("def _view") + 1));
  for (const field of ["tenant_id", "status", "contracting_region", "entities", "admins", "entity_id", "home_cell_id"]) {
    assert.match(view, new RegExp(`"${field}"`), `_view returns ${field}`);
  }
});

test("an empty registry gives zeros and empty breakdowns, and is complete", () => {
  const f = registryFigures([]);
  assert.equal(f.organisations, 0);
  assert.deepEqual(f.byStatus, { active: 0, pendingReview: 0, suspended: 0, rejected: 0, other: 0 });
  assert.equal(f.legalEntities, 0);
  assert.equal(f.admins, 0);
  assert.equal(f.activeWithoutAdmin, 0);
  assert.deepEqual(f.regions, []);
  assert.deepEqual(f.entitiesByCell, []);
  assert.deepEqual(f.organisationsByCell, []);
  assert.equal(incomplete(f), false);
});

test("counts: organisations by status (SUSPENDED is counted as itself, not as 'not active'), entities and admins", () => {
  const f = registryFigures([
    org("a", { entities: [entity("e1", "cell-1"), entity("e2", "cell-2")] }),
    org("b", { status: "SUSPENDED", entities: [entity("e3", "cell-1")], admins: [] }),
    org("c", { status: "ARCHIVED", admins: [{ actor_id: "x" }, { actor_id: "y" }] }),
  ]);
  assert.equal(f.organisations, 3);
  assert.deepEqual(f.byStatus, { active: 1, pendingReview: 0, suspended: 1, rejected: 0, other: 1 }, "ARCHIVED is no status the API defines");
  assert.equal(f.legalEntities, 3);
  assert.equal(f.admins, 3);
  assert.equal(f.activeWithoutAdmin, 0, "only ACTIVE organisations need an admin");
});

test("needsAdmin is the Action Queue's rule: ACTIVE with no active admin; an unreadable list is not 'none'", () => {
  assert.equal(needsAdmin(org("a", { admins: [] })), true);
  assert.equal(needsAdmin(org("a", { status: "SUSPENDED", admins: [] })), false);
  assert.equal(needsAdmin(org("a")), false);
  assert.equal(needsAdmin(org("a", { admins: undefined })), false);
  assert.equal(needsAdmin(org("a", { admins: null })), false);
  const f = registryFigures([org("a", { admins: [] }), org("b", { admins: [] }), org("c", { admins: "?" })]);
  assert.equal(f.activeWithoutAdmin, 2);
  assert.equal(f.unreadable.admins, 1);
});

test("needsAdmin: a deactivated Organisation Admin is not an active one (lib/platformAdmin.ts noActiveAdmin)", () => {
  const admin = (id, status) => ({ actor_id: id, display_name: id, email: `${id}@example.test`, ...(status ? { status } : {}) });
  assert.equal(needsAdmin(org("a", { admins: [admin("x", "DEACTIVATED")] })), true, "its only admin is deactivated");
  assert.equal(needsAdmin(org("a", { admins: [admin("x", "DEACTIVATED"), admin("y", "DEACTIVATED")] })), true);
  assert.equal(needsAdmin(org("a", { admins: [admin("x", "DEACTIVATED"), admin("y", "ACTIVE")] })), false);
  assert.equal(needsAdmin(org("a", { admins: [admin("x", "ACTIVE")] })), false);
  assert.equal(needsAdmin(org("a", { admins: [admin("x")] })), false, "a status not given counts as active: the server judges");
  assert.equal(needsAdmin(org("a", { status: "SUSPENDED", admins: [admin("x", "DEACTIVATED")] })), false, "only ACTIVE organisations");
  assert.equal(needsAdmin(org("a", { admins: [null, "x"] })), false, "an entry that is not an object is not taken as deactivated");
  // The same answer as the helper the record's own dialogs use, for every one of these lists.
  for (const admins of [[], [admin("x", "DEACTIVATED")], [admin("x", "DEACTIVATED"), admin("y", "ACTIVE")], [admin("x")]]) {
    assert.equal(needsAdmin(org("a", { admins })), noActiveAdmin({ admins }), JSON.stringify(admins));
  }
  // The figures count such an organisation as needing action, and still count its admins as appointed.
  const f = registryFigures([
    org("a", { admins: [admin("x", "DEACTIVATED")] }),
    org("b", { admins: [admin("y", "DEACTIVATED"), admin("z", "ACTIVE")] }),
    org("c", { admins: [] }),
  ]);
  assert.equal(f.activeWithoutAdmin, 2);
  assert.equal(f.admins, 3);
});

test("the registry gives each admin's account status, and the server's own rule counts only ACTIVE accounts", () => {
  const admins = PLATFORM_PY.slice(PLATFORM_PY.indexOf("def _admins"), PLATFORM_PY.indexOf("\ndef ", PLATFORM_PY.indexOf("def _admins") + 1));
  assert.match(admins, /"status": a\.status/, "_admins returns each admin's account status");
  assert.match(PLATFORM_PY, /def _active_owners\(db, tenant_id: str\) -> list\[dict\]:\n\s+return \[a for a in _admins\(db, \[tenant_id\]\)\[tenant_id\] if a\["status"\] == ACCOUNT_ACTIVE\]/);
});

test("regions: organisations per contracting region, largest first then by name; blank or missing is 'not recorded'", () => {
  const f = registryFigures([
    org("a", { contracting_region: "UK" }), org("b", { contracting_region: "EU" }), org("c", { contracting_region: "UK" }),
    org("d", { contracting_region: "  " }), org("e", { contracting_region: undefined }), org("f", { contracting_region: " EU " }),
  ]);
  assert.deepEqual(f.regions, [{ key: null, n: 2 }, { key: "EU", n: 2 }, { key: "UK", n: 2 }]);
  assert.equal(f.regions.reduce((s, r) => s + r.n, 0), f.organisations, "every organisation is in exactly one region row");
});

test("home cells: entities per cell, and organisations with an entity in each cell (an organisation counted once per cell)", () => {
  const f = registryFigures([
    org("a", { entities: [entity("e1", "cell-1"), entity("e2", "cell-1"), entity("e3", "cell-2")] }),
    org("b", { entities: [entity("e4", "cell-1"), entity("e5", null)] }),
  ]);
  assert.deepEqual(f.entitiesByCell, [{ key: "cell-1", n: 3 }, { key: null, n: 1 }, { key: "cell-2", n: 1 }]);
  assert.deepEqual(f.organisationsByCell, [{ key: "cell-1", n: 2 }, { key: null, n: 1 }, { key: "cell-2", n: 1 }]);
  assert.equal(f.entitiesByCell.reduce((s, r) => s + r.n, 0), f.legalEntities);
});

test("malformed rows are left out and reported, never counted as zero or guessed", () => {
  const f = registryFigures([
    org("a", { entities: [entity("e1", "cell-1"), { home_cell_id: "cell-1" }, null, entity("  ", "cell-2")] }),
    org("", {}), { status: "ACTIVE" }, null, "nonsense",
    org("b", { entities: "not a list", admins: undefined }),
  ]);
  assert.equal(f.organisations, 2);
  assert.equal(f.skipped.organisations, 4);
  assert.equal(f.legalEntities, 1);
  assert.equal(f.skipped.entities, 3);
  assert.equal(f.unreadable.entities, 1);
  assert.equal(f.unreadable.admins, 1);
  assert.equal(incomplete(f), true);
  assert.equal(incomplete(registryFigures([org("a")])), false);
});

test("the figures are the same however the rows are ordered", () => {
  const rows = [
    org("a", { contracting_region: "UK", entities: [entity("e1", "cell-1")] }),
    org("b", { status: "SUSPENDED", contracting_region: "EU", admins: [] }),
    org("c", { contracting_region: "EU", entities: [entity("e2", "cell-2"), entity("e3", "cell-1")], admins: [] }),
  ];
  assert.deepEqual(registryFigures([...rows].reverse()), registryFigures(rows));
});

/* ------------------------------------------------------------------------------- one source for every screen */
test("every screen that shows a registry figure takes it from lib/registryFigures.ts", () => {
  const uses = {
    "components/PlatformCommandCenter.tsx": ["registryFigures(", "incomplete("],
    "components/PlatformAdmin.tsx": ["registryFigures(", "figures.byStatus.suspended", "figures.byStatus.pendingReview", "figures.byStatus.rejected",
      "figures.legalEntities"],
    "components/PlatformTenantMetadata.tsx": ["registryFigures("],
    "components/PlatformUsers.tsx": ["registryFigures("],
    "components/platformQueue.tsx": ["organisationCondition("],
  };
  for (const [file, needles] of Object.entries(uses)) {
    const src = read(file);
    assert.match(src, /from "@\/lib\/registryFigures"/, `${file} imports lib/registryFigures`);
    for (const n of needles) assert.ok(src.includes(n), `${file} uses ${n}`);
  }
  // The Tenants page's Suspended card counts SUSPENDED organisations, no longer "total minus active".
  const admin = read("components/PlatformAdmin.tsx");
  assert.match(admin, /<KpiCard label="Suspended"[^\n]*\n\s*value=\{rows \? figures\.byStatus\.suspended : "—"\} \/>/);
  assert.doesNotMatch(admin, /(?:length|organisations)\s*-\s*[a-z.]*active/i);
  // The queue's Action required rule is the shared one, not a local copy.
  assert.doesNotMatch(read("components/platformQueue.tsx"), /status === "ACTIVE" && [^\n]*admins[^\n]*length === 0/);
});

test("lib/registryFigures.ts makes no request and imports only lib/platformAdmin.ts, which imports nothing", () => {
  const src = read("lib/registryFigures.ts");
  assert.deepEqual(src.match(/^import .*$/gm), ['import { noActiveAdmin } from "./platformAdmin";']);
  assert.match(src, /noActiveAdmin\(/, "needsAdmin reuses noActiveAdmin rather than restating it");
  assert.doesNotMatch(src, /\bfetch\s*\(|\bapi\s*</);
  const helper = read("lib/platformAdmin.ts");
  assert.doesNotMatch(helper, /^import /m);
  assert.doesNotMatch(helper, /\bfetch\s*\(|\bapi\s*</);
});

test("admins listed but none active: the record, the directory and Users & Roles say Action required, as the queue does", () => {
  // One rule throughout: the queue's (organisationItems), which is organisationCondition's "no-active-admin", which is
  // needsAdmin, which is noActiveAdmin. The marks beside the admins ask for that rule only (T7), never a review's.
  const queue = read("components/platformQueue.tsx");
  assert.match(queue, /const condition = organisationCondition\(o\);/);
  assert.match(queue, /\} else if \(condition === "no-active-admin"\) \{/);
  const admin = read("components/PlatformAdmin.tsx");
  assert.match(admin, /for \(const item of organisationItems\(orgs\)\) if \(item\.reason === reason && item\.organisation\)/);
  const deactivated = (id) => ({ actor_id: id, display_name: id, email: `${id}@example.test`, status: "DEACTIVATED" });
  const allDeactivated = org("d", { admins: [deactivated("x"), deactivated("y")] });
  assert.equal(needsAdmin(allDeactivated), true);
  assert.equal(noActiveAdmin(allDeactivated), true);
  assert.equal(needsAdmin({ ...allDeactivated, admins: [...allDeactivated.admins, { actor_id: "z", status: "ACTIVE" }] }), false);

  // The record: no list keeps its own empty state; a list none of whose admins is active gets the same mark above it.
  const record = read("app/organisations/[id]/page.tsx");
  assert.match(record, /const needsAdmin = useMemo\(\(\) => \(o \? queuedByOrganisation\(\[o\], "no-active-admin"\)\.get\(o\.tenant_id\) : undefined\), \[o\]\);/);
  const section = record.slice(record.indexOf("{o.admins.length === 0 ? ("), record.indexOf('<ul aria-label="Organisation Admins"'));
  assert.match(section, /\{needsAdmin && <ClassificationBadge classification=\{needsAdmin\.classification\} \/>\}[\s\S]*No Organisation Admin appointed/);
  const listed = section.slice(section.indexOf("\n              ) : (\n"));
  assert.ok(listed.length > 0, "the branch for a non-empty list");
  assert.match(listed, /\{needsAdmin && \(\n\s+<div [^>]*>\n\s+<ClassificationBadge classification=\{needsAdmin\.classification\} \/>/);
  assert.match(listed, /No active Organisation Admin/);
  assert.match(listed, /\{needsAdmin\.why\}/);
  assert.match(listed, /onClick=\{\(\) => openDialog\("admin"\)\}>Appoint Organisation Admin<\/Button>/);

  // The directory and Users & Roles: the badge, and that none of the listed admins is active.
  const summary = admin.slice(admin.indexOf("function AdminSummary("), admin.indexOf("function OrganisationCard("));
  const users = read("components/PlatformUsers.tsx");
  const adminList = users.slice(users.indexOf("function AdminList("), users.indexOf("function OpenOrganisation("));
  for (const [name, src, badge] of [["Tenants & Entities", summary, "\\{flag\\.classification\\}"], ["Users & Roles", adminList, '"ACTION_REQUIRED"']]) {
    const nonEmpty = src.slice(src.indexOf("\n  return (\n    <div>\n"));
    assert.ok(nonEmpty.length > 0, `${name}: the branch for a non-empty list`);
    assert.match(nonEmpty, new RegExp(`\\{flag && <div className="mb-1"><ClassificationBadge classification=${badge} /></div>\\}\\n\\s+<p [^>]*>\\{count\\(org\\.admins\\.length, "appointed", "appointed"\\)\\}\\{flag && ", none active"\\}</p>`), name);
    assert.match(src, /None appointed/, `${name}: the empty list keeps its own text`);
  }
});
