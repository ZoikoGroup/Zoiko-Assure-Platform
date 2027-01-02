/* Security keys (SA5 BE-01, SA1 BE-07 slice; security review D2: a Super Admin confirms the sign-in and every platform
   write with one): what the browser and the API exchange. Pure functions only (no React,
   no requests, no browser globals when imported), so lib/webauthn.test.mjs can check them, and the backend contract they
   rely on (backend/app/step_up.py, app/security.py), in Node.

   The API (app/step_up.py) sends WebAuthn options as JSON, with binary fields as base64url text (py_webauthn
   options_to_json_dict); the browser's navigator.credentials API wants them as bytes. The credential the browser returns
   holds ArrayBuffers; the API wants them back as base64url text. */

/** base64url text (no padding) for `bytes`. */
export function bytesToB64url(bytes: ArrayBuffer | ArrayBufferView): string {
  const u8 = bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let bin = "";
  for (let i = 0; i < u8.length; i++) bin += String.fromCharCode(u8[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** The bytes base64url (or base64) `text` encodes, padding optional. */
export function b64urlToBytes(text: string): Uint8Array<ArrayBuffer> {
  const b64 = text.replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
  const out = new Uint8Array(new ArrayBuffer(bin.length));
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

/* --------------------------------------------------------------------------------------------- what the API sends */
type Descriptor = { id: string; type: string; transports?: string[] };
/** POST /auth/webauthn/registration/options → `public_key` (py_webauthn options_to_json_dict). */
export type CreationOptionsJSON = {
  rp: { id?: string; name: string }; user: { id: string; name: string; displayName: string }; challenge: string;
  pubKeyCredParams: { type: string; alg: number }[]; timeout?: number; excludeCredentials?: Descriptor[];
  authenticatorSelection?: Record<string, unknown>; attestation?: string; hints?: string[];
};
/** POST /auth/step-up/options → `public_key`. */
export type RequestOptionsJSON = {
  challenge: string; timeout?: number; rpId?: string; allowCredentials?: Descriptor[]; userVerification?: string;
};
/** Both option endpoints answer this: the challenge to answer once, before `expires_at`, from this session. */
export type Challenge<T> = { challenge_id: string; expires_at: string; public_key: T };

const descriptor = (d: Descriptor): PublicKeyCredentialDescriptor => ({
  id: b64urlToBytes(d.id), type: "public-key", ...(d.transports?.length ? { transports: d.transports as AuthenticatorTransport[] } : {}),
});

/** The options navigator.credentials.create() takes, from the API's JSON. */
export function creationOptions(o: CreationOptionsJSON): PublicKeyCredentialCreationOptions {
  return {
    rp: o.rp,
    user: { id: b64urlToBytes(o.user.id), name: o.user.name, displayName: o.user.displayName },
    challenge: b64urlToBytes(o.challenge),
    pubKeyCredParams: o.pubKeyCredParams.map((p) => ({ type: "public-key", alg: p.alg })),
    ...(o.timeout ? { timeout: o.timeout } : {}),
    excludeCredentials: (o.excludeCredentials ?? []).map(descriptor),
    ...(o.authenticatorSelection ? { authenticatorSelection: o.authenticatorSelection as AuthenticatorSelectionCriteria } : {}),
    attestation: (o.attestation ?? "none") as AttestationConveyancePreference,
  };
}

/** The options navigator.credentials.get() takes, from the API's JSON. */
export function requestOptions(o: RequestOptionsJSON): PublicKeyCredentialRequestOptions {
  return {
    challenge: b64urlToBytes(o.challenge),
    ...(o.timeout ? { timeout: o.timeout } : {}),
    ...(o.rpId ? { rpId: o.rpId } : {}),
    allowCredentials: (o.allowCredentials ?? []).map(descriptor),
    userVerification: (o.userVerification ?? "required") as UserVerificationRequirement,
  };
}

/* ------------------------------------------------------------------------------------------ what the API is sent */
/** The parts of a PublicKeyCredential these functions read (typed loosely, so tests can pass plain objects). */
type CredentialLike = {
  id: string; rawId: ArrayBuffer; type: string; authenticatorAttachment?: string | null;
  response: {
    clientDataJSON: ArrayBuffer; attestationObject?: ArrayBuffer; getTransports?: () => string[];
    authenticatorData?: ArrayBuffer; signature?: ArrayBuffer; userHandle?: ArrayBuffer | null;
  };
};

/** navigator.credentials.create()'s result as POST /auth/webauthn/registration takes it (`credential`). */
export function registrationJSON(c: CredentialLike) {
  if (!c.response.attestationObject) throw new TypeError("Not a registration response");
  const transports = typeof c.response.getTransports === "function" ? c.response.getTransports() : [];
  return {
    id: c.id, rawId: bytesToB64url(c.rawId), type: c.type,
    response: {
      clientDataJSON: bytesToB64url(c.response.clientDataJSON),
      attestationObject: bytesToB64url(c.response.attestationObject),
      ...(transports.length ? { transports } : {}),
    },
    ...(c.authenticatorAttachment ? { authenticatorAttachment: c.authenticatorAttachment } : {}),
  };
}

/** navigator.credentials.get()'s result as POST /auth/step-up takes it (`credential`). */
export function assertionJSON(c: CredentialLike) {
  const { authenticatorData, signature, userHandle } = c.response;
  if (!authenticatorData || !signature) throw new TypeError("Not an authentication response");
  return {
    id: c.id, rawId: bytesToB64url(c.rawId), type: c.type,
    response: {
      clientDataJSON: bytesToB64url(c.response.clientDataJSON),
      authenticatorData: bytesToB64url(authenticatorData),
      signature: bytesToB64url(signature),
      ...(userHandle && userHandle.byteLength ? { userHandle: bytesToB64url(userHandle) } : {}),
    },
    ...(c.authenticatorAttachment ? { authenticatorAttachment: c.authenticatorAttachment } : {}),
  };
}

/* ------------------------------------------------------------------------------------------------- refusals */
/** The answer app/security.py gives a platform write guarded with a step-up (403 {"error": "STEP_UP_REQUIRED", "action",
 *  "subject_id", "message"}) when the request carries no confirmation of that action on that target (security review
 *  D2). Only a principal who holds the permission ever gets it. */
export const STEP_UP_REQUIRED = "STEP_UP_REQUIRED";
export function isStepUpRequired(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 403 && !!detail && typeof detail === "object" && (detail as { error?: unknown }).error === STEP_UP_REQUIRED;
}

/* ------------------------------------------------------------------------------- confirming one platform write */
/** The request header that carries a confirmation (backend app/security.py STEP_UP_HEADER). */
export const STEP_UP_HEADER = "X-Step-Up";
/** What a STEP_UP_REQUIRED refusal asks to have confirmed: the action and its target (null when it has none, as for
 *  creating an organisation). POST /auth/step-up/action-options takes exactly this. */
export type ActionToConfirm = { action: string; subject_id: string | null };
/** The action and target a refusal asks to have confirmed; null for any other error. STEP_UP_FAILED (a confirmation
 *  was sent and refused: expired, used, for another action or target, or another session's) is not asked again. */
export function actionToConfirm(e: unknown): ActionToConfirm | null {
  if (!isStepUpRequired(e)) return null;
  const d = (e as { detail: { action?: unknown; subject_id?: unknown } }).detail;
  if (typeof d.action !== "string" || !d.action) return null;
  return { action: d.action, subject_id: typeof d.subject_id === "string" ? d.subject_id : null };
}
/** The X-Step-Up value for an answered PLATFORM_ACTION challenge: base64url of the JSON {challenge_id, credential}
 *  (backend app/step_up.py `_proof`). The server checks that the challenge is this session's, for this action, target
 *  and exact request body, unused and unexpired, and that an enrolled key signed it. */
export function stepUpProof(challenge_id: string, credential: unknown): string {
  return bytesToB64url(new TextEncoder().encode(JSON.stringify({ challenge_id, credential })));
}

/** What a PLATFORM_ACTION challenge confirms, as POST /auth/step-up/action-options states it (backend app/step_up.py
 *  action_options): the action in words, its target, the values in the request body, and the body's SHA-256 (hex),
 *  which the challenge ends with, so the key signs it. Shown to the person before their key is asked. */
export type ActionConfirmation = {
  action: string;
  label: string;
  target: { kind: string; id: string } | null;
  values: { label: string; value: string }[];
  body_sha256: string;
};
/** `o` as an ActionConfirmation, or null when it is not one (nothing is then confirmed). */
export function actionConfirmation(o: unknown): ActionConfirmation | null {
  if (!o || typeof o !== "object") return null;
  const { action, label, target, values, body_sha256 } = o as Record<string, unknown>;
  if (typeof action !== "string" || !action || typeof label !== "string" || !label) return null;
  if (typeof body_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(body_sha256) || !Array.isArray(values)) return null;
  const shown = values.map((v) => (v && typeof v === "object" && typeof (v as { label?: unknown }).label === "string"
    && typeof (v as { value?: unknown }).value === "string" ? { label: (v as { label: string }).label, value: (v as { value: string }).value } : null));
  if (shown.some((v) => v === null)) return null;
  let t: ActionConfirmation["target"] = null;
  if (target !== null && target !== undefined) {
    const { kind, id } = target as Record<string, unknown>;
    if (typeof kind !== "string" || typeof id !== "string") return null;
    t = { kind, id };
  }
  return { action, label, target: t, values: shown as ActionConfirmation["values"], body_sha256 };
}

/** How long the browser waits for a confirmation, in milliseconds from when the challenge's options arrived: the options'
 *  relative `timeout` (app/step_up.py: CHALLENGE_SECONDS * 1000), else two minutes, and never more than ten. Never
 *  `expires_at` against this browser's clock: that time is on the server's clock, so a browser clock a few minutes ahead
 *  would see a fresh challenge as expired, and one behind would wait for an answer the server already refuses. The server
 *  checks the expiry itself; this only stops the browser waiting past it (the dialog closes, the key prompt is withdrawn). */
export const CONFIRMATION_WINDOW_MS = 120_000;
export function confirmationWindowMs(o: { timeout?: unknown } | null | undefined): number {
  return statedWindowMs(o) ?? CONFIRMATION_WINDOW_MS;
}
/** The challenge's lifetime as the server stated it (its options' relative `timeout`, capped at ten minutes like the
 *  wait), or null when it stated none. Only this is ever put in words for the person (T6): the two-minute fallback above
 *  still stops the browser waiting, but no duration the server did not state is claimed. */
export function statedWindowMs(o: { timeout?: unknown } | null | undefined): number | null {
  const t = o?.timeout;
  return typeof t === "number" && Number.isFinite(t) && t > 0 ? Math.min(t, 600_000) : null;
}

/** SHA-256 (lower-case hex) of `text`'s UTF-8 bytes, as the server digests a request body (app/step_up.py
 *  body_digest), so the browser can check that the challenge is for the body it is about to send. */
export async function bodyDigestHex(text: string): Promise<string> {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
  return Array.from(d, (b) => b.toString(16).padStart(2, "0")).join("");
}

/* ---------------------------------------------------------------------------------------- sign-in confirmation */
/** A session's sign-in confirmation, as sign-in and GET /auth/session report it (`mfa`, backend app/auth.py
 *  mfa_state): `required`: the account signs in with a security key as well as its password (a platform Super Admin);
 *  `verified`: this session has been confirmed with one; `enrolled`: the account has a key to do it with (null when not
 *  required). Until a required confirmation is given, the server refuses the session everything but setting up and
 *  confirming a key (403 MFA_REQUIRED / MFA_ENROLMENT_REQUIRED).
 *  `paused`: present (true) only while the TEMPORARY local-development pause of the Super Admin's security keys is on
 *  (backend app/mfa_pause.py, ZA_DEV_PAUSE_SUPER_ADMIN_MFA=1 with ZA_ENVIRONMENT=development on localhost): `required`
 *  is then false, and the app says that the keys are paused. */
export type MfaState = { required: boolean; verified: boolean; enrolled: boolean | null; paused?: true };
/** `value` as an MfaState, or null when it is not one (an older server, or no session). */
export function mfaState(value: unknown): MfaState | null {
  if (!value || typeof value !== "object") return null;
  const { required, verified, enrolled, paused } = value as Record<string, unknown>;
  if (typeof required !== "boolean" || typeof verified !== "boolean") return null;
  return { required, verified, enrolled: typeof enrolled === "boolean" ? enrolled : null, ...(paused === true ? { paused } : {}) };
}
/** Whether the session must still be confirmed with a security key before anything else is shown. */
export const needsKeyConfirmation = (m: MfaState | null | undefined): boolean => !!m?.required && !m.verified;
/** Whether the server says the Super Admin's security keys are paused for local development (MfaState `paused`). */
export const mfaPaused = (m: MfaState | null | undefined): boolean => m?.paused === true;

/** GET /auth/step-up. `paused`: the local development pause is on (MfaState `paused`); every key ceremony is refused. */
export type StepUpStatus = {
  credentials: { id: string; label: string | null; created_at: string; last_used_at: string | null }[];
  step_up_at: string | null; fresh_until: string | null; fresh: boolean; max_age_seconds: number; available: boolean;
  paused?: boolean;
};
/** POST /auth/step-up: the session that replaces the one the request was sent with. */
export type StepUpResult = { token: string; expires_at: string; step_up_at: string; fresh_until: string; max_age_seconds: number };

/* ------------------------------------------------------------------------------------------ naming a key (T6) */
/** What a registered key is called where it has no name of its own. */
export const UNNAMED_KEY = "Registered security key";
/** What a registered security key is called where the person is shown it: the name they gave it when registering it
 *  (GET /auth/step-up `credentials[].label`), on one line, else UNNAMED_KEY. Never its credential ID or record ID, and
 *  never a guess at what kind of device it is. */
export function keyLabel(label: unknown): string {
  const t = typeof label === "string" ? label.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim() : "";
  return t || UNNAMED_KEY;
}
const either = (items: string[]) => (items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} or ${items[items.length - 1]}`);
/** Which key the browser is about to ask for, in words, from the account's registered keys (GET /auth/step-up
 *  `credentials`; null while not known or when they could not be read). Any of them answers: the server allows each
 *  (app/step_up.py allow_credentials). Only the names the person gave the keys are used. */
export function keysToUse(credentials: readonly { label?: unknown }[] | null | undefined): string {
  const n = credentials?.length ?? 0;
  if (!credentials || n === 0) return UNNAMED_KEY;
  if (n === 1) return keyLabel(credentials[0].label);
  const named = credentials.map((c) => keyLabel(c.label)).filter((l) => l !== UNNAMED_KEY);
  const unnamed = n - named.length;
  const list = [...named.map((l) => `“${l}”`), ...(unnamed ? [`${unnamed === 1 ? "one" : unnamed} without a name`] : [])];
  return named.length ? `Any of your ${n} registered security keys (${either(list)})` : `Any of your ${n} registered security keys`;
}

/* ------------------------------------------------------------------ when a confirmation does not happen (T6) */
/** The browser's key prompt ended without an answer while confirming a platform write: the person cancelled it, it timed
 *  out, no registered key answered it, or the key could not verify them. The browser does not say which (all are
 *  NotAllowedError), so neither does this. */
export const KEY_PROMPT_ENDED = "Your browser's security-key prompt closed without a confirmation: it was cancelled, it "
  + "timed out, or no registered key answered it. Nothing was changed. Have your security key ready, then submit the change "
  + "again.";
/** The key could not be used for a reason the browser did not name. */
export const KEY_NOT_USABLE = "Your security key could not be used, so nothing was changed. Submit the change again to "
  + "retry; if it keeps happening, reload the page first.";
/** What went wrong in the browser's key prompt while confirming a platform write, in words. Never the exception's own
 *  text. The prompt withdrawn because the challenge ran out is said by the caller, which knows its expiry. */
export function actionKeyProblem(e: unknown): string {
  const name = e && typeof e === "object" ? (e as { name?: unknown }).name : undefined;
  if (name === "NotAllowedError" || name === "AbortError" || name === "TimeoutError") return KEY_PROMPT_ENDED;
  return browserKeyProblem(e) ?? KEY_NOT_USABLE;
}

/** The server refused the confirmation that was sent with a platform write (403 STEP_UP_FAILED, app/step_up.py
 *  _action_refused): expired or already used by then, or not accepted. It rolls the write back, so nothing changed. */
export const STEP_UP_FAILED = "STEP_UP_FAILED";
export function isStepUpFailed(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 403 && !!detail && typeof detail === "object" && (detail as { error?: unknown }).error === STEP_UP_FAILED;
}
export const KEY_NOT_ACCEPTED = "The server did not accept your security key's confirmation (it may have expired or "
  + "already been used), so nothing was changed. Check the values, then submit the change again and confirm it with your key.";

/* ------------------------------------------------------------------------------------------- enrolment codes */
/** A first security key needs the single-use enrolment code a platform operator issued for the account (BE-01 F1,
 *  backend app/enrolment.py): 32 characters of RFC 4648 base32, shown in groups of four. */
export const ENROLMENT_CODE_LENGTH = 32;
/** The code as the server checks it (app/enrolment.py `canonical`): spaces and hyphens dropped, upper case. null until
 *  it is a whole code, so the form can wait for one; whether it is valid for this account only the server can say. */
export function enrolmentCode(text: string): string | null {
  if (text.length > 64) return null;
  const t = text.replace(/[\s-]/g, "").toUpperCase();
  return new RegExp(`^[A-Z2-7]{${ENROLMENT_CODE_LENGTH}}$`).test(t) ? t : null;
}

/** What went wrong in the browser's own security-key prompt (a DOMException from navigator.credentials), in words; null
 *  for anything else, which the caller reports as an API error. `registering`: during navigator.credentials.create(). */
export function browserKeyProblem(e: unknown, registering = false): string | null {
  const name = e && typeof e === "object" ? (e as { name?: unknown }).name : undefined;
  switch (name) {
    case "NotAllowedError":
    case "AbortError":
    case "TimeoutError":  // the prompt withdrawn when the challenge ran out (lib/api.ts confirmAction)
      return registering
        ? "The security key prompt was closed or timed out before your key was registered. Nothing was registered; have your key ready, then try again."
        : "The security key prompt was closed or timed out before a registered key answered. Nothing was changed; have your key ready, then try again.";
    case "InvalidStateError":
      return registering
        ? "This security key is already registered to your account. Use it to confirm instead, or register a different key."
        : "The security key could not be used. Try again, or use another registered key.";
    case "SecurityError":
      return "This browser address cannot use security keys for Zoiko Assure. Open the app at its configured address (for local development: http://localhost:5173, not 127.0.0.1), then try again.";
    case "NotSupportedError":
      return "This browser or security key does not support what Zoiko Assure requires (a key that verifies you, with ES256, EdDSA or RS256).";
    default:
      return null;
  }
}

/** Whether this browser offers security keys at all (WebAuthn). `scope`: where to look (the window, in the browser). */
export function webauthnAvailable(scope: { PublicKeyCredential?: unknown; navigator?: { credentials?: unknown } } | undefined): boolean {
  return !!scope && typeof scope.PublicKeyCredential === "function" && !!scope.navigator?.credentials;
}
