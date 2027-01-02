/* Source Integrity (Platform Control Plane, T20): the content releases this deployment distributes and their
   verification, exactly as the backend reports them. Pure (no React, no request of its own), so
   lib/sourceIntegrity.test.mjs checks it in Node against the backend's own source.

   The screen's only two reads, both open to the platform Super Admin since T14 (backend/app/routers/catalog.py
   RELEASE_READER), and nothing else:
   - GET /catalog/releases: every content release, newest first (to_dict(ContentRelease) and its correction flags).
     Listing verifies nothing.
   - GET /catalog/releases/{id}/verify: verifies one release (backend/app/engines/release_verification.py) and answers
     its report: the outcome (VALID, INVALID or UNVERIFIABLE), every check with its reason, and whether trust in the
     signer is established. The backend records a result in its audit trail (content.verify) the first time this
     account sees it and whenever it changes. It runs only when the person asks (createVerifier): never on load, on a
     timer or while rendering.

   The outcome is the backend's, shown as it is. Nothing here derives one: not from the signature (a valid signature
   with no trust anchor is UNVERIFIABLE), and not from the older manifest_hash_ok / signature_ok fields, which say
   nothing about trust. A report whose outcome contradicts its own checks is not shown at all (parseReport). */
import { ApiError, isAccessDenied } from "./errors";
import type { StatusKey } from "./design-tokens";

/* ------------------------------------------------------------------------------------------------ the reads */
export const RELEASES_PATH = "/catalog/releases";
/** The verification read for one release. The ID is encoded, so it can only ever name a release. */
export const verifyPath = (releaseId: string) => `${RELEASES_PATH}/${encodeURIComponent(releaseId)}/verify`;

/* ------------------------------------------------------------------------------------------------ the release */
/** One requirement version a release's signed manifest binds, with the source it rests on (manifest
 *  requirement_versions; present only on releases published since requirement binding). */
export type BoundRequirement = {
  requirement_version_id: string;
  requirement_key: string | null;
  /** Where in the source the requirement sits ("Art. 4"). */
  locator: string | null;
  source_id: string | null;
  /** The source's authoritative reference ("OJ L …"). */
  source_locator: string | null;
  /** SHA-256 of the source's stored content, as signed. */
  source_fingerprint: string | null;
  provision_count: number;
};

/** One rule version the manifest carries. */
export type CarriedRuleVersion = {
  rule_version_id: string;
  ast_sha256: string | null;
  valid_from: string | null;
  valid_to: string | null;
  source_mapping_count: number | null;
};

/** The parts of a signed manifest the screen shows. `readable` is false when the release holds no manifest object
 *  (verification then reports it as malformed). */
export type ManifestView = {
  readable: boolean;
  change_class: string | null;
  golden_vectors: { passed: number; total: number; evaluator_build: string | null } | null;
  reviewers: { role: string; actor: string }[];
  rule_versions: CarriedRuleVersion[];
  /** null: the manifest has no requirement_versions entry (it predates requirement binding). */
  requirements: BoundRequirement[] | null;
  supersedes: string | null;
  rollback_parent: string | null;
};

/** The cross-organisation shadow evaluation counts the platform sees (organisation readers get none). */
export type ShadowSummary = {
  subjects_evaluated: number | null;
  execution_errors: number | null;
  adopted_determination_conflicts: number | null;
  note: string | null;
  completed_at: string | null;
};

/** A content release, as GET /catalog/releases lists it. Optional fields the backend did not send are null or empty,
 *  never filled in. */
export type Release = {
  content_release_id: string;
  label: string;
  status: string | null;
  manifest: ManifestView;
  manifest_hash: string | null;
  signer_key_id: string | null;
  changelog: string | null;
  shadow_summary: ShadowSummary | null;
  released_by: string | null;
  published_at: string | null;
  cell_received_seq: number | null;
  is_correction: boolean;
  corrects_release_id: string | null;
  corrected_by_release_ids: string[];
  correction_reason: string | null;
};

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v.trim() !== "" ? v : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string" && x !== "") : []);

/** An answer the screen cannot use, said as lib/errors.ts says it ("The server's answer couldn't be read"). */
const unreadable = () => new ApiError(0, null, undefined, "GET", "malformed");

function manifestView(m: unknown): ManifestView {
  if (!isObject(m)) {
    return { readable: false, change_class: null, golden_vectors: null, reviewers: [], rule_versions: [], requirements: null, supersedes: null, rollback_parent: null };
  }
  const g = isObject(m.golden_vector_result) ? m.golden_vector_result : null;
  const passed = num(g?.passed), total = num(g?.total);
  return {
    readable: true,
    change_class: str(m.change_class),
    golden_vectors: passed !== null && total !== null ? { passed, total, evaluator_build: str(g?.evaluator_build) } : null,
    reviewers: isObject(m.reviewers)
      ? Object.entries(m.reviewers).flatMap(([role, actor]) => (str(actor) ? [{ role, actor: actor as string }] : []))
      : [],
    rule_versions: (Array.isArray(m.rule_versions) ? m.rule_versions : []).flatMap((r) => {
      if (!isObject(r) || !str(r.rule_version_id)) return [];
      return [{
        rule_version_id: r.rule_version_id as string, ast_sha256: str(r.ast_sha256), valid_from: str(r.valid_from),
        valid_to: str(r.valid_to), source_mapping_count: Array.isArray(r.source_mappings) ? r.source_mappings.length : null,
      }];
    }),
    requirements: Array.isArray(m.requirement_versions)
      ? m.requirement_versions.flatMap((q) => {
        if (!isObject(q) || !str(q.requirement_version_id)) return [];
        return [{
          requirement_version_id: q.requirement_version_id as string, requirement_key: str(q.requirement_key), locator: str(q.locator),
          source_id: str(q.source_id), source_locator: str(q.source_locator), source_fingerprint: str(q.source_fingerprint),
          provision_count: Array.isArray(q.provision_ids) ? q.provision_ids.length : 0,
        }];
      })
      : null,
    supersedes: str(m.supersedes),
    rollback_parent: str(m.rollback_parent),
  };
}

function shadowSummary(s: unknown): ShadowSummary | null {
  if (!isObject(s)) return null;
  return {
    subjects_evaluated: num(s.subjects_evaluated), execution_errors: num(s.execution_errors),
    adopted_determination_conflicts: num(s.adopted_determination_conflicts), note: str(s.note), completed_at: str(s.completed_at),
  };
}

/** The releases in a GET /catalog/releases answer. Throws an unreadable-answer ApiError for anything but a list of
 *  releases that each have an ID and a label: a list missing a release must never be shown as complete. */
export function parseReleases(body: unknown): Release[] {
  if (!Array.isArray(body)) throw unreadable();
  return body.map((r) => {
    if (!isObject(r) || !str(r.content_release_id) || typeof r.label !== "string") throw unreadable();
    const correction = isObject(r.correction) ? r.correction : null;
    return {
      content_release_id: r.content_release_id as string,
      label: r.label,
      status: str(r.status),
      manifest: manifestView(r.manifest),
      manifest_hash: str(r.manifest_hash),
      signer_key_id: str(r.signer_key_id),
      changelog: str(r.changelog),
      shadow_summary: shadowSummary(r.shadow_summary),
      released_by: str(r.released_by),
      published_at: str(r.published_at),
      cell_received_seq: num(r.cell_received_seq),
      is_correction: r.is_correction === true,
      corrects_release_id: str(r.corrects_release_id) ?? str(r.correction_of_release_id),
      corrected_by_release_ids: strings(r.corrected_by_release_ids),
      correction_reason: str(correction?.reason),
    };
  });
}

/* ------------------------------------------------------------------------------------- the verification report */
export const OUTCOMES = ["VALID", "INVALID", "UNVERIFIABLE"] as const;
export type Outcome = (typeof OUTCOMES)[number];
export const CHECK_STATUSES = ["PASS", "FAIL", "UNVERIFIABLE"] as const;

/** One check of a verification: what was checked (`dimension`, `check`), its status and the backend's reason. `ids`
 *  holds the record identifiers and hashes it names (rule_version_id, source_id, recorded/recomputed …), as sent. */
export type ReportCheck = { dimension: string; check: string; status: string; message: string; ids: [string, string][] };

export type VerificationReport = {
  content_release_id: string;
  label: string | null;
  verifier_version: string | null;
  outcome: Outcome;
  /** INTACT (no integrity check failed) or ALTERED. */
  integrity: string | null;
  signature: { status: string | null; algorithm: string | null; key_id: string | null; verification_key_id: string | null; key_purpose: string | null };
  trust: { status: string | null; reason: string | null; required_decisions: string[]; references: string[] };
  manifest_hash: string | null;
  checks: ReportCheck[];
  summary: { pass: number; fail: number; unverifiable: number };
};

/** A report that says something its own checks contradict. Never shown: the person is told it could not be used. */
export class InconsistentReport extends Error {
  constructor() {
    super("The verification report contradicts its own checks, so it is not shown. Try again; if it keeps happening, report it.");
    this.name = "InconsistentReport";
  }
}

/** The backend's rule (release_verification.outcome_of): INVALID if any check failed, otherwise UNVERIFIABLE if any
 *  could not be decided, otherwise VALID. Used only to refuse a report that contradicts itself, never to decide one. */
function expectedOutcome(checks: ReportCheck[]): Outcome | null {
  if (checks.some((c) => !(CHECK_STATUSES as readonly string[]).includes(c.status))) return null;  // a status this screen does not know
  if (checks.some((c) => c.status === "FAIL")) return "INVALID";
  if (checks.some((c) => c.status === "UNVERIFIABLE")) return "UNVERIFIABLE";
  return "VALID";
}

const CHECK_FIELDS = new Set(["dimension", "check", "status", "message"]);

/** The report in a GET /catalog/releases/{id}/verify answer for `releaseId`. Throws an unreadable-answer ApiError for
 *  an answer that is not a report of that release with a known outcome, and InconsistentReport for one whose outcome its
 *  own checks contradict (above all a VALID with an undecided or failed check, or with trust not established). */
export function parseReport(body: unknown, releaseId: string): VerificationReport {
  if (!isObject(body) || body.content_release_id !== releaseId) throw unreadable();
  const outcome = body.outcome;
  if (typeof outcome !== "string" || !(OUTCOMES as readonly string[]).includes(outcome)) throw unreadable();
  if (!Array.isArray(body.checks)) throw unreadable();
  const checks: ReportCheck[] = body.checks.map((c) => {
    if (!isObject(c) || typeof c.check !== "string" || typeof c.status !== "string") throw unreadable();
    return {
      dimension: typeof c.dimension === "string" ? c.dimension : "",
      check: c.check,
      status: c.status,
      message: typeof c.message === "string" ? c.message : "",
      ids: Object.entries(c).flatMap(([k, v]) => (!CHECK_FIELDS.has(k) && (typeof v === "string" || typeof v === "number") ? [[k, String(v)] as [string, string]] : [])),
    };
  });
  const sig = isObject(body.signature) ? body.signature : {};
  const trust = isObject(body.trust) ? body.trust : {};
  const s = isObject(body.summary) ? body.summary : null;
  const counted = (status: string) => checks.filter((c) => c.status === status).length;
  const report: VerificationReport = {
    content_release_id: releaseId,
    label: str(body.label),
    verifier_version: str(body.verifier_version),
    outcome: outcome as Outcome,
    integrity: str(body.integrity),
    signature: { status: str(sig.status), algorithm: str(sig.algorithm), key_id: str(sig.key_id), verification_key_id: str(sig.verification_key_id), key_purpose: str(sig.key_purpose) },
    trust: { status: str(trust.status), reason: str(trust.reason), required_decisions: strings(trust.required_decisions), references: strings(trust.references) },
    manifest_hash: str(body.manifest_hash),
    checks,
    // The backend's own counts; only an answer without them is counted here, from the checks it sent.
    summary: {
      pass: num(s?.pass) ?? counted("PASS"), fail: num(s?.fail) ?? counted("FAIL"), unverifiable: num(s?.unverifiable) ?? counted("UNVERIFIABLE"),
    },
  };
  const expected = expectedOutcome(checks);
  if (expected !== null ? expected !== report.outcome : report.outcome === "VALID") throw new InconsistentReport();
  if (report.outcome === "VALID" && report.trust.status === "NOT_ESTABLISHED") throw new InconsistentReport();
  return report;
}

/* ---------------------------------------------------------------------------------------------- vocabulary */
/** One value of a vocabulary: its words, its visual family (lib/design-tokens STATUSES) and a one-sentence meaning. */
export type Term = { label: string; tone: StatusKey; meaning: string };

/** The three outcomes, each in its own family: UNVERIFIABLE is "needs review", never "critical" like INVALID. */
export const OUTCOME: Record<Outcome, Term & { rank: number }> = {
  INVALID: { rank: 0, label: "Invalid", tone: "critical",
    meaning: "At least one check failed: the release, its signature or something it binds does not match what was signed." },
  UNVERIFIABLE: { rank: 1, label: "Unverifiable", tone: "warning",
    meaning: "No check failed, but at least one could not be decided, such as trust in the signing key. Not a failure, and not a valid result." },
  VALID: { rank: 2, label: "Valid", tone: "verified", meaning: "Every check passed, trust in the signing key included." },
};

export const CHECK_STATUS: Record<string, Term> = {
  PASS: { label: "Pass", tone: "verified", meaning: "The check found what was signed." },
  FAIL: { label: "Fail", tone: "critical", meaning: "The check found something that does not match what was signed." },
  UNVERIFIABLE: { label: "Undecided", tone: "warning", meaning: "The check could not be decided either way." },
};

export const INTEGRITY: Record<string, Term> = {
  INTACT: { label: "Intact", tone: "verified", meaning: "No integrity check failed. Checks that could not be decided are listed with the checks." },
  ALTERED: { label: "Altered", tone: "critical", meaning: "An integrity check failed: the manifest or a record it binds is not what was signed." },
};

export const SIGNATURE_STATUS: Record<string, Term> = {
  VALID: { label: "Valid", tone: "verified",
    meaning: "The signature verifies over the exact signed manifest with this cell's key. On its own this does not establish trust in the signer." },
  INVALID: { label: "Did not verify", tone: "critical", meaning: "The signature does not verify over the signed manifest." },
  MISSING: { label: "Missing", tone: "critical", meaning: "The release carries no signature." },
  MALFORMED: { label: "Malformed", tone: "critical", meaning: "The recorded signature is not a well-formed signature." },
  UNSUPPORTED_ALGORITHM: { label: "Unsupported algorithm", tone: "warning", meaning: "The release names a signature algorithm this verifier does not implement." },
  KEY_UNAVAILABLE: { label: "Key unavailable", tone: "warning", meaning: "No verification key for the signer is available to this cell." },
};

export const TRUST_STATUS: Record<string, Term> = {
  NOT_ESTABLISHED: { label: "Not established", tone: "warning",
    meaning: "No trust anchor for content-release signatures exists, so a valid signature shows only that this cell's key signed the manifest." },
};

export const KEY_PURPOSE: Record<string, string> = {
  CELL_KEY_NOT_PURPOSE_SEPARATED: "This cell's single mixed-purpose key, not a dedicated content-release key",
};

export const DIMENSIONS = ["integrity", "signature", "trust"] as const;
export const DIMENSION_LABEL: Record<string, string> = { integrity: "Integrity", signature: "Signature", trust: "Trust in the signer" };

/** A backend code in words ("EXECUTABLE_OUTCOME" → "Executable outcome"), for codes without a term of their own. */
export const codeLabel = (code: string) => {
  const words = code.replace(/[_-]+/g, " ").trim().toLowerCase();
  return words ? words[0].toUpperCase() + words.slice(1) : code;
};

/** The term for `code` in `terms`, or the code itself in words, marked as not evaluated by this screen. */
export const termOf = (terms: Record<string, Term>, code: string | null): Term | null =>
  code === null ? null : terms[code] ?? { label: codeLabel(code), tone: "unknown", meaning: `Reported as ${code}.` };

/** Why a report's outcome is what it is, in the backend's own words: the failed checks first, then the undecided ones.
 *  Empty for VALID. */
export function outcomeReasons(report: VerificationReport): ReportCheck[] {
  return [...report.checks.filter((c) => c.status === "FAIL"), ...report.checks.filter((c) => c.status === "UNVERIFIABLE")];
}

/* -------------------------------------------------------------------------------- the screen's list state */
/** What the release list shows:
 *  - loading: nothing read yet (the first read is under way);
 *  - denied: the server refused this account the list (lib/errors.ts isAccessDenied); nothing else is shown;
 *  - error: the list could not be read, and none is shown;
 *  - empty: the read succeeded and lists no release;
 *  - list: the releases;
 *  - stale: the releases from the last successful read, beside why the latest read failed (a failure for now). */
export type ListView = "loading" | "denied" | "error" | "empty" | "list" | "stale";

export function listView({ releases, error }: { releases: Release[] | null; error: unknown }): ListView {
  if (releases) return error ? "stale" : releases.length === 0 ? "empty" : "list";
  if (error) return isAccessDenied(error) ? "denied" : "error";
  return "loading";
}

/* -------------------------------------------------------------------------------------------- verification */
/** One verification run on this page: its answer, or why there is none. `at` is when this browser received it (the
 *  report carries no time of its own). Runs are kept only while the page is open. */
export type Run = { seq: number; releaseId: string; label: string; at: string }
  & ({ ok: true; report: VerificationReport } | { ok: false; error: unknown });

export type VerifierState = {
  /** The releases being verified now. */
  running: ReadonlySet<string>;
  /** Each release's latest finished run. */
  latest: ReadonlyMap<string, Run>;
  /** Every finished run, newest first. */
  runs: readonly Run[];
};

export const NO_RUNS: VerifierState = { running: new Set(), latest: new Map(), runs: [] };

export type Verifier = {
  readonly state: VerifierState;
  /** Verifies `releaseId` (shown as `label`) unless it is already being verified, and says whether a request was sent.
   *  Called only from a person's click. */
  verify: (releaseId: string, label: string) => boolean;
  /** Stops reporting: answers that arrive later are dropped (the page closed, or another account signed in). */
  close: () => void;
};

/** The verification of releases for one page and account. `request` sends the read (verifyPath) and answers its body;
 *  `onChange` receives every new state. Nothing is requested until verify() is called, and a release already being
 *  verified is not requested again until its answer arrives (a repeated click does nothing). */
export function createVerifier(request: (releaseId: string) => Promise<unknown>, onChange: (s: VerifierState) => void,
  now: () => string = () => new Date().toISOString()): Verifier {
  let state = NO_RUNS;
  let seq = 0;
  let closed = false;
  const set = (next: VerifierState) => { state = next; if (!closed) onChange(next); };
  const finish = (releaseId: string, label: string, outcome: { ok: true; report: VerificationReport } | { ok: false; error: unknown }) => {
    if (closed) return;
    const run = { seq: ++seq, releaseId, label, at: now(), ...outcome } as Run;
    const running = new Set(state.running);
    running.delete(releaseId);
    set({ running, latest: new Map(state.latest).set(releaseId, run), runs: [run, ...state.runs] });
  };
  return {
    get state() { return state; },
    verify(releaseId, label) {
      if (closed || state.running.has(releaseId)) return false;
      set({ ...state, running: new Set(state.running).add(releaseId) });
      let sent: Promise<unknown>;
      try { sent = request(releaseId); } catch (e) { sent = Promise.reject(e); }
      sent.then(
        (body) => {
          let report: VerificationReport;
          try { report = parseReport(body, releaseId); } catch (error) { finish(releaseId, label, { ok: false, error }); return; }
          finish(releaseId, label, { ok: true, report });
        },
        (error: unknown) => finish(releaseId, label, { ok: false, error }),
      );
      return true;
    },
    close() { closed = true; },
  };
}

/** A release's verification as the screen shows it: being verified, its latest result, a run that got no usable
 *  answer, or not verified on this page. */
export type ReleaseVerification =
  | { kind: "running"; last: Run | null }
  | { kind: "result"; run: Run & { ok: true } }
  | { kind: "failed"; run: Run & { ok: false } }
  | { kind: "none" };

export function verificationOf(state: VerifierState, releaseId: string): ReleaseVerification {
  const last = state.latest.get(releaseId) ?? null;
  if (state.running.has(releaseId)) return { kind: "running", last };
  if (!last) return { kind: "none" };
  return last.ok ? { kind: "result", run: last } : { kind: "failed", run: last };
}

/** Sort rank of a release's verification (most urgent first): invalid, could not be checked, unverifiable, valid, being
 *  verified, not verified on this page. */
export function verificationRank(v: ReleaseVerification): number {
  if (v.kind === "result") return v.run.report.outcome === "INVALID" ? 0 : v.run.report.outcome === "UNVERIFIABLE" ? 2 : 3;
  return v.kind === "failed" ? 1 : v.kind === "running" ? 4 : 5;
}
