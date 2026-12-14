"use client";

/* The link in an Organisation Admin's enrolment email (/admin-enrolment?token=...): an appointed admin chooses their
   first password. Nobody else ever knew a password for the account; the link works once and expires (security review
   D1, backend app/registration.py confirm_admin_enrolment). No session is started here: the person then signs in. */

import Link from "next/link";
import { useEffect, useState } from "react";
import { ArrowRight, KeyRound, ShieldCheck } from "lucide-react";
import { publicPost } from "@/lib/authApi";
import { PASSWORD_POLICY, authErrorText, confirmError, errorCode, messageFor, newPasswordError } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, PRIMARY, PasswordField, SubmitButton, ViewHeading } from "@/components/auth/fields";
import { useQueryParam } from "@/components/auth/hooks";

export default function AdminEnrolment() {
  const raw = useQueryParam("token");
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [attempted, setAttempted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ text: string; expired?: boolean } | null>(null);
  const [server, setServer] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  // Keep the token out of the address bar (and so out of screenshots and the history) once it has been read.
  useEffect(() => {
    if (raw === undefined) return;
    setToken(raw);
    if (raw) window.history.replaceState(null, "", "/admin-enrolment");
  }, [raw]);

  const errors = attempted ? { password: newPasswordError(password) ?? server ?? undefined, confirm: confirmError(password, confirm) } : {};

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!token || busy) return;
    setAttempted(true);
    setServer(null);
    if (newPasswordError(password) || confirmError(password, confirm)) {
      document.getElementById(newPasswordError(password) ? "new-password" : "confirm-password")?.focus();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await publicPost("/auth/admin-enrolment/confirm", { token, new_password: password });
      setPassword("");
      setConfirm("");
      setDone(true);
    } catch (err) {
      const code = errorCode(err);
      if (code === "WEAK_PASSWORD" || code === "SAME_PASSWORD") {
        setServer(messageFor(code));
        document.getElementById("new-password")?.focus();
      } else {
        setError({ text: authErrorText(err, "Your account couldn't be set up. Please try again."), expired: code === "TOKEN_INVALID" });
      }
    } finally {
      setBusy(false);
    }
  };

  if (done) {
    return (
      <AuthLayout logo={false}>
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-emerald-50 text-emerald-700">
          <ShieldCheck size={28} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title="Your account is ready" />
        <p role="status" className="mt-(--lg-gap-md) text-center text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
          Your password has been set. Sign in with your email address and the password you just chose.
        </p>
        <Link href="/login" className={`${PRIMARY} mt-(--lg-gap-md)`}>Sign in<ArrowRight size={21} strokeWidth={2.25} aria-hidden /></Link>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout logo={false}>
      <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-brand-50 text-[#b05d12]">
        <KeyRound size={26} strokeWidth={1.75} aria-hidden />
      </div>
      <ViewHeading title="Set up your account" subtitle="You have been appointed an Organisation Admin. Choose the password you will sign in with." />

      {token === null && (
        <Notice tone="warning" className="mt-(--lg-gap-md)">
          This enrolment link is incomplete. Open the link from your email again, or use <Link href="/forgot-password" className="font-semibold underline">Forgot password</Link> with
          the address it was sent to.
        </Notice>
      )}
      {error && (
        <Notice tone="error" id="enrolment-error" className="mt-(--lg-gap-md)">
          {error.text}{error.expired && <> If the link has expired or was already used, use <Link href="/forgot-password" className="font-semibold underline">Forgot password</Link> with
          the address it was sent to.</>}
        </Notice>
      )}

      {token !== null && (
        <form onSubmit={submit} method="post" noValidate aria-describedby={error ? "enrolment-error" : undefined} className="mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
          <PasswordField id="new-password" label="Password" hint={PASSWORD_POLICY} value={password} disabled={busy || !token}
            onChange={(e) => { setPassword(e.target.value); setServer(null); setError(null); }} error={errors.password} />
          <PasswordField id="confirm-password" label="Confirm password" value={confirm} disabled={busy || !token}
            onChange={(e) => { setConfirm(e.target.value); setError(null); }} error={errors.confirm} />
          <SubmitButton busy={busy} disabled={!token} label="Set password" busyLabel="Setting up…" icon={ArrowRight} />
        </form>
      )}
      <div className="mt-(--lg-gap-md) flex justify-center">
        <Link href="/login" className={LINK}>Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
