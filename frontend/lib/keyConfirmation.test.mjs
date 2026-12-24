// T6 · The security-key confirmation as the person sees it: keys named by the names they gave them (never an ID), the
// target of a platform write named as the page names it (never its ID), the time limit only as the server states it,
// and a clear, actionable message for every way a confirmation can end without one. Node's built-in runner, which strips
// the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/keyConfirmation.test.mjs
// lib/webauthn.ts, lib/actionConfirmation.ts, lib/errors.ts and lib/platformAdmin.ts run as the app runs them. lib/api.ts
// and the dialogs (.tsx) cannot run here, so their wiring is checked in their source; the backend's contract is read from
// backend/app/step_up.py. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const {
  CONFIRMATION_WINDOW_MS, KEY_NOT_ACCEPTED, KEY_NOT_USABLE, KEY_PROMPT_ENDED, UNNAMED_KEY, actionKeyProblem, browserKeyProblem,
  confirmationWindowMs, isStepUpFailed, keyLabel, keysToUse, statedWindowMs,
} = await import("./webauthn.ts");
const {
  CONFIRMATION_CANCELLED, askToConfirm, clockText, confirmTargetName, durationText, expiredText, expiryText, setActionConfirmer,
  targetText,
} = await import("./actionConfirmation.ts");
const { ApiError, errText, isAccessDenied } = await import("./errors.ts");
const { changeOutcome } = await import("./platformAdmin.ts");

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
/** Source without its comments: what runs and what is shown. */
const code = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
const API_TS = read("./api.ts");
const CONFIRM_FN = API_TS.slice(API_TS.indexOf("async function confirmAction("), API_TS.indexOf("export function uploadForm"));
const CONFIRM_TSX = read("../components/ActionConfirmation.tsx");
const STEP_UP_TSX = read("../components/StepUp.tsx");
const RECORD = read("../app/organisations/[id]/page.tsx");
const USERS = read("../components/PlatformUsers.tsx");
const STEP_UP_PY = read("../../backend/app/step_up.py");
const PLATFORM_PY = read("../../backend/app/routers/platform.py");

/** Keys as GET /auth/step-up lists them: a record ID the person never sees, and the name they gave the key, if any. */
const CRED_IDS = ["7d1c9a52-3f0e-4b8a-9c61-0e2f5a7b8c90", "a3f9c2e1-55b0-4d2c-8e7f-1b2c3d4e5f60", "0b8e6d4c-2a19-4f37-b5d6-9e8f7a6b5c41"];
const keys = (...labels) => labels.map((label, i) => ({ id: CRED_IDS[i], label, created_at: "2026-12-01T09:00:00Z", last_used_at: null }));
/** A refusal as lib/api.ts confirmAction throws it: the server's STEP_UP_REQUIRED, with the message in words. */
const refusal = (message) => new ApiError(403, { error: "STEP_UP_REQUIRED", action: "organisation.status", subject_id: CRED_IDS[0], message }, null, "POST");
const dom = (name, message = "raw browser text: credential 7d1c9a52 rejected") => Object.assign(new Error(message), { name });

/* ------------------------------------------------------------------------------------------------ key names */
test("a key is shown by the name the person gave it", () => {
  assert.equal(keyLabel("YubiKey 5C"), "YubiKey 5C");
  assert.equal(keyLabel("  Office   key \n backup "), "Office key backup", "one line, spaces collapsed");
  assert.equal(keyLabel("Desk\u0000key\u007f"), "Desk key");
  assert.equal(keysToUse(keys("YubiKey 5C")), "YubiKey 5C");
  assert.equal(keysToUse(keys("YubiKey 5C", "Backup")), "Any of your 2 registered security keys (“YubiKey 5C” or “Backup”)");
  assert.equal(keysToUse(keys("A", "B", "C")), "Any of your 3 registered security keys (“A”, “B” or “C”)");
  assert.equal(keysToUse(keys("YubiKey 5C", null, "")), "Any of your 3 registered security keys (“YubiKey 5C” or 2 without a name)");
  assert.equal(keysToUse(keys("YubiKey 5C", null)), "Any of your 2 registered security keys (“YubiKey 5C” or one without a name)");
  // The dialog shows the account's own keys, read from the backend's key list (label as registered, never the ID).
  assert.match(STEP_UP_PY, /keys = \[\{"id": c\.id, "label": c\.label, "created_at": c\.created_at, "last_used_at": c\.last_used_at\}/);
  assert.match(CONFIRM_TSX, /api<StepUpStatus>\("\/auth\/step-up"\)/);
  assert.match(CONFIRM_TSX, /Security key: <span className="[^"]*" data-testid="confirm-key">\{keysToUse\(keys\)\}<\/span>/);
  assert.match(STEP_UP_TSX, /Registered key: <b className="text-fg">\{keyLabel\(status\.credentials\[0\]\.label\)\}<\/b>/);
  assert.match(STEP_UP_TSX, /<b className="text-fg">\{keysToUse\(status\.credentials\)\}<\/b> can confirm it\./);
});

test("a key without a name, or keys not yet read, get a neutral name; no device is guessed", () => {
  assert.equal(UNNAMED_KEY, "Registered security key");
  for (const missing of [null, undefined, "", "   ", "\n\t", 42, {}, ["YubiKey"]]) assert.equal(keyLabel(missing), UNNAMED_KEY, JSON.stringify(missing));
  assert.equal(keysToUse(null), UNNAMED_KEY, "not read yet, or the read failed");
  assert.equal(keysToUse(undefined), UNNAMED_KEY);
  assert.equal(keysToUse([]), UNNAMED_KEY);
  assert.equal(keysToUse(keys(null)), UNNAMED_KEY);
  assert.equal(keysToUse(keys(null, "  ")), "Any of your 2 registered security keys");
  // No device kind is claimed anywhere a key is named (the browser decides what answers; a passkey is a key too).
  for (const text of [keyLabel(null), keysToUse(keys(null, null, null)), KEY_PROMPT_ENDED, KEY_NOT_USABLE, KEY_NOT_ACCEPTED, CONFIRMATION_CANCELLED]) {
    assert.doesNotMatch(text, /yubi|usb|nfc|bluetooth|phone|laptop|fingerprint|face|touch id|windows hello|hardware/i, text);
  }
  assert.doesNotMatch(code(STEP_UP_TSX), /Unnamed key/);
  // The neutral name is shown at once and the dialog never waits on the read; a failed read keeps it.
  assert.match(CONFIRM_TSX, /const \[keys, setKeys\] = useState<StepUpStatus\["credentials"\] \| null>\(null\);/);
  assert.match(CONFIRM_TSX, /\.then\(\(s\) => \{ if \(live\) setKeys\(Array\.isArray\(s\?\.credentials\) \? s\.credentials : null\); \}, \(\) => \{\}\);/);
});

test("no raw credential ID or record ID is shown: not the key's, not the target's", () => {
  // Key names never carry the IDs they came with.
  for (const list of [keys("YubiKey 5C"), keys(null), keys("A", null, "C"), keys(null, null)]) {
    const shown = keysToUse(list);
    for (const id of CRED_IDS) assert.ok(!shown.includes(id), `${shown} shows ${id}`);
  }
  // The target is named as the page names it, only when the page names that very target; otherwise by its kind.
  const target = { kind: "Organisation", id: "0f7c2b9e-1d4a-4c55-9a7e-3b1f2a6c8d90" };
  assert.equal(confirmTargetName(target, { id: target.id, name: "Acme Ltd" }), "Acme Ltd");
  assert.equal(confirmTargetName(target, { id: target.id, name: " Acme \n Ltd " }), "Acme Ltd");
  assert.equal(confirmTargetName(target, { id: "another-organisation", name: "Other Ltd" }), null, "a name for another record is never shown as this one's");
  assert.equal(confirmTargetName(target, { id: target.id, name: "   " }), null);
  assert.equal(confirmTargetName(target, undefined), null);
  assert.equal(confirmTargetName(null, { id: target.id, name: "Acme Ltd" }), null, "an action without a target names none");
  assert.equal(targetText(target, "Acme Ltd"), "Acme Ltd");
  // Every kind of target the server names (app/step_up.py TARGET_KIND) has a phrase of its own; none shows the ID.
  const kinds = [...STEP_UP_PY.match(/^TARGET_KIND = \{([\s\S]*?)\}/m)[1].matchAll(/: "([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(kinds, ["Organisation", "Organisation Admin", "Account", "Appointment request", "Recovery request"]);
  for (const kind of kinds) {
    const text = targetText({ kind, id: target.id }, null);
    assert.ok(!text.includes(target.id) && text !== "The record you selected", `${kind}: ${text}`);
  }
  assert.equal(targetText({ kind: "Something new", id: target.id }, null), "The record you selected");
  // The dialog: the target as targetText gives it (no monospace ID), the values as stated, the key by keysToUse; it reads
  // nothing of the challenge (credential IDs live only in its options, which never reach the dialog).
  assert.match(CONFIRM_TSX, /<dd className="break-words font-medium text-slate-900" data-testid="confirm-target">\{targetText\(what\.target, view\.targetName\)\}<\/dd>/);
  const shown = code(CONFIRM_TSX);
  assert.doesNotMatch(shown, /target\.id\}|\.target\.id|font-mono|allowCredentials|public_key|challenge_id|credential_id|\bkeys\[\d\]\.id|\.id\}/);
  assert.doesNotMatch(code(STEP_UP_TSX), /credentials\[\d\]\.id|\.id\}/);
  // The ActionConfirmation the dialog is given holds no credential: what the server stated about the action only.
  assert.match(read("./webauthn.ts"), /export type ActionConfirmation = \{\n\s+action: string;\n\s+label: string;\n\s+target: \{ kind: string; id: string \} \| null;\n\s+values: \{ label: string; value: string \}\[\];\n\s+body_sha256: string;\n\};/);
});

test("each platform write names its target for the confirmation: the very ID the server confirms, with its readable name", () => {
  const ORG = "confirmSubject: { id: org.tenant_id, name: org.legal_name }";
  // The route parameter each action confirms (backend app/routers/platform.py _confirmed) and the page's name for it.
  assert.match(PLATFORM_PY, /EDIT_ORGANISATION = _confirmed\("organisation\.edit", "tenant_id",/);
  assert.match(PLATFORM_PY, /SET_ORGANISATION_STATUS = _confirmed\("organisation\.status", "tenant_id",/);
  assert.match(PLATFORM_PY, /REVIEW_ORGANISATION = _confirmed\("organisation\.review", "tenant_id",/);
  assert.match(PLATFORM_PY, /APPOINT_ADMIN = _confirmed\("organisation\.appoint_admin", "tenant_id",/);
  assert.match(PLATFORM_PY, /APPROVE_APPOINTMENT = _confirmed\("organisation\.approve_admin_appointment", "appointment_id",/);
  assert.match(PLATFORM_PY, /DEACTIVATE_PRINCIPAL = _confirmed\("principal\.deactivate", "principal_id",/);
  assert.match(PLATFORM_PY, /SUPER_ADMIN_STEPPED_UP = _confirmed\("organisation\.revoke_admin", "actor_id",/);
  for (const call of [`{ method: "PATCH", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), ${ORG} })`,
    `/status\`, { method: "POST", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), ${ORG} })`,
    `/review\`, { method: "POST", json: { decision, reason: reason.trim() }, ${ORG} })`,
    `/admins\`, { method: "POST", json, headers: keys.headersFor({ org: org.tenant_id, ...json }), ${ORG} });`,
    `accountChangePath(admin.actor_id, target), { method: "POST", json: { reason }, confirmSubject: { id: admin.actor_id, name } })`,
    `{ method: "POST", json: { reason: why }, confirmSubject: { id: admin.actor_id, name } });`,
    `api<AppointmentResult>(url, { method: "POST", json: { reason: reason.trim() }, confirmSubject: { id: appointment.appointment_id, name: who } });`]) {
    assert.ok(RECORD.includes(call), call);
  }
  assert.equal(RECORD.match(/confirmSubject:/g).length, 7);
  assert.ok(USERS.includes(`accountChangePath(row.actor_id, target), { method: "POST", json: { reason }, confirmSubject: { id: row.actor_id, name } })`));
  // lib/api.ts hands the page's name to the confirmation only; the request sent is the same bytes as before.
  assert.match(API_TS, /const proof = await confirmAction\(wanted, error, text, opts\.confirmSubject\);/);
  assert.match(CONFIRM_FN, /const view = \{ targetName: confirmTargetName\(what\.target, subject\), windowMs: stated, deadline: stated === null \? null : issued \+ stated \};/);
});

/* -------------------------------------------------------------------------------------------- the time limit */
test("the time limit the server states is the one put in words, with the time left counted on this page's own clock", () => {
  assert.equal(statedWindowMs({ timeout: 120_000 }), 120_000);
  assert.equal(statedWindowMs({ timeout: 90_000 }), 90_000);
  assert.equal(statedWindowMs({ timeout: 3_600_000 }), 600_000, "never more than the wait itself (ten minutes)");
  assert.equal(durationText(120_000), "2 minutes");
  assert.equal(durationText(90_000), "1 minute 30 seconds");
  assert.equal(durationText(60_000), "1 minute");
  assert.equal(durationText(45_000), "45 seconds");
  assert.equal(durationText(1_000), "1 second");
  assert.equal(durationText(400), "1 second", "rounded up, never 0");
  assert.equal(durationText(600_000), "10 minutes");
  assert.equal(expiryText(120_000), "The confirmation is valid for this one change, with exactly these values, for 2 minutes from when it was issued; after that this dialog closes and nothing is sent.");
  assert.match(expiryText(90_000), /for 1 minute 30 seconds from when it was issued/);
  assert.equal(clockText(120_000), "2:00");
  assert.equal(clockText(61_000), "1:01");
  assert.equal(clockText(999), "0:01");
  assert.equal(clockText(0), "0:00");
  assert.equal(clockText(-5_000), "0:00", "never below zero");
  // The server states the lifetime as the options' relative timeout (app/step_up.py), and lib/api.ts counts it from the
  // moment the options arrived, on performance.now(): never expires_at against the browser's clock.
  assert.match(STEP_UP_PY, /^CHALLENGE_SECONDS = 120$/m);
  assert.match(STEP_UP_PY, /rp_id=rp_id, challenge=challenge, timeout=CHALLENGE_SECONDS \* 1000,/);
  const at = (re) => { const i = CONFIRM_FN.search(re); assert.ok(i >= 0, String(re)); return i; };
  const steps = [/const o = await api<Challenge<RequestOptionsJSON>>\("\/auth\/step-up\/action-options"/, /const issued = performance\.now\(\);/,
    /const expiry = AbortSignal\.timeout\(confirmationWindowMs\(o\?\.public_key\)\);/, /const stated = statedWindowMs\(o\?\.public_key\);/,
    /if \(!\(await askToConfirm\(what, expiry, view\)\)\) \{/].map(at);
  assert.deepEqual([...steps].sort((a, b) => a - b), steps);
  // The dialog says it, and shows the time left only for a stated lifetime, redrawn by a part of its own.
  assert.match(CONFIRM_TSX, /cancel: nothing is sent\. \{expiryText\(view\.windowMs\)\}\n\s+\{view\.deadline !== null && <> <TimeLeft deadline=\{view\.deadline\} \/><\/>\}/);
  assert.match(CONFIRM_TSX, /const t = window\.setInterval\(\(\) => setNow\(performance\.now\(\)\), 1000\);\n\s+return \(\) => window\.clearInterval\(t\);/);
  assert.match(CONFIRM_TSX, /Time left: \{clockText\(deadline - now\)\}\./);
  assert.doesNotMatch(code(CONFIRM_TSX), /aria-live/, "the time left is not announced every second");
});

test("with no stated time limit, the wording claims no duration; the browser still stops waiting as before", () => {
  for (const o of [undefined, null, {}, { timeout: 0 }, { timeout: -5 }, { timeout: "120000" }, { timeout: NaN }, { timeout: Infinity }]) {
    assert.equal(statedWindowMs(o), null, JSON.stringify(o));
    assert.equal(confirmationWindowMs(o), CONFIRMATION_WINDOW_MS, `${JSON.stringify(o)}: the existing enforcement is kept`);
  }
  assert.equal(CONFIRMATION_WINDOW_MS, 120_000);
  assert.equal(expiryText(null), "Complete the security-key confirmation before this request expires; if it expires, this dialog closes and nothing is sent.");
  assert.doesNotMatch(expiryText(null), /\d|minute|second/);
  assert.doesNotMatch(expiredText(null), /\d|minute|second|lasts/);
  // Nothing about the confirmation says "two minutes" any more: only the server's own figure is put in words.
  for (const [name, src] of [["confirmAction", CONFIRM_FN], ["the dialog", CONFIRM_TSX], ["lib/actionConfirmation.ts", read("./actionConfirmation.ts")]]) {
    assert.doesNotMatch(code(src), /two minutes|2 minutes|120 ?s/i, name);
  }
});

/* --------------------------------------------------------------------------- when no confirmation is given */
test("the person cancels the dialog or closes it: nothing is sent, nothing was changed, and the message says how to go on", async () => {
  const what = { action: "organisation.status", label: "Change an organisation's status", target: { kind: "Organisation", id: CRED_IDS[0] },
    values: [{ label: "New status", value: "SUSPENDED" }], body_sha256: "0".repeat(64) };
  const view = { targetName: "Acme Ltd", windowMs: 120_000, deadline: 1_000 };
  // The dialog is given the presentation, and its no is a no.
  const given = [];
  let remove = setActionConfirmer(async (w, expiry, v) => { given.push(v); return false; });
  assert.equal(await askToConfirm(what, new AbortController().signal, view), false);
  assert.deepEqual(given, [view]);
  remove();
  // Every way of closing it answers no (Cancel, the Close button, Escape and a click outside go through onClose).
  assert.match(CONFIRM_TSX, /<Modal open onClose=\{\(\) => answer\(false\)\} title="Confirm with your security key" size="md">/);
  assert.match(CONFIRM_TSX, /<Button variant="secondary" onClick=\{\(\) => answer\(false\)\}>Cancel<\/Button>/);
  assert.equal((CONFIRM_TSX.match(/answer\(true\)/g) ?? []).length, 1, "only Confirm says yes");
  // lib/api.ts then ends with the refusal, before the key is ever asked: no confirmation, no request, no retry.
  const ask = CONFIRM_FN.search(/if \(!\(await askToConfirm\(what, expiry, view\)\)\) \{\n\s+throw refusal\(expiry\.aborted \? expiredText\(stated\) : CONFIRMATION_CANCELLED\);/);
  assert.ok(ask >= 0 && ask < CONFIRM_FN.indexOf("navigator.credentials.get("));
  assert.match(CONFIRMATION_CANCELLED, /^You cancelled the security-key confirmation, so nothing was changed\. To make this change, submit it again/);
  // Shown as a refusal (nothing changed), in its own words, with no internal code and not as a lack of permission.
  const e = refusal(CONFIRMATION_CANCELLED);
  assert.equal(errText(e), CONFIRMATION_CANCELLED);
  assert.equal(isAccessDenied(e), false);
  assert.equal(changeOutcome(e), "refused", "the registry dialogs say nothing was changed, and check nothing");
});

test("the browser's key prompt is cancelled, times out or finds no key: a refusal in words, never the browser's own text", () => {
  for (const name of ["NotAllowedError", "AbortError", "TimeoutError"]) {
    assert.equal(actionKeyProblem(dom(name)), KEY_PROMPT_ENDED, name);
  }
  assert.match(KEY_PROMPT_ENDED, /cancelled, it timed out, or no registered key answered it\. Nothing was changed\. Have your security key ready, then submit the change again\.$/);
  // A browser that cannot use this key, or this address: the existing specific words.
  assert.equal(actionKeyProblem(dom("SecurityError")), browserKeyProblem(dom("SecurityError")));
  assert.equal(actionKeyProblem(dom("NotSupportedError")), browserKeyProblem(dom("NotSupportedError")));
  // Anything else: a fixed sentence. No exception text, credential ID or code is ever shown.
  for (const e of [dom("UnknownError"), new TypeError("Not an authentication response"), "x", null, { name: "Weird", message: CRED_IDS[1] }]) {
    assert.equal(actionKeyProblem(e), KEY_NOT_USABLE, String(e?.name ?? e));
  }
  for (const text of [KEY_PROMPT_ENDED, KEY_NOT_USABLE, actionKeyProblem(dom("SecurityError"))]) {
    assert.doesNotMatch(text, /raw browser text|7d1c9a52|Error\b|STEP_UP/, text);
  }
  // In lib/api.ts: a prompt withdrawn because the challenge ran out says so; otherwise the prompt's own outcome. An
  // empty answer is the prompt closing. Nothing is retried by itself.
  assert.match(CONFIRM_FN, /\} catch \(e\) \{\n(?:\s*\/\/[^\n]*\n)*\s+throw refusal\(expiry\.aborted \? expiredText\(stated\) : actionKeyProblem\(e\)\);\n\s+\}/);
  assert.match(CONFIRM_FN, /if \(!got\) throw refusal\(actionKeyProblem\(new DOMException\("No credential", "NotAllowedError"\)\)\);/);
  assert.equal(CONFIRM_FN.match(/navigator\.credentials\.get\(/g).length, 1);
  assert.equal(CONFIRM_FN.match(/askToConfirm\(/g).length, 1);
  const e = refusal(KEY_PROMPT_ENDED);
  assert.equal(errText(e), KEY_PROMPT_ENDED);
  assert.equal(changeOutcome(e), "refused");
  // The sign-in panel keeps its own words for its prompt (sign-in, registration), still without the browser's text.
  assert.match(browserKeyProblem(dom("NotAllowedError")), /^The security key prompt was closed or timed out before a registered key answered\. Nothing was changed;/);
  assert.match(browserKeyProblem(dom("NotAllowedError"), true), /Nothing was registered/);
});

test("the challenge expires: the dialog closes, the key prompt is withdrawn, and the message says so with the server's figure", async () => {
  const what = { action: "organisation.edit", label: "Rename an organisation", target: { kind: "Organisation", id: "t-1" },
    values: [{ label: "New legal name", value: "Acme" }], body_sha256: "0".repeat(64) };
  // A dialog left open past the expiry answers no, even with a late yes.
  const ac = new AbortController();
  let remove = setActionConfirmer(() => new Promise((r) => setTimeout(() => r(true), 30)));
  const answer = askToConfirm(what, ac.signal, { targetName: null, windowMs: 120_000, deadline: 0 });
  setTimeout(() => ac.abort(new DOMException("signal timed out", "TimeoutError")), 5);
  assert.equal(await answer, false);
  remove();
  assert.equal(await askToConfirm(what, AbortSignal.abort(), null), false, "already expired: not shown");
  assert.equal(expiredText(120_000), "The security-key confirmation expired before it was completed (it lasts 2 minutes), so nothing was changed. Submit the change again for a new confirmation.");
  assert.equal(expiredText(null), "The security-key confirmation expired before it was completed, so nothing was changed. Submit the change again for a new confirmation.");
  // The dialog closes itself when the expiry fires, answering no.
  assert.match(CONFIRM_TSX, /expiry\?\.addEventListener\("abort", \(\) => p\.answer\(false\), \{ once: true \}\);/);
  const e = refusal(expiredText(120_000));
  assert.equal(errText(e), expiredText(120_000));
  assert.equal(changeOutcome(e), "refused");
});

test("the server does not accept the key's confirmation: nothing changed, said in words, never asked again by itself", () => {
  const failed = new ApiError(403, { error: "STEP_UP_FAILED", action: "organisation.status", subject_id: "t-1",
    message: "The security key confirmation was not accepted. Confirm the action again." }, null, "POST");
  assert.equal(isStepUpFailed(failed), true);
  for (const other of [refusal("x"), new ApiError(400, { error: "STEP_UP_FAILED" }, null, "POST"), new ApiError(403, "STEP_UP_FAILED", null, "POST"), null]) {
    assert.equal(isStepUpFailed(other), false);
  }
  // The server refuses it with STEP_UP_FAILED after rolling the write back and spending the challenge (app/step_up.py).
  const refused = STEP_UP_PY.slice(STEP_UP_PY.indexOf("def _action_refused("), STEP_UP_PY.indexOf("# ======", STEP_UP_PY.indexOf("def _action_refused(")));
  assert.match(refused, /db\.rollback\(\)  # nothing the request did so far survives/);
  assert.match(refused, /ch\.used_at = _now\(\)/);
  assert.match(refused, /error="STEP_UP_FAILED",/);
  // lib/api.ts words it; the request that carried the confirmation is never sent again by itself.
  assert.match(API_TS, /return api<T>\(path, \{ \.\.\.opts, json: undefined, body: text \|\| undefined, headers: again \}\)\.catch\(\(e: unknown\) => \{\n(?:\s*\/\/[^\n]*\n)*\s+throw isStepUpFailed\(e\) && e instanceof ApiError\n\s+\? new ApiError\(e\.status, \{ \.\.\.\(e\.detail as Record<string, unknown>\), message: KEY_NOT_ACCEPTED \}, e\.reference, e\.method\)\n\s+: e;\n\s+\}\);/);
  assert.match(API_TS, /if \(wanted && !carriesConfirmation\(opts\.headers\) && resendable\(opts\)\) \{/, "a request carrying a confirmation is not confirmed again");
  const worded = new ApiError(403, { ...failed.detail, message: KEY_NOT_ACCEPTED }, null, "POST");
  assert.equal(errText(worded), KEY_NOT_ACCEPTED, "no internal code after it");
  assert.match(KEY_NOT_ACCEPTED, /so nothing was changed\. Check the values, then submit the change again and confirm it with your key\.$/);
  assert.equal(changeOutcome(worded), "refused");
  // Other coded refusals keep their code, as before.
  assert.equal(errText(new ApiError(409, { error: "STALE_EVALUATION", message: "Refused" }, null, "POST")), "Refused (STALE_EVALUATION)");
  assert.equal(errText(new ApiError(403, { error: "STEP_UP_FAILED" }, null, "POST")), "STEP_UP_FAILED", "a code with no message is still shown");
});
