"use client";

/* The frame of every public account page (sign in, register, verify email, onboarding, password reset, federated sign-in
   and the policy pages): the illustrated hero with the Zoiko Assure story on the left and the white card on the right.
   Phones stack the brand, the card, then the story. Moved here from app/login/page.tsx so registration is drawn exactly
   as sign-in is. */

import Link from "next/link";
import { Fragment } from "react";

/** The hero background. The repository has no licensed photograph, so this is an original illustrated scene (sunset
 *  skyline through office glass). To use a photograph, add it under public/ (landscape, at least 2400x1500, with the
 *  bright sky on the left and a dark foreground at the bottom, so the overlays keep the text readable) and point here. */
const HERO_IMAGE = "/login-hero.svg";

const PILLARS = ["People", "Data", "Compliance", "Resilience"];

/** The shortest viewport the desktop page fits without scrolling (a 1366x768 laptop's browser window is about 630-660px).
 *  From lg a `fit` page is exactly one viewport tall, but never shorter than this: a shorter window scrolls the page
 *  normally instead of clipping it. Keep it equal to the `lg:min-h-155` (620px) on the page root. */
const FIT_MIN = 620;
/** The viewport height at which every size reaches the reference design (1536x1024). */
const FIT_FULL = 1024;

/** A length that grows linearly with the viewport height, from `min` at FIT_MIN to `max` at FIT_FULL. Every vertical
 *  size of the card follows it, so the card's height is linear in the viewport height too: the sign-in card fits at both
 *  ends (about 597px of 620 and 1004px of 1024, with a two-line footer), so it fits at every height in between. */
const fluid = (min: number, max: number) =>
  `clamp(${min}px, calc(${min}px + (100svh - ${FIT_MIN}px) * ${+((max - min) / (FIT_FULL - FIT_MIN)).toFixed(5)}), ${max}px)`;

const LAYOUT = {
  // Card rhythm (every width)
  "--lg-tab-top": fluid(4, 8),
  "--lg-tab-h": fluid(34, 54),
  "--lg-pad-top": fluid(4, 24),
  "--lg-logo-w": fluid(80, 270),
  "--lg-gap-xs": fluid(4, 8),
  "--lg-gap-sm": fluid(5, 16),
  "--lg-gap-md": fluid(6, 22),
  "--lg-foot-y": fluid(5, 14),
  "--lg-h1": fluid(20, 34),
  "--lg-sub": fluid(13, 17),
  "--lg-text": fluid(13, 15.5),
  "--lg-sso-h": fluid(30, 46),
  "--lg-field-h": fluid(38, 48),
  "--lg-btn-h": fluid(42, 54),
  // Two-column composition (from md): sizes follow the width and are capped by the height, so the hero fits beside the card.
  // The card is 37% of the width (--card-w, set on the page root: 380px minimum on tablets, 410px from lg so a sign-in
  // error stays on two lines).
  // 35px at 1536 as in the reference, tighter on narrower cards so the footer stays on one line from 1280px
  "--card-px": "clamp(20px, calc(4.5vw - 34px), 36px)",
  "--card-right": "clamp(16px, 2.1vw, 40px)",
  "--hero-x": "clamp(24px, 4.9vw, 96px)",
  "--hero-gap": "clamp(24px, 4vw, 80px)",
  "--hero-top": "clamp(24px, 8.6svh, 96px)",
  "--hero-bottom": "clamp(20px, 4.8svh, 56px)",
  "--hero-logo-w": "clamp(170px, min(25vw, 38svh), 430px)",
  "--hero-pillar": "clamp(9px, min(0.92vw, 1.4svh), 15px)",
  "--hero-h": "clamp(30px, min(4.1vw, 6.3svh), 76px)",
  "--hero-sub": "clamp(15px, min(1.45vw, 2.2svh), 24px)",
  "--hero-tile": "clamp(52px, min(5.8vw, 8.6svh), 96px)",
  "--hero-label": "clamp(12px, min(1.05vw, 1.6svh), 17px)",
  "--hero-tag": "clamp(10.5px, min(0.85vw, 1.3svh), 14px)",
} as React.CSSProperties;

export type AuthTab = "login" | "register";

/**
 * `fit`: from lg the page is exactly one viewport tall and the card is sized to fit it (sign-in). Without it the page
 * grows with the card and scrolls (registration and onboarding have more fields than a laptop viewport holds).
 * `tab`: the Sign in / Create account switch at the top of the card; `next` travels with it.
 * `logo`: whether the card repeats the wordmark beside the hero (md and up).
 * `below`: shown under the card (the development-only demo account list).
 */
export function AuthLayout({ children, fit = false, tab, next, logo = true, below }:
  { children: React.ReactNode; fit?: boolean; tab?: AuthTab; next?: string | null; logo?: boolean; below?: React.ReactNode }) {
  return (
    // Below lg the page grows with its content and scrolls. A `fit` page, from lg, is exactly one viewport tall (100dvh,
    // 100vh where dvh is unsupported) and every size scales with the viewport height so the content fits (see FIT_MIN).
    // Its vertical overflow is `auto`, not `hidden`: nothing overflows, so no scrollbar shows, but if a message ever
    // needs more room on a very short window the page scrolls instead of clipping it.
    <div style={LAYOUT} className={`relative isolate min-h-dvh overflow-x-clip bg-[linear-gradient(180deg,#e9eff5_0%,#f3f6f9_100%)] text-[#172b3a] [--card-w:clamp(380px,37vw,620px)] lg:[--card-w:clamp(410px,37vw,620px)] ${fit ? "lg:h-screen lg:min-h-155 lg:overflow-x-hidden lg:overflow-y-auto lg:supports-[height:100dvh]:h-dvh" : ""}`}>
      <HeroBackdrop />

      {/* Phones stack the brand, the card, then the assurance story. From md the story fills the left column over the
          illustration, with the tagline at the bottom, and the card floats on the right, vertically centred. A `fit`
          page's grid is the viewport's height from lg and its rows may shrink (min-h-0), so no child can push it taller. */}
      <div className={`grid min-h-dvh grid-cols-1 content-start gap-y-5 px-4 pb-10 pt-5 sm:px-6 md:grid-cols-[minmax(0,1fr)_var(--card-w)] md:grid-rows-[auto_auto_minmax(0,1fr)_auto] md:content-stretch md:gap-x-(--hero-gap) md:gap-y-0 md:py-0 md:pl-(--hero-x) md:pr-(--card-right) ${fit ? "lg:h-full lg:min-h-0" : ""}`}>
        <header className="min-h-0 md:col-start-1 md:row-start-1 md:pt-(--hero-top)">
          <Link href="/" aria-label="Zoiko Assure home" className="inline-block rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400">
            <Wordmark className="w-37.5 md:w-(--hero-logo-w)" />
          </Link>
          <p className="mt-3 flex flex-wrap items-center gap-x-[0.7em] gap-y-1 text-[9px] font-medium uppercase tracking-[0.16em] text-navy-900 md:mt-[calc(var(--hero-logo-w)*0.075)] md:text-(length:--hero-pillar) lg:gap-x-[0.85em] lg:tracking-[0.34em]">
            {PILLARS.map((p, i) => (
              <Fragment key={p}>
                {i > 0 && <span aria-hidden className="font-normal text-brand-500">|</span>}
                <span>{p}</span>
              </Fragment>
            ))}
          </p>
        </header>

        {/* Centring sets the card's visible margin; the padding only keeps it off the edges when it nearly fills the
            viewport. A page that grows (not `fit`) keeps a margin above and below the card. */}
        <main className={`min-h-0 md:col-start-2 md:row-span-4 md:row-start-1 md:self-center ${fit ? "md:py-2" : "md:py-8"}`}>
          <div className="mx-auto w-full max-w-120 md:max-w-none">
            <div className="overflow-hidden rounded-[18px] bg-white shadow-[0_32px_80px_-28px_rgba(4,16,28,0.6),0_4px_14px_-4px_rgba(4,16,28,0.18)] ring-1 ring-navy-950/6">
              {tab && <AuthTabs active={tab} next={next} />}
              <div className={`px-5 pb-(--lg-gap-md) md:px-(--card-px) ${tab ? "pt-(--lg-pad-top)" : "pt-[calc(var(--lg-pad-top)+12px)]"}`}>
                {/* Phones show the brand above the card, so the card repeats it only beside the hero. */}
                {logo && <Wordmark className="mx-auto mb-(--lg-gap-sm) hidden w-[min(var(--lg-logo-w),56%)] md:block" />}
                {children}
              </div>
              <CardFooter />
            </div>
            {below}
          </div>
        </main>

        <section aria-labelledby="hero-heading" className="min-h-0 pt-4 md:col-start-1 md:row-start-2 md:pt-0">
          <h2 id="hero-heading" className="text-[30px] font-bold leading-[1.04] tracking-[-0.035em] text-navy-950 md:mt-[calc(var(--hero-h)*0.3)] md:text-(length:--hero-h)">
            <span className="block">Assured</span>
            <span className="block">compliance for a</span>
            {/* #cd6c19 keeps large-text contrast (3:1) on the light wash; the brand orange itself measures below it */}
            <span className="block text-[#cd6c19]">stronger tomorrow.</span>
          </h2>
          <p className="mt-3 text-[15px] leading-snug text-slate-600 md:mt-[calc(var(--hero-h)*0.24)] md:text-(length:--hero-sub)">
            <span className="lg:block">AI-powered compliance. Real-time insights.</span> Complete assurance.
          </p>
          <ul className="mt-6 grid grid-cols-4 gap-x-2 md:mt-[calc(var(--hero-tile)*0.36)] md:w-fit md:grid-cols-[repeat(2,calc(var(--hero-tile)*1.2))] md:gap-x-[calc(var(--hero-tile)*0.45)] md:gap-y-4 lg:grid-cols-[repeat(4,calc(var(--hero-tile)*1.2))]">
            {FEATURES.map(({ label, icon: Icon }) => (
              <li key={label} className="flex flex-col items-center text-center">
                <span className="flex size-14 items-center justify-center rounded-xl border border-white bg-white/80 shadow-[0_10px_24px_-14px_rgba(12,42,62,0.45)] backdrop-blur-sm md:size-(--hero-tile)">
                  <Icon className="size-[54%]" />
                </span>
                <span className="mt-2 text-[11.5px] font-medium leading-tight text-navy-950 md:mt-[calc(var(--hero-tile)*0.08)] md:text-(length:--hero-label)">{label}</span>
              </li>
            ))}
          </ul>
        </section>

        <p className="mt-4 min-h-0 border-l-[3px] border-brand-500 pl-4 text-[11px] font-medium uppercase leading-[1.75] tracking-[0.26em] text-navy-900 md:col-start-1 md:row-start-4 md:mb-(--hero-bottom) md:mt-4 md:ml-[calc(-0.3*var(--hero-x))] md:pl-[calc(var(--hero-x)*0.28)] md:text-(length:--hero-tag) md:text-white">
          <span className="block">Trusted compliance.</span>
          <span className="block">Real world impact.</span>
        </p>
      </div>
    </div>
  );
}

/** Sign in / Create account: two pages, so a link from an email or a bookmark opens the right one. */
function AuthTabs({ active, next }: { active: AuthTab; next?: string | null }) {
  const query = next ? `?next=${encodeURIComponent(next)}` : "";
  const tabs: { id: AuthTab; label: string; href: string }[] = [
    { id: "login", label: "Sign in", href: `/login${query}` },
    { id: "register", label: "Create account", href: `/register${query}` },
  ];
  return (
    <nav aria-label="Account access" className="grid grid-cols-2 gap-0.5 border-b border-[#e3e8ee] bg-[linear-gradient(180deg,#f4f7fa,#edf1f5)] px-2 pt-(--lg-tab-top) sm:px-3 md:px-(--card-px)">
      {tabs.map(({ id, label, href }) => {
        const selected = id === active;
        return (
          <Link key={id} href={href} replace aria-current={selected ? "page" : undefined}
            className={`relative -mb-px flex h-(--lg-tab-h) items-center justify-center whitespace-nowrap rounded-t-xl text-[13px] leading-tight transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-navy-400 sm:text-[14px] md:text-[13px] xl:text-[15px] ${selected ? "bg-white font-semibold text-navy-900 shadow-[inset_1px_0_0_#e3e8ee,inset_-1px_0_0_#e3e8ee,inset_0_1px_0_#e3e8ee]" : "font-medium text-[#33475a] hover:bg-white/60 hover:text-navy-900"}`}>
            {label}
            {selected && <span aria-hidden className="absolute inset-x-[14%] bottom-0.75 h-0.75 rounded-full bg-brand-500" />}
          </Link>
        );
      })}
    </nav>
  );
}

/** Policy pages: Privacy and Terms are linked (app/legal); Security, Accessibility and Help pages don't exist yet, so
 *  they stay plain text until they are published. */
const FOOTER_ITEMS: { label: string; href?: string }[] = [
  { label: "Privacy", href: "/legal/privacy" }, { label: "Terms", href: "/legal/terms" }, { label: "Security" }, { label: "Accessibility" }, { label: "Help" },
];

function CardFooter() {
  return (
    <footer className="mx-5 flex flex-wrap items-center justify-center gap-x-2.5 gap-y-0.5 border-t border-[#e6eaef] py-(--lg-foot-y) text-[10px] leading-4 text-slate-500 sm:justify-between md:mx-(--card-px) 2xl:text-[10.5px]">
      <ul aria-label="Policies and help" className="flex flex-wrap items-center">
        {FOOTER_ITEMS.map(({ label, href }, i) => (
          <li key={label} className="flex items-center">
            {i > 0 && <span aria-hidden className="mx-1 h-3 w-px bg-slate-300" />}
            {href ? <Link href={href} className="rounded hover:text-navy-800 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400">{label}</Link> : label}
          </li>
        ))}
      </ul>
      <p>© {new Date().getFullYear()} Zoiko Assure. All rights reserved.</p>
    </footer>
  );
}

/** The Zoiko Assure wordmark (public/logo.png), cropped to its artwork so it scales with its CSS width and its left edge
 *  lines up with the text beside it. logo.png is a 1001px square; the wordmark, ™ included, spans x 222-780 and
 *  y 424-577, so the image is drawn at 1001/558 of the box width and centred on the artwork. Without a label it is
 *  decorative (the card repeats the brand shown beside it). */
export function Wordmark({ label, className = "" }: { label?: string; className?: string }) {
  return (
    <span role={label ? "img" : undefined} aria-label={label} aria-hidden={label ? undefined : true}
      className={`block aspect-558/153 bg-[url(/logo.png)] bg-size-[179.39%_auto] bg-position-[50.11%_50%] bg-no-repeat ${className}`} />
  );
}

/** The hero illustration and the overlays that keep its text readable: a light wash behind the navy text on the left, a
 *  shade at the bottom for the white tagline and, on phones, a fade from the band into the page. Decorative. */
function HeroBackdrop() {
  return (
    <div aria-hidden className="pointer-events-none absolute inset-x-0 top-0 -z-10 h-75 overflow-hidden md:bottom-0 md:h-auto lg:fixed">
      {/* eslint-disable-next-line @next/next/no-img-element -- a static, decorative SVG; next/image adds nothing here */}
      {/* Phones draw it wider than the band so only the sky and skyline, not the window frame, sit behind the brand */}
      <img src={HERO_IMAGE} alt="" fetchPriority="high" className="absolute inset-y-0 left-0 h-full w-[220%] max-w-none object-cover object-left md:w-full" />
      <div className="absolute inset-0 bg-[linear-gradient(90deg,rgba(243,246,250,0.94)_0%,rgba(243,246,250,0.84)_30%,rgba(243,246,250,0.5)_46%,rgba(243,246,250,0)_62%)] md:mask-[linear-gradient(to_bottom,#000_0%,#000_60%,transparent_82%)]" />
      <div className="absolute inset-0 hidden bg-[linear-gradient(to_top,rgba(5,14,23,0.82)_0%,rgba(5,14,23,0.38)_16%,rgba(5,14,23,0)_30%)] md:block" />
      <div className="absolute inset-0 hidden bg-[linear-gradient(90deg,rgba(6,20,34,0)_55%,rgba(6,20,34,0.35)_100%)] md:block" />
      <div className="absolute inset-x-0 bottom-0 h-3/4 bg-[linear-gradient(to_bottom,rgba(233,239,245,0),#e9eff5_92%)] md:hidden" />
    </div>
  );
}

// Hero feature icons: outlined, in the brand orange and navy (decorative; each sits beside its text label).
const ICON_ORANGE = "#e07b22";
const ICON_NAVY = "#11395a";

type Glyph = (props: { className?: string }) => React.ReactElement;

const FEATURES: { label: string; icon: Glyph }[] = [
  { label: "Risk Management", icon: ({ className }) => (
    <svg viewBox="0 0 48 48" fill="none" strokeWidth={2.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden className={className}>
      <path d="M24 5.5 9.5 11v10.6c0 9.3 6.1 16.9 14.5 20.4 8.4-3.5 14.5-11.1 14.5-20.4V11L24 5.5Z" stroke={ICON_ORANGE} />
      <path d="m17.5 24.5 4.8 4.8 8.6-9.6" stroke={ICON_NAVY} strokeWidth={3} />
    </svg>
  ) },
  { label: "Compliance Insights", icon: ({ className }) => (
    <svg viewBox="0 0 48 48" fill="none" aria-hidden className={className}>
      <rect x="8" y="28" width="7" height="13" rx="1.5" fill={ICON_ORANGE} />
      <rect x="20.5" y="19" width="7" height="22" rx="1.5" fill={ICON_ORANGE} />
      <rect x="33" y="8" width="7" height="33" rx="1.5" fill={ICON_NAVY} />
    </svg>
  ) },
  { label: "Policies & Governance", icon: ({ className }) => (
    <svg viewBox="0 0 48 48" fill="none" strokeWidth={2.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden className={className}>
      <rect x="10" y="5.5" width="28" height="37" rx="3.5" stroke={ICON_ORANGE} />
      <path d="M16.5 15h8M16.5 22h15M16.5 29h15M16.5 36h9" stroke={ICON_NAVY} />
      <rect x="28.5" y="12" width="4" height="5" rx="1" fill={ICON_ORANGE} stroke="none" />
    </svg>
  ) },
  { label: "Global Assurance", icon: ({ className }) => (
    <svg viewBox="0 0 48 48" fill="none" strokeWidth={2.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden className={className}>
      <circle cx="24" cy="24" r="17" stroke={ICON_NAVY} />
      <path d="M24 7c-4.8 4.6-7.2 10.3-7.2 17s2.4 12.4 7.2 17c4.8-4.6 7.2-10.3 7.2-17S28.8 11.6 24 7Z" stroke={ICON_NAVY} />
      <path d="M8 18.5h32M8 29.5h32" stroke={ICON_NAVY} />
    </svg>
  ) },
];
