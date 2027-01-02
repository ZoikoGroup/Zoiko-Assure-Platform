"use client";

import { useState } from "react";
import { PowerOff, RefreshCw } from "lucide-react";
import { useAuth } from "@/lib/actor";
import { canUseOps, REASON_CODES } from "@/lib/assistantAdmin";
import { adminCall, useAdmin } from "@/lib/assistantAdminClient";
import { fmtDate } from "@/lib/format";
import { AccessDenied } from "@/components/AccessDenied";
import { Badge, Button, Card, ErrorBox, Field, Input, MetricCard, MetricGroup, Modal, Notice, PageHeader, Select, Table, useAction } from "@/components/ui";

/* WF-OPS-01: health, aggregate counters and the safety switch of the public assistant (Evidox). Reads come from the assistant
   service through the server-side bridge; nothing here stores or shows what a visitor typed. The switch can only DISABLE
   generated answers (reviewed answers keep working); turning it back on is an engineering change, not a button. */
const REASON_LABEL: Record<string, string> = {
  verification_integrity_issue: "Answer verification integrity", provider_incident: "Model provider incident", source_incident: "Source incident",
  cost_abuse: "Cost or abuse", other: "Other",
};

export function OpsConsole() {
  const { me } = useAuth();
  if (!me) return null;
  if (!canUseOps(me)) return <AccessDenied />;
  return <Console />;
}

function Counts({ title, data }: { title: string; data?: Record<string, number> }) {
  const rows = Object.entries(data ?? {});
  return (
    <div>
      <h4 className="mb-1.5 text-[12px] font-semibold uppercase tracking-wide text-slate-500">{title}</h4>
      {rows.length === 0 ? <p className="text-[13px] text-slate-500">None recorded.</p> : (
        <dl className="space-y-1 text-[13px]">{rows.map(([k, v]) => <div key={k} className="flex justify-between gap-3"><dt className="text-slate-700">{k.replace(/_/g, " ")}</dt><dd className="tabular-nums font-medium text-slate-900">{v}</dd></div>)}</dl>
      )}
    </div>
  );
}

function Console() {
  const { data, error, loading, reload } = useAdmin<any>("ops/summary");
  const [open, setOpen] = useState(false);
  const disabled = data?.generation === "disabled";
  const m = data?.metrics;
  return (
    <>
      <PageHeader spec="WF-OPS-01" title="Assistant Operations" subtitle="Health, counters and the safety switch of the public assistant."
        actions={<Button icon={RefreshCw} onClick={() => void reload()} loading={loading}>Refresh</Button>}
        help="Counters are aggregate only: they never include what a visitor typed. The switch disables model-generated answers at once; reviewed answers and boundary replies keep working." />
      <ErrorBox error={error} />
      <MetricGroup className="mb-5 grid-cols-2 lg:grid-cols-4">
        <MetricCard label="Service" value={data ? (data.database === "ok" ? "Healthy" : "Unavailable") : "…"} code={data ? (data.database === "ok" ? "PASS" : "FAIL") : undefined} hint={data ? `Mode: ${data.mode}` : undefined} />
        <MetricCard label="Generated answers" value={data ? (disabled ? "Disabled" : "Enabled") : "…"} code={data ? (disabled ? "DISABLED" : "PASS") : undefined} hint="Reviewed answers are unaffected" />
        <MetricCard label="Corpus release" value={data ? (data.corpus_release === "set" ? "Active" : "Not set") : "…"} code={data ? (data.corpus_release === "set" ? "PASS" : "WARN") : undefined} />
        <MetricCard label="Sessions started" value={m ? String(m.sessions_started) : "…"} hint={m ? `${m.sessions_stored} stored now` : undefined} />
      </MetricGroup>

      <div className="grid gap-5 lg:grid-cols-3">
        <div className="lg:col-span-2">
          <Card title="Aggregate counters" subtitle="No visitor text. Counts since the service's data was last purged.">
            {m ? (
              <div className="grid gap-5 sm:grid-cols-2">
                <Counts title="Answers by kind" data={m.answers_by_kind} />
                <Counts title="Why it abstained" data={m.abstain_reasons} />
                <Counts title="Safety interventions" data={m.safety_interventions} />
                <Counts title="Visitor feedback" data={m.feedback} />
                <Counts title="Contact requests" data={m.handoff_cases_by_state} />
                <Counts title="Outgoing messages" data={m.outbox_by_state} />
              </div>
            ) : <p className="text-[13px] text-slate-500">{loading ? "Loading…" : "No data."}</p>}
          </Card>
        </div>
        <Card title="Safety switch" subtitle="Incident response">
          <p className="text-[13px] leading-5 text-slate-700">Stops the assistant writing new answers. It then replies only with approved FAQ answers or says it is unavailable. This is recorded with the incident reference.</p>
          <div className="mt-3">
            {disabled
              ? <Notice tone="warn">Generated answers are disabled. Re-enabling is an engineering change, not a button here.</Notice>
              : <Button variant="danger" icon={PowerOff} onClick={() => setOpen(true)} disabled={!data}>Disable generated answers…</Button>}
          </div>
        </Card>
      </div>

      <div className="mt-5">
        <Card title="Safety switch history" subtitle="The most recent audited switch events.">
          <Table head={["When", "Action", "Incident", "Reason", "By role", "Receipt"]} empty={data?.receipts?.length === 0} emptyTitle="The switch has not been used" loading={loading && !data}>
            {data?.receipts?.map((r: any) => (
              <tr key={r.receipt_id}>
                <td className="td text-xs">{fmtDate(r.recorded_at, true)}</td><td className="td"><Badge code={r.action} tone="neutral" label={r.action.replace(/_/g, " ")}
                  explain={r.action === "disable_generation" ? "Recorded as disable_generation: model-generated answers were disabled (reviewed answers keep working)." : `Recorded as ${r.action}`} /></td>
                <td className="td mono text-xs">{r.incident_id}</td><td className="td text-xs">{REASON_LABEL[r.reason_code] ?? r.reason_code}</td>
                <td className="td text-xs">{String(r.actor_role).replace(/_/g, " ")}</td><td className="td mono text-xs">{r.receipt_id}</td>
              </tr>
            ))}
          </Table>
        </Card>
      </div>
      {open && <SwitchModal onClose={() => setOpen(false)} onDone={() => { setOpen(false); void reload(); }} />}
    </>
  );
}

function SwitchModal({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [incident, setIncident] = useState("");
  const [reason, setReason] = useState<string>(REASON_CODES[0]);
  const [typed, setTyped] = useState("");
  const [tried, setTried] = useState(false);
  const a = useAction();
  const okIncident = /^[A-Za-z0-9_-]{4,64}$/.test(incident);
  const ready = okIncident && typed === "DISABLE";
  const submit = async () => {
    setTried(true);
    if (!ready) return;
    const r = await a.run(() => adminCall("POST", "ops/disable-generation", { incident_id: incident, reason_code: reason, confirm: true }));
    if (r) onDone();
  };
  return (
    <Modal open onClose={onClose} title="Disable generated answers" size="md" busy={a.busy}>
      <form onSubmit={(e) => { e.preventDefault(); void submit(); }} className="space-y-4">
        <Notice tone="warn">Visitors will no longer get model-written answers until engineering turns the feature back on. Approved FAQ answers keep working.</Notice>
        <ErrorBox error={a.error} />
        <Field label="Incident reference" htmlFor="ops-incident" hint="4 to 64 letters, digits, hyphens or underscores, e.g. INC-2026-114.">
          <Input id="ops-incident" value={incident} onChange={(e) => setIncident(e.target.value)} maxLength={64} autoComplete="off" aria-invalid={tried && !okIncident} />
        </Field>
        <Field label="Reason" htmlFor="ops-reason">
          <Select id="ops-reason" value={reason} onChange={(e) => setReason(e.target.value)} options={REASON_CODES.map((c) => ({ value: c, label: REASON_LABEL[c] }))} />
        </Field>
        <Field label="Type DISABLE to confirm" htmlFor="ops-confirm">
          <Input id="ops-confirm" value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" aria-invalid={tried && typed !== "DISABLE"} />
        </Field>
        <div className="flex justify-end gap-2">
          <Button onClick={onClose} disabled={a.busy}>Cancel</Button>
          <Button type="submit" variant="danger" icon={PowerOff} loading={a.busy} disabled={!ready}>Disable generated answers</Button>
        </div>
      </form>
    </Modal>
  );
}
