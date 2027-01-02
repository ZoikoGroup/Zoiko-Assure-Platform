"use client";

import { type ReactNode } from "react";
import { useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { actorLabel } from "@/lib/issues";
import {
  compareVersions, creationPath, creationRecord, type ControlMapping, type ExpressionVersion, type FieldChange, type Standing,
} from "@/lib/expressionVersions";
import { Badge, Json, Notice } from "@/components/ui";

/* Shared by the expression version history and version pages (app/obligations/[lineage]/expressions): how a version's
   standing, creation record, expression and a comparison of two versions are shown. Everything shown is the recorded
   data (lib/expressionVersions.ts); nothing is filled in. */

type Name = (id?: string | null) => string;
const obj = (v: unknown): v is Record<string, any> => !!v && typeof v === "object" && !Array.isArray(v);

export function StandingBadge({ standing, latest }: { standing: Standing; latest?: boolean }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {standing.kind === "in_force" ? <Badge code="OK" label="IN FORCE NOW" title="The version the evaluator uses for the present instant" />
        : <Badge tone="info" label="NOT IN FORCE" explain="Not the version the evaluator uses for the present instant." />}
      {latest && <Badge code="INFO" tone="info" label="LATEST" title="The highest version number recorded" />}
    </span>
  );
}

/** Why a version is not in force, from its own valid period; nothing for the one in force. */
export function standingText(s: Standing): string | null {
  switch (s.kind) {
    case "in_force": return null;
    case "scheduled": return `Starts ${fmtDate(s.from)}`;
    case "ended": return `Ended ${fmtDate(s.to)}`;
    case "superseded": return `Superseded by v${s.by}`;
    case "not_in_force": return "Not selected for the present instant";
  }
}

/** The audit record of a version's release (GET /audit-events, which needs the organisation-wide "read"). A version
 *  created at adoption or by a compensation approval has none; that is said, not filled in. */
export function CreationRecord({ versionId, canRead, name, full = false }: { versionId: string; canRead: boolean; name: Name; full?: boolean }) {
  if (!canRead) return <span className="text-xs text-slate-500">Creation record not available to your role.</span>;
  return <CreationRead versionId={versionId} name={name} full={full} />;
}

function CreationRead({ versionId, name, full }: { versionId: string; name: Name; full: boolean }) {
  const { data, error, loading } = useApi<unknown>(creationPath(versionId));
  if (error) return <span className="text-xs text-amber-800">Creation record could not be read.</span>;
  if (data === null || data === undefined) return loading ? <span className="text-xs text-slate-500" aria-busy="true">Reading…</span> : null;
  const r = creationRecord(data, versionId);
  if (!r) return <span className="text-xs text-slate-500">{full ? "No release record names this version: it was created at adoption or by a compensation approval, which record none." : "No release record."}</span>;
  return (
    <span className="text-xs text-slate-700">
      Released by {r.actorId ? actorLabel(r.actorId, (id) => name(id)) : "an unrecorded actor"}{r.recordedAt ? <> · <time dateTime={r.recordedAt}>{fmtDate(r.recordedAt, true)}</time></> : null}
      {full && r.reason && <span className="mt-1 block whitespace-pre-wrap break-words text-[11px] text-slate-500">Audit record: {r.reason}</span>}
    </span>
  );
}

/* ------------------------------------------------------------------ the expression */

const PART_LABEL: Record<string, string> = { primary: "Primary", compensating: "Compensating" };

function NodeLine({ node, titles }: { node: Record<string, any>; titles: Map<string, string> }) {
  const t = String(node.node_type ?? "?");
  const kids = Array.isArray(node.children) ? node.children.length : 0;
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
      <span className="mono text-[11px] font-semibold text-slate-700">{t}</span>
      {t === "CONTROL" && <><span className="mono text-xs">{String(node.control_key)}</span>{titles.get(node.control_key) && <span className="text-xs text-slate-600">{titles.get(node.control_key)}</span>}
        <span className="text-[11px] text-slate-500">{node.control_implementation_id ? `exact implementation ${String(node.control_implementation_id).slice(0, 8)}…` : "selector"}</span></>}
      {t === "K_OF_N" && <span className="text-xs">{String(node.k)} of {kids}</span>}
      {t === "COMPENSATION" && node.compensation_id && <span className="mono text-[11px] text-slate-600">compensation {String(node.compensation_id).slice(0, 8)}…</span>}
      {node.node_id && <span className="mono text-[11px] text-slate-400">#{String(node.node_id)}</span>}
    </div>
  );
}

function TreeNode({ node, titles, part }: { node: unknown; titles: Map<string, string>; part?: string }) {
  if (!obj(node)) return <li className="text-xs text-amber-800">A node that is not an object is recorded here.</li>;
  const kids: unknown[] = Array.isArray(node.children) ? node.children : [];
  const parts = (["primary", "compensating"] as const).filter((p) => obj(node[p]));
  return (
    <li className="py-0.5">
      {part && <span className="mr-1 text-[11px] font-medium text-slate-500">{PART_LABEL[part]}:</span>}
      <NodeLine node={node} titles={titles} />
      {typeof node.rationale === "string" && node.rationale.trim() && <p className="mt-0.5 whitespace-pre-wrap break-words text-[11px] text-slate-600">{node.rationale}</p>}
      {(kids.length > 0 || parts.length > 0) && (
        <ul className="ml-2 mt-1 border-l border-slate-200 pl-3">
          {kids.map((c, i) => <TreeNode key={i} node={c} titles={titles} />)}
          {parts.map((p) => <TreeNode key={p} node={node[p]} titles={titles} part={p} />)}
        </ul>
      )}
    </li>
  );
}

/** The recorded expression as a tree, with each control's title where the dossier lists it. */
export function ExpressionTree({ ast, titles }: { ast: unknown; titles: Map<string, string> }) {
  if (!obj(ast)) return <Notice tone="warn">The recorded expression is not an expression tree; it is shown raw below.</Notice>;
  return <ul className="text-[13px] text-slate-900"><TreeNode node={ast} titles={titles} /></ul>;
}

/* ------------------------------------------------------------------ comparison */

const show = (v: unknown) => (v === null || v === undefined ? "—" : typeof v === "string" ? v : JSON.stringify(v));
const mappingText = (m: ControlMapping) => `${m.control_key} (${m.control_implementation_id ? `exact ${m.control_implementation_id.slice(0, 8)}…` : "selector"})`;

function Section({ title, children }: { title: string; children: ReactNode }) {
  return <section className="mt-4"><h3 className="mb-1.5 text-[13px] font-semibold text-slate-900">{title}</h3>{children}</section>;
}

function Changes({ rows }: { rows: FieldChange[] }) {
  return (
    <ul className="space-y-1.5 text-xs">
      {rows.map((c) => (
        <li key={c.field} className="break-words"><span className="mono font-medium">{c.field}</span>: <del className="text-slate-500">{show(c.before)}</del> <span aria-hidden>→</span><span className="sr-only">changed to</span> <ins className="no-underline">{show(c.after)}</ins></li>
      ))}
    </ul>
  );
}

/** Two versions compared from their recorded data. The originals are shown unchanged below the differences. */
export function VersionComparison({ base, target }: { base: ExpressionVersion; target: ExpressionVersion }) {
  const c = compareVersions(base, target);
  const fmt = (v: string) => fmtDate(v, true);
  // The marks (ADDED, RETIRED…) are worked out here from the two recorded versions; nothing records them. Each takes only
  // its colour from a status, so its tooltip says how the two versions differ, never "Recorded as …".
  const earlier = `v${base.version}`, later = `v${target.version}`;
  const onlyLater = `In ${later}, not in ${earlier}`, onlyEarlier = `In ${earlier}, not in ${later}`;
  const metaRows = c.kind === "compared" ? c.metadata.map((m) => (m.field === "rationale" ? m : { ...m, before: m.before ? fmt(String(m.before)) : "open", after: m.after ? fmt(String(m.after)) : "open" })) : [];
  return (
    <div>
      <p className="text-[13px] text-slate-700">From <b>v{base.version}</b> (earlier) to <b>v{target.version}</b> (later), as recorded.</p>
      {c.kind === "blocked" ? <div className="mt-3"><Notice tone="warn">{c.reason}</Notice></div> : (
        <>
          {c.identicalExpression && <p className="mt-2 text-[13px] text-slate-700">The two expressions are identical: they have the same recorded hash.</p>}
          <Section title="Version details">
            {metaRows.length ? <Changes rows={metaRows} /> : <p className="text-xs text-slate-600">Valid period and rationale are the same.</p>}
          </Section>
          <Section title="Control mappings">
            {!c.mappings.added.length && !c.mappings.removed.length && !c.mappings.rebound.length ? <p className="text-xs text-slate-600">No control mapping was added, retired or rebound.</p> : (
              <ul className="space-y-1 text-xs">
                {c.mappings.added.map((m, i) => <li key={`a${i}`}><Badge tone="good" label="ADDED" title={onlyLater} /> <span className="mono">{mappingText(m)}</span></li>)}
                {c.mappings.removed.map((m, i) => <li key={`r${i}`}><Badge tone="bad" label="RETIRED" title={onlyEarlier} /> <span className="mono">{mappingText(m)}</span></li>)}
                {c.mappings.rebound.map((m) => <li key={m.controlKey}><Badge tone="warn" label="REBOUND" title={`Mapped differently in ${later} than in ${earlier}`} /> <span className="mono">{m.controlKey}</span>: {m.before.map(mappingText).join(", ")} → {m.after.map(mappingText).join(", ")}</li>)}
              </ul>
            )}
          </Section>
          <Section title="Expression nodes">
            {!c.nodes.reliable ? <Notice tone="warn">Node-by-node differences are not shown: {c.nodes.reason}</Notice>
              : !c.nodes.added.length && !c.nodes.removed.length && !c.nodes.changed.length ? <p className="text-xs text-slate-600">No node was added, removed or changed.</p> : (
                <ul className="space-y-1.5 text-xs">
                  {c.nodes.added.map((n) => <li key={`a${n.nodeId}`}><Badge tone="good" label="ADDED" title={onlyLater} /> <span className="mono">{n.nodeType} #{n.nodeId}</span>{n.controlKey && <span className="mono"> {n.controlKey}</span>} <span className="text-slate-500">at {n.path}</span></li>)}
                  {c.nodes.removed.map((n) => <li key={`r${n.nodeId}`}><Badge tone="bad" label="REMOVED" title={onlyEarlier} /> <span className="mono">{n.nodeType} #{n.nodeId}</span>{n.controlKey && <span className="mono"> {n.controlKey}</span>} <span className="text-slate-500">from {n.path}</span></li>)}
                  {c.nodes.changed.map((x) => (
                    <li key={`c${x.node.nodeId}`}>
                      <Badge tone="warn" label="CHANGED" title={`In both versions, changed between ${earlier} and ${later}`} /> <span className="mono">{x.node.nodeType} #{x.node.nodeId}</span>
                      {x.moved && <span className="text-slate-600"> moved from under {x.moved.from ? `#${x.moved.from}` : "the root"} to under {x.moved.to ? `#${x.moved.to}` : "the root"}</span>}
                      {x.fields.length > 0 && <div className="ml-2 mt-1"><Changes rows={x.fields} /></div>}
                    </li>
                  ))}
                </ul>
              )}
          </Section>
        </>
      )}
      <details className="mt-4"><summary className="cursor-pointer text-xs text-navy-700">Both recorded expressions (unchanged)</summary>
        <div className="mt-2 grid gap-3 md:grid-cols-2">
          <div className="min-w-0"><div className="mb-1 text-[11px] font-medium text-slate-600">v{base.version}</div><Json value={base.ast} max={320} /></div>
          <div className="min-w-0"><div className="mb-1 text-[11px] font-medium text-slate-600">v{target.version}</div><Json value={target.ast} max={320} /></div>
        </div>
      </details>
    </div>
  );
}
