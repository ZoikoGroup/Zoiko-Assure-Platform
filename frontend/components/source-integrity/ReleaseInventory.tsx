"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { RotateCcw, SearchX } from "lucide-react";
import {
  Button, DescriptionList, EmptyState, Field, Pagination, SearchInput, Select, TBody, THead, Table, Td, Th, Tr,
} from "@/components/ds";
import { RegistrySection, SortChip } from "@/components/PlatformAdmin";
import { count } from "@/components/platformQueue";
import { fmtDate } from "@/lib/format";
import {
  OUTCOME, codeLabel, verificationOf, verificationRank, type Release, type ReleaseVerification, type VerifierState,
} from "@/lib/sourceIntegrity";
import { Missing, ReleaseFlags, VerificationBadge, VerifyButton, fmtTimeUtc } from "./shared";

/* The release inventory: search, filters, sorting and pagination, all on the releases already read. As elsewhere in the
   Super Admin, rows are stacked cards below 1280px (where the columns do not fit beside the sidebar) and a table from
   1280px, both driven by the same sort state. Each row's Verify sends that release's verification, and only on click. */

const PAGE_SIZE = 8;

type SortKey = "published" | "label" | "result";
type Sort = { key: SortKey; dir: "asc" | "desc" };
/** Newest first, as the backend lists them. */
const DEFAULT_SORT: Sort = { key: "published", dir: "desc" };
/** The direction a column sorts in when first chosen: newest first, labels A to Z, most urgent result first. */
const FIRST_DIR: Record<SortKey, Sort["dir"]> = { published: "desc", label: "asc", result: "asc" };
const SORTS: { key: SortKey; label: string }[] = [
  { key: "published", label: "Published" }, { key: "label", label: "Release" }, { key: "result", label: "Verification" },
];

type ResultFilter = "" | "NONE" | "VALID" | "INVALID" | "UNVERIFIABLE" | "FAILED";
type Filters = { q: string; changeClass: string; sources: "" | "NAMED" | "NONE"; result: ResultFilter };
const NO_FILTERS: Filters = { q: "", changeClass: "", sources: "", result: "" };
const RESULT_OPTIONS: { value: ResultFilter; label: string }[] = [
  { value: "", label: "All results" }, { value: "NONE", label: "Not verified on this page" },
  { value: "INVALID", label: OUTCOME.INVALID.label }, { value: "UNVERIFIABLE", label: OUTCOME.UNVERIFIABLE.label },
  { value: "VALID", label: OUTCOME.VALID.label }, { value: "FAILED", label: "Could not be checked" },
];

/** Which result filter a release's verification falls under; one being verified keeps its last result. */
function resultOf(v: ReleaseVerification): ResultFilter {
  if (v.kind === "result") return v.run.report.outcome;
  if (v.kind === "failed") return "FAILED";
  if (v.kind === "running" && v.last) return v.last.ok ? v.last.report.outcome : "FAILED";
  return "NONE";
}

const named = (r: Release) => r.manifest.requirements?.length ?? 0;
const byLabel = (a: Release, b: Release) => a.label.localeCompare(b.label);
/** Newest first by publication, then by the cell's record sequence (the backend's own order). */
const byPublished = (a: Release, b: Release) =>
  (a.published_at ?? "").localeCompare(b.published_at ?? "") || (a.cell_received_seq ?? 0) - (b.cell_received_seq ?? 0);

function Published({ r }: { r: Release }) {
  if (!r.published_at) return <Missing>Not recorded</Missing>;
  return (
    <time dateTime={r.published_at} className="whitespace-nowrap tabular-nums">
      {fmtDate(r.published_at)}<span className="block type-caption text-fg-muted">{fmtTimeUtc(r.published_at)}</span>
    </time>
  );
}

function Sources({ r }: { r: Release }) {
  if (!r.manifest.readable) return <Missing>Manifest unreadable</Missing>;
  const n = named(r);
  return n ? <span className="tabular-nums">{count(n, "requirement version")}</span> : <Missing>None named</Missing>;
}

/** The release's result on this page, with when its answer arrived. */
function Result({ v }: { v: ReleaseVerification }) {
  const at = v.kind === "result" || v.kind === "failed" ? v.run.at : null;
  return (
    <span className="grid justify-items-start gap-0.5">
      <VerificationBadge v={v} size="sm" />
      {at && <time dateTime={at} className="type-caption tabular-nums text-fg-muted">{fmtTimeUtc(at)}</time>}
    </span>
  );
}

export function ReleaseInventory({ releases, verification, onOpen, onVerify }:
  { releases: Release[]; verification: VerifierState; onOpen: (id: string) => void; onVerify: (r: Release) => void }) {
  const [f, setF] = useState<Filters>(NO_FILTERS);
  const [sort, setSort] = useState<Sort>(DEFAULT_SORT);
  const [page, setPage] = useState(1);
  const [said, setSaid] = useState("");
  const listTop = useRef<HTMLDivElement>(null);
  const vOf = (r: Release) => verificationOf(verification, r.content_release_id);

  const changeClasses = useMemo(() => [...new Set(releases.flatMap((r) => (r.manifest.change_class ? [r.manifest.change_class] : [])))]
    .sort().map((value) => ({ value, label: codeLabel(value) })), [releases]);

  const filtered = useMemo(() => {
    const q = f.q.trim().toLocaleLowerCase();
    const of = (r: Release) => verificationOf(verification, r.content_release_id);
    const compare = (a: Release, b: Release) => {
      const r = sort.key === "label" ? byLabel(a, b) : sort.key === "published" ? byPublished(a, b) : verificationRank(of(a)) - verificationRank(of(b));
      return (sort.dir === "asc" ? r : -r) || byLabel(a, b);
    };
    return releases
      .filter((r) => (!q || [r.label, r.changelog ?? "", r.content_release_id].some((s) => s.toLocaleLowerCase().includes(q)))
        && (!f.changeClass || r.manifest.change_class === f.changeClass)
        && (!f.sources || (f.sources === "NAMED") === named(r) > 0)
        && (!f.result || resultOf(of(r)) === f.result))
      .sort(compare);
  }, [releases, verification, f, sort]);

  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const current = Math.min(page, pageCount);
  const rows = filtered.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE);
  const filtering = f.q.trim() !== "" || f.changeClass !== "" || f.sources !== "" || f.result !== "";
  const changed = filtering || sort.key !== DEFAULT_SORT.key || sort.dir !== DEFAULT_SORT.dir;
  const summary = filtering ? `${filtered.length} of ${count(releases.length, "release")} match` : count(releases.length, "release");

  // The match count is announced once typing pauses, not on every keystroke.
  useEffect(() => {
    const t = window.setTimeout(() => setSaid(filtering ? (filtered.length ? summary : "No releases match") : ""), 600);
    return () => window.clearTimeout(t);
  }, [filtering, filtered.length, summary]);

  const update = (next: Partial<Filters>) => { setF({ ...f, ...next }); setPage(1); };
  const reset = () => { setF(NO_FILTERS); setSort(DEFAULT_SORT); setPage(1); };
  const toggle = (key: SortKey) => {
    setSort((s) => (s.key === key ? { key, dir: s.dir === "asc" ? "desc" : "asc" } : { key, dir: FIRST_DIR[key] }));
    setPage(1);
  };
  const dir = (key: SortKey) => (sort.key === key ? sort.dir : null);
  const goTo = (p: number) => {
    setPage(p);
    // Bring the top of the list back into view when the new page starts above the screen.
    const el = listTop.current;
    if (el && el.getBoundingClientRect().top < 0) el.scrollIntoView({ block: "start" });
  };

  return (
    <RegistrySection title="Release inventory" aside={<span className="type-caption text-fg-muted">{count(releases.length, "release")}</span>}
      description="The content releases this deployment distributes, as the content catalogue lists them. Search, filter and sort them, verify one, or open it for its details, its sources and its verification.">
      <form role="search" aria-label="Filter releases" onSubmit={(e) => e.preventDefault()}
        className="grid gap-3 md:grid-cols-3 xl:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))]">
        <Field label="Search releases" className="md:col-span-3 xl:col-span-1">
          <SearchInput placeholder="Label, changelog or release ID" maxLength={100} value={f.q} autoComplete="off"
            onChange={(e) => update({ q: e.target.value })} onClear={() => update({ q: "" })} />
        </Field>
        <Field label="Change class">
          <Select value={f.changeClass} onChange={(e) => update({ changeClass: e.target.value })}
            options={[{ value: "", label: "All change classes" }, ...changeClasses]} />
        </Field>
        <Field label="Sources">
          <Select value={f.sources} onChange={(e) => update({ sources: e.target.value as Filters["sources"] })}
            options={[{ value: "", label: "All releases" }, { value: "NAMED", label: "Names its sources" }, { value: "NONE", label: "Names no sources" }]} />
        </Field>
        <Field label="Verification">
          <Select value={f.result} onChange={(e) => update({ result: e.target.value as ResultFilter })} options={RESULT_OPTIONS} />
        </Field>
      </form>

      <div ref={listTop} className="mt-4 flex scroll-mt-6 flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <p className="type-caption font-semibold text-fg-secondary">{summary}</p>
        <Button size="sm" variant="ghost" icon={RotateCcw} onClick={reset} disabled={!changed}>Reset filters</Button>
      </div>
      <p role="status" aria-live="polite" className="sr-only">{said}</p>

      <div className="mt-3">
        {filtered.length === 0 ? (
          <div className="rounded-card border border-dashed border-line-strong">
            <EmptyState icon={SearchX} title="No releases match" description="No release matches this search and these filters."
              action={<Button size="sm" variant="secondary" onClick={reset}>Reset filters</Button>} />
          </div>
        ) : (
          <>
            <div role="group" aria-label="Sort releases" className="mb-3 flex flex-wrap items-center gap-2 xl:hidden">
              <span className="type-caption text-fg-muted">Sort by</span>
              {SORTS.map((s) => <SortChip key={s.key} label={s.label} dir={dir(s.key)} onSort={() => toggle(s.key)} />)}
            </div>
            <ul aria-label="Releases" className="grid gap-3 md:grid-cols-2 xl:hidden">
              {rows.map((r) => {
                const v = vOf(r);
                return (
                  <li key={r.content_release_id}>
                    <article aria-label={r.label} className="flex h-full flex-col rounded-card border border-line bg-surface-card p-4 shadow-card">
                      <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-2">
                        <div className="min-w-0 flex-[1_1_12rem]">
                          <p className="break-words type-secondary font-semibold text-fg">{r.label}</p>
                          <p className="break-all type-code text-fg-muted">{r.content_release_id}</p>
                        </div>
                        <Result v={v} />
                      </div>
                      {r.changelog && <p className="mt-2 break-words type-caption text-fg-secondary">{r.changelog}</p>}
                      <div className="mt-2"><ReleaseFlags release={r} /></div>
                      <DescriptionList columns={2} className="mt-3" items={[
                        ["Published", <Published key="p" r={r} />],
                        ["Released by", r.released_by ?? <Missing key="b">Not recorded</Missing>],
                        ["Change class", r.manifest.change_class ? codeLabel(r.manifest.change_class) : <Missing key="c">Not recorded</Missing>],
                        ["Sources named", <Sources key="s" r={r} />],
                      ]} />
                      <div className="mt-auto flex flex-wrap gap-2 pt-3">
                        <VerifyButton release={r} v={v} onVerify={onVerify} />
                        <Button size="sm" variant="ghost" onClick={() => onOpen(r.content_release_id)}>View details<span className="sr-only"> of {r.label}</span></Button>
                      </div>
                    </article>
                  </li>
                );
              })}
            </ul>
            <div className="hidden xl:block">
              <Table caption="Release inventory. The Release, Published and Verification column headings sort the list." minWidth="54rem">
                <THead>
                  <tr>
                    <Th sort={dir("label")} onSort={() => toggle("label")}>Release · changelog</Th>
                    <Th sort={dir("published")} onSort={() => toggle("published")}>Published</Th>
                    {/* Two-word headings may wrap, so the table fits beside the sidebar at 1280px. */}
                    <Th><span className="whitespace-normal">Change class</span></Th>
                    <Th><span className="whitespace-normal">Sources named</span></Th>
                    <Th sort={dir("result")} onSort={() => toggle("result")}>Verification</Th>
                    <Th><span className="sr-only">Actions</span></Th>
                  </tr>
                </THead>
                <TBody>
                  {rows.map((r) => {
                    const v = vOf(r);
                    return (
                      <Tr key={r.content_release_id}>
                        <Td className="align-top">
                          <span className="flex flex-wrap items-center gap-x-2 gap-y-1"><span className="break-words font-semibold">{r.label}</span><ReleaseFlags release={r} /></span>
                          {r.changelog && <span className="block max-w-md break-words type-caption text-fg-secondary">{r.changelog}</span>}
                          <span className="block type-code text-fg-muted">{r.content_release_id}</span>
                        </Td>
                        <Td className="align-top">
                          <Published r={r} />
                          {r.released_by && <span className="block type-caption text-fg-muted">by {r.released_by}</span>}
                        </Td>
                        <Td className="align-top text-fg-secondary">{r.manifest.change_class ? codeLabel(r.manifest.change_class) : <Missing>Not recorded</Missing>}</Td>
                        <Td className="align-top"><Sources r={r} /></Td>
                        <Td className="align-top"><Result v={v} /></Td>
                        <Td align="right" className="align-top">
                          <span className="inline-flex flex-wrap justify-end gap-2">
                            <VerifyButton release={r} v={v} onVerify={onVerify} />
                            <Button size="sm" variant="ghost" onClick={() => onOpen(r.content_release_id)}>Details<span className="sr-only"> of {r.label}</span></Button>
                          </span>
                        </Td>
                      </Tr>
                    );
                  })}
                </TBody>
              </Table>
            </div>
            {pageCount > 1 && (
              <div className="mt-4">
                <Pagination page={current} pageCount={pageCount} onPageChange={goTo} total={filtered.length} pageSize={PAGE_SIZE} label="Release inventory pages" />
              </div>
            )}
          </>
        )}
      </div>
    </RegistrySection>
  );
}
