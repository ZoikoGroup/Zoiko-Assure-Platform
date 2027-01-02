"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import type { LucideIcon } from "lucide-react";
import { CircleOff, History, Library, Package, PencilOff, RefreshCw, ServerOff, TimerOff } from "lucide-react";
import { Alert, Button, EmptyState, ErrorState, Skeleton } from "@/components/ds";
import { RegistryHeading, RegistryScope, RegistrySection } from "@/components/PlatformAdmin";
import { count, fmtUtcSeconds } from "@/components/platformQueue";
import { usePageTitle } from "@/components/ui";
import { errText } from "@/lib/api";
import { BACKEND_DEPENDENCIES } from "@/lib/backendDependencies";
import { OUTCOME, listView, verificationOf, type Release } from "@/lib/sourceIntegrity";
import { ReleaseDetails } from "./ReleaseDetails";
import { ReleaseInventory } from "./ReleaseInventory";
import { SourceIntegrityAlerts } from "./SourceIntegrityAlerts";
import { SourceSummaryCards } from "./SourceSummaryCards";
import { useSourceIntegrityData } from "./useSourceIntegrityData";
import { VerificationHistory } from "./VerificationHistory";

/* Source Integrity, for the Zoiko Super Admin (Platform Control Plane, T20): the content releases this deployment
   distributes, the regulatory sources their signed manifests name, and their verification.

   LIVE DATA, TWO READS ONLY (useSourceIntegrityData.ts, lib/sourceIntegrity.ts): the release list
   (GET /catalog/releases), read when the page opens and on Refresh releases, and one release's verification
   (GET /catalog/releases/{id}/verify), sent only when the person clicks Verify, never on load, on a timer, on a refresh
   or while rendering. The backend records each new verification result in its audit trail. Results are kept on this
   page only. Every value shown is a field those reads returned; the outcome is the backend's (VALID, INVALID or
   UNVERIFIABLE) and is never derived here. While no trust anchor exists (BE-18) an intact release is UNVERIFIABLE. */
const TITLE = "Source Integrity";

export function PlatformSourceIntegrity() {
  const { setTitle } = usePageTitle();
  useEffect(() => { setTitle(TITLE); return () => setTitle(""); }, [setTitle]);

  const { releases, error, loading, loadedAt, reload, verification, verify } = useSourceIntegrityData();
  const [openId, setOpenId] = useState<string | null>(null);
  const view = listView({ releases, error });
  const list = useMemo(() => releases ?? [], [releases]);
  const byId = useMemo(() => new Map(list.map((r) => [r.content_release_id, r])), [list]);
  const labelOf = useCallback((id: string) => byId.get(id)?.label ?? id, [byId]);
  // The one place a verification is sent from: the Verify buttons' click handler (never an effect, a timer or a render).
  const onVerify = useCallback((r: Release) => { verify(r.content_release_id, r.label); }, [verify]);
  const open = openId ? byId.get(openId) : undefined;
  const latest = verification.runs[0];

  return (
    <div className="space-y-6">
      <RegistryHeading kicker="Zoiko platform administration" title={TITLE}
        actions={<div className="flex flex-wrap items-center gap-x-4 gap-y-2 xl:justify-end">
          <p className="type-caption text-fg-muted">
            Releases read:{" "}
            {loadedAt
              ? <time dateTime={loadedAt} className="font-semibold tabular-nums text-fg-secondary">{fmtUtcSeconds(loadedAt)}</time>
              : <span className="font-semibold text-fg-secondary">{loading ? "reading…" : "not yet"}</span>}
          </p>
          <Button variant="secondary" icon={RefreshCw} loading={loading} onClick={reload}>{loading ? "Reading…" : "Refresh releases"}</Button>
        </div>}>
        <p>Verify the content releases the platform distributes: the signed manifest, its signature, trust in the signer, and the regulatory sources each release rests on.</p>
      </RegistryHeading>
      <p role="status" aria-live="polite" className="sr-only">
        {loading ? "" : view === "denied" ? "You don't have access to the content releases."
          : view === "error" ? "The content releases could not be read."
          : view === "stale" ? "The content releases could not be read again."
          : releases ? `Content releases read: ${count(list.length, "release")}.` : ""}
      </p>
      <p role="status" aria-live="polite" className="sr-only">
        {latest ? `Verification of ${latest.label} ${latest.ok ? `finished: ${OUTCOME[latest.report.outcome].label}.` : "could not be completed."}` : ""}
      </p>

      <RegistryScope>
        <span className="font-semibold text-fg">Live data from this deployment.</span> Releases are read from the content catalogue when this
        page opens and when you choose Refresh releases. A release is verified only when you choose Verify: the backend then checks it and
        records each new result in its audit trail. No trust anchor for content-release signatures exists yet, so an intact release verifies
        as Unverifiable, never Valid.
      </RegistryScope>

      {view === "loading" ? <IntegrityLoading />
        : view === "denied" ? (
          <RegistrySection title="Release inventory">
            <ErrorState error={error} title="You don't have access to the content releases" />
          </RegistrySection>
        ) : view === "error" ? (
          <RegistrySection title="Release inventory">
            <ErrorState error={error} title="The content releases could not be read" onRetry={reload} />
          </RegistrySection>
        ) : view === "empty" ? (
          <RegistrySection title="Release inventory">
            <EmptyState icon={Package} title="No content releases"
              description="The content catalogue lists no release yet. Releases appear here once content operations publish them." />
          </RegistrySection>
        ) : (
          <div aria-busy={loading || undefined} className="space-y-6">
            {view === "stale" && (
              <Alert tone="critical" live="assertive" title="The content releases could not be read again">
                {errText(error)} The releases below are from the last successful read{loadedAt ? `, ${fmtUtcSeconds(loadedAt)}` : ""}.
              </Alert>
            )}
            <SourceSummaryCards releases={list} verification={verification} />
            <SourceIntegrityAlerts releases={list} verification={verification} onOpen={setOpenId} />
            <ReleaseInventory releases={list} verification={verification} onOpen={setOpenId} onVerify={onVerify} />
            <VerificationHistory runs={verification.runs} releases={byId} onOpenRelease={setOpenId} />
          </div>
        )}

      <TrustAnchorRequired />
      <NotAvailableHere />

      {open && (
        <ReleaseDetails key={open.content_release_id} release={open} v={verificationOf(verification, open.content_release_id)}
          labelOf={labelOf} onVerify={onVerify} onClose={() => setOpenId(null)} />
      )}
    </div>
  );
}

/* --------------------------------------------------------------------------------------- what is still missing */
const NOT_BUILT = (
  <span className="inline-flex items-center gap-1 rounded-chip border border-line bg-fg/5 px-1.5 text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-fg-muted">
    <ServerOff size={11} aria-hidden />Not built</span>
);

/** The backend item this screen still waits for (lib/backendDependencies.ts, BE-18): without a trust anchor no release
 *  can verify as Valid. Shown in the same form as the demonstration screens' "Backend required" panel. */
function TrustAnchorRequired() {
  const items = BACKEND_DEPENDENCIES["/source-integrity"];
  return (
    <RegistrySection title="Backend required" aside={NOT_BUILT}
      description="Listing and verifying releases are live. What the backend does not provide yet is listed here, numbered as in the Super Admin audit (SA1).">
      <ul className={`grid gap-3 ${items.length > 1 ? "lg:grid-cols-2" : ""}`}>
        {items.map((d) => (
          <li key={d.id} className="flex gap-3 rounded-card border border-dashed border-line-strong p-4">
            <ServerOff size={17} aria-hidden className="mt-0.5 shrink-0 text-fg-muted" />
            <div className="min-w-0">
              <p className="type-secondary font-semibold text-fg"><code className="type-code mr-1.5 text-fg-secondary">{d.id}</code>{d.title}</p>
              <dl className="mt-2 space-y-1.5 type-caption">
                <div><dt className="font-semibold text-fg-secondary">Needed</dt><dd className="text-fg-muted">{d.needs}</dd></div>
                <div><dt className="font-semibold text-fg-secondary">Today</dt><dd className="text-fg-muted">{d.today}</dd></div>
              </dl>
            </div>
          </li>
        ))}
      </ul>
    </RegistrySection>
  );
}

const NOT_AVAILABLE: { title: string; icon: LucideIcon; text: string }[] = [
  { title: "Earlier verifications", icon: History,
    text: "Results stay on this page only while it is open. The audit trail the backend keeps, and whether a given run was recorded in it, cannot be read here." },
  { title: "Automatic verification", icon: TimerOff,
    text: "Nothing is verified on a schedule, when the page opens or when the list is refreshed. Each verification runs only when you choose Verify." },
  { title: "Source records and texts", icon: Library,
    text: "The regulatory sources' own records and stored texts are not read here. The screen shows what each signed manifest names and what verification found." },
  { title: "Release management", icon: PencilOff, text: "Releases cannot be published, corrected, withdrawn or re-signed from this screen." },
];

function NotAvailableHere() {
  return (
    <RegistrySection title="Not available here"
      aside={<span className="inline-flex items-center gap-1 rounded-chip border border-line bg-fg/5 px-1.5 text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-fg-muted"><CircleOff size={11} aria-hidden />Not available</span>}
      description="What this screen does not do. These are its limits, not data.">
      <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {NOT_AVAILABLE.map((n) => (
          <li key={n.title} className="flex gap-3 rounded-card border border-dashed border-line-strong p-4">
            <n.icon size={17} aria-hidden className="mt-0.5 shrink-0 text-fg-muted" />
            <div className="min-w-0">
              <p className="type-secondary font-semibold text-fg-secondary">{n.title}</p>
              <p className="mt-0.5 type-caption text-fg-muted">{n.text}</p>
            </div>
          </li>
        ))}
      </ul>
    </RegistrySection>
  );
}

/* --------------------------------------------------------------------------------------------------- loading */
function IntegrityLoading() {
  return (
    <div role="status" aria-label="Loading the content releases" className="space-y-6">
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {[0, 1, 2, 3, 4, 5].map((i) => (
          <div key={i} className="space-y-3 rounded-card border border-line bg-surface-card p-5">
            <Skeleton className="h-4 w-32" /><Skeleton className="h-8 w-16" /><Skeleton className="h-3.5 w-3/4" />
          </div>
        ))}
      </div>
      <div className="rounded-panel border border-line bg-surface-card p-5 sm:p-6">
        <Skeleton className="h-5 w-56" />
        {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="mt-4 h-10 w-full" />)}
      </div>
    </div>
  );
}
