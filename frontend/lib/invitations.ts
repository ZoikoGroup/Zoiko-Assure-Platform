/* Organisation employee invitations (backend app/invitations.py; migration 0024): the rules the Team & Access invitation
   drawer, the pending-invitations list and the public acceptance page (/accept-invitation) share. The backend decides
   every outcome: who may invite, which roles an invitation may propose (GET /invitations/options lists exactly those
   for the signed-in administrator), what acceptance grants. This module only validates for early feedback, builds the
   request body and words the answers. No React and no requests, so lib/invitations.test.mjs runs it in Node. */

/** Organisation scope or one legal entity, as the role registry assigns them (ZA-IAM-001 IAM-REQ-010). */
export type ScopeType = "TENANT" | "LEGAL_ENTITY";

export type InvitedRole = {
  role_code: string; scope_type: ScopeType; scope_id: string | null; valid_from: string | null; valid_to: string | null;
  entity_name?: string | null;
};

/** PENDING, ACCEPTED and REVOKED are stored; EXPIRED is a pending invitation whose link has expired. */
export type InvitationStatus = "PENDING" | "EXPIRED" | "ACCEPTED" | "REVOKED";

export type Invitation = {
  invitation_id: string; email: string; display_name: string; principal_type: string; roles: InvitedRole[];
  reason: string; status: InvitationStatus; invited_by: string; invited_by_name?: string | null; created_at: string;
  expires_at: string; send_count: number; last_sent_at: string; last_sent_by: string; last_sent_by_name?: string | null;
  accepted_at?: string | null; accepted_actor_id?: string | null; revoked_at?: string | null; revoked_by?: string | null;
  revoked_by_name?: string | null; revoke_reason?: string | null; delivery?: Delivery;
};

export type Delivery = "SMTP" | "DEVELOPMENT_OUTBOX" | "UNAVAILABLE";

export type GrantableRole = { role_code: string; scope_types: ScopeType[]; permissions: string[]; assigned_by_permission: string };
export type InvitationOptions = {
  roles: GrantableRole[]; entities: { entity_id: string; legal_name: string; country: string }[];
  principal_types: string[]; lifetime_hours: number; delivery: Delivery; email_available: boolean; policy_version: string;
};

/** What the acceptance page shows for a link (POST /auth/invitations/lookup). */
export type LinkView = {
  status: "PENDING"; organisation: string; display_name: string; email: string; invited_by_name?: string | null;
  roles: Omit<InvitedRole, "scope_id">[]; expires_at: string;
};

export const NAME_MIN = 2;
export const NAME_MAX = 120;
export const EMAIL_MAX = 200;
export const REASON_MIN = 3;
export const REASON_MAX = 500;
export const MAX_ROLES = 20;

/* ------------------------------------------------------------------------------------------------- the drawer */

export type RoleDraft = { role_code: string; scope_type: ScopeType; scope_id: string; valid_from: string; valid_to: string };
export type InviteDraft = { display_name: string; email: string; principal_type: string; roles: RoleDraft[]; reason: string };

// Deliberately loose: one @, something before it and a dot after it. The server validates the address itself.
const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** The first thing the administrator still has to fix, in plain words, or null when the invitation can be sent. */
export function inviteProblem(d: InviteDraft, options?: Pick<InvitationOptions, "roles"> | null, now: Date = new Date()): string | null {
  const name = d.display_name.trim();
  if (name.length < NAME_MIN) return "Enter the person's full name.";
  if (name.length > NAME_MAX) return `The name can be at most ${NAME_MAX} characters.`;
  const email = d.email.trim();
  if (!email) return "Enter the person's work email address.";
  if (email.length > EMAIL_MAX || !EMAIL.test(email)) return "Enter a valid email address, such as name@company.com.";
  if (d.principal_type !== "HUMAN") return "Only people can be invited.";
  if (d.roles.length > MAX_ROLES) return `An invitation can propose at most ${MAX_ROLES} roles.`;
  const seen = new Set<string>();
  for (const r of d.roles) {
    const rule = options?.roles.find((x) => x.role_code === r.role_code);
    if (!rule) return "Choose a role you can grant, or remove the empty role.";
    if (!rule.scope_types.includes(r.scope_type)) return "Choose a scope this role allows.";
    if (r.scope_type === "LEGAL_ENTITY" && !r.scope_id) return "Choose the legal entity for an entity-scoped role.";
    const key = `${r.role_code}|${r.scope_type}|${r.scope_type === "LEGAL_ENTITY" ? r.scope_id : ""}`;
    if (seen.has(key)) return "The same role is proposed twice at the same scope.";
    seen.add(key);
    const from = r.valid_from ? new Date(r.valid_from) : null;
    const to = r.valid_to ? new Date(r.valid_to) : null;
    if (from && Number.isNaN(from.getTime())) return "Enter a valid start date.";
    if (to && Number.isNaN(to.getTime())) return "Enter a valid end date.";
    if (from && from.getTime() < now.getTime() - 5 * 60_000) return "A role can't start in the past. Leave the start empty to start on acceptance.";
    if (to && to.getTime() <= (from ?? now).getTime()) return "A role's end must be after its start.";
  }
  const reason = d.reason.trim();
  if (reason.length < REASON_MIN) return `Give a reason (at least ${REASON_MIN} characters); it is recorded in the audit trail.`;
  if (reason.length > REASON_MAX) return `The reason can be at most ${REASON_MAX} characters.`;
  return null;
}

/** The POST /invitations body for a complete draft (inviteProblem(d) === null). Local datetime fields become instants. */
export function inviteBody(d: InviteDraft) {
  return {
    display_name: d.display_name.trim(), email: d.email.trim(), principal_type: d.principal_type,
    roles: d.roles.map((r) => ({
      role_code: r.role_code, scope_type: r.scope_type, scope_id: r.scope_type === "LEGAL_ENTITY" ? r.scope_id : null,
      valid_from: r.valid_from ? new Date(r.valid_from).toISOString() : null,
      valid_to: r.valid_to ? new Date(r.valid_to).toISOString() : null,
    })),
    reason: d.reason.trim(),
  };
}

/** A new role line: the first role the administrator may grant, at the first scope it allows. */
export function newRoleDraft(options: Pick<InvitationOptions, "roles" | "entities">): RoleDraft {
  const rule = options.roles[0];
  return { role_code: rule?.role_code ?? "", scope_type: rule?.scope_types.includes("TENANT") ? "TENANT" : (rule?.scope_types[0] ?? "TENANT"),
           scope_id: options.entities[0]?.entity_id ?? "", valid_from: "", valid_to: "" };
}

/** Whether the administrator could resend or withdraw `inv`, as the server decides it: every role it proposes must be
 *  one they may grant (an invitation proposing none, any role administrator). The server decides again. */
export function canManage(inv: Pick<Invitation, "roles" | "status">, grantable: readonly string[]): boolean {
  return (inv.status === "PENDING" || inv.status === "EXPIRED") && inv.roles.every((r) => grantable.includes(r.role_code));
}

/* -------------------------------------------------------------------------------------------------- wording */

export const STATUS_TEXT: Record<InvitationStatus, string> = {
  PENDING: "Pending", EXPIRED: "Expired", ACCEPTED: "Accepted", REVOKED: "Withdrawn",
};

/** How the invitation email left this deployment. Never "delivered": the server can't know that. */
export function deliveryText(delivery: Delivery | undefined | null): string {
  if (delivery === "SMTP") return "The invitation email was handed to the organisation's mail server for delivery.";
  if (delivery === "DEVELOPMENT_OUTBOX") {
    return "Development mode: the invitation email was written to the local development outbox and was not sent to anyone.";
  }
  return "Email isn't configured here, so invitations can't be sent.";
}

/** The acceptance page's state for a refused link (the server's error code), in fixed wording. */
export type LinkState = "invalid" | "expired" | "revoked" | "used" | "unavailable" | "account_exists" | "rate_limited" | "error";
const LINK_STATES: Record<string, LinkState> = {
  TOKEN_INVALID: "invalid", INVITATION_EXPIRED: "expired", INVITATION_REVOKED: "revoked", INVITATION_USED: "used",
  INVITATION_UNAVAILABLE: "unavailable", INVITATION_ACCOUNT_EXISTS: "account_exists", RATE_LIMITED: "rate_limited",
};
export function linkState(code: string | null | undefined, status?: number): LinkState {
  if (status === 429) return "rate_limited";
  return (code && LINK_STATES[code]) || "error";
}

export const LINK_TEXT: Record<LinkState, { title: string; text: string; signIn?: boolean }> = {
  invalid: { title: "This invitation link isn't valid",
             text: "The link is incomplete, or a newer invitation email replaced it. Open the most recent invitation email, or ask your administrator to send a new invitation." },
  expired: { title: "This invitation has expired", text: "Invitation links work for a limited time. Ask your administrator to send a new invitation." },
  revoked: { title: "This invitation was withdrawn", text: "Your administrator withdrew this invitation. Contact them if you still need access." },
  used: { title: "This invitation has already been used", text: "Its account has been set up. Sign in with your email address and password.", signIn: true },
  unavailable: { title: "This invitation can't be used now", text: "The organisation that invited you can't accept new members at the moment. Contact your administrator." },
  account_exists: { title: "You already have a Zoiko Assure account",
                    text: "This email address already has an account, so this invitation can't be used with it. Contact the administrator who invited you." },
  rate_limited: { title: "Too many attempts", text: "Too many attempts from this network. Wait a few minutes and try again." },
  error: { title: "Something went wrong", text: "The invitation couldn't be checked. Please try again shortly." },
};

/** The validity of a proposed role, in words ("from acceptance, open-ended"). `fmt` formats an instant. */
export function validityText(r: Pick<InvitedRole, "valid_from" | "valid_to">, fmt: (iso: string) => string): string {
  const from = r.valid_from ? `from ${fmt(r.valid_from)}` : "from acceptance";
  const to = r.valid_to ? `until ${fmt(r.valid_to)}` : "open-ended";
  return `${from}, ${to}`;
}
