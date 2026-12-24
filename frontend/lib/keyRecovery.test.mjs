// T8: lost-key recovery for Zoiko Super Admins (SA-01). No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/keyRecovery.test.mjs
// The rules are run as the app runs them (lib/keyRecovery.ts, with lib/errors.ts and lib/webauthn.ts); the backend
// (app/step_up.py, app/enrolment.py, app/security.py, app/models.py, the read matrix) is read, never changed, to pin the
// contract those rules assume; and the .tsx screens, which Node cannot run, are read to pin that they use these rules,
// these calls and nothing of their own. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as K from "./keyRecovery.ts";
import { ApiError, errText, temporaryFailure } from "./errors.ts";
import { enrolmentCode } from "./webauthn.ts";

const fe = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const be = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const STEP_UP = be("app/step_up.py");
const ENROLMENT = be("app/enrolment.py");
const SECURITY = be("app/security.py");
const MODELS = be("app/models.py");
const CORE = be("app/routers/core.py");
const MATRIX = JSON.parse(be("tests/read_authorization_matrix.json")).matrix;
const SCREENS = fe("components/KeyRecovery.tsx");
const DATA = fe("components/keyRecoveryData.ts");
const STEP_UP_TSX = fe("components/StepUp.tsx");
const QUEUE = fe("components/platformQueue.tsx");
const ACTION_QUEUE = fe("components/PlatformActionQueue.tsx");
const COMMAND = fe("components/PlatformCommandCenter.tsx");
const USERS = fe("components/PlatformUsers.tsx");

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

const NOW = Date.parse("2026-12-16T10:00:00Z");
const HOUR = 3_600_000;
const iso = (ms) => new Date(ms).toISOString();
const req = (id, o = {}) => ({
  request_id: id, actor_id: "sa-other", reason: "Lost my key on a flight", status: "PENDING", created_at: iso(NOW - HOUR),
  expires_at: iso(NOW + 23 * HOUR), decided_by: null, decided_at: null, decision_reason: null, ...o,
});
const ids = (xs) => xs.map((r) => r.request_id);
const refusal = (status, error, method = "POST") => new ApiError(status, { error, message: "server text for the audit trail" }, undefined, method);
// A code as the server shows it (app/enrolment.py display): 32 base32 characters in groups of four.
const CODE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
const DISPLAYED = CODE.match(/.{4}/g).join("-");

/* ---------------------------------------------------------------------------------------------- the contract */
test("the backend contract: the routes, bodies, answers and statuses are the ones these screens use", () => {
  assert.equal(K.RECOVERY_REQUESTS, "/auth/webauthn/recovery-requests");
  assert.match(STEP_UP, /^router = APIRouter\(prefix="\/auth"\)$/m);
  assert.match(STEP_UP, /@router\.post\("\/webauthn\/recovery-requests", status_code=201\)\ndef request_recovery\(body: ReasonIn, ctx: Ctx = Depends\(PLATFORM_SELF\)\):/);
  assert.match(STEP_UP, /@router\.get\("\/webauthn\/recovery-requests"\)\ndef recovery_requests\(ctx: Ctx = Depends\(SIGNED_IN\)\):/);
  assert.match(STEP_UP, /@router\.post\("\/webauthn\/recovery-requests\/\{request_id\}\/approval\/options"\)\ndef recovery_approval_options\(request_id: str, ctx: Ctx = Depends\(RECOVERY_APPROVER\)\):/);
  assert.match(STEP_UP, /@router\.post\("\/webauthn\/recovery-requests\/\{request_id\}\/approve"\)\ndef approve_recovery\(request_id: str, body: ReasonedAssertionIn, response: Response,/);
  assert.match(STEP_UP, /@router\.post\("\/webauthn\/recovery-requests\/\{request_id\}\/reject"\)\ndef reject_recovery\(request_id: str, body: ReasonIn, ctx: Ctx = Depends\(RECOVERY_APPROVER\),\n\s+raw: bytes = Depends\(security\.request_body\)\):/,
    "with the body as sent, which the approver's key confirms (T4-11; 7. rejecting)");
  // Each request ID is one path segment, whatever it holds.
  assert.equal(K.recoveryPath("r-1", "approval/options"), "/auth/webauthn/recovery-requests/r-1/approval/options");
  assert.equal(K.recoveryPath("a/b?c", "approve"), "/auth/webauthn/recovery-requests/a%2Fb%3Fc/approve");
  assert.equal(K.recoveryPath("r-1", "reject"), "/auth/webauthn/recovery-requests/r-1/reject");
  // The bodies: a reason (stripped, 3 to 500 characters); an approval adds the key's answer to its challenge.
  const fieldsOf = (marker) => [...block(STEP_UP, marker).matchAll(/^\s+(\w+): /gm)].map((m) => m[1]);
  assert.deepEqual(fieldsOf("class ReasonIn("), ["reason"]);
  assert.deepEqual(fieldsOf("class AssertionIn("), ["challenge_id", "credential"]);
  assert.match(STEP_UP, /class ReasonedAssertionIn\(AssertionIn\):\n\s+model_config = ConfigDict\(extra="forbid", str_strip_whitespace=True\)\n\s+reason: str = Field\(min_length=3, max_length=500\)/);
  assert.match(block(STEP_UP, "class ReasonIn("), /model_config = ConfigDict\(extra="forbid", str_strip_whitespace=True\)\n\s+reason: str = Field\(min_length=3, max_length=500\)/);
  assert.equal(K.REASON_MIN, 3);
  assert.equal(K.REASON_MAX, 500);
  // A request as the server shows it, field for field what recoveryRequest reads.
  const view = block(STEP_UP, "def _request_view(");
  const keys = [...view.matchAll(/"(\w+)":/g)].map((m) => m[1]);
  assert.deepEqual(keys.sort(), Object.keys(K.recoveryRequest(req("r"))).sort());
  assert.match(view, /expired = r\.status == "PENDING" and ensure_utc\(r\.expires_at\) <= now/);
  assert.match(view, /"status": "EXPIRED" if expired else r\.status/);
  // Statuses: the three stored (a CHECK) and EXPIRED, which the server reports for a pending request past its expiry.
  assert.match(MODELS, /CheckConstraint\("status IN \('PENDING', 'APPROVED', 'REJECTED'\)", name="ck_auth_recovery_request_status"\)/);
  assert.deepEqual([...K.RECOVERY_STATUSES], ["PENDING", "APPROVED", "REJECTED", "EXPIRED"]);
  // The approval's answer: the code once, never cached.
  const approve = block(STEP_UP, '@router.post("/webauthn/recovery-requests/{request_id}/approve")');
  assert.match(approve, /response\.headers\["Cache-Control"\] = "no-store"/);
  assert.match(approve, /return utc_instants\(\{"request_id": r\.request_id, "status": "APPROVED", "recovery_code": display\(code\),\n\s+"code_id": row\.code_id, "code_expires_at": row\.expires_at\}\)/);
  // Who may call what: asking and listing are open before the sign-in is confirmed with a key (the person has lost it), as
  // is registering the replacement; deciding is not.
  const setup = SECURITY.slice(SECURITY.indexOf("MFA_SETUP_ROUTES = frozenset({"), SECURITY.indexOf("})", SECURITY.indexOf("MFA_SETUP_ROUTES = frozenset({")));
  for (const r of ["GET /api/auth/webauthn/recovery-requests", "POST /api/auth/webauthn/recovery-requests",
    "POST /api/auth/webauthn/registration/options", "POST /api/auth/webauthn/registration"]) assert.ok(setup.includes(`"${r}"`), r);
  assert.doesNotMatch(setup, /approval|approve|reject/);
  // The reads this role is served (backend tests/read_authorization_matrix.json): the recovery list and the staff directory.
  assert.ok(MATRIX.SUPER_ADMIN.includes("step_up.recovery_requests"));
  assert.ok(MATRIX.SUPER_ADMIN.includes("core.actors"));
  assert.match(CORE, /^PRINCIPAL_TYPES = Literal\["HUMAN", /m, "the directory's actor_type filter takes HUMAN");
  assert.doesNotMatch(block(CORE, '@router.get("/actors")'), /audit\(/, "reading the staff directory is not an audit record");
});

/* -------------------------------------------------------------------------------- 1. asking for recovery */
test("1. asking for recovery: the reason the server takes, sent once, and the new request shown as the server answered it", () => {
  assert.equal(K.recoveryReason("  ab "), null);
  assert.equal(K.recoveryReason("   "), null);
  assert.equal(K.recoveryReason("abc"), "abc");
  assert.equal(K.recoveryReason("  Lost it on a train  "), "Lost it on a train");
  assert.equal(K.recoveryReason("x".repeat(500)), "x".repeat(500));
  assert.equal(K.recoveryReason("x".repeat(501)), null);
  const ask = fn(SCREENS, "LostKeyRecovery");
  assert.ok(ask.includes("api<unknown>(RECOVERY_REQUESTS, { method: \"POST\", json: { reason: text } })"));
  assert.ok(ask.includes("if (!text || running.current) return;"), "nothing is sent without a reason, nor twice at once");
  assert.ok(ask.includes("running.current = true;") && ask.includes("running.current = false;"));
  assert.ok(ask.includes("disabled={sending || !valid}"));
  assert.ok(ask.includes("maxLength={REASON_MAX}"));
  // The answer is the new request, shown as the server gave it; anything else is read again rather than made up.
  assert.ok(ask.includes("const created = recoveryRequest(await api<unknown>("));
  assert.ok(ask.includes("recovery.update((l) => ({ ...l, own: [created, ...l.own] }))"));
  assert.ok(ask.includes("else await recovery.reload();"));
  assert.deepEqual(K.recoveryRequest(req("r-1")), req("r-1"));
  assert.equal(K.recoveryRequest({ ...req("r-1"), request_id: "" }), null);
  // Shown inside the sign-in key panel, behind "Lost your key?", only for an account with a key.
  const panel = fn(STEP_UP_TSX, "StepUpPanel");
  ordered(panel, ["status.credentials.length === 0 ? (", ") : recovering ? (", "<LostKeyRecovery />", "Confirm with security key", "Lost your key?</button>"], "StepUpPanel");
});

/* ------------------------------------------------------------------------------- 2. a duplicate request */
test("2. a second request while one waits: not offered, refused by the server if sent, worded, and the list read again", () => {
  assert.match(block(STEP_UP, '@router.post("/webauthn/recovery-requests", status_code=201)'),
    /if any\(ensure_utc\(x\.expires_at\) > now for x in live\):\n\s+raise HTTPException\(409, \{"error": "RECOVERY_ALREADY_REQUESTED",/);
  assert.equal(K.recoveryErrorText(refusal(409, "RECOVERY_ALREADY_REQUESTED")), K.RECOVERY_ERRORS.RECOVERY_ALREADY_REQUESTED);
  assert.equal(K.recoveryErrorText(refusal(409, "NO_KEY_TO_RECOVER")), K.RECOVERY_ERRORS.NO_KEY_TO_RECOVER);
  // While a request of yours is pending the form is not shown; once it is decided or has expired, it is.
  assert.equal(K.canAskForRecovery([req("a")], NOW), false);
  assert.equal(K.canAskForRecovery([req("a", { expires_at: iso(NOW - 1) })], NOW), true, "expired on this page's clock");
  for (const status of ["APPROVED", "REJECTED", "EXPIRED"]) assert.equal(K.canAskForRecovery([req("a", { status })], NOW), true, status);
  assert.equal(K.canAskForRecovery([], NOW), true);
  const ask = fn(SCREENS, "LostKeyRecovery");
  assert.ok(ask.includes("{canAskForRecovery(own, now) && ("));
  assert.ok(ask.includes("if ((err instanceof ApiError && err.status === 409) || temporaryFailure(err)) await recovery.reload();"));
  assert.ok(ask.includes("setProblem(recoveryErrorText(err) ?? errText(err));"));
});

/* ---------------------------------------------------------------------------------- 3. your own requests */
test("3. your own requests: each status as the server reports it, newest first, each once, only your own", () => {
  assert.equal(K.recoveryState(req("a"), NOW), "pending");
  assert.equal(K.recoveryState(req("a", { expires_at: iso(NOW) }), NOW), "expired", "at its expiry, as the server judges it (<=)");
  assert.equal(K.recoveryState(req("a", { expires_at: iso(NOW - 1) }), NOW), "expired");
  assert.equal(K.recoveryState(req("a", { status: "EXPIRED" }), NOW), "expired");
  assert.equal(K.recoveryState(req("a", { status: "APPROVED" }), NOW), "approved");
  assert.equal(K.recoveryState(req("a", { status: "REJECTED" }), NOW), "rejected");
  assert.equal(K.recoveryState(req("a", { expires_at: "not a time" }), NOW), null, "never shown as waiting, nor decided");
  assert.equal(K.recoveryState(req("a", { status: "COMPLETED" }), NOW), null, "no status the server does not send");
  const list = { own: [req("old", { actor_id: "me", created_at: iso(NOW - 5 * HOUR), status: "REJECTED" }), req("new", { actor_id: "me" }),
    req("new", { actor_id: "me", status: "APPROVED" }), req("theirs")], awaiting_decision: [] };
  assert.deepEqual(ids(K.ownRequests(list, "me")), ["new", "old"]);
  assert.equal(K.ownRequests(list, "me")[0].status, "PENDING", "the first listing of a repeated request decides");
  assert.deepEqual(ids(K.ownRequests(list)), ["new", "theirs", "old"], "with no account to compare, the server's own list as it is");
  assert.deepEqual(K.ownRequests(null, "me"), []);
  // An answer of another shape is not a list; entries that are not requests (an unknown status included) are left out.
  for (const bad of [null, undefined, "x", [], {}, { own: [] }, { own: {}, awaiting_decision: [] }]) assert.equal(K.recoveryList(bad), null, JSON.stringify(bad));
  assert.deepEqual(K.recoveryList({ own: [req("a"), null, { request_id: "b" }, req("c", { status: "DONE" })], awaiting_decision: [] }),
    { own: [req("a")], awaiting_decision: [] });
  // The requester is told each state in words, and never of a state the server has no word for.
  const status = fn(SCREENS, "OwnRequestStatus");
  for (const s of ["pending", "approved", "rejected", "expired"]) assert.ok(status.includes(`case "${s}":`), s);
  assert.doesNotMatch(SCREENS + DATA, /COMPLETED|CONSUMED|"used"/);
  assert.ok(fn(SCREENS, "LostKeyRecovery").includes("{latest && state && <OwnRequestStatus r={latest} state={state} />}"));
  assert.ok(fn(SCREENS, "LostKeyRecovery").includes("Check status"), "the status can be read again");
});

/* ------------------------------------------------------------------------- 4. requests awaiting a decision */
test("4. requests awaiting your decision: other people's, still pending, each once, the soonest to expire first", () => {
  const list = { own: [], awaiting_decision: [
    req("late", { expires_at: iso(NOW + 20 * HOUR) }), req("soon", { expires_at: iso(NOW + HOUR) }), req("soon"),
    req("gone", { expires_at: iso(NOW - HOUR) }), req("decided", { status: "APPROVED" }), req("refused", { status: "REJECTED" }),
  ] };
  assert.deepEqual(ids(K.requestsToDecide(list, "sa-me", NOW)), ["soon", "late"]);
  assert.deepEqual(K.requestsToDecide(null, "sa-me", NOW), []);
  // The server lists only others' requests, pending and unexpired, and only to a holder of manage_organisations.
  const read = block(STEP_UP, '@router.get("/webauthn/recovery-requests")');
  assert.match(read, /waiting = \(\[_request_view\(r, now\) for r in rows if r\.actor_id != ctx\.actor\.actor_id and r\.status == "PENDING"\n\s+and ensure_utc\(r\.expires_at\) > now\] if _holds\(ctx, "manage_organisations"\) else \[\]\)/);
  assert.match(read, /return \{"own": own, "awaiting_decision": waiting\}/);
  // Each is shown with who asked (named from the staff directory when it was read), their reason and its times.
  const section = fn(SCREENS, "KeyRecoveryRequests");
  assert.ok(section.includes("const toDecide = requestsToDecide(list, me?.actor_id, now);"));
  assert.ok(section.includes("const who = (r: RecoveryRequest) => requesterLabel(r.actor_id, recovery.data?.names);"));
  assert.ok(section.includes("Their reason: “{r.reason}”"));
  assert.ok(section.includes("decide by {fmtDate(r.expires_at, true)}"));
  assert.equal(K.requesterLabel("sa-2", [{ actor_id: "sa-2", display_name: "Priya Sharma", email: "priya@example.test" }]), "Priya Sharma (priya@example.test)");
  assert.equal(K.requesterLabel("sa-2", [{ actor_id: "sa-2", display_name: "Priya Sharma" }]), "Priya Sharma");
  assert.equal(K.requesterLabel("sa-2", [{ actor_id: "sa-2", display_name: "  " }]), "Zoiko staff account sa-2");
  assert.equal(K.requesterLabel("sa-2", null), "Zoiko staff account sa-2");
  assert.equal(K.requesterLabel("sa-2", [{ actor_id: "sa-3", display_name: "Someone else" }]), "Zoiko staff account sa-2");
});

/* ------------------------------------------------------------------------------------ 5. self-approval */
test("5. self-approval: never offered by the list rule or the screen, refused by the server and the database", () => {
  const list = { own: [req("mine", { actor_id: "sa-me" })], awaiting_decision: [req("mine", { actor_id: "sa-me" }), req("other")] };
  assert.deepEqual(ids(K.requestsToDecide(list, "sa-me", NOW)), ["other"], "your own request is never offered, even if listed");
  assert.deepEqual(K.requestsToDecide(list, null, NOW), [], "with the signed-in account unknown, nothing is offered");
  assert.deepEqual(K.requestsToDecide(list, "", NOW), []);
  // Decision buttons come only from that rule; your own requests are listed without any.
  const section = fn(SCREENS, "KeyRecoveryRequests");
  assert.equal(section.match(/onClick=\{\(\) => open\(r, "(approve|reject)"\)\}/g).length, 2);
  ordered(section, ["{toDecide.map((r) => (", 'open(r, "reject")', 'open(r, "approve")', "{own.map((r) => ("], "KeyRecoveryRequests");
  const ownList = section.slice(section.indexOf("{own.map((r) => ("), section.indexOf("</ul>", section.indexOf("{own.map((r) => (")));
  assert.doesNotMatch(ownList, /onClick|Approve|Reject|<Button/);
  // The server: the requester can never decide (403 SELF_APPROVAL_FORBIDDEN), and the database refuses it too.
  assert.match(block(STEP_UP, "def _decidable("), /if r\.actor_id == ctx\.actor\.actor_id:[^\n]*\n\s+raise ctx\.deny\("SELF_APPROVAL", [^\n]*\n\s+public=\{"error": "SELF_APPROVAL_FORBIDDEN",/);
  assert.match(MODELS, /CheckConstraint\("decided_by IS NULL OR decided_by <> actor_id", name="ck_auth_recovery_request_independent"\)/);
  assert.equal(K.recoveryErrorText(refusal(403, "SELF_APPROVAL_FORBIDDEN")), K.RECOVERY_ERRORS.SELF_APPROVAL_FORBIDDEN);
  // Only a holder of manage_organisations, a human on the platform, decides. The local-development MFA pause wraps that
  // rule: it is applied first, and the pause can then only refuse (409 MFA_PAUSED).
  assert.match(STEP_UP, /^RECOVERY_APPROVER = _unless_paused\(authorize\("manage_organisations", human=True, platform=True\)\)$/m);
  assert.match(block(STEP_UP, "def _unless_paused("), /def paused_guard\(ctx: Ctx = Depends\(guard\)\) -> Ctx:\n\s+if mfa_pause\.paused\(\):\n\s+raise HTTPException\(409, mfa_pause\.MFA_PAUSED\)\n\s+return ctx\n/);
});

/* ------------------------------------------------------------------------------------------ 6. approving */
test("6. approving: the approver's own key, for exactly this request, then the code from the server's own answer", () => {
  const approve = fn(SCREENS, "ApproveRecovery");
  ordered(approve, [
    "if (!text || running.current) return;",
    "if (typeof window === \"undefined\" || !webauthnAvailable(window)) {",
    "api<Challenge<RequestOptionsJSON>>(recoveryPath(request.request_id, \"approval/options\"), { method: \"POST\" })",
    "expiry = AbortSignal.timeout(confirmationWindowMs(o?.public_key));",
    "navigator.credentials.get({ publicKey: requestOptions(o.public_key), signal: expiry })",
    "const credential = assertionJSON(",
    "api<unknown>(recoveryPath(request.request_id, \"approve\"), { method: \"POST\", json: { challenge_id: o.challenge_id, credential, reason: text } })",
    "onChanged();",
    "const a = approvedRecovery(answer, request.request_id);",
    "if (a) setApproved(a); else setProblem(APPROVAL_WITHOUT_CODE);",
  ], "ApproveRecovery");
  // The server binds the key's answer to this request, this session and one use (an APPROVE_RECOVERY challenge).
  assert.match(block(STEP_UP, '@router.post("/webauthn/recovery-requests/{request_id}/approval/options")'),
    /_authorisation\(ctx, sid, "APPROVE_RECOVERY", keys, subject_id=r\.request_id\)/);
  assert.match(block(STEP_UP, '@router.post("/webauthn/recovery-requests/{request_id}/approve")'),
    /_take_challenge\(ctx, body\.challenge_id, "APPROVE_RECOVERY", sid, failed, error, subject_id=r\.request_id\)\n\s+key = _verify_assertion\(/);
  // The key prompt: cancelled, timed out or refused in the browser, or the challenge run out, each said, nothing approved.
  assert.ok(approve.includes("setProblem(expiry?.aborted ? expiredText(stated) : browserKeyProblem(err) ??"));
  assert.ok(approve.includes("loading={busy}") && approve.includes("Approve with my security key"));
  assert.deepEqual(K.approvedRecovery({ request_id: "r-1", status: "APPROVED", recovery_code: DISPLAYED, code_id: "c-1", code_expires_at: "2026-12-16T10:30:00Z" }, "r-1"),
    { request_id: "r-1", recovery_code: DISPLAYED, code_expires_at: "2026-12-16T10:30:00Z" });
  for (const code of ["RECOVERY_APPROVAL_FAILED", "RECOVERY_NOT_POSSIBLE", "MFA_NOT_ENROLLED", "RECOVERY_REQUEST_DECIDED", "RECOVERY_REQUEST_EXPIRED", "RECOVERY_REQUEST_NOT_FOUND"]) {
    assert.equal(K.recoveryErrorText(refusal(code === "RECOVERY_APPROVAL_FAILED" ? 400 : 409, code)), K.RECOVERY_ERRORS[code], code);
  }
});

/* ------------------------------------------------------------------------------------------- 7. rejecting */
test("7. rejecting: a reason, confirmed with the rejecter's own security key as the server requires, and the request leaves the list", () => {
  const reject = block(STEP_UP, '@router.post("/webauthn/recovery-requests/{request_id}/reject")');
  // The server (T4-11): an X-Step-Up confirmation of REJECT_RECOVERY on this very request, for this exact body, consumed
  // once the request row is locked; no challenge of its own and no credential in the body (the platform-write path).
  assert.match(STEP_UP, /^REJECT_RECOVERY = "recovery_request\.reject"$/m);
  assert.match(STEP_UP, /security\.register_step_up_action\(REJECT_RECOVERY, "request_id", "Reject a security-key recovery request"/);
  assert.match(reject, /r = _decidable\(ctx, request_id, lock=True\)\n\s+ctx\.step_up_body = raw\n\s+consume_action_proof\(ctx, REJECT_RECOVERY, r\.request_id\)/);
  assert.doesNotMatch(reject, /_take_challenge|_verify_assertion/, "no challenge of its own: the platform-write confirmation");
  assert.match(reject, /r\.status, r\.decided_by, r\.decided_at = "REJECTED", ctx\.actor\.actor_id, now/);
  // The page sends the reason through lib/api.ts, which answers STEP_UP_REQUIRED with the shared confirmation (the request
  // named by recoveryConfirmSubject) and the key, then sends the same body again; the dialog never prompts for a key itself.
  const dialog = fn(SCREENS, "RejectRecovery");
  ordered(dialog, [
    "if (!text || running.current) return;",
    "api<unknown>(recoveryPath(request.request_id, \"reject\"), { method: \"POST\", json: { reason: text }, confirmSubject: subject })",
    "onChanged();",
    "onRejected(`Recovery request from ${who} rejected. No code was issued; they can ask again.`);",
  ], "RejectRecovery");
  assert.doesNotMatch(dialog, /navigator\.credentials/, "the key is asked once, by lib/api.ts's confirmation");
  assert.ok(dialog.includes('"Reject with my security key"') && dialog.includes('"Waiting for your security key…"'));
  assert.ok(dialog.includes("Rejecting needs your own security key."));
  assert.doesNotMatch(dialog, /asks no (security )?key|"Reject request"|"Rejecting…"/, "no copy saying no key is needed");
  assert.ok(fn(SCREENS, "KeyRecoveryRequests").includes("subject: recoveryConfirmSubject(request, recovery.data?.names)"));
  assert.ok(dialog.includes("if (requestNoLongerPending(err) || temporaryFailure(err)) onChanged();"));
  assert.ok(dialog.includes("const close = () => { if (!busy) onClose(); };"), "not closed while it is being sent");
  // The outcome is announced where it is written.
  assert.ok(fn(SCREENS, "KeyRecoveryRequests").includes('<p role="status" aria-live="polite" className="sr-only">{notice ?? ""}</p>'));
});

/* ------------------------------------------------------------- M2. the rejection's key confirmation names the request */
test("M2: the rejection's key confirmation names the recovery request by who asked, or by its kind, never by an ID", async () => {
  const { confirmTargetName, targetText } = await import("./actionConfirmation.ts");
  const r = req("r-7");  // asked by account "sa-other"
  const staff = [{ actor_id: "sa-other", display_name: "Priya Shah", email: "priya@zoiko.example" }];
  // Named as the approver's list names the person (requesterLabel), for this very request's ID.
  assert.deepEqual(K.recoveryConfirmSubject(r, staff), { id: "r-7", name: "Priya Shah (priya@zoiko.example)" });
  assert.deepEqual(K.recoveryConfirmSubject(r, [{ actor_id: "sa-other", display_name: " Priya Shah " }]), { id: "r-7", name: "Priya Shah" });
  // When the staff directory does not name them, no subject: never "Zoiko staff account <id>".
  for (const none of [null, undefined, [], [{ actor_id: "someone-else", display_name: "Other" }], [{ actor_id: "sa-other", display_name: "  " }],
    [{ actor_id: "sa-other", display_name: 7 }]]) {
    assert.equal(K.recoveryConfirmSubject(r, none), undefined, JSON.stringify(none));
  }
  // The server states the target as the request itself: kind "Recovery request", its request_id (TARGET_KIND).
  assert.match(STEP_UP, /^TARGET_KIND = \{[\s\S]*?"request_id": "Recovery request"\}/m);
  const target = { kind: "Recovery request", id: "r-7" };
  assert.equal(targetText(target, confirmTargetName(target, K.recoveryConfirmSubject(r, staff))), "Priya Shah (priya@zoiko.example)");
  // Unnamed: the kind's own phrase, not the generic fallback, and no ID of the request or the account.
  const unnamed = targetText(target, confirmTargetName(target, K.recoveryConfirmSubject(r, null)));
  assert.equal(unnamed, "The recovery request you are deciding");
  assert.ok(!unnamed.includes("r-7") && !unnamed.includes("sa-other"));
  // A name given for another request is never shown as this one's.
  assert.equal(confirmTargetName({ kind: "Recovery request", id: "r-8" }, K.recoveryConfirmSubject(r, staff)), null);
  // Every kind of target the server names has a phrase of its own, so no confirmation falls back to "The record you selected".
  const kinds = [...STEP_UP.match(/^TARGET_KIND = \{([\s\S]*?)\}/m)[1].matchAll(/: "([^"]+)"/g)].map((m) => m[1]);
  assert.ok(kinds.includes("Recovery request"), kinds.join(", "));
  for (const kind of kinds) assert.notEqual(targetText({ kind, id: "x" }, null), "The record you selected", kind);
});

/* ---------------------------------------------------------------------------------- 8. the recovery code */
test("8. the recovery code: shown once from the server's answer, never made up, never stored, kept until the approver has it", () => {
  for (const [answer, why] of [
    [null, "no answer"], ["APPROVED", "not an object"], [{ request_id: "r-1", status: "APPROVED" }, "no code"],
    [{ request_id: "r-1", status: "APPROVED", recovery_code: "" }, "an empty code"], [{ request_id: "r-1", status: "APPROVED", recovery_code: 7 }, "not text"],
    [{ request_id: "r-1", status: "PENDING", recovery_code: DISPLAYED }, "not approved"],
    [{ request_id: "r-2", status: "APPROVED", recovery_code: DISPLAYED }, "another request's"],
    [{ request_id: "r-1", status: "APPROVED", recovery_code: "X".repeat(65) }, "too long to be a code"],
  ]) assert.equal(K.approvedRecovery(answer, "r-1"), null, why);
  assert.equal(K.approvedRecovery({ request_id: "r-1", status: "APPROVED", recovery_code: DISPLAYED }, "r-1").code_expires_at, null);
  // The code as shown is one the requester can type back: the server's display form canonicalises to the code.
  assert.match(block(ENROLMENT, "def display("), /return "-"\.join\(code\[i:i \+ 4\] for i in range\(0, len\(code\), 4\)\)/);
  assert.equal(enrolmentCode(DISPLAYED), CODE);
  assert.equal(enrolmentCode(DISPLAYED.toLowerCase().replaceAll("-", " ")), CODE);
  // Never stored, logged, put in an address or a toast, here or in the read.
  // (The code itself, not its comments, which say so.)
  const code = (src) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
  for (const [name, src] of [["KeyRecovery.tsx", SCREENS], ["keyRecoveryData.ts", DATA]]) {
    assert.doesNotMatch(code(src), /localStorage|sessionStorage|console\.|useToast|toast\(|router\.|location\.|history\.|indexedDB|document\.cookie/, name);
  }
  // Held only in the approval dialog: its answer is the only place the code is read.
  const approve = fn(SCREENS, "ApproveRecovery");
  assert.equal(SCREENS.split("recovery_code").length - 1, approve.split("recovery_code").length - 1);
  assert.ok(approve.includes("const [approved, setApproved] = useState<ApprovedRecovery | null>(null);"));
  // The dialog does not close (Escape, the backdrop, Close) while the approval runs, nor before the approver says they
  // have the code; closing drops it.
  assert.ok(approve.includes("if (busy || (approved && !kept)) return;\n    setApproved(null);\n    onClose();"));
  assert.ok(approve.includes('footer={<Button variant="primary" disabled={!kept} onClick={close}>Done</Button>}>'));
  assert.ok(approve.includes("<Modal open onClose={close} title=\"Recovery code\""));
  assert.ok(approve.includes("It is shown only now: it is not stored anywhere and can&apos;t be shown again."));
  assert.ok(approve.includes("navigator.clipboard.writeText(approved.recovery_code)"), "copying is the approver's choice, by a button");
  // The server shows it once: the list never carries a code.
  assert.doesNotMatch(block(STEP_UP, "def _request_view("), /code/);
});

/* ----------------------------------------------------------------- 9, 10. a code the server does not accept */
test("9-10. an invalid, expired or used recovery code is said in one way, as the server answers every one of them", () => {
  const take = block(ENROLMENT, "def take_code(");
  for (const why of ["CODE_INVALID", "CODE_REVOKED", "CODE_ALREADY_USED", "CODE_EXPIRED", "CODE_NOT_APPLICABLE"]) assert.ok(take.includes(`"${why}"`), why);
  assert.match(take, /if ensure_utc\(row\.expires_at\) <= _now\(\):\n\s+return None, "CODE_EXPIRED"/);
  // Both registration calls answer each of them alike: 400 ENROLMENT_CODE_INVALID.
  for (const marker of ['@router.post("/webauthn/registration/options")', '@router.post("/webauthn/registration", status_code=201)']) {
    assert.match(block(STEP_UP, marker), /raise _failed\(ctx, failed, why, error="ENROLMENT_CODE_INVALID", message=CODE_INVALID_MESSAGE\)/, marker);
  }
  for (const status of [400]) {
    const e = refusal(status, "ENROLMENT_CODE_INVALID");
    assert.equal(K.recoveryErrorText(e, true), K.RECOVERY_CODE_REFUSED);
    assert.equal(K.recoveryErrorText(e), null, "outside the recovery registration, the application's own wording stays");
  }
  assert.match(K.RECOVERY_CODE_REFUSED, /expired or already been used/);
  assert.match(K.RECOVERY_CODE_REFUSED, /ask for recovery again/);
  // StepUp.tsx uses those words for the recovery registration only (the first key keeps its own).
  assert.ok(STEP_UP_TSX.includes("}, recovery ? (e) => recoveryErrorText(e, true) : undefined);"));
  assert.ok(STEP_UP_TSX.includes("setProblem(browserKeyProblem(e, next === \"registering\") ?? refusal?.(e) ?? errText(e));"));
  // The button waits for a whole code; whether it is valid only the server says.
  assert.equal(enrolmentCode("ABCD-EFGH"), null);
  assert.equal(enrolmentCode("ABCD-EFGH-IJKL-MNOP-QRST-UVWX-YZ23-4560"), null, "0 is not in the code's alphabet");
  // An expired request (as opposed to an expired code) is refused when decided, and said so.
  assert.match(block(STEP_UP, "def _decidable("), /if ensure_utc\(r\.expires_at\) <= _now\(\):\n\s+raise HTTPException\(409, \{"error": "RECOVERY_REQUEST_EXPIRED"/);
  assert.match(K.RECOVERY_ERRORS.RECOVERY_REQUEST_EXPIRED, /expired before it was decided/);
});

/* ---------------------------------------------------------------- 11. registering the replacement key */
test("11. the replacement key: the first-key calls with the recovery code, success said only after the server's 201", () => {
  // The server takes a RECOVERY code while lost keys are still on the account (only a first-key code is refused then), asks
  // no confirmation from an existing key with it, and on registering revokes every earlier key and ends other sessions.
  assert.match(block(ENROLMENT, "def take_code("), /if row\.purpose == FIRST_KEY and has_keys:\n\s+return None, "CODE_NOT_APPLICABLE"/);
  assert.match(block(STEP_UP, '@router.post("/webauthn/registration/options")'), /if existing and not code:\n\s+out\["authorisation"\] = _authorisation\(ctx, sid, "ADD_KEY", existing\)/);
  assert.match(block(STEP_UP, '@router.post("/webauthn/registration", status_code=201)'),
    /if code_row\.purpose == RECOVERY:[^\n]*\n\s+for k in existing:\n\s+k\.revoked_at = now\n[\s\S]*?_end_other_sessions\(ctx, sid, now\)/);
  const panel = fn(STEP_UP_TSX, "StepUpPanel");
  ordered(panel, [
    "const register = (recovery: boolean) => run(\"registering\", async () => {",
    "if (!enrolment_code) return;",
    "\"/auth/webauthn/registration/options\", { method: \"POST\", json: { enrolment_code } }",
    "navigator.credentials.create({ publicKey: creationOptions(o.public_key) })",
    "await api(\"/auth/webauthn/registration\", {",
    "setRegistered(recovery ? \"recovery\" : \"first\");",
    "setRecovering(false);",
    "await load();",
  ], "register");
  assert.ok(panel.includes("onClick={() => void register(true)}"));
  assert.ok(panel.includes("onSubmit={(e) => { e.preventDefault(); void register(false); }}"), "the first key has its own form (keyEnrolment.test.mjs)");
  assert.ok(panel.includes("Replacement security key registered. Your earlier keys no longer work and your other sessions have ended. Now use the new key to confirm."));
  // Entering or leaving recovery carries no code from one form to the other; nothing changes while a prompt is open.
  assert.match(panel, /const recover = \(on: boolean\) => \{\n\s+if \(phase !== "idle"\) return;\n\s+setRecovering\(on\);\n\s+setCode\(""\);/);
  // The sign-in panel registers no further key (Your Access does, T9): it never sends a confirmation from an existing key.
  assert.doesNotMatch(STEP_UP_TSX, /authorisation/);
});

/* ------------------------------------------------------------------------------- 12. the Action Queue */
test("12. the Action Queue lists each request awaiting your decision once, as Action required, linking to the decision", () => {
  assert.match(QUEUE, /export const RECOVERY = "GET \/api\/auth\/webauthn\/recovery-requests";/);
  assert.equal("GET /api" + K.RECOVERY_REQUESTS, "GET /api/auth/webauthn/recovery-requests");
  const items = fn(QUEUE, "recoveryItems");
  assert.ok(items.includes("return requestsToDecide(list, me, now).map((r) => ({"));
  assert.ok(items.includes("key: `recovery:${r.request_id}`, reason: \"key-recovery\", classification: \"ACTION_REQUIRED\", category: \"staff\","));
  assert.ok(items.includes("action: { label: \"Go to key recovery\", href: \"/admin/users#key-recovery\","));
  assert.ok(items.includes("source: RECOVERY,"));
  assert.ok(fn(QUEUE, "queueItems").includes("...(recovery ? recoveryItems(recovery.list, recovery.names, me, now) : [])"));
  // The link's target exists on the page it names (Your Access, the default tab).
  assert.ok(SCREENS.includes('<div id="key-recovery" className="scroll-mt-24">'));
  assert.ok(USERS.includes("<KeyRecoveryRequests recovery={recovery} />"));
  assert.ok(USERS.includes('const recovery = useRecoveryRequests({ names: true, enabled: wanted("access") });'));
  // Read with the queue's other per-visit read, on mounting and Refresh; the queue is whole only with all three sources.
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.ok(hook.includes("const { list, names, readAt } = await readRecoveryRequests({ fresh, names: true });"));
  assert.ok(hook.includes("const [orgs, sessions, recovery] = await Promise.all([orgsRead, readSessions(), readRecovery(fresh)]);"));
  assert.ok(hook.includes("complete: !!(orgs && own.sessions && rec.recovery)"));
  assert.match(fn(QUEUE, "failedSources"), /q\.recoveryError && \{ name: "Security-key recovery requests", source: RECOVERY, error: q\.recoveryError \}/);
  assert.match(QUEUE, /export const nothingLoaded = \(q: Load\) => !q\.orgs && !q\.sessions && !q\.recovery;/);
  // A category of its own, with its own tab and source row on the queue page.
  assert.match(QUEUE, /staff: \{ label: "Staff access", icon: KeyRound \},/);
  assert.ok(ACTION_QUEUE.includes('{ value: "staff", label: CATEGORY.staff.label, icon: CATEGORY.staff.icon, count: filtered("staff").length },'));
  assert.ok(ACTION_QUEUE.includes('["Security-key recovery requests", RECOVERY, q.recoveryError ? "not loaded"'));
  // The Command Center counts the same items, so the two screens agree.
  assert.ok(fn(COMMAND, "queueKpi").includes('${count(reasonCount(q.items, "key-recovery"), "key-recovery request")}'));
  assert.ok(fn(COMMAND, "queueKpi").includes('!q.recovery && "recovery requests"'));
  assert.ok(ACTION_QUEUE.includes('count(reasonCount(items, "key-recovery"), "key-recovery request")'));
  // No repeated reads: the directory only when someone else's request waits, and no timer that reads anything.
  assert.ok(DATA.includes("if (names && list.awaiting_decision.length) {"));
  assert.doesNotMatch(QUEUE + DATA, /setInterval/);
});

/* ---------------------------------------------------------- 13. decided and expired requests leave the counts */
test("13. decided and expired requests leave the pending counts, on the server's word and on this page's clock", () => {
  const list = { own: [], awaiting_decision: [req("a", { expires_at: iso(NOW + HOUR) }), req("b", { expires_at: iso(NOW + 3 * HOUR) })] };
  assert.deepEqual(ids(K.requestsToDecide(list, "sa-me", NOW)), ["a", "b"]);
  assert.equal(K.nextRecoveryExpiry(list.awaiting_decision, NOW), NOW + HOUR);
  assert.deepEqual(ids(K.requestsToDecide(list, "sa-me", NOW + HOUR)), ["b"], "gone the moment its expiry passes");
  assert.equal(K.nextRecoveryExpiry(list.awaiting_decision, NOW + HOUR), NOW + 3 * HOUR);
  assert.deepEqual(K.requestsToDecide(list, "sa-me", NOW + 3 * HOUR), []);
  assert.equal(K.nextRecoveryExpiry(list.awaiting_decision, NOW + 3 * HOUR), null);
  assert.equal(K.nextRecoveryExpiry([req("x", { status: "APPROVED" }), req("y", { status: "REJECTED" })], NOW), null, "decided ones are not waited for");
  assert.equal(K.nextRecoveryExpiry(null, NOW), null);
  // The page's clock: read again just after each expiry, with no request; the queue's items are judged by it.
  const clock = fn(DATA, "useRecoveryClock");
  assert.ok(clock.includes("const next = nextRecoveryExpiry([...(list?.own ?? []), ...(list?.awaiting_decision ?? [])], now);"));
  assert.ok(clock.includes("setTimeout(() => setNow(Date.now()), "));
  assert.ok(clock.includes("return () => clearTimeout(timer);"));
  assert.doesNotMatch(clock, /\bapi\s*[<(]|reload\(|fetch\(/);
  const hook = fn(QUEUE, "usePlatformQueue");
  assert.ok(hook.includes("const recoveryNow = useRecoveryClock(rec.recovery?.list);"));
  // T11: one clock for the queue, the later reading of the recovery clock and the appointment requests' clock, so a
  // recovery request still drops out the moment its expiry passes.
  assert.ok(hook.includes("const now = Math.max(recoveryNow, appointmentsNow);"));
  assert.ok(hook.includes("useMemo(() => queueItems(orgs, own.sessions, rec.recovery, actorId, now, staff),\n    [orgs, own.sessions, rec.recovery, actorId, now, staff])"));
  // After any decision, or a refusal saying the request is no longer pending, the list is read again.
  assert.ok(fn(SCREENS, "KeyRecoveryRequests").includes("const changed = useCallback(() => { void reload(); }, [reload]);"));
  for (const code of ["RECOVERY_REQUEST_NOT_FOUND", "RECOVERY_REQUEST_DECIDED", "RECOVERY_REQUEST_EXPIRED"]) assert.equal(K.requestNoLongerPending(refusal(409, code)), true, code);
  for (const code of ["RECOVERY_APPROVAL_FAILED", "SELF_APPROVAL_FORBIDDEN", "RECOVERY_NOT_POSSIBLE"]) assert.equal(K.requestNoLongerPending(refusal(409, code)), false, code);
  assert.equal(K.requestNoLongerPending(new ApiError(0, null, undefined, "POST", "network")), false);
});

/* --------------------------------------------------------------------- 14. failures of every kind */
test("14. failures: an unreadable or failed read shows no list, a failed name lookup hides no request, a lost answer is unknown", () => {
  // An answer that is not the list is an unreadable answer, never an empty list.
  assert.ok(DATA.includes('if (!list) throw new ApiError(0, null, undefined, "GET", "malformed");'));
  // A failed read clears the list (an out-of-date list is not shown as current); the screens say so with a retry.
  assert.ok(fn(DATA, "useRecoveryRequests").includes("if (mine === seq.current) setState({ data: null, error: e, loading: false });"));
  assert.ok(fn(SCREENS, "KeyRecoveryRequests").includes('<ErrorState compact error={recovery.error} title="Recovery requests could not be loaded" onRetry={() => void recovery.reload()} />'));
  assert.ok(fn(SCREENS, "LostKeyRecovery").includes('<Alert tone="critical" title="Your recovery requests could not be checked">'));
  // The staff directory failing only costs the names.
  assert.match(fn(DATA, "readRecoveryRequests"), /\} catch \{\n\s+staff = null;\n\s+\}/);
  // An approval whose answer did not arrive after the key confirmed it: the outcome is unknown, and said so; the list is
  // read again. Before that step nothing was approved, and the refusal is worded as such.
  const approve = fn(SCREENS, "ApproveRecovery");
  assert.ok(approve.includes("} else if (step === \"approve\" && temporaryFailure(err)) {\n        setProblem(APPROVAL_OUTCOME_UNKNOWN);\n        onChanged();"));
  assert.ok(approve.includes("setProblem(recoveryErrorText(err) ?? errText(err));\n        if (requestNoLongerPending(err)) onChanged();"));
  for (const e of [new ApiError(0, null, undefined, "POST", "network"), new ApiError(0, null, undefined, "POST", "timeout"), new ApiError(503, null, undefined, "POST")]) {
    assert.equal(temporaryFailure(e), true);
  }
  assert.equal(temporaryFailure(refusal(409, "RECOVERY_REQUEST_DECIDED")), false);
  assert.match(errText(new ApiError(0, null, undefined, "POST", "network")), /isn't known whether this was saved/);
  // Refusals are worded here, never with the server's own text (written for the audit trail); anything else falls back to
  // the application's wording.
  for (const code of Object.keys(K.RECOVERY_ERRORS)) {
    const text = K.recoveryErrorText(refusal(409, code));
    assert.ok(text && !text.includes("server text"), code);
  }
  assert.equal(K.recoveryErrorText(refusal(409, "SOMETHING_ELSE")), null);
  assert.equal(K.recoveryErrorText(new ApiError(0, null, undefined, "POST", "network")), null);
  assert.equal(K.recoveryErrorText(null), null);
  // Every code worded here is one the server sends.
  for (const code of Object.keys(K.RECOVERY_ERRORS)) {
    const src = code === "MFA_REQUIRED" ? SECURITY : STEP_UP;
    // RECOVERY_APPROVAL_FAILED is passed to the shared challenge and assertion checks as `error`, not written in place.
    const sent = code === "RECOVERY_APPROVAL_FAILED"
      ? /failed, error = "auth\.recovery_approval_failed", "RECOVERY_APPROVAL_FAILED"/.test(block(src, '@router.post("/webauthn/recovery-requests/{request_id}/approve")'))
      : src.includes(`"error": "${code}"`);
    assert.ok(sent, `${code} is sent by the backend`);
  }
});
