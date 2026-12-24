"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import { api, errText, replaceSession } from "@/lib/api";
import { useAuth } from "@/lib/actor";
import {
  ENROLMENT_BUTTON, ENROLMENT_CODE_MAX_INPUT, ENROLMENT_OUTCOME_UNKNOWN, KEY_NAME_MAX, enrolmentCodeProblem, enrolmentFailure, registerFirstKey,
  type EnrolmentStep,
} from "@/lib/keyEnrolment";
import { recoveryErrorText } from "@/lib/keyRecovery";
import {
  ENROLMENT_CODE_LENGTH, assertionJSON, browserKeyProblem, creationOptions, enrolmentCode, keyLabel, keysToUse, registrationJSON,
  requestOptions, webauthnAvailable, type Challenge, type CreationOptionsJSON, type RequestOptionsJSON, type StepUpResult, type StepUpStatus,
} from "@/lib/webauthn";
import { Alert, Button, Field, Skeleton, TextInput } from "@/components/ds";
import { LostKeyRecovery } from "./KeyRecovery";

/* Security-key confirmation of a platform Super Admin's sign-in (security review D2; backend app/step_up.py, SA1 BE-07;
   ZA-IAM-001 IAM-REQ-006). The password alone opens nothing: until the session is confirmed with an enrolled key the
   server refuses it everything but this (403 MFA_REQUIRED / MFA_ENROLMENT_REQUIRED), so the Shell shows only this panel
   (components/Shell.tsx). Each platform write is then confirmed with the key again, for that action alone (lib/api.ts).

   - With no key registered, it offers to register one. The signed-in session alone is not enough (BE-01 F1): the first
     key also needs the single-use enrolment code a platform operator issued for this account and gave the person by
     another channel (backend app/enrolment.py). The exchange, and what each of its failures means, are
     lib/keyEnrolment.ts: once the registration has been sent, the keys are read again before anything is said about
     its outcome, as the answer can be lost after the server registered the key. A further key needs a confirmation
     with a key already registered: it is
     added from Users & Roles › Your Access (components/SecurityKeys.tsx, T9), not here (the server enforces all of it).
   - With a key registered but lost, "Lost your key?" asks another Super Admin for recovery (components/KeyRecovery.tsx,
     T8) and registers the replacement key with the one-time recovery code they hand over: the same two calls as a first
     key, with that code as the enrolment code. The server then revokes every earlier key and ends the account's other
     sessions, and the new key confirms the sign-in like any other.
   - Confirming replaces this session with a new one (new token, same expiry), which the app takes over at once
     (lib/actor.tsx adoptSession).
   - There is no other way to confirm: nothing weaker stands in for a security key (ZA-IAM-001 §20). */

type Phase = "idle" | "registering" | "confirming";

/** The panel itself. `onConfirmed`: called once the session has been replaced by a confirmed one. `onBusy`: whether a
 *  key prompt or request is under way, so whatever holds the panel can refuse to go away meanwhile. */
export function StepUpPanel({ onConfirmed, onBusy }: { onConfirmed: () => void; onBusy?: (busy: boolean) => void }) {
  const { adoptSession } = useAuth();
  const [status, setStatus] = useState<StepUpStatus | null>(null);
  const [statusError, setStatusError] = useState<unknown>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [problem, setProblem] = useState<string | null>(null);
  // Which registration just succeeded: a first key, or a replacement registered with a recovery code.
  const [registered, setRegistered] = useState<"first" | "recovery" | null>(null);
  // "Lost your key?" was chosen: the recovery request and the replacement key's registration are shown instead.
  const [recovering, setRecovering] = useState(false);
  const [label, setLabel] = useState("");
  const [code, setCode] = useState("");
  const enrolment_code = enrolmentCode(code);
  // The first key's form: where its exchange is, whether the code field has been left, and the server's refusal of the code.
  const [step, setStep] = useState<EnrolmentStep | null>(null);
  const [codeTouched, setCodeTouched] = useState(false);
  const [codeRefused, setCodeRefused] = useState<string | null>(null);
  const codeMessage = codeRefused ?? (codeTouched ? enrolmentCodeProblem(code) : null);
  // One prompt at a time: a second click before the browser's prompt has answered is ignored (a ref: state lags a render).
  const running = useRef(false);
  // Where focus goes once nothing runs any more: what held it was disabled meanwhile, or is no longer shown.
  const focusAfter = useRef<"code" | "register" | "confirm" | null>(null);
  const codeInput = useRef<HTMLInputElement>(null);
  const registerButton = useRef<HTMLButtonElement>(null);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const [supported, setSupported] = useState(true);
  const titleId = useId();
  useEffect(() => { setSupported(webauthnAvailable(typeof window === "undefined" ? undefined : window)); }, []);

  /** Reads the account's keys again. Answers them, or null when they could not be read. */
  const load = useCallback(async (): Promise<StepUpStatus | null> => {
    setStatusError(null);
    try {
      const s = await api<StepUpStatus>("/auth/step-up", { fresh: true });
      setStatus(s);
      return s;
    } catch (e) {
      setStatusError(e);
      return null;
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  // Before any further input is handled (a layout effect): the holder's own buttons must not act on a second click.
  useLayoutEffect(() => { onBusy?.(phase !== "idle"); }, [phase, onBusy]);
  useEffect(() => {
    if (phase !== "idle" || !focusAfter.current) return;
    const target = { code: codeInput, register: registerButton, confirm: confirmButton }[focusAfter.current];
    focusAfter.current = null;
    target.current?.focus();
  }, [phase]);

  /** `refusal`: words for an API refusal this step knows better than the application's own (errText). */
  const run = async (next: Phase, work: () => Promise<void>, refusal?: (e: unknown) => string | null) => {
    if (running.current) return;
    running.current = true;
    setPhase(next);
    setProblem(null);
    try {
      await work();
    } catch (e) {
      setProblem(browserKeyProblem(e, next === "registering") ?? refusal?.(e) ?? errText(e));
    } finally {
      running.current = false;
      setStep(null);
      setPhase("idle");
    }
  };

  /** The first key's exchange (lib/keyEnrolment.ts). Answers whether the key is registered; if not, says why: beside the
   *  code when the server refused it, otherwise above the form. */
  const enrolFirstKey = async (): Promise<boolean> => {
    let at: EnrolmentStep | null = null;
    setCodeRefused(null);
    try {
      await registerFirstKey({ code, label }, {
        post: (path, json) => api(path, { method: "POST", json }),
        create: (options) => navigator.credentials.create(options),
        onStep: (s) => { at = s; setStep(s); },
      });
      return true;
    } catch (e) {
      const f = enrolmentFailure(e, at);
      focusAfter.current = "register";
      if (f.recheck) {
        const s = await load();
        if (s && s.credentials.length > 0) return true;  // the account had none, so the key there now is this one
        if (!s) { setProblem(ENROLMENT_OUTCOME_UNKNOWN); return false; }
      }
      if (f.field) {
        setCodeRefused(f.message);
        focusAfter.current = "code";
      } else {
        setProblem(f.message);
      }
      return false;
    }
  };

  /** Registers a key with the code typed in: the operator's enrolment code for a first key or, with `recovery`, the
   *  recovery code another Super Admin handed over, which replaces the lost keys (lib/keyRecovery.ts). The same two calls
   *  either way; the server tells the codes apart and refuses one that does not apply. */
  const register = (recovery: boolean) => run("registering", async () => {
    if (!enrolment_code) return;  // the button waits for a whole code
    if (recovery) {
      const o = await api<Challenge<CreationOptionsJSON>>("/auth/webauthn/registration/options", { method: "POST", json: { enrolment_code } });
      const created = await navigator.credentials.create({ publicKey: creationOptions(o.public_key) });
      if (!created) throw new DOMException("No credential", "NotAllowedError");
      await api("/auth/webauthn/registration", {
        method: "POST",
        json: {
          challenge_id: o.challenge_id, credential: registrationJSON(created as unknown as Parameters<typeof registrationJSON>[0]),
          label: label.trim() || null, enrolment_code,
        },
      });
    } else if (!(await enrolFirstKey())) return;
    // Said only now, after the server has answered 201 or its list holds the key: the key is registered (and, for a
    // recovery, the lost ones revoked).
    setRegistered(recovery ? "recovery" : "first");
    setRecovering(false);
    setLabel("");
    setCode("");
    setCodeTouched(false);
    focusAfter.current = "confirm";
    await load();
  }, recovery ? (e) => recoveryErrorText(e, true) : undefined);

  // Entering or leaving recovery starts afresh: no code, name or message is carried from one form to the other.
  const recover = (on: boolean) => {
    if (phase !== "idle") return;
    setRecovering(on);
    setCode("");
    setCodeTouched(false);
    setCodeRefused(null);
    setLabel("");
    setProblem(null);
    setRegistered(null);
  };

  const confirm = () => run("confirming", async () => {
    const o = await api<Challenge<RequestOptionsJSON>>("/auth/step-up/options", { method: "POST" });
    const got = await navigator.credentials.get({ publicKey: requestOptions(o.public_key) });
    if (!got) throw new DOMException("No credential", "NotAllowedError");
    const credential = assertionJSON(got as unknown as Parameters<typeof assertionJSON>[0]);
    await replaceSession(
      () => api<StepUpResult>("/auth/step-up", { method: "POST", json: { challenge_id: o.challenge_id, credential } }),
      (r) => adoptSession(r.token, r.expires_at));
    onConfirmed();
  });

  return (
    <section aria-labelledby={titleId} className="space-y-4 rounded-card border border-line bg-surface-raised/60 p-4">
      <div className="flex items-start gap-3">
        <ShieldCheck size={20} aria-hidden className="mt-0.5 shrink-0 text-accent-fg" />
        <div className="min-w-0">
          <h3 id={titleId} className="type-secondary font-semibold text-fg">Confirm your sign-in with a security key</h3>
          <p className="mt-0.5 type-caption text-fg-secondary">
            Zoiko platform administrator accounts sign in with a password and a security key (a hardware key or a passkey
            on this device). Your password alone opens nothing. Each change you make is confirmed with the key again.
          </p>
        </div>
      </div>

      {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
      {registered && !problem && (
        <Alert tone="verified" live="polite">
          {registered === "recovery"
            ? "Replacement security key registered. Your earlier keys no longer work and your other sessions have ended. Now use the new key to confirm."
            : "Security key registered. Now use it to confirm."}
        </Alert>
      )}

      {status?.paused ? (
        // The TEMPORARY local-development pause (backend app/mfa_pause.py): the server refuses every key ceremony, so
        // neither registration nor confirmation is offered. Nothing about the account's keys has changed.
        <Alert tone="warning" title="Security keys are paused (local development only)">
          Registering and confirming security keys is paused on this machine (ZA_DEV_PAUSE_SUPER_ADMIN_MFA=1). Your
          existing keys are kept unchanged. Turn the pause off and restart the API to use them again.
        </Alert>
      ) : !supported ? (
        <Alert tone="critical" title="This browser cannot use security keys">
          Open Zoiko Assure in a current version of Chrome, Edge, Firefox or Safari to confirm your sign-in.
        </Alert>
      ) : statusError ? (
        <Alert tone="critical" title="Your security keys could not be checked">
          {errText(statusError)}{" "}
          <button type="button" onClick={() => void load()} className="font-semibold text-accent-fg underline-offset-4 hover:underline">Try again</button>
        </Alert>
      ) : !status ? (
        <div role="status" aria-label="Checking your security keys" className="space-y-2">
          <Skeleton className="h-4 w-2/3" /><Skeleton className="h-9 w-48" />
        </div>
      ) : !status.available ? (
        <Alert tone="warning">Security-key confirmation is available to Zoiko platform staff accounts only.</Alert>
      ) : status.credentials.length === 0 ? (
        <form className="space-y-3" noValidate onSubmit={(e) => { e.preventDefault(); void register(false); }}>
          <p className="type-caption text-fg-secondary">
            You have not registered a security key yet. Your first key needs the one-time enrolment code your platform
            operator gives you in person or by a channel other than this app; ask them for one if you have none. It works
            once, for your account only, and only for a short time. Registering is recorded in the platform audit trail.
          </p>
          <Field label="Enrolment code" required error={codeMessage ?? undefined}
            hint={`${ENROLMENT_CODE_LENGTH} letters and digits, as your operator gave them. Spaces and hyphens don't matter.`}>
            <TextInput ref={codeInput} value={code} maxLength={ENROLMENT_CODE_MAX_INPUT} disabled={phase !== "idle"}
              onChange={(e) => { setCode(e.target.value); setCodeRefused(null); }} onBlur={() => setCodeTouched(true)}
              autoComplete="one-time-code" autoCapitalize="characters" autoCorrect="off" spellCheck={false}
              placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX" className="font-mono" />
          </Field>
          <Field label="Key name" optional hint="Helps you tell your keys apart later, for example “YubiKey 5C”.">
            <TextInput value={label} maxLength={KEY_NAME_MAX} onChange={(e) => setLabel(e.target.value)} disabled={phase !== "idle"} autoComplete="off" />
          </Field>
          <Button ref={registerButton} type="submit" variant="primary" icon={KeyRound} loading={phase === "registering"}
            disabled={phase !== "idle" || !enrolment_code}>
            {ENROLMENT_BUTTON[step ?? "idle"]}
          </Button>
          <p role="status" className="sr-only">{step ? ENROLMENT_BUTTON[step] : ""}</p>
        </form>
      ) : recovering ? (
        <div className="space-y-4">
          <LostKeyRecovery />
          <div className="space-y-3 border-t border-line pt-4">
            <div>
              <h4 className="type-secondary font-semibold text-fg">Register your replacement key</h4>
              <p className="mt-0.5 type-caption text-fg-secondary">
                Enter the one-time recovery code the Super Admin who approved your request gave you (or, in an emergency, your platform
                operator), then register a new security key with it. A code works once, for your account only, and only for a short time.
              </p>
            </div>
            <Field label="Recovery code" required hint={`${ENROLMENT_CODE_LENGTH} letters and digits, as they were given to you. Spaces and hyphens don't matter.`}>
              <TextInput value={code} maxLength={64} onChange={(e) => setCode(e.target.value)} disabled={phase !== "idle"}
                autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false} placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"
                className="font-mono" />
            </Field>
            <Field label="Key name" optional hint="Helps you tell your keys apart later, for example “YubiKey 5C”.">
              <TextInput value={label} maxLength={100} onChange={(e) => setLabel(e.target.value)} disabled={phase !== "idle"} autoComplete="off" />
            </Field>
            <Button variant="primary" icon={KeyRound} onClick={() => void register(true)} loading={phase === "registering"}
              disabled={phase !== "idle" || !enrolment_code}>
              {phase === "registering" ? "Waiting for your new security key…" : "Register replacement key"}
            </Button>
          </div>
          <button type="button" onClick={() => recover(false)} disabled={phase !== "idle"}
            className="type-caption font-semibold text-accent-fg underline-offset-4 hover:underline disabled:opacity-50">
            I have my key: confirm with it instead
          </button>
        </div>
      ) : (
        <div className="space-y-3">
          <p className="type-caption text-fg-secondary">
            {/* Keys by the names the person gave them, never by their IDs (T6; lib/webauthn.ts keyLabel). */}
            {status.credentials.length === 1
              ? <>Registered key: <b className="text-fg">{keyLabel(status.credentials[0].label)}</b>.</>
              : <><b className="text-fg">{keysToUse(status.credentials)}</b> can confirm it.</>}{" "}
            When you continue, your browser asks for the key; touch it or unlock it as it asks.
          </p>
          <Button ref={confirmButton} variant="primary" icon={KeyRound} onClick={() => void confirm()} loading={phase === "confirming"} disabled={phase !== "idle"}>
            {phase === "confirming" ? "Waiting for your security key…" : "Confirm with security key"}
          </Button>
          <p className="type-caption text-fg-secondary">
            <button type="button" onClick={() => recover(true)} disabled={phase !== "idle"}
              className="font-semibold text-accent-fg underline-offset-4 hover:underline disabled:opacity-50">Lost your key?</button>{" "}
            Ask another Super Admin to approve replacing it.
          </p>
        </div>
      )}
    </section>
  );
}
