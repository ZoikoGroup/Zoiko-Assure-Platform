"use client";

import Link from "next/link";
import { ChevronRight, Hourglass } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { heldByText } from "@/lib/roles";
import { LoadingSkeleton } from "@/components/ui";
import { PANEL, evidenceGaps, holds, plural, stateOf, type Open, type Read, type Reads } from "./types";

/* E. Your next actions (frontend UX audit, finding 4): what the signed-in person's roles can do now, counted from the
   same records the rest of the Overview reads, most important first; and, for work their roles cannot do, who can
   ("Waiting on others: 6 decisions need a Chief Compliance Officer or Legal Reviewer"). Nothing here grants or implies
   a permission: an action is listed only when the person holds the permission its screen uses, and the backend still
   decides every request. A count that could not be read is left out (Needs attention says which reads failed). The
   roles named are the backend catalogue's (lib/screen-access.json, generated from ROLE_PERMISSIONS). */

type Next = { key: string; count: number; perm: string; mine: string; theirs: string; href: string };

/** The work each permission acts on, in priority order. `mine`: the action, for someone who holds the permission;
 *  `theirs`: the same work, waiting on the roles that hold it. */
function nextActions(r: Reads, open: Open, me: { actor_id?: string } | null): Next[] {
  const d = r.dash.data;
  const det = d?.determinations;
  const items: Next[] = [];
  const add = (n: Next | null) => { if (n && n.count > 0) items.push(n); };
  if (det) {
    const n = det.PROPOSED + det.IN_REVIEW;
    add({ key: "decisions", count: n, perm: "attest", href: "/applicability?state=awaiting",
      mine: `Attest ${plural(n, "decision")}`, theirs: `${plural(n, "decision")} awaiting attestation` });
  }
  if (open.controlsOff) {
    const n = open.controlsOff.length;
    add({ key: "controls", count: n, perm: "submit_evidence", href: "/controls?state=attention",
      mine: `Record test results for ${plural(n, "control")}`, theirs: `${plural(n, "control")} not operating or untested` });
  }
  if (d) {
    const n = evidenceGaps(d).reduce((a, [, v]) => a + v, 0);
    add({ key: "evidence", count: n, perm: "submit_evidence", href: "/evidence?condition=STALE",
      mine: `Renew ${plural(n, "evidence record")} that ${n === 1 ? "is" : "are"} not current`, theirs: `${plural(n, "evidence record")} not current` });
  }
  if (open.anomalies) {
    const n = open.anomalies.length;
    add({ key: "ipe", count: n, perm: "assurance_review", href: "/evidence?tab=ipe",
      mine: `Decide ${plural(n, "IPE anomaly", "IPE anomalies")}`, theirs: `${plural(n, "IPE anomaly", "IPE anomalies")} awaiting a decision` });
  }
  const issues = open.issues?.length ?? d?.open_issues.total;
  if (issues !== undefined) {
    add({ key: "issues", count: issues, perm: "manage_issues", href: "/governance?tab=issues",
      mine: `Work ${plural(issues, "open issue")}`, theirs: `${plural(issues, "open issue")} in remediation` });
  }
  if (open.exceptions) {
    // The requester of an exception cannot approve it (the server refuses), so their own requests are not "theirs to decide".
    const n = open.exceptions.filter((x) => !me?.actor_id || x.requested_by !== me.actor_id).length;
    add({ key: "exceptions", count: n, perm: "approve_exception", href: "/governance",
      mine: `Decide ${plural(n, "exception request")}`, theirs: `${plural(n, "exception request")} awaiting approval` });
  }
  if (open.compensations) {
    const n = open.compensations.length;
    add({ key: "compensations", count: n, perm: "approve_compensation", href: "/governance?tab=compensations",
      mine: `Review ${plural(n, "compensating control")} awaiting approval`, theirs: `${plural(n, "compensating control")} awaiting approval` });
  }
  const facts = open.facts?.length ?? d?.open_fact_requests;
  if (facts !== undefined) {
    add({ key: "facts", count: facts, perm: "manage_facts", href: "/fact-requests",
      mine: `Provide ${plural(facts, "requested fact")}`, theirs: `${plural(facts, "fact request")} open` });
  }
  return items;
}

const article = (roles: string) => (/^[AEIOU]/i.test(roles) ? "an" : "a");

/** `className` places the panel in the page's layout (e.g. growing to end level with the column beside it). */
export function NextActions({ r, open, opens, className = "" }:
  { r: Reads; open: Open; opens: (href: string) => boolean; className?: string }) {
  const { me } = useAuth();
  const loading = (["dash", "controls", "issues", "exceptions", "compensations", "facts", "anomalies"] as const)
    .some((k) => stateOf(r[k] as Read<unknown>) === "loading");
  const all = loading ? [] : nextActions(r, open, me);
  const mine = all.filter((n) => holds([n.perm], me?.permissions));
  // Work no one in this organisation's role catalogue can do is not "waiting on" anyone here, so it is left out.
  const theirs = all.filter((n) => !holds([n.perm], me?.permissions)).map((n) => ({ ...n, roles: heldByText(n.perm) })).filter((n) => n.roles);
  return (
    <section aria-labelledby="next-h" className={`${PANEL} px-6 pb-3 pt-5 ${className}`}>
      <h2 id="next-h" className="text-[18px] font-semibold leading-6 text-slate-900">Your next actions</h2>
      {loading ? <LoadingSkeleton rows={3} className="px-0" /> : (
        <>
          {mine.length > 0 ? (
            <ul className="mt-1 divide-y divide-slate-100">
              {mine.map((n) => (
                <li key={n.key}>
                  <Row href={n.href} link={opens(n.href)}>
                    <span className="min-w-0 flex-1 text-[14px] font-medium text-slate-800">{n.mine}</span>
                  </Row>
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-1.5 text-[13px] leading-5 text-slate-600">
              {theirs.length ? "Nothing is waiting on your roles right now." : "Nothing is waiting on your roles or anyone else's right now."}
            </p>
          )}
          {theirs.length > 0 && (
            <div className={mine.length ? "mt-2 border-t border-slate-100 pt-3" : "mt-3"}>
              <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-500">
                <Hourglass size={12} aria-hidden />Waiting on others
              </h3>
              <ul className="mt-1 divide-y divide-slate-100">
                {theirs.map((n) => (
                  <li key={n.key}>
                    <Row href={n.href} link={opens(n.href)} quiet>
                      <span className="min-w-0 flex-1 text-[13px] leading-5 text-slate-600">
                        <span className="font-medium text-slate-800">{n.theirs}</span> · needs {article(n.roles)} {n.roles}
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
