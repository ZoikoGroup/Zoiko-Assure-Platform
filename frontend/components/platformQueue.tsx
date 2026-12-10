"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { Building2, CircleAlert, Eye, UserRound } from "lucide-react";
import { api, errText } from "@/lib/api";
import { fmtDate, fmtUtcSeconds } from "@/lib/format";
import { needsAdmin } from "@/lib/registryFigures";
import { STATUS_TONE } from "./ds/Status";
import { useRegistrySnapshot } from "./RegistrySnapshot";

/* The Platform Action Queue's one implementation (Milestone 3): its reads, rules, order and refresh, shared by the
   Action Queue page (PlatformActionQueue.tsx) and the Platform Command Center (PlatformCommandCenter.tsx), so the two
   can never disagree about what is in the queue. Items are derived in the browser from two existing reads and nothing
   else:

     GET /api/platform/organisations  the organisation registry (manage_organisations, platform human only). Registry
                                      metadata: name, status, legal entities, cells, Organisation Admins. Each read is
                                      recorded by the server as platform.organisation_registry_read, so it is the shared
                                      snapshot every Super Admin screen uses (components/RegistrySnapshot.tsx, SA4 ·
                                      FE-04): read once, again on Refresh.
     GET /api/sessions                the signed-in person's own live sessions (self-service), read on each visit.

   Four rules, each evaluated on the values those reads return:
     1. A self-registered organisation awaiting review (PENDING_REVIEW) ...................... Action required
     2. An ACTIVE organisation with no current Organisation Admin (admins is empty) .......... Action required
     3. A SUSPENDED organisation ............................................................. Review
     4. A live session of your own account that is not the one making the request ........... Review

   Nothing is stored: an item is listed while its condition holds and drops out once it no longer does. There are no
   owners, due dates, priorities or statuses of the queue's own, and no write action: every action is taken on its
   existing page through its existing, audited dialog. Customer evidence, facts, assurance records and an organisation's
   own audit content are never read or shown (INV-14, IAM-REQ-024). The queue never refreshes itself, because every
   registry read is an audit record. */
export const REGISTRY = "GET /api/platform/organisations";
export const SESSIONS = "GET /api/sessions";

export type Org = { tenant_id: string; legal_name: string; status: string; created_at: string; entities: unknown[]; admins: unknown[] };
export type Session = { session_id: string; created_at: string; expires_at: string; user_agent: string | null; current: boolean };

export type Classification = "ACTION_REQUIRED" | "REVIEW";
export type Category = "tenant" | "account";
export type QueueItem = {
  key: string;
  classification: Classification;
  category: Category;
  title: string;
  organisation?: { id: string; name: string };
  why: string;
  rule: string;
  observed: [string, ReactNode][];
  source: string;
  action: { label: string; href: string; hint: string };
};

export const CLASSIFICATION: Record<Classification, { label: string; meaning: string; tone: string; icon: LucideIcon }> = {
  ACTION_REQUIRED: { label: "Action required", tone: STATUS_TONE.warning, icon: CircleAlert,
    meaning: "a gap only the Super Admin can close, with an existing action" },
  REVIEW: { label: "Review", tone: STATUS_TONE.info, icon: Eye,
    meaning: "a deliberate state, or activity on your own account, to check" },
};
export const CATEGORY: Record<Category, { label: string; icon: LucideIcon }> = {
  tenant: { label: "Tenant governance", icon: Building2 },
  account: { label: "Your account", icon: UserRound },
};
const ORDER: Record<Classification, number> = { ACTION_REQUIRED: 0, REVIEW: 1 };

/* ------------------------------------------------------------------------------------------------------------ rules */
export const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function organisationItems(orgs: Org[]): QueueItem[] {
  const out: QueueItem[] = [];
  for (const o of orgs) {
    const facts: [string, ReactNode][] = [
      ["Status", <code key="s" className="type-code">{o.status}</code>],
      ["Organisation Admins", String(o.admins.length)],
      ["Legal entities", String(o.entities.length)],
      ["Organisation registered", fmtDate(o.created_at, true)],
    ];
    const organisation = { id: o.tenant_id, name: o.legal_name };
    const href = `/organisations/${encodeURIComponent(o.tenant_id)}`;
    if (o.status === "PENDING_REVIEW") {
      out.push({
        key: `review:${o.tenant_id}`, classification: "ACTION_REQUIRED", category: "tenant", organisation,
        title: "Organisation registration awaiting review",
        why: "It registered through self-service registration. Its Organisation Admin can sign in but reaches no module until the "
          + "organisation is approved, and nothing approves it automatically.",
        rule: "Organisation status is PENDING_REVIEW.",
        observed: facts, source: REGISTRY,
        action: { label: "Go to organisation record", href,
          hint: "Use Approve or Reject there. Each needs a reason and is recorded as organisation.approved or organisation.rejected." },
      });
    } else if (needsAdmin(o)) {  // ACTIVE, with no current Organisation Admin (lib/registryFigures.ts, shared with the figures)
      out.push({
        key: `no-admin:${o.tenant_id}`, classification: "ACTION_REQUIRED", category: "tenant", organisation,
        title: "Active organisation without an Organisation Admin",
        why: "Its people can sign in, but nobody administers the organisation: only an Organisation Admin can appoint its security "
          + "administrators, and only the Super Admin can appoint an Organisation Admin.",
        rule: "Organisation status is ACTIVE and it has no current Organisation Admin (role TENANT_OWNER).",
        observed: facts, source: REGISTRY,
        action: { label: "Go to organisation record", href,
          hint: "Use Appoint Organisation Admin there. It issues a one-time password and is recorded as organisation.admin_appointed." },
      });
    } else if (o.status === "SUSPENDED") {
      out.push({
        key: `suspended:${o.tenant_id}`, classification: "REVIEW", category: "tenant", organisation,
        title: "Suspended organisation",
        why: "Its people cannot sign in. Check that the suspension is still intended; when and why it was suspended is in the "
          + "organisation record's administrative history.",
        rule: "Organisation status is SUSPENDED.",
        observed: facts, source: REGISTRY,
        action: { label: "Go to organisation record", href,
          hint: "Use Reactivate there. It needs a reason and is recorded as organisation.status_changed." },
      });
    }
  }
  return out;
}

export function sessionItems(sessions: Session[]): QueueItem[] {
  return sessions.filter((s) => !s.current).map((s) => ({
    key: `session:${s.session_id}`, classification: "REVIEW", category: "account",
    title: "Another session is signed in to your account",
    why: "This live session belongs to your Super Admin account but is not the one you are using now. If you don't recognise it, end it.",
    rule: "A live session of your account (not ended, not expired) that is not the session making this request.",
    observed: [
      ["Signed in", fmtDate(s.created_at, true)],
      ["Expires", fmtDate(s.expires_at, true)],
      ["Device", s.user_agent ? <span key="d" className="break-all">{s.user_agent}</span> : "Not recorded"],
    ],
    source: SESSIONS,
    action: { label: "Go to Your sessions", href: "/admin/users",
      hint: "Users & Roles › Your sessions › End session. Ending it is recorded as auth.session_revoked." },
  }));
}

/** Action required first, then Review; within a classification by organisation name (items about your own account
 *  last), then by key, so the order is stable between refreshes. */
export const byQueueOrder = (a: QueueItem, b: QueueItem) => ORDER[a.classification] - ORDER[b.classification]
  || (a.organisation?.name ?? "￿").localeCompare(b.organisation?.name ?? "￿") || a.key.localeCompare(b.key);

/** Every item the loaded sources give, in queue order. A source that did not load contributes nothing. */
export function queueItems(orgs: Org[] | null, sessions: Session[] | null): QueueItem[] {
  return [...(orgs ? organisationItems(orgs) : []), ...(sessions ? sessionItems(sessions) : [])].sort(byQueueOrder);
}

/* ------------------------------------------------------------------------------------------------------------- data */
type Load = { orgs: Org[] | null; sessions: Session[] | null; orgError: unknown; sessionError: unknown };

/** UTC, to the second (lib/format.ts), exported here as before for this module's importers. */
export { fmtUtcSeconds };
/** A failed source's reason, in the application's own wording (lib/errors.ts errText): never a raw technical message. */
export const errorText = (e: unknown) => errText(e) || "The request did not complete.";

/** The sources that failed on the latest refresh, by name, with the read each one makes. */
export function failedSources(q: Load): { name: string; source: string; error: unknown }[] {
  return [q.orgError && { name: "Organisation registry", source: REGISTRY, error: q.orgError },
    q.sessionError && { name: "Your sessions", source: SESSIONS, error: q.sessionError }].filter(Boolean) as { name: string; source: string; error: unknown }[];
}

export type PlatformQueue = Load & {
  /** The loaded sources' items, in queue order (byQueueOrder). */
  items: QueueItem[];
  /** A read is in flight: opening the page, Refresh or Retry. */
  loading: boolean;
  /** The first read is in flight and nothing has answered yet. */
  firstLoad: boolean;
  /** Both sources loaded on the latest refresh, so `items` is the whole queue. */
  complete: boolean;
  /** When the shared registry snapshot was read, and when your sessions were (ISO), or null. They can differ: the
   *  registry is read once for every Super Admin screen (FE-04), your sessions on each visit. */
  registryReadAt: string | null;
  sessionsReadAt: string | null;
  /** A change made here has updated the registry snapshot since it was read. */
  registryChanged: boolean;
  /** Polite status text for a live region: refresh started, finished or incomplete. */
  announcement: string;
  refresh: () => Promise<void>;
};

/** The queue's two sources, only when asked: on mounting (the registry only if the shared snapshot has none yet) and on
 *  Refresh or Retry (both read again). Never on a timer. */
export function usePlatformQueue(): PlatformQueue {
  const registry = useRegistrySnapshot();
  const { ensure, refresh: readRegistry } = registry;
  const [own, setOwn] = useState<{ sessions: Session[] | null; sessionError: unknown; at: string | null }>({ sessions: null, sessionError: null, at: null });
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [announcement, setAnnouncement] = useState("");
  const seq = useRef(0);
  /** Your own sessions; undefined when a newer read has started (its answer wins). */
  const readSessions = useCallback(async (): Promise<Session[] | null | undefined> => {
    const mine = ++seq.current;
    setSessionsLoading(true);
    try {
      const sessions = await api<Session[]>("/sessions");
      if (mine !== seq.current) return undefined;
      setOwn({ sessions, sessionError: null, at: new Date().toISOString() });
      return sessions;
    } catch (e) {
      if (mine !== seq.current) return undefined;
      setOwn({ sessions: null, sessionError: e, at: null });
      return null;
    } finally {
      if (mine === seq.current) setSessionsLoading(false);
    }
  }, []);
  const settle = useCallback(async (orgsRead: Promise<Org[] | null>, verb: string) => {
    const [orgs, sessions] = await Promise.all([orgsRead, readSessions()]);
    if (sessions === undefined) return;  // a newer refresh has started; its answer wins
    setAnnouncement(orgs && sessions
      ? `Action Queue ${verb} at ${fmtUtcSeconds(new Date().toISOString())}: ${count(queueItems(orgs, sessions).length, "item")}.`
      : "The Action Queue could not be fully refreshed. Retry is available.");
  }, [readSessions]);
  const refresh = useCallback(async () => {
    setAnnouncement("Refreshing the Action Queue…");
    await settle(readRegistry(), "refreshed");
  }, [readRegistry, settle]);
  // Once per mount. React's development double-invocation re-runs effects on the same instance, so the ref keeps it
  // from reading twice; the shared snapshot is read only if no screen has read it yet (FE-04).
  const started = useRef(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    void settle(ensure(), "loaded");
  }, [ensure, settle]);
  // A failed registry read is shown as before: its items are not listed and the failure is said (failedSources).
  const orgs = registry.error ? null : registry.data;
  const data: Load = { orgs, orgError: registry.error, sessions: own.sessions, sessionError: own.sessionError };
  const items = useMemo(() => queueItems(orgs, own.sessions), [orgs, own.sessions]);
  const loading = registry.loading || sessionsLoading;
  const firstLoad = loading && !orgs && !own.sessions && !registry.error && !own.sessionError;
  return { ...data, items, loading, firstLoad, complete: !!(orgs && own.sessions), registryReadAt: registry.readAt, sessionsReadAt: own.at,
    registryChanged: !!registry.changedAt, announcement, refresh };
}

/** When the queue's sources were read, as both queue screens show it. */
export function QueueReadTimes({ q }: { q: PlatformQueue }) {
  const at = (iso: string | null, pending: boolean) => (iso
    ? <time dateTime={iso} className="font-semibold tabular-nums text-fg-secondary">{fmtUtcSeconds(iso)}</time>
    : <span className="font-semibold text-fg-secondary">{pending ? "reading…" : "not yet"}</span>);
  return (
    <>Registry read: {at(q.registryReadAt, q.loading)}{q.registryReadAt && q.registryChanged && <>, with your changes since</>}
      <span aria-hidden> · </span><span className="sr-only">; </span>your sessions read: {at(q.sessionsReadAt, q.loading)}</>
  );
}

/* ----------------------------------------------------------------------------------------------------------- badges */
/** An item's classification, as a labelled chip (colour is never the only signal). What it means is not a hover title:
 *  each screen that shows the chip says it in visible text (CLASSIFICATION's meanings, or the item's own reason). */
export function ClassificationBadge({ classification }: { classification: Classification }) {
  const c = CLASSIFICATION[classification];
  return (
    <span
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-chip border px-2 py-0.5 type-caption font-semibold ${c.tone}`}>
      <c.icon size={12} strokeWidth={2.5} aria-hidden className="shrink-0" /><span className="sr-only">Classification: </span>{c.label}
    </span>
  );
}

/** An item's category, as a neutral labelled chip. */
export function CategoryBadge({ category }: { category: Category }) {
  const cat = CATEGORY[category];
  return (
    <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-chip border border-line bg-fg/5 px-2 py-0.5 type-caption font-medium text-fg-secondary">
      <cat.icon size={12} aria-hidden className="shrink-0" /><span className="sr-only">Category: </span>{cat.label}
    </span>
  );
}
