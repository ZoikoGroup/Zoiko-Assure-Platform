"""An extraction that proposes nothing (POST /catalog/sources/{id}/extract; engines/catalog.py create_version).

Controlling text: ZA-DOM-001 §13 "RequirementVersion 1:N atomic provisions" (applied by verify, REQUIREMENT_HAS_NO_PROVISIONS,
and by POST /requirements, which requires a provision); ZA-GLS-001 §04 AI_EXTRACTED "AI produced structured proposed
provisions/requirements", REVIEW_REQUIRED "Human review is required before release eligibility"; ZA-API-001 status
semantics, 422 "Well-formed request violates domain semantic preconditions". Decision of the project head (2026-12-01):
an extraction that proposes no provision is refused (422 REQUIREMENT_HAS_NO_PROVISIONS) and writes nothing.

Pinned here:
  * a source text with no modal sentence (empty, or blank fragments only) creates no requirement version, leaves the
    source lifecycle as it was, and writes nothing: no audit row, no outbox event, no record sequence;
  * after such a refusal the source and the requirement identity stay usable;
  * valid and mixed texts are proposed exactly as before (one proposal per modal sentence, non-modal sentences ignored);
    a modal sentence with no action after the verb is still proposed for human review (what counts as unusable is not
    defined, so it is not treated as empty);
  * extraction failures write nothing, and the existing refusals keep their precedence;
  * catalogue extraction stays a Zoiko platform function.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import func, select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint

AUTHOR, LEGAL = "actor-content-analyst", "actor-content-legal"
TAG = secrets.token_hex(3).upper()
INSTR = f"EWP-{TAG}-REG"
TENANT, ORG_CCO = f"tenant-ewp-{TAG.lower()}", f"ewp-cco-{TAG.lower()}"
NO_PROPOSAL = {"no modal sentence": "This annex describes the scope of the regulation. See Article 5.",
               "punctuation and spaces only": " ;  .  ;  . ",
               "headings only": "Annex I.\n\nDefinitions.\n\nScope."}
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Empty extraction probe instrument", jurisdiction="EU",
                          authority="Probe Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=ORG_CCO, tenant_id=TENANT, actor_type="HUMAN", display_name=ORG_CCO, roles=["CCO"])
        db.commit()
    return True


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Row locks of a PostgreSQL transaction. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _source(client, raw_text: str, *, classified: bool = True) -> str:
    body = {"authority": "Probe Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
            "title": "Probe regulation (synthetic)", "locator": f"OJ L {TAG}/{next(_n)}", "raw_text": raw_text}
    if classified:
        body["instrument_identifier"] = INSTR
    r = client.post("/api/catalog/sources", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    return r.json()["source_id"]


def _extract(client, source_id: str, actor: str = AUTHOR, **over):
    body = {"instrument_identifier": INSTR, "requirement_key": f"EWP-{TAG}-{next(_n)}", "requirement_title": "Probe",
            "locator": "Art. 1", "valid_from": "2025-01-01", **over}
    return client.post(f"/api/catalog/sources/{source_id}/extract", headers=H(actor), json=body)


def _lifecycle(source_id: str) -> str:
    from app.db import AdminSession
    from app.models import RegulatorySource
    with AdminSession() as db:
        return db.get(RegulatorySource, source_id).lifecycle


def _counts() -> dict:
    from app.db import CELL_ID, AdminSession
    from app.models import AuditEvent, OutboxEvent, Provision, RecordSequence, RequirementVersion
    with AdminSession() as db:
        n = lambda m: db.execute(select(func.count()).select_from(m)).scalar()  # noqa: E731
        return {"versions": n(RequirementVersion), "provisions": n(Provision), "audit": n(AuditEvent),
                "outbox": n(OutboxEvent), "seq": db.get(RecordSequence, CELL_ID).current_seq}


def _delta(before: dict) -> dict:
    after = _counts()
    return {k: after[k] - before[k] for k in after}


def _refused(r, status: int, code: str) -> dict:
    assert r.status_code == status, r.text
    assert r.json()["detail"]["error"] == code, r.text
    return r.json()["detail"]


# ---------------------------------------------------------------------------------------------- no proposal at all
@pytest.mark.parametrize("raw_text", list(NO_PROPOSAL.values()), ids=list(NO_PROPOSAL))
def test_an_extraction_proposing_nothing_is_refused_and_writes_nothing(client, world, raw_text):
    sid = _source(client, raw_text)
    assert _lifecycle(sid) == "CLASSIFIED"
    before = db_fingerprint()
    detail = _refused(_extract(client, sid), 422, "REQUIREMENT_HAS_NO_PROVISIONS")
    assert detail["source_id"] == sid
    assert db_fingerprint() == before  # no version, no provision, no audit row, no outbox event, no record sequence
    assert _lifecycle(sid) == "CLASSIFIED"  # nothing was proposed, so nothing awaits review


def test_after_a_refusal_the_source_and_the_requirement_identity_stay_usable(client, world):
    sid = _source(client, NO_PROPOSAL["no modal sentence"])
    key = f"EWP-{TAG}-REUSE"
    _refused(_extract(client, sid, requirement_key=key, locator="Annex I"), 422, "REQUIREMENT_HAS_NO_PROVISIONS")
    # The same identity (source, locator, date) is not blocked by a record of the refused extraction.
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": sid, "instrument_identifier": INSTR, "requirement_key": key, "title": "Scope",
        "locator": "Annex I", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Annex I(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "apply the scope",
             "regulated_object": "scope", "timing": "continuous", "normalized_meaning": "Apply the scope.",
             "evidence_expectation": "Scope record"}]})
    assert r.status_code in (200, 201), r.text
    assert _lifecycle(sid) == "REVIEW_REQUIRED"  # now content was proposed from it


# ---------------------------------------------------------------------------------------------------- unchanged paths
def test_valid_text_is_proposed_and_recorded_as_before(client, world):
    sid = _source(client, "Entities shall keep a register. Entities must review it annually.")
    before = _counts()
    r = _extract(client, sid)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["requirement_version"]["lifecycle"] == "REVIEW_REQUIRED"
    assert [(p["locator"], p["normalized_meaning"], p["lifecycle"]) for p in out["proposed_provisions"]] == [
        ("Art. 1(1)", "Entities shall keep a register.", "AI_EXTRACTED"),
        ("Art. 1(2)", "Entities must review it annually.", "AI_EXTRACTED")]
    assert _lifecycle(sid) == "REVIEW_REQUIRED"
    assert _delta(before) == {"versions": 1, "provisions": 2, "audit": 2, "outbox": 1, "seq": 1}
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        [ev] = db.execute(select(OutboxEvent).where(
            OutboxEvent.aggregate_id == out["requirement_version"]["requirement_version_id"])).scalars().all()
        assert (ev.event_type, ev.payload["proposals"]) == ("regulatory.extraction_proposed", 2)


def test_only_the_modal_sentences_of_a_mixed_text_are_proposed(client, world):
    sid = _source(client, "This annex describes the scope. Entities shall keep a register. See Article 5.")
    before = _counts()
    r = _extract(client, sid)
    assert r.status_code == 200, r.text
    assert [p["normalized_meaning"] for p in r.json()["proposed_provisions"]] == ["Entities shall keep a register."]
    assert _delta(before) == {"versions": 1, "provisions": 1, "audit": 2, "outbox": 1, "seq": 1}


def test_a_modal_sentence_without_an_action_is_still_a_proposal_for_human_review(client, world):
    sid = _source(client, "Entities shall.")
    r = _extract(client, sid)
    assert r.status_code == 200, r.text
    [p] = r.json()["proposed_provisions"]
    assert (p["normalized_meaning"], p["lifecycle"]) == ("Entities shall.", "AI_EXTRACTED")
    v = client.post(f"/api/catalog/requirements/{r.json()['requirement_version']['requirement_version_id']}/verify",
                    headers=H(LEGAL))
    _refused(v, 409, "PROVISIONS_NOT_REVIEWED")  # a reviewer must still encode it before anything is verified


def test_manual_authoring_without_provisions_is_still_refused_by_its_request(client, world):
    sid = _source(client, "Entities shall keep a register.")
    before = db_fingerprint()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": sid, "instrument_identifier": INSTR, "requirement_key": f"EWP-{TAG}-MANUAL", "title": "Empty",
        "locator": "Art. 2", "valid_from": "2025-01-01", "provisions": []})
    assert r.status_code == 422, r.text
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------- failures and precedence
def test_extraction_failures_write_nothing(client, world):
    sid = _source(client, "Entities shall keep a register.")
    unclassified = _source(client, "Entities shall keep a register.", classified=False)
    before = db_fingerprint()
    r = client.post("/api/catalog/sources/no-such-source/extract", headers=H(AUTHOR), json={
        "instrument_identifier": INSTR, "requirement_key": f"EWP-{TAG}-X", "requirement_title": "Probe",
        "locator": "Art. 1", "valid_from": "2025-01-01"})
    assert (r.status_code, r.json()["detail"]) == (404, "source not found")
    r = _extract(client, sid, instrument_identifier="NO-SUCH-INSTRUMENT")
    assert (r.status_code, r.json()["detail"]) == (404, "instrument not found")
    r = client.post(f"/api/catalog/sources/{sid}/extract", headers=H(AUTHOR), json={"locator": "Art. 1"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)  # request validation, before the extractor
    _refused(_extract(client, unclassified), 409, "SOURCE_NOT_CLASSIFIED")
    assert db_fingerprint() == before
    assert (_lifecycle(sid), _lifecycle(unclassified)) == ("CLASSIFIED", "INGESTED")


def test_the_existing_refusals_keep_their_precedence_over_an_empty_proposal_set(client, world):
    # An unclassified source is refused as such, whatever its text yields.
    _refused(_extract(client, _source(client, NO_PROPOSAL["no modal sentence"], classified=False)), 409,
             "SOURCE_NOT_CLASSIFIED")
    # An identity already recorded is refused as a duplicate, whatever the text yields.
    sid = _source(client, NO_PROPOSAL["no modal sentence"])
    key = f"EWP-{TAG}-DUP"
    assert client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": sid, "instrument_identifier": INSTR, "requirement_key": key, "title": "Scope", "locator": "Art. 9",
        "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 9(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "apply",
             "regulated_object": "scope", "timing": None, "normalized_meaning": "Apply the scope.",
             "evidence_expectation": None}]}).status_code in (200, 201)
    before = db_fingerprint()
    _refused(_extract(client, sid, requirement_key=key, locator="Art. 9"), 409, "DUPLICATE_REQUIREMENT_VERSION")
    assert db_fingerprint() == before


# --------------------------------------------------------------------------------------------- isolation, atomicity
def test_organisation_principals_cannot_extract(client, world):
    sid = _source(client, "Entities shall keep a register.")
    before = db_fingerprint()
    assert _extract(client, sid, actor=ORG_CCO).status_code == 403
    assert db_fingerprint() == before  # the denial audit row is excluded by db_fingerprint; every other write counted
    assert _lifecycle(sid) == "CLASSIFIED"


def test_a_refused_extraction_leaves_no_transaction_or_row_lock_behind(client, world, pg):
    """The refusal comes after the extraction locked the source and the instrument (lock_source, lock_instrument): its
    transaction is rolled back and both rows are free at once."""
    from app.db import AdminSession
    sid = _source(client, NO_PROPOSAL["punctuation and spaces only"])
    _refused(_extract(client, sid), 422, "REQUIREMENT_HAS_NO_PROVISIONS")
    with AdminSession() as db:
        db.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert db.execute(text("SELECT source_id FROM catalog_source_record WHERE source_id = :s FOR UPDATE NOWAIT"),
                          {"s": sid}).scalar() == sid
        assert db.execute(text("SELECT identifier FROM catalog_regulatory_instrument WHERE identifier = :i "
                               "FOR UPDATE NOWAIT"),
                          {"i": INSTR}).scalar() == INSTR
        db.rollback()
    assert _lifecycle(sid) == "CLASSIFIED"
