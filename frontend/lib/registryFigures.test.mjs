// SA4 · FE-06: the figures derived from the organisation registry (lib/registryFigures.ts). No test framework is
// installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or
// later). From frontend/:
//     node --test lib/registryFigures.test.mjs
// The figures are computed from rows shaped as GET /platform/organisations returns them (backend/app/routers/platform.py
// `_view`, read here), including rows that are incomplete or malformed. The screens that show the figures are read to
// check that each takes them from this one module. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { incomplete, needsAdmin, registryFigures } from "./registryFigures.ts";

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
  assert.deepEqual(f.byStatus, { active: 0, suspended: 0, other: 0 });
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
  assert.deepEqual(f.byStatus, { active: 1, suspended: 1, other: 1 });
  assert.equal(f.legalEntities, 3);
  assert.equal(f.admins, 3);
  assert.equal(f.activeWithoutAdmin, 0, "only ACTIVE organisations need an admin");
});

test("needsAdmin is the Action Queue's rule: ACTIVE with an empty admin list; an unreadable list is not 'none'", () => {
  assert.equal(needsAdmin(org("a", { admins: [] })), true);
  assert.equal(needsAdmin(org("a", { status: "SUSPENDED", admins: [] })), false);
  assert.equal(needsAdmin(org("a")), false);
  assert.equal(needsAdmin(org("a", { admins: undefined })), false);
  assert.equal(needsAdmin(org("a", { admins: null })), false);
  const f = registryFigures([org("a", { admins: [] }), org("b", { admins: [] }), org("c", { admins: "?" })]);
  assert.equal(f.activeWithoutAdmin, 2);
  assert.equal(f.unreadable.admins, 1);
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
    "components/PlatformAdmin.tsx": ["registryFigures(", "figures.byStatus.suspended", "figures.legalEntities"],
    "components/PlatformTenantMetadata.tsx": ["registryFigures("],
    "components/PlatformUsers.tsx": ["registryFigures("],
    "components/platformQueue.tsx": ["needsAdmin("],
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

test("lib/registryFigures.ts makes no request and imports nothing", () => {
  const src = read("lib/registryFigures.ts");
  assert.doesNotMatch(src, /^import /m);
  assert.doesNotMatch(src, /\bfetch\s*\(|\bapi\s*</);
});
