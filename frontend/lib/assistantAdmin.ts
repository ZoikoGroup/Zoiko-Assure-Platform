/* Who may use the two restricted assistant screens, and exactly which calls the server-side bridge will make for them
   (WF-OPS-01 health and safety switch; WF-KB-01 / 01B source and answer review). Pure functions and constants only, with no
   imports, so lib/assistantAdmin.test.mjs runs the same rules the bridge (app/api/assistant-admin) and the screens use.

   Why a bridge: Evidox is its own service and accepts only service keys, never a browser. The keys live in the server's
   environment (EVIDOX_ADMIN_*), never in the page. Before anything is forwarded, the bridge asks the platform who holds the
   session (GET /auth/session) and applies `planCall`. It forwards only the fixed calls below, with fields rebuilt from a
   whitelist, so it is not a general proxy. Evidox then enforces separation of duties, reasons and audit again itself.

   People and roles (a proposal to confirm under the content-governance decision, D-03):
     Zoiko Super Admin (platform persona) ........ WF-OPS-01: read health and counters, and use the safety switch
     content_author ............................... editor            drafts and submits
     content_peer_review, content_legal_review .... reviewer          approves, sends back, revokes, withdraws
     content_release .............................. release_manager   revokes and withdraws
   Presentation and first gate only: Evidox refuses anything its own rules do not allow. */

export type EditorialRole = "editor" | "reviewer" | "release_manager";
export type SessionLike = {
  actor_id?: string | null; display_name?: string | null; actor_type?: string | null;
  tenant_id?: string | null; permissions?: readonly string[] | null;
};

export const PLATFORM_PERMISSION = "manage_organisations";
const PERMISSION_ROLE: Record<string, EditorialRole> = {
  content_author: "editor", content_peer_review: "reviewer", content_legal_review: "reviewer", content_release: "release_manager",
};
export const REASON_CODES = ["verification_integrity_issue", "provider_incident", "source_incident", "cost_abuse", "other"] as const;
export const REVOKE_REASONS = ["source_withdrawn", "licence_ended", "inaccurate_content", "legal_request", "other"] as const;

/** The signed-in person is the platform Super Admin: no organisation, and the platform permission. */
export const isPlatformAdmin = (me: SessionLike | null | undefined) =>
  !!me && me.actor_type !== "SERVICE" && !me.tenant_id && !!me.permissions?.includes(PLATFORM_PERMISSION);

/** The editorial roles this person's content permissions give them (never for an organisation member). */
export function editorialRoles(me: SessionLike | null | undefined): EditorialRole[] {
  if (!me || me.tenant_id) return [];
  const out = new Set<EditorialRole>();
  for (const p of me.permissions ?? []) if (PERMISSION_ROLE[p]) out.add(PERMISSION_ROLE[p]);
  return [...out];
}

export const canUseOps = isPlatformAdmin;
export const canReviewSources = (me: SessionLike | null | undefined) => editorialRoles(me).length > 0;

/** The name Evidox records in its audit: the person's display name and the start of their id (two people with one name stay
 *  apart, and separation of duties compares these). Only characters Evidox accepts; never empty for a signed-in person. */
export function actorName(me: SessionLike): string {
  const id = String(me.actor_id ?? "").replace(/[^A-Za-z0-9]/g, "").slice(0, 8);
  const name = String(me.display_name ?? "").replace(/[^\p{L}\p{N}_ .,'@-]/gu, "").trim().slice(0, 60);
  return `${name || "Staff"} (${id || "unknown"})`.slice(0, 80);
}

export type Key = "ops_read" | "ops_incident" | "editorial";
export type Plan =
  | { ok: true; method: "GET" | "POST"; upstream: string; key: Key; actor?: string; role?: EditorialRole; body?: Record<string, unknown> }
  | { ok: false; status: number; message: string };

const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{1,59}$/;
const REV = /^r[0-9]{1,6}$/;
const INCIDENT = /^[A-Za-z0-9_-]{4,64}$/;
const no = (status: number, message: string): Plan => ({ ok: false, status, message });
const text = (v: unknown, max: number) => (typeof v === "string" && v.trim().length > 0 && v.length <= max ? v : null);

/** Which of the person's roles may perform `action`, in the order they are preferred; Evidox checks again. */
const NEEDS: Record<string, EditorialRole[]> = {
  submit: ["editor"], approve: ["reviewer"], reject: ["reviewer"], revoke: ["reviewer", "release_manager"], withdraw: ["reviewer", "release_manager"],
};

/** The one call the bridge will make for this request, or why it refuses. `segments` are the path parts after
 *  /api/assistant-admin/; `body` is the parsed JSON (anything else is treated as absent). */
export function planCall(method: string, segments: string[], body: unknown, me: SessionLike | null | undefined): Plan {
  if (!me) return no(401, "Sign in to continue.");
  if (me.actor_type && me.actor_type !== "HUMAN") return no(403, "Only a signed-in person may use this.");
  const m = method.toUpperCase();
  if (m !== "GET" && m !== "POST") return no(405, "Method not allowed.");
  const [area, a, b, c] = segments;
  const obj = body && typeof body === "object" && !Array.isArray(body) ? (body as Record<string, unknown>) : null;

  if (area === "ops") {
    if (!canUseOps(me)) return no(403, "Assistant operations are for the Zoiko platform administrator.");
    if (m === "GET" && a === "summary" && segments.length === 2) return { ok: true, method: "GET", upstream: "/ops/summary", key: "ops_read" };
    if (m === "POST" && a === "disable-generation" && segments.length === 2) {
      const incident = text(obj?.incident_id, 64), reason = obj?.reason_code;
      if (!incident || !INCIDENT.test(incident) || !REASON_CODES.includes(reason as never) || obj?.confirm !== true)
        return no(422, "Give an incident reference (4 to 64 letters, digits, - or _), a reason, and confirm.");
      return { ok: true, method: "POST", upstream: "/disable-generation", key: "ops_incident",
        body: { incident_id: incident, reason_code: reason, requested_state: "disabled" } };
    }
    return no(404, "Not found.");
  }

  if (area !== "editorial") return no(404, "Not found.");
  const roles = editorialRoles(me);
  if (!roles.length) return no(403, "Source review is for Zoiko content staff.");
  const actor = actorName(me);
  const read = (upstream: string): Plan => ({ ok: true, method: "GET", upstream, key: "editorial", actor, role: roles[0] });

  if (m === "GET") {
    if (segments.length === 2 && ["sources", "faqs", "releases", "audit"].includes(a)) return read(`/editorial/${a}`);
    if (segments.length === 4 && a === "sources" && ID.test(b ?? "") && REV.test(c ?? "")) return read(`/editorial/sources/${b}/${c}`);
    return no(404, "Not found.");
  }

  // writes: sources/{id}/{rev}/{action} and faqs/{kb}/{action}
  let upstream: string, action: string;
  if (segments.length === 5 && a === "sources" && ID.test(b ?? "") && REV.test(c ?? "") && ["submit", "approve", "revoke"].includes(segments[4])) {
    action = segments[4]; upstream = `/editorial/sources/${b}/${c}/${action}`;
  } else if (segments.length === 4 && a === "faqs" && ID.test(b ?? "") && ["submit", "approve", "reject", "withdraw"].includes(c ?? "")) {
    action = c as string; upstream = `/editorial/faqs/${b}/${action}`;
  } else return no(404, "Not found.");

  const role = NEEDS[action].find((r) => roles.includes(r));
  if (!role) return no(403, `Your role cannot ${action} this. It needs ${NEEDS[action].join(" or ").replace("_", " ")}.`);
  let out: Record<string, unknown> | undefined;
  if (action === "revoke" && a === "sources") {
    const code = obj?.reason_code;
    if (!REVOKE_REASONS.includes(code as never)) return no(422, "Choose a reason for the revocation.");
    out = { reason_code: code };
  } else if (action !== "submit") {
    const reason = text(obj?.reason, 300);
    if (!reason) return no(422, "Enter a reason (up to 300 characters).");
    out = { reason };
  }
  return { ok: true, method: "POST", upstream, key: "editorial", actor, role, ...(out ? { body: out } : {}) };
}

/** UI: why `person` cannot approve a source revision or answer they wrote or sent for review (Evidox also refuses it). */
export const isOwnWork = (me: SessionLike | null | undefined, ...names: (string | null | undefined)[]) =>
  !!me && names.includes(actorName(me));
