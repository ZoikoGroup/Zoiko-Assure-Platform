"use client";

/* The link in an organisation invitation email (/accept-invitation?token=...; backend app/invitations.py). The invitee
   sees which organisation invited them, who sent the invitation and the access proposed, then chooses their password.
   The link works once and expires; a newer invitation email replaces it. Acceptance creates the account and grants each
   proposed role the inviter can still grant then (the server decides). No session is started: the person then signs in. */

import Link from "next/link";
import { useEffect, useState } from "react";
import { ArrowRight, MailOpen, ShieldCheck, TriangleAlert } from "lucide-react";
import { publicPost } from "@/lib/authApi";
import { ApiError } from "@/lib/errors";
import { PASSWORD_POLICY, confirmError, errorCode, messageFor, newPasswordError } from "@/lib/authFlow";
import { fmtDate } from "@/lib/format";
import { LINK_TEXT, linkState, validityText, type LinkState, type LinkView } from "@/lib/invitations";
import { roleLabel } from "@/lib/roles";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { LINK, Notice, PRIMARY, PasswordField, SubmitButton, ViewHeading } from "@/components/auth/fields";
import { useQueryParam } from "@/components/auth/hooks";

type Accepted = {
  status: string; email: string; organisation: string;
  roles_granted: { role_code: string; scope_type: string }[]; roles_withheld: { role_code: string; scope_type: string }[];
};

const stateOf = (e: unknown): LinkState => linkState(errorCode(e), e instanceof ApiError ? e.status : undefined);

export default function AcceptInvitation() {
  const raw = useQueryParam("token");
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [view, setView] = useState<LinkView | null>(null);
  const [refused, setRefused] = useState<LinkState | null>(null);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [attempted, setAttempted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [server, setServer] = useState<string | null>(null);
  const [done, setDone] = useState<Accepted | null>(null);
  const [attempt, setAttempt] = useState(0);  // bumped by "Try again" after a failure that was not the link's

  // Keep the token out of the address bar (and so out of screenshots and the history) once it has been read.
  useEffect(() => {
    if (raw === undefined) return;
    setToken(raw);
    if (raw) window.history.replaceState(null, "", "/accept-invitation");
  }, [raw]);

  // What the link is for: read once (POST, so the link stays out of URLs and logs).
  useEffect(() => {
    if (!token) {
      if (token === null) setRefused("invalid");
      return;
    }
    let live = true;
    publicPost<LinkView>("/auth/invitations/lookup", { token })
      .then((v) => { if (live) setView(v); })
      .catch((e) => { if (live) setRefused(stateOf(e)); });
    return () => { live = false; };
  }, [token, attempt]);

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
    try {
      const r = await publicPost<Accepted>("/auth/invitations/accept", { token, new_password: password });
      setPassword("");
      setConfirm("");
      setDone(r);
    } catch (err) {
      const code = errorCode(err);
      if (code === "WEAK_PASSWORD") {
        setServer(messageFor(code));
        document.getElementById("new-password")?.focus();
      } else {
        setRefused(stateOf(err));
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
        <div role="status" className="mt-(--lg-gap-md) space-y-2 text-center text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
          <p>You have joined {done.organisation}. Sign in with {done.email} and the password you just chose.</p>
          {done.roles_granted.length > 0 && <p>Your access: {done.roles_granted.map((r) => roleLabel(r.role_code)).join(", ")}.</p>}
          {done.roles_withheld.length > 0 && (
            <p>Some of the proposed access ({done.roles_withheld.map((r) => roleLabel(r.role_code)).join(", ")}) could not be given, because it can no
              longer be granted by the person who invited you. Ask your administrator to assign it.</p>
          )}
          {done.roles_granted.length === 0 && done.roles_withheld.length === 0 && <p>Your administrator will assign your roles.</p>}
        </div>
        <Link href="/login" className={`${PRIMARY} mt-(--lg-gap-md)`}>Sign in<ArrowRight size={21} strokeWidth={2.25} aria-hidden /></Link>
      </AuthLayout>
    );
  }

  if (refused) {
    const t = LINK_TEXT[refused];
    return (
      <AuthLayout logo={false}>
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-amber-50 text-amber-700">
          <TriangleAlert size={26} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title={t.title} />
        <Notice tone={refused === "error" || refused === "rate_limited" ? "error" : "warning"} className="mt-(--lg-gap-md)">{t.text}</Notice>
        {(refused === "error" || refused === "rate_limited") && token && (
          <button type="button" className={`${LINK} mx-auto mt-(--lg-gap-sm) flex`}
            onClick={() => { setRefused(null); setView(null); setAttempt((n) => n + 1); }}>Try again</button>
        )}
        <div className="mt-(--lg-gap-md) flex justify-center">
          <Link href="/login" className={t.signIn ? PRIMARY : LINK}>{t.signIn ? <>Sign in<ArrowRight size={21} strokeWidth={2.25} aria-hidden /></> : "Go to sign in"}</Link>
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout logo={false}>
      <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-brand-50 text-[#b05d12]">
        <MailOpen size={26} strokeWidth={1.75} aria-hidden />
      </div>
      <ViewHeading title={view ? `Join ${view.organisation}` : "Your invitation"}
        subtitle={view ? `${view.invited_by_name ?? "An administrator"} invited you to Zoiko Assure. Choose the password you will sign in with.` : undefined} />

      {!view && (
        <p role="status" aria-live="polite" className="mt-(--lg-gap-md) text-center text-[14px] text-slate-600">Checking your invitation…</p>
      )}

      {view && (
        <>
          <dl className="mt-(--lg-gap-md) grid gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2.5 text-[13px] text-slate-700">
            <div className="flex flex-wrap justify-between gap-x-3"><dt className="font-medium text-slate-600">Name</dt><dd>{view.display_name}</dd></div>
            <div className="flex flex-wrap justify-between gap-x-3"><dt className="font-medium text-slate-600">Email</dt><dd className="[overflow-wrap:anywhere]">{view.email}</dd></div>
            <div>
              <dt className="font-medium text-slate-600">Proposed access</dt>
              <dd>
                {view.roles.length === 0 ? <span>None yet: your administrator assigns your roles after you join.</span> : (
                  <ul className="mt-1 space-y-1">
                    {view.roles.map((r, i) => (
                      <li key={`${r.role_code}-${i}`}>
                        <span className="font-medium text-slate-900">{roleLabel(r.role_code)}</span>
                        {" · "}{r.scope_type === "LEGAL_ENTITY" ? (r.entity_name ?? "One legal entity") : "Whole organisation"}
                        <span className="block text-[12px] text-slate-500">{validityText(r, (v) => fmtDate(v, true))}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </dd>
            </div>
            <div className="flex flex-wrap justify-between gap-x-3"><dt className="font-medium text-slate-600">Link expires</dt><dd>{fmtDate(view.expires_at, true)}</dd></div>
          </dl>
          <p className="mt-2 text-[12px] leading-[1.45] text-slate-500">
            The access is confirmed when you accept: anything the person who invited you can no longer grant is not given.
          </p>
          <form onSubmit={submit} method="post" noValidate className="mt-(--lg-gap-md) grid gap-(--lg-gap-sm)">
            <PasswordField id="new-password" label="Password" hint={PASSWORD_POLICY} value={password} disabled={busy}
              onChange={(e) => { setPassword(e.target.value); setServer(null); }} error={errors.password} />
            <PasswordField id="confirm-password" label="Confirm password" value={confirm} disabled={busy}
              onChange={(e) => setConfirm(e.target.value)} error={errors.confirm} />
            <SubmitButton busy={busy} label="Accept and create account" busyLabel="Creating your account…" icon={ArrowRight} />
          </form>
        </>
      )}
      <div className="mt-(--lg-gap-md) flex justify-center">
        <Link href="/login" className={LINK}>Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
