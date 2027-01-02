"use client";

import { type FormEvent, useCallback, useEffect, useId, useRef, useState } from "react";
import { KeyRound, Plus, RotateCw } from "lucide-react";
import { ApiError, api, errText, temporaryFailure } from "@/lib/api";
import { expiredText } from "@/lib/actionConfirmation";
import { fmtDate } from "@/lib/format";
import {
  ADD_NOT_STARTED, ADD_OUTCOME_UNKNOWN, KEYS, LABEL_MAX, NO_SECURITY_KEYS, OPTIONS_UNUSABLE, REASON_MAX, REGISTRATION,
  REGISTRATION_OPTIONS, REVOKE_NOT_STARTED, REVOKE_OUTCOME_UNKNOWN, addKeyBody, addKeyOptions, addPromptProblem, addedText, canRevoke,
  isUnnamed, keyChallenge, keyErrorText, keyList, keyListChanged, otherKeys, registeredKey, revocationPath, revocationReason,
  revokePromptProblem, revokedText, sessionsEnded, type KeyList, type SecurityKey,
} from "@/lib/securityKeys";
import {
  assertionJSON, confirmationWindowMs, creationOptions, keyLabel, keysToUse, registrationJSON, requestOptions, statedWindowMs,
  webauthnAvailable,
} from "@/lib/webauthn";
import { Alert, Button, EmptyState, ErrorState, Field, Modal, Skeleton, TextInput, Textarea } from "./ds";
import { RegistrySection } from "./PlatformAdmin";

/* Users & Roles › Your Access › Your security keys (T9; #security-keys): the Super Admin's own keys, as GET /auth/step-up
   lists them, adding a further key and revoking one. The rules, the backend contract and the wording are
   lib/securityKeys.ts; the browser side of WebAuthn is lib/webauthn.ts, as for the sign-in confirmation
   (components/StepUp.tsx) and lost-key recovery (components/KeyRecovery.tsx, T8).

   - Adding: the browser asks first for a key already registered (the ADD_KEY confirmation the registration options
     carry), then registers the new key; the server registers it only with both. Success is said only after its 201.
   - Revoking: offered only while the account has another key, which must confirm it (the server allows exactly the other
     keys, and refuses the last one: 409 LAST_KEY). It ends the account's other sessions, so the page's session list is
     read again. Success is said only after the server's answer.
   A key is shown by the name the person gave it and when it was registered and last used; never by its record ID or
   credential ID. Nobody else's keys are listed: no route lists them. */

/* ------------------------------------------------------------------------------------------------ the read */
export type SecurityKeysState = {
  data: { list: KeyList; readAt: string } | null; error: unknown; loading: boolean;
  /** Reads the keys again from the server (never sharing a read already in flight). */
  reload: () => Promise<void>;
};

/** The account's keys, read once when first `enabled` and again on reload(). A failed read clears the list, so a list
 *  that may be out of date is never shown as the current one. */
export function useSecurityKeys({ enabled = true }: { enabled?: boolean } = {}): SecurityKeysState {
  const [state, setState] = useState<Omit<SecurityKeysState, "reload">>({ data: null, error: null, loading: enabled });
  const seq = useRef(0);
  const load = useCallback(async (fresh: boolean) => {
    const mine = ++seq.current;
    setState((s) => ({ ...s, error: null, loading: true }));
    try {
      const list = keyList(await api<unknown>(KEYS, fresh ? { fresh: true } : undefined));
      if (!list) throw new ApiError(0, null, undefined, "GET", "malformed");
      if (mine === seq.current) setState({ data: { list, readAt: new Date().toISOString() }, error: null, loading: false });
    } catch (e) {
      if (mine === seq.current) setState({ data: null, error: e, loading: false });
    }
  }, []);
  // Once, when first wanted. React's development double-invocation re-runs effects on the same instance, so the ref
  // keeps it from reading twice.
  const started = useRef(false);
  useEffect(() => {
    if (!enabled || started.current) return;
    started.current = true;
    void load(false);
  }, [enabled, load]);
  const reload = useCallback(() => load(true), [load]);
  return { ...state, reload };
}

/* ------------------------------------------------------------------------------------------------ the list */
/** The section. `onSessionsChanged`: revoking a key ends the account's other sessions, so the page's session list is
 *  read again then. */
export function SecurityKeys({ keys, onSessionsChanged }: { keys: SecurityKeysState; onSessionsChanged?: () => void }) {
  const [supported, setSupported] = useState(true);
  useEffect(() => { setSupported(webauthnAvailable(window)); }, []);
  const [adding, setAdding] = useState(false);
  const [revoking, setRevoking] = useState<SecurityKey | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const list = keys.data?.list ?? null;
  const own = list?.keys ?? [];
  const { reload } = keys;
  const changed = useCallback(() => { void reload(); }, [reload]);
  const sessionsChanged = useCallback(() => { onSessionsChanged?.(); }, [onSessionsChanged]);
  const revocable = canRevoke(own);

  return (
    <div id="security-keys" className="scroll-mt-24">
      <RegistrySection title="Your security keys"
        description={<>The keys registered to your own account. Each can confirm your sign-in and every change you make. Only you can add or
          revoke them, and each change is confirmed with a key you already have. Nobody else&apos;s keys are listed here.</>}
        aside={
          <span className="flex flex-wrap items-center gap-3">
            {keys.data && !keys.loading && <span className="type-caption text-fg-muted">Read {fmtDate(keys.data.readAt, true)}</span>}
            <Button size="sm" variant="secondary" icon={RotateCw} loading={keys.loading} onClick={() => void keys.reload()}>
              {keys.loading ? "Refreshing…" : "Refresh"}
            </Button>
            {list?.available && own.length > 0 && (
              <Button size="sm" variant="primary" icon={Plus} disabled={!supported} onClick={() => { setNotice(null); setAdding(true); }}>
                Add security key
              </Button>
            )}
          </span>
        }>
        {/* Always present, so an outcome is announced when it is written; the visible copy below can be dismissed. */}
        <p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>
        {notice && <Alert tone="verified" onDismiss={() => setNotice(null)} className="mb-4">{notice}</Alert>}
        {!supported && <Alert tone="warning" className="mb-4">{NO_SECURITY_KEYS}</Alert>}
        {keys.loading && !keys.data ? (
          <div role="status" aria-label="Loading your security keys" className="space-y-3">
            <Skeleton className="h-5 w-56" /><Skeleton className="h-4 w-3/4" /><Skeleton className="h-5 w-48" />
          </div>
        ) : !list ? (
          <ErrorState compact error={keys.error} title="Your security keys could not be loaded" onRetry={() => void keys.reload()} />
        ) : !list.available ? (
          <Alert tone="info">Security keys are used by Zoiko platform staff accounts only, so this account has none to manage.</Alert>
        ) : own.length === 0 ? (
          <EmptyState compact icon={KeyRound} title="No security keys registered"
            description="Your first key is registered when you sign in, with the one-time enrolment code your platform operator gives you." />
        ) : (
          <>
            <ul aria-label="Your security keys" className="divide-y divide-line">
              {own.map((k) => (
                <KeyRow key={k.id} k={k} revocable={revocable} disabled={!supported} onRevoke={() => { setNotice(null); setRevoking(k); }} />
              ))}
            </ul>
            {!revocable && (
              <p className="mt-3 type-caption text-fg-secondary">
                This is your only security key, so it can&apos;t be revoked: register another first. If it is lost, ask another Super Admin
                for recovery from the sign-in screen (“Lost your key?”).
              </p>
            )}
          </>
        )}
      </RegistrySection>
      {adding && (
        <AddSecurityKey keys={own} onChanged={changed} onClose={() => setAdding(false)} onAdded={(text) => { setAdding(false); setNotice(text); }} />
      )}
      {revoking && (
        <RevokeSecurityKey target={revoking} keys={own} onChanged={changed} onSessionsChanged={sessionsChanged}
          onClose={() => setRevoking(null)} onRevoked={(text) => { setRevoking(null); setNotice(text); }} />
      )}
    </div>
  );
}

/** When a key was last used, in words: `last_used_at` is set each time it answers a confirmation, never at registration. */
const lastUsed = (k: SecurityKey) => (k.last_used_at ? `Last used ${fmtDate(k.last_used_at, true)}` : "Not used since it was registered");

function KeyRow({ k, revocable, disabled, onRevoke }: { k: SecurityKey; revocable: boolean; disabled: boolean; onRevoke: () => void }) {
  const name = keyLabel(k.label);
  const registered = fmtDate(k.created_at, true);
  return (
    <li className="flex flex-col gap-3 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex min-w-0 items-start gap-3">
        <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-line bg-surface-raised text-fg-muted">
          <KeyRound size={15} aria-hidden />
        </span>
        <div className="min-w-0">
          <p className="break-words type-secondary font-medium text-fg">
            {name}{isUnnamed(k.label) && <span className="type-caption font-normal text-fg-muted"> (no name given)</span>}
          </p>
          <p className="mt-0.5 type-caption text-fg-muted">Registered {registered} · {lastUsed(k)}</p>
        </div>
      </div>
      {revocable && (
        <Button size="sm" variant="secondary" disabled={disabled} onClick={onRevoke} aria-label={`Revoke ${name}, registered ${registered}`}>
          Revoke
        </Button>
      )}
    </li>
  );
}

function KeyFacts({ k }: { k: SecurityKey }) {
  return (
    <dl className="grid gap-x-6 gap-y-1.5 sm:grid-cols-3">
      <div><dt className="type-caption text-fg-muted">Name</dt><dd className="break-words type-secondary text-fg">{keyLabel(k.label)}</dd></div>
      <div><dt className="type-caption text-fg-muted">Registered</dt><dd className="type-secondary text-fg">{fmtDate(k.created_at, true)}</dd></div>
      <div><dt className="type-caption text-fg-muted">Last used</dt><dd className="type-secondary text-fg">{k.last_used_at ? fmtDate(k.last_used_at, true) : "Not since it was registered"}</dd></div>
    </dl>
  );
}

/* ------------------------------------------------------------------------------------------------ adding a key */
type AddStep = "options" | "current" | "new" | "saving";
const ADD_BUTTON: Record<AddStep, string> = {
  options: "Starting…", current: "Waiting for a key you already have…", new: "Waiting for your new key…", saving: "Saving…",
};
const ADD_STATUS: Record<AddStep, string> = {
  options: "Starting…",
  current: "Step 1 of 2: your browser is asking for a key you already have. Touch it or unlock it.",
  new: "Step 2 of 2: your browser is asking for the new key. Touch it or unlock it.",
  saving: "Saving your new key…",
};

/** Adds a further key: POST /auth/webauthn/registration/options (no enrolment code), a key already registered answers the
 *  answer's `authorisation` (navigator.credentials.get), the new key is created with its options
 *  (navigator.credentials.create), then POST /auth/webauthn/registration with both. `onChanged`: the keys may have
 *  changed, so they are read again. `onAdded`: the server has registered the key (201). */
function AddSecurityKey({ keys, onAdded, onChanged, onClose }:
  { keys: SecurityKey[]; onAdded: (notice: string) => void; onChanged: () => void; onClose: () => void }) {
  const [label, setLabel] = useState("");
  const [step, setStep] = useState<AddStep | null>(null);
  const busy = step !== null;
  const running = useRef(false);  // one attempt at a time: a second press before the first ends is ignored
  const [problem, setProblem] = useState<string | null>(null);
  const formId = useId();
  const labelId = useId();
  // Nothing closes the dialog while an attempt runs (Escape, the backdrop, Close and Cancel included).
  const close = () => { if (!busy) onClose(); };

  const add = async (e: FormEvent) => {
    e.preventDefault();
    if (running.current) return;
    if (typeof window === "undefined" || !webauthnAvailable(window)) { setProblem(NO_SECURITY_KEYS); return; }
    running.current = true;
    setProblem(null);
    let at: AddStep = "options";
    setStep(at);
    let expiry: AbortSignal | null = null;
    let stated: number | null = null;
    try {
      const o = addKeyOptions(await api<unknown>(REGISTRATION_OPTIONS, { method: "POST" }));
      if (!o) { setProblem(OPTIONS_UNUSABLE); return; }
      // Both challenges were issued together: one deadline for both prompts, from their options' relative timeouts
      // (never expires_at against this browser's clock).
      expiry = AbortSignal.timeout(Math.min(confirmationWindowMs(o.register.public_key), confirmationWindowMs(o.confirm.public_key)));
      const windows = [statedWindowMs(o.register.public_key), statedWindowMs(o.confirm.public_key)].filter((w): w is number => w !== null);
      stated = windows.length ? Math.min(...windows) : null;
      at = "current";
      setStep(at);
      const got = await navigator.credentials.get({ publicKey: requestOptions(o.confirm.public_key), signal: expiry });
      if (!got) throw new DOMException("No credential", "NotAllowedError");
      const assertion = assertionJSON(got as unknown as Parameters<typeof assertionJSON>[0]);
      at = "new";
      setStep(at);
      const created = await navigator.credentials.create({ publicKey: creationOptions(o.register.public_key), signal: expiry });
      if (!created) throw new DOMException("No credential", "NotAllowedError");
      const credential = registrationJSON(created as unknown as Parameters<typeof registrationJSON>[0]);
      at = "saving";
      setStep(at);
      const answer = await api<unknown>(REGISTRATION, { method: "POST", json: addKeyBody(o, credential, assertion, label) });
      // Said only now, after the server's 201: the key is registered. The list is read again from the server.
      onChanged();
      const registered = registeredKey(answer);
      onAdded(addedText(registered ? registered.label : label.trim() || null));
    } catch (err) {
      if (at === "current" || at === "new") {
        setProblem(expiry?.aborted ? expiredText(stated) : addPromptProblem(err, at));
      } else if (at === "saving" && temporaryFailure(err)) {
        setProblem(ADD_OUTCOME_UNKNOWN);
        onChanged();
      } else if (at === "options" && temporaryFailure(err)) {
        setProblem(ADD_NOT_STARTED);
      } else {
        setProblem(keyErrorText(err) ?? errText(err));
        if (keyListChanged(err)) onChanged();
      }
    } finally {
      running.current = false;
      setStep(null);
    }
  };

  return (
    <Modal open onClose={close} title="Add a security key" size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>
      <Button type="submit" form={formId} variant="primary" icon={KeyRound} loading={busy}>{step ? ADD_BUTTON[step] : "Add security key"}</Button>
    </>}>
      <form id={formId} onSubmit={add} className="space-y-4">
        {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
        <Alert tone="info" title="You need two keys: one you already have, and the new one">
          <ol className="mt-1 list-decimal space-y-1 pl-5">
            <li><span className="font-semibold">First, a key you already have</span>, to confirm it is you: {keysToUse(keys)}.</li>
            <li><span className="font-semibold">Then the new key</span>, which is registered to your account. Use a key that isn&apos;t registered yet.</li>
          </ol>
          <p className="mt-2">Your browser asks for each in turn. Each confirmation is valid for a short time only, so have both keys ready.</p>
        </Alert>
        <Field label="Key name" optional id={labelId}
          hint="Helps you tell your keys apart, for example “YubiKey 5C (spare)”. Shown to you and recorded in the audit trail.">
          <TextInput id={labelId} value={label} maxLength={LABEL_MAX} onChange={(e) => setLabel(e.target.value)} disabled={busy} autoComplete="off" />
        </Field>
        <p role="status" aria-live="polite" className={step ? "type-secondary font-medium text-fg" : "sr-only"}>{step ? ADD_STATUS[step] : ""}</p>
        <p className="type-caption text-fg-muted">Adding a key is recorded in the platform audit trail. Your other sessions stay signed in.</p>
      </form>
    </Modal>
  );
}

/* ---------------------------------------------------------------------------------------------- revoking a key */
/** Revokes `target`, confirmed with another of the account's keys: POST .../{id}/revocation/options (its options allow
 *  only the other keys), the browser's key prompt, then POST .../{id}/revoke {challenge_id, credential, reason}.
 *  `onChanged`: the keys may have changed, so they are read again. `onSessionsChanged`: the account's other sessions may
 *  have ended. `onRevoked`: the server has revoked the key. */
function RevokeSecurityKey({ target, keys, onChanged, onSessionsChanged, onRevoked, onClose }: {
  target: SecurityKey; keys: SecurityKey[]; onChanged: () => void; onSessionsChanged: () => void; onRevoked: (notice: string) => void;
  onClose: () => void;
}) {
  const others = otherKeys(keys, target.id);
  const name = keyLabel(target.label);
  const registered = fmtDate(target.created_at, true);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);  // one attempt at a time: a second press before the first ends is ignored
  const [problem, setProblem] = useState<string | null>(null);
  const reasonId = useId();
  const valid = revocationReason(reason) !== null;
  // Nothing closes the dialog while an attempt runs (Escape, the backdrop, Close and Cancel included).
  const close = () => { if (!busy) onClose(); };

  const revoke = async (e: FormEvent) => {
    e.preventDefault();
    const text = revocationReason(reason);
    if (!text || running.current) return;
    if (typeof window === "undefined" || !webauthnAvailable(window)) { setProblem(NO_SECURITY_KEYS); return; }
    running.current = true;
    setBusy(true);
    setProblem(null);
    let step: "options" | "key" | "revoke" = "options";
    let expiry: AbortSignal | null = null;
    let stated: number | null = null;
    try {
      const o = keyChallenge(await api<unknown>(revocationPath(target.id, "revocation/options"), { method: "POST" }));
      if (!o) { setProblem(OPTIONS_UNUSABLE); return; }
      // The challenge's lifetime, from its options' relative timeout (never its expires_at against this browser's clock).
      expiry = AbortSignal.timeout(confirmationWindowMs(o.public_key));
      stated = statedWindowMs(o.public_key);
      step = "key";
      const got = await navigator.credentials.get({ publicKey: requestOptions(o.public_key), signal: expiry });
      if (!got) throw new DOMException("No credential", "NotAllowedError");
      const credential = assertionJSON(got as unknown as Parameters<typeof assertionJSON>[0]);
      step = "revoke";
      const answer = await api<unknown>(revocationPath(target.id, "revoke"), { method: "POST", json: { challenge_id: o.challenge_id, credential, reason: text } });
      // Said only now, after the server's answer: the key is revoked and the account's other sessions have ended.
      onChanged();
      onSessionsChanged();
      onRevoked(revokedText(name, registered, sessionsEnded(answer, target.id)));
    } catch (err) {
      if (step === "key") {
        setProblem(expiry?.aborted ? expiredText(stated) : revokePromptProblem(err));
      } else if (step === "revoke" && temporaryFailure(err)) {
        setProblem(REVOKE_OUTCOME_UNKNOWN);
        onChanged();
        onSessionsChanged();
      } else if (step === "options" && temporaryFailure(err)) {
        setProblem(REVOKE_NOT_STARTED);
      } else {
        setProblem(keyErrorText(err) ?? errText(err));
        if (keyListChanged(err)) onChanged();
      }
    } finally {
      running.current = false;
      setBusy(false);
    }
  };

  return (
    <Modal open onClose={close} title="Revoke security key" size="md" footer={<>
      <Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>
      <Button type="submit" form={reasonId + "-form"} variant="danger" icon={KeyRound} disabled={!valid} loading={busy}>
        {busy ? "Waiting for your other security key…" : "Revoke with another key"}
      </Button>
    </>}>
      <form id={reasonId + "-form"} onSubmit={revoke} className="space-y-4">
        {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
        <Alert tone="warning" title={`Revoking “${name}”`}>
          It stops working at once: it can no longer confirm your sign-in or your changes. Every other session of yours is signed out; this
          one stays signed in. This can&apos;t be undone.
        </Alert>
        <KeyFacts k={target} />
        <p className="type-secondary text-fg-secondary">
          Confirm with one of your other keys: <span className="font-semibold text-fg">{keysToUse(others)}</span>. The key you are revoking
          can&apos;t confirm its own revocation. Your browser asks for the key when you revoke.
        </p>
        {others.length === 1 && (
          <p className="type-caption text-fg-secondary">
            Afterwards “{keyLabel(others[0].label)}” is your only key. Register a second key soon, so that losing one doesn&apos;t lock you out.
          </p>
        )}
        <Field label="Reason" required id={reasonId}
          hint={`Recorded in the audit trail, for example “Lost on 12 December” or “Replaced by a new key”. 3 to ${REASON_MAX} characters.`}>
          <Textarea id={reasonId} rows={2} maxLength={REASON_MAX} value={reason} onChange={(e) => setReason(e.target.value)} disabled={busy} />
        </Field>
      </form>
    </Modal>
  );
}
