"use client";

import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { AuthLayout } from "./AuthLayout";
import { LINK, Notice, ViewHeading } from "./fields";
import { useAuthOptions } from "./hooks";

/** A policy page that registration links to (Terms of Service, Privacy Policy). The documents themselves have not been
 *  published in this repository, so the page says so plainly rather than show invented legal text. Replace the notice
 *  with the published document, and set ZA_TERMS_VERSION on the API to its version, before production. */
export function PolicyPage({ title, document }: { title: string; document: string }) {
  const { options } = useAuthOptions();
  return (
    <AuthLayout logo={false}>
      <ViewHeading title={title} />
      <Notice tone="warning" className="mt-(--lg-gap-md)">
        The Zoiko Assure {document} hasn&apos;t been published in this environment yet. Contact Zoiko Assure for the current
        version before you register.
      </Notice>
      <p className="text-[14px] leading-[1.5] text-slate-700 md:text-(length:--lg-text)">
        When you register, Zoiko Assure records that you accepted the Terms of Service and the Privacy Policy, and which
        version was in force{options?.terms_version ? <> (currently <span className="mono">{options.terms_version}</span>)</> : null}.
      </p>
      <div className="mt-(--lg-gap-md) flex flex-wrap items-center justify-between gap-2">
        <Link href="/register" className={LINK}><ArrowLeft size={15} aria-hidden />Back to registration</Link>
        <Link href="/login" className={LINK}>Sign in</Link>
      </div>
    </AuthLayout>
  );
}
