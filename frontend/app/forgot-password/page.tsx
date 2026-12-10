"use client";

/* Forgot password: emails a single-use reset link (30 minutes) to an organisation account with this address
   (backend app/registration.py). The answer is the same whether or not an account exists, so the page never reveals
   who has one. Zoiko platform accounts are recovered by an operator, not by email. */

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ArrowLeft, Mail, MailCheck, Send } from "lucide-react";
import { publicPost } from "@/lib/authApi";
import { authErrorText, emailError } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, SubmitButton, TextField, ViewHeading } from "@/components/auth/fields";
import { RESET_EMAIL_KEY } from "@/components/auth/SignInForm";
import { useAuthOptions } from "@/components/auth/hooks";

export default function ForgotPassword() {
  const { options } = useAuthOptions();
  const [email, setEmail] = useState("");
  const [attempted, setAttempted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sentTo, setSentTo] = useState<string | null>(null);
  // The page is prerendered: until React has attached the submit handler the button stays disabled, so the browser never
  // submits the form natively (as on sign-in).
  const [interactive, setInteractive] = useState(false);
  const emailRef = useRef<HTMLInputElement>(null);

  // "Forgot password?" on sign-in passes the email typed there (this tab only, never in the address).
  useEffect(() => {
    try {
      const v = sessionStorage.getItem(RESET_EMAIL_KEY);
      sessionStorage.removeItem(RESET_EMAIL_KEY);
      if (v) setEmail(v);
    } catch {}
    emailRef.current?.focus();
    setInteractive(true);
  }, []);

  const unavailable = options !== null && !options.password_reset;
  const fieldError = attempted ? emailError(email) : undefined;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy || unavailable) return;
    setAttempted(true);
    if (emailError(email)) { emailRef.current?.focus(); return; }
    setBusy(true);
    setError(null);
    try {
      await publicPost("/auth/password-reset/request", { email: email.trim() });
      setSentTo(email.trim());
    } catch (err) {
      setError(authErrorText(err, "The reset link couldn't be requested. Please try again."));
    } finally {
      setBusy(false);
    }
  };

  if (sentTo) {
    return (
      <AuthLayout logo={false}>
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-brand-50 text-[#b05d12]">
          <MailCheck size={28} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title="Check your inbox" />
        <div role="status" className="mt-(--lg-gap-md) grid gap-2 text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
          <p>If an account exists for <strong className="font-semibold text-navy-900">{sentTo}</strong>, we&apos;ve sent it a link to reset the password. The link works once and expires in 30 minutes.</p>
          <p className="text-slate-600">Didn&apos;t get it? Check your spam folder, or contact your organisation&apos;s administrator.</p>
        </div>
        {options?.development_outbox && (
          <Notice tone="info" className="mt-(--lg-gap-sm)">
            Development environment: emails aren&apos;t sent. Open the newest file in <span className="mono">backend/var/mail-outbox</span> to find the link.
          </Notice>
        )}
        <div className="mt-(--lg-gap-md) flex flex-wrap items-center justify-between gap-2">
          <button type="button" onClick={() => setSentTo(null)} className={LINK}>Use a different email</button>
          <Link href="/login" className={LINK}><ArrowLeft size={15} aria-hidden />Back to sign in</Link>
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout logo={false}>
      <ViewHeading title="Forgot your password?" subtitle="Enter your work email and we'll send you a link to reset it." />
      {unavailable && (
        <Notice tone="warning" className="mt-(--lg-gap-md)">
          Password reset by email isn&apos;t available right now. Contact your organisation&apos;s administrator to regain access.
        </Notice>
      )}
      {error && <Notice tone="error" id="reset-error" className="mt-(--lg-gap-md)">{error}</Notice>}
      <form onSubmit={submit} method="post" noValidate aria-describedby={error ? "reset-error" : undefined} className="mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
        <TextField id="reset-email" label="Work email address" icon={Mail} type="email" autoComplete="username" placeholder="name@company.com"
          value={email} onChange={(e) => { setEmail(e.target.value); setError(null); }} error={fieldError} disabled={busy || unavailable} inputRef={emailRef} maxLength={200} />
        <SubmitButton busy={busy} disabled={unavailable || !interactive} label="Send reset link" busyLabel="Sending…" icon={Send} />
      </form>
      <div className="mt-(--lg-gap-md) flex justify-center">
        <Link href="/login" className={LINK}><ArrowLeft size={15} aria-hidden />Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
