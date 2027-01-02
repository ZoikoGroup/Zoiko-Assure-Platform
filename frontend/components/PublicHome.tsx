"use client";

import type { CSSProperties } from "react";
import { ArrowRight, ChevronDown, ClipboardList, Database, FileText, Globe, Layers, Network, Search, Settings, ShieldCheck } from "lucide-react";
import Link from "next/link";
import EvidoxWidget from "@/components/evidox/EvidoxWidget";
import { ZoikoLogo } from "@/components/evidox/ZoikoMark";

// The public home page: what an anonymous visitor sees at "/" before signing in. The Evidox guide docks beside it (renders
// nothing unless NEXT_PUBLIC_EVIDOX_ENABLED). Marketing copy is draft until Product/Legal approve it.
// Hero artwork: set NEXT_PUBLIC_HOME_HERO_IMAGE (a file under public/, e.g. /home-hero.jpg) to use a photograph; otherwise a drawn skyline.
const HERO_IMAGE = process.env.NEXT_PUBLIC_HOME_HERO_IMAGE || "";

const NAV = ["Platform", "Solutions", "Regulatory Intelligence", "Resources", "Company"];
const FLOW = [
  { icon: FileText, title: "Regulation", hint: "Track global regulatory change" },
  { icon: ClipboardList, title: "Obligation", hint: "Understand what applies" },
  { icon: Settings, title: "Control", hint: "Implement and monitor" },
  { icon: Database, title: "Evidence", hint: "Collect and verify" },
  { icon: ShieldCheck, title: "Assurance", hint: "Human-reviewed decisions" },
];
const PILLARS = [
  { icon: Globe, title: "Regulatory Intelligence", text: "Stay ahead with global regulatory change and jurisdictional insights." },
  { icon: Layers, title: "Evidence & Assurance", text: "Turn controls and testing into verifiable, audit-ready evidence." },
  { icon: Network, title: "AI Governance", text: "Govern AI and agents with accountability and human oversight." },
];
const ring = "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-navy-600";
const delay = (ms: number) => ({ "--d": `${ms}ms` }) as CSSProperties;

/** Drawn city skyline: layered towers in soft blue-grey, fading to white on the left so the headline stays readable. */
function Skyline() {
  const towers = Array.from({ length: 26 }, (_, i) => {
    const h = 150 + ((i * 97) % 260) + (i % 5 === 0 ? 90 : 0);
    return { x: 20 + i * 44, w: 34 + ((i * 13) % 26), h };
  });
  return (
    <svg aria-hidden viewBox="0 0 1200 520" preserveAspectRatio="xMaxYMax slice" className="za-drift absolute inset-y-0 right-0 h-full w-[78%] opacity-90">
      <defs>
        <linearGradient id="sk-a" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#b9cde2" /><stop offset="1" stopColor="#e6eef7" /></linearGradient>
        <linearGradient id="sk-b" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#8fb0d1" /><stop offset="1" stopColor="#cfdeee" /></linearGradient>
      </defs>
      {towers.map((t, i) => <rect key={`b${i}`} x={t.x - 12} y={520 - t.h * 0.78} width={t.w + 10} height={t.h} fill="url(#sk-a)" opacity="0.8" />)}
      {towers.filter((_, i) => i % 2 === 0).map((t, i) => (
        <g key={`f${i}`}>
          <rect x={t.x + 6} y={520 - t.h} width={t.w + 14} height={t.h} fill="url(#sk-b)" opacity="0.85" />
          {Array.from({ length: Math.floor(t.h / 22) }, (_, r) => <rect key={r} x={t.x + 12} y={520 - t.h + 10 + r * 22} width={t.w + 2} height="2.5" fill="#fff" opacity="0.35" />)}
        </g>
      ))}
    </svg>
  );
}

export default function PublicHome() {
  return (
    <div className="relative min-h-screen overflow-x-hidden bg-white text-slate-900">
      <header className="relative z-20 flex h-[77px] items-center gap-8 border-b border-slate-200 bg-white/95 px-6 backdrop-blur lg:px-12">
        <Link href="/" aria-label="Zoiko Assure home" className={`za-rise shrink-0 ${ring}`}><ZoikoLogo className="h-14 w-auto" /></Link>
        <nav aria-label="Primary" className="hidden flex-1 items-center gap-8 pl-4 text-[15px] font-medium text-navy-900 xl:flex">
          {NAV.map((n, i) => <button key={n} type="button" style={delay(80 + i * 60)} className={`za-rise inline-flex items-center gap-1 hover:text-[#b45f12] ${ring}`}>{n}<ChevronDown className="h-4 w-4" aria-hidden /></button>)}
        </nav>
        <div className="ml-auto flex items-center gap-4">
          <Link href="/login" className={`hidden min-h-11 items-center rounded-lg px-4 text-sm font-semibold text-navy-800 hover:bg-navy-50 sm:inline-flex ${ring}`}>Sign in</Link>
          <a href="#demo" className={`inline-flex min-h-12 items-center gap-2 rounded-lg bg-[#d46c00] px-6 text-[15px] font-semibold text-white shadow-sm transition hover:-translate-y-0.5 hover:bg-[#b85c00] hover:shadow-md ${ring}`}>Book a Demo <ArrowRight className="h-4 w-4" aria-hidden /></a>
          <button type="button" aria-label="Search" className={`hidden h-11 w-11 place-items-center rounded-lg text-navy-900 hover:bg-slate-100 sm:grid ${ring}`}><Search className="h-6 w-6" aria-hidden /></button>
          <button type="button" aria-label="Language" className={`hidden h-11 w-11 place-items-center rounded-lg text-navy-900 hover:bg-slate-100 sm:grid ${ring}`}><Globe className="h-6 w-6" aria-hidden /></button>
        </div>
      </header>

      <div className="relative">
        {/* artwork: sky, skyline (or photograph), and a white fade from the left so the text stays clear */}
        <div aria-hidden className="absolute inset-0 bg-gradient-to-br from-white via-[#f4f8fc] to-[#dfe9f4]" />
        {HERO_IMAGE
          ? <div aria-hidden className="absolute inset-y-0 right-0 w-[75%] bg-cover bg-right" style={{ backgroundImage: `url(${HERO_IMAGE})` }} />
          : <Skyline />}
        <div aria-hidden className="absolute inset-0 bg-gradient-to-r from-white via-white/90 to-transparent lg:via-white/70" />
        <div aria-hidden className="absolute -left-24 top-40 h-72 w-72 rounded-full bg-[#d46c00]/10 blur-3xl" />

        {/* the docked assistant takes the right ~40% on wide screens, so the page content leaves room for it */}
        <main className="relative z-10 px-6 pb-16 pt-14 lg:px-12 lg:pr-[min(42vw,40rem)]">
          <p className="za-rise text-[13px] font-semibold uppercase tracking-[0.32em] text-navy-800">Global regulatory assurance infrastructure</p>
          <span aria-hidden className="za-rise mt-4 block h-[3px] w-16 origin-left bg-[#d46c00]" style={delay(120)} />
          <h1 className="za-rise mt-7 text-[clamp(2.75rem,5.6vw,5.4rem)] font-extrabold leading-[1.02] tracking-tight text-navy-900" style={delay(180)}>
            Make every<br />obligation <span className="text-[#d46c00]">provable.</span>
          </h1>
          <p className="za-rise mt-6 text-[clamp(1.25rem,1.9vw,1.75rem)] text-slate-600" style={delay(300)}>From regulatory change to verifiable assurance.</p>
          <p className="za-rise mt-6 max-w-xl text-[17px] leading-8 text-slate-600" style={delay(380)}>
            Zoiko Assure helps organisations understand what applies, map obligations, connect controls and evidence, and achieve verifiable assurance with human-reviewed decisions.
          </p>
          <div id="demo" className="za-rise mt-9 flex flex-wrap items-center gap-8" style={delay(460)}>
            <a href="#demo" className={`inline-flex min-h-14 items-center gap-3 rounded-lg bg-[#d46c00] px-9 text-lg font-semibold text-white shadow-md transition hover:-translate-y-0.5 hover:bg-[#b85c00] hover:shadow-lg ${ring}`}>Book a Demo <ArrowRight className="h-5 w-5" aria-hidden /></a>
            <a href="#platform" className={`group inline-flex min-h-11 items-center gap-2 text-[17px] font-semibold text-navy-800 ${ring}`}>Explore the Platform <ArrowRight className="h-5 w-5 transition-transform group-hover:translate-x-1" aria-hidden /></a>
          </div>

          <ol id="platform" aria-label="From regulation to assurance" className="mt-14 flex flex-wrap items-center gap-y-4">
            {FLOW.map(({ icon: Icon, title, hint }, i) => (
              <li key={title} className="flex items-center">
                <div className="za-rise group w-[8.6rem] rounded-xl border border-slate-200 bg-white/95 p-4 shadow-sm transition duration-300 hover:-translate-y-1.5 hover:border-navy-300 hover:shadow-lg" style={delay(560 + i * 110)}>
                  <Icon className="h-9 w-9 text-navy-700 transition-transform duration-300 group-hover:scale-110" strokeWidth={1.5} aria-hidden />
                  <p className="mt-3 text-[17px] font-semibold leading-tight text-navy-900">{title}</p>
                  <p className="mt-1 text-xs leading-4 text-slate-600">{hint}</p>
                </div>
                {i < FLOW.length - 1 && (
                  <span aria-hidden className="za-flow mx-1.5 grid h-8 w-8 shrink-0 place-items-center rounded-full border-2 border-[#d46c00]/70 bg-white text-[#d46c00]" style={delay(i * 220)}><ArrowRight className="h-4 w-4" /></span>
                )}
              </li>
            ))}
          </ol>
        </main>
      </div>

      <section aria-label="Capabilities" className="relative z-10 border-t border-slate-100 bg-white px-6 py-9 lg:px-12 lg:pr-[min(42vw,40rem)]">
        <ul className="grid gap-8 md:grid-cols-3 md:divide-x md:divide-slate-200">
          {PILLARS.map(({ icon: Icon, title, text }, i) => (
            <li key={title} className="za-rise flex gap-4 md:px-6 md:first:pl-0" style={delay(900 + i * 120)}>
              <Icon className="h-14 w-14 shrink-0 text-navy-700" strokeWidth={1.25} aria-hidden />
              <div>
                <h2 className="text-lg font-semibold text-navy-900">{title}</h2>
                <p className="mt-1 text-[15px] leading-6 text-slate-600">{text}</p>
                <a href="#platform" className={`group mt-3 inline-flex items-center gap-1 text-[15px] font-semibold text-navy-800 ${ring}`}>Learn more <ArrowRight className="h-4 w-4 transition-transform group-hover:translate-x-1" aria-hidden /></a>
              </div>
            </li>
          ))}
        </ul>
      </section>
      <EvidoxWidget docked />
    </div>
  );
}
