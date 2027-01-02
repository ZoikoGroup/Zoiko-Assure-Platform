// T12 (audit SA-11 and SA-12): what two Super Admin screens request, and the paths they request it at.
//   SA-11  Users & Roles reads your own sessions (GET /sessions) only once Your Access is opened, as that tab's other two
//          reads (your security keys and the recovery requests) already were, and keeps them while the page is open.
//   SA-12  The organisation record page encodes every dynamic segment of its API paths exactly once: its read, from the
//          ID in its own address (recordReadPath, lib/platformAdmin.ts), and the appointment it sends.
// Next.js hands useParams() its values already percent-encoded, so encoding the address's ID again would send it twice
// encoded; the first test checks that against Next's own function, so a Next upgrade that changes it fails here.
// From frontend/:  node --test lib/platformRequests.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { recordReadPath } from "./platformAdmin.ts";

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const USERS = read("components/PlatformUsers.tsx");
const RECORD = read("app/organisations/[id]/page.tsx");

// Next's own function for the value of a dynamic segment in its router tree, which useParams() returns
// (next/dist/client/components/router-reducer/compute-changed-path.js getSelectedParams reads treeSegment[1]).
const { getDynamicParam } = createRequire(import.meta.url)("next/dist/shared/lib/router/utils/get-dynamic-param.js");
const fromAddress = (id) => getDynamicParam({ id }, "id", "d", "/organisations/[id]", null).treeSegment[1];

const BASE = "/platform/organisations/";
const UUID = "0193b5a2-7c1d-7e3f-9a2b-1c2d3e4f5a6b";  // the shape the server gives every organisation (models.new_id)
// An ID as the server would hold it, including characters a path treats specially.
const IDS = [UUID, "tenant x", "a/b", "a?b#c", "50%off", "a%20b", "café", "Ünïcødé ✓", "x+y=z&w", "dots.and-dashes_~", "..x"];

test("SA-12: Next hands the record page its ID percent-encoded, and the read sends it encoded exactly once", () => {
  for (const id of IDS) {
    const segment = fromAddress(id);
    assert.equal(segment, encodeURIComponent(id), `Next ${JSON.stringify(id)}: useParams() gets the encoded form`);
    assert.equal(recordReadPath(segment), BASE + encodeURIComponent(id), JSON.stringify(id));
  }
});

test("SA-12: an organisation ID as the server issues it (a UUID) is read at the same path as before", () => {
  assert.equal(recordReadPath(UUID), BASE + UUID);
  assert.equal(recordReadPath(fromAddress(UUID)), `/platform/organisations/${UUID}`);
});

test("SA-12: never encoded twice: an encoded ID is not encoded again", () => {
  assert.equal(recordReadPath("tenant%20x"), BASE + "tenant%20x");
  assert.notEqual(recordReadPath("tenant%20x"), BASE + encodeURIComponent("tenant%20x"));  // what encodeURIComponent(id) would send
  assert.equal(recordReadPath("caf%C3%A9"), BASE + "caf%C3%A9");
  assert.equal(recordReadPath("a%2Fb"), BASE + "a%2Fb");
  // A "%" that is part of the ID arrives as %25 and is kept: the server reads back the ID, never a decoded version of it.
  assert.equal(recordReadPath("a%2520b"), BASE + "a%2520b");
});

test("SA-12: never sent raw: an ID handed over decoded (as another Next version might) is encoded", () => {
  assert.equal(recordReadPath("tenant x"), BASE + "tenant%20x");
  assert.equal(recordReadPath("a/b"), BASE + "a%2Fb");        // one path segment, never two
  assert.equal(recordReadPath("a?b#c"), BASE + "a%3Fb%23c");  // no query string, no fragment
  assert.equal(recordReadPath("café"), BASE + "caf%C3%A9");
});

test("SA-12: a value that does not decode is encoded as it stands, not refused", () => {
  assert.equal(recordReadPath("50%"), BASE + "50%25");
  assert.equal(recordReadPath("%E0%A4%A"), BASE + "%25E0%25A4%25A");
  assert.equal(recordReadPath(""), BASE);
});

test("SA-12: whatever it is given, the read addresses one path segment that decodes to the organisation's ID", () => {
  for (const id of IDS) {
    for (const given of [fromAddress(id), id]) {
      const path = recordReadPath(given);
      assert.ok(path.startsWith(BASE), path);
      const segment = path.slice(BASE.length);
      assert.doesNotMatch(segment, /[/?#]/, `${JSON.stringify(given)} -> ${path}`);
      if (given === fromAddress(id)) assert.equal(decodeURIComponent(segment), id, `${JSON.stringify(given)} -> ${path}`);
    }
  }
});

test("SA-12: the record page reads through recordReadPath, never with the address's ID as it stands or encoded again", () => {
  assert.ok(RECORD.includes("const { id } = useParams<{ id: string }>();"));
  assert.ok(RECORD.includes("const org = useApi<RegistryRecord>(recordReadPath(id), [], { keepOnFailure: false });"));
  assert.doesNotMatch(RECORD, /\$\{id\}/, "the raw ID is never put in a path");
  assert.doesNotMatch(RECORD, /encodeURIComponent\(id\)/, "Next's already-encoded ID is never encoded a second time");
});

test("SA-12: every dynamic segment of the record page's organisation paths is encoded (the appointment too)", () => {
  const paths = [...RECORD.matchAll(/`\/platform\/organisations\/[^`]*`/g)].map((m) => m[0]);
  assert.equal(paths.length, 9, paths.join("\n"));  // read again ×3, rename, status, review, appoint, revoke, decide
  for (const p of paths) {
    const parts = [...p.matchAll(/\$\{([^}]*)\}/g)].map((m) => m[1]);
    assert.ok(parts.length >= 1, p);
    for (const expr of parts) {
      assert.ok(/^encodeURIComponent\([\w.]+\)$/.test(expr) || /^\w+ \? "[a-z-]+" : "[a-z-]+"$/.test(expr), `${p}: \${${expr}}`);
    }
  }
  assert.ok(RECORD.includes("api<AppointmentResult>(`/platform/organisations/${encodeURIComponent(org.tenant_id)}/admins`, { method: \"POST\""));
});

test("SA-11: Users & Roles reads your sessions only once Your Access is wanted, as that tab's other two reads", () => {
  assert.ok(USERS.includes('const sessions = useApi<Session[]>(wanted("access") ? "/sessions" : null, [], { keepOnFailure: false });'));
  assert.doesNotMatch(USERS, /useApi<Session\[\]>\(\s*"\/sessions"/, "never read whatever tab is open");
  assert.ok(USERS.includes('const recovery = useRecoveryRequests({ names: true, enabled: wanted("access") });'));
  assert.ok(USERS.includes('const securityKeys = useSecurityKeys({ enabled: wanted("access") });'));
  // "Wanted": the tab open now, or one opened before on this page (so what was read is kept, never read again by itself).
  assert.ok(USERS.includes("const wanted = (t: TabKey) => tab === t || opened.has(t);"));
});

test("SA-11: the sessions are shown, refreshed and read again only on Your Access", () => {
  const start = USERS.indexOf('{tab === "access" && (');
  const end = USERS.indexOf('{tab === "staff" && (');
  assert.ok(start > 0 && end > start);
  const uses = [...USERS.matchAll(/\bsessions\.(?:reload|data|error|loading|setData)\b|sessions=\{sessions\}/g)].map((m) => m.index);
  assert.equal(uses.length, 3, "Refresh, the re-read after a key is revoked, and the list");
  assert.ok(uses.every((i) => i > start && i < end));
});
