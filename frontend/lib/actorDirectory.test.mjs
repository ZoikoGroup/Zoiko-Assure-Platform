// Directory names reused across screens (T4.10): the store (lib/actorDirectory.ts), run with a stand-in read and clock.
// In source: the hook (lib/useActorDirectory.ts), its one caller (lib/people.ts useActorNames) and Team & Access's
// invalidation (app/admin/users/page.tsx). React hooks cannot run here. Node's built-in runner (Node 22.18 or later
// strips the TypeScript types). From frontend/:
//     node --test lib/actorDirectory.test.mjs
// Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { DIRECTORY_FRESH_MS, createActorDirectory, directoryKey, namesOf } from "./actorDirectory.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies

const CCO = { actor_id: "actor-cco", tenant_id: "tenant-a", permissions: ["read", "approve_exception"] };
const ROWS_A = [
  { actor_id: "actor-cco", display_name: "Chief Compliance Officer (CCO)", email: "cco@a.example", roles: ["CCO"],
    status: "ACTIVE", authority_basis: "Board resolution", tenant_name: "Organisation A" },
  { actor_id: "actor-gc", display_name: "General Counsel", email: "gc@a.example", roles: ["LEGAL_REVIEWER"], status: null },
];
const ROWS_B = [{ actor_id: "actor-b1", display_name: "Person in B", email: "b1@b.example", roles: ["CCO"] }];
const names = (rows) => rows.map(({ actor_id, display_name }) => ({ actor_id, display_name }));

/** A store over a read that answers only when told to, a session token and a clock the test sets. */
function harness({ token = "tok-1" } = {}) {
  const calls = [];
  let stored = token;
  let clock = 1_000;
  let notified = 0;
  const store = createActorDirectory({
    read: (fresh) => new Promise((resolve, reject) => calls.push({ fresh, resolve, reject })),
    token: () => stored,
    now: () => clock,
  });
  const unsubscribe = store.subscribe(() => { notified++; });
  return {
    store, calls, unsubscribe,
    setToken: (t) => { stored = t; },
    advance: (ms) => { clock += ms; },
    notified: () => notified,
    key: (me = CCO, t = stored) => directoryKey(t, me),
  };
}
const settle = () => new Promise((resolve) => setImmediate(resolve));

/** Holds ROWS_A for the CCO's key and returns the harness. */
async function holding(rows = ROWS_A) {
  const h = harness();
  h.store.ensure(h.key(), "tok-1");
  h.calls[0].resolve(rows);
  await settle();
  assert.deepEqual(h.store.snapshot(h.key()), names(rows));
  return h;
}

/* ------------------------------------------------------------------ the key */
test("the key is the session, the account, its organisation and its permissions; nothing is read without them", () => {
  const k = directoryKey("tok-1", CCO);
  assert.equal(typeof k, "string");
  for (const [token, me] of [[null, CCO], ["", CCO], [undefined, CCO], ["tok-1", null], ["tok-1", undefined],
    ["tok-1", { ...CCO, actor_id: "" }], ["tok-1", { ...CCO, permissions: undefined }], ["tok-1", { ...CCO, actor_id: null }]]) {
    assert.equal(directoryKey(token, me), null, JSON.stringify([token, me]));
  }
  const others = [
    directoryKey("tok-2", CCO),                                                 // another session (sign-in, step-up)
    directoryKey("tok-1", { ...CCO, actor_id: "actor-gc" }),                    // another account
    directoryKey("tok-1", { ...CCO, tenant_id: "tenant-b" }),                   // another organisation
    directoryKey("tok-1", { ...CCO, tenant_id: null }),                         // Zoiko staff
    directoryKey("tok-1", { ...CCO, permissions: ["read"] }),                   // a permission fewer
    directoryKey("tok-1", { ...CCO, permissions: [...CCO.permissions, "delegate_admin"] }),  // a permission more
  ];
  assert.equal(new Set([k, ...others]).size, others.length + 1, "every change of session, account, organisation or permissions is another key");
  // The order a permission list arrives in, and a permission named twice, do not make another key.
  assert.equal(directoryKey("tok-1", { ...CCO, permissions: ["approve_exception", "read", "read"] }), k);
  assert.equal(directoryKey("tok-1", { ...CCO, tenant_id: undefined }), directoryKey("tok-1", { ...CCO, tenant_id: null }));
});

/* ------------------------------------------------------------------ reuse */
test("one read serves every screen with the same key while it is fresh, and screens opening together share it", async () => {
  const h = harness();
  const k = h.key();
  h.store.ensure(k, "tok-1");
  h.store.ensure(k, "tok-1");  // two screens (or a page and its drawer) opening at once
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].fresh, false, "an ordinary read may join an identical read already in flight (lib/api.ts)");
  assert.equal(h.store.snapshot(k), null, "nothing is shown before the answer");
  h.calls[0].resolve(ROWS_A);
  await settle();
  const shown = h.store.snapshot(k);
  assert.deepEqual(shown, names(ROWS_A));
  h.advance(DIRECTORY_FRESH_MS - 1);
  for (let i = 0; i < 5; i++) h.store.ensure(k, "tok-1");  // screens opened later, within the minute
  assert.equal(h.calls.length, 1, "no further request");
  assert.equal(h.store.snapshot(k), shown, "the very same rows, so a screen's names map is not rebuilt");
  assert.equal(DIRECTORY_FRESH_MS, 60_000);
});

test("names only: each row keeps its actor_id and display_name, frozen; other rows and a non-list answer are not kept", async () => {
  const kept = namesOf(ROWS_A);
  assert.deepEqual(kept, names(ROWS_A));
  assert.ok(Object.isFrozen(kept) && kept.every(Object.isFrozen), "the shared rows cannot be changed by a screen");
  for (const row of kept) assert.deepEqual(Object.keys(row), ["actor_id", "display_name"], "no email, roles, status or authority basis");
  assert.deepEqual(namesOf([null, 7, {}, { actor_id: 1, display_name: "x" }, { actor_id: "a" }, { actor_id: "b", display_name: "B" }]),
    [{ actor_id: "b", display_name: "B" }]);
  for (const body of [null, undefined, "text", { items: ROWS_A, page: {} }, 3]) assert.equal(namesOf(body), null);
  // In the store, an answer that is not the directory's list is treated as a failure: nothing kept, read again next time.
  const h = harness();
  h.store.ensure(h.key(), "tok-1");
  h.calls[0].resolve({ items: ROWS_A, page: {} });
  await settle();
  assert.equal(h.store.snapshot(h.key()), null);
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 2);
});

/* ------------------------------------------------------------------ never another key's names */
test("another session, account, organisation or permission set is read again, and the earlier names are dropped at once", async () => {
  const variants = {
    "another session": (h) => { h.setToken("tok-2"); return [directoryKey("tok-2", CCO), "tok-2"]; },
    "another account": (h) => [h.key({ ...CCO, actor_id: "actor-gc" }), "tok-1"],
    "another organisation": (h) => [h.key({ ...CCO, tenant_id: "tenant-b" }), "tok-1"],
    "Zoiko staff": (h) => [h.key({ ...CCO, tenant_id: null }), "tok-1"],
    "other permissions": (h) => [h.key({ ...CCO, permissions: ["read"] }), "tok-1"],
  };
  for (const [what, change] of Object.entries(variants)) {
    const h = await holding();
    const k1 = h.key(CCO, "tok-1");
    const [k2, t2] = change(h);
    h.store.ensure(k2, t2);
    assert.equal(h.store.snapshot(k1), null, `${what}: the earlier key's names are dropped before the new answer`);
    assert.equal(h.store.snapshot(k2), null, `${what}: nothing is shown for the new key until its own answer`);
    assert.equal(h.calls.length, 2, `${what}: read again`);
    h.calls[1].resolve(ROWS_B);
    await settle();
    assert.deepEqual(h.store.snapshot(k2), names(ROWS_B), what);
    assert.equal(h.store.snapshot(k1), null, `${what}: the new names are never shown for the earlier key`);
  }
});

test("an answer for an earlier key, or for a session no longer stored, is never kept", async () => {
  // A read for A still answering after the screens moved to B.
  let h = harness();
  const ka = h.key(), kb = h.key({ ...CCO, tenant_id: "tenant-b" });
  h.store.ensure(ka, "tok-1");
  h.store.ensure(kb, "tok-1");
  assert.equal(h.calls.length, 2);
  h.calls[0].resolve(ROWS_A);
  await settle();
  assert.equal(h.store.snapshot(ka), null);
  assert.equal(h.store.snapshot(kb), null, "A's late answer is not taken as B's");
  h.calls[1].resolve(ROWS_B);
  await settle();
  assert.deepEqual(h.store.snapshot(kb), names(ROWS_B));
  // Signed out, or another tab switched account, while the read was under way.
  for (const next of [null, "tok-2"]) {
    h = harness();
    h.store.ensure(h.key(), "tok-1");
    h.setToken(next);
    h.calls[0].resolve(ROWS_A);
    await settle();
    assert.equal(h.store.snapshot(directoryKey("tok-1", CCO)), null, `stored session now ${next}`);
  }
});

test("nothing is read without a session, or for a render behind the stored session", () => {
  const signedOut = harness({ token: null });
  signedOut.store.ensure(directoryKey("tok-1", CCO), "tok-1");  // as on the server, where no token is stored
  signedOut.store.ensure(null, null);
  assert.equal(signedOut.calls.length, 0);
  const h = harness({ token: "tok-2" });
  h.store.ensure(directoryKey("tok-1", CCO), "tok-1");  // the render still shows the earlier session
  h.store.ensure(directoryKey("tok-2", CCO), null);
  assert.equal(h.calls.length, 0);
});

/* ------------------------------------------------------------------ failures and freshness */
test("a failed read is not kept and drops the names it could not refresh; the next screen reads again", async () => {
  let h = harness();
  h.store.ensure(h.key(), "tok-1");
  h.calls[0].reject(new Error("503"));
  await settle();
  assert.equal(h.store.snapshot(h.key()), null);
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 2, "a failure is not remembered: the next screen asks again");
  // A refresh that fails after the minute: the names it could not refresh are no longer shown.
  h = await holding();
  h.advance(DIRECTORY_FRESH_MS);
  h.store.ensure(h.key(), "tok-1");
  assert.deepEqual(h.store.snapshot(h.key()), names(ROWS_A), "shown while read again");
  h.calls[1].reject(new Error("403"));
  await settle();
  assert.equal(h.store.snapshot(h.key()), null);
  // A read that throws before it starts is a failure like any other.
  const thrower = createActorDirectory({ read: () => { throw new Error("no"); }, token: () => "tok-1", now: () => 0 });
  thrower.ensure(directoryKey("tok-1", CCO), "tok-1");
  await settle();
  assert.equal(thrower.snapshot(directoryKey("tok-1", CCO)), null);
});

test("after DIRECTORY_FRESH_MS the names stay shown while read again, then the new answer replaces them", async () => {
  const h = await holding();
  const before = h.store.snapshot(h.key());
  h.advance(DIRECTORY_FRESH_MS);
  h.store.ensure(h.key(), "tok-1");
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 2, "one read again, shared");
  assert.equal(h.calls[1].fresh, false);
  assert.equal(h.store.snapshot(h.key()), before, "the names already shown stay while it is read");
  const renamed = [{ ...ROWS_A[0], display_name: "Renamed Officer" }, ROWS_A[1]];
  h.calls[1].resolve(renamed);
  await settle();
  assert.deepEqual(h.store.snapshot(h.key()), names(renamed));
  // A clock that runs backwards (the store is given a monotonic one) never makes names fresh for longer.
  h.advance(-10 * DIRECTORY_FRESH_MS);
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 3);
});

/* ------------------------------------------------------------------ invalidation */
test("an invalidation reads again from the server, retires a read under way, and keeps the names shown meanwhile", async () => {
  // Names held: read again at once, asking the server itself.
  let h = await holding();
  const shown = h.store.snapshot(h.key());
  h.store.invalidate();
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[1].fresh, true, "never joins a read already in flight, which may answer from before the change");
  assert.equal(h.store.snapshot(h.key()), shown, "the names stay shown until the new answer");
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 2, "a screen opening meanwhile shares the new read");
  const renamed = [ROWS_A[0], { ...ROWS_A[1], display_name: "New Counsel" }];
  h.calls[1].resolve(renamed);
  await settle();
  assert.deepEqual(h.store.snapshot(h.key()), names(renamed));
  // A first read still under way: its answer is from before the change, so it is not kept, and a fresh read replaces it.
  h = harness();
  h.store.ensure(h.key(), "tok-1");
  h.store.invalidate();
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[1].fresh, true);
  h.calls[0].resolve(ROWS_A);
  await settle();
  assert.equal(h.store.snapshot(h.key()), null, "the retired read's answer is not kept");
  h.calls[1].resolve(renamed);
  await settle();
  assert.deepEqual(h.store.snapshot(h.key()), names(renamed));
});

test("an invalidation with no screen showing the names, or after the session changed, drops them and reads nothing", async () => {
  let h = await holding();
  h.unsubscribe();
  h.store.invalidate();
  assert.equal(h.store.snapshot(h.key()), null);
  assert.equal(h.calls.length, 1, "nothing is read for no one");
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.calls.length, 2, "the next screen reads again");
  assert.equal(h.calls[1].fresh, false);
  h = await holding();
  h.setToken("tok-2");
  h.store.invalidate();
  assert.equal(h.store.snapshot(directoryKey("tok-1", CCO)), null);
  assert.equal(h.calls.length, 1);
  // A read under way when the change happens is retired even though nothing is read in its place.
  h = harness();
  h.unsubscribe();
  h.store.ensure(h.key(), "tok-1");
  h.store.invalidate();
  assert.equal(h.calls.length, 1);
  h.calls[0].resolve(ROWS_A);
  await settle();
  assert.equal(h.store.snapshot(h.key()), null, "its answer may be from before the change");
});

/* ------------------------------------------------------------------ signing out and listeners */
test("signing out drops the names once no screen shows them; moving between screens keeps them", async () => {
  let h = await holding();
  h.unsubscribe();  // the last screen showing names closes, still signed in (moving to another screen)
  assert.deepEqual(h.store.snapshot(h.key()), names(ROWS_A));
  h = await holding();
  h.setToken(null);
  h.unsubscribe();
  assert.equal(h.store.snapshot(directoryKey("tok-1", CCO)), null);
});

test("listeners hear every change to what is shown, and nothing else", async () => {
  const h = harness();
  h.store.ensure(h.key(), "tok-1");
  assert.equal(h.notified(), 0, "starting a read changes nothing shown");
  h.calls[0].resolve(ROWS_A);
  await settle();
  assert.equal(h.notified(), 1, "the answer");
  h.store.invalidate();
  assert.equal(h.notified(), 1, "an invalidation keeps the names shown");
  h.calls[1].resolve(ROWS_A);
  await settle();
  assert.equal(h.notified(), 2, "the new answer");
  h.store.ensure(h.key({ ...CCO, actor_id: "actor-gc" }), "tok-1");
  assert.equal(h.notified(), 3, "another key drops the names");
  h.calls[2].reject(new Error("timeout"));
  await settle();
  assert.equal(h.notified(), 3, "a failure with nothing held changes nothing shown");
});

/* ------------------------------------------------------------------ in source */
test("useActorNames reads the names through the store, only for someone the directory is served to", () => {
  const people = read("lib/people.ts");
  assert.match(people, /const DIRECTORY_PERMS: readonly string\[\] = SCREEN_ACCESS\.panels\.directory\.perms;/);
  assert.match(people, /const readable = DIRECTORY_PERMS\.some\(\(p\) => me\?\.permissions\?\.includes\(p\)\);/);
  assert.match(people, /const data = useActorDirectory\(readable \? me : null\);/, "no read for someone the directory refuses");
  assert.doesNotMatch(people, /useApi|from "\.\/api"/, "the directory is no longer read by each screen");
  assert.match(people, /names\.get\(id\) \?\? id : "—"/, "an unknown or unread name still shows the ID");
});

test("the hook keys by the stored session and the account, reads GET /actors through api(), and is browser-only", () => {
  const hook = read("lib/useActorDirectory.ts");
  assert.match(hook, /read: \(fresh\) => api<unknown>\("\/actors", fresh \? \{ fresh: true \} : undefined\)/);
  assert.match(hook, /token: getToken,/);
  assert.match(hook, /now: \(\) => performance\.now\(\)/, "a monotonic clock");
  assert.match(hook, /const token = me \? getToken\(\) : null;\n  const key = directoryKey\(token, me\);/);
  assert.match(hook, /useSyncExternalStore\(directory\.subscribe, \(\) => directory\.snapshot\(key\), \(\) => null\)/,
    "nothing is shown from the store while rendering on the server");
  assert.match(hook, /useEffect\(\(\) => \{ directory\.ensure\(key, token\); \}, \[key, token\]\);/, "reads start in the browser only");
});

test("one store, made once, for GET /actors only; only useActorNames reads it and only Team & Access invalidates it", () => {
  const files = [];
  for (const dir of ["app", "components", "lib"]) {
    for (const f of readdirSync(path.join(FRONTEND, dir), { recursive: true })) {
      if (/\.(?:ts|tsx)$/.test(f)) files.push(path.join(dir, f).replace(/\\/g, "/"));
    }
  }
  const using = (needle) => files.filter((f) => read(f).includes(needle)).sort();
  assert.deepEqual(using("createActorDirectory("), ["lib/actorDirectory.ts", "lib/useActorDirectory.ts"]);
  assert.deepEqual(using("useActorDirectory("), ["lib/people.ts", "lib/useActorDirectory.ts"]);
  assert.deepEqual(using("invalidateActorDirectory("), ["app/admin/users/page.tsx", "lib/useActorDirectory.ts"]);
  assert.equal((read("lib/useActorDirectory.ts").match(/api<unknown>\(/g) ?? []).length, 1, "it reads nothing but the directory");
});

test("Team & Access reads the names again after every change to someone's access", () => {
  const page = read("app/admin/users/page.tsx");
  assert.match(page, /import \{ invalidateActorDirectory \} from "@\/lib\/useActorDirectory";/);
  assert.match(page, /onChanged=\{\(\) => \{ reload\(\); tabCountsChanged\(\); invalidateActorDirectory\(\); \}\}/);
  // Every change in the principal drawer (assign, change, revoke, account status) ends in refresh(), which calls onChanged.
  assert.match(page, /const refresh = \(\) => \{ assignments\.reload\(\); access\.reload\(\); setVersion\(\(v\) => v \+ 1\); onChanged\(\); \};/);
  for (const dialog of ["AssignRole", "ChangeRole", "RevokeRole"]) {
    assert.match(page, new RegExp(`<${dialog} (?:(?!/>)[\\s\\S])*onDone=\\{refresh\\} />`), dialog);
  }
  assert.match(page, /onDone=\{\(next\) => \{ setStatus\(next\); sessions\.reload\?\.\(\); refresh\(\); \}\} onStale=\{refresh\}/);
});
