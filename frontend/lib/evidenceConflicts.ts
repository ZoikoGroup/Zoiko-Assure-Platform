/* Evidence conflicts (ZA-EVD-001 §13) as the backend enforces them: the four /evidence-conflicts routes and their request
   models ConflictIn and ConflictResolveIn (backend/app/routers/evidence.py), and open_evidence_conflict /
   resolve_evidence_conflict (backend/app/engines/governance.py). The lifecycle is OPEN -> RESOLVED only: a conflict
   cannot be withdrawn, cancelled, reopened or edited, and resolving it records a reason and nothing else (no
   authoritative source, successor or disposition code). Nothing here re-evaluates a control.

   Pure functions without imports, so lib/evidenceConflicts.test.mjs runs them under Node's built-in test runner and
   checks them against the backend source. They decide only what this UI offers and sends; the backend decides every
   request, and its refusal is shown. */

/** A row of GET /evidence-conflicts (to_dict of evidence_conflict). */
export type EvidenceConflict = {
  conflict_id: string; tenant_id?: string; member_evidence_ids: string[]; description: string; status: string;
  disposition: string | null; created_at: string;
};

/** A row of GET /evidence-conflicts/{id}/events (governance.event_view), oldest first. `reason` is the description on
 *  OPENED and the disposition on RESOLVED. BASELINE rows were written by migration 0008, not observed. */
export type ConflictEvent = {
  event_id: string; conflict_id: string; tenant_id?: string; event_type: string; status: string; actor_id: string;
  reason: string; member_evidence_ids: string[]; record_seq: number; created_at: string;
  provenance?: { kind: string; recorded_by?: string; note?: string };
};

/** The fields of a GET /evidence row these screens show about a conflict's members. */
export type ConflictEvidence = {
  evidence_id: string; title: string; entity_id: string; condition: string; lifecycle?: string; origin_class: string;
  provenance_class: string; coverage_from: string; coverage_to: string; legal_hold?: boolean;
};

/** The statuses open_evidence_conflict and resolve_evidence_conflict write. */
export const OPEN = "OPEN";
export const RESOLVED = "RESOLVED";

/** POST /evidence-conflicts: authorize("submit_evidence") (Control Owner, Service account). */
export const RAISE_PERMISSION = "submit_evidence";
/** POST /evidence-conflicts/{id}/resolve: authorize("assurance_review", human=True) (CCO, Risk Approver). */
export const RESOLVE_PERMISSION = "assurance_review";
/** The resolve route also requires a named HUMAN principal (INV-01). */
export const RESOLVE_REQUIRES_HUMAN = true;
/** GET /evidence and GET /evidence-conflicts (and its events): DOSSIER_READ, organisation-wide. */
export const LIST_READ_PERMISSIONS: readonly string[] = ["read", "audit_read"];
/** The error code engines/idempotency.py answers (HTTP 409) for a key used with another request. */
export const IDEMPOTENCY_CONFLICT = "idempotency_conflict";

/* ------------------------------------------------------------------ list, counts and filters */

export type StatusFilter = "ALL" | "OPEN" | "RESOLVED";
export const STATUS_FILTERS: readonly StatusFilter[] = ["ALL", "OPEN", "RESOLVED"];
export const isStatusFilter = (v: unknown): v is StatusFilter => typeof v === "string" && (STATUS_FILTERS as readonly string[]).includes(v);

/** How many conflicts each filter shows. ALL counts every row, including a status this UI does not know. */
export function statusCounts(conflicts: readonly Pick<EvidenceConflict, "status">[]): Record<StatusFilter, number> {
  return {
    ALL: conflicts.length,
    OPEN: conflicts.filter((c) => c.status === OPEN).length,
    RESOLVED: conflicts.filter((c) => c.status === RESOLVED).length,
  };
}

/** The conflicts a filter shows, in the order the server listed them (creation order, then conflict ID: the order the
 *  assurance engine reads them in). `evidenceId` keeps only conflicts that name that evidence. Never re-sorted. */
export function filterConflicts<T extends Pick<EvidenceConflict, "status" | "member_evidence_ids">>(
  conflicts: readonly T[], status: StatusFilter, evidenceId?: string | null,
): T[] {
  return conflicts.filter((c) => (status === "ALL" || c.status === status) && (!evidenceId || c.member_evidence_ids.includes(evidenceId)));
}

/** The evidence IDs that are members of an OPEN conflict: control evaluations treat them as CONFLICTING. The evidence
 *  records themselves never change (GET /evidence never reports a CONFLICTING condition). */
export function openMemberIds(conflicts: readonly Pick<EvidenceConflict, "status" | "member_evidence_ids">[]): Set<string> {
  return new Set(conflicts.filter((c) => c.status === OPEN).flatMap((c) => c.member_evidence_ids));
}

/* ------------------------------------------------------------------ requests */

export type RaiseProblems = { members?: string; description?: string };

/** What ConflictIn would refuse (422): no member, a member listed twice, a blank or whitespace-only description. How many
 *  members a conflict needs, and whether they may span legal entities, is not decided by the backend, so not here. */
export function raiseProblems(memberIds: readonly string[], description: string): RaiseProblems {
  const out: RaiseProblems = {};
  const repeated = [...new Set(memberIds.filter((m, i) => memberIds.indexOf(m) !== i))];
  if (!memberIds.length) out.members = "Choose at least one evidence record.";
  else if (repeated.length) out.members = `Each evidence record can be chosen once; listed more than once: ${repeated.join(", ")}.`;
  if (!description.trim()) out.description = "Describe what disagrees. Blank or whitespace-only text is not accepted.";
  return out;
}

export const hasProblems = (p: object) => Object.values(p).some(Boolean);

/** POST /evidence-conflicts body (ConflictIn; unknown fields are refused): exactly these two fields. */
export const openBody = (memberIds: readonly string[], description: string) => ({ member_evidence_ids: [...memberIds], description: description.trim() });

/** What ConflictResolveIn would refuse (422): a blank or whitespace-only reason. */
export const resolveProblem = (reason: string): string | null => (reason.trim() ? null : "Enter a reason. Blank or whitespace-only text is not accepted.");

/** POST /evidence-conflicts/{id}/resolve body (ConflictResolveIn): the reason and nothing else. A successor, authority
 *  or disposition code is refused by the server, so none is ever sent. */
export const resolveBody = (reason: string) => ({ reason: reason.trim() });

/** A new Idempotency-Key for one Raise conflict form: a retry or double click from that form is answered with the
 *  conflict it already raised (API-001 §08). */
export const newRequestKey = () => (typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);

/* ------------------------------------------------------------------ answers */

const statusOf = (e: unknown): number | null => (e && typeof e === "object" && typeof (e as { status?: unknown }).status === "number" ? (e as { status: number }).status : null);
const detailOf = (e: unknown): unknown => (e && typeof e === "object" ? (e as { detail?: unknown }).detail : undefined);

/** Whether a failed request may still have been carried out: no answer (status 0, or fetch rejected), a timeout (408),
 *  too many requests (429) or a server fault (5xx). Any other answer is definite: nothing was recorded. */
export function outcomeUnknown(e: unknown): boolean {
  if (e instanceof TypeError) return true;
  const s = statusOf(e);
  return s !== null && (s === 0 || s === 408 || s === 429 || s >= 500);
}

/** HTTP 409 idempotency_conflict: this form's key was already used with a different request (or that request is still
 *  being processed). */
export function isIdempotencyConflict(e: unknown): boolean {
  const d = detailOf(e);
  return statusOf(e) === 409 && !!d && typeof d === "object" && (d as { error?: unknown }).error === IDEMPOTENCY_CONFLICT;
}

/** Plain text for the refusals of POST /evidence-conflicts this flow explains itself, or null (the shared error text
 *  applies). */
export function raiseRefusalText(e: unknown): string | null {
  if (isIdempotencyConflict(e)) {
    return "This form already sent the server a different request (or one that is still being processed), so nothing new was raised. The conflict list has been read again: check it before raising anything else. To raise a different conflict, close this form and open a new one.";
  }
  if (statusOf(e) === 404) return "One of the chosen evidence records was not found for your organisation, so nothing was raised. Check the selection and try again.";
  return null;
}

/** Plain text for the refusals of POST /evidence-conflicts/{id}/resolve this flow explains itself, or null. */
export function resolveRefusalText(e: unknown): string | null {
  if (statusOf(e) === 409) return "This conflict is no longer OPEN: it has already been resolved, by another reviewer or by an earlier attempt whose answer did not arrive. Nothing more was recorded. The conflict list has been read again.";
  if (statusOf(e) === 404) return "This conflict was not found for your organisation, so nothing was recorded. The conflict list has been read again.";
  return null;
}

/** What a conflict read again after an uncertain or refused resolution shows: gone from the list, still OPEN, RESOLVED
 *  with the reason this person entered as its disposition, or RESOLVED otherwise. */
export function resolutionCheck(conflict: Pick<EvidenceConflict, "status" | "disposition"> | null | undefined, enteredReason: string):
  "missing" | "still-open" | "resolved-as-entered" | "resolved-otherwise" {
  if (!conflict) return "missing";
  if (conflict.status === OPEN) return "still-open";
  return conflict.status === RESOLVED && (conflict.disposition ?? "") === enteredReason.trim() ? "resolved-as-entered" : "resolved-otherwise";
}

/* ------------------------------------------------------------------ history */

/** governance.MIGRATION_BASELINE_EVENT: backfilled by migration 0008, not observed. */
export const BASELINE = "BASELINE";

/** What a history row says happened. */
export function conflictEventTitle(e: Pick<ConflictEvent, "event_type">): string {
  switch (e.event_type) {
    case "OPENED": return "Opened";
    case "RESOLVED": return "Resolved";
    case BASELINE: return "State recorded by migration";
    default: return e.event_type;
  }
}

/** What an event's `reason` is: the description it was opened with, or the disposition it was resolved with. */
export function conflictEventReasonLabel(e: Pick<ConflictEvent, "event_type">): string {
  return e.event_type === "OPENED" ? "Description" : e.event_type === "RESOLVED" ? "Disposition" : "Reason";
}

export const isMigrationBaseline = (e: Pick<ConflictEvent, "event_type" | "provenance">) => e.event_type === BASELINE || e.provenance?.kind === "MIGRATION_BASELINE";

/** The recorded opening and resolution of a conflict (the latest of each), or null where none is recorded. */
export function lifecycleEvents<T extends Pick<ConflictEvent, "event_type">>(events: readonly T[]): { opened: T | null; resolved: T | null } {
  const last = (type: string) => [...events].reverse().find((e) => e.event_type === type) ?? null;
  return { opened: last("OPENED"), resolved: last("RESOLVED") };
}
