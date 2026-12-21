"use client";

import { useId } from "react";
import { History, Library, ListChecks, Package, ShieldQuestion, ShieldX } from "lucide-react";
import { KpiCard } from "@/components/ds";
import { count } from "@/components/platformQueue";
import { fmtDate } from "@/lib/format";
import { OUTCOME, type Release, type VerifierState } from "@/lib/sourceIntegrity";
import { fmtTimeUtc } from "./shared";

/* The summary figures, each counted from what is on the page: the release list as read, and the verifications run on
   this page. Nothing is read separately, and no figure is kept after the page closes. */
export function SourceSummaryCards({ releases, verification }: { releases: Release[]; verification: VerifierState }) {
  const headingId = useId();
  const published = releases.filter((r) => r.status === "PUBLISHED").length;
  const corrections = releases.filter((r) => r.is_correction).length;
  const naming = releases.filter((r) => (r.manifest.requirements?.length ?? 0) > 0);
  const sources = new Set(naming.flatMap((r) => (r.manifest.requirements ?? []).flatMap((q) => (q.source_id ? [q.source_id] : []))));
  const results = [...verification.latest.values()].flatMap((run) => (run.ok ? [run.report.outcome] : []));
  const valid = results.filter((o) => o === "VALID").length;
  const invalid = results.filter((o) => o === "INVALID").length;
  const unverifiable = results.filter((o) => o === "UNVERIFIABLE").length;
  const last = verification.runs[0];

  return (
    <section aria-labelledby={headingId}>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h2 id={headingId} className="type-secondary font-semibold text-fg-secondary">Integrity summary</h2>
        <span className="type-caption text-fg-muted">Counted from the release list and the verifications run on this page.</span>
      </div>
      <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <li><KpiCard label="Content releases" icon={Package} value={releases.length}
          hint={`${published} published · ${count(corrections, "correction")}`} /></li>
        <li><KpiCard label="Regulatory sources named" icon={Library} value={sources.size}
          hint={`In the signed manifests of ${naming.length} of ${count(releases.length, "release")}`} /></li>
        <li><KpiCard label="Checked on this page" icon={ListChecks} value={results.length}
          hint={`${valid} valid · ${invalid} invalid · ${unverifiable} unverifiable. Not kept after you leave this page.`} /></li>
        <li><KpiCard label="Invalid results" tone={invalid ? "critical" : "neutral"} icon={ShieldX} value={invalid}
          hint="At least one check failed" /></li>
        <li><KpiCard label="Unverifiable results" tone={unverifiable ? "warning" : "neutral"} icon={ShieldQuestion} value={unverifiable}
          hint="None failed, but at least one check, such as trust in the signing key, could not be decided" /></li>
        <li>
          <KpiCard label="Last verification on this page" icon={History}
            value={last ? <time dateTime={last.at}>{fmtTimeUtc(last.at)}</time> : "None"}
            hint={last
              ? `${fmtDate(last.at)} · ${last.label} · ${last.ok ? OUTCOME[last.report.outcome].label : "Could not be checked"}`
              : "Nothing is verified until you choose Verify on a release"} />
        </li>
      </ul>
    </section>
  );
}
