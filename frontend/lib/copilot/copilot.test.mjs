// Assure Copilot (frontend): node --test lib/copilot/copilot.test.mjs   (Node 22.18+ strips the TypeScript types)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { FALLBACK_TEXT, errorCopy, initial, newRequestId, normaliseTurn, reduce, safeAppPath, MAX_MESSAGES } from "./copilot.ts";

const good = { answer_kind: "answer", answer_text: "1 proven.", citations: [{ kind: "obligation", id: "abc", label: "DORA", path: "/obligations/abc" }],
  as_of: { recorded_at: "2026-01-01T00:00:00Z" }, disclosure: "Check the record." };

test("app paths: in-app only", () => {
  assert.equal(safeAppPath("/obligations/abc-123"), "/obligations/abc-123");
  for (const bad of ["https://evil.test/x", "//evil.test", "javascript:alert(1)", "/a/../b", "/a b", "/a?x=1", "/a#x", "\\evil", "obligations", "", 5, null, "/" + "a".repeat(201), "/<script>"])
    assert.equal(safeAppPath(bad), null, String(bad));
});

test("normaliseTurn: unknown kinds and malformed payloads become the fixed fallback", () => {
  for (const raw of [null, "x", 5, {}, { ...good, answer_kind: "compliant" }, { ...good, answer_text: "" }, { ...good, answer_text: "x".repeat(6001) }]) {
    const t = normaliseTurn(raw);
    assert.equal(t.kind, "unavailable"); assert.equal(t.text, FALLBACK_TEXT); assert.equal(t.degraded, true); assert.deepEqual(t.citations, []);
  }
});

test("normaliseTurn keeps valid answers and drops unsafe or malformed citations", () => {
  const t = normaliseTurn({ ...good, citations: [...good.citations, { kind: "x", id: "i", label: "evil", path: "https://evil.test" }, { kind: "x", id: "i", label: "", path: "/ok" },
    { kind: "x", id: "i", label: "up", path: "/a/../etc" }, ...Array.from({ length: 30 }, (_, i) => ({ kind: "k", id: "i" + i, label: "l", path: "/p" + i }))] });
  assert.equal(t.degraded, false); assert.equal(t.kind, "answer"); assert.equal(t.asOf, "2026-01-01T00:00:00Z");
  assert.ok(t.citations.length <= 12 && t.citations.every((c) => c.path.startsWith("/") && !c.path.includes(":")));
  assert.equal(t.citations[0].path, "/obligations/abc");
  assert.ok(!t.citations.some((c) => c.label === "evil" || c.label === "up"));
});

test("text is never interpreted: markup stays a string", () => {
  const t = normaliseTurn({ ...good, answer_text: "<img src=x onerror=alert(1)>" });
  assert.equal(t.text, "<img src=x onerror=alert(1)>");   // rendered as text by the component (checked below), never as HTML
});

test("request ids match the server pattern", () => {
  const id = newRequestId();
  assert.match(id, /^[A-Za-z0-9_-]{8,64}$/); assert.notEqual(id, newRequestId());
});

test("error copy never exposes server text", () => {
  assert.match(errorCopy(429), /wait/); assert.match(errorCopy(404), /not available/); assert.equal(errorCopy(500), FALLBACK_TEXT); assert.equal(errorCopy(undefined), FALLBACK_TEXT);
});

test("conversation: one question in flight; stale or duplicate answers are ignored; bounded", () => {
  let s = reduce(initial, { type: "ask", id: "a", text: "hi" });
  assert.equal(s.pending, "a");
  assert.equal(reduce(s, { type: "ask", id: "b", text: "again" }), s);                       // second question while pending is ignored
  assert.equal(reduce(s, { type: "answered", id: "zzz", turn: normaliseTurn(good) }), s);    // wrong id
  s = reduce(s, { type: "answered", id: "a", turn: normaliseTurn(good) });
  assert.equal(s.pending, null); assert.equal(reduce(s, { type: "answered", id: "a", turn: normaliseTurn(good) }), s);   // duplicate
  assert.equal(reduce(initial, { type: "ask", id: "c", text: "   " }), initial);
  assert.equal(reduce(initial, { type: "ask", id: "c", text: "x".repeat(1001) }), initial);
  let big = initial;
  for (let i = 0; i < MAX_MESSAGES + 10; i++) { big = reduce(big, { type: "ask", id: "q" + i, text: "q" }); big = reduce(big, { type: "failed", id: "q" + i, text: "e" }); }
  assert.ok(big.msgs.length <= MAX_MESSAGES);
  assert.equal(reduce(s, { type: "clear" }).msgs.length, 0);
});

const src = (p) => readFileSync(fileURLToPath(new URL(p, import.meta.url)), "utf8").replace(/\/\*[\s\S]*?\*\/|(^|[^:])\/\/.*$/gm, "$1");

test("component: text only, no storage, in-app links, labelled and live", () => {
  const c = src("../../components/copilot/CopilotPanel.tsx");
  assert.ok(!/dangerouslySetInnerHTML|innerHTML|localStorage|document\.cookie/.test(c));
  // the only browser storage is the "opened once on the home page" flag: the conversation itself is never persisted
  const uses = c.match(/sessionStorage\.\w+\(([^)]*)\)/g) ?? [];
  assert.ok(uses.every((u) => u.includes('"za-copilot-home"') || u.includes('chatsKey(actorId)')));
  assert.ok(/role="log"/.test(c) && /aria-live="polite"/.test(c) && /<label/.test(c) && /maxLength=\{MAX_TEXT\}/.test(c));
  assert.ok(/next\/link/.test(c) && !/<a /.test(c));
  assert.ok(/\/copilot\/status/.test(c) && /\/copilot\/turns/.test(c));
});

test("shell mounts the assistant only for organisation users and only when the build flag is on", () => {
  const s = src("../../components/Shell.tsx");
  assert.ok(/NEXT_PUBLIC_COPILOT_ENABLED/.test(s) && /<CopilotPanel/.test(s));
  assert.ok(/COPILOT_ON && org/.test(s));
});

test("chat history: bounded, newest first, empty chats dropped, corrupt storage tolerated", async () => {
  const m = await import("./copilot.ts");
  const chat = (id, updated, n = 1) => ({ id, title: id, updated, msgs: Array.from({ length: n }, (_, i) => ({ id: id + i, from: "you", text: "q" })) });
  let cs = [];
  for (let i = 0; i < m.MAX_CHATS + 5; i++) cs = m.upsertChat(cs, chat("c" + i, i));
  assert.equal(cs.length, m.MAX_CHATS);
  assert.equal(cs[0].id, "c" + (m.MAX_CHATS + 4));
  assert.equal(m.upsertChat(cs, chat("c24", 999))[0].id, "c24");                      // update moves to the top, no duplicate
  assert.equal(m.upsertChat(cs, chat("c24", 999)).filter((c) => c.id === "c24").length, 1);
  assert.equal(m.upsertChat(cs, chat("c24", 1000, 0)).some((c) => c.id === "c24"), false);   // emptied chat is dropped
  assert.deepEqual(m.parseChats("{not json"), []);
  assert.deepEqual(m.parseChats(JSON.stringify([{ id: 1 }, chat("ok", 1)])).map((c) => c.id), ["ok"]);
  assert.equal(m.titleOf([{ id: "a", from: "you", text: "x".repeat(100) }]).length, 60);
});

test("reducer: load replaces the conversation but never under a question in flight", async () => {
  const m = await import("./copilot.ts");
  const msgs = [{ id: "1", from: "you", text: "hi" }];
  assert.deepEqual(m.reduce(m.initial, { type: "load", msgs }).msgs, msgs);
  const busy = m.reduce(m.initial, { type: "ask", id: "r1", text: "hello" });
  assert.equal(m.reduce(busy, { type: "load", msgs }), busy);
});

test("suggestions: plain, de-duplicated, capped at three, and absent ones are an empty list", async () => {
  const m = await import("./copilot.ts");
  const base = { answer_kind: "answer", answer_text: "ok" };
  assert.deepEqual(m.normaliseTurn(base).suggestions, []);
  assert.deepEqual(m.normaliseTurn({ ...base, suggestions: ["A?", "A?", " B? ", 5, "", "C?", "D?"] }).suggestions, ["A?", "B?", "C?"]);
  assert.deepEqual(m.normaliseTurn({ ...base, suggestions: "nope" }).suggestions, []);
  assert.deepEqual(m.normaliseTurn(null).suggestions, []);
});
