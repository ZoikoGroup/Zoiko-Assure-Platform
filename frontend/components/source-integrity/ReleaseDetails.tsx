"use client";

import { useId, useRef } from "react";
import type { ReactNode, RefObject } from "react";
import { ArrowDown } from "lucide-react";
import { Alert, DescriptionList } from "@/components/ds";
import { Drawer } from "@/components/ui";
import { count } from "@/components/platformQueue";
import { fmtDate } from "@/lib/format";
import { codeLabel, type Release, type ReleaseVerification } from "@/lib/sourceIntegrity";
import { Missing, ReleaseFlags, VerificationBadge, VerifyButton } from "./shared";
import { RunProblem, VerificationResult } from "./VerificationResult";

/* One release, read-only, from the list already on screen (no further read), and its verification on this page. The
   drawer follows the existing Super Admin detail pattern (Users & Roles): focus moves into it, Escape and Close return
   focus to the button that opened it. Verify here is the same click-only action as in the inventory. */

function Section({ title, aside, headingRef, children }:
  { title: string; aside?: ReactNode; headingRef?: RefObject<HTMLHeadingElement | null>; children: ReactNode }) {
  const id = useId();
  return (
    <section aria-labelledby={id} className="scroll-mt-4">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <h4 id={id} ref={headingRef} tabIndex={headingRef ? -1 : undefined} className="rounded type-secondary font-semibold text-fg">{title}</h4>{aside}
      </div>
      {children}
    </section>
  );
}

const code = (value: string | null, none = "Not recorded") =>
  value ? <code className="break-all type-code">{value}</code> : <Missing>{none}</Missing>;
const hash = (value: string | null, none = "Not recorded") => value
  ? <code className="block break-all rounded-control border border-line bg-surface-raised px-2 py-1.5 type-code text-fg">{value}</code>
  : <Missing>{none}</Missing>;

export function ReleaseDetails({ release: r, v, labelOf, onVerify, onClose }:
  { release: Release; v: ReleaseVerification; labelOf: (id: string) => string; onVerify: (r: Release) => void; onClose: () => void }) {
  const m = r.manifest;
  const verificationHeading = useRef<HTMLHeadingElement>(null);
  // The dialog focuses the first control in its body when it opens. This shortcut is that control, so the drawer opens
  // at its top (the release and its result) instead of scrolling down to the Verify button.
  const toVerification = () => {
    verificationHeading.current?.scrollIntoView({ block: "start" });
    verificationHeading.current?.focus({ preventScroll: true });
  };
  const g = m.golden_vectors;
  const s = r.shadow_summary;

  return (
    <Drawer open onClose={onClose} title={r.label} width="max-w-2xl">
      <div className="space-y-6">
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <VerificationBadge v={v} />
            <ReleaseFlags release={r} />
            <button type="button" onClick={toVerification}
              className="ml-auto inline-flex items-center gap-1 rounded type-caption font-semibold text-accent-fg underline-offset-4 hover:underline">
              Go to verification<ArrowDown size={13} aria-hidden />
            </button>
          </div>
          {r.is_correction && (
            <Alert tone="info" title="This release is a correction">
              It corrects {r.corrects_release_id ? <span className="font-medium">{labelOf(r.corrects_release_id)}</span> : "an earlier release"}.
              {r.correction_reason ? ` Reason recorded: ${r.correction_reason}` : " No reason is recorded."}
            </Alert>
          )}
          {r.corrected_by_release_ids.length > 0 && (
            <Alert tone="info" title="A later release corrects this one">
              Corrected by {r.corrected_by_release_ids.map(labelOf).join(", ")}.
            </Alert>
          )}
        </div>

        <Section title="Release">
          <DescriptionList columns={2} items={[
            ["Label", r.label],
            ["Release ID", code(r.content_release_id)],
            ["Status", r.status ? codeLabel(r.status) : <Missing key="s">Not recorded</Missing>],
            ["Published", r.published_at ? <time key="p" dateTime={r.published_at} className="tabular-nums">{fmtDate(r.published_at, true)}</time> : <Missing key="p">Not recorded</Missing>],
            ["Released by", r.released_by ?? <Missing key="b">Not recorded</Missing>],
            ["Change class", m.change_class ? codeLabel(m.change_class) : <Missing key="c">Not recorded</Missing>],
            ["Golden vectors", g ? <span key="g" className="tabular-nums">{g.passed} of {g.total} passed{g.evaluator_build ? <span className="block type-caption text-fg-muted">{g.evaluator_build}</span> : null}</span> : <Missing key="g">Not recorded</Missing>],
            ["Reviewers", m.reviewers.length ? <span key="r" className="grid gap-0.5">{m.reviewers.map((x) => <span key={x.role}>{codeLabel(x.role)}: {x.actor}</span>)}</span> : <Missing key="r">Not recorded</Missing>],
            ["Record sequence", r.cell_received_seq !== null ? <span key="q" className="tabular-nums">{r.cell_received_seq}</span> : <Missing key="q">Not recorded</Missing>],
            ["Signer key ID", code(r.signer_key_id)],
            ...(m.supersedes ? [["Supersedes", code(m.supersedes)] as [ReactNode, ReactNode]] : []),
            ...(m.rollback_parent ? [["Rollback parent", code(m.rollback_parent)] as [ReactNode, ReactNode]] : []),
          ]} />
          <div className="mt-3 min-w-0">
            <p className="type-caption text-fg-muted">Manifest hash (SHA-256, as recorded)</p>
            <div className="mt-1">{hash(r.manifest_hash)}</div>
          </div>
        </Section>

        <Section title="Changelog">
          {r.changelog ? <p className="type-secondary text-fg-secondary">{r.changelog}</p> : <p className="type-secondary"><Missing>No changelog recorded.</Missing></p>}
        </Section>

        <Section title="Regulatory sources in the signed manifest" aside={m.requirements?.length ? <span className="type-caption text-fg-muted">{count(m.requirements.length, "requirement version")}</span> : undefined}>
          {!m.readable ? <p className="type-secondary"><Missing>The release&apos;s manifest could not be read, so the sources it names are not known.</Missing></p>
            : !m.requirements?.length ? (
              <p className="type-secondary"><Missing>The signed manifest names no requirement versions or source fingerprints, so the sources this release rests on cannot be checked against what was signed.</Missing></p>
            ) : (
              <ul className="space-y-3">
                {m.requirements.map((q) => (
                  <li key={q.requirement_version_id} className="rounded-card border border-line p-3.5">
                    <p className="type-secondary font-semibold text-fg">{q.requirement_key ?? <Missing>Requirement key not recorded</Missing>}{q.locator && <span className="font-normal text-fg-secondary"> · {q.locator}</span>}</p>
                    <DescriptionList columns={2} className="mt-2" items={[
                      ["Authoritative reference", q.source_locator ?? <Missing key="l">Not recorded</Missing>],
                      ["Provisions bound", <span key="n" className="tabular-nums">{q.provision_count}</span>],
                      ["Source ID", code(q.source_id)],
                      ["Requirement version ID", code(q.requirement_version_id)],
                    ]} />
                    <div className="mt-2 min-w-0">
                      <p className="type-caption text-fg-muted">Source fingerprint (SHA-256 of the stored source content, as signed)</p>
                      <div className="mt-1">{hash(q.source_fingerprint)}</div>
                    </div>
                  </li>
                ))}
              </ul>
            )}
        </Section>

        <Section title="Rule versions" aside={<span className="type-caption text-fg-muted">{count(m.rule_versions.length, "rule version")}</span>}>
          {m.rule_versions.length === 0 ? <p className="type-secondary"><Missing>The manifest carries no rule version.</Missing></p> : (
            <ul className="divide-y divide-line rounded-card border border-line">
              {m.rule_versions.map((x) => (
                <li key={x.rule_version_id} className="grid gap-1 px-3 py-2.5">
                  <code className="break-all type-code text-fg">{x.rule_version_id}</code>
                  <span className="type-caption text-fg-secondary">
                    Valid from {x.valid_from ? fmtDate(x.valid_from) : "a date not recorded"}{x.valid_to ? ` to ${fmtDate(x.valid_to)}` : ", open-ended"}
                    {x.source_mapping_count !== null ? ` · ${count(x.source_mapping_count, "source mapping")} bound` : ""}
                  </span>
                  {x.ast_sha256 && <span className="break-all type-caption text-fg-muted">AST hash <code className="type-code">{x.ast_sha256}</code></span>}
                </li>
              ))}
            </ul>
          )}
        </Section>

        {s && (
          <Section title="Shadow evaluation">
            <DescriptionList columns={2} items={[
              ["Subjects evaluated", s.subjects_evaluated !== null ? <span key="e" className="tabular-nums">{s.subjects_evaluated}</span> : <Missing key="e">Not recorded</Missing>],
              ["Execution errors", s.execution_errors !== null ? <span key="x" className="tabular-nums">{s.execution_errors}</span> : <Missing key="x">Not recorded</Missing>],
              ["Adopted-determination conflicts", s.adopted_determination_conflicts !== null ? <span key="c" className="tabular-nums">{s.adopted_determination_conflicts}</span> : <Missing key="c">Not recorded</Missing>],
              ["Completed", s.completed_at ? <time key="t" dateTime={s.completed_at} className="tabular-nums">{fmtDate(s.completed_at, true)}</time> : <Missing key="t">Not recorded</Missing>],
            ]} />
            {s.note && <p className="mt-2 type-caption text-fg-muted">{s.note}</p>}
          </Section>
        )}

        <Section title="Verification" headingRef={verificationHeading}>
          <div className="space-y-4">
            <div className="flex flex-col items-start gap-2 rounded-card border border-dashed border-line-strong p-3.5">
              <VerifyButton release={r} v={v} onVerify={onVerify} size="md" variant="primary" />
              <p className="type-caption text-fg-muted">
                {v.kind === "running" ? "Verifying this release. The result appears here when the answer arrives."
                  : "Checks the signed manifest, the signature, trust in the signer, and the rule versions, requirement versions and sources the release binds. Runs only when you choose it; the backend records the result."}
              </p>
            </div>
            {v.kind === "result" && <VerificationResult run={v.run} />}
            {v.kind === "failed" && <RunProblem run={v.run} />}
            {v.kind === "none" && <p className="type-secondary"><Missing>Not verified on this page yet. Nothing is verified until you choose Verify.</Missing></p>}
          </div>
        </Section>
      </div>
    </Drawer>
  );
}
