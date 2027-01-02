"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, authHeaders } from "./api";
import { useActor } from "./actor";

/* Calls the server-side bridge (app/api/assistant-admin), never Evidox itself: the browser holds only its own session token.
   Errors arrive as { error: { message } } and surface as ApiError, so ErrorBox and the usual wording apply. */
const BASE = "/api/assistant-admin";

export async function adminCall<T = any>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/${path}`, {
      method, cache: "no-store", signal: AbortSignal.timeout(method === "GET" ? 30_000 : 60_000),
      headers: { ...authHeaders(), ...(body !== undefined ? { "Content-Type": "application/json" } : {}) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw new ApiError(0, null, undefined, method, (e as any)?.name === "TimeoutError" ? "timeout" : "network");
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(res.status, data?.error?.message ?? "The request could not be completed.", undefined, method);
  return data as T;
}

/** Reads `path` through the bridge for the signed-in person; `reload()` reads it again. Newest read wins. */
export function useAdmin<T = any>(path: string | null) {
  const { actorId } = useActor();
  const [state, setState] = useState<{ data: T | null; error: unknown; loading: boolean }>({ data: null, error: null, loading: !!path });
  const newest = useRef(0);
  const read = useCallback(async () => {
    const mine = ++newest.current;
    if (!path || !actorId) { setState({ data: null, error: null, loading: false }); return; }
    setState((s) => ({ ...s, error: null, loading: true }));
    try {
      const data = await adminCall<T>("GET", path);
      if (mine === newest.current) setState({ data, error: null, loading: false });
    } catch (error) {
      if (mine === newest.current) setState((s) => ({ data: s.data, error, loading: false }));
    }
  }, [path, actorId]);
  useEffect(() => { void read(); }, [read]);
  return { ...state, reload: read };
}
