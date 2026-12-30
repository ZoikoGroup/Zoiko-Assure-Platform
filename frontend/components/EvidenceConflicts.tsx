"use client";

import { type ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Scale } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { api, errText, useApi } from "@/lib/api";
import {
  LIST_READ_PERMISSIONS, OPEN, RAISE_PERMISSION, RESOLVE_PERMISSION, RESOLVED, STATUS_FILTERS, conflictEventReasonLabel,
  conflictEventTitle, filterConflicts, isIdempotencyConflict, isMigrationBaseline, lifecycleEvents, newRequestKey, openBody,
  openMemberIds, outcomeUnknown, raiseProblems, raiseRefusalText, resolutionCheck, resolveBody, resolveProblem,
  resolveRefusalText, statusCounts, type ConflictEvent, type ConflictEvidence, type EvidenceConflict, type StatusFilter,
} from "@/lib/evidenceConflicts";
import { fmtDate } from "@/lib/format";
import { actorLabel, singleFlight } from "@/lib/issues";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { tabCountsChanged } from "@/lib/tabCounts";
import SCREEN_ACCESS from "@/lib/screen-access.json";
import { A, Badge, Drawer, EmptyState, ErrorBox, FieldError, KV, LoadingSkeleton, Modal, Notice, SearchInput, Table, useAction, useToast } from "./ui";
import { ManualProvenance } from "./EvidenceProvenance";

/* Evidence conflicts (ZA-EVD-001 §13): separate governed records linking evidence that materially disagrees. Member
   artifacts are never mutated, so their own condition is unchanged; control evaluations treat members of an OPEN
   conflict as CONFLICTING until it is resolved. The lifecycle is OPEN -> RESOLVED only (lib/evidenceConflicts.ts):
     raise    POST /evidence-conflicts                 submit_evidence (Control Owner, Service account), Idempotency-Key
     resolve  POST /evidence-conflicts/{id}/resolve    assurance_review, a named person (CCO, Risk Approver); reason only
     review   GET /evidence-conflicts and GET /evidence-conflicts/{id}/events (read or audit_read)
   There is no withdrawal, reopening or editing, and resolving re-evaluates nothing. Everything shown is as the server
   returns it; every request is decided by the server and its refusal is shown. */

export type { EvidenceConflict } from "@/lib/evidenceConflicts";

/** A GET /evidence-conflicts read (useApi). */
export type ConflictsRead = { data: EvidenceConflict[] | null; error: unknown; loading?: boolean; reload: () => Promise<void> | void };
/** A GET /evidence read (useApi), for the members' details. */
export type EvidenceRead = { data: ConflictEvidence[] | null; error: unknown };

type EntityName = (id?: string | null) => string;

/* The permissions GET /org/tenant is served to (lib/screen-access.json `shell.entity_scope`, generated from the backend
   guard). An External Auditor (audit_read) is refused it, and every refusal is recorded, so it is not requested for them:
   their screens show legal-entity IDs. */
const ENTITY_PERMS: readonly string[] = SCREEN_ACCESS.shell.entity_scope.perms;

/** Legal-entity names from the organisation record, read only while `active` and only for people it is served to; falls
 *  back to the entity ID. */
function useEntityNames(active: boolean): EntityName {
  const { me } = useAuth();
  const readable = ENTITY_PERMS.some((p) => me?.permissions?.includes(p));
  const { data } = useApi<{ entities: { entity_id: string; legal_name: string }[] }>(active && readable ? "/org/tenant" : null);
  const names = useMemo(() => new Map((data?.entities ?? []).map((e) => [e.entity_id, e.legal_name])), [data]);
  return useCallback((id?: string | null) => (id ? names.get(id) ?? id : "—"), [names]);
}

const short = (text: string, n = 60) => (text.length > n ? `${text.slice(0, n - 1)}…` : text);
const idLabel = (id: string) => `${id.slice(0, 8)}…`;

/** OPEN shares the review styling of the CONFLICTING condition; RESOLVED is neutral history, not an all-clear. */
export function ConflictStatus({ status }: { status: string }) {
  return <Badge code={status} tone={status === OPEN ? "review" : status === RESOLVED ? "neutral" : undefined} />;
}

/** Conflicts in the order given (the server's). `actions` adds a column of per-row actions; `freshId` marks a conflict
 *  just raised. */
export function ConflictTable({ conflicts, titles = {}, currentId, emptyText, freshId, actions }: {
  conflicts: EvidenceConflict[]; titles?: Record<string, string>; currentId?: string; emptyText: string; freshId?: string | null;
  actions?: (c: EvidenceConflict) => ReactNode;
}) {
  if (!conflicts.length) return <EmptyState compact icon={Scale} title={emptyText} />;
  const head = ["Status", "Recorded", "Description", currentId ? "Other evidence in conflict" : "Evidence in conflict", "Disposition"];
  return (
    <Table head={actions ? [...head, "Actions"] : head}>
      {conflicts.map((c) => {
        const members = c.member_evidence_ids.filter((m) => m !== currentId);
        return (
          <tr key={c.conflict_id} className={c.conflict_id === freshId ? "bg-emerald-50/70" : undefined}>
            <td className="td"><ConflictStatus status={c.status} /></td>
            <td className="td whitespace-nowrap text-xs">{fmtDate(c.created_at, true)}</td>
            <td className="td min-w-[12rem] max-w-[26rem] whitespace-pre-wrap break-words text-sm">{c.description}</td>
            <td className="td text-xs">
              {members.length ? members.map((m) => <div key={m}><A href={`/evidence/${m}`}>{titles[m] ?? idLabel(m)}</A></div>)
                : <span className="text-slate-500">No other evidence recorded</span>}
            </td>
            <td className="td min-w-[8rem] max-w-[20rem] whitespace-pre-wrap break-words text-xs">{c.disposition ?? <span className="text-slate-500">{c.status === OPEN ? "Not resolved" : "—"}</span>}</td>
            {actions && <td className="td whitespace-nowrap">{actions(c)}</td>}
          </tr>
        );
      })}
    </Table>
  );
}

/* ================================================================== workflow: review, resolve, raise */

type Outcome = { tone: "good" | "warn"; text: ReactNode } | null;

/** The review drawer and the raise and resolve dialogs for one list of conflicts, with what this person may do.
 *  `evidence`: the evidence list when the page already reads it; otherwise it is read only while a drawer or the raise
 *  form is open, and only for people it is served to. `currentId`: the evidence record whose page this is. */
export function useConflictWorkflow({ conflicts, evidence, currentId, onRaised }: {
  conflicts: ConflictsRead; evidence?: EvidenceRead; currentId?: string; onRaised?: (c: EvidenceConflict) => void;
}) {
  const { me } = useAuth();
  const { can, why, canAny } = useCan();
  const toast = useToast();
  const [reviewId, setReviewId] = useState<string | null>(null);
  const [resolveId, setResolveId] = useState<string | null>(null);
  const [raise, setRaise] = useState<{ preselect: string[]; n: number } | null>(null);
  const [version, setVersion] = useState(0);
  const [outcome, setOutcome] = useState<Outcome>(null);

  // The resolve route also requires a named person (authorize(..., human=True)); no organisation role grants
  // assurance_review to a service account, so this only matters for an unusual principal.
  const human = me?.actor_type === "HUMAN";
  const canRaise = can(RAISE_PERMISSION);
  const raiseWhy = why(RAISE_PERMISSION);
  const canResolve = can(RESOLVE_PERMISSION) && human;
  const resolveWhy = !can(RESOLVE_PERMISSION) ? why(RESOLVE_PERMISSION)
    : !human ? `Resolving a conflict needs a named person; this ${me?.actor_type ?? "account"} account cannot resolve it.` : undefined;
  const listReadable = canAny(LIST_READ_PERMISSIONS);
  const active = !!(reviewId || raise);
  const own = useApi<ConflictEvidence[]>(!evidence && active && listReadable ? "/evidence" : null);
  const ev: EvidenceRead = evidence ?? { data: own.data, error: own.error };
  const entityName = useEntityNames(active);
  const find = (id: string | null) => (id ? conflicts.data?.find((c) => c.conflict_id === id) ?? null : null);
  const titleOf = (id: string) => ev.data?.find((e) => e.evidence_id === id)?.title ?? idLabel(id);

  /** Reads the list again (and, through `version`, any open history), and the page's tab counts with it (T2). */
  const reread = async () => { tabCountsChanged(); await conflicts.reload(); setVersion((v) => v + 1); };

  // A resolution removes the Resolve button that had focus once the list is read again; focus then moves to the outcome
  // rather than being left on the page body (an open drawer moves it to its own Actions heading first).
  const outcomeRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const active = document.activeElement;
    if (outcome && (!active || active === document.body || !active.isConnected)) outcomeRef.current?.focus();
  }, [version, outcome]);

  const openReview = (id: string) => { setOutcome(null); setReviewId(id); };
  const openResolve = (id: string) => { setOutcome(null); setResolveId(id); };
  const openRaise = (preselect: string[] = []) => { setOutcome(null); setRaise({ preselect, n: Date.now() }); };

  const rowActions = (c: EvidenceConflict) => (
    <div className="flex flex-wrap gap-1">
      <button type="button" className="btn-ghost" aria-haspopup="dialog" aria-label={`Review conflict “${short(c.description, 50)}”`} onClick={() => openReview(c.conflict_id)}>Review</button>
      {c.status === OPEN && canResolve && (
        <button type="button" className="btn-ghost" aria-haspopup="dialog" aria-label={`Resolve conflict “${short(c.description, 50)}”`} onClick={() => openResolve(c.conflict_id)}>Resolve</button>
      )}
    </div>
  );

  const outcomeNotice = outcome && <div ref={outcomeRef} tabIndex={-1} className="mb-3 focus:outline-none"><Notice tone={outcome.tone}>{outcome.text}</Notice></div>;

  const elements = (
    <>
      {reviewId && (
        <ConflictDrawer conflict={find(reviewId)} listError={conflicts.error} version={version} evidence={ev} listReadable={listReadable}
          entityName={entityName} currentId={currentId} canResolve={canResolve} resolveWhy={resolveWhy}
          onResolve={() => setResolveId(reviewId)} onClose={() => setReviewId(null)} />
      )}
      {resolveId && (
        <ResolveConflictDialog key={resolveId} conflict={find(resolveId)} listError={conflicts.error} titleOf={titleOf}
          onClose={() => setResolveId(null)} onReread={reread}
          onDone={() => {
            setResolveId(null);
            toast("Conflict resolved.", "good");
            setOutcome({ tone: "good", text: <>Conflict resolved: your reason is recorded as its disposition. {NO_REEVALUATION}</> });
            void reread();
          }} />
      )}
      {raise && (
        <RaiseConflictDialog key={raise.n} preselect={raise.preselect} evidence={ev} listReadable={listReadable} entityName={entityName}
          inOpenConflict={openMemberIds(conflicts.data ?? [])} onClose={() => setRaise(null)} onReread={reread}
          onDone={(c) => {
            setRaise(null);
            toast("Conflict raised.", "good");
            setOutcome({ tone: "good", text: <>Conflict raised with {c.member_evidence_ids.length} evidence record{c.member_evidence_ids.length === 1 ? "" : "s"}. It stays OPEN until a Chief Compliance Officer or Risk Approver resolves it, and it cannot be withdrawn. Controls that rely on these records may require review at their next evaluation.</> });
            onRaised?.(c);
            void reread();
          }} />
      )}
    </>
  );

  return { canRaise, raiseWhy, canResolve, resolveWhy, openReview, openResolve, openRaise, rowActions, outcome: outcomeNotice, elements };
}

const NO_REEVALUATION = "No control was re-evaluated: controls that relied on its evidence keep their recorded state until a new evaluation is recorded, earlier evaluations and snapshots keep the state they recorded, and a CONTROL_REVIEW issue raised for them is closed through its own verification in Findings & Actions.";

/* ================================================================== register (list, filters, actions) */

const STATUS_LABEL: Record<StatusFilter, string> = { ALL: "All statuses", OPEN: "Open", RESOLVED: "Resolved" };

/** The organisation's conflicts with status counts and filter, Review and Resolve per row, and Raise conflict.
 *  `evidenceFilter` keeps only conflicts that name that evidence record. */
export function ConflictRegister({ conflicts, evidence, initialStatus = "ALL", evidenceFilter, onClearEvidenceFilter }: {
  conflicts: ConflictsRead; evidence: EvidenceRead; initialStatus?: StatusFilter;
  evidenceFilter?: string | null; onClearEvidenceFilter?: () => void;
}) {
  const [status, setStatus] = useState<StatusFilter>(initialStatus);
  const [fresh, setFresh] = useState<string | null>(null);
  const flow = useConflictWorkflow({
    conflicts, evidence,
    onRaised: (c) => {
      setStatus("ALL");
      setFresh(c.conflict_id);
      if (evidenceFilter && !c.member_evidence_ids.includes(evidenceFilter)) onClearEvidenceFilter?.();
    },
  });
  const all = conflicts.data ?? [];
  const scoped = filterConflicts(all, "ALL", evidenceFilter);
  const counts = statusCounts(scoped);
  const other = counts.ALL - counts.OPEN - counts.RESOLVED;
  const rows = filterConflicts(scoped, status);
  const titles: Record<string, string> = Object.fromEntries((evidence.data ?? []).map((e) => [e.evidence_id, e.title]));
  const showAll = () => { setStatus("ALL"); onClearEvidenceFilter?.(); };
  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <p className="mr-auto text-[13px] text-slate-700">
          {conflicts.data
            ? <><span className="font-semibold text-slate-900">{counts.OPEN}</span> open · <span className="font-semibold text-slate-900">{counts.RESOLVED}</span> resolved{other > 0 ? ` · ${other} other` : ""}</>
            : <span className="text-slate-500">Counting conflicts…</span>}
        </p>
        <select aria-label="Filter conflicts by status" className="input w-44 py-1 text-xs" value={status} onChange={(e) => setStatus(e.target.value as StatusFilter)}>
          {STATUS_FILTERS.map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}{conflicts.data ? ` (${counts[s]})` : ""}</option>)}
        </select>
        <button type="button" className="btn-primary" aria-haspopup="dialog" disabled={!flow.canRaise} title={flow.raiseWhy}
          onClick={() => flow.openRaise(evidenceFilter ? [evidenceFilter] : [])}>
          <Scale size={14} aria-hidden />Raise conflict
        </button>
      </div>
      {evidenceFilter && (
        <div className="mb-3 flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md bg-slate-50 px-3 py-2 text-[13px] text-slate-700">
          <span>Showing conflicts that include <A href={`/evidence/${evidenceFilter}`}>{titles[evidenceFilter] ?? idLabel(evidenceFilter)}</A>.</span>
          {onClearEvidenceFilter && <button type="button" className="btn-ghost py-0.5 text-xs" onClick={onClearEvidenceFilter}>Show all conflicts</button>}
        </div>
      )}
      {flow.outcome}
      <ErrorBox error={conflicts.error} />
      {conflicts.data ? (
        rows.length ? <ConflictTable conflicts={rows} titles={titles} freshId={fresh} emptyText="" actions={flow.rowActions} />
          : all.length === 0 ? (
            <EmptyState compact icon={Scale} title="No evidence conflicts have been recorded"
              description="A Control Owner raises a conflict when evidence from different sources materially disagrees." />
          ) : (
            <EmptyState compact icon={Scale} title="No conflicts match this filter"
              action={<button type="button" className="btn-ghost" onClick={showAll}>Show all conflicts</button>} />
          )
      ) : !conflicts.error && <LoadingSkeleton rows={3} />}
      {flow.elements}
    </div>
  );
}

/* ================================================================== review drawer */

function ConflictDrawer({ conflict, listError, version, evidence, listReadable, entityName, currentId, canResolve, resolveWhy, onResolve, onClose }: {
  conflict: EvidenceConflict | null; listError: unknown; version: number; evidence: EvidenceRead; listReadable: boolean;
  entityName: EntityName; currentId?: string; canResolve: boolean; resolveWhy?: string; onResolve: () => void; onClose: () => void;
}) {
  const name = useActorNames();
  const headId = useId();
  const historyHead = useRef<HTMLHeadingElement>(null);
  const actionsHead = useRef<HTMLHeadingElement>(null);
  // When the conflict stops being OPEN (resolved here, or seen resolved on a re-read), the Resolve button that may have
  // had focus is gone: focus the Actions heading, which now says the conflict is final.
  const status = conflict?.status;
  const prevStatus = useRef(status);
  useEffect(() => {
    const was = prevStatus.current;
    prevStatus.current = status;
    const active = document.activeElement;
    if (was === OPEN && status && status !== OPEN && (!active || active === document.body || !active.isConnected)) actionsHead.current?.focus();
  }, [status]);
  const events = useApi<ConflictEvent[]>(conflict ? `/evidence-conflicts/${conflict.conflict_id}/events` : null, [version]);
  const { opened, resolved } = lifecycleEvents(events.data ?? []);
  const who = (e: ConflictEvent | null, none: string) => e
    ? <span>{actorLabel(e.actor_id, name)} · {fmtDate(e.created_at, true)} · record #{e.record_seq}</span>
    : <span className="text-slate-500">{events.error ? "History could not be read" : !events.data ? "Loading…" : none}</span>;
  const goToHistory = () => { historyHead.current?.scrollIntoView({ block: "start" }); historyHead.current?.focus(); };
  return (
    <Drawer open onClose={onClose} title="Evidence conflict">
      {!conflict ? (
        listError ? <ErrorBox error={listError} /> : <Notice tone="warn">This conflict is no longer in the organisation&apos;s conflict list.</Notice>
      ) : (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <ConflictStatus status={conflict.status} />
            <span className="text-xs text-slate-600">Recorded {fmtDate(conflict.created_at, true)}</span>
            <button type="button" className="ml-auto text-xs font-medium text-navy-700 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400" onClick={goToHistory}>Go to history</button>
          </div>
          <KV cols={2} items={[
            ["Opened", who(opened, "No opening event recorded")],
            ["Resolved", conflict.status === OPEN && !resolved ? <span key="r" className="text-slate-500">Not resolved</span> : who(resolved, "No resolution event recorded")],
            ["Evidence records", conflict.member_evidence_ids.length],
            ["Conflict ID", <span key="i" className="mono break-all text-xs">{conflict.conflict_id}</span>],
          ]} />

          <section aria-labelledby={`${headId}-actions`}>
            <h3 ref={actionsHead} tabIndex={-1} id={`${headId}-actions`} className="mb-2 text-[13px] font-semibold text-slate-900 focus:outline-none">Actions</h3>
            {conflict.status === OPEN ? (
              <>
                {canResolve
                  ? <button type="button" className="btn-primary" aria-haspopup="dialog" onClick={onResolve}>Resolve conflict</button>
                  : <p className="text-xs text-slate-600">Resolve: {resolveWhy}</p>}
                <p className="mt-2 text-xs text-slate-500">An open conflict cannot be withdrawn or edited; it ends only when it is resolved with a reason.</p>
              </>
            ) : <p className="text-xs text-slate-600">None. A resolved conflict is final: it cannot be withdrawn or reopened.</p>}
          </section>

          <section aria-labelledby={`${headId}-description`}>
            <h3 id={`${headId}-description`} className="mb-1 text-[13px] font-semibold text-slate-900">What disagrees</h3>
            <p className="whitespace-pre-wrap break-words text-[13px] text-slate-800">{conflict.description}</p>
          </section>

          {conflict.disposition !== null && (
            <section aria-labelledby={`${headId}-disposition`}>
              <h3 id={`${headId}-disposition`} className="mb-1 text-[13px] font-semibold text-slate-900">Disposition</h3>
              <p className="whitespace-pre-wrap break-words text-[13px] text-slate-800">{conflict.disposition}</p>
            </section>
          )}

          <Notice tone={conflict.status === OPEN ? "warn" : "info"}>
            {conflict.status === OPEN
              ? <>While this conflict is open, control evaluations treat its evidence records as <Badge code="CONFLICTING" />, so a control that relies on them requires review (SOURCE_CONFLICT). The records themselves are never changed, and a conflict on its own does not mean a control failed.</>
              : <>Resolving changed no evidence record. {NO_REEVALUATION} <A href="/governance">Findings &amp; Actions</A></>}
          </Notice>

          <section aria-labelledby={`${headId}-members`}>
            <h3 id={`${headId}-members`} className="mb-2 text-[13px] font-semibold text-slate-900">Evidence in conflict <span className="font-normal text-slate-500">({conflict.member_evidence_ids.length})</span></h3>
            <ConflictMembers ids={conflict.member_evidence_ids} evidence={evidence} listReadable={listReadable} entityName={entityName} currentId={currentId} />
          </section>

          <section aria-labelledby={`${headId}-history`}>
            <h3 ref={historyHead} tabIndex={-1} id={`${headId}-history`} className="mb-2 scroll-mt-2 text-[13px] font-semibold text-slate-900 focus:outline-none">
              History <span className="font-normal text-slate-500">(oldest first)</span>
            </h3>
            <ConflictHistory events={events} name={name} />
          </section>
        </div>
      )}
    </Drawer>
  );
}

/** Each member's record as GET /evidence lists it: title and link, condition, legal entity, provenance and coverage.
 *  The ID stays visible for audit matching; a member the list does not hold is shown by its ID. */
function ConflictMembers({ ids, evidence, listReadable, entityName, currentId }: {
  ids: string[]; evidence: EvidenceRead; listReadable: boolean; entityName: EntityName; currentId?: string;
}) {
  const byId = new Map((evidence.data ?? []).map((e) => [e.evidence_id, e]));
  return (
    <>
      {!listReadable && <p className="mb-2 text-xs text-slate-500">Your roles can&apos;t read the organisation&apos;s evidence list, so members are shown by ID. Each link opens the record if you can read it.</p>}
      {listReadable && !!evidence.error && <><p className="mb-1 text-[12px] font-medium text-slate-700">The members&apos; details could not be read:</p><ErrorBox error={evidence.error} /></>}
      <ul className="space-y-2">
        {ids.map((id) => {
          const e = byId.get(id);
          return (
            <li key={id} className="rounded-md border border-slate-200 px-3 py-2.5">
              <div className="flex flex-wrap items-center gap-1.5 text-[13px]">
                <A href={`/evidence/${id}`}>{e?.title ?? `Evidence ${idLabel(id)}`}</A>
                {id === currentId && <span className="text-[11px] text-slate-500">(this record)</span>}
                {e && <Badge code={e.condition} />}
                {e?.legal_hold && <Badge tone="exception" label="LEGAL HOLD" />}
              </div>
              {e ? (
                <dl className="mt-1.5 grid gap-x-4 gap-y-0.5 text-xs sm:grid-cols-[auto_1fr]">
                  <dt className="text-slate-500">Legal entity</dt><dd className="break-words text-slate-800">{entityName(e.entity_id)}</dd>
                  <dt className="mt-1 text-slate-500 sm:mt-0">Provenance</dt>
                  <dd className="flex flex-wrap items-center gap-1.5 text-slate-800"><span className="mono text-[11px]">{e.origin_class} · {e.provenance_class}</span><ManualProvenance origin={e.origin_class} /></dd>
                  <dt className="mt-1 text-slate-500 sm:mt-0">Coverage</dt><dd className="text-slate-800">{fmtDate(e.coverage_from)} – {fmtDate(e.coverage_to)}</dd>
                </dl>
              ) : evidence.data ? (
                <p className="mt-1 text-xs text-slate-500">This record is not in the evidence list available to you.</p>
              ) : listReadable && !evidence.error ? <LoadingSkeleton rows={1} className="px-0 pb-0 pt-2" /> : null}
              <p className="mono mt-1 break-all text-[10px] text-slate-400">{id}</p>
            </li>
          );
        })}
      </ul>
    </>
  );
}

/** GET /evidence-conflicts/{id}/events as recorded. A failed read is shown as an error, never as an empty history. */
function ConflictHistory({ events, name }: { events: { data: ConflictEvent[] | null; error: unknown; loading: boolean }; name: (id?: string | null) => string }) {
  if (events.error) return <><p className="mb-1 text-[12px] font-medium text-slate-700">The history could not be read:</p><ErrorBox error={events.error} /></>;
  if (!events.data) return <LoadingSkeleton rows={3} />;
  if (!events.data.length) return <EmptyState compact title="No events recorded" description="The server holds no recorded events for this conflict." />;
  const first = events.data[0].event_type;
  return (
    <>
      {first !== "OPENED" && !isMigrationBaseline(events.data[0]) && (
        <p className="mb-2 text-xs text-slate-500">No opening event is recorded for this conflict; its history starts at the first recorded change.</p>
      )}
      <ol className="divide-y divide-slate-100 rounded-md border border-slate-200">
        {events.data.map((e) => (
          <li key={e.event_id} className="px-3 py-2.5">
            <div className="flex flex-wrap items-center gap-1.5 text-[13px] text-slate-900">
              <span className="font-medium">{conflictEventTitle(e)}</span><ConflictStatus status={e.status} />
            </div>
            <p className="mt-0.5 text-[11px] text-slate-500">{actorLabel(e.actor_id, (id) => name(id))} · {fmtDate(e.created_at, true)} · record #{e.record_seq}</p>
            {e.reason && <p className="mt-1 whitespace-pre-wrap break-words text-xs text-slate-700"><span className="font-medium">{conflictEventReasonLabel(e)}:</span> {e.reason}</p>}
            {isMigrationBaseline(e) && e.provenance?.note && <p className="mt-1 text-[11px] text-amber-800">{e.provenance.note}</p>}
          </li>
        ))}
      </ol>
    </>
  );
}

/* ================================================================== dialogs */

function Footer({ busy, onClose, confirm, busyLabel, disabled, closeLabel = "Cancel", submit = false, onSubmit }: {
  busy: boolean; onClose: () => void; confirm: string; busyLabel: string; disabled?: boolean; closeLabel?: string; submit?: boolean; onSubmit?: () => void;
}) {
  return (
    <div className="mt-4 flex justify-end gap-2">
      <button type="button" className="btn-ghost" disabled={busy} onClick={onClose}>{closeLabel}</button>
      <button type={submit ? "submit" : "button"} className="btn-primary" disabled={busy || disabled} aria-busy={busy} onClick={onSubmit}>{busy ? busyLabel : confirm}</button>
    </div>
  );
}

/** POST /evidence-conflicts/{id}/resolve with a reason and nothing else. There is no Idempotency-Key on this route: a
 *  retry after a lost answer is answered 409 once it was recorded, so after a 409, a 404 or an uncertain outcome the list
 *  is read again and the dialog says what it now shows. Typed values are kept on every failure. */
function ResolveConflictDialog({ conflict, listError, titleOf, onClose, onDone, onReread }: {
  conflict: EvidenceConflict | null; listError: unknown; titleOf: (id: string) => string;
  onClose: () => void; onDone: (c: EvidenceConflict) => void; onReread: () => Promise<void>;
}) {
  const [initial] = useState(conflict);
  const shown = conflict ?? initial;
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [checked, setChecked] = useState(false);
  const once = useRef(singleFlight()).current;
  const sending = useRef(false);  // Escape, the close button and the backdrop do nothing while the request runs
  const field = useRef<HTMLTextAreaElement>(null);
  const a = useAction();
  const id = useId();
  const problem = resolveProblem(reason);
  const final = !!conflict && conflict.status !== OPEN;
  const check = checked ? resolutionCheck(conflict, reason) : null;
  const close = () => { if (!sending.current) onClose(); };
  const send = () => {
    setTried(true);
    if (problem) { field.current?.focus(); return; }
    if (!shown || final) return;
    void once(() => a.run(async () => {
      sending.current = true;
      setUnknown(false);
      setChecked(false);
      try {
        const c = await api<EvidenceConflict>(`/evidence-conflicts/${shown.conflict_id}/resolve`, { method: "POST", json: resolveBody(reason) });
        onDone(c);
      } catch (e) {
        const uncertain = outcomeUnknown(e);
        if (uncertain) setUnknown(true);
        if (uncertain || resolveRefusalText(e)) { await onReread(); setChecked(true); }
        throw e;
      } finally {
        sending.current = false;
      }
    }));
  };
  if (!shown) {
    return (
      <Modal open onClose={close} title="Resolve evidence conflict" size="sm">
        {listError ? <ErrorBox error={listError} /> : <Notice tone="warn">This conflict is no longer in the organisation&apos;s conflict list.</Notice>}
        <Footer busy={false} onClose={close} confirm="Resolve conflict" busyLabel="Resolving…" disabled closeLabel="Close" />
      </Modal>
    );
  }
  const recorded = check === "resolved-as-entered";
  const reasonError = tried && problem ? problem : undefined;
  // The reason comes right after the conflict it resolves, so the field the dialog focuses is in view on a phone; the
  // rules below it are its description, so they are announced with it.
  return (
    <Modal open onClose={close} title="Resolve evidence conflict">
      <form noValidate onSubmit={(e) => { e.preventDefault(); send(); }}>
        <div className="space-y-2 text-[13px] text-slate-700">
          <p className="flex flex-wrap items-center gap-x-2 gap-y-1"><ConflictStatus status={shown.status} /><span>Recorded {fmtDate(shown.created_at, true)} · {shown.member_evidence_ids.length} evidence record{shown.member_evidence_ids.length === 1 ? "" : "s"}</span></p>
          <p className="whitespace-pre-wrap break-words rounded-md bg-slate-50 px-3 py-2 text-slate-800">{shown.description}</p>
          <p className="text-xs text-slate-600">Evidence: {shown.member_evidence_ids.map(titleOf).join("; ")}</p>
        </div>
        {final && !checked && (
          <div className="mt-3"><Notice tone="warn">This conflict is now {conflict!.status}, so it can no longer be resolved.{conflict!.disposition ? <> Its disposition: “{conflict!.disposition}”.</> : null}</Notice></div>
        )}
        <div className="mt-3">
          <label className="label" htmlFor={`${id}-reason`}>Reason (required)</label>
          <textarea ref={field} id={`${id}-reason`} className="input" rows={3} required value={reason} onChange={(e) => setReason(e.target.value)}
            aria-invalid={!!reasonError || undefined} aria-describedby={[reasonError ? `${id}-reason-error` : "", `${id}-rules`].filter(Boolean).join(" ")} />
          <FieldError id={`${id}-reason`} message={reasonError} />
        </div>
        <div id={`${id}-rules`} className="mt-3 space-y-2">
          <Notice>
            Resolving moves the conflict to RESOLVED with your reason recorded as its disposition. It is final: a resolved conflict cannot be reopened. It changes no evidence record and cannot choose an authoritative source or a successor, so write your conclusion in the reason. To correct a record, a Control Owner supersedes or invalidates it on its evidence page.
          </Notice>
          <p className="text-xs text-slate-600">Resolving does not re-evaluate any control. Controls that relied on these records keep their recorded state until a new evaluation is recorded; earlier evaluations and snapshots keep the state they recorded.</p>
        </div>
        <ResolveOutcome error={a.error} unknown={unknown} check={check} conflict={conflict} listError={listError} />
        <Footer busy={a.busy} onClose={close} confirm="Resolve conflict" busyLabel="Resolving…" submit
          disabled={final || recorded} closeLabel={final || recorded ? "Close" : "Cancel"} />
      </form>
    </Modal>
  );
}

/** What a failed resolution means, given the list as read again afterwards. */
function ResolveOutcome({ error, unknown, check, conflict, listError }: {
  error: unknown; unknown: boolean; check: ReturnType<typeof resolutionCheck> | null; conflict: EvidenceConflict | null; listError: unknown;
}) {
  if (!error) return null;
  const now = conflict?.disposition ? <> Its disposition now reads: “{conflict.disposition}”.</> : null;
  let body: ReactNode;
  if (unknown) {
    const lost = <>The server&apos;s answer did not arrive ({errText(error)}).</>;
    body = check === null ? <Notice tone="warn">{lost} Reading the conflict list again…</Notice>
      : listError ? <Notice tone="warn">{lost} The conflict list could not be read again to check, so the conflict may have been resolved. Check the list before trying again.</Notice>
      : check === "resolved-as-entered" ? <Notice tone="good">{lost} The conflict list was read again: the conflict is RESOLVED with the reason you entered as its disposition, so your resolution was recorded.</Notice>
      : check === "resolved-otherwise" ? <Notice tone="warn">{lost} The conflict list was read again: the conflict is already RESOLVED with another disposition, so yours was not recorded.{now}</Notice>
      : check === "still-open" ? <Notice tone="warn">{lost} The conflict list was read again and the conflict is still OPEN, so nothing was recorded. You can try again.</Notice>
      : <Notice tone="warn">{lost} This conflict is no longer in the organisation&apos;s conflict list.</Notice>;
  } else {
    const text = resolveRefusalText(error);
    body = (
      <>
        <ErrorBox error={text ?? error} />
        {text && check === "resolved-as-entered" && <p className="-mt-2 text-[12px] text-slate-600">The disposition it now shows is the reason you entered, so this was most likely your earlier attempt.</p>}
        {text && check === "resolved-otherwise" && <p className="-mt-2 text-[12px] text-slate-600">{now}</p>}
      </>
    );
  }
  return <div className="mt-3">{body}</div>;
}

/** POST /evidence-conflicts with the chosen evidence and a description, under one Idempotency-Key per form: a retry or
 *  double click from this form is answered with the conflict it already raised. After an uncertain outcome the list is
 *  read again and the form is kept (trying again unchanged is safe); after an idempotency refusal the list is read again
 *  and a new form is needed for a different conflict. Typed values are kept on every failure. */
function RaiseConflictDialog({ preselect, evidence, listReadable, entityName, inOpenConflict, onClose, onDone, onReread }: {
  preselect: string[]; evidence: EvidenceRead; listReadable: boolean; entityName: EntityName; inOpenConflict: Set<string>;
  onClose: () => void; onDone: (c: EvidenceConflict) => void; onReread: () => Promise<void>;
}) {
  const [selected, setSelected] = useState<string[]>(() => [...new Set(preselect)]);
  const [description, setDescription] = useState("");
  const [q, setQ] = useState("");
  const [tried, setTried] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const key = useRef(newRequestKey());
  const once = useRef(singleFlight()).current;
  const sending = useRef(false);  // Escape, the close button and the backdrop do nothing while the request runs
  const members = useRef<HTMLFieldSetElement>(null);
  const descRef = useRef<HTMLTextAreaElement>(null);
  const a = useAction();
  const id = useId();
  const rows = evidence.data ?? [];
  const byId = new Map(rows.map((r) => [r.evidence_id, r]));
  const needle = q.trim().toLowerCase();
  const shown = needle ? rows.filter((r) => `${r.title} ${entityName(r.entity_id)} ${r.evidence_id}`.toLowerCase().includes(needle)) : rows;
  const problems = raiseProblems(selected, description);
  const membersError = tried ? problems.members : undefined;
  const descriptionError = tried ? problems.description : undefined;
  const toggle = (eid: string, on: boolean) => setSelected((s) => (on ? (s.includes(eid) ? s : [...s, eid]) : s.filter((x) => x !== eid)));
  const close = () => { if (!sending.current) onClose(); };
  const send = () => {
    setTried(true);
    if (problems.members) {
      const box = members.current;
      (box?.querySelector<HTMLElement>("input[type=checkbox]:not(:disabled)") ?? box?.querySelector<HTMLElement>("input[type=search]:not(:disabled)"))?.focus();
      return;
    }
    if (problems.description) { descRef.current?.focus(); return; }
    void once(() => a.run(async () => {
      sending.current = true;
      setUnknown(false);
      try {
        const c = await api<EvidenceConflict>("/evidence-conflicts", { method: "POST", headers: { "Idempotency-Key": key.current }, json: openBody(selected, description) });
        onDone(c);
      } catch (e) {
        const uncertain = outcomeUnknown(e);
        if (uncertain) setUnknown(true);
        if (uncertain || isIdempotencyConflict(e)) await onReread();
        throw e;
      } finally {
        sending.current = false;
      }
    }));
  };
  return (
    <Modal open onClose={close} title="Raise evidence conflict">
      <form noValidate onSubmit={(e) => { e.preventDefault(); send(); }}>
        <Notice tone="warn">An opened conflict cannot be withdrawn. Evidence involved in the conflict may cause affected controls to require review at their next evaluation.</Notice>
        <p className="mt-2 text-[12px] leading-5 text-slate-600">
          Record evidence from different sources that materially disagrees. The evidence records are not changed. Only a Chief Compliance Officer or Risk Approver can resolve the conflict, with a reason.
        </p>
        <fieldset ref={members} className="mt-3" aria-describedby={membersError ? `${id}-members-error` : `${id}-members-hint`}>
          <legend className="label">Evidence in conflict (required){selected.length ? ` · ${selected.length} selected` : ""}</legend>
          <SearchInput aria-label="Search evidence by title, legal entity or ID" inputClassName="py-1 text-xs" placeholder="Search title, legal entity or ID"
            value={q} onChange={(e) => setQ(e.target.value)} disabled={a.busy || !listReadable} />
          <div className="scroll-thin mt-2 max-h-56 overflow-y-auto rounded border border-slate-200 p-2">
            {!listReadable ? <p className="text-xs text-slate-500">Your roles can&apos;t read the organisation&apos;s evidence list, so no evidence can be chosen here.</p>
              : evidence.error ? <ErrorBox error={evidence.error} />
              : !evidence.data ? <p className="text-xs text-slate-500">Loading evidence…</p>
              : rows.length === 0 ? <p className="text-xs text-slate-500">No evidence has been recorded yet.</p>
              : shown.length === 0 ? <p className="text-xs text-slate-500">No evidence matches “{q.trim()}”.</p>
              : shown.map((r) => (
                <label key={r.evidence_id} className="flex cursor-pointer items-start gap-2 rounded px-1 py-1.5 text-[13px] hover:bg-slate-50">
                  <input type="checkbox" className="mt-0.5 shrink-0" disabled={a.busy} checked={selected.includes(r.evidence_id)}
                    onChange={(x) => toggle(r.evidence_id, x.target.checked)} />
                  <span className="min-w-0 flex-1">
                    <span className="block break-words font-medium text-slate-900">{r.title}</span>
                    <span className="block text-[11px] text-slate-500">
                      {entityName(r.entity_id)} · covers {fmtDate(r.coverage_from)} – {fmtDate(r.coverage_to)}{inOpenConflict.has(r.evidence_id) ? " · already in an open conflict" : ""}
                    </span>
                  </span>
                  <span className="flex shrink-0 flex-col items-end gap-1"><Badge code={r.condition} /><ManualProvenance origin={r.origin_class} /></span>
                </label>
              ))}
          </div>
          {selected.length > 0 && (
            <p className="mt-1.5 text-[12px] text-slate-600"><span className="font-medium">Selected:</span> {selected.map((s) => byId.get(s)?.title ?? `Evidence ${idLabel(s)}`).join("; ")}</p>
          )}
          <p id={`${id}-members-hint`} className="mt-1 text-[11px] text-slate-500">One or more records. Each record&apos;s legal entity is shown beside it.</p>
          <FieldError id={`${id}-members`} message={membersError} />
        </fieldset>
        <div className="mt-3">
          <label className="label" htmlFor={`${id}-description`}>What disagrees (required)</label>
          <textarea ref={descRef} id={`${id}-description`} rows={3} className="input" required disabled={a.busy} value={description}
            onChange={(e) => setDescription(e.target.value)} placeholder="e.g. The HR extract and the access review list disagree on the reviewed population."
            aria-invalid={!!descriptionError || undefined} aria-describedby={descriptionError ? `${id}-description-error` : undefined} />
          <FieldError id={`${id}-description`} message={descriptionError} />
        </div>
        {!!a.error && (
          <div className="mt-3">
            {unknown
              ? <Notice tone="warn">The server&apos;s answer did not arrive ({errText(a.error)}), so this conflict may have been raised. The conflict list has been read again: check it before trying again. Trying again from this form without changing it is safe: the server answers with the conflict already raised instead of raising another.</Notice>
              : <ErrorBox error={raiseRefusalText(a.error) ?? a.error} />}
          </div>
        )}
        <Footer busy={a.busy} onClose={close} confirm="Raise conflict" busyLabel="Raising…" submit />
      </form>
    </Modal>
  );
}
