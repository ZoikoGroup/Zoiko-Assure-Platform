"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { ChangeEvent, FormEvent, ReactNode } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown, Building2, CircleCheck, CirclePause, CircleX, Hourglass, Landmark, Plus, Search } from "lucide-react";
import { useActor } from "@/lib/actor";
import { ApiError, api, errText } from "@/lib/api";
import { appointmentFacts, acknowledgementLabel, isAcknowledged, normaliseEmail, plausibleEmail } from "@/lib/appointmentSafeguard";
import { fmtDate } from "@/lib/format";
import {
  NO_REGISTRY_FILTERS, ORG_STATUSES, appointmentsByOrganisation, emailUnavailableText, filterRegistry, isEmailUnavailable, organisationAppointmentsHref,
  readRegistryFilters, registryAppointments, registryQuery, withRegistryFilters, type OrgStatus, type PendingAppointment, type RegistryFilters,
} from "@/lib/platformAdmin";
import { registryFigures } from "@/lib/registryFigures";
import { isReplay, isRetryInProgress, retryKeys, retryRefusalText } from "@/lib/registryRetry";
import {
  Alert, Button, Checkbox, DescriptionList, EmptyState, ErrorState, Field, KpiCard, Modal, PLANES, PlaneBadge, SearchInput, Select, Skeleton, TBody,
  THead, Table, Td, TextInput, Th, Tr, buttonClasses,
} from "./ds";
import { STATUS_ICON, STATUS_TONE, type StatusKey } from "./ds/Status";
import { CLASSIFICATION, ClassificationBadge, count, organisationItems, useRegistryAppointmentClock, type QueueItem, type Reason } from "./platformQueue";
import { RegistryReadStamp, useRegistrySnapshot } from "./RegistrySnapshot";
import { useAction, usePageTitle, useSortedRows } from "./ui";

/* Super Admin: the customer-organisation registry (platform principal, ZA-TEN-001 WF-TEN-01 / ZA-IAM-001). The backend
   returns organisation-registry metadata only; customer evidence, facts and assurance are not reachable from this role
   (INV-14, IAM-REQ-024). The directory is Tenants & Entities (/organisations); one organisation's record is
   app/organisations/[id]/page.tsx, which uses the shared pieces exported here.

   Reads (SA4 · FE-04): the shared registry snapshot (components/RegistrySnapshot.tsx; GET /platform/organisations, read
   once for every Super Admin screen and again on Refresh). The headline counts are the whole registry; the filters
   (status, name search) are applied in the browser exactly as the API applies them, so a filtered view makes no second
   read. The status filter applies at once; the name search applies when submitted. Sorting is done in the browser on the
   rows already read, so it never makes a request. The
   applied filters live in the page's own address (?q=&status=, lib/platformAdmin.ts), so going back from an
   organisation's record returns to the same view and a filtered view can be bookmarked or shared; the page that renders
   the directory therefore needs a Suspense boundary (app/organisations/page.tsx). */

/* ------------------------------------------------------------------------------------------- the registry's shapes */
/** One legal entity, as GET /platform/organisations returns it (routers/platform.py `_view`). */
export type RegistryEntity = {
  entity_id: string; legal_name: string; country: string; registration_ref: string | null; home_cell_id: string; status: string;
  region: string | null;
};
/** A current Organisation Admin (role TENANT_OWNER). `status`: the account's (SA5 BE-02: ACTIVE or DEACTIVATED). */
export type RegistryAdmin = { actor_id: string; display_name: string; email: string | null; status?: string };
export type RegistryOrg = {
  tenant_id: string; legal_name: string; status: string; contracting_region: string; isolation_tier: string; created_at: string;
  entities: RegistryEntity[]; cells: string[]; admins: RegistryAdmin[];
  /** As its registrant gave it (self-registration, migration 0019); every value null for one the Super Admin created. */
  profile?: OrganisationProfile;
  /** SA-04: its appointment requests still awaiting a decision ([] when none). Absent from a server before SA-04, which
   *  leaves them not monitored, never none; read only through lib/platformAdmin.ts registryAppointments (T11). */
  pending_appointments?: PendingAppointment[];
};
export type OrganisationProfile = {
  website: string | null; industry: string | null; size_band: string | null; business_phone: string | null; business_address: string | null;
};
/** One platform change to an organisation, from its audit trail (routers/platform.py `_detail`). */
export type AdminEvent = {
  action: string; actor_id: string | null; prior_state: string | null; new_state: string | null; reason: string | null;
  recorded_at: string; record_seq: number;
};
/** An Organisation Admin appointment request to an organisation that already has an active one: requested by one Super
 *  Admin, decided by another (security review D1; routers/platform.py `_appointment_view`). EXPIRED: still pending when
 *  its approval window closed. */
export type AdminAppointment = {
  appointment_id: string; email: string; display_name: string; status: "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
  requested_by: string; requested_at: string; expires_at: string; decided_by: string | null; decided_at: string | null;
  decision_reason: string | null; actor_id: string | null;
};
/** What a create or appointment says about the appointee's enrolment link (security review D1): it was emailed to them,
 *  and when it expires. The link itself and any password are never in an answer. */
export type AdminEnrolment = { email: string; status: "LINK_SENT"; expires_at: string };
/** One organisation's record (GET /platform/organisations/{id}, and every change's response). */
export type RegistryRecord = RegistryOrg & { admin_events: AdminEvent[]; admin_appointments?: AdminAppointment[] };
/** What a create or an appointment answers: the record, and what happened to the appointee (an enrolment link sent at
 *  once, or an appointment request awaiting another Super Admin). */
export type AppointmentResult = RegistryRecord & { admin_enrolment?: AdminEnrolment; appointment?: AdminAppointment };

/* ------------------------------------------------------------------------------------------------- shared pieces */
const PANEL = "rounded-panel border border-line bg-surface-card p-5 shadow-panel sm:p-6";  // as on the Action Queue

/** The organisation statuses the API uses (lib/platformAdmin.ts ORG_STATUSES), in words. Any other code is shown as
 *  recorded. */
const ORG_STATUS: Record<string, { label: string; tone: StatusKey }> = {
  PENDING_REVIEW: { label: "Pending review", tone: "warning" },
  ACTIVE: { label: "Active", tone: "verified" },
  SUSPENDED: { label: "Suspended", tone: "critical" },
  REJECTED: { label: "Rejected", tone: "critical" },
};
const STATUSES = [{ value: "", label: "Any status" }, ...ORG_STATUSES.map((s) => ({ value: s, label: ORG_STATUS[s].label }))];

/** An organisation's status as a labelled chip (icon and text, never colour alone); the recorded code is its title. */
export function OrganisationStatus({ status }: { status: string }) {
  const s = ORG_STATUS[status] ?? { label: status, tone: "unknown" as const };
  const Icon = STATUS_ICON[s.tone];
  return (
    <span title={`Status: ${status}`}
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-chip border px-2 py-0.5 type-caption font-semibold ${STATUS_TONE[s.tone]}`}>
      <Icon size={12} strokeWidth={2.5} aria-hidden className="shrink-0" /><span className="sr-only">Status: </span>{s.label}
    </span>
  );
}

/** The organisations the Action Queue lists for one rule, by organisation id: the queue's own items
 *  (organisationItems in components/platformQueue.tsx, by lib/registryFigures.ts organisationCondition), read here rather
 *  than restated, so the registry and the queue cannot disagree. Each rule is asked for on its own: "no-active-admin" (an
 *  ACTIVE organisation with no active Organisation Admin) marks the Organisation Admins shown, and is never given to a
 *  registration awaiting review ("pending-review"), whose admin may well be active. */
export function queuedByOrganisation(orgs: RegistryOrg[], reason: Reason): Map<string, QueueItem> {
  const out = new Map<string, QueueItem>();
  for (const item of organisationItems(orgs)) if (item.reason === reason && item.organisation) out.set(item.organisation.id, item);
  return out;
}

/** How many appointment requests each organisation in `orgs` has awaiting a decision, by organisation ID (T11): those the
 *  signed-in Super Admin can decide and those they made, read from the registry rows (lib/platformAdmin.ts
 *  registryAppointments) as the Action Queue reads them, on a clock that moves on as each request's window closes (no
 *  request is made). `orgs` must keep its identity between reads (the shared snapshot's rows). */
export function usePendingAppointmentsByOrganisation(orgs: readonly RegistryOrg[]): Map<string, { toDecide: number; yours: number }> {
  const { actorId } = useActor();
  const now = useRegistryAppointmentClock(orgs);
  return useMemo(() => appointmentsByOrganisation(registryAppointments(orgs, actorId, now)), [orgs, actorId, now]);
}

/** An organisation's appointment requests awaiting a decision (T11), beside its Organisation Admins: how many await your
 *  decision and how many you made, linking to its record's Appointment requests, where each is decided. Nothing is shown
 *  for an organisation with none, nor for one whose registry row does not carry them (a server from before SA-04), which
 *  is never said as none. */
export function PendingAppointmentsNote({ org, pending }: { org: Pick<RegistryOrg, "tenant_id" | "legal_name">; pending?: { toDecide: number; yours: number } }) {
  if (!pending || pending.toDecide + pending.yours === 0) return null;
  const text = [pending.toDecide > 0 && `${count(pending.toDecide, "appointment request")} awaiting your decision`,
    pending.yours > 0 && `${count(pending.yours, "appointment request")} you made, awaiting another Super Admin`].filter(Boolean).join(" · ");
  return (
    <Link href={organisationAppointmentsHref(org.tenant_id)}
      className="mt-1.5 inline-flex items-start gap-1 rounded-chip type-caption font-semibold text-accent-fg hover:underline">
      <Hourglass size={12} aria-hidden className="mt-0.5 shrink-0" />
      <span>{text}<span className="sr-only"> at {org.legal_name}</span></span>
    </Link>
  );
}

/** What this role can and cannot reach, as the Action Queue shows it (stacked on phones so the text keeps its width). */
export function RegistryScope({ children }: { children: ReactNode }) {
  return (
    <div className={`flex flex-col gap-2 rounded-card border border-l-4 border-line bg-surface-card px-4 py-3 md:flex-row md:items-start md:gap-4 ${PLANES.platform.edge}`}>
      <span className="shrink-0"><PlaneBadge plane="platform" withWho /></span>
      <p className="min-w-0 flex-1 type-caption text-fg-secondary">{children}</p>
    </div>
  );
}

/** A titled panel in the Platform Command Center and Action Queue style. */
export function RegistrySection({ title, description, aside, children, className = "" }:
  { title: string; description?: ReactNode; aside?: ReactNode; children: ReactNode; className?: string }) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className={`${PANEL} ${className}`}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 id={headingId} className="text-[18px] font-semibold leading-7 text-fg">{title}</h2>
        {aside}
      </div>
      {description && <p className="mt-1 max-w-3xl type-caption text-fg-muted">{description}</p>}
      <div className="mt-4">{children}</div>
    </section>
  );
}

/** A page heading in the Platform Command Center and Action Queue style. A badge (for example a status chip) sits
 *  beside the heading, outside it, so it is not read as part of the page's name. */
export function RegistryHeading({ kicker, title, badge, children, actions }:
  { kicker: string; title: ReactNode; badge?: ReactNode; children?: ReactNode; actions?: ReactNode }) {
  const H1 = "break-words text-[26px] font-semibold leading-tight text-fg sm:text-[28px]";  // the Organization Workspace's page title
  return (
    <div className="flex flex-col gap-4 xl:flex-row xl:items-end xl:justify-between">
      <div className="min-w-0">
        <p className="type-label text-fg-muted">{kicker}</p>
        {badge ? (
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-2">
            <h1 className={`min-w-0 ${H1}`}>{title}</h1>{badge}
          </div>
        ) : <h1 className={`mt-1 ${H1}`}>{title}</h1>}
        {children && <div className="mt-1 max-w-3xl text-[14px] text-fg-secondary">{children}</div>}
      </div>
      {actions && <div className="flex shrink-0 flex-wrap gap-2">{actions}</div>}
    </div>
  );
}

/* --------------------------------------------------------------------------------------------------- the directory */
type SortKey = "name" | "status" | "admins" | "created";
const SORTS: { key: SortKey; label: string; sortValue: (o: RegistryOrg) => string | number }[] = [
  { key: "name", label: "Organisation", sortValue: (o) => o.legal_name.toLocaleLowerCase() },
  { key: "status", label: "Status", sortValue: (o) => o.status },
  { key: "admins", label: "Organisation Admins", sortValue: (o) => o.admins.length },
  { key: "created", label: "Created", sortValue: (o) => o.created_at },
];

/** The organisation registry. `title` names the page it is shown on (Tenants & Entities, /organisations). */
export function SuperAdminDashboard({ title = "Super Admin Dashboard" }: { title?: string } = {}) {
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle(title); return () => setTitle(""); }, [title, setTitle]);
  // SA4 · FE-04: the shared registry snapshot (components/RegistrySnapshot.tsx), read only if no Super Admin screen has
  // read it yet. The headline counts are the whole registry (lib/registryFigures.ts, as on every screen); the list
  // applies the filters in the browser exactly as the API would (filterRegistry), so a filtered view reads nothing more.
  // The search text is applied only when submitted.
  const snapshot = useRegistrySnapshot();
  const { ensure } = snapshot;
  useEffect(() => { void ensure(); }, [ensure]);
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const { q, status } = readRegistryFilters(params);
  const [text, setText] = useState(q);
  // Back, Forward or a link can change the applied search: the box follows the address (typing alone never does).
  useEffect(() => { setText(q); }, [q]);
  const setFilters = (f: RegistryFilters) => {
    const s = withRegistryFilters(window.location.search, f);
    router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
  };
  const setQ = (v: string) => setFilters({ q: v, status });
  const setStatus = (v: string) => setFilters({ q, status: v as OrgStatus | "" });
  const query = registryQuery({ q, status });
  const [open, setOpen] = useState(false);
  // A failed read is shown as it always was (the list's error state with Try again), never as the earlier rows.
  const rows = snapshot.error ? null : snapshot.data;
  const list = useMemo(() => rows ?? [], [rows]);
  const shown = useMemo(() => (query ? filterRegistry(list, { q, status }) : list), [query, list, q, status]);
  const figures = useMemo(() => registryFigures(list), [list]);
  // Marked beside its Organisation Admins: an active organisation without an active one. A registration awaiting review
  // is said by its status (Pending review), never as a missing Organisation Admin.
  const flagged = useMemo(() => queuedByOrganisation(shown, "no-active-admin"), [shown]);
  const awaitingReview = useMemo(() => shown.filter((o) => o.status === "PENDING_REVIEW").length, [shown]);
  // Appointment requests awaiting a decision (T11), linked beside each organisation's Organisation Admins.
  const pendingAppointments = usePendingAppointmentsByOrganisation(list);
  const appointmentsShown = useMemo(() => shown.some((o) => pendingAppointments.has(o.tenant_id)), [shown, pendingAppointments]);
  const { sorted, sort, toggle } = useSortedRows(shown, SORTS);
  const dir = (key: SortKey) => (sort?.key === key ? sort.dir : null);
  const clear = () => { setText(""); setFilters(NO_REGISTRY_FILTERS); };

  // Nothing read yet (or the first read in flight): the loading state, as before.
  const loading = !rows && !snapshot.error;
  const firstLoad = loading;
  const failure = !rows && snapshot.error ? { error: snapshot.error, retry: () => void snapshot.refresh() } : null;

  return (
    <div className="space-y-6">
      <RegistryHeading kicker="Zoiko platform administration" title={title}
        actions={<div className="flex flex-wrap items-center gap-x-4 gap-y-2 xl:justify-end">
          <RegistryReadStamp snapshot={snapshot} />
          <Button variant="primary" icon={Plus} onClick={() => setOpen(true)}>Create organisation</Button>
        </div>}>
        <p>The customer organisations hosted on this cell: their status, legal entities, placement and Organisation Admins. You are not a member of any of them.</p>
      </RegistryHeading>

      <RegistryScope>
        <span className="font-semibold text-fg">You manage the organisation registry only.</span> Customer evidence, facts and assurance records are not
        accessible from this role, and every change you make is recorded in that organisation&apos;s audit trail.
      </RegistryScope>

      {/* Each organisation is counted under its own status only (lib/registryFigures.ts byStatus): the same counts as the
          Command Center. A status the API does not define is in none of them. */}
      <ul aria-label="Registry summary" className="grid grid-cols-2 gap-4 lg:grid-cols-3 2xl:grid-cols-6">
        <li><KpiCard label="Organisations" icon={Building2} loading={firstLoad} value={rows ? figures.organisations : "—"}
          hint={rows && figures.byStatus.other ? `${figures.byStatus.other} with another status` : undefined} /></li>
        <li><KpiCard label="Active" icon={CircleCheck} tone="verified" loading={firstLoad} value={rows ? figures.byStatus.active : "—"} /></li>
        <li><KpiCard label="Pending review" icon={Hourglass} tone={rows && figures.byStatus.pendingReview ? "warning" : "neutral"} loading={firstLoad}
          value={rows ? figures.byStatus.pendingReview : "—"} hint={rows && figures.byStatus.pendingReview ? "Listed in the Action Queue as Action required" : undefined} /></li>
        {/* Organisations whose status is SUSPENDED (not every organisation that is not active): the same count as the Command Center. */}
        <li><KpiCard label="Suspended" icon={CirclePause} tone={rows && figures.byStatus.suspended ? "critical" : "neutral"} loading={firstLoad}
          value={rows ? figures.byStatus.suspended : "—"} /></li>
        <li><KpiCard label="Rejected" icon={CircleX} loading={firstLoad} value={rows ? figures.byStatus.rejected : "—"}
          hint={rows && figures.byStatus.rejected ? "Final: cannot be reactivated" : undefined} /></li>
        <li><KpiCard label="Legal entities" icon={Landmark} loading={firstLoad} value={rows ? figures.legalEntities : "—"} /></li>
      </ul>

      <RegistrySection title="Customer organisations"
        description={<>
          Open an organisation to edit its name, suspend or reactivate it, or appoint an Organisation Admin.
          {flagged.size > 0 && <> <span className="font-semibold text-fg">{CLASSIFICATION.ACTION_REQUIRED.label}</span> marks an active organisation
            without an active Organisation Admin, which the Action Queue lists: only the Super Admin can appoint one.</>}
          {awaitingReview > 0 && <> <span className="font-semibold text-fg">Pending review</span> is a self-registration awaiting your Approve or
            Reject on its record, which the Action Queue also lists as {CLASSIFICATION.ACTION_REQUIRED.label}.</>}
          {appointmentsShown && <> An Organisation Admin appointment request awaiting a decision is linked beside the organisation&apos;s Organisation
            Admins: each is approved or rejected on its record, by a Super Admin other than the one who asked.</>}
        </>}
        aside={!loading && !failure && list.length > 0 && (
          <p className="type-caption text-fg-muted" aria-live="polite">
            {query ? `${count(shown.length, "organisation")} match, of ${list.length}` : count(list.length, "organisation")}
          </p>
        )}>
        {list.length > 0 && (
          <form role="search" aria-label="Filter organisations" className="flex flex-col gap-3 md:flex-row md:items-center"
            onSubmit={(e) => { e.preventDefault(); setQ(text.trim()); }}>
            <div className="min-w-0 md:flex-1">
              <SearchInput aria-label="Organisation name" placeholder="Search organisation name" maxLength={100} value={text}
                onChange={(e) => setText(e.target.value)} />
            </div>
            <div className="md:w-48"><Select aria-label="Status" value={status} onChange={(e) => setStatus(e.target.value)} options={STATUSES} /></div>
            <div className="flex gap-2">
              <Button type="submit" variant="secondary" icon={Search}>Search</Button>
              {query && <Button variant="ghost" onClick={clear}>Clear</Button>}
            </div>
          </form>
        )}

        <div className={list.length > 0 ? "mt-4" : ""}>
          {loading ? <DirectoryLoading /> : failure ? (
            <ErrorState error={failure.error} title="The organisation registry could not be loaded" onRetry={() => failure.retry()} />
          ) : list.length === 0 ? (
            <EmptyState icon={Building2} title="No organisations yet" description="Create the first customer organisation to get started." />
          ) : shown.length === 0 ? (
            <EmptyState icon={Building2} title="No organisations match" description="Change the name search or the status filter."
              action={<Button size="sm" variant="secondary" onClick={clear}>Clear filters</Button>} />
          ) : (
            <>
              {/* Below 1280px the table's six columns do not fit beside the sidebar without scrolling sideways, so the list
                  is stacked cards there, sorted by the same state as the table's column buttons. */}
              <div role="group" aria-label="Sort organisations" className="mb-3 flex flex-wrap items-center gap-2 xl:hidden">
                <span className="type-caption text-fg-muted">Sort by</span>
                {SORTS.map((s) => <SortChip key={s.key} label={s.label} dir={dir(s.key)} onSort={() => toggle(s.key)} />)}
              </div>
              <ul aria-label="Customer organisations" className="space-y-3 xl:hidden">
                {sorted.map((o) => <li key={o.tenant_id}><OrganisationCard org={o} flag={flagged.get(o.tenant_id)} pending={pendingAppointments.get(o.tenant_id)} /></li>)}
              </ul>
              <div className="hidden xl:block">
                <Table caption="Customer organisations. The Organisation, Status, Organisation Admins and Created column headings sort the list." minWidth="36rem">
                  <THead>
                    <tr>
                      <Th sort={dir("name")} onSort={() => toggle("name")}>Organisation</Th>
                      <Th sort={dir("status")} onSort={() => toggle("status")}>Status</Th>
                      <Th>Legal entities</Th>
                      <Th>Cell · tier</Th>
                      <Th sort={dir("admins")} onSort={() => toggle("admins")}>Organisation Admins</Th>
                      <Th sort={dir("created")} onSort={() => toggle("created")}>Created</Th>
                    </tr>
                  </THead>
                  <TBody>
                    {sorted.map((o) => (
                      <Tr key={o.tenant_id}>
                        <Td className="align-top"><OrganisationLink org={o} /></Td>
                        <Td className="align-top"><OrganisationStatus status={o.status} /></Td>
                        <Td className="align-top"><Entities org={o} /></Td>
                        <Td className="align-top"><Placement org={o} /></Td>
                        <Td className="align-top"><AdminSummary org={o} flag={flagged.get(o.tenant_id)} pending={pendingAppointments.get(o.tenant_id)} /></Td>
                        <Td className="align-top whitespace-nowrap">{fmtDate(o.created_at)}</Td>
                      </Tr>
                    ))}
                  </TBody>
                </Table>
              </div>
            </>
          )}
        </div>
      </RegistrySection>

      {open && <CreateOrganisation onClose={() => setOpen(false)} onCreated={snapshot.apply} onUncertain={() => void snapshot.refresh()}
        onStale={snapshot.invalidate} />}
    </div>
  );
}

function OrganisationLink({ org }: { org: RegistryOrg }) {
  return (
    <>
      <Link href={`/organisations/${org.tenant_id}`} className="break-words rounded font-semibold text-accent-fg underline-offset-4 hover:underline">{org.legal_name}</Link>
      <div className="break-all type-code text-fg-muted">{org.tenant_id}</div>
    </>
  );
}

/** Cell and isolation tier, each kept whole (a cell id such as eu-west-cell-a must not break at its hyphens). */
function Placement({ org }: { org: RegistryOrg }) {
  return (
    <div className="type-code">
      {(org.cells.length ? org.cells : ["—"]).map((c) => <div key={c} className="whitespace-nowrap">{c}</div>)}
      <div className="whitespace-nowrap text-fg-muted">{org.isolation_tier}</div>
    </div>
  );
}

function Entities({ org }: { org: RegistryOrg }) {
  if (org.entities.length === 0) return <span className="text-fg-muted">—</span>;
  return <ul className="space-y-0.5">{org.entities.map((e) => <li key={e.entity_id} className="break-words">{e.legal_name} <span className="type-code text-fg-muted">{e.country}</span></li>)}</ul>;
}

/** The Organisation Admins in the directory: how many and their names. Their email addresses are shown on the
 *  organisation's own record only. An organisation the Action Queue lists for this carries its classification, also when
 *  it lists admins of which none is active (every one deactivated). Appointment requests awaiting a decision (T11) are
 *  linked below them. */
function AdminSummary({ org, flag, pending }: { org: RegistryOrg; flag?: QueueItem; pending?: { toDecide: number; yours: number } }) {
  if (org.admins.length === 0) {
    return (
      <div>
        <div className="flex flex-wrap items-center gap-1.5">
          {flag && <ClassificationBadge classification={flag.classification} />}
          <span className={flag ? "type-caption font-medium text-fg-secondary" : "text-fg-muted"}>None appointed</span>
        </div>
        <PendingAppointmentsNote org={org} pending={pending} />
      </div>
    );
  }
  return (
    <div>
      {flag && <div className="mb-1"><ClassificationBadge classification={flag.classification} /></div>}
      <p className="type-caption font-semibold tabular-nums text-fg-secondary">{count(org.admins.length, "appointed", "appointed")}{flag && ", none active"}</p>
      <ul className="mt-0.5 space-y-0.5">{org.admins.map((a) => <li key={a.actor_id} className="break-words">{a.display_name}</li>)}</ul>
      <PendingAppointmentsNote org={org} pending={pending} />
    </div>
  );
}

/** One organisation below 1280px: the table's columns as a stacked card. */
function OrganisationCard({ org, flag, pending }: { org: RegistryOrg; flag?: QueueItem; pending?: { toDecide: number; yours: number } }) {
  return (
    <article aria-label={org.legal_name} className="rounded-card border border-line bg-surface-card p-4 shadow-card">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0"><OrganisationLink org={org} /></div>
        <span className="shrink-0"><OrganisationStatus status={org.status} /></span>
      </div>
      <DescriptionList columns={2} className="mt-3" items={[
        ["Organisation Admins", <AdminSummary key="a" org={org} flag={flag} pending={pending} />],
        ["Legal entities", <Entities key="e" org={org} />],
        ["Cell · tier", <Placement key="c" org={org} />],
        ["Created", fmtDate(org.created_at)],
      ]} />
    </article>
  );
}

/** A sort button for the stacked list, driving the same sort as the table's column buttons. */
export function SortChip({ label, dir, onSort }: { label: string; dir: "asc" | "desc" | null; onSort: () => void }) {
  const Icon = dir === "asc" ? ArrowUp : dir === "desc" ? ArrowDown : ArrowUpDown;
  return (
    <button type="button" onClick={onSort} aria-pressed={!!dir}
      className={`inline-flex min-h-8 items-center gap-1 rounded-chip border px-2.5 type-caption font-semibold transition-colors ${dir
        ? "border-accent/50 bg-accent/10 text-accent-fg" : "border-line bg-surface-control text-fg-secondary hover:text-fg"}`}>
      {label}<Icon size={12} aria-hidden className={dir ? "" : "opacity-50"} />
      {dir && <span className="sr-only">, sorted {dir === "asc" ? "ascending" : "descending"}</span>}
    </button>
  );
}

function DirectoryLoading() {
  return (
    <div role="status" aria-label="Loading the organisation registry" className="space-y-3">
      {[0, 1, 2, 3].map((i) => (
        <div key={i} className="rounded-card border border-line bg-surface-card p-4">
          <Skeleton className="h-4 w-56" />
          <Skeleton className="mt-2 h-3.5 w-3/4" />
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------------------- outcomes in doubt: safeguards */
/** Whether a failed request that creates an account may still have been carried out: no answer arrived (the
 *  connection failed) or the server failed (HTTP 5xx), possibly after it had saved. A refusal (4xx) means nothing was
 *  created, and so does the server's EMAIL_UNAVAILABLE (a 503 given before anything is written, lib/platformAdmin.ts).
 *  Such a request is never repeated automatically; the person checks first. */
export function outcomeUnknown(e: unknown): boolean {
  if (isEmailUnavailable(e)) return false;
  if (e instanceof ApiError) return e.status === 0 || e.status >= 500;
  return e instanceof TypeError;  // fetch rejected: the request may or may not have reached the server
}

/** The text for a registry change the server refused, nothing having been written: one of its Idempotency-Key refusals
 *  (lib/registryRetry.ts), its EMAIL_UNAVAILABLE message, or its own explanation of any other refusal (errText). */
export function refusalText(e: unknown): string {
  return retryRefusalText(e) ?? emailUnavailableText(e) ?? errText(e);
}

/** For a create whose outcome is unknown (outcomeUnknown): what happened, and the server's reference if it sent one. */
export function unconfirmedReason(e: unknown): string {
  const ref = e instanceof ApiError && e.reference ? ` ${e.reference.label}: ${e.reference.value}.` : "";
  return e instanceof ApiError && e.status >= 500
    ? `The server reported an error (HTTP ${e.status}) without confirming the result.${ref}`
    : "The connection to the server failed before it answered.";
}

/* ------------------------------------------------------------------------------------------- create organisation */
/** `onCreated`: the server's own record of the new organisation (the shared registry takes it, without the password, so
 *  nothing is read again). `onUncertain`: an attempt whose outcome is unknown, so the registry is read again.
 *  `onStale`: the server refused this attempt's Idempotency-Key, so an earlier attempt under it did what it did unseen;
 *  the registry is marked out of date (no request) and the next screen that needs it reads it again. `inProgress`: that
 *  attempt is still being carried out, so for a while no read is taken as current (the one closing makes included). */
function CreateOrganisation({ onClose, onCreated, onUncertain, onStale }:
  { onClose: () => void; onCreated: (record: RegistryOrg) => void; onUncertain: () => void; onStale: (opts: { inProgress: boolean }) => void }) {
  const [f, setF] = useState({ legal_name: "", entity_name: "", country: "", registration_ref: "", admin_name: "", admin_email: "" });
  const set = (k: keyof typeof f) => (e: ChangeEvent<HTMLInputElement>) => setF({ ...f, [k]: e.target.value });
  // The Organisation Admin acknowledgement (SA3 · FE-03), given for the admin email entered; creating also appoints them.
  const [ackFor, setAckFor] = useState<string | null>(null);
  const [keys] = useState(retryKeys);  // SA5 BE-04: one Idempotency-Key per attempt of this dialog
  const a = useAction();
  const formId = useId();
  const created = a.result as AppointmentResult | null;
  const ready = f.legal_name.trim().length >= 2 && f.entity_name.trim().length >= 2 && /^[A-Za-z]{2}$/.test(f.country.trim())
    && f.admin_name.trim().length >= 2 && /.+@.+\..+/.test(f.admin_email.trim()) && isAcknowledged(ackFor, f.admin_email);
  // While the request runs (and the security-key prompt that confirms it, lib/api.ts) nothing closes this dialog
  // (Cancel, Close, Escape, the backdrop) and a second submit is ignored, so its outcome is always shown. A ref, as in ConfirmDialog
  // (components/ds/Feedback.tsx): the Escape handler keeps the close it was given when the dialog opened, and a second
  // submit (Enter in a field) can arrive before `a.busy` re-renders.
  const busy = useRef(false);
  // An attempt in this dialog had an unknown outcome: the list is read again at once, and again on closing, in case the
  // server finished it after the first read. A refused Idempotency-Key (an earlier attempt under it still running, or
  // the key gone with another request) also has the list read on closing; until then it is only marked out of date,
  // so a screen opened instead of closing this dialog reads it again too.
  const unconfirmed = useRef(false);
  const close = () => {
    if (busy.current) return;
    if (unconfirmed.current) onUncertain();
    onClose();
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!ready || busy.current) return;
    busy.current = true;
    void a.run(async () => {
      try {
        // The new organisation's record (routers/platform.py `_detail`), and the enrolment link emailed to its admin; for a
        // retry of an attempt whose answer never arrived, that attempt's organisation without it (SA5 BE-04, lib/registryRetry.ts).
        const json = {
          legal_name: f.legal_name.trim(),
          entity: { legal_name: f.entity_name.trim(), country: f.country.trim().toUpperCase(), registration_ref: f.registration_ref.trim() || null },
          admin: { display_name: f.admin_name.trim(), email: f.admin_email.trim() },
        };
        const r: AppointmentResult = await api("/platform/organisations", { method: "POST", json, headers: keys.headersFor(json) });
        onCreated(r);  // the list behind this dialog, which stays open with the outcome, shows the new organisation at once
        return r;
      } catch (err) {
        if (outcomeUnknown(err)) { unconfirmed.current = true; onUncertain(); }  // it may exist now: the list shows whether it does
        else if (retryRefusalText(err) !== null) { unconfirmed.current = true; onStale({ inProgress: isRetryInProgress(err) }); }  // the earlier attempt's doing is unseen
        throw err;
      } finally {
        busy.current = false;
      }
    });
  };
  return (
    <Modal open onClose={close} title={created ? "Organisation created" : "Create organisation"}
      description={created ? undefined : "The server assigns the cell and isolation tier. The Organisation Admin is emailed a single-use link to choose their own password; nobody else ever sees it."}
      footer={created ? (
        <>
          <Link href={`/organisations/${created.tenant_id}`} className={buttonClasses({ variant: "secondary" })}>Open organisation</Link>
          <Button variant="primary" onClick={close}>Done</Button>
        </>
      ) : (
        <>
          <Button variant="secondary" onClick={close} disabled={a.busy}>Cancel</Button>
          <Button type="submit" form={formId} variant="primary" disabled={!ready} loading={a.busy}>{a.busy ? "Creating…" : "Create organisation"}</Button>
        </>
      )}>
      {created ? (
        <>
          <p className="mb-3"><b className="text-fg">{created.legal_name}</b> is active in {created.cells.join(", ")} ({created.isolation_tier}).</p>
          {isReplay(created) ? (
            <Alert tone="warning" title="Created by your earlier attempt">
              Your earlier attempt created this organisation before its answer was lost, so nothing was created twice. Its
              admin was emailed their enrolment link then; nothing is sent again.
            </Alert>
          ) : <AdminEnrolmentSent enrolment={created.admin_enrolment} />}
        </>
      ) : (
        <form id={formId} onSubmit={submit} className="space-y-4">
          {!!a.error && (outcomeUnknown(a.error) ? (
            <Alert tone="warning" live="assertive" title="The organisation may have been created">
              {unconfirmedReason(a.error)} It may have been created before then. Create again without changing anything: the
              server recognises this attempt and never creates the organisation twice. If it was created, its admin was
              emailed their enrolment link.
            </Alert>
          ) : <Alert tone="critical" live="assertive">{refusalText(a.error)}</Alert>)}
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Organisation legal name" required className="sm:col-span-2"><TextInput value={f.legal_name} maxLength={200} onChange={set("legal_name")} /></Field>
            <Field label="First legal entity" required><TextInput value={f.entity_name} maxLength={200} onChange={set("entity_name")} /></Field>
            <Field label="Country (ISO 3166 alpha-2)" required><TextInput className="uppercase" maxLength={2} value={f.country} onChange={set("country")} placeholder="GB" /></Field>
            <Field label="Registration reference" optional className="sm:col-span-2"><TextInput value={f.registration_ref} maxLength={100} onChange={set("registration_ref")} /></Field>
            <Field label="Organisation Admin name" required><TextInput value={f.admin_name} maxLength={120} onChange={set("admin_name")} /></Field>
            <Field label="Organisation Admin email" required><TextInput type="email" value={f.admin_email} onChange={set("admin_email")} /></Field>
          </div>
          <AppointmentAcknowledgement organisation={f.legal_name.trim() || "the new organisation"} email={f.admin_email} ackFor={ackFor}
            onAck={setAckFor} disabled={a.busy} />
        </form>
      )}
    </Modal>
  );
}

/** What appointing an Organisation Admin means, and the acknowledgement Create organisation and Appoint Organisation
 *  Admin require before they can be submitted (SA3 · FE-03; the wording is lib/appointmentSafeguard.ts). It is given for
 *  the email address entered: changing the address withdraws it, and it can be given only once an address is entered.
 *  An interim safeguard for SA1 finding S-01: it adds friction, not prevention, and the server does not record it. */
export function AppointmentAcknowledgement({ organisation, email, ackFor, onAck, disabled = false }: {
  organisation: string; email: string; ackFor: string | null; onAck: (ackFor: string | null) => void; disabled?: boolean;
}) {
  const entered = plausibleEmail(email);
  return (
    <div className="space-y-3">
      <Alert tone="warning" title="Before you appoint an Organisation Admin">
        <ul className="mt-1 list-disc space-y-1 pl-4">{appointmentFacts(organisation).map((fact) => <li key={fact}>{fact}</li>)}</ul>
      </Alert>
      <Checkbox checked={isAcknowledged(ackFor, email)} disabled={disabled || !entered}
        onChange={(e) => onAck(e.target.checked ? normaliseEmail(email) : null)}
        label={acknowledgementLabel(entered ? email.trim() : "")}
        description={entered ? undefined : "Enter the admin's email address first."} />
    </div>
  );
}

/** Said once an Organisation Admin is appointed (security review D1): no password exists for anyone to see; the appointee
 *  was emailed a single-use link to choose one, which expires. An unused, expired link is replaced by "Forgot password"
 *  on the sign-in page, which emails the same address. */
export function AdminEnrolmentSent({ enrolment }: { enrolment?: AdminEnrolment | null }) {
  if (!enrolment) return null;
  return (
    <Alert tone="verified" title={`Enrolment link sent to ${enrolment.email}`}>
      They choose their own password through the single-use link in that email; it expires {fmtDate(enrolment.expires_at, true)}.
      No password is shown to you or to anyone else. If the link expires unused, they can use &ldquo;Forgot password&rdquo; on the
      sign-in page.
    </Alert>
  );
}
