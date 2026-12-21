// lib/registryRetry.ts against the backend it talks to. Node's built-in runner, which strips the TypeScript types
// (Node 22.18 or later). From frontend/:
//     node --test lib/registryRetry.test.mjs
// The backend source is only read: the key header and error codes (engines/platform_retry.py) and the four routes that
// take the key (routers/platform.py) are compared with what the helpers assume, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { IDEMPOTENCY_HEADER, RETRY_CONFLICT, RETRY_IN_PROGRESS, isReplay, retryKeys, retryRefusalText } from "./registryRetry.ts";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const RETRY = read("../../backend/app/engines/platform_retry.py");
const PLATFORM = read("../../backend/app/routers/platform.py");

test("the header and the two refusal codes are the ones the backend uses", () => {
  assert.match(PLATFORM, new RegExp(`Header\\(alias="${IDEMPOTENCY_HEADER}"\\)`));
  assert.match(RETRY, new RegExp(`"error": "${RETRY_CONFLICT}"`));
  assert.match(RETRY, new RegExp(`"error": "${RETRY_IN_PROGRESS}"`));
});

test("all four registry writes take the key, and nothing else in the router does", () => {
  const writes = [...PLATFORM.matchAll(/^def (\w+)\([^)]*idempotency_key: IdempotencyKey/gm)].map((m) => m[1]).sort();
  assert.deepEqual(writes, ["appoint_admin", "create_organisation", "edit_organisation", "set_status"]);
  // lib/errors.ts, which words every unknown write outcome, says so: no longer that no write endpoint takes a key.
  const errors = read("./errors.ts");
  assert.doesNotMatch(errors, /no write\s+endpoint takes an idempotency key/);
  assert.match(errors, /most write\s+endpoints take no idempotency key/);
  assert.match(errors, /four\s+organisation registry writes \(create, rename, status change, appointment: SA5 BE-04, lib\/registryRetry\.ts\)/);
});

test("a replay repeats nothing the first answer handed over, so their absence marks it", () => {
  assert.match(RETRY, /Nothing the first answer handed over/);
  assert.match(PLATFORM, /def _replay\([\s\S]*?out = _detail\(ctx, _load\(ctx, tenant_id\)\)\n[\s\S]*?return out\n/);
  const replay = PLATFORM.slice(PLATFORM.indexOf("def _replay("), PLATFORM.indexOf("IdempotencyKey = "));
  const code = replay.slice(replay.indexOf('"""', replay.indexOf('"""') + 3) + 3);  // after the docstring
  assert.match(code, /return out/);
  assert.doesNotMatch(code, /admin_enrolment|"appointment"/);
  const link = { email: "a@b.example", status: "LINK_SENT", expires_at: "2026-12-17T10:00:00Z" };
  assert.equal(isReplay({ tenant_id: "t", admin_enrolment: link }), false);  // created at once, link emailed
  assert.equal(isReplay({ tenant_id: "t", appointment: { appointment_id: "a", status: "PENDING" } }), false);  // requested
  assert.equal(isReplay({ tenant_id: "t" }), true);
  assert.equal(isReplay({ tenant_id: "t", admin_enrolment: null }), true);
  assert.equal(isReplay(null), false);
});

test("the first answers' field names are the backend's", () => {
  assert.match(PLATFORM, /out\["admin_enrolment"\] = enrolment/);
  assert.match(PLATFORM, /out\["appointment"\] = _appointment_view\(a, now\)/);
});

test("one key while the request is unchanged, a new one when it changes", () => {
  let n = 0;
  const keys = retryKeys(() => `k${++n}`);
  const a = keys.headersFor({ legal_name: "Acme" });
  assert.deepEqual(a, { [IDEMPOTENCY_HEADER]: "k1" });
  assert.deepEqual(keys.headersFor({ legal_name: "Acme" }), a);  // a retry of the same attempt
  assert.deepEqual(keys.headersFor({ legal_name: "Acme Ltd" }), { [IDEMPOTENCY_HEADER]: "k2" });  // an edited form
  assert.deepEqual(keys.headersFor({ legal_name: "Acme" }), { [IDEMPOTENCY_HEADER]: "k3" });  // back again: new attempt
  const other = retryKeys(() => "x");
  assert.deepEqual(other.headersFor({ legal_name: "Acme" }), { [IDEMPOTENCY_HEADER]: "x" });  // per dialog
});

test("the default keys are distinct and within the server's 200-character limit", () => {
  const a = retryKeys().headersFor({})[IDEMPOTENCY_HEADER];
  const b = retryKeys().headersFor({})[IDEMPOTENCY_HEADER];
  assert.notEqual(a, b);
  assert.ok(a.length >= 1 && a.length <= 200);
  assert.match(RETRY, /MAX_KEY/);
});

test("only the two key refusals get their own text", () => {
  const err = (status, error) => ({ status, detail: { error } });
  assert.match(retryRefusalText(err(409, RETRY_IN_PROGRESS)), /still working/);
  assert.match(retryRefusalText(err(409, RETRY_CONFLICT)), /different request/);
  assert.equal(retryRefusalText(err(409, "EMAIL_TAKEN")), null);
  assert.equal(retryRefusalText({ status: 409, detail: "An account with this email already exists" }), null);
  assert.equal(retryRefusalText(err(428, "IDEMPOTENCY_KEY_REQUIRED")), null);
});
