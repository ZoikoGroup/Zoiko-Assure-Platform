// lib/controlShortcut.ts against the backend it follows. No test framework is installed in this frontend, so this uses
// Node's built-in runner, which strips the TypeScript types (Node 22.18 or later). From frontend/:
//     node --test lib/controlShortcut.test.mjs
// The backend source is only read: the control create request and guard, the duplicate rule, the order in which a
// dossier resolves a control's implementation, and the dossier fields the shortcut uses are compared with
// backend/app/routers/assurance.py and engines/assurance.py, so a change there fails here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  IMPLEMENT_PERMISSION, isPlainId, dossierHref, implementControlHref, controlHref, controlsReturnHref, readShortcut, controlAction,
} from "./controlShortcut.ts";

const read = (p) => readFileSync(new URL(`../../backend/${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const ROUTER = read("app/routers/assurance.py");
const ENGINE = read("app/engines/assurance.py");

function block(src, marker) {
  const start = src.indexOf(marker);
  assert.ok(start >= 0, `${marker} not found in the backend source`);
  const lines = src.slice(start).split("\n");
  let i = 0;
  if (marker.startsWith("@")) while (i < lines.length && !/^(async )?def /.test(lines[i])) i++;
  for (let depth = 0; i < lines.length; i++) {
    for (const ch of lines[i]) depth += "([{".includes(ch) ? 1 : ")]}".includes(ch) ? -1 : 0;
    if (depth === 0) break;
  }
  i++;
  while (i < lines.length && !/^\S/.test(lines[i])) i++;
  return lines.slice(0, i).join("\n");
}
const fields = (model) => [...model.matchAll(/^ {4}(\w+)\s*:/gm)].map((m) => m[1]).filter((n) => n !== "model_config");

/* ------------------------------------------------------------------ the backend behaviour followed */

test("implementing a control names a control key and a scope subject, and no obligation (the backend dependency)", () => {
  const model = block(ROUTER, "class ControlIn(BaseModel):");
  assert.match(model, /extra="forbid"/);
  const f = fields(model);
  assert.ok(f.includes("control_key") && f.includes("subject_id"), f.join(","));
  assert.ok(!f.some((x) => /obligation|lineage/.test(x)), `no obligation field: ${f.join(",")}`);
});

test("POST /controls: manage_controls, and a second implementation of the same control and scope is refused 409", () => {
  const route = block(ROUTER, '@router.post("/controls")');
  assert.match(route, new RegExp(`authorize\\("${IMPLEMENT_PERMISSION}"\\)`));
  assert.match(route, /if dupe:\n\s+raise HTTPException\(409, dupe_msg\)/);
  assert.match(route, /return to_dict\(ci\)/);  // the created implementation, with its control_implementation_id
});

test("a dossier resolves a control for the obligation's own subject first, then its legal entity", () => {
  const leaf = block(ENGINE, "def _leaf_subject_ids(");
  assert.match(leaf, /subj_ids = \[subject\.subject_id\]/);
  assert.match(leaf, /Subject\.subject_type == "LEGAL_ENTITY"[\s\S]*subj_ids\.append\(ent\.subject_id\)/);
  assert.match(block(ENGINE, "def _resolve_impl("), /subj_ids = _leaf_subject_ids\(db, tenant_id, subject\)/);
  const dossier = block(ROUTER, '@router.get("/obligations/{lineage}")');
  assert.match(dossier, /ci = asr\._resolve_impl\(ctx\.db, ctx\.tenant, k, subject,/);
  assert.match(dossier, /"implementation": to_dict\(ci\) if ci else None/);
  assert.match(dossier, /"subject": to_dict\(subject\) if subject else/);
});

/* ------------------------------------------------------------------ addresses */

test("only plain identifiers are accepted as context", () => {
  for (const v of ["C_ICT_INCIDENT_PROCESS", "subj-entity-eu", "2359bcfa-93e8-4f8f-a3e9-c2e861935b85", "x", "a.b_c-d"]) assert.equal(isPlainId(v), true, v);
  for (const v of ["", null, undefined, 7, "javascript:alert(1)", "https://evil.example", "//evil", "../x", "a/b", "a b", "<script>", "-x", ".x", "a..b", "x".repeat(129), "a?b=c", "a#b", "%2e%2e"]) {
    assert.equal(isPlainId(v), false, String(v));
  }
});

test("the implement link carries the control, the scope and the dossier, and reads back exactly", () => {
  const href = implementControlHref("C_ICT_INCIDENT_PROCESS", "subj-entity-eu", "2359bcfa-93e8-4f8f-a3e9-c2e861935b85");
  assert.equal(href, "/controls?implement=C_ICT_INCIDENT_PROCESS&subject=subj-entity-eu&from=2359bcfa-93e8-4f8f-a3e9-c2e861935b85");
  const back = readShortcut(new URLSearchParams(href.split("?")[1]));
  assert.deepEqual(back, { implement: "C_ICT_INCIDENT_PROCESS", subject: "subj-entity-eu", from: "2359bcfa-93e8-4f8f-a3e9-c2e861935b85" });
  assert.equal(dossierHref(back.from), "/obligations/2359bcfa-93e8-4f8f-a3e9-c2e861935b85");
});

test("unsafe or partial context is dropped, never used", () => {
  assert.deepEqual(readShortcut(new URLSearchParams("implement=javascript:alert(1)&subject=s1&from=https://evil")), { implement: null, subject: null, from: null });
  assert.deepEqual(readShortcut(new URLSearchParams("subject=s1&from=L1")), { implement: null, subject: null, from: "L1" });  // a subject alone prefills nothing
  assert.deepEqual(readShortcut(new URLSearchParams("implement=K1&subject=../x")), { implement: "K1", subject: null, from: null });
  assert.deepEqual(readShortcut(new URLSearchParams("")), { implement: null, subject: null, from: null });
});

test("control and return links", () => {
  assert.equal(controlHref("ci-1", "L1"), "/controls/ci-1?from=L1");
  assert.equal(controlHref("ci-1"), "/controls/ci-1");
  assert.equal(controlHref("ci-1", "https://evil"), "/controls/ci-1");
  assert.equal(controlsReturnHref("L1"), "/controls?from=L1");
  assert.equal(controlsReturnHref(null), "/controls");
});

/* ------------------------------------------------------------------ what the dossier offers */

test("per control: open an implementation, implement a missing one if allowed, else say it is missing", () => {
  const impl = { control_key: "K1", implementation: { control_implementation_id: "ci-9" } };
  const missing = { control_key: "K2", implementation: null };
  assert.deepEqual(controlAction(impl, "s1", "L1", false), { kind: "open", href: "/controls/ci-9?from=L1" });
  assert.deepEqual(controlAction(impl, "s1", "L1", true), { kind: "open", href: "/controls/ci-9?from=L1" });
  assert.deepEqual(controlAction(missing, "s1", "L1", true), { kind: "implement", href: "/controls?implement=K2&subject=s1&from=L1" });
  assert.deepEqual(controlAction(missing, "s1", "L1", false), { kind: "missing" });
  assert.deepEqual(controlAction(missing, null, "L1", true), { kind: "missing" });          // no subject to scope it to
  assert.deepEqual(controlAction({ control_key: "bad key", implementation: null }, "s1", "L1", true), { kind: "missing" });
});
