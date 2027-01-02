"use client";

/* The review status of a self-registered organisation (backend app/registration.py): the only page its people see while
   it is PENDING_REVIEW. The backend refuses them every module route (app/security.py get_ctx, 403
   ORGANISATION_PENDING_REVIEW), whatever this page shows; components/Shell.tsx draws it without the app's chrome and
   lib/actor.tsx sends every other address here. Check status reads the session again (GET /auth/session, the session's
   own route, which a pending organisation may use); once the Zoiko Assure team has approved the organisation, the app
   opens at the dashboard. */

import { useEffect, useRef, useState } from "react";
import { Building2, CheckCircle2, Clock3, LogOut, Mail, RefreshCw } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { fmtDate } from "@/lib/format";
import { roleLabel } from "@/lib/roles";
import { authErrorText } from "@/lib/authFlow";
import { AuthLayout } from "@/components/auth/AuthLayout";
import { Notice, PRIMARY, PendingChip, SECONDARY, StepIndicator, ViewHeading } from "@/components/auth/fields";

export default function ApprovalStatus() {
  const { me, reloadAccess, logout } = useAuth();
  const [checking, setChecking] = useState(false);
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const heading = useRef<HTMLDivElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);

  const check = async () => {
    if (checking) return;
    setChecking(true);
    setProblem(null);
    try {
      await reloadAccess();  // approved: lib/actor.tsx opens the dashboard
      setCheckedAt(new Date());
    } catch (e) {
      setProblem(authErrorText(e, "The status couldn't be checked. Please try again."));
    } finally {
      setChecking(false);
    }
  };

  if (!me) return null;  // components/Shell.tsx renders this page only for a signed-in account awaiting review
  return (
    <AuthLayout logo={false}>
      <StepIndicator current={3} />
      <div ref={heading} tabIndex={-1} style={{ outline: "none" }}>
        <div className="mx-auto mb-(--lg-gap-sm) flex size-14 items-center justify-center rounded-full bg-amber-50 text-amber-700">
          <Clock3 size={28} strokeWidth={1.75} aria-hidden />
        </div>
        <ViewHeading title="Your organisation is under review" subtitle="Its compliance workspace opens once the Zoiko Assure team approves it." />
      </div>

      <div className="mt-(--lg-gap-md) rounded-xl border border-slate-200 bg-slate-50/70 p-4">
        <div className="flex items-start gap-3">
          <span aria-hidden className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-lg bg-white text-navy-700 ring-1 ring-slate-200"><Building2 size={18} /></span>
          <div className="min-w-0 flex-1">
            <p className="text-[12px] font-semibold uppercase tracking-[0.08em] text-slate-500">Organisation</p>
            <p className="break-words text-[15px] font-semibold leading-5 text-navy-950">{me.tenant_name}</p>
            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1">
              <PendingChip />
              {me.tenant_created_at && <span className="text-[12.5px] text-slate-600">Submitted {fmtDate(me.tenant_created_at, true)}</span>}
            </div>
          </div>
        </div>
        <dl className="mt-3 grid gap-1 border-t border-slate-200 pt-3 text-[13px] leading-5">
          <div className="flex flex-wrap gap-x-2"><dt className="text-slate-500">Signed in as</dt><dd className="min-w-0 break-all font-medium text-navy-900">{me.display_name} · {me.email}</dd></div>
          <div className="flex flex-wrap gap-x-2"><dt className="text-slate-500">Your role</dt><dd className="font-medium text-navy-900">{me.roles.map(roleLabel).join(", ") || "—"}</dd></div>
        </dl>
      </div>

      <section aria-labelledby="next-steps" className="mt-(--lg-gap-md)">
        <h2 id="next-steps" className="text-[13px] font-semibold uppercase tracking-[0.08em] text-slate-500">What happens next</h2>
        <ol className="mt-2 grid gap-2 text-[13.5px] leading-[1.5] text-slate-700">
          <li className="flex gap-2.5"><CheckCircle2 size={17} aria-hidden className="mt-0.5 shrink-0 text-emerald-600" /><span>Your email is verified and your organisation&apos;s details were submitted.</span></li>
          <li className="flex gap-2.5"><Clock3 size={17} aria-hidden className="mt-0.5 shrink-0 text-amber-600" /><span>The Zoiko Assure team checks the organisation&apos;s details.</span></li>
          <li className="flex gap-2.5"><Mail size={17} aria-hidden className="mt-0.5 shrink-0 text-navy-600" /><span>We email you when it&apos;s approved. You then sign in to your workspace as its Organisation Admin.</span></li>
        </ol>
      </section>

      {problem && <Notice tone="error" className="mt-(--lg-gap-sm) mb-0">{problem}</Notice>}
      <div className="mt-(--lg-gap-md) grid gap-(--lg-gap-xs)">
        <button type="button" onClick={() => void check()} disabled={checking} aria-busy={checking} className={`${PRIMARY} mt-0`}>
          <RefreshCw size={19} strokeWidth={2.25} aria-hidden className={checking ? "motion-safe:animate-spin" : ""} />{checking ? "Checking…" : "Check status"}
        </button>
        <button type="button" onClick={() => void logout()} className={SECONDARY}><LogOut size={17} aria-hidden />Sign out</button>
      </div>
      <p role="status" className="mt-2 min-h-5 text-center text-[12.5px] text-slate-600">
        {checkedAt && !problem ? `Checked at ${checkedAt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}: still under review.` : ""}
      </p>
    </AuthLayout>
  );
}
