"use client";

/* Email and password sign-in, used by /login and, after a registrant verifies their email, by /verify-email.
   POST /auth/login answers one of:
     - a session for an existing account: ActorProvider holds it and the page moves on to the dashboard;
     - for a verified registration that has no account yet, the one-time onboarding hand-off: kept in this tab and
       /onboarding opens (Register -> Verify email -> Onboarding -> Dashboard);
     - 403 EMAIL_NOT_VERIFIED (only after the right password): the address must be verified first, and a new link can be
       sent from here;
     - the generic refusal for a wrong password, an unknown address or a locked account (they read the same, FA-31). */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { ArrowRight, Mail } from "lucide-react";
import { ApiError } from "@/lib/api";
import { useAuth, type Me } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import { authErrorText, clearPendingLink, emailError, errorCode, messageFor, saveOnboarding, type PendingLink } from "@/lib/authFlow";
import { Notice, ORANGE_LINK, PasswordField, SubmitButton, TextField } from "./fields";

/** sessionStorage: the email typed here, offered by /forgot-password (never put in an address). */
export const RESET_EMAIL_KEY = "za-reset-email";

/** A wrong password or unknown account (401) and a locked account (423) read the same: only an existing account can be
 *  locked, so naming the lockout would confirm the account exists (audit FA-31). */
const CREDENTIALS_REFUSED = "Unable to sign in with the provided credentials. Please check your details or contact your administrator.";

function signInError(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401 || e.status === 423) return CREDENTIALS_REFUSED;
    if (e.status === 422) return "Enter a valid work email address and your password.";
    if (e.status === 403 && !errorCode(e)) return "Sign-in is disabled because your organisation's access is suspended. Contact your administrator.";
  }
  return authErrorText(e, "Sign-in didn't complete. Please try again.");
}

export function SignInForm({ initialEmail = "", fixedEmail, focusPassword = false, pendingLink, onLinkCleared, onAlert, onSignedIn,
  submitLabel = "Log in", busyLabel = "Logging in…" }: {
  initialEmail?: string; fixedEmail?: string; focusPassword?: boolean; pendingLink?: PendingLink | null; onLinkCleared?: () => void;
  /** Whether a message is showing (sign-in hides its repeated logo meanwhile, so the card keeps fitting the viewport). */
  onAlert?: (shown: boolean) => void;
  onSignedIn?: (me: Me) => void; submitLabel?: string; busyLabel?: string;
}) {
  const { login } = useAuth();
  const router = useRouter();
  const [email, setEmail] = useState(fixedEmail ?? initialEmail);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [unverified, setUnverified] = useState(false);
  const [resend, setResend] = useState<"idle" | "sending" | "sent" | string>("idle");
  const [attempted, setAttempted] = useState(false);
  // The page is prerendered, so the form is on screen before React attaches its submit handler. Until then the button
  // stays disabled (a disabled default button also blocks Enter), so the browser can never submit the form natively.
  const [interactive, setInteractive] = useState(false);
  const submitting = useRef(false);  // blocks a second submit in the same tick, before `busy` disables the button
  const emailRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);

  useEffect(() => setInteractive(true), []);
  useEffect(() => { if (focusPassword) passwordRef.current?.focus(); }, [focusPassword]);
  useEffect(() => { onAlert?.(!!error || unverified); }, [error, unverified, onAlert]);

  const errors = attempted ? { email: emailError(email), password: password ? undefined : "Enter your password." } : {};

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitting.current) return;
    setAttempted(true);
    const invalid = emailError(email) ? emailRef : !password ? passwordRef : null;
    if (invalid) { invalid.current?.focus(); return; }
    submitting.current = true;
    setBusy(true);
    setError(null);
    setUnverified(false);
    setResend("idle");
    try {
      const r = await login(email.trim(), password, pendingLink ? { linkTicket: pendingLink.ticket } : undefined);
      if (r.kind === "onboarding") {
        saveOnboarding(r.handoff);
        router.push("/onboarding");  // stay busy until the next page opens
        return;
      }
      if (pendingLink) { clearPendingLink(); onLinkCleared?.(); }
      onSignedIn?.(r.me);  // the page navigates once ActorProvider holds the account; stay busy until it does
    } catch (err) {
      const code = errorCode(err);
      if (code === "EMAIL_NOT_VERIFIED") setUnverified(true);
      else {
        if (code === "LINK_INVALID") { clearPendingLink(); onLinkCleared?.(); }
        setError(signInError(err));
      }
      setPassword("");
      submitting.current = false;
      setBusy(false);
    }
  };

  const sendLink = async () => {
    if (resend === "sending") return;
    setResend("sending");
    try {
      await publicPost("/auth/register/resend", { email: email.trim() });
      setResend("sent");
    } catch (e) {
      setResend(authErrorText(e, "A new link couldn't be sent. Please try again."));
    }
  };

  const fixed = fixedEmail !== undefined;
  return (
    <>
      {error && <Notice tone="error" id="signin-error">{error}</Notice>}
      {unverified && (
        <Notice tone="warning" id="signin-error">
          <p>{messageFor("EMAIL_NOT_VERIFIED")}</p>
          {resend === "sent" ? (
            <p className="mt-1 font-medium">We&apos;ve sent a new verification link to {email.trim()}. It expires in 24 hours.</p>
          ) : (
            <>
              <button type="button" onClick={() => void sendLink()} disabled={resend === "sending"} className={`${ORANGE_LINK} mt-1 font-semibold md:text-[13px]`}>
                {resend === "sending" ? "Sending…" : "Send a new verification link"}
              </button>
              {resend !== "idle" && resend !== "sending" && <p className="mt-1 text-red-800">{resend}</p>}
            </>
          )}
        </Notice>
      )}

      <form onSubmit={submit} method="post" noValidate aria-describedby={error || unverified ? "signin-error" : undefined} className="grid gap-(--lg-gap-sm)">
        <TextField id="email" label="Work email address" icon={Mail} type="email" autoComplete="username" placeholder="name@company.com"
          value={email} onChange={(e) => { setEmail(e.target.value); setError(null); setUnverified(false); }}
          error={errors.email} disabled={busy} readOnly={fixed} inputRef={emailRef} />
        <PasswordField id="password" label="Password" autoComplete="current-password" placeholder="Enter your password"
          value={password} onChange={(e) => { setPassword(e.target.value); setError(null); }} error={errors.password} disabled={busy} inputRef={passwordRef}
          after={!fixed && (
            <Link href="/forgot-password" onClick={() => { try { sessionStorage.setItem(RESET_EMAIL_KEY, email.trim()); } catch {} }}
              className={`${ORANGE_LINK} shrink-0`} aria-disabled={busy}>Forgot password?</Link>
          )} />
        <SubmitButton busy={busy} disabled={!interactive} label={submitLabel} busyLabel={busyLabel} icon={ArrowRight} />
      </form>
    </>
  );
}
