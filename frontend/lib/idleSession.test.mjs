// SA3 · FE-05: the Super Admin idle sign-out (lib/idleSession.ts, components/IdleSignOut.tsx). No test framework is
// installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or
// later). From frontend/:
//     node --test lib/idleSession.test.mjs
// The rules are run with the values the application ships. The component's wiring is read from its source (.tsx
// cannot run here); its behaviour is covered in the browser. Nothing is written.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import {
  ACTIVITY_CHANNEL, ACTIVITY_EVENTS, ACTIVITY_MESSAGE, IDLE_SIGN_OUT_MS, IDLE_WARNING_MS, SHARE_EVERY_MS, activityTime, countdown,
  durationText, idleState, nextTickIn, sessionEndText,
} from "./idleSession.ts";

const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const IDLE = read("../components/IdleSignOut.tsx");
const SHELL = read("../components/Shell.tsx");
const AUTH = read("../../backend/app/auth.py");

test("the shipped timing: signed out after 15 minutes without activity, warned 2 minutes before", () => {
  assert.equal(IDLE_SIGN_OUT_MS, 15 * 60_000);
  assert.equal(IDLE_WARNING_MS, 2 * 60_000);
  assert.ok(IDLE_WARNING_MS >= 20_000, "WCAG 2.2.1: at least 20 seconds to respond");
  assert.ok(IDLE_WARNING_MS < IDLE_SIGN_OUT_MS);
  assert.ok(SHARE_EVERY_MS * 6 <= IDLE_WARNING_MS, "an active tab keeps the others well within the warning");
  // The server's own session is longer, so the idle sign-out is what ends an idle Super Admin's session first.
  assert.ok(Number(AUTH.match(/SESSION_HOURS = int\(os\.environ\.get\("ZA_SESSION_HOURS", "(\d+)"\)\)/)[1]) * 3_600_000 > IDLE_SIGN_OUT_MS);
  assert.deepEqual([...ACTIVITY_EVENTS], ["pointerdown", "pointermove", "keydown", "wheel", "touchstart", "scroll"]);
});

test("active, then warned, then expired, measured from the latest activity", () => {
  const last = 1_000_000;
  const warnAt = last + IDLE_SIGN_OUT_MS - IDLE_WARNING_MS;
  const signOutAt = last + IDLE_SIGN_OUT_MS;
  assert.deepEqual(idleState(last, last), { phase: "active", warnAt });
  assert.deepEqual(idleState(warnAt - 1, last), { phase: "active", warnAt });
  assert.deepEqual(idleState(warnAt, last), { phase: "warning", signOutAt, remainingMs: IDLE_WARNING_MS });
  assert.deepEqual(idleState(signOutAt - 1, last), { phase: "warning", signOutAt, remainingMs: 1 });
  assert.deepEqual(idleState(signOutAt, last), { phase: "expired" });
  // A device that slept through the warning is signed out as soon as it wakes: there was no moment to warn in.
  assert.deepEqual(idleState(signOutAt + 3_600_000, last), { phase: "expired" });
  // Newer activity (in any tab) moves every boundary.
  assert.equal(idleState(warnAt, last + 1).phase, "active");
});

test("the countdown reads whole seconds, rounded up, reaching 0:00 only at the sign-out; ticks land on whole seconds", () => {
  assert.equal(countdown(IDLE_WARNING_MS), "2:00");
  assert.equal(countdown(119_001), "2:00");
  assert.equal(countdown(119_000), "1:59");
  assert.equal(countdown(61_000), "1:01");
  assert.equal(countdown(1), "0:01");
  assert.equal(countdown(0), "0:00");
  assert.equal(countdown(-5), "0:00");
  assert.equal(nextTickIn(119_500), 500);
  assert.equal(nextTickIn(120_000), 1000);
  assert.equal(nextTickIn(1), 1);
});

test("durations and the server's end of the sign-in, as the warning words them", () => {
  assert.equal(durationText(IDLE_SIGN_OUT_MS), "15 minutes");
  assert.equal(durationText(IDLE_SIGN_OUT_MS - IDLE_WARNING_MS), "13 minutes");
  assert.equal(durationText(60_000), "1 minute");
  assert.equal(durationText(30_000), "30 seconds");
  assert.equal(durationText(1_000), "1 second");
  const now = Date.parse("2026-12-02T10:00:00Z");
  assert.equal(sessionEndText("2026-12-02T18:32:45Z", now), "18:32 UTC");
  assert.equal(sessionEndText("2026-12-03T02:10:00Z", now), "02:10 UTC on 3 Dec");
  assert.equal(sessionEndText(null, now), null);
  assert.equal(sessionEndText("not a time", now), null);
});

test("another tab's report is accepted only as a time of activity, never one in the future", () => {
  const now = 2_000_000;
  assert.equal(activityTime({ type: ACTIVITY_MESSAGE, at: now - 10 }, now), now - 10);
  assert.equal(activityTime({ type: ACTIVITY_MESSAGE, at: now + 4_000 }, now), now + 4_000, "clock jitter");
  assert.equal(activityTime({ type: ACTIVITY_MESSAGE, at: now + 60_000 }, now), null);
  for (const bad of [null, undefined, "activity", 42, {}, { type: "other", at: now }, { type: ACTIVITY_MESSAGE }, { type: ACTIVITY_MESSAGE, at: "1" },
    { type: ACTIVITY_MESSAGE, at: Number.NaN }, { type: ACTIVITY_MESSAGE, at: Infinity }]) {
    assert.equal(activityTime(bad, now), null, JSON.stringify(bad));
  }
  assert.equal(ACTIVITY_CHANNEL, "za-platform-activity");
});

test("the Shell gives the idle sign-out to the platform Super Admin only, on every page it can open, once per account", () => {
  const frame = SHELL.slice(SHELL.indexOf("function Frame("), SHELL.indexOf("// Customer-organisation users work in"));
  assert.match(frame, /const idle = personaOf\(me\) === "platform" \? <IdleSignOut key=\{me\.actor_id\} \/> : null;/);
  assert.match(frame, /if \(isStandalone\(path\)\) return <>\{page\}\{idle\}<\/>;/);
  assert.match(frame, /<PlatformFrame [^>]*>\{page\}<\/PlatformFrame>\n\s+\{idle\}/);
  // After the session and first-password checks: never shown while signed out, unconfirmed, or on the forced change.
  assert.ok(frame.indexOf("const idle =") > frame.indexOf("if (me.must_change_password) return <ForcedPasswordChange />;"));
  // The organisation and content-staff chrome renders none.
  assert.equal((SHELL.match(/\{idle\}/g) ?? []).length, 2);
});

test("one timer and one set of listeners per mount, all removed when it unmounts", () => {
  const effect = IDLE.slice(IDLE.indexOf("useEffect(() => {\n    const now = Date.now();"), IDLE.indexOf("const open ="));
  assert.match(effect, /for \(const type of ACTIVITY_EVENTS\) window\.addEventListener\(type, onActivity, options\);/);
  assert.match(effect, /for \(const type of ACTIVITY_EVENTS\) window\.removeEventListener\(type, onActivity, options\);/);
  assert.match(effect, /ch\?\.addEventListener\("message", onReport\);[\s\S]*ch\?\.removeEventListener\("message", onReport\);\n\s+ch\?\.close\(\);/);
  assert.match(effect, /document\.addEventListener\("visibilitychange", onShown\);[\s\S]*document\.removeEventListener\("visibilitychange", onShown\);/);
  assert.match(effect, /return \(\) => \{\n\s+window\.clearTimeout\(timer\.current\);/);
  // Every check replaces the one timer before scheduling the next.
  const check = IDLE.slice(IDLE.indexOf("const check = useCallback"), IDLE.indexOf("const stay = useCallback"));
  assert.match(check, /if \(leaving\.current\) return;\n\s+window\.clearTimeout\(timer\.current\);/);
  assert.equal((IDLE.match(/window\.setTimeout\(/g) ?? []).length, 2);
  assert.equal((IDLE.match(/setInterval\(/g) ?? []).length, 0);
});

test("only the warning's buttons answer it here; another tab's activity closes it; staying makes no request", () => {
  assert.match(IDLE, /const onActivity = \(\) => \{\n\s+if \(warning\.current \|\| leaving\.current\) return;/);
  assert.match(IDLE, /if \(warning\.current\) check\(\);  \/\/ the person is active in another tab/);
  const stay = IDLE.slice(IDLE.indexOf("const stay = useCallback"), IDLE.indexOf("useEffect(() => {"));
  assert.doesNotMatch(stay, /logout|api|fetch|refresh|reloadAccess/);
  // Escape, Close and the backdrop are answers too; while signing out the dialog cannot be closed.
  assert.match(IDLE, /<Modal open=\{open\} onClose=\{stay\} [^>]*busy=\{signingOut\}>/);
  assert.match(IDLE, /<button ref=\{stayButton\} type="button" className="btn-primary" aria-describedby=\{`\$\{textId\} \$\{noteId\}`\} onClick=\{stay\}>Stay signed in<\/button>/);
  assert.match(IDLE, /onClick=\{\(\) => signOut\(false\)\}>Sign out now</);
});

test("signing out is the usual sign-out, the server session is never said to be extended, and nothing sensitive is stored", () => {
  const signOut = IDLE.slice(IDLE.indexOf("const signOut = useCallback"), IDLE.indexOf("const check = useCallback"));
  assert.match(signOut, /if \(automatic\) \{ try \{ sessionStorage\.setItem\(SESSION_ENDED_KEY, "1"\); \} catch \{\} \}\n\s+void logout\(\);/);
  assert.doesNotMatch(IDLE, /localStorage/);
  assert.equal((IDLE.match(/sessionStorage\./g) ?? []).length, 1, "only the sign-in page's one-time note");
  assert.doesNotMatch(IDLE, /\b(useApi|api|fetch)\s*[<(]/, "no request of its own");
  // Labelled as a convenience, not a server control (SA1 FE-05), and never as extending the session.
  assert.match(IDLE, /This is a safeguard in your browser, not a server setting\. Staying signed in doesn&apos;t extend your sign-in/);
  assert.doesNotMatch(IDLE, /extends? your session|session (is|was) extended/i);
  // The note the sign-in page shows once (lib/actor.tsx SESSION_ENDED_KEY, app/login/page.tsx).
  assert.match(read("../app/login/page.tsx"), /Your session has ended, so you were signed out\./);
});

/* ------------------------------------------- the warning was drawn under other dialogs (SA5 audit, fixed in T3) */
// Drawn in place at z-index 60, the warning was covered by any design-system dialog (components/ds Modal, also 60 and
// portaled to the end of <body> as it opens) and by the security-key confirmation (65), while it still took Escape and
// Tab as the topmost dialog: the countdown ran on, unseen, to the sign-out.

/** A Tailwind z-index class's value: z-60 and z-[60] are both 60. */
const zIndex = (cls) => { const m = /^z-\[?(\d+)\]?$/.exec(cls); assert.ok(m, cls); return Number(m[1]); };
/** Every .tsx file under `dir` (a URL), recursively. */
const tsxUnder = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) => e.isDirectory()
  ? tsxUnder(new URL(`${e.name}/`, dir)) : e.name.endsWith(".tsx") ? [new URL(e.name, dir)] : []);

test("the warning is drawn above every page dialog and the security-key confirmation, below the toasts", () => {
  const layer = /^const LAYER = "relative (z-\S+)";$/m.exec(IDLE);
  assert.ok(layer, "the warning is drawn in a layer of its own");
  const z = zIndex(layer[1]);
  const UI = read("../components/ui.tsx");
  const FEEDBACK = read("../components/ds/Feedback.tsx");
  const CONFIRM = read("../components/ActionConfirmation.tsx");
  const uiModal = /export function Modal\([\s\S]*?className="za-overlay-in fixed inset-0 (z-\S+) /.exec(UI);
  const dsModal = /export function Modal\([\s\S]*?createPortal\(\n\s+<div className="fixed inset-0 (z-\S+) /.exec(FEEDBACK);
  const confirm = /^const LAYER = "relative (z-\S+)";$/m.exec(CONFIRM);
  assert.ok(uiModal && dsModal && confirm, "the other dialogs' layers");
  for (const [what, cls] of [["the shared Modal", uiModal[1]], ["the design-system Modal", dsModal[1]], ["the security-key confirmation", confirm[1]]]) {
    assert.ok(z > zIndex(cls), `above ${what} (${cls}): ${layer[1]}`);
  }
  // Above every full-screen overlay of the app, and below the toasts, as the confirmation is.
  const overlays = [new URL("../components/", import.meta.url), new URL("../app/", import.meta.url)].flatMap(tsxUnder)
    .flatMap((f) => [...readFileSync(f, "utf8").matchAll(/\bfixed inset-0 (?:[\w/[\].:-]+ )*?(z-\[?\d+\]?)/g)].map((m) => [f.pathname, zIndex(m[1])]));
  assert.ok(overlays.length >= 3, "the overlays were found");
  for (const [file, oz] of overlays) assert.ok(oz < z, `${file}: a full-screen overlay at z-index ${oz} would cover the warning (${z})`);
  const toasts = [/export function ToastProvider[\s\S]*?"fixed bottom-4 right-4 (z-\S+) /.exec(UI), / fixed bottom-4 right-4 (z-\S+) /.exec(FEEDBACK)];
  for (const t of toasts) assert.ok(t && z < zIndex(t[1]), "below the toasts");

  // Portaled to <body> in that layer, as the confirmation is, so no ancestor's stacking context can hold it under a
  // page dialog; and only while a warning is due, so nothing touches <body> before (or on the server).
  assert.match(IDLE, /^import \{ createPortal \} from "react-dom";$/m);
  assert.match(IDLE, /if \(!open\) return null;\n\s+return createPortal\(\n\s+<div className=\{LAYER\}>\n\s+<Modal open=\{open\} onClose=\{stay\} /);
  assert.match(IDLE, /<\/Modal>\n\s+<\/div>,\n\s+document\.body,\n\s+\);\n\}\n?$/);
  // Every hook runs before that return, on every render, so the timer, listeners and focus are kept as they were.
  const body = IDLE.slice(IDLE.indexOf("export function IdleSignOut()"));
  const early = body.indexOf("if (!open) return null;");
  assert.ok(early > 0);
  assert.doesNotMatch(body.slice(early), /\buse[A-Z]\w*\(/, "no hook after the early return");
  assert.match(body.slice(0, early), /useEffect\(\(\) => \{ if \(open\) stayButton\.current\?\.focus\(\); \}, \[open\]\);/);
  // The shared Modal still, so it is one more dialog on the same stack: once open over another, it is the topmost and
  // takes Escape (Stay signed in) and Tab. No second modal system.
  assert.match(IDLE, /^import \{ Modal \} from "\.\/ui";$/m);
  assert.doesNotMatch(IDLE, /from "\.\/ds"|role="dialog"|fixed inset-0/);
});
