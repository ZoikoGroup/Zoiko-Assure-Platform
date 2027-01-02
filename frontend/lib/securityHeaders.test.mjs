// SA3 · FE-07: the browser security headers in next.config.ts. No test framework is installed in this frontend, so this
// uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/securityHeaders.test.mjs
// next.config.ts is imported as Next.js loads it and its headers() is called under the environments a build or a
// development server gives it. The application source is read to check that the policy describes what the application
// actually loads. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");
const { default: config } = await import(new URL("../next.config.ts", import.meta.url).href);

/** The header rules next.config.ts gives for `env` (NODE_ENV, NEXT_PUBLIC_API_URL; undefined = unset), restoring it after. */
async function rulesFor(env) {
  const saved = Object.fromEntries(Object.keys(env).map((k) => [k, process.env[k]]));
  const put = (vars) => { for (const [k, v] of Object.entries(vars)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; } };
  put(env);
  try { return await config.headers(); } finally { put(saved); }
}
async function headersFor(env) {
  const rules = await rulesFor(env);
  return Object.fromEntries(rules[0].headers.map((h) => [h.key, h.value]));
}
/** A policy as directive -> sources. */
const directives = (csp) => Object.fromEntries(csp.split(";").map((d) => d.trim().split(/\s+/)).map(([name, ...sources]) => [name, sources]));
const PROD = { NODE_ENV: "production", NEXT_PUBLIC_API_URL: "http://localhost:8000/api" };

test("every route gets the headers: one rule for every path", async () => {
  const rules = await rulesFor(PROD);
  assert.equal(rules.length, 1);
  assert.equal(rules[0].source, "/:path*");
  assert.deepEqual(Object.keys(await headersFor(PROD)).sort(),
    ["Content-Security-Policy-Report-Only", "Permissions-Policy", "Referrer-Policy", "X-Content-Type-Options", "X-Frame-Options"]);
});

test("the Content Security Policy is report-only: no enforcing policy is sent and no collector is assumed", async () => {
  for (const env of [PROD, { ...PROD, NODE_ENV: "development" }]) {
    const h = await headersFor(env);
    assert.equal(h["Content-Security-Policy"], undefined, "no enforced CSP");
    assert.ok(h["Content-Security-Policy-Report-Only"]);
    assert.doesNotMatch(h["Content-Security-Policy-Report-Only"], /report-uri|report-to/, "no reporting endpoint exists to name");
  }
});

test("the policy describes the application: this site, the API origin, inline bootstrap scripts and styles, data: images", async () => {
  const d = directives((await headersFor(PROD))["Content-Security-Policy-Report-Only"]);
  assert.deepEqual(d["default-src"], ["'self'"]);
  assert.deepEqual(d["script-src"], ["'self'", "'unsafe-inline'"], "no 'unsafe-eval' in a build");
  assert.deepEqual(d["style-src"], ["'self'", "'unsafe-inline'"]);
  assert.deepEqual(d["img-src"], ["'self'", "data:"]);
  assert.deepEqual(d["font-src"], ["'self'"]);
  assert.deepEqual(d["connect-src"], ["'self'", "http://localhost:8000"]);
  assert.deepEqual(d["object-src"], ["'none'"]);
  assert.deepEqual(d["base-uri"], ["'self'"]);
  assert.deepEqual(d["form-action"], ["'self'"]);
  assert.deepEqual(d["frame-ancestors"], ["'none'"]);
  // next dev evaluates code (React Refresh, source maps); only then is 'unsafe-eval' described.
  const dev = directives((await headersFor({ ...PROD, NODE_ENV: "development" }))["Content-Security-Policy-Report-Only"]);
  assert.deepEqual(dev["script-src"], ["'self'", "'unsafe-inline'", "'unsafe-eval'"]);
});

test("connect-src names the API origin the build is configured with, never a fixed host", async () => {
  const connect = async (url) => directives((await headersFor({ NODE_ENV: "production", NEXT_PUBLIC_API_URL: url }))["Content-Security-Policy-Report-Only"])["connect-src"];
  assert.deepEqual(await connect("https://api.assure.example/api"), ["'self'", "https://api.assure.example"]);
  assert.deepEqual(await connect("http://127.0.0.1:8999/api/"), ["'self'", "http://127.0.0.1:8999"]);
  assert.deepEqual(await connect("/api"), ["'self'"], "an API behind this site's own origin is covered by 'self'");
  assert.deepEqual(await connect("not a url"), ["'self'"]);
  // Unset: the same fallback the browser bundle uses (lib/api.ts).
  assert.deepEqual(await connect(undefined), ["'self'", "http://localhost:8000"]);
  const fallback = read("lib/api.ts").match(/export const API = process\.env\.NEXT_PUBLIC_API_URL \|\| "([^"]+)";/)[1];
  assert.equal(new URL(fallback).origin, "http://localhost:8000");
  assert.match(read("next.config.ts"), new RegExp(`const DEFAULT_API_URL = "${fallback.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&")}";`));
});

test("the enforced headers: no framing, no type sniffing, no page addresses to other sites, unused device features off", async () => {
  const h = await headersFor(PROD);
  assert.equal(h["X-Frame-Options"], "DENY");
  assert.equal(h["X-Content-Type-Options"], "nosniff");
  assert.equal(h["Referrer-Policy"], "strict-origin-when-cross-origin");
  assert.equal(h["Permissions-Policy"], "camera=(), microphone=(self), geolocation=(), payment=(), usb=()");
});

test("the existing configuration is kept", () => {
  assert.equal(config.reactStrictMode, true);
  assert.equal(config.devIndicators, false);
});

test("the application loads nothing the policy leaves out", () => {
  const files = [];
  const walk = (dir) => {
    for (const name of readdirSync(path.join(FRONTEND, dir))) {
      const rel = `${dir}/${name}`;
      if (statSync(path.join(FRONTEND, rel)).isDirectory()) walk(rel);
      else if (/\.(tsx?|css)$/.test(name) && !/\.test\./.test(name)) files.push(rel);
    }
  };
  ["app", "components", "lib"].forEach(walk);
  const all = files.map((f) => [f, read(f)]);
  // No frames, plugins, workers or evaluated code, which default-src / object-src / script-src would report.
  for (const [f, src] of all) {
    assert.doesNotMatch(src, /<iframe|<object|<embed|new Worker\(|new Function\(|\beval\(/, f);
    // No resource from another host: images, scripts, styles and fonts are this site's own.
    assert.doesNotMatch(src, /\b(src|href)=\{?["'`]https?:\/\//, f);
  }
  // Fonts come from next/font (served from this site), not a Google Fonts stylesheet.
  const layout = read("app/layout.tsx");
  assert.match(layout, /from "next\/font\/google"/);
  assert.doesNotMatch(layout, /<link[^>]+fonts\.googleapis/);
  // The one inline script the application writes itself is the theme script; Next.js adds its own bootstrap scripts.
  assert.equal(all.filter(([, src]) => /dangerouslySetInnerHTML/.test(src)).map(([f]) => f).join(), "app/layout.tsx");
});
