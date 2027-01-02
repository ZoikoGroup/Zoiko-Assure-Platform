/* The frontend test gate (node_test_gate.mjs) refuses every run that proves nothing. Run from frontend/, as CI runs the
   gate:  node --test ../.github/scripts/node_test_gate.test.mjs
   Each case names one temporary file, so the gate also reports the committed frontend files it was not given; those
   reports are checked once and left out elsewhere. No dependencies. */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { after } from "node:test";
import { fileURLToPath } from "node:url";

const GATE = fileURLToPath(new URL("./node_test_gate.mjs", import.meta.url));
const FRONTEND = fileURLToPath(new URL("../../frontend", import.meta.url));
const dir = mkdtempSync(path.join(tmpdir(), "node-gate-"));
after(() => rmSync(dir, { recursive: true, force: true }));
const HEAD = 'import test from "node:test"; import assert from "node:assert/strict";\n';
const OK = 'test("one", () => {});\ntest("two", () => {});\n';

let n = 0;
function gate(source, needed, ...args) {
  const file = path.join(dir, `case${++n}.test.mjs`), summary = path.join(dir, `summary${n}.json`);
  if (source !== null) writeFileSync(file, HEAD + source);
  const name = path.relative(FRONTEND, file).split(path.sep).join("/");
  const { NODE_TEST_CONTEXT: _, ...env } = process.env; // set by the runner of this file; the gate starts its own
  const r = spawnSync(process.execPath, [GATE, "--summary-json", summary, ...args, ...(needed === null ? [] : [`${name}=${needed}`])],
    { cwd: FRONTEND, env, encoding: "utf8", timeout: 60_000 });
  assert.ok(existsSync(summary), r.stdout + r.stderr);
  const out = JSON.parse(readFileSync(summary, "utf8"));
  return { ...out, exit: r.status, name, unnamed: out.problems.filter((p) => p.endsWith("so it would not run")),
    mine: out.problems.filter((p) => !p.endsWith("so it would not run")) };
}

test("a file that ran at least its number of tests, all passing, has nothing against it", () => {
  const r = gate(OK, 2, "--context", "commit=abc", "--context", "node=v=1");
  assert.deepEqual(r.mine, []);
  assert.deepEqual(r.files, [{ file: r.name, passed: 2, ran: 2, needed: 2 }]);
  assert.deepEqual(r.context, { commit: "abc", node: "v=1" });
  assert.deepEqual(r.tests.map((t) => [t.name, t.status]), [["one", "passed"], ["two", "passed"]]);
});

for (const [what, source, needed, problem] of [
  ["fewer tests than its floor", OK, 3, /: 2 passed of 2 run, 3 required/],
  ["a failing test", OK + 'test("three", () => assert.equal(1, 2));', 2, /: 2 passed of 3 run, 2 required/],
  ["a skipped test", OK + 'test.skip("three", () => {});', 2, /: 2 passed of 3 run, 2 required/],
  ["a todo test", OK + 'test.todo("three");', 2, /: 2 passed of 3 run, 2 required/],
  ["a failing test inside a describe block", 'import { describe } from "node:test";\ndescribe("group", () => {\n' + OK + 'test("three", () => assert.fail("no"));\n});', 2, /: 2 passed of 3 run, 2 required/],
  ["a file that cannot be loaded", 'throw new Error("broken");', 1, /: 0 passed of 1 run, 1 required/],
  ["a file that is gone", null, 1, /: the file is missing$/],
]) {
  test(`${what} fails the gate`, () => {
    const r = gate(source, needed);
    assert.equal(r.mine.length, 1, JSON.stringify(r.mine));
    assert.ok(r.mine[0].startsWith(r.name), r.mine[0]);
    assert.match(r.mine[0], problem);
    assert.equal(r.gate, "FAIL");
    assert.equal(r.exit, 1);
  });
}

test("tests in a describe block count one by one, the block itself does not", () => {
  const r = gate('import { describe } from "node:test";\ndescribe("group", () => {\n' + OK + "});", 2);
  assert.deepEqual(r.mine, []);
  assert.deepEqual(r.files[0], { file: r.name, passed: 2, ran: 2, needed: 2 });
});

test("a frontend test file that is not named fails the gate, and so does naming none", () => {
  const r = gate(OK, 2);
  assert.ok(r.unnamed.some((p) => p.startsWith("lib/errors.test.mjs:")), r.unnamed.join("\n"));
  assert.equal(r.exit, 1);
  const none = gate(OK, null);
  assert.deepEqual(none.mine, ["no test files were named"]);
  assert.equal(none.exit, 1);
});
