/* People's names from the directory (GET /actors), read once and reused across screens for one session (T4.10).

   Every screen that names people (lib/people.ts useActorNames) read the whole directory again each time it opened,
   although nothing on those screens changes it. This store keeps the names from one read for DIRECTORY_FRESH_MS:
   - Kept for one key: the session token, the account, its organisation and its permissions (directoryKey). A new
     sign-in, another tab switching account, a security-key step-up or a change of permissions is another key. It is
     read again, the earlier key's names are dropped at once and never shown for it, and a read still answering for
     the earlier key is not kept. There is one entry, so a second account's names are never held beside the first.
   - Names only: each row's actor_id and display_name. The rest of a directory row (roles, account status, email,
     authority basis) describes access and is not kept. Team & Access reads it itself every time (lib/usePagedList.ts).
   - A failed read is not kept: it drops the names it could not refresh, and the next screen reads again. An answer is
     kept only if nothing newer has replaced its read (a newer read, another key, an invalidation) and the session it
     was read for is still the stored one.
   - After DIRECTORY_FRESH_MS, or once invalidated (Team & Access after a change to someone's access), the names stay
     shown while they are read again, and the new answer replaces them. With nothing showing them, an invalidation
     drops them.
   - Browser only: no token means no read, so nothing is read or kept while rendering on the server and nothing is
     shared between requests. Signing out drops the names once no screen shows them.
   Pure (no React, no fetch), so lib/actorDirectory.test.mjs runs it with a stand-in read and clock. The app's one
   store and its hook are in lib/useActorDirectory.ts. */

/** What is kept of a directory row: the account's ID and name. */
export type ActorName = { readonly actor_id: string; readonly display_name: string };

/** The account a directory is read for: lib/actor.tsx Me, or any value with these fields. */
export type DirectoryAccount = { actor_id: string; tenant_id: string | null; permissions: readonly string[] };

/** How long one read's names are reused before they are read again (ms). */
export const DIRECTORY_FRESH_MS = 60_000;

/** The key a directory read is kept under, or null when there is nothing to read (no session, no account). Built from
 *  the session token, the account, its organisation (null for Zoiko staff) and its permissions (each once, sorted). */
export function directoryKey(token: string | null | undefined, me: DirectoryAccount | null | undefined): string | null {
  if (!token || !me || typeof me.actor_id !== "string" || !me.actor_id || !Array.isArray(me.permissions)) return null;
  return JSON.stringify([token, me.actor_id, me.tenant_id ?? null, [...new Set(me.permissions)].sort()]);
}

/** A directory answer reduced to what is kept: the rows that carry a string actor_id and display_name, frozen. Null if
 *  the answer is not a list. */
export function namesOf(body: unknown): readonly ActorName[] | null {
  if (!Array.isArray(body)) return null;
  const rows: ActorName[] = [];
  for (const row of body) {
    const { actor_id, display_name } = (row ?? {}) as Record<string, unknown>;
    if (typeof actor_id === "string" && typeof display_name === "string") rows.push(Object.freeze({ actor_id, display_name }));
  }
  return Object.freeze(rows);
}

export type ActorDirectoryOptions = {
  /** Reads GET /actors for the stored session. `fresh`: ask the server itself, not join a read already in flight. */
  read: (fresh: boolean) => Promise<unknown>;
  /** The session token stored now (null when signed out, or on the server). */
  token: () => string | null;
  /** A monotonic clock in ms (performance.now in the browser). */
  now: () => number;
  /** How long a read's names are reused. Default DIRECTORY_FRESH_MS. */
  freshMs?: number;
};

export type ActorDirectory = {
  /** For useSyncExternalStore: called after every change to what snapshot() returns. */
  subscribe: (listener: () => void) => () => void;
  /** The names held for `key`, or null. Pure: the same rows until the store changes. */
  snapshot: (key: string | null) => readonly ActorName[] | null;
  /** Makes sure `key`'s names are held or being read. `token` is the session `key` was built with: nothing is read
   *  unless it is still the stored one. */
  ensure: (key: string | null, token: string | null) => void;
  /** Something may have changed the directory: a read under way is not kept, and the names are read again. */
  invalidate: () => void;
};

type Entry = { key: string; token: string; rows: readonly ActorName[]; at: number };
type Want = { key: string; token: string };

export function createActorDirectory({ read, token, now, freshMs = DIRECTORY_FRESH_MS }: ActorDirectoryOptions): ActorDirectory {
  let entry: Entry | null = null;
  let pending: Want | null = null;  // the read whose answer is wanted; replaced or cleared to retire it
  let wanted: Want | null = null;   // the key the screens last asked for
  const listeners = new Set<() => void>();
  const notify = () => { for (const listener of [...listeners]) listener(); };
  const drop = () => { if (entry) { entry = null; notify(); } };
  const fresh = (e: Entry) => { const age = now() - e.at; return age >= 0 && age < freshMs; };

  function start(want: Want, askServer: boolean) {
    const mine: Want = { ...want };
    pending = mine;
    let answer: Promise<unknown>;
    try { answer = read(askServer); } catch (e) { answer = Promise.reject(e); }
    answer.then(
      (body) => {
        if (pending !== mine) return;          // replaced: a newer read, another key or an invalidation
        pending = null;
        if (token() !== mine.token) return;    // the session it was read for is no longer the stored one
        const rows = namesOf(body);
        if (!rows) { if (entry?.key === mine.key) drop(); return; }
        entry = { key: mine.key, token: mine.token, rows, at: now() };
        notify();
      },
      () => {
        if (pending !== mine) return;
        pending = null;
        if (entry?.key === mine.key) drop();   // a failure is not kept, nor the names it could not refresh
      });
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
        // Signed out and nothing shows the names any more: they are not kept on this device.
        if (!listeners.size && !token()) { entry = null; pending = null; wanted = null; }
      };
    },
    snapshot(key) {
      return key !== null && entry?.key === key ? entry.rows : null;
    },
    ensure(key, sent) {
      if (!key || !sent || token() !== sent) return;  // no session, or this render is behind the stored one
      wanted = { key, token: sent };
      if (entry && entry.key !== key) drop();         // another key's names: never kept beside these
      if (pending && pending.key !== key) pending = null;
      if (entry && fresh(entry)) return;
      if (pending) return;                            // being read for this key: the screens share that answer
      start(wanted, false);
    },
    invalidate() {
      pending = null;                                 // a read under way may answer from before the change: not kept
      const target = entry ?? wanted;
      if (!listeners.size || !target || token() !== target.token) { drop(); return; }
      if (entry) entry = { ...entry, at: -Infinity }; // still shown until the new answer replaces it
      start({ key: target.key, token: target.token }, true);
    },
  };
}
