/* Controlled code sets that the backend accepts as free text without checking (audit FA-29). /dictionary does not
   publish them, so they are taken from the specifications. Forms offer only these values; a stored value outside its
   set is shown as stored and marked, never rewritten. */

/** ZA-DOM-001 §17.1 data classes, each with the specification's example. */
export const DATA_CLASSES: Record<string, string> = {
  PUBLIC_REGULATORY: "Official law/guidance metadata",
  CUSTOMER_INTERNAL: "Entity facts, mappings, workflow state",
  CUSTOMER_CONFIDENTIAL: "Contracts, internal controls, audit findings",
  RESTRICTED_PERSONAL: "Personal/special-category evidence where unavoidable",
  LEGAL_PRIVILEGED: "Material marked legally privileged by customer policy",
  SECURITY_SECRET: "Tokens, keys, raw credentials",
};
export const DATA_CLASS_CODES = Object.keys(DATA_CLASSES);

/** ZA-RUL-001 §14 rule change classes. */
export const RULE_CHANGE_CLASSES = ["EDITORIAL_METADATA", "SOURCE_MAPPING", "EXECUTABLE_NON_OUTCOME", "EXECUTABLE_OUTCOME", "TEMPORAL", "DEPENDENCY", "CORRECTION"];

/** ZA-ARCH-001 §12.1 AI asset registry kinds, in specification order. */
export const AI_ASSET_KINDS = ["MODEL", "FOUNDATION_MODEL", "AI_APPLICATION", "COPILOT", "AGENT", "MULTI_AGENT_SYSTEM", "TOOL", "MCP_SERVER", "KNOWLEDGE_SOURCE", "EVALUATION_SUITE"];

/** A stored code for display: as stored, marked when it is outside its set, and "Not set" when empty. */
export function codeText(code: string | null | undefined, set: readonly string[]): string {
  if (!code) return "Not set";
  return set.includes(code) ? code : `${code} (non-canonical)`;
}

/** codeText in words: a code of the set as `codeLabel` words ("EXECUTABLE_OUTCOME" → "Executable outcome"), while a
 *  value outside the set is still shown exactly as stored and marked, never reworded. Show the stored code beside it
 *  (a title) where people match it to the specification. */
export function codeWords(code: string | null | undefined, set: readonly string[]): string {
  if (!code) return "Not set";
  return set.includes(code) ? codeLabel(code) : `${code} (non-canonical)`;
}

/* ================================================================ codes in words
   The one place that turns a backend code into the words people read (frontend UX audit, 21 Dec 2026, finding 1):
   "DOES_NOT_APPLY" → "Does not apply", "evidence.captured" → "Evidence captured". Display only: API values, filters and
   requests keep the code exactly as the backend sends it, and the interface keeps the code within reach (a status
   pill's tooltip, a copyable reference) so auditors can match it to policies and audit records. */

/** Codes whose plain words would mislead or read badly. Every other code is put into words by `codeLabel` itself. */
const CODE_WORDS: Record<string, string> = {
  PENDING_APPROVAL: "Awaiting approval",
  PENDING_REVIEW: "Awaiting review",
  PENDING_VERIFICATION: "Awaiting verification",
  TSA_PENDING: "Timestamp pending",
  NEVER_RUN: "Never run",
  PASS_WITH_WARNINGS: "Passed with warnings",
  IPE_NOT_REQUIRED: "IPE not required",
  K_OF_N_TESTS: "K of N tests",
  PRIMARY_PLUS_CORROBORATION: "Primary plus corroboration",
  GENERAL_AVAILABILITY: "Generally available",
  PRIVATE_BETA: "Private beta",
  NOT_BINDING: "Not binding",
  NO_SNAPSHOT: "Not assessed",
  PERIOD_AMBIGUOUS: "Period unclear",
  AI_PROPOSED: "Proposed by AI",
  AI_EXTRACTED: "Extracted by AI",
  ZOIKO_ENCODED: "Encoded by Zoiko",
  CUSTOMER_ATTESTED: "Attested by customer",
  OFFICIAL_REUSE_PERMITTED: "Official reuse permitted",
  CONTRACT_THIRD_PARTY: "Contract or third party",
  PRODUCT_SERVICE: "Product or service",
  HUMAN_UPLOAD: "Manual upload",
  SYSTEM_DIRECT: "System extract",
  EXTERNAL_IMPORT: "Imported from tool",
  EXTERNAL_GRC: "External GRC tool",
  EXTERNAL_AUDITOR: "External auditor",
  // Temporal perspectives of a snapshot or read (ZA-TIM-001): which record time it was answered at.
  RECONSTRUCTED_NOW: "Reconstructed with current records",
  AS_OF_RECORD_SEQ: "As of a record cutoff",
  CUSTOM_BITEMPORAL: "Custom valid and record time",
  // A rule draft's authoring mode, as the rule editor names it ("Typed AST (JSON)"); DECISION_TABLE reads as "Decision table".
  AST: "Typed AST",
  // A reason code (REASON_CODES below): "Test fail" would misread the dictionary's "Required decisive test failed".
  TEST_FAIL: "Test failed",
  // Evidence provenance classes (backend engines: P1 strongest, P5 weakest).
  P1_SYSTEM_DIRECT: "System extract (P1)",
  P2_SYSTEM_DERIVED: "Derived from system data (P2)",
  P3_CUSTOMER_ATTESTED: "Attested by customer (P3)",
  P4_MANUAL_UNATTESTED: "Manual, unattested (P4)",
  P5_INFERRED_AI: "Inferred by AI (P5)",
};

/** Words kept in capitals when a code is put into words. */
const ACRONYMS = new Set(["ai", "api", "ast", "csv", "dora", "eu", "gb", "grc", "iam", "ict", "id", "ids", "ipe", "kpi", "mfa", "oidc", "pdf",
  "rls", "scim", "sod", "sso", "tsa", "uk", "url", "us", "utc"]);

/** Whether `text` looks like a backend code (UPPER_SNAKE, dotted.event or a single upper-case word) rather than words.
 *  Two-letter capitals ("OK", "GB") are treated as words already. */
export const isCode = (text: string) =>
  /^[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)+$/.test(text) || (/^[A-Z][A-Z0-9]{2,}$/.test(text));

/** A backend code in words, first word capitalised: "NOT_EVALUATED" → "Not evaluated", "exception.requested" →
 *  "Exception requested", "IPE_VERIFIED" → "IPE verified". Text that is already words is returned unchanged, and an
 *  empty value gives "". Unknown codes are put into words the same way, so nothing new ever reaches people as a raw code.
 *  Reason codes are the exception: they go through `reasonLabel`, which words only the dictionary's own. */
export function codeLabel(code: string | null | undefined): string {
  if (!code) return "";
  const text = String(code).trim();
  if (CODE_WORDS[text]) return CODE_WORDS[text];
  if (!isCode(text)) return text;
  const words = text.split(/[._-]+/).filter(Boolean).map((w) => w.toLowerCase())
    .map((w) => (ACRONYMS.has(w) || /^p\d$/.test(w) ? w.toUpperCase() : w));
  const out = words.join(" ");
  return out ? out[0].toUpperCase() + out.slice(1) : text;
}

/* ================================================================ reason codes
   Why a state was reached: control evaluations, IPE checks and applicability traces record reason codes. Only the codes
   of the backend's controlled dictionary (backend/app/codes.py REASON_CODES and IPE_REASON_CODES, ZA-GLS-001, shown on
   the Controlled Dictionary page) are put into words; lib/codeLabels.test.mjs keeps these lists equal to it. Any other
   code an engine records (EVIDENCE_HISTORY_UNRESOLVED, for one) has no agreed label, so it is shown exactly as recorded.
   The recorded code stays in reach either way, and records, filters and requests keep it exactly as the backend sends it. */

/** backend/app/codes.py REASON_CODES, in its order. */
export const REASON_CODES = [
  "MISSING_REQUIRED_FACT", "FACT_CONFLICT", "FACT_EXPIRED", "SOURCE_UNAVAILABLE", "ACCESS_DENIED", "NOT_COLLECTED",
  "OUTSIDE_RETENTION", "ERASED_BY_POLICY", "UNSUPPORTED_SOURCE", "LOW_PROVENANCE", "POPULATION_INCOMPLETE", "RULE_GAP",
  "CONTENT_CORRECTION_PENDING", "MISSING_EVIDENCE", "STALE_EVIDENCE", "INVALID_EVIDENCE", "TEST_FAIL", "TEST_NOT_RUN",
  "TEST_ERROR", "TEST_INCONCLUSIVE", "COVERAGE_GAP", "SOURCE_CONFLICT", "IPE_FAILED", "IPE_INCONCLUSIVE",
  "MANUAL_EVIDENCE_INSUFFICIENT", "DEGRADATION_RULE", "COMPENSATION_EXPIRED", "CONTROL_NOT_IMPLEMENTED",
  "OBLIGATION_NOT_APPLICABLE", "REQUIRED_CONTROL_NOT_EVALUATED", "OCCURRENCE_MISSED", "OCCURRENCE_PENDING",
] as const;

/** backend/app/codes.py IPE_REASON_CODES, in its order. */
export const IPE_REASON_CODES = [
  "IPE_SCOPE_INSUFFICIENT", "IPE_SNAPSHOT_UNPROVEN", "IPE_CURSOR_INCOMPLETE", "IPE_COUNT_MISMATCH", "IPE_DUPLICATE_KEYS",
  "IPE_REJECTED_RECORDS", "IPE_MAPPING_MISMATCH", "IPE_TRANSFORM_MISMATCH", "IPE_SOURCE_CHECKSUM_MISMATCH",
  "IPE_SOURCE_LIMITATION", "IPE_ZERO_ROWS_UNPROVEN", "IPE_PARTIAL_RUN",
] as const;

const DICTIONARY_REASONS: ReadonlySet<string> = new Set([...REASON_CODES, ...IPE_REASON_CODES]);

/** Whether `code` is a reason code of the backend dictionary: exact, case-sensitive, as the backend checks it. */
export const isDictionaryReason = (code: unknown): code is string => typeof code === "string" && DICTIONARY_REASONS.has(code);

/** A recorded reason code for display: a dictionary reason code in `codeLabel` words ("STALE_EVIDENCE" → "Stale
 *  evidence"), any other value exactly as recorded. Show `reasonTitle` with it, so the recorded code stays in reach. */
export const reasonLabel = (code: string): string => (isDictionaryReason(code) ? codeLabel(code) : code);

/** The tooltip of a reason shown by `reasonLabel`: the recorded code, or why a code is shown as recorded. */
export const reasonTitle = (code: string): string =>
  isDictionaryReason(code) ? `Recorded as ${code}` : `Shown as recorded: “${code}” is not a reason code of the Controlled Dictionary.`;

/** "Meridian Ltd's", "Meridian Global Technologies'": the possessive of a name, without "s's". */
export const possessive = (name: string) => (/s$/i.test(name.trim()) ? `${name.trim()}'` : `${name.trim()}'s`);

/** "1 subject", "3 subjects", "0 subjects": a count with its noun, instead of "subject(s)". */
export const countOf = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
