/* What the "Place legal hold" form asks for before it sends (WF-EVD-04). ZA-PRI-001 §16: "Scope, authority, reason and
   duration/review are explicit". The rule is the server's (POST /evidence/{id}/hold in backend/app/routers/evidence.py)
   and it decides every request; this only says so earlier. Pure functions without imports, so the test runs them under
   Node's built-in test runner. */

/** The longest authority the server accepts. */
export const HOLD_AUTHORITY_MAX = 200;

/** The authority as it is sent: without the spaces around it, as the server stores it. */
export const holdAuthority = (typed: string): string => typed.trim();

/** What is wrong with the authority typed, or null. The length is counted in characters, as the server counts it. */
export function holdAuthorityProblem(typed: string): string | null {
  const length = [...holdAuthority(typed)].length;
  if (!length) return "Enter who or what orders this hold. Blank or whitespace-only text is not accepted.";
  if (length > HOLD_AUTHORITY_MAX) return `Use at most ${HOLD_AUTHORITY_MAX} characters.`;
  return null;
}
