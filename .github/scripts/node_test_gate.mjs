#!/usr/bin/env node
/* CI gate over the frontend's node:test files (see docs/ci-cd.md). Run from frontend/:

     node ../.github/scripts/node_test_gate.mjs [--summary-json FILE] [--context NAME=VALUE]... lib/a.test.mjs=12 ...

   `node --test` passes when a file defines no tests, when tests are skipped and when a file is gone from its glob. This
   runs the named files itself and fails unless each one exists, ran at least its number of tests and had every test
   pass (none failed, skipped or todo), and unless every test file of the frontend is named. No dependencies. */
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { run } from "node:test";

const required = new Map(), context = {}, problems = [];
let summaryFile = null;
for (const args = process.argv.slice(2); args.length;) {
  const arg = args.shift();
  if (arg === "--summary-json") { summaryFile = args.shift(); continue; }
  const [name, value] = (arg === "--context" ? args.shift() : arg).split(/=(.*)/s);
  if (arg === "--context") context[name] = value;
  else required.set(name, Number(value || 1));
}
if (!required.size) problems.push("no test files were named");

const committed = execFileSync("git", ["ls-files", "--cached", "--others", "--exclude-standard", "*.test.mjs", "*.test.ts", "*.test.tsx"], { encoding: "utf8" });
for (const file of committed.split("\n").filter(Boolean)) if (!required.has(file)) problems.push(`${file}: not named in this gate, so it would not run`);

const present = [...required.keys()].filter((f) => existsSync(f));
const tests = [];
const relative = (file) => path.relative(process.cwd(), file).split(path.sep).join("/");
if (present.length) {
  for await (const { type, data } of run({ files: present.map((f) => path.resolve(f)), concurrency: true })) {
    if (type !== "test:pass" && type !== "test:fail") continue;
    if (data.details?.type === "suite") continue;
    const status = data.skip !== undefined ? "skipped" : data.todo !== undefined ? "todo" : type === "test:pass" ? "passed" : "failed";
    const error = data.details?.error;
    tests.push({ file: relative(data.file ?? data.name), name: data.name, status, ...(status === "failed" && { message: String(error?.cause?.message ?? error?.message).slice(0, 600) }) });
  }
}

const files = [...required].map(([file, needed]) => {
  const mine = tests.filter((t) => t.file === file);
  const passed = mine.filter((t) => t.status === "passed").length;
  if (!present.includes(file)) problems.push(`${file}: the file is missing`);
  else if (passed < needed || passed !== mine.length) problems.push(`${file}: ${passed} passed of ${mine.length} run, ${needed} required to execute and pass`);
  return { file, passed, ran: mine.length, needed };
});
const stray = tests.filter((t) => !required.has(t.file));
if (stray.length) problems.push(`${stray.length} result(s) could not be matched to a named file: ${stray[0].file}`);

const count = (status) => tests.filter((t) => t.status === status).length;
for (const t of tests) if (t.status !== "passed") console.log(`${t.status.toUpperCase()}: ${t.file} :: ${t.name}${t.message ? `\n    ${t.message.split("\n").slice(0, 3).join("\n    ")}` : ""}`);
console.log(`${files.length} files: ${count("passed")} passed, ${count("failed")} failed, ${count("skipped")} skipped, ${count("todo")} todo`);
console.log(problems.length ? "Gate: FAIL" : "Gate: PASS");
for (const p of problems) console.log(`::error title=Frontend tests::${p}`);
if (summaryFile) {
  mkdirSync(path.dirname(summaryFile), { recursive: true });
  writeFileSync(summaryFile, JSON.stringify({ gate: problems.length ? "FAIL" : "PASS", context, problems, files, tests }, null, 2));
}
process.exit(problems.length ? 1 : 0);
