"use client";

import { Suspense, useState } from "react";
import { api, useApi } from "@/lib/api";
import { personaOf, useAuth } from "@/lib/actor";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import SCREEN_ACCESS from "@/lib/screen-access.json";
import { assignmentSourceText, permissionText, ROLE_CODES, roleLabel } from "@/lib/roles";
import {
  accountChangeBlocked, accountTarget, assignableRoles, canRevoke, changeRole, filterAssignments, filterByStatus,
  sameAssignment, type Assignment, type AssignmentView, type CatalogueRole, type ChangeOutcome,
} from "@/lib/teamAccess";
import { Badge, Card, Drawer, ErrorBox, Field, KV, Modal, Notice, PageHeader, SearchInput, Select, Table, useAction, useToast } from "@/components/ui";
import { AccountStatusBadge } from "@/components/AccountStatus";
import { PlatformUsers } from "@/components/PlatformUsers";
import { YourAccess } from "@/components/your-access/YourAccess";
import { MemberSessions, YourSessions, type Session } from "@/components/your-access/Sessions";

/* Team & Access (WF-IAM-01 Identity & Access Directory, WF-IAM-02 Effective Access; ZA-IAM-001 §08, §22, §23).
   Everyone sees their own access and sessions. The directory and the role registry appear only for the roles the
   backend serves them to (lib/screen-access.json `panels`, generated from the route guards); every change is decided,
   recorded and audited by the server, which also refuses self-assignment and anything outside the organisation.
   What the screen offers each administrator (assign, change, revoke, account status) follows lib/teamAccess.ts, which
   mirrors the server's own rules; the server decides them again. */
const PANELS = SCREEN_ACCESS.panels;
const holds = (perms: string[], mine?: readonly string[]) => perms.some((p) => mine?.includes(p));

type Entity = { entity_id: string; legal_name: string; country: string };
type Catalogue = { policy_version: string; tenant_id: string; entities: Entity[]; roles: CatalogueRole[] };
const PRINCIPAL_TYPES = [{ value: "", label: "All principal types" }, ...["HUMAN", "EXTERNAL_AUDITOR", "AGENT", "SERVICE"].map((t) => ({ value: t, label: t }))];
const ACCOUNT_STATUSES = [{ value: "", label: "Any account status" }, { value: "ACTIVE", label: "Active accounts" }, { value: "DEACTIVATED", label: "Deactivated accounts" }];
const ASSIGNMENT_VIEWS: { value: AssignmentView; label: string }[] = [
  { value: "all", label: "All assignments" }, { value: "active", label: "Open (in force or starting later)" }, { value: "closed", label: "Closed (revoked or ended)" },
];

export default function UsersAndRoles() {
  const { me } = useAuth();
  // The Zoiko Super Admin has its own Users & Roles (components/PlatformUsers.tsx); everyone else keeps this view. Its
  // open tab is read from the address, hence the Suspense boundary.
  if (me && personaOf(me) === "platform") return <Suspense fallback={null}><PlatformUsers /></Suspense>;
  return <TeamAndAccess />;
}

/** Organisation users and content staff: their own access and sessions (shared with the Super Admin's Your Access tab,
 *  components/your-access), then the directory where their roles are served it. */
function TeamAndAccess() {
  const { me } = useAuth();
  const tenant = personaOf(me) === "tenant";
  const sessions = useApi<Session[]>("/sessions", [], { keepOnFailure: false });
  return (
    <>
      {/* Organisation users' sidebar calls this screen Team & Access; content staff's calls it Users & Roles. */}
      <PageHeader spec="WF-IAM-01/02 · ZA-IAM-001 §08 · §23" title={tenant ? "Team & Access" : "Users & Roles"}
        subtitle={tenant
          ? `Your own access and sessions, and everyone in ${me?.tenant_name ?? "your organisation"} with their roles.`
          : "Your own access and sessions, then the Zoiko staff accounts. Zoiko staff belong to no customer organisation."} />
      <div className="space-y-4">
        <YourAccess onRefreshed={sessions.reload} />
        <YourSessions sessions={sessions} />
        {holds(PANELS.directory.perms, me?.permissions) && <Directory />}
        <Notice>
          {tenant
            ? "Organisation Admins are appointed by the Zoiko Super Admin; security administrators by an Organisation Admin; every other role by a security administrator, at organisation or legal-entity scope. To manage someone's roles or account, open Manage access on their row. Adding new people (invitations, enterprise sign-in and SCIM provisioning, ZA-IAM-001 §03–§04) is not available yet."
            : "Zoiko platform roles are granted only by the one-time server bootstrap, never through this screen (WF-IAM-01: no “make super admin” button)."}
        </Notice>
      </div>
    </>
  );
}

function Directory() {
  const { me } = useAuth();
  const tenant = personaOf(me) === "tenant";
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  const [type, setType] = useState("");
  const [role, setRole] = useState("");
  const [status, setStatus] = useState("");
  const qs = new URLSearchParams();
  if (q) qs.set("q", q);
  if (type) qs.set("actor_type", type);
  if (role) qs.set("role", role);
  const query = qs.toString();
  const { data, error, loading, reload } = useApi<any[]>(`/actors${query ? `?${query}` : ""}`);
  // The account status is read from the directory's own rows (GET /actors returns it); the server filters the rest.
  const rows = data ? filterByStatus(data, status) : undefined;
  const manage = tenant && holds(PANELS.role_registry.perms, me?.permissions);
  const [open, setOpen] = useState<any | null>(null);
  const filtered = !!(q || type || role || status);
  return (
    <Card title={tenant ? `People and agents in ${me?.tenant_name ?? "your organisation"}` : "Zoiko staff accounts"}
      subtitle="Only HUMAN and EXTERNAL_AUDITOR actors can sign in. Agents and services act only through the authority granted to them.">
      <form className="mb-3 flex flex-wrap items-end gap-2" role="search" aria-label="Filter the directory"
        onSubmit={(e) => { e.preventDefault(); setQ(text.trim()); }}>
        <SearchInput aria-label="Name or email" placeholder="Name or email" maxLength={100} value={text} onChange={(e) => setText(e.target.value)}
          className="min-w-[220px] flex-1" />
        <div className="w-full sm:w-52"><Select aria-label="Principal type" value={type} onChange={(e) => setType(e.target.value)} options={PRINCIPAL_TYPES} /></div>
        <div className="w-full sm:w-60"><Select aria-label="Role" value={role} onChange={(e) => setRole(e.target.value)}
          options={[{ value: "", label: "Any role" }, ...ROLE_CODES.map((r) => ({ value: r, label: roleLabel(r) }))]} /></div>
        <div className="w-full sm:w-52"><Select aria-label="Account status" value={status} onChange={(e) => setStatus(e.target.value)} options={ACCOUNT_STATUSES} /></div>
        <button type="submit" className="btn-ghost">Search</button>
        {filtered && <button type="button" className="btn-ghost" onClick={() => { setText(""); setQ(""); setType(""); setRole(""); setStatus(""); }}>Clear</button>}
      </form>
      <ErrorBox error={error} />
      <Table head={["Actor", "Type", "Account", "Roles", "Authority basis", ...(manage ? [""] : [])]} empty={rows?.length === 0} loading={loading && !data}>
        {rows?.map((a) => (
          <tr key={a.actor_id}>
            <td className="td"><div className="font-medium text-slate-900">{a.display_name}</div><div className="mono text-[11px] text-slate-500">{a.email ?? a.actor_id}</div></td>
            <td className="td"><Badge code={a.actor_type} tone="info" /></td>
            <td className="td"><AccountStatusBadge status={a.status} size="sm" /></td>
            <td className="td">{(a.roles || []).map((r: string) => <div key={r} className="text-[13px] text-slate-800">{roleLabel(r)} <span className="mono text-[11px] text-slate-500">{r}</span></div>)}</td>
            <td className="td text-xs text-slate-600">{a.authority_basis ?? "—"}</td>
            {manage && <td className="td text-right"><button type="button" className="btn-ghost" aria-label={`Manage access for ${a.display_name}`} onClick={() => setOpen(a)}>Manage access</button></td>}
          </tr>
        ))}
      </Table>
      {filtered && rows && <p className="mt-2 text-[12px] text-slate-500">{rows.length} matching {rows.length === 1 ? "principal" : "principals"}. The role filter counts roles in force now at any scope.</p>}
      {open && <Principal actor={open} onClose={() => setOpen(null)} onChanged={reload} />}
    </Card>
  );
}

/** WF-IAM-01 principal drawer + WF-IAM-02 effective access: the account's status, the assignments with their scope,
 *  validity, grantor and history, the permissions they confer now, assign / change / revoke, and (security
 *  administrators) the principal's live sessions and account status. */
function Principal({ actor, onClose, onChanged }: { actor: any; onClose: () => void; onChanged: () => void }) {
  const { me } = useAuth();
  const nameOf = useActorNames();
  const id = encodeURIComponent(actor.actor_id);
  const catalogue = useApi<Catalogue>("/roles");
  const assignments = useApi<Assignment[]>(`/role-assignments?principal_id=${id}&include_closed=true`);
  const access = useApi<any>(`/principals/${id}/effective-access`);
  const sessionsAllowed = holds(PANELS.principal_sessions.perms, me?.permissions);
  const sessions = useApi<Session[]>(sessionsAllowed ? `/principals/${id}/sessions` : null, [], { keepOnFailure: false });
  const [assign, setAssign] = useState(false);
  const [change, setChange] = useState<Assignment | null>(null);
  const [revoke, setRevoke] = useState<Assignment | null>(null);
  const [history, setHistory] = useState<string | null>(null);
  const [view, setView] = useState<AssignmentView>("all");
  const [status, setStatus] = useState<string>(actor.status ?? "ACTIVE");
  const [statusChange, setStatusChange] = useState(false);
  const self = actor.actor_id === me?.actor_id;
  const roles = catalogue.data?.roles ?? [];
  const entityName = (e: string) => catalogue.data?.entities.find((x) => x.entity_id === e)?.legal_name ?? e;
  const scopeText = (a: Pick<Assignment, "scope_type" | "scope_id">) => a.scope_type === "LEGAL_ENTITY" ? `Legal entity · ${entityName(a.scope_id ?? "")}` : "Whole organisation";
  const refresh = () => { assignments.reload(); access.reload(); onChanged(); };
  const assignable = assignableRoles(roles, me?.permissions, actor.actor_type);
  const shown = assignments.data ? filterAssignments(assignments.data, view) : undefined;
  const accountManager = !!me?.permissions.includes("manage_role_assignments");
  const accountBlocked = catalogue.data && assignments.data
    ? accountChangeBlocked({ actor_id: actor.actor_id, actor_type: actor.actor_type, status }, me?.actor_id, me?.permissions, roles, assignments.data)
    : "Loading the account's roles…";
  return (
    <Drawer open onClose={onClose} title={actor.display_name}>
      <div className="space-y-5">
        <KV cols={2} items={[["Email", <span key="e" className="mono text-xs">{actor.email ?? "—"}</span>], ["Principal type", actor.actor_type],
          ["Principal ID", <span key="i" className="mono text-xs">{actor.actor_id}</span>], ["Authority basis", actor.authority_basis ?? "—"],
          ["Account", <AccountStatusBadge key="s" status={status} size="sm" />]]} />

        {accountManager && (
          <section aria-labelledby="pa-account">
            <div className="mb-2 flex items-center justify-between gap-2">
              <h3 id="pa-account" className="text-[13px] font-semibold text-slate-900">Account status</h3>
              <button type="button" className={accountTarget(status) === "DEACTIVATED" ? "btn-danger" : "btn-primary"} disabled={!!accountBlocked}
                title={accountBlocked ?? undefined} onClick={() => setStatusChange(true)}>
                {accountTarget(status) === "DEACTIVATED" ? "Deactivate account" : "Reactivate account"}
              </button>
            </div>
            <p className="text-[12px] text-slate-600">
              {accountBlocked && !accountBlocked.startsWith("Loading") ? accountBlocked
                : "A deactivated account cannot sign in and its sessions end at once; its role assignments are kept as they are."}
            </p>
          </section>
        )}

        <section aria-labelledby="pa-access">
          <h3 id="pa-access" className="mb-2 text-[13px] font-semibold text-slate-900">Effective access now</h3>
          <ErrorBox error={access.error} />
          {status === "DEACTIVATED" && (
            <p className="mb-2 text-[12px] text-slate-600">The account is deactivated: it cannot sign in, so none of this access can be used until it is reactivated. Its role assignments are kept as they are.</p>
          )}
          {access.data && (
            <>
              <div className="label">Organisation-wide</div>
              {access.data.tenant_permissions.length === 0 ? <p className="text-[13px] text-slate-500">None.</p> : (
                <ul className="mb-2 grid gap-x-4 sm:grid-cols-2">{access.data.tenant_permissions.map((p: string) => <li key={p} className="text-[12px] text-slate-700">{permissionText(p)}</li>)}</ul>
              )}
              {Object.entries(access.data.entity_permissions as Record<string, string[]>).map(([e, perms]) => (
                <div key={e} className="mt-2"><div className="label">{entityName(e)}</div>
                  <ul className="grid gap-x-4 sm:grid-cols-2">{perms.map((p) => <li key={p} className="text-[12px] text-slate-700">{permissionText(p)}</li>)}</ul></div>
              ))}
              <p className="mt-1 text-[11px] text-slate-500">Policy {access.data.policy_version}, evaluated {fmtDate(access.data.evaluated_at, true)}.</p>
            </>
          )}
        </section>

        <section aria-labelledby="pa-roles">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h3 id="pa-roles" className="text-[13px] font-semibold text-slate-900">Role assignments</h3>
            <div className="flex flex-wrap items-center gap-2">
              <div className="w-60"><Select aria-label="Which assignments" value={view} onChange={(e) => setView(e.target.value as AssignmentView)} options={ASSIGNMENT_VIEWS} /></div>
              <button type="button" className="btn-primary" disabled={self || assignable.length === 0}
                title={self ? "Nobody can assign a role to themselves (IAM-REQ-021)" : assignable.length === 0 ? "None of your roles can assign a role to this principal" : undefined}
                onClick={() => setAssign(true)}>Assign role</button>
            </div>
          </div>
          <ErrorBox error={assignments.error ?? catalogue.error} />
          <Table head={["Role", "Scope", "Valid", "Status", ""]} empty={shown?.length === 0} loading={assignments.loading && !assignments.data}>
            {shown?.map((a) => {
              const revocable = a.status === "ACTIVE" && !self && canRevoke(roles, me?.permissions, a.role_code);
              const changeable = revocable && assignable.length > 0;
              return [
                <tr key={a.assignment_id} className="align-top">
                  <td className="td text-[13px]">{roleLabel(a.role_code)}<div className="mono text-[11px] text-slate-500">{a.role_code}</div>
                    <div className="mt-1 text-[11px] text-slate-500">
                      {a.granted_by ? `Granted by ${nameOf(a.granted_by)}` : assignmentSourceText(a.source ?? "")}
                      {a.reason && <span> · {a.reason}</span>}
                    </div></td>
                  <td className="td text-xs">{scopeText(a)}</td>
                  <td className="td text-xs">{fmtDate(a.valid_from, true)} → {a.valid_to ? fmtDate(a.valid_to, true) : "open"}</td>
                  <td className="td"><Badge code={a.status} />{a.status === "ACTIVE" && !a.in_force && <div className="text-[11px] text-slate-500">not in force now</div>}
                    {a.status === "REVOKED" && (
                      <div className="mt-1 text-[11px] text-slate-500">
                        Revoked{a.revoked_by ? ` by ${nameOf(a.revoked_by)}` : ""}{a.revoked_at ? ` on ${fmtDate(a.revoked_at, true)}` : ""}{a.revoke_reason ? `: ${a.revoke_reason}` : ""}
                      </div>
                    )}
                    {a.status === "ACTIVE" && a.role_code === "TENANT_OWNER" && <div className="mt-1 text-[11px] text-slate-500">Managed by the Zoiko Super Admin</div>}</td>
                  <td className="td whitespace-nowrap text-right">
                    <button type="button" className="btn-ghost" aria-expanded={history === a.assignment_id}
                      onClick={() => setHistory(history === a.assignment_id ? null : a.assignment_id)}>History</button>
                    {changeable && <button type="button" className="btn-ghost" onClick={() => setChange(a)}>Change</button>}
                    {revocable && <button type="button" className="btn-ghost" onClick={() => setRevoke(a)}>Revoke</button>}
                  </td>
                </tr>,
                history === a.assignment_id && (
                  <tr key={`${a.assignment_id}-history`}><td className="td bg-slate-50" colSpan={5}><AssignmentHistory assignmentId={a.assignment_id} nameOf={nameOf} /></td></tr>
                ),
              ];
            })}
          </Table>
        </section>

        {sessionsAllowed && (
          <section aria-labelledby="pa-sessions">
            <h3 id="pa-sessions" className="mb-2 text-[13px] font-semibold text-slate-900">Active sessions</h3>
            <MemberSessions sessions={sessions} />
          </section>
        )}
      </div>
      {assign && catalogue.data && <AssignRole actor={actor} catalogue={catalogue.data} roles={assignable} onClose={() => setAssign(false)} onDone={refresh} />}
      {change && catalogue.data && <ChangeRole actor={actor} current={change} catalogue={catalogue.data} roles={assignable} scopeText={scopeText}
        onClose={() => setChange(null)} onDone={refresh} />}
      {revoke && <RevokeRole assignment={revoke} onClose={() => setRevoke(null)} onDone={refresh} />}
      {statusChange && <AccountStatusChange actor={actor} current={status} onClose={() => setStatusChange(false)}
        onDone={(next) => { setStatus(next); sessions.reload?.(); refresh(); }} />}
    </Drawer>
  );
}

/** One assignment's recorded events (GET /role-assignments/{id}/events, ZA-IAM-001 §22): who assigned or revoked it,
 *  when, with what reason, under which policy. Append-only: nothing here changes them. */
function AssignmentHistory({ assignmentId, nameOf }: { assignmentId: string; nameOf: (id?: string | null) => string }) {
  const events = useApi<any[]>(`/role-assignments/${encodeURIComponent(assignmentId)}/events`);
  return (
    <div>
      <ErrorBox error={events.error} />
      {events.loading && !events.data && <p className="text-[12px] text-slate-500">Loading the history…</p>}
      {events.data?.length === 0 && <p className="text-[12px] text-slate-500">No recorded events.</p>}
      <ol className="space-y-1">
        {events.data?.map((e) => (
          <li key={e.event_id} className="text-[12px] text-slate-700">
            <span className="font-medium">{e.event_type === "REVOKED" ? "Revoked" : e.event_type === "ASSIGNED" ? "Assigned" : e.event_type}</span>
            {" "}by {nameOf(e.actor_id)} on {fmtDate(e.recorded_at, true)}{e.reason ? `: ${e.reason}` : ""}
            <span className="mono text-[11px] text-slate-500"> · {assignmentSourceText(e.source)} · policy {e.policy_version}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}

/** The role, scope and validity fields of the assignment and change dialogs. */
function RoleFields({ idPrefix, catalogue, roles, role, setRole, scope, setScope, entity, setEntity, from, setFrom, to, setTo }: {
  idPrefix: string; catalogue: Catalogue; roles: CatalogueRole[]; role: string; setRole: (v: string) => void; scope: string; setScope: (v: string) => void;
  entity: string; setEntity: (v: string) => void; from: string; setFrom: (v: string) => void; to: string; setTo: (v: string) => void;
}) {
  const rule = roles.find((r) => r.role_code === role);
  const scopes = rule?.scope_types ?? ["TENANT"];
  const effectiveScope = scopes.includes(scope) ? scope : scopes[0];
  return (
    <>
      <Field label="Role" htmlFor={`${idPrefix}-role`} className="sm:col-span-2" hint={rule ? `Grants: ${rule.permissions.map(permissionText).join("; ")}` : undefined}>
        <Select id={`${idPrefix}-role`} value={role} onChange={(e) => setRole(e.target.value)} options={roles.map((r) => ({ value: r.role_code, label: `${roleLabel(r.role_code)} (${r.role_code})` }))} />
      </Field>
      <Field label="Scope" htmlFor={`${idPrefix}-scope`}>
        <Select id={`${idPrefix}-scope`} value={effectiveScope} onChange={(e) => setScope(e.target.value)}
          options={scopes.map((s) => ({ value: s, label: s === "TENANT" ? "Whole organisation" : "One legal entity" }))} />
      </Field>
      {effectiveScope === "LEGAL_ENTITY" && (
        <Field label="Legal entity" htmlFor={`${idPrefix}-entity`}>
          <Select id={`${idPrefix}-entity`} value={entity} onChange={(e) => setEntity(e.target.value)}
            options={catalogue.entities.map((x) => ({ value: x.entity_id, label: `${x.legal_name} (${x.country})` }))} />
        </Field>
      )}
      <Field label="Valid from (optional; default now)" htmlFor={`${idPrefix}-from`}><input id={`${idPrefix}-from`} type="datetime-local" className="input" value={from} onChange={(e) => setFrom(e.target.value)} /></Field>
      <Field label="Valid until (optional)" htmlFor={`${idPrefix}-to`}><input id={`${idPrefix}-to`} type="datetime-local" className="input" value={to} onChange={(e) => setTo(e.target.value)} /></Field>
    </>
  );
}

/** The role, scope, entity and validity a dialog asks for, and whether they make a complete choice. */
function useRoleChoice(catalogue: Catalogue, roles: CatalogueRole[]) {
  const [role, setRole] = useState(roles[0]?.role_code ?? "");
  const [scope, setScope] = useState("TENANT");
  const [entity, setEntity] = useState(catalogue.entities[0]?.entity_id ?? "");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const rule = roles.find((r) => r.role_code === role);
  const scopes = rule?.scope_types ?? ["TENANT"];
  const effectiveScope = scopes.includes(scope) ? scope : scopes[0];
  const complete = !!rule && (effectiveScope !== "LEGAL_ENTITY" || !!entity) && (!from || !to || new Date(to) > new Date(from));
  const choice = {
    role_code: role, scope_type: effectiveScope, scope_id: effectiveScope === "LEGAL_ENTITY" ? entity : null,
    valid_from: from ? new Date(from).toISOString() : null, valid_to: to ? new Date(to).toISOString() : null,
  };
  const fields = { catalogue, roles, role, setRole, scope, setScope, entity, setEntity, from, setFrom, to, setTo };
  return { choice, complete, fields };
}

function AssignRole({ actor, catalogue, roles, onClose, onDone }: { actor: any; catalogue: Catalogue; roles: CatalogueRole[]; onClose: () => void; onDone: () => void }) {
  const { choice, complete, fields } = useRoleChoice(catalogue, roles);
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  const ready = complete && reason.trim().length >= 3;
  return (
    <Modal open onClose={onClose} title={`Assign a role to ${actor.display_name}`}>
      <ErrorBox error={a.error} />
      <div className="grid gap-3 sm:grid-cols-2">
        <RoleFields idPrefix="assign" {...fields} />
        <Field label="Reason (required, recorded in the audit trail)" htmlFor="assign-reason" className="sm:col-span-2">
          <textarea id="assign-reason" className="input" rows={2} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
        </Field>
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onClose}>Cancel</button>
        <button type="button" className="btn-primary" disabled={!ready || a.busy} onClick={() => a.run(async () => {
          await api("/role-assignments", { method: "POST", json: { principal_id: actor.actor_id, ...choice, reason: reason.trim() } });
          toast(`${roleLabel(choice.role_code)} assigned`, "good");
          onDone();
          onClose();
        })}>{a.busy ? "Assigning…" : "Assign"}</button>
      </div>
    </Modal>
  );
}

/** Change a role (lib/teamAccess.ts changeRole): the replacement is assigned, then the current assignment revoked, both
 *  with the reason given; the history of both remains. A refused replacement changes nothing; a revocation that fails
 *  after it is reported, and the person holds both roles until the earlier one is revoked. */
function ChangeRole({ actor, current, catalogue, roles, scopeText, onClose, onDone }: {
  actor: any; current: Assignment; catalogue: Catalogue; roles: CatalogueRole[]; scopeText: (a: Pick<Assignment, "scope_type" | "scope_id">) => string;
  onClose: () => void; onDone: () => void;
}) {
  const { choice, complete, fields } = useRoleChoice(catalogue, roles);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<ChangeOutcome | null>(null);
  const toast = useToast();
  const same = sameAssignment(current, choice);
  const done = outcome?.kind === "partial";
  const ready = complete && !same && reason.trim().length >= 3 && !busy && !done;
  const submit = async () => {
    setBusy(true);
    setOutcome(null);
    try {
      const r = await changeRole(api as any, actor.actor_id, current, choice, reason.trim());
      setOutcome(r);
      if (r.kind === "refused") return;
      onDone();
      if (r.kind === "changed") {
        toast(`${roleLabel(current.role_code)} changed to ${roleLabel(choice.role_code)}`, "good");
        onClose();
      } else if (r.kind === "already_closed") {
        toast(`${roleLabel(choice.role_code)} assigned; ${roleLabel(current.role_code)} had already been revoked`, "good");
        onClose();
      }
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal open onClose={busy ? () => undefined : onClose} title={`Change ${actor.display_name}'s role`}>
      {outcome?.kind === "refused" && <><p className="mb-2 text-[13px] text-slate-700">The replacement was refused, so nothing was changed.</p><ErrorBox error={outcome.error} /></>}
      {outcome?.kind === "partial" && (
        <>
          <p className="mb-2 text-[13px] text-slate-700">
            {roleLabel(choice.role_code)} was assigned, but {roleLabel(current.role_code)} could not be revoked. They hold both until it is revoked from the
            assignment list.
          </p>
          <ErrorBox error={outcome.error} />
        </>
      )}
      <div className="mb-3 rounded-lg border border-slate-200 bg-slate-50 p-3 text-[13px] text-slate-700">
        Replaces <span className="font-medium">{roleLabel(current.role_code)}</span> <span className="mono text-[11px] text-slate-500">{current.role_code}</span> · {scopeText(current)}.
        The new assignment is recorded first and the current one is then revoked with the same reason; both stay in the history.
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <RoleFields idPrefix="change" {...fields} />
        <Field label="Reason (required, recorded with both changes in the audit trail)" htmlFor="change-reason" className="sm:col-span-2">
          <textarea id="change-reason" className="input" rows={2} maxLength={480} value={reason} onChange={(e) => setReason(e.target.value)} />
        </Field>
      </div>
      {same && <p className="mt-2 text-[12px] text-slate-600">That is the role and scope they already hold: choose another role or scope.</p>}
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={busy} onClick={onClose}>{done ? "Close" : "Cancel"}</button>
        {!done && <button type="button" className="btn-primary" disabled={!ready} onClick={() => void submit()}>{busy ? "Changing…" : "Change role"}</button>}
      </div>
    </Modal>
  );
}

function RevokeRole({ assignment, onClose, onDone }: { assignment: Assignment; onClose: () => void; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  return (
    <Modal open onClose={onClose} title={`Revoke ${roleLabel(assignment.role_code)}`} size="sm">
      <ErrorBox error={a.error} />
      <p className="mb-3 text-[13px] text-slate-600">The assignment is closed now; its history remains. Actions it already authorised stand, and any still committing are refused.</p>
      <Field label="Reason (required, recorded in the audit trail)" htmlFor="revoke-reason">
        <textarea id="revoke-reason" className="input" rows={2} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
      </Field>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onClose}>Cancel</button>
        <button type="button" className="btn-danger" disabled={reason.trim().length < 3 || a.busy} onClick={() => a.run(async () => {
          await api(`/role-assignments/${encodeURIComponent(assignment.assignment_id)}/revoke`, { method: "POST", json: { reason: reason.trim() } });
          toast("Role revoked", "good");
          onDone();
          onClose();
        })}>{a.busy ? "Revoking…" : "Revoke"}</button>
      </div>
    </Modal>
  );
}

/** SA5 BE-02 for an organisation's security administrator: deactivate or reactivate a person's account (POST
 *  /principals/{id}/deactivate or /reactivate {reason}; backend/app/routers/iam.py). Deactivating ends every session of
 *  theirs at once and refuses them at sign-in and on every request; their role assignments are kept. */
function AccountStatusChange({ actor, current, onClose, onDone }: { actor: any; current: string; onClose: () => void; onDone: (status: string) => void }) {
  const target = accountTarget(current);
  const deactivating = target === "DEACTIVATED";
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  return (
    <Modal open onClose={onClose} title={deactivating ? `Deactivate ${actor.display_name}'s account` : `Reactivate ${actor.display_name}'s account`} size="sm">
      <ErrorBox error={a.error} />
      <ul className="mb-3 list-disc space-y-1 pl-5 text-[13px] text-slate-600">
        {deactivating ? (
          <>
            <li>Every active session of theirs ends now.</li>
            <li>They cannot sign in or use Zoiko Assure until the account is reactivated.</li>
            <li>The account and its role assignments are kept; nothing is deleted.</li>
          </>
        ) : (
          <>
            <li>They can sign in again. Sessions that ended when the account was deactivated stay ended.</li>
            <li>Their role assignments are as they were.</li>
          </>
        )}
        <li>The change and your reason are recorded in your organisation's audit trail.</li>
      </ul>
      <Field label="Reason (required, recorded in the audit trail)" htmlFor="account-reason">
        <textarea id="account-reason" className="input" rows={2} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
      </Field>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onClose}>Cancel</button>
        <button type="button" className={deactivating ? "btn-danger" : "btn-primary"} disabled={reason.trim().length < 3 || a.busy} onClick={() => a.run(async () => {
          const r = await api<{ status: string; sessions_revoked: number }>(
            `/principals/${encodeURIComponent(actor.actor_id)}/${deactivating ? "deactivate" : "reactivate"}`, { method: "POST", json: { reason: reason.trim() } });
          toast(deactivating ? `Account deactivated${r.sessions_revoked ? `; ${r.sessions_revoked} session(s) ended` : ""}` : "Account reactivated", "good");
          onDone(r.status);
          onClose();
        })}>{a.busy ? (deactivating ? "Deactivating…" : "Reactivating…") : (deactivating ? "Deactivate account" : "Reactivate account")}</button>
      </div>
    </Modal>
  );
}
