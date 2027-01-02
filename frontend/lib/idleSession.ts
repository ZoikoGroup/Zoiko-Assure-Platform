/* Super Admin idle sign-out (SA3 · FE-05): the rules components/IdleSignOut.tsx applies. Pure functions and constants
   only, so lib/idleSession.test.mjs runs them under Node's built-in test runner.

   A convenience in the browser, not a server control. The backend has no idle timeout: a session stays valid until its
   fixed expiry (ZA_SESSION_HOURS, 8 h by default; backend/app/auth.py), and nothing here changes that. What this adds:
   after IDLE_SIGN_OUT_MS without activity in any of this browser's Zoiko Assure tabs, the Super Admin is warned, and
   unless they choose to stay, signed out through the usual sign-out (POST /auth/logout, which ends the session on the
   server too). A browser that is closed, or a tab whose scripts do not run, signs nobody out: the server's expiry
   still applies then. "Stay signed in" only restarts this idle period; it does not extend the server session. */

/** Without activity for this long, the Super Admin is signed out on this device. SA1 sets no figure: 15 minutes is
 *  NIST SP 800-63B's inactivity limit at its highest assurance level (AAL3), for the most privileged role here. */
export const IDLE_SIGN_OUT_MS = 15 * 60_000;
/** How long the warning shows before that sign-out (WCAG 2.2.1 asks for at least 20 seconds to respond). */
export const IDLE_WARNING_MS = 2 * 60_000;
/** Browser events that show the person is present. */
export const ACTIVITY_EVENTS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart", "scroll"] as const;
/** The channel this browser's tabs use to share the time of the latest activity: nothing is written to storage. */
export const ACTIVITY_CHANNEL = "za-platform-activity";
export const ACTIVITY_MESSAGE = "activity";
/** A tab shares its activity at most this often (an active tab keeps every other tab at most this far behind). */
export const SHARE_EVERY_MS = 10_000;
/** Clock jitter tolerated in another tab's report; a later time is refused (every tab reads the same clock). */
const FUTURE_TOLERANCE_MS = 5_000;

export type IdleState =
  | { phase: "active"; warnAt: number }
  | { phase: "warning"; signOutAt: number; remainingMs: number }
  | { phase: "expired" };

/** Where the idle period stands at `now`, given the latest activity in any tab. A device that slept past the sign-out
 *  time is `expired` at once: there was no moment to warn in, and the sign-out is the safe outcome. */
export function idleState(now: number, lastActivity: number, idleMs = IDLE_SIGN_OUT_MS, warnMs = IDLE_WARNING_MS): IdleState {
  const signOutAt = lastActivity + idleMs;
  if (now >= signOutAt) return { phase: "expired" };
  const warnAt = signOutAt - warnMs;
  if (now >= warnAt) return { phase: "warning", signOutAt, remainingMs: signOutAt - now };
  return { phase: "active", warnAt };
}

/** The countdown as shown ("1:59"): whole seconds rounded up, so it reads 0:00 only when the sign-out happens. */
export function countdown(ms: number): string {
  const s = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** How long until the countdown next changes: the rest of the current second, so each tick lands on a whole second. */
export const nextTickIn = (remainingMs: number) => (remainingMs % 1000) || 1000;

/** A duration in words for the warning's text ("15 minutes", "1 minute", "30 seconds"). */
export function durationText(ms: number): string {
  if (ms >= 60_000) { const m = Math.round(ms / 60_000); return `${m} minute${m === 1 ? "" : "s"}`; }
  const s = Math.round(ms / 1000);
  return `${s} second${s === 1 ? "" : "s"}`;
}

/** The activity time another tab reported, or null for anything that is not such a report. */
export function activityTime(data: unknown, now: number): number | null {
  if (!data || typeof data !== "object") return null;
  const { type, at } = data as { type?: unknown; at?: unknown };
  if (type !== ACTIVITY_MESSAGE || typeof at !== "number" || !Number.isFinite(at) || at > now + FUTURE_TOLERANCE_MS) return null;
  return at;
}

/** When the server ends this sign-in, as the warning names it, in UTC, the platform's operating time zone: "18:32 UTC",
 *  or "02:10 UTC on 3 Dec" when that is not today. Null when unknown or unreadable. */
export function sessionEndText(expiresAt: string | null | undefined, now: number): string | null {
  if (!expiresAt) return null;
  const end = new Date(expiresAt);
  if (Number.isNaN(end.getTime())) return null;
  const time = `${String(end.getUTCHours()).padStart(2, "0")}:${String(end.getUTCMinutes()).padStart(2, "0")} UTC`;
  if (end.toISOString().slice(0, 10) === new Date(now).toISOString().slice(0, 10)) return time;
  const month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][end.getUTCMonth()];
  return `${time} on ${end.getUTCDate()} ${month}`;
}
