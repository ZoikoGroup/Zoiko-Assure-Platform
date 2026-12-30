/* The approved dashboard definitions (T1) that list screens filter by, so a figure on the Organisation Overview and the
   list it opens select the same records. Each mirrors the backend rule GET /dashboard/summary counts by
   (backend/app/routers/dashboard.py, engines/control_status.py); none decides anything the server does not. */

/** The Evidence list's filter value for evidence gaps (?condition=GAPS). */
export const EVIDENCE_GAPS = "GAPS";

/** Approved rule 1, for the Evidence list: stale or invalid evidence that has not been superseded. GET /evidence reports
 *  each artifact's condition (STALE: past its valid_until; INVALID: invalidated) and its folded lifecycle (the last of
 *  SUPERSEDED, INVALIDATED or ERASED). Superseded evidence is never a gap. Missing evidence has no evidence record: the
 *  summary counts it per control (a latest valid evaluation that records MISSING_EVIDENCE). */
export const isEvidenceGap = (e: { condition?: string | null; lifecycle?: string | null }) =>
  (e.condition === "STALE" || e.condition === "INVALID") && e.lifecycle !== "SUPERSEDED";

/** Approved rule 4, for Applicability Review: proposed, in review, or adopted and flagged for review. The list shows
 *  every such determination; the Overview counts those an attestation can rest on now and counts the rest as not
 *  eligible (a newer evaluation exists, or the outcome is uncertain). */
export const awaitsAttestation = (d: { state?: string | null; needs_review?: boolean | null }) =>
  d.state === "PROPOSED" || d.state === "IN_REVIEW" || (d.state === "ADOPTED" && !!d.needs_review);

/** Approved rule 3, for Controls & Testing: GET /controls `needs_action`, the server's judgement from the control's
 *  latest valid evaluation (in force, and that evaluation is not OPERATING or there is none). Never the 24-hour
 *  `current_state`. */
export const controlNeedsAction = (c: { needs_action?: boolean | null }) => c.needs_action === true;
