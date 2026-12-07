/* Security-key step-up (SA5 BE-01, SA1 BE-07 slice): what the browser and the API exchange. Pure functions only (no React,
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
/** The answer app/security.py gives an action guarded with a step-up (403 {"error": "STEP_UP_REQUIRED"}) when the
 *  session has none within the last few minutes. Only a principal who holds the permission ever gets it. */
export const STEP_UP_REQUIRED = "STEP_UP_REQUIRED";
export function isStepUpRequired(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 403 && !!detail && typeof detail === "object" && (detail as { error?: unknown }).error === STEP_UP_REQUIRED;
}

/** GET /auth/step-up. */
export type StepUpStatus = {
  credentials: { id: string; label: string | null; created_at: string; last_used_at: string | null }[];
  step_up_at: string | null; fresh_until: string | null; fresh: boolean; max_age_seconds: number; available: boolean;
};
/** POST /auth/step-up: the session that replaces the one the request was sent with. */
export type StepUpResult = { token: string; expires_at: string; step_up_at: string; fresh_until: string; max_age_seconds: number };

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
      return "The security key prompt was closed or timed out before a key answered. Nothing was changed; try again when your key is ready.";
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
