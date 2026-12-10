"use client";

/* The link in the verification email (/verify-email?token=...). Verifying is an explicit step (a button), so a mail
   scanner that opens links doesn't use up the single-use link before its owner does. It also takes the password the
   registration was made with: the link shows only that the mailbox's owner opened it, and someone else may have
   registered their address with a password of their own (backend verify_email). A wrong password leaves the link
   working, so the person can try again. Verifying completes a registration
   (backend app/registration.py): the organisation is created with status PENDING_REVIEW and the account becomes its
   Organisation Admin. No session is started: the success screen says the organisation awaits review and leads to
   sign-in. A registration that began with a provider (or has no organisation details) continues through sign-in to
   onboarding instead. */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { ArrowRight, Building2, MailCheck, ShieldCheck } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import { SIGNIN_EMAIL_KEY, authErrorText, errorCode, messageFor, type RegistrationView, type VerifyResult } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, ORANGE_LINK, PRIMARY, PasswordField, PendingChip, StepIndicator, SubmitButton, ViewHeading } from "@/components/auth/fields";
import { SignInForm } from "@/components/auth/SignInForm";
import { SsoButtons } from "@/components/auth/SsoButtons";
import { useAuthOptions, useQueryParam } from "@/components/auth/hooks";

type State =
  | { kind: "ready" } | { kind: "busy" }
  | { kind: "registered"; email: string; organisation: string }
  | { kind: "verified"; reg: RegistrationView }
  | { kind: "failed"; message: string; code: string | null };

/** Refusals after which the link still works: the password is corrected (or the lock runs out) and verifying retried. */
const PASSWORD_REFUSALS = new Set(["PASSWORD_REQUIRED", "PASSWORD_MISMATCH", "REGISTRATION_LOCKED"]);

export default function VerifyEmail() {
  const { me, ready } = useAuth();
  const router = useRouter();
  const token = useQueryParam("token");
  const { options } = useAuthOptions();
  const [state, setState] = useState<State>({ kind: "ready" });
  const [password, setPassword] = useState("");
  const [passwordError, setPasswordError] = useState<string | undefined>(undefined);
  const passwordRef = useRef<HTMLInputElement>(null);

  useEffect(() => { if (ready && me) router.replace("/"); }, [ready, me, router]);

  const verify = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!token || state.kind === "busy") return;
    if (!password) {
      setPasswordError(messageFor("PASSWORD_REQUIRED") ?? undefined);
      passwordRef.current?.focus();
      return;
    }
    setState({ kind: "busy" });
    setPasswordError(undefined);
    try {
      const r = await publicPost<VerifyResult>("/auth/register/verify", { token, password });
      if (r.status === "REGISTERED") setState({ kind: "registered", email: r.email, organisation: r.organisation.name });
      else setState({ kind: "verified", reg: r });
    } catch (err) {
      const code = errorCode(err);
      if (code && PASSWORD_REFUSALS.has(code)) {
        // The link still works (and stays in the address bar): the person corrects the password and tries again.
        setState({ kind: "ready" });
        setPassword("");
        setPasswordError(authErrorText(err, "Your email couldn't be verified. Please try again."));
        window.setTimeout(() => passwordRef.current?.focus(), 0);
        return;
      }
      setState({ kind: "failed", code, message: authErrorText(err, "Your email couldn't be verified. Please try again.") });
    }
    // The link has done its work (or can't): keep it out of the address bar and the history.
    window.history.replaceState(null, "", "/verify-email");
  };

  if (state.kind === "registered") {
    const toSignIn = () => { try { sessionStorage.setItem(SIGNIN_EMAIL_KEY, state.email); } catch {} };
    return (
      <AuthLayout logo={false}>
        <StepIndicator current={3} />
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-emerald-50 text-emerald-700">
          <ShieldCheck size={28} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title="Email verified" subtitle="Your account and organisation have been created." />
        <div role="status" className="mt-(--lg-gap-md) rounded-xl border border-slate-200 bg-slate-50/70 p-4">
          <div className="flex items-start gap-3">
            <span aria-hidden className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg bg-white text-navy-700 ring-1 ring-slate-200"><Building2 size={18} /></span>
            <div className="min-w-0 flex-1">
              <p className="text-[12px] font-semibold uppercase tracking-[0.08em] text-slate-500">Organisation</p>
              <p className="break-words text-[15px] font-semibold leading-5 text-navy-950">{state.organisation}</p>
              <p className="mt-2"><PendingChip /></p>
            </div>
          </div>
          <p className="mt-3 text-[13.5px] leading-[1.5] text-slate-700">
            You&apos;re its Organisation Admin. The Zoiko Assure team reviews every new organisation before its compliance
            workspace opens, and we&apos;ll email <strong className="break-all font-semibold text-navy-900">{state.email}</strong> when
            it&apos;s approved. You can sign in at any time to check the review status.
          </p>
        </div>
        <Link href="/login" onClick={toSignIn} className={`${PRIMARY} mt-(--lg-gap-md)`}>
          Continue to sign in<ArrowRight size={21} strokeWidth={2.25} aria-hidden />
        </Link>
      </AuthLayout>
    );
  }

  if (state.kind === "verified") {
    const { reg } = state;
    const provider = reg.method === "provider";
    const label = options?.providers.find((p) => p.id === reg.provider)?.label ?? "your provider";
    return (
      <AuthLayout logo={false}>
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-emerald-50 text-emerald-700">
          <ShieldCheck size={28} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title="Email verified" subtitle={provider
          ? <>Continue with {label} to register your organisation.</>
          : <>Sign in with the password you chose to register your organisation.</>} />
        <div role="status" className="sr-only">Your email address {reg.email} is verified.</div>
        <div className="mt-(--lg-gap-md)">
          {provider
            ? <SsoButtons providers={options?.providers ?? null} only={reg.provider} />
            : <SignInForm fixedEmail={reg.email} focusPassword submitLabel="Continue" busyLabel="Continuing…" />}
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout logo={false}>
      <StepIndicator current={2} />
      <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-brand-50 text-[#b05d12]">
        <MailCheck size={28} strokeWidth={1.75} aria-hidden />
      </div>
      <ViewHeading title="Verify your email address" subtitle="Confirm that this email address is yours to finish registering." />

      {token === null && (
        <Notice tone="warning" className="mt-(--lg-gap-md)">
          This verification link is incomplete. Open the link from your email again, or{" "}
          <Link href="/register" className="font-semibold underline">register</Link> to get a new one.
        </Notice>
      )}
      {state.kind === "failed" && (
        <Notice tone="error" className="mt-(--lg-gap-md)">
          <p>{state.message}</p>
          {state.code === "TOKEN_INVALID" && (
            <p className="mt-1">If you&apos;ve already verified your email, sign in. If the link expired, sign in with the password you chose and you&apos;ll be offered a new link.</p>
          )}
        </Notice>
      )}

      {token && state.kind !== "failed" && (
        <form onSubmit={verify} method="post" noValidate className="mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
          <PasswordField id="password" label="Password" autoComplete="current-password" placeholder="Enter your password"
            hint="The password you chose when you registered. It confirms that this registration is yours."
            value={password} onChange={(e) => { setPassword(e.target.value); setPasswordError(undefined); }}
            error={passwordError} disabled={state.kind === "busy"} inputRef={passwordRef} />
          <SubmitButton busy={state.kind === "busy"} label="Verify my email address" busyLabel="Verifying…" />
        </form>
      )}

      <div className="mt-(--lg-gap-md) flex flex-wrap items-center justify-between gap-2">
        <Link href="/register" className={LINK}>Register</Link>
        <Link href="/login" className={`${ORANGE_LINK} font-semibold`}>Sign in</Link>
      </div>
    </AuthLayout>
  );
}
