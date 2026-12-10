"use client";

/* Where the backend sends the browser back after Microsoft, Google, Apple or Company SSO (app/federation.py callback):
   /login/sso?handoff=... (or ?error=...). The one-time handoff is exchanged, with the random value this tab kept when
   it started the sign-in, for the outcome:
     a session (an account already uses this identity) -> its dashboard;
     onboarding (a new person whose provider vouched for their email address) -> /onboarding, which creates their
       organisation and account (a provider that didn't vouch for it registers nobody: refused, SSO_EMAIL_UNVERIFIED);
     link required (the email already has an account) -> sign in with that account's password to connect it;
     refused -> why. */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { ArrowLeft, Loader2 } from "lucide-react";
import { useAuth, type IssuedSession } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import {
  authErrorText, clearSsoBinding, isOnboardingHandoff, messageFor, readSsoBinding, saveOnboarding, savePendingLink, type OnboardingHandoff,
} from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, ViewHeading } from "@/components/auth/fields";
import { destinationFor } from "@/components/auth/hooks";

type Exchange =
  | (IssuedSession & { next?: string | null })
  | OnboardingHandoff
  | { link_required: true; email: string; provider: string; provider_label: string; link_ticket: string };

/* A handoff works once. React runs a page's effects twice in development (StrictMode), so the exchange for a handoff is
   made once per page load and both runs share its answer. */
const exchanges = new Map<string, Promise<Exchange>>();

type State = { kind: "working" } | { kind: "failed"; message: string };

export default function SsoLanding() {
  const { startSession } = useAuth();
  const router = useRouter();
  const [state, setState] = useState<State>({ kind: "working" });

  useEffect(() => {
    let live = true;
    const q = new URLSearchParams(window.location.search);
    const handoff = q.get("handoff");
    const binding = readSsoBinding();
    const fail = (message: string) => {
      if (!live) return;
      clearSsoBinding();
      window.history.replaceState(null, "", "/login/sso");
      setState({ kind: "failed", message });
    };
    if (!handoff) { fail(messageFor(q.get("error")) ?? messageFor("SSO_STATE_INVALID")!); return () => { live = false; }; }
    if (!binding) { fail(messageFor("SSO_HANDOFF_INVALID")!); return () => { live = false; }; }

    let pending = exchanges.get(handoff);
    if (!pending) {
      pending = publicPost<Exchange>("/auth/sso/exchange", { handoff, binding });
      exchanges.set(handoff, pending);
    }
    pending.then((r) => {
      if (!live) return;
      clearSsoBinding();
      if ("token" in r && typeof r.token === "string") {
        const me = startSession(r);
        router.replace(destinationFor(me, r.next ?? null));
      } else if (isOnboardingHandoff(r)) {
        saveOnboarding(r);
        router.replace("/onboarding");
      } else if ("link_required" in r && r.link_required) {
        savePendingLink({ ticket: r.link_ticket, email: r.email, provider_label: r.provider_label });
        router.replace("/login");
      } else {
        fail(messageFor("SSO_HANDOFF_INVALID")!);
      }
    }).catch((e: unknown) => fail(authErrorText(e, "Sign-in with the provider didn't complete. Please try again.")));
    return () => { live = false; };
  }, [router, startSession]);

  if (state.kind === "failed") {
    return (
      <AuthLayout logo={false}>
        <ViewHeading title="Sign-in didn't complete" />
        <Notice tone="error" className="mt-(--lg-gap-md)">{state.message}</Notice>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link href="/login" className={LINK}><ArrowLeft size={15} aria-hidden />Back to sign in</Link>
          <Link href="/register" className={LINK}>Create an account</Link>
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout logo={false}>
      <div role="status" className="flex flex-col items-center gap-3 py-10 text-center">
        <Loader2 size={28} aria-hidden className="text-navy-700 motion-safe:animate-spin" />
        <p className="text-[15px] font-medium text-navy-900">Signing you in…</p>
      </div>
    </AuthLayout>
  );
}
