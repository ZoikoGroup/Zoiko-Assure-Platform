/* Fact impact preview before a fact is asserted or changed (ZA-APP-001 §16 WF-APP-02 "Impact preview"):
   GET /subjects/{id}/facts/impact (backend/app/routers/applicability.py fact_change_impact; engines/applicability.py
   fact_change_dependents), then, only on the person's explicit confirmation, POST /subjects/{id}/facts (FactIn;
   assert_fact_ep).

   The preview lists dependencies only: the current revisions a write over [valid_from, valid_to) would close, and per
   (subject, obligation definition) scope the published rule versions that need the fact, the evaluations whose frozen
   inputs consumed it in that interval (with their recorded outcomes), the current determination and obligation, and the
   assurance snapshots whose period overlaps. It takes no value, evaluates nothing and predicts no outcome. What a write
   then does is the backend's rule (applicability.reevaluate_for_fact and _derive): every planned scope that has been
   evaluated before is re-evaluated as of today; an ADOPTED determination whose new outcome differs, or is UNCERTAIN, is
   flagged for review (re-attestation) and raises a DETERMINATION_REVIEW issue. Whether an outcome changes is known only
   from the write's own answer (`impact_reevaluations`).

   Pure functions, so lib/factImpact.test.mjs runs them under Node's built-in test runner and checks them against the
   backend source. They decide only what the dialog shows and sends; the backend decides every request. */

/** POST /subjects/{id}/facts: authorize("manage_facts"), organisation-wide (the route resolves no legal entity). */
export const ASSERT_PERMISSION = "manage_facts";
/** GET /subjects/{id}/facts/impact: authorize(*READ, entity=SUBJECT), the fact profile's own read. */
export const PREVIEW_PERMISSION = "read";
/** engines/facts.assert_fact: the change kinds a write accepts. Every kind but CREATE needs a reason. */
export const CHANGE_KINDS = ["CREATE", "PROSPECTIVE_CHANGE", "CORRECTION", "RETROACTIVE_CORRECTION", "WITHDRAWAL", "LATE_ARRIVAL"] as const;
/** FactIn.source_ref max_length. */
export const SOURCE_REF_MAX = 300;
/** engines/facts.REDACTED: the value shown for a fact of a redacted sensitivity. */
export const REDACTED = "••• (redacted)";

/* ------------------------------------------------------------------ response shapes (GET .../facts/impact) */

export type FactRevision = {
  revision_id: string; fact_key: string; value: unknown; valid_from: string; valid_to: string | null;
  provenance_class: string; change_kind: string; record_from_seq: number; record_to_seq: number | null; actor_id: string;
};
export type ImpactScope = {
  subject: { subject_id: string; display_name: string; subject_type: string };
  obligation_definition: { obligation_definition_id: string; key: string; title: string };
  rule_versions: { rule_version_id: string; version: number; valid_from: string | null; valid_to: string | null }[];
  evaluations: { evaluation_id: string; effective_at: string; record_cutoff_seq: number; record_seq: number; trigger: string; recorded_outcome: string; fact_input: Record<string, unknown> }[];
  determination: null | {
    revision_id: string; lineage_id: string; state: string; recorded_outcome: string; evaluation_id: string;
    valid_from: string; valid_to: string | null; needs_review: boolean; rests_on_listed_evaluation: boolean; valid_period_overlaps_change: boolean;
  };
  obligation: null | {
    revision_id: string; lineage_id: string; lifecycle: string; valid_from: string; valid_to: string | null; valid_period_overlaps_change: boolean;
  };
  assurance_snapshots: { snapshot_id: string; obligation_lineage_id: string; period_from: string; period_to: string; record_cutoff_seq: number; state: string }[];
};
export type FactImpact = {
  perspective: { perspective: string; known_seq: number; cell_id: string };
  proposed_change: { subject_id: string; fact_key: string; valid_from: string; valid_to: string | null };
  overlapping_revisions: FactRevision[];
  dependents: ImpactScope[];
  counts: { overlapping_revisions: number; scopes: number; evaluations: number; determinations: number; obligations: number; assurance_snapshots: number };
  note: string;
};

/* ------------------------------------------------------------------ the form */

export type AssertForm = { value: string; validFrom: string; validTo: string; kind: string; reason: string; source: string };
export type AssertProblems = Partial<Record<"value" | "validFrom" | "validTo" | "reason" | "source", string>>;

/** The values this fact takes from a list (yes/no, or its enumeration); null when its value is typed. */
export const valueChoices = (dataType: string, enumDomain: unknown): string[] | null =>
  dataType === "BOOLEAN" ? ["true", "false"] : Array.isArray(enumDomain) ? enumDomain.map(String) : null;

/** A value that is not one of the fact's choices counts as no choice: it is never sent or converted. */
export const chosenValue = (value: string, choices: string[] | null) => (choices && !choices.includes(value) ? "" : value);

/** Whether a fact's data type holds a set of values: the backend's `SET<T>` types (engines/facts.typed_columns:
 *  `t.startswith("SET<")`, a JSON list of strings, e.g. SET<COUNTRY>) and the bare `SET` this form has always accepted.
 *  Any other type, including one that merely starts with the letters SET, is not a set. */
export const isSetType = (dataType: unknown): boolean => typeof dataType === "string" && (dataType === "SET" || dataType.startsWith("SET<"));

/** The value as the request carries it: BOOLEAN, INTEGER and DECIMAL converted, a set type as a list of its
 *  comma-separated members (trimmed, blanks dropped), anything else as typed. */
export function parseValue(dataType: string, chosen: string): unknown {
  if (dataType === "BOOLEAN") return chosen === "true";
  if (dataType === "INTEGER") return parseInt(chosen, 10);
  if (dataType === "DECIMAL") return parseFloat(chosen);
  if (isSetType(dataType)) return chosen.split(",").map((x) => x.trim()).filter(Boolean);
  return chosen;
}

/** A date input's value (YYYY-MM-DD) as the instant the request sends (UTC midnight, as before), or null. */
export function dateToIso(d: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return null;
  const t = new Date(d);
  return Number.isNaN(t.getTime()) ? null : t.toISOString();
}

/** What the write (and the preview) would refuse, checked before either is sent: a value of the fact's type, a valid
 *  start, an end after the start (assert_fact: "Empty/negative valid range prohibited"), a reason for every change kind
 *  but CREATE (assert_fact: "change_reason is mandatory for non-create changes") and a source reference of at most
 *  300 characters (FactIn). */
export function assertProblems(form: AssertForm, dataType: string, choices: string[] | null): AssertProblems {
  const out: AssertProblems = {};
  const chosen = chosenValue(form.value, choices);
  const v = chosen.trim();
  if (choices) { if (!chosen) out.value = "Choose a value."; }
  else if (!v) out.value = "Enter a value.";
  else if (dataType === "INTEGER" && !/^-?\d+$/.test(v)) out.value = "Enter a whole number.";
  else if (dataType === "DECIMAL" && !(/^-?(\d+\.?\d*|\.\d+)$/.test(v) && Number.isFinite(Number(v)))) out.value = "Enter a number.";
  else if (isSetType(dataType) && (parseValue(dataType, v) as string[]).length === 0) out.value = "Enter at least one value.";
  const from = dateToIso(form.validFrom);
  if (!from) out.validFrom = "Enter the date the value is valid from.";
  if (form.validTo) {
    const to = dateToIso(form.validTo);
    if (!to) out.validTo = "Enter a valid date, or leave it empty for an open end.";
    else if (from && to <= from) out.validTo = "Valid to must be after valid from.";
  }
  if (form.kind !== "CREATE" && !form.reason.trim()) out.reason = `A reason is required for a ${form.kind}.`;
  if (form.source.trim().length > SOURCE_REF_MAX) out.source = `At most ${SOURCE_REF_MAX} characters.`;
  return out;
}

export const hasProblems = (p: object) => Object.values(p).some(Boolean);

/** POST /subjects/{id}/facts body (FactIn; unknown fields are refused): exactly its seven fields. The value is converted
 *  exactly as before (parseValue of the chosen value as typed); reason and source reference are trimmed, blank = null. */
export function assertBody(factKey: string, form: AssertForm, dataType: string, choices: string[] | null) {
  return {
    fact_key: factKey, value: parseValue(dataType, chosenValue(form.value, choices)),
    valid_from: dateToIso(form.validFrom), valid_to: form.validTo ? dateToIso(form.validTo) : null,
    change_kind: form.kind, reason: form.reason.trim() || null, source_ref: form.source.trim() || null,
  };
}

/** The preview's query for that body: the same fact and the same valid interval the write would use. */
export function impactQuery(body: { fact_key: string; valid_from: string | null; valid_to: string | null }): string {
  const q = new URLSearchParams({ fact_key: body.fact_key, valid_from: body.valid_from ?? "" });
  if (body.valid_to) q.set("valid_to", body.valid_to);
  return q.toString();
}

/** The proposed value as the person entered it, for the review step. */
export function proposedValueText(value: unknown, kind: string): string {
  if (kind === "WITHDRAWAL") return "Not used: a withdrawal records no value";
  if (Array.isArray(value)) return value.join(", ");
  return String(value);
}

/* ------------------------------------------------------------------ reading the preview */

/** Whether a write re-evaluates the scope (reevaluate_for_fact): only scopes a published rule version needing the fact
 *  plans (fact_impact_plan), and of those only ones evaluated before. A determination rests on an evaluation, so either a
 *  determination or a listed evaluation confirms one exists; otherwise only evaluations outside the interval could, and
 *  the preview does not list those, so it is unknown. */
export type Reevaluation = "yes" | "no" | "unknown";
export function reevaluation(scope: Pick<ImpactScope, "rule_versions" | "determination" | "evaluations">): Reevaluation {
  if (!scope.rule_versions.length) return "no";
  return scope.determination || scope.evaluations.length ? "yes" : "unknown";
}

/** Whether the write may require re-attestation (applicability._derive): an ADOPTED determination is flagged for review
 *  when its re-evaluated outcome differs or is UNCERTAIN. Whether it does is not predicted. */
export type Attestation = "may-require" | "already-flagged" | "none";
export function attestation(scope: Pick<ImpactScope, "rule_versions" | "determination" | "evaluations">): Attestation {
  const det = scope.determination;
  if (!det || det.state !== "ADOPTED") return "none";
  if (det.needs_review) return "already-flagged";
  return reevaluation(scope) === "yes" ? "may-require" : "none";
}

/* ------------------------------------------------------------------ the write's answer */

/** Whether a failed request may still have been carried out: no answer (status 0, or fetch rejected), a timeout (408),
 *  too many requests (429) or a server fault (5xx). Any other answer is definite: nothing was recorded. */
export function outcomeUnknown(e: unknown): boolean {
  if (e instanceof TypeError) return true;
  const s = e && typeof e === "object" && typeof (e as { status?: unknown }).status === "number" ? (e as { status: number }).status : null;
  return s !== null && (s === 0 || s === 408 || s === 429 || s >= 500);
}

const sameInstant = (a: string | null | undefined, b: string | null | undefined) => !!a && !!b && new Date(a).getTime() === new Date(b).getTime();

/** After a write whose answer was lost: the revision it recorded, if the fact's history (GET .../facts/history) shows
 *  one by this person, of this fact and change kind, valid from the same instant and recorded after `afterSeq` (the
 *  record watermark the preview was read at). The route takes no Idempotency-Key, so this is how a retry is avoided. */
export function findRecordedRevision<T extends Pick<FactRevision, "fact_key" | "actor_id" | "change_kind" | "valid_from" | "record_from_seq">>(
  history: readonly T[], want: { factKey: string; actorId: string; changeKind: string; validFrom: string; afterSeq: number },
): T | null {
  const hits = history.filter((r) => r.fact_key === want.factKey && r.actor_id === want.actorId && r.change_kind === want.changeKind
    && r.record_from_seq > want.afterSeq && sameInstant(r.valid_from, want.validFrom));
  return hits.reduce<T | null>((best, r) => (!best || r.record_from_seq > best.record_from_seq ? r : best), null);
}

/** The message after a recorded assertion: the re-evaluations the write ran (its `impact_reevaluations`), or, when the
 *  answer was lost and the revision was confirmed from the history, that those results are not known here. */
export function reevaluationMessage(r: { impact_reevaluations?: unknown } | null | undefined, describe: (detail: unknown) => string): string {
  if (!r || !Array.isArray(r.impact_reevaluations)) {
    return "Fact recorded (confirmed from the revision history; the server's answer did not arrive). The re-evaluation results were in that answer: see the Evaluations for what was re-run.";
  }
  const imp = r.impact_reevaluations as { obligation?: string; outcome?: string; error?: unknown }[];
  const done = imp.filter((x) => !x.error).map((x) => `${x.obligation} → ${x.outcome}`);
  const skipped = imp.filter((x) => x.error).map((x) => `${x.obligation}: ${describe(x.error) || "could not be evaluated"}`);
  return `Fact recorded. Re-evaluated: ${done.join(", ") || "none"}.${skipped.length ? ` Not re-evaluated: ${skipped.join("; ")}` : ""}`;
}
