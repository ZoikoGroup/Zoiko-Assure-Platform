"use client";

import { useParams } from "next/navigation";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { evaluationHref, recordState } from "@/lib/controlRecords";
import {
  controlKeysOf, currentVersion, dossierTabHref, historyHref, integrityIntact, isVersionList, latestVersion, snapshotsUsing, versionHref,
  versionStanding, type ExpressionVersion,
} from "@/lib/expressionVersions";
import { codeLabel } from "@/lib/codes";
import { fmtDate } from "@/lib/format";
import { useActorNames } from "@/lib/people";
import { useCan } from "@/lib/roles";
import { A, Badge, Card, Hash, Json, KV, Notice, PageHeader, Table } from "@/components/ui";
import { NotFound } from "@/components/NotFound";
import { RecordBody, SectionRead, recordGate } from "@/components/ControlRecords";
import { CreationRecord, ExpressionTree, StandingBadge, standingText } from "@/components/ExpressionVersions";

/* One satisfaction expression version of an obligation, from GET /obligations/{lineage}/expression-versions (there is
   no single-version read): its recorded expression, control mappings and metadata, its release record where the audit
   trail holds one, and the snapshots of the dossier that used it, with the control evaluations of their leaves. */
export default function ExpressionVersionPage() {
  const { lineage, versionId } = useParams<{ lineage: string; versionId: string }>();
  const read = useApi<ExpressionVersion[]>(`/obligations/${lineage}/expression-versions`);
  const dossier = useApi<any>(`/obligations/${lineage}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isVersionList);
  const gate = recordGate(state);
  if (gate) return gate;
  const versions = state === "ready" ? (read.data as ExpressionVersion[]) : null;
  const v = versions?.find((x) => x.expression_version_id === versionId) ?? null;
  // The list was read and names no such version of this obligation: the same answer as an unknown record.
  if (versions && !v) return <NotFound record />;
  const title = dossier.data?.definition?.title;
  return (
    <>
      <PageHeader kicker={<A href={historyHref(lineage)}>← Version history</A>} spec="ZA-STA-001 §07 Expression versioning"
        title={v ? `Expression version v${v.version}` : "Expression version"}
        subtitle={title ? `${title}${dossier.data?.subject?.display_name ? ` · for ${dossier.data.subject.display_name}` : ""}` : undefined}
        actions={<A href={dossierTabHref(lineage, "Expression & controls")}>Obligation dossier</A>} />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="expression versions">
        {() => <Version lineage={lineage} v={v!} versions={versions!} dossier={dossier} />}
      </RecordBody>
    </>
  );
}

function Version({ lineage, v, versions, dossier }: { lineage: string; v: ExpressionVersion; versions: ExpressionVersion[]; dossier: ReturnType<typeof useApi<any>> }) {
  const name = useActorNames();
  const canReadAudit = useCan().can("read");
  const s = versionStanding(v, versions, Date.now());
  const current = currentVersion(versions);
  const ordered = [...versions].sort((a, b) => a.version - b.version);
  const i = ordered.indexOf(v);
  const prev = i > 0 ? ordered[i - 1] : null;
  const next = i >= 0 && i < ordered.length - 1 ? ordered[i + 1] : null;
  const titles = new Map<string, string>((Array.isArray(dossier.data?.controls) ? dossier.data.controls : []).map((c: any) => [c.control_key, c.title]));
  const mappings = Array.isArray(v.control_mappings) ? v.control_mappings : [];
  return (
    <div className="space-y-4">
      {!integrityIntact(v) && <Notice tone="warn">The stored expression of this version does not match its recorded hash (or its integrity was not reported). It may not be the version that was released.</Notice>}
      <Card title="Version" subtitle="As recorded. A version is never changed; a new mapping or change is a new version.">
        <KV cols={4} items={[
          ["Standing", <span key="s"><StandingBadge standing={s} latest={v === latestVersion(versions)} />{standingText(s) && <span className="mt-0.5 block text-[11px] text-slate-500">{standingText(s)}</span>}</span>],
          ["Valid", `${fmtDate(v.valid_from)} → ${v.valid_to ? fmtDate(v.valid_to) : "open"}`],
          ["Record", <span key="r" className="mono text-xs">#{v.record_seq}</span>],
          ["Expression hash", <span key="h"><Hash value={v.ast_hash} n={10} /> {integrityIntact(v) ? <span className="text-[11px] text-slate-500">matches</span> : <Badge tone="bad" label="MISMATCH" title="The stored expression does not match its recorded hash (or its integrity was not reported)" />}</span>],
        ]} />
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <div className="min-w-0"><div className="text-[12px] font-medium text-slate-600">Rationale</div>
            <p className="mt-0.5 whitespace-pre-wrap break-words text-[13px] text-slate-800">{v.rationale ?? <span className="text-slate-500">Not recorded</span>}</p></div>
          <div className="min-w-0"><div className="text-[12px] font-medium text-slate-600">Release record</div>
            <div className="mt-0.5"><CreationRecord versionId={v.expression_version_id} canRead={canReadAudit} name={name} full /></div></div>
        </div>
        <p className="mt-3 text-xs text-slate-500">Version ID <span className="mono select-all break-all">{v.expression_version_id}</span></p>
        <nav aria-label="Other versions" className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs">
          {prev && <A href={versionHref(lineage, prev.expression_version_id)}>← v{prev.version}</A>}
          {next && <A href={versionHref(lineage, next.expression_version_id)}>v{next.version} →</A>}
          {prev && <A href={historyHref(lineage, { base: prev.expression_version_id, target: v.expression_version_id })}>Compare with v{prev.version}</A>}
          {current && current !== v && <A href={historyHref(lineage, { base: v.expression_version_id, target: current.expression_version_id })}>Compare with v{current.version} (in force now)</A>}
        </nav>
      </Card>

      <Card title="Expression" subtitle={`References ${controlKeysOf(v.ast).length} control${controlKeysOf(v.ast).length === 1 ? "" : "s"}.`}>
        <ExpressionTree ast={v.ast} titles={titles} />
        <details className="mt-3"><summary className="cursor-pointer text-xs text-navy-700">Recorded expression (raw)</summary><Json value={v.ast} /></details>
      </Card>

      <Card title="Control mappings" subtitle="Each CONTROL leaf: a selector is resolved at evaluation to the obligation subject's implementation, else its legal entity's; an exact binding names one implementation.">
        <Table head={["Control", "Binding", "Implementation", "Node"]} empty={mappings.length === 0} emptyTitle="No control mappings" emptyDescription="This version references no controls.">
          {mappings.map((m, j) => (
            <tr key={`${m.path}-${j}`}>
              <td className="td"><div className="mono text-xs">{m.control_key}</div>{titles.get(m.control_key) && <div className="text-[11px] text-slate-500">{titles.get(m.control_key)}</div>}</td>
              <td className="td mono text-xs">{m.binding}</td>
              <td className="td text-xs">{m.control_implementation_id ? <A href={`/controls/${encodeURIComponent(m.control_implementation_id)}`}>{m.control_implementation_id.slice(0, 8)}…</A> : <span className="text-slate-500">resolved at evaluation</span>}</td>
              <td className="td mono text-[11px]">{m.node_id ? `#${m.node_id}` : "—"} <span className="text-slate-500">{m.path}</span></td>
            </tr>
          ))}
        </Table>
      </Card>

      <Card title="Used by snapshots" subtitle="Period snapshots of this obligation that evaluated segments under this version, with the control evaluations of their leaves.">
        <SectionRead read={dossier} what="this obligation's snapshots">
          {() => <Uses lineage={lineage} versionId={v.expression_version_id} snapshots={dossier.data?.snapshots} />}
        </SectionRead>
      </Card>
    </div>
  );
}

function Uses({ lineage, versionId, snapshots }: { lineage: string; versionId: string; snapshots: unknown }) {
  const uses = snapshotsUsing(versionId, snapshots);
  if (!Array.isArray(snapshots)) return <p className="text-[13px] text-slate-600">The dossier did not list its snapshots.</p>;
  if (!uses.length) return <p className="text-[13px] text-slate-600">No snapshot of this obligation used this version. <A href={dossierTabHref(lineage, "Period assurance")}>Period assurance</A></p>;
  return (
    <ul className="space-y-4">
      {uses.map((u) => (
        <li key={u.snapshotId} className="rounded-md border border-slate-200 p-3">
          <div className="flex flex-wrap items-center gap-2 text-[13px]">
            <span className="font-medium">{fmtDate(u.periodFrom)} → {fmtDate(u.periodTo)}</span>
            {u.state && <Badge code={u.state} />}
            {u.perspective && <span className="text-[11px] text-slate-500" title={`Recorded as ${u.perspective}`}>{codeLabel(u.perspective)}</span>}
          </div>
          <p className="mt-0.5 text-[11px] text-slate-500">Snapshot <span className="mono">{u.snapshotId.slice(0, 8)}…</span>{u.recordCutoffSeq !== null && <> · record cutoff #{u.recordCutoffSeq}</>}{u.createdAt && <> · frozen {fmtDate(u.createdAt, true)}</>}</p>
          {u.pinnedOnly ? <p className="mt-1 text-xs text-slate-600">Pinned by this snapshot, but no segment was evaluated under it.</p> : u.segments.map((g, k) => (
            <div key={k} className="mt-2">
              <div className="flex flex-wrap items-center gap-2 text-xs"><span>Segment {g.range ? `${fmtDate(g.range[0])} → ${fmtDate(g.range[1])}` : "(range not recorded)"}</span>{g.state && <Badge code={g.state} />}</div>
              {g.leaves.length > 0 && (
                <Table head={["Control", "State", "Control evaluation"]}>
                  {g.leaves.map((l, m) => (
                    <tr key={`${l.controlKey}-${m}`}>
                      <td className="td mono text-xs">{l.controlKey}</td>
                      <td className="td">{l.state ? <Badge code={l.state} /> : "—"}</td>
                      <td className="td text-xs">{l.evaluationId && l.controlImplementationId
                        ? <A href={evaluationHref(l.controlImplementationId, l.evaluationId, { days: null, from: lineage })}>{l.evaluationId.slice(0, 8)}…</A>
                        : <span className="text-slate-500">No stored evaluation recorded</span>}</td>
                    </tr>
                  ))}
                </Table>
              )}
            </div>
          ))}
        </li>
      ))}
    </ul>
  );
}
