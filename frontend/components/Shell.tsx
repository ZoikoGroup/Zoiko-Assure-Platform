"use client";

import Link, { useLinkStatus } from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { createContext, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { LucideIcon } from "lucide-react";
import { Bell, Building, ChevronDown, Loader2, LogOut, Menu, Palette, PanelLeftClose, PanelLeftOpen, Search, ShieldCheck, UserCog } from "lucide-react";
import { api, errText } from "@/lib/api";
import { SESSION_CHECK_TIMEOUT_MS, personaOf, useAuth, type SessionProblem } from "@/lib/actor";
import { APPROVAL_STATUS_PATH, isPendingReview, isPublicAuthPath, publicPageTitle } from "@/lib/authFlow";
import { roleLabel, rolesText, workContext } from "@/lib/roles";
import { countOf } from "@/lib/codes";
import { needsKeyConfirmation } from "@/lib/webauthn";
import { WATERMARK_POLL_MS, pollWhileVisible, watermarkPolled } from "@/lib/visiblePoll";
import SCREEN_ACCESS from "@/lib/screen-access.json";
import { isStandalone, jumpTargets, navFor, orgNav, orgRouteMeta, orgSearchTargets, routeAccess, routeMeta } from "./nav";
import { AccessDenied } from "./AccessDenied";
import { ActionConfirmationHost } from "./ActionConfirmation";
import CopilotPanel from "./copilot/CopilotPanel";
import { IdleSignOut } from "./IdleSignOut";
import { PLATFORM_SCREENS, PlatformFrame } from "./PlatformShell";
import { StepUpPanel } from "./StepUp";
import { ThemeToggle } from "./ThemeToggle";
import {
  Breadcrumb, Drawer, Dropdown, DropdownItem, ErrorBox, Field, IconButton, Modal, PageTitleProvider, SearchInput, ToastProvider,
  Tooltip, useAction, useEnterAnimation, usePageTitle, useToast,
} from "./ui";

const initials = (n?: string) => (n ?? "?").replace(/\(.*\)/, "").trim().split(/\s+/).slice(0, 2).map((x) => x[0]).join("").toUpperCase();
const shortName = (n?: string) => (n ?? "").replace(/\s*\(.*\)/, "");

/** Open work for the alerts menu. The organisation sidebar's entity count is held apart from it (Frame), so each is
 *  shown as soon as its own read answers. */
type OpenWork = { issues: number; facts: number };
/** The alert counts' read: not made for this role, still running, failed, or answered. */
type AlertState = "skipped" | "loading" | "failed" | "ready";

/** Whether the shell's own background reads (record watermark, alert counts, entity scope) will be served to someone
 *  with `permissions`. Generated from the backend guards (lib/screen-access.json `shell`): a read that would be refused
 *  is not made, so an ordinary page view never records a refusal (every refusal is an audit record, IAM-REQ-037). */
const SHELL = SCREEN_ACCESS.shell;
/** Assure Copilot (the signed-in assistant): compiled in only when the build opts in; the server still decides per person. */
const COPILOT_ON = process.env.NEXT_PUBLIC_COPILOT_ENABLED === "true";
const mayRead = (read: { perms: string[] }, permissions?: readonly string[]) => read.perms.some((p) => permissions?.includes(p));

/* A page that shows synthetic demonstration figures raises the header's "Synthetic demo data" badge while mounted. */
const SyntheticCtx = createContext<(on: boolean) => void>(() => {});
export function useSyntheticDataBadge() {
  const set = useContext(SyntheticCtx);
  useEffect(() => { set(true); return () => set(false); }, [set]);
}

export default function Shell({ children }: { children: React.ReactNode }) {
  return (
    <ToastProvider>
      <PageTitleProvider>
        <Frame>{children}</Frame>
        {/* What a security key is about to confirm, shown before it is asked (security review D2, lib/api.ts). It draws
            itself in a layer above every page dialog (components/ActionConfirmation.tsx: being placed after the frame
            is not enough). It shows nothing until a platform write asks. */}
        <ActionConfirmationHost />
      </PageTitleProvider>
    </ToastProvider>
  );
}

function Frame({ children }: { children: React.ReactNode }) {
  const path = usePathname();
  const { me, ready, sessionProblem, mfa } = useAuth();
  const [collapsed, setCollapsed] = useState(false);
  const [mobile, setMobile] = useState(false);
  const [synthetic, setSynthetic] = useState(false);
  const [work, setWork] = useState<OpenWork | null>(null);
  // The legal-entity count for the organisation sidebar's scope: undefined until read, null when this person's roles do
  // not read the organisation record.
  const [entities, setEntities] = useState<number | null | undefined>(undefined);
  // Whether this account's alert-count read failed. The alerts menu's state (alertState, below) is worked out from it
  // and the counts, so the layout effect that makes the read still sets no state while it runs.
  const [alertsFailed, setAlertsFailed] = useState(false);
  const { title } = usePageTitle();
  // A new page fades in place (no remount, so nothing about the page's own state changes).
  const mainRef = useRef<HTMLElement>(null);
  useEnterAnimation(mainRef, [path]);

  // Each screen gets its own document title (WCAG 2.4.2): the page heading, with its section for detail records, or the
  // navigation label until the heading is set. The root metadata title stays the fallback. Organisation users' screens
  // are named as their own sidebar names them.
  useEffect(() => {
    const meta = (personaOf(me) === "tenant" ? orgRouteMeta(path) : null) ?? routeMeta(path);
    const page = publicPageTitle(path) ?? (path === APPROVAL_STATUS_PATH ? "Organisation under review" : null)
      ?? (title ? (meta?.isDetail ? `${title} · ${meta.item.label}` : title) : meta?.item.label);
    document.title = page ? `${page} · Zoiko Assure` : "Zoiko Assure";
  }, [path, title, me]);
  useEffect(() => { try { setCollapsed(localStorage.getItem("za-nav-collapsed") === "1"); } catch {} }, []);
  const toggle = () => { const v = !collapsed; setCollapsed(v); try { localStorage.setItem("za-nav-collapsed", v ? "1" : "0"); } catch {} };
  useEffect(() => setMobile(false), [path]);
  // A layout effect, so that these two reads are sent before the page's own (useApi reads start in passive effects),
  // which would otherwise queue ahead of them for the browser's few connections to the API. It sets no state while it
  // runs: a state update from a layout effect makes React run every pending page effect at once, before the sidebar is
  // painted. The counts are cleared instead when the account changes or signs out (the cleanup below).
  useLayoutEffect(() => {
    if (!me?.tenant_id || !mayRead(SHELL.attention, me.permissions)) return;
    // Only the two counts (/dashboard/attention), not the full /dashboard aggregation: this runs on every full page
    // load. The organisation sidebar's entity count comes from the organisation record, the same legal entities.
    // Each is shown as soon as its own read answers, neither waiting for the other; one that fails leaves its own
    // display as it was (no counts, which the alerts menu says could not be loaded, or the entity scope still loading).
    let current = true;  // counts that arrive after the account changed (a sign-out, another tab) belong to the earlier one
    const tenant = mayRead(SHELL.entity_scope, me.permissions) ? api("/org/tenant") : Promise.resolve(null);
    api("/dashboard/attention")
      .then((a) => { if (current) setWork({ issues: a.open_issues, facts: a.open_fact_requests }); })
      .catch(() => { if (current) setAlertsFailed(true); });
    tenant
      .then((t) => { if (current) setEntities(t ? t.entities.length : null); })
      .catch(() => {});
    // Leaving this account (a sign-out, another tab's sign-in, its access read again): its counts are cleared, and
    // answers still on the way are dropped.
    return () => { current = false; setWork(null); setEntities(undefined); setAlertsFailed(false); };
  }, [me]);
  // The alerts menu: no read made for this role, the counts, a failed read, or one still on the way.
  const alertState: AlertState = !me?.tenant_id || !mayRead(SHELL.attention, me.permissions) ? "skipped"
    : work ? "ready" : alertsFailed ? "failed" : "loading";

  // The public account pages (sign-in, registration, verification, onboarding, password reset: lib/authFlow.ts) have no
  // app chrome and need no session. They are drawn for the light theme only (fixed artwork and colours), so they keep
  // the light palette in either theme.
  if (isPublicAuthPath(path)) return <div data-theme="light" className="contents">{children}</div>;
  // The public assistant preview is anonymous and holds no tenant data: no sign-in gate, no application chrome.
  if (path === "/public-assistant") return <div data-theme="light" className="contents">{children}</div>;
  // The session was neither confirmed nor refused: nothing protected is shown (or requested) until it is.
  if (sessionProblem) return <SessionUnconfirmed />;
  if (!ready || !me) return <ShellSkeleton narrow={collapsed} />;
  if (me.must_change_password) return <ForcedPasswordChange />;
  // A platform Super Admin's password opens nothing until the sign-in is confirmed with a security key (security review
  // D2); the backend refuses the session every other route meanwhile.
  if (needsKeyConfirmation(mfa)) return <SignInKeyConfirmation />;
  // An organisation awaiting review (a self-registration): its review status page alone, drawn like the account pages,
  // and nothing of the app (lib/actor.tsx sends every other address there). The review page of an approved organisation
  // is left at once for the dashboard. The backend refuses a pending organisation's people every module route.
  const pending = isPendingReview(me);
  if (pending || path === APPROVAL_STATUS_PATH) {
    return pending && path === APPROVAL_STATUS_PATH ? <div data-theme="light" className="contents">{children}</div> : <ShellSkeleton narrow={collapsed} />;
  }
  // A screen this account cannot open (by the sidebar's own rules, components/nav.ts routeAccess) shows Access denied in
  // the usual chrome, without rendering the page, so none of its reads is made. Record pages of organisation users and
  // unknown addresses are left to the page and the server ("server").
  const page = routeAccess(personaOf(me), path, me.permissions, PLATFORM_SCREENS) === "denied" ? <AccessDenied key={path} /> : children;
  // The platform Super Admin's idle sign-out (SA3 · FE-05, components/IdleSignOut.tsx), on every page it can open, the
  // standalone ones included; one per signed-in account. Other personas have none.
  const idle = personaOf(me) === "platform" ? <IdleSignOut key={me.actor_id} /> : null;
  if (isStandalone(path)) return <>{page}{idle}</>;
  // The platform Super Admin works in its own chrome (components/PlatformShell.tsx), drawn as the Organization Workspace
  // is, with the same collapsible sidebar setting.
  if (personaOf(me) === "platform") {
    return (
      <SyntheticCtx.Provider value={setSynthetic}>
        <PlatformFrame path={path} synthetic={synthetic} collapsed={collapsed} onToggle={toggle}>{page}</PlatformFrame>
        {idle}
      </SyntheticCtx.Provider>
    );
  }

  // Customer-organisation users work in the Organization Workspace chrome (dark sidebar, ORG_NAV); Zoiko staff keep theirs.
  // The organisation sidebar is navy in both themes, so it keeps the palette it was designed with (the light theme's).
  const org = personaOf(me) === "tenant";
  return (
    <SyntheticCtx.Provider value={setSynthetic}>
      <div className={`min-h-screen ${org ? "bg-slate-100 dark:bg-canvas" : ""}`}>
        <a href="#main" className="sr-only z-[80] rounded-md bg-navy-700 px-3 py-2 text-white focus:not-sr-only focus:fixed focus:left-3 focus:top-3">Skip to content</a>
        {/* In the dark theme the sidebar takes the darkest navy, so it sits with the dark canvas instead of above it. */}
        <aside aria-label="Primary navigation" data-theme={org ? "light" : undefined}
          className={`fixed inset-y-0 left-0 z-30 hidden flex-col border-r transition-[width] duration-200 ease-standard lg:flex
            ${org ? "border-navy-950 bg-navy-900 dark:border-white/[0.06] dark:bg-navy-950" : "border-slate-200 bg-white"} ${collapsed ? "w-16" : org ? "w-[240px]" : "w-[232px]"}`}>
          {org ? <OrgSidebar narrow={collapsed} path={path} onToggle={toggle} entities={entities} />
            : <SidebarBody narrow={collapsed} path={path} onToggle={toggle} />}
        </aside>
        <Drawer open={mobile} onClose={() => setMobile(false)} title="Navigation" side="left" width="max-w-[272px]">
          <div data-theme={org ? "light" : undefined} className={`-m-4 flex h-[calc(100vh-49px)] flex-col ${org ? "bg-navy-900 dark:bg-navy-950" : ""}`}>
            {org ? <OrgSidebar narrow={false} path={path} entities={entities} /> : <SidebarBody narrow={false} path={path} showContext />}
          </div>
        </Drawer>
        <div className={`flex min-h-screen flex-col transition-[padding] duration-200 ease-standard ${collapsed ? "lg:pl-16" : org ? "lg:pl-[240px]" : "lg:pl-[232px]"}`}>
          <Header path={path} org={org} synthetic={synthetic} alerts={work} alertState={alertState} onMenu={() => setMobile(true)} />
          <main ref={mainRef} id="main" key={me.actor_id} className="mx-auto w-full max-w-[1440px] flex-1 px-4 py-6 sm:px-6 lg:px-8">{page}</main>
        </div>
        {COPILOT_ON && org && <CopilotPanel key={me.actor_id} actorId={me.actor_id} />}
      </div>
    </SyntheticCtx.Provider>
  );
}

/** Shown while a full page load checks the session: the shell's frame (sidebar, header, page area) appears at once in
 *  the same geometry as the real shell instead of a blank screen. It holds no identity, role, organisation or
 *  navigation data; those render only after the server has confirmed the session. */
function ShellSkeleton({ narrow }: { narrow: boolean }) {
  return (
    <div className="min-h-screen">
      <p role="status" className="sr-only">Checking your session…</p>
      <aside aria-hidden className={`fixed inset-y-0 left-0 z-30 hidden flex-col border-r border-slate-200 bg-white lg:flex ${narrow ? "w-16" : "w-[232px]"}`}>
        <div className={`flex h-14 shrink-0 items-center border-b border-slate-200 ${narrow ? "justify-center" : "pl-4 pr-2"}`}><Logo mark={narrow} /></div>
        <div className={`space-y-2.5 py-4 ${narrow ? "px-3" : "px-5"}`}>
          {Array.from({ length: 9 }, (_, i) => <div key={i} className="skeleton h-4" style={{ width: narrow ? "100%" : `${84 - (i % 3) * 16}%` }} />)}
        </div>
      </aside>
      <div aria-hidden className={`flex min-h-screen flex-col ${narrow ? "lg:pl-16" : "lg:pl-[232px]"}`}>
        <div className="h-14 shrink-0 border-b border-slate-200 bg-white/95" />
        <div className="mx-auto w-full max-w-[1440px] flex-1 space-y-3 px-4 py-5 sm:px-6">
          <div className="skeleton h-6 w-64" />
          <div className="skeleton h-3.5 w-[min(36rem,90%)]" />
          <div className="skeleton mt-4 h-40 w-full" />
        </div>
      </div>
    </div>
  );
}

export function Logo({ mark = false, width = 140, onDark }: { mark?: boolean; width?: number; onDark?: boolean }) {
  // logo.png is a 1000px square with the wordmark centred; logo-mark.jpg is a 1000px square with the app icon centred.
  // logo-on-dark.png is logo.png with the navy recoloured white, for dark surfaces; same geometry.
  // `width` scales the wordmark crop proportionally (140px is the sidebar size). Without `onDark` the wordmark follows
  // the theme (--za-logo-wordmark, app/theme.css); `onDark` true or false pins one file.
  const s = width / 140;
  const file = onDark === undefined ? "var(--za-logo-wordmark)" : `url(${onDark ? "/logo-on-dark.png" : "/logo.png"})`;
  return mark ? (
    <span role="img" aria-label="Zoiko Assure" className="block h-8 w-8"
      style={{ backgroundImage: "url(/logo-mark.jpg)", backgroundSize: "90px 90px", backgroundPosition: "-29px -29px", backgroundRepeat: "no-repeat" }} />
  ) : (
    <span role="img" aria-label="Zoiko Assure" className="block"
      style={{ width, height: 43 * s, backgroundImage: file, backgroundSize: `${228 * s}px ${228 * s}px`,
        backgroundPosition: `${-44 * s}px ${-91 * s}px`, backgroundRepeat: "no-repeat" }} />
  );
}

/** Where the signed-in person is working, kept visually separate from who they are (the account menu). Zoiko staff
 *  belong to no customer organisation, so they see their own workspace here, never a customer's name. */
function WorkContext() {
  const { me } = useAuth();
  const c = workContext(me);
  const Icon = c.kind === "organisation" ? Building : ShieldCheck;
  const title = c.kind === "organisation" ? `Organisation ${c.name} (${c.id}). Records on every page belong to this organisation.`
    : c.kind === "platform" ? "Zoiko platform administration. You belong to no customer organisation and see registry metadata only."
    : "Zoiko content operations. You belong to no customer organisation and have no access to customer data.";
  return (
    <span data-za="org-context" title={title} className="flex min-w-0 items-center gap-2 rounded-md border border-slate-200 px-2.5 py-1">
      <Icon size={14} aria-hidden className="shrink-0 text-slate-400" />
      <span className="min-w-0 leading-tight">
        <span className="block text-[11px] font-semibold uppercase tracking-[0.08em] text-slate-500">{c.label}</span>
        <span className="block truncate text-[12px] font-medium text-slate-800">{c.name}</span>
      </span>
    </span>
  );
}

/** A sidebar item's icon, swapped for a spinner while that item's navigation is pending, so the click is acknowledged
 *  at once even when the next page takes a moment (prefetched routes in a production build skip the pending state). */
export function NavIcon({ icon: Icon, active, dark = false, activeClassName, idleClassName }:
  { icon: LucideIcon; active: boolean; dark?: boolean; activeClassName?: string; idleClassName?: string }) {
  const { pending } = useLinkStatus();
  return pending ? (
    <>
      <Loader2 size={16} aria-hidden className={`shrink-0 ${activeClassName ?? (dark ? "text-teal-300" : "text-navy-600")} motion-safe:animate-spin`} />
      <span className="sr-only">Loading</span>
    </>
  ) : <Icon size={16} aria-hidden className={`shrink-0 ${active ? activeClassName ?? (dark ? "text-teal-300" : "text-navy-700") : idleClassName ?? (dark ? "text-slate-400" : "text-slate-500")}`} />;
}

/** The organisation sidebar's labels have no icons, so a pending navigation shows a spinner after the label instead. */
export function NavPending() {
  const { pending } = useLinkStatus();
  return pending ? (
    <>
      <Loader2 size={14} aria-hidden className="ml-auto shrink-0 text-teal-300 motion-safe:animate-spin" />
      <span className="sr-only">Loading</span>
    </>
  ) : null;
}

/** Account menu: the organisation this account belongs to (or, for Zoiko staff, that it belongs to none). */
function AccountContext() {
  const { me } = useAuth();
  const c = workContext(me);
  return (
    <div className="border-b border-slate-200 px-3 py-2.5 text-[12px]">
      <div className="text-[11px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-500">{c.kind === "organisation" ? "Member of organisation" : c.label}</div>
      <div className="mt-0.5 font-medium leading-5 text-slate-800">{c.name}</div>
      {c.kind !== "organisation" && <div className="text-[11px] text-slate-500">Not a member of any customer organisation</div>}
    </div>
  );
}

function SidebarBody({ narrow, path, onToggle, showContext }: { narrow: boolean; path: string; onToggle?: () => void; showContext?: boolean }) {
  const { me, logout } = useAuth();
  const activeHref = routeMeta(path)?.item.href;
  // Keep the current page's item visible in the scrollable sidebar.
  const navRef = useRef<HTMLElement>(null);
  useEffect(() => { navRef.current?.querySelector('[aria-current="page"]')?.scrollIntoView({ block: "nearest" }); }, [activeHref]);
  return (
    <>
      <div className={`flex h-14 shrink-0 items-center border-b border-slate-200 ${narrow ? "justify-center" : "justify-between pl-4 pr-2"}`}>
        <Link href="/" aria-label="Dashboard" className="rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400">
          <Logo mark={narrow} />
        </Link>
        {onToggle && !narrow && <IconButton label="Collapse sidebar" icon={PanelLeftClose} onClick={onToggle} />}
      </div>
      {onToggle && narrow && <div className="flex justify-center pt-2"><IconButton label="Expand sidebar" icon={PanelLeftOpen} onClick={onToggle} /></div>}
      {showContext && <div className="flex shrink-0 border-b border-slate-200 px-2.5 py-2 [&>span]:w-full"><WorkContext /></div>}

      <nav ref={navRef} className={`flex-1 overflow-y-auto overflow-x-hidden py-2 ${narrow ? "no-scrollbar px-2" : "scroll-thin px-2.5"}`}>
        {navFor(personaOf(me), me?.permissions).map((g, gi) => {
          const headingId = `nav-group-${gi}`;
          return (
          <div key={g.group} role="group" aria-labelledby={narrow ? undefined : headingId} aria-label={narrow ? g.group : undefined} className="mb-2">
            {narrow ? (gi > 0 && <div className="mx-2 my-2 border-t border-slate-100" />) : (
              <div id={headingId} className="px-2.5 pb-1 pt-3 text-[11px] font-semibold uppercase tracking-[0.08em] text-slate-500">{g.group}</div>
            )}
            {g.items.map(({ href, label, icon: Icon }) => {
              const active = activeHref === href;
              const link = (
                <Link href={href} aria-current={active ? "page" : undefined} aria-label={narrow ? label : undefined}
                  className={`relative flex items-center gap-2.5 rounded-md text-[13px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400
                    ${narrow ? "h-9 w-10 justify-center" : "h-8 px-2.5"}
                    ${active ? "bg-navy-50 font-medium text-navy-800" : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"}`}>
                  {active && !narrow && <span aria-hidden className="absolute left-0 top-1.5 h-5 w-0.5 rounded-full bg-navy-700" />}
                  <NavIcon icon={Icon} active={active} />
                  {!narrow && <span className="truncate">{label}</span>}
                </Link>
              );
              return <div key={href} className="mb-px">{narrow ? <Tooltip content={label} side="right">{link}</Tooltip> : link}</div>;
            })}
          </div>
          );
        })}
      </nav>

      <div className="shrink-0 border-t border-slate-200 p-2.5">
        {narrow ? (
          <div className="flex flex-col items-center gap-1.5">
            <span title={`${me?.display_name ?? ""} · ${rolesText(me)}`} className="flex h-8 w-8 items-center justify-center rounded-full bg-navy-700 text-[11px] font-semibold text-white">{initials(me?.display_name)}</span>
            <IconButton label="Sign out" icon={LogOut} onClick={logout} />
          </div>
        ) : (
          <div className="flex items-center gap-2.5 px-1">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-navy-700 text-[11px] font-semibold text-white">{initials(me?.display_name)}</span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-[13px] font-medium text-slate-900">{shortName(me?.display_name)}</div>
              <div title={rolesText(me)} className="truncate text-[11px] text-slate-500">{rolesText(me)}</div>
            </div>
            <IconButton label="Sign out" icon={LogOut} onClick={logout} />
          </div>
        )}
      </div>
    </>
  );
}

export const ORG_FOCUS = "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-300";
/** Focus ring on the organisation sidebar's navy: white, as the sidebar's text is (ORG_FOCUS stays the Super Admin's). */
const ORG_NAV_FOCUS = "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/75";

/** The Organization Workspace sidebar: dark navy, grouped as orgNav (components/nav.ts). Every destination is an entry
 *  of its own; screens that were sub-entries are tabs of their consolidated page. The entry a page belongs to (record
 *  pages and former addresses included) is highlighted. Collapsed, every entry is an icon with a tooltip. The footer
 *  names the organisation and how many legal entities the server returned for it. */
function OrgSidebar({ narrow, path, onToggle, entities }: { narrow: boolean; path: string; onToggle?: () => void; entities?: number | null }) {
  const { me } = useAuth();
  const current = orgRouteMeta(path)?.item.href;
  const navRef = useRef<HTMLElement>(null);
  useEffect(() => { navRef.current?.querySelector('[aria-current="page"]')?.scrollIntoView({ block: "nearest" }); }, [current]);
  // null: this person's roles do not read the organisation record (e.g. a security administrator or external auditor).
  const unreadable = entities === null || (entities === undefined && !mayRead(SHELL.entity_scope, me?.permissions));
  const scope = unreadable ? "policy checked" : entities === undefined ? null : `${entities} ${entities === 1 ? "entity" : "entities"} • policy checked`;
  const scopeTitle = `Organisation ${me?.tenant_name ?? ""}. The server authorises every request against your roles and this organisation's boundary; ${
    unreadable ? "your roles do not include reading its legal entities." : scope ? `it returned ${entities} legal ${entities === 1 ? "entity" : "entities"}.` : "entities are loading."}`;

  // Every entry carries its icon; collapsed, the icon alone with the label as a tooltip. The open entry is a lighter
  // row with white text and a slim brand-orange marker on the sidebar's edge (the brand's controlled accent).
  const link = (href: string, label: string, icon: LucideIcon) => {
    const here = href === current;
    const el = (
      <Link href={href} aria-current={here ? "page" : undefined} aria-label={narrow ? label : undefined}
        className={`group relative flex items-center rounded-md transition-colors duration-150 ${ORG_NAV_FOCUS} ${narrow ? "h-9 w-10 justify-center" : "h-9 gap-3 px-3 text-[14px] leading-5"}
          ${here ? "bg-white/[0.09] font-medium text-white" : "text-slate-300 hover:bg-white/[0.05] hover:text-white"}`}>
        {here && <span aria-hidden className="absolute -left-3 inset-y-1.5 w-[3px] rounded-r-full bg-brand-400" />}
        <NavIcon icon={icon} active={here} dark activeClassName="text-white" idleClassName="text-slate-400 transition-colors duration-150 group-hover:text-slate-200" />
        {!narrow && <span className="za-fade-in truncate">{label}</span>}
      </Link>
    );
    return narrow ? <Tooltip content={label} side="right">{el}</Tooltip> : el;
  };
  const toggleButton = onToggle && (
    <button type="button" onClick={onToggle} aria-label={narrow ? "Expand sidebar" : "Collapse sidebar"} title={narrow ? "Expand sidebar" : "Collapse sidebar"}
      className={`inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-slate-400 transition-colors duration-150 hover:bg-white/10 hover:text-white ${ORG_NAV_FOCUS}`}>
      {narrow ? <PanelLeftOpen size={16} aria-hidden /> : <PanelLeftClose size={16} aria-hidden />}
    </button>
  );

  return (
    <>
      {narrow ? (
        <div className="flex shrink-0 flex-col items-center gap-2 pb-1 pt-4">
          <Link href="/" aria-label="Overview" className={`rounded ${ORG_NAV_FOCUS}`}><Logo mark width={110} onDark /></Link>
          {toggleButton}
        </div>
      ) : (
        <div className="shrink-0 px-5 pb-1">
          <div className="flex h-16 items-center justify-between gap-2">
            <Link href="/" aria-label="Overview" className={`rounded ${ORG_NAV_FOCUS}`}><Logo width={110} onDark /></Link>
            <span className="-mr-2">{toggleButton}</span>
          </div>
          <p className="za-fade-in -mt-1 text-[12px] font-medium leading-4 text-slate-400">Organisation workspace</p>
        </div>
      )}

      <nav ref={navRef} className={`flex-1 overflow-y-auto overflow-x-hidden px-3 pb-4 ${narrow ? "no-scrollbar pt-2" : "scroll-thin pt-1"}`}>
        {orgNav(me?.permissions).map((g, gi) => {
          const headingId = `org-nav-group-${gi}`;
          return (
            <div key={g.group} role="group" aria-labelledby={narrow ? undefined : headingId} aria-label={narrow ? g.group : undefined} className={narrow ? "" : "pt-5"}>
              {narrow ? (gi > 0 && <div className="mx-1 my-2.5 border-t border-white/10" />) : (
                <div id={headingId} className="za-fade-in px-3 pb-1.5 text-[11px] font-semibold uppercase leading-4 tracking-[0.08em] text-slate-400">{g.group}</div>
              )}
              <div className="space-y-0.5">
                {g.items.map((item) => <div key={item.href}>{link(item.href, item.label, item.icon)}</div>)}
              </div>
            </div>
          );
        })}
      </nav>

      <div className={`shrink-0 border-t border-white/10 ${narrow ? "flex justify-center py-3" : "px-3 py-3"}`}>
        {narrow ? (
          <span title={scopeTitle} className="flex h-9 w-9 items-center justify-center rounded-md bg-white/[0.06] text-slate-300">
            <Building size={15} aria-hidden /><span className="sr-only">{scopeTitle}</span>
          </span>
        ) : (
          <div title={scopeTitle} className="za-fade-in flex min-w-0 items-start gap-3 px-2 py-1">
            <span aria-hidden className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-white/[0.07] text-slate-300"><Building size={15} /></span>
            <div className="min-w-0">
              <div className="text-[11px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-400">Entity scope</div>
              <div className="mt-0.5 break-words text-[13px] font-medium leading-5 text-slate-100">{me?.tenant_name}</div>
              <div className="text-[12px] leading-4 text-slate-400">{scope ?? "Checking entity scope…"}</div>
            </div>
          </div>
        )}
      </div>
    </>
  );
}

/** Organisation header breadcrumb ("Zoiko Assure / Organization"), also used by the Super Admin header. Below xl only
 *  the current page is shown. */
export function OrgBreadcrumb({ items }: { items: { label: string; href?: string }[] }) {
  return (
    <nav aria-label="Breadcrumb" className="min-w-0">
      <ol className="flex min-w-0 items-center gap-2 text-[13px] leading-5 text-slate-500">
        {items.map((c, i) => {
          const last = i === items.length - 1;
          return (
            <li key={`${c.label}-${i}`} className={`min-w-0 items-center gap-2 ${last ? "flex" : "hidden shrink-0 xl:flex"}`}>
              {i > 0 && <span aria-hidden className={`text-slate-300 ${last ? "hidden xl:inline" : ""}`}>/</span>}
              {last ? <span aria-current="page" className="truncate font-medium text-slate-900">{c.label}</span>
                : c.href ? <Link href={c.href} className="rounded transition-colors hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400">{c.label}</Link>
                : <span>{c.label}</span>}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

function Header({ path, org, synthetic, alerts, alertState, onMenu }:
  { path: string; org: boolean; synthetic: boolean; alerts: OpenWork | null; alertState: AlertState; onMenu: () => void }) {
  const { me, logout } = useAuth();
  const router = useRouter();
  const { title } = usePageTitle();
  const [wm, setWm] = useState<{ cell_id: string; record_seq: number } | null>(null);
  const [q, setQ] = useState("");
  const [pw, setPw] = useState(false);
  const [mac, setMac] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  // The record watermark, read only by a header that shows it (the staff header below; the organisation header does
  // not) and only for someone the server will serve it to (lib/screen-access.json `shell`): for anyone else every read
  // would be a refusal recorded in the audit trail. It is read every 10 s while the tab is visible, not at all while it
  // is hidden, and at once on return if a read is due (lib/visiblePoll.ts).
  const watermarkReadable = mayRead(SHELL.watermark, me?.permissions);
  const watermarkShown = !org;
  useEffect(() => {
    setWm(null);
    if (!watermarkPolled({ shown: watermarkShown, readable: watermarkReadable })) return;
    return pollWhileVisible(() => { api("/watermark").then(setWm).catch(() => setWm(null)); }, WATERMARK_POLL_MS);
  }, [watermarkReadable, watermarkShown]);
  // Organisation header: "/" (when not typing) or ⌘K / Ctrl+K moves focus to the search, unless a dialog is open.
  useEffect(() => {
    if (!org) return;
    setMac(/Mac|iPhone|iPad/.test(navigator.userAgent));
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      const typing = !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
      const combo = (e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k";
      const slash = e.key === "/" && !typing && !e.metaKey && !e.ctrlKey && !e.altKey;
      const input = searchRef.current;
      if (!(combo || slash) || !input?.offsetParent || document.querySelector('[aria-modal="true"]')) return;
      e.preventDefault();
      input.focus();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [org]);

  const meta = routeMeta(path);
  const crumbs = meta
    ? [...(meta.group !== meta.item.label ? [{ label: meta.group }] : []), { label: meta.item.label, href: meta.item.href },
      ...(meta.isDetail && title ? [{ label: title }] : [])]
    : [{ label: "Zoiko Assure" }];
  // Organisation users' screens are named and grouped as their sidebar shows them (a group named like its only entry is
  // not repeated); a screen that sidebar does not offer keeps its NAV name.
  const om = org ? orgRouteMeta(path) ?? meta : null;
  const orgCrumbs = path === "/" ? [{ label: "Zoiko Assure" }, { label: "Organisation" }]
    : [{ label: "Zoiko Assure", href: "/" }, ...(om && om.group !== om.item.label ? [{ label: om.group }] : []),
      ...(om ? [{ label: om.item.label, href: om.item.href }] : []), ...(om?.isDetail && title ? [{ label: title }] : [])];
  // Organisation users search their sidebar's entries and tabs, by current and former names; staff search NAV.
  const hits = useMemo(() => {
    if (!q) return [];
    const targets: { href: string; label: string; group: string; tab?: string; terms: string }[] = org ? orgSearchTargets(me?.permissions)
      : jumpTargets(personaOf(me), me?.permissions).map((i) => ({ ...i, terms: `${i.label} ${i.group}` }));
    return targets.filter((i) => i.terms.toLowerCase().includes(q.toLowerCase())).slice(0, 7);
  }, [q, me, org]);
  const pending = (alerts?.issues ?? 0) + (alerts?.facts ?? 0);
  // Record watermark: always visible ("derived projection watermark is always visible", Vol. 1 NFRs). Phones show it
  // under the breadcrumb, wider screens beside the account controls; the cell is added where space allows.
  const watermark = (placement: string) => wm && (
    <span title={`Data cell ${wm.cell_id}. Views reflect everything recorded up to sequence ${wm.record_seq} (knowledge time).`}
      className={`${placement} shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-slate-200 px-2.5 py-1 text-[11px] text-slate-600`}>
      <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-emerald-500" /><span className="mono"><span className="hidden 2xl:inline">{wm.cell_id} · </span>seq {wm.record_seq}</span>
    </span>
  );

  const onSearchKey = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && hits[0]) { router.push(hits[0].href); setQ(""); }
    if (e.key === "Escape") setQ("");
  };
  const hitList = hits.length > 0 && (
    <ul aria-label="Matching pages" className="za-pop-in absolute right-0 z-40 mt-2 w-80 origin-top-right overflow-hidden rounded-lg border border-slate-200 bg-white py-1 shadow-lg">
      {hits.map(({ href, label, group, tab }) => (
        <li key={href}>
          <Link href={href} onClick={() => setQ("")} className="flex items-center justify-between gap-3 px-3 py-2 text-[13px] leading-5 text-slate-700 transition-colors duration-100 hover:bg-slate-50 hover:text-slate-900 focus-visible:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-navy-400">
            {tab ? <span className="min-w-0">{label}<span className="text-slate-500"> › {tab}</span></span> : label}<span className="shrink-0 text-[11px] text-slate-500">{group}</span>
          </Link>
        </li>
      ))}
    </ul>
  );
  /* The bell counts what GET /dashboard/attention returns (open issues and open fact requests, counted as the Overview's
     tiles count them), so the two always agree. It never claims that nothing is open: controls, decisions awaiting
     attestation, approvals and evidence gaps are listed on the Overview's Needs attention, which the menu links to. */
  const alertItems = (close: () => void) => (
    <>
      <div className="border-b border-slate-200 px-3 py-2.5 text-[11px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-500">Open issues &amp; fact requests</div>
      {!me?.tenant_id ? <p className="px-3 py-3 text-[13px] text-slate-500">Notifications cover customer-organisation work, so Zoiko staff accounts have none.</p>
        : alertState === "skipped" ? <p className="px-3 py-3 text-[13px] text-slate-500">Open issues and fact requests aren&apos;t available to your role.</p>
        : alertState === "failed" ? <p className="px-3 py-3 text-[13px] text-slate-500">These counts couldn&apos;t be loaded. Reload the page to try again.</p>
        : !alerts ? <p role="status" className="px-3 py-3 text-[13px] text-slate-500">Loading…</p>
        : pending === 0 ? <p className="px-3 py-3 text-[13px] text-slate-500">No open issues or fact requests.</p> : (
          <>
            {alerts.issues > 0 && <DropdownItem href="/governance?tab=issues" onClick={close}>{alerts.issues} open {alerts.issues === 1 ? "issue" : "issues"}</DropdownItem>}
            {alerts.facts > 0 && <DropdownItem href="/fact-requests" onClick={close}>{alerts.facts} open fact {alerts.facts === 1 ? "request" : "requests"}</DropdownItem>}
          </>
        )}
      {me?.tenant_id && mayRead(SCREEN_ACCESS.panels.overview, me.permissions) && (
        <div className="border-t border-slate-200">
          <DropdownItem href="/" onClick={close}>See everything that needs attention</DropdownItem>
        </div>
      )}
    </>
  );
  const dot = pending > 0 && <span className={`absolute h-2 w-2 rounded-full bg-brand-500 ring-2 ring-white ${org ? "right-2 top-2" : "right-1 top-1"}`} aria-hidden />;
  const themeToggle = <ThemeToggle className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-slate-200 text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400" />;
  const accountMenu = (
    <Dropdown label="Account menu" menuClassName="w-72"
      buttonClassName="flex items-center gap-2 rounded-md py-1 pl-1 pr-1.5 transition-colors duration-150 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 aria-expanded:bg-slate-100"
      button={<>
        <span className={`flex items-center justify-center rounded-full bg-navy-700 font-semibold text-white ${org ? "h-8 w-8 text-[12px]" : "h-7 w-7 text-[11px]"}`}>{initials(me?.display_name)}</span>
        <span className={`hidden text-left ${org ? "2xl:block" : "sm:block"}`}>
          <span className="block max-w-[160px] truncate text-[12px] font-medium text-slate-900">{shortName(me?.display_name)}</span>
          <span className="block max-w-[160px] truncate text-[11px] text-slate-500">{me?.roles[0] ? roleLabel(me.roles[0]) : ""}</span>
        </span>
        <ChevronDown size={14} aria-hidden className="text-slate-400" />
      </>}>
      {(close) => (
        <>
          <div className="border-b border-slate-200 px-3 py-3">
            <div className="text-[13px] font-medium leading-5 text-slate-900">{me?.display_name}</div>
            <div className="text-[12px] leading-4 text-slate-500">{me?.email}</div>
            <ul className="mt-1.5 space-y-0.5" aria-label="Your roles">
              {me?.roles.map((r) => <li key={r} className="flex items-center justify-between gap-2 text-[12px] text-slate-700">{roleLabel(r)}<span className="mono text-[11px] text-slate-500">{r}</span></li>)}
            </ul>
          </div>
          <AccountContext />
          <DropdownItem icon={UserCog} href="/admin/users?tab=account" onClick={close}>My access & permissions</DropdownItem>
          <DropdownItem icon={Palette} href="/design-system" onClick={close}>Design system &amp; UI kit</DropdownItem>
          <div className="my-1 border-t border-slate-200" />
          <DropdownItem icon={LogOut} danger onClick={logout}>Sign out</DropdownItem>
        </>
      )}
    </Dropdown>
  );

  // Organization Workspace header: breadcrumb and synthetic-data badge, then search, Alerts, the theme toggle and the
  // account menu. The search jumps to the screens this account may open (navigation, not record search), so it says
  // "pages". It does not show the record watermark. Phones put the badge on the second line so the breadcrumb keeps its room.
  if (org) {
    const badge = (placement: string) => synthetic && (
      <span title="This page includes synthetic demonstration figures, each marked SYNTHETIC. Unmarked figures are read from your organisation's records."
        className={`${placement} shrink-0 items-center whitespace-nowrap rounded-full border border-slate-200 bg-slate-100 px-2.5 py-[3px] text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-slate-600 md:text-[11px]`}>
        Synthetic<span className="hidden lg:inline">&nbsp;demo data</span>
      </span>
    );
    // Header controls share one size (36px) and one quiet treatment: icon, hover well, focus ring.
    const control = "relative inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-md text-slate-500 transition-colors duration-150 hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 aria-expanded:bg-slate-100 aria-expanded:text-slate-900";
    const kbdCls = "rounded border border-slate-200 bg-slate-50 px-1.5 font-sans text-[11px] font-medium leading-[18px] text-slate-500";
    return (
      <header className="sticky top-0 z-20 flex h-16 shrink-0 items-center gap-3 border-b border-slate-200 bg-white px-4 sm:px-6 lg:px-8">
        <IconButton label="Open navigation" icon={Menu} onClick={onMenu} className="-ml-1 lg:hidden" />
        <div className="min-w-0 flex-1 overflow-x-clip">
          <div className="flex min-w-0 items-center gap-3"><OrgBreadcrumb items={orgCrumbs} />{badge("hidden md:inline-flex")}</div>
          <div className="mt-0.5 flex items-center gap-2 md:hidden">{badge("inline-flex")}</div>
        </div>

        <div className="flex min-w-0 items-center gap-1">
          <div className="relative mr-1 hidden shrink-0 md:block">
            <Search size={15} aria-hidden className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-500" />
            <input ref={searchRef} type="search" value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={onSearchKey}
              placeholder="Search authorized pages" aria-label="Search authorized pages" aria-keyshortcuts="/ Control+K Meta+K"
              className={`h-9 w-56 rounded-md border border-line-control bg-white pl-9 pr-3 text-[13px] text-slate-900 shadow-[0_1px_2px_rgba(15,23,42,0.04)] transition-[border-color,box-shadow] duration-150 placeholder:text-slate-500 hover:border-slate-500 focus:border-navy-500 focus:outline-none focus:ring-2 focus:ring-navy-100 xl:w-72 ${q ? "" : "xl:pr-[5.5rem]"}`} />
            {!q && (
              <span aria-hidden className="pointer-events-none absolute right-2 top-1/2 hidden -translate-y-1/2 items-center gap-1 xl:flex">
                <kbd className={kbdCls}>/</kbd><kbd className={kbdCls}>{mac ? "⌘K" : "Ctrl K"}</kbd>
              </span>
            )}
            {hitList}
          </div>

          <Dropdown label={pending ? `Alerts, ${countOf(pending, "open item")}` : "Alerts"} menuClassName="w-72"
            buttonClassName={control} button={<><Bell size={17} aria-hidden />{dot}</>}>
            {alertItems}
          </Dropdown>

          <ThemeToggle className={control} iconSize={17} />
          <span aria-hidden className="mx-1.5 hidden h-6 w-px bg-slate-200 sm:block" />
          {accountMenu}
        </div>
        {pw && <ChangePassword onClose={() => setPw(false)} />}
      </header>
    );
  }

  return (
    <header className="sticky top-0 z-20 flex h-14 shrink-0 items-center gap-3 border-b border-slate-200 bg-white/95 px-4 backdrop-blur sm:px-6">
      <IconButton label="Open navigation" icon={Menu} onClick={onMenu} className="lg:hidden" />
      <div className="min-w-0 flex-1 overflow-x-clip"><Breadcrumb items={crumbs} />{watermark("mt-0.5 flex w-fit md:hidden")}</div>

      <div className="flex min-w-0 items-center gap-2">
        <div className="relative hidden shrink-0 md:block">
          <SearchInput value={q} onChange={(e) => setQ(e.target.value)} placeholder="Jump to…" aria-label="Jump to page" inputClassName="w-52 py-1"
            onKeyDown={onSearchKey} />
          {hitList}
        </div>

        <div className="hidden min-w-0 max-w-[240px] md:flex"><WorkContext /></div>

        {watermark("hidden md:flex")}
        <Dropdown label={pending ? `Notifications, ${countOf(pending, "open item")}` : "Notifications"} menuClassName="w-72"
          buttonClassName="relative inline-flex h-8 w-8 items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400"
          button={<><Bell size={16} aria-hidden />{dot}</>}>
          {alertItems}
        </Dropdown>

        {themeToggle}
        {accountMenu}
      </div>
      {pw && <ChangePassword onClose={() => setPw(false)} />}
    </header>
  );
}

/** Changing one's own password from the account menu (POST /auth/password; the Super Admin's menu opens it,
 *  components/PlatformShell.tsx). While the request runs the dialog cannot be closed (Escape, the backdrop, Close and
 *  Cancel do nothing) and the form is not sent again, so its outcome is always shown (H15, components/ui.tsx Modal).
 *  On success, focus moves to Done, which the result describes. The passwords live only in the form's state while it
 *  is open: never stored, logged or shown in a toast. */
export function ChangePassword({ onClose }: { onClose: () => void }) {
  const [done, setDone] = useState(false);
  const toast = useToast();
  const action = useAction();
  const doneRef = useRef<HTMLButtonElement>(null);
  const resultId = useId();
  useEffect(() => { if (done) doneRef.current?.focus(); }, [done]);
  return (
    <Modal open onClose={onClose} title="Change password" size="sm" busy={action.busy}>
      {done ? (
        <>
          <p id={resultId} role="status" className="text-[13px] text-emerald-800">Password changed. Your other sessions have been signed out.</p>
          <div className="mt-4 flex justify-end">
            <button ref={doneRef} type="button" className="btn-primary" aria-describedby={resultId} onClick={onClose}>Done</button>
          </div>
        </>
      ) : <PasswordForm action={action} busyLabel="Updating password…" onCancel={onClose}
          onChanged={async () => { toast("Password changed", "good"); setDone(true); }} />}
    </Modal>
  );
}

/** Shown instead of the app while the account still has a temporary password; the backend refuses every other call. */
function ForcedPasswordChange() {
  const { me, refresh, logout } = useAuth();
  return (
    <main className="flex min-h-screen items-center justify-center px-4">
      <div className="w-full max-w-sm">
        <div className="mb-5 flex justify-center"><Logo /></div>
        <div className="card p-5">
          <h1 className="text-base font-semibold text-slate-900">Set your own password</h1>
          <p className="mb-4 mt-1 text-[13px] text-slate-600">{shortName(me?.display_name)}, you signed in with a temporary password. Choose a new one to continue.</p>
          <PasswordForm currentLabel="Temporary password" submitLabel="Set password and continue" onChanged={refresh} />
          <button type="button" className="btn-ghost mt-3 w-full justify-center" onClick={logout}>Sign out</button>
        </div>
      </div>
    </main>
  );
}

/** Shown instead of the app until a platform Super Admin's sign-in is confirmed with a security key (or, with none yet,
 *  one is registered with the operator's enrolment code and then used). The session is then replaced by the confirmed
 *  one and the app opens; the account is read again so what the server says is what is shown. */
function SignInKeyConfirmation() {
  const { me, reloadAccess, logout } = useAuth();
  const [busy, setBusy] = useState(false);
  const [leaving, setLeaving] = useState(false);
  return (
    <main className="flex min-h-screen items-center justify-center px-4">
      <div className="w-full max-w-md">
        <div className="mb-5 flex justify-center"><Logo /></div>
        <div className="card space-y-3 p-5">
          <h1 className="text-base font-semibold text-slate-900">One more step, {shortName(me?.display_name)}</h1>
          <StepUpPanel onBusy={setBusy} onConfirmed={() => { void reloadAccess().catch(() => {}); }} />
          <button type="button" className="btn-ghost w-full justify-center" disabled={busy || leaving} aria-busy={leaving || undefined}
            onClick={() => { setLeaving(true); void logout(); }}>
            {leaving ? "Signing out…" : "Sign out"}
          </button>
        </div>
      </div>
    </main>
  );
}

const problemText = (p: SessionProblem | null) => !p ? ""
  : p.kind === "timeout" ? `The Zoiko Assure server didn't answer within ${SESSION_CHECK_TIMEOUT_MS / 1000} seconds.`
  : p.kind === "unreachable" ? "Couldn't reach the Zoiko Assure server. Check your connection."
  : p.kind === "unreadable" ? "The server's answer could not be read."
  : errText(p.error);

/** Shown instead of the app when the session check reached no verdict (lib/actor.tsx SessionProblem): the server did
 *  not answer in time, could not be reached, or answered with an error other than 401. The session was neither
 *  confirmed nor refused, so nothing protected is shown or requested, and the sign-in on this device is kept. Try again
 *  repeats the check (as happens by itself when the browser comes back online); Sign in again ends the session. */
function SessionUnconfirmed() {
  const { sessionProblem, refresh, logout } = useAuth();
  const [busy, setBusy] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const retry = async () => {
    if (busy) return;
    setBusy(true);
    try { await refresh(); } finally { setBusy(false); }
  };
  return (
    <main className="flex min-h-screen items-center justify-center px-4">
      <div className="w-full max-w-sm">
        <div className="mb-5 flex justify-center"><Logo /></div>
        <div className="card p-5">
          <h1 ref={heading} tabIndex={-1} className="text-base font-semibold text-slate-900 focus:outline-none">We couldn&apos;t confirm your session</h1>
          <p role="alert" className="mt-1 text-[13px] text-slate-600">{problemText(sessionProblem)}</p>
          <p className="mt-2 text-[13px] text-slate-600">Your sign-in on this device has been kept, so you can carry on as soon as the server confirms it. Nothing is shown until then.</p>
          <div className="mt-4 grid gap-2">
            <button type="button" className="btn-primary w-full justify-center" disabled={busy} aria-busy={busy} onClick={retry}>{busy ? "Checking…" : "Try again"}</button>
            <button type="button" className="btn-ghost w-full justify-center" onClick={() => void logout()}>Sign in again</button>
          </div>
          <p className="mt-3 text-[12px] text-slate-500">This page also checks again by itself when your connection comes back.</p>
        </div>
      </div>
    </main>
  );
}

/** `action`: the run state of a dialog that holds this form, so the dialog can stay open while the request runs (the
 *  form's own otherwise). `busyLabel`: the submit button's text while it runs (unchanged without one). */
function PasswordForm({ onChanged, onCancel, submitLabel = "Update password", busyLabel, currentLabel = "Current password", action }:
  { onChanged: () => Promise<void>; onCancel?: () => void; submitLabel?: string; busyLabel?: string; currentLabel?: string;
    action?: ReturnType<typeof useAction> }) {
  const [cur, setCur] = useState("");
  const [nw, setNw] = useState("");
  const [conf, setConf] = useState("");
  const mismatch = !!conf && conf !== nw;
  const own = useAction();
  const a = action ?? own;
  return (
    <>
      <ErrorBox error={a.error} />
      <form className="grid gap-3" onSubmit={(e) => {
        e.preventDefault();
        a.run(async () => { const r = await api("/auth/password", { method: "POST", json: { current_password: cur, new_password: nw } }); await onChanged(); return r; });
      }}>
        <Field label={currentLabel} htmlFor="pw-cur"><input id="pw-cur" type="password" autoComplete="current-password" className="input" value={cur} onChange={(e) => setCur(e.target.value)} /></Field>
        <Field label="New password" htmlFor="pw-new" hint="At least 10 characters, with upper- and lower-case letters and a digit.">
          <input id="pw-new" type="password" autoComplete="new-password" aria-describedby="pw-new-hint" className="input" value={nw} onChange={(e) => setNw(e.target.value)} />
        </Field>
        <Field label="Confirm new password" htmlFor="pw-conf" hint={mismatch ? <span className="text-red-700">Passwords don&apos;t match.</span> : undefined}>
          <input id="pw-conf" type="password" autoComplete="new-password" aria-invalid={mismatch} aria-describedby={mismatch ? "pw-conf-hint" : undefined}
            className="input" value={conf} onChange={(e) => setConf(e.target.value)} />
        </Field>
        <div className="flex justify-end gap-2">
          {onCancel && <button type="button" className="btn-ghost" disabled={a.busy} onClick={onCancel}>Cancel</button>}
          <button className="btn-primary" disabled={!cur || !nw || nw !== conf || a.busy}>{a.busy && busyLabel ? busyLabel : submitLabel}</button>
        </div>
      </form>
    </>
  );
}
