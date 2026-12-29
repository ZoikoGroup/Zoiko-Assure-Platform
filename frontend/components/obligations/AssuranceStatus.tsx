"use client";

import { Badge } from "@/components/ui";
import { fmtDate } from "@/lib/format";
import {
  NOT_ASSESSED, NOT_ASSESSED_MEANING, NOT_CURRENT, NO_SNAPSHOT, OUT_OF_DATE, PERIOD_AMBIGUOUS, PERIOD_UNCLEAR, assuranceStatus, outOfDateMeaning,
  periodUnclearMeaning, type CurrentAssurance,
} from "@/lib/currentAssurance";

/** An obligation's current assurance as every screen shows it (register, periods, dossiers, package builder): the state of
 *  the period containing today; "Out of date" when newer records have overtaken its snapshot; "Not assessed" when it has
 *  none, whatever an earlier period said; or "Period unclear" when several periods contain today. `title` explains a state on hover. `inLabel`: the pill sits in a form label, so it must not be a control itself. */
export function AssuranceStatus({ current, hasSnapshot, title, inLabel = false }:
  { current: CurrentAssurance | null | undefined; hasSnapshot: boolean; title?: string; inLabel?: boolean }) {
  const status = assuranceStatus(current, hasSnapshot);
  if (status === NO_SNAPSHOT) return <Badge code="NOT_EVALUATED" label={NOT_ASSESSED} title={NOT_ASSESSED_MEANING} />;
  if (status === NOT_CURRENT || status === PERIOD_AMBIGUOUS) {
    const [label, meaning] = status === NOT_CURRENT ? [OUT_OF_DATE, outOfDateMeaning(current)] : [PERIOD_UNCLEAR, periodUnclearMeaning(current)];
    return <Badge code={status} tone="warn" label={label} title={meaning} explain={inLabel ? undefined : meaning} />;
  }
  return <Badge code={status} title={title} />;
}

/** The period the status beside it is of. Where there is none, the last period frozen instead, said to be the last one:
 *  it is on record, not current. */
export function AssurancePeriod({ current, last }:
  { current: CurrentAssurance | null | undefined; last: { period_from: string; period_to: string } | null | undefined }) {
  if (current?.snapshot_id) return <span title="The period runs up to, but not including, its end date">{fmtDate(current.period_from)} → {fmtDate(current.period_to)}</span>;
  if (!last) return <>—</>;
  return <span className="text-slate-500" title="The last period frozen. Its result is on record in the dossier and is not the current state.">Last frozen: {fmtDate(last.period_from)} → {fmtDate(last.period_to)}</span>;
}
