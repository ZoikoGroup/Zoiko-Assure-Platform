/* The frontend's build stamp (SA4 · FE-08), as next.config.ts bakes it into the build (ZA_BUILD_*, its `env`), read and
   checked for Service Health. Pure: lib/buildStamp.test.mjs runs readBuildStamp under Node's built-in test runner.
   A value that is missing or does not have its expected form is reported as not recorded, never shown as given. */

/** The raw values, inlined at build time (each `process.env.ZA_BUILD_*` below is replaced by next build / next dev). */
export type BuildEnv = { kind?: string; time?: string; commit?: string; dirty?: string; version?: string };
export const BUILD_ENV: BuildEnv = {
  kind: process.env.ZA_BUILD_KIND,
  time: process.env.ZA_BUILD_TIME,
  commit: process.env.ZA_BUILD_COMMIT,
  dirty: process.env.ZA_BUILD_DIRTY,
  version: process.env.ZA_BUILD_VERSION,
};

export type BuildStamp =
  /** next dev: not a build, so nothing is stamped. */
  | { kind: "development"; version: string | null }
  /** A production build. Null fields were not recorded at build time. */
  | { kind: "production"; builtAt: string | null; commit: string | null; uncommitted: boolean | null; version: string | null }
  /** No stamp at all: a build made without this configuration. */
  | { kind: "unknown" };

const COMMIT = /^[0-9a-f]{7,40}$/;
const VERSION = /^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/;

export function readBuildStamp(env: BuildEnv): BuildStamp {
  const version = env.version && VERSION.test(env.version) ? env.version : null;
  if (env.kind === "development") return { kind: "development", version };
  if (env.kind !== "production") return { kind: "unknown" };
  const t = env.time ? Date.parse(env.time) : NaN;
  return {
    kind: "production",
    builtAt: Number.isNaN(t) ? null : new Date(t).toISOString(),
    commit: env.commit && COMMIT.test(env.commit) ? env.commit : null,
    uncommitted: env.dirty === "true" ? true : env.dirty === "false" ? false : null,
    version,
  };
}
