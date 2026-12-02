/* Recorded history of exceptions, compensations and legal holds, as the backend's append-only governance event tables
   hold it and these routes return it (backend/app/routers/assurance.py and routers/evidence.py, each row passed through
   engines/governance.py event_view):
     GET /exceptions/{exception_id}/events     exception_event      REQUESTED, APPROVED, REJECTED, REVOKED, BASELINE
     GET /compensations/{comp_id}/events       compensation_event   SUBMITTED, APPROVED, REJECTED, REVOKED, BASELINE
     GET /evidence/{evidence_id}/holds/events  legal_hold_event     HOLD_PLACED, HOLD_RELEASED, BASELINE
   The hold route returns the events of every hold on that evidence item; a hold event records its resulting status
   only, not the status before it. Each route is read with the dossier read (read or audit_read) and returns events
   oldest first (record sequence). A BASELINE event was written by migration 0008 from the record's state at migration
   time; event_view labels it (provenance MIGRATION_BASELINE) so it is not read as an action at that time.

   Every row below is one recorded event with only what that event records. Nothing is derived from the record's
   current state, and a value an event does not record (a hold event's previous status) stays absent, never inferred.
   Pure functions, so lib/governanceHistory.test.mjs runs them under Node's built-in test runner. */

export type HistoryKind = "exception" | "compensation" | "hold";

/** One event as the routes return it: the event table's columns plus `provenance` (event_view). */
export type GovernanceEvent = {
  event_id: string; event_type: string; actor_id: string; reason: string | null; record_seq: number; created_at: string;
  provenance?: { kind: string; recorded_by?: string; note?: string };
  // exception_event
  exception_id?: string; from_state?: string | null; to_state?: string; target_type?: string; target_id?: string;
  valid_from?: string; valid_to?: string | null;
  // compensation_event
  compensation_id?: string; from_status?: string | null; to_status?: string; obligation_lineage_id?: string; primary_control_key?: string;
  // legal_hold_event
  hold_id?: string; evidence_id?: string; status?: string; authority?: string;
};

/** A record the event names. `range` is a validity window recorded on the event (formatted by the view); `code` marks
 *  a value that is a key rather than text. */
export type HistoryRef = { label: string; value?: string; code?: boolean; id?: string; href?: string; range?: { from: string; to: string | null } };

export type HistoryRow = {
  id: string; type: string; title: string;
  /** The event's own status change: `from` is null when the event records none. */
  from: string | null; to: string | null;
  actorId: string; reason: string | null;
  /** What the event's `reason` column holds: a compensation proposal records its equivalence rationale there. */
  reasonLabel: string;
  /** Set when a compensation decision's reason is the text of the proposal's rationale (see COMPENSATION_REASON_NOTE). */
  reasonNote: string | null;
  at: string; recordSeq: number; refs: HistoryRef[];
  /** Set on a migration baseline: the server's note on what the row is and is not. */
  baselineNote: string | null;
};

/** engines/governance.py decide_compensation records `reason or c.equivalence_rationale`: a decision sent without a
 *  reason (as the Findings & Actions page sends it) carries the proposal's rationale as its reason. */
export const COMPENSATION_REASON_NOTE =
  "Same text as the proposal's equivalence rationale. The server records that rationale as the reason when a decision is made without one.";

/** The routes, one per kind. `id` is the exception, compensation or evidence id the view was opened for. */
export function historyPath(kind: HistoryKind, id: string): string {
  const k = encodeURIComponent(id);
  return kind === "exception" ? `/exceptions/${k}/events` : kind === "compensation" ? `/compensations/${k}/events` : `/evidence/${k}/holds/events`;
}

/** What each recorded event type is called. A type not listed is shown as the server wrote it. */
export const EVENT_TITLES: Readonly<Record<HistoryKind, Readonly<Record<string, string>>>> = {
  exception: { REQUESTED: "Requested", APPROVED: "Approved", REJECTED: "Rejected", REVOKED: "Revoked", BASELINE: "State at migration" },
  compensation: { SUBMITTED: "Proposed", APPROVED: "Approved", REJECTED: "Rejected", REVOKED: "Revoked", BASELINE: "State at migration" },
  hold: { HOLD_PLACED: "Hold placed", HOLD_RELEASED: "Hold released", BASELINE: "State at migration" },
};

/** The event type a record's history should open with; another first event means its start is not recorded. */
export const FIRST_EVENT: Readonly<Record<HistoryKind, string>> = { exception: "REQUESTED", compensation: "SUBMITTED", hold: "HOLD_PLACED" };

/** How each kind is named in titles and messages. */
export const KIND_LABEL: Readonly<Record<HistoryKind, { title: string; noun: string }>> = {
  exception: { title: "Exception history", noun: "this exception" },
  compensation: { title: "Compensation history", noun: "this compensating control" },
  hold: { title: "Legal hold history", noun: "the legal holds on this evidence item" },
};

/** Ids that are safe to put in a link path as they are. */
const plainId = (v: unknown): v is string => typeof v === "string" && /^[A-Za-z0-9_.-]{1,128}$/.test(v);

function refsOf(kind: HistoryKind, e: GovernanceEvent): HistoryRef[] {
  const out: HistoryRef[] = [];
  if (kind === "exception") {
    if (e.target_type && e.target_id) {
      const t = e.target_type;
      const href = !plainId(e.target_id) ? undefined : t === "OBLIGATION" ? `/obligations/${e.target_id}` : t === "CONTROL" ? `/controls/${e.target_id}` : undefined;
      out.push({ label: t === "OBLIGATION" ? "Obligation" : t === "CONTROL" ? "Control" : t, id: e.target_id, href });
    }
    if (e.valid_from) out.push({ label: "Validity", range: { from: e.valid_from, to: e.valid_to ?? null } });
  } else if (kind === "compensation") {
    if (e.obligation_lineage_id) out.push({ label: "Obligation", id: e.obligation_lineage_id, href: plainId(e.obligation_lineage_id) ? `/obligations/${e.obligation_lineage_id}` : undefined });
    if (e.primary_control_key) out.push({ label: "Primary control", value: e.primary_control_key, code: true });
  } else {
    if (e.hold_id) out.push({ label: "Hold", id: e.hold_id });
    if (e.authority) out.push({ label: "Authority", value: e.authority });
  }
  return out;
}

const textOf = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v : null);

/** The events as timeline rows, in the order the server returned them. The status change is the event's own: an
 *  exception's from_state → to_state, a compensation's from_status → to_status, a hold event's resulting status only. */
export function historyRows(kind: HistoryKind, events: readonly GovernanceEvent[]): HistoryRow[] {
  // The proposal's rationale as its own recorded SUBMITTED event holds it (never the compensation's current record).
  const rationale = kind === "compensation" ? textOf(events.find((e) => e.event_type === "SUBMITTED")?.reason) : null;
  return events.map((e) => {
    const baseline = e.event_type === "BASELINE" || e.provenance?.kind === "MIGRATION_BASELINE";
    const reason = textOf(e.reason);
    const proposal = kind === "compensation" && e.event_type === "SUBMITTED";
    return {
      id: e.event_id,
      type: e.event_type,
      title: EVENT_TITLES[kind][e.event_type] ?? e.event_type,
      from: kind === "exception" ? e.from_state ?? null : kind === "compensation" ? e.from_status ?? null : null,
      to: (kind === "exception" ? e.to_state : kind === "compensation" ? e.to_status : e.status) ?? null,
      actorId: e.actor_id,
      reason,
      reasonLabel: proposal ? "Equivalence rationale" : "Reason",
      reasonNote: kind === "compensation" && !proposal && !baseline && reason !== null && reason === rationale ? COMPENSATION_REASON_NOTE : null,
      at: e.created_at,
      recordSeq: e.record_seq,
      refs: refsOf(kind, e),
      baselineNote: baseline ? e.provenance?.note ?? "Created by migration from the record's state at migration time, not observed as an event." : null,
    };
  });
}

/** True when the history does not open with the record's first event (no request, proposal or placement recorded):
 *  the view then says its history starts at the first recorded event. A baseline counts as a start. For holds the
 *  check is per hold, since one evidence item's history holds every hold on it. */
export function startMissing(kind: HistoryKind, events: readonly GovernanceEvent[]): boolean {
  if (!events.length) return false;
  const opens = (e: GovernanceEvent) => e.event_type === FIRST_EVENT[kind] || e.event_type === "BASELINE";
  if (kind !== "hold") return !opens(events[0]);
  const seen = new Set<string>();
  for (const e of events) {
    const h = e.hold_id ?? "";
    if (seen.has(h)) continue;
    seen.add(h);
    if (!opens(e)) return true;
  }
  return false;
}

/** What the history view shows for a read: a failure is never shown as an empty history (a refusal of access is told
 *  apart by `denied`), nothing is shown as empty before the read answers, and the rows come only from the events. */
export type HistoryView =
  | { state: "denied" } | { state: "error" } | { state: "malformed" } | { state: "loading" } | { state: "idle" } | { state: "empty" }
  | { state: "events"; rows: HistoryRow[]; startMissing: boolean; holdCount: number };

export function historyView(
  kind: HistoryKind, read: { data: readonly GovernanceEvent[] | null; error: unknown; loading: boolean }, denied: (e: unknown) => boolean,
): HistoryView {
  if (read.error) return { state: denied(read.error) ? "denied" : "error" };
  if (!read.data) return { state: read.loading ? "loading" : "idle" };
  if (!Array.isArray(read.data)) return { state: "malformed" };
  if (!read.data.length) return { state: "empty" };
  return {
    state: "events", rows: historyRows(kind, read.data), startMissing: startMissing(kind, read.data),
    holdCount: kind === "hold" ? holdIds(read.data).length : 0,
  };
}

/** The distinct holds an evidence item's hold history covers, in first-seen order. */
export function holdIds(events: readonly GovernanceEvent[]): string[] {
  return [...new Set(events.map((e) => e.hold_id).filter((h): h is string => !!h))];
}
