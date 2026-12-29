import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { NextConfig } from "next";

/* Build stamp (SA4 · FE-08), baked into the build as ZA_BUILD_* (`env` below) and shown on Service Health
   (lib/buildStamp.ts). Only what the repository can state reliably at build time, and nothing sensitive:
     ZA_BUILD_KIND ...... "production" for `next build`, "development" for `next dev` (no stamp is claimed there)
     ZA_BUILD_TIME ...... when `next build` read this configuration (ISO, UTC)
     ZA_BUILD_COMMIT .... the source commit (git rev-parse --short=12 HEAD), or "" when git or the repository is absent
     ZA_BUILD_DIRTY ..... "true" when the frontend had uncommitted or untracked changes at build time (git status in this
                          directory), "false" when it had none, "" when unknown: a bare commit hash would misdescribe a
                          build made from uncommitted work
     ZA_BUILD_VERSION ... package.json's version
   No branch name, path, host, user or environment variable is included. git runs in the directory the build runs in
   (the frontend, for `npm run build`), read-only: GIT_OPTIONAL_LOCKS=0 stops `git status` refreshing the index. */
function git(args: string[]): string | null {
  try {
    return execFileSync("git", args, { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], timeout: 5000, windowsHide: true,
      env: { ...process.env, GIT_OPTIONAL_LOCKS: "0" } }).trim();
  } catch {
    return null;
  }
}

function buildStamp(): Record<string, string> {
  let version = "";
  try { version = String(JSON.parse(readFileSync(join(process.cwd(), "package.json"), "utf8")).version ?? ""); } catch {}
  if (process.env.NODE_ENV !== "production") {
    return { ZA_BUILD_KIND: "development", ZA_BUILD_TIME: "", ZA_BUILD_COMMIT: "", ZA_BUILD_DIRTY: "", ZA_BUILD_VERSION: version };
  }
  const commit = git(["rev-parse", "--short=12", "HEAD"]);
  const status = commit ? git(["status", "--porcelain", "--", "."]) : null;
  return { ZA_BUILD_KIND: "production", ZA_BUILD_TIME: new Date().toISOString(), ZA_BUILD_COMMIT: commit ?? "",
    ZA_BUILD_DIRTY: status === null ? "" : status ? "true" : "false", ZA_BUILD_VERSION: version };
}

/* Browser security headers on every response (SA3 · FE-07; SA1 finding S-07, partly). `next build` bakes them into the
   build for `next start`; `next dev` applies them as it runs (and restarts itself when this file changes).

   Enforced, so they change what a browser does:
     X-Frame-Options: DENY .................................. no page may be shown inside a frame (clickjacking)
     X-Content-Type-Options: nosniff ........................ responses are used only as their declared type
     Referrer-Policy: strict-origin-when-cross-origin ....... other sites receive this site's origin at most, never a
                                                              page address (record pages carry organisation and record IDs)
     Permissions-Policy ..................................... camera, geolocation, payment and USB are off; microphone is same-origin only (assistant voice input)
   Report-only (Content-Security-Policy-Report-Only): a description of what the application loads and connects to. A
   browser reports anything outside it, in its console, and blocks nothing: the policy is observed before it is ever
   enforced. Its limits:
     - Scripts. Next.js inlines its bootstrap scripts, and app/layout.tsx its theme script, so inline scripts must be
       allowed ('unsafe-inline'); the policy therefore cannot tell an injected inline script from the application's own.
       Nonce-based scripts need per-request (dynamic) rendering and middleware, a separate change.
     - Reports go to the browser console only: no report-uri / report-to collector exists to receive them.
     - Hosts are this site plus the API origin. A deployment that serves assets from another host (a CDN assetPrefix,
       separate image or font hosts) must add it here; HSTS belongs to the TLS-terminating proxy, not to this file. */

/** The API the browser bundle is built to call: NEXT_PUBLIC_API_URL, or lib/api.ts's own fallback. */
const DEFAULT_API_URL = "http://localhost:8000/api";

/** The API's origin for connect-src: null when the API is addressed relative to this site ('self' covers it) or the
 *  setting is not a URL. */
function apiOrigin(url: string): string | null {
  try {
    const origin = new URL(url).origin;
    return origin === "null" ? null : origin;
  } catch {
    return null;
  }
}

/** The report-only policy. `dev`: next dev also evaluates code (React Refresh, source maps), which a build never does. */
function contentSecurityPolicy(dev: boolean, api: string | null, evidox: string | null = null): string {
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline'",  // React style attributes
    "img-src 'self' data:",               // app/globals.css draws the select arrow as a data: image
    "font-src 'self'",                    // IBM Plex is served from this app (next/font, app/layout.tsx)
    `connect-src 'self'${api ? ` ${api}` : ""}${evidox && evidox !== api ? ` ${evidox}` : ""}`,   // evidox: the public assistant's own API, only when configured
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

const nextConfig: NextConfig = {
  reactStrictMode: true,
  // Hide the Next.js dev-tools "N" badge and its route/Turbopack menu in `next dev`. Build and runtime errors still
  // surface through the Next.js issues badge and error overlay; production builds never show the badge.
  devIndicators: false,
  // The build stamp (SA4 · FE-08): inlined into the build for lib/buildStamp.ts.
  env: buildStamp(),
  // Only the container image asks for the self-contained server (frontend/Dockerfile): `next start`, which every other
  // build is made for, does not run one.
  output: process.env.ZA_NEXT_STANDALONE === "1" ? "standalone" : undefined,
  async headers() {
    const dev = process.env.NODE_ENV !== "production";
    const api = apiOrigin(process.env.NEXT_PUBLIC_API_URL || DEFAULT_API_URL);
    const evidox = process.env.NEXT_PUBLIC_EVIDOX_API_BASE ? apiOrigin(process.env.NEXT_PUBLIC_EVIDOX_API_BASE) : null;
    return [{
      source: "/:path*",
      headers: [
        { key: "Content-Security-Policy-Report-Only", value: contentSecurityPolicy(dev, api, evidox) },
        { key: "X-Frame-Options", value: "DENY" },
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        { key: "Permissions-Policy", value: "camera=(), microphone=(self), geolocation=(), payment=(), usb=()" },
      ],
    }];
  },
};

export default nextConfig;
