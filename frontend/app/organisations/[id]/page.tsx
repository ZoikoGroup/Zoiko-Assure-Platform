"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { CircleCheck, CirclePause, CirclePlay, CircleX, Hourglass, Pencil, UserCheck, UserMinus, UserPlus, UserRound, UserX } from "lucide-react";
import { api, errText, isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { isAcknowledged } from "@/lib/appointmentSafeguard";
import { isReplay, isRetryInProgress, retryKeys, retryRefusalText } from "@/lib/registryRetry";
import { AccessDenied } from "@/components/AccessDenied";
import { NotFound } from "@/components/NotFound";
import { useAuth } from "@/lib/actor";
import { fmtDate } from "@/lib/format";
import {
  HISTORY_KIND_LABEL, accountChangePath, accountStatus, accountTarget, adminAccountApplied, appointmentDecision, appointmentState, changeOutcome, filterHistory,
  foldRevocations, historyCounts, historyKind, holdsAdmin, lastActiveAdmin, nameApplied, namesActors, nextAppointmentExpiry, noActiveAdmin, pendingAppointments,
  recheckOutcome, recordReadPath, reviewApplied, staffNames, statusApplied, targetStatus, type HistoryKind, type NotShown, type ReviewDecision,
} from "@/lib/platformAdmin";
import { industryLabel, sizeLabel } from "@/lib/authFlow";
import { AccountStatusBadge, ChangeAccountStatus } from "@/components/AccountStatus";
import {
  Alert, Breadcrumbs, Button, DescriptionList, EmptyState, ErrorState, Field, Modal, Select, Skeleton, StateBadge, TextInput, Textarea, Timeline,
} from "@/components/ds";
import { ClassificationBadge, count } from "@/components/platformQueue";
import {
  AdminEnrolmentSent, AppointmentAcknowledgement, OrganisationStatus, RegistryHeading, RegistryScope, RegistrySection, queuedByOrganisation,
  outcomeUnknown, refusalText, unconfirmedReason, type AdminAppointment, type AdminEvent, type AppointmentResult, type RegistryAdmin,
  type RegistryRecord,
} from "@/components/PlatformAdmin";
import { PlatformOnly } from "@/components/PlatformOnly";
import { useRegistrySnapshot } from "@/components/RegistrySnapshot";
import { useAction, usePageTitle } from "@/components/ui";

/* Super Admin: one customer organisation's registry record (ZA-TEN-001 WF-TEN-01). Metadata only; no customer data.
   Only the platform Super Admin is served GET /platform/organisations/{id}, so, as on the directory (/organisations),
   nobody else's view makes the request: the server would refuse it and record the refusal in that person's own
   organisation's audit trail. The record is read only once the signed-in person is known to be the Super Admin; anyone
   else sees Access denied, and nothing is rendered before the session is known (components/PlatformOnly.tsx). */
export default function OrganisationPage() {
  return <PlatformOnly><OrganisationRecord /></PlatformOnly>;
}

type Dialog = "edit" | "status" | "admin" | "approve" | "reject" | null;

function OrganisationRecord() {
  const { id } = useParams<{ id: string }>();
  const org = useApi<RegistryRecord>(recordReadPath(id), [], { keepOnFailure: false });
  const [dialog, setDialog] = useState<Dialog>(null);
  const o = org.data;
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle(o?.legal_name ?? "Organisation"); return () => setTitle(""); }, [o?.legal_name, setTitle]);
  const suspended = o?.status === "SUSPENDED";
  // A self-registered organisation awaiting review is decided by Approve or Reject, never Suspend or Reactivate; a
  // rejected one is final (routers/platform.py review_organisation, set_status).
  const pending = o?.status === "PENDING_REVIEW";
  const rejected = o?.status === "REJECTED";
  const profile = o?.profile && Object.values(o.profile).some(Boolean) ? o.profile : null;
  // The Action Queue's own rule decides whether a missing Organisation Admin needs action: an ACTIVE organisation with no
  // active one (none appointed, or every one listed deactivated). A registration awaiting review is its own alert below,
  // never this one, as its Organisation Admin may well be active.
  const needsAdmin = useMemo(() => (o ? queuedByOrganisation([o], "no-active-admin").get(o.tenant_id) : undefined), [o]);
  // Appointment requests still awaiting a decision (security review D1): never an approved, rejected or expired one, judged
  // again as each one's decision window closes. This record is where each is decided; the registry screens and the Action
  // Queue only link here (#appointments, T11). A REJECTED organisation's requests await nobody's decision (pre-push audit
  // M4): its rejection is final and the server refuses to approve them, so none is pending here, as none is in the
  // registry; Appointment requests below shows each as final, with no decision offered.
  const { me } = useAuth();
  const requestsNow = useAppointmentClock(o?.admin_appointments);
  const pendingRequests = useMemo(() => pendingAppointments(rejected ? null : o?.admin_appointments, me?.actor_id, requestsNow),
    [rejected, o?.admin_appointments, me?.actor_id, requestsNow]);
  useSectionFromAddress(!!o);
  // What the last rename, suspension or reactivation did, once its dialog has closed. Opening another dialog clears it.
  const [notice, setNotice] = useState<string | null>(null);
  const openDialog = (d: Dialog) => { setNotice(null); setDialog(d); };
  // The Organisation Admin being removed (SA5 BE-01), while its dialog is open.
  const [removing, setRemoving] = useState<RegistryAdmin | null>(null);
  const openRemove = (a: RegistryAdmin) => { setNotice(null); setDialog(null); setAccountOf(null); setDeciding(null); setRemoving(a); };
  // The Organisation Admin whose account is being deactivated or reactivated (SA5 BE-02), while its dialog is open.
  const [accountOf, setAccountOf] = useState<RegistryAdmin | null>(null);
  const openAccount = (a: RegistryAdmin) => { setNotice(null); setDialog(null); setRemoving(null); setDeciding(null); setAccountOf(a); };
  // An appointment request being approved or rejected (security review D1), while its dialog is open.
  const [deciding, setDeciding] = useState<{ appointment: AdminAppointment; decision: AppointmentDecision } | null>(null);
  const openDecision = (appointment: AdminAppointment, decision: AppointmentDecision) => {
    setNotice(null); setDialog(null); setRemoving(null); setAccountOf(null); setDeciding({ appointment, decision });
  };
  const close = () => setDialog(null);
  // A change's own returned record (or the record read again to confirm one) also updates the shared registry snapshot
  // (SA4 · FE-04), so the other Super Admin screens show it without reading the registry again.
  const registry = useRegistrySnapshot();
  const saved = (data: RegistryRecord) => { org.setData(data); registry.apply(data); };

  // Only the record's own read decides the whole page (the dialogs show their own errors). The server refusing it shows
  // Access denied, and no such organisation Page not found; any other failure keeps the page, with Try again.
  if (isAccessDenied(org.error)) return <AccessDenied />;
  if (isNotFound(org.error)) return <NotFound record />;
  return (
    <div className="space-y-6">
      <Breadcrumbs items={[{ label: "Tenants & Entities", href: "/organisations" }, { label: o?.legal_name ?? "Organisation record" }]} />
      <RegistryHeading kicker="Customer organisation · registry record"
        title={o?.legal_name ?? "Organisation"} badge={o && <OrganisationStatus status={o.status} />}
        actions={o && <>
          <Button variant="secondary" icon={Pencil} onClick={() => openDialog("edit")}>Edit name</Button>
          {!rejected && <Button variant="secondary" icon={UserPlus} onClick={() => openDialog("admin")}>Appoint Organisation Admin</Button>}
          {pending ? <>
            <Button variant="danger" icon={CircleX} onClick={() => openDialog("reject")}>Reject</Button>
            <Button variant="primary" icon={CircleCheck} onClick={() => openDialog("approve")}>Approve</Button>
          </> : rejected ? null : suspended
            ? <Button variant="primary" icon={CirclePlay} onClick={() => openDialog("status")}>Reactivate</Button>
            : <Button variant="danger" icon={CirclePause} onClick={() => openDialog("status")}>Suspend</Button>}
        </>}>
        <p>Status, placement, legal entities and Organisation Admins, administered by the Zoiko platform. This organisation&apos;s regulatory records are not visible here.</p>
      </RegistryHeading>

      {/* Always present, so the outcome is announced when it is written; the visible copy below can be dismissed. */}
      <p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>
      {notice && <Alert tone="verified" onDismiss={() => setNotice(null)}>{notice}</Alert>}

      {!o && org.error ? (
        <RegistrySection title="Registry record">
          <ErrorState error={org.error} title="This organisation record could not be loaded" onRetry={() => org.reload()} />
          <p className="mt-2 text-center type-caption"><Link href="/organisations" className="font-semibold text-accent-fg hover:underline">Back to Tenants &amp; Entities</Link></p>
        </RegistrySection>
      ) : !o ? <RecordLoading /> : (
        <>
          {suspended && (
            <Alert tone="warning" title="This organisation is suspended.">
              Its people cannot sign in and any earlier sessions were ended. Reactivate it to let them sign in again.
            </Alert>
          )}
          {pending && (
            <Alert tone="warning" title="This organisation's registration is awaiting your review.">
              It registered through self-service registration. Its Organisation Admin can sign in but reaches no module until you
              approve it. Check its details below, then Approve or Reject; either needs a reason and is recorded in its audit trail.
            </Alert>
          )}
          {rejected && (
            <Alert tone="critical" title="This organisation's registration was rejected.">
              Nobody in it can sign in. A rejected registration is final and cannot be reactivated.
            </Alert>
          )}
          {pendingRequests.toDecide.length + pendingRequests.yours.length > 0 && <PendingAppointments pending={pendingRequests} />}
          <RegistryScope>
            <span className="font-semibold text-fg">Registry metadata only.</span> Status, placement, legal entities and Organisation Admins.
            This organisation&apos;s evidence, facts and assurance records are not reachable from this role.
          </RegistryScope>

          <RegistrySection title="Registry record" description="Placement (cell, isolation tier and contracting region) is assigned by the server when the organisation is created.">
            <DescriptionList columns={3} items={[
              ["Status", <span key="s" className="inline-flex flex-wrap items-center gap-2"><OrganisationStatus status={o.status} /><code className="type-code text-fg-muted">{o.status}</code></span>],
              ["Organisation ID", <code key="t" className="break-all type-code">{o.tenant_id}</code>],
              ["Contracting region", o.contracting_region],
              ["Isolation tier", <code key="i" className="type-code">{o.isolation_tier}</code>],
              ["Cells", <code key="c" className="type-code">{o.cells.join(", ") || "—"}</code>],
              ["Created", fmtDate(o.created_at, true)],
            ]} />
          </RegistrySection>

          {profile && (
            <RegistrySection title="Registration details" description="As the organisation's registrant gave them at self-service registration. Not verified by Zoiko Assure.">
              <DescriptionList columns={3} items={[
                ["Website", profile.website
                  ? <a key="w" href={profile.website} target="_blank" rel="noopener noreferrer nofollow" className="break-all font-semibold text-accent-fg hover:underline">{profile.website}</a>
                  : "—"],
                ["Industry", industryLabel(profile.industry) || "—"],
                ["Organisation size", sizeLabel(profile.size_band) || "—"],
                ["Business phone", profile.business_phone ?? "—"],
                ["Business address", profile.business_address ?? "—"],
              ]} />
            </RegistrySection>
          )}

          <div className="grid gap-6 xl:grid-cols-2">
            <RegistrySection title="Legal entities" description="Each entity's data stays in its home cell. Further entities are registered by the organisation itself.">
              {o.entities.length === 0 ? <EmptyState compact title="No legal entities recorded" /> : (
                <ul aria-label="Legal entities" className="divide-y divide-line">
                  {o.entities.map((e) => (
                    <li key={e.entity_id} className="py-3 first:pt-0 last:pb-0">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0">
                          <p className="break-words type-secondary font-semibold text-fg">{e.legal_name}</p>
                          <p className="break-all type-code text-fg-muted">{e.entity_id}</p>
                        </div>
                        <StateBadge code={e.status} size="sm" />
                      </div>
                      <DescriptionList columns={3} className="mt-2" items={[
                        ["Country", <code key="c" className="type-code">{e.country}</code>],
                        ["Registration", e.registration_ref ?? "—"],
                        ["Home cell", <code key="h" className="type-code"><span className="whitespace-nowrap">{e.home_cell_id}</span>{e.region && <> · <span className="whitespace-nowrap">{e.region}</span></>}</code>],
                      ]} />
                    </li>
                  ))}
                </ul>
              )}
            </RegistrySection>

            <RegistrySection title="Organisation Admins" description="Role TENANT_OWNER: administers this organisation only, and cannot attest or approve on its behalf.">
              {o.admins.length === 0 ? (
                <div className="flex flex-col items-start gap-3 rounded-card border border-dashed border-line-strong p-4">
                  {needsAdmin && <ClassificationBadge classification={needsAdmin.classification} />}
                  <div className="min-w-0">
                    <p className="type-secondary font-semibold text-fg">No Organisation Admin appointed</p>
                    <p className="mt-0.5 type-caption text-fg-secondary">
                      {needsAdmin ? needsAdmin.why : "Nobody administers this organisation. Its people cannot sign in while it is suspended."}
                    </p>
                  </div>
                  <Button variant="primary" size="sm" icon={UserPlus} onClick={() => openDialog("admin")}>Appoint Organisation Admin</Button>
                </div>
              ) : (
                <>
                {/* Admins are listed but none has an active account (every one deactivated): Action required, by the queue's
                    own rule (needsAdmin, lib/registryFigures.ts, which is lib/platformAdmin.ts noActiveAdmin). */}
                {needsAdmin && (
                  <div className="mb-4 flex flex-col items-start gap-3 rounded-card border border-dashed border-line-strong p-4">
                    <ClassificationBadge classification={needsAdmin.classification} />
                    <div className="min-w-0">
                      <p className="type-secondary font-semibold text-fg">No active Organisation Admin</p>
                      <p className="mt-0.5 type-caption text-fg-secondary">
                        None of the Organisation Admins listed here has an active account. {needsAdmin.why} Reactivate the account
                        of one listed below, or appoint an Organisation Admin.
                      </p>
                    </div>
                    <Button variant="primary" size="sm" icon={UserPlus} onClick={() => openDialog("admin")}>Appoint Organisation Admin</Button>
                  </div>
                )}
                <ul aria-label="Organisation Admins" className="divide-y divide-line">
                  {o.admins.map((a) => {
                    const status = accountStatus(a.status);  // an account whose status is not known is offered no change
                    return (
                      <li key={a.actor_id} className="flex flex-wrap items-start gap-3 py-3 first:pt-0 last:pb-0">
                        <UserRound size={16} aria-hidden className="mt-0.5 shrink-0 text-fg-muted" />
                        {/* At least 12rem, so on a narrow screen the buttons wrap below the name instead of squeezing it. */}
                        <div className="min-w-[12rem] flex-1">
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                            <p className="min-w-0 break-words type-secondary font-medium text-fg">{a.display_name}</p>
                            <AccountStatusBadge status={a.status} size="sm" />
                          </div>
                          <p className="break-all type-code text-fg-muted">{a.email ?? "No email recorded"}</p>
                          {status === "DEACTIVATED" && <p className="mt-0.5 type-caption text-fg-muted">Account deactivated: cannot sign in until it is reactivated.</p>}
                        </div>
                        <div className="flex max-w-full shrink-0 flex-wrap justify-end gap-2">
                          {status && (
                            <Button variant="secondary" size="sm" icon={status === "ACTIVE" ? UserX : UserCheck} onClick={() => openAccount(a)}
                              aria-label={`${status === "ACTIVE" ? "Deactivate" : "Reactivate"} ${a.display_name}'s account`}>
                              {status === "ACTIVE" ? "Deactivate" : "Reactivate"}
                            </Button>
                          )}
                          <Button variant="secondary" size="sm" icon={UserMinus} onClick={() => openRemove(a)}
                            aria-label={`Remove ${a.display_name}'s Organisation Admin role`}>Remove</Button>
                        </div>
                      </li>
                    );
                  })}
                </ul>
                </>
              )}
              {(o.admin_appointments?.length ?? 0) > 0 && <AppointmentRequests requests={o.admin_appointments ?? []} now={requestsNow} final={rejected} onDecide={openDecision} />}
            </RegistrySection>
          </div>

          <RegistrySection title="Administrative history"
            description={`Platform changes to this organisation, as recorded in its audit trail, newest first.${o.admin_events.length >= 50 ? " The registry returns the 50 most recent." : ""}`}>
            {o.admin_events.length === 0 ? <EmptyState compact title="No platform changes recorded" /> : <AdministrativeHistory events={o.admin_events} />}
          </RegistrySection>
        </>
      )}

      {o && dialog === "edit" && <EditName org={o} onClose={close} onSaved={saved} onDone={setNotice} />}
      {o && dialog === "status" && <ChangeStatus org={o} onClose={close} onSaved={saved} onDone={setNotice} />}
      {o && (dialog === "approve" || dialog === "reject") && (
        <ReviewRegistration decision={dialog === "approve" ? "APPROVE" : "REJECT"} org={o} onClose={close} onSaved={saved} onDone={setNotice} />
      )}
      {o && dialog === "admin" && <AppointAdmin org={o} onClose={close} onSaved={saved} onRefresh={() => { org.reload(); registry.invalidate(); }} />}
      {o && removing && <RemoveAdmin org={o} admin={removing} onClose={() => setRemoving(null)} onSaved={saved} onDone={setNotice} />}
      {o && accountOf && <AdminAccount org={o} admin={accountOf} onClose={() => setAccountOf(null)} onSaved={saved} onDone={setNotice} />}
      {o && deciding && (
        <DecideAppointment org={o} appointment={deciding.appointment} decision={deciding.decision} onClose={() => setDeciding(null)}
          onSaved={saved} onDone={setNotice} />
      )}
    </div>
  );
}

function RecordLoading() {
  return (
    <div role="status" aria-label="Loading the organisation record" className="space-y-6">
      {[0, 1, 2].map((i) => (
        <div key={i} className="rounded-panel border border-line bg-surface-raised/70 p-6">
          <Skeleton className="h-5 w-48" />
          <Skeleton className="mt-4 h-4 w-3/4" />
          <Skeleton className="mt-2 h-4 w-1/2" />
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------------------------------- administrative history */
/** Readable names for the audit actions this record lists (routers/platform.py `_detail`). Any other action is shown
 *  as recorded. The recorded code stays visible beside each entry. */
const EVENT_LABEL: Record<string, string> = {
  "organisation.created": "Organisation created",
  "organisation.self_registered": "Organisation registered (self-service)",
  "organisation.approved": "Registration approved",
  "organisation.rejected": "Registration rejected",
  "organisation.updated": "Organisation details updated",
  "organisation.admin_appointed": "Organisation Admin appointed",
  "organisation.admin_appointment_requested": "Organisation Admin appointment requested",
  "organisation.admin_appointment_approved": "Organisation Admin appointment approved",
  "organisation.admin_appointment_rejected": "Organisation Admin appointment rejected",
  "organisation.admin_revoked": "Organisation Admin removed",
  "account.bootstrap_created": "Account created at start-up",
  // An Organisation Admin's own account and role records, which the record lists with the organisation's history
  // (backend SHARED_ADMIN_ACTIONS): SA5 BE-02 deactivation and reactivation, BE-01 role revocation.
  "account.deactivated": "Organisation Admin account deactivated",
  "account.reactivated": "Organisation Admin account reactivated",
  "role.revoked": "Organisation Admin role revoked",
};
function eventTitle(e: AdminEvent): string {
  if (e.action === "organisation.status_changed") {
    return e.new_state === "SUSPENDED" ? "Organisation suspended" : e.new_state === "ACTIVE" ? "Organisation reactivated" : "Organisation status changed";
  }
  return EVENT_LABEL[e.action] ?? e.action;
}

/** The history, with a filter by kind of change (offered when it holds more than one kind) and the acting accounts'
 *  names. The record carries each actor's ID only. Platform changes are made by Zoiko staff accounts, which the staff
 *  directory (GET /actors) names: it is served to this role, lists tenant-less accounts only and records no audit entry,
 *  so it is read once, and only when an entry names an actor. An ID it does not name stays an ID. Filtering is done on
 *  the entries already read and makes no request. An Organisation Admin's removal is one entry, which also shows the
 *  role records it wrote (lib/platformAdmin.ts foldRevocations), so it is neither listed nor counted twice. */
function AdministrativeHistory({ events: recorded }: { events: AdminEvent[] }) {
  const { me } = useAuth();
  const [kind, setKind] = useState<HistoryKind | "">("");
  const events = useMemo(() => foldRevocations(recorded), [recorded]);
  const counts = useMemo(() => historyCounts(events), [events]);
  const active = kind && counts.has(kind) ? kind : "";  // a kind the record no longer holds falls back to every entry
  const shown = useMemo(() => filterHistory(events, active), [events, active]);
  const staff = useApi<unknown>(namesActors(recorded) ? "/actors" : null, [], { keepOnFailure: false });
  const names = useMemo(() => staffNames(staff.data), [staff.data]);
  const options = [{ value: "", label: `All recorded changes (${events.length})` },
    ...[...counts].map(([k, n]) => ({ value: k, label: `${HISTORY_KIND_LABEL[k]} (${n})` }))];
  return (
    <div className="space-y-4">
      {(counts.size > 1 || staff.error) && (
        <div className="flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
          {counts.size > 1 ? (
            <div className="md:w-80">
              <Field label="Show">
                <Select value={active} onChange={(e) => setKind(e.target.value as HistoryKind | "")} options={options} />
              </Field>
            </div>
          ) : <span />}
          {!!staff.error && (
            <p className="type-caption text-fg-muted">
              Account names could not be loaded, so account IDs are shown.{" "}
              <button type="button" onClick={() => staff.reload()} className="font-semibold text-accent-fg underline-offset-4 hover:underline">Try again</button>
            </p>
          )}
        </div>
      )}
      {active && <p className="type-caption text-fg-muted" aria-live="polite">Showing {shown.length} of {events.length} recorded changes.</p>}
      <Timeline label="Administrative history" items={shown.map((e) => ({
        id: String(e.record_seq),
        title: eventTitle(e),
        meta: <EventMeta e={e} name={e.actor_id ? names.get(e.actor_id) : undefined} you={!!e.actor_id && e.actor_id === me?.actor_id} />,
        description: <EventDetail e={e} />,
      }))} />
    </div>
  );
}

/** When, who and the recorded action code. The acting account's name, where the staff directory gives one, stands
 *  beside its recorded ID (which always stays visible). */
function EventMeta({ e, name, you }: { e: AdminEvent; name?: string; you?: boolean }) {
  return (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
      <time dateTime={e.recorded_at}>{fmtDate(e.recorded_at, true)}</time>
      <span aria-hidden>·</span>
      {e.actor_id ? (
        <span>
          {name && <><span className="font-semibold text-fg-secondary">{name}</span>{you && " (you)"}<span aria-hidden> · </span><span className="sr-only">, </span></>}
          Actor ID <code className="break-all type-code">{e.actor_id}</code>
        </span>
      ) : <span>{historyKind(e.action) === "bootstrap" ? "Recorded by the server at start-up" : "Actor not recorded"}</span>}
      <span aria-hidden>·</span>
      <code className="type-code">{e.action}</code>
    </span>
  );
}

function EventDetail({ e }: { e: AdminEvent & { revocations?: AdminEvent[] } }) {
  if (!e.prior_state && !e.new_state && !e.reason && !e.revocations?.length) return null;
  return (
    <div className="space-y-0.5">
      {(e.prior_state || e.new_state) && (
        <p>
          <code className="type-code">{e.prior_state ?? "none"}</code><span aria-hidden> → </span><span className="sr-only"> to </span>
          <code className="type-code">{e.new_state ?? "none"}</code>
        </p>
      )}
      {e.reason && <p className="break-words">{e.reason}</p>}
      {/* The role records this removal wrote (foldRevocations), kept with it rather than listed as removals of their own. */}
      {e.revocations?.map((r) => (
        <p key={r.record_seq} className="break-words">
          Also recorded as <code className="type-code">{r.action}</code>{r.reason ? <>: {r.reason}</> : null}
        </p>
      ))}
    </div>
  );
}

/* --------------------------------------------------------------------------------------------------------- dialogs */
type DialogProps = { org: RegistryRecord; onClose: () => void; onSaved: (o: RegistryRecord) => void };
/** A rename or status change also reports what it did, for the page to say once the dialog has closed. */
type ChangeProps = DialogProps & { onDone: (message: string) => void };

/** Why a change did not go through, as its dialog explains it.
 *  - refused: the server refused it (403, 404, 422 …; an Idempotency-Key refusal; EMAIL_UNAVAILABLE or EMAIL_TAKEN);
 *    nothing was changed.
 *  - stale: the server answered 409 (the organisation already had that status), and the record read again does not
 *    show the change either, so its state moved on while the page showed an older one.
 *  - unconfirmed: no answer, or a server fault, and the record read again does not show the change.
 *  `recheckError`: the record could not be read again, so nothing is known yet. `explained`: the record read again shows
 *  something more specific than "not shown" (an appointment request decided another way, expired, or not listed). */
type ChangeProblem = { kind: "refused" | "stale" | "unconfirmed"; error: unknown; recheckError?: unknown; explained?: NotShown };

/** One registry change (rename, suspend or reactivate; also a registration review and an appointment decision) sent
 *  from a dialog.
 *
 *  While it is sent nothing closes the dialog (Cancel, Close, Escape, the backdrop) and a second submit is ignored: a
 *  ref, as in ConfirmDialog and CreateOrganisation, because the shared dialog keeps the close it was given when it opened
 *  and Enter can submit again before a re-render. A rename and a status change carry an Idempotency-Key (SA5 BE-04,
 *  lib/registryRetry.ts: the same key while the dialog sends the same request), so the server never applies one attempt
 *  twice; a review and an appointment decision take none. The server's refusal of a key (409 idempotency_in_progress or
 *  idempotency_conflict: this attempt did nothing) is shown as it is, and the shared registry snapshot is read again by
 *  the next screen that needs it, since the earlier attempt's outcome is not known here. An answer that may hide a
 *  saved change (no answer, a server fault, or a 409 saying the status is already the one asked for) is followed by one
 *  fresh read of the record (GET /platform/organisations/{id}; each read is recorded in that organisation's audit trail,
 *  so it is made once and never repeated on its own). The page takes that record either way. If it shows the change,
 *  the dialog closes and the page says so; if not, the dialog stays open with the reason, and trying again is safe: the
 *  same request is sent under the same key, a rename to the name already held changes nothing, and a status already
 *  held is refused with a 409. */
function useRegistryChange({ org, onClose, onSaved, onDone }: ChangeProps) {
  const registry = useRegistrySnapshot();
  const busy = useRef(false);
  const [phase, setPhase] = useState<"idle" | "sending" | "checking">("idle");
  const [problem, setProblem] = useState<ChangeProblem | null>(null);
  const close = () => { if (!busy.current) onClose(); };
  const send = (request: () => Promise<RegistryRecord>, applied: (r: RegistryRecord) => boolean,
    say: { saved: (r: RegistryRecord) => string; already: (r: RegistryRecord) => string; otherwise?: (r: RegistryRecord) => NotShown | null }) => {
    if (busy.current) return;
    busy.current = true;
    setPhase("sending");
    setProblem(null);
    void (async () => {
      try {
        const r = await request();
        onSaved(r);
        onDone(say.saved(r));
        onClose();
      } catch (err) {
        // An Idempotency-Key refusal is a 409 too, but says nothing about the record: this attempt did nothing.
        // Still being carried out (idempotency_in_progress): no registry read is taken as current until it can have landed.
        if (retryRefusalText(err) !== null) { registry.invalidate({ inProgress: isRetryInProgress(err) }); setProblem({ kind: "refused", error: err }); return; }
        const outcome = changeOutcome(err);
        if (outcome === "refused") { setProblem({ kind: "refused", error: err }); return; }
        setPhase("checking");
        const kind = outcome === "stale" ? "stale" : "unconfirmed";
        try {
          const now = await api<RegistryRecord>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}`, { fresh: true });
          onSaved(now);
          // Made only if the record shows it (lib/platformAdmin.ts recheckOutcome); otherwise the dialog says why not.
          const next = recheckOutcome(now, outcome, applied, say);
          if ("done" in next) {
            onDone(next.done);
            onClose();
            return;
          }
          setProblem({ kind: next.problem, error: err, explained: next.explained ?? undefined });
        } catch (again) {
          // Whether the change was saved is unknown: the shared registry snapshot is read again by the next screen that
          // needs it (SA4 · FE-04).
          registry.invalidate();
          setProblem({ kind, error: err, recheckError: again });
        }
      } finally {
        busy.current = false;
        setPhase("idle");
      }
    })();
  };
  return { busy: phase !== "idle", phase, problem, close, send };
}

function ChangeProblemAlert({ problem }: { problem: ChangeProblem }) {
  if (problem.kind === "refused") return <Alert tone="critical" live="assertive">{refusalText(problem.error)}</Alert>;
  if (problem.explained) {
    return (
      <Alert tone="warning" live="assertive" title={problem.explained.title}>
        {problem.kind === "stale"
          ? <>The server answered that this conflicts with the current state ({errText(problem.error)}).</>
          : unconfirmedReason(problem.error)}{" "}
        {problem.explained.text}
      </Alert>
    );
  }
  if (problem.kind === "stale") {
    return (
      <Alert tone="warning" live="assertive" title="The organisation's record had changed">
        The server answered that this conflicts with the organisation&apos;s current state ({errText(problem.error)}).{" "}
        {problem.recheckError
          ? <>Its record could not be read again ({errText(problem.recheckError)}). Close this dialog and reload the page before trying again.</>
          : <>Its record has been read again and the page now shows it: check it before trying again.</>}
      </Alert>
    );
  }
  return (
    <Alert tone="warning" live="assertive" title={problem.recheckError ? "The change may have been saved" : "The change was not confirmed"}>
      {unconfirmedReason(problem.error)}{" "}
      {problem.recheckError
        ? <>The organisation&apos;s record could not be read again to check ({errText(problem.recheckError)}). Close this dialog and reload the page to see whether it was saved. Trying again cannot apply it twice.</>
        : <>The organisation&apos;s record, read again just now, does not show the change. You can try again; trying again cannot apply it twice.</>}
    </Alert>
  );
}

function EditName(props: ChangeProps) {
  const { org } = props;
  const [name, setName] = useState(org.legal_name);
  const c = useRegistryChange(props);
  const [keys] = useState(retryKeys);  // SA5 BE-04: one Idempotency-Key per attempt of this dialog
  const formId = useId();
  const valid = name.trim().length >= 2 && !nameApplied(org, name);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    const wanted = name.trim();
    const json = { legal_name: wanted };
    c.send(() => api<RegistryRecord>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}`, { method: "PATCH", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), confirmSubject: { id: org.tenant_id, name: org.legal_name } }),
      (r) => nameApplied(r, wanted),
      { saved: (r) => `Name changed to “${r.legal_name}”. The change is recorded in the organisation's audit trail.`,
        already: (r) => `The organisation is now named “${r.legal_name}”.` });
  };
  return (
    <Modal open onClose={c.close} title="Edit organisation name" size="sm" footer={<>
      <Button variant="secondary" onClick={c.close} disabled={c.busy}>Cancel</Button>
      <Button type="submit" form={formId} variant="primary" disabled={!valid} loading={c.busy}>
        {c.phase === "checking" ? "Checking the record…" : c.busy ? "Saving…" : "Save"}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {c.problem && <ChangeProblemAlert problem={c.problem} />}
        <Field label="Organisation legal name" required hint="The change is recorded in the organisation's audit trail.">
          <TextInput value={name} maxLength={200} onChange={(e) => setName(e.target.value)} />
        </Field>
      </form>
    </Modal>
  );
}

/** Suspend or reactivate. Suspending needs the reason and the organisation's legal name typed exactly; the button stays
 *  disabled until both are given, and the submit handler checks them again, so Enter cannot skip them either. */
function ChangeStatus(props: ChangeProps) {
  const { org } = props;
  const target = targetStatus(org.status);
  const suspending = target === "SUSPENDED";
  const [reason, setReason] = useState("");
  const [typed, setTyped] = useState("");
  const c = useRegistryChange(props);
  const [keys] = useState(retryKeys);  // SA5 BE-04: one Idempotency-Key per attempt of this dialog
  const formId = useId();
  const nameMatches = typed.trim() === org.legal_name;
  // ZA-BE02-ZA1: the server reactivates an organisation only while it has an active Organisation Admin (409 otherwise,
  // nothing written), so a reactivation the record already shows it would refuse is not sent.
  const withoutAdmin = !suspending && noActiveAdmin(org);
  const valid = reason.trim().length >= 3 && (!suspending || nameMatches) && !withoutAdmin;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    const wanted = target;
    const json = { status: wanted, reason: reason.trim() };
    c.send(() => api<RegistryRecord>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}/status`, { method: "POST", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), confirmSubject: { id: org.tenant_id, name: org.legal_name } }),
      (r) => statusApplied(r, wanted),
      { saved: (r) => wanted === "SUSPENDED"
          ? `${r.legal_name} is suspended. Its people's active sessions were ended, and nobody in it can sign in until it is reactivated.`
          : `${r.legal_name} is active again. Its people can sign in.`,
        already: (r) => `${r.legal_name} was already ${wanted === "SUSPENDED" ? "suspended" : "active"}: an earlier attempt or another Super Admin had changed it. The page now shows its current record; nothing more was changed.` });
  };
  const verb = suspending ? "Suspending…" : "Reactivating…";
  return (
    <Modal open onClose={c.close} title={suspending ? "Suspend organisation" : "Reactivate organisation"} size={suspending ? "md" : "sm"} footer={<>
      <Button variant="secondary" onClick={c.close} disabled={c.busy}>Cancel</Button>
      <Button type="submit" form={formId} variant={suspending ? "danger" : "primary"} disabled={!valid} loading={c.busy}>
        {c.phase === "checking" ? "Checking the record…" : c.busy ? verb : suspending ? "Suspend organisation" : "Reactivate organisation"}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {c.problem && <ChangeProblemAlert problem={c.problem} />}
        {withoutAdmin && (
          <Alert tone="warning" title={`${org.legal_name} has no active Organisation Admin`}>
            An organisation is reactivated only while it has an active Organisation Admin. Appoint one, or reactivate the account
            of an Organisation Admin listed on this record, then reactivate the organisation.
          </Alert>
        )}
        {suspending ? (
          <Alert tone="critical" title={`Suspending ${org.legal_name}`}>
            <ul className="mt-1 list-disc space-y-1 pl-5">
              <li>Every active session of its people is revoked now.</li>
              <li>Nobody in the organisation can sign in or use Zoiko Assure until it is reactivated.</li>
              <li>No data is deleted, and its records are not changed.</li>
              <li>The change and your reason are recorded in the organisation&apos;s audit trail.</li>
            </ul>
          </Alert>
        ) : (
          <p>Reactivating sets <b className="text-fg">{org.legal_name}</b> to Active, so its people can sign in again. Sessions that ended when it was suspended stay ended.</p>
        )}
        <Field label="Reason" required hint="Recorded in the audit trail. At least 3 characters.">
          <Textarea rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
        </Field>
        {suspending && (
          <Field label="Type the organisation's legal name to confirm" required
            hint={<>Enter <b className="break-words text-fg">{org.legal_name}</b> exactly as shown.</>}
            error={typed.trim() && !nameMatches ? "This does not match the organisation's legal name." : undefined}>
            <TextInput value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} />
          </Field>
        )}
      </form>
    </Modal>
  );
}

/** Approve or reject a self-registered organisation (POST /platform/organisations/{id}/review). Rejecting is final and
 *  needs the organisation's legal name typed exactly, as suspending does; both need a reason. */
function ReviewRegistration({ decision, ...props }: ChangeProps & { decision: ReviewDecision }) {
  const { org } = props;
  const approving = decision === "APPROVE";
  const [reason, setReason] = useState("");
  const [typed, setTyped] = useState("");
  const c = useRegistryChange(props);
  const formId = useId();
  const nameMatches = typed.trim() === org.legal_name;
  const valid = reason.trim().length >= 3 && (approving || nameMatches);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    c.send(() => api<RegistryRecord>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}/review`, { method: "POST", json: { decision, reason: reason.trim() }, confirmSubject: { id: org.tenant_id, name: org.legal_name } }),
      (r) => reviewApplied(r, decision),
      { saved: (r) => approving
          ? `${r.legal_name} is approved. Its people can now use the modules their roles permit, and its Organisation Admins were emailed.`
          : `${r.legal_name}'s registration is rejected. Its people's sessions were ended and nobody in it can sign in.`,
        already: (r) => `${r.legal_name} had already been reviewed: an earlier attempt or another Super Admin decided it. The page now shows its current record; nothing more was changed.` });
  };
  return (
    <Modal open onClose={c.close} title={approving ? "Approve organisation" : "Reject registration"} size={approving ? "sm" : "md"} footer={<>
      <Button variant="secondary" onClick={c.close} disabled={c.busy}>Cancel</Button>
      <Button type="submit" form={formId} variant={approving ? "primary" : "danger"} disabled={!valid} loading={c.busy}>
        {c.phase === "checking" ? "Checking the record…" : c.busy ? (approving ? "Approving…" : "Rejecting…") : approving ? "Approve organisation" : "Reject registration"}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {c.problem && <ChangeProblemAlert problem={c.problem} />}
        {approving ? (
          <p>Approving sets <b className="text-fg">{org.legal_name}</b> to Active. Its Organisation Admin can then use the modules the role permits
            (organisation administration and its records; no attest or approve rights). Zoiko platform roles are never granted.</p>
        ) : (
          <Alert tone="critical" title={`Rejecting ${org.legal_name}`}>
            <ul className="mt-1 list-disc space-y-1 pl-5">
              <li>Every active session of its people is ended now, and nobody in it can sign in.</li>
              <li>A rejected registration is final: it cannot be approved or reactivated later.</li>
              <li>The decision and your reason are recorded in the organisation&apos;s audit trail.</li>
            </ul>
          </Alert>
        )}
        <Field label="Reason" required hint="Recorded in the audit trail. At least 3 characters.">
          <Textarea rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
        </Field>
        {!approving && (
          <Field label="Type the organisation's legal name to confirm" required
            hint={<>Enter <b className="break-words text-fg">{org.legal_name}</b> exactly as shown.</>}
            error={typed.trim() && !nameMatches ? "This does not match the organisation's legal name." : undefined}>
            <TextInput value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} />
          </Field>
        )}
      </form>
    </Modal>
  );
}

function AppointAdmin({ org, onClose, onSaved, onRefresh }: DialogProps & { onRefresh: () => void }) {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  // The Organisation Admin acknowledgement (SA3 · FE-03), given for the email entered; Appoint is sent only with it.
  const [ackFor, setAckFor] = useState<string | null>(null);
  const a = useAction();
  const [keys] = useState(retryKeys);  // SA5 BE-04: one Idempotency-Key per attempt of this dialog
  const formId = useId();
  const result = a.result as AppointmentResult | null;
  const valid = name.trim().length >= 2 && /.+@.+\..+/.test(email.trim()) && isAcknowledged(ackFor, email);
  // While the request runs (and the security-key prompt that confirms it, lib/api.ts) nothing closes this dialog (Cancel,
  // Close, Escape, the backdrop) and a second submit is ignored, so its outcome is always shown. Refs, as in ConfirmDialog
  // (components/ds/Feedback.tsx): the Escape handler keeps the close it was given when the dialog opened.
  const busy = useRef(false);
  // An attempt in this dialog had an unknown outcome (outcomeUnknown), or the server refused its Idempotency-Key (an
  // earlier attempt under it is still running, or the key went with another request: what that attempt did is not known
  // here). Kept for the dialog's life, as a later refusal such as "already exists" may be that attempt's doing. The
  // shared registry snapshot is marked out of date at once, which makes no request, so the next Super Admin screen reads
  // it again even if this dialog is never closed (navigating away). The record is read again when the dialog closes, not
  // at once, because this dialog is shown only while the record is, and a read that failed would take it (and its
  // warning) away.
  const unconfirmed = useRef(false);
  const registry = useRegistrySnapshot();
  const close = () => {
    if (busy.current) return;
    if (unconfirmed.current) onRefresh();
    onClose();
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid || busy.current) return;
    busy.current = true;
    void a.run(async () => {
      try {
        // 201: appointed, and the appointee emailed an enrolment link. 202: the organisation already has an active
        // Organisation Admin, so the appointment is a request that another Super Admin decides (security review D1). A
        // retry of an attempt whose answer never arrived is answered with the record as it is now, and neither (SA5 BE-04).
        const json = { display_name: name.trim(), email: email.trim() };
        const r = await api<AppointmentResult>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}/admins`, { method: "POST", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), confirmSubject: { id: org.tenant_id, name: org.legal_name } });
        const { admin_enrolment: _link, appointment: _requested, ...record } = r;
        onSaved(record);  // the server's own updated record, so the page is current without a second read
        return r;
      } catch (err) {
        if (outcomeUnknown(err) || retryRefusalText(err) !== null) { unconfirmed.current = true; registry.invalidate({ inProgress: isRetryInProgress(err) }); }
        throw err;
      } finally {
        busy.current = false;
      }
    });
  };
  return (
    <Modal open onClose={close} title="Appoint Organisation Admin" footer={result ? <Button variant="primary" onClick={close}>Done</Button> : <>
      <Button variant="secondary" onClick={close} disabled={a.busy}>Cancel</Button>
      <Button type="submit" form={formId} variant="primary" disabled={!valid} loading={a.busy}>Appoint</Button>
    </>}>
      {result ? (
        isReplay(result) ? (
          <Alert tone="warning" title="Already done by your earlier attempt">
            Your earlier attempt reached the server before its answer was lost, so nothing was done twice. Either{" "}
            {email.trim().toLowerCase()} was appointed and emailed their enrolment link, or the appointment was requested for
            another Super Admin to approve: the organisation&apos;s record behind this dialog shows which.
          </Alert>
        ) : result.appointment ? (
          <Alert tone="info" title="Appointment requested: another Super Admin must approve it">
            {org.legal_name} already has an active Organisation Admin, so {result.appointment.display_name} ({result.appointment.email}) is
            appointed only when a Super Admin other than you approves the request, by {fmtDate(result.appointment.expires_at, true)}.
            The organisation&apos;s active Organisation Admins have been told by email. No account exists until then.
          </Alert>
        ) : <AdminEnrolmentSent enrolment={result.admin_enrolment} />
      ) : (
        <form id={formId} onSubmit={submit} className="space-y-4">
          {!!a.error && (outcomeUnknown(a.error) ? (
            <Alert tone="warning" live="assertive" title="The admin may have been appointed">
              {unconfirmedReason(a.error)} The server may have appointed {email.trim() || "this person"} before then. Appoint
              again without changing anything: the server recognises this attempt and never appoints them twice. If they were
              appointed, they were emailed their enrolment link.
            </Alert>
          ) : <Alert tone="critical" live="assertive">{refusalText(a.error)}</Alert>)}
          <p>The new admin gets role TENANT_OWNER in {org.legal_name} only, and is emailed a single-use link to choose their own
            password. If {org.legal_name} already has an active Organisation Admin, another Super Admin must approve the appointment.</p>
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Name" required><TextInput value={name} maxLength={120} onChange={(e) => setName(e.target.value)} /></Field>
            <Field label="Email" required><TextInput type="email" value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
          </div>
          <AppointmentAcknowledgement organisation={org.legal_name} email={email} ackFor={ackFor} onAck={setAckFor} disabled={a.busy} />
        </form>
      )}
    </Modal>
  );
}

/** Deactivate or reactivate an Organisation Admin's account (SA5 BE-02: POST /platform/principals/{id}/deactivate or
 *  /reactivate {reason}), from its row in this record. The answer is the organisation's record (routers/platform.py
 *  `_detail`), which the page and the shared registry snapshot take. A change whose outcome is in doubt is checked by one
 *  fresh read of the record (components/AccountStatus.tsx).
 *
 *  Deactivating the only active Organisation Admin of an active organisation cannot be sent: the server would refuse it
 *  (409), and only after asking for the security key, since the confirmation is checked first. The dialog says so. */
function AdminAccount({ admin, ...props }: ChangeProps & { admin: RegistryAdmin }) {
  const { org, onClose, onSaved, onDone } = props;
  const registry = useRegistrySnapshot();
  const target = accountTarget(accountStatus(admin.status) ?? "ACTIVE");  // the row offers the change only for a known status
  const deactivating = target === "DEACTIVATED";
  const name = admin.display_name;
  const record = `/platform/organisations/${encodeURIComponent(org.tenant_id)}`;
  const blocked = deactivating && lastActiveAdmin(org, admin.actor_id) ? (
    <Alert tone="warning" title={`${name} is this organisation's only active Organisation Admin`}>
      An active organisation must keep at least one active Organisation Admin, so {name}&apos;s account cannot be deactivated yet.
      Appoint another Organisation Admin first.
    </Alert>
  ) : undefined;
  const state = deactivating ? "deactivated" : "active";
  return (
    <ChangeAccountStatus<RegistryRecord>
      name={name} target={target} recordedIn={`${org.legal_name}'s audit trail`} blocked={blocked}
      send={(reason) => api<RegistryRecord>(accountChangePath(admin.actor_id, target), { method: "POST", json: { reason }, confirmSubject: { id: admin.actor_id, name } })}
      onSaved={onSaved}
      recheck={async () => {
        const now = await api<RegistryRecord>(record, { fresh: true });
        onSaved(now);
        return adminAccountApplied(now, admin.actor_id, target);
      }}
      onRecheckFailed={() => registry.invalidate()}  // the next screen that needs the registry reads it again
      messages={{
        saved: (r) => deactivating
          ? `${name}'s account is deactivated. Any active session of theirs was ended, and they cannot sign in until it is reactivated. The change and your reason are recorded in ${r.legal_name}'s audit trail.`
          : `${name}'s account is active again, so they can sign in. The change and your reason are recorded in ${r.legal_name}'s audit trail.`,
        already: `${name}'s account was already ${state}: an earlier attempt or another Super Admin had changed it. The page now shows the current record; nothing more was changed.`,
        recovered: `The connection failed before the server answered, but the record read again shows ${name}'s account is ${state}. The change is recorded in ${org.legal_name}'s audit trail.`,
      }}
      onDone={onDone} onClose={onClose} />
  );
}

/** Remove an Organisation Admin's role (SA5 BE-01: POST /platform/organisations/{id}/admins/{actor_id}/revoke {reason}).
 *  The person keeps their account; their TENANT_OWNER role ends and so do their sessions.
 *
 *  The server needs a security-key confirmation of this very removal (security review D2, app/step_up.py). When it
 *  answers 403 STEP_UP_REQUIRED, lib/api.ts asks the person's key for it and sends the removal again with the same
 *  reason, with no further click; a prompt that is closed or times out changes nothing and is shown as the refusal.
 *
 *  When the record shows the person is the only active Organisation Admin of an active organisation, the removal cannot be
 *  sent: the server would refuse it (409), and only after asking for the security key, since the confirmation is checked
 *  first. The dialog says so and asks for the replacement to be appointed first.
 *
 *  As with the other changes, nothing closes the dialog while the request (and its key prompt) is under way, and a second submit
 *  is ignored (refs: the shared dialog keeps the close it was given when it opened). The endpoint takes no idempotency
 *  key, so an answer that may hide a removal (no answer, a server fault) and a 404 (the person no longer holds the role)
 *  are followed by one fresh read of the record: if it no longer lists the person, the removal is taken as made. Sending
 *  again is safe: a role no longer held is refused (404) and nothing is removed twice. A 409 is the server refusing to
 *  leave an active organisation without an active Organisation Admin (the page's record was out of date); nothing was
 *  changed, and the record is read again once so the page shows why. */
function RemoveAdmin({ admin, ...props }: ChangeProps & { admin: RegistryAdmin }) {
  const { org, onClose, onSaved, onDone } = props;
  const registry = useRegistrySnapshot();
  const [reason, setReason] = useState("");
  const [phase, setPhase] = useState<"idle" | "sending" | "checking">("idle");
  const [problem, setProblem] = useState<ChangeProblem | null>(null);
  const busy = useRef(false);
  const formId = useId();
  const name = admin.display_name;
  const trimmed = reason.trim();
  const valid = trimmed.length >= 3 && trimmed.length <= 500;
  const lastAdmin = lastActiveAdmin(org, admin.actor_id);
  const close = () => { if (!busy.current) onClose(); };

  const send = (why: string) => {
    if (busy.current) return;
    busy.current = true;
    setPhase("sending");
    setProblem(null);
    void (async () => {
      try {
        const { revocation, ...record } = await api<RegistryRecord & { revocation: { sessions_revoked: number } }>(
          `/platform/organisations/${encodeURIComponent(org.tenant_id)}/admins/${encodeURIComponent(admin.actor_id)}/revoke`,
          { method: "POST", json: { reason: why }, confirmSubject: { id: admin.actor_id, name } });
        onSaved(record);  // the server's own record, so the page is current without a second read
        const n = revocation?.sessions_revoked ?? 0;
        onDone(`${name} no longer holds the Organisation Admin role in ${record.legal_name}. ${n === 0 ? "They had no active session." : `${n} active session${n === 1 ? " was" : "s were"} ended.`} Their account remains. The removal and your reason are recorded in the organisation's audit trail.`);
        onClose();
      } catch (err) {
        const outcome = changeOutcome(err);
        const unknown = outcome === "unknown";
        // A 403 (including a key confirmation not given), 422 …: refused, and nothing here is in doubt. No answer, a server
        // fault, a 404 (no longer an admin) or a
        // 409 (the last active admin): the record is read again once.
        if (outcome === "refused" && !isNotFound(err)) { setProblem({ kind: "refused", error: err }); return; }
        setPhase("checking");
        const kind = unknown ? "unconfirmed" : "refused";
        try {
          const now = await api<RegistryRecord>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}`, { fresh: true });
          onSaved(now);
          if (!holdsAdmin(now, admin.actor_id)) {
            onDone(unknown
              ? `The connection failed before the server answered, but the record read again shows ${name} no longer holds the Organisation Admin role in ${now.legal_name}. The removal is recorded in the organisation's audit trail.`
              : `${name} no longer held the Organisation Admin role: an earlier attempt or another Super Admin had removed it. The page now shows the current record; nothing more was changed.`);
            onClose();
            return;
          }
          setProblem({ kind, error: err });
        } catch (again) {
          registry.invalidate();  // whether it was removed is unknown: the next screen that needs the registry reads it again
          setProblem({ kind, error: err, recheckError: again });
        }
      } finally {
        busy.current = false;
        setPhase("idle");
      }
    })();
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid || lastAdmin) return;
    send(trimmed);
  };
  const working = phase !== "idle";
  const locked = working;
  return (
    <Modal open onClose={close} title="Remove Organisation Admin" size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={locked}>Cancel</Button>
      <Button type="submit" form={formId} variant="danger" disabled={!valid || lastAdmin} loading={working}>
        {phase === "checking" ? "Checking the record…" : working ? "Confirm with your security key…" : "Remove admin role"}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {problem && <ChangeProblemAlert problem={problem} />}
        {lastAdmin && (
          <Alert tone="warning" title={`${name} is this organisation's only active Organisation Admin`}>
            An active organisation must keep at least one active Organisation Admin, so {name} cannot be removed yet.
            Appoint the replacement first, then remove {name}.
          </Alert>
        )}
        <Alert tone="critical" title={`Removing ${name} as Organisation Admin of ${org.legal_name}`}>
          <ul className="mt-1 list-disc space-y-1 pl-5">
            <li>Their Organisation Admin role (TENANT_OWNER) ends now, and every active session of theirs is ended.</li>
            <li>Their account is not deleted, and the organisation&apos;s records are not changed.</li>
            <li>The removal and your reason are recorded in the organisation&apos;s audit trail.</li>
            <li>You confirm it with your security key.</li>
          </ul>
        </Alert>
        <Field label="Reason" required hint="Recorded in the audit trail. 3 to 500 characters.">
          <Textarea rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} disabled={locked} />
        </Field>
      </form>
    </Modal>
  );
}


/* ------------------------------------------------------------------------------------ appointment requests (D1) */
type AppointmentDecision = "APPROVE" | "REJECT";

/** Follows a link to a section of this record (`#appointments`, as the Action Queue and the registry screens link an
 *  appointment request, T11) once the record has loaded (`ready`): the browser looks for the section on arrival, before
 *  the record has been read, and cannot find it then. Once per page, so it never moves the page after that; a section
 *  this record does not show (for example no appointment requests) leaves the page where it is. Nothing is requested. */
function useSectionFromAddress(ready: boolean) {
  const done = useRef(false);
  useEffect(() => {
    if (!ready || done.current) return;
    done.current = true;
    let id = window.location.hash.slice(1);
    try { id = decodeURIComponent(id); } catch { /* taken as it stands */ }
    if (id) document.getElementById(id)?.scrollIntoView({ block: "start" });
  }, [ready]);
}

/** The time this record judges appointment requests by (lib/platformAdmin.ts appointmentState): when the page opened, and
 *  again just after each pending request's decision window closes, so a request left on screen is never shown as
 *  pending, nor offered a decision, past its window (the server would refuse it as APPOINTMENT_EXPIRED). Nothing is
 *  requested: the record is read again only as before. */
function useAppointmentClock(requests: readonly AdminAppointment[] | undefined): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const next = nextAppointmentExpiry(requests, now);
    if (next === null) return;
    // A timer holds at most 2^31 - 1 ms (about 24.8 days); a window further off is simply checked again then.
    const timer = setTimeout(() => setNow(Date.now()), Math.min(Math.max(next - Date.now(), 0) + 500, 2_147_483_647));
    return () => clearTimeout(timer);
  }, [requests, now]);
  return now;
}

/** The appointment requests on this record still awaiting a decision (lib/platformAdmin.ts pendingAppointments), above
 *  the record: those this Super Admin can decide (Action required of them), and those they requested, which another
 *  Super Admin must decide. Approved, rejected and expired requests are never among them. Each is decided in Appointment
 *  requests below, the existing dialog; nothing here decides anything. The Action Queue and the registry screens list
 *  them too, from the registry rows (SA-04, T11), and link here to decide them. */
function PendingAppointments({ pending }: { pending: { toDecide: AdminAppointment[]; yours: AdminAppointment[] } }) {
  const { toDecide, yours } = pending;
  const n = toDecide.length;
  const line = (r: AdminAppointment) => (
    <li key={r.appointment_id} className="break-words">
      <span className="font-semibold text-fg">{r.display_name}</span> <span className="break-all">({r.email})</span>
      {" "}· requested {fmtDate(r.requested_at, true)} · decide by {fmtDate(r.expires_at, true)}
    </li>
  );
  return (
    <Alert tone={n ? "warning" : "info"} title={n
      ? `${count(n, "Organisation Admin appointment request")} ${n === 1 ? "awaits" : "await"} your decision`
      : `${count(yours.length, "Organisation Admin appointment request")} you made ${yours.length === 1 ? "awaits" : "await"} another Super Admin's decision`}>
      {n > 0 && <>
        <p>Another Super Admin requested {n === 1 ? "it" : "them"} while this organisation had an active Organisation Admin, so a second Super
          Admin decides. Approve or Reject {n === 1 ? "it" : "each"} before its decision window closes; either needs a reason and your security key.
          Until then nobody is appointed.</p>
        <ul aria-label="Appointment requests awaiting your decision" className="mt-1 list-disc space-y-0.5 pl-5">{toDecide.map(line)}</ul>
      </>}
      {yours.length > 0 && <>
        <p className={n ? "mt-2" : ""}>{n
          ? `Also pending: ${count(yours.length, "request")} you made, which another Super Admin must decide.`
          : `You requested ${yours.length === 1 ? "it" : "them"}, so another Super Admin must decide ${yours.length === 1 ? "it" : "them"}. Until then nobody is appointed.`}</p>
        <ul aria-label="Appointment requests you made" className="mt-1 list-disc space-y-0.5 pl-5">{yours.map(line)}</ul>
      </>}
      <p className="mt-2"><a href="#appointments" className="font-semibold text-accent-fg hover:underline">Go to Appointment requests</a></p>
    </Alert>
  );
}

/** An organisation's recent appointment requests (security review D1): an appointment to an organisation that already
 *  has an active Organisation Admin is requested by one Super Admin and approved or rejected by another, before it
 *  expires. The server refuses the requester's own decision (SELF_APPROVAL_FORBIDDEN); the page also offers none. Each
 *  request's state is judged at `now` (appointmentState), so one whose window has closed shows as expired and is offered
 *  no decision, as the server would show it on reading the record again. When the organisation's registration was
 *  rejected (`final`), no decision is offered at all (pre-push audit M4): the server refuses to approve any of its
 *  requests (REJECTED_FINAL) and lists none as pending, and nothing decides one for anyone: it lapses with its window. */
function AppointmentRequests({ requests, now, final, onDecide }:
  { requests: AdminAppointment[]; now: number; final: boolean; onDecide: (a: AdminAppointment, d: AppointmentDecision) => void }) {
  const { me } = useAuth();
  return (
    <div id="appointments" className="mt-4 scroll-mt-24 border-t border-line pt-4">
      <h3 className="type-secondary font-semibold text-fg">Appointment requests</h3>
      <p className="mt-0.5 type-caption text-fg-secondary">{final
        ? "This organisation's registration was rejected, which is final: none of these requests can be approved, and nobody is appointed by one."
        : "Each is decided by a Super Admin other than the one who requested it, and confirmed with a security key."}</p>
      <ul aria-label="Appointment requests" className="mt-2 divide-y divide-line">
        {requests.map((r) => {
          const mine = r.requested_by === me?.actor_id;
          const state = appointmentState(r, now);
          return (
            <li key={r.appointment_id} className="flex flex-wrap items-start gap-3 py-3 first:pt-0 last:pb-0">
              <Hourglass size={16} aria-hidden className="mt-0.5 shrink-0 text-fg-muted" />
              <div className="min-w-0 flex-1">
                <p className="break-words type-secondary font-medium text-fg">{r.display_name}</p>
                <p className="break-all type-code text-fg-muted">{r.email}</p>
                <p className="mt-0.5 type-caption text-fg-muted">
                  Requested {fmtDate(r.requested_at, true)}{state === "PENDING" ? ` · ${final ? "lapses" : "decide by"} ${fmtDate(r.expires_at, true)}`
                    : state === "EXPIRED" ? ` · not decided by ${fmtDate(r.expires_at, true)}, so nobody was appointed` : ""}
                  {r.decision_reason ? ` · ${r.decision_reason}` : ""}
                </p>
              </div>
              {state && <StateBadge code={state} size="sm" />}
              {state === "PENDING" && (final ? (
                <p className="w-full type-caption text-fg-secondary">This organisation&apos;s registration was rejected, so this request can&apos;t be
                  approved and nobody is appointed. It lapses when its decision window closes.</p>
              ) : mine ? (
                <p className="w-full type-caption text-fg-secondary">You requested this: another Super Admin must decide it.</p>
              ) : (
                <div className="flex gap-2">
                  <Button variant="secondary" size="sm" onClick={() => onDecide(r, "REJECT")} aria-label={`Reject the appointment of ${r.display_name}`}>Reject</Button>
                  <Button variant="primary" size="sm" onClick={() => onDecide(r, "APPROVE")} aria-label={`Approve the appointment of ${r.display_name}`}>Approve</Button>
                </div>
              ))}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Approve or reject another Super Admin's appointment request (POST .../admin-appointments/{id}/approve or /reject
 *  {reason}), confirmed with the security key (lib/api.ts). Approving creates the account without a password and emails
 *  the appointee a single-use enrolment link; either decision is recorded in the organisation's audit trail, naming both
 *  Super Admins, and its active Organisation Admins are told. Once approved, the page says where the link was sent and
 *  when it expires, as the approval's answer gives them (`admin_enrolment`); an approval confirmed only by reading the
 *  record again (its answer lost) carries neither, and the page then says only that the link was emailed. A decision whose
 *  answer was lost is taken as made only if the record read again shows it; if the record shows the request decided the
 *  other way or expired, the dialog says so, and if it does not list the request, that the outcome is not known. */
function DecideAppointment({ appointment, decision, ...props }: ChangeProps & { appointment: AdminAppointment; decision: AppointmentDecision }) {
  const { org } = props;
  const approving = decision === "APPROVE";
  const [reason, setReason] = useState("");
  const c = useRegistryChange(props);
  const formId = useId();
  const valid = reason.trim().length >= 3 && reason.trim().length <= 500;
  const who = `${appointment.display_name} (${appointment.email})`;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    const url = `/platform/organisations/${encodeURIComponent(org.tenant_id)}/admin-appointments/${encodeURIComponent(appointment.appointment_id)}/${approving ? "approve" : "reject"}`;
    let enrolment: unknown = null;  // this attempt's answer about the enrolment link; none if no answer arrived
    // Made only when the answer, or the record read again, shows this very decision; a request the record shows decided
    // the other way, expired, or not listed is said as such (lib/platformAdmin.ts appointmentDecision).
    const d = appointmentDecision({ appointmentId: appointment.appointment_id, decision, who, organisation: org.legal_name,
      enrolment: () => enrolment, when: (iso) => fmtDate(iso, true) });
    c.send(async () => {
      const { admin_enrolment, appointment: _decided, ...record } = await api<AppointmentResult>(url, { method: "POST", json: { reason: reason.trim() }, confirmSubject: { id: appointment.appointment_id, name: who } });
      enrolment = admin_enrolment;
      return record;
    }, d.applied, d);
  };
  return (
    <Modal open onClose={c.close} title={approving ? "Approve appointment" : "Reject appointment"} size="md" footer={<>
      <Button variant="secondary" onClick={c.close} disabled={c.busy}>Cancel</Button>
      <Button type="submit" form={formId} variant={approving ? "primary" : "danger"} disabled={!valid} loading={c.busy}>
        {c.phase === "checking" ? "Checking the record…" : c.busy ? "Confirm with your security key…" : approving ? "Approve appointment" : "Reject appointment"}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {c.problem && <ChangeProblemAlert problem={c.problem} />}
        <Alert tone={approving ? "warning" : "info"} title={`${approving ? "Appointing" : "Not appointing"} ${who} to ${org.legal_name}`}>
          {approving
            ? <>They get role TENANT_OWNER: they can read all of {org.legal_name}&apos;s regulatory records and administer it. Approve only once you
                have confirmed, independently of the Super Admin who asked, that this person and address are right.</>
            : <>No account is created. The Super Admin who asked can request it again.</>}
        </Alert>
        <Field label="Reason" required hint="Recorded in the audit trail with both Super Admins. 3 to 500 characters.">
          <Textarea rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} disabled={c.busy} />
        </Field>
      </form>
    </Modal>
  );
}
