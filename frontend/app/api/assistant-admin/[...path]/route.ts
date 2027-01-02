import { NextResponse, type NextRequest } from "next/server";
import { planCall, type Key } from "@/lib/assistantAdmin";

/* Server-side bridge for the assistant's two restricted screens (WF-OPS-01, WF-KB-01 / 01B). Evidox accepts only service keys,
   so the browser never calls it: it calls this route with its own session token, and this route
     1. asks the platform who that session belongs to (GET /auth/session), so a forged or expired token gets nothing;
     2. lets lib/assistantAdmin.ts planCall decide, from that person's roles, whether the call is allowed, and which single
        Evidox call it becomes (a fixed list, with the body rebuilt from a whitelist: this is not a general proxy);
     3. adds the service key from this server's environment and forwards it, with the person's name and editorial role for
        Evidox's own separation-of-duties check and audit.
   Keys and the Evidox address are server-only environment variables (never NEXT_PUBLIC_): see .env.example. Nothing here is
   cached, and an upstream error shows only its message, never its internals. */
export const dynamic = "force-dynamic";

const KEYS: Record<Key, string> = { ops_read: "EVIDOX_ADMIN_OPS_READ_KEY", ops_incident: "EVIDOX_ADMIN_OPS_INCIDENT_KEY", editorial: "EVIDOX_ADMIN_EDITORIAL_KEY" };
const BODY_MAX = 4096;
const json = (status: number, body: unknown) => NextResponse.json(body, { status, headers: { "Cache-Control": "no-store" } });
const fail = (status: number, message: string) => json(status, { error: { message } });

async function handle(req: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  const { path } = await ctx.params;
  // A browser sends Origin on cross-site writes; this route is only ever called by the app's own pages.
  const origin = req.headers.get("origin");
  if (origin && origin !== req.nextUrl.origin) return fail(403, "Forbidden.");
  const auth = req.headers.get("authorization") ?? "";
  if (!/^Bearer .{8,}$/.test(auth)) return fail(401, "Sign in to continue.");

  let body: unknown;
  if (req.method === "POST") {
    const raw = await req.text();
    if (raw.length > BODY_MAX) return fail(413, "The request is too large.");
    try { body = raw ? JSON.parse(raw) : undefined; } catch { return fail(422, "The request body must be valid JSON."); }
  }

  const apiBase = (process.env.API_INTERNAL_URL || process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api").replace(/\/$/, "");
  let me: any;
  try {
    const s = await fetch(`${apiBase}/auth/session`, { headers: { Authorization: auth }, cache: "no-store", signal: AbortSignal.timeout(10_000) });
    if (s.status === 401) return fail(401, "Your session has ended. Sign in again.");
    if (!s.ok) return fail(502, "Could not confirm your session. Try again.");
    const body = await s.json();
    me = body?.actor;                                        // GET /auth/session answers { actor, expires_at }
    if (typeof me?.actor_id !== "string" || (me.status && me.status !== "ACTIVE")) return fail(401, "Your session has ended. Sign in again.");
  } catch { return fail(502, "Could not confirm your session. Try again."); }

  const plan = planCall(req.method, path ?? [], body, me);
  if (!plan.ok) return fail(plan.status, plan.message);

  const base = (process.env.EVIDOX_ADMIN_BASE || "").replace(/\/$/, "");
  const key = process.env[KEYS[plan.key]] || "";
  if (!base || !key) return fail(503, "The assistant administration service is not configured on this server.");

  const headers: Record<string, string> = { Authorization: `Bearer ${key}`, Accept: "application/json" };
  if (plan.actor && plan.role) { headers["X-Editorial-Actor"] = plan.actor; headers["X-Editorial-Role"] = plan.role; }
  if (plan.body) headers["Content-Type"] = "application/json";
  try {
    const r = await fetch(`${base}/internal/v1/evidox${plan.upstream}`, {
      method: plan.method, headers, body: plan.body ? JSON.stringify(plan.body) : undefined,
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(15_000),
    });
    const data = await r.json().catch(() => null);
    if (!r.ok) {
      const message = typeof data?.error?.message === "string" ? data.error.message : r.status === 403 ? "The assistant service refused this request." : "The assistant service could not complete this.";
      return fail(r.status === 403 ? 502 : r.status >= 500 ? 502 : r.status, message);   // its own 403 means this server's key is wrong, not that the person lacks access
    }
    return json(200, data);
  } catch { return fail(504, "The assistant service did not answer. Try again."); }
}

export { handle as GET, handle as POST };
