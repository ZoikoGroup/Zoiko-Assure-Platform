"use client";

import Link from "next/link";
import { useId, useState } from "react";
import { api, useApi } from "@/lib/api";
import {
  LIFECYCLES, ORIGINS, coverageOf, definitionHref, linkIndex, requirementHref, requirementsPath, type Coverage, type ListContext,
} from "@/lib/contentOps";
import { countOf } from "@/lib/codes";
import { fmtDate } from "@/lib/format";
import { Badge, Card, CoverageBadge, EmptyState, ErrorBox, LiveRegion, Notice, Table } from "@/components/ui";
import { SectionRead } from "@/components/ControlRecords";
import { RuleStatus, SelectField, useContentRole } from "@/components/content/ContentShared";
import { CreateDefinition, CreateRequirement } from "@/components/content/CreateForms";

/* The catalog lists of content operations: requirement versions (GET /catalog/requirements, filtered by its own typed
   parameters and cursor-paginated), obligation definitions (GET /catalog/obligation-definitions) and, for content staff,
   the catalog-wide link check (GET /catalog/traceability/validation). Each row opens its record page. */

const linkCls = "font-medium text-navy-700 underline-offset-2 hover:text-navy-900 hover:underline";

/** What a coverage pill says (lib/contentOps.ts coverageOf): how many of the version's provisions some obligation
 *  definition links. */
function coverageMeaning(c: Coverage): string {
  if (c.kind === "full") return c.total === 1 ? "This version's only provision is linked by an obligation definition."
    : `Every provision of this version (${c.total}) is linked by at least one obligation definition.`;
  if (c.kind === "partial") {
    const rest = c.total - c.linked;
    return `${c.linked} of this version's ${c.total} provisions ${c.linked === 1 ? "is" : "are"} linked by an obligation definition; ${rest === 1 ? "the other is" : `the other ${rest} are`} not.`;
  }
  return c.total === 1 ? "This version's only provision is not linked by an obligation definition."
    : `None of this version's ${c.total} provisions is linked by an obligation definition.`;
}

function CoverageCell({ c }: { c: Coverage }) {
  if (c.kind === "no_provisions") return <span className="text-xs text-slate-500">No provisions</span>;
  return (
    <span className="inline-flex flex-wrap items-center gap-1 text-xs">
      <span>{c.linked} of {c.total}</span>
      <Badge tone={c.kind === "full" ? "good" : "warn"} label={c.kind === "full" ? "ALL LINKED" : c.kind === "partial" ? "PARTLY LINKED" : "NOT LINKED"} explain={coverageMeaning(c)} />
    </span>
  );
}

export function RequirementList({ ctx, setCtx }: { ctx: ListContext; setCtx: (c: ListContext) => void }) {
  const fid = useId();
  const role = useContentRole();
  const instruments = useApi<any[]>("/catalog/instruments");
  const defs = useApi<any[]>("/catalog/obligation-definitions");
  const path = requirementsPath(ctx);
  const first = useApi<any>(path);
  const [more, setMore] = useState<{ path: string; items: any[]; cursor: string | null; error: unknown; busy: boolean }>({ path: "", items: [], cursor: null, error: null, busy: false });
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<{ id: string | null; confirmed: boolean } | null>(null);
  const extra = more.path === path ? more : { path, items: [], cursor: null, error: null, busy: false };
  const items: any[] = [...(Array.isArray(first.data?.items) ? first.data.items : []), ...extra.items];
  const nextCursor: string | null = extra.items.length ? extra.cursor : first.data?.page?.next_cursor ?? null;
  const index = linkIndex(Array.isArray(defs.data) ? defs.data : null);
  const jurisdictions = [...new Set((instruments.data ?? []).map((i) => i.jurisdiction))].sort();
  const filtered = !!(ctx.lifecycle || ctx.origin || ctx.jurisdiction || ctx.instrument);
  const loadMore = async () => {
    if (!nextCursor || extra.busy) return;
    setMore({ ...extra, busy: true, error: null });
    try {
      const page = await api<any>(requirementsPath(ctx, nextCursor));
      setMore({ path, items: [...extra.items, ...(Array.isArray(page.items) ? page.items : [])], cursor: page.page?.next_cursor ?? null, error: null, busy: false });
    } catch (e) { setMore({ ...extra, busy: false, error: e }); }
  };
  const set = (k: keyof ListContext, v: string) => setCtx({ ...ctx, [k]: v || null });
  return (
    <div className="space-y-4">
      <LiveRegion>{created && <Notice tone="good">{created.confirmed ? "No answer arrived, but the requirement version is recorded." : "Requirement version created as REVIEW_REQUIRED."}{" "}
        {created.id && <Link href={requirementHref(created.id, ctx)} className={linkCls}>Open it</Link>}</Notice>}</LiveRegion>
      <Card title="Requirement versions" subtitle="Classified by instrument, jurisdiction, lifecycle and origin. AI-proposed content stays REVIEW_REQUIRED until a qualified human legal reviewer verifies it."
        actions={role.canAuthor ? <button type="button" className="btn-primary" aria-haspopup="dialog" onClick={() => { setCreated(null); setCreating(true); }}>New requirement version</button> : undefined}>
        <div className="mb-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <SelectField id={`${fid}-lc`} label="Lifecycle" value={ctx.lifecycle ?? ""} onChange={(v) => set("lifecycle", v)} options={LIFECYCLES.map((x) => ({ value: x, label: x }))} placeholder="All lifecycles" />
          <SelectField id={`${fid}-or`} label="Origin" value={ctx.origin ?? ""} onChange={(v) => set("origin", v)} options={ORIGINS.map((x) => ({ value: x, label: x }))} placeholder="All origins" />
          <SelectField id={`${fid}-j`} label="Jurisdiction" value={ctx.jurisdiction ?? ""} onChange={(v) => set("jurisdiction", v)} options={jurisdictions.map((x) => ({ value: x, label: x }))} placeholder="All jurisdictions" />
          <SelectField id={`${fid}-i`} label="Instrument" value={ctx.instrument ?? ""} onChange={(v) => set("instrument", v)} options={(instruments.data ?? []).map((x) => ({ value: x.identifier, label: x.identifier }))} placeholder="All instruments" />
        </div>
        {filtered && <p className="mb-2 text-xs"><button type="button" className={linkCls} onClick={() => setCtx({ ...ctx, lifecycle: null, origin: null, jurisdiction: null, instrument: null })}>Clear filters</button></p>}
        {defs.error ? <p className="mb-2 text-xs text-amber-800">Linked coverage is not shown: the obligation definitions could not be read.</p> : null}
        <SectionRead read={first} what="the requirement versions">
          {() => items.length === 0 ? (
            <EmptyState compact title={filtered ? "No requirement version matches these filters" : "No requirement versions"} description={filtered ? "Change or clear the filters." : "The catalog holds no requirement version yet."} />
          ) : (
            <>
              <Table head={["Requirement", "Instrument", "Origin", "Lifecycle", "Provisions linked", "Valid from"]}>
                {items.map((r) => (
                  <tr key={r.requirement_version_id}>
                    <td className="td"><Link href={requirementHref(r.requirement_version_id, ctx)} className={linkCls}>{r.title}</Link>
                      <div className="mono text-[11px] text-slate-500">{r.requirement_key} v{r.version_number} · {r.locator}</div></td>
                    <td className="td text-xs"><span className="mono">{r.instrument?.identifier}</span><div className="text-[11px] text-slate-500">{r.instrument?.jurisdiction}</div></td>
                    <td className="td"><Badge code={r.origin} /></td>
                    <td className="td"><Badge code={r.lifecycle} /></td>
                    <td className="td">{defs.data ? <CoverageCell c={coverageOf(r, index)} /> : defs.error ? "—" : <span className="text-xs text-slate-500">Reading…</span>}</td>
                    <td className="td whitespace-nowrap text-xs">{fmtDate(r.valid_from)}</td>
                  </tr>
                ))}
              </Table>
              <div className="mt-3 flex flex-wrap items-center gap-3 text-xs text-slate-600">
                <span>Showing {items.length} requirement version{items.length === 1 ? "" : "s"}{nextCursor ? "; more are available" : ""}.</span>
                {nextCursor && <button type="button" className="btn-ghost" disabled={extra.busy} aria-busy={extra.busy} onClick={() => void loadMore()}>{extra.busy ? "Loading…" : "Load more"}</button>}
              </div>
              {!!extra.error && <div className="mt-2"><ErrorBox error={extra.error} /></div>}
            </>
          )}
        </SectionRead>
      </Card>
      {creating && <CreateRequirement onClose={() => setCreating(false)} onCreated={(id, confirmed) => { setCreating(false); setCreated({ id, confirmed }); setMore({ path: "", items: [], cursor: null, error: null, busy: false }); first.reload(); defs.reload(); }} />}
    </div>
  );
}

export function DefinitionList({ ctx }: { ctx: ListContext }) {
  const role = useContentRole();
  const defs = useApi<any[]>("/catalog/obligation-definitions");
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<{ id: string | null; confirmed: boolean } | null>(null);
  return (
    <div className="space-y-4">
      <LiveRegion>{created && <Notice tone="good">{created.confirmed ? "No answer arrived, but the obligation definition is recorded." : "Obligation definition created. It stays unreleased until a rule for it is published."}{" "}
        {created.id && <Link href={definitionHref(created.id, ctx)} className={linkCls}>Open it</Link>}</Notice>}</LiveRegion>
      <Card title="Obligation definitions" subtitle="Each derives from explicitly linked provisions. Binding applicability needs the definition and its current rule version to be ENCODED."
        actions={role.canAuthor ? <button type="button" className="btn-primary" aria-haspopup="dialog" onClick={() => { setCreated(null); setCreating(true); }}>New obligation definition</button> : undefined}>
        <SectionRead read={defs} what="the obligation definitions">
          {() => {
            const rows: any[] = Array.isArray(defs.data) ? defs.data : [];
            if (!rows.length) return <EmptyState compact title="No obligation definitions" description="The catalog holds no obligation definition yet." />;
            return (
              <Table head={["Definition", "Instrument", "Subject type", "Coverage mode", "Linked", "Current rule"]}>
                {rows.map((o) => {
                  const provs: any[] = Array.isArray(o.provisions) ? o.provisions : [];
                  const reqs = new Set(provs.map((p) => p.requirement_version_id)).size;
                  return (
                    <tr key={o.obligation_definition_id}>
                      <td className="td"><Link href={definitionHref(o.obligation_definition_id, ctx)} className={linkCls}>{o.title}</Link><div className="mono text-[11px] text-slate-500">{o.key}</div></td>
                      <td className="td mono text-xs">{o.instrument}</td>
                      <td className="td mono text-xs">{o.subject_type}</td>
                      <td className="td"><CoverageBadge mode={o.coverage_mode} /></td>
                      <td className="td text-xs">{provs.length} provision{provs.length === 1 ? "" : "s"} · {reqs} requirement{reqs === 1 ? "" : "s"}</td>
                      <td className="td text-xs">{o.current_rule_version ? <span>v{o.current_rule_version.version} · <RuleStatus code={o.current_rule_version.effective_status} /></span> : <span className="text-slate-500">No published rule (unreleased)</span>}</td>
                    </tr>
                  );
                })}
              </Table>
            );
          }}
        </SectionRead>
      </Card>
      {creating && <CreateDefinition onClose={() => setCreating(false)} onCreated={(id, confirmed) => { setCreating(false); setCreated({ id, confirmed }); defs.reload(); }} />}
    </div>
  );
}

/** GET /catalog/traceability/validation: every catalog link checked end to end (content roles only). */
export function LinkCheck({ ctx }: { ctx: ListContext }) {
  const check = useApi<any>("/catalog/traceability/validation");
  return (
    <Card title="Link check" subtitle="Missing and broken links across the whole catalog: sources, requirement versions, provisions, obligation definitions and releases. Read-only."
      actions={<button type="button" className="btn-ghost" disabled={check.loading} onClick={check.reload}>{check.loading ? "Checking…" : "Check again"}</button>}>
      <SectionRead read={check} what="the link check">
        {() => {
          const d = check.data;
          const issues: any[] = Array.isArray(d?.issues) ? d.issues : [];
          return (
            <>
              <p className="mb-3 text-[13px] text-slate-700">{d?.ok ? <Badge tone="good" label="NO ERRORS" explain="The link check found no finding of severity ERROR. Any warnings are listed below." />
                : <Badge tone="bad" label={`${d?.errors ?? "?"} ERROR${d?.errors === 1 ? "" : "S"}`}
                  explain={typeof d?.errors === "number" ? `The link check found ${countOf(d.errors, "finding")} of severity ERROR, listed below.` : "The link check did not report how many findings of severity ERROR it found."} />}{" "}
                {d?.warnings ?? 0} warning{d?.warnings === 1 ? "" : "s"} · checked {d?.checked?.sources ?? "?"} sources, {d?.checked?.requirement_versions ?? "?"} requirement versions, {d?.checked?.provisions ?? "?"} provisions, {d?.checked?.instruments ?? "?"} instruments.</p>
              {issues.length === 0 ? <p className="text-[13px] text-slate-600">No missing or broken link was found.</p> : (
                <Table head={["Severity", "Finding", "Records"]}>
                  {issues.map((i, k) => (
                    <tr key={k}>
                      {/* The finding's own severity (ERROR or WARNING), in the colour of FAIL or WARN: the tooltip names the severity. */}
                      <td className="td"><Badge code={i.severity} tone={i.severity === "ERROR" ? "bad" : "warn"} label={i.severity} title={`Link check severity: ${i.severity}`} /></td>
                      <td className="td text-xs"><div className="mono font-medium">{i.code}</div><div className="text-slate-700">{i.message}</div></td>
                      <td className="td text-xs">
                        {i.requirement_version_id && <div><Link href={requirementHref(i.requirement_version_id, ctx)} className={linkCls}>{i.requirement_key ?? "Requirement version"}</Link></div>}
                        {i.obligation_definition_id && <div><Link href={definitionHref(i.obligation_definition_id, ctx)} className={linkCls}>{i.key ?? "Obligation definition"}</Link></div>}
                        {i.source_id && <div className="mono text-[11px] text-slate-500">source {String(i.source_id).slice(0, 8)}…</div>}
                        {i.provision_id && <div className="mono text-[11px] text-slate-500">provision {String(i.provision_id).slice(0, 8)}…</div>}
                      </td>
                    </tr>
                  ))}
                </Table>
              )}
            </>
          );
        }}
      </SectionRead>
    </Card>
  );
}
