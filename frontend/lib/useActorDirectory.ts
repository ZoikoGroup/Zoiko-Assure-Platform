"use client";

import { useEffect, useSyncExternalStore } from "react";
import { api, getToken } from "./api";
import { createActorDirectory, directoryKey, type ActorName, type DirectoryAccount } from "./actorDirectory";

/* The app's one directory-names store (lib/actorDirectory.ts, T4.10). It reads GET /actors through api() for the
   stored session. After invalidateActorDirectory() the read asks the server itself (api `fresh`), rather than joining a
   read already in flight that may answer from before the change. Its clock is the page's monotonic clock, so changing
   the computer's time neither extends nor shortens how long names are reused. */
const directory = createActorDirectory({
  read: (fresh) => api<unknown>("/actors", fresh ? { fresh: true } : undefined),
  token: getToken,
  now: () => performance.now(),
});

/** The names in `me`'s directory (null: nothing to read, so nothing is requested), from the latest read for this session,
 *  account, organisation and permissions. A screen that opens within a minute of that read shows them at once and makes
 *  no request (lib/actorDirectory.ts). */
export function useActorDirectory(me: DirectoryAccount | null): readonly ActorName[] | null {
  const token = me ? getToken() : null;
  const key = directoryKey(token, me);
  const rows = useSyncExternalStore(directory.subscribe, () => directory.snapshot(key), () => null);
  useEffect(() => { directory.ensure(key, token); }, [key, token]);
  return rows;
}

/** After a change that may touch the directory (Team & Access, app/admin/users/page.tsx), the names are read again.
 *  Until the new answer arrives, the screen keeps showing the names it already has. */
export function invalidateActorDirectory() {
  directory.invalidate();
}
