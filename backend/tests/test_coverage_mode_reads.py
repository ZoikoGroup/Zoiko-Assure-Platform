"""GLS-REQ-018: "Content coverage mode MUST be visible wherever monitoring-only content could otherwise be mistaken for
encoded applicability support." (ZA-GLS-001 §13; coverage_mode codes ENCODED / MONITORING_ONLY / NOT_COVERED / RETIRED,
codes.DIMENSIONS["coverage_mode"]; ZA-API-001 §17 "Every content response carries `coverage_mode`".)

The obligation register (GET /obligations) and the applicability candidates (GET /applicability/determinations: the
current determination revisions, PROPOSED candidates among them, ZA-APP-001 "ObligationCandidate / PROPOSED
determination") named the definition each row rests on but not its coverage mode, so a row of a definition that is now
MONITORING_ONLY, NOT_COVERED or RETIRED read exactly like encoded support. Both now carry the definition's stored
coverage_mode: the register in its `definition` object (as the dossier's `definition` already does), the candidate row
as `coverage_mode`. Read as stored, never derived; null, like the key, when the definition cannot be found.

Source: ObligationDefinition.coverage_mode, the value the obligation dossier (definition.coverage_mode), the evaluation's
regulatory_provenance and the catalogue already show for the same definition, and one of the two values binding
applicability requires to be ENCODED (applicability.resolve_rule). Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from conftest import H, add_principal, attest_pins

TAG = secrets.token_hex(3)
TA, TB = f"tenant-cmr-a-{TAG}", f"tenant-cmr-b-{TAG}"
CCO_A, CCO_B = f"cmr-cco-a-{TAG}", f"cmr-cco-b-{TAG}"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
INSTR = f"CMR-{TAG.upper()}-REG"
F = f"cmr{TAG}.flag"
K1, K2 = f"CMR_{TAG.upper()}_ONE", f"CMR_{TAG.upper()}_TWO"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
DET_EXTRAS = {"subject", "obligation_definition", "obligation_title", "missing_references", "coverage_mode"}
W: dict = {}


def _iso(d: datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------------------------------------ fixture
def _publish(client, key: str, requirement: dict, src: dict) -> str:
    """ObligationDefinition `key` (ENCODED) whose rule is EQ(F, True); returns its ID."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=key, title=f"Coverage {key}", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in requirement["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        odef = o.obligation_definition_id
    t, p = f"cmr{secrets.token_hex(3)}", requirement["provisions"][0]
    ast = {"node_type": "PREDICATE", "node_id": f"{t}_p", "operator": "EQ", "source_mappings": [f"sm_{t}_p"],
           "args": [{"node_type": "FACT_REF", "node_id": f"{t}_pf", "fact": F},
                    {"node_type": "CONST", "node_id": f"{t}_pc", "type": "BOOLEAN", "value": True}]}
    maps = [{"source_mapping_id": f"sm_{t}_p", "requirement_version_id": requirement["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": src["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}]

    def vec(vid, cls, value, expected):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
                "facts": {F: value}, "expected_outcome": expected}
    body = {"obligation_definition_id": odef, "authoring_mode": "AST", "valid_from": "2024-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps, "ast": ast,
            "golden_vectors": [vec("P", "POSITIVE", True, "APPLIES"), vec("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                               vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")]}
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    did = r.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"cmr-{secrets.token_hex(4)}", "changelog": "coverage mode reads"})
    assert r.status_code == 200, r.text
    return odef


def _subject(tenant: str) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    n = secrets.token_hex(4)
    sid, eid = f"s-cmr-{n}", f"e-cmr-{n}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=tenant, legal_name=f"CMR {n} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"CMR {n} Ltd"))
        db.commit()
    return sid


def _applies(client, sid: str, cco: str, odefs: list[str], adopt: bool) -> dict:
    """`sid` holds F = True; each definition evaluates APPLIES (a PROPOSED candidate), adopted when `adopt`."""
    r = client.post(f"/api/subjects/{sid}/facts", headers=H(cco), json={
        "fact_key": F, "value": True, "valid_from": _iso(NOW - timedelta(days=400)), "change_kind": "CREATE"})
    assert r.status_code == 200, r.text
    out = {}
    for odef in odefs:
        ev = client.post("/api/applicability/evaluations", headers=H(cco),
                         json={"subject_id": sid, "obligation_definition_id": odef}).json()
        assert ev["outcome"] == "APPLIES" and ev["current_determination"]["state"] == "PROPOSED", ev
        out[odef] = ev["evaluation_id"]
        if adopt:
            r = client.post(f"/api/applicability/determinations/{ev['current_determination']['lineage_id']}/attest",
                            headers=H(cco), json={"decision": "ADOPT", "authority_basis": "Board delegation", **attest_pins(
                                client, H(cco), ev["current_determination"]["lineage_id"])})
            assert r.status_code == 200, r.text
    return out


@pytest.fixture(scope="module")
def world(client):
    """Organisations A and B (a CCO each); two ENCODED definitions D1, D2 under one ENCODED instrument, each EQ(F, True).
    A: subject `cand` with a PROPOSED candidate per definition, subject `reg` with both adopted (two register rows).
    B: subject `other` with D1 adopted."""
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, Tenant
    with AdminSession() as db:
        for t in (TA, TB):
            db.add(Tenant(tenant_id=t, legal_name=f"{t} Group", contracting_region="EU"))
        db.add(FactDefinition(key=F, label=f"label {F}", data_type="BOOLEAN", subject_type="LEGAL_ENTITY",
                              sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED"))
        for aid, tenant in ((CCO_A, TA), (CCO_B, TB)):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=["CCO"])
        db.add(Instrument(identifier=INSTR, title="Coverage Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Coverage Act",
        "locator": f"OJ L {TAG}/cmr", "instrument_identifier": INSTR, "raw_text": "Entities shall keep a register."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": INSTR, "requirement_key": f"CMR-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code in (200, 201), rv.text
    assert client.post(f"/api/catalog/requirements/{rv.json()['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    d1, d2 = (_publish(client, k, rv.json(), src.json()) for k in (K1, K2))
    W.update(client=client, d1=d1, d2=d2, cand=_subject(TA), reg=_subject(TA), other=_subject(TB))
    W["cand_evals"] = _applies(client, W["cand"], CCO_A, [d1, d2], adopt=False)
    _applies(client, W["reg"], CCO_A, [d1, d2], adopt=True)
    _applies(client, W["other"], CCO_B, [d1], adopt=True)
    return True


# ------------------------------------------------------------------------------------------------ helpers
def _set_coverage(odef: str, mode: str) -> None:
    from app.db import AdminSession
    from app.models import ObligationDefinition
    with AdminSession() as db:
        db.execute(update(ObligationDefinition).where(ObligationDefinition.obligation_definition_id == odef)
                   .values(coverage_mode=mode))
        db.commit()


def _stored(odef: str) -> str:
    from app.db import AdminSession
    from app.models import ObligationDefinition
    with AdminSession() as db:
        return db.get(ObligationDefinition, odef).coverage_mode


@pytest.fixture
def d1_coverage(world):
    """D1's coverage mode, set by the test and restored to ENCODED afterwards."""
    yield lambda mode: _set_coverage(W["d1"], mode)
    _set_coverage(W["d1"], "ENCODED")


def _get(path: str, actor: str = CCO_A):
    r = W["client"].get(path, headers=H(actor))
    assert r.status_code == 200, r.text
    return r.json()


def _register(sid: str, actor: str = CCO_A) -> dict:
    return {o["obligation_definition_id"]: o for o in _get("/api/obligations", actor) if o["subject_id"] == sid}


def _candidates(sid: str, actor: str = CCO_A) -> dict:
    return {d["obligation_definition_id"]: d for d in _get("/api/applicability/determinations", actor)
            if d["subject_id"] == sid}


# ------------------------------------------------------------------------------------------------ the two reads
def test_the_register_shows_each_definitions_stored_coverage_mode(world, d1_coverage):
    from app import codes
    for mode in sorted(codes.DIMENSIONS["coverage_mode"]):
        d1_coverage(mode)
        rows = _register(W["reg"])
        assert rows[W["d1"]]["definition"] == {"key": K1, "title": f"Coverage {K1}", "schedule_kind": "CONTINUOUS",
                                               "coverage_mode": mode} and _stored(W["d1"]) == mode
        assert rows[W["d2"]]["definition"]["coverage_mode"] == "ENCODED" == _stored(W["d2"])  # distinct, unchanged


def test_candidates_show_each_definitions_stored_coverage_mode(world, d1_coverage):
    from app import codes
    for mode in sorted(codes.DIMENSIONS["coverage_mode"]):
        d1_coverage(mode)
        rows = _candidates(W["cand"])
        assert {k: rows[W["d1"]][k] for k in ("state", "outcome", "obligation_definition", "coverage_mode")} == {
            "state": "PROPOSED", "outcome": "APPLIES", "obligation_definition": K1, "coverage_mode": mode}
        assert _stored(W["d1"]) == mode
        assert rows[W["d2"]]["coverage_mode"] == "ENCODED" == _stored(W["d2"])


def test_every_read_of_one_definition_shows_the_same_stored_mode(world, d1_coverage):
    """Register, dossier, candidates, the evaluation (single and the subject-filtered list) and the catalogue agree;
    the instrument's own coverage mode is a separate value and is not what these rows show."""
    d1_coverage("MONITORING_ONLY")
    reg = _register(W["reg"])[W["d1"]]
    dossier = _get(f"/api/obligations/{reg['lineage_id']}")
    ev = _get(f"/api/applicability/evaluations/{W['cand_evals'][W['d1']]}")
    listed = [e for e in _get(f"/api/applicability/evaluations?subject_id={W['cand']}")
              if e["obligation_definition_id"] == W["d1"]]
    catalogue = _get(f"/api/catalog/obligation-definitions/{W['d1']}", AUTHOR)
    assert listed and {e["subject_id"] for e in _get(f"/api/applicability/evaluations?subject_id={W['cand']}")} == {
        W["cand"]}
    seen = [reg["definition"]["coverage_mode"], dossier["definition"]["coverage_mode"],
            _candidates(W["cand"])[W["d1"]]["coverage_mode"],
            ev["regulatory_provenance"]["obligation_definition"]["coverage_mode"],
            *[e["regulatory_provenance"]["obligation_definition"]["coverage_mode"] for e in listed],
            catalogue["coverage_mode"]]
    assert seen == ["MONITORING_ONLY"] * len(seen) and _stored(W["d1"]) == "MONITORING_ONLY"
    [inst] = [i for i in _get("/api/catalog/instruments", AUTHOR) if i["identifier"] == INSTR]
    assert inst["coverage_mode"] == "ENCODED"


def test_the_field_is_additive_and_order_is_unchanged(world):
    """Existing keys and values stay as they were; the register and the candidates keep their record order."""
    from app.models import ApplicabilityDetermination, ObligationInstance
    register = _get("/api/obligations")
    assert [(o["record_from_seq"], o["revision_id"]) for o in register] == sorted(
        (o["record_from_seq"], o["revision_id"]) for o in register)
    cols = {c.key for c in ObligationInstance.__table__.columns}
    for o in register:
        assert set(o) == cols | {"definition", "subject", "latest_snapshot", "current_assurance", "open_exceptions"}
        assert set(o["definition"]) in ({"key", "title", "schedule_kind", "coverage_mode"},
                                        {"obligation_definition_id", "key", "title", "schedule_kind", "coverage_mode",
                                         "missing"})
    dets = _get("/api/applicability/determinations")
    assert [(d["record_from_seq"], d["revision_id"]) for d in dets] == sorted(
        (d["record_from_seq"], d["revision_id"]) for d in dets)
    assert all(set(d) == {c.key for c in ApplicabilityDetermination.__table__.columns} | DET_EXTRAS for d in dets)
    assert "coverage_mode" not in {c.key for c in ApplicabilityDetermination.__table__.columns}  # no shadowed column


def test_a_row_whose_definition_cannot_be_found_shows_no_coverage_mode(world):
    """No foreign key covers the reference: the row is still listed, the definition's fields are null and the coverage
    mode with them; nothing is substituted. Built in a transaction that is rolled back."""
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination, ObligationInstance, Tenant
    from app.platform import next_record_seq
    from app.routers.applicability import determinations
    from app.routers.assurance import obligations
    t, gone, at = f"tenant-cmr-x-{TAG}", f"cmr-{TAG}-no-such-definition", NOW - timedelta(days=1)
    with AdminSession() as db:
        try:
            db.add(Tenant(tenant_id=t, legal_name=f"{t} Group", contracting_region="EU"))
            db.flush()
            db.add(ApplicabilityDetermination(lineage_id=f"{t}-l", tenant_id=t, subject_id=f"{t}-s",
                                              obligation_definition_id=gone, evaluation_id=f"{t}-e", outcome="APPLIES",
                                              state="PROPOSED", valid_from=at, record_from_seq=next_record_seq(db),
                                              actor_id="probe"))
            db.add(ObligationInstance(revision_id=f"{t}-r", lineage_id=f"{t}-o", tenant_id=t, entity_id=f"{t}-en",
                                      subject_id=f"{t}-s", obligation_definition_id=gone,
                                      determination_revision_id=f"{t}-d", attestation_id=f"{t}-a",
                                      owner_actor_id="probe", valid_from=at, lifecycle="ADOPTED",
                                      record_from_seq=next_record_seq(db)))
            db.flush()
            ctx = SimpleNamespace(db=db, tenant=t)
            [det] = determinations(ctx=ctx)
            assert (det["obligation_definition"], det["obligation_title"], det["coverage_mode"],
                    det["missing_references"]) == (None, None, None, ["subject_id", "obligation_definition_id"])
            [obl] = obligations(ctx=ctx)
            assert obl["definition"] == {"obligation_definition_id": gone, "key": None, "title": None,
                                         "schedule_kind": None, "coverage_mode": None, "missing": True}
        finally:
            db.rollback()


# ------------------------------------------------------------------------------------------------ isolation, access
def test_another_organisation_sees_neither_the_rows_nor_their_coverage(world, d1_coverage):
    d1_coverage("RETIRED")
    a_lineages = {o["lineage_id"] for o in _get("/api/obligations")}
    b_register = _get("/api/obligations", CCO_B)
    assert {o["subject_id"] for o in b_register} == {W["other"]} and not a_lineages & {o["lineage_id"] for o in b_register}
    assert [o["definition"]["coverage_mode"] for o in b_register] == ["RETIRED"]  # B's own row, the shared definition
    assert {d["subject_id"] for d in _get("/api/applicability/determinations", CCO_B)} == {W["other"]}
    assert W["other"] not in {o["subject_id"] for o in _get("/api/obligations")}
    reg = _register(W["reg"])[W["d1"]]
    r = W["client"].get(f"/api/obligations/{reg['lineage_id']}", headers=H(CCO_B))
    assert r.status_code == 404 and "coverage_mode" not in r.text, r.text


def test_a_caller_without_dossier_access_gets_no_coverage_data(world):
    lineage = _register(W["reg"])[W["d1"]]["lineage_id"]
    for path in ("/api/obligations", "/api/applicability/determinations", f"/api/obligations/{lineage}"):
        r = W["client"].get(path, headers=H(AUTHOR))  # content staff: no tenant dossier access
        assert r.status_code == 403 and "coverage_mode" not in r.text and "ENCODED" not in r.text, (path, r.text)
        r = W["client"].get(path)  # no credentials
        assert r.status_code == 401 and "coverage_mode" not in r.text, (path, r.text)
