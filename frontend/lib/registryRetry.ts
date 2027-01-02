/* SA5 BE-04 (decision A13): the Super Admin's four organisation registry writes (create, rename, status, appoint) need an
   Idempotency-Key (backend/app/engines/platform_retry.py; 428 without one). One key per attempt: the same key while the
   dialog sends the same request again (a retry after an answer that never arrived is then answered with the first
   attempt's result, never applied twice), and a new key as soon as the request changes (an edited form is a new attempt,
   not a conflict). The key travels as a header, so the security-key confirmation of the write (lib/api.ts, bound to the
   exact body) is unaffected by it, and each attempt, a retry included, is confirmed on its own.

   A replayed answer is the organisation's record as it is now, with the original status code and
   "Idempotent-Replayed: true", and repeats nothing the first answer handed over: neither the enrolment link's address and
   expiry (`admin_enrolment`) nor the appointment request (`appointment`); no answer ever carries a password (security
   review D1). A dialog recognises a replay by the absence of both (`isReplay`). */

export const IDEMPOTENCY_HEADER = "Idempotency-Key";

/** The error codes the server answers (HTTP 409) for a key used with another request, or still in use. */
export const RETRY_CONFLICT = "idempotency_conflict";
export const RETRY_IN_PROGRESS = "idempotency_in_progress";

const newKey = (): string =>
  typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`;

/** A key source for one dialog: `headersFor(request)` returns the key header for that request, reusing the key while the
 *  request (compared as JSON) is unchanged. */
export function retryKeys(make: () => string = newKey) {
  let sent: string | null = null;
  let key = "";
  return {
    headersFor(request: unknown): Record<string, string> {
      const body = JSON.stringify(request);
      if (body !== sent) {
        sent = body;
        key = make();
      }
      return { [IDEMPOTENCY_HEADER]: key };
    },
  };
}

/** A create or appointment answer that says nothing about the appointee: neither an enrolment link sent nor an appointment
 *  requested. That is the replay of an earlier attempt which already did it. */
export const isReplay = (answer: { admin_enrolment?: unknown; appointment?: unknown } | null | undefined): boolean =>
  !!answer && !(answer.admin_enrolment && typeof answer.admin_enrolment === "object")
  && !(answer.appointment && typeof answer.appointment === "object");

const detailError = (e: unknown): unknown => {
  const d = e && typeof e === "object" ? (e as { detail?: unknown }).detail : undefined;
  return d && typeof d === "object" ? (d as { error?: unknown }).error : undefined;
};

/** The server's refusal of a key whose earlier attempt it is still carrying out (409 idempotency_in_progress: it waited
 *  IN_PROGRESS_WAIT_SECONDS for that attempt, which may still land at any moment). This attempt did nothing. */
export const isRetryInProgress = (e: unknown): boolean =>
  !!e && typeof e === "object" && (e as { status?: unknown }).status === 409 && detailError(e) === RETRY_IN_PROGRESS;

/** Plain text for the two key refusals, or null (the shared error text applies). */
export function retryRefusalText(e: unknown): string | null {
  const status = e && typeof e === "object" ? (e as { status?: unknown }).status : undefined;
  if (status !== 409) return null;
  const code = detailError(e);
  if (code === RETRY_IN_PROGRESS) {
    return "The server is still working on your earlier attempt, so this one did nothing. Wait a moment, then read the record again before trying anything else.";
  }
  if (code === RETRY_CONFLICT) {
    return "This dialog already sent the server a different request under the same key, so this one did nothing. Close the dialog, check the record and start again.";
  }
  return null;
}
