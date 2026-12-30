// Watermark polling only where it is shown and only while the tab is visible (T4.2): lib/visiblePoll.ts, imported as
// the shell imports it, driven by a fake page (visibility, clock and one-shot timers), and in source the shell header
// that uses it. Node's built-in runner (Node 22.18 or later strips the TypeScript types). From frontend/:
//     node --test lib/visiblePoll.test.mjs
// Components (.tsx) cannot run here, so the header's wiring and the reads it must leave alone (Historical
// Reconstruction, the Super Admin chrome and its sample plane) are checked in their source. Nothing is written and no
// request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { WATERMARK_POLL_MS, pollWhileVisible, watermarkPolled } from "./visiblePoll.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const SHELL = read("components/Shell.tsx");
const HEADER = SHELL.slice(SHELL.indexOf("function Header("), SHELL.indexOf("export function ChangePassword("));
const ORG_HEADER = HEADER.slice(HEADER.indexOf("if (org) {"), HEADER.indexOf("\n  return (\n    <header"));
const STAFF_HEADER = HEADER.slice(HEADER.indexOf("\n  return (\n    <header"));

/** A page with a manual clock: `advance` runs every timer that falls due, in order; `setVisible` fires the change. */
function fakePage({ visible = true } = {}) {
  let now = 0;
  let seq = 0;
  let shown = visible;
  const timers = new Map();
  const listeners = new Set();
  const env = {
    isVisible: () => shown,
    onVisibilityChange: (listener) => { listeners.add(listener); return () => listeners.delete(listener); },
    now: () => now,
    setTimer: (fn, ms) => { seq += 1; timers.set(seq, { at: now + ms, fn }); return seq; },
    clearTimer: (id) => { timers.delete(id); },
  };
  const advance = (ms) => {
    const end = now + ms;
    for (;;) {
      const due = [...timers.entries()].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
      if (!due) break;
      timers.delete(due[0]);
      now = due[1].at;
      due[1].fn();
    }
    now = end;
  };
  const setVisible = (v) => { shown = v; for (const l of [...listeners]) l(); };
  return { env, advance, setVisible, timers, listeners, clock: () => now };
}

function start(page, interval = 10_000) {
  const reads = [];
  const stop = pollWhileVisible(() => reads.push(page.clock()), interval, page.env);
  return { reads, stop };
}

test("the watermark is read every 10 seconds, the interval the shell used before", () => {
  assert.equal(WATERMARK_POLL_MS, 10_000);
});

test("while the tab is visible it reads at once and then once per interval", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  page.advance(30_000);
  assert.deepEqual(reads, [0, 10_000, 20_000, 30_000]);
  stop();
});

test("hiding the tab stops the reads: nothing is requested while it stays hidden", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  page.advance(5_000);
  page.setVisible(false);
  assert.equal(page.timers.size, 0, "no timer is left running while hidden");
  page.advance(60_000);
  assert.deepEqual(reads, [0]);
  stop();
});

test("showing the tab again after a full interval reads at once and resumes the interval", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  page.advance(5_000);
  page.setVisible(false);
  page.advance(60_000);
  page.setVisible(true);
  assert.deepEqual(reads, [0, 65_000]);
  page.advance(20_000);
  assert.deepEqual(reads, [0, 65_000, 75_000, 85_000]);
  stop();
});

test("a short hide does not add reads: the next one waits until a full interval has passed", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  page.advance(3_000);
  page.setVisible(false);
  page.advance(2_000);
  page.setVisible(true);  // 5 s after the last read: no read now
  assert.deepEqual(reads, [0]);
  page.advance(5_000);
  assert.deepEqual(reads, [0, 10_000]);
  for (let i = 0; i < 10; i += 1) {  // rapid switching between tabs
    page.setVisible(false);
    page.advance(300);
    page.setVisible(true);
    page.advance(300);
  }
  page.advance(20_000 - page.clock());
  assert.deepEqual(reads, [0, 10_000, 20_000], "never more than one read per interval");
  stop();
});

test("repeated 'visible' events do not start a second timer", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  page.setVisible(true);
  page.setVisible(true);
  assert.equal(page.timers.size, 1);
  page.advance(10_000);
  assert.deepEqual(reads, [0, 10_000]);
  stop();
});

test("a tab opened hidden reads nothing until it is shown", () => {
  const page = fakePage({ visible: false });
  const { reads, stop } = start(page);
  page.advance(60_000);
  assert.deepEqual(reads, []);
  page.setVisible(true);
  assert.deepEqual(reads, [60_000]);
  stop();
});

test("a read that throws does not end the polling", () => {
  const page = fakePage();
  const reads = [];
  const stop = pollWhileVisible(() => { reads.push(page.clock()); if (reads.length === 1) throw new Error("boom"); }, 10_000, page.env);
  assert.deepEqual(reads, [0]);
  assert.equal(page.timers.size, 1, "the next read is still scheduled");
  page.advance(10_000);
  assert.deepEqual(reads, [0, 10_000]);
  stop();
});

test("stopping ends the polling for good: no timer, no listener, no read on a later change", () => {
  const page = fakePage();
  const { reads, stop } = start(page);
  stop();
  assert.equal(page.timers.size, 0);
  assert.equal(page.listeners.size, 0);
  page.setVisible(false);
  page.setVisible(true);
  page.advance(60_000);
  assert.deepEqual(reads, [0]);
});

test("only a header that shows the watermark reads it, and only for someone it is served to", () => {
  assert.equal(watermarkPolled({ shown: true, readable: true }), true);
  assert.equal(watermarkPolled({ shown: false, readable: true }), false, "organisation header: not shown, not read");
  assert.equal(watermarkPolled({ shown: true, readable: false }), false, "would be refused (an audit record)");
  assert.equal(watermarkPolled({ shown: false, readable: false }), false);
});

test("the shell header polls through pollWhileVisible, gated on the header that shows it", () => {
  assert.match(SHELL, /import \{ WATERMARK_POLL_MS, pollWhileVisible, watermarkPolled \} from "@\/lib\/visiblePoll";/);
  assert.match(HEADER, /const watermarkReadable = mayRead\(SHELL\.watermark, me\?\.permissions\);/);
  assert.match(HEADER, /const watermarkShown = !org;/);
  assert.match(HEADER, /if \(!watermarkPolled\(\{ shown: watermarkShown, readable: watermarkReadable \}\)\) return;/);
  assert.match(HEADER, /return pollWhileVisible\(\(\) => \{ api\("\/watermark"\)\.then\(setWm\)\.catch\(\(\) => setWm\(null\)\); \}, WATERMARK_POLL_MS\);/);
  assert.match(HEADER, /\}, \[watermarkReadable, watermarkShown\]\);/);
  assert.equal((SHELL.match(/api\("\/watermark"\)/g) ?? []).length, 1, "one watermark read in the shell");
  assert.doesNotMatch(SHELL, /setInterval\(/, "no fixed-interval timer left in the shell");
});

test("the organisation header still shows no watermark and the staff header still shows it", () => {
  assert.ok(ORG_HEADER.length > 0 && STAFF_HEADER.length > 0);
  assert.doesNotMatch(ORG_HEADER, /\{watermark\(/);
  assert.equal((STAFF_HEADER.match(/\{watermark\("/g) ?? []).length, 2, "phones and wider screens");
});

test("reads outside the shell header are left as they were", () => {
  // Historical Reconstruction reads the watermark once for its own page.
  assert.match(read("components/audit-reporting/HistoricalReconstruction.tsx"), /useApi<any>\("\/watermark"\)/);
  // The Super Admin works in its own chrome, which polls no watermark; its sample plane reads it once on demand.
  const frame = SHELL.slice(SHELL.indexOf("function Frame("), SHELL.indexOf("function ShellSkeleton("));
  assert.ok(frame.indexOf('if (personaOf(me) === "platform")') > 0, "the platform branch is in Frame");
  assert.ok(frame.indexOf('if (personaOf(me) === "platform")') < frame.indexOf("<Header "),
    "the platform persona gets PlatformFrame before the shell header is used");
  assert.doesNotMatch(read("components/PlatformShell.tsx"), /\/watermark/);
  assert.match(read("app/design-system/super-admin/_planes/live.tsx"), /watermarkReadable \? api\("\/watermark"\)/);
});
