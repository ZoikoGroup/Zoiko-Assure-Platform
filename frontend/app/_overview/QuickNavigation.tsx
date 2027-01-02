"use client";

import Link from "next/link";
import { orgNav } from "@/components/nav";
import { useAuth } from "@/lib/actor";
import { PANEL } from "./types";

/* F. Workspace sections: the organisation sidebar's entries (components/nav.ts orgNav), limited by the same generated
   permissions, so nothing is duplicated, invented or refused on arrival. (The person's own next actions are
   NextActions.tsx.) */

/** The workspace's other sections this person can open, grouped as the sidebar groups them. */
export function WorkspaceSections({ className = "" }: { className?: string }) {
  const { me } = useAuth();
  const groups = orgNav(me?.permissions)
    .map((g) => ({ ...g, items: g.items.filter((i) => i.href !== "/") }))
    .filter((g) => g.items.length > 0);
  if (!groups.length) return null;
  return (
    <nav aria-labelledby="sections-h" className={`${PANEL} px-6 pb-4 pt-5 ${className}`}>
      <h2 id="sections-h" className="text-[18px] font-semibold leading-6 text-slate-900">Workspace sections</h2>
      <div className="mt-3 grid gap-x-6 gap-y-4 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-1">
        {groups.map((g) => (
          <div key={g.group} className="min-w-0">
            <h3 className="text-[11px] font-semibold uppercase tracking-[0.06em] text-slate-500">{g.group}</h3>
            <ul className="mt-1">
              {g.items.map(({ href, label, icon: Icon }) => (
                <li key={href}>
                  <Link href={href}
                    className="group flex items-center gap-2 rounded py-1.5 text-[14px] text-slate-700 transition-colors duration-150 hover:text-slate-950 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-600">
                    <Icon size={15} aria-hidden className="shrink-0 text-slate-400 transition-colors duration-150 group-hover:text-teal-700" />
                    <span className="min-w-0 truncate">{label}</span>
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </nav>
  );
}
