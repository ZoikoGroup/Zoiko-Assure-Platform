/* T2 tab counts: what each organisation tab's count means, read from GET /dashboard/tab-counts (backend
   app/routers/dashboard.py tab_count_figures, which counts in the database by the product owner's definitions), or, on a
   record's own page, from the record the page has already loaded. Never counted from a list downloaded for the purpose.

   A count is shown only when it is known and above zero: not while its read is loading, not after the read failed, not
   for a section the server left out (the caller may not read that tab's list), and never as 0 (approved T2 rule: hide
   zero-count badges). Its meaning is part of the tab's accessible name ("Exceptions, 2 awaiting approval"). */

export type TabSection =
  | "exceptions" | "compensations" | "issues" | "risk_acceptances" | "evidence_conflicts" | "ipe_anomalies"
  | "legal_holds" | "decisions" | "obligations" | "people" | "invitations";

/** GET /dashboard/tab-counts as served: the sections asked for that the caller may be given, and each one's rule. */
export type TabCountsResponse = {
  as_of: { cell_id: string; record_seq: number; valid_at: string; perspective: string };
  counts: Partial<{
    exceptions: { pending: number; awaiting_your_decision: number; requested_by_you: number; awaiting_others: number };
    compensations: { pending: number; awaiting_your_decision: number; proposed_by_you: number; awaiting_others: number };
    issues: { open: number };
    risk_acceptances: { in_force: number };
    evidence_conflicts: { open: number };
    ipe_anomalies: { undecided: number };
    legal_holds: { active: number };
    decisions: { awaiting_attestation: number; not_eligible: number };
    obligations: { adopted: number };
    people: { active: number };
    invitations: { open: number };
  }>;
  rules: Partial<Record<TabSection, string>>;
};

/** A tab's count as shown: the number, and what it counts in words (read with the tab's name, and the pill's tooltip). */
export type TabCount = { n: number; text: string };

/** The figure each section's tab shows, and its words (the product owner's definitions, T2). */
export const SECTION_COUNTS: Record<TabSection, { figure: string; words: (n: number) => string }> = {
  exceptions: { figure: "pending", words: (n) => `${n} awaiting approval` },
  compensations: { figure: "pending", words: (n) => `${n} awaiting approval` },
  issues: { figure: "open", words: (n) => `${n} open` },
  risk_acceptances: { figure: "in_force", words: (n) => `${n} in force` },
  evidence_conflicts: { figure: "open", words: (n) => `${n} open` },
  ipe_anomalies: { figure: "undecided", words: (n) => `${n} undecided` },
  legal_holds: { figure: "active", words: (n) => `${n} on legal hold` },
  decisions: { figure: "awaiting_attestation", words: (n) => `${n} awaiting attestation` },
  obligations: { figure: "adopted", words: (n) => `${n} adopted` },
  people: { figure: "active", words: (n) => `${n} active` },
  invitations: { figure: "open", words: (n) => `${n} open invitation${n === 1 ? "" : "s"}` },
};

/** The count `n` as a tab shows it: undefined unless it is a whole number above zero. */
export function shownCount(n: unknown, words: (n: number) => string): TabCount | undefined {
  return typeof n === "number" && Number.isInteger(n) && n > 0 ? { n, text: words(n) } : undefined;
}

/** The count a tab shows for `section`, from a tab-counts response (null while it loads or after it failed). */
export function tabCount(data: TabCountsResponse | null | undefined, section: TabSection): TabCount | undefined {
  const spec = SECTION_COUNTS[section];
  const figures = data?.counts?.[section] as Record<string, unknown> | undefined;
  return spec && figures ? shownCount(figures[spec.figure], spec.words) : undefined;
}

/** The one read of a page's counts: GET /dashboard/tab-counts for `sections` (each named once, in a fixed order, so the
 *  address, and with it the read, stays the same from one render to the next). */
export function tabCountsPath(sections: readonly TabSection[]): string {
  const named = (Object.keys(SECTION_COUNTS) as TabSection[]).filter((s) => sections.includes(s));
  return `/dashboard/tab-counts?${named.map((s) => `section=${s}`).join("&")}`;
}

/** The consolidated pages' tabs that show a count (components/nav.ts tab ids) and the section each one counts. The
 *  approved T2 scope leaves Evidence Records, Source Runs, Evaluation Trace, Assurance Periods, Audit & Reporting, the
 *  Regulatory Library and Integrations without one. */
export const HUB_TAB_COUNTS: Record<string, Record<string, TabSection>> = {
  "/evidence": { conflicts: "evidence_conflicts", ipe: "ipe_anomalies", retention: "legal_holds" },
  "/applicability": { decisions: "decisions" },
  "/obligations": { current: "obligations" },
};

/** Findings & Actions' tabs (app/governance/page.tsx, by label) and the section each one counts. */
export const GOVERNANCE_TAB_COUNTS: Record<string, TabSection> = {
  Exceptions: "exceptions", Compensations: "compensations", Issues: "issues", "Risk acceptances": "risk_acceptances",
};

/** My Work's two approval queues (app/fact-requests/page.tsx), from the tab counts: the decisions eligible for
 *  attestation (T1 approved rule 4, as the Overview's Decisions to attest), and the exception requests awaiting a decision
 *  that the viewer did not make themselves (the tile says "not your own requests"; a requester cannot approve their own,
 *  T1 approved rule 5). Undefined while the read loads, after it failed, or for a section the server left out. */
export function workQueues(data: TabCountsResponse | null | undefined): { decisions?: number; exceptions?: number } {
  const d = data?.counts?.decisions, x = data?.counts?.exceptions;
  return { decisions: d?.awaiting_attestation, exceptions: x ? x.pending - x.requested_by_you : undefined };
}

/* ---------------------------------------------------------------------------------------------- the dossier's tabs */
type Governed = { valid_from?: string | null; valid_to?: string | null };
type DossierCounts = {
  obligation?: { lifecycle?: string | null } | null;
  occurrences?: ({ fulfilled_at?: string | null })[] | null;
  exceptions?: ({ state?: string | null } & Governed)[] | null;
  compensations?: ({ status?: string | null } & Governed)[] | null;
  revisions?: unknown[] | null;
};

/** A time-bounded governance record in force at `now` (epoch milliseconds): valid from then or earlier, and open-ended or
 *  valid until later (half-open, as backend engines/governance.py in_force). */
export function inForce(r: Governed, now: number): boolean {
  const from = r.valid_from ? Date.parse(r.valid_from) : NaN;
  const to = r.valid_to ? Date.parse(r.valid_to) : null;
  return Number.isFinite(from) && from <= now && (to === null || (Number.isFinite(to) && to > now));
}

/** An obligation dossier's tab counts (by tab label), from the dossier the page has already loaded (GET
 *  /obligations/{lineage}), never another read:
 *    Occurrences                outstanding: no fulfilment recorded, while the obligation is ADOPTED (T1 approved rule
 *                               2: the occurrences of an obligation that is not adopted are not outstanding)
 *    Exceptions & compensation  active and pending: approved and in force at `now`, or awaiting approval
 *    Revisions                  every revision of the obligation */
export function dossierTabCounts(d: DossierCounts | null | undefined, now: number): Record<string, TabCount | undefined> {
  if (!d) return {};
  const adopted = d.obligation?.lifecycle === "ADOPTED";
  const outstanding = adopted ? (d.occurrences ?? []).filter((o) => !o.fulfilled_at).length : 0;
  const live = (state: string | null | undefined, r: Governed) => state === "PENDING_APPROVAL" || (state === "APPROVED" && inForce(r, now));
  const governed = (d.exceptions ?? []).filter((x) => live(x.state, x)).length
    + (d.compensations ?? []).filter((c) => live(c.status, c)).length;
  return {
    Occurrences: shownCount(outstanding, (n) => `${n} outstanding`),
    "Exceptions & compensation": shownCount(governed, (n) => `${n} active or awaiting approval`),
    Revisions: shownCount(d.revisions?.length ?? 0, (n) => `${n} revision${n === 1 ? "" : "s"}`),
  };
}

/* ------------------------------------------------------------------------------------------------------ freshness */
/* A page reads its counts once when it opens. An action that changes what a count counts (a decision, a resolution, a
   disposition, an invitation, an account change) calls tabCountsChanged(), and every count shown is read again, so a
   count is never left behind by the person's own change. Switching tabs reads nothing. */
const listeners = new Set<() => void>();

/** Calls `fn` whenever counts should be read again; returns the unsubscribe. */
export function onTabCountsChanged(fn: () => void): () => void {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

/** Asks every count on the page to be read again. Harmless where no count is shown. */
export function tabCountsChanged(): void {
  for (const fn of [...listeners]) fn();
}
