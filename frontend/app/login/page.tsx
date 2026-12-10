"use client";

/* Sign in (existing users): Sign in -> Dashboard. New users register first (/register, the default for a device that
   has never signed in, lib/actor.tsx); a registrant who has verified their email signs in here and continues to
   onboarding. Microsoft, Google, Apple and Company SSO sign in through app/login/sso. */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Link2 } from "lucide-react";
import { API } from "@/lib/api";
import { SESSION_ENDED_KEY, useAuth } from "@/lib/actor";
import { SIGNIN_EMAIL_KEY, clearPendingLink, readPendingLink, type PendingLink } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { Divider, Notice, ORANGE_LINK, ViewHeading } from "@/components/auth/fields";
import { SignInForm } from "@/components/auth/SignInForm";
import { SsoButtons } from "@/components/auth/SsoButtons";
import { destinationFor, useAuthOptions, useQueryParam } from "@/components/auth/hooks";

/* Development only. The demo account list (names and roles of the seeded accounts, never a password) is requested only
   by a development build (`next dev`) that also opts in with NEXT_PUBLIC_ZA_DEMO_MODE=1; a production build never shows
   it or calls /auth/demo-accounts, whatever its environment says. The backend refuses the list too unless it runs with
   ZA_DEMO_MODE=1 and ZA_ENVIRONMENT=development or test (app/auth.py demo_list_enabled). */
const DEMO_LIST = process.env.NEXT_PUBLIC_ZA_DEMO_MODE === "1" && process.env.NODE_ENV !== "production";

type Demo = { accounts: { email: string; display_name: string; roles: string[] }[] };

export default function Login() {
  const { me, ready } = useAuth();
  const router = useRouter();
  const next = useQueryParam("next");
  const { options } = useAuthOptions();
  // The server ended the session that brought this tab here (lib/actor.tsx): said once, then forgotten (H15).
  const [ended, setEnded] = useState(false);
  // A federated identity waiting to be connected to an existing account (app/login/sso, LINK_REQUIRED).
  const [link, setLink] = useState<PendingLink | null>(null);
  const [alert, setAlert] = useState(false);
  const [demo, setDemo] = useState<Demo | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  // The address a just-verified registrant registered with (app/verify-email), filled in once.
  const [verified, setVerified] = useState<string | null>(null);

  useEffect(() => {
    try { if (sessionStorage.getItem(SESSION_ENDED_KEY)) { setEnded(true); sessionStorage.removeItem(SESSION_ENDED_KEY); } } catch {}
    try { const v = sessionStorage.getItem(SIGNIN_EMAIL_KEY); if (v) { setVerified(v); sessionStorage.removeItem(SIGNIN_EMAIL_KEY); } } catch {}
    setLink(readPendingLink());
  }, []);
  // Signed in (including just now): leave for the account's destination. A temporary password is handled by the app
  // shell, which shows the forced password change before any page.
  useEffect(() => { if (ready && me && next !== undefined) router.replace(destinationFor(me, next)); }, [ready, me, next, router]);
  useEffect(() => {
    if (!DEMO_LIST) return;
    fetch(`${API}/auth/demo-accounts`).then((r) => (r.ok ? r.json() : null)).then(setDemo).catch(() => {});
  }, []);

  const cancelLink = () => { clearPendingLink(); setLink(null); };

  const demoList = DEMO_LIST && demo && demo.accounts.length > 0 && (
    <div className="mt-4 rounded-xl border border-dashed border-amber-300 bg-white p-3">
      <div className="mb-1.5 px-1 text-[11px] font-semibold uppercase tracking-wide text-amber-800">Development only · demo accounts</div>
      <ul className="scroll-thin grid max-h-52 gap-px overflow-y-auto">
        {demo.accounts.map((a) => (
          <li key={a.email}>
            <button type="button" onClick={() => setPicked(a.email)}
              className={`flex w-full min-w-0 items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-[12px] hover:bg-slate-50 ${picked === a.email ? "bg-navy-50" : ""}`}>
              <span className="truncate text-slate-800">{a.display_name}</span>
              <span className="mono max-w-[45%] shrink-0 truncate text-[11px] text-slate-600">{a.roles.join(",")}</span>
            </button>
          </li>
        ))}
      </ul>
      <p className="mt-1.5 px-1 text-[11px] text-slate-500">Shown only in a development build with NEXT_PUBLIC_ZA_DEMO_MODE=1 and an API with ZA_DEMO_MODE=1. Use the locally configured demo password.</p>
    </div>
  );

  return (
    <AuthLayout fit tab="login" next={next} logo={!alert && !link && !ended} below={demoList}>
      <ViewHeading title="Welcome back!" subtitle="Sign in to your Zoiko Assure account." />

      {link ? (
        <Notice tone="info" className="mt-(--lg-gap-md) mb-(--lg-gap-sm)">
          <p className="flex items-center gap-1.5 font-semibold text-navy-900"><Link2 size={14} aria-hidden />Connect {link.provider_label} to your account</p>
          <p className="mt-0.5">An account already exists for {link.email}. Sign in with its password once to connect {link.provider_label} sign-in to it. No second account is created.</p>
          <button type="button" onClick={cancelLink} className={`${ORANGE_LINK} mt-1 md:text-[13px]`}>Don&apos;t connect</button>
        </Notice>
      ) : (
        <>
          <div className="mt-(--lg-gap-md)"><SsoButtons providers={options?.providers ?? null} next={next} /></div>
          <Divider>or sign in with email</Divider>
        </>
      )}

      {ended && !alert && (
        <Notice tone="info">Your session has ended, so you were signed out. Sign in again to continue where you left off.</Notice>
      )}

      <SignInForm key={picked ?? link?.email ?? verified ?? "signin"} initialEmail={picked ?? link?.email ?? verified ?? ""} focusPassword={!!picked || !!link || !!verified}
        pendingLink={link} onLinkCleared={() => setLink(null)} onAlert={setAlert} />

      <p className="mt-(--lg-gap-sm) text-center text-[14px] leading-[1.4] text-slate-600 md:text-(length:--lg-text)">
        New to Zoiko Assure?{" "}
        <Link href={next ? `/register?next=${encodeURIComponent(next)}` : "/register"} className={`${ORANGE_LINK} font-semibold`}>Create an account</Link>
      </p>
    </AuthLayout>
  );
}
