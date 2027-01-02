/** An obligation's current assurance, as GET /obligations and GET /obligations/{lineage} answer it
 *  (backend/app/engines/current_assurance.py): the result of the period that contains today (`valid_at`, UTC), as known at
 *  the latest record (`record_watermark`). A snapshot keeps the state it was frozen with for ever, so that state is the
 *  obligation's status only while the server says it still is, and an earlier period's never is. `state` is null when there
 *  is none to state, and `status` then says why: no snapshot of a period containing today (NO_SNAPSHOT, `snapshot_id` null
 *  too), newer records overtook it (NOT_CURRENT), or several different periods contain today (PERIOD_AMBIGUOUS);
 *  `not_current_because` gives the reason of the last two. Nothing here works a status out: when the server's answer is
 *  missing, the status is unknown, never PROVEN. */
export type CurrentAssurance = {
  status: string; state: string | null; snapshot_id: string | null; period_from: string | null; period_to: string | null;
  perspective: string | null; record_cutoff_seq: number | null; created_at: string | null; not_current_because: string | null;
  valid_at: string; record_watermark: { cell_id: string; record_seq: number };
};
type Current = CurrentAssurance | null | undefined;

/** The three answers that are not an assurance state, named as GET /dashboard counts them, and in words. */
export const NOT_CURRENT = "NOT_CURRENT";
export const NO_SNAPSHOT = "NO_SNAPSHOT";
export const PERIOD_AMBIGUOUS = "PERIOD_AMBIGUOUS";
export const OUT_OF_DATE = "Out of date";
export const NOT_ASSESSED = "Not assessed";
export const PERIOD_UNCLEAR = "Period unclear";

/** The status to show: the server's current state or one of the three answers above. `hasSnapshot`: whether a snapshot is
 *  listed for the obligation, which decides between "out of date" and "not assessed" when the server did not say. */
export function assuranceStatus(current: Current, hasSnapshot: boolean): string {
  if (!current) return hasSnapshot ? NOT_CURRENT : NO_SNAPSHOT;
  if (current.status === PERIOD_AMBIGUOUS) return PERIOD_AMBIGUOUS;
  if (!current.snapshot_id) return NO_SNAPSHOT;
  return current.not_current_because || !current.state ? NOT_CURRENT : current.state;
}

const because = (current: Current) => current?.not_current_because ?? "the server did not confirm that it still is";

/** What NOT_CURRENT means for this obligation, and what to do about it. */
export function outOfDateMeaning(current: Current): string {
  return `The snapshot of the current period is no longer up to date: ${because(current)}. Freeze a new snapshot to see the state now.`;
}
/** What NO_SNAPSHOT means. An earlier period's result is on record, and is not this one's. */
export const NOT_ASSESSED_MEANING = "No snapshot of a period containing today has been frozen from current records, so there is no current state. The result of an earlier period is history and is not shown in its place.";
/** What PERIOD_AMBIGUOUS means for this obligation. */
export const periodUnclearMeaning = (current: Current) =>
  `There is no current state: ${current?.not_current_because ?? "more than one assessed period contains today"}. No rule says which of them is the current one.`;

/** Whether an exception has effect now: approved, and inside its approved interval, [valid_from, valid_to), at the server's
 *  instant (`valid_at` of the answer it came with, never this computer's clock), as the register counts open exceptions
 *  (backend/app/engines/governance.py exception_in_force). One that has ended, or has not begun, applies to nothing. */
export function exceptionInForce(x: { state: string | null; valid_from: string; valid_to: string }, current: Current): boolean {
  const now = current ? Date.parse(current.valid_at) : NaN;
  return x.state === "APPROVED" && Date.parse(x.valid_from) <= now && now < Date.parse(x.valid_to);
}

/** Perspectives that state what is known now (backend/app/engines/assurance.py CURRENT_PERSPECTIVES). Every other one is
 *  a look-back: what was known at another moment. */
const CURRENT_PERSPECTIVES = ["CURRENT", "RECONSTRUCTED_NOW"];
export const isLookBack = (perspective: string | null | undefined) => !CURRENT_PERSPECTIVES.includes(perspective ?? "");

export type SnapshotStanding = { kind: "current" | "out-of-date" | "look-back" | "past" | "future" | "unclear" | "history"; label: string; meaning: string };
type Listed = { snapshot_id: string; perspective: string; period_from: string; period_to: string };

/** What one listed snapshot is to its obligation now, so that a kept result is never read as the current one. */
export function snapshotStanding(s: Listed, current: Current): SnapshotStanding {
  if (isLookBack(s.perspective)) {
    return { kind: "look-back", label: "Look-back", meaning: "This snapshot states what was known at an earlier record cutoff. It is kept as history and is never the current assurance." };
  }
  if (current?.snapshot_id === s.snapshot_id) {
    return assuranceStatus(current, true) === NOT_CURRENT ? { kind: "out-of-date", label: OUT_OF_DATE, meaning: outOfDateMeaning(current) }
      : { kind: "current", label: "Current", meaning: "This is the obligation's current assurance: the period shown contains today." };
  }
  const today = current ? Date.parse(current.valid_at) : NaN;  // the server's, never this computer's clock
  if (Date.parse(s.period_to) <= today) {
    return { kind: "past", label: "Past period", meaning: "This period has ended. Its result is history and is not the obligation's current assurance." };
  }
  if (Date.parse(s.period_from) > today) {
    return { kind: "future", label: "Future period", meaning: "This period has not begun, so its result is not the obligation's current assurance." };
  }
  if (current?.status === PERIOD_AMBIGUOUS) return { kind: "unclear", label: PERIOD_UNCLEAR, meaning: periodUnclearMeaning(current) };
  return { kind: "history", label: "Kept as history", meaning: "Another snapshot of this period was made from newer records. The obligation's current assurance is read from that one, not from this one." };
}

/** Why the server would not take this snapshot as current, where that is visible here (it refuses one that is not:
 *  VERIFICATION_NOT_CURRENT). Null when nothing here says so, which is not a promise that it is current. */
export function notCurrentReason(s: Listed, current: Current): string | null {
  const standing = snapshotStanding(s, current);
  if (standing.kind === "look-back") return "a look-back: it states what was known at an earlier record cutoff";
  return standing.kind === "out-of-date" ? `no longer current: ${because(current)}` : null;
}
