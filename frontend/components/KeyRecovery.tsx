"use client";

import { type FormEvent, useCallback, useEffect, useId, useRef, useState } from "react";
import { Copy, KeyRound, RotateCw } from "lucide-react";
import { ApiError, api, errText, temporaryFailure } from "@/lib/api";
import { useAuth } from "@/lib/actor";
import { expiredText, type ConfirmSubject } from "@/lib/actionConfirmation";
import { fmtDate, fmtUtcSeconds } from "@/lib/format";
import {
  APPROVAL_OUTCOME_UNKNOWN, APPROVAL_WITHOUT_CODE, REASON_MAX, RECOVERY_REQUESTS, approvedRecovery, canAskForRecovery, ownRequests,
  recoveryConfirmSubject, recoveryErrorText, recoveryPath, recoveryReason, recoveryRequest, recoveryState, requestNoLongerPending,
  requesterLabel, requestsToDecide, type ApprovedRecovery, type RecoveryRequest, type RecoveryState,
} from "@/lib/keyRecovery";
import {
  assertionJSON, browserKeyProblem, confirmationWindowMs, requestOptions, statedWindowMs, webauthnAvailable, type Challenge,
  type RequestOptionsJSON,
} from "@/lib/webauthn";
import { Alert, Button, Checkbox, EmptyState, ErrorState, Field, Modal, Skeleton, StateBadge, Textarea } from "./ds";
import { useRecoveryClock, useRecoveryRequests, type RecoveryRequests } from "./keyRecoveryData";
import { RegistrySection } from "./PlatformAdmin";

/* Lost-key recovery screens (T8, SA-01). The rules, the backend contract and the wording are lib/keyRecovery.ts; this
   module reads and writes through lib/api.ts and nothing else.

   - LostKeyRecovery: the requester's side, inside the sign-in key panel (components/StepUp.tsx), for a Super Admin whose
     key is lost: their own requests' status and, while none is waiting, the request itself. The replacement key is
     registered with the code in that panel, through the first-key registration.
   - KeyRecoveryRequests: Users & Roles › Your Access › Security-key recovery (components/PlatformUsers.tsx,
     #key-recovery, where the Action Queue links): other people's requests awaiting this Super Admin's decision, approved
     with their own security key or rejected with a reason, and their own requests, shown without any decision.
   The read itself, shared with the Action Queue, is components/keyRecoveryData.ts.

   A recovery code is shown once, in the approval dialog, from the approval's own answer: it is held only in that
   dialog's state, never stored (no localStorage, sessionStorage, URL, log, toast or error text), and gone when the dialog
   closes, which it does only once the approver says they have it. */

/** A request's status as a badge: the server's own word, or EXPIRED for a pending request whose expiry has passed. */
const BADGE: Record<RecoveryState, string> = { pending: "PENDING", approved: "APPROVED", rejected: "REJECTED", expired: "EXPIRED" };
function RecoveryBadge({ r, now }: { r: RecoveryRequest; now: number }) {
  const state = recoveryState(r, now);
  return <StateBadge code={state ? BADGE[state] : r.status} size="sm" />;
}

/* ------------------------------------------------------------------------------------------- the requester's side */
/** Asking another Super Admin to approve replacing a lost key, and how the latest request stands. Shown in the sign-in key
 *  panel (components/StepUp.tsx) when "Lost your key?" is chosen; that panel registers the replacement key. Both calls
 *  here are open to a session not yet confirmed with a key (backend app/security.py MFA_SETUP_ROUTES). */
export function LostKeyRecovery() {
  const { me } = useAuth();
  const recovery = useRecoveryRequests({ names: false });
  const list = recovery.data?.list;
  const now = useRecoveryClock(list);
  const own = ownRequests(list, me?.actor_id);
  const latest = own[0] ?? null;
  const state = latest ? recoveryState(latest, now) : null;
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const running = useRef(false);  // one request at a time: a second press before the first answers is ignored
  const [problem, setProblem] = useState<string | null>(null);
  const [sent, setSent] = useState(false);
  const reasonId = useId();
  const titleId = useId();
  const valid = recoveryReason(reason) !== null;

  const ask = async (e: FormEvent) => {
    e.preventDefault();
    const text = recoveryReason(reason);
    if (!text || running.current) return;
    running.current = true;
    setSending(true);
    setProblem(null);
    setSent(false);
    try {
      const created = recoveryRequest(await api<unknown>(RECOVERY_REQUESTS, { method: "POST", json: { reason: text } }));
      setReason("");
      setSent(true);
      // The server's answer is the new request: shown as it is, else the list is read again.
      if (created && recovery.data) recovery.update((l) => ({ ...l, own: [created, ...l.own] }));
      else await recovery.reload();
    } catch (err) {
      setProblem(recoveryErrorText(err) ?? errText(err));
      // Already asked, or no answer (the request may have been recorded): the list is read again to show what is there.
      if ((err instanceof ApiError && err.status === 409) || temporaryFailure(err)) await recovery.reload();
    } finally {
      running.current = false;
      setSending(false);
    }
  };

  return (
    <section aria-labelledby={titleId} className="space-y-3">
      <div>
        <h4 id={titleId} className="type-secondary font-semibold text-fg">Lost your security key?</h4>
        <p className="mt-0.5 type-caption text-fg-secondary">
          Another Zoiko Super Admin can approve replacing it. They check that the request really comes from you by a channel other than
          Zoiko Assure, then give you a one-time recovery code, with which you register a new key below. Registering it replaces every
          security key on your account (the lost ones stop working) and signs out your other sessions.
        </p>
      </div>

      {recovery.loading && !recovery.data ? (
        <div role="status" aria-label="Checking your recovery requests" className="space-y-2"><Skeleton className="h-4 w-2/3" /><Skeleton className="h-9 w-48" /></div>
      ) : !recovery.data ? (
        <Alert tone="critical" title="Your recovery requests could not be checked">
          {errText(recovery.error)}{" "}
          <button type="button" onClick={() => void recovery.reload()} className="font-semibold text-accent-fg underline-offset-4 hover:underline">Try again</button>
        </Alert>
      ) : (
        <>
          {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
          {sent && state === "pending" && !problem && <Alert tone="verified" live="polite">Recovery request sent.</Alert>}
          {latest && state && <OwnRequestStatus r={latest} state={state} />}
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <Button size="sm" variant="secondary" icon={RotateCw} loading={recovery.loading} onClick={() => void recovery.reload()}>
              {recovery.loading ? "Checking…" : "Check status"}
            </Button>
            <span className="type-caption text-fg-muted">Checked {fmtDate(recovery.data.readAt, true)}</span>
          </div>
          {canAskForRecovery(own, now) && (
            <form onSubmit={ask} className="space-y-3 border-t border-line pt-3" aria-label="Ask for recovery">
              <p className="type-caption text-fg-secondary">
                {latest ? "You can ask again." : "No recovery request has been made for your account."} A request can&apos;t be withdrawn once
                sent; it expires if nobody decides it in time. It is recorded in the platform audit trail.
              </p>
              <Field label="What happened" required id={reasonId}
                hint={`Seen by the Super Admin who decides it, and recorded in the audit trail. 3 to ${REASON_MAX} characters.`}>
                <Textarea id={reasonId} rows={2} maxLength={REASON_MAX} value={reason} onChange={(e) => setReason(e.target.value)} disabled={sending} />
              </Field>
              <Button type="submit" variant="secondary" icon={KeyRound} loading={sending} disabled={sending || !valid}>
                {sending ? "Sending…" : "Ask for recovery"}
              </Button>
            </form>
          )}
        </>
      )}
    </section>
  );
}

/** How the requester's latest request stands, in words. Who decided it is not shown: the requester has no directory to
 *  name them by, and an account ID tells them nothing. */
function OwnRequestStatus({ r, state }: { r: RecoveryRequest; state: RecoveryState }) {
  const decisionReason = r.decision_reason ? <> Their reason: “{r.decision_reason}”.</> : null;
  switch (state) {
    case "pending":
      return (
        <Alert tone="info" title="Your recovery request is waiting for a decision">
          Sent {fmtDate(r.created_at, true)}. Another Super Admin must approve or reject it by {fmtDate(r.expires_at, true)}; if nobody
          does, it expires and you can ask again. Once it is approved, they give you a one-time recovery code: enter it below.
        </Alert>
      );
    case "approved":
      return (
        <Alert tone="verified" title="Your recovery request was approved">
          Approved {fmtDate(r.decided_at, true)}. Enter the one-time recovery code the Super Admin gave you below. A code works only once
          and only for a short time: if yours has expired, or you never received it, ask again.{decisionReason}
        </Alert>
      );
    case "rejected":
      return (
        <Alert tone="warning" title="Your recovery request was rejected">
          Rejected {fmtDate(r.decided_at, true)}.{decisionReason} You can ask again.
        </Alert>
      );
    case "expired":
      return (
        <Alert tone="warning" title="Your last recovery request expired">
          Nobody decided it by {fmtDate(r.expires_at, true)}, so no code was issued. You can ask again.
        </Alert>
      );
  }
}

/* -------------------------------------------------------------------------------------------- the approver's side */
type Decision = { request: RecoveryRequest; who: string; subject: ConfirmSubject | undefined; decision: "approve" | "reject" };

/** Users & Roles › Your Access › Security-key recovery. `recovery`: the page's read (components/PlatformUsers.tsx keeps it
 *  while the page is open, so switching tabs never repeats it). */
export function KeyRecoveryRequests({ recovery }: { recovery: RecoveryRequests }) {
  const { me } = useAuth();
  const list = recovery.data?.list;
  const now = useRecoveryClock(list);
  const toDecide = requestsToDecide(list, me?.actor_id, now);
  const own = ownRequests(list, me?.actor_id);
  const [decision, setDecision] = useState<Decision | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const who = (r: RecoveryRequest) => requesterLabel(r.actor_id, recovery.data?.names);
  const open = (request: RecoveryRequest, d: Decision["decision"]) => {
    setNotice(null);
    setDecision({ request, who: who(request), subject: recoveryConfirmSubject(request, recovery.data?.names), decision: d });
  };
  const { reload } = recovery;
  const changed = useCallback(() => { void reload(); }, [reload]);

  return (
    <div id="key-recovery" className="scroll-mt-24">
      <RegistrySection title="Security-key recovery"
        description={<>A Zoiko Super Admin who has lost their security key asks for recovery from the sign-in screen. Another Super Admin approves
          it with their own key and hands over the one-time recovery code it gives, or rejects it. Nobody can decide their own request.</>}
        aside={
          <span className="flex flex-wrap items-center gap-3">
            {recovery.data && !recovery.loading && <span className="type-caption text-fg-muted">Read {fmtDate(recovery.data.readAt, true)}</span>}
            <Button size="sm" variant="secondary" icon={RotateCw} loading={recovery.loading} onClick={() => void recovery.reload()}>
              {recovery.loading ? "Refreshing…" : "Refresh"}
            </Button>
          </span>
        }>
        {/* Always present, so an outcome is announced when it is written; the visible copy below can be dismissed. */}
        <p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>
        {notice && <Alert tone="verified" onDismiss={() => setNotice(null)} className="mb-4">{notice}</Alert>}
        {recovery.loading && !recovery.data ? (
          <div role="status" aria-label="Loading recovery requests" className="space-y-2"><Skeleton className="h-5 w-48" /><Skeleton className="h-4 w-3/4" /></div>
        ) : !recovery.data ? (
          <ErrorState compact error={recovery.error} title="Recovery requests could not be loaded" onRetry={() => void recovery.reload()} />
        ) : (
          <div className="space-y-5">
            <div>
              <h3 className="type-secondary font-semibold text-fg">Waiting for your decision</h3>
              {toDecide.length === 0 ? (
                <EmptyState compact icon={KeyRound} title="No recovery requests await your decision"
                  description="Requests from other Zoiko Super Admins appear here until they are approved, rejected or expire." />
              ) : (
                <ul aria-label="Recovery requests waiting for your decision" className="mt-2 divide-y divide-line">
                  {toDecide.map((r) => (
                    <li key={r.request_id} className="flex flex-col gap-3 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-start sm:justify-between">
                      <div className="min-w-0">
                        <p className="break-words type-secondary font-medium text-fg">{who(r)}</p>
                        <p className="mt-0.5 break-words type-caption text-fg-secondary">Their reason: “{r.reason}”</p>
                        <p className="mt-0.5 type-caption text-fg-muted">Requested {fmtDate(r.created_at, true)} · decide by {fmtDate(r.expires_at, true)}</p>
                      </div>
                      <div className="flex shrink-0 gap-2">
                        <Button variant="secondary" size="sm" onClick={() => open(r, "reject")} aria-label={`Reject the recovery request from ${who(r)}`}>Reject</Button>
                        <Button variant="primary" size="sm" onClick={() => open(r, "approve")} aria-label={`Approve the recovery request from ${who(r)}`}>Approve</Button>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            {own.length > 0 && (
              <div className="border-t border-line pt-4">
                <h3 className="type-secondary font-semibold text-fg">Your own recovery requests</h3>
                <p className="mt-0.5 type-caption text-fg-secondary">Shown for your information: another Super Admin decides them.</p>
                <ul aria-label="Your own recovery requests" className="mt-2 divide-y divide-line">
                  {own.map((r) => (
                    <li key={r.request_id} className="flex flex-wrap items-start justify-between gap-2 py-2.5 first:pt-0 last:pb-0">
                      <div className="min-w-0">
                        <p className="break-words type-caption text-fg-secondary">“{r.reason}”</p>
                        <p className="mt-0.5 type-caption text-fg-muted">
                          Requested {fmtDate(r.created_at, true)}
                          {recoveryState(r, now) === "pending" ? ` · decide by ${fmtDate(r.expires_at, true)}` : ""}
                          {r.decided_at ? ` · decided ${fmtDate(r.decided_at, true)}` : ""}
                          {r.decision_reason ? ` · “${r.decision_reason}”` : ""}
                        </p>
                      </div>
                      <RecoveryBadge r={r} now={now} />
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </RegistrySection>
      {decision?.decision === "approve" && (
        <ApproveRecovery request={decision.request} who={decision.who} onChanged={changed} onClose={() => setDecision(null)} />
      )}
      {decision?.decision === "reject" && (
        <RejectRecovery request={decision.request} who={decision.who} subject={decision.subject} onChanged={changed}
          onClose={() => setDecision(null)} onRejected={(text) => { setDecision(null); setNotice(text); }} />
      )}
    </div>
  );
}

function RequestFacts({ request }: { request: RecoveryRequest }) {
  return (
    <dl className="grid gap-x-6 gap-y-1.5 sm:grid-cols-2">
      <div className="sm:col-span-2"><dt className="type-caption text-fg-muted">Their reason</dt><dd className="break-words type-secondary text-fg">“{request.reason}”</dd></div>
      <div><dt className="type-caption text-fg-muted">Requested</dt><dd className="type-secondary text-fg">{fmtDate(request.created_at, true)}</dd></div>
      <div><dt className="type-caption text-fg-muted">Decide by</dt><dd className="type-secondary text-fg">{fmtDate(request.expires_at, true)}</dd></div>
    </dl>
  );
}

/** Approve another Super Admin's recovery with this Super Admin's own security key: options for exactly this request
 *  (POST .../approval/options, an APPROVE_RECOVERY challenge naming it), the browser's key prompt, then POST .../approve
 *  {challenge_id, credential, reason}. The answer's recovery code is shown once, here. `onChanged`: the request is no
 *  longer waiting (or may not be), so the list is read again. */
function ApproveRecovery({ request, who, onChanged, onClose }: { request: RecoveryRequest; who: string; onChanged: () => void; onClose: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);  // one approval at a time: a second press before the first answers is ignored
  const [problem, setProblem] = useState<string | null>(null);
  const [approved, setApproved] = useState<ApprovedRecovery | null>(null);
  const [kept, setKept] = useState(false);
  const [copied, setCopied] = useState<"yes" | "failed" | null>(null);
  const reasonId = useId();
  const codeLabelId = useId();
  const codeView = useRef<HTMLDivElement>(null);
  const valid = recoveryReason(reason) !== null;
  // Nothing closes the dialog while the approval runs, nor, once the code is shown, before the approver says they have it:
  // it cannot be shown again.
  const close = () => {
    if (busy || (approved && !kept)) return;
    setApproved(null);
    onClose();
  };
  useEffect(() => { if (approved) codeView.current?.focus(); }, [approved]);

  const approve = async (e: FormEvent) => {
    e.preventDefault();
    const text = recoveryReason(reason);
    if (!text || running.current) return;
    if (typeof window === "undefined" || !webauthnAvailable(window)) {
      setProblem("Approving needs your security key, and this browser cannot use security keys. Nothing was approved. Open Zoiko Assure "
        + "in a current version of Chrome, Edge, Firefox or Safari, then try again.");
      return;
    }
    running.current = true;
    setBusy(true);
    setProblem(null);
    let step: "options" | "key" | "approve" = "options";
    let expiry: AbortSignal | null = null;
    let stated: number | null = null;
    try {
      const o = await api<Challenge<RequestOptionsJSON>>(recoveryPath(request.request_id, "approval/options"), { method: "POST" });
      step = "key";
      // The challenge's lifetime, from its options' relative timeout (never its expires_at against this browser's clock).
      expiry = AbortSignal.timeout(confirmationWindowMs(o?.public_key));
      stated = statedWindowMs(o?.public_key);
      const got = await navigator.credentials.get({ publicKey: requestOptions(o.public_key), signal: expiry });
      if (!got) throw new DOMException("No credential", "NotAllowedError");
      const credential = assertionJSON(got as unknown as Parameters<typeof assertionJSON>[0]);
      step = "approve";
      const answer = await api<unknown>(recoveryPath(request.request_id, "approve"), { method: "POST", json: { challenge_id: o.challenge_id, credential, reason: text } });
      onChanged();
      const a = approvedRecovery(answer, request.request_id);
      if (a) setApproved(a); else setProblem(APPROVAL_WITHOUT_CODE);
    } catch (err) {
      if (step === "key") {
        setProblem(expiry?.aborted ? expiredText(stated) : browserKeyProblem(err) ?? "Your security key could not be used, so nothing was approved. Try again.");
      } else if (step === "approve" && temporaryFailure(err)) {
        setProblem(APPROVAL_OUTCOME_UNKNOWN);
        onChanged();
      } else {
        setProblem(recoveryErrorText(err) ?? errText(err));
        if (requestNoLongerPending(err)) onChanged();
      }
    } finally {
      running.current = false;
      setBusy(false);
    }
  };

  const copy = async () => {
    if (!approved) return;
    try {
      await navigator.clipboard.writeText(approved.recovery_code);
      setCopied("yes");
    } catch {
      setCopied("failed");
    }
  };

  if (approved) {
    return (
      <Modal open onClose={close} title="Recovery code" size="md"
        footer={<Button variant="primary" disabled={!kept} onClick={close}>Done</Button>}>
        <div ref={codeView} tabIndex={-1} className="space-y-4 focus:outline-none">
          <Alert tone="verified" live="polite" title={`Recovery approved for ${who}`}>
            This is their one-time recovery code. It is shown only now: it is not stored anywhere and can&apos;t be shown again.
          </Alert>
          <div>
            <p id={codeLabelId} className="type-caption font-semibold text-fg-secondary">Recovery code</p>
            <p aria-labelledby={codeLabelId} className="mt-1 select-all break-all rounded-control border border-line bg-fg/3 px-3 py-2.5 font-mono text-[18px] font-semibold tracking-wider text-fg">
              {approved.recovery_code}
            </p>
            <p className="mt-1 type-caption text-fg-muted">
              Works once, for their account only{approved.code_expires_at ? `, until ${fmtUtcSeconds(approved.code_expires_at)}` : ""}.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button size="sm" variant="secondary" icon={Copy} onClick={() => void copy()}>{copied === "yes" ? "Copied" : "Copy code"}</Button>
            <span role="status" aria-live="polite" className="type-caption text-fg-muted">
              {copied === "yes" ? "Copied to your clipboard." : copied === "failed" ? "It couldn't be copied here: select it and copy it, or write it down." : ""}
            </span>
          </div>
          <ul className="list-disc space-y-1 pl-5 type-caption text-fg-secondary">
            <li>Give it to them yourself, in person or by another channel you trust, not through Zoiko Assure.</li>
            <li>They enter it on the sign-in screen under “Lost your key?” and register a new key with it. Every key now on their
              account then stops working, and their other sessions end.</li>
            <li>If you copied it, clear it from your clipboard once it is handed over.</li>
          </ul>
          <Checkbox checked={kept} onChange={(e) => setKept(e.target.checked)} label="I have the code and will hand it over myself"
            description="This closes only once this is ticked, because the code cannot be shown again." />
        </div>
      </Modal>
    );
  }

  return (
    <Modal open onClose={close} title="Approve recovery" size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>
      <Button type="submit" form={reasonId + "-form"} variant="primary" icon={KeyRound} disabled={!valid} loading={busy}>
        {busy ? "Waiting for your security key…" : "Approve with my security key"}
      </Button>
    </>}>
      <form id={reasonId + "-form"} onSubmit={approve} className="space-y-4">
        {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
        <Alert tone="warning" title={`Replacing the security keys of ${who}`}>
          Approve only after checking, by a channel other than Zoiko Assure (in person, or a call to a number you already know), that this
          request really comes from them. You then receive a one-time recovery code to hand over. With it they register a new security key:
          every key now on their account stops working and their other sessions end.
        </Alert>
        <RequestFacts request={request} />
        <Field label="Your reason for approving" required id={reasonId}
          hint={`Recorded in the audit trail with the request, for example how you checked who is asking. 3 to ${REASON_MAX} characters.`}>
          <Textarea id={reasonId} rows={3} maxLength={REASON_MAX} value={reason} onChange={(e) => setReason(e.target.value)} disabled={busy} />
        </Field>
        <p className="type-caption text-fg-muted">When you approve, your browser asks for your own security key. Touch it or unlock it as it asks.</p>
      </form>
    </Modal>
  );
}

/** Reject another Super Admin's recovery request (POST .../reject {reason}), confirmed with this Super Admin's own security
 *  key, as the server requires (app/step_up.py reject_recovery, T4-11): it refuses the request with 403 STEP_UP_REQUIRED
 *  until it carries an X-Step-Up confirmation of REJECT_RECOVERY on this request for this exact body. lib/api.ts then shows
 *  what is being confirmed (components/ActionConfirmation.tsx; the request named by `subject`, else by its kind, never an
 *  ID), asks for the key once and sends the same body again; cancelling, a refused key or an expired confirmation changes
 *  nothing and is said here. No code is issued and the person can ask again. */
function RejectRecovery({ request, who, subject, onChanged, onClose, onRejected }:
  { request: RecoveryRequest; who: string; subject: ConfirmSubject | undefined; onChanged: () => void; onClose: () => void;
    onRejected: (notice: string) => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const [problem, setProblem] = useState<string | null>(null);
  const reasonId = useId();
  const valid = recoveryReason(reason) !== null;
  const close = () => { if (!busy) onClose(); };
  const reject = async (e: FormEvent) => {
    e.preventDefault();
    const text = recoveryReason(reason);
    if (!text || running.current) return;
    running.current = true;
    setBusy(true);
    setProblem(null);
    try {
      await api<unknown>(recoveryPath(request.request_id, "reject"), { method: "POST", json: { reason: text }, confirmSubject: subject });
      onChanged();
      onRejected(`Recovery request from ${who} rejected. No code was issued; they can ask again.`);
    } catch (err) {
      setProblem(recoveryErrorText(err) ?? errText(err));
      if (requestNoLongerPending(err) || temporaryFailure(err)) onChanged();
    } finally {
      running.current = false;
      setBusy(false);
    }
  };
  return (
    <Modal open onClose={close} title="Reject recovery request" size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>
      <Button type="submit" form={reasonId + "-form"} variant="danger" icon={KeyRound} disabled={!valid} loading={busy}>
        {busy ? "Waiting for your security key…" : "Reject with my security key"}
      </Button>
    </>}>
      <form id={reasonId + "-form"} onSubmit={reject} className="space-y-4">
        {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
        <Alert tone="info" title={`Not replacing the security keys of ${who}`}>
          No recovery code is issued. They still can&apos;t sign in, and they can ask again.
        </Alert>
        <RequestFacts request={request} />
        <Field label="Reason" required id={reasonId} hint={`Shown to them and recorded in the audit trail. 3 to ${REASON_MAX} characters.`}>
          <Textarea id={reasonId} rows={3} maxLength={REASON_MAX} value={reason} onChange={(e) => setReason(e.target.value)} disabled={busy} />
        </Field>
        <p className="type-caption text-fg-muted">Rejecting needs your own security key. When you reject, you are shown exactly what you are
          confirming, then your browser asks for your key. Touch it or unlock it as it asks.</p>
      </form>
    </Modal>
  );
}
