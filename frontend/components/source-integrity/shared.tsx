import type { LucideIcon } from "lucide-react";
import { CircleDashed, CircleHelp, CircleSlash, KeyRound, ShieldCheck, ShieldQuestion, ShieldX } from "lucide-react";
import { ToneBadge, type BadgeMeta, type BadgeOpts } from "@/components/platformDemo";
import { Button, type StatusKey } from "@/components/ds";
import {
  CHECK_STATUS, INTEGRITY, OUTCOME, SIGNATURE_STATUS, TRUST_STATUS, termOf, type Outcome, type Release, type ReleaseVerification, type Term,
} from "@/lib/sourceIntegrity";

/* The Source Integrity badges. Words, families and meanings come from lib/sourceIntegrity.ts (tested in Node); this
   adds only the icons. Every badge pairs its colour with an icon and words, so no status depends on colour alone, and
   UNVERIFIABLE never looks like INVALID. The generic pieces (the badge, "no value" text, UTC time) live in
   components/platformDemo.tsx. */

export { Missing, fmtTimeUtc } from "@/components/platformDemo";

const ICON: Record<StatusKey, LucideIcon> = {
  verified: ShieldCheck, critical: ShieldX, warning: ShieldQuestion, unknown: CircleHelp, info: CircleHelp,
};
const meta = (t: Term, icon?: LucideIcon): BadgeMeta => ({ ...t, icon: icon ?? ICON[t.tone] });

export const OutcomeBadge = ({ outcome, ...o }: BadgeOpts & { outcome: Outcome }) =>
  <ToneBadge meta={meta(OUTCOME[outcome])} kind="Verification result" {...o} />;

export const CheckStatusBadge = ({ status, ...o }: BadgeOpts & { status: string }) => {
  const t = termOf(CHECK_STATUS, status);
  return t && <ToneBadge meta={meta(t)} kind="Check" {...o} />;
};

/** A report field's badge (integrity, signature or trust), or a muted note when the report did not include it. */
function TermBadge({ terms, code, kind, icon, ...o }: BadgeOpts & { terms: Record<string, Term>; code: string | null; kind: string; icon?: LucideIcon }) {
  const t = termOf(terms, code);
  return t ? <ToneBadge meta={meta(t, icon)} kind={kind} {...o} /> : <span className="text-fg-muted">Not reported</span>;
}
export const IntegrityBadge = (p: BadgeOpts & { code: string | null }) => <TermBadge terms={INTEGRITY} kind="Integrity" {...p} />;
export const SignatureBadge = (p: BadgeOpts & { code: string | null }) => <TermBadge terms={SIGNATURE_STATUS} kind="Signature" {...p} />;
export const TrustBadge = (p: BadgeOpts & { code: string | null }) => <TermBadge terms={TRUST_STATUS} kind="Trust in the signer" icon={KeyRound} {...p} />;

/** "Could not be checked": a verification that got no usable answer. Not a result: the release's state is unknown. */
const NOT_CHECKED: BadgeMeta = {
  label: "Could not be checked", tone: "unknown", icon: CircleSlash,
  meaning: "The verification got no usable answer, so nothing is known about this release from it. Try again.",
};
const RUNNING: BadgeMeta = { label: "Verifying…", tone: "info", icon: CircleDashed, meaning: "The verification is under way." };

/** A release's verification on this page: its latest result, a run without a usable answer, being verified, or a
 *  muted "Not verified on this page". */
export function VerificationBadge({ v, ...o }: BadgeOpts & { v: ReleaseVerification }) {
  if (v.kind === "result") return <OutcomeBadge outcome={v.run.report.outcome} {...o} />;
  if (v.kind === "failed") return <ToneBadge meta={NOT_CHECKED} kind="Verification" {...o} />;
  if (v.kind === "running") return <ToneBadge meta={RUNNING} kind="Verification" {...o} />;
  return <span className="type-caption text-fg-muted">Not verified on this page</span>;
}

/** Verify, for one release. The only control that sends a verification, and only when clicked: while one is under way
 *  it shows its progress and ignores clicks (the shared Button), and the verifier itself refuses a second request for
 *  the same release (lib/sourceIntegrity.ts createVerifier). */
export function VerifyButton({ release, v, onVerify, size = "sm", variant = "secondary" }:
  { release: Release; v: ReleaseVerification; onVerify: (r: Release) => void; size?: "sm" | "md"; variant?: "primary" | "secondary" }) {
  const running = v.kind === "running";
  return (
    <Button size={size} variant={variant} icon={ShieldCheck} loading={running} onClick={() => onVerify(release)}>
      {running ? "Verifying…" : v.kind === "none" ? "Verify" : v.kind === "failed" ? "Try again" : "Verify again"}
      <span className="sr-only"> release {release.label}</span>
    </Button>
  );
}

const CHIP = "inline-flex shrink-0 items-center rounded-chip border border-line bg-fg/5 px-1.5 text-[10px] font-semibold uppercase leading-4 tracking-[0.06em] text-fg-secondary";

/** Whether a release corrects another, or has been corrected (the list's correction flags). */
export function ReleaseFlags({ release }: { release: Release }) {
  if (!release.is_correction && release.corrected_by_release_ids.length === 0) return null;
  return (
    <span className="inline-flex flex-wrap gap-1">
      {release.is_correction && <span className={CHIP} title="This release corrects an earlier release">Correction</span>}
      {release.corrected_by_release_ids.length > 0 && <span className={CHIP} title="A later release corrects this one">Corrected</span>}
    </span>
  );
}
