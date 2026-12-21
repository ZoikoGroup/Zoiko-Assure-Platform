"use client";

import { useState } from "react";
import { History } from "lucide-react";
import { Button, EmptyState, Modal, TBody, THead, Table, TabPanel, Tabs, Td, Th, Tr } from "@/components/ds";
import { RegistrySection } from "@/components/PlatformAdmin";
import { count } from "@/components/platformQueue";
import { errText } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { OUTCOME, type Outcome, type Release, type Run } from "@/lib/sourceIntegrity";
import { OutcomeBadge, VerificationBadge, fmtTimeUtc } from "./shared";
import { RunProblem, VerificationResult } from "./VerificationResult";

/* Verification results: every verification run on this page since it opened, newest first, filtered by result. They
   exist only in this page: leaving or reloading it clears them. The backend keeps its own record (content.verify in the
   audit trail), which this screen cannot read (BE-09). The first page shows STEP runs and "Show more" reveals the next
   STEP. Details opens a run's full report in a dialog. */

const STEP = 8;
type Filter = "ALL" | Outcome | "FAILED";
const FILTERS: { value: Filter; label: string }[] = [
  { value: "ALL", label: "All" }, { value: "INVALID", label: OUTCOME.INVALID.label }, { value: "UNVERIFIABLE", label: OUTCOME.UNVERIFIABLE.label },
  { value: "VALID", label: OUTCOME.VALID.label }, { value: "FAILED", label: "Could not be checked" },
];
const keyOf = (run: Run): Filter => (run.ok ? run.report.outcome : "FAILED");

/** A run's badge: its outcome, or "Could not be checked". */
function RunBadge({ run }: { run: Run }) {
  return run.ok ? <OutcomeBadge outcome={run.report.outcome} size="sm" />
    : <VerificationBadge v={{ kind: "failed", run }} size="sm" />;
}

/** What a run found, in a few words: its counts, or why it got no usable answer. */
function RunSummary({ run }: { run: Run }) {
  if (!run.ok) return <span className="type-caption text-fg-secondary">{errText(run.error)}</span>;
  const s = run.report.summary;
  return <span className="tabular-nums">{s.pass} passed · {s.fail} failed · {s.unverifiable} undecided</span>;
}

export function VerificationHistory({ runs, releases, onOpenRelease }:
  { runs: readonly Run[]; releases: Map<string, Release>; onOpenRelease: (id: string) => void }) {
  const [filter, setFilter] = useState<Filter>("ALL");
  const [shown, setShown] = useState(STEP);
  const [open, setOpen] = useState<Run | null>(null);
  const rows = runs.filter((r) => filter === "ALL" || keyOf(r) === filter);
  const visible = rows.slice(0, shown);
  const more = Math.min(STEP, rows.length - visible.length);
  const choose = (f: string) => { setFilter(f as Filter); setShown(STEP); };
  const openRelease = (run: Run) => { setOpen(null); onOpenRelease(run.releaseId); };
  const tabs = FILTERS.map((f) => ({ value: f.value, label: f.label, count: runs.filter((r) => f.value === "ALL" || keyOf(r) === f.value).length }));
  const filterLabel = FILTERS.find((f) => f.value === filter)?.label.toLowerCase() ?? "";

  return (
    <RegistrySection title="Verification results"
      aside={<span className="type-caption text-fg-muted">{count(runs.length, "run")} on this page</span>}
      description="The verifications run on this page since it opened, newest first. They are not kept when you leave or reload the page. The backend records each result for your account in its audit trail the first time it is seen and whenever it changes; that trail cannot be read here.">
      <Tabs id="si-results" label="Filter verification results" variant="pills" value={filter} onChange={choose} items={tabs} />
      <TabPanel id="si-results" value={filter} className="mt-4 rounded-card">
        {rows.length === 0 ? (
          filter === "ALL"
            ? <EmptyState compact icon={History} title="No verification run yet"
              description="Choose Verify on a release to check it. Nothing is verified until you do." />
            : <EmptyState compact icon={History} title={`No ${filterLabel} results`} description="No verification run on this page has this result." />
        ) : (
          <>
            <ul aria-label="Verification runs" className="grid gap-3 md:grid-cols-2 xl:hidden">
              {visible.map((run) => (
                <li key={run.seq}>
                  <article aria-label={`Run ${run.seq}, ${run.label}`} className="flex h-full flex-col rounded-card border border-line bg-surface-card p-4 shadow-card">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <p className="break-words type-secondary font-semibold text-fg">{run.label}</p>
                        <p className="type-caption text-fg-muted">Run {run.seq} · <time dateTime={run.at}>{fmtDate(run.at, true)}</time></p>
                      </div>
                      <span className="shrink-0"><RunBadge run={run} /></span>
                    </div>
                    <p className="mt-3 type-secondary text-fg"><RunSummary run={run} /></p>
                    <div className="mt-auto pt-3">
                      <Button size="sm" variant="secondary" onClick={() => setOpen(run)}>Details<span className="sr-only"> of run {run.seq}, {run.label}</span></Button>
                    </div>
                  </article>
                </li>
              ))}
            </ul>
            <div className="hidden xl:block">
              <Table caption={`Verification results on this page, ${filter === "ALL" ? "all results" : `${filterLabel} results`}, newest first.`} minWidth="54rem">
                <THead>
                  <tr>
                    <Th>Run</Th><Th>Release</Th><Th>Answer received</Th><Th>Result</Th><Th>Checks</Th>
                    <Th><span className="sr-only">Details</span></Th>
                  </tr>
                </THead>
                <TBody>
                  {visible.map((run) => (
                    <Tr key={run.seq}>
                      <Td className="align-top tabular-nums">{run.seq}</Td>
                      <Td className="align-top"><span className="break-words font-medium">{run.label}</span></Td>
                      <Td className="align-top whitespace-nowrap tabular-nums"><time dateTime={run.at}>{fmtDate(run.at)}<span className="block type-caption text-fg-muted">{fmtTimeUtc(run.at)}</span></time></Td>
                      <Td className="align-top"><RunBadge run={run} /></Td>
                      <Td className="align-top max-w-sm"><RunSummary run={run} /></Td>
                      <Td align="right" className="align-top"><Button size="sm" variant="secondary" onClick={() => setOpen(run)}>Details<span className="sr-only"> of run {run.seq}, {run.label}</span></Button></Td>
                    </Tr>
                  ))}
                </TBody>
              </Table>
            </div>
            <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
              <p className="type-caption text-fg-muted" aria-live="polite">Showing {visible.length} of {count(rows.length, "run")}</p>
              <div className="flex gap-2">
                {more > 0 && <Button size="sm" variant="secondary" onClick={() => setShown(shown + STEP)}>Show {more} more</Button>}
                {shown > STEP && <Button size="sm" variant="ghost" onClick={() => setShown(STEP)}>Show fewer</Button>}
              </div>
            </div>
          </>
        )}
      </TabPanel>

      {open && (
        <Modal open onClose={() => setOpen(null)} size="lg" title={`Verification of ${open.label}`}
          description={<>Run {open.seq} on this page · answer received <time dateTime={open.at}>{fmtDate(open.at, true)}</time></>}
          footer={<>
            <Button variant="secondary" onClick={() => setOpen(null)}>Close</Button>
            {releases.has(open.releaseId) && <Button variant="primary" onClick={() => openRelease(open)}>View release details</Button>}
          </>}>
          {open.ok ? (
            <VerificationResult run={open} release={releases.has(open.releaseId) ? (
              <button type="button" onClick={() => openRelease(open)}
                className="rounded text-left font-medium text-accent-fg underline decoration-accent-fg/40 underline-offset-4 hover:decoration-accent-fg">
                {open.label}<span className="sr-only">: view release details</span>
              </button>
            ) : <span className="font-medium">{open.label}</span>} />
          ) : <RunProblem run={open} />}
        </Modal>
      )}
    </RegistrySection>
  );
}
