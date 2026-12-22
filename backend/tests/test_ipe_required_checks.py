"""Every check an IPE policy requires produces a result: none is skipped into IPE_VERIFIED (EIP-04).

ZA-IPE-001 IPE-REQ-021: "IPE_VERIFIED MUST require every material required check under the active IPEPolicy to pass;
unresolved material limitations MUST yield IPE_INCONCLUSIVE or IPE_FAILED." Before EIP-04 two required checks could
produce no result at all, and a subresult with nothing against it read as VERIFIED:

- SOURCE_CHECKSUM ran only when the source supplied a checksum;
- a required check id the engine does not implement was ignored.

Both are now INCONCLUSIVE results (app/engines/ipe.py unresolved_required_checks), on the run and on a re-derivation of
an evaluation recorded before the change. A missing checksum carries IPE_SOURCE_LIMITATION; an unimplemented check
carries no reason code, because the controlled IPE vocabulary (codes.IPE_REASON_CODES) has none for it.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from conftest import H
from test_rule_integrity import _tampered

RUNS = "/api/ipe/source-runs"
FULL = "Workforce MFA population — full IPE"  # the seeded policy that requires SOURCE_CHECKSUM (seed.py)


def _users(n: int) -> list[dict]:
    """Records shaped like the seeded Entra export, so the mapping and schema-drift checks pass."""
    return [{"id": f"eip04-u{i:03d}", "userPrincipalName": f"eip04-user{i}@zoiko.example", "mfaState": "Enforced",
             "accountEnabled": True, "lastSignIn": "2026-07-30T08:00:00Z", "etag": f"W/\"{i}\""} for i in range(n)]


def _payload(records: list[dict], *, checksum=None, total=None) -> dict:
    out = {"coverage_from": "2026-07-01T00:00:00Z", "coverage_to": "2026-08-15T00:00:00Z",
           "parameters": {"scope": {"tenant": "zoiko-eu.onmicrosoft.com", "accountEnabled": True}},
           "consistency_boundary": {"snapshot_token": "snap-eip04"},
           "source_reported_total": len(records) if total is None else total, "terminal_reached": True,
           "pages": [{"page": 1, "cursor": "eip04-c1", "records": records}]}
    if checksum is not None:
        out["source_checksum"], out["source_checksum_algorithm"] = checksum, "sha256(canonical-json)"
    return out


def _checksum(records: list[dict]) -> str:
    from app.platform import canonical_json, sha256_hex
    return sha256_hex(canonical_json(records))


@pytest.fixture(scope="module")
def world(client):
    """The seeded Entra installation and full policy, plus policies that require checks this engine lacks."""
    from app.db import AdminSession
    from app.models import IPEPolicyVersion, SourceRun
    with AdminSession() as db:
        full = db.execute(select(IPEPolicyVersion).where(IPEPolicyVersion.name == FULL)).scalar_one()
        inst = db.execute(select(SourceRun).where(SourceRun.ipe_policy_version_id == full.ipe_policy_version_id)
                          .order_by(SourceRun.record_seq)).scalars().first()  # the seeded Entra run's installation
        made = {}
        for key, comp, acc, comp_req, acc_req in (
                ("unknown_accuracy", [], ["FIELD_MAPPING", "EIP04_NOT_A_CHECK"], False, True),
                ("unknown_completeness", ["SCOPE_AUTH", "EIP04_NOT_A_CHECK"], [], True, False),
                ("unknown_long", [], ["FIELD_MAPPING", "EIP04_" + "X" * 90], False, True),
                ("unknown_not_required", ["EIP04_NOT_A_CHECK"], ["FIELD_MAPPING"], False, True),
                ("zero_rows_with_records", ["ZERO_ROWS", "SCOPE_AUTH"], [], True, False),
                ("zero_rows_empty", ["ZERO_ROWS"], [], True, False)):
            p = IPEPolicyVersion(name=f"EIP-04 probe {key}", purpose="EIP-04 regression", completeness_required=comp_req,
                                 required_completeness_checks=comp, accuracy_required=acc_req,
                                 required_accuracy_checks=acc)
            db.add(p)
            db.flush()
            made[key] = p.ipe_policy_version_id
        db.commit()
        return {"installation": inst.installation_id, "full": full.ipe_policy_version_id, **made}


def _run(client, world, policy: str, payload: dict) -> dict:
    r = client.post(RUNS, headers=H("actor-owner"), json={"installation_id": world["installation"],
                                                          "ipe_policy_version_id": world[policy], "payload": payload})
    assert r.status_code == 200, r.text
    return r.json()


def _check(ev: dict, check_id: str) -> dict:
    [c] = [c for c in ev["checks"] if c["check_id"] == check_id]
    return c


# ------------------------------------------------------------------------------------------ SOURCE_CHECKSUM
def test_full_policy_without_a_source_checksum_is_inconclusive_never_verified(client, world):
    recs = _users(5)
    ev = _run(client, world, "full", _payload(recs))["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_INCONCLUSIVE" and ev["accuracy_result"] == "INCONCLUSIVE", ev
    assert ev["completeness_result"] == "VERIFIED", ev  # the run is otherwise complete: only the checksum is missing
    assert _check(ev, "SOURCE_CHECKSUM") == {
        "check_id": "SOURCE_CHECKSUM", "family": "Source integrity", "dimension": "ACCURACY", "result": "INCONCLUSIVE",
        "reason_code": "IPE_SOURCE_LIMITATION",
        "detail": "required, but the source supplied no checksum to verify the captured response"}
    assert ev["reason_codes"] == ["IPE_SOURCE_LIMITATION"]


def test_full_policy_with_a_matching_checksum_is_still_verified(client, world):
    recs = _users(5)
    ev = _run(client, world, "full", _payload(recs, checksum=_checksum(recs)))["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_VERIFIED" and ev["reason_codes"] == [], ev
    assert _check(ev, "SOURCE_CHECKSUM")["result"] == "VERIFIED"
    assert all(c["result"] == "VERIFIED" for c in ev["checks"]), ev["checks"]


def test_a_mismatched_checksum_still_fails(client, world):
    recs = _users(5)
    ev = _run(client, world, "full", _payload(recs, checksum="0" * 64))["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_FAILED" and ev["reason_codes"] == ["IPE_SOURCE_CHECKSUM_MISMATCH"], ev
    assert len([c for c in ev["checks"] if c["check_id"] == "SOURCE_CHECKSUM"]) == 1  # one result, never two


# ------------------------------------------------------------------------------------------ unimplemented check ids
@pytest.mark.parametrize("policy, dimension, sub", [("unknown_accuracy", "ACCURACY", "accuracy_result"),
                                                    ("unknown_completeness", "COMPLETENESS", "completeness_result")])
def test_a_required_check_the_engine_lacks_is_inconclusive(client, world, policy, dimension, sub):
    ev = _run(client, world, policy, _payload(_users(3)))["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_INCONCLUSIVE" and ev[sub] == "INCONCLUSIVE", ev
    assert _check(ev, "EIP04_NOT_A_CHECK") == {
        "check_id": "EIP04_NOT_A_CHECK", "family": "Not implemented", "dimension": dimension, "result": "INCONCLUSIVE",
        "reason_code": None, "detail": "required by the IPE policy, but this engine does not implement the check; "
                                       "it cannot be run, so it cannot pass"}
    from app import codes
    assert set(ev["reason_codes"]) <= set(codes.IPE_REASON_CODES)  # no code is invented for it


def test_an_unimplemented_check_in_a_dimension_the_policy_does_not_require_changes_nothing(client, world):
    ev = _run(client, world, "unknown_not_required", _payload(_users(3)))["ipe_evaluation"]
    assert ev["completeness_result"] == "NOT_REQUIRED" and ev["accuracy_result"] == "VERIFIED", ev
    assert ev["overall_result"] == "IPE_VERIFIED", ev


def test_an_unresolved_check_is_recorded_as_an_anomaly_even_with_a_long_id(client, world):
    from app.db import AdminSession
    from app.models import IPEAnomaly
    long_id = "EIP04_" + "X" * 90
    out = _run(client, world, "unknown_long", _payload(_users(3)))
    ev = out["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_INCONCLUSIVE" and _check(ev, long_id)["result"] == "INCONCLUSIVE"
    with AdminSession() as db:
        rows = db.execute(select(IPEAnomaly).where(IPEAnomaly.ipe_evaluation_id == ev["ipe_evaluation_id"])).scalars().all()
    assert [(a.check_id, a.anomaly_class, a.severity) for a in rows] == [(long_id[:64], long_id[:64], "MEDIUM")]


# ------------------------------------------------------------------------------------------ ZERO_ROWS stays conditional
def test_zero_rows_has_nothing_to_prove_for_a_population_with_records(client, world):
    ev = _run(client, world, "zero_rows_with_records", _payload(_users(2)))["ipe_evaluation"]
    assert ev["overall_result"] == "IPE_VERIFIED", ev
    assert not [c for c in ev["checks"] if c["check_id"] == "ZERO_ROWS"]


def test_zero_rows_still_needs_proof_for_an_empty_population(client, world):
    unproven = _run(client, world, "zero_rows_empty", _payload([], total=None) | {"source_reported_total": None})
    assert unproven["ipe_evaluation"]["overall_result"] == "IPE_INCONCLUSIVE"
    assert _check(unproven["ipe_evaluation"], "ZERO_ROWS")["reason_code"] == "IPE_ZERO_ROWS_UNPROVEN"
    proven = _run(client, world, "zero_rows_empty", _payload([], total=0))["ipe_evaluation"]
    assert proven["overall_result"] == "IPE_VERIFIED" and _check(proven, "ZERO_ROWS")["result"] == "VERIFIED"


# ------------------------------------------------------------------------------------------ re-derivation
def test_re_deriving_an_evaluation_recorded_without_the_checksum_check_is_inconclusive(client, world):
    """An evaluation recorded before EIP-04 has no SOURCE_CHECKSUM result at all. Re-deriving it under its bound policy
    treats the missing required check as unresolved, never as passed; the stored evaluation is left as it was."""
    recs = _users(4)
    out = _run(client, world, "full", _payload(recs))
    ev, rid = out["ipe_evaluation"], out["source_run"]["source_run_id"]
    legacy = [c for c in ev["checks"] if c["check_id"] != "SOURCE_CHECKSUM"]
    with _tampered("evidence_ipe_evaluation", "ipe_evaluation_id", ev["ipe_evaluation_id"], checks=legacy,
                   accuracy_result="VERIFIED", overall_result="IPE_VERIFIED", reason_codes=[]):
        r = client.post(f"{RUNS}/{rid}/evaluate-ipe", headers=H("actor-audit"), json={})
        assert r.status_code == 200, r.text
        again = r.json()
        assert again["overall_result"] == "IPE_INCONCLUSIVE" and again["accuracy_result"] == "INCONCLUSIVE", again
        assert _check(again, "SOURCE_CHECKSUM")["reason_code"] == "IPE_SOURCE_LIMITATION"
        bound = client.get(f"{RUNS}/{rid}", headers=H("actor-audit")).json()
        assert bound["bound_ipe_evaluation"]["ipe_evaluation_id"] == ev["ipe_evaluation_id"]


def test_re_deriving_a_current_evaluation_reproduces_it(client, world):
    recs = _users(4)
    out = _run(client, world, "full", _payload(recs))
    ev, rid = out["ipe_evaluation"], out["source_run"]["source_run_id"]
    again = client.post(f"{RUNS}/{rid}/evaluate-ipe", headers=H("actor-audit"), json={}).json()
    assert (again["overall_result"], again["checks"], again["reason_codes"]) == \
        (ev["overall_result"], ev["checks"], ev["reason_codes"])


# ------------------------------------------------------------------------------------------ seeded behaviour
def test_seeded_full_policy_runs(client, world):
    """The seed's first run supplies a matching checksum: VERIFIED. Its second omits it and reports 42 against 40
    unique records: FAILED on the count, and the missing checksum is now reported as a source limitation too."""
    from app.db import AdminSession
    from app.models import IPEEvaluation, SourceRun
    with AdminSession() as db:
        rows = db.execute(select(SourceRun, IPEEvaluation).join(IPEEvaluation, IPEEvaluation.source_run_id ==
                                                                 SourceRun.source_run_id)
                          .where(SourceRun.ipe_policy_version_id == world["full"],
                                 SourceRun.consistency_boundary["snapshot_token"].as_string().like("snap-2026-%"))
                          .order_by(SourceRun.record_seq)).all()
    seeded = [(e.overall_result, e.reason_codes) for _, e in rows]
    assert seeded[:2] == [("IPE_VERIFIED", []), ("IPE_FAILED", ["IPE_COUNT_MISMATCH", "IPE_SOURCE_LIMITATION"])], seeded
