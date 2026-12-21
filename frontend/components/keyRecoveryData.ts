"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "@/lib/api";
import { RECOVERY_REQUESTS, nextRecoveryExpiry, recoveryList, type RecoveryList, type StaffName } from "@/lib/keyRecovery";

/* The lost-key recovery read (T8): GET /auth/webauthn/recovery-requests, shared by the recovery screens
   (components/KeyRecovery.tsx) and the Action Queue (components/platformQueue.tsx). It imports no screen, so either can
   use it without importing the other. The rules and wording are lib/keyRecovery.ts. */

/** The staff directory (GET /actors, served to the Super Admin role: Zoiko staff accounts only, and not audited), which
 *  names the people asking. Read only when someone else's request awaits a decision. */
export const STAFF_DIRECTORY = "/actors?actor_type=HUMAN";

export type RecoveryData = { list: RecoveryList; names: StaffName[] | null; readAt: string };

/** GET /auth/webauthn/recovery-requests, and, with `names` and a request from someone else waiting, the staff directory
 *  to name who asked. Without that directory (not asked for, refused or failed), requests are named by account ID: the
 *  requests themselves are never held back for it. An answer that is not the list's shape is an unreadable answer. */
export async function readRecoveryRequests({ fresh = false, names = false }: { fresh?: boolean; names?: boolean } = {}): Promise<RecoveryData> {
  const list = recoveryList(await api<unknown>(RECOVERY_REQUESTS, fresh ? { fresh: true } : undefined));
  if (!list) throw new ApiError(0, null, undefined, "GET", "malformed");
  let staff: StaffName[] | null = null;
  if (names && list.awaiting_decision.length) {
    try {
      const rows = await api<unknown>(STAFF_DIRECTORY, fresh ? { fresh: true } : undefined);
      staff = Array.isArray(rows) ? rows.filter((r): r is StaffName => !!r && typeof r === "object" && typeof (r as StaffName).actor_id === "string") : null;
    } catch {
      staff = null;
    }
  }
  return { list, names: staff, readAt: new Date().toISOString() };
}

export type RecoveryRequests = {
  data: RecoveryData | null; error: unknown; loading: boolean;
  /** Reads the list again from the server (never sharing a read already in flight). */
  reload: () => Promise<void>;
  /** Applies a change this page made to the list held (a request sent), retiring any read in flight. */
  update: (change: (list: RecoveryList) => RecoveryList) => void;
};

/** The recovery requests, read once when first `enabled` and again on reload(). A failed read clears the list, so a list
 *  that may be out of date is never shown as the current one. */
export function useRecoveryRequests({ names, enabled = true }: { names: boolean; enabled?: boolean }): RecoveryRequests {
  const [state, setState] = useState<{ data: RecoveryData | null; error: unknown; loading: boolean }>({ data: null, error: null, loading: enabled });
  const seq = useRef(0);
  const load = useCallback(async (fresh: boolean) => {
    const mine = ++seq.current;
    setState((s) => ({ ...s, error: null, loading: true }));
    try {
      const data = await readRecoveryRequests({ fresh, names });
      if (mine === seq.current) setState({ data, error: null, loading: false });
    } catch (e) {
      if (mine === seq.current) setState({ data: null, error: e, loading: false });
    }
  }, [names]);
  // Once, when first wanted. React's development double-invocation re-runs effects on the same instance, so the ref
  // keeps it from reading twice.
  const started = useRef(false);
  useEffect(() => {
    if (!enabled || started.current) return;
    started.current = true;
    void load(false);
  }, [enabled, load]);
  const reload = useCallback(() => load(true), [load]);
  const update = useCallback((change: (list: RecoveryList) => RecoveryList) => {
    seq.current++;  // a change made here is newer than any read still in flight
    setState((s) => (s.data ? { data: { ...s.data, list: change(s.data.list) }, error: null, loading: false } : s));
  }, []);
  return { ...state, reload, update };
}

/** The time requests are judged by (lib/keyRecovery.ts recoveryState): when `list` was read, and again just after each
 *  pending request's expiry, so a request left on screen is never shown as waiting, or offered a decision, past it. It
 *  makes no request. `list` must keep its identity between reads (a held list, not one built on each render). */
export function useRecoveryClock(list: RecoveryList | null | undefined): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { setNow(Date.now()); }, [list]);
  useEffect(() => {
    const next = nextRecoveryExpiry([...(list?.own ?? []), ...(list?.awaiting_decision ?? [])], now);
    if (next === null) return;
    // A timer holds at most 2^31 - 1 ms (about 24.8 days); an expiry further off is simply checked again then.
    const timer = setTimeout(() => setNow(Date.now()), Math.min(Math.max(next - Date.now(), 0) + 500, 2_147_483_647));
    return () => clearTimeout(timer);
  }, [list, now]);
  return now;
}
