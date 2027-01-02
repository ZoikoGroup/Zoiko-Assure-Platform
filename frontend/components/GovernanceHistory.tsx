"use client";

import { type ReactNode, useId } from "react";
import { isAccessDenied, useApi } from "@/lib/api";
import { fmtDate, short } from "@/lib/format";
import { actorLabel } from "@/lib/issues";
import { useActorNames } from "@/lib/people";
import { permissionText } from "@/lib/roles";
import {
  historyPath, historyView, KIND_LABEL, type GovernanceEvent, type HistoryKind, type HistoryRef, type HistoryRow,
} from "@/lib/governanceHistory";
import { A, Badge, Drawer, EmptyState, ErrorBox, LoadingSkeleton, Notice } from "@/components/ui";

/* The recorded history of an exception, a compensating control or an evidence item's legal holds, read from the
   backend's append-only event routes (lib/governanceHistory.ts). Each entry is one recorded event and shows only what
   that event records; a failed read is shown as an error, never as an empty history, and nothing is filled in from the
   record's current state. */

type Name = (id?: string | null) => string;

/** A legal hold's status as recorded (ACTIVE, RELEASED), shown as recorded: amber while ACTIVE, the green of a closed
 *  record otherwise. Only the colour comes from those statuses, so the tooltip names the hold's own status, never WARN or
 *  CLOSED. Used here and for the holds on the evidence page. */
export function HoldStatusBadge({ status }: { status: string }) {
  return <Badge code={status} tone={status === "ACTIVE" ? "warn" : "good"} label={status} title={`Recorded as ${status}`} />;
}

/** A recorded status. Hold statuses use the evidence page's tones (HoldStatusBadge). */
function StatusBadge({ kind, code }: { kind: HistoryKind; code: string }) {
  if (kind === "hold" && (code === "ACTIVE" || code === "RELEASED")) return <HoldStatusBadge status={code} />;
  return <Badge code={code} />;
}

function RefValue({ r }: { r: HistoryRef }) {
  if (r.range) return <>{fmtDate(r.range.from)} → {r.range.to ? fmtDate(r.range.to) : "open"}</>;
  if (r.id) {
    const text = <span className="mono" title={r.id}>{short(r.id, 8)}</span>;
    return r.href ? <A href={r.href}>{text}</A> : text;
  }
  return r.code ? <span className="mono">{r.value}</span> : <span className="break-words">{r.value}</span>;
}

function HistoryEntry({ kind, row, name }: { kind: HistoryKind; row: HistoryRow; name: Name }) {
  return (
    <li className="px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-1.5 text-[13px] text-slate-900">
        <span className="font-medium">{row.title}</span>
        {row.from && row.to && row.from !== row.to ? (
          <><StatusBadge kind={kind} code={row.from} /><span aria-hidden>→</span><span className="sr-only">to</span><StatusBadge kind={kind} code={row.to} /></>
        ) : row.to ? (
          <>{kind === "hold" && <span className="sr-only">Resulting status</span>}<StatusBadge kind={kind} code={row.to} /></>
        ) : null}
      </div>
      <p className="mt-0.5 text-[11px] text-slate-500">
        {actorLabel(row.actorId, (id) => name(id))} · <time dateTime={row.at}>{fmtDate(row.at, true)}</time> · record #{row.recordSeq}
      </p>
      {row.reason && (
        <p className="mt-1 whitespace-pre-wrap break-words text-xs text-slate-700"><span className="text-slate-500">{row.reasonLabel}: </span>{row.reason}</p>
      )}
      {row.reasonNote && <p className="mt-0.5 text-[11px] text-slate-500">{row.reasonNote}</p>}
      {row.refs.length > 0 && (
        <p className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-slate-600">
          {row.refs.map((r) => <span key={r.label}><span className="text-slate-500">{r.label}: </span><RefValue r={r} /></span>)}
        </p>
      )}
      {row.baselineNote && <p className="mt-1 text-[11px] text-amber-800">{row.baselineNote}</p>}
    </li>
  );
}

type HistoryProps = { kind: HistoryKind; id: string; version?: number; name?: Name };

/** The recorded events of one record, oldest first. `version` re-reads them (after the record was acted on). `name`:
 *  the page's own actor-name resolver, when it has one, so the actor directory is not read a second time. */
export function GovernanceHistory(props: HistoryProps) {
  return props.name ? <HistoryEvents {...props} name={props.name} /> : <HistoryWithDirectory {...props} />;
}

function HistoryWithDirectory(props: HistoryProps) {
  const name = useActorNames();
  return <HistoryEvents {...props} name={name} />;
}

function HistoryEvents({ kind, id, version = 0, name }: HistoryProps & { name: Name }) {
  const read = useApi<GovernanceEvent[]>(historyPath(kind, id), [version]);
  const noun = KIND_LABEL[kind].noun;
  const view = historyView(kind, read, isAccessDenied);
  const retry = <button type="button" className="btn-ghost" disabled={read.loading} onClick={read.reload}>{read.loading ? "Reading…" : "Try again"}</button>;
  switch (view.state) {
    case "denied":
      return <Notice tone="warn">Your access does not include the recorded history of {noun}. Reading it needs “{permissionText("read")}” or “{permissionText("audit_read")}” for this record.</Notice>;
    case "error":
      return <div><p className="mb-1 text-[12px] font-medium text-slate-700">The history could not be read:</p><ErrorBox error={read.error} />{retry}</div>;
    case "malformed":
      return <div><Notice tone="warn">The server&apos;s answer was not a list of events, so no history is shown.</Notice><div className="mt-2">{retry}</div></div>;
    case "loading":
      return <LoadingSkeleton rows={3} />;
    case "idle":
      return null;
    case "empty":
      return <EmptyState compact title="No events recorded" description={`The server holds no recorded events for ${noun}.`} />;
  }
  return (
    <>
      {view.startMissing && (
        <p className="mb-2 text-xs text-slate-500">
          No opening event is recorded for {kind === "hold" ? "at least one hold" : noun}; its history starts at the first recorded event.
        </p>
      )}
      {kind === "hold" && (
        <p className="mb-2 text-xs text-slate-500">
          {view.holdCount === 1 ? "One hold" : `${view.holdCount} holds`} on this evidence item. Each event records the hold&apos;s resulting status; the status before it is not recorded.
        </p>
      )}
      <ol className="divide-y divide-slate-100 rounded-md border border-slate-200">
        {view.rows.map((r) => <HistoryEntry key={r.id} kind={kind} row={r} name={name} />)}
      </ol>
    </>
  );
}

/** A drawer with the record as currently held (`summary`, from the caller's own read) above its recorded history. */
export function GovernanceHistoryDrawer({ kind, id, title, summary, version, name, onClose }: {
  kind: HistoryKind; id: string; title?: string; summary?: ReactNode; version?: number; name?: Name; onClose: () => void;
}) {
  const headId = useId();
  return (
    <Drawer open onClose={onClose} title={title ?? KIND_LABEL[kind].title}>
      <div className="space-y-5">
        {summary}
        <section aria-labelledby={headId}>
          <h3 id={headId} className="mb-2 text-[13px] font-semibold text-slate-900">Recorded events <span className="font-normal text-slate-500">(oldest first)</span></h3>
          <GovernanceHistory kind={kind} id={id} version={version} name={name} />
        </section>
      </div>
    </Drawer>
  );
}

/** The button that opens a record's history. `label` (starting with the visible text) names the record for screen
 *  readers when several such buttons sit together. */
export function HistoryButton({ label, text = "History", onClick }: { label?: string; text?: string; onClick: () => void }) {
  return (
    <button type="button" className="btn-ghost" aria-haspopup="dialog" aria-label={label} onClick={onClick}>{text}</button>
  );
}
