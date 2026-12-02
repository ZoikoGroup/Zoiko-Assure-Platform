"use client";

import { useEffect, useId, useRef, useState } from "react";
import { useAuth } from "@/lib/actor";
import { api, errText, useApi } from "@/lib/api";
import { singleFlight } from "@/lib/issues";
import {
  CHANGE_KINDS, SOURCE_REF_MAX, assertBody, assertProblems, chosenValue, findRecordedRevision, hasProblems, impactQuery,
  isSetType, outcomeUnknown, proposedValueText, valueChoices, type AssertProblems, type FactImpact, type FactRevision,
} from "@/lib/factImpact";
import { ErrorBox, FieldError, Modal, Notice, useAction } from "./ui";
import { FactImpactPreview } from "./FactImpactPreview";

/* Assert or change a fact, in two steps (lib/factImpact.ts):
     1. the change itself, checked as the server would check it;
     2. its impact as GET /subjects/{id}/facts/impact answers it for exactly that fact and valid interval, read-only.
   Only the explicit "Record assertion" in step 2 sends POST /subjects/{id}/facts, with the values step 2 shows (frozen
   when the preview was asked for). Back to edit keeps everything typed. The write takes no Idempotency-Key, so one
   request at a time is sent, the dialog cannot be closed while it runs, and after a lost answer the fact's revision
   history is read to see whether it was recorded instead of inviting a blind retry. `onDone` receives the server's
   answer ({revisions, impact_reevaluations}), or, when the answer was lost but the history shows the revision,
   {revisions: [it], impact_reevaluations: null}. */

type Review = { body: ReturnType<typeof assertBody>; query: string; n: number };
type Lost = "not-recorded" | "unchecked";

const FIELD_ORDER: (keyof AssertProblems)[] = ["value", "validFrom", "validTo", "reason", "source"];

export function AssertModal({ subjectId, fact, onClose, onDone }: { subjectId: string; fact: any; onClose: () => void; onDone: (r: any) => void }) {
  const { me } = useAuth();
  const [value, setValue] = useState("");
  const [vf, setVf] = useState(new Date().toISOString().slice(0, 10));
  const [vt, setVt] = useState("");
  const [kind, setKind] = useState("CREATE");
  const [reason, setReason] = useState("");
  const [src, setSrc] = useState("");
  const [tried, setTried] = useState(false);
  const [review, setReview] = useState<Review | null>(null);
  const [lost, setLost] = useState<Lost | null>(null);
  const once = useRef(singleFlight()).current;
  const sending = useRef(false);  // Escape, Close, the backdrop and Back do nothing while the write runs
  const reviewHead = useRef<HTMLHeadingElement>(null);
  const a = useAction();
  const fid = useId();
  // The preview of the change being reviewed. `n` makes every "Preview impact" a new read; leaving the review (Back to
  // edit) retires any read still in flight, so a late answer never shows under other values (lib/api.ts useApi).
  const preview = useApi<FactImpact>(review ? `/subjects/${subjectId}/facts/impact?${review.query}` : null, [review?.n]);
  const step = review ? "review" : "edit";
  const shownStep = useRef(step);
  useEffect(() => {
    if (shownStep.current === step) return;
    shownStep.current = step;
    // Each step starts at its top: the review at its heading, the form at its first field.
    if (step === "review") { reviewHead.current?.closest("[role=dialog]")?.parentElement?.scrollTo({ top: 0 }); reviewHead.current?.focus(); }
    else document.getElementById(`${fid}-value`)?.focus();
  }, [step, fid]);
  if (!fact) return null;
  const dt = fact.data_type;
  // The values this fact takes from a list (yes/no, or its enumeration); null when its value is typed. A value that is
  // not one of them counts as no choice: it never enables Preview impact and is never sent or converted.
  const choices = valueChoices(dt, fact.enum_domain);
  const chosen = chosenValue(value, choices);
  const form = { value, validFrom: vf, validTo: vt, kind, reason, source: src };
  const problems = assertProblems(form, dt, choices);
  const show = (k: keyof AssertProblems) => (tried ? problems[k] : undefined);
  const invalid = (k: keyof AssertProblems) => ({ "aria-invalid": !!show(k) || undefined, "aria-describedby": show(k) ? `${fid}-${k}-error` : undefined });
  const close = () => { if (!sending.current) onClose(); };

  const toReview = () => {
    setTried(true);
    if (hasProblems(problems)) {
      const first = FIELD_ORDER.find((k) => problems[k]);
      document.getElementById(`${fid}-${first}`)?.focus();
      return;
    }
    a.setError(null);
    setLost(null);
    const body = assertBody(fact.fact_key, form, dt, choices);
    setReview({ body, query: impactQuery(body), n: Date.now() });
  };
  const back = () => { if (sending.current) return; a.setError(null); setLost(null); setReview(null); };

  const record = () => {
    if (!review) return;
    const knownAt = preview.data?.perspective.known_seq;  // the watermark the reviewed preview was read at
    void once(() => a.run(async () => {
      sending.current = true;
      setLost(null);
      try {
        onDone(await api(`/subjects/${subjectId}/facts`, { method: "POST", json: review.body }));
      } catch (e) {
        if (outcomeUnknown(e)) {
          let state: Lost = "unchecked";
          if (typeof knownAt === "number" && me) {
            try {
              const history = await api<FactRevision[]>(`/subjects/${subjectId}/facts/history`, { fresh: true });
              const found = findRecordedRevision(history, { factKey: review.body.fact_key, actorId: me.actor_id, changeKind: review.body.change_kind,
                validFrom: review.body.valid_from!, afterSeq: knownAt });
              if (found) { onDone({ revisions: [found], impact_reevaluations: null }); return; }
              state = "not-recorded";
            } catch { state = "unchecked"; }
          }
          setLost(state);
        }
        throw e;
      } finally {
        sending.current = false;
      }
    }));
  };

  const label = fact.label ?? fact.fact_label;
  return (
    <Modal open onClose={close} title={`Assert ${fact.fact_key}`} size={review ? "lg" : "md"}>
      {!review ? (
        <form noValidate onSubmit={(e) => { e.preventDefault(); toReview(); }}>
          <p className="mb-1 text-[13px] font-semibold text-slate-900">Step 1 of 2 · Enter the change</p>
          <p className="mb-3 text-xs text-slate-600">{label} · {dt}{fact.manual_attestation_policy ? ` · manual attestation ${fact.manual_attestation_policy}` : ""}</p>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="sm:col-span-2"><label className="label" htmlFor={`${fid}-value`}>Value (required)</label>
              {dt === "BOOLEAN" ? (
                <select id={`${fid}-value`} required className="input" value={chosen} onChange={(e) => setValue(e.target.value)} {...invalid("value")}><option value="">Select…</option><option>true</option><option>false</option></select>
              ) : fact.enum_domain ? (
                <select id={`${fid}-value`} required className="input" value={chosen} onChange={(e) => setValue(e.target.value)} {...invalid("value")}><option value="">Select…</option>{fact.enum_domain.map((x: string) => <option key={x}>{x}</option>)}</select>
              ) : (
                <input id={`${fid}-value`} required className="input" value={value} onChange={(e) => setValue(e.target.value)} placeholder={isSetType(dt) ? "comma,separated" : ""} type={dt === "DATE" ? "date" : "text"} {...invalid("value")} />
              )}
              <FieldError id={`${fid}-value`} message={show("value")} />
            </div>
            <div><label className="label" htmlFor={`${fid}-validFrom`}>Valid from</label><input id={`${fid}-validFrom`} type="date" className="input" value={vf} onChange={(e) => setVf(e.target.value)} {...invalid("validFrom")} />
              <FieldError id={`${fid}-validFrom`} message={show("validFrom")} /></div>
            <div><label className="label" htmlFor={`${fid}-validTo`}>Valid to (optional)</label><input id={`${fid}-validTo`} type="date" className="input" value={vt} onChange={(e) => setVt(e.target.value)} {...invalid("validTo")} />
              <FieldError id={`${fid}-validTo`} message={show("validTo")} /></div>
            <div><div className="label">Provenance</div><p className="input bg-navy-50 text-xs text-slate-600">Assigned by the server from who is asserting</p></div>
            <div><label className="label" htmlFor={`${fid}-kind`}>Change kind</label><select id={`${fid}-kind`} className="input" value={kind} onChange={(e) => setKind(e.target.value)}>{CHANGE_KINDS.map((p) => <option key={p}>{p}</option>)}</select></div>
            <div><label className="label" htmlFor={`${fid}-source`}>Source reference</label><input id={`${fid}-source`} className="input" maxLength={SOURCE_REF_MAX} value={src} onChange={(e) => setSrc(e.target.value)} {...invalid("source")} />
              <FieldError id={`${fid}-source`} message={show("source")} /></div>
            <div><label className="label" htmlFor={`${fid}-reason`}>Reason{kind !== "CREATE" ? " (required for this change kind)" : ""}</label><input id={`${fid}-reason`} className="input" value={reason} onChange={(e) => setReason(e.target.value)} {...invalid("reason")} />
              <FieldError id={`${fid}-reason`} message={show("reason")} /></div>
          </div>
          <p className="mt-3 text-[11px] text-slate-500">Nothing is recorded in this step. Preview impact shows what depends on this fact over the valid interval; you then record the assertion or go back.</p>
          <div className="mt-4 flex justify-end gap-2">
            <button type="button" className="btn-ghost" onClick={close}>Cancel</button>
            <button type="submit" className="btn-primary" disabled={chosen === ""}>Preview impact</button>
          </div>
        </form>
      ) : (
        <div>
          <FactImpactPreview read={preview} headingRef={reviewHead} onRetry={() => preview.reload()}
            proposed={{ factKey: fact.fact_key, label, dataType: dt, valueText: proposedValueText(review.body.value, review.body.change_kind),
              validFrom: review.body.valid_from!, validTo: review.body.valid_to, kind: review.body.change_kind, reason: review.body.reason, source: review.body.source_ref }} />
          {!!a.error && (
            <div className="mt-3">
              {lost === "not-recorded" ? (
                <Notice tone="warn">The server&apos;s answer did not arrive ({errText(a.error)}). The revision history, read just now, shows no revision from this request, so it was not recorded then. You can record again; this request has no retry protection, so if the connection was very slow, check the Revision history first.</Notice>
              ) : lost === "unchecked" ? (
                <Notice tone="warn">The server&apos;s answer did not arrive ({errText(a.error)}), so the assertion may have been recorded, and that could not be confirmed here. Check the subject&apos;s Revision history before recording again: this request has no retry protection, and recording again would add another revision.</Notice>
              ) : <ErrorBox error={a.error} />}
            </div>
          )}
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            <button type="button" className="btn-ghost" disabled={a.busy} onClick={back}>Back to edit</button>
            <button type="button" className="btn-primary" disabled={a.busy || (!preview.data && !preview.error)} aria-busy={a.busy} onClick={record}>
              {a.busy ? "Recording…" : preview.error && !preview.data ? "Record without a preview" : "Record assertion"}
            </button>
          </div>
        </div>
      )}
    </Modal>
  );
}
