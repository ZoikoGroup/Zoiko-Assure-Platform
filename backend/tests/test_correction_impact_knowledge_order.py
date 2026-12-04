"""Correction impact report: which evaluation is a subject's prior and corrected conclusion
(engines/corrections.py tenant_impact, _newest_knowledge; GET /api/catalog/releases/{id}/impact).

Controlling text: ZA-TIM-001 §01 perspectives (CURRENT: "known_at = latest committed record watermark"; AS_KNOWN_THEN:
"using only knowledge available at K"), TIM-REQ-006 (a historical query names its record cutoff); WF-TIM-03 Correction
Impact Review (materiality: "Which current/adopted customer conclusions may change"); ZA-API-001 §17 (tenant-authorized
impact summary). The ordering is the established one of engines/applicability.latest_evaluation, already used by the
determination, the fact-change and rule-publication impacts and the dashboard: the highest record cutoff, then the highest
record_seq.

Pinned here:
  * a subject's prior and corrected outcomes come from the evaluation made with the newest knowledge known at the
    report's record sequence, never from an evaluation requested later at an earlier record cutoff (what Assure knew
    then), so outcome_changed, material_change and the material-change count describe current conclusions;
  * at equal knowledge the later-recorded evaluation counts, exactly as latest_evaluation chooses;
  * a historical report counts only what was recorded by its record sequence;
  * the confirmed evaluations are still listed in record order, and each organisation sees only its own subjects.

Every organisation, instrument, requirement, definition and release here is this module's own.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal, attest_pins

TAG = secrets.token_hex(3).upper()
INSTR = f"CIK-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
ORGS = {k: (f"tenant-cik{k.lower()}-{TAG.lower()}", f"subj-cik{k.lower()}-{TAG.lower()}", f"cik{k.lower()}-cco-{TAG.lower()}")
        for k in ("A", "B", "C")}
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
NOW = datetime.now(timezone.utc)
FACTS_FROM = (NOW - timedelta(days=30)).isoformat()
S: dict = {}


# ------------------------------------------------------------------------------------------------------------ helpers
def _ast(tag: str, entity_type: str) -> dict:
    def pred(nid, fact, typ, value, sm):
        return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [sm],
                "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{tag}_root", "source_mappings": [f"sm_{tag}_root"], "children": [
        pred(f"{tag}_1", EU, "BOOLEAN", True, f"sm_{tag}_1"), pred(f"{tag}_2", KIND, "ENUM", entity_type, f"sm_{tag}_2")]}


def _vectors(entity_type: str) -> list[dict]:
    return [{"vector_id": "CIK-POS", "vector_class": "POSITIVE", "description": "in scope", "effective_at": "2025-06-01",
             "facts": {EU: True, KIND: entity_type}, "expected_outcome": "APPLIES"},
            {"vector_id": "CIK-NEG", "vector_class": "NEGATIVE", "description": "outside the EU", "effective_at": "2025-06-01",
             "facts": {EU: False, KIND: entity_type}, "expected_outcome": "DOES_NOT_APPLY"},
            {"vector_id": "CIK-UNK", "vector_class": "UNKNOWN", "description": "type unknown", "effective_at": "2025-06-01",
             "facts": {EU: True, KIND: {"unknown": "MISSING_REQUIRED_FACT"}}, "expected_outcome": "UNCERTAIN"}]


def _release(client, tag: str, change_class: str, entity_type: str, **extra) -> dict:
    """A rule for the module's definition taken through review and shadow, then published."""
    rv, src = S["rv"], S["source"]
    p0, p1 = rv["provisions"][0], rv["provisions"][1]
    m = lambda sid, p: {"source_mapping_id": sid, "requirement_version_id": rv["requirement_version_id"],  # noqa: E731
                        "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
                        "source_fingerprint": src["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(tag, entity_type),
        "golden_vectors": _vectors(entity_type), "valid_from": "2025-01-01", "change_class": change_class,
        "source_mappings": [m(f"sm_{tag}_root", p0), m(f"sm_{tag}_1", p0), m(f"sm_{tag}_2", p1)]})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"cik-{TAG}-{tag}", "changelog": tag, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _fact(client, org: str, key: str, value, **extra) -> None:
    _, sid, cco = ORGS[org]
    r = client.post(f"/api/subjects/{sid}/facts", headers=H(cco), json={"fact_key": key, "value": value,
                                                                         "valid_from": FACTS_FROM, **extra})
    assert r.status_code == 200, r.text


def _evaluate(client, org: str, **extra) -> dict:
    _, sid, cco = ORGS[org]
    r = client.post("/api/applicability/evaluations", headers=H(cco),
                    json={"subject_id": sid, "obligation_definition_id": S["odef"], **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _evaluations(org: str, rule_version_id: str | None = None) -> list:
    """The organisation's evaluations of the module's definition, in record order."""
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation as E
    tid, sid, _ = ORGS[org]
    with AdminSession() as db:
        q = select(E).where(E.tenant_id == tid, E.subject_id == sid, E.obligation_definition_id == S["odef"])
        if rule_version_id:
            q = q.where(E.rule_version_id == rule_version_id)
        rows = db.execute(q.order_by(E.record_seq, E.evaluation_id)).scalars().all()
        for r in rows:
            db.expunge(r)
        return rows


def _watermark() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _impact(client, org: str, **params) -> dict:
    r = client.get(f"/api/catalog/releases/{S['r2']['content_release_id']}/impact", headers=H(ORGS[org][2]), params=params)
    assert r.status_code == 200, r.text
    return r.json()["tenant_impact"]


def _subject(report: dict) -> dict:
    [s] = report["subjects"]
    return s


@pytest.fixture(scope="module")
def world(client):
    """Release r1 (credit institutions) and its correction r2 (payment institutions), and three organisations:
    A  corrected side: after r2, current knowledge says APPLIES under r2, but an evaluation requested later at r2's
       first, earlier record cutoff says DOES_NOT_APPLY;
    B  prior side: under r1 current knowledge says DOES_NOT_APPLY (no longer in the EU), but an evaluation requested
       later at the original cutoff says APPLIES;
    C  equal knowledge: two r2 evaluations at the same record cutoff, the later recorded one at a valid instant before
       the facts held (UNCERTAIN)."""
    from app.db import CELL_ID, AdminSession
    from app.models import Instrument, LegalEntity, ObligationDefinition, Subject, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Correction impact ordering probe instrument", jurisdiction="EU",
                          authority="Probe Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        for tid, sid, cco in ORGS.values():
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=f"entity-{tid}", tenant_id=tid, legal_name=f"{tid} Bank AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=f"entity-{tid}", subject_type="LEGAL_ENTITY",
                           display_name=f"{tid} Bank AG"))
            add_principal(db, actor_id=cco, tenant_id=tid, actor_type="HUMAN", display_name=cco, roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Probe Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
        "title": "Probe regulation (synthetic)", "locator": f"OJ L {TAG}/cik", "instrument_identifier": INSTR,
        "raw_text": "Financial entities shall maintain a register of ICT third-party arrangements and review it."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": INSTR, "requirement_key": f"CIK-{TAG}-REQ",
        "title": "Register of ICT third-party arrangements", "locator": "Art. 4", "valid_from": "2025-01-01",
        "provisions": [
            {"locator": "Art. 4(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "maintain a register",
             "regulated_object": "ICT third-party arrangements", "timing": "continuous",
             "normalized_meaning": "Maintain a register.", "evidence_expectation": "Register"},
            {"locator": "Art. 4(2)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "review the register",
             "regulated_object": "ICT third-party register", "timing": "annually",
             "normalized_meaning": "Review the register.", "evidence_expectation": "Review record"}]})
    assert rv.status_code in (200, 201), rv.text
    S["source"], S["rv"] = src.json(), rv.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"CIK_{TAG}_MAIN", title="Correction impact ordering probe",
                                 instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    r1 = _release(client, "r1", "EXECUTABLE_OUTCOME", "CREDIT_INSTITUTION")
    S["rv1"] = r1["rule_version"]["rule_version_id"]
    for org in ("A", "B", "C"):
        _fact(client, org, EU, True)
        _fact(client, org, KIND, "CREDIT_INSTITUTION")
        ev = _evaluate(client, org)
        assert (ev["outcome"], ev["rule_version_id"]) == ("APPLIES", S["rv1"]), ev
        S[f"{org}_r1_first"] = ev
    for org in ("A", "B"):
        _, _, cco = ORGS[org]
        lineage = S[f"{org}_r1_first"]["current_determination"]["lineage_id"]
        assert client.post(f"/api/applicability/determinations/{lineage}/attest", headers=H(cco),
                           json={"decision": "ADOPT", "authority_basis": "Board delegation",
                                 **attest_pins(client, H(cco), lineage)}).status_code == 200
    # B: no longer established in the EU (current knowledge under r1: DOES_NOT_APPLY), then what was known at the first
    # evaluation's cutoff is asked again, recorded later (APPLIES).
    _fact(client, "B", EU, False, change_kind="CORRECTION", reason="Re-domiciled outside the EU.")
    b_now = _evaluations("B", S["rv1"])[-1]
    assert b_now.outcome == "DOES_NOT_APPLY" and b_now.record_cutoff_seq > S["B_r1_first"]["record_cutoff_seq"]
    b_then = _evaluate(client, "B", record_cutoff_seq=S["B_r1_first"]["record_cutoff_seq"])
    assert b_then["outcome"] == "APPLIES"
    S["B_prior_newest"], S["B_prior_then"] = b_now.evaluation_id, b_then["evaluation_id"]
    # The correction: r2 applies to payment institutions.
    r2 = _release(client, "r2", "CORRECTION", "PAYMENT_INSTITUTION",
                  correction_reason="Article 4 applies to payment institutions, not credit institutions.")
    S["r2"], S["rv2"] = r2["content_release"], r2["rule_version"]["rule_version_id"]
    # A: re-evaluated with r2 at publication (DOES_NOT_APPLY at cutoff K1); then the entity type is corrected
    # (APPLIES under r2 at a later cutoff K2); then what was known at K1 is asked again, recorded last.
    [a_k1] = _evaluations("A", S["rv2"])
    assert a_k1.outcome == "DOES_NOT_APPLY"
    S["A_k1_seq"] = a_k1.record_seq
    _fact(client, "A", KIND, "PAYMENT_INSTITUTION", change_kind="CORRECTION", reason="Licensed as a payment institution.")
    a_k2 = _evaluations("A", S["rv2"])[-1]
    assert a_k2.outcome == "APPLIES" and a_k2.record_cutoff_seq > a_k1.record_cutoff_seq
    S["A_newest"], S["A_k2_seq"] = a_k2.evaluation_id, a_k2.record_seq
    a_then = _evaluate(client, "A", record_cutoff_seq=a_k1.record_cutoff_seq)
    assert a_then["outcome"] == "DOES_NOT_APPLY"
    S["A_then"] = a_then["evaluation_id"]
    # C: two evaluations at one record cutoff; the later recorded one at a valid instant before the facts held.
    k = _watermark()
    c_now = _evaluate(client, "C", record_cutoff_seq=k)
    c_past = _evaluate(client, "C", record_cutoff_seq=k, effective_at=(NOW - timedelta(days=60)).isoformat())
    assert (c_now["outcome"], c_past["outcome"]) == ("DOES_NOT_APPLY", "UNCERTAIN")
    S["C_now"], S["C_past"] = c_now["evaluation_id"], c_past["evaluation_id"]
    return True


# ------------------------------------------------------------------------------------------------------------- tests
def test_the_corrected_outcome_is_the_newest_knowledge_not_the_latest_recorded_evaluation(client, world):
    t = _impact(client, "A")
    s = _subject(t)
    assert s["corrected_evaluation_id"] == S["A_newest"] != S["A_then"]
    assert (s["prior_outcome"], s["corrected_outcome"], s["outcome_changed"]) == ("APPLIES", "APPLIES", False)
    [det] = t["confirmed"]["determinations"]
    assert (det["state"], det["outcome"], det["material_change"]) == ("ADOPTED", "APPLIES", False)
    assert t["counts"]["material_changes"] == 0


def test_the_prior_outcome_is_the_newest_knowledge_too(client, world):
    s = _subject(_impact(client, "B"))
    assert s["prior_evaluation_id"] == S["B_prior_newest"] != S["B_prior_then"]
    assert (s["prior_outcome"], s["corrected_outcome"], s["outcome_changed"]) == (
        "DOES_NOT_APPLY", "DOES_NOT_APPLY", False)


def test_at_equal_knowledge_the_later_recorded_evaluation_counts_as_latest_evaluation_chooses(client, world):
    from app.db import AdminSession
    from app.engines.applicability import latest_evaluation
    tid, sid, _ = ORGS["C"]
    s = _subject(_impact(client, "C"))
    assert (s["corrected_evaluation_id"], s["corrected_outcome"]) == (S["C_past"], "UNCERTAIN")
    with AdminSession() as db:
        assert latest_evaluation(db, tid, sid, S["odef"]).evaluation_id == S["C_past"]


def test_a_historical_report_counts_only_what_was_recorded_by_its_record_sequence(client, world):
    at_k1 = _subject(_impact(client, "A", as_of_record_seq=S["A_k1_seq"]))
    assert (at_k1["corrected_evaluation_id"], at_k1["corrected_outcome"], at_k1["outcome_changed"]) == (
        _evaluations("A", S["rv2"])[0].evaluation_id, "DOES_NOT_APPLY", True)
    at_k2 = _subject(_impact(client, "A", as_of_record_seq=S["A_k2_seq"]))
    assert (at_k2["corrected_evaluation_id"], at_k2["corrected_outcome"]) == (S["A_newest"], "APPLIES")
    # Asking again later, after an earlier-cutoff evaluation was recorded, gives the same answer.
    assert _subject(_impact(client, "A")) == at_k2
    assert _impact(client, "A", as_of_record_seq=_watermark()) == _impact(client, "A")


def test_every_reported_outcome_is_the_evaluation_with_the_newest_knowledge(client, world):
    """Oracle: for every organisation, the prior and corrected evaluations are, among that rule's evaluations recorded
    by the report's sequence, the highest record cutoff then the highest record_seq; the current corrected one is also
    the one engines/applicability.latest_evaluation returns."""
    from app.db import AdminSession
    from app.engines.applicability import latest_evaluation
    newest = lambda evs: max(evs, key=lambda e: (e.record_cutoff_seq, e.record_seq)).evaluation_id  # noqa: E731
    for org in ("A", "B", "C"):
        tid, sid, _ = ORGS[org]
        s = _subject(_impact(client, org))
        assert s["prior_evaluation_id"] == newest(_evaluations(org, S["rv1"])), org
        assert s["corrected_evaluation_id"] == newest(_evaluations(org, S["rv2"])), org
        with AdminSession() as db:
            assert s["corrected_evaluation_id"] == latest_evaluation(db, tid, sid, S["odef"]).evaluation_id, org


def test_the_confirmed_evaluations_are_still_listed_in_record_order(client, world):
    for org in ("A", "B", "C"):
        listed = [e["evaluation_id"] for e in _impact(client, org)["confirmed"]["evaluations"]]
        assert listed == [e.evaluation_id for e in _evaluations(org, S["rv1"])], org
    assert S["B_prior_then"] in [e["evaluation_id"] for e in _impact(client, "B")["confirmed"]["evaluations"]]


def test_each_organisation_sees_only_its_own_subjects(client, world):
    for org in ("A", "B", "C"):
        t = _impact(client, org)
        assert [s["subject_id"] for s in t["subjects"]] == [ORGS[org][1]], org
        assert {e["subject_id"] for e in t["confirmed"]["evaluations"]} == {ORGS[org][1]}, org
