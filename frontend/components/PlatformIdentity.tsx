"use client";

import Link from "next/link";
import { useEffect } from "react";
import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import {
  ArrowRight, Building2, CircleCheck, CircleOff, FileKey, Fingerprint, KeyRound, LockKeyhole, MonitorSmartphone, Network, Smartphone, TicketCheck,
  UserCog, Users,
} from "lucide-react";
import { Alert } from "./ds";
import { RegistryHeading, RegistryScope, RegistrySection } from "./PlatformAdmin";
import { usePageTitle } from "./ui";

/* Identity Integrations for the Zoiko Super Admin (persona "platform") on /admin/identity; organisation users and content
   staff keep their own view of that route (app/admin/identity/page.tsx).

   Informational only: no request is made and nothing here is configured or measured, so the page shows no counts,
   statuses of its own, timestamps or health, nor which sign-in providers this server has set up (GET /auth/options
   answers that for the sign-in page). Each statement describes what the backend implements today:
     email and password sign-in, scrypt-hashed with a per-credential salt ............ backend/app/auth.py
     every sign-in of a Super Admin (the only role conferring manage_organisations) confirmed
       with a registered security key, with no password-only fallback .................. auth.py (MFA_PERMISSIONS, mfa_required)
     each Super Admin change to an organisation, its admins or an account's status
       confirmed with the key again ..................................................... routers/platform.py (_confirmed)
     the first key only with an operator-issued single-use code; a lost key only through
       an independently approved recovery ............................................... enrolment.py, step_up.py
     OpenID Connect sign-in (Microsoft, Google, Apple, a company provider) for organisation
       accounts only, each provider where the server is configured for it, connected to an
       existing account only after a password sign-in, never by email alone ............. federation.py
     temporary lockout after repeated failed attempts .................................. auth.py (MAX_FAILURES, LOCK_MINUTES)
     server-side sessions, checked on every request, ended by sign-out or revocation ... auth.py, routers/iam.py
     an appointed Organisation Admin's single-use emailed enrolment link (72 hours),
       through which they choose their own password; no temporary password exists ...... registration.py, routers/platform.py
   Not implemented: SAML ("SAML is not supported", federation.py), SCIM provisioning (no route serves it) and any second
   factor for organisation accounts (security-key routes are for platform accounts only, and no provider claim about a
   second factor is checked). Evidence connectors (for example the Microsoft Entra ID connector, source class IDENTITY)
   collect evidence and sign nobody in; Microsoft sign-in is the separate OpenID Connect provider above.
   lib/securityInformation.test.mjs checks these statements against that backend source. */

type Capability = { title: string; detail: string; icon: LucideIcon };

const IN_PLACE: Capability[] = [
  { title: "Email and password", icon: KeyRound,
    detail: "People sign in with their email address and a password. Passwords are stored only as salted hashes, never in a form that can be read back. Agents and services cannot sign in this way." },
  { title: "Security keys for Super Admins (MFA)", icon: Fingerprint,
    detail: "Super Admins confirm every sign-in with a registered security key after their password; there is no password-only fallback. Each change to an organisation, its Organisation Admins or an account's status is confirmed with the key again. The first key needs a single-use code from a Zoiko operator, and a lost key is replaced only through an independently approved recovery. Other Zoiko staff are not asked for a key." },
  { title: "Single sign-on with OpenID Connect", icon: Network,
    detail: "People in customer organisations can sign in with Microsoft, Google, Apple or a company identity provider, wherever the server has that provider set up; this page does not show which are. A provider is connected to an existing account only after one sign-in with that account's password, never by email address alone. Zoiko staff accounts cannot sign in this way." },
  { title: "Temporary lockout", icon: LockKeyhole,
    detail: "Repeated failed sign-in attempts lock the account for a short time. A failed attempt gives the same answer whether or not the account exists." },
  { title: "Revocable server-side sessions", icon: MonitorSmartphone,
    detail: "Each sign-in starts a time-limited session held on the server. Signing out, or ending a session, stops it at its next request." },
  { title: "Enrolment links for Organisation Admins", icon: TicketCheck,
    detail: "Creating an organisation or appointing an Organisation Admin creates their account without a password and emails them a single-use enrolment link, valid for 72 hours, through which they choose their own password. No temporary password is created, shown or sent, and nobody else ever sees theirs." },
];

const NOT_AVAILABLE: Capability[] = [
  { title: "SAML-based authentication", icon: FileKey,
    detail: "Signing in through an identity provider that uses SAML. Only OpenID Connect providers are supported." },
  { title: "SCIM user provisioning", icon: UserCog, detail: "Creating, updating and removing accounts automatically from an identity provider." },
  { title: "Multi-factor authentication for organisation accounts", icon: Smartphone,
    detail: "A second step at sign-in for people in customer organisations. Their accounts cannot register security keys, and Zoiko Assure neither requires nor checks a second factor at their identity provider." },
];

const RELATED: { href: string; title: string; detail: string; icon: LucideIcon }[] = [
  { href: "/admin/users", title: "Users & Roles", icon: Users,
    detail: "Your own access, security keys and sessions, the Zoiko staff accounts and every organisation's Organisation Admins." },
  { href: "/organisations", title: "Tenants & Entities", icon: Building2,
    detail: "Tenant management: create organisations, change their status, and appoint or remove Organisation Admins." },
];

export function PlatformIdentity() {
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle("Identity Integrations"); return () => setTitle(""); }, [setTitle]);
  return (
    <div className="space-y-6">
      <RegistryHeading kicker="Zoiko platform administration" title="Identity Integrations">
        <p>How people sign in to Zoiko Assure today, and the identity capabilities it does not offer. Nothing on this page is configured or
          measured: it describes the platform as it is built, not which sign-in providers this server has set up.</p>
      </RegistryHeading>
      <RegistryScope>
        <span className="font-semibold text-fg">Sign-in differs for Zoiko staff and organisation accounts.</span> Zoiko staff sign in with their email
        address and password, and Super Admins also confirm every sign-in with a security key. People in customer organisations can also use an
        OpenID Connect provider that the server offers. No organisation has an identity integration of its own: providers are set up for the whole
        platform.
      </RegistryScope>

      <RegistrySection title="How sign-in works today" aside={<Chip tone="active" />}
        description="What the backend implements now, and whom each part applies to.">
        <ul aria-label="How sign-in works today" className="grid gap-3 md:grid-cols-2">
          {IN_PLACE.map((c) => <li key={c.title} className="min-w-0"><CapabilityCard c={c} /></li>)}
        </ul>
      </RegistrySection>

      <RegistrySection title="Not available" description="Identity capabilities that Zoiko Assure does not offer.">
        <ul aria-label="Not available" className="grid gap-3 md:grid-cols-2">
          {NOT_AVAILABLE.map((c) => <li key={c.title} className="min-w-0"><CapabilityCard c={c} status={<Chip tone="off" />} /></li>)}
        </ul>
        <p className="mt-4 max-w-3xl type-caption text-fg-muted">
          None of these is implemented in the backend, so there is nothing to configure or connect for them here.
        </p>
      </RegistrySection>

      <Alert tone="info" title="Evidence integrations are not sign-in integrations">
        Evidence integrations, such as the Microsoft Entra ID connector, read workforce and authentication-method records from an
        organisation&apos;s systems so that its controls can be assessed. They do not sign anyone in to Zoiko Assure. Signing in with a Microsoft
        account is the separate OpenID Connect sign-in above, set up on the server rather than through a connector.
      </Alert>

      <RegistrySection title="Related administration">
        <ul aria-label="Related administration" className="grid gap-3 md:grid-cols-2">
          {RELATED.map((r) => (
            <li key={r.href} className="min-w-0">
              <Link href={r.href}
                className="group flex h-full items-start gap-3 rounded-card border border-line bg-surface-card p-4 transition-colors hover:border-line-strong">
                <span aria-hidden className="flex h-9 w-9 shrink-0 items-center justify-center rounded-control border border-line bg-fg/5 text-fg-secondary">
                  <r.icon size={17} />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-1 type-secondary font-semibold text-accent-fg">
                    {r.title}<ArrowRight size={14} aria-hidden className="shrink-0 transition-transform group-hover:translate-x-0.5" />
                  </span>
                  <span className="mt-0.5 block type-caption text-fg-secondary">{r.detail}</span>
                </span>
              </Link>
            </li>
          ))}
        </ul>
      </RegistrySection>
    </div>
  );
}

function CapabilityCard({ c, status }: { c: Capability; status?: ReactNode }) {
  return (
    <article aria-label={c.title} className="flex h-full gap-3 rounded-card border border-line bg-surface-card p-4">
      <span aria-hidden className="flex h-9 w-9 shrink-0 items-center justify-center rounded-control border border-line bg-fg/5 text-fg-secondary">
        <c.icon size={17} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1">
          <h3 className="break-words type-secondary font-semibold text-fg">{c.title}</h3>
          {status}
        </div>
        <p className="mt-1 type-caption text-fg-secondary">{c.detail}</p>
      </div>
    </article>
  );
}

/** A plain label for what the platform offers. It is a fact about the build, not a measured or live status: "Implemented"
 *  says the backend has it, not that this server has it switched on (an OpenID Connect provider needs its settings). */
function Chip({ tone }: { tone: "active" | "off" }) {
  return tone === "active" ? (
    <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-chip border border-status-verified-line bg-status-verified-tint px-2 py-0.5 type-caption font-semibold text-status-verified">
      <CircleCheck size={12} strokeWidth={2.5} aria-hidden />Implemented
    </span>
  ) : (
    <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-chip border border-line-strong bg-fg/5 px-2 py-0.5 type-caption font-semibold text-fg-secondary">
      <CircleOff size={12} strokeWidth={2.5} aria-hidden />Not implemented
    </span>
  );
}
