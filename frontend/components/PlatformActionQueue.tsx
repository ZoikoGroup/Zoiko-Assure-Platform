"use client";

import Link from "next/link";
import { useEffect, useId, useState } from "react";
import type { LucideIcon } from "lucide-react";
import {
  Activity, ArrowRight, Bot, CircleAlert, CircleOff, Eye, FileCheck2, FileText, Hourglass, KeyRound, RefreshCw,
  ServerCog, ShieldAlert, Siren, Workflow,
} from "lucide-react";
import {
  Alert, Button, EmptyState, ErrorState, KpiCard, PLANES, PlaneBadge, SearchInput, Select, Skeleton, TabPanel, Tabs, buttonClasses,
} from "./ds";
import { fmtDate } from "@/lib/format";
import { appointmentMonitoring, organisationAppointmentsHref, type OrganisationAppointment, type RegistryAppointments } from "@/lib/platformAdmin";
import {
  CATEGORY, CLASSIFICATION, CategoryBadge, ClassificationBadge, QueueReadTimes, RECOVERY, REGISTRY, SESSIONS, appointmentCount, count, errorText,
  failedSources, nothingLoaded as noSource, queueChecks, reasonCount, usePlatformQueue, type Category, type Classification, type Org,
  type PlatformQueue, type QueueItem as Item,
} from "./platformQueue";
import { usePageTitle } from "./ui";

/* The Platform Action Queue page (Milestone 3, Phase 1): the whole queue, with its category tabs, classification
   filter, organisation-name search, data sources and the areas not monitored yet. What is in the queue, and in what
   order, is decided in one place, components/platformQueue.tsx (its three reads, six rules, order and refresh), which
   the Platform Command Center shares. The figures break each classification down by rule, so a registration awaiting
   review, a missing Organisation Admin, an appointment request, a key-recovery request, a suspension and another
   session are never merged into one unexplained count. Your own Organisation Admin appointment requests (T11) are listed
   apart, for information only (YourAppointmentRequests): only another Super Admin can decide them, so they are in no
   figure. The page never refreshes itself, because every registry read is an audit record. */
const TITLE = "Action Queue";

/* --------------------------------------------------------------------------------------------------------- the page */
const PANEL = "rounded-panel border border-line bg-surface-card p-5 shadow-panel sm:p-6";
const H2 = "text-[18px] font-semibold leading-7 text-fg";

export function PlatformActionQueue() {
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle(TITLE); return () => setTitle(""); }, [setTitle]);
  const q = usePlatformQueue();
  const { items, firstLoad } = q;
  const action = items.filter((i) => i.classification === "ACTION_REQUIRED").length;
  const review = items.length - action;
  const otherSessions = q.sessions?.filter((s) => !s.current).length ?? 0;
  // Each figure by rule (platformQueue.tsx Reason): a source that did not load is said, never counted as none.
  const actionHint = [q.orgs
    ? `${reasonCount(items, "pending-review")} awaiting registration review · ${reasonCount(items, "no-active-admin")} active without an active Organisation Admin · ${appointmentCount(q, items)}`
    : "Registry not loaded",
  q.recovery ? count(reasonCount(items, "key-recovery"), "key-recovery request") : "recovery requests not loaded"].join(" · ");
  const reviewHint = [q.orgs ? count(reasonCount(items, "suspended"), "suspended organisation") : "registry not loaded",
    q.sessions ? count(reasonCount(items, "other-session"), "other session") : "your sessions not loaded"].join(" · ");

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
        <div className="min-w-0">
          <h1 className="text-[26px] font-semibold leading-tight text-fg sm:text-[28px]">{TITLE}</h1>
          <p className="mt-1 max-w-3xl text-[14px] text-fg-secondary">
            Platform conditions that need the Super Admin, worked out from the organisation registry (read once for every Super Admin
            screen, and again when you refresh; it also carries Organisation Admin appointment requests awaiting a decision), your own
            sessions and other Super Admins&apos; security-key recovery requests.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 lg:justify-end">
          <p className="type-caption text-fg-muted"><QueueReadTimes q={q} /></p>
          <Button variant="secondary" icon={RefreshCw} loading={q.loading} onClick={() => void q.refresh()}>
            {q.loading ? "Refreshing…" : "Refresh"}
          </Button>
        </div>
      </div>
      <p role="status" aria-live="polite" className="sr-only">{q.announcement}</p>

      {/* The PlaneBanner layout, stacked on phones so the text keeps its width beside the wide plane badge. */}
      <div className={`flex flex-col gap-2 rounded-card border border-l-4 border-line bg-surface-card px-4 py-3 md:flex-row md:items-start md:gap-4 ${PLANES.platform.edge}`}>
        <span className="shrink-0"><PlaneBadge plane="platform" withWho /></span>
        <p className="min-w-0 flex-1 type-caption text-fg-secondary">
          <span className="font-semibold text-fg">Cross-tenant metadata only.</span> This queue reads organisation registry metadata (name,
          status, legal entities, Organisation Admins, and Organisation Admin appointment requests awaiting a decision: who is to be appointed,
          who asked and when each expires), your own sign-in sessions and Zoiko staff security-key recovery requests (who asked, their reason
          and when). It never reads or shows customer evidence, facts, assurance records or an organisation&apos;s own audit content.
        </p>
      </div>

      <ul aria-label="Action Queue summary" className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <li><KpiCard label="Action required" tone="warning" icon={CircleAlert} loading={firstLoad}
          value={q.orgs || q.recovery ? action : "—"} hint={actionHint} /></li>
        <li><KpiCard label="Review" tone="info" icon={Eye} loading={firstLoad}
          value={q.orgs || q.sessions ? review : "—"} hint={reviewHint} /></li>
        <li><KpiCard label="Checked" tone="neutral" icon={Activity} loading={firstLoad}
          value={q.orgs ? count(q.orgs.length, "organisation") : "—"}
          hint={q.sessions ? `Plus ${count(q.sessions.length, "live session")} of your account (${otherSessions} besides this one)` : "Your sessions not loaded"} /></li>
      </ul>

      <QueuePanel items={items} q={q} firstLoad={firstLoad} />
      <YourAppointmentRequests yours={q.appointments?.yours ?? []} />
      <NotMonitored appointments={q.appointments} />
    </div>
  );
}

/* ----------------------------------------------------------------------------------------------------- queue panel */
type View = "all" | Category;

function QueuePanel({ items, q, firstLoad }: { items: Item[]; q: PlatformQueue; firstLoad: boolean }) {
  const headingId = useId();
  const [view, setView] = useState<View>("all");
  const [klass, setKlass] = useState<"all" | Classification>("all");
  const [text, setText] = useState("");
  const needle = text.trim().toLowerCase();
  const filtered = (cat: View) => items.filter((i) => (cat === "all" || i.category === cat)
    && (klass === "all" || i.classification === klass)
    && (!needle || (i.organisation?.name.toLowerCase().includes(needle) ?? false)));
  const shown = filtered(view);
  const filtering = klass !== "all" || !!needle || view !== "all";
  const clear = () => { setView("all"); setKlass("all"); setText(""); };
  const failed = failedSources(q);
  const nothingLoaded = noSource(q);

  return (
    <section aria-labelledby={headingId} className={PANEL}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id={headingId} className={H2}>Queue</h2>
          <LiveTag />
        </div>
        <p className="type-caption text-fg-muted" aria-live="polite">{firstLoad ? "Loading…" : `${count(shown.length, "item")} shown of ${items.length}`}</p>
      </div>
      <p className="mt-1 max-w-3xl type-caption text-fg-muted">
        <span className="font-semibold text-fg-secondary">{CLASSIFICATION.ACTION_REQUIRED.label}</span>: {CLASSIFICATION.ACTION_REQUIRED.meaning}.{" "}
        <span className="font-semibold text-fg-secondary">{CLASSIFICATION.REVIEW.label}</span>: {CLASSIFICATION.REVIEW.meaning}.
        Items are listed while their condition holds; nothing here is assigned, scheduled or stored.
      </p>

      {/* Tabs on their own row until the content area is wide enough for tabs, filter and search side by side. */}
      <div className="mt-5 flex flex-col gap-3 2xl:flex-row 2xl:items-center 2xl:justify-between">
        <Tabs id="aq-view" label="Category" variant="pills" value={view} onChange={(v) => setView(v as View)} items={[
          { value: "all", label: "All", count: filtered("all").length },
          { value: "tenant", label: CATEGORY.tenant.label, icon: CATEGORY.tenant.icon, count: filtered("tenant").length },
          { value: "staff", label: CATEGORY.staff.label, icon: CATEGORY.staff.icon, count: filtered("staff").length },
          { value: "account", label: CATEGORY.account.label, icon: CATEGORY.account.icon, count: filtered("account").length },
        ]} />
        <div className="grid gap-3 sm:grid-cols-2 2xl:w-136 2xl:shrink-0">
          <Select aria-label="Classification" value={klass} onChange={(e) => setKlass(e.target.value as "all" | Classification)} options={[
            { value: "all", label: "All classifications" },
            { value: "ACTION_REQUIRED", label: CLASSIFICATION.ACTION_REQUIRED.label },
            { value: "REVIEW", label: CLASSIFICATION.REVIEW.label },
          ]} />
          <SearchInput aria-label="Search organisation name" placeholder="Search organisation name" value={text}
            onChange={(e) => setText(e.target.value)} onClear={() => setText("")} />
        </div>
      </div>
      {needle && <p className="mt-2 type-caption text-fg-muted">The search matches organisation names, so items that are not about an organisation (staff access and your own account) are hidden while it is set.</p>}

      {failed.length > 0 && !nothingLoaded && (
        <div className="mt-4 space-y-2">
          {failed.map((f) => (
            <Alert key={f.name} tone="critical" title={`${f.name} could not be loaded`}>
              <p>{errorText(f.error)} ({f.source}). Its items are not shown, so this list is incomplete.</p>
              <div className="mt-2"><Button size="sm" variant="secondary" icon={RefreshCw} loading={q.loading} onClick={() => void q.refresh()}>Retry</Button></div>
            </Alert>
          ))}
        </div>
      )}

      <TabPanel id="aq-view" value={view} className="mt-4 focus-visible:outline-offset-4">
        {firstLoad ? <LoadingList /> : nothingLoaded && failed.length > 0 ? (
          <ErrorState error={failed[0].error} title="The Action Queue could not be loaded" onRetry={() => void q.refresh()} />
        ) : shown.length === 0 ? (
          filtering && items.length > 0 ? (
            <EmptyState title="No items match these filters" description="Change the category, classification or search."
              action={<Button size="sm" variant="secondary" onClick={clear}>Clear filters</Button>} />
          ) : failed.length > 0 ? (
            <EmptyState title="No items from the sources that loaded"
              description="This list is incomplete until the source that failed loads. Use Retry above." />
          ) : (
            <EmptyState icon={Eye} title="Nothing needs attention" description={`Checked on the last refresh: ${queueChecks(q)}.`} />
          )
        ) : (
          <ul aria-label="Action Queue items" className="space-y-3">
            {shown.map((i) => <li key={i.key}><QueueItem item={i} /></li>)}
          </ul>
        )}
      </TabPanel>

      <Sources q={q} />
    </section>
  );
}

function QueueItem({ item }: { item: Item }) {
  const titleId = useId();
  const hintId = useId();
  return (
    <article aria-labelledby={titleId} className="rounded-card border border-line bg-surface-card p-4 shadow-card sm:p-5">
      <div className="flex flex-col gap-4 md:flex-row md:items-start md:justify-between md:gap-6">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <ClassificationBadge classification={item.classification} />
            <CategoryBadge category={item.category} />
          </div>
          <h3 id={titleId} className="mt-2.5 text-[15px] font-semibold leading-6 text-fg">{item.title}</h3>
          {item.organisation && (
            <p className="mt-0.5 type-secondary text-fg-secondary">Organisation: <span className="font-semibold text-fg">{item.organisation.name}</span></p>
          )}
          <p className="mt-2 type-secondary text-fg-secondary"><span className="font-semibold text-fg">Why it appears: </span>{item.why}</p>
          <div className="mt-3 rounded-control border border-line bg-fg/3 px-3 py-2.5">
            <p className="type-caption text-fg-secondary"><span className="font-semibold text-fg">Rule: </span>{item.rule}</p>
            <dl className="mt-2 grid grid-cols-1 gap-x-6 gap-y-1.5 sm:grid-cols-2 xl:grid-cols-4">
              {item.observed.map(([k, v]) => (
                <div key={k} className="min-w-0"><dt className="type-caption text-fg-muted">{k}</dt><dd className="type-caption font-medium text-fg">{v}</dd></div>
              ))}
            </dl>
            <p className="mt-2 type-caption text-fg-muted">Source: <code className="type-code">{item.source}</code>, read live</p>
          </div>
        </div>
        <div className="shrink-0 md:w-60">
          <Link href={item.action.href} aria-describedby={hintId} className={`${buttonClasses({ variant: "primary", size: "sm" })} w-full md:w-auto`}>
            {item.action.label}{item.organisation && <span className="sr-only"> for {item.organisation.name}</span>}
            <ArrowRight size={14} aria-hidden />
          </Link>
          <p id={hintId} className="mt-2 type-caption text-fg-muted">{item.action.hint}</p>
        </div>
      </div>
    </article>
  );
}

function LoadingList() {
  return (
    <div role="status" aria-label="Loading the Action Queue" className="space-y-3">
      {[0, 1, 2].map((i) => (
        <div key={i} className="rounded-card border border-line bg-surface-card p-5">
          <Skeleton className="h-5 w-40" />
          <Skeleton className="mt-3 h-4 w-3/4" />
          <Skeleton className="mt-2 h-4 w-1/2" />
        </div>
      ))}
    </div>
  );
}

/** What the registry rows said of appointment requests (T11), for its row under Data sources: how many await your
 *  decision and how many are yours, any organisation whose row does not carry them, and any entry that could not be read
 *  (none of those is listed or counted). */
function appointmentSource(a: RegistryAppointments<Org>): string {
  if (appointmentMonitoring(a) === "none") return "not included in this deployment's registry list";
  return [`${count(a.toDecide.length, "request")} awaiting your decision, ${a.yours.length} of yours`,
    a.unmonitored > 0 && `not included for ${count(a.unmonitored, "organisation")}`,
    a.unreadable > 0 && `${count(a.unreadable, "entry", "entries")} could not be read`].filter(Boolean).join("; ");
}

function Sources({ q }: { q: PlatformQueue }) {
  const rows: [string, string, string][] = [
    ["Organisation registry", REGISTRY, q.orgError ? "not loaded" : q.orgs ? count(q.orgs.length, "organisation") : "loading"],
    ["Organisation Admin appointment requests", `${REGISTRY} · pending_appointments`, q.orgError ? "not loaded"
      : q.appointments ? appointmentSource(q.appointments) : "loading"],
    ["Your sessions", SESSIONS, q.sessionError ? "not loaded" : q.sessions ? count(q.sessions.length, "live session") : "loading"],
    ["Security-key recovery requests", RECOVERY, q.recoveryError ? "not loaded"
      : q.recovery ? `${count(q.recovery.list.awaiting_decision.length, "request")} from others awaiting a decision` : "loading"],
  ];
  return (
    <div className="mt-6 border-t border-line pt-4">
      <h3 className="type-label text-fg-muted">Data sources</h3>
      <ul className="mt-2 space-y-1">
        {rows.map(([name, source, state]) => (
          <li key={name} className="flex flex-wrap items-center gap-x-2 gap-y-0.5 type-caption text-fg-secondary">
            <span className="font-semibold text-fg">{name}</span><code className="type-code text-fg-muted">{source}</code><span aria-hidden>·</span><span>{state}</span>
          </li>
        ))}
      </ul>
      <p className="mt-2 max-w-3xl type-caption text-fg-muted">
        Read on opening this page and on Refresh only. The page never refreshes itself: each registry read is recorded in the platform audit
        trail as platform.organisation_registry_read. Appointment requests come with that read; each one leaves the queue when its decision
        window closes, judged on this page&apos;s clock without reading anything again.
      </p>
    </div>
  );
}

/* ---------------------------------------------------------------------------------- your own appointment requests */
/** Your own Organisation Admin appointment requests still awaiting a decision (T11: lib/platformAdmin.ts
 *  registryAppointments `yours`, from the registry rows). For information only, apart from the queue: they ask nothing of
 *  you, and only another Super Admin can approve or reject them (the server refuses your own decision,
 *  SELF_APPROVAL_FORBIDDEN), so no figure counts them and nothing here decides anything. Each links to its organisation's
 *  Appointment requests, where you are offered no decision either. Shown only while there is one. */
function YourAppointmentRequests({ yours }: { yours: readonly OrganisationAppointment<Org>[] }) {
  const headingId = useId();
  if (yours.length === 0) return null;
  return (
    <section aria-labelledby={headingId} className={PANEL}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id={headingId} className={H2}>Your appointment requests</h2>
          <LiveTag />
        </div>
        <p className="type-caption text-fg-muted">{count(yours.length, "request")} awaiting another Super Admin</p>
      </div>
      <p className="mt-1 max-w-3xl type-caption text-fg-muted">
        Organisation Admin appointments you requested, each awaiting another Super Admin&apos;s decision. Listed for information only: they are
        not in the queue or its figures, and only another Super Admin can approve or reject them. Nobody is appointed until one approves; a
        request nobody decides before it expires lapses.
      </p>
      <ul aria-label="Your appointment requests awaiting another Super Admin" className="mt-4 space-y-3">
        {yours.map((a) => <li key={a.request.appointment_id}><YourRequest a={a} /></li>)}
      </ul>
    </section>
  );
}

function YourRequest({ a }: { a: OrganisationAppointment<Org> }) {
  const titleId = useId();
  const hintId = useId();
  const facts: [string, string][] = [
    ["Appointee email", a.email ?? "Not recorded"],
    ["Submitted", a.requestedAt ? fmtDate(a.requestedAt, true) : "Not recorded"],
    ["Expires", fmtDate(a.request.expires_at, true)],
  ];
  return (
    <article aria-labelledby={titleId} className="rounded-card border border-line bg-surface-card p-4 shadow-card sm:p-5">
      <div className="flex flex-col gap-4 md:flex-row md:items-start md:justify-between md:gap-6">
        <div className="min-w-0 flex-1">
          <span className="inline-flex items-center gap-1 rounded-chip border border-line bg-fg/5 px-2 py-0.5 type-caption font-medium text-fg-secondary">
            <Hourglass size={12} aria-hidden className="shrink-0" />Submitted · awaiting another Super Admin&apos;s decision
          </span>
          <h3 id={titleId} className="mt-2.5 break-words text-[15px] font-semibold leading-6 text-fg">
            Appointment of {a.name || "an appointee whose name was not recorded"}
          </h3>
          <p className="mt-0.5 break-words type-secondary text-fg-secondary">Organisation: <span className="font-semibold text-fg">{a.org.legal_name}</span></p>
          <dl className="mt-3 grid grid-cols-1 gap-x-6 gap-y-1.5 sm:grid-cols-3">
            {facts.map(([k, v]) => (
              <div key={k} className="min-w-0"><dt className="type-caption text-fg-muted">{k}</dt><dd className="break-all type-caption font-medium text-fg">{v}</dd></div>
            ))}
          </dl>
        </div>
        <div className="shrink-0 md:w-60">
          <Link href={organisationAppointmentsHref(a.org.tenant_id)} aria-describedby={hintId}
            className={`${buttonClasses({ variant: "secondary", size: "sm" })} w-full md:w-auto`}>
            View on the record<span className="sr-only"> of {a.org.legal_name}</span>
            <ArrowRight size={14} aria-hidden />
          </Link>
          <p id={hintId} className="mt-2 type-caption text-fg-muted">Organisation record › Appointment requests. No decision is offered to you there either.</p>
        </div>
      </div>
    </article>
  );
}

/* ---------------------------------------------------------------------------------------------- not monitored yet */
type NotMonitoredArea = { title: string; icon: LucideIcon; text: string };
const NOT_MONITORED: NotMonitoredArea[] = [
  { title: "Platform incidents and alerts", icon: Siren, text: "No incident or alert model exists in the platform." },
  { title: "Service and cell health", icon: ServerCog, text: "GET /health checks the API, its PostgreSQL database and, when configured, Redis (see Service Health), but adds no items to this queue. No other services or cells are checked." },
  { title: "Organisation Admin first sign-in", icon: KeyRound, text: "Whether a newly appointed admin has used their emailed enrolment link to choose a password is not served to the Super Admin role." },
  { title: "Platform security events", icon: ShieldAlert, text: "Failed sign-ins, lockouts and refused requests are recorded in the audit trail, but no Super Admin view of them exists." },
  { title: "Content release integrity", icon: FileCheck2, text: "Release signature verification exists for catalogue readers, but is not served to the Super Admin role." },
  { title: "Regulatory source intake", icon: FileText, text: "Source ingestion belongs to content operations and is not served to the Super Admin role." },
  { title: "Agent action holds", icon: Bot, text: "No platform-level queue of held agent actions exists." },
  { title: "Privileged access requests", icon: KeyRound, text: "No just-in-time, break-glass or support-access model exists." },
  { title: "Integration jobs and event delivery", icon: Workflow, text: "No job model or event-delivery worker exists. Connector health is set by hand and not served to this role." },
];

/** Organisation Admin appointment requests are monitored (rule 6, T11) wherever the registry rows carry them. Where none
 *  does (a server from before SA-04), or only some do, they are an area not monitored, said as before, so their absence is
 *  never read as none awaiting. Nothing is said before the registry is read, or when its read failed (the queue says so). */
function appointmentArea(a: RegistryAppointments<Org> | null): NotMonitoredArea | null {
  const monitoring = a ? appointmentMonitoring(a) : "all";
  if (monitoring === "all") return null;
  return { title: "Organisation Admin appointment requests", icon: Hourglass, text: monitoring === "none"
    ? "Requests awaiting a second Super Admin's decision are shown on each organisation's own record. The registry list this queue reads (GET /api/platform/organisations) does not include them on this deployment, so they add no items here."
    : "The registry list this queue reads (GET /api/platform/organisations) did not include them for some organisations, so those organisations' requests add no items here: each organisation's own record shows them." };
}

function NotMonitored({ appointments }: { appointments: RegistryAppointments<Org> | null }) {
  const headingId = useId();
  const unmonitored = appointmentArea(appointments);
  // In its former place, fourth, when it applies.
  const areas = unmonitored ? [...NOT_MONITORED.slice(0, 3), unmonitored, ...NOT_MONITORED.slice(3)] : NOT_MONITORED;
  return (
    <section aria-labelledby={headingId} className={PANEL}>
      <div className="flex flex-wrap items-center gap-2">
        <h2 id={headingId} className={H2}>Not monitored yet</h2>
        <span className="inline-flex items-center gap-1 rounded-chip border border-line bg-fg/5 px-1.5 text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-fg-muted">
          <CircleOff size={11} aria-hidden />Not available
        </span>
      </div>
      <p className="mt-1 max-w-3xl type-caption text-fg-muted">
        Areas of the platform design that have no data source this role can read. They are limitations, not signals: nothing here is live
        data or a sample, and none of them can add an item to the queue.
      </p>
      <ul className="mt-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {areas.map((n) => (
          <li key={n.title} className="flex gap-3 rounded-card border border-dashed border-line-strong p-4">
            <n.icon size={17} aria-hidden className="mt-0.5 shrink-0 text-fg-muted" />
            <div className="min-w-0">
              <p className="type-secondary font-semibold text-fg-secondary">{n.title}</p>
              <p className="mt-0.5 type-caption text-fg-muted">{n.text}</p>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Marks figures read from this deployment on the last refresh. */
function LiveTag() {
  return (
    <span title="Read from this deployment on the last refresh"
      className="inline-flex shrink-0 items-center rounded-chip border border-status-verified-line bg-status-verified-tint px-1.5 text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-status-verified">
      Live<span className="sr-only"> data read from this deployment</span>
    </span>
  );
}
