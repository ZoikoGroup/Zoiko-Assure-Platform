"use client";

import { usePathname, useRouter } from "next/navigation";
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { API, ApiError, TOKEN_KEY, clearToken, getToken, responseError, setToken } from "./api";
import {
  isOnboardingHandoff, isPendingReview, isPublicAuthPath, isReturningDevice, markReturningDevice, reviewRedirect, signedOutDestination,
  type OnboardingHandoff,
} from "./authFlow";
import { mfaState, type MfaState } from "./webauthn";

/** A role assignment in force for the signed-in principal, as the role registry reports it (backend app/iam.py
 *  `assignment_view`): the role at an explicit scope for a validity period, how it was granted, and the permissions it
 *  confers within that scope only. */
export type RoleAssignment = {
  assignment_id: string; tenant_id: string | null; principal_id: string; role_code: string;
  scope_type: "PLATFORM" | "TENANT" | "LEGAL_ENTITY"; scope_id: string | null;
  valid_from: string; valid_to: string | null; status: string; source: string; granted_by: string | null;
  reason: string | null; record_seq: number; recorded_at: string;
  revoked_at: string | null; revoked_by: string | null; revoke_reason: string | null; revoked_record_seq: number | null;
  permissions: string[]; in_force: boolean;
};

/** The signed-in principal from the session check (GET /auth/session). `roles` and `permissions` are those held
 *  organisation- or platform-wide; entity-scoped roles and their permissions appear only in `role_assignments`. */
export type Me = {
  actor_id: string; display_name: string; actor_type: string; email: string | null; roles: string[];
  tenant_id: string | null; tenant_name: string; permissions: string[]; authority_basis: string | null;
  role_assignments: RoleAssignment[]; must_change_password: boolean;
  /** The organisation's status (null for Zoiko staff). PENDING_REVIEW: a self-registered organisation awaiting review;
   *  the backend refuses its people every route but the session's own, so the app shows /approval-status only. */
  tenant_status?: string | null;
  /** When the organisation was created (registered, for a self-registered one). */
  tenant_created_at?: string | null;
};

/** Who is signed in: a customer organisation user, Zoiko content staff, or the platform Super Admin.
 *  This only shapes navigation; the backend enforces every permission and tenant boundary. Defined in the pure
 *  lib/platformAccess.ts (SA2), so its tests run the same rule the app uses; re-exported here for every existing caller. */
export { personaOf, type Persona } from "./platformAccess";

/** Why a session check reached no verdict: no answer within SESSION_CHECK_TIMEOUT_MS (`timeout`), no answer the browser
 *  could read (`unreachable`: a refused connection, a network failure, or a server error sent without CORS headers), an
 *  error status other than 401 (`error`), or a success that is not a session (`unreadable`). Only a 401 shows that a
 *  session is over; none of these does, so the session is neither confirmed nor refused. */
export type SessionProblem = { kind: "timeout" | "unreachable" | "error" | "unreadable"; error: ApiError };

/** What a password sign-in produced: a session for an account, or (for a verified registration that has no account
 *  yet) the one-time hand-off to onboarding (app/registration.py pending_sign_in), which is not a session. */
export type SignInResult = { kind: "signed_in"; me: Me } | { kind: "onboarding"; handoff: OnboardingHandoff };

/** A session as the backend issues it (app/auth.py start_session): sign-in, onboarding and federated sign-in. `mfa`:
 *  whether it must still be confirmed with a security key (security review D2; lib/webauthn.ts MfaState). */
export type IssuedSession = { token: string; expires_at?: string | null; actor: Me; mfa?: unknown };

type AuthCtx = {
  me: Me | null;
  /** Whether the session has a verdict: signed in (`me`), signed out, or unconfirmed (`sessionProblem`). */
  ready: boolean;
  actorId: string; // kept for data hooks: reload when the signed-in identity changes
  /** When the server ends this session (its absolute expiry, from sign-in or the session check); null when unknown. */
  sessionExpiresAt: string | null;
  /** Set when the session could be neither confirmed nor refused. `me` is null meanwhile, so nothing protected is shown
   *  or requested; the sign-in on this device is kept, and `refresh` checks again. */
  sessionProblem: SessionProblem | null;
  /** The session's sign-in confirmation (security review D2): a platform Super Admin's session is refused everything but
   *  setting up and confirming a security key until it is confirmed with one, so the Shell shows only that meanwhile.
   *  null: not reported (signed out, or an older server). */
  mfa: MfaState | null;
  /** Signs in with a password. Returns the server-verified account, or the onboarding hand-off for a verified
   *  registration that has no account yet; throws ApiError (status 0 = the server was unreachable). `linkTicket`
   *  connects a federated identity to this account once its password is verified (app/federation.py link_identity). */
  login: (email: string, password: string, options?: { linkTicket?: string }) => Promise<SignInResult>;
  /** Adopts a session the server issued outside the password sign-in (onboarding, federated sign-in). */
  startSession: (session: IssuedSession) => Me;
  /** Ends the session on the server (waiting at most LOGOUT_TIMEOUT_MS) and on this device, then opens sign-in. */
  logout: () => Promise<void>;
  /** Checks the session again, as a full page load does. Only a 401 signs out. */
  refresh: () => Promise<void>;
  /** Re-reads the account, roles and permissions from the session check. Only a 401 signs out; any other failure keeps
   *  the current identity and throws ApiError (status 0 = unreachable or timed out). */
  reloadAccess: () => Promise<void>;
  /** Takes over the session that replaced this one for the same account: a security-key step-up (POST /auth/step-up)
   *  ends the session it was made in and answers with a new token (ZA-IAM-001 §03, new session ID after step-up). The
   *  account is unchanged, so nothing is read again; other tabs follow the stored token as they do after a sign-in. The
   *  new session has been confirmed with a key, so `mfa` says so. */
  adoptSession: (token: string, expiresAt: string | null) => void;
};

/** How long a session check waits for the server to answer before reporting that it could not confirm the session. */
export const SESSION_CHECK_TIMEOUT_MS = 10_000;
/** sessionStorage key (this tab only): the server ended the session, so the sign-in page explains why it is shown. */
export const SESSION_ENDED_KEY = "za-session-ended";
/** How long signing out waits for the server to end the session before ending it on this device anyway. */
const LOGOUT_TIMEOUT_MS = 5_000;

const Ctx = createContext<AuthCtx>({
  me: null, ready: false, actorId: "", sessionExpiresAt: null, sessionProblem: null, mfa: null,
  login: async () => { throw new ApiError(0, "No auth provider"); },
  startSession: () => { throw new ApiError(0, "No auth provider"); },
  logout: async () => {}, refresh: async () => {}, reloadAccess: async () => {}, adoptSession: () => {},
});

/** A session expiry as an unambiguous UTC instant. The backend keeps every time in UTC and reads one without an offset
 *  as UTC (app/platform.py ensure_utc); the session check can send its expiry without one (as SQLite returns it), which a
 *  browser would otherwise read as local time. */
function utcInstant(v: unknown): string | null {
  if (typeof v !== "string" || !v) return null;
  return /(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(v) ? v : `${v}Z`;
}

/** What the server says about the session `token` names (GET /auth/session).
 *  `valid`: the session and its account. `invalid`: a 401, which the backend answers for a missing, unknown, expired or
 *  revoked session and a suspended organisation (app/auth.py resolve_token) and for nothing else, so it is the only
 *  proof that a session is over. `unknown`: anything else (see SessionProblem), which proves nothing either way. */
type Verdict = { kind: "valid"; actor: Me; expiresAt: string | null; mfa: MfaState | null } | { kind: "invalid" } | { kind: "unknown"; problem: SessionProblem };

/** Checks `token`, giving up after SESSION_CHECK_TIMEOUT_MS (reading the answer included): a server that accepts the
 *  connection but never answers would otherwise leave the check, and the page, pending for good. Never throws. */
async function checkSession(token: string): Promise<Verdict> {
  const timeout = new AbortController();
  const timer = window.setTimeout(() => timeout.abort(), SESSION_CHECK_TIMEOUT_MS);
  const unknown = (kind: SessionProblem["kind"], error: ApiError): Verdict => ({ kind: "unknown", problem: { kind, error } });
  try {
    const r = await fetch(`${API}/auth/session`, { headers: { Authorization: `Bearer ${token}` }, cache: "no-store", signal: timeout.signal });
    if (r.status === 401) return { kind: "invalid" };
    if (!r.ok) return unknown("error", await responseError(r));
    const body = await r.json().catch(() => null);
    if (timeout.signal.aborted) return unknown("timeout", new ApiError(0, null));
    if (typeof body?.actor?.actor_id !== "string") return unknown("unreadable", new ApiError(r.status, null));
    return { kind: "valid", actor: body.actor as Me, expiresAt: utcInstant(body.expires_at), mfa: mfaState(body.mfa) };
  } catch {
    return unknown(timeout.signal.aborted ? "timeout" : "unreachable", new ApiError(0, null));
  } finally {
    window.clearTimeout(timer);
  }
}

export function ActorProvider({ children }: { children: React.ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [sessionExpiresAt, setSessionExpiresAt] = useState<string | null>(null);
  const [sessionProblem, setSessionProblem] = useState<SessionProblem | null>(null);
  const [mfa, setMfa] = useState<MfaState | null>(null);
  const [ready, setReady] = useState(false);
  const router = useRouter();
  const path = usePathname();
  /* Stale answers never win. Every session check, sign-in and sign-out takes a new epoch, and a check's answer is applied
     only while its epoch is still the latest and the stored token is still the one it asked about. A slow check that
     ends after a newer sign-in, sign-out or check (here or in another tab) is ignored, so it can neither sign the newer
     session out nor bring back an earlier account. Late 401s from other requests are filtered in lib/api.ts. */
  const epoch = useRef(0);
  /** The token this tab's current state was established with (null: none), to notice another tab changing it. */
  const held = useRef<string | null>(null);
  const leaving = useRef<Promise<void> | null>(null);

  /** Signed in as `actor`, signed out (null without a problem) or unconfirmed (null with a problem): settled either way. */
  const settle = useCallback((actor: Me | null, expiresAt: string | null, problem: SessionProblem | null, confirmation: MfaState | null = null) => {
    if (actor) markReturningDevice();  // from now on a signed-out visit opens sign-in, not registration
    setMe(actor);
    setSessionExpiresAt(expiresAt);
    setSessionProblem(problem);
    setMfa(actor ? confirmation : null);
    setReady(true);
  }, []);

  /** The server ended this tab's session (a 401 for the stored token, or a stored token it refuses on loading): the
   *  sign-in page says so once (app/login/page.tsx, SESSION_ENDED_KEY). A deliberate sign-out leaves no such note. */
  const markEnded = () => { try { sessionStorage.setItem(SESSION_ENDED_KEY, "1"); } catch {} };

  /** The session is over (a 401 for the stored token) or being left: forget it on this device. */
  const signedOut = useCallback(() => {
    epoch.current++;
    held.current = null;
    clearToken();
    settle(null, null, null);
  }, [settle]);

  const loadSession = useCallback(async () => {
    const seq = ++epoch.current;
    const t = getToken();
    held.current = t;
    if (!t) { settle(null, null, null); return; }
    const verdict = await checkSession(t);
    if (seq !== epoch.current || getToken() !== t) return;  // superseded: a newer check, sign-in or sign-out answers instead
    if (verdict.kind === "valid") settle(verdict.actor, verdict.expiresAt, null, verdict.mfa);
    else if (verdict.kind === "invalid") { markEnded(); signedOut(); }
    // No verdict: keep the token, since nothing shows the session ended, but show no account, so nothing protected is
    // rendered or requested until a later check confirms it.
    else settle(null, null, verdict.problem);
  }, [settle, signedOut]);

  useEffect(() => { void loadSession(); }, [loadSession]);

  /* The Your Access Refresh: a temporary network or server failure must not sign anyone out, so only a 401 for the stored
     session does; any other failure keeps the current identity and is thrown for the caller to report. */
  const reloadAccess = useCallback(async () => {
    const seq = epoch.current;
    const t = getToken();
    if (!t) { signedOut(); return; }
    const verdict = await checkSession(t);
    if (seq !== epoch.current || getToken() !== t) return;  // superseded by a sign-in, sign-out or check
    if (verdict.kind === "invalid") { markEnded(); signedOut(); return; }
    if (verdict.kind === "unknown") throw verdict.problem.error;
    setMe(verdict.actor);
    setSessionExpiresAt(verdict.expiresAt);
    setMfa(verdict.mfa);
  }, [signedOut]);

  // A 401 for the stored session from any API call (lib/api.ts drops late ones for an earlier session): sign in again.
  useEffect(() => {
    const onUnauth = () => { markEnded(); signedOut(); };
    window.addEventListener("za-unauthorized", onUnauth);
    return () => window.removeEventListener("za-unauthorized", onUnauth);
  }, [signedOut]);

  /* Another tab signed in, signed out or switched account. This tab must neither keep showing the earlier account nor act
     as it (its requests already carry the new token), so it drops it at once and checks the session the stored token now
     names, as a page load does. Only the change is noticed: the event's values are not read, and no token is sent
     between tabs. */
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key !== null && e.key !== TOKEN_KEY) return;  // another setting (theme, sidebar); null: storage cleared
      if (getToken() === held.current) return;            // this tab's session is unchanged
      setMe(null);
      setSessionExpiresAt(null);
      setSessionProblem(null);
      setMfa(null);
      setReady(false);
      void loadSession();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [loadSession]);

  // While the session is unconfirmed, check again as soon as the browser reports that it is back online.
  useEffect(() => {
    if (!sessionProblem) return;
    const onOnline = () => { void loadSession(); };
    window.addEventListener("online", onOnline);
    return () => window.removeEventListener("online", onOnline);
  }, [sessionProblem, loadSession]);

  // The anonymous public-assistant preview (components/Shell.tsx draws it with no chrome and no tenant data) must not be
  // bounced to registration. It is not an account page, so it is not in PUBLIC_AUTH_PATHS.
  const isOpenPreview = (p: string | null | undefined) => (p ?? "").replace(/\/+$/, "") === "/public-assistant";
  // Signed out on a protected page: every new user registers first, so a device that has never signed in is sent to
  // registration and one that has to sign-in (lib/authFlow.ts). The page travels as `?next=` with its query and fragment
  // (a registry record's tab, the registry's filters), so a deep link opens as it was asked for after sign-in (T5). The
  // public account pages stay where they are. Not while the session is unconfirmed, which shows nothing about it.
  useEffect(() => {
    if (!me && isOpenPreview(path)) return;   // the anonymous assistant preview stays put
    if (!ready || sessionProblem) return;
    if (!me && !isPublicAuthPath(path)) router.replace(signedOutDestination(`${path}${window.location.search}${window.location.hash}`, isReturningDevice()));
    // Signed in to an organisation awaiting review: its review status is the only page; once approved, that page leads
    // to the dashboard. The backend refuses a pending organisation's people every other route whatever is shown.
    const to = me && !isPublicAuthPath(path) ? reviewRedirect(path, isPendingReview(me)) : null;
    if (to) router.replace(to);
  }, [ready, me, sessionProblem, path, router]);

  /** Holds `session` as this device's sign-in. */
  const adopt = useCallback((session: IssuedSession): Me => {
    epoch.current++;  // newer than any check still in flight, whose answer is about an earlier (or no) token
    setToken(session.token);
    held.current = session.token;
    settle(session.actor, utcInstant(session.expires_at), null, mfaState(session.mfa));
    return session.actor;
  }, [settle]);

  const login = async (email: string, password: string, options?: { linkTicket?: string }): Promise<SignInResult> => {
    let r: Response;
    try {
      r = await fetch(`${API}/auth/login`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(options?.linkTicket ? { email, password, link_ticket: options.linkTicket } : { email, password }) });
    } catch {
      throw new ApiError(0, null);  // no response at all: network down, server stopped, or CORS refused
    }
    const body = await r.json().catch(() => null);
    if (!r.ok) throw new ApiError(r.status, body?.detail ?? null);
    if (isOnboardingHandoff(body)) return { kind: "onboarding", handoff: body };
    if (typeof body?.token !== "string" || typeof body?.actor?.actor_id !== "string") throw new ApiError(0, null, undefined, "POST", "malformed");
    return { kind: "signed_in", me: adopt(body as IssuedSession) };
  };

  const startSession = useCallback((session: IssuedSession): Me => {
    if (typeof session?.token !== "string" || typeof session?.actor?.actor_id !== "string") throw new ApiError(0, null, undefined, "POST", "malformed");
    return adopt(session);
  }, [adopt]);

  const adoptSession = useCallback((token: string, expiresAt: string | null) => {
    epoch.current++;  // a check still in flight is about the session just replaced
    setToken(token);
    held.current = token;
    setSessionExpiresAt(utcInstant(expiresAt));
    // POST /auth/step-up confirms the new session with a key (app/step_up.py sets its step_up_at).
    setMfa((m) => (m ? { ...m, verified: true, enrolled: m.required ? true : m.enrolled } : m));
  }, []);

  /* Signing out ends the session on the server, waiting at most LOGOUT_TIMEOUT_MS so that a server that does not answer
     cannot keep anyone signed in on this device, then ends it here and opens sign-in. If another tab has meanwhile signed
     in, that newer session is left alone (this tab follows it). A second click joins the sign-out already under way. */
  const logout = useCallback(() => {
    if (leaving.current) return leaving.current;
    const run = (async () => {
      const t = getToken();
      epoch.current++;  // checks still in flight belong to the session being ended
      if (t) {
        const timeout = new AbortController();
        const timer = window.setTimeout(() => timeout.abort(), LOGOUT_TIMEOUT_MS);
        try {
          await fetch(`${API}/auth/logout`, { method: "POST", headers: { Authorization: `Bearer ${t}` }, signal: timeout.signal });
        } catch {} finally {
          window.clearTimeout(timer);
        }
      }
      if (getToken() === t) signedOut();
      router.replace("/login");
    })().finally(() => { leaving.current = null; });
    leaving.current = run;
    return run;
  }, [router, signedOut]);

  return (
    <Ctx.Provider value={{ me, ready, actorId: me?.actor_id ?? "", sessionExpiresAt, sessionProblem, mfa, login, startSession, logout, refresh: loadSession, reloadAccess, adoptSession }}>
      {children}
    </Ctx.Provider>
  );
}

export const useActor = () => useContext(Ctx);
export const useAuth = useActor;
