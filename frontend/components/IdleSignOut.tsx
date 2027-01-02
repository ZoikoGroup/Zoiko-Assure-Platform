"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { SESSION_ENDED_KEY, useAuth } from "@/lib/actor";
import {
  ACTIVITY_CHANNEL, ACTIVITY_EVENTS, ACTIVITY_MESSAGE, IDLE_SIGN_OUT_MS, IDLE_WARNING_MS, SHARE_EVERY_MS, activityTime, countdown,
  durationText, idleState, nextTickIn, sessionEndText,
} from "@/lib/idleSession";
import { Modal } from "./ui";

/* The Zoiko Super Admin's idle sign-out (SA3 · FE-05; the rules are lib/idleSession.ts). Rendered by the application
   shell for the platform persona only (components/Shell.tsx), once per signed-in account; it renders nothing until a
   warning is due.

   A convenience in the browser, not a server control, and labelled so in the warning: the backend has no idle timeout
   and still ends the session at its fixed expiry. After IDLE_SIGN_OUT_MS - IDLE_WARNING_MS without activity in any of
   this browser's tabs, the warning opens with a countdown. "Stay signed in" (or Escape, Close or the backdrop: any answer
   shows the person is there) restarts the idle period here and in the other tabs; it does not extend the server session,
   and it makes no request. When the countdown ends, or with "Sign out now", the usual sign-out runs (lib/actor.tsx
   logout: POST /auth/logout ends the session on the server, then sign-in opens). After an automatic sign-out the sign-in
   page says once that the session ended (SESSION_ENDED_KEY, as for a session the server ended).

   One timer and one set of listeners per mount, all removed when the account signs out or changes. Activity in this
   tab while the warning is open does not answer it (only the buttons do), but activity reported by another tab does,
   because the same sign-in is in use there. Tabs share only the time of their latest activity, over a BroadcastChannel,
   never through storage. A hidden tab's timers are slowed by the browser, so it may sign out up to about a minute late;
   it checks again as soon as it is shown.

   The warning must be seen whatever is open, so it is drawn as the security-key confirmation is
   (components/ActionConfirmation.tsx): portaled to <body>, in a layer of its own (LAYER). Drawn in place at z-index 60
   it was covered by any design-system dialog (also 60, portaled to the end of <body> when it opens) and by that
   confirmation (65), while still taking Escape and Tab as the topmost dialog. It is drawn above the confirmation too:
   the countdown runs whatever is open, and the sign-out answers an open confirmation no. */

/** The layer the warning is drawn in: above every page dialog (z-index 60) and the security-key confirmation (65), below
 *  the toasts (70). */
const LAYER = "relative z-[68]";

export function IdleSignOut() {
  const { logout, sessionExpiresAt } = useAuth();
  const last = useRef(0);        // latest activity, in this tab or reported by another
  const shared = useRef(0);      // when this tab last reported its activity
  const warning = useRef(false); // the warning is open (refs: listeners read them between renders)
  const leaving = useRef(false); // the sign-out has started; nothing more is scheduled
  const timer = useRef<number | undefined>(undefined);
  const channel = useRef<BroadcastChannel | null>(null);
  const stayButton = useRef<HTMLButtonElement>(null);
  const [remaining, setRemaining] = useState<number | null>(null);  // null: no warning
  const [signingOut, setSigningOut] = useState(false);
  const textId = useId();
  const noteId = useId();

  const share = useCallback((at: number) => {
    shared.current = at;
    try { channel.current?.postMessage({ type: ACTIVITY_MESSAGE, at }); } catch {}
  }, []);

  /** Signs out through the usual sign-out. `automatic`: the countdown ended, so the sign-in page says the session ended. */
  const signOut = useCallback((automatic: boolean) => {
    if (leaving.current) return;
    leaving.current = true;
    window.clearTimeout(timer.current);
    setSigningOut(true);
    if (automatic) { try { sessionStorage.setItem(SESSION_ENDED_KEY, "1"); } catch {} }
    void logout();
  }, [logout]);

  /** Works out where the idle period stands and schedules the next check: the only timer, replaced on every call. */
  const check = useCallback(() => {
    if (leaving.current) return;
    window.clearTimeout(timer.current);
    const now = Date.now();
    const state = idleState(now, last.current);
    if (state.phase === "expired") { signOut(true); return; }
    warning.current = state.phase === "warning";
    if (state.phase === "warning") {
      setRemaining(state.remainingMs);
      timer.current = window.setTimeout(check, nextTickIn(state.remainingMs));
    } else {
      setRemaining(null);
      timer.current = window.setTimeout(check, state.warnAt - now);
    }
  }, [signOut]);

  /** The person answered the warning: a new idle period starts here and in the other tabs. No request is made. */
  const stay = useCallback(() => {
    if (leaving.current) return;
    const now = Date.now();
    last.current = now;
    share(now);
    check();
  }, [check, share]);

  useEffect(() => {
    const now = Date.now();
    last.current = now;  // signing in, or opening this tab, is activity
    const ch = typeof BroadcastChannel === "function" ? new BroadcastChannel(ACTIVITY_CHANNEL) : null;
    channel.current = ch;
    const onActivity = () => {
      if (warning.current || leaving.current) return;
      const at = Date.now();
      last.current = at;
      if (at - shared.current >= SHARE_EVERY_MS) share(at);
    };
    const onReport = (e: MessageEvent) => {
      const at = activityTime(e.data, Date.now());
      if (at === null || at <= last.current) return;
      last.current = at;
      if (warning.current) check();  // the person is active in another tab: the warning here closes
    };
    const onShown = () => { if (document.visibilityState === "visible") check(); };
    const options = { capture: true, passive: true } as const;
    for (const type of ACTIVITY_EVENTS) window.addEventListener(type, onActivity, options);
    ch?.addEventListener("message", onReport);
    document.addEventListener("visibilitychange", onShown);
    share(now);
    check();
    return () => {
      window.clearTimeout(timer.current);
      for (const type of ACTIVITY_EVENTS) window.removeEventListener(type, onActivity, options);
      ch?.removeEventListener("message", onReport);
      ch?.close();
      channel.current = null;
      document.removeEventListener("visibilitychange", onShown);
    };
  }, [check, share]);

  const open = remaining !== null || signingOut;
  // The warning opens on "Stay signed in", the choice that loses nothing, rather than on the first button (the dialog's
  // own initial focus, which runs first).
  useEffect(() => { if (open) stayButton.current?.focus(); }, [open]);

  const ends = sessionEndText(sessionExpiresAt, Date.now());
  // Nothing is drawn (and <body> is not touched) until a warning is due.
  if (!open) return null;
  return createPortal(
    <div className={LAYER}>
      <Modal open={open} onClose={stay} title={signingOut ? "Signing you out" : "You'll be signed out soon"} size="sm" busy={signingOut}>
        {signingOut ? (
          <p role="status" className="text-[13px] leading-5 text-slate-700">Signing you out of Zoiko Assure…</p>
        ) : (
          <>
            <p id={textId} className="text-[13px] leading-5 text-slate-700">
              You haven&apos;t been active in Zoiko Assure for at least {durationText(IDLE_SIGN_OUT_MS - IDLE_WARNING_MS)}. To protect the platform,
              the Super Admin is signed out on this device after {durationText(IDLE_SIGN_OUT_MS)} without activity.
            </p>
            <p role="timer" className="mt-3 text-[13px] text-slate-700">
              Signing out in <span className="text-[20px] font-semibold tabular-nums text-slate-900">{countdown(remaining ?? 0)}</span>
            </p>
            <p id={noteId} className="mt-3 text-[12px] leading-4 text-slate-500">
              This is a safeguard in your browser, not a server setting. Staying signed in doesn&apos;t extend your sign-in
              {ends ? <>, which the server ends at {ends} whatever you do</> : <>, which the server ends at its fixed time whatever you do</>}.
            </p>
            <div className="mt-4 flex flex-wrap justify-end gap-2">
              <button type="button" className="btn-ghost" onClick={() => signOut(false)}>Sign out now</button>
              <button ref={stayButton} type="button" className="btn-primary" aria-describedby={`${textId} ${noteId}`} onClick={stay}>Stay signed in</button>
            </div>
          </>
        )}
      </Modal>
    </div>,
    document.body,
  );
}
