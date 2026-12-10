"use client";

import { useEffect, useState } from "react";
import { personaOf, type Me } from "@/lib/actor";
import { loadAuthOptions } from "@/lib/authApi";
import { APPROVAL_STATUS_PATH, isPendingReview, type AuthOptions } from "@/lib/authFlow";
import { safeNextPath } from "@/lib/redirect";
import { canOpen } from "@/components/nav";

/** A query parameter of the current address, read in the browser after the first render (the account pages are
 *  prerendered, and reading it during render would need a Suspense boundary). `undefined` until read. */
export function useQueryParam(name: string): string | null | undefined {
  const [value, setValue] = useState<string | null | undefined>(undefined);
  useEffect(() => { setValue(new URLSearchParams(window.location.search).get(name)); }, [name]);
  return value;
}

/** What the account pages may offer (GET /auth/options). `options` is null while loading or when it couldn't be read;
 *  the pages then offer the email forms anyway, since the backend decides every request. */
export function useAuthOptions(): { options: AuthOptions | null; failed: boolean } {
  const [state, setState] = useState<{ options: AuthOptions | null; failed: boolean }>({ options: null, failed: false });
  useEffect(() => {
    let live = true;
    loadAuthOptions().then((options) => { if (live) setState({ options, failed: false }); })
      .catch(() => { if (live) setState({ options: null, failed: true }); });
    return () => { live = false; };
  }, []);
  return state;
}

/** Where to go once signed in: the requested `next` page when this account can use it, otherwise "/", which shows the
 *  account's own dashboard (Organisation Dashboard, Super Admin Dashboard or the content workspace). The role comes from
 *  the server's answer; this only routes, and the backend authorises every request. */
export function destinationFor(me: Me, next: string | null | undefined): string {
  if (isPendingReview(me)) return APPROVAL_STATUS_PATH;  // an organisation awaiting review: its status, nothing else
  const target = safeNextPath(next, window.location.origin);
  return canOpen(personaOf(me), new URL(target, window.location.origin).pathname, me.permissions) ? target : "/";
}
