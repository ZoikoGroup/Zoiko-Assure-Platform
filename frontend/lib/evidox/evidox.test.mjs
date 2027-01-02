// Public Evidox assistant (frontend). No test framework is installed, so this uses Node's built-in runner:
//     node --test lib/evidox/evidox.test.mjs        (Node 22.18 or later strips the TypeScript types)
// Covers: output hardening (BLD-016/019), the HTTP client (S-01/A-01/H-01/F-01 behaviour incl. retries and truthful
// acceptance), the conversation/handoff state machine (BLD-018/020), and static isolation/accessibility rules for the widget.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { EvidoxClient, EvidoxError, FALLBACK_TEXT, ERROR_COPY, normaliseAnswer, safeCitationUrl, validateBase } from "./evidox.ts";
import { initial, reduce, MAX_MESSAGES } from "./conversation.ts";

const good = { response_id: "evx_r_abcdef123456", answer_kind: "approved_faq", answer_text: "Designed to help.", citations: [
  { citation_id: "ZA-PUB-001:r1", label: "Overview", url: "https://www.example.org/a", source_revision: "r1", verified_at: "2026-01-01T00:00:00Z" }], safe_actions: [] };

// ---- hardening -------------------------------------------------------------------------------------------------------
test("citation URLs: only plain public https", () => {
  assert.equal(safeCitationUrl("https://www.example.org/a"), "https://www.example.org/a");
  for (const bad of ["http://www.example.org/a", "javascript:alert(1)", "data:text/html,x", "https://user:pw@example.org/", "https://10.0.0.1/x",
    "https://localhost/x", "https://example.org/a b", "https://example.org/#frag", "//example.org", "https://example.org/<script>", 42, null, "https://" + "a".repeat(2100) + ".org"])
    assert.equal(safeCitationUrl(bad), null, String(bad));
  assert.equal(safeCitationUrl("https://evil.test/x", ["example.org"]), null);
  assert.ok(safeCitationUrl("https://docs.example.org/x", ["example.org"]));
});

test("normaliseAnswer: unknown kinds and malformed payloads become the fixed fallback", () => {
  for (const raw of [null, "x", 5, {}, { ...good, answer_kind: "compliance_certified" }, { ...good, answer_text: "" }, { ...good, answer_text: "  " }, { ...good, answer_text: "x".repeat(6001) }]) {
    const a = normaliseAnswer(raw);
    assert.equal(a.answer_kind, "unavailable"); assert.equal(a.answer_text, FALLBACK_TEXT); assert.equal(a.degraded, true); assert.deepEqual(a.citations, []);
  }
});

test("normaliseAnswer keeps valid answers, drops unsafe citations/actions/ids, and never interprets markup", () => {
  const a = normaliseAnswer({ ...good, answer_text: "<img src=x onerror=alert(1)>", response_id: "../etc", safe_actions: ["offer_handoff", "run_script", 3],
    citations: [...good.citations, { ...good.citations[0], citation_id: "x", url: "javascript:alert(1)" }, null, "str"] });
  assert.equal(a.answer_text, "<img src=x onerror=alert(1)>");   // kept as TEXT; React escapes it, innerHTML is never used (checked below)
  assert.equal(a.citations.length, 1); assert.equal(a.response_id, null); assert.deepEqual(a.safe_actions, ["offer_handoff"]); assert.equal(a.degraded, false);
  assert.equal(normaliseAnswer(good).response_id, "evx_r_abcdef123456");
});

// ---- client ----------------------------------------------------------------------------------------------------------
function fakeFetch(script) {
  const calls = [];
  const f = async (url, init) => {
    const body = init.body ? JSON.parse(init.body) : null;
    calls.push({ url, init, body });
    const step = script.shift();
    if (step instanceof Error) throw step;
    const [status, json, headers] = step;
    return { status, json: async () => { if (json === undefined) throw new Error("not json"); return json; }, headers: { get: (k) => (headers ?? {})[k] ?? null } };
  };
  return { f, calls };
}
const client = (script, o = {}) => { const x = fakeFetch(script); return { c: new EvidoxClient({ base: "https://api.example.test", fetchImpl: x.f, ...o }), ...x }; };
const SESSION = [201, { session_token: "tok_aaaaaaaaaaaaaaaaaaaaaaaa", expires_at: "x", limits: {} }];

test("client base must be https (http only for localhost)", () => {
  assert.equal(validateBase("https://api.example.test/x"), "https://api.example.test");
  assert.equal(validateBase("http://localhost:8081"), "http://localhost:8081");
  assert.throws(() => validateBase("http://api.example.test")); assert.throws(() => validateBase("not a url"));
});

test("ask: lazily creates one session, never sends credentials, keeps the token out of URLs", async () => {
  const { c, calls } = client([SESSION, [200, good], [200, good]]);
  assert.equal(calls.length, 0);
  const a = await c.ask("What is it?", "evx_req_000000001"); await c.ask("Again", "evx_req_000000002");
  assert.equal(a.answer_kind, "approved_faq");
  assert.deepEqual(calls.map((x) => x.url), ["https://api.example.test/public/v1/evidox/sessions", "https://api.example.test/public/v1/evidox/answers", "https://api.example.test/public/v1/evidox/answers"]);
  for (const x of calls) { assert.equal(x.init.credentials, "omit"); assert.ok(!x.url.includes("tok_")); }
  assert.equal(calls[1].body.session_token, "tok_aaaaaaaaaaaaaaaaaaaaaaaa"); assert.equal(calls[1].body.request_id, "evx_req_000000001");
});

test("ask: an expired session (401) starts one new session and resends the SAME request id", async () => {
  const { c, calls } = client([SESSION, [401, { error: { code: "session_invalid" } }], [201, { session_token: "tok_bbbbbbbbbbbbbbbbbbbbbbbb" }], [200, good]]);
  const a = await c.ask("hi", "evx_req_000000009");
  assert.equal(a.answer_kind, "approved_faq");
  assert.equal(calls[1].body.request_id, calls[3].body.request_id); assert.equal(calls[3].body.session_token, "tok_bbbbbbbbbbbbbbbbbbbbbbbb");
  const twice = client([SESSION, [401, { error: { code: "session_invalid" } }], SESSION, [401, { error: { code: "session_invalid" } }]]);
  await assert.rejects(() => twice.c.ask("hi", "evx_req_000000009"), (e) => e instanceof EvidoxError && e.code === "session_invalid");   // no loop
});

test("ask: malformed 200 body falls back; errors map to local copy and never expose server text", async () => {
  assert.equal((await client([SESSION, [200, { answer_kind: "mystery" }]]).c.ask("x", "evx_req_000000003")).answer_kind, "unavailable");
  const r = client([SESSION, [429, { error: { code: "rate_limited", message: "SERVER-TEXT-LEAK" } }, { "Retry-After": "30" }]]);
  await assert.rejects(() => r.c.ask("x", "evx_req_000000004"), (e) => e.code === "rate_limited" && e.retryAfterSec === 30 && e.retryable && !e.message.includes("LEAK"));
  await assert.rejects(() => client([SESSION, [413, { error: { code: "text_too_long" } }]]).c.ask("x", "evx_req_000000005"), (e) => e.code === "text_too_long" && !e.retryable);
  await assert.rejects(() => client([SESSION, [502, undefined]]).c.ask("x", "evx_req_000000006"), (e) => e.code === "unknown");
  await assert.rejects(() => client([new TypeError("fetch failed")]).c.ask("x", "evx_req_000000007"), (e) => e.code === "network" && e.outcome === "unknown");
  const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
  await assert.rejects(() => client([SESSION, abort]).c.ask("x", "evx_req_000000008"), (e) => e.code === "timeout" && e.retryable);
});

const HO = { contact_email: "v@example.com", topic: "demo_request", privacy_notice_version: "N-1" };
test("handoff: success only for 202 + accepted + case reference; sends the Idempotency-Key header", async () => {
  const { c, calls } = client([SESSION, [202, { case_reference: "EVX-CASE-ABC123", state: "accepted", correlation_id: "evx_c_1" }]]);
  const r = await c.handoff(HO, "evx_req_h00000001", "idem-key-0000000001");
  assert.equal(r.case_reference, "EVX-CASE-ABC123"); assert.equal(calls[1].init.headers["Idempotency-Key"], "idem-key-0000000001");
  for (const bad of [{ state: "accepted" }, { case_reference: "EVX-CASE-ABC123", state: "queued" }, { case_reference: "../x", state: "accepted" }, {}, undefined]) {
    await assert.rejects(() => client([SESSION, [202, bad]]).c.handoff(HO, "evx_req_h00000001", "idem-key-0000000001"), (e) => e instanceof EvidoxError && e.outcome === "unknown", JSON.stringify(bad));
  }
});

test("handoff: rejections and unknown outcomes are classified so the UI can be truthful", async () => {
  await assert.rejects(() => client([SESSION, [503, { error: { code: "handoff_unavailable" } }]]).c.handoff(HO, "evx_req_h00000001", "idem-key-0000000001"), (e) => e.code === "handoff_unavailable" && e.outcome === "rejected");
  await assert.rejects(() => client([SESSION, [409, { error: { code: "idempotency_conflict" } }]]).c.handoff(HO, "evx_req_h00000001", "idem-key-0000000001"), (e) => e.code === "idempotency_conflict" && !e.retryable);
  await assert.rejects(() => client([SESSION, new TypeError("fetch failed")]).c.handoff(HO, "evx_req_h00000001", "idem-key-0000000001"), (e) => e.outcome === "unknown");
  assert.match(ERROR_COPY.handoff_not_confirmed, /could not confirm/i);
});

test("feedback: only a 202 counts as recorded", async () => {
  await client([SESSION, [202, { status: "recorded" }]]).c.feedback("evx_r_abcdef123456", "helpful");
  await assert.rejects(() => client([SESSION, [404, { error: { code: "unknown" } }]]).c.feedback("evx_r_abcdef123456", "helpful"));
});

// ---- state machine ---------------------------------------------------------------------------------------------------
const send = (s, n = 1) => reduce(s, { type: "SEND", id: "m" + n, requestId: "r" + n, text: "q" + n });
const ans = { response_id: null, answer_kind: "approved_faq", answer_text: "a", citations: [], safe_actions: [], degraded: false };

test("conversation: one question in flight; stale or duplicate answers are ignored; retry reuses the request id", () => {
  let s = send(initial);
  assert.equal(send(s, 2), s);                                                                   // second send while sending: ignored
  assert.equal(reduce(s, { type: "ANSWER", id: "a", requestId: "WRONG", answer: ans }), s);
  s = reduce(s, { type: "FAIL", requestId: "r1", code: "timeout", retryable: true });
  assert.equal(s.phase, "error");
  s = reduce(s, { type: "RETRY" });
  assert.equal(s.phase, "sending"); assert.equal(s.pending.requestId, "r1");
  s = reduce(s, { type: "ANSWER", id: "a", requestId: "r1", answer: ans });
  assert.equal(s.phase, "idle"); assert.equal(s.messages.length, 2);
  assert.equal(reduce(s, { type: "ANSWER", id: "a2", requestId: "r1", answer: ans }), s);        // duplicate delivery
  assert.equal(reduce(initial, { type: "SEND", id: "m", requestId: "r", text: "   " }), initial);
  const nr = reduce(reduce(send(initial), { type: "FAIL", requestId: "r1", code: "text_too_long", retryable: false }), { type: "RETRY" });
  assert.equal(nr.phase, "error");                                                               // non-retryable errors cannot be retried
});

test("conversation: transcript is bounded", () => {
  let s = initial;
  for (let i = 0; i < MAX_MESSAGES + 20; i++) s = reduce(reduce(s, { type: "SEND", id: "m" + i, requestId: "r" + i, text: "q" }), { type: "ANSWER", id: "a" + i, requestId: "r" + i, answer: ans });
  assert.ok(s.messages.length <= MAX_MESSAGES);
});

test("handoff: 'accepted' is reachable only from an in-flight submit with a real case reference", () => {
  let s = reduce(initial, { type: "HANDOFF_OPEN", idempotencyKey: "k", requestId: "r" });
  assert.equal(reduce(s, { type: "HANDOFF_ACCEPTED", caseRef: "EVX-CASE-1" }).handoff.step, "form");     // not submitting: ignored
  s = reduce(s, { type: "HANDOFF_SUBMIT" });
  assert.equal(reduce(s, { type: "HANDOFF_ACCEPTED", caseRef: "" }).handoff.step, "submitting");          // no reference: ignored
  const ok = reduce(s, { type: "HANDOFF_ACCEPTED", caseRef: "EVX-CASE-1" });
  assert.equal(ok.handoff.step, "accepted"); assert.equal(ok.handoff.caseRef, "EVX-CASE-1");
  assert.equal(reduce(ok, { type: "HANDOFF_OPEN", idempotencyKey: "k2", requestId: "r2" }), ok);          // cannot reopen over a receipt
});

test("handoff: an unconfirmed send keeps its idempotency key through close/reopen and retry", () => {
  let s = reduce(reduce(initial, { type: "HANDOFF_OPEN", idempotencyKey: "KEY1", requestId: "R1" }), { type: "HANDOFF_SUBMIT" });
  s = reduce(s, { type: "HANDOFF_FAILED", code: "timeout", unknownOutcome: true });
  assert.equal(s.handoff.step, "unknown");
  assert.equal(reduce(s, { type: "HANDOFF_CLOSE" }), s);                                                   // cannot discard an unconfirmed request
  s = reduce(s, { type: "HANDOFF_SUBMIT" });
  assert.equal(s.handoff.idempotencyKey, "KEY1");
  s = reduce(s, { type: "HANDOFF_FAILED", code: "invalid_email", unknownOutcome: false });
  assert.equal(s.handoff.step, "failed"); assert.equal(reduce(s, { type: "HANDOFF_CLOSE" }).handoff.step, "closed");
});

test("feedback: one rating per response", () => {
  const s = reduce(initial, { type: "RATED", responseId: "evx_r_x", rating: "helpful" });
  assert.equal(reduce(s, { type: "RATED", responseId: "evx_r_x", rating: "not_helpful" }).rated["evx_r_x"], "helpful");
});

// ---- static rules for the widget -------------------------------------------------------------------------------------
const files = (dir) => readdirSync(dir).filter((f) => /\.(tsx?|ts)$/.test(f) && !f.endsWith(".d.ts")).map((f) => join(dir, f));
const evidoxSources = [...files(fileURLToPath(new URL("../../components/evidox", import.meta.url))), ...files(fileURLToPath(new URL(".", import.meta.url)))];
const widget = readFileSync(evidoxSources.find((f) => f.endsWith("EvidoxWidget.tsx")), "utf8");

test("isolation: the assistant imports nothing from the tenant application", () => {
  for (const f of evidoxSources) for (const m of readFileSync(f, "utf8").matchAll(/(?:from|import)\s+["']([^"']+)["']/g)) {
    const spec = m[1];
    assert.ok(spec === "react" || spec === "lucide-react" || spec.startsWith("@/lib/evidox/") || spec.startsWith("@/lib/voice/") || spec.startsWith("@/components/voice/") || spec.startsWith("./"), `${f} imports ${spec}`);   // lib/voice + components/voice: browser speech only, import nothing from the tenant app
  }
});

test("safety: no HTML injection, no persistent storage, no credentials, safe external links", () => {
  for (const f of evidoxSources) {
    const t = readFileSync(f, "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");
    for (const bad of ["dangerouslySetInnerHTML", "innerHTML", "localStorage", "sessionStorage", "document.cookie", "eval(", "new Function"]) assert.ok(!t.includes(bad), `${f} uses ${bad}`);
  }
  for (const m of widget.matchAll(/target="_blank"[^>]*/g)) assert.match(m[0] + widget.slice(m.index, m.index + 200), /rel="noopener noreferrer/);
});

test("accessibility: dialog semantics, labelled controls, live log, Escape, touch targets", () => {
  for (const needle of ['role="dialog"', "aria-labelledby", 'role="log"', 'aria-live="polite"', 'role="alert"', 'role="status"', '"Escape"', "sr-only", "focus-visible:outline", "min-h-11", "htmlFor=", "aria-invalid"])
    assert.ok(widget.includes(needle), `missing ${needle}`);
  assert.ok(widget.includes("sm:inset-auto") && widget.includes("fixed inset-0"), "narrow screens reflow to a full-width panel (WF-04)");
});

test("release control: renders nothing unless enabled, and not with draft copy in production", () => {
  assert.match(widget, /NEXT_PUBLIC_EVIDOX_ENABLED === "true"/);
  assert.match(widget, /PRODUCTION && !COPY_APPROVED\)\) return null/);
});

test("close resets to the welcome screen, except while a contact request is unconfirmed", async () => {
  const c = await import("./conversation.ts");
  const chatted = c.reduce(c.initial, { type: "SEND", id: "m1", requestId: "evx_req_1", text: "hello" });
  const closed = c.reduce(chatted, { type: "RESET" });                                     // close: next open is a new chat...
  assert.deepEqual(closed, { ...c.initial, history: [{ id: "m1", title: "hello", messages: chatted.messages }] });   // ...with the old one in history
  const ans = c.reduce(closed, { type: "ANSWER", id: "m2", requestId: "evx_req_1", answer: {} });
  assert.equal(ans, closed);                                                              // a late reply to the abandoned question is ignored
  const open = c.reduce(c.initial, { type: "HANDOFF_OPEN", idempotencyKey: "k", requestId: "evx_req_2" });
  const sending = c.reduce(open, { type: "HANDOFF_SUBMIT" });
  assert.equal(c.reduce(sending, { type: "RESET" }), sending);                             // the idempotency key must survive
});

test("new chat files the current one; history reopens and deletes; nothing switches while a reply is pending", async () => {
  const c = await import("./conversation.ts");
  const ask = (s, n, text) => c.reduce(c.reduce(s, { type: "SEND", id: `m${n}`, requestId: `evx_req_${n}`, text }), { type: "ANSWER", id: `a${n}`, requestId: `evx_req_${n}`, answer: {} });
  const pending = c.reduce(c.initial, { type: "SEND", id: "m0", requestId: "evx_req_0", text: "wait" });
  assert.equal(c.reduce(pending, { type: "NEW_CHAT" }), pending);
  assert.equal(c.reduce(c.initial, { type: "NEW_CHAT" }), c.initial);                      // an empty chat is never filed
  const second = ask(c.reduce(ask(c.initial, 1, "first question"), { type: "NEW_CHAT" }), 2, "second question");
  assert.deepEqual(second.history.map((h) => h.title), ["first question"]);
  const back = c.reduce(second, { type: "OPEN_CHAT", chatId: "m1" });
  assert.equal(back.messages[0].text, "first question");
  assert.deepEqual(back.history.map((h) => h.title), ["second question"]);                 // swapped, never duplicated
  assert.deepEqual(c.reduce(back, { type: "DELETE_CHAT", chatId: "m2" }).history, []);
  let many = c.initial;
  for (let n = 1; n <= c.MAX_CHATS + 3; n++) many = c.reduce(ask(many, n, `q${n}`), { type: "NEW_CHAT" });
  assert.equal(many.history.length, c.MAX_CHATS);
});

test("dictation: the product name is put back when speech recognition mishears it", async () => {
  const { fixProductName } = await import("../voice/voice.ts");
  for (const heard of ["psycho assure", "loyco assure", "Soiko Ashore", "zoico insure", "Zico sure", "soy co assure", "zoiko assure"])
    assert.equal(fixProductName(`What is ${heard}`), "What is Zoiko Assure", heard);
  assert.equal(fixProductName("What is Zoic"), "What is Zoiko");
  for (const same of ["I am not so sure", "How do I make sure controls work", "Is this like Azure", "psycho analysis", "What is the question"])
    assert.equal(fixProductName(same), same);
});

test("normaliseAnswer: suggestions are plain, unique, capped at three, and absent ones are an empty list", () => {
  const base = { response_id: null, answer_kind: "approved_faq", answer_text: "ok", citations: [], safe_actions: [] };
  assert.deepEqual(normaliseAnswer(base).suggestions, []);
  assert.deepEqual(normaliseAnswer({ ...base, suggestions: ["A?", "A?", " B? ", 7, "", "C?", "D?"] }).suggestions, ["A?", "B?", "C?"]);
  assert.deepEqual(normaliseAnswer({ ...base, suggestions: "nope" }).suggestions, []);
  assert.deepEqual(normaliseAnswer(null).suggestions, []);
});
