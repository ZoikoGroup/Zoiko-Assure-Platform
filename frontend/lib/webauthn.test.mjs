// lib/webauthn.ts (security-key step-up, SA5 BE-01) against the backend it talks to. Node's built-in runner, which strips
// the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/webauthn.test.mjs
// The backend source is only read: the step-up routes (app/step_up.py), the step-up refusal (app/security.py) and the
// guarded platform writes (app/routers/platform.py) are compared with what the browser side assumes, so a change there
// fails here. Security review D2: every platform write is confirmed with a key for that one action (lib/api.ts), and a
// Super Admin's sign-in is confirmed with one before anything else is shown (components/Shell.tsx).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import {
  CONFIRMATION_WINDOW_MS, ENROLMENT_CODE_LENGTH, STEP_UP_HEADER, STEP_UP_REQUIRED, actionConfirmation, actionToConfirm, assertionJSON,
  b64urlToBytes, bodyDigestHex, browserKeyProblem, bytesToB64url, confirmationWindowMs, creationOptions, enrolmentCode, isStepUpRequired,
  mfaPaused, mfaState, needsKeyConfirmation, registrationJSON, requestOptions, stepUpProof, webauthnAvailable,
} from "./webauthn.ts";
import { askToConfirm, setActionConfirmer } from "./actionConfirmation.ts";
import { createHash } from "node:crypto";
import { ApiError, errText } from "./errors.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const STEP_UP = read("app/step_up.py");
const ENROLMENT = read("app/enrolment.py");
const SECURITY = read("app/security.py");
const PLATFORM = read("app/routers/platform.py");
const WEBAUTHN_TS = readFileSync(new URL("./webauthn.ts", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const COMPONENT = readFileSync(new URL("../components/StepUp.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const API_TS = readFileSync(new URL("./api.ts", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const SHELL = readFileSync(new URL("../components/Shell.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const AUTH = read("app/auth.py");
const CONFIRM_TSX = readFileSync(new URL("../components/ActionConfirmation.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const UI_TSX = readFileSync(new URL("../components/ui.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const FEEDBACK_TSX = readFileSync(new URL("../components/ds/Feedback.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");

/** The source of a top-level Python block starting at `marker` (as in platformAdmin.test.mjs). */
function block(src, marker) {
  const start = src.indexOf(marker);
  assert.ok(start >= 0, `${marker} not found in the backend source`);
  const lines = src.slice(start).split("\n");
  let i = 0;
  if (marker.startsWith("@")) while (i < lines.length && !/^(async )?def /.test(lines[i])) i++;
  for (let depth = 0; i < lines.length; i++) {
    for (const ch of lines[i]) depth += "([{".includes(ch) ? 1 : ")]}".includes(ch) ? -1 : 0;
    if (depth === 0) break;
  }
  i++;
  while (i < lines.length && !/^\S/.test(lines[i])) i++;
  return lines.slice(0, i).join("\n");
}
const bytes = (...b) => new Uint8Array(b);
const buf = (...b) => bytes(...b).buffer;
const keysOf = (src) => [...src.matchAll(/"(\w+)":/g)].map((m) => m[1]);
/** The keys of a TypeScript object type declared in lib/webauthn.ts as `export type Name = { ... };`. */
function tsKeys(name) {
  const m = WEBAUTHN_TS.match(new RegExp(`export type ${name} = \\{([\\s\\S]*?)\\};`));
  assert.ok(m, `type ${name} not found`);
  return [...m[1].replace(/\{[^{}]*\}\[\]/g, "X").matchAll(/(\w+)\??:/g)].map((k) => k[1]);
}

/* ---------------------------------------------------------------------------------------------------- base64url */
test("base64url: every byte value round-trips, with no padding and only URL-safe characters", () => {
  const all = new Uint8Array(256).map((_, i) => i);
  for (let n = 0; n <= 256; n += n < 8 ? 1 : 31) {
    const part = all.slice(0, n);
    const text = bytesToB64url(part);
    assert.match(text, /^[A-Za-z0-9_-]*$/, `length ${n}`);
    assert.deepEqual([...b64urlToBytes(text)], [...part], `length ${n}`);
  }
  assert.equal(bytesToB64url(bytes(0xfb, 0xff)), "-_8");
  assert.deepEqual([...b64urlToBytes("-_8")], [0xfb, 0xff]);
  assert.deepEqual([...b64urlToBytes("+/8=")], [0xfb, 0xff], "standard base64 with padding is read too");
  assert.equal(bytesToB64url(buf(1, 2, 3)), "AQID", "an ArrayBuffer");
  const view = new Uint8Array([9, 1, 2, 3, 9]).subarray(1, 4);
  assert.equal(bytesToB64url(view), "AQID", "a view: only its own bytes, not the whole buffer");
  assert.ok(b64urlToBytes("AQID").buffer instanceof ArrayBuffer);
});

/* --------------------------------------------------------------------------------------------- options to bytes */
test("registration options: binary fields become bytes, the rest is passed on", () => {
  const o = creationOptions({
    rp: { id: "localhost", name: "Zoiko Assure" }, user: { id: "AQID", name: "sa@example.com", displayName: "Super Admin" },
    challenge: "BAUG", pubKeyCredParams: [{ type: "public-key", alg: -7 }, { type: "public-key", alg: -8 }, { type: "public-key", alg: -257 }],
    timeout: 120000, excludeCredentials: [{ id: "BwgJ", type: "public-key", transports: ["usb"] }, { id: "CgsM", type: "public-key" }],
    authenticatorSelection: { residentKey: "discouraged", userVerification: "required" }, attestation: "none",
  });
  assert.deepEqual(o.rp, { id: "localhost", name: "Zoiko Assure" });
  assert.deepEqual([...o.user.id], [1, 2, 3]);
  assert.equal(o.user.name, "sa@example.com");
  assert.deepEqual([...o.challenge], [4, 5, 6]);
  assert.deepEqual(o.pubKeyCredParams.map((p) => p.alg), [-7, -8, -257]);
  assert.equal(o.timeout, 120000);
  assert.deepEqual(o.excludeCredentials.map((d) => [...d.id]), [[7, 8, 9], [10, 11, 12]]);
  assert.deepEqual(o.excludeCredentials[0].transports, ["usb"]);
  assert.ok(!("transports" in o.excludeCredentials[1]), "no empty transports list");
  assert.deepEqual(o.authenticatorSelection, { residentKey: "discouraged", userVerification: "required" });
  assert.equal(o.attestation, "none");
  const bare = creationOptions({ rp: { name: "Z" }, user: { id: "AA", name: "n", displayName: "d" }, challenge: "AA", pubKeyCredParams: [] });
  assert.deepEqual(bare.excludeCredentials, []);
  assert.equal(bare.attestation, "none");
  assert.ok(!("timeout" in bare));
});

test("confirmation options: binary fields become bytes, and the user must be verified unless the server says otherwise", () => {
  const o = requestOptions({ challenge: "AQID", timeout: 120000, rpId: "localhost", allowCredentials: [{ id: "BAUG", type: "public-key" }], userVerification: "required" });
  assert.deepEqual([...o.challenge], [1, 2, 3]);
  assert.equal(o.rpId, "localhost");
  assert.deepEqual(o.allowCredentials.map((d) => [...d.id]), [[4, 5, 6]]);
  assert.equal(o.userVerification, "required");
  const bare = requestOptions({ challenge: "AA" });
  assert.equal(bare.userVerification, "required");
  assert.deepEqual(bare.allowCredentials, []);
  assert.ok(!("rpId" in bare));
});

/* ----------------------------------------------------------------------------------------- credentials to JSON */
test("a new key's answer is sent as base64url text, with its transports when the browser gives them", () => {
  const c = {
    id: "AQID", rawId: buf(1, 2, 3), type: "public-key", authenticatorAttachment: "cross-platform",
    response: { clientDataJSON: buf(123, 125), attestationObject: buf(0xa0), getTransports: () => ["usb", "nfc"] },
  };
  assert.deepEqual(registrationJSON(c), {
    id: "AQID", rawId: "AQID", type: "public-key",
    response: { clientDataJSON: "e30", attestationObject: "oA", transports: ["usb", "nfc"] },
    authenticatorAttachment: "cross-platform",
  });
  const plain = registrationJSON({ ...c, authenticatorAttachment: null, response: { clientDataJSON: buf(1), attestationObject: buf(2) } });
  assert.ok(!("transports" in plain.response));
  assert.ok(!("authenticatorAttachment" in plain));
  assert.throws(() => registrationJSON({ ...c, response: { clientDataJSON: buf(1) } }), TypeError);
});

test("a confirmation's answer is sent as base64url text; an empty user handle is left out", () => {
  const c = {
    id: "AQID", rawId: buf(1, 2, 3), type: "public-key",
    response: { clientDataJSON: buf(123, 125), authenticatorData: buf(1), signature: buf(2), userHandle: buf(3) },
  };
  assert.deepEqual(assertionJSON(c), {
    id: "AQID", rawId: "AQID", type: "public-key",
    response: { clientDataJSON: "e30", authenticatorData: "AQ", signature: "Ag", userHandle: "Aw" },
  });
  for (const userHandle of [null, undefined, buf()]) {
    assert.ok(!("userHandle" in assertionJSON({ ...c, response: { ...c.response, userHandle } }).response));
  }
  assert.throws(() => assertionJSON({ ...c, response: { clientDataJSON: buf(1), attestationObject: buf(2) } }), TypeError);
});

/* ----------------------------------------------------------------------------------------------------- refusals */
test("a step-up refusal is recognised by its code only, on a 403", () => {
  const detail = { error: "STEP_UP_REQUIRED", message: "Confirm it is you with your security key (POST /api/auth/step-up), then try again." };
  assert.equal(isStepUpRequired(new ApiError(403, detail, undefined, "POST")), true);
  assert.equal(isStepUpRequired({ status: 403, detail }), true);
  assert.equal(isStepUpRequired(new ApiError(403, "Actor lacks manage_organisations", undefined, "POST")), false, "a plain refusal");
  assert.equal(isStepUpRequired(new ApiError(403, { error: "SESSION_REQUIRED" }, undefined, "POST")), false);
  assert.equal(isStepUpRequired(new ApiError(401, detail, undefined, "POST")), false);
  for (const e of [null, undefined, "STEP_UP_REQUIRED", new TypeError("Failed to fetch"), { status: 403 }]) assert.equal(isStepUpRequired(e), false);
  assert.match(errText(new ApiError(403, detail, undefined, "POST")), /security key/, "the server's own words, if it is ever shown");
});

test("the browser's own key-prompt failures are put in words; anything else is left to the API's error text", () => {
  const dom = (name) => ({ name, message: "x" });
  // TimeoutError: the prompt withdrawn when the challenge ran out (lib/api.ts passes the expiry as its signal).
  for (const name of ["NotAllowedError", "AbortError", "TimeoutError"]) assert.match(browserKeyProblem(dom(name)), /closed or timed out.*Nothing was changed/);
  assert.match(browserKeyProblem(dom("InvalidStateError"), true), /already registered/);
  assert.doesNotMatch(browserKeyProblem(dom("InvalidStateError"), false), /already registered/);
  assert.match(browserKeyProblem(dom("SecurityError")), /localhost:5173, not 127\.0\.0\.1/);
  assert.match(browserKeyProblem(dom("NotSupportedError")), /ES256, EdDSA or RS256/);
  for (const e of [new ApiError(400, { error: "STEP_UP_FAILED" }), new TypeError("Failed to fetch"), null, "NotAllowedError", dom("UnknownError")]) {
    assert.equal(browserKeyProblem(e), null);
  }
  assert.equal(webauthnAvailable({ PublicKeyCredential: function PublicKeyCredential() {}, navigator: { credentials: {} } }), true);
  assert.equal(webauthnAvailable({ navigator: { credentials: {} } }), false);
  assert.equal(webauthnAvailable({ PublicKeyCredential: function PublicKeyCredential() {}, navigator: {} }), false);
  assert.equal(webauthnAvailable(undefined), false);
});

/* ------------------------------------------------------------------------------------------------ backend drift */
test("the step-up routes the dialog calls are the backend's, under /api/auth", () => {
  assert.match(STEP_UP, /^router = APIRouter\(prefix="\/auth"\)$/m);
  const routes = [...STEP_UP.matchAll(/^@router\.(get|post)\("([^"]+)"/gm)].map((m) => `${m[1].toUpperCase()} /auth${m[2]}`);
  const dialog = ["GET /auth/step-up", "POST /auth/webauthn/registration/options", "POST /auth/webauthn/registration",
    "POST /auth/step-up/options", "POST /auth/step-up"];
  // T9: key revocation (BE-01 F1, migration 0017), called by components/SecurityKeys.tsx through lib/securityKeys.ts
  // (lib/securityKeys.test.mjs pins each call). A further key is registered there through the two registration calls above.
  const revocation = ["POST /auth/webauthn/credentials/{key_id}/revocation/options", "POST /auth/webauthn/credentials/{key_id}/revoke"];
  // T8: lost-key recovery, called by components/KeyRecovery.tsx through lib/keyRecovery.ts (lib/keyRecovery.test.mjs pins
  // each call); the replacement key is registered by the dialog's own registration calls above, with the recovery code.
  const recovery = ["POST /auth/webauthn/recovery-requests", "GET /auth/webauthn/recovery-requests",
    "POST /auth/webauthn/recovery-requests/{request_id}/approval/options", "POST /auth/webauthn/recovery-requests/{request_id}/approve",
    "POST /auth/webauthn/recovery-requests/{request_id}/reject"];
  // Security review D2: the confirmation of one platform write is asked for by lib/api.ts, not by the dialog.
  const perAction = ["POST /auth/step-up/action-options"];
  assert.deepEqual(routes, [...dialog, ...perAction, ...revocation, ...recovery]);
  for (const r of dialog) assert.ok(COMPONENT.includes(`"${r.split(" ")[1]}"`), `components/StepUp.tsx calls ${r}`);
  assert.doesNotMatch(COMPONENT, /\/credentials\/[^"]*revo/, "the sign-in panel revokes no key (Your Access does, T9)");
  assert.match(API_TS, /api<Challenge<RequestOptionsJSON>>\("\/auth\/step-up\/action-options", \{ method: "POST", json: \{ \.\.\.want, body: text \} \}\)/);
});

test("the refusal's code is the one security.py sends, and only after the permission itself is held", () => {
  assert.match(SECURITY, /^STEP_UP_REQUIRED = \{"error": "STEP_UP_REQUIRED",/m);
  assert.equal(STEP_UP_REQUIRED, "STEP_UP_REQUIRED");
  const check = block(SECURITY, "class Ctx").slice(block(SECURITY, "class Ctx").indexOf("def check("));
  const missing = check.indexOf("MISSING_PERMISSION"), stepUp = check.indexOf("if req.step_up");
  assert.ok(missing >= 0 && stepUp > missing, "the step-up is asked for only once the permission is known to be held");
  assert.match(check, /consume_action_proof\(self, \*key\)/);
  // The refusal names the action and target to confirm (security review D2), which actionToConfirm reads.
  assert.match(STEP_UP, /raise ctx\.deny\("STEP_UP_REQUIRED", [\s\S]*?public=security\.step_up_required\(action, subject_id\)\)/);
  assert.match(SECURITY, /return \{"error": error, "action": action, "subject_id": subject_id,/);
});

test("both option endpoints answer {challenge_id, expires_at, public_key} in py_webauthn's JSON form", () => {
  // The answer may pass through utc_instants() (instants serialised as UTC, platform.py); its keys are what the dialog reads.
  for (const marker of ['@router.post("/webauthn/registration/options")', '@router.post("/step-up/options")']) {
    assert.match(block(STEP_UP, marker), /(return|out =) (utc_instants\()?\{"challenge_id": ch\.challenge_id, "expires_at": ch\.expires_at,\s+"public_key": options_to_json_dict\(opts\)\}/, marker);
  }
  const reg = block(STEP_UP, '@router.post("/webauthn/registration/options")');
  assert.match(reg, /attestation=AttestationConveyancePreference\.NONE/, "the dialog's default attestation (none) is the server's");
  assert.match(reg, /user_verification=UserVerificationRequirement\.REQUIRED/);
  assert.match(block(STEP_UP, '@router.post("/step-up/options")'), /user_verification=UserVerificationRequirement\.REQUIRED/);
  assert.match(block(STEP_UP, '@router.post("/step-up/options")'), /HTTPException\(409, \{"error": "MFA_NOT_ENROLLED"/);
  assert.match(STEP_UP, /^ALGORITHMS = \[COSEAlgorithmIdentifier\.ECDSA_SHA_256, COSEAlgorithmIdentifier\.EDDSA,\n\s+COSEAlgorithmIdentifier\.RSASSA_PKCS1_v1_5_SHA_256\]/m,
    "the algorithms browserKeyProblem names (ES256, EdDSA, RS256)");
});

test("the bodies the dialog sends are the ones the server takes", () => {
  const fieldsOf = (marker) => [...block(STEP_UP, marker).matchAll(/^\s+(\w+): /gm)].map((m) => m[1]);
  assert.deepEqual(fieldsOf("class RegistrationIn("), ["challenge_id", "credential", "label", "enrolment_code", "authorisation"]);
  assert.deepEqual(fieldsOf("class RegistrationOptionsIn("), ["enrolment_code"]);
  assert.deepEqual(fieldsOf("class AssertionIn("), ["challenge_id", "credential"]);
  assert.match(block(STEP_UP, "class RegistrationIn("), /label: str \| None = Field\(default=None, max_length=100\)/, "the Key name field allows 100 characters");
  assert.match(COMPONENT, /maxLength=\{100\}/);
  // The first key: the enrolment code goes to both calls (the options check it; the registration uses it up).
  for (const cls of ["class RegistrationIn(", "class RegistrationOptionsIn("]) {
    assert.match(block(STEP_UP, cls), /enrolment_code: str \| None = Field\(default=None, max_length=64\)/, cls);
  }
  assert.match(COMPONENT, /maxLength=\{64\}/);
  assert.match(COMPONENT, /"\/auth\/webauthn\/registration\/options", \{ method: "POST", json: \{ enrolment_code \} \}/);
  assert.match(COMPONENT, /label: label\.trim\(\) \|\| null, enrolment_code,/);
  assert.match(COMPONENT, /disabled=\{phase !== "idle" \|\| !enrolment_code\}/, "registration waits for a whole code");
});

test("an enrolment code is read the way the server reads it: spaces and hyphens dropped, any case, 32 base32 characters", () => {
  assert.match(ENROLMENT, /^ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"/m);
  assert.match(ENROLMENT, new RegExp(`^CODE_LENGTH = ${ENROLMENT_CODE_LENGTH}\\b`, "m"));
  assert.match(block(ENROLMENT, "def canonical("), /len\(text\) > 64[\s\S]*re\.sub\(r"\[\\s-\]", "", text\)\.upper\(\)/);
  const code = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const shown = code.match(/.{4}/g).join("-");
  for (const typed of [code, shown, shown.toLowerCase(), ` ${shown.replace(/-/g, " ")} `, shown.replace(/-/g, "\t")]) {
    assert.equal(enrolmentCode(typed), code, JSON.stringify(typed));
  }
  for (const bad of ["", code.slice(1), `${code}A`, `${code.slice(1)}0`, `${code.slice(1)}1`, `${code.slice(1)}8`, `${code.slice(1)}!`, `${code} ${"-".repeat(40)}`]) {
    assert.equal(enrolmentCode(bad), null, JSON.stringify(bad));
  }
});

test("a refused enrolment shows the server's own words: what to ask the operator for", () => {
  for (const name of ["ENROLMENT_CODE_REQUIRED", "KEY_AUTHORISATION_REQUIRED"]) {
    const m = STEP_UP.match(new RegExp(`^${name} = \\{"error": "${name}",\\n\\s+"message": ("[^"]+"(?:\\n\\s+"[^"]+")*)\\}`, "m"));
    assert.ok(m, `${name} in app/step_up.py`);
    const message = m[1].split(/"\s*\n\s*"/).join("").replace(/^"|"$/g, "");
    assert.ok(errText(new ApiError(403, { error: name, message }, undefined, "POST")).startsWith(message), name);
  }
  const invalid = STEP_UP.match(/^CODE_INVALID_MESSAGE = "([^"]+)"/m)?.[1];
  assert.ok(invalid);
  assert.ok(errText(new ApiError(400, { error: "ENROLMENT_CODE_INVALID", message: invalid }, undefined, "POST")).startsWith(invalid));
});

test("the status and step-up answers carry the fields the dialog reads", () => {
  const status = block(STEP_UP, '@router.get("/step-up")');
  const fields = [...keysOf(block(STEP_UP, "def _status(")), ...keysOf(status)];
  for (const k of tsKeys("StepUpStatus")) assert.ok(fields.includes(k), `GET /auth/step-up gives ${k}`);
  const confirm = block(STEP_UP, '@router.post("/step-up")');
  const answer = confirm.slice(Math.max(confirm.lastIndexOf("return {"), confirm.lastIndexOf("return utc_instants({")));
  assert.ok(answer.startsWith("return"), "POST /auth/step-up returns an object literal");
  const result = keysOf(answer);
  assert.deepEqual(result.sort(), tsKeys("StepUpResult").sort(), "POST /auth/step-up gives exactly StepUpResult");
  assert.match(block(STEP_UP, '@router.post("/step-up")'), /new = AuthSession\([\s\S]*?expires_at=old\.expires_at/, "the new session keeps the old one's expiry (adoptSession)");
});

test("the revoke route is the one the dialog sends to, and every platform write needs its own confirmation", () => {
  assert.match(PLATFORM, /^SUPER_ADMIN_STEPPED_UP = _confirmed\("organisation\.revoke_admin", "actor_id", "Remove an Organisation Admin role", REASON\)$/m);
  assert.match(PLATFORM, /@router\.post\("\/organisations\/\{tenant_id\}\/admins\/\{actor_id\}\/revoke"\)\ndef revoke_organisation_admin\([^)]*ctx: Ctx = Depends\(SUPER_ADMIN_STEPPED_UP\)\)/);
  const page = readFileSync(new URL("../app/organisations/[id]/page.tsx", import.meta.url), "utf8");
  assert.match(page, /`\/platform\/organisations\/\$\{encodeURIComponent\(org\.tenant_id\)\}\/admins\/\$\{encodeURIComponent\(admin\.actor_id\)\}\/revoke`/);
  assert.match(page, /json: \{ reason: why \}/);
  assert.doesNotMatch(page, /StepUpPanel|isStepUpRequired/, "the key prompt is lib/api.ts's, for every write alike");
  // No time-window step-up is left: each write names its own action (security review D2).
  assert.equal((PLATFORM.match(/step_up=True/g) ?? []).length, 0);
  const writes = [...PLATFORM.matchAll(/^@router\.(post|patch|put|delete)\(/gm)].length;
  assert.equal((PLATFORM.match(/^\w+ = _confirmed\(\s*"/gm) ?? []).length, writes, "one confirmed guard per write");
});

/* ------------------------------------------------------------------------- security review D2: per-action confirmation */
test("a STEP_UP_REQUIRED refusal names what to confirm; nothing else is asked of the key", () => {
  const detail = { error: "STEP_UP_REQUIRED", action: "organisation.status", subject_id: "t-1", message: "Confirm this action." };
  assert.deepEqual(actionToConfirm(new ApiError(403, detail, undefined, "POST")), { action: "organisation.status", subject_id: "t-1" });
  assert.deepEqual(actionToConfirm(new ApiError(403, { ...detail, action: "organisation.create", subject_id: null }, undefined, "POST")),
    { action: "organisation.create", subject_id: null });
  for (const e of [
    new ApiError(403, { ...detail, error: "STEP_UP_FAILED" }, undefined, "POST"),  // a confirmation was sent and refused: not asked again
    new ApiError(403, { error: "STEP_UP_REQUIRED", message: "x" }, undefined, "POST"),  // no action named
    new ApiError(403, { ...detail, action: "" }, undefined, "POST"),
    new ApiError(401, detail, undefined, "POST"),
    new ApiError(403, "Actor lacks manage_organisations", undefined, "POST"),
    null, undefined, new TypeError("Failed to fetch"),
  ]) assert.equal(actionToConfirm(e), null, String(e?.detail?.error ?? e));
});

test("the confirmation travels as the server reads it: X-Step-Up, base64url of {challenge_id, credential}", () => {
  assert.equal(STEP_UP_HEADER, "X-Step-Up");
  assert.match(SECURITY, /^STEP_UP_HEADER = "X-Step-Up"$/m);
  assert.match(STEP_UP, /data = json\.loads\(base64url_to_bytes\(text\.strip\(\)\)\)/);
  assert.match(STEP_UP, /cid, credential = \(data\.get\("challenge_id"\), data\.get\("credential"\)\)/);
  const credential = { id: "abc", rawId: "abc", type: "public-key", response: { clientDataJSON: "x", authenticatorData: "y", signature: "z" } };
  const proof = stepUpProof("c-1", credential);
  assert.match(proof, /^[A-Za-z0-9_-]+$/, "URL-safe, unpadded: a valid header value");
  assert.deepEqual(JSON.parse(new TextDecoder().decode(b64urlToBytes(proof))), { challenge_id: "c-1", credential });
});

test("lib/api.ts asks the key once, only for a write, and sends the same request again with the confirmation", () => {
  assert.match(API_TS, /const wanted = isWriteMethod\(method\) \? actionToConfirm\(error\) : null;/);
  assert.match(API_TS, /if \(wanted && !carriesConfirmation\(opts\.headers\) && resendable\(opts\)\) \{/, "never twice: a refused confirmation is shown as it is");
  // The very bytes first sent are confirmed and sent again (security review D2: the confirmation is bound to them).
  assert.match(API_TS, /const text = typeof body === "string" \? body : "";\n\s+const proof = await confirmAction\(wanted, error, text, opts\.confirmSubject\);/);
  assert.match(API_TS, /const again: Record<string, string> = \{ \.\.\.\(opts\.headers as Record<string, string>\), \[STEP_UP_HEADER\]: proof \};/);
  assert.match(API_TS, /return api<T>\(path, \{ \.\.\.opts, json: undefined, body: text \|\| undefined, headers: again \}\)\.catch\(/);
  assert.match(API_TS, /navigator\.credentials\.get\(\{ publicKey: requestOptions\(o\.public_key\), signal: expiry \}\)/);
  assert.match(API_TS, /return stepUpProof\(o\.challenge_id, assertionJSON\(/);
  // In this order: the challenge for that body; a check that the server bound exactly that body; the person is shown
  // what it confirms and says yes; only then the key.
  const fn = API_TS.slice(API_TS.indexOf("async function confirmAction("), API_TS.indexOf("export function uploadForm"));
  const at = (re) => { const i = fn.search(re); assert.ok(i >= 0, String(re)); return i; };
  const steps = [/"\/auth\/step-up\/action-options"/, /const what = actionConfirmation\(o\);/,
    /what\.body_sha256 !== await bodyDigestHex\(text\)/, /if \(!\(await askToConfirm\(what, expiry, view\)\)\) \{\n\s+throw refusal\(/,
    /navigator\.credentials\.get\(/].map(at);
  assert.deepEqual([...steps].sort((a, b) => a - b), steps);
});

/* --------------------------------------------------------- security review D2: the confirmation is of the exact body */
test("what is confirmed is read as the server states it, and anything else confirms nothing", () => {
  const d = "a".repeat(64);
  const o = { challenge_id: "c", action: "organisation.status", label: "Change an organisation's status",
    target: { kind: "Organisation", id: "t-1" }, values: [{ label: "New status", value: "SUSPENDED" }], body_sha256: d };
  assert.deepEqual(actionConfirmation(o), { action: "organisation.status", label: "Change an organisation's status",
    target: { kind: "Organisation", id: "t-1" }, values: [{ label: "New status", value: "SUSPENDED" }], body_sha256: d });
  assert.deepEqual(actionConfirmation({ ...o, target: null, values: [] })?.target, null);
  for (const bad of [null, "x", {}, { ...o, label: "" }, { ...o, body_sha256: "ABC" }, { ...o, body_sha256: undefined },
    { ...o, values: [{ label: "x", value: 1 }] }, { ...o, values: "x" }, { ...o, target: { kind: "Organisation" } }]) {
    assert.equal(actionConfirmation(bad), null, JSON.stringify(bad));
  }
  // The server's side: the answer carries exactly these fields (app/step_up.py action_options).
  const options = block(STEP_UP, '@router.post("/step-up/action-options")');
  assert.match(options, /"label": security\.STEP_UP_DISPLAY\[body\.action\]\[0\],/);
  assert.match(options, /"target": None if param is None else \{"kind": TARGET_KIND\.get\(param, param\), "id": body\.subject_id\},/);
  assert.match(options, /"values": _shown_values\(body\.action, body\.body\), "body_sha256": digest\.hex\(\)\}/);
});

test("the body digest is the server's: SHA-256 of the body's UTF-8 bytes, which the challenge ends with", async () => {
  for (const text of ["", '{"status":"SUSPENDED","reason":"Unpaid"}', '{"legal_name":"Société Générale – ünïcode ✓"}']) {
    assert.equal(await bodyDigestHex(text), createHash("sha256").update(text, "utf8").digest("hex"), text);
  }
  assert.match(STEP_UP, /return hashlib\.sha256\(body or b""\)\.digest\(\)/);
  assert.match(STEP_UP, /digest = body_digest\(body\.body\.encode\("utf-8"\)\)/);
  assert.match(STEP_UP, /challenge=secrets\.token_bytes\(NONCE_BYTES\) \+ digest\)/);
  assert.match(STEP_UP, /return len\(raw\) == NONCE_BYTES \+ 32 and hmac\.compare_digest\(raw\[NONCE_BYTES:\], body_digest\(body\)\)/);
  assert.match(STEP_UP, /elif not _body_matches\(ch, ctx\.step_up_body\):\n\s+why = "BODY_MISMATCH"/);
  // The guard of a confirmed action reads the raw body it received (app/security.py request_body).
  assert.match(SECURITY, /def guard\(request: Request, ctx: Ctx = Depends\(get_ctx\), body: bytes = Depends\(request_body\)\) -> Ctx:\n\s+ctx\.step_up_body = body/);
});

test("nothing is confirmed unless a dialog showed it and the person said yes", async () => {
  const what = { action: "organisation.create", label: "Create an organisation", target: null, values: [], body_sha256: "0".repeat(64) };
  assert.equal(await askToConfirm(what), false, "no dialog mounted: no");
  const shown = [];
  const remove = setActionConfirmer(async (w) => { shown.push(w); return true; });
  assert.equal(await askToConfirm(what), true);
  assert.deepEqual(shown, [what]);
  const removeOther = setActionConfirmer(async () => false);
  remove();  // removing an earlier dialog leaves the current one
  assert.equal(await askToConfirm(what), false);
  removeOther();
  assert.equal(await askToConfirm(what), false);
  // The dialog: mounted once after the whole frame; it writes each value out as given; only its confirm button says yes.
  assert.match(SHELL, /<Frame>\{children\}<\/Frame>\n(?:\s+\{?\/\*[\s\S]*?\*\/\}?\n)?\s+<ActionConfirmationHost \/>/);
  assert.match(CONFIRM_TSX, /<dd className="whitespace-pre-wrap break-words[^"]*">\{v\.value\}<\/dd>/);
  assert.equal((CONFIRM_TSX.match(/answer\(true\)/g) ?? []).length, 1);
  assert.match(CONFIRM_TSX, /<Button variant="primary" icon=\{ShieldCheck\} onClick=\{\(\) => answer\(true\)\}>Confirm with security key<\/Button>/);
  assert.match(CONFIRM_TSX, /<Modal open onClose=\{\(\) => answer\(false\)\}/);
  assert.match(CONFIRM_TSX, /if \(open\.current\) \{ resolve\(false\); return; \}/, "one at a time");
});

/* ------------------------------------ the first live test of a confirmed write stayed on "Saving…" (2026-12-12) */
// Edit organisation name, Save: the write's 403 STEP_UP_REQUIRED and POST /auth/step-up/action-options (200) were
// followed by nothing: no key prompt, no second request. The confirmation dialog had opened under the page's own
// dialog: both at z-index 60, and the page's (components/ds Modal) portaled to the end of <body> when it opened, so
// painted over it. Its backdrop took every click, so Confirm could not be reached, askToConfirm (lib/api.ts) never
// answered, and navigator.credentials.get was never called.

/** A Tailwind z-index class's value: z-60 and z-[60] are both 60. */
const zIndex = (cls) => { const m = /^z-\[?(\d+)\]?$/.exec(cls); assert.ok(m, cls); return Number(m[1]); };
/** Every .tsx file under `dir` (a URL), recursively. */
const tsxUnder = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) => e.isDirectory()
  ? tsxUnder(new URL(`${e.name}/`, dir)) : e.name.endsWith(".tsx") ? [new URL(e.name, dir)] : []);

test("the confirmation dialog is drawn above the page dialog it is asked from, so Confirm can be reached", () => {
  const layer = /^const LAYER = "relative (z-\S+)";$/m.exec(CONFIRM_TSX);
  assert.ok(layer, "the confirmation is drawn in a layer of its own");
  const z = zIndex(layer[1]);
  // The page dialogs it is asked from: the shared Modal (components/ui.tsx), and the design-system Modal, which is
  // portaled to <body> as it opens (components/ds/Feedback.tsx). Both are z-index 60.
  const uiModal = /export function Modal\([\s\S]*?className="za-overlay-in fixed inset-0 (z-\S+) /.exec(UI_TSX);
  const dsModal = /export function Modal\([\s\S]*?createPortal\(\n\s+<div className="fixed inset-0 (z-\S+) /.exec(FEEDBACK_TSX);
  assert.ok(uiModal && dsModal, "the page dialogs' overlays");
  assert.ok(z > zIndex(uiModal[1]) && z > zIndex(dsModal[1]), `layer ${z} above the page dialogs (${uiModal[1]}, ${dsModal[1]})`);
  // ...and above every other full-screen overlay of the app, so none can cover it again; below the toasts.
  const overlays = [new URL("../components/", import.meta.url), new URL("../app/", import.meta.url)].flatMap(tsxUnder)
    .flatMap((f) => [...readFileSync(f, "utf8").matchAll(/\bfixed inset-0 (?:[\w/[\].:-]+ )*?(z-\[?\d+\]?)/g)].map((m) => [f.pathname, zIndex(m[1])]));
  assert.ok(overlays.length >= 3, "the overlays were found");
  for (const [file, oz] of overlays) assert.ok(oz < z, `${file}: a full-screen overlay at z-index ${oz} would cover the confirmation (${z})`);
  const toasts = [/export function ToastProvider[\s\S]*?"fixed bottom-4 right-4 (z-\S+) /.exec(UI_TSX), / fixed bottom-4 right-4 (z-\S+) /.exec(FEEDBACK_TSX)];
  for (const t of toasts) assert.ok(t && z < zIndex(t[1]), "below the toasts");
  // The one layer drawn above it, by design, is the Super Admin's idle sign-out warning (components/IdleSignOut.tsx,
  // lib/idleSession.test.mjs): it must be seen whatever is open, and the sign-out answers an open confirmation no.
  const idle = /^const LAYER = "relative (z-\S+)";$/m.exec(
    readFileSync(new URL("../components/IdleSignOut.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n"));
  assert.ok(idle && zIndex(idle[1]) > z, "the idle sign-out warning is drawn above the confirmation");
  // It is portaled into <body> in that layer (no ancestor's stacking context can hold it under the page), as the shared
  // Modal, whose overlay is the one checked above.
  assert.match(CONFIRM_TSX, /return createPortal\(\n\s+<div className=\{LAYER\}>\n\s+<Modal open onClose=\{\(\) => answer\(false\)\}/);
  assert.match(CONFIRM_TSX, /<\/Modal>\n\s+<\/div>,\n\s+document\.body,\n\s+\);/);
  assert.match(CONFIRM_TSX, /^import \{ Button, Modal \} from "\.\/ui";$/m);
});

test("an unanswered confirmation ends when its challenge does: the page is never left waiting on it", async () => {
  const what = { action: "organisation.update", label: "Rename an organisation", target: { kind: "Organisation", id: "t-1" },
    values: [{ label: "New legal name", value: "X" }], body_sha256: "0".repeat(64) };
  // A dialog that never answers (as when it could not be seen): the expiry answers no, and the dialog was given it.
  const given = [];
  let remove = setActionConfirmer((w, expiry) => { given.push(expiry); return new Promise(() => {}); });
  const ac = new AbortController();
  const answer = askToConfirm(what, ac.signal);
  assert.equal(given[0], ac.signal, "the dialog gets the expiry, to close itself with");
  setTimeout(() => ac.abort(new DOMException("signal timed out", "TimeoutError")), 5);
  assert.equal(await answer, false);
  // Already expired: nothing is shown.
  given.length = 0;
  assert.equal(await askToConfirm(what, AbortSignal.abort()), false);
  assert.deepEqual(given, []);
  remove();
  // A yes that comes after the expiry is a no: the key is never asked for a challenge the server refuses.
  const late = new AbortController();
  remove = setActionConfirmer(async () => { late.abort(); return true; });
  assert.equal(await askToConfirm(what, late.signal), false);
  remove();
  // A dialog that fails, or answers anything but true, is a no rather than a wait.
  for (const broken of [() => { throw new Error("render failed"); }, () => Promise.reject(new Error("x")), async () => "yes", async () => 1]) {
    remove = setActionConfirmer(broken);
    assert.equal(await askToConfirm(what, new AbortController().signal), false);
    assert.equal(await askToConfirm(what), false);
    remove();
  }
  // Before the expiry, the answer is the dialog's.
  remove = setActionConfirmer(async () => true);
  assert.equal(await askToConfirm(what, new AbortController().signal), true);
  assert.equal(await askToConfirm(what), true);
  remove();
  // The dialog closes itself, answering no, when the expiry fires; lib/api.ts starts the expiry when the challenge
  // arrives, says which of the two ended it, and withdraws the key prompt at the same moment.
  assert.match(CONFIRM_TSX, /setActionConfirmer\(\(what, expiry, view\) => new Promise<boolean>/);
  assert.match(CONFIRM_TSX, /expiry\?\.addEventListener\("abort", \(\) => p\.answer\(false\), \{ once: true \}\);/);
  const fn = API_TS.slice(API_TS.indexOf("async function confirmAction("), API_TS.indexOf("export function uploadForm"));
  const at = (re) => { const i = fn.search(re); assert.ok(i >= 0, String(re)); return i; };
  const steps = [/const o = await api<Challenge<RequestOptionsJSON>>\("\/auth\/step-up\/action-options"/,
    /const expiry = AbortSignal\.timeout\(confirmationWindowMs\(o\?\.public_key\)\);/,
    /if \(!\(await askToConfirm\(what, expiry, view\)\)\) \{\n\s+throw refusal\(expiry\.aborted \? expiredText\(stated\) : CONFIRMATION_CANCELLED\);/,
    /navigator\.credentials\.get\(\{ publicKey: requestOptions\(o\.public_key\), signal: expiry \}\)/].map(at);
  assert.deepEqual([...steps].sort((a, b) => a - b), steps);
});

test("the confirmation's time limit is the challenge's relative timeout, never expires_at read against the browser's clock", () => {
  assert.equal(CONFIRMATION_WINDOW_MS, 120_000);
  assert.equal(confirmationWindowMs({ timeout: 120000 }), 120000);
  assert.equal(confirmationWindowMs({ timeout: 30000 }), 30000);
  assert.equal(confirmationWindowMs({ timeout: 3_600_000 }), 600_000, "never more than ten minutes");
  for (const o of [undefined, null, {}, { timeout: 0 }, { timeout: -5 }, { timeout: "120000" }, { timeout: NaN }, { timeout: Infinity }]) {
    assert.equal(confirmationWindowMs(o), CONFIRMATION_WINDOW_MS, JSON.stringify(o));
  }
  // A challenge lasts CHALLENGE_SECONDS on the server, which states it as the options' timeout in milliseconds.
  assert.match(STEP_UP, /^CHALLENGE_SECONDS = 120$/m);
  assert.match(block(STEP_UP, "def _authorisation("), /rp_id=rp_id, challenge=challenge, timeout=CHALLENGE_SECONDS \* 1000,/);
  assert.match(block(STEP_UP, '@router.post("/step-up/action-options")'), /out = _authorisation\(ctx, sid, PLATFORM_ACTION, keys,/);
  // expires_at is a time on the server's clock (it also checks it, with that clock). Compared with this browser's clock,
  // a server clock six minutes behind (as in the first live test) would make every challenge look expired on arrival.
  const fn = API_TS.slice(API_TS.indexOf("async function confirmAction("), API_TS.indexOf("export function uploadForm"));
  for (const src of [fn, CONFIRM_TSX, readFileSync(new URL("./actionConfirmation.ts", import.meta.url), "utf8")]) {
    assert.doesNotMatch(src.replace(/\/\/.*$/gm, "").replace(/\/\*[\s\S]*?\*\//g, ""), /expires_at|Date\.now|new Date\b|Date\.parse/);
  }
});

test("sign-in confirmation: the session's mfa state is read as the server reports it, and the shell asks for the key first", () => {
  assert.match(AUTH, /return \{"required": required, "verified": sess\.step_up_at is not None,\n\s+"enrolled": active_key_count\(db, actor\.actor_id\) > 0 if required else None\}/);
  assert.deepEqual(mfaState({ required: true, verified: false, enrolled: true }), { required: true, verified: false, enrolled: true });
  assert.deepEqual(mfaState({ required: false, verified: false, enrolled: null }), { required: false, verified: false, enrolled: null });
  for (const v of [null, undefined, "x", {}, { required: "yes", verified: false }, { required: true }]) assert.equal(mfaState(v), null, JSON.stringify(v));
  assert.equal(needsKeyConfirmation({ required: true, verified: false, enrolled: true }), true);
  assert.equal(needsKeyConfirmation({ required: true, verified: false, enrolled: false }), true, "enrolment first, then the confirmation");
  assert.equal(needsKeyConfirmation({ required: true, verified: true, enrolled: true }), false);
  assert.equal(needsKeyConfirmation({ required: false, verified: false, enrolled: null }), false);
  assert.equal(needsKeyConfirmation(null), false, "an older server: the server still refuses what the session may not do");
  assert.match(SHELL, /if \(needsKeyConfirmation\(mfa\)\) return <SignInKeyConfirmation \/>;/);
  // The server, not the page, enforces it: an unconfirmed Super Admin session is refused everything but key set-up.
  assert.match(SECURITY, /if sess\.step_up_at is None and route not in MFA_SETUP_ROUTES and mfa_required\(db, actor\):/);
});

test("the temporary local-development pause of security keys is read as the server reports it and shown, never assumed", () => {
  // Only `paused: true` counts; every other value leaves the state exactly as before (no paused key at all).
  const paused = { required: false, verified: false, enrolled: true, paused: true };
  assert.deepEqual(mfaState(paused), paused);
  assert.equal(mfaPaused(mfaState(paused)), true);
  assert.equal(needsKeyConfirmation(mfaState(paused)), false, "no key screen while paused");
  for (const v of [false, "true", 1, null, undefined]) {
    const m = mfaState({ required: true, verified: false, enrolled: true, paused: v });
    assert.deepEqual(m, { required: true, verified: false, enrolled: true }, String(v));
    assert.equal(mfaPaused(m), false);
    assert.equal(needsKeyConfirmation(m), true, "a required confirmation stays required");
  }
  assert.equal(mfaPaused(null), false);
  // The server's answer while paused (backend app/auth.py mfa_state, app/step_up.py step_up_status).
  assert.match(AUTH, /return \{"required": False, "verified": sess\.step_up_at is not None,\n\s+"enrolled": active_key_count\(db, actor\.actor_id\) > 0, "paused": True\}/);
  assert.match(block(STEP_UP, '@router.get("/step-up")'), /out = \{\*\*out, "paused": True\}/);
  assert.match(read("app/mfa_pause.py"), /^FLAG = "ZA_DEV_PAUSE_SUPER_ADMIN_MFA"$/m);
  // Shown where a Super Admin works, and instead of the key ceremonies in the key panel.
  const platformShell = readFileSync(new URL("../components/PlatformShell.tsx", import.meta.url), "utf8");
  assert.match(platformShell, /\{mfaPaused\(mfa\) && \(/);
  assert.match(COMPONENT, /\{status\?\.paused \? \(/);
});
