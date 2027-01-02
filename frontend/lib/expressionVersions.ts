/* An obligation's SatisfactionExpression versions, as the backend returns them, and what can be said about them from
   that data alone (backend/app/routers/assurance.py, engines/satisfaction.py):

     GET /obligations/{lineage}/expression-versions   every version, oldest first: id, number, ast, ast_hash, rationale,
                                                      valid_from/valid_to, record_seq, integrity.ast_hash_matches,
                                                      control_mappings, and in_force_now (the version the evaluator
                                                      selects for the present instant: the highest version whose valid
                                                      period contains it).
     GET /obligations/{lineage}                       the dossier: its snapshots, each segment naming the version it
                                                      used and the control evaluations of its leaves.
     GET /audit-events?action=satisfaction_expression.version_created&object_id=…
                                                      the creation record of a version released through POST
                                                      …/expression-versions (actor, recorded_at, the backend's own
                                                      summary). A version created at adoption or by a compensation
                                                      approval has no record naming it; none is inferred.

   A version has no creation time or creator of its own: only its record sequence. Versions are immutable; nothing here
   changes or re-derives one. A comparison is made only from the two versions' recorded ASTs and mappings, and only when
   both still hash to their recorded hash and every node carries a unique node_id; otherwise the reason is given.
   Pure functions, so lib/expressionVersions.test.mjs runs them under Node's built-in test runner. */

export type ControlMapping = { path: string; node_id: string | null; control_key: string; binding: string; control_implementation_id: string | null };
export type ExpressionVersion = {
  expression_version_id: string; obligation_lineage_id?: string; version: number; ast: unknown; ast_hash: string;
  rationale: string | null; valid_from: string; valid_to: string | null; record_seq: number;
  integrity?: { ast_hash_matches?: boolean }; control_mappings?: ControlMapping[]; in_force_now?: boolean;
};

const obj = (v: unknown): v is Record<string, any> => !!v && typeof v === "object" && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v.length ? v : null);
const time = (v: unknown) => (typeof v === "string" ? Date.parse(v) : NaN);

/** An answer of GET …/expression-versions that this page can show: a list of versions, each with its ID and number. */
export const isVersionList = (d: unknown): d is ExpressionVersion[] =>
  Array.isArray(d) && d.every((v) => obj(v) && !!str(v.expression_version_id) && typeof v.version === "number");

/** Newest version first (by recorded version number); the server's list is left as it was. */
export const newestFirst = (versions: readonly ExpressionVersion[]) => [...versions].sort((a, b) => b.version - a.version);

/** The version the server marks in force now, if any. */
export const currentVersion = (versions: readonly ExpressionVersion[]) => versions.find((v) => v.in_force_now === true) ?? null;
/** The highest version number recorded (which need not be in force: it may start later, or have ended). */
export const latestVersion = (versions: readonly ExpressionVersion[]) =>
  versions.reduce<ExpressionVersion | null>((m, v) => (!m || v.version > m.version ? v : m), null);

export type Standing =
  | { kind: "in_force" }
  | { kind: "scheduled"; from: string }
  | { kind: "ended"; to: string }
  | { kind: "superseded"; by: number }
  | { kind: "not_in_force" };

/** Whether a version is the one in force now (the server's in_force_now) and, if not, why, from its own recorded valid
 *  period and the evaluator's rule (the highest version whose period contains now is the one in force). */
export function versionStanding(v: ExpressionVersion, versions: readonly ExpressionVersion[], now: number): Standing {
  if (v.in_force_now === true) return { kind: "in_force" };
  const from = time(v.valid_from), to = v.valid_to === null ? null : time(v.valid_to);
  if (Number.isFinite(from) && from > now) return { kind: "scheduled", from: v.valid_from };
  if (to !== null && Number.isFinite(to) && to <= now && v.valid_to) return { kind: "ended", to: v.valid_to };
  const cur = currentVersion(versions);
  if (cur && cur.version > v.version) return { kind: "superseded", by: cur.version };
  return { kind: "not_in_force" };
}

export const integrityIntact = (v: ExpressionVersion) => v.integrity?.ast_hash_matches === true;

/* ------------------------------------------------------------------ the expression tree */

export type AstNode = { path: string; node: Record<string, any>; parentId: string | null; role: "root" | "child" | "primary" | "compensating" };
const STRUCTURE = new Set(["children", "primary", "compensating"]);

/** Every node, as the backend walks them (engines/satisfaction.py _nodes): children, then primary and compensating. */
export function astNodes(ast: unknown): AstNode[] {
  const out: AstNode[] = [];
  const walk = (n: unknown, path: string, parentId: string | null, role: AstNode["role"]) => {
    if (!obj(n)) return;
    out.push({ path, node: n, parentId, role });
    const id = str(n.node_id);
    (Array.isArray(n.children) ? n.children : []).forEach((c: unknown, i: number) => walk(c, `${path}.children[${i}]`, id, "child"));
    for (const part of ["primary", "compensating"] as const) if (obj(n[part])) walk(n[part], `${path}.${part}`, id, part);
  };
  walk(ast, "$", null, "root");
  return out;
}

/** The control keys an expression references (its CONTROL leaves), sorted. */
export const controlKeysOf = (ast: unknown) =>
  [...new Set(astNodes(ast).filter((n) => n.node.node_type === "CONTROL" && str(n.node.control_key)).map((n) => n.node.control_key as string))].sort();

/** A node's own fields, without its sub-branches. */
export function nodeFields(node: Record<string, any>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(node).filter(([k]) => !STRUCTURE.has(k)));
}

/* ------------------------------------------------------------------ comparison */

export type FieldChange = { field: string; before: unknown; after: unknown };
export type NodeRef = { nodeId: string; nodeType: string; controlKey: string | null; path: string };
export type NodeDiff =
  | { reliable: true; added: NodeRef[]; removed: NodeRef[]; changed: { node: NodeRef; fields: FieldChange[]; moved: { from: string | null; to: string | null } | null }[] }
  | { reliable: false; reason: string };

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
const ref = (n: AstNode): NodeRef => ({ nodeId: n.node.node_id, nodeType: String(n.node.node_type ?? "?"), controlKey: str(n.node.control_key), path: n.path });

function idIndex(ast: unknown): { ok: true; map: Map<string, AstNode> } | { ok: false; reason: string } {
  const nodes = astNodes(ast);
  if (!nodes.length) return { ok: false, reason: "the expression has no nodes" };
  const map = new Map<string, AstNode>();
  for (const n of nodes) {
    const id = str(n.node.node_id);
    if (!id) return { ok: false, reason: `a node at ${n.path} has no node_id` };
    if (map.has(id)) return { ok: false, reason: `node_id ${id} is used more than once` };
    map.set(id, n);
  }
  return { ok: true, map };
}

/** Node-by-node differences, matched by node_id: added, removed, and changed fields or a different parent. */
export function nodeDiff(baseAst: unknown, targetAst: unknown): NodeDiff {
  const a = idIndex(baseAst), b = idIndex(targetAst);
  if (!a.ok) return { reliable: false, reason: `In the earlier version ${a.reason}, so its nodes cannot be matched.` };
  if (!b.ok) return { reliable: false, reason: `In the later version ${b.reason}, so its nodes cannot be matched.` };
  const added = [...b.map.values()].filter((n) => !a.map.has(n.node.node_id)).map(ref);
  const removed = [...a.map.values()].filter((n) => !b.map.has(n.node.node_id)).map(ref);
  const changed = [];
  for (const [id, before] of a.map) {
    const after = b.map.get(id);
    if (!after) continue;
    const fa = nodeFields(before.node), fb = nodeFields(after.node);
    const fields = [...new Set([...Object.keys(fa), ...Object.keys(fb)])].sort()
      .filter((k) => !same(fa[k], fb[k])).map((k) => ({ field: k, before: fa[k], after: fb[k] }));
    const moved = before.parentId !== after.parentId || before.role !== after.role ? { from: before.parentId, to: after.parentId } : null;
    if (fields.length || moved) changed.push({ node: ref(after), fields, moved });
  }
  return { reliable: true, added, removed, changed };
}

export type MappingDiff = {
  added: ControlMapping[]; removed: ControlMapping[];
  rebound: { controlKey: string; before: ControlMapping[]; after: ControlMapping[] }[];
};

/** Control mappings by control key: added, retired, and rebound (selector ↔ exact, or another implementation), as the
 *  backend's own mapping_diff states them for its audit record. */
export function mappingDiff(base: readonly ControlMapping[] = [], target: readonly ControlMapping[] = []): MappingDiff {
  const group = (ms: readonly ControlMapping[]) => {
    const m = new Map<string, ControlMapping[]>();
    for (const x of ms) m.set(x.control_key, [...(m.get(x.control_key) ?? []), x]);
    return m;
  };
  const sig = (ms: ControlMapping[]) => JSON.stringify([...new Set(ms.map((x) => x.control_implementation_id ?? null))].sort());
  const a = group(base), b = group(target);
  return {
    added: [...b.keys()].filter((k) => !a.has(k)).sort().flatMap((k) => b.get(k)!),
    removed: [...a.keys()].filter((k) => !b.has(k)).sort().flatMap((k) => a.get(k)!),
    rebound: [...a.keys()].filter((k) => b.has(k) && sig(a.get(k)!) !== sig(b.get(k)!)).sort()
      .map((k) => ({ controlKey: k, before: a.get(k)!, after: b.get(k)! })),
  };
}

export type Comparison =
  | { kind: "blocked"; reason: string }
  | { kind: "compared"; identicalExpression: boolean; metadata: FieldChange[]; mappings: MappingDiff; nodes: NodeDiff };

/** Two versions compared, earlier (`base`) to later (`target`), from their recorded data only. Not made when either
 *  stored expression no longer matches its recorded hash: it may not be the version that was released. */
export function compareVersions(base: ExpressionVersion, target: ExpressionVersion): Comparison {
  if (base.expression_version_id === target.expression_version_id) return { kind: "blocked", reason: "These are the same version." };
  const altered = [base, target].filter((v) => !integrityIntact(v));
  if (altered.length) {
    return { kind: "blocked", reason: `The stored expression of ${altered.map((v) => `v${v.version}`).join(" and ")} does not match its recorded hash (or its integrity was not reported), so it may not be the version that was released. No comparison is made.` };
  }
  const metadata = (["valid_from", "valid_to", "rationale"] as const)
    .filter((k) => !same(base[k] ?? null, target[k] ?? null)).map((k) => ({ field: k, before: base[k] ?? null, after: target[k] ?? null }));
  return {
    kind: "compared",
    identicalExpression: base.ast_hash === target.ast_hash,
    metadata,
    mappings: mappingDiff(base.control_mappings, target.control_mappings),
    nodes: nodeDiff(base.ast, target.ast),
  };
}

/** The pair to compare from the address (`base`, `target`: version IDs of this obligation), earlier version first. */
export function readCompare(params: { get(name: string): string | null }, versions: readonly ExpressionVersion[]): { base: ExpressionVersion; target: ExpressionVersion } | null {
  const a = versions.find((v) => v.expression_version_id === params.get("base"));
  const b = versions.find((v) => v.expression_version_id === params.get("target"));
  if (!a || !b || a === b) return null;
  return a.version <= b.version ? { base: a, target: b } : { base: b, target: a };
}

/** A sensible first pair: the version in force now (else the latest) with the version before it. */
export function defaultPair(versions: readonly ExpressionVersion[]): { base: ExpressionVersion; target: ExpressionVersion } | null {
  const sorted = [...versions].sort((x, y) => x.version - y.version);
  if (sorted.length < 2) return null;
  const target = currentVersion(sorted) ?? latestVersion(sorted)!;
  const i = sorted.indexOf(target);
  return i > 0 ? { base: sorted[i - 1], target } : { base: target, target: sorted[1] };
}

/* ------------------------------------------------------------------ where a version was used */

export type LeafUse = { controlKey: string; state: string | null; evaluationId: string | null; controlImplementationId: string | null };
export type VersionUse = {
  snapshotId: string; periodFrom: string | null; periodTo: string | null; perspective: string | null; state: string | null;
  createdAt: string | null; recordCutoffSeq: number | null; pinnedOnly: boolean;
  segments: { range: [string, string] | null; state: string | null; leaves: LeafUse[] }[];
};

/** The dossier's snapshots that used this version: the segments evaluated under it, with the control evaluations of
 *  their leaves. A snapshot that pins the version without a segment under it is listed as pinned only. */
export function snapshotsUsing(versionId: string, snapshots: unknown): VersionUse[] {
  if (!Array.isArray(snapshots)) return [];
  return snapshots.filter(obj).flatMap((s): VersionUse[] => {
    const segs = (Array.isArray(s.segments) ? s.segments : []).filter((g: unknown) => obj(g) && g.expression_version_id === versionId);
    const pinned = Array.isArray(s.expression_pins?.pinned) && s.expression_pins.pinned.includes(versionId);
    if (!segs.length && !pinned) return [];
    return [{
      snapshotId: String(s.snapshot_id), periodFrom: str(s.period_from), periodTo: str(s.period_to), perspective: str(s.perspective),
      state: str(s.state), createdAt: str(s.created_at), recordCutoffSeq: typeof s.record_cutoff_seq === "number" ? s.record_cutoff_seq : null,
      pinnedOnly: !segs.length,
      segments: segs.map((g: Record<string, any>) => ({
        range: Array.isArray(g.segment_range) && str(g.segment_range[0]) && str(g.segment_range[1]) ? [g.segment_range[0], g.segment_range[1]] as [string, string] : null,
        state: str(g.assurance_state),
        leaves: (Array.isArray(g.leaf_evaluations) ? g.leaf_evaluations : []).filter(obj).map((l: Record<string, any>) => ({
          controlKey: String(l.control_key ?? "?"), state: str(l.control_state),
          evaluationId: str(l.control_evaluation_id), controlImplementationId: str(l.control_implementation_id),
        })),
      })),
    }];
  });
}

/* ------------------------------------------------------------------ creation record */

export const CREATION_ACTION = "satisfaction_expression.version_created";

/** The audit query for one version's creation record. */
export const creationPath = (versionId: string) =>
  `/audit-events?${new URLSearchParams({ action: CREATION_ACTION, object_type: "SatisfactionExpressionVersion", object_id: versionId, limit: "5" })}`;

export type CreationRecord = { actorId: string | null; recordedAt: string | null; reason: string | null; recordSeq: number | null };

/** The version's creation record from an audit page, or null when the trail holds none naming it. */
export function creationRecord(page: unknown, versionId: string): CreationRecord | null {
  const items = obj(page) && Array.isArray(page.items) ? page.items : [];
  const r = items.find((x: unknown) => obj(x) && x.action === CREATION_ACTION && x.object_id === versionId);
  return r ? { actorId: str(r.actor_id), recordedAt: str(r.recorded_at), reason: str(r.reason), recordSeq: typeof r.record_seq === "number" ? r.record_seq : null } : null;
}

/* ------------------------------------------------------------------ addresses */

/** The dossier's tabs, each with the `?tab=` value that opens it. */
export const DOSSIER_TABS: readonly [string, string][] = [
  ["Overview", "overview"], ["Period assurance", "period"], ["Expression & controls", "expression"], ["Occurrences", "occurrences"],
  ["Exceptions & compensation", "exceptions"], ["Legal basis", "legal"], ["Revisions", "revisions"],
];
export const tabFromParam = (v: string | null) => DOSSIER_TABS.find(([, slug]) => slug === v)?.[0] ?? "Overview";
const seg = (id: string) => encodeURIComponent(id);
/** The dossier open on a tab (Overview has no parameter). */
export function dossierTabHref(lineage: string, tab: string): string {
  const slug = DOSSIER_TABS.find(([name]) => name === tab)?.[1];
  return `/obligations/${seg(lineage)}${slug && slug !== "overview" ? `?tab=${slug}` : ""}`;
}
export const historyHref = (lineage: string, pair?: { base: string; target: string } | null) =>
  `/obligations/${seg(lineage)}/expressions${pair ? `?${new URLSearchParams({ base: pair.base, target: pair.target })}` : ""}`;
export const versionHref = (lineage: string, versionId: string) => `/obligations/${seg(lineage)}/expressions/${seg(versionId)}`;
