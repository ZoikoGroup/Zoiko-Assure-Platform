"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { Building2, CircleAlert, Eye, KeyRound, UserRound } from "lucide-react";
import { api, errText } from "@/lib/api";
import { useActor } from "@/lib/actor";
import { fmtDate, fmtUtcSeconds } from "@/lib/format";
import { requesterLabel, requestsToDecide, type RecoveryList, type StaffName } from "@/lib/keyRecovery";
import {
  appointmentMonitoring, nextRegistryAppointmentExpiry, organisationAppointmentsHref, registryAppointments, type OrganisationAppointment,
  type RegistryAppointments,
} from "@/lib/platformAdmin";
import { organisationCondition, type OrganisationCondition } from "@/lib/registryFigures";
import { STATUS_TONE } from "./ds/Status";
import { STAFF_DIRECTORY, readRecoveryRequests, useRecoveryClock } from "./keyRecoveryData";
import { useRegistrySnapshot } from "./RegistrySnapshot";

/* The Platform Action Queue's one implementation (Milestone 3): its reads, rules, order and refresh, shared by the
   Action Queue page (PlatformActionQueue.tsx) and the Platform Command Center (PlatformCommandCenter.tsx), so the two
   can never disagree about what is in the queue. Items are derived in the browser from three existing reads and nothing
   else:

     GET /api/platform/organisations  the organisation registry (manage_organisations, platform human only). Registry
                                      metadata: name, status, legal entities, cells, Organisation Admins and, since SA-04,
                                      each organisation's appointment requests still awaiting a decision
                                      (`pending_appointments`). Each read is recorded by the server as
                                      platform.organisation_registry_read, so it is the shared snapshot every Super Admin
                                      screen uses (components/RegistrySnapshot.tsx, SA4 · FE-04): read once, again on Refresh.
     GET /api/sessions                the signed-in person's own live sessions (self-service), read on each visit.
     GET /api/auth/webauthn/recovery-requests
                                      security-key recovery requests (T8): other Super Admins' requests still awaiting a
                                      decision (`awaiting_decision`), read on each visit (not audited). Only when one is
                                      waiting, GET /api/actors?actor_type=HUMAN names who asked (components/keyRecoveryData.ts);
                                      when none is, the same directory is read once to name who asked for an appointment
                                      request awaiting your decision, only if one is listed (T11).

   Six rules, each evaluated on the values those reads return (rules 1-3 are lib/registryFigures.ts
   organisationCondition, shared with the registry figures, so an organisation is listed at most once for them):
     1. A self-registered organisation awaiting review (PENDING_REVIEW) ...................... Action required
     2. An ACTIVE organisation with no active Organisation Admin (none, or all deactivated) .. Action required
     3. A SUSPENDED organisation ............................................................. Review
     4. A live session of your own account that is not the one making the request ........... Review
     5. Another Super Admin's security-key recovery request, pending and not expired ......... Action required
     6. Another Super Admin's Organisation Admin appointment request, pending, window open .... Action required
   Each item carries its rule as `reason`, so a screen can count or mark a registration awaiting review and a missing
   Organisation Admin separately, though both are Action required. A REJECTED organisation is final and is not listed.
   A recovery request is listed once (lib/keyRecovery.ts requestsToDecide), never your own, and drops out when it is
   decided or, on this page's clock, when it expires.
   An appointment request (T11) is read from the same registry rows (lib/platformAdmin.ts registryAppointments): listed
   once, never your own (another Super Admin decides those; the Action Queue shows them apart, for information, and no
   figure counts them), and it drops out when the registry no longer lists it or, on this page's clock, when its decision
   window closes. It is decided on its organisation's record (#appointments), never here. A registry row without the
   list (a server from before SA-04) leaves that organisation's requests not monitored, never taken as none. A REJECTED
   organisation's requests are not listed either (pre-push audit M4): its rejection is final and approving one is
   refused, so they ask nothing of anyone; nothing decides them for anyone, they lapse when their window closes.

   Nothing is stored: an item is listed while its condition holds and drops out once it no longer does. There are no
   owners, due dates, priorities or statuses of the queue's own, and no write action: every action is taken on its
   existing page through its existing, audited dialog. Customer evidence, facts, assurance records and an organisation's
   own audit content are never read or shown (INV-14, IAM-REQ-024). The queue never refreshes itself, because every
   registry read is an audit record. */
export const REGISTRY = "GET /api/platform/organisations";
export const SESSIONS = "GET /api/sessions";
export const RECOVERY = "GET /api/auth/webauthn/recovery-requests";

export type Org = {
  tenant_id: string; legal_name: string; status: string; created_at: string; entities: unknown[]; admins: unknown[];
  /** SA-04: absent from a server before it (lib/platformAdmin.ts registryAppointments reads it, whatever it holds). */
  pending_appointments?: unknown;
};
export type Session = { session_id: string; created_at: string; expires_at: string; user_agent: string | null; current: boolean };

export type Classification = "ACTION_REQUIRED" | "REVIEW";
export type Category = "tenant" | "staff" | "account";
/** The rule that lists an item: an organisation's condition (lib/registryFigures.ts organisationCondition), another
 *  session of your own account, another Super Admin's key-recovery request, or another Super Admin's Organisation Admin
 *  appointment request. */
export type Reason = OrganisationCondition | "other-session" | "key-recovery" | "appointment-request";
export type QueueItem = {
  key: string;
  reason: Reason;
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
  staff: { label: "Staff access", icon: KeyRound },
  account: { label: "Your account", icon: UserRound },
};
const ORDER: Record<Classification, number> = { ACTION_REQUIRED: 0, REVIEW: 1 };

/** What a refresh checks, as the queue screens say when nothing needs attention: every rule, in the queue's words.
 *  Appointment requests are named only when every organisation's registry row carried them (lib/platformAdmin.ts
 *  appointmentMonitoring "all"): a row without them (a server from before SA-04) is never taken as none awaiting. */
export function queueChecks(q: { appointments: RegistryAppointments<Org> | null }): string {
  const appointments = !!q.appointments && appointmentMonitoring(q.appointments) === "all";
  return "organisation registrations awaiting review, active organisations without an active Organisation Admin, "
    + (appointments ? "Organisation Admin appointment requests awaiting your decision, " : "")
    + "suspended organisations, other sessions on your account and security-key recovery requests awaiting your decision";
}

/** How many of `items` each rule lists. */
export const reasonCount = (items: readonly QueueItem[], reason: Reason) => items.filter((i) => i.reason === reason).length;

/** The appointment requests awaiting your decision, in words for a figure's caption (T11): how many the queue lists, and
 *  whether the registry rows carry them at all (lib/platformAdmin.ts appointmentMonitoring). Where they do not, that is
 *  said, never a count of none. Your own requests are not in it: no figure counts them. */
export function appointmentCount(q: { appointments: RegistryAppointments<Org> | null }, items: readonly QueueItem[]): string {
  if (!q.appointments) return "appointment requests not loaded";
  const monitoring = appointmentMonitoring(q.appointments);
  if (monitoring === "none") return "appointment requests not monitored";
  const n = count(reasonCount(items, "appointment-request"), "appointment request");
  return monitoring === "some" ? `${n} (${count(q.appointments.unmonitored, "organisation")} not monitored)` : n;
}

/* ------------------------------------------------------------------------------------------------------------ rules */
export const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function organisationItems(orgs: Org[]): QueueItem[] {
  const out: QueueItem[] = [];
  const seen = new Set<string>();  // an organisation repeated in the rows is listed once, as the figures count it once
  for (const o of orgs) {
    if (seen.has(o.tenant_id)) continue;
    seen.add(o.tenant_id);
    const condition = organisationCondition(o);
    if (!condition) continue;
    // For an organisation listed for its missing Organisation Admin, the admins it lists are said to be inactive, so a
    // deactivated account is never read as an active administrator.
    const admins = condition !== "no-active-admin" ? String(o.admins.length)
      : o.admins.length ? `${count(o.admins.length, "appointed", "appointed")}, none active` : "None appointed";
    const facts: [string, ReactNode][] = [
      ["Status", <code key="s" className="type-code">{o.status}</code>],
      ["Organisation Admins", admins],
      ["Legal entities", String(o.entities.length)],
      ["Organisation registered", fmtDate(o.created_at, true)],
    ];
    const organisation = { id: o.tenant_id, name: o.legal_name };
    const href = `/organisations/${encodeURIComponent(o.tenant_id)}`;
    if (condition === "pending-review") {
      out.push({
        key: `review:${o.tenant_id}`, reason: condition, classification: "ACTION_REQUIRED", category: "tenant", organisation,
        title: "Organisation registration awaiting review",
        why: "It registered through self-service registration. Its Organisation Admin can sign in but reaches no module until the "
          + "organisation is approved, and nothing approves it automatically.",
        rule: "Organisation status is PENDING_REVIEW.",
        observed: facts, source: REGISTRY,
        action: { label: "Go to organisation record", href,
          hint: "Use Approve or Reject there. Each needs a reason and is recorded as organisation.approved or organisation.rejected." },
      });
    } else if (condition === "no-active-admin") {  // ACTIVE, with no active Organisation Admin (needsAdmin)
      out.push({
        key: `no-admin:${o.tenant_id}`, reason: condition, classification: "ACTION_REQUIRED", category: "tenant", organisation,
        title: "Active organisation without an active Organisation Admin",
        why: "Its people can sign in, but nobody administers the organisation: only an Organisation Admin can appoint its security "
          + "administrators, and only the Super Admin can appoint an Organisation Admin.",
        rule: "Organisation status is ACTIVE and none of its Organisation Admins (role TENANT_OWNER) has an active account: none is "
          + "appointed, or every one is deactivated.",
        observed: facts, source: REGISTRY,
        action: { label: "Go to organisation record", href,
          hint: "Use Appoint Organisation Admin there (the appointee is emailed a single-use enrolment link; recorded as "
            + "organisation.admin_appointed), or reactivate the account of an Organisation Admin it lists." },
      });
    } else {  // "suspended"
      out.push({
        key: `suspended:${o.tenant_id}`, reason: condition, classification: "REVIEW", category: "tenant", organisation,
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
    key: `session:${s.session_id}`, reason: "other-session", classification: "REVIEW", category: "account",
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

/** Other Super Admins' security-key recovery requests that `me` may decide at `now` (lib/keyRecovery.ts
 *  requestsToDecide: each once, never `me`'s own, pending and not expired), each named from the staff directory when it
 *  was read (`names`), else by account ID. */
export function recoveryItems(list: RecoveryList | null, names: StaffName[] | null, me: string | null | undefined, now: number): QueueItem[] {
  return requestsToDecide(list, me, now).map((r) => ({
    key: `recovery:${r.request_id}`, reason: "key-recovery", classification: "ACTION_REQUIRED", category: "staff",
    title: "Security-key recovery request awaiting your decision",
    why: "A Zoiko Super Admin who has lost their security key cannot sign in until another Super Admin approves replacing it. Nothing "
      + "approves it automatically, and it expires if nobody decides it in time.",
    rule: "A recovery request from another Zoiko staff account, still PENDING and not expired (awaiting_decision). Your own requests are "
      + "never listed: another Super Admin decides them.",
    observed: [
      ["Requested by", <span key="w" className="break-words">{requesterLabel(r.actor_id, names)}</span>],
      ["Their reason", <span key="r" className="break-words">“{r.reason}”</span>],
      ["Requested", fmtDate(r.created_at, true)],
      ["Decide by", fmtDate(r.expires_at, true)],
    ],
    source: RECOVERY,
    action: { label: "Go to key recovery", href: "/admin/users#key-recovery",
      hint: "Users & Roles › Your Access › Security-key recovery. Check who is asking by a channel other than Zoiko Assure, then Approve "
        + "with your own security key (you get a one-time code to hand over) or Reject; recorded as auth.recovery_approved or "
        + "auth.recovery_rejected." },
  }));
}

/** Other Super Admins' Organisation Admin appointment requests that the signed-in Super Admin may decide (T11: the
 *  `toDecide` of lib/platformAdmin.ts registryAppointments, from the registry rows: each once, never their own, never a
 *  REJECTED organisation's, its decision window still open), each linking to its organisation's Appointment requests,
 *  where it is approved or rejected through the existing dialog. Who asked is named from the staff directory when it was
 *  read (`names`), else by account ID. */
export function appointmentItems(list: readonly OrganisationAppointment<Org>[], names: StaffName[] | null): QueueItem[] {
  return list.map(({ org, request: r, name, email, requestedAt }) => ({
    key: `appointment:${r.appointment_id}`, reason: "appointment-request", classification: "ACTION_REQUIRED", category: "tenant",
    organisation: { id: org.tenant_id, name: org.legal_name },
    title: "Organisation Admin appointment awaiting your decision",
    why: "Another Super Admin asked to appoint an Organisation Admin to an organisation that already has an active one, so a second "
      + "Super Admin must approve or reject it. Nobody is appointed until then, and the request lapses if nobody decides it in time.",
    rule: "A PENDING appointment request on the registry row (pending_appointments) of an organisation that is not REJECTED, from "
      + "another Super Admin, whose decision window has not closed. Your own requests are never listed here: another Super Admin "
      + "decides them. A rejected organisation's requests are not listed: its rejection is final, so they cannot be approved.",
    observed: [
      ["Appointee", <span key="a" className="break-words">{name || "Name not recorded"}{email && ` (${email})`}</span>],
      ["Requested by", <span key="w" className="break-words">{requesterLabel(r.requested_by, names)}</span>],
      ["Requested", requestedAt ? fmtDate(requestedAt, true) : "Not recorded"],
      ["Decide by", fmtDate(r.expires_at, true)],
    ],
    source: REGISTRY,
    action: { label: "Go to appointment request", href: organisationAppointmentsHref(org.tenant_id),
      hint: "Organisation record › Appointment requests. Confirm, independently of the Super Admin who asked, that this person and "
        + "address are right, then Approve or Reject: either needs a reason and your security key, and is recorded as "
        + "organisation.admin_appointment_approved or organisation.admin_appointment_rejected." },
  }));
}

/** Action required first, then Review; within a classification by organisation name (items about your own account
 *  last), then by key, so the order is stable between refreshes. */
export const byQueueOrder = (a: QueueItem, b: QueueItem) => ORDER[a.classification] - ORDER[b.classification]
  || (a.organisation?.name ?? "￿").localeCompare(b.organisation?.name ?? "￿") || a.key.localeCompare(b.key);

/** What the recovery read gave: the requests, and the staff directory that names who asked (null when not read). */
export type RecoveryLoad = { list: RecoveryList; names: StaffName[] | null };

/** Every item the loaded sources give, in queue order, with recovery and appointment requests judged at `now` for `me`.
 *  A source that did not load contributes nothing. Who asked for an appointment request is named from the staff
 *  directory the recovery read gave, else from `staff` (read for them), else by account ID. */
export function queueItems(orgs: Org[] | null, sessions: Session[] | null, recovery: RecoveryLoad | null = null,
  me: string | null = null, now = 0, staff: StaffName[] | null = null): QueueItem[] {
  return [...(orgs ? organisationItems(orgs) : []),
    ...(orgs ? appointmentItems(registryAppointments(orgs, me, now).toDecide, recovery?.names ?? staff) : []),
    ...(sessions ? sessionItems(sessions) : []),
    ...(recovery ? recoveryItems(recovery.list, recovery.names, me, now) : [])].sort(byQueueOrder);
}

/** The time the registry's appointment requests are judged by (lib/platformAdmin.ts registryAppointments): when the
 *  rows were read or changed, and again just after each listed request's decision window closes, so none is shown, or
 *  counted, as pending past it. It makes no request. `orgs` must keep its identity between reads (the shared snapshot's
 *  rows, not rows built on each render). */
export function useRegistryAppointmentClock(orgs: readonly Org[] | null | undefined): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { setNow(Date.now()); }, [orgs]);
  useEffect(() => {
    const next = nextRegistryAppointmentExpiry(orgs, now);
    if (next === null) return;
    // A timer holds at most 2^31 - 1 ms (about 24.8 days); a window further off is simply checked again then.
    const timer = setTimeout(() => setNow(Date.now()), Math.min(Math.max(next - Date.now(), 0) + 500, 2_147_483_647));
    return () => clearTimeout(timer);
  }, [orgs, now]);
  return now;
}

/* ------------------------------------------------------------------------------------------------------------- data */
type Load = {
  orgs: Org[] | null; sessions: Session[] | null; recovery: RecoveryLoad | null;
  orgError: unknown; sessionError: unknown; recoveryError: unknown;
};

/** UTC, to the second (lib/format.ts), exported here as before for this module's importers. */
export { fmtUtcSeconds };
/** A failed source's reason, in the application's own wording (lib/errors.ts errText): never a raw technical message. */
export const errorText = (e: unknown) => errText(e) || "The request did not complete.";

/** The sources that failed on the latest refresh, by name, with the read each one makes. */
export function failedSources(q: Load): { name: string; source: string; error: unknown }[] {
  return [q.orgError && { name: "Organisation registry", source: REGISTRY, error: q.orgError },
    q.sessionError && { name: "Your sessions", source: SESSIONS, error: q.sessionError },
    q.recoveryError && { name: "Security-key recovery requests", source: RECOVERY, error: q.recoveryError }]
    .filter(Boolean) as { name: string; source: string; error: unknown }[];
}

/** Whether no source has loaded on the latest refresh (nothing at all can be shown). */
export const nothingLoaded = (q: Load) => !q.orgs && !q.sessions && !q.recovery;

export type PlatformQueue = Load & {
  /** The loaded sources' items, in queue order (byQueueOrder). */
  items: QueueItem[];
  /** The appointment requests the registry rows carry, judged on this page's clock for the signed-in Super Admin
   *  (lib/platformAdmin.ts registryAppointments): `toDecide` are the queue's appointment items; `yours` are listed apart,
   *  for information, and counted in no figure. Null while the registry is not loaded. */
  appointments: RegistryAppointments<Org> | null;
  /** A read is in flight: opening the page, Refresh or Retry. */
  loading: boolean;
  /** The first read is in flight and nothing has answered yet. */
  firstLoad: boolean;
  /** Every source loaded on the latest refresh, so `items` is the whole queue. */
  complete: boolean;
  /** When the shared registry snapshot was read, and when your sessions and the recovery requests were (ISO), or null.
   *  They can differ: the registry is read once for every Super Admin screen (FE-04), the other two on each visit. */
  registryReadAt: string | null;
  sessionsReadAt: string | null;
  recoveryReadAt: string | null;
  /** A change made here has updated the registry snapshot since it was read. */
  registryChanged: boolean;
  /** Polite status text for a live region: refresh started, finished or incomplete. */
  announcement: string;
  refresh: () => Promise<void>;
};

/** The queue's three sources, only when asked: on mounting (the registry only if the shared snapshot has none yet) and
 *  on Refresh or Retry (all read again). Never on a timer: the only timers re-read this page's clock when a recovery
 *  request expires (useRecoveryClock) or an appointment request's window closes (useRegistryAppointmentClock); neither
 *  makes a request. */
export function usePlatformQueue(): PlatformQueue {
  const registry = useRegistrySnapshot();
  const { ensure, refresh: readRegistry } = registry;
  // Whose recovery and appointment requests are "your own", never listed as yours to decide (the server leaves your
  // recovery requests out too, and refuses your own appointment decision): the signed-in account's ID.
  const { actorId } = useActor();
  // A failed registry read is shown as before: its items are not listed and the failure is said (failedSources).
  const orgs = registry.error ? null : registry.data;
  const [rec, setRec] = useState<{ recovery: RecoveryLoad | null; recoveryError: unknown; at: string | null }>({ recovery: null, recoveryError: null, at: null });
  const [recoveryLoading, setRecoveryLoading] = useState(true);
  const recSeq = useRef(0);
  /** The recovery requests (and, with one waiting, the names of who asked); undefined when a newer read has started. */
  const readRecovery = useCallback(async (fresh: boolean): Promise<RecoveryLoad | null | undefined> => {
    const mine = ++recSeq.current;
    setRecoveryLoading(true);
    try {
      const { list, names, readAt } = await readRecoveryRequests({ fresh, names: true });
      if (mine !== recSeq.current) return undefined;
      setRec({ recovery: { list, names }, recoveryError: null, at: readAt });
      return { list, names };
    } catch (e) {
      if (mine !== recSeq.current) return undefined;
      setRec({ recovery: null, recoveryError: e, at: null });
      return null;
    } finally {
      if (mine === recSeq.current) setRecoveryLoading(false);
    }
  }, []);
  const recoveryNow = useRecoveryClock(rec.recovery?.list);
  const appointmentsNow = useRegistryAppointmentClock(orgs);
  // Every rule is judged at the later of the two clocks' readings (each is Date.now() when it was taken), so each kind of
  // request drops out when its own window closes and nothing is judged by an older reading.
  const now = Math.max(recoveryNow, appointmentsNow);
  // Who asked for the appointment requests listed as yours to decide: named from the staff directory the recovery read
  // gives when one of its own requests waits, else read once here, only when such an appointment request is listed (never
  // on a timer; not audited). Without it (not read, refused or failed) they are named by account ID, and nothing is held
  // back for it.
  const [staff, setStaff] = useState<StaffName[] | null>(null);
  const staffSeq = useRef(0);
  const readStaff = useCallback(async (fresh: boolean) => {
    const mine = ++staffSeq.current;
    try {
      const rows = await api<unknown>(STAFF_DIRECTORY, fresh ? { fresh: true } : undefined);
      if (mine === staffSeq.current && Array.isArray(rows)) {
        setStaff(rows.filter((r): r is StaffName => !!r && typeof r === "object" && typeof (r as StaffName).actor_id === "string"));
      }
    } catch {
      // Named by account ID instead; an earlier read's names, if any, still stand.
    }
  }, []);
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
  const settle = useCallback(async (orgsRead: Promise<Org[] | null>, verb: string, fresh: boolean) => {
    const [orgs, sessions, recovery] = await Promise.all([orgsRead, readSessions(), readRecovery(fresh)]);
    if (sessions === undefined || recovery === undefined) return;  // a newer refresh has started; its answer wins
    // Names for the appointment requests yours to decide, unless the recovery read already gave the directory.
    if (orgs && !recovery?.names && registryAppointments(orgs, actorId, Date.now()).toDecide.length) void readStaff(fresh);
    setAnnouncement(orgs && sessions && recovery
      ? `Action Queue ${verb} at ${fmtUtcSeconds(new Date().toISOString())}: ${count(queueItems(orgs, sessions, recovery, actorId, Date.now()).length, "item")}.`
      : "The Action Queue could not be fully refreshed. Retry is available.");
  }, [readSessions, readRecovery, readStaff, actorId]);
  const refresh = useCallback(async () => {
    setAnnouncement("Refreshing the Action Queue…");
    await settle(readRegistry(), "refreshed", true);
  }, [readRegistry, settle]);
  // Once per mount. React's development double-invocation re-runs effects on the same instance, so the ref keeps it
  // from reading twice; the shared snapshot is read only if no screen has read it yet (FE-04).
  const started = useRef(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    void settle(ensure(), "loaded", false);
  }, [ensure, settle]);
  const data: Load = { orgs, orgError: registry.error, sessions: own.sessions, sessionError: own.sessionError,
    recovery: rec.recovery, recoveryError: rec.recoveryError };
  const items = useMemo(() => queueItems(orgs, own.sessions, rec.recovery, actorId, now, staff),
    [orgs, own.sessions, rec.recovery, actorId, now, staff]);
  const appointments = useMemo(() => (orgs ? registryAppointments(orgs, actorId, now) : null), [orgs, actorId, now]);
  const loading = registry.loading || sessionsLoading || recoveryLoading;
  const firstLoad = loading && nothingLoaded(data) && !registry.error && !own.sessionError && !rec.recoveryError;
  return { ...data, items, appointments, loading, firstLoad, complete: !!(orgs && own.sessions && rec.recovery), registryReadAt: registry.readAt,
    sessionsReadAt: own.at, recoveryReadAt: rec.at, registryChanged: !!registry.changedAt, announcement, refresh };
}

/** When the queue's sources were read, as both queue screens show it. */
export function QueueReadTimes({ q }: { q: PlatformQueue }) {
  const at = (iso: string | null, pending: boolean) => (iso
    ? <time dateTime={iso} className="font-semibold tabular-nums text-fg-secondary">{fmtUtcSeconds(iso)}</time>
    : <span className="font-semibold text-fg-secondary">{pending ? "reading…" : "not yet"}</span>);
  return (
    <>Registry read: {at(q.registryReadAt, q.loading)}{q.registryReadAt && q.registryChanged && <>, with your changes since</>}
      <span aria-hidden> · </span><span className="sr-only">; </span>your sessions read: {at(q.sessionsReadAt, q.loading)}
      <span aria-hidden> · </span><span className="sr-only">; </span>recovery requests read: {at(q.recoveryReadAt, q.loading)}</>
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
