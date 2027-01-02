/* Figures derived from the organisation registry already read (SA4 · FE-06): no request, no estimate, no figure the
   registry does not hold. Pure functions only (the one import, lib/platformAdmin.ts, is pure too), so
   lib/registryFigures.test.mjs runs them under Node's built-in test runner. Every screen that shows one of these figures
   takes it from here, so the Command Center, Tenants & Entities, Tenant Metadata, Users & Roles and the Action Queue
   cannot disagree.

   Rows are read as GET /platform/organisations returns them (backend/app/routers/platform.py `_view`), defensively:
     - an organisation without an ID, or an entity without one, is left out of every figure and counted as skipped
       (as Tenant Metadata has always done);
     - a list that is not a list (entities, admins) contributes nothing and is counted as unreadable, never as zero;
     - a blank or missing region or home cell is grouped as not recorded (null), never guessed;
     - a row repeating an organisation ID already counted is left out of every figure and counted as repeated, so no
       organisation is counted twice.

   Statuses are the four the API defines (routers/platform.py STATUSES, lib/platformAdmin.ts ORG_STATUSES), each counted
   as itself: PENDING_REVIEW (a self-registration awaiting the Super Admin's review), ACTIVE, SUSPENDED and REJECTED (a
   registration the Super Admin rejected; final). Any other value, or none, is counted as other and in no named status:
   a status is never inferred from a missing or unknown one. */

import { noActiveAdmin } from "./platformAdmin";

export type FigureEntity = { entity_id?: unknown; home_cell_id?: unknown };
export type FigureOrg = { tenant_id?: unknown; status?: unknown; contracting_region?: unknown; entities?: unknown; admins?: unknown };

/** The Action Queue's rule for Action required (components/platformQueue.tsx): an ACTIVE organisation with no active
 *  Organisation Admin, by lib/platformAdmin.ts noActiveAdmin (the rule the server's reactivation check follows): none
 *  listed, or every one listed has a DEACTIVATED (or other non-ACTIVE) account. An admin whose status is not given
 *  counts as active, as there. A row whose admin list cannot be read is not counted as having none. */
export const needsAdmin = (o: FigureOrg) => o.status === "ACTIVE" && Array.isArray(o.admins)
  && noActiveAdmin({ admins: o.admins.map((a) => (a && typeof a === "object" ? a : {})) });

/** Why the Action Queue lists an organisation (components/platformQueue.tsx organisationItems), one condition per rule:
 *  - "pending-review": a self-registration awaiting review (PENDING_REVIEW): Action required, decided by Approve or Reject;
 *  - "no-active-admin": an ACTIVE organisation with no active Organisation Admin (needsAdmin): Action required, closed by
 *    appointing one or reactivating a listed one's account;
 *  - "suspended": a SUSPENDED organisation: Review.
 *  The conditions exclude one another (each names a different status), so an organisation is listed at most once and a
 *  registration awaiting review is never also called a missing Organisation Admin. A REJECTED organisation is final and
 *  is not listed; nor is one whose status is missing or not one the API defines. An Organisation Admin appointment
 *  request is not an organisation's condition: it is a request of its own, which the registry rows carry since SA-04
 *  (`pending_appointments`) and the queue lists by its own rule (lib/platformAdmin.ts registryAppointments). */
export type OrganisationCondition = "pending-review" | "no-active-admin" | "suspended";
export function organisationCondition(o: FigureOrg): OrganisationCondition | null {
  if (o.status === "PENDING_REVIEW") return "pending-review";
  if (needsAdmin(o)) return "no-active-admin";
  if (o.status === "SUSPENDED") return "suspended";
  return null;
}

/** "2 active · 1 pending review · 0 suspended · 1 rejected", and the number with another or no status only when there are
 *  some: the one wording of the status breakdown wherever it is shown. */
export function statusBreakdown(s: RegistryFigures["byStatus"]): string {
  return [`${s.active} active`, `${s.pendingReview} pending review`, `${s.suspended} suspended`, `${s.rejected} rejected`,
    ...(s.other ? [`${s.other} with another status`] : [])].join(" · ");
}

const text = (v: unknown) => (typeof v === "string" ? v.trim() : "");
const recorded = (v: unknown) => text(v) || null;

/** A count per value, largest first, then by value; not recorded (null) is ordered as the empty value. */
export type Count<K> = { key: K; n: number };
function ordered<K extends string | null>(m: Map<K, number>): Count<K>[] {
  return [...m.entries()].map(([key, n]) => ({ key, n })).sort((a, b) => b.n - a.n || (a.key ?? "").localeCompare(b.key ?? ""));
}

export type RegistryFigures = {
  /** Organisations with an ID. */
  organisations: number;
  /** Each organisation in exactly one: its status if it is one the API defines, otherwise other. */
  byStatus: { active: number; pendingReview: number; suspended: number; rejected: number; other: number };
  legalEntities: number;
  /** Organisation Admins currently appointed, across every organisation. */
  admins: number;
  /** ACTIVE organisations with no active Organisation Admin (needsAdmin): the Action Queue's Action required items. */
  activeWithoutAdmin: number;
  /** Organisations per contracting region. */
  regions: Count<string | null>[];
  /** Legal entities per home cell. */
  entitiesByCell: Count<string | null>[];
  /** Organisations with at least one legal entity in each home cell. */
  organisationsByCell: Count<string | null>[];
  /** Rows left out or partly unreadable, so a figure is never presented as complete when it is not. */
  skipped: { organisations: number; entities: number; repeated: number };
  unreadable: { entities: number; admins: number };
};

export function registryFigures(rows: readonly unknown[]): RegistryFigures {
  const out: RegistryFigures = {
    organisations: 0, byStatus: { active: 0, pendingReview: 0, suspended: 0, rejected: 0, other: 0 }, legalEntities: 0, admins: 0,
    activeWithoutAdmin: 0, regions: [], entitiesByCell: [], organisationsByCell: [], skipped: { organisations: 0, entities: 0, repeated: 0 },
    unreadable: { entities: 0, admins: 0 },
  };
  const seen = new Set<string>();
  const regions = new Map<string | null, number>();
  const entityCells = new Map<string | null, number>();
  const orgCells = new Map<string | null, number>();
  for (const row of rows) {
    const o = (row && typeof row === "object" ? row : {}) as FigureOrg;
    const id = text(o.tenant_id);
    if (!id) { out.skipped.organisations++; continue; }
    if (seen.has(id)) { out.skipped.repeated++; continue; }
    seen.add(id);
    out.organisations++;
    if (o.status === "ACTIVE") out.byStatus.active++;
    else if (o.status === "PENDING_REVIEW") out.byStatus.pendingReview++;
    else if (o.status === "SUSPENDED") out.byStatus.suspended++;
    else if (o.status === "REJECTED") out.byStatus.rejected++;
    else out.byStatus.other++;
    if (Array.isArray(o.admins)) out.admins += o.admins.length; else out.unreadable.admins++;
    if (needsAdmin(o)) out.activeWithoutAdmin++;
    const region = recorded(o.contracting_region);
    regions.set(region, (regions.get(region) ?? 0) + 1);
    if (!Array.isArray(o.entities)) { out.unreadable.entities++; continue; }
    const cellsHere = new Set<string | null>();
    for (const e of o.entities as FigureEntity[]) {
      if (!e || typeof e !== "object" || !text(e.entity_id)) { out.skipped.entities++; continue; }
      out.legalEntities++;
      const cell = recorded(e.home_cell_id);
      entityCells.set(cell, (entityCells.get(cell) ?? 0) + 1);
      cellsHere.add(cell);
    }
    for (const cell of cellsHere) orgCells.set(cell, (orgCells.get(cell) ?? 0) + 1);
  }
  out.regions = ordered(regions);
  out.entitiesByCell = ordered(entityCells);
  out.organisationsByCell = ordered(orgCells);
  return out;
}

/** Whether any row was left out or could not be read in full, so the figures must say they are incomplete. */
export const incomplete = (f: RegistryFigures) =>
  f.skipped.organisations + f.skipped.entities + f.skipped.repeated + f.unreadable.entities + f.unreadable.admins > 0;
