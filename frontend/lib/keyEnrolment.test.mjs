// A platform Super Admin's first security key (lib/keyEnrolment.ts; the "One more step" screen, components/StepUp.tsx
// in components/Shell.tsx). No test framework is installed in this frontend, so this uses Node's built-in runner, which
// strips the TypeScript types (Node 22.18 or later; on 22.6-22.17 add --experimental-strip-types). From frontend/:
//     node --test lib/keyEnrolment.test.mjs
// The exchange is driven for real with a fake API and a fake browser key prompt: what is sent, in what order, what is
// never sent, and how each failure reads. An in-thread resolve hook adds ".ts" to the extensionless relative imports the
// app uses (Next's bundler resolves them). The backend source is only read, so the fakes answer as it does. The
// components' sources are read to check how the screen uses the module. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { register } from "node:module";

register("data:text/javascript," + encodeURIComponent(`
export async function resolve(specifier, context, next) {
  if (/^\\.\\.?\\//.test(specifier) && !/\\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
    try { return await next(specifier + ".ts", context); } catch {}
  }
  return next(specifier, context);
}`));

const {
  ENROLMENT_BUTTON, ENROLMENT_CODE_MAX_INPUT, ENROLMENT_OUTCOME_UNKNOWN, KEY_NAME_MAX, enrolmentCodeProblem, enrolmentFailure, registerFirstKey,
} = await import("./keyEnrolment.ts");
const { ENROLMENT_CODE_LENGTH, b64urlToBytes, enrolmentCode } = await import("./webauthn.ts");
const { ApiError } = await import("./errors.ts");

const src = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const STEP_UP_PY = src("../../backend/app/step_up.py");
const COMPONENT = src("../components/StepUp.tsx");
const SHELL = src("../components/Shell.tsx");
const MODULE = src("./keyEnrolment.ts");
/** The first key's own form. The panel also holds the lost-key form, which keyRecovery.test.mjs covers. */
const FORM = COMPONENT.slice(COMPONENT.indexOf("<form "), COMPONENT.indexOf("</form>"));
assert.ok(FORM.includes('label="Enrolment code"') && COMPONENT.split("<form ").length === 2, "the first key's form was found");

/* The server's own words (app/step_up.py), so the fakes answer exactly as it does. */
const CODE_INVALID_MESSAGE = STEP_UP_PY.match(/^CODE_INVALID_MESSAGE = "([^"]+)"/m)?.[1];
const VERIFY_FAILED_MESSAGE = STEP_UP_PY.match(/message: str = "(The security key response could not be verified\.)"/)?.[1];
assert.ok(CODE_INVALID_MESSAGE && VERIFY_FAILED_MESSAGE, "the backend's enrolment messages were found");

const CODE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
const SHOWN = CODE.match(/.{4}/g).join("-");  // as the operator's command prints it (app/enrolment.py display)
const buf = (...b) => new Uint8Array(b).buffer;
const dom = (name, message = "x") => new DOMException(message, name);

/** POST /auth/webauthn/registration/options's answer, in py_webauthn's JSON form (app/step_up.py registration_options). */
const OPTIONS = {
  challenge_id: "chal-0001", expires_at: "2026-12-17T10:02:00Z",
  public_key: {
    rp: { id: "localhost", name: "Zoiko Assure" }, user: { id: "QUJD", name: "sa@example.com", displayName: "Zoiko Super Admin" },
    challenge: "AQIDBA", pubKeyCredParams: [{ type: "public-key", alg: -7 }, { type: "public-key", alg: -8 }, { type: "public-key", alg: -257 }],
    timeout: 120000, excludeCredentials: [], authenticatorSelection: { residentKey: "discouraged", userVerification: "required" },
    attestation: "none",
  },
};
/** What navigator.credentials.create() gives (the parts the API is sent). */
const CREDENTIAL = {
  id: "BQYH", rawId: buf(5, 6, 7), type: "public-key", authenticatorAttachment: "cross-platform",
  response: { clientDataJSON: buf(123, 125), attestationObject: buf(0xa0), getTransports: () => ["usb"] },
};
const REGISTERED = { id: "key-1", label: "YubiKey 5C", created_at: "2026-12-17T10:00:30Z" };

/** A fake API and browser prompt that record what they are asked. `answers`: the API's answer (or error) per path;
 *  `prompt`: what the browser's prompt does. */
function fakes({ answers = {}, prompt = async () => CREDENTIAL } = {}) {
  const calls = [];
  const steps = [];
  const deps = {
    post: async (path, json) => {
      calls.push({ path, json });
      const a = answers[path] ?? (path.endsWith("/options") ? OPTIONS : REGISTERED);
      if (a instanceof Error) throw a;
      return a;
    },
    create: async (options) => { calls.push({ prompt: options }); return prompt(options); },
    onStep: (s) => steps.push(s),
  };
  return { deps, calls, steps };
}
/** Runs registerFirstKey; answers [result or error, the step it had reached]. */
async function enrol(input, deps, steps) {
  try {
    return [await registerFirstKey(input, deps), steps.at(-1) ?? null];
  } catch (e) {
    return [e, steps.at(-1) ?? null];
  }
}

/* ---------------------------------------------------------------------------------------------- form validation */
test("validation: a whole code passes however it is typed; spaces, hyphens and case don't matter", () => {
  for (const typed of [CODE, SHOWN, SHOWN.toLowerCase(), ` ${SHOWN.replace(/-/g, " ")} `, SHOWN.replace(/-/g, "\t")]) {
    assert.equal(enrolmentCodeProblem(typed), null, JSON.stringify(typed));
    assert.equal(enrolmentCode(typed), CODE, "and it is sent as the server reads it");
  }
});

test("validation: a missing, short, long or mistyped code says what is wrong, never repeating the code", () => {
  const cases = [
    ["", /^Enter the enrolment code your platform operator gave you\.$/],
    ["  -- - ", /^Enter the enrolment code/],
    [CODE.slice(0, 31), new RegExp(`has ${ENROLMENT_CODE_LENGTH} letters and digits; this has 31\\.$`)],
    [`${SHOWN}-A`, /; this has 33\.$/],
    [`${CODE.slice(0, 31)}0`, /only the letters A to Z and the digits 2 to 7, never 0, 1, 8 or 9/],
    [`${CODE.slice(0, 31)}1`, /never 0, 1, 8 or 9/],
    [`${CODE.slice(0, 31)}8`, /never 0, 1, 8 or 9/],
    [`${CODE.slice(0, 31)}9`, /never 0, 1, 8 or 9/],
    [`${CODE.slice(0, 31)}!`, /only the letters A to Z/],
    [`${CODE.slice(0, 31)}é`, /only the letters A to Z/],
    [`${CODE} ${"-".repeat(40)}`, /longer than an enrolment code/],
  ];
  for (const [typed, want] of cases) {
    const m = enrolmentCodeProblem(typed);
    assert.match(m ?? "", want, JSON.stringify(typed));
    assert.ok(!m.includes(CODE.slice(0, 8)) && !m.toUpperCase().includes(CODE.slice(4, 12)), "the code is never echoed");
  }
  // The message and the button agree: a message exactly when the code is not a whole one (the button waits for one).
  for (const typed of ["", CODE, SHOWN, CODE.slice(1), `${CODE}A`, `${CODE.slice(1)}0`, " ", "abcd efgh"]) {
    assert.equal(enrolmentCodeProblem(typed) === null, enrolmentCode(typed) !== null, JSON.stringify(typed));
  }
});

test("validation: the fields take what the server takes, and the code field shows its problem once left", () => {
  assert.equal(ENROLMENT_CODE_MAX_INPUT, 64);
  assert.equal(KEY_NAME_MAX, 100);
  assert.match(COMPONENT, /<Field label="Enrolment code" required error=\{codeMessage \?\? undefined\}/, "required, with its error linked by the field");
  assert.match(COMPONENT, /const codeMessage = codeRefused \?\? \(codeTouched \? enrolmentCodeProblem\(code\) : null\);/);
  assert.match(COMPONENT, /onBlur=\{\(\) => setCodeTouched\(true\)\}/, "not while first typing: once the field is left");
  assert.match(COMPONENT, /onChange=\{\(e\) => \{ setCode\(e\.target\.value\); setCodeRefused\(null\); \}\}/, "a refusal clears as the code is edited");
  assert.match(COMPONENT, /placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"/);
  assert.match(COMPONENT, /<Field label="Key name" optional hint="Helps you tell your keys apart later, for example “YubiKey 5C”\.">/);
  // The code is typed exactly: no autocorrection, no spelling suggestions, offered as a one-time code.
  for (const a of ['autoComplete="one-time-code"', 'autoCorrect="off"', "spellCheck={false}"]) assert.ok(COMPONENT.includes(a), a);
});

/* ----------------------------------------------------------------------------------------- disabled and loading */
test("disabled and loading: the button waits for a whole code, shows each step, and the form is locked meanwhile", async () => {
  assert.deepEqual(ENROLMENT_BUTTON, {
    idle: "Register a security key", checking: "Checking your enrolment code…",
    waiting: "Waiting for your security key…", saving: "Registering your security key…",
  });
  const { deps, steps } = fakes();
  await registerFirstKey({ code: SHOWN, label: "" }, deps);
  assert.deepEqual(steps, ["checking", "waiting", "saving"], "each step is announced as it begins");
  // The screen: a submit button that is disabled without a whole code and while anything runs, with a spinner meanwhile.
  assert.match(COMPONENT, /<Button ref=\{registerButton\} type="submit" variant="primary" icon=\{KeyRound\} loading=\{phase === "registering"\}\n\s+disabled=\{phase !== "idle" \|\| !enrolment_code\}>\n\s+\{ENROLMENT_BUTTON\[step \?\? "idle"\]\}/);
  assert.equal((FORM.match(/<TextInput /g) ?? []).length, 2);
  assert.equal((FORM.match(/disabled=\{phase !== "idle"\}/g) ?? []).length, 2, "both fields are locked while busy");
  assert.match(COMPONENT, /<Button ref=\{confirmButton\}[^\n]* disabled=\{phase !== "idle"\}>/, "and so is the confirm button");
  assert.match(COMPONENT, /<p role="status" className="sr-only">\{step \? ENROLMENT_BUTTON\[step\] : ""\}<\/p>/, "progress is announced");
  // Duplicate submissions: one exchange at a time, whatever the clicks or Enter presses (a ref, as state lags a render).
  assert.match(COMPONENT, /const run = async \(next: Phase, [^\n]*\) => \{\n\s+if \(running\.current\) return;\n\s+running\.current = true;/);
  assert.match(COMPONENT, /onSubmit=\{\(e\) => \{ e\.preventDefault\(\); void register\(false\); \}\}/);
  // Sign out waits while a key prompt or request runs, and says when it is under way. Found in a real browser: starting
  // again clears the earlier error, the form moves up and Sign out lands under the pointer, so a double click on
  // Register signed the person out while busy was still reported from a passive effect. A layout effect disables it
  // before any further input is handled.
  assert.match(COMPONENT, /useLayoutEffect\(\(\) => \{ onBusy\?\.\(phase !== "idle"\); \}, \[phase, onBusy\]\);/);
  assert.doesNotMatch(COMPONENT, /useEffect\(\(\) => \{ onBusy/);
  assert.match(SHELL, /<StepUpPanel onBusy=\{setBusy\}/);
  assert.match(SHELL,/disabled=\{busy \|\| leaving\} aria-busy=\{leaving \|\| undefined\}\n\s+onClick=\{\(\) => \{ setLeaving\(true\); void logout\(\); \}\}>\n\s+\{leaving \? "Signing out…" : "Sign out"\}/);
});

test("disabled: nothing is sent, and the browser is not asked, without a whole code", async () => {
  for (const code of ["", CODE.slice(1), `${CODE.slice(1)}0`]) {
    const { deps, calls, steps } = fakes();
    const [e] = await enrol({ code, label: "" }, deps, steps);
    assert.ok(e instanceof TypeError, JSON.stringify(code));
    assert.deepEqual(calls, []);
    assert.deepEqual(steps, []);
  }
});

/* ------------------------------------------------------------------------------------------ successful enrolment */
test("success: the code is checked, the browser's own prompt creates the key, and the server verifies and registers it", async () => {
  const { deps, calls } = fakes();
  const key = await registerFirstKey({ code: ` ${SHOWN.toLowerCase()} `, label: "  YubiKey 5C  " }, deps);
  assert.deepEqual(key, REGISTERED, "the server's answer, as it gave it");
  assert.equal(calls.length, 3);
  // 1. The code, as the server reads it, and nothing else.
  assert.deepEqual(calls[0], { path: "/auth/webauthn/registration/options", json: { enrolment_code: CODE } });
  // 2. The browser's prompt, with the server's options as bytes: its challenge, never one made up here.
  const pk = calls[1].prompt.publicKey;
  assert.deepEqual([...pk.challenge], [...b64urlToBytes(OPTIONS.public_key.challenge)]);
  assert.deepEqual([...pk.user.id], [...b64urlToBytes(OPTIONS.public_key.user.id)]);
  assert.deepEqual(pk.rp, OPTIONS.public_key.rp);
  assert.equal(pk.authenticatorSelection.userVerification, "required");
  assert.equal(pk.timeout, 120000);
  // 3. The key's answer for that challenge, the trimmed name and the code: the server verifies it and uses the code up.
  assert.deepEqual(calls[2], {
    path: "/auth/webauthn/registration",
    json: {
      challenge_id: OPTIONS.challenge_id,
      credential: { id: "BQYH", rawId: "BQYH", type: "public-key", response: { clientDataJSON: "e30", attestationObject: "oA", transports: ["usb"] }, authenticatorAttachment: "cross-platform" },
      label: "YubiKey 5C", enrolment_code: CODE,
    },
  });
  // No key name: none is sent (the server stores null).
  const bare = fakes();
  await registerFirstKey({ code: CODE, label: "   " }, bare.deps);
  assert.equal(bare.calls[2].json.label, null);
});

test("success: the screen then asks for the new key to confirm the sign-in, as before", () => {
  // Registered: the form is cleared, the keys are read again (so the confirm step shows), and focus moves to it.
  // enrolFirstKey answers true only once the exchange has finished (or the keys, read again, hold the key: below); on
  // anything else register() stops there, before a word of success. The lost-key form shares what follows.
  assert.match(COMPONENT, /await registerFirstKey\(\{ code, label \}, \{[\s\S]*?\n\s+\}\);\n\s+return true;\n\s+\} catch \(e\) \{/);
  assert.match(COMPONENT, /\} else if \(!\(await enrolFirstKey\(\)\)\) return;\n(?:\s+\/\/[^\n]*\n)*\s+setRegistered\(recovery \? "recovery" : "first"\);\n\s+setRecovering\(false\);\n\s+setLabel\(""\);\n\s+setCode\(""\);\n\s+setCodeTouched\(false\);\n\s+focusAfter\.current = "confirm";\n\s+await load\(\);/);
  assert.equal(COMPONENT.split("return true;").length - 1, 2, "no other way to be told the key is registered");
  assert.equal((COMPONENT.match(/setRegistered\((?!null\))/g) ?? []).length, 1, "and success is said in that one place");
  assert.match(COMPONENT, /\{registered && !problem && \(\n\s+<Alert tone="verified" live="polite">\n\s+\{registered === "recovery"\n\s+\? "[^"]*"\n\s+: "Security key registered\. Now use it to confirm\."\}\n\s+<\/Alert>\n\s+\)\}/);
  assert.match(COMPONENT, /<Button ref=\{confirmButton\} variant="primary" icon=\{KeyRound\} onClick=\{\(\) => void confirm\(\)\}/);
});

/* ---------------------------------------------------------------------------------------- WebAuthn cancellation */
test("cancellation: a closed or timed-out prompt registers nothing and reads as nothing changed, never as success", async () => {
  for (const prompt of [async () => { throw dom("NotAllowedError"); }, async () => { throw dom("AbortError"); },
    async () => { throw dom("TimeoutError"); }, async () => null]) {
    const { deps, calls, steps } = fakes({ prompt });
    const [e, step] = await enrol({ code: CODE, label: "" }, deps, steps);
    assert.ok(e instanceof DOMException, "it fails");
    assert.equal(step, "waiting");
    assert.ok(!calls.some((c) => c.path === "/auth/webauthn/registration"), "the registration is never sent");
    const f = enrolmentFailure(e, step);
    assert.match(f.message, /closed or timed out before your key was registered\. Nothing was registered; have your key ready, then try again\./);
    assert.deepEqual([f.field, f.recheck], [false, false]);
  }
});

test("cancellation: the browser's other refusals are put in words, never in its technical ones", async () => {
  const at = (e) => enrolmentFailure(e, "waiting").message;
  assert.match(at(dom("InvalidStateError")), /already registered to your account/);
  assert.match(at(dom("SecurityError")), /localhost:5173, not 127\.0\.0\.1/);
  assert.match(at(dom("NotSupportedError")), /ES256, EdDSA or RS256/);
  const technical = "The operation either timed out or was not allowed. See: https://www.w3.org/TR/webauthn-2/#sctn-privacy-considerations-client.";
  const unknown = at(dom("UnknownError", technical));
  assert.equal(unknown, "Your browser could not use the security key (UnknownError). Nothing was registered; try again, or use another key.");
  assert.doesNotMatch(at(new TypeError("Cannot read properties of undefined (reading 'attestationObject')")), /Cannot read|attestationObject/);
  // Outside the prompt, an error that is neither the API's nor a known browser refusal is never shown in its own words;
  // during the registration itself its outcome is unknown, so the keys are read again.
  for (const step of [null, "checking", "saving"]) {
    const f = enrolmentFailure(dom("UnknownError", technical), step);
    assert.equal(f.message, "Something went wrong on this page. Try again; if it keeps happening, reload the page.", String(step));
    assert.equal(f.recheck, step === "saving");
  }
});

/* ---------------------------------------------------------------------------------------------------- API errors */
test("API errors: an expired, used or wrong code is shown with the field, in the server's words, and stops there", async () => {
  const refused = new ApiError(400, { error: "ENROLMENT_CODE_INVALID", message: CODE_INVALID_MESSAGE }, undefined, "POST");
  const { deps, calls, steps } = fakes({ answers: { "/auth/webauthn/registration/options": refused } });
  const [e, step] = await enrol({ code: CODE, label: "" }, deps, steps);
  assert.equal(e, refused);
  assert.equal(calls.length, 1, "the browser is never asked for a key");
  const f = enrolmentFailure(e, step);
  assert.ok(f.message.startsWith(CODE_INVALID_MESSAGE), f.message);
  assert.match(f.message, /ask your platform operator for a new one\.$/);
  assert.deepEqual([f.field, f.recheck], [true, false]);
  // The same when the code ran out (or was used) while the key was being touched: the registration refuses it.
  const late = fakes({ answers: { "/auth/webauthn/registration": refused } });
  const [e2, step2] = await enrol({ code: CODE, label: "" }, late.deps, late.steps);
  assert.equal(step2, "saving");
  assert.deepEqual([enrolmentFailure(e2, step2).field, enrolmentFailure(e2, step2).recheck], [true, true], "shown on the field once the keys, read again, hold none");
  // And the screen: the message goes to the field, which takes focus.
  assert.match(COMPONENT, /if \(f\.field\) \{\n\s+setCodeRefused\(f\.message\);\n\s+focusAfter\.current = "code";/);
});

test("API errors: no answer to the code check registered nothing; the code is still good, so try again", async () => {
  for (const [error, want] of [
    [new ApiError(0, null, undefined, "POST", "network"), /Couldn't reach the Zoiko Assure server\. Check your connection and try again\./],
    [new ApiError(0, null, undefined, "POST", "timeout"), /took too long to answer\. Try again in a moment\./],
    [new ApiError(503, null, undefined, "POST"), /temporarily unavailable \(HTTP 503\)\. Try again shortly/],
    [new ApiError(429, null, undefined, "POST"), /Too many requests/],
  ]) {
    const { deps, steps } = fakes({ answers: { "/auth/webauthn/registration/options": error } });
    const [e, step] = await enrol({ code: CODE, label: "" }, deps, steps);
    const f = enrolmentFailure(e, step);
    assert.ok(f.message.startsWith("Nothing was registered, and your enrolment code was not used. "), f.message);
    assert.match(f.message, want);
    assert.doesNotMatch(f.message, /isn't known whether/, "the check changes nothing, so its outcome is not in doubt");
    assert.deepEqual([f.field, f.recheck], [false, false]);
  }
});

test("API errors: once the registration is sent, no error decides the outcome: the keys are read again first", async () => {
  const lost = new ApiError(0, null, undefined, "POST", "network");
  const { deps, steps } = fakes({ answers: { "/auth/webauthn/registration": lost } });
  const [e, step] = await enrol({ code: CODE, label: "" }, deps, steps);
  assert.equal(step, "saving");
  // Every failure of the registration itself re-reads the keys; none before it does (nothing can have been registered).
  const failures = [lost, new ApiError(0, null, undefined, "POST", "timeout"), new ApiError(500, { error: "INTERNAL" }, undefined, "POST"),
    new ApiError(400, { error: "ENROLMENT_FAILED", message: VERIFY_FAILED_MESSAGE }, undefined, "POST"),
    new ApiError(400, { error: "ENROLMENT_CODE_INVALID", message: CODE_INVALID_MESSAGE }, undefined, "POST"),
    new ApiError(409, { error: "CREDENTIAL_ALREADY_REGISTERED", message: "x" }, undefined, "POST"), new TypeError("x")];
  for (const f of failures) {
    assert.equal(enrolmentFailure(f, "saving").recheck, true, String(f.detail?.error ?? f.noAnswer ?? f.name));
    for (const before of [null, "checking", "waiting"]) assert.equal(enrolmentFailure(f, before).recheck, false, before);
  }
  // Its message is for when the keys hold none: then nothing was registered (the code is used with the key, together).
  assert.equal(enrolmentFailure(e, step).message, "Nothing was registered, and your enrolment code was not used. Couldn't reach the Zoiko Assure server. Check your connection and try again.");
  assert.match(STEP_UP_PY, /code_row\.used_at, code_row\.used_session_id, code_row\.used_credential_id = now, sid, row\.id/);
  // The screen: a key there now is this one (the account had none), and it says so; if the keys cannot be read, the
  // outcome is said to be unknown, whatever the error said.
  assert.match(COMPONENT, /if \(f\.recheck\) \{\n\s+const s = await load\(\);\n\s+if \(s && s\.credentials\.length > 0\) return true;[^\n]*\n\s+if \(!s\) \{ setProblem\(ENROLMENT_OUTCOME_UNKNOWN\); return false; \}\n\s+\}/);
  assert.equal(ENROLMENT_OUTCOME_UNKNOWN, "It isn't known whether your security key was registered, because your keys could not be read again. Check them again before you register a key.");
});

test("API errors: a registration sent again after its answer was lost is refused, and the keys still decide", () => {
  // Found in a real browser: the answer to a registration the server had made was lost, Chrome sent the same request
  // again by itself, and the copy was refused. The server takes the challenge before anything else, so a copy is refused
  // as ENROLMENT_FAILED (its challenge used), which on its own would wrongly read "nothing was registered".
  const register = STEP_UP_PY.slice(STEP_UP_PY.indexOf('@router.post("/webauthn/registration", status_code=201)'), STEP_UP_PY.indexOf('@router.post("/step-up/options")'));
  const take = register.indexOf('ch = _take_challenge(ctx, body.challenge_id, "REGISTER", sid, failed, error)');
  assert.ok(take > 0 && take < register.indexOf("take_code("), "the challenge is taken before the code is read");
  assert.match(STEP_UP_PY, /if ch\.used_at is not None:\n\s+raise _failed\(ctx, action, "CHALLENGE_ALREADY_USED", error=error\)/);
  const resent = new ApiError(400, { error: "ENROLMENT_FAILED", message: VERIFY_FAILED_MESSAGE }, undefined, "POST");
  assert.equal(enrolmentFailure(resent, "saving").recheck, true, "so the keys are read again before it is believed");
});

test("API errors: a key answer the server refuses, or a key already in use, is said plainly and can be retried", () => {
  const failed = new ApiError(400, { error: "ENROLMENT_FAILED", message: VERIFY_FAILED_MESSAGE }, undefined, "POST");
  const f = enrolmentFailure(failed, "saving");
  assert.ok(f.message.startsWith(VERIFY_FAILED_MESSAGE));
  assert.match(f.message, /Nothing was registered, and your enrolment code was not used, so you can try again\.$/);
  assert.deepEqual([f.field, f.recheck], [false, true]);
  // The server answers these, so the wording above holds: nothing is added, and the code is used only on success.
  assert.match(STEP_UP_PY, /raise _failed\(ctx, failed, "INVALID_ATTESTATION", error=error\) from None/);
  assert.ok(STEP_UP_PY.indexOf("code_row.used_at, code_row.used_session_id") > STEP_UP_PY.indexOf('"INVALID_ATTESTATION"'));
  const taken = new ApiError(409, { error: "CREDENTIAL_ALREADY_REGISTERED", message: "This security key is already registered." }, undefined, "POST");
  assert.deepEqual(enrolmentFailure(taken, "saving"), { message: "This security key is already registered. (CREDENTIAL_ALREADY_REGISTERED) Use a different security key.", field: false, recheck: true });
});

test("API errors: a server fault's internal details never reach the screen", () => {
  const leak = new ApiError(500, { error: "DB_ERROR", message: "psycopg.OperationalError: connection to server at 10.0.0.5 failed" }, undefined, "POST");
  for (const step of ["checking", "saving"]) {
    const m = enrolmentFailure(leak, step).message;
    assert.doesNotMatch(m, /psycopg|10\.0\.0\.5|OperationalError/, step);
    assert.match(m, /HTTP 500/);
  }
});

/* ---------------------------------------------------------------------------------------------- what is exposed */
test("secrets: no message carries the code, the challenge or the credential, and nothing is written to the console", async () => {
  const errors = [
    new ApiError(400, { error: "ENROLMENT_CODE_INVALID", message: CODE_INVALID_MESSAGE }, undefined, "POST"),
    new ApiError(0, null, undefined, "POST", "network"), dom("NotAllowedError"), dom("UnknownError", OPTIONS.challenge_id),
    new ApiError(400, { error: "ENROLMENT_FAILED", message: VERIFY_FAILED_MESSAGE }, undefined, "POST"),
  ];
  for (const e of errors) {
    for (const step of [null, "checking", "waiting", "saving"]) {
      const m = enrolmentFailure(e, step).message;
      for (const secret of [CODE, SHOWN, OPTIONS.challenge_id, OPTIONS.public_key.challenge, "BQYH"]) assert.ok(!m.includes(secret), `${m} / ${secret}`);
    }
  }
  for (const [name, text] of [["components/StepUp.tsx", COMPONENT], ["lib/keyEnrolment.ts", MODULE]]) {
    assert.doesNotMatch(text, /\bconsole\./, `${name} logs nothing`);
  }
});

test("browser support: without WebAuthn the screen says so instead of offering a key prompt", () => {
  // Only the local-development pause comes before it, and that offers no key prompt either.
  assert.match(COMPONENT, /\n\s+\{status\?\.paused \? \([\s\S]*?\n\s+\) : !supported \? \(\n\s+<Alert tone="critical" title="This browser cannot use security keys">/);
  const paused = COMPONENT.slice(COMPONENT.indexOf("{status?.paused ? ("), COMPONENT.indexOf(") : !supported ? ("));
  assert.doesNotMatch(paused, /<Button|<button|<form|onClick|onSubmit/);
  assert.match(COMPONENT, /useEffect\(\(\) => \{ setSupported\(webauthnAvailable\(typeof window === "undefined" \? undefined : window\)\); \}, \[\]\);/);
});
