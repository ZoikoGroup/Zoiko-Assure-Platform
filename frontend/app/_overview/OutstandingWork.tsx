"use client";

import { useState } from "react";
import type { ReactNode } from "react";
import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { fmtDate } from "@/lib/format";
import { roleLabel } from "@/lib/roles";
import { Badge, EmptyState, LoadingSkeleton, Notice } from "@/components/ui";
import { ordered, workItems, type WorkItem } from "./figures";
import { LINK, PANEL, PANEL_TITLE, isPast, stateOf, type Reads } from "./types";

/* C. Needs attention (the outstanding work): what needs someone now, from GET /dashboard/summary (figures.ts
   workItems). Each row says what it is, its recorded state and due date where the record has one, and opens the screen
   where it is worked. The summary lists the most urgent records of each kind; the rest of a count is one row that opens
   the full list, so nothing counted is left out. A state already said in the row's words (a control's, or whose
   decision a pending approval awaits) is not repeated as a badge. */

const SHOWN = 8;

/** `className` places the panel in the page's grid; the panel fills the height it is given (beside a taller column it
 *  ends level with it). */
export function OutstandingWork({ r, now, opens, onRetry, className = "" }:
  { r: Reads; now: number; opens: (href: string) => boolean; onRetry: () => void; className?: string }) {
  const [all, setAll] = useState(false);
  const s = stateOf(r.summary);
  const items: WorkItem[] = r.summary.data ? ordered(workItems(r.summary.data, now, roleLabel), now) : [];
  const shown = all ? items : items.slice(0, SHOWN);

  return (
    <section aria-labelledby="work-h" className={`${PANEL} flex min-w-0 flex-col px-5 pb-4 pt-5 sm:px-6 ${className}`}>
      {/* The total is in "Show all" when the list is cut short. */}
      <h2 id="work-h" className={PANEL_TITLE}>Needs attention</h2>
      {s === "loading" ? <LoadingSkeleton rows={4} className="px-0" />
        : s === "failed" ? (
          <div className="mt-2"><Notice tone="warn">
            Your organisation&apos;s records could not be read, so what needs attention cannot be listed.{" "}
            <button type="button" onClick={onRetry} className="font-semibold underline underline-offset-2">Retry</button>
          </Notice></div>
        )
        : s === "denied" ? <div className="mt-2"><Notice>Your organisation&apos;s records are not available to your role, so nothing is listed.</Notice></div>
        : items.length === 0 ? (
          <EmptyState compact title="Nothing needs attention right now"
            description="No overdue or due obligations, controls needing action, open issues, pending approvals, decisions to attest, open fact requests, IPE anomalies or evidence gaps are recorded." />
        ) : (
          <>
            <ul id="work-list" className="mt-2 divide-y divide-slate-100">
              {shown.map((item) => <WorkRow key={item.key} item={item} now={now} link={opens(item.href)} />)}
            </ul>
            {items.length > SHOWN && (
              <div className="pt-3">
                <button type="button" aria-expanded={all} aria-controls="work-list" onClick={() => setAll(!all)}
                  className={`${LINK} text-[13px]`}>
                  {all ? "Show fewer" : `Show all ${items.length}`}
                </button>
              </div>
            )}
          </>
        )}
    </section>
  );
}

function Due({ due, overdue }: { due?: string | null; overdue: boolean }) {
  if (due === undefined) return overdue ? <span className="whitespace-nowrap text-[12px] font-semibold text-red-700">Past due</span> : null;
  if (due === null) return <span className="whitespace-nowrap text-[12px] text-slate-500">No due date</span>;
  return (
    <time dateTime={due} className={`whitespace-nowrap text-[12px] ${overdue ? "font-semibold text-red-700" : "text-slate-600"}`}>
      {overdue ? "Overdue · " : "Due "}{fmtDate(due)}
    </time>
  );
}

/** `link`: the person can open the screen the row points to; otherwise the row is not a link. */
function WorkRow({ item, now, link }: { item: WorkItem; now: number; link: boolean }) {
  const overdue = !!item.overdue || isPast(item.due, now);
  const hasMeta = !!item.state || item.due !== undefined || overdue;
  const meta: ReactNode = <>{item.state && <Badge code={item.state} />}<Due due={item.due} overdue={overdue} /></>;
  // The level, the record and the chevron share one centre line; a record's state and due date sit on one line before
  // the chevron from sm up (so every row keeps the same height) and under its description on phones.
  const body = (
    <>
      <span className={`inline-flex w-14 shrink-0 justify-center rounded px-1.5 text-[11px] font-semibold leading-[18px] ${item.level === "high" ? "bg-red-50 text-red-700" : "bg-amber-50 text-amber-800"}`}>
        {item.level === "high" ? "High" : "Medium"}
      </span>
      <span className="min-w-0 flex-1">
        <span className={`block truncate text-[14px] font-semibold text-slate-900 ${link ? "transition-colors duration-150 group-hover:text-teal-800" : ""}`}>{item.what}</span>
        <span className="block truncate text-[12px] text-slate-500">{item.detail}</span>
        {hasMeta && <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 sm:hidden">{meta}</span>}
      </span>
      {hasMeta && <span className="hidden shrink-0 items-center gap-2 sm:flex">{meta}</span>}
      {link && <ChevronRight size={16} aria-hidden className="shrink-0 text-slate-400 transition-[color,transform] duration-150 group-hover:translate-x-0.5 group-hover:text-teal-700" />}
    </>
  );
  return (
    <li>
      {link ? (
        <Link href={item.href} title={item.title ?? item.what}
          className="group flex items-center gap-3 rounded py-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-teal-600">
          {body}
        </Link>
      ) : <div title={item.title ?? item.what} className="flex items-center gap-3 py-3">{body}</div>}
    </li>
  );
}
