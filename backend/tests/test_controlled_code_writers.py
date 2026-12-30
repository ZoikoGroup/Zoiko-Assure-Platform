"""GLS-REQ-001 at the core state writers: "Every controlled state stored or emitted by Assure MUST use a code defined in an
approved dictionary version" (ZA-GLS-001 §13; §10 "Database and event payloads store machine codes"; dictionary
codes.DIMENSIONS, version codes.DICTIONARY_VERSION "ZA-GLS-001:1.0", the only version there is).

codes.assert_code existed but guarded one core writer (the determination revision); every other controlled state of the
regulatory core was stored as its writer computed or received it. Several writers relied on a check somewhere else (a
request schema, a transition table), so a direct or internal call stored whatever it was given: test_results.
record_test_run never looked at the result itself (only the router's Literal did), and an ORM writer could store an
obligation lifecycle the dictionary does not have (a fixture stored WITHDRAWN). Each core controlled attribute now has a
validator on its model (models._controlled): the exact value assigned goes through codes.assert_code before anything
can be flushed, for every writer, so an undeclared code raises its ValueError and nothing is stored. No value is
normalised or replaced; request-level refusals (422/409) are unchanged and still come first.

Covered (field -> dimension): INVENTORY below. Not covered here: other modules' states (assurance snapshots, evidence,
IPE; connectors already assert their codes) and stored statuses the dictionary does not define (no code to check).
Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect, select

from conftest import H, add_principal
from test_authorization import db_fingerprint

SEED = "tenant-zoiko-group"  # the synthetic Customer Zero the seed writes through these same writers
INVENTORY = {  # (model, attribute) -> ZA-GLS-001 dimension
    ("ContentRelease", "status"): "content_lifecycle",
    ("RegulatorySource", "lifecycle"): "content_lifecycle",
    ("Instrument", "coverage_mode"): "coverage_mode",
    ("RequirementVersion", "lifecycle"): "content_lifecycle",
    ("Provision", "lifecycle"): "content_lifecycle",
    ("ObligationDefinition", "coverage_mode"): "coverage_mode",
    ("RuleVersion", "status"): "content_lifecycle",
    ("RuleVersion", "coverage_mode"): "coverage_mode",
    ("ApplicabilityEvaluation", "outcome"): "applicability_outcome",
    ("ApplicabilityDetermination", "outcome"): "applicability_outcome",
    ("ApplicabilityDetermination", "state"): "determination_state",
    ("ObligationInstance", "lifecycle"): "obligation_lifecycle",
    ("TestRun", "result"): "test_result",
    ("ControlEvaluation", "state"): "control_operating_state",
    ("ExceptionRecord", "state"): "exception_workflow",
    ("Issue", "state"): "issue_workflow",
}
# GLS-REQ-008: reason codes, checked against codes.REASON_CODES (models._reason_coded; test_unknown_fact_reason_codes).
REASON_CODED = {("FactRequest", "reason_code")}


def _model(name):
    from app import models
    return getattr(models, name)


def _foreign_code(dim: str) -> str:
    """A code of another dimension that this one does not define (dimensions are not interchangeable)."""
    from app import codes
    return next(c for d in sorted(codes.DIMENSIONS) if d != dim for c in sorted(codes.DIMENSIONS[d])
                if c not in codes.DIMENSIONS[dim])


# ------------------------------------------------------------------------------------------------ assert_code
def test_assert_code_semantics_are_unchanged():
    """Exact, case-sensitive membership in one dimension of the one dictionary version; ValueError otherwise (an unknown
    dimension is a KeyError, a programming error). Nothing is trimmed or upper-cased."""
    from app import codes
    assert codes.DICTIONARY_VERSION == "ZA-GLS-001:1.0"
    assert codes.assert_code("issue_workflow", "OPEN") == "OPEN"
    for bad in ("open", "Open", " OPEN", "OPEN ", "NOT_A_CODE", "PROVEN", ""):
        with pytest.raises(ValueError) as e:
            codes.assert_code("issue_workflow", bad)
        assert str(e.value) == f"Undeclared issue_workflow code: {bad}"
    with pytest.raises(KeyError):
        codes.assert_code("no_such_dimension", "OPEN")


# ------------------------------------------------------------------------------------------------ the writers
def test_exactly_the_core_controlled_attributes_are_validated_and_their_defaults_are_codes():
    """Conformance: every inventoried attribute has the dictionary validator and no other attribute does but the
    reason-coded ones (free text and statuses the dictionary does not define are untouched); every dimension exists;
    every column default is a code."""
    from sqlalchemy.orm import configure_mappers

    from app import codes, models  # noqa: F401 - registers every model with Base before the registry is read
    from app.db import Base
    configure_mappers()  # validators are attached when the mappers are configured (lazily, on first use)
    found: dict[str, set] = {}
    for mapper in Base.registry.mappers:
        if mapper.validators:
            found[mapper.class_.__name__] = set(mapper.validators.keys())
    expected: dict[str, set] = {}
    for (model, field), dim in INVENTORY.items():
        expected.setdefault(model, set()).add(field)
        assert dim in codes.DIMENSIONS, dim
        col = inspect(_model(model)).columns[field]
        if col.default is not None and col.default.is_scalar:
            assert col.default.arg in codes.DIMENSIONS[dim], (model, field, col.default.arg)
    for model, field in REASON_CODED:
        expected.setdefault(model, set()).add(field)
        assert inspect(_model(model)).columns[field].default is None  # no implicit reason
    assert found == expected


@pytest.mark.parametrize("model, field", sorted(INVENTORY), ids=[f"{m}.{f}" for m, f in sorted(INVENTORY)])
def test_every_code_of_the_dimension_is_stored_as_written_and_nothing_else_is(model, field):
    """Directly at the writer boundary, for every covered attribute: each code of its dimension is accepted unchanged, in
    the constructor and on assignment; an unknown code, a lower-case or padded spelling, and another dimension's code are
    refused with assert_code's ValueError (naming only the dimension and the value), and the attribute keeps its value."""
    from app import codes
    dim, cls = INVENTORY[(model, field)], _model(model)
    for code in sorted(codes.DIMENSIONS[dim]):
        assert getattr(cls(**{field: code}), field) == code
    first = sorted(codes.DIMENSIONS[dim])[0]
    obj = cls(**{field: first})
    for bad in ("NOT_A_CODE", first.lower(), f" {first}", f"{first} ", _foreign_code(dim)):
        with pytest.raises(ValueError) as e:
            cls(**{field: bad})
        assert str(e.value) == f"Undeclared {dim} code: {bad}"
        with pytest.raises(ValueError):
            setattr(obj, field, bad)
        assert getattr(obj, field) == first  # refused, never replaced


def test_free_text_and_undictionaried_fields_are_unaffected():
    """Guard: free text on a covered model and stored statuses the dictionary does not define are written as before."""
    from app.models import DeterminationChallenge, FactRequest, Issue
    i = Issue(title="anything, in any case", issue_type="whatever_type", severity="odd", state="OPEN")
    assert (i.title, i.issue_type, i.severity) == ("anything, in any case", "whatever_type", "odd")
    assert FactRequest(status="IN_PROGRESS").status == "IN_PROGRESS"
    assert DeterminationChallenge(status="OPEN", disposition="free text").disposition == "free text"


# ------------------------------------------------------------------------------------------------ persistence
def test_a_stored_row_cannot_be_given_an_undeclared_code(client):
    """A persisted row (a seeded current obligation): an undeclared lifecycle is refused at the assignment, the row keeps
    its code and the database is unchanged."""
    from app.db import AdminSession
    from app.models import ObligationInstance
    before = db_fingerprint()
    with AdminSession() as db:
        obl = db.execute(select(ObligationInstance).where(
            ObligationInstance.tenant_id == SEED, ObligationInstance.record_to_seq.is_(None))
            .order_by(ObligationInstance.lineage_id)).scalars().first()
        prior = obl.lifecycle
        with pytest.raises(ValueError, match="^Undeclared obligation_lifecycle code: WITHDRAWN$"):
            obl.lifecycle = "WITHDRAWN"
        assert obl.lifecycle == prior and obl not in db.dirty
        db.commit()
    assert db_fingerprint() == before


def test_an_internal_test_run_write_past_the_request_schema_is_refused(client):
    """test_results.record_test_run never checked the result (the router's Literal did), so a direct or internal call
    stored "PASSED". The write is refused and nothing is stored; the same call with PASS is recorded."""
    from app.db import AdminSession
    from app.engines import test_results
    from app.models import Actor, ControlTestPolicy, TestDefinition
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        td = db.execute(select(TestDefinition.test_definition_id).where(TestDefinition.tenant_id == SEED)
                        .join(ControlTestPolicy, ControlTestPolicy.policy_version_id == TestDefinition.policy_version_id)
                        .order_by(TestDefinition.test_definition_id)).scalars().first()
    body = {"test_definition_id": td, "occurred_at": now, "window_from": now - timedelta(days=1), "window_to": now,
            "result": "PASSED", "source_system": "gls probe", "external_status": None, "evidence_ids": [],
            "source_run_id": None, "detail": None}
    before = db_fingerprint()
    with AdminSession() as db:
        with pytest.raises(ValueError, match="^Undeclared test_result code: PASSED$"):
            test_results.record_test_run(db, tenant_id=SEED, actor=db.get(Actor, "actor-owner"), body=body,
                                         idempotency_key=None)
        db.rollback()
    assert db_fingerprint() == before
    with AdminSession() as db:
        run, _ = test_results.record_test_run(db, tenant_id=SEED, actor=db.get(Actor, "actor-owner"),
                                              body={**body, "result": "PASS"}, idempotency_key=None)
        assert run.result == "PASS"
        db.rollback()
    assert db_fingerprint() == before


def test_an_issue_transition_past_its_flow_table_is_refused(client, monkeypatch):
    """The issue writer takes its target from ISSUE_FLOW; were that table (or a caller) to allow a state the dictionary
    does not define, the write itself refuses it and nothing is stored."""
    from app.db import AdminSession
    from app.engines import governance
    from app.models import Actor, Issue
    monkeypatch.setitem(governance.ISSUE_FLOW, "OPEN", set(governance.ISSUE_FLOW["OPEN"]) | {"ESCALATED"})
    before = db_fingerprint()
    with AdminSession() as db:
        i = Issue(tenant_id=SEED, title="GLS probe", issue_type="PROBE", source_ref_type="PROBE",
                  source_ref_id=secrets.token_hex(8), dedupe_key=f"gls-{secrets.token_hex(8)}")
        db.add(i)
        db.flush()
        with pytest.raises(ValueError, match="^Undeclared issue_workflow code: ESCALATED$"):
            governance.transition_issue(db, tenant_id=SEED, actor_id="actor-owner", actor=db.get(Actor, "actor-owner"),
                                        issue_id=i.issue_id, to_state="ESCALATED")
        db.rollback()
    assert db_fingerprint() == before


def test_a_content_lifecycle_move_past_its_transition_table_is_refused(client, monkeypatch):
    """catalog.move takes its target from TRANSITIONS; an undeclared target is refused at the write, before the audit
    record, and nothing is stored."""
    from app.db import AdminSession
    from app.engines import catalog
    from app.models import Actor, RegulatorySource
    monkeypatch.setitem(catalog.TRANSITIONS, "PUBLISHED", catalog.TRANSITIONS["PUBLISHED"] | {"LIVE"})
    before = db_fingerprint()
    with AdminSession() as db:
        src = db.execute(select(RegulatorySource).where(RegulatorySource.lifecycle == "PUBLISHED")
                         .order_by(RegulatorySource.source_id)).scalars().first()
        with pytest.raises(ValueError, match="^Undeclared content_lifecycle code: LIVE$"):
            catalog.move(db, src, object_type="source", object_id=src.source_id, to="LIVE",
                         actor=db.get(Actor, "actor-content-analyst"), action="source.probe")
        assert src.lifecycle == "PUBLISHED"
        db.rollback()
    assert db_fingerprint() == before


def test_an_evaluation_outcome_outside_the_dictionary_is_never_recorded(client, monkeypatch):
    """Through the API: were the evaluator to return an outcome the dictionary does not define, the evaluation write
    refuses it inside the request and the app's existing ValueError handler answers it (422 {"detail": "Undeclared
    ... code: ..."}, unchanged convention); no evaluation, determination, event or sequence is stored."""
    from app.db import AdminSession
    from app.engines import rules
    from app.models import ObligationDefinition
    with AdminSession() as db:
        dora = db.execute(select(ObligationDefinition.obligation_definition_id).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalars().one()
    real = rules.evaluate
    monkeypatch.setattr(rules, "evaluate", lambda *a, **k: {**real(*a, **k), "outcome": "MAYBE"})
    before = db_fingerprint()
    r = client.post("/api/applicability/evaluations", headers=H("actor-cco"),
                    json={"subject_id": "subj-entity-eu", "obligation_definition_id": dora})
    assert (r.status_code, r.json()) == (422, {"detail": "Undeclared applicability_outcome code: MAYBE"}), r.text
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ request paths
@pytest.fixture(scope="module")
def org(client):
    """Two organisations of their own, each with a control owner; one open issue in the first."""
    from app.db import AdminSession
    from app.models import Issue, Tenant
    tag = secrets.token_hex(3)
    out = {"a": f"tenant-glsa-{tag}", "b": f"tenant-glsb-{tag}", "owner_a": f"gls-owner-a-{tag}",
           "owner_b": f"gls-owner-b-{tag}"}
    with AdminSession() as db:
        for t in ("a", "b"):
            db.add(Tenant(tenant_id=out[t], legal_name=f"GLS {t} Group", contracting_region="EU"))
            db.flush()
            add_principal(db, actor_id=out[f"owner_{t}"], tenant_id=out[t], actor_type="HUMAN",
                          display_name=f"GLS owner {t}", roles=["CONTROL_OWNER"])
        i = Issue(tenant_id=out["a"], title="GLS probe issue", issue_type="PROBE", source_ref_type="PROBE",
                  source_ref_id=secrets.token_hex(8), dedupe_key=f"gls-{tag}")
        db.add(i)
        db.commit()
        out["issue"] = i.issue_id
    return out


def test_client_supplied_codes_are_still_refused_at_the_request_with_the_same_errors(client, org):
    """Request validation runs first and answers as before (the writer check is the last line, not a new error shape):
    a test result outside the five is a 422 on `result`; an unknown coverage mode is the catalogue's 422; an issue
    target outside its flow is the governance 409. Authorization still precedes all of it."""
    now = datetime.now(timezone.utc)
    run = {"test_definition_id": "td-x", "occurred_at": now.isoformat(), "window_from": (now - timedelta(days=1)).isoformat(),
           "window_to": now.isoformat(), "result": "PASSED", "source_system": "probe"}
    r = client.post("/api/test-runs", headers=H("actor-owner"), json=run)
    assert r.status_code == 422 and any(e["loc"][-1] == "result" for e in r.json()["detail"]), r.text
    definition = {"key": f"GLS_{secrets.token_hex(3)}", "title": "Probe definition", "instrument_identifier": "EU-2022-2554",
                  "subject_type": "LEGAL_ENTITY", "coverage_mode": "PARTIAL",
                  "links": [{"requirement_version_id": "rv", "provision_id": "p"}]}
    r = client.post("/api/catalog/obligation-definitions", headers=H("actor-content-analyst"), json=definition)
    assert r.status_code == 422 and r.json()["detail"].startswith("coverage_mode must be one of"), r.text
    assert client.post("/api/catalog/obligation-definitions", headers=H("actor-cco"),
                       json=definition).status_code == 403  # a tenant's staff never reach content authoring
    before = db_fingerprint()
    r = client.post(f"/api/issues/{org['issue']}/transition", headers=H(org["owner_a"]), json={"state": "ESCALATED"})
    assert r.status_code == 409 and r.json()["detail"] == "Invalid transition OPEN -> ESCALATED", r.text
    assert db_fingerprint() == before


def test_another_organisation_still_cannot_reach_a_covered_record(client, org):
    """Isolation is unchanged: another organisation's principal cannot move this organisation's issue (404), whatever
    the target, valid or not, and nothing is written."""
    before = db_fingerprint()
    for target in ("TRIAGED", "ESCALATED"):
        r = client.post(f"/api/issues/{org['issue']}/transition", headers=H(org["owner_b"]), json={"state": target})
        assert r.status_code == 404, r.text
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ compatibility
def test_the_seed_wrote_only_dictionary_codes_through_the_same_writers(client):
    """The seed ran through these validators at session start; every covered value it stored for Customer Zero and its
    released content (and what it is anchored to) is a code of its dimension."""
    from app import codes
    from app.db import AdminSession
    from app.models import ContentRelease, Instrument, ObligationDefinition, RuleVersion
    checked = 0
    with AdminSession() as db:
        tenant_models = {m for (m, _), _ in INVENTORY.items()} & {
            "ApplicabilityEvaluation", "ApplicabilityDetermination", "ObligationInstance", "TestRun", "ControlEvaluation",
            "ExceptionRecord", "Issue"}
        for model in sorted(tenant_models):
            cls = _model(model)
            for row in db.execute(select(cls).where(cls.tenant_id == SEED)).scalars():
                for (m, field), dim in INVENTORY.items():
                    if m == model:
                        assert getattr(row, field) in codes.DIMENSIONS[dim], (model, field, getattr(row, field))
                        checked += 1
        releases = db.execute(select(ContentRelease).where(ContentRelease.label.like("CR-2026-%"))).scalars().all()
        assert len(releases) == 4
        for cr in releases:
            assert cr.status in codes.DIMENSIONS["content_lifecycle"]
            for ref in cr.manifest["rule_versions"]:
                rv = db.get(RuleVersion, ref["rule_version_id"])
                od = db.get(ObligationDefinition, rv.obligation_definition_id)
                inst = db.get(Instrument, od.instrument_id)
                assert rv.status in codes.DIMENSIONS["content_lifecycle"]
                assert {rv.coverage_mode, od.coverage_mode, inst.coverage_mode} <= set(codes.DIMENSIONS["coverage_mode"])
                checked += 4
    assert checked > 20, checked
