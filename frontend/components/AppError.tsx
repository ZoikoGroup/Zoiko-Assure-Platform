"use client";

import Link from "next/link";
import { Component, useEffect, useRef } from "react";
import type { ErrorInfo, ReactNode } from "react";
import { AlertTriangle, RotateCw } from "lucide-react";
import { personaOf, useAuth, type Persona } from "@/lib/actor";
import { usePageTitle } from "./ui";

/* What the person sees when the application itself fails while showing something (H15), as opposed to a request the
   server refused or could not answer (those are ErrorState / ErrorBox, lib/errors.ts).

   - PageErrorFallback: the page could not be displayed. app/error.tsx shows it in place of the page, inside the usual
     sidebar and header, so navigation keeps working; moving to another page clears it.
   - SectionBoundary: one part of a page could not be displayed; the rest of the page stays.

   Neither ever shows the error's message, stack or component names: they are technical, and may carry internal
   details. They are written to the browser console for developers only. Unsaved input on the failed part is lost,
   which they say; nothing already saved is affected. */

const HOME: Record<Persona, string> = { tenant: "Go to Overview", platform: "Go to Command Center", content: "Go to your workspace" };

/** The page could not be displayed. `onRetry` renders it again (app/error.tsx: reset, after refreshing the route).
 *  `digest`: Next.js's reference for an error raised while rendering on the server, safe to show; client errors have
 *  none. */
export function PageErrorFallback({ onRetry, digest }: { onRetry: () => void; digest?: string }) {
  const { me } = useAuth();
  const { setTitle } = usePageTitle();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { setTitle("Something went wrong"); return () => setTitle(""); }, [setTitle]);
  useEffect(() => { heading.current?.focus(); }, []);
  return (
    <section aria-labelledby="page-error-title" className="flex justify-center py-10 sm:py-16">
      <div className="card w-full max-w-lg px-5 py-8 text-center sm:px-8">
        <span aria-hidden className="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-red-50 text-red-600">
          <AlertTriangle size={22} />
        </span>
        <h1 id="page-error-title" ref={heading} tabIndex={-1} className="mt-4 text-[20px] font-semibold leading-7 text-slate-900 focus:outline-none">
          This page couldn&apos;t be displayed
        </h1>
        {/* The heading takes focus (as on Access denied), so it is announced and reading continues from here. */}
        <p className="mt-2 text-[14px] leading-6 text-slate-700">
          Something went wrong while showing this page. Records that were already saved are not affected, and the rest of Zoiko
          Assure still works.
        </p>
        <p className="mt-3 text-[13px] leading-5 text-slate-600">
          Try again, or reload the page. Anything typed on this page and not yet saved may need to be entered again. If it keeps
          happening, report it{digest ? " with the reference below" : ""}.
        </p>
        {digest && <p className="mt-2 text-[12px] text-slate-500">Reference: <span className="mono select-all break-all">{digest}</span></p>}
        <div className="mt-6 flex flex-col-reverse items-stretch justify-center gap-2 sm:flex-row sm:items-center">
          <Link href="/" className="btn-ghost justify-center">{HOME[personaOf(me)]}</Link>
          <button type="button" className="btn-ghost justify-center" onClick={() => window.location.reload()}>Reload the page</button>
          <button type="button" className="btn-primary justify-center" onClick={onRetry}><RotateCw size={14} aria-hidden />Try again</button>
        </div>
      </div>
    </section>
  );
}

type SectionProps = { name: string; children: ReactNode; className?: string };

/** Keeps a failure in one part of a page to that part. `name` says what failed ("Recent activity"); `className` places
 *  the notice where the part would have been (for example a grid column span). Without a failure it renders its
 *  children as they are, with no wrapper element, so layouts are unchanged. */
export class SectionBoundary extends Component<SectionProps, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error(`${this.props.name} could not be displayed`, error, info.componentStack);  // for developers only
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div role="alert" className={`rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-[13px] leading-5 text-red-800 ${this.props.className ?? ""}`}>
        <p className="font-semibold">{this.props.name} couldn&apos;t be displayed.</p>
        <p className="mt-0.5">Something went wrong in this part of the page. The rest of the page still works.</p>
        <button type="button" className="btn-ghost mt-2 bg-white" onClick={() => this.setState({ failed: false })}>
          <RotateCw size={14} aria-hidden />Try again<span className="sr-only">: {this.props.name}</span>
        </button>
      </div>
    );
  }
}
