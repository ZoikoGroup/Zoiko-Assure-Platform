"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { ArrowRight, Building2, Info, KeyRound, Search, ShieldCheck, UserCheck, UserRound, UserX, Users } from "lucide-react";
import { api, useApi } from "@/lib/api";
import { useAuth, type Me } from "@/lib/actor";
import {
  accountChangePath, accountStatus, accountTarget, matchesAdminSearch, readUsersTab, staffAccountChangeable, staffAccountStatus,
  type AccountStatus, type UsersTab,
} from "@/lib/platformAdmin";
import { AccountStatusBadge, ChangeAccountStatus } from "./AccountStatus";
import { registryFigures } from "@/lib/registryFigures";
import { ROLE_CODES, roleAbout, roleLabel } from "@/lib/roles";
import {
  Alert, Button, DescriptionList, EmptyState, ErrorState, KpiCard, PlaneBadge, SearchInput, Select, Skeleton,
  TBody, THead, Table, TabPanel, Tabs, Td, Th, Tr, buttonClasses,
} from "./ds";
import { ClassificationBadge, count } from "./platformQueue";
import { RegistryReadStamp, useRegistrySnapshot } from "./RegistrySnapshot";
import {
  OrganisationStatus, PendingAppointmentsNote, RegistryHeading, RegistryScope, RegistrySection, SortChip, queuedByOrganisation,
  usePendingAppointmentsByOrganisation, type RegistryOrg,
} from "./PlatformAdmin";
import { Drawer, usePageTitle, useSortedRows } from "./ui";
import { KeyRecoveryRequests } from "./KeyRecovery";
import { useRecoveryRequests } from "./keyRecoveryData";
import { SecurityKeys, useSecurityKeys } from "./SecurityKeys";
import { YourAccess } from "./your-access/YourAccess";
import { YourSessions, type Session } from "./your-access/Sessions";

/* Users & Roles for the Zoiko Super Admin (persona "platform") on /admin/users; organisation users and content staff
   keep their own view of that route (app/admin/users/page.tsx).

   Reads, all of them served to this role and nothing else (backend tests/read_authorization_matrix.json, SUPER_ADMIN):
     the signed-in account (from the session check the shell already made; Your Access's Refresh repeats it), GET /sessions,
     GET /actors (this role is served only Zoiko staff accounts, tenant_id null), and GET /platform/organisations through
     the shared registry snapshot (components/RegistrySnapshot.tsx, SA4 · FE-04: read once for every Super Admin screen).
   Your Access also reads the account's own security keys (T9: GET /auth/step-up; components/SecurityKeys.tsx) and the
   security-key recovery requests (T8: GET /auth/webauthn/recovery-requests, and, only when another person's request
   awaits a decision, GET /actors?actor_type=HUMAN to name who asked; components/KeyRecovery.tsx).
   Each tab reads its data the first time it is opened and keeps it while the page is open, so switching tabs never
   repeats a request; every registry read is an audit record. The writes are ending one of your own sessions
   (POST /sessions/{id}/revoke), deactivating or reactivating another Zoiko staff account (SA5 BE-02:
   POST /platform/principals/{id}/deactivate or /reactivate, with a security-key confirmation; components/AccountStatus.tsx),
   deciding another Super Admin's recovery request (POST /auth/webauthn/recovery-requests/{id}/approval/options and
   /approve with your own security key, or /reject with a reason), adding a security key to your own account
   (POST /auth/webauthn/registration/options and /registration, confirmed with a key you already have) and revoking one
   (POST /auth/webauthn/credentials/{id}/revocation/options and /revoke, confirmed with another of your keys; it ends your
   other sessions, so the session list is read again). Your Access has the anchors #security-keys and #key-recovery; the
   Action Queue links to the latter.
   The role registry, role assignments, other people's effective access and sessions
   are organisation-administrator reads: this role is refused them (and every refusal is audited), so none is made.
   The open tab is part of the address (?tab=staff|admins|roles; none for Your Access, lib/platformAdmin.ts), so a tab
   can be linked to and Back returns to it; the page that renders this view needs a Suspense boundary for that. */

type TabKey = UsersTab;
/** Below 640px the four full labels need about 500px, so the tab strip would scroll and hide the last tab: there they
 *  use their short names and no icon (each tab's accessible name is the label it shows). */
const TABS: { value: TabKey; label: string; short: string; icon: LucideIcon }[] = [
  { value: "access", label: "Your Access", short: "Access", icon: UserRound },
  { value: "staff", label: "Zoiko Staff", short: "Staff", icon: Users },
  { value: "admins", label: "Organisation Admins", short: "Admins", icon: Building2 },
  { value: "roles", label: "Roles", short: "Roles", icon: ShieldCheck },
];
const tabItems = TABS.map(({ value, label, short, icon: Icon }) => ({
  value,
  label: <><Icon size={15} aria-hidden className="hidden shrink-0 sm:block" /><span className="sm:hidden">{short}</span><span className="hidden sm:inline">{label}</span></>,
}));

/** A Zoiko staff account from GET /actors. `roles` is the account's cached organisation-/platform-wide roles; `status` its
 *  account status (SA5 BE-02: ACTIVE or DEACTIVATED). */
type StaffRow = {
  actor_id: string; tenant_id: string | null; actor_type: string; display_name: string; email: string | null; roles: string[] | null;
  authority_basis: string | null; tenant_name?: string; status?: string;
};
/** What POST /platform/principals/{id}/deactivate or /reactivate answers for a staff account (routers/platform.py
 *  `_set_staff_status`). */
type StaffAccountChange = {
  principal_id: string; display_name: string; actor_type: string; tenant_id: null; status: string; sessions_revoked: number;
};

/* -------------------------------------------------------------------------------------------------- role catalogue */
/** How each role is granted, as the backend implements it (app/iam.py ASSIGNABILITY, app/routers/platform.py,
 *  app/accounts.py; platform roles "are never granted through any API", iam.py). Read-only facts for display: no
 *  permission mapping is restated here, because none is served to this role. */
type Grant = "provisioned" | "super-admin" | "organisation" | "organisation-revoke";
const GRANT: Record<Grant, { label: string; tone: string }> = {
  provisioned: { label: "Server-provisioned only", tone: "border-line-strong bg-fg/5 text-fg-secondary" },
  "super-admin": { label: "Appointed by the Super Admin", tone: "border-accent-secondary/50 bg-accent-secondary/10 text-accent-secondary-fg" },
  organisation: { label: "Organisation-administered", tone: "border-accent/50 bg-accent/10 text-accent-fg" },
  "organisation-revoke": { label: "Organisation-administered (revoke only)", tone: "border-accent/50 bg-accent/10 text-accent-fg" },
};
const PROVISIONED = "Provisioned by the server (the one-time bootstrap or the demo seed). No API grants it, so it is never assigned from this screen.";
const BUSINESS = "The organisation's Security Administrator, for the whole organisation or one of its legal entities.";
const ROLE_GRANT: Record<string, { plane: "platform" | "organisation"; grant: Grant; assignedBy: string }> = {
  SUPER_ADMIN: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  CONNECTOR_CERTIFICATION_MANAGER: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  CONTENT_ANALYST: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  ENCODING_ENGINEER: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  CONTENT_LEGAL_REVIEWER: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  CONTENT_RELEASE_MANAGER: { plane: "platform", grant: "provisioned", assignedBy: PROVISIONED },
  /* Granted by platform.py (create, appoint) and registration.py complete_registration; removed only by platform.py
     revoke_org_admin (reason, security-key confirmation, sessions ended, LAST_ADMIN), never through the organisation's
     own role API (iam.py revoke_role: ROLE_NOT_REVOCABLE). lib/securityInformation.test.mjs checks this text. */
  TENANT_OWNER: { plane: "organisation", grant: "super-admin",
    assignedBy: "The Zoiko Super Admin, when creating an organisation or from its record in Tenants & Entities; self-registration also gives it to the person who registers a new organisation. Only the Super Admin can remove it, from that record, with a reason and a security-key confirmation. Removal ends the person's sessions and is refused if it would leave an active organisation without an active Organisation Admin." },
  TENANT_SECURITY_ADMIN: { plane: "organisation", grant: "organisation", assignedBy: "The organisation's Organisation Admin, for the whole organisation." },
  CCO: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  LEGAL_REVIEWER: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  REGULATORY_ANALYST: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  CONTROL_OWNER: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  INTERNAL_AUDIT: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  AI_GOVERNANCE_LEAD: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  PLATFORM_ADMIN: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  RISK_APPROVER: { plane: "organisation", grant: "organisation", assignedBy: BUSINESS },
  EXTERNAL_AUDITOR: { plane: "organisation", grant: "organisation-revoke",
    assignedBy: "Not assignable through the API. The organisation's Security Administrator can revoke it." },
  SERVICE: { plane: "organisation", grant: "organisation-revoke",
    assignedBy: "Not assignable through the API. The organisation's Security Administrator can revoke it." },
};
/** The six platform roles: the only roles a Zoiko staff account can hold, so the only useful staff filter values. */
const PLATFORM_ROLES = ROLE_CODES.filter((r) => ROLE_GRANT[r]?.plane === "platform");

/* ------------------------------------------------------------------------------------------------------- the page */
export function PlatformUsers() {
  const { me } = useAuth();
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle("Users & Roles"); return () => setTitle(""); }, [setTitle]);
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const tab = readUsersTab(params.get("tab"));
  const [opened, setOpened] = useState<Set<TabKey>>(() => new Set<TabKey>([tab]));
  useEffect(() => { setOpened((s) => (s.has(tab) ? s : new Set(s).add(tab))); }, [tab]);
  const wanted = (t: TabKey) => tab === t || opened.has(t);  // the open tab reads at once, before the effect records it
  const open = (v: string) => {
    const t = readUsersTab(v);
    const qs = new URLSearchParams(window.location.search);
    if (t === "access") qs.delete("tab"); else qs.set("tab", t);
    const s = qs.toString();
    router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
  };

  // Each tab's reads, made the first time it is opened and kept while the page is open. Your Access's three (your
  // sessions, security keys and recovery requests) wait for that tab, so opening another tab reads none of them.
  const sessions = useApi<Session[]>(wanted("access") ? "/sessions" : null, [], { keepOnFailure: false });
  const recovery = useRecoveryRequests({ names: true, enabled: wanted("access") });
  const securityKeys = useSecurityKeys({ enabled: wanted("access") });
  const [staffQ, setStaffQ] = useState("");
  const [staffType, setStaffType] = useState("");
  const [staffRole, setStaffRole] = useState("");
  const qs = new URLSearchParams();
  if (staffQ) qs.set("q", staffQ);
  if (staffType) qs.set("actor_type", staffType);
  if (staffRole) qs.set("role", staffRole);
  const staffQuery = qs.toString();
  const staff = useApi<StaffRow[]>(wanted("staff") ? `/actors${staffQuery ? `?${staffQuery}` : ""}` : null, [], { keepOnFailure: false });
  // The shared registry snapshot (SA4 · FE-04), read only when this tab is opened and no Super Admin screen has read it.
  // A failed read is shown as before (the tab's error state), not the earlier rows.
  const snapshot = useRegistrySnapshot();
  const adminsWanted = wanted("admins");
  const { ensure } = snapshot;
  useEffect(() => { if (adminsWanted) void ensure(); }, [adminsWanted, ensure]);
  const registry: Loaded<RegistryOrg[]> = {
    data: snapshot.error ? null : snapshot.data, error: snapshot.error, loading: snapshot.loading || (!snapshot.data && !snapshot.error),
    reload: () => void snapshot.refresh(),
  };

  if (!me) return null;
  return (
    <div className="space-y-6">
      <RegistryHeading kicker="Zoiko platform administration" title="Users & Roles">
        <p>Your own access and sessions, the Zoiko staff accounts, every organisation&apos;s Organisation Admins, and the role catalogue.
          Organisation Admins are appointed from each organisation&apos;s record; every other role is provisioned by the server or administered
          by the organisation itself.</p>
      </RegistryHeading>
      <RegistryScope>
        <span className="font-semibold text-fg">Staff accounts and registry metadata only.</span> The people, evidence and assurance records of
        customer organisations are not reachable from this role.
      </RegistryScope>

      <div>
        <Tabs id="pu" label="Users & Roles" value={tab} onChange={open} items={tabItems} />
        <TabPanel id="pu" value={tab} className="pt-6 focus-visible:outline-offset-4">
          {tab === "access" && (
            <div className="space-y-6">
              <YourAccess onRefreshed={() => Promise.all([sessions.reload(), securityKeys.reload(), recovery.reload()])} />
              <SecurityKeys keys={securityKeys} onSessionsChanged={() => { void sessions.reload(); }} />
              <YourSessions sessions={sessions} />
              <KeyRecoveryRequests recovery={recovery} />
            </div>
          )}
          {tab === "staff" && (
            <StaffTab me={me} staff={staff} filters={{ q: staffQ, type: staffType, role: staffRole }}
              onFilters={(f) => { setStaffQ(f.q); setStaffType(f.type); setStaffRole(f.role); }}
              onStatus={(id, status) => staff.setData((rows) => rows && rows.map((r) => (r.actor_id === id ? { ...r, status } : r)))} />
          )}
          {tab === "admins" && <OrganisationAdmins registry={registry} stamp={<RegistryReadStamp snapshot={snapshot} />} />}
          {tab === "roles" && <RolesTab />}
        </TabPanel>
      </div>
    </div>
  );
}

type Loaded<T> = { data: T | null; error: unknown; loading: boolean; reload: () => void };

/* ------------------------------------------------------------------------------------------------- Zoiko Staff */
type StaffFilters = { q: string; type: string; role: string };
type StaffSort = "name" | "email" | "type" | "role";
const STAFF_SORTS: { key: StaffSort; label: string; sortValue: (r: StaffRow) => string }[] = [
  { key: "name", label: "Name", sortValue: (r) => r.display_name.toLocaleLowerCase() },
  { key: "email", label: "Email", sortValue: (r) => (r.email ?? "").toLocaleLowerCase() },
  { key: "type", label: "Type", sortValue: (r) => r.actor_type },
  { key: "role", label: "Platform role", sortValue: (r) => roleLabel(r.roles?.[0] ?? "").toLocaleLowerCase() },
];

function StaffTab({ me, staff, filters, onFilters, onStatus }: {
  me: Me; staff: Loaded<StaffRow[]>; filters: StaffFilters; onFilters: (f: StaffFilters) => void;
  onStatus: (actorId: string, status: AccountStatus) => void;
}) {
  const [text, setText] = useState(filters.q);
  // The open Details drawer follows the row as the list holds it, so a status change shows there too.
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // The account being deactivated or reactivated (SA5 BE-02), while its dialog is open, and what the last change did.
  const [changing, setChanging] = useState<StaffRow | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const rows = useMemo(() => staff.data ?? [], [staff.data]);
  const selected = selectedId ? rows.find((r) => r.actor_id === selectedId) ?? null : null;
  const { sorted, sort, toggle } = useSortedRows(rows, STAFF_SORTS);
  const dir = (k: StaffSort) => (sort?.key === k ? sort.dir : null);
  const filtering = !!(filters.q || filters.type || filters.role);
  const clear = () => { setText(""); onFilters({ q: "", type: "", role: "" }); };
  // The dialog opens on its own, never over the Details drawer: the drawer closes first.
  const change = (r: StaffRow) => { setNotice(null); setSelectedId(null); setChanging(r); };
  const action = (r: StaffRow) => staffAccountChangeable(r, me.actor_id) ? <StaffAccountAction row={r} onChange={change} /> : null;
  return (
    <div className="space-y-6">
      <Alert tone="info" title="Platform roles are not assigned here">
        Zoiko staff belong to no customer organisation. Their roles are provisioned by the server (the one-time bootstrap or the demo seed); no
        API grants them. You can deactivate or reactivate another staff account that signs in; never your own.
      </Alert>
      {/* Always present, so the outcome is announced when it is written; the visible copy below can be dismissed. */}
      <p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>
      {notice && <Alert tone="verified" onDismiss={() => setNotice(null)}>{notice}</Alert>}
      <RegistrySection title="Zoiko staff accounts" description="Platform and content-operations accounts. Only HUMAN accounts can sign in."
        aside={staff.data && <p className="type-caption text-fg-muted" aria-live="polite">{count(rows.length, "account")}{filtering ? " match" : ""}</p>}>
        <form role="search" aria-label="Filter staff accounts" className="flex flex-col gap-3 md:flex-row md:items-center"
          onSubmit={(e) => { e.preventDefault(); onFilters({ ...filters, q: text.trim() }); }}>
          <div className="min-w-0 md:flex-1">
            <SearchInput aria-label="Name or email" placeholder="Search name or email" maxLength={100} value={text} onChange={(e) => setText(e.target.value)} />
          </div>
          <div className="md:w-40"><Select aria-label="Principal type" value={filters.type} onChange={(e) => onFilters({ ...filters, type: e.target.value })}
            options={[{ value: "", label: "Any type" }, { value: "HUMAN", label: "HUMAN" }]} /></div>
          <div className="md:w-60"><Select aria-label="Platform role" value={filters.role} onChange={(e) => onFilters({ ...filters, role: e.target.value })}
            options={[{ value: "", label: "Any platform role" }, ...PLATFORM_ROLES.map((r) => ({ value: r, label: roleLabel(r) }))]} /></div>
          <div className="flex gap-2">
            <Button type="submit" variant="secondary" icon={Search}>Search</Button>
            {filtering && <Button variant="ghost" onClick={clear}>Clear</Button>}
          </div>
        </form>
        <div className="mt-4">
          {!staff.data && staff.error ? <ErrorState error={staff.error} title="The staff accounts could not be loaded" onRetry={() => staff.reload()} />
            : !staff.data ? <ListLoading label="Loading the staff accounts" />
            : rows.length === 0 ? (
              filtering ? <EmptyState icon={Users} title="No staff accounts match" description="Change the search or the filters."
                action={<Button size="sm" variant="secondary" onClick={clear}>Clear filters</Button>} />
                : <EmptyState icon={Users} title="No staff accounts" />
            ) : (
              <>
                <div role="group" aria-label="Sort staff accounts" className="mb-3 flex flex-wrap items-center gap-2 xl:hidden">
                  <span className="type-caption text-fg-muted">Sort by</span>
                  {STAFF_SORTS.map((s) => <SortChip key={s.key} label={s.label} dir={dir(s.key)} onSort={() => toggle(s.key)} />)}
                </div>
                <ul aria-label="Zoiko staff accounts" className="space-y-3 xl:hidden">
                  {sorted.map((r) => (
                    <li key={r.actor_id}>
                      <article aria-label={r.display_name} className="rounded-card border border-line bg-surface-card p-4 shadow-card">
                        <div className="flex items-start justify-between gap-3">
                          <StaffName row={r} you={r.actor_id === me.actor_id} />
                          <span className="flex shrink-0 flex-col items-end gap-1.5">
                            <code className="rounded-chip border border-line bg-fg/5 px-1.5 type-code text-fg-secondary">{r.actor_type}</code>
                            <AccountStatusBadge status={r.status} size="sm" />
                          </span>
                        </div>
                        <div className="mt-3"><StaffRoles row={r} /></div>
                        <div className="mt-3 flex flex-wrap items-end justify-between gap-3">
                          <p className="min-w-0 type-caption text-fg-muted">Authority basis: <span className="text-fg-secondary">{r.authority_basis ?? "—"}</span></p>
                          <span className="flex flex-wrap gap-2">
                            {action(r)}
                            <Button size="sm" variant="secondary" onClick={() => setSelectedId(r.actor_id)}>Details<span className="sr-only"> for {r.display_name}</span></Button>
                          </span>
                        </div>
                      </article>
                    </li>
                  ))}
                </ul>
                <div className="hidden xl:block">
                  <Table caption="Zoiko staff accounts. The Name, Email, Type and Platform role column headings sort the list." minWidth="44rem">
                    <THead>
                      <tr>
                        <Th sort={dir("name")} onSort={() => toggle("name")}>Name</Th>
                        <Th sort={dir("email")} onSort={() => toggle("email")}>Email</Th>
                        <Th sort={dir("type")} onSort={() => toggle("type")}>Type</Th>
                        <Th>Account</Th>
                        <Th sort={dir("role")} onSort={() => toggle("role")}>Platform role</Th>
                        <Th>Authority basis</Th>
                        <Th><span className="sr-only">Actions</span></Th>
                      </tr>
                    </THead>
                    <TBody>
                      {sorted.map((r) => (
                        <Tr key={r.actor_id}>
                          <Td className="align-top"><StaffName row={r} you={r.actor_id === me.actor_id} hideEmail /></Td>
                          <Td className="align-top"><span className="break-words type-code"><Email value={r.email} /></span></Td>
                          <Td className="align-top"><code className="type-code">{r.actor_type}</code></Td>
                          <Td className="align-top"><AccountStatusBadge status={r.status} size="sm" /></Td>
                          <Td className="align-top"><StaffRoles row={r} /></Td>
                          <Td className="align-top text-fg-secondary">{r.authority_basis ?? "—"}</Td>
                          <Td className="align-top text-right">
                            <span className="inline-flex flex-wrap justify-end gap-2">
                              {action(r)}
                              <Button size="sm" variant="secondary" onClick={() => setSelectedId(r.actor_id)}>Details<span className="sr-only"> for {r.display_name}</span></Button>
                            </span>
                          </Td>
                        </Tr>
                      ))}
                    </TBody>
                  </Table>
                </div>
              </>
            )}
        </div>
      </RegistrySection>
      {selected && <StaffDetail row={selected} ownId={me.actor_id} onClose={() => setSelectedId(null)} onChange={change} />}
      {changing && <StaffAccount row={changing} onStatus={onStatus} onDone={setNotice} onClose={() => setChanging(null)} />}
    </div>
  );
}

/** Deactivate or Reactivate, for an account the Super Admin may change (staffAccountChangeable). */
function StaffAccountAction({ row, onChange }: { row: StaffRow; onChange: (r: StaffRow) => void }) {
  const active = accountStatus(row.status) === "ACTIVE";
  return (
    <Button size="sm" variant="secondary" icon={active ? UserX : UserCheck} onClick={() => onChange(row)}
      aria-label={`${active ? "Deactivate" : "Reactivate"} ${row.display_name}'s account`}>
      {active ? "Deactivate" : "Reactivate"}
    </Button>
  );
}

/** Deactivate or reactivate one Zoiko staff account (SA5 BE-02: POST /platform/principals/{id}/deactivate or /reactivate
 *  {reason}; routers/platform.py `_set_staff_status`). Never the Super Admin's own (the row offers no change for it, and
 *  the server refuses it with 403). The answer is the account's new status and how many sessions ended, which the list
 *  takes. A change whose outcome is in doubt is checked by one fresh read of the staff directory (GET /actors, which writes
 *  no audit record), and the list takes the status read. Recorded as a platform record (no organisation). */
function StaffAccount({ row, onStatus, onDone, onClose }: {
  row: StaffRow; onStatus: (actorId: string, status: AccountStatus) => void; onDone: (message: string) => void; onClose: () => void;
}) {
  const target = accountTarget(accountStatus(row.status) ?? "ACTIVE");  // offered only for a known status
  const deactivating = target === "DEACTIVATED";
  const name = row.display_name;
  const state = deactivating ? "deactivated" : "active";
  const recorded = "the platform audit trail";
  return (
    <ChangeAccountStatus<StaffAccountChange>
      name={name} target={target} recordedIn={recorded}
      send={(reason) => api<StaffAccountChange>(accountChangePath(row.actor_id, target), { method: "POST", json: { reason }, confirmSubject: { id: row.actor_id, name } })}
      onSaved={(r) => onStatus(r.principal_id, accountStatus(r.status) ?? target)}
      recheck={async () => {
        const now = staffAccountStatus(await api<unknown>("/actors", { fresh: true }), row.actor_id);
        if (now) onStatus(row.actor_id, now);
        return now === target;
      }}
      messages={{
        saved: (r) => deactivating
          ? `${name}'s account is deactivated. ${r.sessions_revoked === 0 ? "They had no active session." : `${r.sessions_revoked} active session${r.sessions_revoked === 1 ? " was" : "s were"} ended.`} They cannot sign in until it is reactivated. The change and your reason are recorded in ${recorded}.`
          : `${name}'s account is active again, so they can sign in. The change and your reason are recorded in ${recorded}.`,
        already: `${name}'s account was already ${state}: an earlier attempt or another Super Admin had changed it. The list now shows its current status; nothing more was changed.`,
        recovered: `The connection failed before the server answered, but the staff directory read again shows ${name}'s account is ${state}. The change is recorded in ${recorded}.`,
      }}
      onDone={onDone} onClose={onClose} />
  );
}

function StaffName({ row, you, hideEmail = false }: { row: StaffRow; you: boolean; hideEmail?: boolean }) {
  return (
    <div className="min-w-0">
      <p className="break-words type-secondary font-semibold text-fg">
        {row.display_name}
        {you && <span className="ml-2 inline-flex rounded-chip border border-status-info-line bg-status-info-tint px-1.5 align-middle type-caption font-semibold text-status-info">You</span>}
      </p>
      {!hideEmail && <p className="break-words type-code text-fg-muted"><Email value={row.email} /></p>}
    </div>
  );
}

function StaffRoles({ row }: { row: StaffRow }) {
  const roles = row.roles ?? [];
  if (roles.length === 0) return <span className="text-fg-muted">No platform role recorded</span>;
  return (
    <ul className="space-y-1.5">
      {roles.map((r) => (
        <li key={r}>
          <p className="type-secondary font-medium text-fg">{roleLabel(r)} <code className="ml-1 type-code font-normal text-fg-muted">{r}</code></p>
          {roleAbout(r) && <p className="type-caption text-fg-secondary">{roleAbout(r)}</p>}
        </li>
      ))}
    </ul>
  );
}

/** One staff account, from the row already loaded: no further request. Deactivate or Reactivate (SA5 BE-02) is offered
 *  where the Super Admin may change the account; otherwise the drawer says why not. */
function StaffDetail({ row, ownId, onClose, onChange }: { row: StaffRow; ownId: string; onClose: () => void; onChange: (r: StaffRow) => void }) {
  const you = row.actor_id === ownId;
  const known = accountStatus(row.status);
  const why = staffAccountChangeable(row, ownId) ? null
    : you ? "This is your own account. Another Super Admin can deactivate it; you cannot."
    : !known ? "The account's status was not reported, so no change is offered."
    : `Only accounts that sign in (HUMAN or EXTERNAL_AUDITOR) are deactivated or reactivated; this is a ${row.actor_type} account.`;
  return (
    <Drawer open onClose={onClose} title={row.display_name} width="max-w-xl">
      <div className="space-y-5">
        <DescriptionList columns={2} items={[
          ["Email", <span key="e" className="break-words type-code"><Email value={row.email} /></span>],
          ["Principal type", <code key="t" className="type-code">{row.actor_type}</code>],
          ["Account status", <AccountStatusBadge key="s" status={row.status} />],
          ["Account ID", <code key="i" className="break-all type-code">{row.actor_id}</code>],
          ["Authority basis", row.authority_basis ?? "—"],
          ["Workspace", "Zoiko platform operations · not a member of any customer organisation"],
          ["This account", you ? "Yours" : "Another Zoiko staff account"],
        ]} />
        <section aria-labelledby="pu-detail-account" className="space-y-2">
          <h3 id="pu-detail-account" className="type-secondary font-semibold text-fg">Account</h3>
          <p className="type-caption text-fg-secondary">
            {known === "DEACTIVATED"
              ? "Deactivated: this account cannot sign in, and its sessions were ended when it was deactivated."
              : known === "ACTIVE" ? "Active: this account can sign in." : "Status not reported."}
          </p>
          {why ? <p className="type-caption text-fg-muted">{why}</p> : <StaffAccountAction row={row} onChange={onChange} />}
        </section>
        <section aria-labelledby="pu-detail-roles">
          <h3 id="pu-detail-roles" className="mb-2 type-secondary font-semibold text-fg">Platform roles</h3>
          <StaffRoles row={row} />
        </section>
        <Alert tone="info">
          Platform roles are provisioned by the server and are never granted or revoked from this screen. This account&apos;s effective permissions
          are not shown: no endpoint serves another account&apos;s access to the Super Admin.
        </Alert>
      </div>
    </Drawer>
  );
}

/* ----------------------------------------------------------------------------------------- Organisation Admins */
type AdminSort = "name" | "status" | "admins";
const ADMIN_SORTS: { key: AdminSort; label: string; sortValue: (o: RegistryOrg) => string | number }[] = [
  { key: "name", label: "Organisation", sortValue: (o) => o.legal_name.toLocaleLowerCase() },
  { key: "status", label: "Status", sortValue: (o) => o.status },
  { key: "admins", label: "Organisation Admins", sortValue: (o) => o.admins.length },
];

/** Every organisation's Organisation Admins, from the one registry read this tab makes. Organisations the Action Queue
 *  lists as Action required for that reason (ACTIVE, no active Organisation Admin) carry its classification; one listed
 *  because its registration awaits review does not, as its admins are not the gap (its status says Pending review).
 *  Appointing is done on the organisation's own record, which each row links to. The search narrows the rows already
 *  read (organisation name or ID, admin name or email) and makes no request; the summary figures always count the whole
 *  registry. */
function OrganisationAdmins({ registry, stamp }: { registry: Loaded<RegistryOrg[]>; stamp: ReactNode }) {
  const orgs = useMemo(() => registry.data ?? [], [registry.data]);
  const flagged = useMemo(() => queuedByOrganisation(orgs, "no-active-admin"), [orgs]);
  // Appointment requests awaiting a decision (T11), linked below each organisation's Organisation Admins.
  const pendingAppointments = usePendingAppointmentsByOrganisation(orgs);
  const figures = useMemo(() => registryFigures(orgs), [orgs]);  // the same counts as every Super Admin screen (FE-06)
  const [search, setSearch] = useState("");
  const matching = useMemo(() => orgs.filter((o) => matchesAdminSearch(o, search)), [orgs, search]);
  const searching = !!search.trim();
  const { sorted, sort, toggle } = useSortedRows(matching, ADMIN_SORTS);
  const dir = (k: AdminSort) => (sort?.key === k ? sort.dir : null);
  const loading = !registry.data && !registry.error;
  return (
    <div className="space-y-6">
      {stamp}
      <ul aria-label="Organisation Admins summary" className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <li><KpiCard label="Organisations" icon={Building2} loading={loading} value={registry.data ? figures.organisations : "—"} /></li>
        <li><KpiCard label="Organisation Admins" icon={KeyRound} loading={loading} value={registry.data ? figures.admins : "—"} /></li>
        <li><KpiCard label="Active, with no active Organisation Admin" icon={Info} tone={figures.activeWithoutAdmin ? "warning" : "neutral"} loading={loading}
          value={registry.data ? figures.activeWithoutAdmin : "—"} hint={registry.data ? "Listed in the Action Queue as Action required" : undefined} /></li>
      </ul>
      <RegistrySection title="Organisation Admins by organisation"
        description="From the organisation registry, read once for every Super Admin screen and again when you select Refresh; each registry read is recorded in the platform audit trail. To appoint, remove, deactivate or reactivate an Organisation Admin, open the organisation."
        aside={registry.data && (
          <p className="type-caption text-fg-muted" aria-live="polite">
            {searching ? `${count(matching.length, "organisation")} match, of ${orgs.length}` : count(orgs.length, "organisation")}
          </p>
        )}>
        {!registry.data && registry.error ? <ErrorState error={registry.error} title="The organisation registry could not be loaded" onRetry={() => registry.reload()} />
          : loading ? <ListLoading label="Loading the organisation registry" />
          : orgs.length === 0 ? <EmptyState icon={Building2} title="No organisations yet" description="Organisations are created in Tenants & Entities."
              action={<Link href="/organisations" className={buttonClasses({ variant: "secondary", size: "sm" })}>Open Tenants &amp; Entities</Link>} />
          : (
            <>
              <div role="search" aria-label="Search Organisation Admins" className="mb-4 md:max-w-md">
                <SearchInput aria-label="Organisation, admin name or email" placeholder="Search organisation, admin name or email" maxLength={200}
                  value={search} onChange={(e) => setSearch(e.target.value)} onClear={() => setSearch("")} />
              </div>
              {matching.length === 0 ? (
                <EmptyState icon={Building2} title="No organisations match" description="No organisation name or ID, and no Organisation Admin's name or email, contains this text."
                  action={<Button size="sm" variant="secondary" onClick={() => setSearch("")}>Clear search</Button>} />
              ) : <>
              <div role="group" aria-label="Sort organisations" className="mb-3 flex flex-wrap items-center gap-2 xl:hidden">
                <span className="type-caption text-fg-muted">Sort by</span>
                {ADMIN_SORTS.map((s) => <SortChip key={s.key} label={s.label} dir={dir(s.key)} onSort={() => toggle(s.key)} />)}
              </div>
              <ul aria-label="Organisation Admins by organisation" className="space-y-3 xl:hidden">
                {sorted.map((o) => (
                  <li key={o.tenant_id}>
                    <article aria-label={o.legal_name} className="rounded-card border border-line bg-surface-card p-4 shadow-card">
                      <div className="flex items-start justify-between gap-3">
                        <OrgName org={o} />
                        <span className="shrink-0"><OrganisationStatus status={o.status} /></span>
                      </div>
                      <div className="mt-3"><AdminList org={o} flag={flagged.has(o.tenant_id)} pending={pendingAppointments.get(o.tenant_id)} /></div>
                      <div className="mt-3"><OpenOrganisation org={o} /></div>
                    </article>
                  </li>
                ))}
              </ul>
              <div className="hidden xl:block">
                <Table caption="Organisation Admins by organisation. The Organisation, Status and Organisation Admins column headings sort the list." minWidth="40rem">
                  <THead>
                    <tr>
                      <Th sort={dir("name")} onSort={() => toggle("name")}>Organisation</Th>
                      <Th sort={dir("status")} onSort={() => toggle("status")}>Status</Th>
                      <Th sort={dir("admins")} onSort={() => toggle("admins")}>Organisation Admins</Th>
                      <Th><span className="sr-only">Open</span></Th>
                    </tr>
                  </THead>
                  <TBody>
                    {sorted.map((o) => (
                      <Tr key={o.tenant_id}>
                        <Td className="align-top"><OrgName org={o} /></Td>
                        <Td className="align-top"><OrganisationStatus status={o.status} /></Td>
                        <Td className="align-top"><AdminList org={o} flag={flagged.has(o.tenant_id)} pending={pendingAppointments.get(o.tenant_id)} /></Td>
                        <Td className="align-top text-right"><OpenOrganisation org={o} /></Td>
                      </Tr>
                    ))}
                  </TBody>
                </Table>
              </div>
              </>}
            </>
          )}
      </RegistrySection>
    </div>
  );
}

function OrgName({ org }: { org: RegistryOrg }) {
  return (
    <div className="min-w-0">
      <Link href={`/organisations/${org.tenant_id}`} className="break-words rounded font-semibold text-accent-fg underline-offset-4 hover:underline">{org.legal_name}</Link>
      <p className="break-all type-code text-fg-muted">{org.tenant_id}</p>
    </div>
  );
}

function AdminList({ org, flag, pending }: { org: RegistryOrg; flag: boolean; pending?: { toDecide: number; yours: number } }) {
  if (org.admins.length === 0) {
    return (
      <div>
        <div className="flex flex-wrap items-center gap-1.5">
          {flag && <ClassificationBadge classification="ACTION_REQUIRED" />}
          <span className={flag ? "type-caption font-medium text-fg-secondary" : "text-fg-muted"}>None appointed</span>
        </div>
        <PendingAppointmentsNote org={org} pending={pending} />
      </div>
    );
  }
  return (
    <div>
      {/* Admins listed, none of them active (every one deactivated): flagged as the Action Queue flags it. */}
      {flag && <div className="mb-1"><ClassificationBadge classification="ACTION_REQUIRED" /></div>}
      <p className="type-caption font-semibold tabular-nums text-fg-secondary">{count(org.admins.length, "appointed", "appointed")}{flag && ", none active"}</p>
      <ul className="mt-1 space-y-1.5">
        {org.admins.map((a) => (
          <li key={a.actor_id} className="min-w-0">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <p className="min-w-0 break-words type-secondary text-fg">{a.display_name}</p>
              <AccountStatusBadge status={a.status} size="sm" />
            </div>
            <p className="break-words type-code text-fg-muted"><Email value={a.email} /></p>
          </li>
        ))}
      </ul>
      <PendingAppointmentsNote org={org} pending={pending} />
    </div>
  );
}

function OpenOrganisation({ org }: { org: RegistryOrg }) {
  return (
    <Link href={`/organisations/${org.tenant_id}`} className={`${buttonClasses({ variant: "secondary", size: "sm" })} whitespace-nowrap`}>
      Open organisation<span className="sr-only">: {org.legal_name}</span><ArrowRight size={14} aria-hidden />
    </Link>
  );
}

/* ------------------------------------------------------------------------------------------------------ Roles */
function RolesTab() {
  const groups: { plane: "platform" | "organisation"; title: string; description: string }[] = [
    { plane: "platform", title: "Platform roles", description: "Held by Zoiko staff accounts, which belong to no customer organisation." },
    { plane: "organisation", title: "Organisation roles", description: "Held by a customer organisation's own people, agents and services, within that organisation only." },
  ];
  const unclassified = ROLE_CODES.filter((r) => !ROLE_GRANT[r]);
  return (
    <div className="space-y-6">
      <Alert tone="info" title="Read-only role catalogue">
        The Super Admin cannot assign or revoke roles here; its only role-granting action is appointing an Organisation Admin from an
        organisation&apos;s record in Tenants &amp; Entities. Detailed permission mapping for each role is not currently exposed to the Super Admin,
        so it is not shown.
      </Alert>
      {groups.map((g) => {
        const roles = ROLE_CODES.filter((r) => ROLE_GRANT[r]?.plane === g.plane);
        return (
          <RegistrySection key={g.plane} title={g.title} description={g.description} aside={<p className="type-caption text-fg-muted">{count(roles.length, "role")}</p>}>
            <ul aria-label={g.title} className="grid gap-3 lg:grid-cols-2">
              {roles.map((r) => <li key={r} className="min-w-0"><RoleCard code={r} /></li>)}
            </ul>
          </RegistrySection>
        );
      })}
      {unclassified.length > 0 && (
        <RegistrySection title="Other roles" description="Roles in the catalogue whose granting path is not described here.">
          <ul className="grid gap-3 lg:grid-cols-2">{unclassified.map((r) => <li key={r}><RoleCard code={r} /></li>)}</ul>
        </RegistrySection>
      )}
    </div>
  );
}

function RoleCard({ code }: { code: string }) {
  const g = ROLE_GRANT[code];
  return (
    <article aria-label={roleLabel(code)} className="flex h-full flex-col gap-2 rounded-card border border-line bg-surface-card p-4">
      {/* From sm up the plane badge stays beside the title (a long title wraps in its own column); phones keep wrapping. */}
      <div className="flex flex-wrap items-start justify-between gap-2 sm:flex-nowrap">
        <div className="min-w-0">
          <h3 className="break-words type-secondary font-semibold text-fg">{roleLabel(code)}</h3>
          <code className="break-all type-code text-fg-muted">{code}</code>
        </div>
        {g && <span className="shrink-0"><PlaneBadge plane={g.plane === "platform" ? "platform" : "workspace"} size="sm" /></span>}
      </div>
      {roleAbout(code) && <p className="type-caption text-fg-secondary">{roleAbout(code)}</p>}
      {g && (
        <div className="mt-auto space-y-1.5 border-t border-line pt-2">
          <span className={`inline-flex rounded-chip border px-2 py-0.5 type-caption font-semibold ${GRANT[g.grant].tone}`}>{GRANT[g.grant].label}</span>
          <p className="type-caption text-fg-muted"><span className="font-semibold text-fg-secondary">Assigned by: </span>{g.assignedBy}</p>
        </div>
      )}
    </article>
  );
}

/* --------------------------------------------------------------------------------------------------- shared bits */
/** An email address that wraps after its @ rather than mid-word (a very long local part can still break). */
function Email({ value }: { value: string | null | undefined }) {
  if (!value) return <>No email recorded</>;
  const at = value.lastIndexOf("@");
  return at > 0 ? <>{value.slice(0, at + 1)}<wbr />{value.slice(at + 1)}</> : <>{value}</>;
}

function ListLoading({ label, rows = 3 }: { label: string; rows?: number }) {
  return (
    <div role="status" aria-label={label} className="space-y-3">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="rounded-card border border-line bg-surface-card p-4">
          <Skeleton className="h-4 w-52" />
          <Skeleton className="mt-2 h-3.5 w-3/4" />
        </div>
      ))}
    </div>
  );
}
