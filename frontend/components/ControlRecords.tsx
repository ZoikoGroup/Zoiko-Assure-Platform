"use client";

import { type ReactNode } from "react";
import { isAccessDenied } from "@/lib/api";
import { type RecordState } from "@/lib/controlRecords";
import { AccessDenied } from "@/components/AccessDenied";
import { NotFound } from "@/components/NotFound";
import { Card, ErrorBox, LoadingSkeleton, Notice } from "@/components/ui";

/* Shared by the control evaluation and test-run record pages (app/controls/[id]/evaluations, …/test-runs): the states
   of a record's main read and of the secondary reads beside it. A failed read is shown as a failure, never as an empty
   record or an empty list. */

const retryButton = (reload: () => void, loading: boolean) => (
  <button type="button" className="btn-ghost" disabled={loading} onClick={reload}>{loading ? "Reading…" : "Try again"}</button>
);

/** What replaces the whole page, header included, as on the other record pages: the server refused this record to this
 *  account, or has no such record for it (a 404 stays "not found", so a record outside its scope is not revealed). */
export function recordGate(state: RecordState): ReactNode | null {
  if (state === "denied") return <AccessDenied />;
  if (state === "notfound") return <NotFound record />;
  return null;
}

/** The page body for the main read's state; `ready` renders the record. Refusal and not found are recordGate's. */
export function RecordBody({ state, error, loading, reload, what, children }: {
  state: RecordState; error: unknown; loading: boolean; reload: () => void; what: string; children: () => ReactNode;
}) {
  switch (state) {
    case "denied":
    case "notfound": return recordGate(state);
    case "error": return <div><ErrorBox error={error} />{retryButton(reload, loading)}</div>;
    case "malformed": return <div><Notice tone="warn">The server&apos;s answer did not contain the {what}, so nothing is shown.</Notice><div className="mt-2">{retryButton(reload, loading)}</div></div>;
    case "loading": return <Card><LoadingSkeleton rows={6} /></Card>;
    case "idle": return null;
    case "ready": return <>{children()}</>;
  }
}

/** A secondary read's state inside a card: loading, a refusal (said plainly, with no retry), another failure (with
 *  retry), or the content once read. */
export function SectionRead({ read, what, children }: {
  read: { data: unknown; error: unknown; loading: boolean; reload: () => void }; what: string; children: () => ReactNode;
}) {
  if (read.error) {
    return isAccessDenied(read.error)
      ? <p className="text-[13px] text-slate-600">Your access does not include {what}.</p>
      : <div><p className="mb-1 text-[12px] font-medium text-slate-700">{what.replace(/^\w/, (c) => c.toUpperCase())} could not be read:</p><ErrorBox error={read.error} />{retryButton(read.reload, read.loading)}</div>;
  }
  if (read.data === null || read.data === undefined) return read.loading ? <LoadingSkeleton rows={2} /> : null;
  return <>{children()}</>;
}
