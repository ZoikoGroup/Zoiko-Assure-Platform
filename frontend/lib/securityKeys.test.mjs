// T9: managing a Super Admin's own security keys (list, add a further key, revoke one). No test framework is installed in
// this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From
// frontend/:
//     node --test lib/securityKeys.test.mjs
// The rules are run as the app runs them (lib/securityKeys.ts, with lib/webauthn.ts, lib/actionConfirmation.ts and
// lib/errors.ts); the backend (app/step_up.py, app/security.py, the read matrix) is read, never changed, to pin the
// contract those rules assume; and the .tsx screens, which Node cannot run, are read to pin that they use these rules,
// these calls and nothing of their own. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

// lib/securityKeys.ts imports its neighbours as the app does ("./webauthn"); Node needs the extension.
registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const S = await import("./securityKeys.ts");
const { ApiError, temporaryFailure } = await import("./errors.ts");
const { UNNAMED_KEY, keyLabel, keysToUse } = await import("./webauthn.ts");
const { expiredText } = await import("./actionConfirmation.ts");
const { REASON_MAX: RECOVERY_REASON_MAX, REASON_MIN: RECOVERY_REASON_MIN } = await import("./keyRecovery.ts");

const fe = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const be = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const STEP_UP = be("app/step_up.py");
const SECURITY = be("app/security.py");
const MATRIX = JSON.parse(be("tests/read_authorization_matrix.json")).matrix;
const SCREEN = fe("components/SecurityKeys.tsx");
const USERS = fe("components/PlatformUsers.tsx");
const STEP_UP_TSX = fe("components/StepUp.tsx");
const RECOVERY_TSX = fe("components/KeyRecovery.tsx");
/** Source without its comments: what runs and what is shown. */
const code = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");

/** The source of a top-level Python block starting at `marker` (as in webauthn.test.mjs). */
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
/** The source of a top-level TypeScript function, up to its closing brace at the start of a line. */
function fn(src, name) {
  const at = src.search(new RegExp(`\\n(?:export )?(?:async )?function ${name}[(<]`));
  assert.ok(at >= 0, `function ${name} not found`);
  return src.slice(at, src.indexOf("\n}\n", at) + 2);
}
const ordered = (src, parts, what) => {
  let at = -1;
  for (const p of parts) {
    const next = src.indexOf(p, at + 1);
    assert.ok(next > at, `${what}: "${p}" missing or out of order`);
    at = next;
  }
};
const fieldsOf = (marker) => [...block(STEP_UP, marker).matchAll(/^\s+(\w+): /gm)].map((m) => m[1]);

const ROUTE = {
  list: '@router.get("/step-up")',
  options: '@router.post("/webauthn/registration/options")',
  register: '@router.post("/webauthn/registration", status_code=201)',
  revocationOptions: '@router.post("/webauthn/credentials/{key_id}/revocation/options")',
  revoke: '@router.post("/webauthn/credentials/{key_id}/revoke")',
};
const ADD = fn(SCREEN, "AddSecurityKey");
const REVOKE = fn(SCREEN, "RevokeSecurityKey");
const SECTION = fn(SCREEN, "SecurityKeys");
const ROW = fn(SCREEN, "KeyRow");
const HOOK = fn(SCREEN, "useSecurityKeys");
/** The part of a dialog's handler that runs when something fails. */
const failure = (handler) => handler.slice(handler.indexOf("} catch (err) {"), handler.indexOf("} finally {"));

// Keys as GET /auth/step-up lists them: a record ID the person never sees, the name they gave it, when.
const IDS = ["5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e2f", "9a8b7c6d-5e4f-4a3b-9c2d-1e0f2a3b4c5d"];
const key = (i, label, o = {}) => ({ id: IDS[i], label, created_at: "2026-12-01T09:00:00Z", last_used_at: null, ...o });
const refusal = (status, error) => new ApiError(status, { error, message: "server text for the audit trail" }, undefined, "POST");
const dom = (name) => Object.assign(new Error("raw browser text: credential 5f0c1d2e rejected"), { name });
const challenge = (id, publicKey) => ({ challenge_id: id, expires_at: "2026-12-16T10:02:00Z", public_key: publicKey });
const REQUEST_PK = { challenge: "Y2hhbGxlbmdl", timeout: 120000, rpId: "localhost", allowCredentials: [{ type: "public-key", id: "a2V5" }], userVerification: "required" };
const CREATE_PK = {
  rp: { id: "localhost", name: "Zoiko Assure" }, user: { id: "dXNlcg", name: "sa@zoiko.example", displayName: "Super Admin" },
  challenge: "bmV3", pubKeyCredParams: [{ type: "public-key", alg: -7 }], timeout: 120000, excludeCredentials: [{ type: "public-key", id: "a2V5" }],
};

/* ---------------------------------------------------------------------------------------------- the contract */
test("the backend contract: the key routes, their guards, bodies and answers are the ones these screens use", () => {
  // The calls.
  assert.equal(S.KEYS, "/auth/step-up");
  assert.equal(S.REGISTRATION_OPTIONS, "/auth/webauthn/registration/options");
  assert.equal(S.REGISTRATION, "/auth/webauthn/registration");
  assert.equal(S.revocationPath(IDS[0], "revocation/options"), `/auth/webauthn/credentials/${IDS[0]}/revocation/options`);
  assert.equal(S.revocationPath("a/b c", "revoke"), "/auth/webauthn/credentials/a%2Fb%20c/revoke", "the ID is one path segment");
  for (const marker of Object.values(ROUTE)) block(STEP_UP, marker);
  assert.match(STEP_UP, /^router = APIRouter\(prefix="\/auth"\)$/m);
  // The list: any signed-in principal, about itself; only its own keys that still work; nothing about anyone else's.
  assert.match(block(STEP_UP, ROUTE.list), /def step_up_status\(ctx: Ctx = Depends\(SIGNED_IN\)\):/);
  assert.match(block(STEP_UP, ROUTE.list), /keys = \[\{"id": c\.id, "label": c\.label, "created_at": c\.created_at, "last_used_at": c\.last_used_at\}\n\s+for c in _credentials\(ctx\)\]/);
  assert.match(block(STEP_UP, ROUTE.list), /\n    available = ctx\.actor\.tenant_id is None and ctx\.actor\.actor_type == "HUMAN"\n/);
  assert.match(block(STEP_UP, ROUTE.list), /return utc_instants\(\{"credentials": keys, \*\*out, "available": available\}\)/);
  assert.match(block(STEP_UP, "def _credentials("), /AuthWebauthnCredential\.actor_id == ctx\.actor\.actor_id, AuthWebauthnCredential\.revoked_at\.is_\(None\)\)/);
  assert.ok(MATRIX.SUPER_ADMIN.includes("step_up.step_up_status"), "the Super Admin is served the list");
  // The writes: the platform's own human principals, acting on themselves; each takes its own key confirmation, so no
  // per-action confirmation (X-Step-Up) is asked on top (authorize(step_up=...) is not used).
  // The local-development MFA pause wraps the guard: the guard is applied first, and the pause can then only refuse.
  assert.match(STEP_UP, /^PLATFORM_SELF = _unless_paused\(authenticated\(human=True, platform=True\)\)$/m);
  assert.match(block(STEP_UP, "def _unless_paused("), /def paused_guard\(ctx: Ctx = Depends\(guard\)\) -> Ctx:\n\s+if mfa_pause\.paused\(\):\n\s+raise HTTPException\(409, mfa_pause\.MFA_PAUSED\)\n\s+return ctx\n/);
  assert.match(block(STEP_UP, ROUTE.options), /ctx: Ctx = Depends\(PLATFORM_SELF\)\):/);
  assert.match(block(STEP_UP, ROUTE.register), /def register\(body: RegistrationIn, ctx: Ctx = Depends\(PLATFORM_SELF\)\):/);
  assert.match(block(STEP_UP, ROUTE.revocationOptions), /def key_revocation_options\(key_id: str, ctx: Ctx = Depends\(PLATFORM_SELF\)\):/);
  assert.match(block(STEP_UP, ROUTE.revoke), /def revoke_key\(key_id: str, body: ReasonedAssertionIn, ctx: Ctx = Depends\(PLATFORM_SELF\)\):/);
  assert.match(block(SECURITY, "def authenticated("), /req = Requirement\(\(\), human=human, platform=platform, self_service=True\)/);
  // Adding works in a session not yet confirmed with a key too; revoking needs a confirmed one.
  const setup = block(SECURITY, "MFA_SETUP_ROUTES = frozenset(");
  for (const r of ["POST /api/auth/webauthn/registration/options", "POST /api/auth/webauthn/registration", "GET /api/auth/step-up"]) assert.ok(setup.includes(`"${r}"`), r);
  assert.doesNotMatch(setup, /credentials/);
  // The bodies.
  assert.deepEqual(fieldsOf("class RegistrationIn("), ["challenge_id", "credential", "label", "enrolment_code", "authorisation"]);
  assert.deepEqual(fieldsOf("class AssertionIn("), ["challenge_id", "credential"]);
  assert.deepEqual(fieldsOf("class ReasonedAssertionIn("), ["reason"]);
  assert.match(block(STEP_UP, "class ReasonedAssertionIn("), /^class ReasonedAssertionIn\(AssertionIn\):/);
  assert.match(block(STEP_UP, "class ReasonedAssertionIn("), /reason: str = Field\(min_length=3, max_length=500\)/);
  assert.match(block(STEP_UP, "class RegistrationIn("), /label: str \| None = Field\(default=None, max_length=100\)/);
  assert.equal(S.LABEL_MAX, 100);
  assert.equal(S.REASON_MAX, 500);
  assert.deepEqual([RECOVERY_REASON_MIN, RECOVERY_REASON_MAX], [3, 500], "one reason rule: ReasonIn and ReasonedAssertionIn alike");
  // The answers.
  assert.match(block(STEP_UP, ROUTE.register), /return utc_instants\(\{"id": row\.id, "label": row\.label, "created_at": row\.created_at\}\)/);
  assert.match(block(STEP_UP, ROUTE.revoke), /return utc_instants\(\{"id": target\.id, "revoked_at": now, "sessions_ended": ended\}\)/);
  // Every refusal worded here is one these routes send.
  const sent = {
    ENROLMENT_FAILED: /failed, error = "auth\.mfa_enrolment_failed", "ENROLMENT_FAILED"/.test(block(STEP_UP, ROUTE.register)),
    KEY_REVOCATION_FAILED: /failed, error = "auth\.mfa_revocation_failed", "KEY_REVOCATION_FAILED"/.test(block(STEP_UP, ROUTE.revoke)),
    MFA_REQUIRED: SECURITY.includes('MFA_REQUIRED = {"error": "MFA_REQUIRED"'),
  };
  for (const c of Object.keys(S.KEY_ERRORS)) {
    assert.ok(sent[c] ?? STEP_UP.includes(`"error": "${c}"`), `${c} is sent by the backend`);
  }
});

/* -------------------------------------------------------------------------------------------- 1. the list */
test("1. the list: each of your own keys by the name you gave it, when registered and last used; never an ID", () => {
  const answer = { credentials: [key(0, "Office YubiKey", { last_used_at: "2026-12-15T08:12:00Z" }), key(1, null)], step_up_at: null,
    fresh_until: null, fresh: false, max_age_seconds: 300, available: true };
  assert.deepEqual(S.keyList(answer), { available: true, keys: [
    { id: IDS[0], label: "Office YubiKey", created_at: "2026-12-01T09:00:00Z", last_used_at: "2026-12-15T08:12:00Z" },
    { id: IDS[1], label: null, created_at: "2026-12-01T09:00:00Z", last_used_at: null },
  ] });
  // Each key once; an entry with no record ID names nothing and cannot be acted on, so it is left out; nothing is made up.
  const messy = S.keyList({ available: true, credentials: [key(0, "A"), key(0, "A again"), { label: "no id" }, null, "x", { id: "" }, { id: IDS[1] }] });
  assert.deepEqual(messy.keys.map((k) => [k.id, k.label, k.created_at, k.last_used_at]), [[IDS[0], "A", "2026-12-01T09:00:00Z", null], [IDS[1], null, null, null]]);
  // A name is the one the person gave (keyLabel), else a neutral one, said to be no name of theirs.
  assert.equal(keyLabel("  Office \n YubiKey "), "Office YubiKey");
  assert.equal(keyLabel(null), UNNAMED_KEY);
  for (const label of [null, "", "   ", "\u0000\n"]) assert.equal(S.isUnnamed(label), true, JSON.stringify(label));
  assert.equal(S.isUnnamed("YubiKey"), false);
  // The rows: name, registered, last used; Revoke named by the key's name and registration, never its ID.
  ordered(ROW, ["const name = keyLabel(k.label);", "const registered = fmtDate(k.created_at, true);", "{name}{isUnnamed(k.label) &&",
    "(no name given)", "Registered {registered} · {lastUsed(k)}", "aria-label={`Revoke ${name}, registered ${registered}`}"], "the row");
  assert.ok(SCREEN.includes('const lastUsed = (k: SecurityKey) => (k.last_used_at ? `Last used ${fmtDate(k.last_used_at, true)}` : "Not used since it was registered");'));
  // last_used_at is set when a key answers a confirmation, never at registration, so "not used since" is what null means.
  assert.match(block(STEP_UP, "def _check_assertion("), /key\.sign_count, key\.last_used_at = v\.new_sign_count, _now\(\)/);
  assert.doesNotMatch(block(STEP_UP, ROUTE.register), /last_used_at/);
  // No record ID or credential ID is ever shown: a key's ID is used only as React's key and in the revocation routes.
  let rest = code(SCREEN);
  for (const allowed of ["key={k.id}", 'revocationPath(target.id, "revocation/options")', 'revocationPath(target.id, "revoke")',
    "otherKeys(keys, target.id)", "sessionsEnded(answer, target.id)"]) rest = rest.split(allowed).join("");
  assert.doesNotMatch(rest, /\.id\b|rawId|credential_id|font-mono|\{(credential|assertion|got|created|answer|o)[.}]/);
  assert.doesNotMatch(code(SCREEN), /console\.|localStorage|sessionStorage/);
  // Only your own keys, said so; the section has its own address on Your Access, between your account and your sessions.
  ordered(SECTION, ['<div id="security-keys" className="scroll-mt-24">', '<RegistrySection title="Your security keys"',
    "Nobody else&apos;s keys are listed here.", '<ul aria-label="Your security keys"'], "the section");
  ordered(USERS, ['const securityKeys = useSecurityKeys({ enabled: wanted("access") });', "<YourAccess onRefreshed={() => Promise.all([sessions.reload(), securityKeys.reload(), recovery.reload()])} />",
    "<SecurityKeys keys={securityKeys} onSessionsChanged={() => { void sessions.reload(); }} />", "<YourSessions sessions={sessions} />",
    "<KeyRecoveryRequests recovery={recovery} />"], "Your Access");
});

/* ------------------------------------------------------------------------------------------- 2. the empty state */
test("2. the empty state: no key is said plainly, and nothing that cannot work is offered", () => {
  assert.deepEqual(S.keyList({ credentials: [], available: true }), { keys: [], available: true });
  ordered(SECTION, [") : own.length === 0 ? (", '<EmptyState compact icon={KeyRound} title="No security keys registered"',
    "Your first key is registered when you sign in, with the one-time enrolment code your platform operator gives you."], "empty");
  // Adding needs a key already registered: with none, the server asks for an enrolment code instead, so it is not offered.
  assert.match(block(STEP_UP, ROUTE.options), /elif not existing:\n\s+raise ctx\.deny\("ENROLMENT_CODE_REQUIRED"/);
  assert.ok(SECTION.includes("{list?.available && own.length > 0 && ("), "Add is offered only with a key to confirm it");
  // An account that does not use security keys is told so.
  assert.deepEqual(S.keyList({ credentials: [], available: false }), { keys: [], available: false });
  ordered(SECTION, [") : !list.available ? (", "Security keys are used by Zoiko platform staff accounts only"], "not available");
});

/* ------------------------------------------------------------------------------------- 3. loading and failure */
test("3. loading and failure: a placeholder while reading; a failed or unreadable read shows an error and a retry, never an old list", () => {
  for (const bad of [null, "keys", [], {}, { credentials: "x", available: true }, { credentials: [], available: "yes" }, { credentials: [] }]) {
    assert.equal(S.keyList(bad), null, JSON.stringify(bad));
  }
  ordered(HOOK, ["const mine = ++seq.current;", "const list = keyList(await api<unknown>(KEYS, fresh ? { fresh: true } : undefined));",
    'if (!list) throw new ApiError(0, null, undefined, "GET", "malformed");',
    "if (mine === seq.current) setState({ data: { list, readAt: new Date().toISOString() }, error: null, loading: false });",
    "} catch (e) {", "if (mine === seq.current) setState({ data: null, error: e, loading: false });"], "the read");
  assert.ok(HOOK.includes("const reload = useCallback(() => load(true), [load]);"), "a reload reaches the server itself");
  ordered(SECTION, ["{keys.loading && !keys.data ? (", '<div role="status" aria-label="Loading your security keys"', ") : !list ? (",
    '<ErrorState compact error={keys.error} title="Your security keys could not be loaded" onRetry={() => void keys.reload()} />'], "states");
  assert.ok(SECTION.includes('<Button size="sm" variant="secondary" icon={RotateCw} loading={keys.loading} onClick={() => void keys.reload()}>'));
});

/* ------------------------------------------------------------------------------------- 4. adding a second key */
test("4. adding a key: one you already have confirms it, then the new key is registered, through the server's two calls", () => {
  // The server answers a further key's options with the confirmation it requires (ADD_KEY), and registers only with it.
  assert.match(block(STEP_UP, ROUTE.options), /if existing and not code:\n\s+out\["authorisation"\] = _authorisation\(ctx, sid, "ADD_KEY", existing\)/);
  ordered(block(STEP_UP, ROUTE.register), ["elif body.authorisation is None:", 'raise _failed(ctx, failed, "KEY_AUTHORISATION_REQUIRED", status=403, **KEY_AUTHORISATION_REQUIRED)',
    'ach = _take_challenge(ctx, body.authorisation.challenge_id, "ADD_KEY", sid, failed, error)',
    "authoriser = _verify_assertion(ctx, ach, body.authorisation.credential, failed=failed, error=error)"], "register");
  // The options as the page takes them: both challenges, or nothing is asked of the browser.
  const answer = { ...challenge("reg-1", CREATE_PK), authorisation: challenge("add-1", REQUEST_PK) };
  const o = S.addKeyOptions(answer);
  assert.equal(o.register.challenge_id, "reg-1");
  assert.equal(o.confirm.challenge_id, "add-1");
  assert.equal(o.confirm.public_key, REQUEST_PK);
  for (const [bad, why] of [[challenge("reg-1", CREATE_PK), "no authorisation"], [{ ...answer, authorisation: { challenge_id: "add-1" } }, "authorisation without options"],
    [{ ...answer, challenge_id: "" }, "no challenge"], [{ ...answer, public_key: { challenge: "x" } }, "not creation options"], [null, "nothing"]]) {
    assert.equal(S.addKeyOptions(bad), null, why);
  }
  // The registration's body: exactly RegistrationIn's fields for a further key, the name trimmed, no enrolment code.
  const body = S.addKeyBody(o, { id: "new" }, { id: "old" }, "  Spare key  ");
  assert.deepEqual(body, { challenge_id: "reg-1", credential: { id: "new" }, label: "Spare key", authorisation: { challenge_id: "add-1", credential: { id: "old" } } });
  assert.equal(S.addKeyBody(o, {}, {}, "   ").label, null);
  for (const k of Object.keys(body)) assert.ok(fieldsOf("class RegistrationIn(").includes(k), k);
  assert.deepEqual(Object.keys(body.authorisation), fieldsOf("class AssertionIn("));
  // The dialog: the options, a key already registered (get), the new key (create), then the registration with both.
  ordered(ADD, [
    "if (running.current) return;",
    "running.current = true;",
    "const o = addKeyOptions(await api<unknown>(REGISTRATION_OPTIONS, { method: \"POST\" }));",
    "if (!o) { setProblem(OPTIONS_UNUSABLE); return; }",
    "expiry = AbortSignal.timeout(Math.min(confirmationWindowMs(o.register.public_key), confirmationWindowMs(o.confirm.public_key)));",
    'at = "current";',
    "await navigator.credentials.get({ publicKey: requestOptions(o.confirm.public_key), signal: expiry });",
    "const assertion = assertionJSON(",
    'at = "new";',
    "await navigator.credentials.create({ publicKey: creationOptions(o.register.public_key), signal: expiry });",
    "const credential = registrationJSON(",
    'at = "saving";',
    "await api<unknown>(REGISTRATION, { method: \"POST\", json: addKeyBody(o, credential, assertion, label) });",
    "onChanged();",
    "onAdded(addedText(",
  ], "adding");
  assert.doesNotMatch(ADD, /enrolment_code|\/auth\/step-up/, "no enrolment code, and no step-up stands in for the confirmation");
  // The shared WebAuthn helpers, nothing of its own; the dialog stays open while an attempt runs.
  assert.doesNotMatch(code(SCREEN), /btoa|atob|fromCharCode|new Uint8Array/);
  assert.ok(ADD.includes("const close = () => { if (!busy) onClose(); };"));
  assert.ok(ADD.includes('<Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>'));
  assert.ok(ADD.includes("<TextInput id={labelId} value={label} maxLength={LABEL_MAX}"));
  // Before anything is asked: which key confirms it (by name), then the new one.
  assert.ok(ADD.includes("to confirm it is you: {keysToUse(keys)}."));
  assert.equal(keysToUse([key(0, "Office YubiKey")]), "Office YubiKey");
  assert.ok(!keysToUse([key(0, "A"), key(1, null)]).includes(IDS[0]));
});

/* ------------------------------------------------------------------ 5. adding: cancelled, timed out or refused */
test("5. adding: a cancelled, timed-out or refused key, or a refused registration, is said so and registers nothing", () => {
  // The browser's prompts, step by step, never in the browser's own words.
  for (const name of ["NotAllowedError", "AbortError", "TimeoutError"]) {
    assert.equal(S.addPromptProblem(dom(name), "current"), S.ADD_CURRENT_PROMPT_ENDED, name);
    assert.equal(S.addPromptProblem(dom(name), "new"), S.ADD_NEW_PROMPT_ENDED, name);
  }
  assert.equal(S.addPromptProblem(dom("InvalidStateError"), "new"), S.ADD_KEY_ALREADY_REGISTERED, "the new key is one already registered");
  assert.match(S.addPromptProblem(dom("SecurityError"), "current"), /localhost:5173, not 127\.0\.0\.1/);
  assert.match(S.addPromptProblem(dom("NotSupportedError"), "new"), /ES256, EdDSA or RS256/);
  assert.equal(S.addPromptProblem(dom("UnknownError"), "new"), S.KEY_UNUSABLE);
  for (const text of [S.ADD_CURRENT_PROMPT_ENDED, S.ADD_NEW_PROMPT_ENDED, S.ADD_KEY_ALREADY_REGISTERED, S.KEY_UNUSABLE]) {
    assert.ok(!text.includes("raw browser text") && /nothing|can't be added/.test(text), text);
  }
  // The registration options' exclusion list is the server's: a key already registered is refused by the browser itself.
  assert.match(block(STEP_UP, ROUTE.options), /exclude_credentials=\[PublicKeyCredentialDescriptor\(id=base64url_to_bytes\(c\.credential_id\)\)\n\s+for c in existing\]/);
  // The server's refusals, in the application's words; the server's own text is never shown.
  for (const c of ["ENROLMENT_FAILED", "CREDENTIAL_ALREADY_REGISTERED", "KEY_AUTHORISATION_REQUIRED", "ENROLMENT_CODE_REQUIRED", "SESSION_REQUIRED"]) {
    const text = S.keyErrorText(refusal(c === "CREDENTIAL_ALREADY_REGISTERED" ? 409 : c === "ENROLMENT_FAILED" ? 400 : 403, c));
    assert.equal(text, S.KEY_ERRORS[c], c);
    assert.ok(!text.includes("server text") && /no key was registered|not added|can't be added|nothing was changed/.test(text), c);
  }
  assert.equal(S.keyErrorText(refusal(409, "SOMETHING_ELSE")), null);
  assert.equal(S.keyErrorText(new ApiError(0, null, undefined, "POST", "network")), null);
  assert.equal(S.keyErrorText(null), null);
  // The dialog's failures: the expiry by the server's stated lifetime, the prompt, the first call, the registration.
  ordered(failure(ADD), [
    'if (at === "current" || at === "new") {', "setProblem(expiry?.aborted ? expiredText(stated) : addPromptProblem(err, at));",
    '} else if (at === "saving" && temporaryFailure(err)) {', "setProblem(ADD_OUTCOME_UNKNOWN);",
    '} else if (at === "options" && temporaryFailure(err)) {', "setProblem(ADD_NOT_STARTED);",
    "setProblem(keyErrorText(err) ?? errText(err));",
  ], "add failures");
  assert.doesNotMatch(failure(ADD), /onAdded/, "a failure is never said to be a success");
  assert.match(expiredText(120_000), /expired before it was completed \(it lasts 2 minutes\), so nothing was changed/);
});

/* -------------------------------------------------------------------- a browser without security keys */
test("5b. a browser that cannot use security keys: said once, and neither adding nor revoking can start", () => {
  assert.match(S.NO_SECURITY_KEYS, /cannot use security keys, so keys can't be added or revoked here/);
  ordered(SECTION, ["useEffect(() => { setSupported(webauthnAvailable(window)); }, []);",
    '{!supported && <Alert tone="warning" className="mb-4">{NO_SECURITY_KEYS}</Alert>}'], "unsupported");
  assert.ok(SECTION.includes("disabled={!supported} onClick={() => { setNotice(null); setAdding(true); }}"), "Add is disabled");
  assert.ok(SECTION.includes("disabled={!supported} onRevoke="), "Revoke is disabled");
  // And if a dialog is reached anyway, it asks the browser nothing.
  const guard = 'if (typeof window === "undefined" || !webauthnAvailable(window)) { setProblem(NO_SECURITY_KEYS); return; }';
  for (const [name, handler] of [["adding", ADD], ["revoking", REVOKE]]) {
    ordered(handler, [guard, "running.current = true;", "navigator.credentials.get("], name);
  }
});

/* ----------------------------------------------------------- 6. a registration is said only once it is registered */
test("6. registering succeeds only on the server's 201: then the notice, and the list read again from the server", () => {
  assert.match(block(STEP_UP, ROUTE.register), /^@router\.post\("\/webauthn\/registration", status_code=201\)/);
  assert.deepEqual(S.registeredKey({ id: IDS[1], label: "Spare key", created_at: "2026-12-16T10:00:00Z" }), { id: IDS[1], label: "Spare key" });
  assert.deepEqual(S.registeredKey({ id: IDS[1], label: null }), { id: IDS[1], label: null });
  assert.equal(S.registeredKey({ label: "no id" }), null);
  assert.equal(S.addedText("Spare key"), "Security key “Spare key” registered. It can now confirm your sign-in and your changes.");
  assert.equal(S.addedText(null), "Security key registered. It can now confirm your sign-in and your changes.");
  assert.equal(S.addedText("  "), "Security key registered. It can now confirm your sign-in and your changes.");
  // The notice is the server's answer (its name, or with no readable answer the name that was sent), after the 201.
  ordered(ADD, ["await api<unknown>(REGISTRATION,", "onChanged();", "const registered = registeredKey(answer);",
    "onAdded(addedText(registered ? registered.label : label.trim() || null));"], "after the 201");
  // The section closes the dialog and shows the notice, and the list is read again (fresh).
  ordered(SECTION, ["const changed = useCallback(() => { void reload(); }, [reload]);",
    "<AddSecurityKey keys={own} onChanged={changed} onClose={() => setAdding(false)} onAdded={(text) => { setAdding(false); setNotice(text); }} />"], "added");
  assert.ok(SECTION.includes('<p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>'));
  // A further key leaves other sessions alone: only a recovery code's registration ends them.
  const reg = block(STEP_UP, ROUTE.register);
  assert.equal(reg.split("_end_other_sessions(").length - 1, 1);
  ordered(reg, ["if code_row.purpose == RECOVERY:", "_end_other_sessions(ctx, sid, now)"], "sessions end only on recovery");
  assert.ok(ADD.includes("Your other sessions stay signed in."));
});

/* ------------------------------------------------------------------------- 7. revoking asks, and explains, first */
test("7. revoking asks first: the key by name, what it does to sessions, a reason, and which keys can confirm it", () => {
  for (const [input, out] of [["ab", null], ["  ab  ", null], ["Lost", "Lost"], ["  Lost on 12 December  ", "Lost on 12 December"],
    ["x".repeat(500), "x".repeat(500)], ["x".repeat(501), null], ["", null]]) {
    assert.equal(S.revocationReason(input), out, JSON.stringify(input).slice(0, 20));
  }
  ordered(REVOKE, [
    "const valid = revocationReason(reason) !== null;",
    '<Modal open onClose={close} title="Revoke security key" size="md"',
    'variant="danger" icon={KeyRound} disabled={!valid} loading={busy}>',
    "<Alert tone=\"warning\" title={`Revoking “${name}”`}>",
    "It stops working at once: it can no longer confirm your sign-in or your changes. Every other session of yours is signed out; this",
    "<KeyFacts k={target} />",
    "Confirm with one of your other keys: <span className=\"font-semibold text-fg\">{keysToUse(others)}</span>.",
    '<Field label="Reason" required id={reasonId}',
    "<Textarea id={reasonId} rows={2} maxLength={REASON_MAX}",
  ], "the revoke dialog");
  // With one other key left, the person is warned that it will be their only one.
  ordered(REVOKE, ["{others.length === 1 && (", "is your only key. Register a second key soon"], "one left");
  // The dialog stays open while an attempt runs, and one attempt runs at a time.
  ordered(REVOKE, ["const close = () => { if (!busy) onClose(); };", "if (!text || running.current) return;", "running.current = true;"], "guards");
  // The server ends every other session and keeps this one.
  assert.match(block(STEP_UP, "def _end_other_sessions("), /AuthSession\.session_id != sid\)\)/);
});

/* -------------------------------------------------------------- 8. revoking needs another of your keys */
test("8. revoking needs another of your keys: the server's options allow only the others, and the revoked key cannot answer", () => {
  const keys = [key(0, "Office YubiKey"), key(1, "Spare key")];
  assert.deepEqual(S.otherKeys(keys, IDS[0]).map((k) => k.id), [IDS[1]]);
  assert.equal(keysToUse(S.otherKeys(keys, IDS[0])), "Spare key", "the dialog names only the keys that can confirm it");
  // The server: options with the other keys only, a challenge naming the key, the key itself excluded from verification.
  assert.match(block(STEP_UP, ROUTE.revocationOptions), /out = _authorisation\(ctx, sid, "REVOKE_KEY", \[k for k in keys if k\.id != target\.id\], subject_id=target\.id\)/);
  ordered(block(STEP_UP, ROUTE.revoke), ['ch = _take_challenge(ctx, body.challenge_id, "REVOKE_KEY", sid, failed, error, subject_id=key_id)',
    "target = _own_key(_credentials(ctx), key_id)",
    "authoriser = _verify_assertion(ctx, ch, body.credential, failed=failed, error=error, exclude=target.id)"], "revoke");
  assert.match(block(STEP_UP, "def _check_assertion("), /if exclude is not None:\n\s+q = q\.where\(AuthWebauthnCredential\.id != exclude\)/);
  // The dialog: those options, the browser's prompt within the challenge's stated lifetime, then the revocation.
  ordered(REVOKE, [
    "const o = keyChallenge(await api<unknown>(revocationPath(target.id, \"revocation/options\"), { method: \"POST\" }));",
    "if (!o) { setProblem(OPTIONS_UNUSABLE); return; }",
    "expiry = AbortSignal.timeout(confirmationWindowMs(o.public_key));",
    "stated = statedWindowMs(o.public_key);",
    'step = "key";',
    "await navigator.credentials.get({ publicKey: requestOptions(o.public_key), signal: expiry });",
    "const credential = assertionJSON(",
    'step = "revoke";',
    "await api<unknown>(revocationPath(target.id, \"revoke\"), { method: \"POST\", json: { challenge_id: o.challenge_id, credential, reason: text } });",
  ], "revoking");
  assert.equal(S.keyChallenge(challenge("rev-1", REQUEST_PK)).challenge_id, "rev-1");
  for (const bad of [null, {}, { challenge_id: "rev-1" }, challenge("", REQUEST_PK), challenge("rev-1", { timeout: 1 })]) assert.equal(S.keyChallenge(bad), null);
  // A prompt that ends without one of the other keys says so, and that the revoked key cannot confirm itself.
  for (const name of ["NotAllowedError", "AbortError", "TimeoutError"]) assert.equal(S.revokePromptProblem(dom(name)), S.REVOKE_PROMPT_ENDED);
  assert.match(S.REVOKE_PROMPT_ENDED, /the key you are revoking can't confirm its own revocation/);
  assert.equal(S.revokePromptProblem(dom("UnknownError")), S.KEY_UNUSABLE);
  ordered(failure(REVOKE), ['if (step === "key") {', "setProblem(expiry?.aborted ? expiredText(stated) : revokePromptProblem(err));"], "prompt");
  // The server refusing the confirmation, in the application's words.
  assert.equal(S.keyErrorText(refusal(400, "KEY_REVOCATION_FAILED")), S.KEY_ERRORS.KEY_REVOCATION_FAILED);
  assert.match(S.KEY_ERRORS.KEY_REVOCATION_FAILED, /nothing was revoked/);
});

/* --------------------------------------------------------------------------------------- 9. the last key */
test("9. the last key: never offered for revocation, and the server's LAST_KEY is explained and the list read again", () => {
  assert.equal(S.canRevoke([]), false);
  assert.equal(S.canRevoke([key(0, "Only key")]), false);
  assert.equal(S.canRevoke([key(0, "A"), key(1, "B")]), true);
  // The server refuses the last key at both steps.
  assert.match(block(STEP_UP, "def _own_key("), /if len\(keys\) < 2:\n\s+raise HTTPException\(409, LAST_KEY\)/);
  assert.match(block(STEP_UP, ROUTE.revocationOptions), /target = _own_key\(keys, key_id\)/);
  assert.match(block(STEP_UP, ROUTE.revoke), /target = _own_key\(_credentials\(ctx\), key_id\)/);
  // The page: no Revoke on a sole key, and why, with the way out (another key, or recovery when it is lost).
  ordered(SECTION, ["const revocable = canRevoke(own);", "<KeyRow key={k.id} k={k} revocable={revocable}", "{!revocable && (",
    "This is your only security key, so it can&apos;t be revoked: register another first. If it is lost, ask another Super Admin"], "only key");
  ordered(ROW, ["{revocable && (", "<Button size=\"sm\" variant=\"secondary\" disabled={disabled} onClick={onRevoke}"], "row");
  // A LAST_KEY (another session revoked the other key meanwhile) or KEY_NOT_FOUND refusal: explained, the list read again.
  assert.equal(S.keyErrorText(refusal(409, "LAST_KEY")), S.KEY_ERRORS.LAST_KEY);
  assert.match(S.KEY_ERRORS.LAST_KEY, /only security key, so it can't be revoked[\s\S]*Register another key first[\s\S]*recovery/);
  assert.equal(S.keyListChanged(refusal(409, "LAST_KEY")), true);
  assert.equal(S.keyListChanged(refusal(404, "KEY_NOT_FOUND")), true);
  for (const c of ["KEY_REVOCATION_FAILED", "ENROLMENT_FAILED", "MFA_REQUIRED"]) assert.equal(S.keyListChanged(refusal(400, c)), false, c);
  ordered(failure(REVOKE), ["setProblem(keyErrorText(err) ?? errText(err));", "if (keyListChanged(err)) onChanged();"], "LAST_KEY");
});

/* ------------------------------------------------------------------------------- 10. a revocation succeeds */
test("10. a revocation succeeds only on the server's answer: the notice says what ended, and keys and sessions are read again", () => {
  assert.equal(S.sessionsEnded({ id: IDS[0], revoked_at: "2026-12-16T10:00:00Z", sessions_ended: 2 }, IDS[0]), 2);
  assert.equal(S.sessionsEnded({ id: IDS[0], sessions_ended: 0 }, IDS[0]), 0);
  for (const bad of [{ id: IDS[1], sessions_ended: 2 }, { id: IDS[0], sessions_ended: -1 }, { id: IDS[0], sessions_ended: 1.5 }, { id: IDS[0] }, null]) {
    assert.equal(S.sessionsEnded(bad, IDS[0]), null, JSON.stringify(bad));
  }
  const when = "01 Dec 2026, 09:00 UTC";
  assert.equal(S.revokedText("Office YubiKey", when, 2),
    "Revoked “Office YubiKey” (registered 01 Dec 2026, 09:00 UTC): it no longer confirms your sign-in or your changes. Your 2 other sessions have ended.");
  assert.match(S.revokedText("A", when, 1), /Your other session has ended\.$/);
  assert.match(S.revokedText("A", when, 0), /You had no other sessions open\.$/);
  assert.match(S.revokedText("A", when, null), /Your other sessions have ended\.$/);
  ordered(REVOKE, ["await api<unknown>(revocationPath(target.id, \"revoke\")", "onChanged();", "onSessionsChanged();",
    "onRevoked(revokedText(name, registered, sessionsEnded(answer, target.id)));"], "after the answer");
  ordered(SECTION, ["<RevokeSecurityKey target={revoking} keys={own} onChanged={changed} onSessionsChanged={sessionsChanged}",
    "onRevoked={(text) => { setRevoking(null); setNotice(text); }} />"], "revoked");
  // Your Access reads its session list again: the server has ended the others.
  assert.ok(USERS.includes("<SecurityKeys keys={securityKeys} onSessionsChanged={() => { void sessions.reload(); }} />"));
});

/* ---------------------------------------------------------------------------------- 11. no false success */
test("11. no false success: nothing is said to have worked before the server says so; a lost answer is 'not known'", () => {
  // A lost answer (no answer, timeout, rate limit, server fault) may have been acted on; a refusal was not.
  for (const e of [new ApiError(0, null, undefined, "POST", "network"), new ApiError(0, null, undefined, "POST", "timeout"), refusal(500, "X"),
    refusal(503, "X"), refusal(408, "X"), refusal(429, "X")]) assert.equal(temporaryFailure(e), true);
  for (const e of [refusal(400, "ENROLMENT_FAILED"), refusal(409, "LAST_KEY"), refusal(404, "KEY_NOT_FOUND"), refusal(403, "MFA_REQUIRED")]) {
    assert.equal(temporaryFailure(e), false);
  }
  for (const text of [S.ADD_OUTCOME_UNKNOWN, S.REVOKE_OUTCOME_UNKNOWN]) assert.match(text, /isn't known whether[\s\S]*read again/);
  // A lost registration or revocation answer: said to be unknown, and the keys (and sessions) are read again to show it.
  ordered(failure(ADD), ['} else if (at === "saving" && temporaryFailure(err)) {', "setProblem(ADD_OUTCOME_UNKNOWN);", "onChanged();"], "add unknown");
  ordered(failure(REVOKE), ['} else if (step === "revoke" && temporaryFailure(err)) {', "setProblem(REVOKE_OUTCOME_UNKNOWN);", "onChanged();",
    "onSessionsChanged();"], "revoke unknown");
  // No answer to the first call: nothing started.
  assert.match(S.ADD_NOT_STARTED, /didn't start and nothing was registered/);
  assert.match(S.REVOKE_NOT_STARTED, /didn't start and nothing was changed/);
  ordered(failure(REVOKE), ['} else if (step === "options" && temporaryFailure(err)) {', "setProblem(REVOKE_NOT_STARTED);"], "not started");
  // Success is reported only on the success path, never from a failure; the notice is set only by it.
  assert.doesNotMatch(failure(REVOKE), /onRevoked/);
  assert.doesNotMatch(failure(ADD), /onAdded/);
  assert.equal(code(SCREEN).split("setNotice(text)").length - 1, 2, "the notice is set only by onAdded and onRevoked");
  // The success texts appear only in their success functions.
  assert.equal(code(SCREEN).split("addedText(").length - 1, 1);
  assert.equal(code(SCREEN).split("revokedText(").length - 1, 1);
});

/* ------------------------------------------------------------------------------- 12. T8 is unchanged */
test("12. T8 and the sign-in panel are unchanged: lost-key recovery, the replacement key and the first key", () => {
  // The sign-in panel still offers recovery and the replacement key, and still adds no further key and revokes none.
  for (const s of ["<LostKeyRecovery />", "onClick={() => void register(true)}", "onSubmit={(e) => { e.preventDefault(); void register(false); }}", ">Lost your key?</button>",
    "}, recovery ? (e) => recoveryErrorText(e, true) : undefined);"]) assert.ok(STEP_UP_TSX.includes(s), s);
  assert.doesNotMatch(STEP_UP_TSX, /authorisation/);
  assert.doesNotMatch(code(STEP_UP_TSX), /\/credentials\/|SecurityKeys/);
  // Your Access still shows the recovery requests, read as before; the key screens call no recovery route.
  assert.ok(USERS.includes("<KeyRecoveryRequests recovery={recovery} />"));
  assert.ok(USERS.includes('const recovery = useRecoveryRequests({ names: true, enabled: wanted("access") });'));
  assert.doesNotMatch(code(SCREEN), /recovery-requests|KeyRecovery|keyRecoveryData/);
  assert.doesNotMatch(code(RECOVERY_TSX), /SecurityKeys|securityKeys/);
  // A recovery code's registration still revokes every earlier key; the LAST_KEY wording points to recovery for a lost key.
  assert.match(block(STEP_UP, ROUTE.register), /if code_row\.purpose == RECOVERY:[^\n]*\n\s+for k in existing:\n\s+k\.revoked_at = now/);
  assert.match(S.KEY_ERRORS.LAST_KEY, /“Lost your key\?”/);
});
