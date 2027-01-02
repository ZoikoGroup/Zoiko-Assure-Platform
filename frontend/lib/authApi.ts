/* Requests of the public account pages (sign in, register, verify, onboarding, password reset, federated sign-in).
   They carry no session token: each is authorised by what it sends (a password, a one-time token or link), so a stored
   session is irrelevant to them, and a refusal (a 401 for a wrong password) must never sign out the session another
   tab holds, as lib/api.ts's api() would. */

import { API } from "./api";
import { ApiError, noAnswerError } from "./errors";
import type { AuthOptions } from "./authFlow";

/** How long an account request may go unanswered before the page stops waiting and says so. */
const TIMEOUT_MS = 30_000;

/** POSTs `body` as JSON to `path` and returns the JSON answer. Throws ApiError: the HTTP status with the server's
 *  `detail`, or status 0 when no answer arrived (network failure or timeout). */
export async function publicPost<T>(path: string, body: unknown): Promise<T> {
  let r: Response;
  try {
    r = await fetch(`${API}${path}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), cache: "no-store",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (e) {
    throw noAnswerError(e, "POST");
  }
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new ApiError(r.status, data?.detail ?? null, undefined, "POST");
  return data as T;
}

let options: Promise<AuthOptions> | null = null;

/** GET /auth/options, read once per page load and shared by every account page (read again after a failure). */
export function loadAuthOptions(): Promise<AuthOptions> {
  if (!options) {
    options = fetch(`${API}/auth/options`, { cache: "no-store", signal: AbortSignal.timeout(15_000) })
      .then(async (r) => {
        if (!r.ok) throw new ApiError(r.status, null, undefined, "GET");
        return (await r.json()) as AuthOptions;
      })
      .catch((e: unknown) => {
        options = null;
        throw noAnswerError(e, "GET");
      });
  }
  return options;
}
