/* Managing a Zoiko platform staff account's own security keys (T9; backend app/step_up.py: adding a further key, D2,
   and key revocation, D4, migration 0017). Pure functions only (no React, no requests, no browser globals), so
   lib/securityKeys.test.mjs can run them in Node and check them against the backend source.

   The contract, as the server implements it:
   - GET /auth/step-up lists the signed-in account's own keys that still work: {id, label, created_at, last_used_at}.
     A revoked key is never listed, and a key has no status field. No route lists anyone else's keys, so none is shown.
   - Adding a key: POST /auth/webauthn/registration/options without an enrolment code. Because the account already has
     keys, the answer also carries `authorisation`: options for navigator.credentials.get() with the keys already
     registered (an ADD_KEY challenge of this session). The new key is created with the answer's own options, then
     POST /auth/webauthn/registration {challenge_id, credential, label, authorisation: {challenge_id, credential}} answers
     201 {id, label, created_at}. A step-up, however fresh, does not add a key: only this confirmation does.
   - Revoking a key: POST /auth/webauthn/credentials/{id}/revocation/options gives options for navigator.credentials.get()
     with the account's other keys only (a REVOKE_KEY challenge naming that key), then POST .../{id}/revoke
     {challenge_id, credential, reason} answers {id, revoked_at, sessions_ended}. The key being revoked cannot confirm its
     own revocation, the last key cannot be revoked (409 LAST_KEY, at both steps), and every other session of the account
     ends (the one in use stays).
   - Each challenge is used once, belongs to this session and expires after its options' `timeout`. Revoking needs a
     session already confirmed with a key (it is not one of app/security.py MFA_SETUP_ROUTES); adding works in either. */
import { REASON_MAX, REASON_MIN } from "./keyRecovery";
import { browserKeyProblem, type Challenge, type CreationOptionsJSON, type RequestOptionsJSON } from "./webauthn";

/* ------------------------------------------------------------------------------------------------------ the API */
/** The account's own keys (and its step-up status, which these screens do not use). */
export const KEYS = "/auth/step-up";
export const REGISTRATION_OPTIONS = "/auth/webauthn/registration/options";
export const REGISTRATION = "/auth/webauthn/registration";
/** The route that revokes one key, with its record ID as one path segment (never shown). */
export function revocationPath(keyId: string, step: "revocation/options" | "revoke"): string {
  return `/auth/webauthn/credentials/${encodeURIComponent(keyId)}/${step}`;
}

/** One of the account's keys, as GET /auth/step-up lists it. `id` is the key's record ID: it names the key in the
 *  revocation routes and is never shown (lib/webauthn.ts keyLabel names a key). */
export type SecurityKey = { id: string; label: string | null; created_at: string | null; last_used_at: string | null };
/** GET /auth/step-up as these screens read it: the keys, and whether the account uses security keys at all (`available`:
 *  a HUMAN platform account). */
export type KeyList = { keys: SecurityKey[]; available: boolean };

const instant = (v: unknown): string | null => (typeof v === "string" && v ? v : null);

/** `v` as a KeyList, or null when it is not one (the caller then says the answer could not be read, and shows no list).
 *  A listed entry without a record ID cannot be acted on and names nothing, so it is left out; each key appears once. */
export function keyList(v: unknown): KeyList | null {
  if (!v || typeof v !== "object") return null;
  const { credentials, available } = v as Record<string, unknown>;
  if (!Array.isArray(credentials) || typeof available !== "boolean") return null;
  const seen = new Set<string>();
  const keys: SecurityKey[] = [];
  for (const c of credentials) {
    if (!c || typeof c !== "object") continue;
    const o = c as Record<string, unknown>;
    if (typeof o.id !== "string" || !o.id || seen.has(o.id)) continue;
    seen.add(o.id);
    keys.push({ id: o.id, label: typeof o.label === "string" ? o.label : null, created_at: instant(o.created_at), last_used_at: instant(o.last_used_at) });
  }
  return { keys, available };
}

/** Whether a key was registered without a name (lib/webauthn.ts keyLabel then calls it UNNAMED_KEY), so the page can say
 *  so rather than pass that phrase off as a name the person gave it. */
export const isUnnamed = (label: string | null): boolean => !label || !label.replace(/[\u0000-\u001f\u007f\s]+/g, "");

/* ------------------------------------------------------------------------------------------- the last key */
/** Whether a key may be offered for revocation: only while the account has another key to confirm it with. The server
 *  refuses to revoke the last one (409 LAST_KEY), and the key being revoked cannot confirm its own revocation. */
export const canRevoke = (keys: readonly SecurityKey[]): boolean => keys.length >= 2;
/** The keys that can confirm revoking `keyId`: every other key (exactly the ones the server's REVOKE_KEY options allow). */
export const otherKeys = (keys: readonly SecurityKey[], keyId: string): SecurityKey[] => keys.filter((k) => k.id !== keyId);

/* ---------------------------------------------------------------------------------------------- the answers */
const isChallenge = (v: unknown): boolean => {
  if (!v || typeof v !== "object") return false;
  const { challenge_id, public_key } = v as Record<string, unknown>;
  return typeof challenge_id === "string" && !!challenge_id && !!public_key && typeof public_key === "object"
    && typeof (public_key as { challenge?: unknown }).challenge === "string";
};
/** An option endpoint's answer as a challenge for navigator.credentials.get(), or null when it is not one (the browser
 *  is then never asked, and nothing is sent). */
export function keyChallenge(v: unknown): Challenge<RequestOptionsJSON> | null {
  return isChallenge(v) ? (v as Challenge<RequestOptionsJSON>) : null;
}
/** What adding a key needs from POST /auth/webauthn/registration/options: the new key's options (`register`) and the
 *  confirmation by a key already registered (`confirm`, the answer's `authorisation`). */
export type AddKeyOptions = { register: Challenge<CreationOptionsJSON>; confirm: Challenge<RequestOptionsJSON> };
/** That answer, or null when it is not one. Without `authorisation` the server would refuse the registration (403
 *  KEY_AUTHORISATION_REQUIRED), so neither key is asked for. */
export function addKeyOptions(v: unknown): AddKeyOptions | null {
  if (!isChallenge(v)) return null;
  const confirm = (v as { authorisation?: unknown }).authorisation;
  if (!isChallenge(confirm)) return null;
  const register = v as Challenge<CreationOptionsJSON>;
  const pk = register.public_key as unknown as Record<string, unknown>;
  if (!pk.rp || typeof pk.rp !== "object" || !pk.user || typeof pk.user !== "object" || !Array.isArray(pk.pubKeyCredParams)) return null;
  return { register, confirm: confirm as Challenge<RequestOptionsJSON> };
}

/** The server's limit for a key's name (RegistrationIn.label: whitespace stripped, at most 100 characters). */
export const LABEL_MAX = 100;
/** POST /auth/webauthn/registration's body for a further key: the new key (`credential`, from the `register` options)
 *  and the confirmation by a key already registered (`assertion`, from the `confirm` options). No enrolment code. */
export function addKeyBody(o: AddKeyOptions, credential: unknown, assertion: unknown, label: string) {
  return {
    challenge_id: o.register.challenge_id, credential, label: label.trim() || null,
    authorisation: { challenge_id: o.confirm.challenge_id, credential: assertion },
  };
}
/** The registered key as POST /auth/webauthn/registration answers it (201 {id, label, created_at}), or null when the
 *  answer is not that. The 201 alone says the key is registered; this only supplies its name. */
export function registeredKey(v: unknown): { id: string; label: string | null } | null {
  if (!v || typeof v !== "object") return null;
  const { id, label } = v as Record<string, unknown>;
  return typeof id === "string" && id ? { id, label: typeof label === "string" && label.trim() ? label : null } : null;
}
/** How many other sessions POST .../{id}/revoke ended, from its answer for key `keyId` ({id, revoked_at,
 *  sessions_ended}); null when the answer does not say (the success itself is the server's 200). */
export function sessionsEnded(v: unknown, keyId: string): number | null {
  if (!v || typeof v !== "object") return null;
  const { id, sessions_ended } = v as Record<string, unknown>;
  return id === keyId && typeof sessions_ended === "number" && Number.isInteger(sessions_ended) && sessions_ended >= 0 ? sessions_ended : null;
}

/* ---------------------------------------------------------------------------------------------- reasons */
/** The revocation's reason as the server will take it (ReasonedAssertionIn: stripped, then 3 to 500 characters), or null
 *  while it is not acceptable (the form waits for one). */
export function revocationReason(input: string): string | null {
  const t = input.trim();
  return t.length >= REASON_MIN && t.length <= REASON_MAX ? t : null;
}
export { REASON_MAX };

/* ------------------------------------------------------------------------------------------------- wording */
/** The words for each refusal the key-management routes give, by its code. None repeats the server's own text. */
export const KEY_ERRORS: Record<string, string> = {
  LAST_KEY: "This is your only security key, so it can't be revoked: you would have no key left to confirm your sign-in. "
    + "Register another key first. If this one is lost, ask another Super Admin for recovery from the sign-in screen (“Lost your key?”).",
  KEY_NOT_FOUND: "This security key is no longer on your account (it may have been revoked from another session), so nothing was "
    + "changed. Your keys have been read again.",
  KEY_REVOCATION_FAILED: "Your other security key's confirmation was not accepted (it may have expired or already been used), so "
    + "nothing was revoked. Try again, and confirm with one of your other keys.",
  ENROLMENT_FAILED: "The server could not verify your security keys' responses (the confirmation may have expired or already been "
    + "used), so no key was registered. Try again.",
  KEY_AUTHORISATION_REQUIRED: "Adding a key needs a confirmation with a key you already have, and the server did not receive one, so "
    + "no key was registered. Try again.",
  ENROLMENT_CODE_REQUIRED: "Your account has no security key yet, so one can't be added here: your first key is registered when you "
    + "sign in, with the one-time enrolment code your platform operator gives you.",
  CREDENTIAL_ALREADY_REGISTERED: "That security key is already registered, so it was not added again. Use a key that isn't registered yet.",
  MFA_REQUIRED: "Your sign-in has not been confirmed with your security key, so nothing was changed. Sign in again, confirm it with "
    + "your key, then try again.",
  SESSION_REQUIRED: "Security keys can be managed only from a signed-in session, so nothing was changed. Sign in again, then try again.",
};

const errorCode = (e: unknown): string | null => {
  const d = e && typeof e === "object" ? (e as { detail?: unknown }).detail : null;
  const code = d && typeof d === "object" ? (d as { error?: unknown }).error : null;
  return typeof code === "string" ? code : null;
};
/** The words for a key-management refusal, or null for anything else (the caller then uses lib/errors.ts errText). */
export function keyErrorText(e: unknown): string | null {
  const code = errorCode(e);
  return code ? KEY_ERRORS[code] ?? null : null;
}
/** Whether a refusal means the list of keys has changed since it was read (the key is gone, or it is now the only one),
 *  so it is read again. */
export function keyListChanged(e: unknown): boolean {
  const code = errorCode(e);
  return code === "KEY_NOT_FOUND" || code === "LAST_KEY";
}

/** Said when the server did not answer the first call, so neither key was asked for. */
export const ADD_NOT_STARTED = "The server didn't answer, so adding a key didn't start and nothing was registered. Try again.";
export const REVOKE_NOT_STARTED = "The server didn't answer, so revoking didn't start and nothing was changed. Try again.";
/** Said when the first call's answer cannot be used (it is not a challenge, or adding brings no `authorisation`). */
export const OPTIONS_UNUSABLE = "The server's answer could not be used to ask for your security key, so nothing was changed. Try "
  + "again; if it keeps happening, reload the page.";
/** Said when the registration's or revocation's own answer did not arrive (no answer, a timeout or a server fault after
 *  the keys answered): it may have been done. The keys are read again, which shows whether it was. */
export const ADD_OUTCOME_UNKNOWN = "The server's answer didn't arrive, so it isn't known whether your new key was registered. Your keys "
  + "have been read again: if the new key is listed, it is registered; if not, add it again.";
export const REVOKE_OUTCOME_UNKNOWN = "The server's answer didn't arrive, so it isn't known whether the key was revoked. Your keys have "
  + "been read again: if it is no longer listed, it was revoked and your other sessions have ended.";
/** Said when the browser cannot use security keys at all. */
export const NO_SECURITY_KEYS = "This browser cannot use security keys, so keys can't be added or revoked here. Open Zoiko Assure in "
  + "a current version of Chrome, Edge, Firefox or Safari.";
/* The browser's key prompt ended without an answer. The browser does not say why (cancelled, timed out, or no accepted
   key answered: all NotAllowedError), so neither does this; it says which key was wanted. A prompt withdrawn because the
   challenge ran out is said by the caller, which knows its lifetime (lib/actionConfirmation.ts expiredText). Never the
   browser's own text. */
const promptEnded = (e: unknown): boolean => {
  const name = e && typeof e === "object" ? (e as { name?: unknown }).name : undefined;
  return name === "NotAllowedError" || name === "AbortError" || name === "TimeoutError";
};
const errorName = (e: unknown): unknown => (e && typeof e === "object" ? (e as { name?: unknown }).name : undefined);
export const ADD_CURRENT_PROMPT_ENDED = "The security key prompt was closed or timed out before a key you already have answered, so "
  + "nothing was registered. Have one of your registered keys ready, then try again.";
export const ADD_NEW_PROMPT_ENDED = "The security key prompt was closed or timed out before your new key was registered, so nothing "
  + "was registered. Have the new key ready, then try again.";
/** The new key's prompt refused a key already registered to the account (the options exclude every registered key). */
export const ADD_KEY_ALREADY_REGISTERED = "That security key is already registered to your account, so it can't be added again. Use a "
  + "key that isn't registered yet.";
/** The key prompt while revoking: the key being revoked is not among the keys it accepts, which a person may not know. */
export const REVOKE_PROMPT_ENDED = "The security key prompt was closed or timed out before one of your other keys answered, so nothing "
  + "was revoked. Confirm with one of your other keys: the key you are revoking can't confirm its own revocation.";
/** The key could not be used for a reason the browser did not name. */
export const KEY_UNUSABLE = "Your security key could not be used, so nothing was changed. Try again; if it keeps happening, reload the page.";
/** What went wrong in a key prompt while adding a key: `step` "current" asks a key already registered (get), "new"
 *  registers the new one (create). */
export function addPromptProblem(e: unknown, step: "current" | "new"): string {
  if (promptEnded(e)) return step === "current" ? ADD_CURRENT_PROMPT_ENDED : ADD_NEW_PROMPT_ENDED;
  if (step === "new" && errorName(e) === "InvalidStateError") return ADD_KEY_ALREADY_REGISTERED;
  return browserKeyProblem(e, step === "new") ?? KEY_UNUSABLE;
}
/** What went wrong in the key prompt while revoking a key. */
export function revokePromptProblem(e: unknown): string {
  return promptEnded(e) ? REVOKE_PROMPT_ENDED : browserKeyProblem(e) ?? KEY_UNUSABLE;
}

/** The notice once the server has registered the key (201): by the name it was registered with, if any. */
export function addedText(label: string | null): string {
  const name = label?.trim();
  return `${name ? `Security key “${name}” registered.` : "Security key registered."} It can now confirm your sign-in and your changes.`;
}
/** The notice once the server has revoked the key: `name` and `registered` as the page shows them, and how many other
 *  sessions the server ended (null: it did not say). */
export function revokedText(name: string, registered: string, ended: number | null): string {
  const sessions = ended === null ? " Your other sessions have ended."
    : ended === 0 ? " You had no other sessions open."
    : ended === 1 ? " Your other session has ended." : ` Your ${ended} other sessions have ended.`;
  return `Revoked “${name}” (registered ${registered}): it no longer confirms your sign-in or your changes.${sessions}`;
}
