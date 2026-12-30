"use client";

import Link from "next/link";
import { ChevronRight, Hourglass } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { heldByText } from "@/lib/roles";
import { LoadingSkeleton } from "@/components/ui";
import { nextActions } from "./figures";
import { PANEL, stateOf, type Read, type Summary } from "./types";

/* E. Your next actions (frontend UX audit, finding 4): what the signed-in person's roles can do now, counted from GET
   /dashboard/summary (figures.ts nextActions), most important first; and, for work their roles cannot do, who can
   ("Waiting on others: 6 decisions need a Chief Compliance Officer or Legal Reviewer"). Pending approvals follow the
   server's judgement of whose decision each is: the person's own exception requests wait on another approver and are
   said to be theirs. Nothing here grants or implies a permission: an action is listed only when the person holds the
   permission its screen uses, and the backend still decides every request. The roles named are the backend
   catalogue's (lib/screen-access.json, generated from ROLE_PERMISSIONS). */

const article = (roles: string) => (/^[AEIOU]/i.test(roles) ? "an" : "a");

/** `className` places the panel in the page's layout (e.g. growing to end level with the column beside it). */
export function NextActions({ summary, opens, className = "" }:
  { summary: Read<Summary>; opens: (href: string) => boolean; className?: string }) {
  const { me } = useAuth();
  const s = stateOf(summary);
  const { mine, theirs } = summary.data ? nextActions(summary.data, me?.permissions) : { mine: [], theirs: [] };
  // Work no one in this organisation's role catalogue can do is not "waiting on" anyone here, so it is left out.
  const waiting = theirs.map((n) => ({ ...n, roles: heldByText(n.perm) })).filter((n) => n.roles);
  return (
    <section aria-labelledby="next-h" className={`${PANEL} px-6 pb-3 pt-5 ${className}`}>
      <h2 id="next-h" className="text-[18px] font-semibold leading-6 text-slate-900">Your next actions</h2>
      {s === "loading" ? <LoadingSkeleton rows={3} className="px-0" />
        : s === "failed" || s === "denied" ? (
          <p className="mt-1.5 text-[13px] leading-5 text-slate-600">
            {s === "denied" ? "Your organisation's records are not available to your role." : "Your organisation's records could not be read, so your next actions are not known."}
          </p>
        ) : (
          <>
            {mine.length > 0 ? (
              <ul className="mt-1 divide-y divide-slate-100">
                {mine.map((n) => (
                  <li key={n.key}>
                    <Row href={n.href} link={opens(n.href)}>
                      <span className="min-w-0 flex-1 text-[14px] font-medium text-slate-800">{n.text}</span>
                    </Row>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-1.5 text-[13px] leading-5 text-slate-600">
                {waiting.length ? "Nothing is waiting on your roles right now." : "Nothing is waiting on your roles or anyone else's right now."}
              </p>
            )}
            {waiting.length > 0 && (
              <div className={mine.length ? "mt-2 border-t border-slate-100 pt-3" : "mt-3"}>
                <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-500">
                  <Hourglass size={12} aria-hidden />Waiting on others
                </h3>
                <ul className="mt-1 divide-y divide-slate-100">
                  {waiting.map((n) => (
                    <li key={n.key}>
                      <Row href={n.href} link={opens(n.href)} quiet>
                        <span className="min-w-0 flex-1 text-[13px] leading-5 text-slate-600">
                          <span className="font-medium text-slate-800">{n.text}</span> · needs {article(n.roles)} {n.roles}
                        </span>
                      </Row>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </>
        )}
    </section>
  );
}

/** A row that opens the screen where the work is done, or plain text when the person cannot open that screen. */
function Row({ href, link, quiet = false, children }: { href: string; link: boolean; quiet?: boolean; children: React.ReactNode }) {
  const cls = `flex items-center gap-3 ${quiet ? "py-2" : "py-3"}`;
  return link ? (
    <Link href={href} className={`group ${cls} rounded transition-colors duration-150 hover:text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-teal-600`}>
      {children}
      <ChevronRight size={16} aria-hidden className="shrink-0 text-slate-400 transition-[color,transform] duration-150 group-hover:translate-x-0.5 group-hover:text-teal-700" />
    </Link>
  ) : <div className={cls}>{children}</div>;
}
