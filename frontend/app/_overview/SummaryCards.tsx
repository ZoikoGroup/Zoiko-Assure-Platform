"use client";

import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { Badge, LoadingSkeleton } from "@/components/ui";
import { NO_STATE, type Kpi, type Tone } from "./figures";
import { LINK, PANEL, PANEL_TITLE, stateOf, type Read, type Summary } from "./types";

/* B. Key figures. Each figure is a count GET /dashboard/summary records (figures.ts words them), opens the screen where
   it is worked (pre-filtered where that screen has a filter), and says what it counts, and by which rule, in its
   tooltip. A figure that could not be read shows "—" and says so; it is never shown as zero. The six that open the
   page are cards in one row, most actionable first (frontend UX audit, finding 4): decisions to attest, controls,
   evidence, issues, then obligations due and approvals. The Overview's further counts are listed in "More figures". */

const VALUE_TONE: Record<Tone, string> = { bad: "text-red-700", warn: "text-yellow-700", info: "text-teal-700", ink: "text-slate-900" };

/** The six key figures, one row of equal cards on desktops (two per row on phones, three on tablets). */
export function SummaryCards({ kpis, opens }: { kpis: Kpi[]; opens: (href: string) => boolean }) {
  return (
    <ul aria-label="Key figures" className="mb-6 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
      {kpis.map((k) => <li key={k.key} className="min-w-0"><KpiCard k={k} link={opens(k.href)} /></li>)}
    </ul>
  );
}

/** What a figure's hint line says: its meaning, or why it is missing. */
const note = (k: Kpi) => (k.denied ? "Not available to your role" : k.failed ? "Unavailable" : k.hint);

/** A figure, or its placeholder while it loads. The figure fades in where its placeholder was (no movement; off for
 *  reduced motion). */
function Figure({ k, size, placeholder }: { k: Kpi; size: string; placeholder: string }) {
  if (k.value === undefined && !k.failed) return <span role="status" aria-label="Loading" className={`skeleton ${placeholder}`} />;
  return <span className={`za-fade-in font-bold tabular-nums ${size} ${k.value ? VALUE_TONE[k.tone] : "text-slate-900"}`}>{k.value === undefined ? "—" : k.value}</span>;
}

const CARD = "flex h-full min-h-[108px] flex-col rounded-xl border border-slate-200 bg-white px-4 pb-2 pt-4 shadow-[0_1px_3px_rgba(15,23,42,0.06)]";

/** A figure card. `link`: the person can open the screen it points to; otherwise the card is not a link, so it never
 *  leads to a screen the server would refuse. */
function KpiCard({ k, link }: { k: Kpi; link: boolean }) {
  const body = (
    <>
      <span className="text-[14px] font-semibold leading-[19px] text-slate-800">{k.label}</span>
      <span className="mt-1 flex items-center justify-between gap-2"><Figure k={k} size="text-[28px] leading-8" placeholder="my-1 h-6 w-10" /></span>
      <span className="mt-1 text-[13px] leading-[17px] text-slate-500">{note(k)}</span>
      {k.detail && <span className="sr-only">. {k.detail}</span>}
    </>
  );
  return link ? (
    <Link href={k.href} title={k.detail}
      className={`${CARD} transition-[border-color,box-shadow] duration-150 ease-standard hover:border-slate-300 hover:shadow-[0_4px_12px_rgba(15,23,42,0.08)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-600`}>
      {body}
    </Link>
  ) : <div title={k.detail} className={CARD}>{body}</div>;
}

/** The Overview's further counts (upcoming obligations, IPE anomalies, fact requests, adopted obligations, test runs),
 *  one row each, with
 *  the same placeholder, tooltip, screen-reader detail and role-limited link as the key figures. */
export function MoreFigures({ kpis, opens }: { kpis: Kpi[]; opens: (href: string) => boolean }) {
  return (
    <section aria-labelledby="more-h" className={`${PANEL} px-6 pb-3 pt-5`}>
      <h2 id="more-h" className={PANEL_TITLE}>More figures</h2>
      <p className="mt-0.5 text-[12px] text-slate-500">Further counts from your organisation&apos;s records.</p>
      <ul className="mt-1 divide-y divide-slate-100">
        {kpis.map((k) => <li key={k.key}><FigureRow k={k} link={opens(k.href)} /></li>)}
      </ul>
    </section>
  );
}

function FigureRow({ k, link }: { k: Kpi; link: boolean }) {
  const body = (
    <>
      <span className="min-w-0 flex-1">
        <span className={`block truncate text-[14px] font-semibold text-slate-800 ${link ? "transition-colors duration-150 group-hover:text-teal-800" : ""}`}>{k.label}</span>
        <span className="block truncate text-[12px] text-slate-500">{note(k)}</span>
      </span>
      <Figure k={k} size="text-[20px] leading-7" placeholder="h-5 w-8" />
      {link && <ChevronRight size={16} aria-hidden className="shrink-0 text-slate-400 transition-[color,transform] duration-150 group-hover:translate-x-0.5 group-hover:text-teal-700" />}
      {k.detail && <span className="sr-only">. {k.detail}</span>}
    </>
  );
  return link ? (
    <Link href={k.href} title={k.detail}
      className="group flex items-center gap-3 rounded py-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-teal-600">
      {body}
    </Link>
  ) : <div title={k.detail} className="flex items-center gap-3 py-3">{body}</div>;
}

/** Adopted obligations by their current assurance (GET /dashboard/summary `assurance.totals`). Not a score. */
export function AssurancePosition({ summary, opens }: { summary: Read<Summary>; opens: (href: string) => boolean }) {
  const a = summary.data?.assurance;
  const s = stateOf(summary);
  const totals = a?.totals ?? null;
  return (
    <section aria-labelledby="coverage-h" className={`${PANEL} px-6 pb-5 pt-5`}>
      <h2 id="coverage-h" className="text-[18px] font-semibold leading-6 text-slate-900">Obligation assurance</h2>
      <p className="mt-0.5 text-[12px] text-slate-500" title={a?.denominator_rule}>Adopted obligations by current assurance, each for its period that contains today. Not a score.</p>
      {totals ? (
        <dl className="mt-3 space-y-2 text-[14px]">
          {(["PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW", "NOT_CURRENT", "NO_SNAPSHOT", "PERIOD_AMBIGUOUS"] as const).filter((k) => k !== "PERIOD_AMBIGUOUS" || totals[k] > 0).map((k) => (
            <div key={k} className="flex items-center justify-between gap-2">
              <dt>{NO_STATE[k] ? <span className="text-[13px] text-slate-600" title={NO_STATE[k].meaning}>{NO_STATE[k].label}</span> : <Badge code={k} />}</dt>
              <dd className="font-semibold tabular-nums text-slate-900">{totals[k] ?? 0}</dd>
            </div>
          ))}
          {/* Assurance Periods is the Obligations tab whose own address is /assurance; the link opens the tab directly. */}
          {opens("/assurance") && <div className="pt-1"><Link href="/obligations?tab=assurance-periods" className={`${LINK} text-[13px]`}>Open assurance periods</Link></div>}
        </dl>
      ) : s === "denied" ? <p className="mt-3 text-[13px] text-slate-500">Not available to your role</p>
        : s === "failed" ? <p className="mt-3 text-[13px] text-slate-500">Unavailable</p>
        : <LoadingSkeleton rows={3} className="px-0" />}
    </section>
  );
}
