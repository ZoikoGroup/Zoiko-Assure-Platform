"""An assurance package is about the entity and period it names and carries the chain it rests on (SQLite, PostgreSQL).

Controlling text: ZA-EVD-001 §17 (package-manifest.json "tenant/entity scope, assurance period, record cutoff";
assurance/ "Applicability traces, control evaluations, snapshot segment/roll-up trace and exact version refs"), §18
step 9 "Snapshot/evaluation version IDs and dependency digests match included proof metadata", EVD-REQ-027, WF-EVD-05
"Exact evidence IDs/bindings derived from frozen snapshot"; ZA-APP-001 §13 and ZA-API-001 §25 (redacted facts).

Defects corrected (POST /packages):
  * The newest snapshot of an obligation was packaged whatever its period, and an obligation of another legal entity was
    accepted. A package signed for the UK entity and January 2020 held the EU entity's Q3 2026 results, and verified.
  * The package named the records behind a state (who adopted the obligation, the rule version, control evaluations, test
    runs) by ID only, so its recipient could not follow the result back to them.
  * The value hash of a redacted fact, which the API withholds, was disclosed.
  * The newest snapshot of the period was packaged whatever it stated (28 December 2026). A snapshot frozen before a
    test failed, or a look-back at the time before it, gave a signed PROVEN package for an obligation that was FAILING,
    its manifest naming the present record cutoff; the offline verifier accepted it (TIM-REQ-006, STA §15
    SUPERSEDED_FOR_CURRENT_VIEW, EVD-REQ-027).
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from conftest import H
from key_evidence_support import QUARTER, captured, new_organisation, proven_obligation

AUDITOR, CCO = "actor-audit", "actor-cco"
Q3 = ("2026-07-01T00:00:00Z", "2026-10-01T00:00:00Z")
ENTITY = "entity-eu"


@pytest.fixture(scope="module")
def dora(client, demo_assurance) -> dict:
    obls = client.get("/api/obligations", headers=H(CCO)).json()
    return next(o for o in obls if o["definition"]["key"] == "DORA_ICT_RISK_FRAMEWORK")


def _build(client, lineages, entity=ENTITY, period=Q3, expect=200):
    r = client.post("/api/packages", headers=H(AUDITOR), json={
        "entity_id": entity, "period_from": period[0], "period_to": period[1], "obligation_lineage_ids": lineages})
    assert r.status_code == expect, r.text
    return r.json()


def _members(client, package_id) -> dict[str, bytes]:
    r = client.get(f"/api/packages/{package_id}/download", headers=H(AUDITOR))
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        return {n: z.read(n) for n in z.namelist()}


@pytest.fixture(scope="module")
def package(client, dora) -> dict[str, bytes]:
    return _members(client, _build(client, [dora["lineage_id"]])["package_id"])


# ------------------------------------------------------------------------------------------------ scope
@pytest.mark.parametrize("period", [("2020-01-01T00:00:00Z", "2020-02-01T00:00:00Z"),
                                    ("2026-07-01T00:00:00Z", "2026-09-30T00:00:00Z"),
                                    ("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")])
def test_a_period_without_its_own_snapshot_is_refused(client, dora, period):
    """Also a longer one: a quarter's snapshot says nothing about the rest of the year."""
    from test_authorization import db_fingerprint
    before = db_fingerprint()
    r = _build(client, [dora["lineage_id"]], period=period, expect=409)
    assert "No frozen assurance snapshot" in r["detail"] and db_fingerprint() == before


def test_an_obligation_of_another_legal_entity_is_refused(client, dora):
    r = _build(client, [dora["lineage_id"]], entity="entity-uk", expect=409)
    assert "another legal entity" in r["detail"]


@pytest.mark.parametrize("period", [Q3[::-1], (Q3[0], Q3[0])])
def test_an_empty_period_is_refused(client, dora, period):
    _build(client, [dora["lineage_id"]], period=period, expect=422)


def test_the_newest_snapshot_of_the_period_is_packaged_not_the_newest_of_any(client, dora):
    lin = dora["lineage_id"]

    def freeze(period):
        r = client.post(f"/api/obligations/{lin}/snapshots", headers=H(CCO),
                        json={"period_from": period[0], "period_to": period[1]})
        assert r.status_code == 200, r.text
        return r.json()["snapshot_id"]
    wanted = freeze(Q3)
    freeze(("2026-07-01T00:00:00Z", "2026-08-01T00:00:00Z"))  # newer, of another period
    m = _members(client, _build(client, [lin, lin])["package_id"])  # named twice: packaged once
    assert json.loads(m["package-manifest.json"])["snapshot_ids"] == [wanted]
    assert [s["snapshot_id"] for s in json.loads(m["assurance/snapshots.json"])] == [wanted]


# ------------------------------------------------------------------------------------------------ current or historical
@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


@pytest.fixture
def case(client, org):
    """An obligation of its own, PROVEN for the quarter; nothing frozen yet."""
    return proven_obligation(client, org)


def _states(case, package) -> tuple:
    """What the package says of its one snapshot: in its signed manifest, in its contents and in the API's answer."""
    files = case.members(package)
    (stated,), (held,) = json.loads(files["package-manifest.json"])["snapshots"], json.loads(files["assurance/snapshots.json"])
    assert package["scope"]["snapshots"] == [stated]
    assert {k: held[k] for k in stated if k != "presented_as"} == {k: v for k, v in stated.items() if k != "presented_as"}
    return stated["snapshot_id"], stated["state"], stated["perspective"], stated["record_cutoff_seq"], stated["presented_as"]


def _verified(client, org, package) -> dict:
    r = client.post(f"/api/packages/{package['package_id']}/verify", headers=H(org.auditor))
    assert r.status_code == 200, r.text
    return r.json()


def _copy_of(snapshot_id: str, **changed) -> str:
    """A stored snapshot like this one but for what is changed: a stored one cannot be altered (migration 0003)."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, new_id
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, snapshot_id)
        held = {c.key: getattr(s, c.key) for c in s.__table__.columns}
        db.add(copy := AssuranceSnapshot(**{**held, "snapshot_id": new_id(), **changed}))
        db.commit()
        return copy.snapshot_id


def test_a_look_back_is_never_packaged_as_the_current_result(client, org, case):
    """The reported failure: PROVEN, a test fails, FAILING, and somebody looks back at the time before the failure."""
    passed = case.freeze()
    case.test("FAIL")
    failing = case.freeze()
    look_back = case.freeze(record_cutoff_seq=passed["record_cutoff_seq"])
    assert [s["state"] for s in (passed, failing, look_back)] == ["PROVEN", "FAILING", "PROVEN"]
    assert look_back["perspective"] == "AS_KNOWN_THEN" and look_back["created_at"] > failing["created_at"]
    package = case.build()
    assert _states(case, package) == (failing["snapshot_id"], "FAILING", "RECONSTRUCTED_NOW", failing["record_cutoff_seq"], "CURRENT")
    assert not any(w.startswith("HISTORICAL_SNAPSHOT") for w in _verified(client, org, package)["warnings"])


def test_a_failure_recorded_after_the_snapshot_stops_the_package(case):
    """The same without the look-back: the last snapshot is the one from before the failure."""
    from test_authorization import db_fingerprint
    passed = case.freeze()
    case.test("FAIL")
    before = db_fingerprint()
    detail = case.build(409)["detail"]
    assert passed["snapshot_id"] in detail and "FAILING now, not PROVEN" in detail and db_fingerprint() == before
    failing = case.freeze()
    assert _states(case, case.build())[:2] == (failing["snapshot_id"], "FAILING")


@pytest.mark.parametrize("perspective", ["AS_KNOWN_THEN", "CUSTOM_BITEMPORAL"])
def test_a_snapshot_that_does_not_state_the_present_is_not_taken(case, perspective):
    case.freeze(perspective=perspective)
    assert "No frozen assurance snapshot" in case.build(409)["detail"]


@pytest.mark.parametrize("change", ["another test run", "erased evidence", "invalidated evidence", "an obligation that ended",
                                    "an earlier engine"])
def test_a_snapshot_that_newer_records_have_overtaken_is_refused(client, org, case, change):
    """Also where the state is the same as before: the package would carry other records than the result now rests on."""
    from app import codes
    from app.db import AdminSession
    from app.models import ObligationInstance
    from app.platform import next_record_seq
    s = case.freeze()
    if change == "another test run":
        case.test("PASS", [case.item.id])
    elif change in ("erased evidence", "invalidated evidence"):
        action, actor = ("erase", org.cco) if change == "erased evidence" else ("invalidate", org.owner)
        r = client.post(f"/api/evidence/{case.item.id}/{action}", headers=H(actor), json={"reason": "probe"})
        assert r.status_code == 200, r.text
    elif change == "an obligation that ended":
        with AdminSession() as db:
            db.get(ObligationInstance, case.revision).record_to_seq = next_record_seq(db)
            db.commit()
    else:
        [earlier] = codes.EARLIER_ROLLUP_ENGINES
        _copy_of(s["snapshot_id"], rollup_engine_version=earlier, record_cutoff_seq=s["record_cutoff_seq"] + 1,
                 snapshot_hash=_hash_at(s["snapshot_id"], s["record_cutoff_seq"] + 1))
    assert "is no longer the current assurance" in case.build(409)["detail"]


def _hash_at(snapshot_id: str, cutoff: int) -> str:
    from app.db import AdminSession
    from app.engines.assurance import _snapshot_hash
    from app.models import AssuranceSnapshot
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, snapshot_id)
        return _snapshot_hash(s.state, s.segments, s.dependency_digest, s.period_from, s.period_to, cutoff)


def test_records_about_something_else_overtake_nothing(client, org, case):
    s = case.freeze()
    captured(client, org)
    other = proven_obligation(client, org)
    other.test("FAIL")
    package = case.build()
    assert _states(case, package) == (s["snapshot_id"], "PROVEN", "RECONSTRUCTED_NOW", s["record_cutoff_seq"], "CURRENT")
    assert package["record_cutoff_seq"] == case.manifest(package)["record_cutoff_seq"] > s["record_cutoff_seq"]


def test_a_historical_snapshot_is_packaged_by_name_and_says_so(client, org, case):
    """What was known before the failure is still evidence of what was known then."""
    passed = case.freeze()
    case.test("FAIL")
    case.freeze()
    look_back = case.freeze(record_cutoff_seq=passed["record_cutoff_seq"])
    for s in (passed, look_back):
        package = case.build(snapshot_ids=[s["snapshot_id"]])
        assert _states(case, package) == (s["snapshot_id"], "PROVEN", s["perspective"], passed["record_cutoff_seq"], "HISTORICAL")
        out = _verified(client, org, package)
        assert out["result"] == "PASS_WITH_WARNINGS"
        [said] = [w for w in out["warnings"] if w.startswith("HISTORICAL_SNAPSHOT")]
        assert s["snapshot_id"] in said and f"at record {passed['record_cutoff_seq']}" in said and "not the obligation's current" in said


def test_a_named_snapshot_that_is_still_current_is_presented_as_current(case):
    first, second = case.freeze(), case.freeze()
    assert first["snapshot_id"] != second["snapshot_id"]
    assert _states(case, case.build(snapshot_ids=[first["snapshot_id"]]))[::4] == (first["snapshot_id"], "CURRENT")


def test_a_named_snapshot_is_the_one_the_package_is_about(client, org, case):
    from app.db import AdminSession, CELL_ID
    from app.models import LegalEntity
    s = case.freeze()["snapshot_id"]
    other = proven_obligation(client, org)
    of_other = other.freeze()["snapshot_id"]
    stranger = proven_obligation(client, new_organisation()).freeze()["snapshot_id"]
    month = case.freeze(period_from="2026-07-01T00:00:00Z", period_to="2026-08-01T00:00:00Z")["snapshot_id"]
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"{org.entity}-2", tenant_id=org.tenant, legal_name="Second AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=f"s-{org.entity}"))
        db.commit()
    for named, status, said in ([stranger], 404, "snapshot"), (["no-such-snapshot"], 404, "snapshot"), \
            ([of_other], 409, "does not name"), ([month], 409, "another period"), ([s, case.freeze()["snapshot_id"]], 422, "Only one"):
        assert said in case.build(status, snapshot_ids=named)["detail"], named
    assert "another legal entity" in case.build(409, entity_id=f"{org.entity}-2", snapshot_ids=[s])["detail"]
    # One obligation by name, the other by its current result.
    package = case.build(obligation_lineage_ids=[case.lineage, other.lineage], snapshot_ids=[s, s])
    assert case.manifest(package)["snapshot_ids"] == [s, of_other]


@pytest.mark.parametrize("changed", [{"state": "PROVEN"}, {"dependency_manifest": {"evidence": []}}, {"snapshot_hash": "0" * 64},
                                     {"lifecycle": "INVALIDATED_BY_INTEGRITY_FAILURE"}])
def test_a_snapshot_that_is_not_what_was_frozen_is_never_packaged(case, changed):
    case.test("FAIL")
    altered = _copy_of(case.freeze()["snapshot_id"], **changed)
    assert "not an intact frozen snapshot" in case.build(409, snapshot_ids=[altered])["detail"]


def test_a_failure_being_recorded_is_waited_for(client, org, case):
    """The build and the records it states are one state: what is recorded first counts, what comes later waits."""
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    from datetime import datetime
    from types import SimpleNamespace
    from app.engines import test_results
    from test_evidence_erasure_and_holds import _overlapping
    case.freeze()
    start, end = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in QUARTER)
    detail = _overlapping(lambda db: test_results.record_test_run(
        db, tenant_id=org.tenant, actor=SimpleNamespace(actor_id=org.owner, actor_type="HUMAN", display_name=org.owner, tenant_id=org.tenant),
        body={"test_definition_id": case.definition, "occurred_at": start, "window_from": start, "window_to": end,
              "result": "FAIL", "source_system": "probe", "evidence_ids": [], "detail": "exception"}, idempotency_key=None),
        lambda: case.build(409))["detail"]
    assert "FAILING now, not PROVEN" in detail


# ------------------------------------------------------------------------------------------------ chain
def test_the_package_holds_every_record_its_result_rests_on(client, package):
    """Obligation -> attestation -> determination -> evaluation -> rule version -> release and source, and
    snapshot -> control evaluations -> test runs -> evidence, by the exact IDs the snapshot froze."""
    (snap,), (chain,) = (json.loads(package[f"assurance/{n}.json"]) for n in ("snapshots", "proof-chain"))
    deps = snap["dependency_manifest"]
    assert chain["snapshot_id"] == snap["snapshot_id"]
    assert [o["revision_id"] for o in chain["obligation_revisions"]] == deps["obligation_revisions"]
    attested = {a["attestation_id"]: a for a in chain["attestations"]}
    determined = {d["revision_id"]: d for d in chain["determinations"]}
    evaluated = {e["evaluation_id"]: e for e in json.loads(package["assurance/applicability-evaluations.json"])}
    rules = {r["rule_version_id"]: r for r in chain["rule_versions"]}
    for o in chain["obligation_revisions"]:
        a, d = attested[o["attestation_id"]], determined[o["determination_revision_id"]]
        assert a["decision"] == "ATTESTED" and a["actor_id"] and a["authority_basis"]
        e = evaluated[d["evaluation_id"]]
        assert e["outcome"] == d["outcome"] == "APPLIES" and e["trace"]
        rule = rules[e["rule_version_id"]]
        assert rule["ast_hash"] and rule["release_manifest_hash"] and rule["source_mappings"][0]["source_fingerprint"]
    assert {c["dependency_digest"] for c in chain["control_evaluations"]} == set(deps["control_evaluation_digests"])
    assert {t["test_run_id"] for t in chain["test_runs"]} == set(deps["test_runs"]) != set()
    packaged = set(json.loads(package["package-manifest.json"])["evidence_ids"])
    assert {e for t in chain["test_runs"] for e in t["evidence_ids"]} <= packaged


def test_no_regulatory_text_is_copied(package):
    (chain,) = json.loads(package["assurance/proof-chain.json"])
    assert {k for r in chain["rule_versions"] for m in r["source_mappings"] for k in m} == {
        "source_mapping_id", "requirement_version_id", "provision_id", "authoritative_reference", "source_fingerprint"}


def test_a_missing_record_stops_the_build(client, dora, monkeypatch):
    from app.engines import proof_chain
    from app.models import TestRun
    real = proof_chain._rows
    monkeypatch.setattr(proof_chain, "_rows", lambda db, tenant, model, column, ids: real(
        db, tenant, model, column, [*ids, "no-such-run"] if model is TestRun else ids))
    r = _build(client, [dora["lineage_id"]], expect=409)
    assert "no-such-run" in r["detail"] and "no package is built" in r["detail"]


def test_a_redacted_facts_value_hash_is_not_disclosed(client, dora, monkeypatch):
    from app.engines import facts

    def inputs():
        m = _members(client, _build(client, [dora["lineage_id"]])["package_id"])
        return [fi for e in json.loads(m["assurance/applicability-evaluations.json"]) for fi in e["input_bundle"]["fact_inputs"]
                if fi.get("fact_assertion_revision_id")]
    assert inputs() and all(fi["typed_value_hash"] for fi in inputs())
    # Released fact definitions are append-only, so their own class is made a redacted one instead.
    monkeypatch.setattr(facts, "REDACTED_SENSITIVITIES", facts.REDACTED_SENSITIVITIES | {"CUSTOMER_INTERNAL"})
    assert inputs() and all(fi["typed_value_hash"] is None for fi in inputs())


# ------------------------------------------------------------------------------------------------ offline verifier
def _verify(members: dict[str, bytes], change) -> dict:
    """The verifier's answer for the package after ``change(parts)``, with the manifest re-signed over the changed members
    by the installation's own key: what a faulty generator would produce, not a tampered file."""
    from app.engines import keys
    from app.platform import canonical_json
    from app.routers.evidence import _load_verifier
    m = dict(members)
    parts = {n: json.loads(b) for n, b in m.items() if n.endswith(".json")}
    change(parts)
    for n in list(m):
        if n in parts and n != "package-manifest.json":
            m[n] = canonical_json(parts[n])
        elif n.endswith(".json") and n not in parts:
            del m[n]
    manifest = parts["package-manifest.json"]
    manifest["members"] = {n: hashlib.sha256(b).hexdigest() for n, b in sorted(m.items())
                           if n not in ("package-manifest.json", "SIGNATURE")}
    m["package-manifest.json"] = canonical_json(manifest)
    m["SIGNATURE"] = keys.sign(m["package-manifest.json"]).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in m.items():
            z.writestr(n, b)
    return _load_verifier().verify(buf.getvalue(), keys.public_key_pem().encode())


CHAIN = "assurance/proof-chain.json"


def test_the_verifier_follows_the_chain(package):
    out = _verify(package, lambda p: None)
    assert out["result"] == "PASS_WITH_WARNINGS" and out["reason_codes"] == []
    assert not any(w.startswith("PROOF_CHAIN_NOT_INCLUDED") for w in out["warnings"])


@pytest.mark.parametrize("change,said", [
    (lambda p: p[CHAIN][0]["test_runs"].pop(), "test_runs"),
    (lambda p: p[CHAIN][0]["control_evaluations"].pop(), "control_evaluations"),
    (lambda p: p[CHAIN][0]["attestations"].clear(), "adoption"),
    (lambda p: p[CHAIN][0]["determinations"].clear(), "adoption"),
    (lambda p: p[CHAIN][0]["rule_versions"].clear(), "adoption"),
    (lambda p: p["assurance/applicability-evaluations.json"].clear(), "adoption"),
    (lambda p: p[CHAIN].clear(), "no proof chain"),
    (lambda p: p["package-manifest.json"].update(entity_id="entity-uk"), "another legal entity"),
    (lambda p: p["package-manifest.json"].update(assurance_period=["2020-01-01T00:00:00Z", "2020-02-01T00:00:00Z"]),
     "another period"),
])
def test_the_verifier_refuses_a_package_whose_contents_do_not_carry_its_claim(package, change, said):
    out = _verify(package, change)
    assert out["result"] == "FAIL" and out["reason_codes"] == ["9. Assurance references"], out
    assert said in next(s["detail"] for s in out["steps"] if s["step"].startswith("9."))


def _say(**changed):
    return lambda p: p["package-manifest.json"]["snapshots"][0].update(changed)


def _in_both(**changed):
    return lambda p: (p["package-manifest.json"]["snapshots"][0].update(changed), p["assurance/snapshots.json"][0].update(changed))


@pytest.mark.parametrize("change,said", [
    (_say(state="PROVEN"), "another state"), (_say(record_cutoff_seq=10**9), "another record_cutoff_seq"),
    (_say(perspective="RECONSTRUCTED_NOW"), "another perspective"), (_say(obligation_lineage_id="another"), "another obligation_lineage_id"),
    (_say(presented_as="CURRENT"), "presented as current"), (_say(presented_as=None), "presented as current"),
    (_in_both(state="PROVEN"), "not the one its hash names"), (_in_both(record_cutoff_seq=1), "not the one its hash names"),
    (lambda p: p["package-manifest.json"].update(record_cutoff_seq=1), "later than the package"),
    (lambda p: p["package-manifest.json"]["snapshots"].clear(), "exactly the snapshots included"),
    (lambda p: p["package-manifest.json"]["snapshots"].append(dict(p["package-manifest.json"]["snapshots"][0])),
     "exactly the snapshots included")])
def test_the_verifier_refuses_a_manifest_that_says_something_else_of_its_snapshot(historical, change, said):
    """Signed, every digest right, and still not what the snapshot says."""
    out = _verify(historical, change)
    assert out["result"] == "FAIL" and out["reason_codes"] == ["9. Assurance references"], out
    assert said in next(s["detail"] for s in out["steps"] if s["step"].startswith("9."))


@pytest.fixture(scope="module")
def historical(client, org) -> dict[str, bytes]:
    """A package of a FAILING look-back, by name."""
    case = proven_obligation(client, org)
    case.test("FAIL")
    s = case.freeze(record_cutoff_seq=case.freeze()["record_cutoff_seq"])
    assert (s["state"], s["perspective"]) == ("FAILING", "AS_KNOWN_THEN")
    return case.members(case.build(snapshot_ids=[s["snapshot_id"]]))


def test_a_package_built_before_snapshots_were_described_still_verifies_with_a_warning(package, historical):
    """It is not refused, and what its snapshot itself says of its perspective is passed on."""
    for members, codes in (package, 0), (historical, 1):
        out = _verify(members, lambda p: p["package-manifest.json"].pop("snapshots"))
        assert out["result"] == "PASS_WITH_WARNINGS"
        said = [w.split(":")[0] for w in out["warnings"]]
        assert (said.count("SNAPSHOT_CURRENCY_NOT_STATED"), said.count("HISTORICAL_SNAPSHOT")) == (1, codes)


def test_a_package_built_before_the_chain_was_carried_still_verifies_with_a_warning(package):
    out = _verify(package, lambda p: p.pop(CHAIN))
    assert out["result"] == "PASS_WITH_WARNINGS"
    assert any(w.startswith("PROOF_CHAIN_NOT_INCLUDED") for w in out["warnings"])
