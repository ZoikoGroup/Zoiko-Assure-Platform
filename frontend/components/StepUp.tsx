"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import { api, errText, replaceSession } from "@/lib/api";
import { useAuth } from "@/lib/actor";
import {
  ENROLMENT_CODE_LENGTH, assertionJSON, browserKeyProblem, creationOptions, enrolmentCode, registrationJSON, requestOptions,
  webauthnAvailable, type Challenge, type CreationOptionsJSON, type RequestOptionsJSON, type StepUpResult, type StepUpStatus,
} from "@/lib/webauthn";
import { Alert, Button, Field, Skeleton, TextInput } from "@/components/ds";

/* Security-key confirmation (step-up) for a privileged platform action: SA5 BE-01 (removing an Organisation Admin) is the
   first action that needs one (backend app/step_up.py; SA1 BE-07 slice; ZA-IAM-001 IAM-REQ-006). Shown inside the
   action's own dialog when the server answers 403 STEP_UP_REQUIRED, so the person never leaves what they were doing.

   - With no key registered, it offers to register one. The signed-in session alone is not enough (BE-01 F1): the first
     key also needs the single-use enrolment code a platform operator issued for this account and gave the person by
     another channel (backend app/enrolment.py). A further key needs a confirmation with a key already registered, and a
     lost key is replaced through recovery approved by another Super Admin; neither is offered here (the server enforces
     all of it).
   - Confirming replaces this session with a new one (new token, same expiry), which the app takes over at once
     (lib/actor.tsx adoptSession), and the confirmation lasts a few minutes for this session only.
   - There is no other way to confirm: nothing weaker stands in for a security key (ZA-IAM-001 §20). */

type Phase = "idle" | "registering" | "confirming";

/** The prompt itself. `action`: what is being confirmed, in words ("remove Dana Lee's Organisation Admin role").
 *  `onConfirmed`: called once the session has been replaced by a stepped-up one; the caller then retries its action.
 *  `onBusy`: whether a key prompt or request is under way, so the dialog around it can refuse to close meanwhile. */
export function StepUpPanel({ action, onConfirmed, onBusy }: { action: string; onConfirmed: () => void; onBusy?: (busy: boolean) => void }) {
  const { adoptSession } = useAuth();
  const [status, setStatus] = useState<StepUpStatus | null>(null);
  const [statusError, setStatusError] = useState<unknown>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [problem, setProblem] = useState<string | null>(null);
  const [registered, setRegistered] = useState(false);
  const [label, setLabel] = useState("");
  const [code, setCode] = useState("");
  const enrolment_code = enrolmentCode(code);
  // One prompt at a time: a second click before the browser's prompt has answered is ignored (a ref: state lags a render).
  const running = useRef(false);
  const [supported, setSupported] = useState(true);
  const titleId = useId();
  useEffect(() => { setSupported(webauthnAvailable(typeof window === "undefined" ? undefined : window)); }, []);

  const load = useCallback(async () => {
    setStatusError(null);
    try {
      setStatus(await api<StepUpStatus>("/auth/step-up", { fresh: true }));
    } catch (e) {
      setStatusError(e);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => { onBusy?.(phase !== "idle"); }, [phase, onBusy]);

  const run = async (next: Phase, work: () => Promise<void>) => {
    if (running.current) return;
    running.current = true;
    setPhase(next);
    setProblem(null);
    try {
      await work();
    } catch (e) {
      setProblem(browserKeyProblem(e, next === "registering") ?? errText(e));
    } finally {
      running.current = false;
      setPhase("idle");
    }
  };

  const register = () => run("registering", async () => {
    if (!enrolment_code) return;  // the button waits for a whole code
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
    setRegistered(true);
    setLabel("");
    setCode("");
    await load();
  });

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

  const minutes = status ? Math.max(1, Math.round(status.max_age_seconds / 60)) : 5;
  return (
    <section aria-labelledby={titleId} className="space-y-4 rounded-card border border-line bg-surface-raised/60 p-4">
      <div className="flex items-start gap-3">
        <ShieldCheck size={20} aria-hidden className="mt-0.5 shrink-0 text-accent-fg" />
        <div className="min-w-0">
          <h3 id={titleId} className="type-secondary font-semibold text-fg">Confirm it&apos;s you with a security key</h3>
          <p className="mt-0.5 type-caption text-fg-secondary">
            To {action}, the server needs a fresh confirmation from your security key (a hardware key or a passkey on this
            device). It lasts {minutes} minute{minutes === 1 ? "" : "s"}, for this session only.
          </p>
        </div>
      </div>

      {problem && <Alert tone="critical" live="assertive">{problem}</Alert>}
      {registered && !problem && <Alert tone="verified" live="polite">Security key registered. Now use it to confirm.</Alert>}

      {!supported ? (
        <Alert tone="critical" title="This browser cannot use security keys">
          Open Zoiko Assure in a current version of Chrome, Edge, Firefox or Safari to confirm this action.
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
        <div className="space-y-3">
          <p className="type-caption text-fg-secondary">
            You have not registered a security key yet. Your first key needs the one-time enrolment code your platform
            operator gives you in person or by a channel other than this app; ask them for one if you have none. It works
            once, for your account only, and only for a short time. Registering is recorded in the platform audit trail.
          </p>
          <Field label="Enrolment code" required hint={`${ENROLMENT_CODE_LENGTH} letters and digits, as your operator gave them. Spaces and hyphens don't matter.`}>
            <TextInput value={code} maxLength={64} onChange={(e) => setCode(e.target.value)} disabled={phase !== "idle"}
              autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false} placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"
              className="font-mono" />
          </Field>
          <Field label="Key name" optional hint="Helps you tell your keys apart later, for example “YubiKey 5C”.">
            <TextInput value={label} maxLength={100} onChange={(e) => setLabel(e.target.value)} disabled={phase !== "idle"} autoComplete="off" />
          </Field>
          <Button variant="primary" icon={KeyRound} onClick={() => void register()} loading={phase === "registering"}
            disabled={phase !== "idle" || !enrolment_code}>
            {phase === "registering" ? "Waiting for your security key…" : "Register a security key"}
          </Button>
        </div>
      ) : (
        <div className="space-y-3">
          <p className="type-caption text-fg-secondary">
            {status.credentials.length === 1
              ? <>Registered key: <b className="text-fg">{status.credentials[0].label ?? "Unnamed key"}</b>.</>
              : <>{status.credentials.length} keys registered: use any of them.</>}{" "}
            When you continue, your browser asks for the key; touch it or unlock it as it asks.
          </p>
          <Button variant="primary" icon={KeyRound} onClick={() => void confirm()} loading={phase === "confirming"} disabled={phase !== "idle"}>
            {phase === "confirming" ? "Waiting for your security key…" : "Confirm with security key"}
          </Button>
        </div>
      )}
    </section>
  );
}
