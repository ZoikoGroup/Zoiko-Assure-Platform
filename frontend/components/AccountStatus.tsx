"use client";

import { useId, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { errText } from "@/lib/api";
import { accountStatus, changeOutcome, type AccountStatus } from "@/lib/platformAdmin";
import { STATUS_ICON, STATUS_TONE } from "@/components/ds/Status";
import { Alert, Button, Field, Modal, Textarea } from "@/components/ds";
import { unconfirmedReason } from "@/components/PlatformAdmin";

/* SA5 BE-02 for the Super Admin: an account's status (ACTIVE or DEACTIVATED) as a badge, and the dialog that deactivates or
   reactivates it (POST /platform/principals/{id}/deactivate or /reactivate {reason}; routers/platform.py). The same route
   serves an Organisation Admin (from the organisation's record) and a Zoiko staff account (from Users & Roles); each
   caller says what is sent, how a change is checked and what the page then shows.

   Deactivating ends every session of the account at once and the account is refused at sign-in and on every request until
   it is reactivated; reactivating lets it sign in again, and no ended session comes back. What deactivation means for the
   account's roles is an open decision (A9, IAM Lead), so nothing here says either way.

   Each change is confirmed with the Super Admin's security key for that very change (security review D2): the server
   answers 403 STEP_UP_REQUIRED, and lib/api.ts shows what is confirmed, asks the key and sends the same request again. */

/** An account's status as a labelled chip (icon and text, never colour alone); the recorded code is its title. A status
 *  this screen does not know is shown as recorded. */
export function AccountStatusBadge({ status, size = "md" }: { status: unknown; size?: "sm" | "md" }) {
  const known = accountStatus(status);
  const s = known === "ACTIVE" ? { label: "Active", tone: "verified" as const }
    : known === "DEACTIVATED" ? { label: "Deactivated", tone: "critical" as const }
    : { label: typeof status === "string" && status ? status : "Not recorded", tone: "unknown" as const };
  const Icon = STATUS_ICON[s.tone];
  return (
    <span title={`Account status: ${typeof status === "string" && status ? status : "not recorded"}`}
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-chip border ${size === "sm" ? "px-1.5" : "px-2 py-0.5"} type-caption font-semibold ${STATUS_TONE[s.tone]}`}>
      <Icon size={size === "sm" ? 11 : 12} strokeWidth={2.5} aria-hidden className="shrink-0" /><span className="sr-only">Account status: </span>{s.label}
    </span>
  );
}

/** Why a change did not go through.
 *  - refused: the server refused it (403, 422 …) and nothing was changed.
 *  - stale: the server answered 409 or 404 and the account, read again, does not show the change: the page was showing an
 *    older state (another Super Admin, or an earlier attempt, had changed it), or a rule of the server's refused it.
 *  - unconfirmed: no answer, or a server fault, and the account read again does not show the change.
 *  `recheckError`: the account could not be read again, so nothing is known yet. */
type Problem = { kind: "refused" | "stale" | "unconfirmed"; error: unknown; recheckError?: unknown };

/** What any change through ReasonedChange is given: how it is sent, checked and reported. */
type ChangeHandlers<T> = {
  /** Why the change cannot be sent now (the server would refuse it), shown instead of letting it be sent. */
  blocked?: ReactNode;
  /** Sends the change with the reason given; resolves to the server's answer. */
  send: (reason: string) => Promise<T>;
  /** The server's answer to a change that was made: the page takes it. */
  onSaved: (result: T) => void;
  /** Reads the account again (once, after an answer that may hide a saved change, a 409 or a 404) and gives the page
   *  what it read; resolves to whether the account now has `target` status. */
  recheck: () => Promise<boolean>;
  /** The account could not be read again: whatever the page holds may be out of date. */
  onRecheckFailed?: () => void;
  /** What the page says once the dialog has closed: after a change the server confirmed (`saved`, given its answer), or
   *  when the account read again already had the status asked for. */
  messages: { saved: (result: T) => string; already: string; recovered: string };
  onDone: (message: string) => void;
  onClose: () => void;
};

export type AccountChangeProps<T> = ChangeHandlers<T> & {
  /** The account holder's name, as the page shows it. */
  name: string;
  /** What the change asks for: DEACTIVATED (Deactivate) or ACTIVE (Reactivate). */
  target: AccountStatus;
  /** Where the change is recorded, in words ("Acme Ltd's audit trail", "the platform audit trail"). */
  recordedIn: string;
};

/** Deactivate or reactivate one account, with a mandatory reason (3 to 500 characters, recorded in the audit trail).
 *
 *  The server needs a security-key confirmation of this very change (security review D2, app/step_up.py). When it answers
 *  403 STEP_UP_REQUIRED, lib/api.ts asks the person's key for it and sends the change again with the same reason, with no
 *  further click; a prompt that is closed or times out changes nothing and is shown as the refusal.
 *
 *  While the request (and its key prompt) is under way nothing closes the dialog and a second submit is ignored (refs: the shared
 *  dialog keeps the close it was given when it opened). The routes take no idempotency key, so an answer that may hide a
 *  saved change (no answer, a server fault), a 409 (the account already has that status, or the server keeps an active
 *  organisation's last active admin) and a 404 (the account is no longer one this role manages) are followed by one fresh
 *  read: if it shows the status asked for, the change is taken as made. Sending again is safe: a status already held is
 *  refused with a 409 and nothing is written twice. */
export function ChangeAccountStatus<T>(props: AccountChangeProps<T>) {
  const { name, target, recordedIn, ...handlers } = props;
  const deactivating = target === "DEACTIVATED";
  return (
    <ReasonedChange<T> {...handlers}
      title={deactivating ? "Deactivate account" : "Reactivate account"}
      submitLabel={deactivating ? "Deactivate account" : "Reactivate account"}
      danger={deactivating} checkingLabel="Checking the account…" subject="The account"
      summary={deactivating ? (
        <Alert tone="critical" title={`Deactivating ${name}'s account`}>
          <ul className="mt-1 list-disc space-y-1 pl-5">
            <li>Every active session of theirs is ended now.</li>
            <li>They cannot sign in or use Zoiko Assure until the account is reactivated.</li>
            <li>The account is not deleted, and no record is changed.</li>
            <li>The change and your reason are recorded in {recordedIn}.</li>
            <li>You confirm it with your security key.</li>
          </ul>
        </Alert>
      ) : (
        <Alert tone="info" title={`Reactivating ${name}'s account`}>
          <ul className="mt-1 list-disc space-y-1 pl-5">
            <li>They can sign in again. Sessions that ended when the account was deactivated stay ended.</li>
            <li>The change and your reason are recorded in {recordedIn}.</li>
            <li>You confirm it with your security key.</li>
          </ul>
        </Alert>
      )} />
  );
}

export type ReasonedChangeProps<T> = ChangeHandlers<T> & {
  title: string;
  /** The send button's label, and whether it looks destructive. While the change is sent the button asks for the key. */
  submitLabel: string;
  danger?: boolean;
  /** The close button's label (Cancel unless the change is itself a cancellation). */
  closeLabel?: string;
  /** The send button's label while the outcome is checked by a fresh read. */
  checkingLabel: string;
  /** What is read again when the outcome is in doubt, as a sentence's subject ("The account"). */
  subject: string;
  /** What the change does, shown above the reason. */
  summary: ReactNode;
};

/** One change to an account, with a mandatory reason (3 to 500 characters, recorded in the audit trail), the
 *  security-key confirmation the server asks for (lib/api.ts), and one fresh read whenever the outcome is in doubt (the
 *  rules are ChangeAccountStatus's, above). */
export function ReasonedChange<T>(props: ReasonedChangeProps<T>) {
  const { blocked, send: post, onSaved, recheck, onRecheckFailed, messages, onDone, onClose } = props;
  const { title, submitLabel, danger, closeLabel = "Cancel", checkingLabel, subject, summary } = props;
  const [reason, setReason] = useState("");
  const [phase, setPhase] = useState<"idle" | "sending" | "checking">("idle");
  const [problem, setProblem] = useState<Problem | null>(null);
  const busy = useRef(false);
  const formId = useId();
  const trimmed = reason.trim();
  const valid = trimmed.length >= 3 && trimmed.length <= 500;
  const close = () => { if (!busy.current) onClose(); };

  const send = (why: string) => {
    if (busy.current) return;
    busy.current = true;
    setPhase("sending");
    setProblem(null);
    void (async () => {
      try {
        const r = await post(why);
        onSaved(r);  // the server's own answer, so the page is current without a second read
        onDone(messages.saved(r));
        onClose();
      } catch (err) {
        const outcome = changeOutcome(err);
        const status = err && typeof err === "object" ? (err as { status?: unknown }).status : undefined;
        // A 403 (including a key confirmation not given), a 422 …: refused, and nothing here is in doubt. No answer, a server fault, a 409
        // or a 404: the account is read again once.
        if (outcome === "refused" && status !== 404) { setProblem({ kind: "refused", error: err }); return; }
        setPhase("checking");
        const kind = outcome === "unknown" ? "unconfirmed" : "stale";
        try {
          if (await recheck()) {
            onDone(kind === "unconfirmed" ? messages.recovered : messages.already);
            onClose();
            return;
          }
          setProblem({ kind, error: err });
        } catch (again) {
          onRecheckFailed?.();
          setProblem({ kind, error: err, recheckError: again });
        }
      } finally {
        busy.current = false;
        setPhase("idle");
      }
    })();
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!valid || blocked) return;
    send(trimmed);
  };
  const working = phase !== "idle";
  const locked = working;
  return (
    <Modal open onClose={close} title={title} size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={locked}>{closeLabel}</Button>
      <Button type="submit" form={formId} variant={danger ? "danger" : "primary"} disabled={!valid || !!blocked} loading={working}>
        {phase === "checking" ? checkingLabel : working ? "Confirm with your security key…" : submitLabel}
      </Button>
    </>}>
      <form id={formId} onSubmit={submit} className="space-y-4">
        {problem && <ProblemAlert problem={problem} subject={subject} />}
        {blocked}
        {summary}
        <Field label="Reason" required hint="Recorded in the audit trail. 3 to 500 characters.">
          <Textarea rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} disabled={locked} />
        </Field>
      </form>
    </Modal>
  );
}

function ProblemAlert({ problem, subject }: { problem: Problem; subject: string }) {
  if (problem.kind === "refused") return <Alert tone="critical" live="assertive">{errText(problem.error)}</Alert>;
  if (problem.kind === "stale") {
    return (
      <Alert tone="warning" live="assertive" title="The server did not make this change">
        It answered: {errText(problem.error).replace(/\.$/, "")}.{" "}
        {problem.recheckError
          ? <>{subject} could not be read again ({errText(problem.recheckError)}). Close this dialog and reload the page before trying again.</>
          : <>{subject} has been read again and the page now shows its current state: check it before trying again.</>}
      </Alert>
    );
  }
  return (
    <Alert tone="warning" live="assertive" title={problem.recheckError ? "The change may have been saved" : "The change was not confirmed"}>
      {unconfirmedReason(problem.error)}{" "}
      {problem.recheckError
        ? <>{subject} could not be read again to check ({errText(problem.recheckError)}). Close this dialog and reload the page to see whether it was saved. Trying again cannot apply it twice.</>
        : <>{subject}, read again just now, does not show the change. You can try again; trying again cannot apply it twice.</>}
    </Alert>
  );
}
