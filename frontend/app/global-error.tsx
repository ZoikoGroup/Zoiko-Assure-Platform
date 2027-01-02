"use client";

import "./globals.css";
import { useEffect } from "react";

/* The last line of defence (H15): a failure in the root layout itself (the Shell or the session provider), which
   app/error.tsx cannot catch because it renders inside them. It replaces the whole document, so it has its own <html>
   and <body>, uses nothing from the application (no session, no navigation, no data) and links with plain anchors,
   which load the application afresh. The error's message and stack are never shown; they go to the browser console for
   developers. Drawn in the light palette, like the sign-in and unconfirmed-session screens. */
export default function GlobalError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => { console.error("Zoiko Assure could not be displayed", error); }, [error]);
  return (
    <html lang="en" data-theme="light">
      <body>
        <title>Something went wrong · Zoiko Assure</title>
        <main className="flex min-h-screen items-center justify-center bg-slate-100 px-4">
          <div className="w-full max-w-md rounded-xl border border-slate-200 bg-white p-6 text-center shadow-sm">
            <h1 className="text-[20px] font-semibold leading-7 text-slate-900">Zoiko Assure couldn&apos;t be displayed</h1>
            <p className="mt-2 text-[14px] leading-6 text-slate-700">
              Something went wrong while loading the application. Records that were already saved are not affected.
            </p>
            <p className="mt-3 text-[13px] leading-5 text-slate-600">
              Try again, or reload. If it keeps happening, report it{error.digest ? " with the reference below" : ""}.
            </p>
            {error.digest && <p className="mt-2 text-[12px] text-slate-500">Reference: <span className="select-all break-all font-mono">{error.digest}</span></p>}
            <div className="mt-6 flex flex-col-reverse items-stretch justify-center gap-2 sm:flex-row sm:items-center">
              {/* A plain link: a full load of the home page, without the application state that failed. */}
              <a href="/" className="btn-ghost justify-center">Go to your home page</a>
              <button type="button" className="btn-ghost justify-center" onClick={() => window.location.reload()}>Reload</button>
              <button type="button" className="btn-primary justify-center" onClick={() => reset()}>Try again</button>
            </div>
          </div>
        </main>
      </body>
    </html>
  );
}
