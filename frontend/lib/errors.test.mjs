// lib/errors.ts: the application's classification and wording of failures (H15). No test framework is installed in this
// frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/errors.test.mjs
// The backend source is only read: its permission refusals (security.py, iam.py), its ValueError handler (main.py) and
// its binary responses (routers/) are compared with what the wording assumes, and the frontend's own source is read to
// check that lib/api.ts is wired to these rules. lib/api.ts itself is run against a stand-in fetch for the two ways of
// reading an answer: api() for JSON and download() for files. What the two download endpoints really answer, served and
// refused, is tested on the backend: tests/test_evidence_package_integrity.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  ApiError, CHECK_BEFORE_RETRY, ERROR_TITLE, PERMISSION_REFUSALS, describeDetail, errText, errorKind, isAccessDenied, isNotFound,
  isWriteMethod, noAnswerError, retryHelps, temporaryFailure,
} from "./errors.ts";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");
const SECURITY = read("../../backend/app/security.py");
const IAM = read("../../backend/app/iam.py");
const MAIN = read("../../backend/app/main.py");
const API_TS = read("./api.ts");

// lib/api.ts imports without extensions, and lib/actor.tsx (React context, JSX) only for its hook, which is not used here.
registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "./actor") return { url: "data:text/javascript,export const useActor = () => ({});", shortCircuit: true };
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const { api, download } = await import("./api.ts");

const err = (status, detail = null, method = "GET", extra = {}) => Object.assign(new ApiError(status, detail, extra.reference, method, extra.noAnswer));
const KINDS = Object.keys(ERROR_TITLE);

/* -------------------------------------------------------------------------------------------- the error itself */
test("ApiError: status 0 always says why there was no answer; other statuses never do", () => {
  assert.equal(new ApiError(0, null).noAnswer, "network");
  assert.equal(new ApiError(0, null, undefined, "GET", "timeout").noAnswer, "timeout");
  assert.equal(new ApiError(500, "x", undefined, "GET", "timeout").noAnswer, undefined);
  const e = new ApiError(409, { error: "X" }, { label: "Request ID", value: "r-1" }, "POST");
  assert.equal(e.name, "ApiError");
  assert.equal(e.method, "POST");
  assert.ok(e instanceof Error);
});

test("noAnswerError: a network failure or the client's time limit becomes ApiError(0) with the method; aborts stay as they were", () => {
  const net = noAnswerError(new TypeError("Failed to fetch"), "POST");
  assert.ok(net instanceof ApiError);
  assert.deepEqual([net.status, net.noAnswer, net.method], [0, "network", "POST"]);
  const late = noAnswerError(new DOMException("signal timed out", "TimeoutError"), "GET");
  assert.deepEqual([late.status, late.noAnswer, late.method], [0, "timeout", "GET"]);
  const abort = new DOMException("aborted", "AbortError");
  assert.equal(noAnswerError(abort, "GET"), abort, "an abort the caller asked for is rethrown unchanged");
  const other = new Error("boom");
  assert.equal(noAnswerError(other, "GET"), other);
});

/* ---------------------------------------------------------------------------------------------- classification */
test("every HTTP status the brief names has its own kind", () => {
  const cases = [
    [err(400, "bad"), "validation"], [err(422, [{ loc: ["body", "x"], msg: "m" }]), "validation"],
    [err(401, "Session is no longer valid; sign in again"), "session"],
    [err(403, "lacks permission 'read'"), "denied"],                             // a refused read
    [err(403, "Actor X lacks permission 'attest'.", "POST"), "denied"],           // a permission refusal of an action
    [err(403, "You cannot approve your own exception.", "POST"), "refused"],     // a business rule keeps its own kind
    [err(404, "control not found"), "not-found"], [err(409, "already fulfilled", "POST"), "conflict"],
    [err(408), "timeout"], [err(429), "rate-limited"], [err(500), "server"], [err(501), "server"],
    [err(502), "unavailable"], [err(503), "unavailable"], [err(504), "unavailable"], [err(418, "teapot"), "refused"],
    [err(0), "offline"], [err(0, null, "GET", { noAnswer: "timeout" }), "timeout"], [err(0, null, "GET", { noAnswer: "malformed" }), "malformed"],
    [new TypeError("Failed to fetch"), "offline"], [new TypeError("Cannot read properties of undefined (reading 'map')"), "unexpected"],
    [new DOMException("x", "AbortError"), "cancelled"], [new DOMException("x", "TimeoutError"), "timeout"],
    [new Error("anything"), "unexpected"], [null, "unexpected"], ["text", "unexpected"],
  ];
  for (const [e, kind] of cases) assert.equal(errorKind(e), kind, `${e?.status ?? e?.name ?? e} → ${kind}`);
  for (const k of KINDS) assert.ok(ERROR_TITLE[k] && !/HTTP|\d{3}/.test(ERROR_TITLE[k]), `${k} has a plain title`);
});

test("temporary failures (kept data, retry helps) versus definite answers", () => {
  for (const e of [err(0), err(0, null, "GET", { noAnswer: "timeout" }), err(0, null, "GET", { noAnswer: "malformed" }), err(408), err(429), err(500), err(503), new TypeError("Failed to fetch")]) {
    assert.equal(temporaryFailure(e), true, `${e.status ?? e.name} is temporary`);
  }
  for (const e of [err(400), err(401), err(403), err(404), err(409), err(422)]) assert.equal(temporaryFailure(e), false, `${e.status} is definite`);
  assert.equal(retryHelps(err(503)), true);
  assert.equal(retryHelps(err(404)), false);
  assert.equal(retryHelps(err(403)), false);
});

test("isWriteMethod, isAccessDenied, isNotFound", () => {
  for (const m of ["POST", "put", "PATCH", "DELETE"]) assert.equal(isWriteMethod(m), true, m);
  for (const m of ["GET", "HEAD", undefined, ""]) assert.equal(isWriteMethod(m), false, String(m));
  assert.equal(isAccessDenied(err(403, { error: "PASSWORD_CHANGE_REQUIRED" })), false);
  assert.equal(isNotFound(err(404)), true);
  assert.equal(isNotFound(err(403)), false);
});

/* ---------------------------------------------------------------------------------------------------- wording */
test("no answer: a read says try again; a write says it may have been saved and to check first", () => {
  assert.equal(errText(err(0)), "Couldn't reach the Zoiko Assure server. Check your connection and try again.");
  assert.match(errText(err(0, null, "POST")), /failed before it answered\. It isn't known whether this was saved, so check before trying again\./);
  assert.equal(errText(err(0, null, "GET", { noAnswer: "timeout" })), "The server took too long to answer. Try again in a moment.");
  assert.ok(errText(err(0, null, "PATCH", { noAnswer: "timeout" })).endsWith(CHECK_BEFORE_RETRY));
  assert.match(errText(err(0, null, "GET", { noAnswer: "malformed" })), /couldn't be read\. Try again/);
  assert.ok(errText(err(0, null, "POST", { noAnswer: "malformed" })).endsWith(CHECK_BEFORE_RETRY));
  // A raw fetch rejection (not through api()) is still described, as a read.
  assert.equal(errText(new TypeError("NetworkError when attempting to fetch resource.")), "Couldn't reach the Zoiko Assure server. Check your connection and try again.");
});

test("server faults: no internal detail, a reference when sent, and writes are never told simply to try again", () => {
  const read500 = errText(err(500, "Traceback (most recent call last): File app/x.py", "GET", { reference: { label: "Request ID", value: "rq-9" } }));
  assert.match(read500, /^The server couldn't complete this request \(HTTP 500\)\. Try again shortly; if it keeps happening, report it with the request ID shown\.$/);
  assert.doesNotMatch(read500, /Traceback|app\/x\.py/);
  assert.match(errText(err(500, { error: "LEDGER_FAULT" })), /Reference code: LEDGER_FAULT\./);
  const write500 = errText(err(500, null, "POST"));
  assert.ok(write500.includes(CHECK_BEFORE_RETRY) && !write500.includes("Try again shortly"), write500);
  assert.match(errText(err(503)), /^The service is temporarily unavailable \(HTTP 503\)\./);
  assert.match(errText(err(502, "<html><body>Bad gateway</body></html>")), /temporarily unavailable \(HTTP 502\)/);
});

test("4xx answers: validation names fields, permission refusals never show the server's words, rules keep theirs", () => {
  assert.equal(errText(err(422, [{ loc: ["body", "legal_name"], msg: "String should have at most 200 characters", input: "SECRET-INPUT" }], "PATCH")),
    "Some values were not accepted. legal_name: String should have at most 200 characters");
  assert.equal(errText(err(422, "reason must not be blank", "POST")), "reason must not be blank");  // main.py's ValueError → 422 sentence
  assert.equal(errText(err(400, null, "POST")), "The request was not accepted. Check the values and try again.");
  assert.equal(errText(err(400, "Unknown fact key", "POST")), "Unknown fact key");
  assert.equal(errText(err(403, "Actor Sam lacks permission 'read'.")), "You don't have access to this information.");
  assert.equal(errText(err(403, "Actor Sam lacks permission 'attest'.", "POST")), "You don't have permission to do this.");
  assert.equal(errText(err(403, "You cannot approve your own exception.", "POST")), "You cannot approve your own exception.");
  assert.equal(errText(err(404, "Not Found")), "The requested record was not found.");
  assert.equal(errText(err(404, "control not found")), "control not found");
  assert.equal(errText(err(409, null, "POST")), "This conflicts with the record's current state. Reload the page and try again.");
  assert.equal(errText(err(409, "Organisation is already SUSPENDED", "POST")), "Organisation is already SUSPENDED");
  assert.equal(errText(err(401)), "Your session has ended. Sign in again to continue.");
  assert.equal(errText(err(429)), "Too many requests. Wait a moment and try again.");
  assert.equal(errText(err(418)), "The request could not be completed (HTTP 418).");
  assert.equal(errText(err(400, "<!doctype html><title>Error</title>")), "The request was not accepted. Check the values and try again.", "never an HTML page");
});

test("faults in the page itself are never shown in their technical words; deliberate messages are kept", () => {
  for (const e of [new TypeError("Cannot read properties of undefined (reading 'map')"), new SyntaxError("Unexpected token < in JSON"),
    new RangeError("Invalid time value"), new ReferenceError("x is not defined")]) {
    assert.equal(errText(e), "Something went wrong on this page. Try again; if it keeps happening, reload the page.", e.name);
  }
  assert.equal(errText(new Error("The server did not acknowledge the upload. Nothing was recorded; try again.")),
    "The server did not acknowledge the upload. Nothing was recorded; try again.");
  assert.equal(errText(new DOMException("x", "AbortError")), "The request was cancelled.");
  assert.equal(errText({ some: "object" }), "Something went wrong. Try again.");
  assert.equal(errText("Plain text"), "Plain text");
  assert.equal(errText(null), "");
  // Never raw JSON for any kind of failure.
  for (const s of [400, 403, 404, 409, 422, 500]) assert.doesNotMatch(errText(err(s, { nested: { a: 1 } })), /[{}"]/, String(s));
});

test("describeDetail keeps server sentences and reports, never raw JSON or submitted input", () => {
  assert.equal(describeDetail({ message: "Refused", error: "STALE_EVALUATION" }), "Refused (STALE_EVALUATION)");
  assert.equal(describeDetail([{ loc: ["query", "q"], msg: "too long", input: "x".repeat(500) }]), "q: too long");
  assert.equal(describeDetail("<html>"), "");
});

/* ----------------------------------------------------------------------------------------------- backend drift */
test("each permission-refusal pattern matches a refusal the backend actually writes", () => {
  const messages = [...`${SECURITY}\n${IAM}`.matchAll(/deny\("([A-Z_]+)",\s*((?:f?"[^"]*"\s*)+)/g)].map((m) => [m[1], m[2].replace(/f?"|"\s*/g, "")]);
  assert.ok(messages.length >= 8, `found ${messages.length} deny messages`);
  for (const re of PERMISSION_REFUSALS) assert.ok(messages.some(([, text]) => re.test(text.replace(/\{[^}]*\}/g, "X"))), `${re} matches a backend refusal`);
  // Refusals that state a rule a person can act on stay readable (not hidden as "no permission").
  const self = messages.find(([code]) => code === "SELF_ASSIGNMENT")[1];
  assert.ok(!PERMISSION_REFUSALS.some((re) => re.test(self)), "self-assignment keeps its own explanation");
});

test("the backend's ValueError answer is a 422 with a sentence, which errText shows as written", () => {
  assert.match(MAIN, /@app\.exception_handler\(ValueError\)[\s\S]*?status_code=422, content=\{"detail": str\(exc\)\}/);
});

/** Every file under `dir` (relative to lib/) whose name matches. */
function filesUnder(dir, name) {
  const files = [];
  const walk = (at) => { for (const n of readdirSync(at)) { const p = join(at, n); if (statSync(p).isDirectory()) walk(p); else if (name.test(n)) files.push(p); } };
  walk(fileURLToPath(new URL(dir, import.meta.url)));
  return files;
}

test("non-JSON success answers exist only for downloads, which never go through api()", () => {
  // Whatever class builds it, a route that returns a response object of its own answers something other than JSON. Only
  // the downloads do, always as an attachment; a redirect (organisation sign-in) carries no body and is followed.
  const binary = [];
  for (const file of filesUnder("../../backend/app/routers", /\.py$/)) {
    for (const route of readFileSync(file, "utf8").replace(/\r\n/g, "\n").split(/^(?=@router\.)/m).slice(1)) {
      const answers = [...route.matchAll(/\breturn (\w*Response)\(/g)].map((m) => m[1]).filter((c) => c !== "JSONResponse" && c !== "RedirectResponse");
      if (!answers.length) continue;
      binary.push(route.match(/^@router\.(\w+)\("([^"]+)"/).slice(1).join(" "));
      assert.match(route, /Content-Disposition["']: f?["']attachment; filename=|\bfilename=/, `${binary.at(-1)} is an attachment`);
    }
  }
  assert.deepEqual(binary.sort(), ["get /evidence/{evidence_id}/download", "get /packages/{package_id}/download"]);
  const pages = ["../app", "../components", "../lib"].flatMap((d) => filesUnder(d, /\.tsx?$/)).map((f) => [f, readFileSync(f, "utf8")]);
  const reads = (fn) => pages.filter(([, src]) => new RegExp(`\\b${fn}(?:<[^>]*>)?\\(\\s*\`[^\`]*/download`).test(src)).map(([f]) => f);
  assert.deepEqual(reads("(?:api|useApi)"), [], "a download address read with api() would now be reported as an unreadable answer");
  assert.equal(reads("download").length, 2, "both downloads are read with download()");
});

/** Runs `fn` with fetch answering `answer`, in a page that records what was saved to disk: [file name, bytes]. */
async function saving(answer, fn) {
  const saved = [], blobs = new Map(), before = { fetch: globalThis.fetch, document: globalThis.document, create: URL.createObjectURL, revoke: URL.revokeObjectURL };
  globalThis.fetch = async () => answer();
  URL.createObjectURL = (b) => { const u = `blob:${blobs.size}`; blobs.set(u, b); return u; };
  URL.revokeObjectURL = () => {};
  globalThis.document = { createElement: () => ({ click() { saved.push([this.download, blobs.get(this.href)]); } }) };
  try { await fn(); } finally {
    globalThis.fetch = before.fetch; URL.createObjectURL = before.create; URL.revokeObjectURL = before.revoke;
    if (before.document === undefined) delete globalThis.document; else globalThis.document = before.document;
  }
  return Promise.all(saved.map(async ([name, blob]) => [name, [...new Uint8Array(await blob.arrayBuffer())]]));
}
const ZIP = [0x50, 0x4b, 3, 4, 0, 255];
const zip = () => new Response(new Uint8Array(ZIP), { status: 200, headers: { "content-type": "application/zip" } });

test("download() saves the bytes the server sent, unchanged", async () => {
  assert.deepEqual(await saving(zip, () => download("/packages/p/download", "p.zip")), [["p.zip", ZIP]]);
});

test("a refused download saves nothing and is raised with the server's words", async () => {
  const refusals = [[401, "Session has expired"], [403, "Your role cannot read this"], [404, "Not found"],
    [409, "The stored package does not match the package that was signed and recorded; it is not served (integrity incident)"]];
  for (const [status, detail] of refusals) {
    let raised;
    const saved = await saving(() => new Response(JSON.stringify({ detail }), { status, headers: { "content-type": "application/json" } }),
      () => download("/packages/p/download", "p.zip").catch((e) => { raised = e; }));
    assert.deepEqual(saved, [], `${status}: nothing is saved`);
    assert.ok(raised instanceof ApiError && raised.status === status, String(status));
    assert.deepEqual(raised.detail, detail);
  }
});

test("api() answers JSON only: a file read through it is an unreadable answer, never data", async () => {
  await saving(() => new Response('{"a":1}', { status: 200 }), async () => assert.deepEqual(await api("/packages"), { a: 1 }));
  await saving(zip, () => assert.rejects(api("/packages/p/download"), (e) => e instanceof ApiError && e.noAnswer === "malformed"));
});

/* --------------------------------------------------------------------------------------------- lib/api.ts wiring */
test("lib/api.ts raises these errors: method recorded, time limits, unreadable successes, no answer wrapped", () => {
  assert.match(API_TS, /from "\.\/errors"/);
  assert.match(API_TS, /export \{[\s\S]*ApiError[\s\S]*errText[\s\S]*isAccessDenied[\s\S]*isNotFound[\s\S]*\} from "\.\/errors";/);
  assert.match(API_TS, /const signal = opts\.signal \?\? AbortSignal\.timeout\(isWriteMethod\(method\) \? WRITE_TIMEOUT_MS : READ_TIMEOUT_MS\);/);
  assert.match(API_TS, /\.catch\(\(e: unknown\) => \{ throw noAnswerError\(e, method\); \}\)/);
  assert.match(API_TS, /if \(!readable\) throw new ApiError\(0, null, referenceOf\(res\.headers, null\), method, "malformed"\);/);
  // A refusal is raised as built; a platform write refused for want of a key confirmation is first sent again with one
  // (security review D2). Either way a 401 signs out first.
  assert.match(API_TS, /unauthorized\(res\.status, sent\);\n\s+const error = new ApiError\(res\.status[\s\S]*?\n\s+throw error;\n\s+\}/, "a 401 still signs out before the error is raised");
  const [read, write] = [Number(API_TS.match(/READ_TIMEOUT_MS = ([\d_]+)/)[1].replace(/_/g, "")), Number(API_TS.match(/WRITE_TIMEOUT_MS = ([\d_]+)/)[1].replace(/_/g, ""))];
  assert.ok(read >= 30_000 && write > read, `${read} / ${write}`);
  assert.doesNotMatch(API_TS, /export function errText|export class ApiError/, "one definition only, in lib/errors.ts");
});
