// T20: Source Integrity on live data (lib/sourceIntegrity.ts, components/source-integrity/). No test framework is
// installed in this frontend, so this uses Node's built-in runner, which strips the TypeScript types (Node 22.18 or
// later). From frontend/:
//     node --test lib/sourceIntegrity.test.mjs
// lib/sourceIntegrity.ts is imported as the app imports it; an in-thread resolve hook adds the ".ts" its extensionless
// "./errors" import needs (Next's bundler resolves it in the app). The fixtures are the platform Super Admin's real
// answers from the T14 API (GET /catalog/releases and /catalog/releases/{id}/verify), captured in T20 on a throwaway test
// database. The components (.tsx) cannot run here, so what they request, and when, is checked in their source; the
// backend's outcome rule is read from backend/app/engines/release_verification.py. Nothing is written and no request is
// made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, next) {
    if (/^\.\.?\//.test(specifier) && !/\.(?:[cm]?[jt]sx?|json)$/.test(specifier)) {
      try { return next(`${specifier}.ts`, context); } catch { /* not a .ts module: resolved as written */ }
    }
    return next(specifier, context);
  },
});
const SI = await import("./sourceIntegrity.ts");
const { ApiError, errText } = await import("./errors.ts");
const {
  CHECK_STATUS, InconsistentReport, OUTCOME, RELEASES_PATH, createVerifier, listView, outcomeReasons, parseReleases, parseReport,
  verificationOf, verificationRank, verifyPath,
} = SI;

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const MODULE = "components/source-integrity";
const moduleFiles = () => readdirSync(path.join(FRONTEND, MODULE)).filter((f) => /\.tsx?$/.test(f)).map((f) => `${MODULE}/${f}`);

/* ------------------------------------------------------------------------------------------------ fixtures */
/** GET /catalog/releases as the platform Super Admin (captured in T20): two of the five releases, a release bound to
 *  its requirement versions and sources (rsv-4073AC) and a seeded one that predates binding (CR-2026-AIA-001). */
const LIST = [
  {
    "content_release_id": "9b989c74-fc1d-43da-9c0e-1a1a10468d88",
    "label": "rsv-4073AC",
    "status": "PUBLISHED",
    "manifest": {
                  "change_class": "EXECUTABLE_OUTCOME",
                  "golden_vector_result": {
                                            "evaluator_build": "za-applicability-evaluator:1.0.0",
                                            "passed": 3,
                                            "total": 3
                                          },
                  "label": "rsv-4073AC",
                  "requirement_versions": [
                                            {
                                              "content_profile": "za-requirement-content-v1",
                                              "content_sha256": "a5ab347c4a7b0069a60c6f8cf626160c2d7642aec223f6b6eac7315969e938ae",
                                              "locator": "Art. 4",
                                              "provision_ids": [
                                                                 "01023918-4b7d-4816-8768-1cacef740627",
                                                                 "0fd9bed0-96f8-43d4-89a7-bd9e30ed7107"
                                                               ],
                                              "requirement_key": "RSV-4073AC-REQ",
                                              "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057",
                                              "source_fingerprint": "74f37d247bd7a16a512cdd207ff1d63c999ba85ea7e823e506aeec10f1cae92d",
                                              "source_id": "0c6edb16-71aa-489f-8a37-f4390d2f2714",
                                              "source_locator": "OJ L 4073AC/sig"
                                            }
                                          ],
                  "reviewers": {
                                 "author": "actor-content-analyst",
                                 "legal": "actor-content-legal",
                                 "peer": "actor-encoder"
                               },
                  "rollback_parent": null,
                  "rule_versions": [
                                     {
                                       "ast_sha256": "eb969312449a48c394e5923cedc0ec66480b18366f2e6ca7317740429b05e13b",
                                       "operator_set_version": "1.0",
                                       "rule_schema_version": "1.0",
                                       "rule_version_id": "b25477a0-601a-4c0f-aa19-695898ab8078",
                                       "source_mappings": [
                                                            {
                                                              "sha256": "5ed47cd059a9035e7f9c0c8a4572a944317736fef167eaa11a04288f40b64d28",
                                                              "source_mapping_id": "sm_rsv_1"
                                                            },
                                                            {
                                                              "sha256": "3dfad46e12b8acf24ecec7b5cee834e6693cbbd5bbde7554364de4af2f3283aa",
                                                              "source_mapping_id": "sm_rsv_2"
                                                            },
                                                            {
                                                              "sha256": "3f9784aae9cfaccbaaab1b5e7ba797d1fa8103bd93c0afbd540dbbac54179ad6",
                                                              "source_mapping_id": "sm_rsv_root"
                                                            }
                                                          ],
                                       "source_mappings_profile": "za-source-mappings-v1",
                                       "source_mappings_sha256": "976cfabe4f46b76f42fea4ddd6a32273e69d560e338d57972ac633f938120aac",
                                       "valid_from": "2025-01-01",
                                       "valid_to": null
                                     }
                                   ],
                  "set_refs": [],
                  "supersedes": null
                },
    "manifest_hash": "b6bce90985c508c756d73ccbeee95a34622a1134640fdefdb0585275afd94139",
    "signature": "9c509f879ec354ec521700711c789ebe8afbdeb5de8e70c0d483284988570a2e98bfe47b6b7329438a6da3d785ae4fb9e8530890e0725a04699cd1e8fc322c01",
    "signer_key_id": "ed25519:db732c5f2163bb06",
    "changelog": "rsv-4073AC",
    "shadow_summary": {
                        "subjects_evaluated": 3,
                        "transition_buckets": {"NONE->DOES_NOT_APPLY": 2, "NONE->UNCERTAIN": 1},
                        "missing_fact_counts": {"entity.established_in_eu": 1, "entity.financial_entity_type": 1},
                        "adopted_determination_conflicts": 0,
                        "execution_errors": 0,
                        "note": "Aggregate counts only; no tenant identities or fact values exposed to content operations.",
                        "completed_at": "2026-12-17T09:16:32.048779+00:00",
                        "basis": {
                                   "executable_ast_hash": "eb969312449a48c394e5923cedc0ec66480b18366f2e6ca7317740429b05e13b",
                                   "superseded_rule_version_id": null
                                 }
                      },
    "released_by": "actor-release",
    "published_at": "2026-12-17T09:16:32.077385Z",
    "cell_received_seq": 114,
    "correction_of_release_id": null,
    "is_correction": false,
    "corrects_release_id": null,
    "corrected_by_release_ids": []
  },
  {
    "content_release_id": "db9517ca-094c-4eac-91d6-357b5b0f3a1a",
    "label": "CR-2026-AIA-001",
    "status": "PUBLISHED",
    "manifest": {
                  "change_class": "EXECUTABLE_OUTCOME",
                  "golden_vector_result": {"passed": 5, "total": 5},
                  "label": "CR-2026-AIA-001",
                  "reviewers": {
                                 "author": "actor-encoder",
                                 "legal": "actor-content-legal",
                                 "peer": "actor-content-analyst"
                               },
                  "rule_versions": [
                                     {
                                       "ast_sha256": "cb40a2f0ef8a1d168ce882d6bd40b478d5b39a8c5e4d643abf2fe233e421a3f2",
                                       "rule_version_id": "48af1690-b0a0-4a70-836a-cb1e1fe9b5d7",
                                       "valid_from": "2027-12-02"
                                     }
                                   ],
                  "set_refs": [
                                {
                                  "set_version_id": "set_deployer_roles@1",
                                  "sha256": "357c6bea91cd686622181a526fa023ae4e6392ece46ad19cbdeb6a8590f84ddb"
                                }
                              ]
                },
    "manifest_hash": "4c74e8935fa61351746ee835085db74eb6d470b6fbec2e6d3057e370a65f7299",
    "signature": "4650ffd0dfec101838993257c374de997c5cca56064987c9ec1f91489e1cf2c285c29dd342ae051738fab70dd5b493f24e62a37fb5dbc4e9675749a37742220c",
    "signer_key_id": "ed25519:db732c5f2163bb06",
    "changelog": "Initial encoded release: High-risk AI deployer — human oversight & monitoring",
    "shadow_summary": {"subjects_evaluated": 0, "note": "No prior customer state"},
    "released_by": "actor-release",
    "published_at": "2026-12-17T09:16:30.210393Z",
    "cell_received_seq": 7,
    "correction_of_release_id": null,
    "is_correction": false,
    "corrects_release_id": null,
    "corrected_by_release_ids": []
  }
];

/** GET /catalog/releases/{id}/verify for rsv-4073AC (captured in T20): intact, signature valid, trust in the signer
 *  not established, so UNVERIFIABLE. */
const BOUND = {
  "content_release_id": "9b989c74-fc1d-43da-9c0e-1a1a10468d88",
  "label": "rsv-4073AC",
  "published_at": "2026-12-17T09:16:32.077385Z",
  "verifier_version": "za-release-verifier:1.0",
  "outcome": "UNVERIFIABLE",
  "integrity": "INTACT",
  "signature": {
                 "status": "VALID",
                 "algorithm": "ed25519",
                 "key_id": "ed25519:db732c5f2163bb06",
                 "verification_key_id": "ed25519:db732c5f2163bb06",
                 "key_purpose": "CELL_KEY_NOT_PURPOSE_SEPARATED"
               },
  "trust": {
             "status": "NOT_ESTABLISHED",
             "reason": "No trust anchor for content-release signatures is defined. Releases are signed with this cell's single mixed-purpose key (audit I-05), which ZA-ADR-001 C-07 and SEC-REQ-026 do not permit as the content-release signing authority; RUL-ADR-06 (T0) is not approved and ZA-KEY-001 does not exist. A valid signature proves only that this cell's key signed the manifest.",
             "required_decisions": [
                                     "K1 trusted content-release key and its distribution",
                                     "K2 key identity, versioning and rotation",
                                     "K3 algorithm/signature profile (ZA-KEY-001)",
                                     "K4 where verification runs (activation, binding evaluation)",
                                     "K5 disposition of releases signed with the cell key",
                                     "K6 KMS/HSM provider"
                                   ],
             "references": [
                             "RUL-REQ-027",
                             "RUL-ADR-06",
                             "ZA-ADR-001 C-07",
                             "SEC-REQ-026",
                             "SEC-REQ-049",
                             "ZA-RUL-001 §12"
                           ]
           },
  "manifest_hash": "b6bce90985c508c756d73ccbeee95a34622a1134640fdefdb0585275afd94139",
  "checks": [
              {
                "dimension": "integrity",
                "check": "MANIFEST_WELL_FORMED",
                "status": "PASS",
                "message": "The manifest is well formed."
              },
              {
                "dimension": "integrity",
                "check": "MANIFEST_HASH",
                "status": "PASS",
                "message": "The manifest re-hashes to the recorded manifest hash.",
                "recorded": "b6bce90985c508c756d73ccbeee95a34622a1134640fdefdb0585275afd94139",
                "recomputed": "b6bce90985c508c756d73ccbeee95a34622a1134640fdefdb0585275afd94139"
              },
              {
                "dimension": "integrity",
                "check": "MANIFEST_MATCHES_RELEASE_RECORD",
                "status": "PASS",
                "message": "The signed manifest names this release's label."
              },
              {
                "dimension": "integrity",
                "check": "RELEASE_STATUS",
                "status": "PASS",
                "message": "Release status PUBLISHED."
              },
              {
                "dimension": "signature",
                "check": "SIGNATURE_PRESENT",
                "status": "PASS",
                "message": "A signature is recorded (not yet checked)."
              },
              {
                "dimension": "signature",
                "check": "SIGNATURE_ALGORITHM",
                "status": "PASS",
                "message": "Algorithm ed25519 is supported."
              },
              {
                "dimension": "signature",
                "check": "SIGNATURE_FORMAT",
                "status": "PASS",
                "message": "Well-formed signature."
              },
              {
                "dimension": "signature",
                "check": "SIGNER_KEY_AVAILABLE",
                "status": "PASS",
                "message": "Verification key ed25519:db732c5f2163bb06 is available.",
                "key_id": "ed25519:db732c5f2163bb06"
              },
              {
                "dimension": "signature",
                "check": "SIGNATURE",
                "status": "PASS",
                "message": "The signature verifies over the exact canonical manifest.",
                "key_id": "ed25519:db732c5f2163bb06"
              },
              {
                "dimension": "trust",
                "check": "SIGNER_TRUST",
                "status": "UNVERIFIABLE",
                "message": "No trust anchor for content-release signatures is defined. Releases are signed with this cell's single mixed-purpose key (audit I-05), which ZA-ADR-001 C-07 and SEC-REQ-026 do not permit as the content-release signing authority; RUL-ADR-06 (T0) is not approved and ZA-KEY-001 does not exist. A valid signature proves only that this cell's key signed the manifest."
              },
              {
                "dimension": "integrity",
                "check": "RULE_VERSION_INTEGRITY",
                "status": "PASS",
                "message": "AST hash, SetVersion pins and manifest entry match.",
                "rule_version_id": "b25477a0-601a-4c0f-aa19-695898ab8078"
              },
              {
                "dimension": "integrity",
                "check": "OBLIGATION_DEFINITION_PRESENT",
                "status": "PASS",
                "message": "Obligation definition 'RSV_4073AC' present.",
                "rule_version_id": "b25477a0-601a-4c0f-aa19-695898ab8078",
                "obligation_definition_id": "a78ab761-9d2b-49e1-89c0-e536e394c70d"
              },
              {
                "dimension": "integrity",
                "check": "RULE_SOURCE_MAPPINGS",
                "status": "PASS",
                "message": "All 3 rule source mapping(s) grounded and bound.",
                "rule_version_id": "b25477a0-601a-4c0f-aa19-695898ab8078"
              },
              {
                "dimension": "integrity",
                "check": "SOURCE_MAPPING_BINDING",
                "status": "PASS",
                "message": "The 3 stored source-mapping record(s) are exactly the ones the release bound.",
                "rule_version_id": "b25477a0-601a-4c0f-aa19-695898ab8078"
              },
              {
                "dimension": "integrity",
                "check": "RELEASE_COVERS_RULE_VERSIONS",
                "status": "PASS",
                "message": "Every rule version naming this release is in its signed manifest."
              },
              {
                "dimension": "integrity",
                "check": "REQUIREMENT_BINDING",
                "status": "PASS",
                "message": "The manifest binds 1 requirement version(s)."
              },
              {
                "dimension": "integrity",
                "check": "REQUIREMENT_VERSION_IDENTITY",
                "status": "PASS",
                "message": "Key, source and locator match the release.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057"
              },
              {
                "dimension": "integrity",
                "check": "REQUIREMENT_VERSION_LIFECYCLE",
                "status": "PASS",
                "message": "Lifecycle PUBLISHED",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057"
              },
              {
                "dimension": "integrity",
                "check": "PROVISIONS_PRESENT",
                "status": "PASS",
                "message": "All 2 bound provision(s) present.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057"
              },
              {
                "dimension": "integrity",
                "check": "REQUIREMENT_CONTENT_DIGEST",
                "status": "PASS",
                "message": "Requirement and provision content match the release.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057"
              },
              {
                "dimension": "integrity",
                "check": "SOURCE_FINGERPRINT",
                "status": "PASS",
                "message": "Source fingerprint matches the release.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057",
                "source_id": "0c6edb16-71aa-489f-8a37-f4390d2f2714"
              },
              {
                "dimension": "integrity",
                "check": "SOURCE_LOCATOR",
                "status": "PASS",
                "message": "Authoritative reference matches.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057",
                "source_id": "0c6edb16-71aa-489f-8a37-f4390d2f2714"
              },
              {
                "dimension": "integrity",
                "check": "SOURCE_CONTENT",
                "status": "PASS",
                "message": "Stored source text re-hashes to its fingerprint.",
                "requirement_version_id": "b2ed855e-2f81-4ca4-89f1-b7a26f496057",
                "source_id": "0c6edb16-71aa-489f-8a37-f4390d2f2714"
              }
            ],
  "summary": {"pass": 22, "fail": 0, "unverifiable": 1},
  "manifest_hash_ok": true,
  "signature_ok": true,
  "signer_key_id": "ed25519:db732c5f2163bb06",
  "public_key_pem": "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAmFey3volgxw97chxa87wMTQgn+ltcZuQXczSZ9jeRwc=\n-----END PUBLIC KEY-----\n"
};

/** The backend's real answer for the same release once its signature was tampered with (captured in T20): BOUND with
 *  exactly these seven fields changed. */
const INVALID = (() => {
  const r = structuredClone(BOUND);
  const signature = r.checks.find((c) => c.check === "SIGNATURE");
  signature.status = "FAIL";
  signature.message = "The signature does not verify over the canonical manifest: the manifest or the signature was altered or substituted.";
  r.outcome = "INVALID";
  r.signature.status = "INVALID";
  r.signature_ok = false;
  r.summary = { pass: 21, fail: 1, unverifiable: 1 };
  return r;
})();

/** Hypothetical: the backend cannot answer VALID today (no trust anchor). What a VALID report would be once trust in
 *  the signer is established and every check passes. */
const VALID = (() => {
  const r = structuredClone(BOUND);
  const trust = r.checks.find((c) => c.check === "SIGNER_TRUST");
  trust.status = "PASS";
  trust.message = "Hypothetical: trust in the signer is established.";
  r.outcome = "VALID";
  r.trust = { status: "ESTABLISHED", reason: null, required_decisions: [], references: [] };
  r.summary = { pass: 23, fail: 0, unverifiable: 0 };
  return r;
})();

const BOUND_ID = BOUND.content_release_id;
const malformed = (e) => e instanceof ApiError && e.status === 0 && e.noAnswer === "malformed";

/* ---------------------------------------------------------------------------------------------- the list */
test("list success: the real release list is read field by field, and nothing is added to it", () => {
  const releases = parseReleases(LIST);
  assert.equal(releases.length, 2);
  const [bound, seeded] = releases;
  assert.equal(bound.content_release_id, LIST[0].content_release_id);
  assert.equal(bound.label, "rsv-4073AC");
  assert.equal(bound.status, "PUBLISHED");
  assert.equal(bound.manifest_hash, LIST[0].manifest_hash);
  assert.equal(bound.signer_key_id, LIST[0].signer_key_id);
  assert.equal(bound.published_at, LIST[0].published_at);
  assert.equal(bound.released_by, "actor-release");
  assert.equal(bound.cell_received_seq, 114);
  const q = LIST[0].manifest.requirement_versions[0];
  assert.deepEqual(bound.manifest.requirements, [{
    requirement_version_id: q.requirement_version_id, requirement_key: "RSV-4073AC-REQ", locator: "Art. 4", source_id: q.source_id,
    source_locator: "OJ L 4073AC/sig", source_fingerprint: q.source_fingerprint, provision_count: 2,
  }]);
  assert.equal(bound.manifest.change_class, "EXECUTABLE_OUTCOME");
  assert.deepEqual(bound.manifest.golden_vectors, { passed: 3, total: 3, evaluator_build: "za-applicability-evaluator:1.0.0" });
  assert.equal(bound.manifest.rule_versions[0].source_mapping_count, 3);
  assert.equal(bound.shadow_summary.subjects_evaluated, 3);
  assert.equal(bound.shadow_summary.note, LIST[0].shadow_summary.note);
  // A release that predates requirement binding names no sources: null, never an invented binding.
  assert.equal(seeded.label, "CR-2026-AIA-001");
  assert.equal(seeded.manifest.requirements, null);
  assert.equal(seeded.manifest.golden_vectors.evaluator_build, null);
  assert.equal(seeded.shadow_summary.subjects_evaluated, 0);
  assert.equal(seeded.is_correction, false);
  assert.deepEqual(seeded.corrected_by_release_ids, []);
  // Every field kept is one the backend sent (correction_reason is its correction.reason); the signature itself is not kept.
  for (const r of [bound, seeded]) {
    for (const k of Object.keys(r)) assert.ok(k in LIST[0] || k === "correction_reason", k);
    assert.ok(!("signature" in r));
  }
  assert.equal(listView({ releases, error: null }), "list");
});

test("empty list: a read that lists no release is the empty state, not an error", () => {
  const releases = parseReleases([]);
  assert.deepEqual(releases, []);
  assert.equal(listView({ releases, error: null }), "empty");
});

test("API failure: a list that could not be read is an error in words, a refusal is access denied, a failed refresh keeps the list", () => {
  const unavailable = new ApiError(503, "Service Unavailable", undefined, "GET");
  assert.equal(listView({ releases: null, error: unavailable }), "error");
  assert.match(errText(unavailable), /^The service is temporarily unavailable \(HTTP 503\)\. Try again shortly/);
  const offline = new ApiError(0, null, undefined, "GET", "network");
  assert.equal(listView({ releases: null, error: offline }), "error");
  assert.match(errText(offline), /Couldn't reach the Zoiko Assure server/);
  // The backend's answer to a Super Admin session not confirmed with a security key (captured in T20): a refused read,
  // shown as no access and never in the server's own words.
  const refused = new ApiError(403, { error: "MFA_REQUIRED", message: "Confirm your sign-in with your security key (POST /api/auth/step-up) to continue." }, undefined, "GET");
  assert.equal(listView({ releases: null, error: refused }), "denied");
  assert.equal(errText(refused), "You don't have access to this information.");
  // A refresh that fails keeps the releases from the last successful read, beside its error.
  assert.equal(listView({ releases: parseReleases(LIST), error: unavailable }), "stale");
  // Nothing read yet, and no error: still loading.
  assert.equal(listView({ releases: null, error: null }), "loading");
});

test("an answer that is not a list of releases is never shown as one", () => {
  for (const body of [null, {}, "<html></html>", [{ label: "no ID" }], [{ content_release_id: "x" }], [LIST[0], 7]]) {
    assert.throws(() => parseReleases(body), malformed, JSON.stringify(body));
  }
  assert.match(errText(new ApiError(0, null, undefined, "GET", "malformed")), /^The server's answer couldn't be read\./);
  // Odd optional fields are left out, never guessed.
  const [odd] = parseReleases([{ content_release_id: "r1", label: "L", manifest: "not an object", corrected_by_release_ids: [1, "r2"] }]);
  assert.equal(odd.manifest.readable, false);
  assert.equal(odd.manifest.requirements, null);
  assert.equal(odd.published_at, null);
  assert.deepEqual(odd.corrected_by_release_ids, ["r2"]);
});

/* ------------------------------------------------------------------------------------- verification reports */
test("UNVERIFIABLE: a valid signature without a trust anchor stays Unverifiable, never Valid or Invalid", () => {
  const r = parseReport(BOUND, BOUND_ID);
  assert.equal(r.outcome, "UNVERIFIABLE");
  assert.equal(r.integrity, "INTACT");
  assert.equal(r.signature.status, "VALID");
  assert.equal(r.trust.status, "NOT_ESTABLISHED");
  // The older fields both say true; they say nothing about trust, and the screen does not read them.
  assert.equal(BOUND.signature_ok, true);
  assert.equal(BOUND.manifest_hash_ok, true);
  for (const k of ["signature_ok", "manifest_hash_ok", "public_key_pem", "signer_key_id"]) assert.ok(!(k in r), k);
  assert.equal(OUTCOME.UNVERIFIABLE.label, "Unverifiable");
  assert.equal(OUTCOME.UNVERIFIABLE.tone, "warning");
  assert.notEqual(OUTCOME.UNVERIFIABLE.tone, OUTCOME.INVALID.tone);
  assert.notEqual(OUTCOME.UNVERIFIABLE.label, OUTCOME.INVALID.label);
  // The explanation is the backend's own: the one undecided check, whose reason is the trust reason.
  const reasons = outcomeReasons(r);
  assert.deepEqual(reasons.map((c) => [c.check, c.status]), [["SIGNER_TRUST", "UNVERIFIABLE"]]);
  assert.equal(reasons[0].message, BOUND.trust.reason);
  assert.equal(r.trust.reason, BOUND.trust.reason);
  assert.deepEqual(r.trust.required_decisions, BOUND.trust.required_decisions);
  assert.deepEqual(r.trust.references, BOUND.trust.references);
  assert.deepEqual(r.summary, { pass: 22, fail: 0, unverifiable: 1 });
  assert.equal(r.checks.length, BOUND.checks.length);
  assert.equal(r.verifier_version, "za-release-verifier:1.0");
  // Each check's identifiers and hashes come through as sent.
  const fingerprint = r.checks.find((c) => c.check === "SOURCE_FINGERPRINT");
  const sent = BOUND.checks.find((c) => c.check === "SOURCE_FINGERPRINT");
  assert.deepEqual(Object.fromEntries(fingerprint.ids), { requirement_version_id: sent.requirement_version_id, source_id: sent.source_id });
  assert.equal(CHECK_STATUS.UNVERIFIABLE.tone, "warning");
  assert.equal(CHECK_STATUS.FAIL.tone, "critical");
});

test("INVALID: a failed check makes the result Invalid, and that check is named first", () => {
  const r = parseReport(INVALID, BOUND_ID);
  assert.equal(r.outcome, "INVALID");
  assert.equal(r.signature.status, "INVALID");
  assert.equal(OUTCOME.INVALID.label, "Invalid");
  assert.equal(OUTCOME.INVALID.tone, "critical");
  assert.deepEqual(outcomeReasons(r).map((c) => [c.check, c.status]), [["SIGNATURE", "FAIL"], ["SIGNER_TRUST", "UNVERIFIABLE"]]);
  assert.match(outcomeReasons(r)[0].message, /does not verify over the canonical manifest/);
  assert.deepEqual(r.summary, { pass: 21, fail: 1, unverifiable: 1 });
});

test("VALID: shown only when the report's own checks and trust agree; a contradiction is never shown", () => {
  const r = parseReport(VALID, BOUND_ID);
  assert.equal(r.outcome, "VALID");
  assert.equal(OUTCOME.VALID.label, "Valid");
  assert.equal(OUTCOME.VALID.tone, "verified");
  assert.deepEqual(outcomeReasons(r), []);
  const changed = (base, change) => { const x = structuredClone(base); change(x); return x; };
  for (const [why, bad] of [
    ["VALID while trust is not established", changed(VALID, (x) => { x.trust.status = "NOT_ESTABLISHED"; })],
    ["VALID with an undecided check", changed(VALID, (x) => { x.checks.find((c) => c.check === "SIGNER_TRUST").status = "UNVERIFIABLE"; })],
    ["VALID with a failed check", changed(VALID, (x) => { x.checks[1].status = "FAIL"; })],
    ["VALID with a check status the screen does not know", changed(VALID, (x) => { x.checks[1].status = "SKIPPED"; })],
    ["UNVERIFIABLE with a failed check (a failure understated)", changed(BOUND, (x) => { x.checks[1].status = "FAIL"; })],
    ["INVALID with no failed check", changed(BOUND, (x) => { x.outcome = "INVALID"; })],
  ]) assert.throws(() => parseReport(bad, BOUND_ID), InconsistentReport, why);
  assert.match(errText(new InconsistentReport()), /contradicts its own checks, so it is not shown/);
});

test("a report of another release, or with an outcome the screen does not know, is not shown", () => {
  assert.throws(() => parseReport(BOUND, "another-release"), malformed);
  assert.throws(() => parseReport({ ...BOUND, outcome: "PASSED" }, BOUND_ID), malformed);
  assert.throws(() => parseReport({ ...BOUND, outcome: undefined }, BOUND_ID), malformed);
  assert.throws(() => parseReport({ ...BOUND, checks: undefined }, BOUND_ID), malformed);
  assert.throws(() => parseReport(null, BOUND_ID), malformed);
  assert.throws(() => parseReport("<html></html>", BOUND_ID), malformed);
});

test("contradictions are judged by the backend's own outcome rule, and SIGNER_TRUST is always undecided today", () => {
  const engine = read("../backend/app/engines/release_verification.py");
  assert.match(engine, /^PASS, FAIL, UNVERIFIABLE = "PASS", "FAIL", "UNVERIFIABLE"$/m);
  assert.match(engine, /^VALID, INVALID = "VALID", "INVALID"$/m);
  assert.match(engine, /def outcome_of\(checks: list\[dict\]\) -> str:\n {4}"""[^\n]*"""\n {4}if any\(c\["status"\] == FAIL for c in checks\):\n {8}return INVALID\n {4}if any\(c\["status"\] == UNVERIFIABLE for c in checks\):\n {8}return UNVERIFIABLE\n {4}return VALID\n/);
  assert.match(engine, /_add\(checks, "trust", "SIGNER_TRUST", UNVERIFIABLE, TRUST\["reason"\]\)/);
  assert.match(engine, /^TRUST = \{\n {4}"status": "NOT_ESTABLISHED",/m);
});

/* ---------------------------------------------------------------------------------------------- verifying */
/** A request whose answer the test gives when it chooses. */
function deferred() {
  const sent = [];
  const request = (id) => new Promise((resolve, reject) => { sent.push({ id, resolve, reject }); });
  return { sent, request };
}
const settle = () => new Promise((r) => setImmediate(r));

test("no automatic verification: creating the verifier sends nothing; only verify() sends a request", async () => {
  const { sent, request } = deferred();
  const states = [];
  const v = createVerifier(request, (s) => states.push(s));
  await settle();
  assert.equal(sent.length, 0);
  assert.equal(states.length, 0);
  assert.equal(v.state.runs.length, 0);
  assert.equal(verificationOf(v.state, BOUND_ID).kind, "none");
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), true);
  assert.equal(sent.length, 1);
});

test("duplicate clicks: a release being verified is not requested again until its answer arrives", async () => {
  const { sent, request } = deferred();
  const v = createVerifier(request, () => {}, () => "2026-12-17T10:00:00.000Z");
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), true);
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), false);
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), false);
  assert.equal(sent.length, 1);
  assert.equal(verificationOf(v.state, BOUND_ID).kind, "running");
  // Another release may be verified meanwhile.
  assert.equal(v.verify("another-release", "CR-2026-AIA-001"), true);
  assert.equal(sent.length, 2);
  sent[0].resolve(structuredClone(BOUND));
  await settle();
  const done = verificationOf(v.state, BOUND_ID);
  assert.equal(done.kind, "result");
  assert.equal(done.run.report.outcome, "UNVERIFIABLE");
  assert.equal(done.run.label, "rsv-4073AC");
  assert.equal(done.run.at, "2026-12-17T10:00:00.000Z");
  assert.deepEqual([...v.state.running], ["another-release"]);
  // Once it has answered, a new click is a new verification.
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), true);
  assert.deepEqual(sent.map((s) => s.id), [BOUND_ID, "another-release", BOUND_ID]);
});

test("a verification that fails is kept as a failure, never as a result, and the next click tries again", async () => {
  const { sent, request } = deferred();
  const v = createVerifier(request, () => {});
  v.verify(BOUND_ID, "rsv-4073AC");
  sent[0].reject(new ApiError(500, "Internal Server Error", undefined, "GET"));
  await settle();
  const failed = verificationOf(v.state, BOUND_ID);
  assert.equal(failed.kind, "failed");
  assert.match(errText(failed.run.error), /^The server couldn't complete this request \(HTTP 500\)\./);
  assert.equal(v.state.running.size, 0);
  // An answer that is not a report of this release is a failure too.
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), true);
  sent[1].resolve({ ...structuredClone(BOUND), content_release_id: "another-release" });
  await settle();
  assert.equal(verificationOf(v.state, BOUND_ID).kind, "failed");
  assert.ok(malformed(verificationOf(v.state, BOUND_ID).run.error));
  // The release record that is gone (404, captured) and a refused read (403) are failures in words.
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), true);
  sent[2].reject(new ApiError(404, "content release not found", undefined, "GET"));
  await settle();
  assert.equal(errText(verificationOf(v.state, BOUND_ID).run.error), "content release not found");
  // Every run is kept, newest first.
  assert.deepEqual(v.state.runs.map((r) => [r.seq, r.ok]), [[3, false], [2, false], [1, false]]);
  // A request that throws before sending is a failure, not a crash.
  const broken = createVerifier(() => { throw new TypeError("Failed to fetch"); }, () => {});
  assert.equal(broken.verify(BOUND_ID, "rsv-4073AC"), true);
  await settle();
  assert.equal(verificationOf(broken.state, BOUND_ID).kind, "failed");
});

test("answers that arrive after the page closed, or after another account signed in, are dropped", async () => {
  const { sent, request } = deferred();
  const states = [];
  const v = createVerifier(request, (s) => states.push(s));
  v.verify(BOUND_ID, "rsv-4073AC");
  const before = states.length;
  v.close();
  sent[0].resolve(structuredClone(BOUND));
  await settle();
  assert.equal(states.length, before);
  assert.equal(v.verify(BOUND_ID, "rsv-4073AC"), false);
  assert.equal(sent.length, 1);
});

test("most urgent first: invalid, could not be checked, unverifiable, valid, being verified, not verified", () => {
  const result = (outcome) => ({ kind: "result", run: { ok: true, report: { outcome } } });
  const ranks = [result("INVALID"), { kind: "failed", run: { ok: false } }, result("UNVERIFIABLE"), result("VALID"),
    { kind: "running", last: null }, { kind: "none" }].map(verificationRank);
  assert.deepEqual(ranks, [0, 1, 2, 3, 4, 5]);
});

/* --------------------------------------------------------------- the screen: what it requests, and when */
/** Each useEffect(...) call in `src`, balanced parentheses included. */
function effects(src) {
  const out = [];
  for (let i = src.indexOf("useEffect("); i !== -1; i = src.indexOf("useEffect(", i + 1)) {
    let depth = 0;
    let j = i + "useEffect".length;
    for (; j < src.length; j++) {
      if (src[j] === "(") depth++;
      else if (src[j] === ")" && --depth === 0) break;
    }
    out.push(src.slice(i, j + 1));
  }
  return out;
}

test("no verification on page load: the screen reads the list, and verifies only from a Verify click", () => {
  const hook = read(`${MODULE}/useSourceIntegrityData.ts`);
  // The list is read through useApi when the page opens; the verification read is defined once and handed to the
  // verifier, which sends it only from verify().
  assert.match(hook, /const list = useApi<unknown>\(RELEASES_PATH\);/);
  assert.equal(hook.match(/verifyPath\(/g).length, 1);
  assert.match(hook, /^const requestVerification = \(releaseId: string\) => api<unknown>\(verifyPath\(releaseId\), \{ fresh: true \}\);$/m);
  assert.equal(hook.match(/\brequestVerification\b/g).length, 2, "defined, then only handed to the verifier");
  assert.match(hook, /createVerifier\(requestVerification, setVerification\)/);
  const files = moduleFiles();
  assert.ok(files.length >= 9, "the whole module is checked");
  for (const f of files) {
    const src = read(f);
    for (const e of effects(src)) assert.doesNotMatch(e, /\bverify\(|onVerify\(|requestVerification\(|\.verify\(/, `${f}: an effect verifies`);
    assert.doesNotMatch(src, /setInterval|requestAnimationFrame/, `${f}: no repeating timer`);
    // The only timer in the module delays the inventory's match-count announcement.
    for (const m of src.matchAll(/setTimeout\(/g)) assert.match(src.slice(m.index - 7, m.index + 35), /^window\.setTimeout\(\(\) => setSaid\(/, f);
    // onVerify is only ever called by a click.
    for (const m of src.matchAll(/onVerify\(/g)) assert.match(src.slice(m.index - 15, m.index), /onClick=\{\(\) => $/, `${f}: onVerify outside a click`);
  }
  const screen = read(`${MODULE}/SourceIntegrity.tsx`);
  assert.equal(screen.match(/\bverify\(/g).length, 1, "verify() is called in one place");
  assert.match(screen, /const onVerify = useCallback\(\(r: Release\) => \{ verify\(r\.content_release_id, r\.label\); \}, \[verify\]\);/);
});

test("the screen makes only the two T14 reads, never reads the older verification fields, and shows no demonstration data", () => {
  for (const f of moduleFiles()) {
    const src = read(f);
    assert.doesNotMatch(src, /\bfetch\s*\(|XMLHttpRequest|\bdownload\(|uploadForm\(/, f);
    if (!f.endsWith("/useSourceIntegrityData.ts")) assert.doesNotMatch(src, /\b(?:api|useApi)\s*(?:<[^>]*>)?\(/, `${f} sends nothing itself`);
    assert.doesNotMatch(src, /\/trust\/|public-key|\/catalog\/sources|\/audit|\/platform\//, f);
    assert.doesNotMatch(src, /\.(?:signature_ok|manifest_hash_ok|public_key_pem)\b/, f);
    assert.doesNotMatch(src, /sourceIntegrityMockData|DemoTag|DemoNotice|useSyntheticDataBadge|demo-state|DEMO_/, f);
  }
  assert.equal(read(`${MODULE}/useSourceIntegrityData.ts`).match(/\b(?:api|useApi)\s*(?:<[^>]*>)?\(/g).length, 2);
  assert.doesNotMatch(read("lib/sourceIntegrity.ts"), /from "\.\/api"|\bfetch\s*\(|\.(?:signature_ok|manifest_hash_ok|public_key_pem)\b/);
  assert.equal(RELEASES_PATH, "/catalog/releases");
  assert.equal(verifyPath(BOUND_ID), `/catalog/releases/${BOUND_ID}/verify`);
  assert.equal(verifyPath("a/../b?x"), "/catalog/releases/a%2F..%2Fb%3Fx/verify", "an ID can only ever name a release");
  for (const gone of ["sourceIntegrityMockData.ts", "types.ts"]) assert.ok(!existsSync(path.join(FRONTEND, MODULE, gone)), `${gone} removed`);
  // The page stays behind the platform guard, so nobody else's session makes these reads.
  assert.match(read("app/source-integrity/page.tsx"), /return <PlatformOnly><PlatformSourceIntegrity \/><\/PlatformOnly>;/);
});
