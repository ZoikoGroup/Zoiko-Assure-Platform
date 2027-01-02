/* A platform Super Admin's first security key (the "One more step" screen: components/Shell.tsx SignInKeyConfirmation,
   components/StepUp.tsx; security review D2, BE-01 F1): what the enrolment form accepts, the exchange with the API and
   the browser in its order, and what each failure means for the form. Pure: no React and no browser globals when
   imported. The requests and the browser's key prompt are passed in, so lib/keyEnrolment.test.mjs can drive the whole
   exchange in Node.

   The exchange (backend app/step_up.py, app/enrolment.py):
     1. POST /auth/webauthn/registration/options {enrolment_code}: the server checks the code (this account's, unexpired,
        unused) without using it up, and answers a registration challenge for this session.
     2. navigator.credentials.create(): the browser asks for the key, and the person touches or unlocks it.
     3. POST /auth/webauthn/registration {challenge_id, credential, label, enrolment_code}: the server verifies the key's
        answer, enrols the key and uses the code up, in one audited step (auth.mfa_enrolled).
   Nothing here stands in for a step. The credential comes only from the browser's prompt, and only the server's answer
   to step 3 means the key is registered. The sign-in is then confirmed with the new key (the panel's next state). */

import { ApiError, errText, temporaryFailure } from "./errors";
import {
  ENROLMENT_CODE_LENGTH, browserKeyProblem, creationOptions, enrolmentCode, registrationJSON, type Challenge, type CreationOptionsJSON,
} from "./webauthn";

/* -------------------------------------------------------------------------------------------------- the form */
/** The most characters the code field takes: the server's limit on the text as typed (app/step_up.py, max_length=64). */
export const ENROLMENT_CODE_MAX_INPUT = 64;
/** The most characters a key name takes (app/step_up.py RegistrationIn.label, max_length=100). */
export const KEY_NAME_MAX = 100;

/** What is wrong with the enrolment code as typed, in words, or null when it is a whole code. Spaces and hyphens are
 *  ignored, as the server ignores them (app/enrolment.py canonical). Only the form of the code is checked here; whether
 *  it is valid for this account only the server can say. The code itself is never repeated in the message. */
export function enrolmentCodeProblem(text: string): string | null {
  if (enrolmentCode(text)) return null;
  if (text.length > ENROLMENT_CODE_MAX_INPUT) {
    return `That is longer than an enrolment code. Enter only the ${ENROLMENT_CODE_LENGTH} letters and digits your operator gave you.`;
  }
  const t = text.replace(/[\s-]/g, "");
  if (!t) return "Enter the enrolment code your platform operator gave you.";
  if (/[^A-Za-z2-7]/.test(t)) {
    return "An enrolment code has only the letters A to Z and the digits 2 to 7, never 0, 1, 8 or 9. Check what you typed.";
  }
  return `An enrolment code has ${ENROLMENT_CODE_LENGTH} letters and digits; this has ${t.length}.`;
}

/* ------------------------------------------------------------------------------------------------- the exchange */
/** Where the exchange is: checking the code (1), waiting for the key in the browser's prompt (2), registering it (3). */
export type EnrolmentStep = "checking" | "waiting" | "saving";

/** The Register button's text: what it does, then what is under way. */
export const ENROLMENT_BUTTON: Record<"idle" | EnrolmentStep, string> = {
  idle: "Register a security key",
  checking: "Checking your enrolment code…",
  waiting: "Waiting for your security key…",
  saving: "Registering your security key…",
};

/** POST /auth/webauthn/registration's answer (201): the key now enrolled. */
export type RegisteredKey = { id: string; label: string | null; created_at: string };

export type EnrolmentDeps = {
  /** A POST of `json` to the API path, answering its parsed result (lib/api.ts `api`). */
  post: <T>(path: string, json: unknown) => Promise<T>;
  /** The browser's key prompt: navigator.credentials.create. */
  create: (options: CredentialCreationOptions) => Promise<Credential | null>;
  /** Told as each step begins. */
  onStep?: (step: EnrolmentStep) => void;
};

/** Registers the first security key with `code` (as typed) and the optional key name `label`. Throws, before any
 *  request, a TypeError when `code` is not a whole code; otherwise what failed, the API's ApiError or the browser's
 *  DOMException, for enrolmentFailure to put in words. */
export async function registerFirstKey({ code, label }: { code: string; label: string }, { post, create, onStep }: EnrolmentDeps): Promise<RegisteredKey> {
  const enrolment_code = enrolmentCode(code);
  if (!enrolment_code) throw new TypeError("Not a whole enrolment code");
  onStep?.("checking");
  const o = await post<Challenge<CreationOptionsJSON>>("/auth/webauthn/registration/options", { enrolment_code });
  onStep?.("waiting");
  const created = await create({ publicKey: creationOptions(o.public_key) });
  if (!created) throw new DOMException("No credential", "NotAllowedError");
  const credential = registrationJSON(created as unknown as Parameters<typeof registrationJSON>[0]);
  onStep?.("saving");
  return post<RegisteredKey>("/auth/webauthn/registration", {
    challenge_id: o.challenge_id, credential,
    label: label.trim() || null, enrolment_code,
  });
}

/* --------------------------------------------------------------------------------------------------- failures */
/** A failed enrolment as the form shows it. `field`: the message is about the enrolment code (shown with that field,
 *  which takes focus). `recheck`: the registration was sent, so it may have succeeded whatever the error says; the
 *  registered keys must be read again, and the message is shown only if that finds none. */
export type EnrolmentFailure = { message: string; field: boolean; recheck: boolean };

/** Shown instead when a failed registration was followed by a failed reading of the keys: its outcome is not known. */
export const ENROLMENT_OUTCOME_UNKNOWN = "It isn't known whether your security key was registered, because your keys could not be read again. "
  + "Check them again before you register a key.";

const errorCode = (e: unknown) => (e instanceof ApiError ? (e.detail as { error?: unknown } | null)?.error : undefined);
/** The codes app/step_up.py answers for an enrolment code it does not accept. */
const CODE_REFUSALS = new Set(["ENROLMENT_CODE_INVALID", "ENROLMENT_CODE_REQUIRED"]);

/** What `e`, thrown at `step` of registerFirstKey (null: before it began), means for the person, in words that never
 *  include the code, the challenge, the credential or a browser's technical message.
 *
 *  Before the registration is sent (steps 1 and 2) nothing can have been registered, and the code is used only by a
 *  registration that succeeds. Once it is sent (step 3) the error alone never decides: the answer can be lost after the
 *  server registered the key, and a browser may then send the request again by itself (Chrome does, when a reused
 *  connection closes without an answer), which the server refuses because its challenge was used (ENROLMENT_FAILED).
 *  So every failure at step 3 has `recheck`, and its message is the one for when the keys, read again, hold none: then
 *  nothing was registered and the code was not used (app/step_up.py marks it used with the key, in one transaction). */
export function enrolmentFailure(e: unknown, step: EnrolmentStep | null): EnrolmentFailure {
  const recheck = step === "saving";
  const form = (message: string): EnrolmentFailure => ({ message, field: false, recheck });
  // The browser's prompt: closed, timed out, a key already registered, a wrong address, an unsupported key.
  const browser = browserKeyProblem(e, true);
  if (browser) return form(browser);
  if (e instanceof ApiError) {
    const code = errorCode(e);
    if (typeof code === "string" && CODE_REFUSALS.has(code)) {
      return { message: `${errText(e)} Check the code, or ask your platform operator for a new one.`, field: true, recheck };
    }
    if (temporaryFailure(e)) {
      // No usable answer, worded as for a request that changed nothing (which is so, or the keys read again say otherwise).
      const read = new ApiError(e.status, e.detail, e.reference, "GET", e.noAnswer);
      return form(`Nothing was registered, and your enrolment code was not used. ${errText(read)}`);
    }
    if (code === "ENROLMENT_FAILED") {
      // The key's answer was not accepted, or its challenge had expired or been used.
      return form(`${errText(e)} Nothing was registered, and your enrolment code was not used, so you can try again.`);
    }
    if (code === "CREDENTIAL_ALREADY_REGISTERED") return form(`${errText(e)} Use a different security key.`);
    return form(errText(e));
  }
  // Anything else is a fault in the browser or the page. Its own message can be technical (or carry what it was given),
  // so it is never shown: the browser's prompt is named at most, and anything else is described in general words.
  if (step === "waiting") {
    const name = (e as { name?: unknown } | null)?.name;
    const shown = typeof name === "string" && /^[A-Za-z]{1,40}$/.test(name) ? ` (${name})` : "";
    return form(`Your browser could not use the security key${shown}. Nothing was registered; try again, or use another key.`);
  }
  return form("Something went wrong on this page. Try again; if it keeps happening, reload the page.");
}
