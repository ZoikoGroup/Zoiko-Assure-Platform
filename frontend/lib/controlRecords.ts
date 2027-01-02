/* One stored control evaluation and one stored test run, as the backend returns them (backend/app/routers/assurance.py):
     GET /control-evaluations/{id}   {evaluation, implementation, definition, subject, policy, test_definitions}
     GET /test-runs/{id}             {test_run, test_definition, policy, implementation, definition, subject}
   both read with the dossier read (read or audit_read), scoped to the control's legal entity; another organisation's
   record is 404. A related record the backend cannot find comes back as {<id field>, missing: true}, never substituted.

   What else is read, and only what it holds:
     - The evaluation's own `inputs` (engines/assurance.py evaluate_control): {tests: [...], deps: {runs, evidence, ...}},
       the exact test results and evidence conditions it was derived from.
     - GET /controls/{id} `evaluations`: the control's 20 most recent stored evaluations, newest first. It says whether a
       later evaluation was recorded, and which of them read a given test run.
     - GET /controls/{id}/state for an evaluation's window: the same derivation made now, at the current record
       watermark, with nothing stored. Its record cutoff differs, so it is compared by state and reason codes only.
     - GET /issues: issues whose source is the evaluation (source_ref_type "ControlEvaluation"). An evaluation that an
       already-open issue covered is linked to it only in the audit trail, which no read returns.

   Nothing here is computed from another record's current state, and nothing missing is filled in. Pure functions, so
   lib/controlRecords.test.mjs runs them under Node's built-in test runner. */

/* ------------------------------------------------------------------ addresses */

/** The evaluation windows the control page offers (its "last N days" choice). */
export const WINDOW_DAYS: readonly number[] = [7, 30, 90, 180];
export const DEFAULT_DAYS = 30;

/** Plain identifiers only, as lib/controlShortcut.ts isPlainId: nothing else is put into a link. */
const PLAIN_ID = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/;
export const plainId = (v: unknown): v is string => typeof v === "string" && PLAIN_ID.test(v) && !v.includes("..");

/** The control page's context carried in addresses: its window (`days`) and the dossier it was opened from (`from`). */
export type ControlContext = { days: number | null; from: string | null };

export function readControlContext(params: { get(name: string): string | null }): ControlContext {
  const raw = params.get("days");
  const days = raw !== null && /^\d{1,3}$/.test(raw) && WINDOW_DAYS.includes(Number(raw)) ? Number(raw) : null;
  const from = params.get("from");
  return { days, from: plainId(from) ? from : null };
}

function query(ctx: ControlContext): string {
  const p = new URLSearchParams();
  if (ctx.from && plainId(ctx.from)) p.set("from", ctx.from);
  if (ctx.days !== null && ctx.days !== DEFAULT_DAYS && WINDOW_DAYS.includes(ctx.days)) p.set("days", String(ctx.days));
  const s = p.toString();
  return s ? `?${s}` : "";
}
const seg = (id: string) => encodeURIComponent(id);

/** The control's page with its window and origin kept. */
export const controlPageHref = (ciId: string, ctx: ControlContext) => `/controls/${seg(ciId)}${query(ctx)}`;
/** One stored evaluation of the control. */
export const evaluationHref = (ciId: string, evaluationId: string, ctx: ControlContext) =>
  `/controls/${seg(ciId)}/evaluations/${seg(evaluationId)}${query(ctx)}`;
/** One stored test run of the control. */
export const testRunHref = (ciId: string, runId: string, ctx: ControlContext) =>
  `/controls/${seg(ciId)}/test-runs/${seg(runId)}${query(ctx)}`;
export const evidenceHref = (id: unknown) => (plainId(id) ? `/evidence/${id}` : null);
export const sourceRunHref = (id: unknown) => (plainId(id) ? `/ipe/${id}` : null);

/* ------------------------------------------------------------------ page state */

export type RecordState = "denied" | "notfound" | "error" | "malformed" | "loading" | "idle" | "ready";

/** What a record page shows for its main read: a refusal and a 404 are told apart from other failures, a failure is
 *  never shown as an empty record, and an answer without the expected record is not shown as one. */
export function recordState(
  read: { data: unknown; error: unknown; loading: boolean },
  is: { denied: (e: unknown) => boolean; notFound: (e: unknown) => boolean },
  valid: (data: unknown) => boolean,
): RecordState {
  if (read.error) return is.denied(read.error) ? "denied" : is.notFound(read.error) ? "notfound" : "error";
  if (read.data === null || read.data === undefined) return read.loading ? "loading" : "idle";
  return valid(read.data) ? "ready" : "malformed";
}

const obj = (v: unknown): v is Record<string, any> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v.length ? v : null);
const bool = (v: unknown): boolean | null => (typeof v === "boolean" ? v : null);
const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

export const isEvaluationRecord = (d: unknown) => obj(d) && obj(d.evaluation) && !!str(d.evaluation.evaluation_id);
export const isTestRunRecord = (d: unknown) => obj(d) && obj(d.test_run) && !!str(d.test_run.test_run_id);

/** A related record the backend reports as not found ({…, missing: true}), or absent. */
export const isMissing = (r: unknown) => !obj(r) || r.missing === true;

/* ------------------------------------------------------------------ an evaluation's recorded inputs */

export type EvaluatedRun = { testRunId: string | null; result: string | null; sourceSystem: string | null; externalStatus: string | null; window: [string, string] | null };
export type EvaluatedEvidence = {
  evidenceId: string | null; condition: string | null; originClass: string | null; ipeResult: string | null;
  validUntil: string | null; historyProblem: string | null;
};
export type TestDefinitionInfo = { sourceClass: string | null; cadenceDays: number | null; criterion: unknown };
export type EvaluatedTest = {
  testDefinitionId: string | null; name: string; required: boolean | null; primary: boolean | null; ipeRequired: boolean | null;
  degradesOnFail: boolean | null; status: string | null; reasonCodes: string[]; runs: EvaluatedRun[]; evidence: EvaluatedEvidence[];
  /** The test definition of the evaluation's policy version, when the response lists it. */
  definition: TestDefinitionInfo | null;
};

/** The tests an evaluation recorded, each with the runs and evidence it read, as recorded. `recorded` is false when the
 *  inputs are not in the form the current evaluator writes; the page then shows them raw instead of guessing. */
export function evaluatedTests(inputs: unknown, definitions: readonly unknown[] = []): { recorded: boolean; tests: EvaluatedTest[] } {
  if (!obj(inputs) || !Array.isArray(inputs.tests)) return { recorded: false, tests: [] };
  const defs = new Map(definitions.filter(obj).map((d) => [d.test_definition_id, d]));
  const tests = inputs.tests.filter(obj).map((t): EvaluatedTest => {
    const d = defs.get(t.test_definition_id);
    return {
      testDefinitionId: str(t.test_definition_id),
      name: str(t.name) ?? str(d?.name) ?? "Unnamed test",
      required: bool(t.required), primary: bool(t.primary), ipeRequired: bool(t.ipe_required), degradesOnFail: bool(t.degrades_on_fail),
      status: str(t.status),
      reasonCodes: strings(t.reason_codes),
      runs: (Array.isArray(t.runs) ? t.runs : []).filter(obj).map((r) => ({
        testRunId: str(r.test_run_id), result: str(r.result), sourceSystem: str(r.source_system), externalStatus: str(r.external_status),
        window: Array.isArray(r.window) && str(r.window[0]) && str(r.window[1]) ? [r.window[0], r.window[1]] : null,
      })),
      evidence: (Array.isArray(t.evidence) ? t.evidence : []).filter(obj).map((e) => ({
        evidenceId: str(e.evidence_id), condition: str(e.condition), originClass: str(e.origin_class), ipeResult: str(e.ipe_result),
        validUntil: str(e.valid_until), historyProblem: str(e.history_problem),
      })),
      definition: d ? { sourceClass: str(d.source_class), cadenceDays: typeof d.cadence_days === "number" ? d.cadence_days : null, criterion: d.criterion ?? null } : null,
    };
  });
  return { recorded: true, tests };
}

/** Flags a test carried when evaluated, in words; a flag the record does not state is left out, never assumed. */
export function testFlags(t: Pick<EvaluatedTest, "required" | "primary" | "ipeRequired" | "degradesOnFail">): string[] {
  return [
    t.required === true ? "required" : t.required === false ? "optional" : null,
    t.primary ? "primary" : null, t.ipeRequired ? "IPE required" : null, t.degradesOnFail ? "degrades on fail" : null,
  ].filter((x): x is string => !!x);
}

/** The test runs an evaluation depended on: `deps.runs` as recorded, else the runs its tests list. */
export function dependedRuns(inputs: unknown): string[] {
  if (!obj(inputs)) return [];
  if (obj(inputs.deps) && Array.isArray(inputs.deps.runs)) return strings(inputs.deps.runs);
  return Array.isArray(inputs.tests) ? inputs.tests.filter(obj).flatMap((t) => (Array.isArray(t.runs) ? t.runs : []).filter(obj).map((r) => str(r.test_run_id)).filter((x): x is string => !!x)) : [];
}

/* ------------------------------------------------------------------ current or historical */

export type RecentEvaluation = { evaluation_id: string; created_at: string; state: string; window_from?: string; window_to?: string; inputs?: unknown; reason_codes?: string[] };

export type Standing =
  | { kind: "latest" }
  | { kind: "superseded"; latest: { evaluationId: string; createdAt: string; state: string } }
  | { kind: "unknown" };

const time = (v: unknown) => (typeof v === "string" ? Date.parse(v) : NaN);

/** Whether this is the control's most recently recorded evaluation, from GET /controls/{id} (newest first). A later
 *  record is named; when the order cannot be told (no list, same instant), nothing is claimed. */
export function recordedStanding(evaluation: { evaluation_id: string; created_at: string }, recent: readonly RecentEvaluation[] | null | undefined): Standing {
  const first = recent?.[0];
  if (!first) return { kind: "unknown" };
  if (first.evaluation_id === evaluation.evaluation_id) return { kind: "latest" };
  const a = time(first.created_at), b = time(evaluation.created_at);
  if (Number.isFinite(a) && Number.isFinite(b) && a > b) return { kind: "superseded", latest: { evaluationId: first.evaluation_id, createdAt: first.created_at, state: first.state } };
  return { kind: "unknown" };
}

export type WindowNow =
  | { kind: "same" | "different"; state: string; reasonCodes: string[]; recordSeq: number | null; storedId: string | null }
  | { kind: "unavailable"; message: string | null };

const sameCodes = (a: readonly string[], b: readonly string[]) => a.length === b.length && [...a].sort().every((x, i) => x === [...b].sort()[i]);

/** The same window derived now (GET /controls/{id}/state), compared with what the evaluation recorded: same or
 *  different state and reason codes. `storedId` is the stored evaluation the server names for the derivation now. */
export function windowNow(evaluation: { state: string; reason_codes?: unknown }, now: unknown): WindowNow {
  if (!obj(now)) return { kind: "unavailable", message: null };
  if (!str(now.state)) return { kind: "unavailable", message: obj(now.configuration_error) ? str(now.configuration_error.message) : null };
  const codes = strings(now.reason_codes);
  const same = now.state === evaluation.state && sameCodes(codes, strings(evaluation.reason_codes));
  const seq = obj(now.record_watermark) && typeof now.record_watermark.record_seq === "number" ? now.record_watermark.record_seq : null;
  return { kind: same ? "same" : "different", state: now.state, reasonCodes: codes, recordSeq: seq, storedId: str(now.evaluation_id) };
}

/** The stored-state query for an evaluation's own window (the backend requires an explicit window). */
export const windowStatePath = (ciId: string, from: string, to: string) =>
  `/controls/${seg(ciId)}/state?${new URLSearchParams({ window_from: from, window_to: to })}`;

/* ------------------------------------------------------------------ test runs */

/** Of the control's recent evaluations, those that depended on this run, newest first as listed. */
export function evaluationsReadingRun(runId: string, recent: readonly RecentEvaluation[] | null | undefined): RecentEvaluation[] {
  return (recent ?? []).filter((e) => dependedRuns(e.inputs).includes(runId));
}

/** The related records a test-run answer names but the backend could not find, in chain order. */
export function missingLinks(d: Record<string, unknown>): string[] {
  const out: string[] = [];
  if (isMissing(d.test_definition)) out.push("test definition");
  if (d.policy !== null && isMissing(d.policy)) out.push("test policy version");
  if (d.implementation !== null && isMissing(d.implementation)) out.push("control implementation");
  return out;
}

/* ------------------------------------------------------------------ findings */

export type IssueRef = { issue_id: string; title: string; issue_type: string; state: string; severity?: string; created_at?: string; source_ref_type?: string; source_ref_id?: string };

/** Issues raised from this evaluation (GET /issues, source_ref_type "ControlEvaluation"). */
export function evaluationFindings(evaluationId: string, issues: readonly IssueRef[] | null | undefined): IssueRef[] {
  return (issues ?? []).filter((i) => i.source_ref_type === "ControlEvaluation" && i.source_ref_id === evaluationId);
}
