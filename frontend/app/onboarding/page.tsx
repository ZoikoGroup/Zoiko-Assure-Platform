"use client";

/* Onboarding: for a first federated sign-in (or a verified registration that has no organisation details yet), the step
   that registration's second page is for everyone else. POST /auth/onboarding creates the organisation, PENDING_REVIEW,
   with its first legal entity, the account as its Organisation Admin (TENANT_OWNER, backend app/registration.py) and
   signs it in, to the review status page: the workspace opens once the Zoiko Assure team approves the organisation. It is
   authorised only by the one-time onboarding hand-off that sign-in kept in this tab (lib/authFlow.ts saveOnboarding). */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Briefcase, Building2, Factory, Globe, MapPin, Phone, User, Users } from "lucide-react";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/actor";
import { publicPost } from "@/lib/authApi";
import {
  APPROVAL_STATUS_PATH, EMPTY_ORGANISATION, INDUSTRIES, ORGANISATION_SIZES, PRIVACY_REQUIRED_TEXT, TERMS_REQUIRED_TEXT, authErrorText,
  clearOnboarding, countryOptions, errorCode, messageFor, nameError, organisationBody, organisationErrors, readOnboarding,
  type OrganisationForm, type RegistrationView,
} from "@/lib/authFlow";
import type { IssuedSession } from "@/lib/actor";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { Checkbox, Notice, ORANGE_LINK, PRIMARY, SelectField, StepIndicator, SubmitButton, TextField, ViewHeading } from "@/components/auth/fields";

type Person = { display_name: string; job_title: string; accept_terms: boolean; accept_privacy: boolean };
type Field = keyof OrganisationForm | keyof Person;
const ORDER: Field[] = ["name", "website", "country", "industry", "size", "phone", "address", "display_name", "job_title", "accept_terms", "accept_privacy"];
const inputId = (f: Field) => `onb-${f.replaceAll("_", "-")}`;

function formErrors(o: OrganisationForm, p: Person, needs: { terms: boolean; privacy: boolean }): Partial<Record<Field, string>> {
  const e: Partial<Record<Field, string>> = {
    ...organisationErrors(o),
    display_name: nameError(p.display_name, "full name"),
    job_title: p.job_title.trim() ? nameError(p.job_title, "job title") : undefined,
    accept_terms: needs.terms && !p.accept_terms ? TERMS_REQUIRED_TEXT : undefined,
    accept_privacy: needs.privacy && !p.accept_privacy ? PRIVACY_REQUIRED_TEXT : undefined,
  };
  for (const k of ORDER) if (!e[k]) delete e[k];
  return e;
}

export default function Onboarding() {
  const { me, ready, startSession } = useAuth();
  const router = useRouter();
  // undefined: not read yet (the page is prerendered); null: no hand-off in this tab.
  const [handoff, setHandoff] = useState<{ token: string; registration: RegistrationView } | null | undefined>(undefined);
  const [org, setOrg] = useState<OrganisationForm>(EMPTY_ORGANISATION);
  const [person, setPerson] = useState<Person>({ display_name: "", job_title: "", accept_terms: false, accept_privacy: false });
  const [attempted, setAttempted] = useState(false);
  const [serverErrors, setServerErrors] = useState<Partial<Record<Field, string>>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ text: string; signIn?: boolean } | null>(null);
  const done = useRef(false);
  const countries = useMemo(() => countryOptions(typeof navigator === "undefined" ? "en" : navigator.language || "en"), []);

  useEffect(() => {
    const h = readOnboarding();
    setHandoff(h);
    if (h) {
      const r = h.registration;
      const held = r.organisation;
      setOrg((f) => held ? { ...f, name: held.name, website: held.website ?? "", country: held.country, industry: held.industry,
        size: held.size, phone: held.phone, address: held.address ?? "" } : { ...f, name: r.company_name ?? "" });
      setPerson((p) => ({ ...p, display_name: r.display_name ?? "", job_title: r.job_title ?? "" }));
    }
  }, []);
  // Signed in (an existing account, or this page just finished): the account's own destination.
  useEffect(() => { if (ready && me && !busy) router.replace("/"); }, [ready, me, busy, router]);

  const needs = { terms: !!handoff && !handoff.registration.terms_accepted, privacy: !!handoff && !handoff.registration.privacy_accepted };
  const errors = { ...(attempted ? formErrors(org, person, needs) : {}), ...serverErrors };
  const clearServer = (key: Field) => { setServerErrors((s) => { const { [key]: _, ...rest } = s; return rest; }); setError(null); };
  const setO = <K extends keyof OrganisationForm>(key: K, value: string) => { setOrg((f) => ({ ...f, [key]: value })); clearServer(key); };
  const setP = <K extends keyof Person>(key: K, value: Person[K]) => { setPerson((p) => ({ ...p, [key]: value })); clearServer(key); };
  const oText = (key: "name" | "website" | "phone" | "address") => ({
    id: inputId(key), value: org[key], disabled: busy, error: errors[key],
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setO(key, e.target.value),
  });
  const oSelect = (key: "country" | "industry" | "size") => ({
    id: inputId(key), value: org[key], disabled: busy, error: errors[key],
    onChange: (e: React.ChangeEvent<HTMLSelectElement>) => setO(key, e.target.value),
  });
  const pText = (key: "display_name" | "job_title") => ({
    id: inputId(key), value: person[key], disabled: busy, error: errors[key],
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setP(key, e.target.value),
  });
  const focusFirst = (errs: Partial<Record<Field, string>>) => {
    const first = ORDER.find((f) => errs[f]);
    if (first) document.getElementById(inputId(first))?.focus();
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!handoff || busy || done.current) return;
    setAttempted(true);
    const errs = formErrors(org, person, needs);
    if (Object.keys(errs).length) { focusFirst(errs); return; }
    setBusy(true);
    setError(null);
    try {
      const session = await publicPost<IssuedSession>("/auth/onboarding", {
        onboarding_token: handoff.token, organisation: organisationBody(org), display_name: person.display_name.trim(),
        job_title: person.job_title.trim() || null, accept_terms: person.accept_terms, accept_privacy: person.accept_privacy,
      });
      done.current = true;
      clearOnboarding();
      startSession(session);
      router.replace(APPROVAL_STATUS_PATH);  // the organisation awaits review
    } catch (err) {
      const code = errorCode(err);
      if (code === "TOKEN_INVALID") {
        clearOnboarding();
        setHandoff(null);
      } else if (code === "TERMS_REQUIRED" || code === "PRIVACY_REQUIRED") {
        const key = code === "TERMS_REQUIRED" ? "accept_terms" : "accept_privacy";
        setServerErrors({ [key]: messageFor(code)! }); focusFirst({ [key]: "x" });
      } else if (code === "ACCOUNT_EXISTS") {
        clearOnboarding();
        setError({ text: messageFor(code)!, signIn: true });
      } else if (err instanceof ApiError && err.status === 422) {
        setError({ text: "Some details weren't accepted. Check each field and try again." });
      } else {
        setError({ text: authErrorText(err, "Your organisation couldn't be registered. Please try again.") });
      }
      setBusy(false);
    }
  };

  if (handoff === undefined) return <AuthLayout logo={false}><p role="status" className="py-10 text-center text-[14px] text-slate-600">Loading…</p></AuthLayout>;

  if (handoff === null) {
    return (
      <AuthLayout logo={false}>
        <ViewHeading title="Register your organisation" subtitle="Your setup session has expired or wasn't started in this tab." />
        <p className="mt-(--lg-gap-md) text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
          Sign in with the email address and password you registered with (or the same provider) to continue where you left off.
          Setup links last an hour and work only in the browser tab where you signed in.
        </p>
        <Link href="/login" className={`${PRIMARY} mt-(--lg-gap-md)`}>Sign in to continue<ArrowRight size={21} strokeWidth={2.25} aria-hidden /></Link>
        <p className="mt-(--lg-gap-sm) text-center text-[14px] text-slate-600">
          New to Zoiko Assure? <Link href="/register" className={`${ORANGE_LINK} font-semibold`}>Create an account</Link>
        </p>
      </AuthLayout>
    );
  }

  const reg = handoff.registration;
  return (
    <AuthLayout logo={false}>
      <StepIndicator current={1} />
      <ViewHeading title="Register your organisation" subtitle={<>Registering as <strong className="break-all font-semibold text-navy-900">{reg.email}</strong></>} />
      <Notice tone="info" className="mt-(--lg-gap-sm) mb-0">
        You become this organisation&apos;s Organisation Admin. New organisations are reviewed by the Zoiko Assure team before their compliance workspace opens.
      </Notice>

      {error && (
        <Notice tone="error" id="onboarding-error" className="mt-(--lg-gap-sm)">
          {error.text}{error.signIn && <> <Link href="/login" className="font-semibold underline">Sign in</Link></>}
        </Notice>
      )}

      <form onSubmit={submit} method="post" noValidate aria-describedby={error ? "onboarding-error" : undefined} className="@container mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
        <fieldset className="grid gap-(--lg-gap-sm)">
          <legend className="mb-(--lg-gap-xs) text-[12px] font-semibold uppercase tracking-[0.08em] text-slate-500">Organisation</legend>
          <TextField label="Organisation / company name" icon={Building2} autoComplete="organization" placeholder="Acme Holdings Ltd" maxLength={200} {...oText("name")} />
          <div className="grid items-start gap-(--lg-gap-sm) @sm:grid-cols-2">
            <TextField label="Company website" optional icon={Globe} type="url" autoComplete="url" placeholder="https://acme.com" maxLength={300} {...oText("website")} />
            <SelectField label="Country" icon={MapPin} placeholder="Choose a country" options={countries.map((c) => ({ value: c.code, label: c.name }))} {...oSelect("country")} />
          </div>
          <div className="grid items-start gap-(--lg-gap-sm) @sm:grid-cols-2">
            <SelectField label="Industry" icon={Factory} placeholder="Choose an industry" options={INDUSTRIES.map((i) => ({ value: i.code, label: i.label }))} {...oSelect("industry")} />
            <SelectField label="Organisation size" icon={Users} placeholder="Number of employees" options={ORGANISATION_SIZES.map((s) => ({ value: s.code, label: s.label }))} {...oSelect("size")} />
          </div>
          <div className="grid items-start gap-(--lg-gap-sm) @sm:grid-cols-2">
            <TextField label="Business phone" icon={Phone} type="tel" autoComplete="tel" placeholder="+44 20 7946 0000" maxLength={40} {...oText("phone")} />
            <TextField label="Business address" optional icon={MapPin} autoComplete="street-address" placeholder="1 Market Street, London" maxLength={300} {...oText("address")} />
          </div>
        </fieldset>
        <fieldset className="grid gap-(--lg-gap-sm)">
          <legend className="mb-(--lg-gap-xs) mt-(--lg-gap-xs) text-[12px] font-semibold uppercase tracking-[0.08em] text-slate-500">Your profile</legend>
          <div className="grid items-start gap-(--lg-gap-sm) @sm:grid-cols-2">
            <TextField label="Full name" icon={User} autoComplete="name" maxLength={120} {...pText("display_name")} />
            <TextField label="Job title" optional icon={Briefcase} autoComplete="organization-title" placeholder="Compliance Lead" maxLength={120} {...pText("job_title")} />
          </div>
        </fieldset>
        {(needs.terms || needs.privacy) && (
          <div className="grid gap-2">
            {needs.terms && (
              <Checkbox id={inputId("accept_terms")} checked={person.accept_terms} onChange={(v) => setP("accept_terms", v)} error={errors.accept_terms} disabled={busy}>
                I agree to the <Link href="/legal/terms" target="_blank" className={`${ORANGE_LINK} md:text-[13.5px]`}>Terms of Service</Link>.
              </Checkbox>
            )}
            {needs.privacy && (
              <Checkbox id={inputId("accept_privacy")} checked={person.accept_privacy} onChange={(v) => setP("accept_privacy", v)} error={errors.accept_privacy} disabled={busy}>
                I have read and accept the <Link href="/legal/privacy" target="_blank" className={`${ORANGE_LINK} md:text-[13.5px]`}>Privacy Policy</Link>.
              </Checkbox>
            )}
          </div>
        )}
        <SubmitButton busy={busy} label="Submit for review" busyLabel="Registering your organisation…" icon={ArrowRight} />
      </form>
    </AuthLayout>
  );
}
