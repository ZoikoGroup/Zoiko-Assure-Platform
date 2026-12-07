// lib/webauthn.ts (security-key step-up, SA5 BE-01) against the backend it talks to. Node's built-in runner, which strips
// the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/webauthn.test.mjs
// The backend source is only read: the step-up routes (app/step_up.py), the step-up refusal (app/security.py) and the
// guarded revoke route (app/routers/platform.py) are compared with what the browser side assumes, so a change there
// fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  ENROLMENT_CODE_LENGTH, STEP_UP_REQUIRED, assertionJSON, b64urlToBytes, browserKeyProblem, bytesToB64url, creationOptions, enrolmentCode,
  isStepUpRequired, registrationJSON, requestOptions, webauthnAvailable,
} from "./webauthn.ts";
import { ApiError, errText } from "./errors.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const STEP_UP = read("app/step_up.py");
const ENROLMENT = read("app/enrolment.py");
const SECURITY = read("app/security.py");
const PLATFORM = read("app/routers/platform.py");
const WEBAUTHN_TS = readFileSync(new URL("./webauthn.ts", import.meta.url), "utf8").replace(/\r\n/g, "\n");
const COMPONENT = readFileSync(new URL("../components/StepUp.tsx", import.meta.url), "utf8").replace(/\r\n/g, "\n");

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
  for (const name of ["NotAllowedError", "AbortError"]) assert.match(browserKeyProblem(dom(name)), /closed or timed out.*Nothing was changed/);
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
  // BE-01 F1 (migration 0017): key revocation and lost-key recovery are API-only so far; the dialog does not call them.
  const apiOnly = ["POST /auth/webauthn/credentials/{key_id}/revocation/options", "POST /auth/webauthn/credentials/{key_id}/revoke",
    "POST /auth/webauthn/recovery-requests", "GET /auth/webauthn/recovery-requests",
    "POST /auth/webauthn/recovery-requests/{request_id}/approval/options", "POST /auth/webauthn/recovery-requests/{request_id}/approve",
    "POST /auth/webauthn/recovery-requests/{request_id}/reject"];
  assert.deepEqual(routes, [...dialog, ...apiOnly]);
  for (const r of dialog) assert.ok(COMPONENT.includes(`"${r.split(" ")[1]}"`), `components/StepUp.tsx calls ${r}`);
});

test("the refusal's code is the one security.py sends, and only after the permission itself is held", () => {
  assert.match(SECURITY, /^STEP_UP_REQUIRED = \{"error": "STEP_UP_REQUIRED",/m);
  assert.equal(STEP_UP_REQUIRED, "STEP_UP_REQUIRED");
  const check = block(SECURITY, "class Ctx").slice(block(SECURITY, "class Ctx").indexOf("def check("));
  const missing = check.indexOf("MISSING_PERMISSION"), stepUp = check.indexOf("if req.step_up");
  assert.ok(missing >= 0 && stepUp > missing, "the step-up is asked for only once the permission is known to be held");
  assert.match(check, /raise self\.deny\("STEP_UP_REQUIRED", [\s\S]*?public=STEP_UP_REQUIRED\)/);
});

test("both option endpoints answer {challenge_id, expires_at, public_key} in py_webauthn's JSON form", () => {
  for (const marker of ['@router.post("/webauthn/registration/options")', '@router.post("/step-up/options")']) {
    assert.match(block(STEP_UP, marker), /(return|out =) \{"challenge_id": ch\.challenge_id, "expires_at": ch\.expires_at, "public_key": options_to_json_dict\(opts\)\}/, marker);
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
  const result = keysOf(block(STEP_UP, '@router.post("/step-up")').slice(block(STEP_UP, '@router.post("/step-up")').lastIndexOf("return {")));
  assert.deepEqual(result.sort(), tsKeys("StepUpResult").sort(), "POST /auth/step-up gives exactly StepUpResult");
  assert.match(block(STEP_UP, '@router.post("/step-up")'), /new = AuthSession\([\s\S]*?expires_at=old\.expires_at/, "the new session keeps the old one's expiry (adoptSession)");
});

test("the revoke route is the one the dialog sends to, and it is the only one guarded by a step-up", () => {
  assert.match(PLATFORM, /^SUPER_ADMIN_STEPPED_UP = authorize\("manage_organisations", human=True, platform=True, step_up=True\)$/m);
  assert.match(PLATFORM, /@router\.post\("\/organisations\/\{tenant_id\}\/admins\/\{actor_id\}\/revoke"\)\ndef revoke_organisation_admin\([^)]*ctx: Ctx = Depends\(SUPER_ADMIN_STEPPED_UP\)\)/);
  const page = readFileSync(new URL("../app/organisations/[id]/page.tsx", import.meta.url), "utf8");
  assert.match(page, /`\/platform\/organisations\/\$\{encodeURIComponent\(org\.tenant_id\)\}\/admins\/\$\{encodeURIComponent\(admin\.actor_id\)\}\/revoke`/);
  assert.match(page, /json: \{ reason: why \}/);
  assert.equal((PLATFORM.match(/step_up=True/g) ?? []).length, 1, "BE-01 is the only step-up action so far");
});
