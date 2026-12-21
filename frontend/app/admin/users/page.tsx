"use client";

import { Suspense, useEffect, useRef, useState } from "react";
import { api, useApi } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import { personaOf, useAuth } from "@/lib/actor";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import SCREEN_ACCESS from "@/lib/screen-access.json";
import { assignmentSourceText, permissionText, ROLE_CODES, roleLabel } from "@/lib/roles";
import {
  accountChangeBlocked, accountRefusal, accountTarget, assignableRoles, canRevoke, changeReasonMax, changeRole, eventChange,
  filterAssignments, filterByStatus, historyEvents, REASON_MAX, REASON_MIN, reasonProblem, retryRevocation, roleChangeRefusal, sameAssignment,
  statusOf, type Assignment, type AssignmentEvent, type AssignmentView, type CatalogueRole, type ChangeOutcome,
  type DirectoryRow, type EffectiveAccess, type Read, type RetryOutcome, type Send,
} from "@/lib/teamAccess";
import {
  Badge, Card, Drawer, ErrorBox, ErrorState, Field, KV, LiveRegion, LoadingSkeleton, Modal, Notice, PageHeader, SearchInput, Select, Table,
  useAction, useToast,
} from "@/components/ui";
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
  { value: "active", label: "Open (in force or starting later)" }, { value: "closed", label: "Closed (revoked or ended)" }, { value: "all", label: "All assignments" },
];
/** The drawer's assignment columns shown from the sm breakpoint; below it the Role cell lists them (a 320px screen). */
const WIDE = "hidden sm:table-cell";
const NO_ASSIGNMENTS: Record<AssignmentView, string> = {
  active: "No open role assignments", closed: "No closed role assignments", all: "No role assignments recorded",
};

/** lib/api.ts as lib/teamAccess.ts's two typed callers: a write, and a read that is never answered from a cached copy. */
const send: Send = <T,>(path: string, init: { method: "POST"; json: unknown }) => api<T>(path, init);
const read: Read = <T,>(path: string) => api<T>(path, { fresh: true });

/** A refused assignment or revocation in the screen's own words (lib/teamAccess.ts roleChangeRefusal): no assignment ID,
 *  role code or specification reference from the server's text. It stays the server's answer, with its status, method and
 *  request reference, which ErrorState shows (Request ID) so the refusal can be traced in the server's logs and audit
 *  trail. Any other error is returned as it is, for lib/errors.ts to word. */
const plainly = (e: unknown): unknown => {
  const text = e instanceof ApiError ? roleChangeRefusal(e, roleLabel) : null;
  return text && e instanceof ApiError ? new ApiError(e.status, text, e.reference, e.method) : e;
};
/** A refusal that says the drawer is out of date (someone else changed it first): the drawer is read again. */
const stale = (e: unknown) => [404, 409].includes(statusOf(e) ?? 0);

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
  const { data, error, loading, reload } = useApi<DirectoryRow[]>(`/actors${query ? `?${query}` : ""}`);
  // The account status is read from the directory's own rows (GET /actors returns it); the server filters the rest.
  const rows = data ? filterByStatus(data, status) : undefined;
  const manage = tenant && holds(PANELS.role_registry.perms, me?.permissions);
  const [open, setOpen] = useState<DirectoryRow | null>(null);
  // The open person as the directory last read them (it is read again after every change), so the drawer shows their
  // current account status; from the unfiltered rows, so a change that moves them out of the status filter keeps it open.
  const openRow = open ? data?.find((r) => r.actor_id === open.actor_id) ?? open : null;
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
      <Table head={["Actor", "Type", "Account", "Roles", "Authority basis", ...(manage ? [""] : [])]} empty={rows?.length === 0} loading={loading && !data}
        emptyTitle={filtered ? "No one matches these filters" : "No one in the directory yet"}
        emptyDescription={filtered ? "Change or clear the search and filters." : undefined}>
        {rows?.map((a) => (
          <tr key={a.actor_id}>
            <td className="td"><div className="font-medium text-slate-900">{a.display_name}</div><div className="mono text-[11px] text-slate-500">{a.email ?? a.actor_id}</div></td>
            <td className="td"><Badge code={a.actor_type} tone="info" /></td>
            {/* relative: the badge's absolutely placed screen-reader label then stays inside the table's horizontal scroller
                instead of widening the whole page on a narrow screen */}
            <td className="td relative"><AccountStatusBadge status={a.status} size="sm" /></td>
            <td className="td">{(a.roles || []).map((r: string) => <div key={r} className="text-[13px] text-slate-800">{roleLabel(r)} <span className="mono text-[11px] text-slate-500">{r}</span></div>)}</td>
            <td className="td text-xs text-slate-600">{a.authority_basis ?? "—"}</td>
            {manage && <td className="td text-right"><button type="button" className="btn-ghost" aria-label={`Manage access for ${a.display_name}`} onClick={() => setOpen(a)}>Manage access</button></td>}
          </tr>
        ))}
      </Table>
      {filtered && rows && <p className="mt-2 text-[12px] text-slate-500">{rows.length} matching {rows.length === 1 ? "principal" : "principals"}. The role filter counts roles in force now at any scope.</p>}
      {openRow && <Principal key={openRow.actor_id} actor={openRow} onClose={() => setOpen(null)} onChanged={reload} />}
    </Card>
  );
}

/** WF-IAM-01 principal drawer + WF-IAM-02 effective access: the account's status, the assignments with their scope,
 *  validity, grantor and history, the permissions they confer now, assign / change / revoke, and (security
 *  administrators) the principal's live sessions and account status. */
function Principal({ actor, onClose, onChanged }: { actor: DirectoryRow; onClose: () => void; onChanged: () => void }) {
  const { me } = useAuth();
  const nameOf = useActorNames();
  const id = encodeURIComponent(actor.actor_id);
  const catalogue = useApi<Catalogue>("/roles");
  const assignments = useApi<Assignment[]>(`/role-assignments?principal_id=${id}&include_closed=true`);
  const access = useApi<EffectiveAccess>(`/principals/${id}/effective-access`);
  const sessionsAllowed = holds(PANELS.principal_sessions.perms, me?.permissions);
  const sessions = useApi<Session[]>(sessionsAllowed ? `/principals/${id}/sessions` : null, [], { keepOnFailure: false });
  const [assign, setAssign] = useState(false);
  const [change, setChange] = useState<Assignment | null>(null);
  const [revoke, setRevoke] = useState<Assignment | null>(null);
  const [history, setHistory] = useState<string | null>(null);
  const [view, setView] = useState<AssignmentView>("all");
  // The account status as the server last answered it: the directory's row, or the answer to a change made here until
  // the directory has been read again. Never assumed when the row does not carry one (shown as not recorded).
  const [status, setStatus] = useState<string | null>(actor.status ?? null);
  useEffect(() => { if (actor.status) setStatus(actor.status); }, [actor.status]);
  const [statusChange, setStatusChange] = useState(false);
  // Bumped after every change, so an open assignment history is read again with the rest.
  const [version, setVersion] = useState(0);
  const self = actor.actor_id === me?.actor_id;
  const roles = catalogue.data?.roles ?? [];
  const entityName = (e: string) => catalogue.data?.entities.find((x) => x.entity_id === e)?.legal_name ?? e;
  const scopeText = (a: Pick<Assignment, "scope_type" | "scope_id">) => a.scope_type === "LEGAL_ENTITY" ? `Legal entity · ${entityName(a.scope_id ?? "")}` : "Whole organisation";
  const refresh = () => { assignments.reload(); access.reload(); setVersion((v) => v + 1); onChanged(); };
  const assignable = assignableRoles(roles, me?.permissions, actor.actor_type);
  const shown = assignments.data ? filterAssignments(assignments.data, view) : undefined;
  const accountManager = !!me?.permissions.includes("manage_role_assignments");
  const accountBlocked = catalogue.data && assignments.data
    ? accountChangeBlocked({ actor_id: actor.actor_id, actor_type: actor.actor_type, status }, me?.actor_id, me?.permissions, roles, assignments.data, roleLabel)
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
          {access.loading && !access.data && <LoadingSkeleton rows={2} />}
          {status === "DEACTIVATED" && (
            <p className="mb-2 text-[12px] text-slate-600">The account is deactivated: it cannot sign in, so none of this access can be used until it is reactivated. Its role assignments are kept as they are.</p>
          )}
          {access.data && (
            <>
              <div className="label">Organisation-wide</div>
              {access.data.tenant_permissions.length === 0 ? <p className="text-[13px] text-slate-500">None.</p> : (
                <ul className="mb-2 grid gap-x-4 sm:grid-cols-2">{access.data.tenant_permissions.map((p) => <li key={p} className="text-[12px] text-slate-700">{permissionText(p)}</li>)}</ul>
              )}
              {Object.entries(access.data.entity_permissions).map(([e, perms]) => (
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
              <div className="w-full sm:w-60"><Select aria-label="Which assignments" value={view} onChange={(e) => setView(e.target.value as AssignmentView)} options={ASSIGNMENT_VIEWS} /></div>
              <button type="button" className="btn-primary" disabled={self || assignable.length === 0}
                title={self ? "Nobody can assign a role to themselves (IAM-REQ-021)" : assignable.length === 0 ? "None of your roles can assign a role to this principal" : undefined}
                onClick={() => setAssign(true)}>Assign role</button>
            </div>
          </div>
          <ErrorBox error={assignments.error ?? catalogue.error} />
          <Table head={["Role", ...["Scope", "Valid", "Status"].map((label) => ({ label, className: WIDE })), ""]} empty={shown?.length === 0}
            loading={assignments.loading && !assignments.data}
            emptyTitle={NO_ASSIGNMENTS[view]}
            emptyDescription={view !== "all" && assignments.data?.length ? "Choose All assignments to see every one recorded." : undefined}>
            {shown?.map((a) => {
              const revocable = a.status === "ACTIVE" && !self && canRevoke(roles, me?.permissions, a.role_code);
              const changeable = revocable && assignable.length > 0;
              const valid = `${fmtDate(a.valid_from, true)} → ${a.valid_to ? fmtDate(a.valid_to, true) : "open"}`;
              const statusInfo = (
                <>
                  <Badge code={a.status} />{a.status === "ACTIVE" && !a.in_force && <div className="text-[11px] text-slate-500">not in force now</div>}
                  {a.status === "REVOKED" && (
                    <div className="mt-1 text-[11px] text-slate-500">
                      Revoked{a.revoked_by ? ` by ${nameOf(a.revoked_by)}` : ""}{a.revoked_at ? ` on ${fmtDate(a.revoked_at, true)}` : ""}{a.revoke_reason ? `: ${a.revoke_reason}` : ""}
                    </div>
                  )}
                  {a.status === "ACTIVE" && a.role_code === "TENANT_OWNER" && <div className="mt-1 text-[11px] text-slate-500">Managed by the Zoiko Super Admin</div>}
                </>
              );
              return [
                <tr key={a.assignment_id} className="align-top">
                  <td className="td text-[13px] [overflow-wrap:anywhere]">{roleLabel(a.role_code)}<div className="mono text-[11px] text-slate-500">{a.role_code}</div>
                    <div className="mt-1 text-[11px] text-slate-500">
                      {a.granted_by ? `Granted by ${nameOf(a.granted_by)}` : assignmentSourceText(a.source ?? "")}
                      {a.reason && <span> · {a.reason}</span>}
                    </div>
                    {/* Below sm the scope, validity and status columns are hidden (WIDE), so they are listed here instead:
                        display:none on one copy at every width, so each is read and seen once. */}
                    <dl className="mt-2 space-y-1 text-xs sm:hidden">
                      <div><dt className="inline font-medium text-slate-600">Scope: </dt><dd className="inline">{scopeText(a)}</dd></div>
                      <div><dt className="inline font-medium text-slate-600">Valid: </dt><dd className="inline">{valid}</dd></div>
                      <div><dt className="font-medium text-slate-600">Status</dt><dd className="mt-0.5">{statusInfo}</dd></div>
                    </dl></td>
                  <td className={`td text-xs ${WIDE}`}>{scopeText(a)}</td>
                  <td className={`td text-xs ${WIDE}`}>{valid}</td>
                  <td className={`td ${WIDE}`}>{statusInfo}</td>
                  <td className="td text-right">
                    <div className="flex flex-col items-end gap-1 sm:flex-row sm:flex-wrap sm:justify-end">
                      <button type="button" className="btn-ghost" aria-expanded={history === a.assignment_id} aria-controls={`history-${a.assignment_id}`}
                        aria-label={`History of ${roleLabel(a.role_code)}, ${scopeText(a)}`}
                        onClick={() => setHistory(history === a.assignment_id ? null : a.assignment_id)}>History</button>
                      {changeable && <button type="button" className="btn-ghost" aria-label={`Change ${roleLabel(a.role_code)}, ${scopeText(a)}`} onClick={() => setChange(a)}>Change</button>}
                      {revocable && <button type="button" className="btn-ghost" aria-label={`Revoke ${roleLabel(a.role_code)}, ${scopeText(a)}`} onClick={() => setRevoke(a)}>Revoke</button>}
                    </div>
                  </td>
                </tr>,
                history === a.assignment_id && (
                  <tr key={`${a.assignment_id}-history`}>
                    <td id={`history-${a.assignment_id}`} className="td bg-slate-50" colSpan={5}>
                      <AssignmentHistory assignmentId={a.assignment_id} version={version} nameOf={nameOf} scopeText={scopeText} />
                    </td>
                  </tr>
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
        onDone={(next) => { setStatus(next); sessions.reload?.(); refresh(); }} onStale={refresh} />}
    </Drawer>
  );
}

const STATUS_TEXT: Record<string, string> = { ACTIVE: "Active", REVOKED: "Revoked" };

/** One assignment's recorded events (GET /role-assignments/{id}/events, ZA-IAM-001 §22): what each did to its status,
 *  who recorded it, when, with what reason, the assignment as it stood then, and under which policy. Append-only:
 *  nothing here changes them. Read again (`version`) after every change made in the drawer. */
function AssignmentHistory({ assignmentId, version, nameOf, scopeText }: {
  assignmentId: string; version: number; nameOf: (id?: string | null) => string;
  scopeText: (a: Pick<Assignment, "scope_type" | "scope_id">) => string;
}) {
  const events = useApi<unknown>(`/role-assignments/${encodeURIComponent(assignmentId)}/events`, [version]);
  const list = events.data == null ? null : historyEvents(events.data, assignmentId);
  return (
    <div aria-busy={events.loading || undefined}>
      <h4 className="mb-1 text-[12px] font-semibold text-slate-900">History</h4>
      <ErrorBox error={events.error} />
      {events.loading && !events.data && <p className="text-[12px] text-slate-500">Loading the history…</p>}
      {events.data != null && list === null && <p className="text-[12px] text-slate-500">The history could not be read: the server&apos;s answer was not a list of events.</p>}
      {list?.length === 0 && <p className="text-[12px] text-slate-500">No recorded events.</p>}
      <ol className="space-y-2">
        {list?.map((e: AssignmentEvent) => {
          const c = eventChange(e.event_type);
          return (
            <li key={e.event_id} className="text-[12px] text-slate-700">
              <div>
                <span className="font-medium">{c.label}</span>
                {c.to && <span className="text-slate-600"> · status {c.from ? `${STATUS_TEXT[c.from] ?? c.from} → ` : ""}{STATUS_TEXT[c.to] ?? c.to}</span>}
                {" "}by {e.actor_id ? nameOf(e.actor_id) : "an actor the record does not name"}
                {" "}{e.recorded_at ? `on ${fmtDate(e.recorded_at, true)}` : "(time not recorded)"}{e.reason ? `: ${e.reason}` : ""}
              </div>
              <div className="text-[11px] text-slate-500">
                {roleLabel(e.role_code)} <span className="mono">{e.role_code}</span> · {scopeText(e)}
                {e.valid_from && <> · valid {fmtDate(e.valid_from, true)} → {e.valid_to ? fmtDate(e.valid_to, true) : "open"}</>}
                <span className="mono"> · {assignmentSourceText(e.source)} · policy {e.policy_version}</span>
              </div>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

/** The reason every change here records: 3 to `max` characters once trimmed (lib/teamAccess.ts reasonProblem), counted as
 *  it is typed. What is wrong is said once something has been typed; until then the button stays disabled. */
function ReasonField({ id, label = "Reason (required, recorded in the audit trail)", value, onChange, max = REASON_MAX, className }: {
  id: string; label?: string; value: string; onChange: (v: string) => void; max?: number; className?: string;
}) {
  const problem = value.length > 0 ? reasonProblem(value, max) : null;
  return (
    <Field label={label} htmlFor={id} className={className}
      hint={problem ? <span className="text-red-700">{problem}</span> : `${REASON_MIN} to ${max} characters · ${value.trim().length} so far`}>
      <textarea id={id} className="input" rows={2} maxLength={max} value={value} aria-describedby={`${id}-hint`}
        aria-invalid={problem ? true : undefined} onChange={(e) => onChange(e.target.value)} />
    </Field>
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

function AssignRole({ actor, catalogue, roles, onClose, onDone }: { actor: DirectoryRow; catalogue: Catalogue; roles: CatalogueRole[]; onClose: () => void; onDone: () => void }) {
  const { choice, complete, fields } = useRoleChoice(catalogue, roles);
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  const ready = complete && !reasonProblem(reason);
  return (
    <Modal open onClose={onClose} title={`Assign a role to ${actor.display_name}`} busy={a.busy}>
      <ErrorBox error={plainly(a.error)} />
      <div className="grid gap-3 sm:grid-cols-2">
        <RoleFields idPrefix="assign" {...fields} />
        <ReasonField id="assign-reason" value={reason} onChange={setReason} className="sm:col-span-2" />
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" onClick={onClose}>Cancel</button>
        <button type="button" className="btn-primary" disabled={!ready || a.busy} onClick={() => a.run(async () => {
          try {
            await api("/role-assignments", { method: "POST", json: { principal_id: actor.actor_id, ...choice, reason: reason.trim() } });
          } catch (e) {
            if (stale(e)) onDone();
            throw e;
          }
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
  actor: DirectoryRow; current: Assignment; catalogue: Catalogue; roles: CatalogueRole[]; scopeText: (a: Pick<Assignment, "scope_type" | "scope_id">) => string;
  onClose: () => void; onDone: () => void;
}) {
  const { choice, complete, fields } = useRoleChoice(catalogue, roles);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<ChangeOutcome | null>(null);
  const [retry, setRetry] = useState<RetryOutcome | null>(null);
  // One request at a time: `busy` only disables the buttons from the next render, and a second click before it would
  // send a second replacement, whose refusal as a duplicate would then be reported as if nothing had changed.
  const running = useRef(false);
  const toast = useToast();
  const same = sameAssignment(current, choice);
  const max = changeReasonMax(choice.role_code);
  // Once the replacement is assigned, nothing in this dialog can assign again: only the revocation can be retried.
  const done = outcome?.kind === "partial";
  const ready = complete && !same && !reasonProblem(reason, max) && !busy && !done;
  const submit = async () => {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setOutcome(null);
    try {
      const r = await changeRole(send, actor.actor_id, current, choice, reason.trim());
      setOutcome(r);
      if (r.kind === "refused") {
        if (stale(r.error)) onDone();
        return;
      }
      onDone();
      if (r.kind === "changed") {
        toast(`${roleLabel(current.role_code)} changed to ${roleLabel(choice.role_code)}`, "good");
        onClose();
      } else if (r.kind === "already_closed") {
        toast(`${roleLabel(choice.role_code)} assigned; ${roleLabel(current.role_code)} had already been revoked`, "good");
        onClose();
      }
    } finally {
      running.current = false;
      setBusy(false);
    }
  };
  // The revocation alone, again: the assignments are read from the server first and the earlier one is revoked only if it
  // is still open there (lib/teamAccess.ts retryRevocation). The recorded reason names the role actually assigned.
  const retryNow = async () => {
    if (running.current || outcome?.kind !== "partial") return;
    running.current = true;
    setBusy(true);
    setRetry(null);
    try {
      const r = await retryRevocation(read, send, current, outcome.assigned.role_code, reason.trim());
      setRetry(r);
      onDone();
      if (r.kind === "revoked" || r.kind === "already_closed") {
        toast(r.kind === "revoked" ? `${roleLabel(current.role_code)} revoked: the change is complete`
          : `${roleLabel(current.role_code)} was already closed: the change is complete`, "good");
        onClose();
      }
    } finally {
      running.current = false;
      setBusy(false);
    }
  };
  const assignedLabel = outcome?.kind === "partial" ? roleLabel(outcome.assigned.role_code) : "";
  return (
    <Modal open onClose={onClose} busy={busy} title={`Change ${actor.display_name}'s role`}>
      {outcome?.kind === "refused" && <><p className="mb-2 text-[13px] text-slate-700">The replacement was refused, so nothing was changed.</p><ErrorBox error={plainly(outcome.error)} /></>}
      <LiveRegion>
        {outcome?.kind === "partial" && !retry && (
          <div className="mb-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-[13px] text-amber-900">
            <p className="font-medium">Partly done: they now hold both roles.</p>
            <p className="mt-1">
              {assignedLabel} was assigned and is in force, but {roleLabel(current.role_code)} could not be revoked, so it is still in force too.
              Nothing was undone. Retry the revocation below: the assignments are read again first, and {roleLabel(current.role_code)} is revoked
              only if it is still open.
            </p>
          </div>
        )}
        {retry?.kind === "still_open" && (
          <p className="mb-2 text-[13px] text-slate-700">The revocation was refused again, so they still hold both roles. You can retry, or revoke {roleLabel(current.role_code)} from the assignment list later.</p>
        )}
        {retry?.kind === "unchecked" && (
          <p className="mb-2 text-[13px] text-slate-700">The assignments could not be read again, so nothing was sent. They may still hold both roles: retry when the server answers.</p>
        )}
      </LiveRegion>
      {outcome?.kind === "partial" && !retry && <ErrorBox error={plainly(outcome.error)} />}
      {(retry?.kind === "still_open" || retry?.kind === "unchecked") && <ErrorBox error={plainly(retry.error)} />}
      <div className="mb-3 rounded-lg border border-slate-200 bg-slate-50 p-3 text-[13px] text-slate-700">
        Replaces <span className="font-medium">{roleLabel(current.role_code)}</span> <span className="mono text-[11px] text-slate-500">{current.role_code}</span> · {scopeText(current)}.
        The new assignment is recorded first and the current one is then revoked with the same reason; both stay in the history.
      </div>
      <fieldset disabled={done || busy} className="grid min-w-0 gap-3 sm:grid-cols-2">
        <RoleFields idPrefix="change" {...fields} />
        <ReasonField id="change-reason" label="Reason (required, recorded with both changes in the audit trail)" value={reason} onChange={setReason}
          max={max} className="sm:col-span-2" />
      </fieldset>
      {same && <p className="mt-2 text-[12px] text-slate-600">That is the role and scope they already hold: choose another role or scope.</p>}
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={busy} onClick={onClose}>{done ? "Close" : "Cancel"}</button>
        {!done && <button type="button" className="btn-primary" disabled={!ready} onClick={() => void submit()}>{busy ? "Changing…" : "Change role"}</button>}
        {done && (
          <button type="button" className="btn-primary" disabled={busy} onClick={() => void retryNow()}>
            {busy ? "Checking and revoking…" : `Retry revoking ${roleLabel(current.role_code)}`}
          </button>
        )}
      </div>
    </Modal>
  );
}

function RevokeRole({ assignment, onClose, onDone }: { assignment: Assignment; onClose: () => void; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  return (
    <Modal open onClose={onClose} title={`Revoke ${roleLabel(assignment.role_code)}`} size="sm" busy={a.busy}>
      <ErrorBox error={plainly(a.error)} />
      <p className="mb-3 text-[13px] text-slate-600">The assignment is closed now; its history remains. Actions it already authorised stand, and any still committing are refused.</p>
      <ReasonField id="revoke-reason" value={reason} onChange={setReason} />
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={a.busy} onClick={onClose}>Cancel</button>
        <button type="button" className="btn-danger" disabled={!!reasonProblem(reason) || a.busy} onClick={() => a.run(async () => {
          try {
            await api(`/role-assignments/${encodeURIComponent(assignment.assignment_id)}/revoke`, { method: "POST", json: { reason: reason.trim() } });
          } catch (e) {
            if (stale(e)) onDone();
            throw e;
          }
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
function AccountStatusChange({ actor, current, onClose, onDone, onStale }: {
  actor: DirectoryRow; current: string | null; onClose: () => void; onDone: (status: string) => void; onStale: () => void;
}) {
  const target = accountTarget(current);
  const deactivating = target === "DEACTIVATED";
  const [reason, setReason] = useState("");
  const a = useAction();
  const toast = useToast();
  // The server's refusals said plainly (yourself, a role you cannot revoke, already changed, not in the organisation);
  // anything else as lib/errors.ts words it.
  const refusal = a.error ? accountRefusal(a.error, roleLabel) : null;
  return (
    <Modal open onClose={onClose} title={deactivating ? `Deactivate ${actor.display_name}'s account` : `Reactivate ${actor.display_name}'s account`} size="sm" busy={a.busy}>
      <ErrorState error={refusal ?? a.error} title={refusal ? "Not changed" : undefined} />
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
      <ReasonField id="account-reason" value={reason} onChange={setReason} />
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={a.busy} onClick={onClose}>Cancel</button>
        <button type="button" className={deactivating ? "btn-danger" : "btn-primary"} disabled={!!reasonProblem(reason) || a.busy} onClick={() => a.run(async () => {
          try {
            const r = await api<{ status: string; sessions_revoked: number }>(
              `/principals/${encodeURIComponent(actor.actor_id)}/${deactivating ? "deactivate" : "reactivate"}`, { method: "POST", json: { reason: reason.trim() } });
            toast(deactivating ? `Account deactivated${r.sessions_revoked ? `; ${r.sessions_revoked} session(s) ended` : ""}` : "Account reactivated", "good");
            onDone(r.status);
            onClose();
          } catch (e) {
            // 409 (already changed), 404 (no longer in the organisation) or 403 (a role they now hold, or your own access,
            // changed since this drawer was read): the drawer was out of date, so read it again.
            if ([403, 404, 409].includes(statusOf(e) ?? 0)) onStale();
            throw e;
          }
        })}>{a.busy ? (deactivating ? "Deactivating…" : "Reactivating…") : (deactivating ? "Deactivate account" : "Reactivate account")}</button>
      </div>
    </Modal>
  );
}
