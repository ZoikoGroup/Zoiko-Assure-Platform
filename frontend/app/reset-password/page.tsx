"use client";

/* The link in the password reset email (/reset-password?token=...): choose a new password. The server signs the
   account out everywhere and clears any lockout or temporary-password flag (backend app/registration.py). */

import Link from "next/link";
import { useEffect, useState } from "react";
import { ArrowRight, KeyRound, ShieldCheck } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import { PASSWORD_POLICY, authErrorText, confirmError, errorCode, messageFor, newPasswordError } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, PRIMARY, PasswordField, SubmitButton, ViewHeading } from "@/components/auth/fields";
import { useQueryParam } from "@/components/auth/hooks";

export default function ResetPassword() {
  const { me, refresh } = useAuth();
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
    if (raw) window.history.replaceState(null, "", "/reset-password");
  }, [raw]);

  const errors = attempted ? { password: newPasswordError(password, me?.email ?? undefined) ?? server ?? undefined, confirm: confirmError(password, confirm) } : {};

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
      await publicPost("/auth/password-reset/confirm", { token, new_password: password });
      setPassword("");
      setConfirm("");
      setDone(true);
      // Every session of the account was ended, this device's included if it was signed in: check it again.
      if (me) void refresh();
    } catch (err) {
      const code = errorCode(err);
      if (code === "WEAK_PASSWORD" || code === "SAME_PASSWORD") {
        setServer(messageFor(code));
        document.getElementById("new-password")?.focus();
      } else {
        setError({ text: authErrorText(err, "Your password couldn't be reset. Please try again."), expired: code === "TOKEN_INVALID" });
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
        <ViewHeading title="Password reset" />
        <p role="status" className="mt-(--lg-gap-md) text-center text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
          Your password has been changed and every session of your account was signed out. Sign in with your new password.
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
      <ViewHeading title="Choose a new password" subtitle="Your new password replaces the old one and signs you out everywhere." />

      {token === null && (
        <Notice tone="warning" className="mt-(--lg-gap-md)">
          This reset link is incomplete. Open the link from your email again, or <Link href="/forgot-password" className="font-semibold underline">request a new one</Link>.
        </Notice>
      )}
      {error && (
        <Notice tone="error" id="reset-error" className="mt-(--lg-gap-md)">
          {error.text}{error.expired && <> <Link href="/forgot-password" className="font-semibold underline">Request a new link</Link>.</>}
        </Notice>
      )}

      {token !== null && (
        <form onSubmit={submit} method="post" noValidate aria-describedby={error ? "reset-error" : undefined} className="mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
          <PasswordField id="new-password" label="New password" hint={PASSWORD_POLICY} value={password} disabled={busy || !token}
            onChange={(e) => { setPassword(e.target.value); setServer(null); setError(null); }} error={errors.password} />
          <PasswordField id="confirm-password" label="Confirm new password" value={confirm} disabled={busy || !token}
            onChange={(e) => { setConfirm(e.target.value); setError(null); }} error={errors.confirm} />
          <SubmitButton busy={busy} disabled={!token} label="Reset password" busyLabel="Resetting…" icon={ArrowRight} />
        </form>
      )}
      <div className="mt-(--lg-gap-md) flex justify-center">
        <Link href="/login" className={LINK}>Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
