// SA4 · FE-08: the frontend build stamp (next.config.ts `env`, lib/buildStamp.ts, shown on Service Health). No test
// framework is installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node
// 22.18 or later). From frontend/:
//     node --test lib/buildStamp.test.mjs
// next.config.ts is imported as Next.js loads it, once as `next dev` and once as `next build` would (NODE_ENV), and the
// stamp it bakes is checked: only the kind, build time, commit, uncommitted flag and package version, nothing
// sensitive. The production import runs `git rev-parse` and `git status` read-only (GIT_OPTIONAL_LOCKS=0) in this
// directory, as a build does. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { readBuildStamp } from "./buildStamp.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const VERSION = JSON.parse(read("package.json")).version;
const KEYS = ["ZA_BUILD_COMMIT", "ZA_BUILD_DIRTY", "ZA_BUILD_KIND", "ZA_BUILD_TIME", "ZA_BUILD_VERSION"];

let n = 0;
/** next.config.ts's `env`, evaluated under NODE_ENV `mode` (a fresh module each time), restoring NODE_ENV after. */
async function stampFor(mode) {
  const saved = process.env.NODE_ENV;
  process.env.NODE_ENV = mode;
  try {
    const { default: config } = await import(`${new URL("../next.config.ts", import.meta.url).href}?stamp=${++n}`);
    return config.env;
  } finally {
    if (saved === undefined) delete process.env.NODE_ENV; else process.env.NODE_ENV = saved;
  }
}

test("next dev: the stamp says development and claims no build time or commit", async () => {
  const env = await stampFor("development");
  assert.deepEqual(Object.keys(env).sort(), KEYS);
  assert.deepEqual(env, { ZA_BUILD_KIND: "development", ZA_BUILD_TIME: "", ZA_BUILD_COMMIT: "", ZA_BUILD_DIRTY: "", ZA_BUILD_VERSION: VERSION });
  assert.deepEqual(readBuildStamp({ kind: env.ZA_BUILD_KIND, time: env.ZA_BUILD_TIME, commit: env.ZA_BUILD_COMMIT, dirty: env.ZA_BUILD_DIRTY, version: env.ZA_BUILD_VERSION }),
    { kind: "development", version: VERSION });
});

test("next build: kind, ISO build time, a commit hash or nothing, a dirty flag or nothing, the package version", async () => {
  const before = Date.now();
  const env = await stampFor("production");
  assert.deepEqual(Object.keys(env).sort(), KEYS);
  assert.equal(env.ZA_BUILD_KIND, "production");
  assert.match(env.ZA_BUILD_TIME, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/);
  assert.ok(Date.parse(env.ZA_BUILD_TIME) >= before - 1000);
  assert.match(env.ZA_BUILD_COMMIT, /^(?:[0-9a-f]{12})?$/, "a short commit hash, or empty when git is unavailable");
  assert.match(env.ZA_BUILD_DIRTY, /^(?:true|false)?$/);
  if (!env.ZA_BUILD_COMMIT) assert.equal(env.ZA_BUILD_DIRTY, "", "no commit, so whether it was changed is unknown too");
  assert.equal(env.ZA_BUILD_VERSION, VERSION);
  const stamp = readBuildStamp({ kind: env.ZA_BUILD_KIND, time: env.ZA_BUILD_TIME, commit: env.ZA_BUILD_COMMIT, dirty: env.ZA_BUILD_DIRTY, version: env.ZA_BUILD_VERSION });
  assert.equal(stamp.kind, "production");
  assert.equal(stamp.builtAt, env.ZA_BUILD_TIME);
  assert.equal(stamp.commit, env.ZA_BUILD_COMMIT || null);
});

test("the stamp carries nothing sensitive: no path, host, user, branch or other environment value", async () => {
  const env = await stampFor("production");
  const values = Object.values(env).join(" ");
  for (const secretish of [process.cwd(), FRONTEND, process.env.USERNAME, process.env.USER, process.env.COMPUTERNAME, process.env.HOSTNAME]) {
    if (secretish) assert.ok(!values.includes(secretish), "no machine or user detail");
  }
  assert.doesNotMatch(values, /[\\/]|@|vijay-changes|main\b/i, "no path, address or branch name");
  const config = read("next.config.ts");
  // git is asked for the commit and the working-tree status only (no branch, remote, author or path).
  assert.deepEqual([...config.matchAll(/\bgit\((\[[^\]]*\])\)/g)].map((m) => m[1]),
    ['["rev-parse", "--short=12", "HEAD"]', '["status", "--porcelain", "--", "."]']);
  assert.doesNotMatch(config, /\bos\.|hostname|userInfo/);
  assert.match(config, /GIT_OPTIONAL_LOCKS: "0"/, "git runs without taking the index lock");
});

test("readBuildStamp: values that are missing or malformed are 'not recorded', never shown as given", () => {
  assert.deepEqual(readBuildStamp({}), { kind: "unknown" });
  assert.deepEqual(readBuildStamp({ kind: "staging", commit: "abcdef123456" }), { kind: "unknown" });
  assert.deepEqual(readBuildStamp({ kind: "development", version: "not-a-version" }), { kind: "development", version: null });
  assert.deepEqual(readBuildStamp({ kind: "production" }), { kind: "production", builtAt: null, commit: null, uncommitted: null, version: null });
  assert.deepEqual(readBuildStamp({ kind: "production", time: "yesterday", commit: "<script>", dirty: "maybe", version: "1.0" }),
    { kind: "production", builtAt: null, commit: null, uncommitted: null, version: null });
  assert.deepEqual(readBuildStamp({ kind: "production", time: "2026-12-03T10:00:00.000Z", commit: "0123456789ab", dirty: "true", version: "1.0.0" }),
    { kind: "production", builtAt: "2026-12-03T10:00:00.000Z", commit: "0123456789ab", uncommitted: true, version: "1.0.0" });
  assert.equal(readBuildStamp({ kind: "production", dirty: "false" }).uncommitted, false);
  assert.equal(readBuildStamp({ kind: "production", commit: "ABCDEF1" }).commit, null, "git prints lowercase hashes");
});

test("Service Health shows the stamp as recorded, and says plainly when there is none", () => {
  const src = read("components/PlatformServiceHealth.tsx");
  assert.match(src, /readBuildStamp\(BUILD_ENV\)/);
  assert.match(src, /<FrontendBuild \/>/);
  assert.match(src, /This build carries no build stamp\./);
  assert.match(src, /Not recorded/);
  // Every value is inlined at build time from the stamp, not read from the environment the browser runs in.
  assert.match(read("lib/buildStamp.ts"), /kind: process\.env\.ZA_BUILD_KIND,/);
});
