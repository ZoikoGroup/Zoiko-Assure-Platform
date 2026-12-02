"use client";

import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { useId, useState } from "react";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { recordState } from "@/lib/controlRecords";
import {
  controlKeysOf, currentVersion, defaultPair, dossierTabHref, historyHref, integrityIntact, isVersionList, latestVersion, newestFirst,
  readCompare, versionHref, versionStanding, type ExpressionVersion,
} from "@/lib/expressionVersions";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { A, Badge, Card, EmptyState, Notice, PageHeader, Table } from "@/components/ui";
import { RecordBody, recordGate } from "@/components/ControlRecords";
import { CreationRecord, StandingBadge, VersionComparison, standingText } from "@/components/ExpressionVersions";

/* Satisfaction expression version history of one obligation (GET /obligations/{lineage}/expression-versions), with a
   comparison of two of its versions chosen in the address (?base=&target=). Read-only: versions are immutable and are
   released from elsewhere; nothing here creates or changes one. */
export default function ExpressionHistoryPage() {
  const { lineage } = useParams<{ lineage: string }>();
  const params = useSearchParams();
  const read = useApi<ExpressionVersion[]>(`/obligations/${lineage}/expression-versions`);
  const dossier = useApi<any>(`/obligations/${lineage}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isVersionList);
  const gate = recordGate(state);
  if (gate) return gate;
  const title = dossier.data?.definition?.title;
  return (
    <>
      <PageHeader kicker={<A href={dossierTabHref(lineage, "Expression & controls")}>← Back to the obligation dossier</A>}
        spec="ZA-STA-001 §07 Expression versioning" title="Expression version history"
        subtitle={title ? `${title}${dossier.data?.subject?.display_name ? ` · for ${dossier.data.subject.display_name}` : ""}` : undefined}
        help="Each satisfaction expression version is immutable. The version in force is the highest version whose valid period contains the present instant; every snapshot keeps the version it used for each segment." />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="expression versions">
        {() => <History lineage={lineage} versions={read.data as ExpressionVersion[]} params={params} />}
      </RecordBody>
    </>
  );
}

function History({ lineage, versions, params }: { lineage: string; versions: ExpressionVersion[]; params: { get(n: string): string | null } }) {
  const name = useActorNames();
  const canReadAudit = useCan().can("read");
  const now = Date.now();
  const current = currentVersion(versions);
  const latest = latestVersion(versions);
  const rows = newestFirst(versions);
  const pair = readCompare(params, versions);
  if (!versions.length) {
    return <Card><EmptyState title="No expression versions recorded" description="This obligation has no satisfaction expression version, so no control is mapped to it yet." /></Card>;
  }
  return (
    <div className="space-y-4">
      {!current && <Notice tone="warn">No version is in force now: none has a valid period that contains the present instant.</Notice>}
      <Card title={`Versions · ${versions.length}`} subtitle="Newest first. Recorded is the record sequence of the release; the release record names who released it where the audit trail holds one.">
        <Table head={["Version", "Standing", "Valid", "Controls", "Rationale", "Recorded", ""]}>
          {rows.map((v) => {
            const s = versionStanding(v, versions, now);
            const keys = controlKeysOf(v.ast);
            return (
              <tr key={v.expression_version_id}>
                <td className="td whitespace-nowrap"><Link href={versionHref(lineage, v.expression_version_id)} className="font-semibold text-navy-700 underline-offset-2 hover:underline">v{v.version}</Link></td>
                <td className="td">
                  <StandingBadge standing={s} latest={v === latest} />
                  {standingText(s) && <div className="mt-0.5 text-[11px] text-slate-500">{standingText(s)}</div>}
                  {!integrityIntact(v) && <div className="mt-0.5"><Badge code="FAIL" label="HASH MISMATCH" title="The stored expression does not match its recorded hash" /></div>}
                </td>
                <td className="td whitespace-nowrap text-xs">{fmtDate(v.valid_from)} → {v.valid_to ? fmtDate(v.valid_to) : "open"}</td>
                <td className="td mono text-[11px]">{keys.length ? keys.join(", ") : <span className="font-sans text-slate-500">none</span>}</td>
                <td className="td max-w-xs text-xs">{v.rationale ?? <span className="text-slate-500">Not recorded</span>}</td>
                <td className="td text-xs"><div className="mono">#{v.record_seq}</div><CreationRecord versionId={v.expression_version_id} canRead={canReadAudit} name={name} /></td>
                <td className="td whitespace-nowrap text-xs">
                  <Link href={versionHref(lineage, v.expression_version_id)} aria-label={`Details of version ${v.version}`} className="font-medium text-navy-700 underline-offset-2 hover:underline">Details</Link>
                  {current && current !== v && <> · <Link href={historyHref(lineage, { base: v.expression_version_id, target: current.expression_version_id })} aria-label={`Compare version ${v.version} with version ${current.version}, in force now`} className="font-medium text-navy-700 underline-offset-2 hover:underline">Compare with v{current.version}</Link></>}
                </td>
              </tr>
            );
          })}
        </Table>
      </Card>
      <Compare lineage={lineage} versions={versions} pair={pair} invalid={(params.get("base") !== null || params.get("target") !== null) && !pair} />
    </div>
  );
}

function Compare({ lineage, versions, pair, invalid }: {
  lineage: string; versions: ExpressionVersion[]; pair: ReturnType<typeof readCompare>; invalid: boolean;
}) {
  const router = useRouter();
  const fid = useId();
  const start = pair ?? defaultPair(versions);
  const [a, setA] = useState(start?.base.expression_version_id ?? "");
  const [b, setB] = useState(start?.target.expression_version_id ?? "");
  const ordered = [...versions].sort((x, y) => x.version - y.version);
  if (versions.length < 2) {
    return <Card title="Compare versions"><p className="text-[13px] text-slate-600">A comparison needs two versions; this obligation has one.</p></Card>;
  }
  return (
    <Card title="Compare versions" subtitle="Differences between two recorded versions: version details, control mappings and expression nodes.">
      <form className="flex flex-wrap items-end gap-3" onSubmit={(e) => { e.preventDefault(); if (a && b && a !== b) router.replace(historyHref(lineage, { base: a, target: b }), { scroll: false }); }}>
        <div><label className="label" htmlFor={`${fid}-a`}>Version</label>
          <select id={`${fid}-a`} className="input" value={a} onChange={(e) => setA(e.target.value)}>{ordered.map((v) => <option key={v.expression_version_id} value={v.expression_version_id}>v{v.version}</option>)}</select></div>
        <div><label className="label" htmlFor={`${fid}-b`}>with version</label>
          <select id={`${fid}-b`} className="input" value={b} onChange={(e) => setB(e.target.value)}>{ordered.map((v) => <option key={v.expression_version_id} value={v.expression_version_id}>v{v.version}</option>)}</select></div>
        <button type="submit" className="btn-primary" disabled={!a || !b || a === b}>Compare</button>
        {a && a === b && <p className="w-full text-xs text-slate-600">Choose two different versions.</p>}
      </form>
      {invalid && <div className="mt-3"><Notice tone="warn">The versions named in the address are not two different versions of this obligation, so nothing is compared.</Notice></div>}
      {pair && <div className="mt-4 border-t border-slate-200 pt-4"><VersionComparison base={pair.base} target={pair.target} /></div>}
    </Card>
  );
}
