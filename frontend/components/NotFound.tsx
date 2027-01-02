"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { ArrowLeft, FileQuestionMark } from "lucide-react";
import { personaOf, useAuth, type Persona } from "@/lib/actor";
import { isStandalone } from "./nav";
import { usePageTitle } from "./ui";

/* Page not found: shown for an address the application does not have (app/not-found.tsx, which Next.js renders inside
   the root layout, so the usual sidebar and header stay) and by a record page whose record the server does not have for
   this account (lib/api.ts isNotFound). Every record reads the same here, so a record that does not exist and one outside
   the account's legal entities cannot be told apart.

   Like Access denied (components/AccessDenied.tsx), it offers the account's own home ("/", which every account can open)
   and, when this tab has a page to return to, Go back. It neither redirects nor reads anything, and the address stays as
   it was. */
const HOME: Record<Persona, string> = { tenant: "Go to Overview", platform: "Go to Command Center", content: "Go to your workspace" };
const HEADING = "Page not found";
const MESSAGE = {
  page: "The page you're looking for doesn't exist or may have been moved.",
  record: "This record doesn't exist or isn't available to your account.",
};

export function NotFound({ record = false }: { record?: boolean }) {
  const { me } = useAuth();
  const router = useRouter();
  const path = usePathname();
  const { title, setTitle } = usePageTitle();
  const heading = useRef<HTMLHeadingElement>(null);
  const [canGoBack, setCanGoBack] = useState(false);
  // The heading ends the header's breadcrumb at a record's address ("Controls › Page not found").
  useEffect(() => { setTitle(HEADING); return () => setTitle(""); }, [setTitle]);
  // The document title is "Page not found · Zoiko Assure" at every address. The Shell titles a record's address
  // "<heading> · <section>" (components/Shell.tsx), but a missing page belongs to no section, so this title is written
  // after the Shell's: a microtask runs once the effects of the same commit, the Shell's included, have run. It is
  // written again whenever the Shell's title effect runs again (its address, page title and account).
  useEffect(() => {
    let current = true;
    queueMicrotask(() => { if (current) document.title = `${HEADING} · Zoiko Assure`; });
    return () => { current = false; };
  }, [path, title, me]);
  // Back only when this tab has a page before this one; a page opened in a new tab has none.
  useEffect(() => { setCanGoBack(window.history.length > 1); heading.current?.focus(); }, [path]);
  const persona = personaOf(me);
  // The Design System's full-page area has no application frame around it (components/nav.ts isStandalone), so the card
  // keeps its own gutter there instead of meeting the screen's edges.
  return (
    <section aria-labelledby="not-found-title" className={`flex justify-center py-10 sm:py-16 ${isStandalone(path) ? "px-4 sm:px-6" : ""}`}>
      <div className="card w-full max-w-lg px-5 py-8 text-center sm:px-8">
        <span aria-hidden className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-slate-100 text-slate-500">
          <FileQuestionMark size={22} />
        </span>
        <h1 id="not-found-title" ref={heading} tabIndex={-1} className="mt-4 text-[20px] font-semibold leading-7 text-slate-900 focus:outline-none">
          {HEADING}
        </h1>
        <p className="mt-2 text-[14px] leading-6 text-slate-700">{record ? MESSAGE.record : MESSAGE.page}</p>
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
