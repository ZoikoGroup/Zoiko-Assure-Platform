import assert from "node:assert/strict";
import { test } from "node:test";
import { actorName, canReviewSources, canUseOps, editorialRoles, isOwnWork, planCall } from "./assistantAdmin.ts";

const person = (permissions, extra = {}) => ({ actor_id: "a1b2c3d4-0000", display_name: "Dana Reviewer", actor_type: "HUMAN", tenant_id: null, permissions, ...extra });
const admin = person(["manage_organisations"]);
const author = person(["content_author"], { actor_id: "ed000000", display_name: "Erin Editor" });
const reviewer = person(["content_legal_review"]);
const releaser = person(["content_release"], { actor_id: "rm000000" });
const tenantUser = person(["read", "content_author"], { tenant_id: "t1" });

test("who may use which screen", () => {
  assert.equal(canUseOps(admin), true);
  assert.equal(canUseOps(reviewer), false);
  assert.equal(canUseOps(tenantUser), false);
  assert.equal(canUseOps(person(["manage_organisations"], { actor_type: "SERVICE" })), false);
  assert.deepEqual(editorialRoles(author), ["editor"]);
  assert.deepEqual(editorialRoles(releaser), ["release_manager"]);
  assert.deepEqual(editorialRoles(person(["content_peer_review", "content_legal_review", "content_author"])).sort(), ["editor", "reviewer"]);
  assert.deepEqual(editorialRoles(tenantUser), []);          // an organisation member never reviews public sources
  assert.equal(canReviewSources(admin), false);              // the Super Admin runs operations, not editorial review
  assert.equal(canReviewSources(null), false);
});

test("nothing is planned without a verified human session", () => {
  assert.equal(planCall("GET", ["ops", "summary"], undefined, null).status, 401);
  assert.equal(planCall("GET", ["ops", "summary"], undefined, person(["manage_organisations"], { actor_type: "SERVICE" })).status, 403);
  assert.equal(planCall("PUT", ["ops", "summary"], undefined, admin).status, 405);
  assert.equal(planCall("DELETE", ["editorial", "sources"], undefined, reviewer).status, 405);
});

test("operations: only the administrator, only the fixed calls, switch needs incident, reason and confirmation", () => {
  const read = planCall("GET", ["ops", "summary"], undefined, admin);
  assert.deepEqual([read.ok, read.upstream, read.key], [true, "/ops/summary", "ops_read"]);
  assert.equal(planCall("GET", ["ops", "summary"], undefined, reviewer).status, 403);
  assert.equal(planCall("GET", ["ops", "other"], undefined, admin).status, 404);
  const ok = planCall("POST", ["ops", "disable-generation"], { incident_id: "INC-2026-1", reason_code: "provider_incident", confirm: true, extra: "dropped" }, admin);
  assert.deepEqual(ok, { ok: true, method: "POST", upstream: "/disable-generation", key: "ops_incident", body: { incident_id: "INC-2026-1", reason_code: "provider_incident", requested_state: "disabled" } });
  for (const bad of [{}, { incident_id: "x", reason_code: "other", confirm: true }, { incident_id: "INC-1234", reason_code: "nope", confirm: true },
    { incident_id: "INC-1234", reason_code: "other" }, { incident_id: "INC 1234", reason_code: "other", confirm: true }, { incident_id: "INC-1234", reason_code: "other", confirm: "yes" }]) {
    assert.equal(planCall("POST", ["ops", "disable-generation"], bad, admin).status, 422, JSON.stringify(bad));
  }
  assert.equal(planCall("POST", ["ops", "disable-generation"], { incident_id: "INC-1234", reason_code: "other", confirm: true }, reviewer).status, 403);
});

test("review reads use the editorial key and name the person and role", () => {
  const p = planCall("GET", ["editorial", "sources"], undefined, reviewer);
  assert.deepEqual([p.ok, p.upstream, p.key, p.role], [true, "/editorial/sources", "editorial", "reviewer"]);
  assert.equal(p.actor, "Dana Reviewer (a1b2c3d4)");
  assert.equal(planCall("GET", ["editorial", "sources", "ZA-PUB-001", "r1"], undefined, reviewer).upstream, "/editorial/sources/ZA-PUB-001/r1");
  for (const path of [["editorial", "sources", "..", "r1"], ["editorial", "sources", "ZA-PUB-001", "latest"], ["editorial", "secrets"], ["editorial"], ["other", "x"], []])
    assert.equal(planCall("GET", path, undefined, reviewer).ok, false, path.join("/"));
  assert.equal(planCall("GET", ["editorial", "sources"], undefined, admin).status, 403);
  assert.equal(planCall("GET", ["editorial", "sources"], undefined, tenantUser).status, 403);
});

test("each action is planned only for a role that may do it, with the right fields", () => {
  const src = (a, who, body) => planCall("POST", ["editorial", "sources", "ZA-PUB-001", "r1", a], body, who);
  assert.equal(src("submit", author).role, "editor");
  assert.equal(src("submit", reviewer).status, 403);
  assert.equal(src("approve", author, { reason: "ok" }).status, 403);
  assert.deepEqual(src("approve", reviewer, { reason: "checked", other: 1 }).body, { reason: "checked" });
  assert.equal(src("approve", reviewer, { reason: "   " }).status, 422);
  assert.equal(src("approve", reviewer, { reason: "x".repeat(301) }).status, 422);
  assert.equal(src("approve", reviewer, undefined).status, 422);
  assert.deepEqual(src("revoke", releaser, { reason_code: "licence_ended" }).body, { reason_code: "licence_ended" });
  assert.equal(src("revoke", releaser, { reason_code: "licence_ended" }).role, "release_manager");
  assert.equal(src("revoke", reviewer, { reason_code: "because" }).status, 422);
  assert.equal(src("revoke", author, { reason_code: "other" }).status, 403);
  assert.equal(src("delete", reviewer, {}).ok, false);
  const faq = (a, who, body) => planCall("POST", ["editorial", "faqs", "KB-01", a], body, who);
  assert.equal(faq("submit", author).body, undefined);
  assert.equal(faq("approve", reviewer, { reason: "ok" }).upstream, "/editorial/faqs/KB-01/approve");
  assert.equal(faq("reject", reviewer, { reason: "needs a source" }).role, "reviewer");
  assert.equal(faq("withdraw", releaser, { reason: "misleading" }).role, "release_manager");
  assert.equal(faq("withdraw", author, { reason: "x" }).status, 403);
  assert.equal(faq("approve", reviewer, {}).status, 422);
  assert.equal(planCall("POST", ["editorial", "faqs", "KB 01", "approve"], { reason: "x" }, reviewer).ok, false);
  const both = person(["content_author", "content_peer_review"]);
  assert.equal(src("submit", both).role, "editor");
  assert.equal(src("approve", both, { reason: "ok" }).role, "reviewer");
});

test("the recorded name is safe, stable and separates people with the same name", () => {
  assert.equal(actorName(author), "Erin Editor (ed000000)");
  assert.notEqual(actorName(person([], { actor_id: "aaaaaaaa1", display_name: "Sam" })), actorName(person([], { actor_id: "bbbbbbbb1", display_name: "Sam" })));
  assert.match(actorName(person([], { display_name: "<script>x</script>; DROP", actor_id: "id!!1" })), /^[\p{L}\p{N}_ .,'()@-]{1,80}$/u);
  assert.equal(actorName({}).includes("Staff"), true);
  assert.ok(actorName(person([], { display_name: "N".repeat(200) })).length <= 80);
  assert.equal(isOwnWork(author, "Someone", "Erin Editor (ed000000)"), true);
  assert.equal(isOwnWork(reviewer, "Erin Editor (ed000000)", null), false);
});
