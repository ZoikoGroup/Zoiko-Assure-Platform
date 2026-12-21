/* When the shared organisation-registry snapshot (components/RegistrySnapshot.tsx, SA4 · FE-04) may be taken as current,
   so that a Super Admin screen opening uses it without reading GET /platform/organisations again. The provider keeps
   the rows; these are only its rules, kept apart so they can be run (lib/registrySnapshot.test.mjs). No imports, no
   requests, no clock of its own: every time is passed in.

   A read that succeeds makes the snapshot current, unless, since it started:
   - it was superseded by a later read (which decides instead), or
   - a change of unknown outcome marked the snapshot out of date (invalidate): the change may have landed after the
     server answered the read; or
   - a change was reported still being carried out (unsettle: 409 idempotency_in_progress, SA5 BE-04). Such a change can
     land at any moment and nothing tells the browser when, so no read that starts before `settleMs` after the latest
     such report is taken as current, however it ends: every screen opened meanwhile reads the registry again and shows
     the change once it has landed. Closing the dialog that was told changes none of this. Refresh always reads. */

/** One read of the registry, from its start. */
export type RegistryRead = { readonly startedAt: number; invalidated: boolean };

export function registryCurrency(settleMs: number) {
  let current = false;
  let unsettledUntil = 0;
  let latest: RegistryRead | null = null;  // the read whose answer counts; an earlier one has been superseded
  return {
    /** Whether the snapshot may be used without reading the registry again. */
    isCurrent: (): boolean => current,
    /** No read started before this time (ms) is taken as current. */
    unsettledUntil: (): number => unsettledUntil,
    /** A read starts at `now`; it supersedes any read still under way. */
    readStarted(now: number): RegistryRead {
      latest = { startedAt: now, invalidated: false };
      return latest;
    },
    /** `read` succeeded: whether the snapshot is current now. A superseded read decides nothing. */
    readSucceeded(read: RegistryRead): boolean {
      if (read !== latest) return current;
      latest = null;
      current = !read.invalidated && read.startedAt >= unsettledUntil;
      return current;
    },
    /** `read` failed: the snapshot is not current (unless the read was superseded, when the later one decides). */
    readFailed(read: RegistryRead): void {
      if (read !== latest) return;
      latest = null;
      current = false;
    },
    /** A change of unknown outcome: the snapshot, and any read under way, may not show it. */
    invalidate(): void {
      current = false;
      if (latest) latest.invalidated = true;
    },
    /** A change reported still being carried out at `now`: as invalidate, and no read starting before `now + settleMs`
     *  is taken as current. A later report extends the time; nothing shortens it. */
    unsettle(now: number): void {
      current = false;
      if (latest) latest.invalidated = true;
      unsettledUntil = Math.max(unsettledUntil, now + settleMs);
    },
  };
}

export type RegistryCurrency = ReturnType<typeof registryCurrency>;
