"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { ArrowLeft, Lock } from "lucide-react";
import { personaOf, useAuth, type Persona } from "@/lib/actor";
import { rolesText } from "@/lib/roles";
import { usePageTitle } from "./ui";

/* Access denied: shown in place of a page this account may not open, inside the usual sidebar and header. The Shell shows
   it for a screen its route check refuses (components/nav.ts routeAccess), before the page makes any request; a record
   page shows it when the server refuses its read (lib/api.ts isAccessDenied).

   It says who is signed in and with which roles, from the session, and never shows a server message, a permission code
   or other request details. It offers the account's own home ("/", which every account can open) and, when this tab has
   a page to return to, Go back. It neither redirects nor reads anything, so it cannot start a loop. */
const HOME: Record<Persona, string> = { tenant: "Go to Overview", platform: "Go to Command Center", content: "Go to your workspace" };

export function AccessDenied() {
  const { me } = useAuth();
  const router = useRouter();
  const { setTitle } = usePageTitle();
  const heading = useRef<HTMLHeadingElement>(null);
  const [canGoBack, setCanGoBack] = useState(false);
  useEffect(() => { setTitle("Access denied"); return () => setTitle(""); }, [setTitle]);
  // Back only when this tab has a page before this one; a page opened in a new tab has none.
  useEffect(() => { setCanGoBack(window.history.length > 1); heading.current?.focus(); }, []);
  const persona = personaOf(me);
  const roles = rolesText(me);
  return (
    <section aria-labelledby="access-denied-title" className="flex justify-center py-10 sm:py-16">
      <div className="card w-full max-w-lg px-5 py-8 text-center sm:px-8">
        <span aria-hidden className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-slate-100 text-slate-500">
          <Lock size={22} />
        </span>
        <h1 id="access-denied-title" ref={heading} tabIndex={-1} className="mt-4 text-[20px] font-semibold leading-7 text-slate-900 focus:outline-none">
          Access denied
        </h1>
        <p className="mt-2 text-[14px] leading-6 text-slate-700">Your account doesn&apos;t have permission to open this page.</p>
        {me && (
          <p className="mt-3 break-words text-[13px] leading-5 text-slate-500">
            Signed in as <span className="font-medium text-slate-700">{me.display_name}</span>{roles ? <> · {roles}</> : null}
          </p>
        )}
        <p className="mt-3 text-[13px] leading-5 text-slate-600">
          {persona === "tenant"
            ? "If you need access, ask your organisation's administrator to review your roles."
            : "This page isn't part of your workspace. If you need access, contact your Zoiko Assure administrator."}
        </p>
        <div className="mt-6 flex flex-col-reverse items-stretch justify-center gap-2 sm:flex-row sm:items-center">
          {canGoBack && (
            <button type="button" className="btn-ghost justify-center" onClick={() => router.back()}>
              <ArrowLeft size={14} aria-hidden />Go back
            </button>
          )}
          <Link href="/" className="btn-primary justify-center">{HOME[persona]}</Link>
        </div>
      </div>
    </section>
  );
}
