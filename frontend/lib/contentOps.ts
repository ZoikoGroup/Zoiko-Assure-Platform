/* Content operations over the regulatory catalog: requirement versions and their provisions, obligation definitions
   and the explicit provision links between them, as backend/app/routers/catalog.py and engines/catalog.py define them.

   Who may do what (the backend's guards; nothing here widens or narrows them):
     read      GET /catalog/requirements, /requirements/{id}, /{id}/history, /{id}/trace, /obligation-definitions,
               /obligation-definitions/{id}, /{id}/trace, /instruments, /sources: the dossier read ("read" or
               "audit_read") or any content role.
     author    POST /catalog/requirements, PUT /catalog/provisions/{id}, POST /catalog/obligation-definitions,
               POST …/obligation-definitions/{id}/links and …/links/{provision_id}/remove: "content_author", Zoiko
               platform staff only (an organization principal is refused whatever roles it holds).
     verify    POST /catalog/requirements/{id}/verify: "content_legal_review", a named human, platform staff only.
     check     GET /catalog/traceability/validation: a content role.
   Organizations therefore read the catalog; Zoiko content operations author, verify and link it.

   None of these writes takes an Idempotency-Key. After an answer that never arrived, the record is read again and the
   outcome is decided from what is recorded, by the same identity rules the backend applies (a requirement version is
   the same version when its key, source snapshot, locator and effective date match; a definition key is unique; a link
   is a provision ID in the definition's list). Pure functions, so lib/contentOps.test.mjs runs them under Node's
   built-in test runner. */

export const LIFECYCLES = ["DISCOVERED", "INGESTED", "CLASSIFIED", "AI_EXTRACTED", "REVIEW_REQUIRED", "VERIFIED", "PUBLISHED", "SUPERSEDED", "WITHDRAWN"] as const;
/** Requirement origins the catalog writes (engines/catalog.py create_version callers). */
export const ORIGINS = ["ZOIKO_ENCODED", "AI_PROPOSED"] as const;
export const SUBJECT_TYPES = ["AI_ASSET", "BUSINESS_UNIT", "CONTRACT_THIRD_PARTY", "ENVIRONMENT", "LEGAL_ENTITY", "PRODUCT_SERVICE", "REGULATED_ACTIVITY"] as const;
export const SCHEDULE_KINDS = ["CONTINUOUS", "EVENT_TRIGGERED", "RECURRING"] as const;
export const COVERAGE_MODES = ["ENCODED", "MONITORING_ONLY", "NOT_COVERED", "RETIRED"] as const;
/** Content a definition may link: human-controlled and release-eligible. */
export const LINKABLE = ["REVIEW_REQUIRED", "VERIFIED", "PUBLISHED"] as const;
/** Provisions that can still be edited (and only while their requirement version is REVIEW_REQUIRED). */
export const EDITABLE_PROVISION = ["AI_EXTRACTED", "REVIEW_REQUIRED"] as const;
/** Source lifecycles that can ground new requirement content. */
export const DERIVABLE_SOURCE = ["CLASSIFIED", "AI_EXTRACTED", "REVIEW_REQUIRED", "VERIFIED", "PUBLISHED"] as const;
export const UNREVIEWED = "TBD_BY_REVIEWER";
export const AUTHOR = "content_author";
export const LEGAL_REVIEW = "content_legal_review";
export const CONTENT_READERS = ["content_author", "content_peer_review", "content_legal_review", "content_release"] as const;
export const PROVISION_FIELDS = ["duty_bearer", "modality", "action", "regulated_object", "timing", "normalized_meaning", "evidence_expectation"] as const;

const has = <T extends string>(list: readonly T[], v: unknown): v is T => typeof v === "string" && (list as readonly string[]).includes(v);
const PLAIN_ID = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/;
export const plainId = (v: unknown): v is string => typeof v === "string" && PLAIN_ID.test(v) && !v.includes("..");

/* ------------------------------------------------------------------ list context and addresses */

export const VIEWS = ["requirements", "definitions", "catalog", "link-check"] as const;
export type View = (typeof VIEWS)[number];
/** What the catalog lists show, kept in the address so record pages can return to it. Only listed values are read. */
export type ListContext = { view: View; lifecycle: string | null; origin: string | null; jurisdiction: string | null; instrument: string | null };
const JURISDICTION = /^[A-Za-z0-9_-]{2,32}$/;
const INSTRUMENT = /^[A-Za-z0-9_.:/ -]{1,120}$/;

export function readListContext(params: { get(name: string): string | null }): ListContext {
  const view = params.get("view");
  const j = params.get("jurisdiction"), i = params.get("instrument");
  return {
    view: has(VIEWS, view) ? view : "requirements",
    lifecycle: has(LIFECYCLES, params.get("lifecycle")) ? params.get("lifecycle") : null,
    origin: has(ORIGINS, params.get("origin")) ? params.get("origin") : null,
    jurisdiction: j && JURISDICTION.test(j) ? j : null,
    instrument: i && INSTRUMENT.test(i) ? i : null,
  };
}

/** The list context as query parameters (the default view and empty filters left out). */
export function listParams(ctx: ListContext): URLSearchParams {
  const p = new URLSearchParams();
  if (ctx.view !== "requirements") p.set("view", ctx.view);
  for (const k of ["lifecycle", "origin", "jurisdiction", "instrument"] as const) if (ctx[k]) p.set(k, ctx[k] as string);
  return p;
}
const withQuery = (path: string, p: URLSearchParams) => (p.toString() ? `${path}?${p}` : path);

/** Where the lists live: the Regulatory Library tab for organization users, Sources & Provisions for Zoiko staff. */
export function listHref(persona: string, ctx: ListContext): string {
  const p = listParams(ctx);
  if (persona === "tenant") return `/regulatory-library?${new URLSearchParams([["tab", "requirements"], ...p])}`;
  return withQuery("/sources", p);
}
export const requirementHref = (id: string, ctx: ListContext) => withQuery(`/sources/requirements/${encodeURIComponent(id)}`, listParams(ctx));
export const definitionHref = (id: string, ctx: ListContext) => withQuery(`/sources/obligation-definitions/${encodeURIComponent(id)}`, listParams(ctx));

/** GET /catalog/requirements with the list's filters (the route's own typed parameters) and an optional cursor. */
export function requirementsPath(ctx: Pick<ListContext, "lifecycle" | "origin" | "jurisdiction" | "instrument">, cursor?: string | null, limit = 50): string {
  const p = new URLSearchParams();
  for (const k of ["lifecycle", "origin", "jurisdiction", "instrument"] as const) if (ctx[k]) p.set(k, ctx[k] as string);
  p.set("limit", String(limit));
  if (cursor) p.set("cursor", cursor);
  return `/catalog/requirements?${p}`;
}

/* ------------------------------------------------------------------ traceability coverage */

type DefinitionLike = { obligation_definition_id: string; key: string; title?: string; provisions?: { provision_id: string; requirement_version_id: string }[] };

/** Per requirement version, the provisions that obligation definitions link (from GET /catalog/obligation-definitions,
 *  whose `provisions` are each definition's linked provisions), and the definitions linking it. */
export function linkIndex(definitions: readonly DefinitionLike[] | null | undefined) {
  const provisions = new Map<string, Set<string>>();
  const defs = new Map<string, { id: string; key: string }[]>();
  for (const d of definitions ?? []) {
    for (const p of d.provisions ?? []) {
      if (!p || typeof p.requirement_version_id !== "string") continue;
      provisions.set(p.requirement_version_id, (provisions.get(p.requirement_version_id) ?? new Set()).add(p.provision_id));
      const list = defs.get(p.requirement_version_id) ?? [];
      if (!list.some((x) => x.id === d.obligation_definition_id)) list.push({ id: d.obligation_definition_id, key: d.key });
      defs.set(p.requirement_version_id, list);
    }
  }
  return { provisions, defs };
}

export type Coverage = { linked: number; total: number; kind: "none" | "partial" | "full" | "no_provisions" };
/** How many of a requirement version's provisions some obligation definition links. */
export function coverageOf(rv: { requirement_version_id: string; provision_count?: number }, index: ReturnType<typeof linkIndex>): Coverage {
  const total = typeof rv.provision_count === "number" ? rv.provision_count : 0;
  const linked = index.provisions.get(rv.requirement_version_id)?.size ?? 0;
  return { linked, total, kind: total === 0 ? "no_provisions" : linked === 0 ? "none" : linked >= total ? "full" : "partial" };
}

/* ------------------------------------------------------------------ what can be done now */

/** A provision can be encoded while it and its requirement version are under review (engines/catalog.py revise_provision). */
export const canEncode = (p: { lifecycle: string }, rv: { lifecycle: string }) => has(EDITABLE_PROVISION, p.lifecycle) && rv.lifecycle === "REVIEW_REQUIRED";

/** Why verification would be refused, by the checks engines/catalog.py verify makes (the backend still decides). */
export function verifyBlockers(rv: { lifecycle: string; provisions?: { provision_id: string; lifecycle: string; duty_bearer?: string; regulated_object?: string }[]; source?: { lifecycle?: string; fingerprint?: string | null; locator?: string | null } | null }): string[] {
  const out: string[] = [];
  if (rv.lifecycle !== "REVIEW_REQUIRED") out.push(`It is ${rv.lifecycle}; only a REVIEW_REQUIRED version can be verified.`);
  const provs = rv.provisions ?? [];
  if (!provs.length) out.push("It has no provisions; a version is verified with its atomic provisions.");
  const open = provs.filter((p) => p.lifecycle !== "REVIEW_REQUIRED" || p.duty_bearer === UNREVIEWED || p.regulated_object === UNREVIEWED);
  if (open.length) out.push(`${open.length} provision${open.length > 1 ? "s are" : " is"} not yet reviewed and encoded (duty bearer and regulated object).`);
  const s = rv.source;
  if (!s || !s.fingerprint || !s.locator || s.lifecycle === "WITHDRAWN" || s.lifecycle === "SUPERSEDED") out.push("Its source snapshot is not a current, grounded snapshot (fingerprint and authoritative reference).");
  return out;
}

/** The standings engines/catalog.py rule_effective_status gives a published rule on a date, and how each is shown:
 *  in force (good), starting later (informational), ended or not the one selected (neutral). */
export const RULE_STATUSES = ["EFFECTIVE", "NOT_YET_EFFECTIVE", "NO_LONGER_EFFECTIVE", "NOT_SELECTED"] as const;
export function ruleStatusTone(code: unknown): "good" | "info" | "neutral" | null {
  return code === "EFFECTIVE" ? "good" : code === "NOT_YET_EFFECTIVE" ? "info" : code === "NO_LONGER_EFFECTIVE" || code === "NOT_SELECTED" ? "neutral" : null;
}

/** Whether a definition's links can change: only while none of its rule versions is published (it is then released). */
export const linksEditable = (d: { released?: boolean }) => d.released === false;

/* ------------------------------------------------------------------ form checks (the request models' limits) */

export type Problems = Record<string, string>;
const len = (v: unknown) => (typeof v === "string" ? v.trim().length : 0);
function text(out: Problems, key: string, v: unknown, min: number, max: number, label: string) {
  const n = len(v);
  if (min > 0 && n < min) out[key] = min === 1 ? `Enter ${label}.` : `Enter ${label} (at least ${min} characters).`;
  else if (n > max) out[key] = `${label.replace(/^\w/, (c) => c.toUpperCase())} can be at most ${max} characters.`;
}

export type ProvisionDraft = { locator?: string; duty_bearer: string; modality: string; action: string; regulated_object: string; timing: string; normalized_meaning: string; evidence_expectation: string };

/** ProvisionIn (create) or ProvisionEdit (`withLocator: false`, which also takes an optional reason). */
export function provisionProblems(p: ProvisionDraft & { reason?: string }, withLocator = true): Problems {
  const out: Problems = {};
  if (withLocator) text(out, "locator", p.locator, 1, 200, "the provision's locator");
  text(out, "duty_bearer", p.duty_bearer, 2, 64, "the duty bearer");
  text(out, "modality", p.modality, 2, 32, "the modality");
  text(out, "action", p.action, 2, 120, "the action");
  text(out, "regulated_object", p.regulated_object, 2, 200, "the regulated object");
  text(out, "timing", p.timing, 0, 120, "timing");
  text(out, "normalized_meaning", p.normalized_meaning, 2, 4000, "the normalized meaning");
  text(out, "evidence_expectation", p.evidence_expectation, 0, 4000, "the evidence expectation");
  if (!withLocator) text(out, "reason", p.reason, 0, 500, "the reason");
  if (!withLocator) for (const k of ["duty_bearer", "regulated_object"] as const) if (p[k]?.trim() === UNREVIEWED) out[k] = `Replace ${UNREVIEWED} with the reviewed value.`;
  return out;
}

const opt = (v: string | undefined | null) => (v && v.trim() ? v.trim() : null);
/** The PUT /catalog/provisions/{id} body: exactly ProvisionEdit's fields. */
export function provisionEditBody(p: ProvisionDraft & { reason?: string }) {
  return {
    duty_bearer: p.duty_bearer.trim(), modality: p.modality.trim(), action: p.action.trim(), regulated_object: p.regulated_object.trim(),
    timing: opt(p.timing), normalized_meaning: p.normalized_meaning.trim(), evidence_expectation: opt(p.evidence_expectation), reason: opt(p.reason),
  };
}
/** Whether a provision as recorded holds the values an edit sent (the edit then took effect). */
export function provisionHolds(p: Record<string, unknown>, body: ReturnType<typeof provisionEditBody>): boolean {
  return PROVISION_FIELDS.every((k) => (p[k] ?? null) === (body[k] ?? null));
}

export type RequirementDraft = {
  source_id: string; instrument_identifier: string; requirement_key: string; title: string; locator: string; summary: string;
  valid_from: string; valid_to: string; provisions: ProvisionDraft[];
};
const DATE = /^\d{4}-\d{2}-\d{2}$/;

/** RequirementIn's limits, field by field (provision problems keyed `provisions.<i>.<field>`). */
export function requirementProblems(r: RequirementDraft): Problems {
  const out: Problems = {};
  if (!r.source_id) out.source_id = "Choose the source snapshot the requirement rests on.";
  if (!r.instrument_identifier) out.instrument_identifier = "Choose the instrument.";
  text(out, "requirement_key", r.requirement_key, 2, 120, "the requirement key");
  text(out, "title", r.title, 2, 300, "the title");
  text(out, "locator", r.locator, 1, 200, "the locator within the source");
  text(out, "summary", r.summary, 0, 4000, "the summary");
  if (!DATE.test(r.valid_from)) out.valid_from = "Enter the date the requirement applies from.";
  if (r.valid_to && !DATE.test(r.valid_to)) out.valid_to = "Enter a valid date.";
  else if (r.valid_to && DATE.test(r.valid_from) && r.valid_to <= r.valid_from) out.valid_to = "The end date must be later than the start date.";
  if (!r.provisions.length) out.provisions = "Add at least one provision.";
  if (r.provisions.length > 50) out.provisions = "A requirement version can have at most 50 provisions.";
  r.provisions.forEach((p, i) => { for (const [k, v] of Object.entries(provisionProblems(p))) out[`provisions.${i}.${k}`] = v; });
  return out;
}

/** The POST /catalog/requirements body: exactly RequirementIn's fields. */
export function requirementBody(r: RequirementDraft) {
  return {
    source_id: r.source_id, instrument_identifier: r.instrument_identifier, requirement_key: r.requirement_key.trim(), title: r.title.trim(),
    locator: r.locator.trim(), summary: opt(r.summary), valid_from: r.valid_from, valid_to: r.valid_to || null,
    provisions: r.provisions.map((p) => ({
      locator: (p.locator ?? "").trim(), duty_bearer: p.duty_bearer.trim(), modality: p.modality.trim(), action: p.action.trim(),
      regulated_object: p.regulated_object.trim(), timing: opt(p.timing), normalized_meaning: p.normalized_meaning.trim(), evidence_expectation: opt(p.evidence_expectation),
    })),
  };
}

/** The version a create request made, if recorded: the same key, source snapshot, locator and effective date, not
 *  withdrawn (engines/catalog.py check_identity treats exactly that as the same version). */
export function createdVersion<T extends { requirement_key: string; locator: string; valid_from: string; lifecycle: string; source?: { source_id?: string } | null; source_id?: string }>(
  items: readonly T[], body: { requirement_key: string; source_id: string; locator: string; valid_from: string },
): T | null {
  return items.find((v) => v.requirement_key === body.requirement_key && (v.source?.source_id ?? v.source_id) === body.source_id
    && v.locator === body.locator && v.valid_from === body.valid_from && v.lifecycle !== "WITHDRAWN") ?? null;
}

export type LinkDraft = { requirement_version_id: string; provision_id: string };
export type DefinitionDraft = {
  key: string; title: string; instrument_identifier: string; subject_type: string; coverage_mode: string; schedule_kind: string;
  recurrence_days: string; material: boolean; template: string; links: LinkDraft[]; reason: string;
};

/** DefinitionIn's limits and the route's own checks (subject type, coverage mode, schedule, recurrence). */
export function definitionProblems(d: DefinitionDraft): Problems {
  const out: Problems = {};
  text(out, "key", d.key, 2, 120, "the definition key");
  text(out, "title", d.title, 2, 300, "the title");
  if (!d.instrument_identifier) out.instrument_identifier = "Choose the instrument.";
  if (!has(SUBJECT_TYPES, d.subject_type)) out.subject_type = "Choose the subject type.";
  if (!has(COVERAGE_MODES, d.coverage_mode)) out.coverage_mode = "Choose the coverage mode.";
  if (!has(SCHEDULE_KINDS, d.schedule_kind)) out.schedule_kind = "Choose the schedule.";
  if (d.schedule_kind === "RECURRING") {
    const n = Number(d.recurrence_days);
    if (!/^\d+$/.test(d.recurrence_days.trim()) || n < 1 || n > 3660) out.recurrence_days = "Enter how often it recurs, in days (1 to 3660).";
  }
  if (!d.links.length) out.links = "Link at least one provision.";
  else if (d.links.length > 50) out.links = "A definition can be created with at most 50 links.";
  else if (new Set(d.links.map((l) => l.provision_id)).size !== d.links.length) out.links = "A provision is linked more than once.";
  text(out, "reason", d.reason, 0, 500, "the reason");
  if (d.template.trim()) {
    try {
      const t = JSON.parse(d.template);
      if (!t || typeof t !== "object" || Array.isArray(t)) out.template = "The template must be a JSON object.";
    } catch { out.template = "The template is not valid JSON."; }
  }
  return out;
}

/** The POST /catalog/obligation-definitions body: exactly DefinitionIn's fields. */
export function definitionBody(d: DefinitionDraft) {
  return {
    key: d.key.trim(), title: d.title.trim(), instrument_identifier: d.instrument_identifier, subject_type: d.subject_type,
    coverage_mode: d.coverage_mode, schedule_kind: d.schedule_kind,
    recurrence_days: d.schedule_kind === "RECURRING" ? Number(d.recurrence_days) : null,
    material: d.material, satisfaction_template: d.template.trim() ? JSON.parse(d.template) : null,
    links: d.links.map((l) => ({ requirement_version_id: l.requirement_version_id, provision_id: l.provision_id })), reason: opt(d.reason),
  };
}

/** UnlinkIn: a reason of 3 to 500 characters. LinkAddIn's reason is optional, at most 500. */
export function unlinkProblems(reason: string): Problems {
  const out: Problems = {};
  text(out, "reason", reason, 3, 500, "why the link is removed");
  return out;
}
export function linkReasonProblems(reason: string): Problems {
  const out: Problems = {};
  text(out, "reason", reason, 0, 500, "the reason");
  return out;
}

/** Whether a definition (as read back) links this provision. */
export const linked = (d: { provision_ids?: unknown }, provisionId: string) => Array.isArray(d.provision_ids) && d.provision_ids.includes(provisionId);

/* ------------------------------------------------------------------ outcomes */

const statusOf = (e: unknown): number | null => (e && typeof e === "object" && typeof (e as { status?: unknown }).status === "number" ? (e as { status: number }).status : null);
/** Whether a failed write may still have been carried out (no answer, timeout, 429 or a server fault): the record is
 *  then read again. Any other refusal is definite: nothing was recorded. */
export function outcomeUncertain(e: unknown): boolean {
  if (e instanceof TypeError) return true;
  const s = statusOf(e);
  return s !== null && (s === 0 || s === 408 || s === 429 || s >= 500);
}
/** The backend's own refusal code (`detail.error`), when it gave one. */
export function refusalCode(e: unknown): string | null {
  const d = e && typeof e === "object" ? (e as { detail?: unknown }).detail : undefined;
  return d && typeof d === "object" && typeof (d as { error?: unknown }).error === "string" ? (d as { error: string }).error : null;
}
