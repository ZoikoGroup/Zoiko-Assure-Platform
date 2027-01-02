"use client";

import { Button, StatusMark, type StatusKey } from "@/components/ds";
import { RegistrySection } from "@/components/PlatformAdmin";
import { count } from "@/components/platformQueue";
import { errText } from "@/lib/api";
import { outcomeReasons, verificationOf, type Release, type ReleaseVerification, type VerifierState } from "@/lib/sourceIntegrity";
import { VerificationBadge } from "./shared";

/* Needs attention: the releases a Super Admin would look at first, grouped by why. Three groups come from the
   verifications run on this page (nothing is verified to fill them), one from the release list itself. Selecting an
   entry opens the release's details. */

type Group = {
  key: string; title: string; tone: StatusKey; description: string; none: string;
  pick: (r: Release, v: ReleaseVerification) => boolean;
  /** One sentence on why this release is listed, in the backend's words where it gave any. */
  reason: (r: Release, v: ReleaseVerification) => string;
};

const GROUPS: Group[] = [
  {
    key: "invalid", title: "Invalid results", tone: "critical", none: "None among the releases verified on this page.",
    description: "At least one check failed: the release, its signature or something it binds does not match what was signed.",
    pick: (_r, v) => v.kind === "result" && v.run.report.outcome === "INVALID",
    reason: (_r, v) => {
      const c = v.kind === "result" ? outcomeReasons(v.run.report)[0] : undefined;
      return c ? `${c.check}: ${c.message}` : "A check failed.";
    },
  },
  {
    key: "unverifiable", title: "Unverifiable results", tone: "warning", none: "None among the releases verified on this page.",
    description: "No check failed, but some could not be decided. Not a failure, and not a valid result.",
    pick: (_r, v) => v.kind === "result" && v.run.report.outcome === "UNVERIFIABLE",
    reason: (_r, v) => (v.kind === "result" ? `Could not be decided: ${outcomeReasons(v.run.report).map((c) => c.check).join(", ")}.` : ""),
  },
  {
    key: "unchecked", title: "Could not be checked", tone: "unknown", none: "No verification on this page has gone unanswered.",
    description: "The verification got no usable answer, so nothing is known about the release from it. Try again.",
    pick: (_r, v) => v.kind === "failed",
    reason: (_r, v) => (v.kind === "failed" ? errText(v.run.error) : ""),
  },
  {
    key: "unbound", title: "No sources bound", tone: "info", none: "Every release's signed manifest names the sources it rests on.",
    description: "Their signed manifests name no requirement versions or source fingerprints, so their sources cannot be checked against what was signed.",
    pick: (r) => !r.manifest.requirements?.length,
    reason: (r) => (r.manifest.readable ? "Its signed manifest names no requirement versions." : "Its manifest could not be read."),
  },
];

export function SourceIntegrityAlerts({ releases, verification, onOpen }:
  { releases: Release[]; verification: VerifierState; onOpen: (id: string) => void }) {
  return (
    <RegistrySection title="Needs attention"
      description="Releases grouped by why they need a look. A release can appear in more than one group. Open a release for its details and its verification.">
      <ul className="grid gap-4 md:grid-cols-2">
        {GROUPS.map((g) => {
          const picked = releases.flatMap((r) => {
            const v = verificationOf(verification, r.content_release_id);
            return g.pick(r, v) ? [{ r, v }] : [];
          });
          return <AlertGroup key={g.key} group={g} picked={picked} onOpen={onOpen} />;
        })}
      </ul>
    </RegistrySection>
  );
}

function AlertGroup({ group, picked, onOpen }:
  { group: Group; picked: { r: Release; v: ReleaseVerification }[]; onOpen: (id: string) => void }) {
  return (
    <li className="flex flex-col rounded-card border border-line bg-surface-card p-4 shadow-card">
      <div className="flex items-start gap-3">
        <StatusMark status={picked.length ? group.tone : "verified"} />
        <div className="min-w-0 flex-1">
          <h3 className="type-secondary font-semibold text-fg">
            {group.title}{" "}<span className="ml-1 rounded-full bg-fg/10 px-1.5 type-caption tabular-nums text-fg-secondary">
              {picked.length}<span className="sr-only"> {picked.length === 1 ? "release" : "releases"}</span></span>
          </h3>
          <p className="type-caption text-fg-muted">{group.description}</p>
        </div>
      </div>
      {picked.length === 0 ? (
        <p className="mt-3 type-secondary text-fg-secondary">{group.none}</p>
      ) : (
        <ul aria-label={`${group.title}: ${count(picked.length, "release")}`} className="mt-3 divide-y divide-line">
          {picked.map(({ r, v }) => (
            <li key={r.content_release_id} className="flex flex-wrap items-start justify-between gap-x-3 gap-y-2 py-2.5 first:pt-0 last:pb-0">
              <div className="min-w-0 flex-[1_1_14rem]">
                <p className="break-words type-secondary font-medium text-fg">{r.label}</p>
                <p className="mt-0.5 break-words type-caption text-fg-secondary">{group.reason(r, v)}</p>
                {v.kind !== "none" && <div className="mt-1.5"><VerificationBadge v={v} size="sm" /></div>}
              </div>
              <Button size="sm" variant="secondary" onClick={() => onOpen(r.content_release_id)}>View<span className="sr-only"> details of {r.label}</span></Button>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}
