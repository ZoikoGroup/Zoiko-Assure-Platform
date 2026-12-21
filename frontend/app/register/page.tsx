"use client";

/* Registration, the first step for every new user (backend app/registration.py):
     1. Account       name, work email, password (twice), Terms of Service and Privacy Policy
     2. Organisation  name, website (optional), country, industry, size, business phone and address (optional)
     3. Verify email  POST /auth/register sends a single-use link; opening it creates the organisation (PENDING_REVIEW)
                      and the account, Organisation Admin of it (/verify-email)
     4. Review        the Zoiko Assure team approves the organisation before its workspace opens (/approval-status)
   Both steps are checked here for early feedback and again by the server, which decides. POST /auth/register always
   answers the same way, whether or not the address already has an account (that address's owner is emailed sign-in help
   instead), so the page never reveals who is registered. Nothing is created until the address is verified. */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, Building2, Factory, Globe, Mail, MailCheck, MapPin, Phone, User, Users } from "lucide-react";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import {
  EMPTY_ORGANISATION, INDUSTRIES, ORGANISATION_SIZES, PASSWORD_POLICY, accountErrors, authErrorText, countryOptions, errorCode, messageFor,
  organisationErrors, registrationBody, type AccountForm, type OrganisationForm,
} from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import {
  Checkbox, Divider, LINK, Notice, ORANGE_LINK, PasswordField, SECONDARY, SelectField, StepIndicator, SubmitButton, TextField, ViewHeading,
} from "@/components/auth/fields";
import { SsoButtons } from "@/components/auth/SsoButtons";
import { destinationFor, useAuthOptions, useQueryParam } from "@/components/auth/hooks";

type Step = "account" | "organisation";
type AccountField = keyof AccountForm;
type OrganisationField = keyof OrganisationForm;
const ACCOUNT_ORDER: AccountField[] = ["display_name", "email", "password", "confirm", "accept_terms", "accept_privacy"];
const ORGANISATION_ORDER: OrganisationField[] = ["name", "website", "country", "industry", "size", "phone", "address"];
const accountId = (f: AccountField) => `reg-${f.replace(/_/g, "-")}`;
const organisationId = (f: OrganisationField) => `org-${f}`;

/** Wording for a field the server's own validation refused (a 422 listing fields) when the page's checks passed. */
const SERVER_ACCOUNT: Partial<Record<AccountField, string>> = {
  display_name: "Enter your full name on one line (2–120 characters).",
  email: "Enter a valid email address, such as name@company.com.",
  password: "Use at least 10 characters, with upper- and lower-case letters and a digit.",
};
const SERVER_ORGANISATION: Partial<Record<OrganisationField, string>> = {
  name: "Enter your organisation's name on one line (2–200 characters).",
  website: "Enter a web address such as https://example.com, or leave it blank.",
  country: "Choose the country where your organisation is registered.",
  industry: "Choose your industry.",
  size: "Choose your organisation's size.",
  phone: "Enter a phone number with its country code, such as +44 20 7946 0000.",
  address: "Write the address on one line (at most 300 characters).",
};

const EMPTY_ACCOUNT: AccountForm = { display_name: "", email: "", password: "", confirm: "", accept_terms: false, accept_privacy: false };

export default function Register() {
  const { me, ready } = useAuth();
  const router = useRouter();
  const next = useQueryParam("next");
  const { options } = useAuthOptions();
  const [step, setStep] = useState<Step>("account");
  const [account, setAccount] = useState<AccountForm>(EMPTY_ACCOUNT);
  const [organisation, setOrganisation] = useState<OrganisationForm>(EMPTY_ORGANISATION);
  const [attempted, setAttempted] = useState({ account: false, organisation: false });
  const [serverAccount, setServerAccount] = useState<Partial<Record<AccountField, string>>>({});
  const [serverOrganisation, setServerOrganisation] = useState<Partial<Record<OrganisationField, string>>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [interactive, setInteractive] = useState(false);
  const submitting = useRef(false);
  const heading = useRef<HTMLDivElement>(null);
  const countries = useMemo(() => countryOptions(typeof navigator === "undefined" ? "en" : navigator.language || "en"), []);

  useEffect(() => setInteractive(true), []);
  // Already signed in (in another tab, say): there is nothing to register. The account goes where sign-in would send it,
  // so a `?next=` deep link that brought it here is kept when it may open it (T5; components/auth/hooks.ts).
  useEffect(() => { if (ready && me && next !== undefined) router.replace(destinationFor(me, next)); }, [ready, me, next, router]);

  const closed = options !== null && !options.self_registration;
  const ssoOffered = !!options?.providers.some((p) => p.enabled);
  const aErrors = { ...(attempted.account ? accountErrors(account) : {}), ...serverAccount };
  const oErrors = { ...(attempted.organisation ? organisationErrors(organisation) : {}), ...serverOrganisation };

  const setA = <K extends AccountField>(key: K, value: AccountForm[K]) => {
    setAccount((f) => ({ ...f, [key]: value }));
    setServerAccount((s) => { const { [key]: _, ...rest } = s; return rest; });
    setError(null);
  };
  const setO = <K extends OrganisationField>(key: K, value: OrganisationForm[K]) => {
    setOrganisation((f) => ({ ...f, [key]: value }));
    setServerOrganisation((s) => { const { [key]: _, ...rest } = s; return rest; });
    setError(null);
  };
  const aText = (key: "display_name" | "email" | "password" | "confirm") => ({
    id: accountId(key), value: account[key], disabled: busy || closed,
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setA(key, e.target.value), error: aErrors[key],
  });
  const oText = (key: "name" | "website" | "phone" | "address") => ({
    id: organisationId(key), value: organisation[key], disabled: busy || closed,
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setO(key, e.target.value), error: oErrors[key],
  });
  const oSelect = (key: "country" | "industry" | "size") => ({
    id: organisationId(key), value: organisation[key], disabled: busy || closed,
    onChange: (e: React.ChangeEvent<HTMLSelectElement>) => setO(key, e.target.value), error: oErrors[key],
  });

  // A new step's heading takes focus, so a screen reader starts reading the step and the keyboard starts at its top.
  const goTo = (s: Step) => { setStep(s); setError(null); requestAnimationFrame(() => heading.current?.focus()); };
  const focusLater = (id: string) => requestAnimationFrame(() => document.getElementById(id)?.focus());

  const continueToOrganisation = (e: React.FormEvent) => {
    e.preventDefault();
    if (closed) return;
    setAttempted((a) => ({ ...a, account: true }));
    const errs = accountErrors(account);
    const first = ACCOUNT_ORDER.find((f) => errs[f]);
    if (first) { document.getElementById(accountId(first))?.focus(); return; }
    goTo("organisation");
  };

  /** The server refused part of the registration: show each refusal at its field, on the step that holds it. */
  const showServerErrors = (err: unknown): boolean => {
    const code = errorCode(err);
    const a: Partial<Record<AccountField, string>> = {};
    const o: Partial<Record<OrganisationField, string>> = {};
    if (code === "WEAK_PASSWORD") a.password = messageFor(code)!;
    else if (code === "TERMS_REQUIRED") a.accept_terms = messageFor(code)!;
    else if (code === "PRIVACY_REQUIRED") a.accept_privacy = messageFor(code)!;
    else if (err instanceof ApiError && err.status === 422 && Array.isArray(err.detail)) {
      for (const d of err.detail as { loc?: unknown[] }[]) {
        const loc = (d?.loc ?? []).map(String);
        if (loc[1] === "organisation") {
          const f = loc[2] as OrganisationField | undefined;
          if (f && SERVER_ORGANISATION[f]) o[f] = SERVER_ORGANISATION[f];
        } else {
          const f = loc[1] as AccountField | undefined;
          if (f && SERVER_ACCOUNT[f]) a[f] = SERVER_ACCOUNT[f];
        }
      }
    }
    const firstA = ACCOUNT_ORDER.find((f) => a[f]);
    const firstO = ORGANISATION_ORDER.find((f) => o[f]);
    if (!firstA && !firstO) return false;
    setServerAccount(a);
    setServerOrganisation(o);
    if (firstA) { setStep("account"); focusLater(accountId(firstA)); }
    else if (firstO) focusLater(organisationId(firstO));
    return true;
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitting.current || closed) return;
    setAttempted({ account: true, organisation: true });
    setServerAccount({});
    setServerOrganisation({});
    const aErrs = accountErrors(account);
    if (Object.keys(aErrs).length) { setStep("account"); focusLater(accountId(ACCOUNT_ORDER.find((f) => aErrs[f])!)); return; }
    const oErrs = organisationErrors(organisation);
    const firstO = ORGANISATION_ORDER.find((f) => oErrs[f]);
    if (firstO) { document.getElementById(organisationId(firstO))?.focus(); return; }
    submitting.current = true;
    setBusy(true);
    setError(null);
    try {
      const r = await publicPost<{ status: string; email: string }>("/auth/register", registrationBody(account, organisation));
      setSentTo(r?.email ?? account.email.trim().toLowerCase());
      setAccount((f) => ({ ...f, password: "", confirm: "" }));  // the password is never kept once sent
      setAttempted({ account: false, organisation: false });
    } catch (err) {
      if (!showServerErrors(err)) setError(authErrorText(err, "Registration didn't complete. Please try again."));
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };

  if (sentTo) {
    return (
      <AuthLayout tab="register" next={next} logo={false}>
        <StepIndicator current={2} />
        <CheckInbox email={sentTo} outbox={!!options?.development_outbox}
          onChangeEmail={() => { setSentTo(null); setStep("account"); focusLater(accountId("email")); }} />
      </AuthLayout>
    );
  }

  const signIn = (
    <p className="mt-(--lg-gap-sm) text-center text-[14px] leading-[1.4] text-slate-600 md:text-(length:--lg-text)">
      Already have an account?{" "}
      <Link href={next ? `/login?next=${encodeURIComponent(next)}` : "/login"} className={`${ORANGE_LINK} font-semibold`}>Sign in</Link>
    </p>
  );

  return (
    <AuthLayout tab="register" next={next} logo={false}>
      <StepIndicator current={step === "account" ? 0 : 1} />
      <div ref={heading} tabIndex={-1} style={{ outline: "none" }}>
        {step === "account"
          ? <ViewHeading title="Create your account" subtitle="Your details and how you'll sign in." />
          : <ViewHeading title="Your organisation" subtitle="The organisation you're registering for Zoiko Assure." />}
      </div>

      {closed && (
        <Notice tone="warning" className="mt-(--lg-gap-md)">
          Self-service registration isn&apos;t available in this workspace. Contact your organisation&apos;s administrator for
          access, or <Link href="/login" className="font-semibold underline">sign in</Link> if you already have an account.
        </Notice>
      )}

      {step === "account" ? (
        <>
          {ssoOffered && (
            <>
              <div className="mt-(--lg-gap-md)">
                <SsoButtons providers={options?.providers ?? null} verb="Sign up with" compact next={next} disabled={closed} />
              </div>
              <Divider>or register with your work email</Divider>
            </>
          )}
          {error && <Notice tone="error" id="register-error" className={ssoOffered ? undefined : "mt-(--lg-gap-md) mb-(--lg-gap-sm)"}>{error}</Notice>}
          <form onSubmit={continueToOrganisation} noValidate aria-describedby={error ? "register-error" : undefined}
            className={`@container grid gap-(--lg-gap-sm) ${ssoOffered || error ? "" : "mt-(--lg-gap-md)"}`}>
            <TextField label="Full name" icon={User} autoComplete="name" placeholder="Jane Smith" maxLength={120} {...aText("display_name")} />
            <TextField label="Work email address" icon={Mail} type="email" autoComplete="username" placeholder="name@company.com" maxLength={200} {...aText("email")} />
            <div>
              <div className="grid gap-(--lg-gap-sm) @sm:grid-cols-2">
                <PasswordField label="Password" hintId="reg-password-policy" {...aText("password")} />
                <PasswordField label="Confirm password" {...aText("confirm")} />
              </div>
              {!aErrors.password && <p id="reg-password-policy" className="mt-1 text-[12px] leading-5 text-slate-600">{PASSWORD_POLICY}</p>}
            </div>
            <div className="grid gap-2">
              <Checkbox id={accountId("accept_terms")} checked={account.accept_terms} onChange={(v) => setA("accept_terms", v)} error={aErrors.accept_terms} disabled={busy || closed}>
                I agree to the <Link href="/legal/terms" target="_blank" className={`${ORANGE_LINK} md:text-[13.5px]`}>Terms of Service</Link>.
              </Checkbox>
              <Checkbox id={accountId("accept_privacy")} checked={account.accept_privacy} onChange={(v) => setA("accept_privacy", v)} error={aErrors.accept_privacy} disabled={busy || closed}>
                I have read and accept the <Link href="/legal/privacy" target="_blank" className={`${ORANGE_LINK} md:text-[13.5px]`}>Privacy Policy</Link>.
              </Checkbox>
            </div>
            <SubmitButton busy={false} disabled={!interactive || closed} label="Continue" busyLabel="Continue" icon={ArrowRight} />
          </form>
          {signIn}
        </>
      ) : (
        <>
          <Notice tone="info" className="mt-(--lg-gap-md) mb-(--lg-gap-sm)">
            New organisations are reviewed by the Zoiko Assure team before their compliance workspace opens. You can sign in to see the review&apos;s progress meanwhile.
          </Notice>
          {error && <Notice tone="error" id="register-error">{error}</Notice>}
          <form onSubmit={submit} method="post" noValidate aria-describedby={error ? "register-error" : undefined} className="@container grid gap-(--lg-gap-sm)">
            <TextField label="Organisation / company name" icon={Building2} autoComplete="organization" placeholder="Acme Holdings Ltd" maxLength={200} {...oText("name")} />
            <div className="grid gap-(--lg-gap-sm) @sm:grid-cols-2">
              <TextField label="Company website" optional icon={Globe} type="url" autoComplete="url" placeholder="https://acme.com" maxLength={300} {...oText("website")} />
              <SelectField label="Country" icon={MapPin} placeholder="Choose a country" options={countries.map((c) => ({ value: c.code, label: c.name }))} {...oSelect("country")} />
            </div>
            <div className="grid gap-(--lg-gap-sm) @sm:grid-cols-2">
              <SelectField label="Industry" icon={Factory} placeholder="Choose an industry" options={INDUSTRIES.map((i) => ({ value: i.code, label: i.label }))} {...oSelect("industry")} />
              <SelectField label="Organisation size" icon={Users} placeholder="Number of employees" options={ORGANISATION_SIZES.map((s) => ({ value: s.code, label: s.label }))} {...oSelect("size")} />
            </div>
            <div className="grid gap-(--lg-gap-sm) @sm:grid-cols-2">
              <TextField label="Business phone" icon={Phone} type="tel" autoComplete="tel" placeholder="+44 20 7946 0000" maxLength={40} {...oText("phone")} />
              <TextField label="Business address" optional icon={MapPin} autoComplete="street-address" placeholder="1 Market Street, London" maxLength={300} {...oText("address")} />
            </div>
            <div className="grid gap-(--lg-gap-xs) @sm:grid-cols-[auto_1fr] @sm:items-end @sm:gap-(--lg-gap-sm)">
              <button type="button" onClick={() => goTo("account")} disabled={busy} className={`${SECONDARY} order-2 h-(--lg-btn-h) @sm:order-1 @sm:w-auto @sm:px-5`}>
                <ArrowLeft size={18} aria-hidden />Back
              </button>
              <div className="order-1 @sm:order-2">
                <SubmitButton busy={busy} disabled={!interactive || closed} label="Create account" busyLabel="Creating your account…" icon={ArrowRight} />
              </div>
            </div>
          </form>
          {signIn}
        </>
      )}
    </AuthLayout>
  );
}

/** After registering: the verification link is on its way. Resending is limited by the server (five an hour). */
function CheckInbox({ email, outbox, onChangeEmail }: { email: string; outbox: boolean; onChangeEmail: () => void }) {
  const [state, setState] = useState<"idle" | "sending" | "sent" | { error: string }>("idle");
  const heading = useRef<HTMLDivElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const resend = async () => {
    setState("sending");
    try {
      await publicPost("/auth/register/resend", { email });
      setState("sent");
    } catch (e) {
      setState({ error: authErrorText(e, "A new link couldn't be sent. Please try again.") });
    }
  };
  return (
    // Focus moves here (the form it replaces is gone) only to keep the reading position; the global :focus-visible
    // outline (app/globals.css, unlayered) would frame the whole message, so it is turned off for this wrapper alone.
    <div ref={heading} tabIndex={-1} style={{ outline: "none" }}>
      <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-brand-50 text-[#b05d12]">
        <MailCheck size={28} strokeWidth={1.75} aria-hidden />
      </div>
      <ViewHeading title="Check your inbox" subtitle={<>We sent a verification link to <strong className="font-semibold text-navy-900">{email}</strong>.</>} />
      <div role="status" className="mt-(--lg-gap-md) grid gap-2 text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
        <p>Open the link within 24 hours to verify your email address. Your organisation is then created and submitted for review, and you can sign in with the password you chose to follow its progress.</p>
        <p className="text-slate-600">If this address already has a Zoiko Assure account, the email explains how to sign in instead. Nothing is created until the address is verified.</p>
      </div>
      {outbox && (
        <Notice tone="info" className="mt-(--lg-gap-sm)">
          Development environment: emails aren&apos;t sent. Open the newest file in <span className="mono">backend/var/mail-outbox</span> to find the link.
        </Notice>
      )}
      <div className="mt-(--lg-gap-md) grid gap-(--lg-gap-xs)">
        <button type="button" onClick={() => void resend()} disabled={state === "sending" || state === "sent"} className={SECONDARY}>
          {state === "sending" ? "Sending…" : state === "sent" ? "New link sent" : "Resend the email"}
        </button>
        {typeof state === "object" && <Notice tone="error" className="mt-1">{state.error}</Notice>}
        {state === "sent" && <p role="status" className="text-center text-[13px] text-emerald-800">A new link is on its way. Only the newest link works.</p>}
      </div>
      <div className="mt-(--lg-gap-sm) flex flex-wrap items-center justify-between gap-2">
        <button type="button" onClick={onChangeEmail} className={LINK}>Use a different email</button>
        <Link href="/login" className={`${ORANGE_LINK} font-semibold`}>Already verified? Sign in</Link>
      </div>
    </div>
  );
}
