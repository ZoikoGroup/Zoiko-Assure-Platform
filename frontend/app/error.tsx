"use client";

import { useRouter } from "next/navigation";
import { startTransition, useEffect } from "react";
import { PageErrorFallback } from "@/components/AppError";

/* Any page that fails while it is displayed (H15). Next.js renders this in place of the page, inside the root layout, so
   the Shell's sidebar, header and session handling stay in place and moving to another page clears it. The error's
   message and stack are never shown (components/AppError.tsx); they go to the browser console for developers.
   A failure in the root layout itself (the Shell) is app/global-error.tsx's. */
export default function RouteError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  const router = useRouter();
  useEffect(() => { console.error("This page could not be displayed", error); }, [error]);
  // Try again: fetch the route afresh, then render the page again in the same transition.
  return <PageErrorFallback digest={error.digest} onRetry={() => startTransition(() => { router.refresh(); reset(); })} />;
}
