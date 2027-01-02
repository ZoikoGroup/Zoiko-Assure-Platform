"""Regulatory source rights, end to end (app/engines/source_rights.py; SQLite and PostgreSQL).

Controlling text: PRD FR-REG-005 "Source-rights metadata controls what text may be stored, displayed, transformed or
redistributed"; ZA-ARCH-001 §7 "Do not reproduce protected clauses without a licence; store references and Zoiko-authored
control language", "Record the reuse/licence basis per source"; ZA-DOM-001 §4.1 RightsRecord; ZA-RUL-001 §08 "rule may
retain locator/hash without reproducing copyrighted text", §15 a rights flag "blocks or constrains release"; ZA-API-001
§17 "Rights restrictions may expose reference/Zoiko-authored summary rather than copyrighted source text".

Defects corrected: extraction copied a REFERENCE_ONLY source's sentences into a requirement every organisation could read;
any spelling of the class but one ("reference_only") showed the text; the text of a REFERENCE_ONLY source was stored; a
release never asked about rights; the same material could be registered again with wider rights without a word.

Every protected text carries MARK, a word used nowhere else, so its absence can be checked in every table and answer.
"""
from __future__ import annotations

import hashlib
import io
import json
import secrets
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import test_regulatory_traceability as rt
from conftest import H, add_principal, attest_pins
from key_evidence_support import upload
from test_authorization import db_fingerprint
from test_regulatory_traceability import AUTHOR, LEGAL, PEER, RELEASE, VECTORS, _ast, _audit, _mappings, _row

TAG = secrets.token_hex(3).upper()
MARK = f"quillon{secrets.token_hex(3)}"
INSTR, TA, SUBJECT, A_CCO = f"SRG-{TAG}-REG", f"tenant-srg-{TAG}", f"subj-srg-{TAG}", f"srg-cco-{TAG}"
AUDITOR, OWNER = f"srg-aud-{TAG}", f"srg-own-{TAG}"
OFFICIAL, LICENSED, REFERENCE = "OFFICIAL_REUSE_PERMITTED", "LICENSED_INTERNAL", "REFERENCE_ONLY"
S1 = f"Every supplier shall keep the {MARK} ledger sealed until the annual inspection has closed."
S2 = f"The board must examine each {MARK} deviation within thirty calendar days of its discovery."
TEXT = f"{S1} {S2}"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def world(client):
    """An instrument and an organisation of this module's own."""
    from app.db import CELL_ID, AdminSession
    from app.models import Instrument, LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Source rights probe instrument", jurisdiction="EU",
                          authority="Probe Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=f"entity-{TA}", tenant_id=TA, legal_name=f"{TA} Bank AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=SUBJECT))
        db.add(Subject(subject_id=SUBJECT, tenant_id=TA, entity_id=f"entity-{TA}", subject_type="LEGAL_ENTITY",
                       display_name=f"{TA} Bank AG"))
        for actor, role in ((A_CCO, "CCO"), (AUDITOR, "INTERNAL_AUDIT"), (OWNER, "CONTROL_OWNER")):
            add_principal(db, actor_id=actor, tenant_id=TA, actor_type="HUMAN", display_name=actor, roles=[role])
        db.commit()


def _source(client, text, **extra):
    return rt._source(client, text, instrument=INSTR, **extra)


def _requirement(client, source_id, key, **extra):
    return rt._requirement(client, source_id, key, instrument=INSTR, **extra)


def _text() -> str:
    """The protected text, unlike any registered before (the same text again is another registration of one material)."""
    return f"{TEXT} Edition {next(_n)}."


def _src(client, rights, text=None, **extra) -> dict:
    r = _source(client, text or _text(), rights_class=rights, title="Protected standard (synthetic)", **extra)
    assert r.status_code == 200, r.text
    return r.json()


def _key() -> str:
    return f"SRG-{TAG}-{next(_n)}"


def _refused(r, code: str) -> dict:
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["error"] == code and MARK not in r.text, r.text
    return d


def _own(**changed) -> dict:
    return {"locator": "cl. 4.1", "duty_bearer": "SUPPLIER", "modality": "MUST", "action": "protect the register",
            "regulated_object": "inspection register", "timing": "until inspected",
            "normalized_meaning": "Keep the inspection register closed to changes before the yearly review.",
            "evidence_expectation": "Register extract", **changed}


def _database_text() -> str:
    from app.db import AdminSession, Base
    with AdminSession() as db:
        return "\n".join(repr(tuple(r)) for t in Base.metadata.sorted_tables for r in db.execute(select(t)))


# ------------------------------------------------------------------------------------------------ registration
@pytest.mark.parametrize("value", ["reference_only", "Reference_Only", "LICENSED", "PUBLIC_DOMAIN", "", None, 1])
def test_a_class_the_platform_does_not_know_is_refused(client, world, value):
    before = db_fingerprint()
    assert _source(client, _text(), rights_class=value).status_code == 422
    assert db_fingerprint() == before


def test_reference_only_text_is_fingerprinted_and_never_stored_or_returned(client, world):
    text = _text()
    s = _src(client, REFERENCE, text, rights_basis="Standards body terms, no reproduction")
    assert s["raw_text"] is None and s["fingerprint"] == hashlib.sha256(text.encode()).hexdigest()
    assert "phrase_digests" not in json.dumps(s) and MARK not in json.dumps(s)
    from app.models import RegulatorySource
    row = _row(RegulatorySource, s["source_id"])
    assert row.raw_text is None and row.rights_record["basis"] == "Standards body terms, no reproduction"
    assert (row.rights_record["store"], row.rights_record["class_stated"]) == (False, True)
    [a] = _audit("source.ingest", object_id=s["source_id"])
    assert "rights REFERENCE_ONLY, text not stored" in a.reason and MARK not in a.reason
    # The reference stays: who, what, where, and that the content was seen.
    shown = client.get(f"/api/catalog/sources/{s['source_id']}", headers=H(A_CCO)).json()
    for k in ("authority", "title", "locator", "fingerprint", "jurisdiction", "rights_class"):
        assert shown[k] == s[k] and shown[k]
    # The same text is still recognised as the same snapshot.
    again = _source(client, text, rights_class=REFERENCE, title="Protected standard (synthetic)", locator=s["locator"])
    assert _refused(again, "DUPLICATE_SOURCE_SNAPSHOT")["source_id"] == s["source_id"]


def test_a_class_nobody_stated_is_recorded_as_such(client, world):
    s = _source(client, "Free text of an official journal.").json()
    assert s["rights_class"] == OFFICIAL and s["rights_record"]["class_stated"] is False
    assert "(default, not stated)" in _audit("source.ingest", object_id=s["source_id"])[0].reason


def test_rights_are_never_widened_without_a_stated_basis(client, world):
    text, locator = _text(), f"STD {TAG}/widen"
    first = _src(client, REFERENCE, text, locator=locator)
    before = db_fingerprint()
    for rights, where in ((OFFICIAL, locator), (LICENSED, locator), (OFFICIAL, f"{locator}/elsewhere")):
        for t in ((text,) if where != locator else (_text(),)):  # the same source, or the same text named otherwise
            r = _source(client, t, rights_class=rights, locator=where)
            d = _refused(r, "SOURCE_RIGHTS_BASIS_REQUIRED")
            assert (d["source_id"], d["recorded_class"], d["requested_class"]) == (first["source_id"], REFERENCE, rights)
            assert "customer_display" in d["would_permit"] or rights == LICENSED
    assert db_fingerprint() == before
    s = _src(client, LICENSED, locator=locator, rights_basis="Licence agreement, probe")
    reason = _audit("source.ingest", object_id=s["source_id"])[0].reason
    assert f"wider than source {first['source_id']} (REFERENCE_ONLY)" in reason and "Licence agreement, probe" in reason
    # The earlier record keeps its class, and narrowing needs no basis.
    assert client.get(f"/api/catalog/sources/{first['source_id']}", headers=H(AUTHOR)).json()["rights_class"] == REFERENCE
    _src(client, REFERENCE, locator=locator)


# ------------------------------------------------------------------------------------------------ display
@pytest.mark.parametrize("rights, staff, organisation", [(OFFICIAL, True, True), (LICENSED, True, False),
                                                         (REFERENCE, False, False)])
def test_who_may_read_the_text(client, world, rights, staff, organisation):
    locator = f"STD {TAG}/display/{rights}"
    first, second = _src(client, rights, locator=locator), _src(client, rights, locator=locator)
    sid = second["source_id"]
    assert (second["raw_text"] is not None) is staff
    rv = _requirement(client, sid, _key(), provisions=[_own()], title="Register").json()["requirement_version_id"]
    for actor, allowed in ((AUTHOR, staff), (LEGAL, staff), (A_CCO, organisation), ("actor-ext-auditor", organisation)):
        listed = next(s for s in client.get("/api/catalog/sources", headers=H(actor)).json() if s["source_id"] == sid)
        views = [listed, client.get(f"/api/catalog/sources/{sid}", headers=H(actor)).json(),
                 client.get(f"/api/catalog/requirements/{rv}", headers=H(actor)).json()["source"]]
        for v in views:
            assert (v["raw_text"] is not None, "display_note" in v) == (allowed, not allowed), (actor, v)
            assert (MARK in json.dumps(v)) is allowed
            assert v["fingerprint"] == second["fingerprint"] and v["locator"] == locator  # the reference always stays
            assert "phrase_digests" not in json.dumps(v)
        diff = client.get(f"/api/catalog/sources/{sid}/diff", headers=H(actor)).json()
        assert (diff["text_diff"] is not None) is allowed and diff["source"]["text_displayable"] is allowed
        for path in ("versions", "trace"):
            assert MARK not in client.get(f"/api/catalog/sources/{sid}/{path}", headers=H(actor)).text
    assert first["source_id"] != sid


# ------------------------------------------------------------------------------------------------ extraction, authoring
@pytest.mark.parametrize("rights, status", [(OFFICIAL, 200), (LICENSED, 409), (REFERENCE, 409)])
def test_extraction_needs_the_right_to_copy_the_text(client, world, rights, status):
    s = _src(client, rights)
    before = db_fingerprint()
    r = client.post(f"/api/catalog/sources/{s['source_id']}/extract", headers=H(AUTHOR), json={
        "instrument_identifier": INSTR, "requirement_key": _key(), "requirement_title": "Register", "locator": "cl. 4",
        "valid_from": "2025-01-01"})
    assert r.status_code == status, r.text
    if status == 200:
        assert [MARK in p["normalized_meaning"] for p in r.json()["proposed_provisions"]] == [True, True]
    else:
        d = _refused(r, "SOURCE_RIGHTS_PROHIBIT_EXTRACTION")
        assert d["rights_class"] == rights and "customer_display" in d["not_permitted"] and db_fingerprint() == before


COPIES = {"a sentence": S1, "other case and punctuation": S1.upper().replace(" ", " - "),
          "the end of a sentence": S1.split(" shall ")[1], "inside a longer text": f"Note for the reader: {S2} End of note.",
          "over two lines": S2.replace(" within", "\n within")}


@pytest.mark.parametrize("rights", [LICENSED, REFERENCE])
@pytest.mark.parametrize("copy", COPIES)
def test_a_requirement_does_not_repeat_protected_wording(client, world, rights, copy):
    s = _src(client, rights)
    before = db_fingerprint()
    r = _requirement(client, s["source_id"], _key(), title="Register", provisions=[_own(normalized_meaning=COPIES[copy])])
    d = _refused(r, "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    assert d["problems"] == [{"source_id": s["source_id"], "fields": ["provisions[0].normalized_meaning"]}]
    assert db_fingerprint() == before


@pytest.mark.parametrize("field", ["title", "summary", "evidence_expectation", "action", "regulated_object"])
def test_every_text_field_of_a_requirement_is_checked(client, world, field):
    s = _src(client, REFERENCE)
    copied = S1[:115]
    body = {"title": "Register", "provisions": [_own()]}
    if field in ("title", "summary"):
        body[field] = copied
    else:
        body["provisions"] = [_own(**{field: copied})]
    _refused(_requirement(client, s["source_id"], _key(), **body), "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")


def test_own_words_with_a_reference_are_permitted_for_every_class_and_copies_only_for_official_text(client, world):
    for rights in (OFFICIAL, LICENSED, REFERENCE):
        s = _src(client, rights)
        r = _requirement(client, s["source_id"], _key(), title=s["title"], provisions=[_own()])
        assert r.status_code == 201, r.text
        assert r.json()["source_id"] == s["source_id"]
    s = _src(client, OFFICIAL)
    assert _requirement(client, s["source_id"], _key(), provisions=[_own(normalized_meaning=S1)]).status_code == 201


def test_an_edit_does_not_bring_protected_wording_in(client, world):
    s = _src(client, REFERENCE)
    p = _requirement(client, s["source_id"], _key(), title="Register", provisions=[_own()]).json()["provisions"][0]
    edit = {k: v for k, v in _own().items() if k != "locator"}
    before = db_fingerprint()
    for patch in ({"normalized_meaning": S2}, {"evidence_expectation": S1}, {"reason": S1}):
        _refused(client.put(f"/api/catalog/provisions/{p['provision_id']}", headers=H(AUTHOR), json={**edit, **patch}),
                 "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    assert db_fingerprint() == before
    ok = client.put(f"/api/catalog/provisions/{p['provision_id']}", headers=H(AUTHOR), json={**edit, "timing": "yearly"})
    assert ok.status_code == 200 and ok.json()["timing"] == "yearly"


# ------------------------------------------------------------------------------------------------ release, organisation, package
@pytest.fixture(scope="module")
def chain(client, world):
    """A REFERENCE_ONLY source, a verified requirement in Zoiko's own words, and a definition linking it."""
    s = _src(client, REFERENCE)
    rv = _requirement(client, s["source_id"], _key(), title="Inspection register",
                      provisions=[_own(), _own(locator="cl. 4.2", action="review deviations")]).json()
    assert client.post(f"/api/catalog/requirements/{rv['requirement_version_id']}/verify", headers=H(LEGAL)).status_code == 200
    links = [{"requirement_version_id": rv["requirement_version_id"], "provision_id": p["provision_id"]}
             for p in rv["provisions"]]
    body = {"key": f"SRG_{TAG}_REGISTER", "title": "Protect the inspection register", "instrument_identifier": INSTR,
            "subject_type": "LEGAL_ENTITY", "links": links,
            "satisfaction_template": {"node_type": "CONTROL", "node_id": "n0", "control_key": "C_ICT_INCIDENT_PROCESS",
                                      "rationale": "The register is kept by this process."}}
    before = db_fingerprint()
    _refused(client.post("/api/catalog/obligation-definitions", headers=H(AUTHOR), json={**body, "title": S1}),
             "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    assert db_fingerprint() == before
    o = client.post("/api/catalog/obligation-definitions", headers=H(AUTHOR), json=body)
    assert o.status_code == 201, o.text
    return {"source": s, "rv": rv, "odef": o.json()["obligation_definition_id"]}


def _draft_body(chain, tag="srg") -> dict:
    return {"obligation_definition_id": chain["odef"], "authoring_mode": "AST", "ast": _ast(tag), "golden_vectors": VECTORS,
            "source_mappings": _mappings(tag, chain["rv"], chain["source"]), "valid_from": "2025-01-01",
            "change_class": "EXECUTABLE_OUTCOME"}


def test_a_draft_which_organisations_can_read_does_not_carry_protected_wording(client, chain):
    good = _draft_body(chain)
    mapping = {**good["source_mappings"][0], "reviewer_notes": {"quoted": [S1]}}
    vector = {**VECTORS[0], "description": S2}
    before = db_fingerprint()
    for patch, field in (({"source_mappings": [mapping, *good["source_mappings"][1:]]}, "source_mappings"),
                         ({"golden_vectors": [vector, *VECTORS[1:]]}, "golden_vectors"),
                         ({"ast": {**good["ast"], "label": S1}}, "ast")):
        d = _refused(client.post("/api/rules/drafts", headers=H(AUTHOR), json={**good, **patch}),
                     "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
        assert d["problems"][0]["fields"] == [field]
    assert db_fingerprint() == before
    made = client.post("/api/rules/drafts", headers=H(AUTHOR), json=good)
    assert made.status_code == 200, made.text
    before = db_fingerprint()
    _refused(client.put(f"/api/rules/drafts/{made.json()['draft_id']}", headers=H(AUTHOR),
                        json={**good, "golden_vectors": [vector, *VECTORS[1:]]}), "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    assert db_fingerprint() == before


def test_protected_wording_reaches_no_release_organisation_answer_package_or_table(client, chain):
    """The whole path: draft, publication, evaluation, adoption, dossier, snapshot, package. Permitted throughout, because
    the content is Zoiko's own; and MARK, present only in the protected text, is in no answer, package file or table that
    belongs to this source."""
    from app.db import AdminSession
    from app.models import ObligationDefinition
    did = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_draft_body(chain, "srgp")).json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    path, label = f"/api/rules/drafts/{did}/publish", f"srg-{TAG}"
    before = db_fingerprint()
    d = _refused(client.post(path, headers=H(RELEASE), json={"label": label, "changelog": f"Adds this duty: {S1}"}),
                 "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    assert d["problems"][0]["fields"] == ["changelog"] and db_fingerprint() == before
    published = client.post(path, headers=H(RELEASE), json={"label": label, "changelog": "Adds the inspection register duty."})
    assert published.status_code == 200, published.text
    release = published.json()["content_release"]
    [bound] = release["manifest"]["requirement_versions"]
    assert (bound["source_fingerprint"], bound["source_locator"]) == (chain["source"]["fingerprint"], chain["source"]["locator"])

    with AdminSession() as db:
        assert db.get(ObligationDefinition, chain["odef"]).title == "Protect the inspection register"
    now = datetime.now(timezone.utc)
    for key, value in (("entity.established_in_eu", True), ("entity.financial_entity_type", "CREDIT_INSTITUTION")):
        r = client.post(f"/api/subjects/{SUBJECT}/facts", headers=H(A_CCO), json={
            "fact_key": key, "value": value, "valid_from": (now - timedelta(days=60)).isoformat()})
        assert r.status_code == 200, r.text
    ev = client.post("/api/applicability/evaluations", headers=H(A_CCO),
                     json={"subject_id": SUBJECT, "obligation_definition_id": chain["odef"]}).json()
    assert ev["outcome"] == "APPLIES"
    lineage = ev["current_determination"]["lineage_id"]
    r = client.post(f"/api/applicability/determinations/{lineage}/attest", headers=H(A_CCO), json={
        "decision": "ADOPT", "authority_basis": "Board delegation", **attest_pins(client, H(A_CCO), lineage)})
    assert r.status_code == 200, r.text
    [obligation] = [o for o in client.get("/api/obligations", headers=H(A_CCO)).json()
                    if o["obligation_definition_id"] == chain["odef"]]
    period = {"period_from": (now - timedelta(days=5)).isoformat(), "period_to": (now + timedelta(days=5)).isoformat()}
    r = client.post(f"/api/obligations/{obligation['lineage_id']}/snapshots", headers=H(A_CCO), json=period)
    assert r.status_code == 200, r.text
    # A package names a checkpoint of the organisation's ledger, which its first captured item makes.
    assert upload(client, SimpleNamespace(owner=OWNER, entity=f"entity-{TA}"), b"register extract").status_code == 200
    r = client.post("/api/packages", headers=H(AUDITOR), json={
        "entity_id": f"entity-{TA}", **period, "obligation_lineage_ids": [obligation["lineage_id"]]})
    assert r.status_code == 200, r.text
    package = client.get(f"/api/packages/{r.json()['package_id']}/download", headers=H(AUDITOR))
    with zipfile.ZipFile(io.BytesIO(package.content)) as z:
        files = {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}

    sid, rv, odef = chain["source"]["source_id"], chain["rv"]["requirement_version_id"], chain["odef"]
    answers = {p: client.get(p, headers=H(a)) for a in (AUTHOR, A_CCO) for p in (
        f"/api/catalog/sources/{sid}", f"/api/catalog/sources/{sid}/trace", f"/api/catalog/requirements/{rv}",
        f"/api/catalog/requirements/{rv}/history", f"/api/catalog/requirements/{rv}/trace",
        f"/api/catalog/obligation-definitions/{odef}", f"/api/catalog/obligation-definitions/{odef}/trace",
        f"/api/catalog/releases/{release['content_release_id']}/verify", f"/api/rules/drafts/{did}",
        f"/api/rules/versions/{published.json()['rule_version']['rule_version_id']}")}
    answers["dossier"] = client.get(f"/api/obligations/{obligation['lineage_id']}", headers=H(A_CCO))
    answers["changelog"] = client.get("/api/catalog/releases", headers=H(A_CCO))
    for name, r in answers.items():
        assert r.status_code == 200 and MARK not in r.text and "phrase_digests" not in r.text, name
    assert not [n for n, body in files.items() if MARK in body]
    # The provenance is still there, for the organisation and for whoever receives the package.
    assert chain["source"]["fingerprint"] in answers["dossier"].text and chain["source"]["locator"] in answers["dossier"].text
    assert any(chain["source"]["fingerprint"] in body for body in files.values())
    assert [p["normalized_meaning"] for p in answers["dossier"].json()["provisions"]] == [_own()["normalized_meaning"]] * 2


def test_no_table_holds_text_that_may_not_be_stored(client, world):
    word = f"vellum{secrets.token_hex(4)}"
    s = _src(client, REFERENCE, f"Each operator shall present the {word} certificate before any vessel leaves the harbour.")
    assert word not in _database_text() and s["fingerprint"] in _database_text()


# ------------------------------------------------------------------------------------------------ records from before
@pytest.fixture
def legacy(client, world):
    """What the platform wrote before: a REFERENCE_ONLY source with its text, and a requirement repeating it."""
    from app.db import AdminSession
    from app.models import Provision, RegulatorySource
    s = _src(client, REFERENCE)
    rv = _requirement(client, s["source_id"], _key(), title="Register", provisions=[_own()]).json()
    pid = rv["provisions"][0]["provision_id"]
    with AdminSession() as db:
        src = db.get(RegulatorySource, s["source_id"])
        src.raw_text, src.fingerprint = TEXT, hashlib.sha256(TEXT.encode()).hexdigest()
        src.rights_record = {"class": REFERENCE, "store": True, "display": False, "derive": True, "model_use": False}
        p = db.get(Provision, pid)
        p.action, p.normalized_meaning = S1.split(" shall ")[1][:110], S1
        db.commit()
    return {"source_id": s["source_id"], "rv": rv["requirement_version_id"], "pid": pid}


def test_wording_copied_before_is_withheld_reported_and_goes_no_further(client, legacy):
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    rv, pid = legacy["rv"], legacy["pid"]
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalar_one()
        o = ObligationDefinition(key=f"SRG_{_key()}", title="Legacy", instrument_id=inst.instrument_id, provision_ids=[pid],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED")
        db.add(o)
        db.commit()
        odef = o.obligation_definition_id
    for actor in (AUTHOR, A_CCO):
        for path in (f"sources/{legacy['source_id']}", f"sources/{legacy['source_id']}/trace", f"requirements/{rv}",
                     f"requirements/{rv}/trace", f"requirements/{rv}/history", f"obligation-definitions/{odef}",
                     "instruments"):
            r = client.get(f"/api/catalog/{path}", headers=H(actor))
            assert r.status_code == 200 and MARK not in r.text, (actor, path)
        mine = next(d for d in client.get("/api/catalog/obligation-definitions", headers=H(actor)).json()
                    if d["obligation_definition_id"] == odef)
        [p] = mine["provisions"]
        assert p["normalized_meaning"] is None and p["action"] is None and "action, normalized_meaning" in p["display_note"]
        assert p["regulated_object"] == "inspection register" and p["locator"] == "cl. 4.1"
    _refused(client.post(f"/api/catalog/requirements/{rv}/verify", headers=H(LEGAL)), "SOURCE_RIGHTS_PROHIBIT_REPRODUCTION")
    issues = client.get("/api/catalog/traceability/validation", headers=H(LEGAL)).json()["issues"]
    assert {i["code"] for i in issues if i.get("source_id") == legacy["source_id"]} >= {
        "SOURCE_TEXT_STORED_WITHOUT_RIGHT", "CONTENT_REPRODUCES_RESTRICTED_SOURCE"}
    # Encoded in Zoiko's own words, it is usable again, and the edit's trail does not repeat what it replaced.
    edit = {k: v for k, v in _own().items() if k != "locator"}
    r = client.put(f"/api/catalog/provisions/{pid}", headers=H(AUTHOR), json=edit)
    assert r.status_code == 200 and r.json()["normalized_meaning"] == edit["normalized_meaning"]
    [a] = _audit("provision.revise", object_id=pid)
    assert MARK not in a.reason and "[withheld under source rights]" in a.reason
    assert client.post(f"/api/catalog/requirements/{rv}/verify", headers=H(LEGAL)).status_code == 200


def test_a_release_refuses_verified_content_that_repeats_protected_wording(client, legacy):
    """Verified before verification asked: the release gate is the last one (ZA-RUL-001 §15)."""
    from fastapi import HTTPException
    from app.db import AdminSession
    from app.engines import catalog
    from app.models import ObligationDefinition, Provision, RegulatorySource, RequirementVersion
    with AdminSession() as db:
        rv = db.get(RequirementVersion, legacy["rv"])
        rv.lifecycle = db.get(Provision, legacy["pid"]).lifecycle = "VERIFIED"
        odef = ObligationDefinition(key="unsaved", title="Legacy", instrument_id=rv.instrument_id,
                                    provision_ids=[legacy["pid"]], subject_type="LEGAL_ENTITY")
        with db.no_autoflush:
            def codes_now():
                with pytest.raises(HTTPException) as e:
                    catalog.release_binding(db, odef)
                assert e.value.status_code == 409 and MARK not in str(e.value.detail)
                return [p["code"] for p in e.value.detail["problems"]]
            assert codes_now() == ["CONTENT_REPRODUCES_RESTRICTED_SOURCE"]
            src = db.get(RegulatorySource, legacy["source_id"])
            src.rights_class = "reference_only"
            assert codes_now() == ["SOURCE_RIGHTS_PROHIBIT_RELEASE"]
            src.rights_class, src.rights_record = OFFICIAL, {}
            assert [b["source_id"] for b in catalog.release_binding(db, odef)] == [legacy["source_id"]]
        db.rollback()


def test_a_rule_bound_to_the_wrong_source_still_withholds_the_wording_of_the_right_one(client, legacy, monkeypatch):
    """A rule's trace reads the rights of the source its provisions come from, not of the one its release names."""
    from app.db import AdminSession
    from app.engines import catalog
    from app.models import RuleVersion
    other = _src(client, OFFICIAL)["source_id"]
    with AdminSession() as db:
        rule = db.execute(select(RuleVersion).order_by(RuleVersion.rule_version_id).limit(1)).scalar_one()
        for named in (legacy["source_id"], other, None):
            monkeypatch.setattr(catalog, "release_bound_requirements", lambda *a, named=named, **k: [
                {"requirement_version_id": legacy["rv"], "source_id": named, "provision_ids": [legacy["pid"]]}])
            [r] = catalog.trace_rule_version(db, rule)["requirements"]
            [p] = r["provisions"]
            assert p["provision_id"] == legacy["pid"] and MARK not in json.dumps(p, default=str), named
            assert p["action"] is None and "withheld" in p["display_note"], named


def test_an_edit_recorded_before_with_the_prior_wording_is_withheld_in_the_history(client, legacy):
    from app.db import AdminSession
    from app.platform import audit, next_record_seq
    from app.models import Actor
    with AdminSession() as db:
        audit(db, action="provision.revise", object_type="Provision", object_id=legacy["pid"], actor=db.get(Actor, AUTHOR),
              new="REVIEW_REQUIRED", record_seq=next_record_seq(db), reason=json.dumps({"prior": {"normalized_meaning": S1}}))
        db.commit()
    r = client.get(f"/api/catalog/requirements/{legacy['rv']}/history", headers=H(AUTHOR))
    assert MARK not in r.text and "Text withheld under rights record" in r.text


def test_a_stored_class_nobody_knows_permits_nothing_and_is_not_changed(client, world):
    from app.db import AdminSession
    from app.models import RegulatorySource
    s = _src(client, OFFICIAL)
    with AdminSession() as db:
        db.get(RegulatorySource, s["source_id"]).rights_class = "reference_only"
        db.commit()
    for actor in (AUTHOR, A_CCO):
        shown = client.get(f"/api/catalog/sources/{s['source_id']}", headers=H(actor)).json()
        assert shown["raw_text"] is None and shown["rights_class"] == "reference_only" and not any(shown["permissions"].values())
    _refused(_requirement(client, s["source_id"], _key(), provisions=[_own()]), "SOURCE_RIGHTS_PROHIBIT_DERIVATION")
    issues = client.get("/api/catalog/traceability/validation", headers=H(LEGAL)).json()["issues"]
    assert "SOURCE_RIGHTS_CLASS_UNKNOWN" in {i["code"] for i in issues if i.get("source_id") == s["source_id"]}


# ------------------------------------------------------------------------------------------------ the rules themselves
def test_a_record_narrows_its_class_and_never_widens_it():
    from app.engines import source_rights as sr
    assert all(sr.permissions(SimpleNamespace(rights_class=OFFICIAL, rights_record={})).values())
    for op in sr.OPERATIONS:
        held = sr.permissions(SimpleNamespace(rights_class=OFFICIAL, rights_record={op: False}))
        assert held[op] is False and held["derive" if op != "derive" else "store"] is True
    assert sr.permits(SimpleNamespace(rights_class=OFFICIAL, rights_record={"display": False}), "customer_display") is False
    everything = dict.fromkeys(sr.OPERATIONS, True)
    assert sr.permissions(SimpleNamespace(rights_class=REFERENCE, rights_record=everything)) == sr.CLASSES[REFERENCE]
    assert not any(sr.permissions(SimpleNamespace(rights_class="ANY", rights_record=everything)).values())
    assert all(sr.permits(SimpleNamespace(rights_class=OFFICIAL, rights_record=r), "store") for r in (None, [], "x"))


def test_what_counts_as_repeating_the_source():
    from app.engines import source_rights as sr
    words = [f"w{i}" for i in range(400)]
    phrases = sr.phrase_digests(" ".join(words))
    run = 2 * sr.PHRASE_WORDS - 1
    assert all(sr.reproduces(" ".join(words[i:i + run]), phrases) for i in range(len(words) - run))
    phrases = sr.phrase_digests(TEXT)
    for sentence in (S1, S2):
        assert sr.reproduces(sentence, phrases) and sr.reproduces(f"As written: {sentence.lower()}", phrases)
    for free in ("keep the ledger sealed", "Suppliers protect the ledger until the yearly inspection is over and done.", "",
                 None, 7):
        assert not sr.reproduces(free, phrases)
