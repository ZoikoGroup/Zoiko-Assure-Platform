"use client";

import { useParams, useSearchParams } from "next/navigation";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import {
  controlPageHref, evaluatedTests, evaluationFindings, evaluationHref, evidenceHref, isEvaluationRecord, isMissing, readControlContext,
  recordedStanding, recordState, testFlags, testRunHref, windowNow, windowStatePath, type IssueRef, type RecentEvaluation,
} from "@/lib/controlRecords";
import { A, Badge, Card, EmptyState, Hash, Json, KV, Notice, PageHeader, ReasonBadge, ReasonList, Table } from "@/components/ui";
import { ManualProvenance } from "@/components/EvidenceProvenance";
import { RecordBody, SectionRead, recordGate } from "@/components/ControlRecords";
import { codeLabel } from "@/lib/codes";

/* One stored ControlEvaluation (GET /control-evaluations/{id}): what it recorded and what it was derived from, exactly
   as stored (lib/controlRecords.ts). Beside it, from their own reads: whether a later evaluation of the control was
   recorded, the same window derived now, and the issues raised from this evaluation. Nothing is recomputed here. */
export default function ControlEvaluationPage() {
  const { id, evaluationId } = useParams<{ id: string; evaluationId: string }>();
  const ctx = readControlContext(useSearchParams());
  const read = useApi<any>(`/control-evaluations/${evaluationId}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isEvaluationRecord);
  const d = state === "ready" ? read.data : null;
  const e = d?.evaluation;
  const ciId: string = e?.control_implementation_id ?? id;
  const title = d?.definition?.title ?? d?.definition?.key;
  const gate = recordGate(state);
  if (gate) return gate;
  return (
    <>
      <PageHeader kicker={<A href={controlPageHref(ciId, ctx)}>← Back to the control</A>} spec="WF-STA-02 Control Evaluation · ZA-STA-001 §18"
        title={title ? `Evaluation · ${title}` : "Control evaluation"}
        subtitle={d ? [d.definition?.key, d.subject?.display_name && `scope ${d.subject.display_name}`, e.created_at && `recorded ${fmtDate(e.created_at, true)}`].filter(Boolean).join(" · ") : undefined}
        help="A stored control evaluation never changes: it keeps the state worked out for its window from the records known when it was made, with the exact test runs and evidence it read. A later evaluation is a new record." />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="control evaluation">
        {() => <Evaluation d={d} urlControlId={id} ctx={ctx} />}
      </RecordBody>
    </>
  );
}

function Evaluation({ d, urlControlId, ctx }: { d: any; urlControlId: string; ctx: ReturnType<typeof readControlContext> }) {
  const e = d.evaluation;
  const ciId: string = e.control_implementation_id;
  const { recorded, tests } = evaluatedTests(e.inputs, d.test_definitions ?? []);
  const reasons: string[] = Array.isArray(e.reason_codes) ? e.reason_codes : [];
  const policy = d.policy;
  return (
    <div className="space-y-4">
      {ciId !== urlControlId && (
        <Notice tone="warn">This evaluation belongs to another control implementation. <A href={controlPageHref(ciId, ctx)}>Open that control</A>.</Notice>
      )}
      <Card title="Outcome" subtitle="As recorded. The state is the precedence result of the tests below for this window.">
        <KV cols={4} items={[
          ["State", <Badge key="s" code={e.state} />],
          ["Precedence rule", <span key="p" className="mono text-xs">{e.precedence_rule ?? "—"}</span>],
          ["Window", `${fmtDate(e.window_from)} → ${fmtDate(e.window_to)}`],
          ["Record cutoff", <span key="c" className="mono text-xs">#{e.record_cutoff_seq}</span>],
          ["Recorded", fmtDate(e.created_at, true)],
          ["Evaluator version", <span key="v" className="mono text-xs">{e.evaluator_version ?? "—"}</span>],
          ["Test policy", isMissing(policy)
            ? <span key="po" className="text-xs text-amber-800">Version {policy?.policy_version_id ?? e.policy_version_id} not found</span>
            : <span key="po" className="mono text-xs">v{policy.version} · {policy.aggregation_mode}{policy.k_threshold != null ? ` k=${policy.k_threshold}` : ""} · automation {policy.automation_requirement}</span>],
          ["Dependency digest", <Hash key="d" value={e.dependency_digest} n={10} />],
        ]} />
        <div className="mt-3">
          <div className="text-[12px] font-medium text-slate-600">Reason codes</div>
          {reasons.length ? <div className="mt-1 flex flex-wrap gap-1">{reasons.map((r) => <ReasonBadge key={r} reason={r} />)}</div>
            : <p className="mt-0.5 text-[13px] text-slate-600">None recorded.</p>}
        </div>
        <p className="mt-3 text-xs text-slate-500">Evaluation ID <span className="mono select-all break-all">{e.evaluation_id}</span></p>
      </Card>

      <Standing e={e} ciId={ciId} ctx={ctx} />

      <Card title="Control" subtitle="The control implementation this evaluation is about.">
        {isMissing(d.implementation)
          ? <Notice tone="warn">The control implementation {e.control_implementation_id} could not be found.</Notice>
          : <KV cols={2} items={[
              ["Control", d.definition ? <span key="c"><span className="mono text-xs">{d.definition.key}</span> {d.definition.title}</span> : "—"],
              ["Scope", d.subject?.display_name ?? <span key="s" className="text-xs text-slate-500">not found</span>],
              ["Objective", d.definition?.objective ?? "—"],
              ["Implementation", <span key="i">{d.implementation.method ? <span className="mono text-xs">{d.implementation.method}</span> : null} <A href={controlPageHref(ciId, ctx)}>Open the control</A></span>],
            ]} />}
      </Card>

      <Card title="Tests as evaluated" subtitle="Each test's status and the runs and evidence it read, as recorded in this evaluation.">
        {!recorded ? (
          <Notice tone="warn">This evaluation&apos;s recorded inputs are not in the form this page reads; they are shown raw below.</Notice>
        ) : tests.length === 0 ? (
          <EmptyState compact title="No tests recorded" description="The evaluation recorded no tests for its policy version." />
        ) : (
          <Table head={["Test", "Status", "Reasons", "Runs read", "Evidence read"]}>
            {tests.map((t, i) => (
              <tr key={t.testDefinitionId ?? i}>
                <td className="td">
                  <div className="font-medium">{t.name}</div>
                  <div className="text-[11px] text-slate-500">{[...testFlags(t), t.definition?.sourceClass, t.definition?.cadenceDays != null ? `every ${t.definition.cadenceDays} days` : null].filter(Boolean).join(" · ")}</div>
                </td>
                <td className="td">{t.status ? <Badge code={t.status} /> : "—"}</td>
                <td className="td text-xs"><ReasonList codes={t.reasonCodes} /></td>
                <td className="td text-xs">
                  {t.runs.length === 0 ? <span className="text-slate-500">None in window</span> : t.runs.map((r, j) => (
                    <div key={r.testRunId ?? j} className="mb-1 flex flex-wrap items-center gap-1">
                      {r.result && <Badge code={r.result} />}
                      {r.testRunId ? <A href={testRunHref(ciId, r.testRunId, ctx)}>{r.window ? `${fmtDate(r.window[0])} → ${fmtDate(r.window[1])}` : `Run ${r.testRunId.slice(0, 8)}…`}</A> : <span>Run not identified</span>}
                      {r.sourceSystem && <span className="mono text-[11px] text-slate-500">{r.sourceSystem}</span>}
                    </div>
                  ))}
                </td>
                <td className="td text-xs">
                  {t.evidence.length === 0 ? <span className="text-slate-500">None read</span> : t.evidence.map((x, j) => {
                    const href = evidenceHref(x.evidenceId);
                    return (
                      <div key={x.evidenceId ?? j} className="mb-1 flex flex-wrap items-center gap-1">
                        {href ? <A href={href}>{x.evidenceId!.slice(0, 8)}…</A> : <span>Evidence not identified</span>}
                        {x.condition ? <Badge code={x.condition} /> : <span className="text-[11px] text-slate-500">condition not established</span>}
                        {x.ipeResult && <Badge code={x.ipeResult} />}
                        <ManualProvenance origin={x.originClass} />
                        {x.historyProblem && <span className="mono text-[11px] text-amber-800">{x.historyProblem}</span>}
                      </div>
                    );
                  })}
                </td>
              </tr>
            ))}
          </Table>
        )}
      </Card>

      <Findings evaluationId={e.evaluation_id} />

      <details><summary className="cursor-pointer text-xs text-navy-700">Recorded inputs (raw)</summary><Json value={e.inputs ?? null} /></details>
    </div>
  );
}

/** Current or historical: the control's latest recorded evaluation (GET /controls/{id}), and the same window derived
 *  now (GET /controls/{id}/state). Each from its own read; neither changes this record. */
function Standing({ e, ciId, ctx }: { e: any; ciId: string; ctx: ReturnType<typeof readControlContext> }) {
  const control = useApi<any>(`/controls/${ciId}`);
  const now = useApi<any>(windowStatePath(ciId, e.window_from, e.window_to));
  const recent: RecentEvaluation[] | null = Array.isArray(control.data?.evaluations) ? control.data.evaluations : null;
  return (
    <Card title="Current or historical" subtitle={`This record is historical by nature: it keeps what was known at record #${e.record_cutoff_seq}.`}>
      <div className="space-y-4">
        <section>
          <h3 className="text-[13px] font-semibold text-slate-900">Among this control&apos;s recorded evaluations</h3>
          <div className="mt-1 text-[13px] text-slate-700">
            <SectionRead read={control} what="this control's recorded evaluations">
              {() => {
                const s = recordedStanding(e, recent);
                if (s.kind === "latest") return <p><Badge tone="good" label="LATEST" explain="The most recently recorded evaluation of this control." /> This is the most recently recorded evaluation of the control.</p>;
                if (s.kind === "superseded") return (
                  <p><Badge tone="info" label="EARLIER RECORD" explain="Not the most recently recorded evaluation of this control: a later one has been recorded." /> A later evaluation was recorded on {fmtDate(s.latest.createdAt, true)} with state <Badge code={s.latest.state} />.{" "}
                    <A href={evaluationHref(ciId, s.latest.evaluationId, ctx)}>Open the latest evaluation</A></p>
                );
                return <p className="text-slate-600">Whether a later evaluation was recorded could not be told from the control&apos;s list.</p>;
              }}
            </SectionRead>
          </div>
        </section>
        <section>
          <h3 className="text-[13px] font-semibold text-slate-900">The same window derived now</h3>
          <div className="mt-1 text-[13px] text-slate-700">
            <SectionRead read={now} what="the current derivation of this window">
              {() => {
                const w = windowNow(e, now.data);
                if (w.kind === "unavailable") return <p className="text-slate-600">No state could be derived for this window now{w.message ? `: ${w.message}` : "."}</p>;
                return (
                  <>
                    <p>
                      At the current record watermark{w.recordSeq != null ? <> (#{w.recordSeq})</> : null} this window derives <Badge code={w.state} />
                      {w.kind === "same" ? " with the same reason codes: the result has not changed." : <> with reason codes <ReasonList codes={w.reasonCodes} empty="none" />: different from this record.</>}
                    </p>
                    {w.storedId && w.storedId !== e.evaluation_id && <p className="mt-1"><A href={evaluationHref(ciId, w.storedId, ctx)}>Open the stored evaluation of that result</A></p>}
                    <p className="mt-1 text-xs text-slate-500">Derived for display only; nothing is stored, and this record stays as it is.</p>
                  </>
                );
              }}
            </SectionRead>
          </div>
        </section>
      </div>
    </Card>
  );
}

/** Issues whose source is this evaluation (GET /issues). */
function Findings({ evaluationId }: { evaluationId: string }) {
  const issues = useApi<IssueRef[]>("/issues");
  return (
    <Card title="Findings" subtitle="Issues raised from this evaluation.">
      <SectionRead read={issues} what="the organisation's issues">
        {() => {
          const mine = evaluationFindings(evaluationId, Array.isArray(issues.data) ? issues.data : []);
          return mine.length === 0 ? (
            <p className="text-[13px] text-slate-600">No issue names this evaluation as its source. An evaluation that an already open issue covers is linked to that issue only in the audit trail.</p>
          ) : (
            <>
              <Table head={["Issue", "Type", "State", "Raised"]}>
                {mine.map((i) => (
                  <tr key={i.issue_id}>
                    <td className="td font-medium">{i.title}</td><td className="td text-xs" title={i.issue_type}>{codeLabel(i.issue_type)}</td>
                    <td className="td"><Badge code={i.state} /></td><td className="td text-xs">{fmtDate(i.created_at, true)}</td>
                  </tr>
                ))}
              </Table>
              <p className="mt-2 text-xs"><A href="/governance?tab=issues">Manage them in Findings &amp; Actions (Issues tab) →</A></p>
            </>
          );
        }}
      </SectionRead>
    </Card>
  );
}
