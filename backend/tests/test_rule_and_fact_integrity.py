"""Rule authorship, rule validity, fact expiry, replay and review issues (ASR-03: findings E8 to E11 of 29 December 2026).

Controlling text:
  * E8, who wrote the rule. ZA-RUL-001 §16 "Reviewer bypass: State machine requires distinct author/reviewer/release
    authorities ...; all transitions audit logged", §17 "PUT /rule-drafts/{id}: Each save creates auditable draft
    revision"; RUL-REQ-020 a missing required review fails closed.
  * E9, when the rule is in force. ZA-RUL-001 §14 TEMPORAL "Valid-from/transition/expiry rule change ...
    historical/forecast impact analysis mandatory", EDITORIAL_METADATA only without "executable/source interpretation
    change"; RUL-REQ-019, RUL-REQ-020, APP-REQ-013.
  * E10, how old a fact is. ZA-APP-001 §04 step 4 "Apply expiry/invalidation policy as of effective_at/record_cutoff.
    Expired values become unknown, not false"; ZA-TIM-001 §05 a write splits what it overlaps and "surviving" slices keep
    their value; §02 recorded_at is the write's own time, never backdated.
  * What a replay runs on. ZA-TIM-001 §06 "Each ApplicabilityEvaluation stores exact RuleVersion, FactAssertion revision
    IDs (or explicit unknown reasons), effective_at, record cutoff and evaluator build. Replaying the stored frozen input
    bundle is the primary reproducibility path; historical lookup is a verification path"; "A later fact correction never
    mutates the inputs of an existing evaluation"; TIM-REQ-012, APP-REQ-003, ZA-APP-001 §14 determinism.
  * E11, one finding, one issue. ZA-WRK-001 §17 "Link to existing issue/workflow when exact control/scope/root cause
    already active"; APP-REQ-016 derived workflow creation is idempotent.

Defects corrected:
  * any content author could edit a colleague's draft; the edit was recorded nowhere, so the editor could peer-approve
    their own text and the signed release named only the draft's creator;
  * a release that changed only the period in which a rule is in force was exempt from the shadow impact under an
    editorial label, because the executable's hash does not cover the period;
  * a value recorded long ago counted as new once a write about another period had split it;
  * every re-evaluation of an adopted decision already under review raised another HIGH issue;
  * a decision recorded on a surviving slice before the expiry correction above was reported as not reproduced: the
    replay resolved its facts again under today's rule instead of running on the inputs it had frozen.
Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import copy
import secrets
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal, attest_pins
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
ENGINEER, ENGINEER_2 = f"rfi-engineer-{TAG}", f"rfi-engineer2-{TAG}"  # may write and peer-review
EVERYTHING = f"rfi-everything-{TAG}"                                  # holds every content role
TA, CCO = f"tenant-rfi-{TAG}", f"rfi-cco-{TAG}"
INSTR = f"RFI-{TAG.upper()}-REG"
FLAG, AGEING = f"rfi{TAG}.flag", f"rfi{TAG}.ageing"  # the second expires after EXPIRY
EXPIRY = timedelta(days=30)
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
S: dict = {}


# ------------------------------------------------------------------------------------------------ world
@pytest.fixture(scope="module", autouse=True)
def world(client):
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, Tenant
    with AdminSession() as db:
        for key, extra in ((FLAG, {}), (AGEING, {"expiry_days": EXPIRY.days})):
            db.add(FactDefinition(key=key, label=key, data_type="BOOLEAN", subject_type="LEGAL_ENTITY",
                                  sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED", **extra))
        db.add(Instrument(identifier=INSTR, title="Integrity instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name=CCO, roles=["CCO"])
        for actor, roles in ((ENGINEER, ["ENCODING_ENGINEER"]), (ENGINEER_2, ["ENCODING_ENGINEER"]),
                             (EVERYTHING, ["ENCODING_ENGINEER", "CONTENT_LEGAL_REVIEWER", "CONTENT_RELEASE_MANAGER"])):
            add_principal(db, actor_id=actor, tenant_id=None, actor_type="HUMAN", display_name=actor, roles=roles)
        db.commit()
    src = ok(client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Integrity Act",
        "locator": f"OJ L {TAG}/rfi", "instrument_identifier": INSTR, "raw_text": "Entities shall keep a ledger."}))
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RFI-{TAG}-REQ",
        "title": "Ledger requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep ledger",
             "regulated_object": "ledger", "timing": "continuous", "normalized_meaning": "Keep a ledger.",
             "evidence_expectation": "Ledger"}]})
    assert rv.status_code in (200, 201), rv.text
    S.update(source=src, requirement=rv.json())
    ok(client.post(f"/api/catalog/requirements/{S['requirement']['requirement_version_id']}/verify", headers=H(LEGAL)))


def ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def definition() -> str:
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RFI_{secrets.token_hex(4).upper()}", title="Integrity probe",
                                 instrument_id=inst.instrument_id, subject_type="LEGAL_ENTITY", coverage_mode="ENCODED",
                                 provision_ids=[p["provision_id"] for p in S["requirement"]["provisions"]],
                                 schedule_kind="CONTINUOUS", material=True)
        db.add(o)
        db.commit()
        return o.obligation_definition_id


def body(odef: str, *, fact: str = FLAG, value: bool = True, **fields) -> dict:
    """A draft that says APPLIES where ``fact`` equals ``value``."""
    tag, p = f"r{secrets.token_hex(3)}", S["requirement"]["provisions"][0]
    mapping = {"source_mapping_id": f"sm_{tag}", "requirement_version_id": S["requirement"]["requirement_version_id"],
               "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
               "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
    vectors = [{"vector_id": v, "vector_class": c, "description": v, "effective_at": "2026-06-01", "facts": {fact: given},
                "expected_outcome": outcome}
               for v, c, given, outcome in (("P", "POSITIVE", value, "APPLIES"), ("N", "NEGATIVE", not value, "DOES_NOT_APPLY"),
                                            ("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN"))]
    return {"obligation_definition_id": odef, "authoring_mode": "AST", "source_mappings": [mapping],
            "golden_vectors": vectors, "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME",
            "ast": {"node_type": "PREDICATE", "node_id": f"{tag}_p", "operator": "EQ", "source_mappings": [f"sm_{tag}"],
                    "args": [{"node_type": "FACT_REF", "node_id": f"{tag}_f", "fact": fact},
                             {"node_type": "CONST", "node_id": f"{tag}_c", "type": "BOOLEAN", "value": value}]}, **fields}


def drafted(client, author: str, content: dict | None = None) -> str:
    return ok(client.post("/api/rules/drafts", headers=H(author), json=content or body(definition())))["draft_id"]


def edited(client, editor: str, draft: str, **headers):
    """The editor replaces the rule by its opposite."""
    d = ok(client.get(f"/api/rules/drafts/{draft}", headers=H(AUTHOR)))
    value = not d["ast"]["args"][1]["value"]
    return client.put(f"/api/rules/drafts/{draft}", headers={**H(editor), **headers},
                      json=body(d["obligation_definition_id"], value=value))


def step(client, draft: str, name: str, actor: str):
    return client.post(f"/api/rules/drafts/{draft}/{name}", headers=H(actor))


def through(client, draft: str, *steps) -> str:
    for name, actor in steps or (("submit-review", AUTHOR), ("peer-approve", PEER), ("legal-approve", LEGAL)):
        ok(step(client, draft, name, actor))
    return draft


def publish(client, draft: str, actor: str = RELEASE):
    return client.post(f"/api/rules/drafts/{draft}/publish", headers=H(actor),
                       json={"label": f"rfi-{secrets.token_hex(4)}", "changelog": "integrity probe"})


def released(client, content: dict) -> dict:
    return ok(publish(client, through(client, drafted(client, AUTHOR, content), ("submit-review", AUTHOR),
                                      ("peer-approve", PEER), ("legal-approve", LEGAL), ("shadow", RELEASE))))


def refused(r, status: int, before) -> dict | str:
    assert r.status_code == status, r.text
    assert db_fingerprint() == before  # nothing written
    return r.json()["detail"]


def edits(draft: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [(e.actor_id, e.prior_state, e.new_state, e.tenant_id, e.reason) for e in db.execute(
            select(AuditEvent).where(AuditEvent.object_type == "RuleDraft", AuditEvent.object_id == draft,
                                     AuditEvent.action == "rule.draft_edit").order_by(AuditEvent.record_seq)).scalars()]


# ================================================================================================ E8: authorship
def test_who_edits_a_draft_cannot_approve_it(client):
    draft = drafted(client, AUTHOR)
    ok(edited(client, ENGINEER, draft))
    through(client, draft, ("submit-review", AUTHOR))
    before = db_fingerprint()
    assert "Separation of duties" in refused(step(client, draft, "peer-approve", ENGINEER), 403, before)
    ok(step(client, draft, "peer-approve", ENGINEER_2))  # somebody who wrote none of it


def test_the_release_names_everybody_who_wrote_the_rule(client):
    draft = drafted(client, AUTHOR)
    for editor in (ENGINEER_2, AUTHOR, ENGINEER, ENGINEER_2):
        ok(edited(client, editor, draft))
    through(client, draft, ("submit-review", AUTHOR), ("peer-approve", PEER), ("legal-approve", LEGAL), ("shadow", RELEASE))
    reviewers = ok(publish(client, draft))["content_release"]["manifest"]["reviewers"]
    assert reviewers == {"author": AUTHOR, "editors": [ENGINEER_2, ENGINEER], "peer": PEER, "legal": LEGAL}


def test_a_rule_nobody_else_edited_names_its_author_only(client):
    draft = drafted(client, AUTHOR)
    ok(edited(client, AUTHOR, draft))
    through(client, draft, ("submit-review", AUTHOR), ("peer-approve", PEER), ("legal-approve", LEGAL), ("shadow", RELEASE))
    assert ok(publish(client, draft))["content_release"]["manifest"]["reviewers"] == {
        "author": AUTHOR, "editors": [], "peer": PEER, "legal": LEGAL}


def test_the_author_whose_text_was_replaced_is_still_an_author(client):
    draft = drafted(client, ENGINEER)
    ok(edited(client, ENGINEER_2, draft))
    through(client, draft, ("submit-review", AUTHOR))
    for writer in (ENGINEER, ENGINEER_2):
        assert step(client, draft, "peer-approve", writer).status_code == 403
    ok(step(client, draft, "peer-approve", PEER))


def test_who_edits_a_draft_can_neither_give_legal_approval_nor_release_it(client):
    draft = drafted(client, AUTHOR)
    ok(edited(client, EVERYTHING, draft))
    through(client, draft, ("submit-review", AUTHOR), ("peer-approve", PEER))
    before = db_fingerprint()
    refused(step(client, draft, "legal-approve", EVERYTHING), 403, before)
    through(client, draft, ("legal-approve", LEGAL), ("shadow", RELEASE))
    before = db_fingerprint()
    refused(publish(client, draft, EVERYTHING), 403, before)
    ok(publish(client, draft))


def test_every_save_is_recorded_and_a_refused_one_is_not(client):
    draft = drafted(client, AUTHOR)
    assert edits(draft) == []
    ok(edited(client, ENGINEER, draft))
    through(client, draft, ("submit-review", AUTHOR))
    ok(edited(client, AUTHOR, draft))
    recorded = [(ENGINEER, "DRAFT", "DRAFT", None, "revision 2"), (AUTHOR, "IN_REVIEW", "DRAFT", None, "revision 3")]
    assert edits(draft) == recorded
    assert edited(client, ENGINEER, draft, **{"If-Match": '"stale"'}).status_code == 412
    assert client.put(f"/api/rules/drafts/{draft}", headers=H(ENGINEER), json=body("no-such-definition")).status_code == 404
    assert edits(draft) == recorded


@pytest.mark.parametrize("stage", ["peer-approve", "legal-approve", "publish"])
def test_a_draft_edited_before_edits_were_recorded_is_not_approved(client, stage):
    """Who wrote it cannot be known, so nobody can be shown to be independent of it (RUL-REQ-020)."""
    from app.db import AdminSession
    from app.models import RuleDraft
    draft = drafted(client, AUTHOR)
    through(client, draft, ("submit-review", AUTHOR))
    if stage != "peer-approve":
        through(client, draft, ("peer-approve", PEER))
    if stage == "publish":
        through(client, draft, ("legal-approve", LEGAL), ("shadow", RELEASE))
    with AdminSession() as db:
        db.get(RuleDraft, draft).revision += 1  # as an edit left it before this change
        db.commit()
    before = db_fingerprint()
    r = publish(client, draft) if stage == "publish" else step(client, draft, stage, PEER if stage == "peer-approve" else LEGAL)
    assert refused(r, 409, before)["error"] == "DRAFT_AUTHORSHIP_UNKNOWN"


# ================================================================================================ E9: valid period
WAIVED = ("EDITORIAL_METADATA", "SOURCE_MAPPING", "EXECUTABLE_NON_OUTCOME")
YEAR = {"valid_from": "2024-01-01", "valid_to": "2025-01-01"}


def same_rule(version: dict, change_class: str, **period) -> dict:
    return {"obligation_definition_id": version["obligation_definition_id"], "authoring_mode": "AST",
            "ast": copy.deepcopy(version["canonical_ast"]), "source_mappings": version["source_mappings"],
            "golden_vectors": version["golden_vectors"], "change_class": change_class, **period}


@pytest.mark.parametrize("change_class", WAIVED)
@pytest.mark.parametrize("period", [
    {"valid_from": "2024-01-01", "valid_to": None}, {"valid_from": "2024-01-01", "valid_to": "2026-01-01"},
    {"valid_from": "2023-01-01", "valid_to": "2025-01-01"}, {"valid_from": "2024-01-01", "valid_to": "2024-06-01"}],
    ids=["no end", "later end", "earlier start", "earlier end"])
def test_a_rule_in_force_at_other_times_needs_its_shadow_impact(client, change_class, period):
    v1 = released(client, body(definition(), **YEAR))["rule_version"]
    draft = through(client, drafted(client, AUTHOR, same_rule(v1, change_class, **period)))
    before = db_fingerprint()
    detail = refused(publish(client, draft), 409, before)
    assert "Shadow impact required before publication" in detail and "valid period" in detail
    ok(step(client, draft, "shadow", RELEASE))
    new = ok(publish(client, draft))
    assert new["rule_version"]["ast_hash"] == v1["ast_hash"] and new["content_release"]["shadow_summary"]


@pytest.mark.parametrize("change_class", WAIVED)
def test_the_same_rule_for_the_same_time_needs_none(client, change_class):
    v1 = released(client, body(definition(), **YEAR))["rule_version"]
    new = ok(publish(client, through(client, drafted(client, AUTHOR, same_rule(v1, change_class, **YEAR)))))
    assert new["rule_version"]["version"] == 2 and new["content_release"]["shadow_summary"] is None


# ================================================================================================ E10: expiry
def entity() -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid = f"s-{secrets.token_hex(6)}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"e{sid}", tenant_id=TA, legal_name=sid, country="DE", home_cell_id=CELL_ID, subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=f"e{sid}", subject_type="LEGAL_ENTITY", display_name=sid))
        db.commit()
    return sid


def says(client, sid: str, key: str, value, since: timedelta, until: timedelta | None = None, kind: str = "CREATE") -> list[dict]:
    now = NOW()
    return ok(client.post(f"/api/subjects/{sid}/facts", headers=H(CCO), json={
        "fact_key": key, "value": value, "valid_from": (now + since).isoformat(),
        "valid_to": None if until is None else (now + until).isoformat(), "change_kind": kind,
        "reason": None if kind == "CREATE" else "probe"}))["revisions"]


def recorded_ago(monkeypatch, age: timedelta):
    """The facts engine's clock, ``age`` behind: what is written meanwhile was recorded then."""
    from app.engines import facts

    class Then(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - age
    monkeypatch.setattr(facts, "datetime", Then)


def resolved(sid: str, key: str = AGEING, at: timedelta = timedelta(0), seq: int | None = None) -> tuple:
    from app.db import AdminSession
    from app.engines.facts import resolve_fact
    from app.models import FactDefinition, Subject
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == key)).scalars().one()
        r = resolve_fact(db, tenant_id=TA, subject=db.get(Subject, sid), fd=fd, effective_at=NOW() + at,
                         known_seq=watermark() if seq is None else seq, create_conflicts=False)
        return r.get("value"), r.get("reason")


def watermark() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def evaluate(client, sid: str, odef: str) -> dict:
    return ok(client.post("/api/applicability/evaluations", headers=H(CCO),
                          json={"subject_id": sid, "obligation_definition_id": odef}))


D = lambda n: timedelta(days=n)  # noqa: E731
EXPIRED = (None, "FACT_EXPIRED")


@pytest.fixture
def aged(client, monkeypatch) -> str:
    """An entity whose value was recorded 40 days ago, for the last 60 days and without an end: it expired 10 days ago."""
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(40))
        says(client, sid, AGEING, True, D(-60))
    assert resolved(sid) == EXPIRED
    return sid


def test_an_expired_fact_stays_expired_when_another_period_is_recorded(client, aged):
    odef = definition()
    released(client, body(odef, fact=AGEING))
    assert evaluate(client, aged, odef)["outcome"] == "UNCERTAIN"
    says(client, aged, AGEING, False, D(30))  # next month's value
    assert resolved(aged) == EXPIRED
    e = evaluate(client, aged, odef)
    assert (e["outcome"], e["missing_facts"]) == ("UNCERTAIN", [AGEING])
    [shown] = [f for f in ok(client.get(f"/api/subjects/{aged}/facts", headers=H(CCO)))["facts"] if f["fact_key"] == AGEING]
    assert (shown["resolution"]["known"], shown["resolution"]["reason"]) == (False, "FACT_EXPIRED")


@pytest.mark.parametrize("writes", [
    [(False, D(30), None, "CREATE"), (True, D(20), D(25), "CREATE")],            # split twice
    [(False, D(-20), D(-10), "RETROACTIVE_CORRECTION")],                         # the past corrected: two slices survive
    [(None, D(30), None, "WITHDRAWAL")], [(False, D(30), None, "PROSPECTIVE_CHANGE")]],
    ids=["twice", "correction", "withdrawal", "prospective"])
def test_no_write_about_other_days_renews_it(client, aged, writes):
    for value, since, until, kind in writes:
        says(client, aged, AGEING, value, since, until, kind)
    assert resolved(aged) == EXPIRED


def test_recording_the_value_again_renews_it(client, aged):
    says(client, aged, AGEING, False, D(30))
    says(client, aged, AGEING, True, D(-1), D(30))
    assert resolved(aged) == (True, None)
    assert resolved(aged, at=D(29)) == (True, None)


def test_a_slice_expires_when_the_value_it_came_from_does(client, monkeypatch):
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(10))
        says(client, sid, AGEING, True, D(-60))
    [slice_, _] = says(client, sid, AGEING, False, D(50))
    assert slice_["change_kind"] == "SPLIT"
    assert (resolved(sid), resolved(sid, at=D(19)), resolved(sid, at=D(21))) == ((True, None), (True, None), EXPIRED)
    # The slice carries the time it was written: recorded_at is Assure's own and is never backdated (TIM-REQ-004).
    assert NOW() - datetime.fromisoformat(slice_["recorded_at"].replace("Z", "+00:00")) < timedelta(minutes=5)


def test_what_was_known_before_the_split_is_unchanged(client, aged):
    before = watermark()
    says(client, aged, AGEING, False, D(30))
    assert resolved(aged, seq=before) == EXPIRED and resolved(aged, at=D(-15), seq=before) == (True, None)


def test_a_fact_that_does_not_expire_is_split_as_before(client, monkeypatch):
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(4000))
        says(client, sid, FLAG, True, D(-60))
    says(client, sid, FLAG, False, D(30))
    assert resolved(sid, FLAG) == (True, None) and resolved(sid, FLAG, at=D(31)) == (False, None)


def test_a_slice_whose_origin_is_not_on_record_is_expired(client):
    """Its age cannot be known. No write leaves such a row."""
    from app.db import AdminSession
    from app.models import FactAssertion, FactDefinition, new_id
    from app.platform import next_record_seq
    sid = entity()
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == AGEING)).scalars().one()
        db.add(FactAssertion(lineage_id=new_id(), tenant_id=TA, entity_id=f"e{sid}", subject_id=sid, value_type="BOOLEAN",
                             fact_definition_id=fd.fact_definition_id, value_boolean=True, valid_from=NOW() - D(60),
                             provenance_class="P3_CUSTOMER_ATTESTED", recorded_at=NOW(), record_from_seq=next_record_seq(db),
                             record_batch_id=new_id(), change_kind="SPLIT", change_reason=f"Surviving slice of {new_id()}",
                             actor_id=CCO))
        db.commit()
    assert resolved(sid) == EXPIRED


# ================================================================================================ a recorded decision, run again
@pytest.fixture(scope="module")
def ageing_rule(client) -> str:
    odef = definition()
    released(client, body(odef, fact=AGEING))
    return odef


def decided(client, sid: str, odef: str, at: datetime | None = None, cutoff: int | None = None) -> dict:
    return ok(client.post("/api/applicability/evaluations", headers=H(CCO), json={
        "subject_id": sid, "obligation_definition_id": odef, "record_cutoff_seq": cutoff,
        "effective_at": at.isoformat() if at else None}))


def replayed(client, e: dict) -> dict:
    """The replay of a recorded decision, which writes nothing."""
    before = db_fingerprint()
    r = ok(client.get(f"/api/applicability/evaluations/{e['evaluation_id']}", headers=H(CCO)))["replay"]
    assert db_fingerprint() == before
    return r


def reproduced(client, e: dict, age_rule: str = "ASSERTED_AT") -> bool:
    r = replayed(client, e)
    [look_up] = [c for c in r["checks"] if c["check"] == "REDERIVED_BUNDLE"]
    assert (r["status"], r["matches"], r["failed_checks"], r["reproduced_outcome"], r["evaluated_from"],
            look_up["fact_age_rule"]) == ("REPRODUCED", True, [], e["outcome"], "FROZEN_INPUTS", age_rule), r
    return True


def on_record(e: dict) -> dict:
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation
    from app.platform import to_dict
    with AdminSession() as db:
        return to_dict(db.get(ApplicabilityEvaluation, e["evaluation_id"]))


def inputs(e: dict) -> tuple:
    """The fact revisions a decision froze, and the reasons it froze for the unknown ones."""
    b = on_record(e)["input_bundle"]
    return [i["fact_assertion_revision_id"] for i in b["fact_inputs"]], [u["reason_code"] for u in b["unknown_facts"]]


def below_the_api(change) -> None:
    from app.db import AdminSession
    with AdminSession() as db:
        change(db)
        db.commit()


def before_the_correction(client, monkeypatch, sid: str, odef: str) -> dict:
    """A decision recorded while a surviving slice still aged from the write that had cut it."""
    from app.engines import facts
    from app.platform import ensure_utc
    says(client, sid, AGEING, False, D(30))
    with monkeypatch.context() as m:
        m.setattr(facts, "_asserted_at", lambda db, a: ensure_utc(a.recorded_at))
        e = decided(client, sid, odef)
    assert e["outcome"] == "APPLIES"
    return e


def test_a_decision_is_reproduced_before_and_after_its_fact_expires(client, monkeypatch, ageing_rule):
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(29))
        [value] = says(client, sid, AGEING, True, D(-60))
    then = decided(client, sid, ageing_rule)
    assert then["outcome"] == "APPLIES" and inputs(then) == ([value["revision_id"]], [])
    assert reproduced(client, then)
    record = on_record(then)
    later = decided(client, sid, ageing_rule, NOW() + D(2))  # the value is 31 days old by then
    assert later["outcome"] == "UNCERTAIN" and inputs(later) == ([], ["FACT_EXPIRED"])
    assert later["evaluation_id"] != then["evaluation_id"]
    assert reproduced(client, then) and reproduced(client, later) and on_record(then) == record


def test_the_day_a_fact_expires_decides_new_evaluations_only(client, monkeypatch, ageing_rule):
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(40))
        [value] = says(client, sid, AGEING, True, D(-60))
    recorded = datetime.fromisoformat(value["recorded_at"].replace("Z", "+00:00"))
    last, first = (decided(client, sid, ageing_rule, recorded + EXPIRY + d) for d in (timedelta(0), timedelta(seconds=1)))
    assert (last["outcome"], first["outcome"]) == ("APPLIES", "UNCERTAIN")
    assert reproduced(client, last) and reproduced(client, first)


def test_a_decision_recorded_under_the_earlier_age_rule_is_reproduced(client, monkeypatch, aged, ageing_rule):
    """The defect: its replay answered UNCERTAIN and NOT_REPRODUCED. The decision stands as recorded and says under which
    rule; the same facts evaluated today are unknown."""
    then = before_the_correction(client, monkeypatch, aged, ageing_rule)
    record = on_record(then)
    assert reproduced(client, then, "SLICE_RECORDED_AT")
    now = evaluate(client, aged, ageing_rule)
    assert now["outcome"] == "UNCERTAIN" and inputs(now) == ([], ["FACT_EXPIRED"])
    assert reproduced(client, now)
    says(client, aged, AGEING, False, D(-60), D(30), "RETROACTIVE_CORRECTION")
    assert evaluate(client, aged, ageing_rule)["outcome"] == "DOES_NOT_APPLY"
    assert reproduced(client, then, "SLICE_RECORDED_AT") and reproduced(client, now) and on_record(then) == record


def test_a_correction_or_another_cutoff_reaches_no_recorded_decision(client, ageing_rule):
    sid, at, unknown_then = entity(), NOW() - D(5), watermark()
    [wrong] = says(client, sid, AGEING, True, D(-20))
    first = decided(client, sid, ageing_rule, at)
    [right] = [r for r in says(client, sid, AGEING, False, D(-10), kind="RETROACTIVE_CORRECTION")
               if r["change_kind"] == "RETROACTIVE_CORRECTION"]
    second = decided(client, sid, ageing_rule, at)
    third = decided(client, sid, ageing_rule, at, unknown_then)
    assert [(e["outcome"], *inputs(e)) for e in (first, second, third)] == [
        ("APPLIES", [wrong["revision_id"]], []), ("DOES_NOT_APPLY", [right["revision_id"]], []),
        ("UNCERTAIN", [], ["MISSING_REQUIRED_FACT"])]
    assert all(reproduced(client, e) for e in (first, second, third))
    # The same question at the first cutoff is the first decision, not a new one (APP §06).
    assert decided(client, sid, ageing_rule, at, first["record_cutoff_seq"])["evaluation_id"] == first["evaluation_id"]


def test_an_unknown_stays_unknown_once_the_value_is_recorded_again(client, aged, ageing_rule):
    then = decided(client, aged, ageing_rule)
    says(client, aged, AGEING, True, D(-1))
    assert evaluate(client, aged, ageing_rule)["outcome"] == "APPLIES"
    assert then["outcome"] == "UNCERTAIN" and reproduced(client, then)


@pytest.mark.parametrize("earlier_rule", [False, True], ids=["todays-rule", "earlier-rule"])
@pytest.mark.parametrize("altered", ["value", "provenance", "missing"])
def test_altered_inputs_are_not_reproduced(client, monkeypatch, ageing_rule, altered, earlier_rule):
    from app.models import FactAssertion
    sid = entity()
    with monkeypatch.context() as m:
        recorded_ago(m, D(40 if earlier_rule else 10))
        says(client, sid, AGEING, True, D(-60))
    e = (before_the_correction(client, monkeypatch, sid, ageing_rule) if earlier_rule
         else decided(client, sid, ageing_rule))
    [used] = inputs(e)[0]

    def change(db):
        row = db.get(FactAssertion, used)
        if altered == "value":
            row.value_boolean = False
        elif altered == "provenance":
            row.provenance_class = "P5_INFERRED_AI"
        else:
            db.delete(row)
    below_the_api(change)
    r = replayed(client, e)
    assert (r["status"], r["matches"], r["evaluated_from"]) == ("NOT_REPRODUCED", False, "RECORD_LOOKUP"), r
    assert {"REDERIVED_BUNDLE", "OUTCOME"} <= set(r["failed_checks"]), r


def test_the_look_up_is_still_held_to_the_record(client, ageing_rule):
    """A revision put on record below the application, as if known at the cutoff: the decision follows from the inputs it
    froze, and the look-up no longer gives them, so it is not reported as reproduced."""
    from app.models import FactAssertion, new_id
    sid = entity()
    [value] = says(client, sid, AGEING, True, D(-20))
    e = decided(client, sid, ageing_rule)

    def forge(db):
        row = db.get(FactAssertion, value["revision_id"])
        db.add(FactAssertion(**{c.key: getattr(row, c.key) for c in FactAssertion.__table__.columns}
                             | {"revision_id": new_id(), "lineage_id": new_id(), "value_boolean": False}))
    below_the_api(forge)
    r = replayed(client, e)
    assert (r["status"], r["matches"], r["failed_checks"]) == ("NOT_REPRODUCED", False, ["REDERIVED_BUNDLE"]), r
    assert (r["reproduced_outcome"], r["evaluated_from"]) == ("APPLIES", "FROZEN_INPUTS")


@pytest.mark.parametrize("earlier_rule", [False, True], ids=["todays-rule", "earlier-rule"])
def test_another_evaluator_build_is_named_never_passed_over(client, monkeypatch, aged, ageing_rule, earlier_rule):
    from app import codes
    e = (before_the_correction(client, monkeypatch, aged, ageing_rule) if earlier_rule
         else decided(client, aged, ageing_rule))
    monkeypatch.setattr(codes, "EVALUATOR_BUILD", "za-applicability-evaluator:9.9.9-probe")
    r = replayed(client, e)
    assert (r["status"], r["matches"], r["failed_checks"]) == ("BUILD_CHANGED", False, ["EVALUATOR_BUILD"]), r
    assert r["reproduced_outcome"] == e["outcome"]


def test_no_replay_reads_another_organisations_fact(client, ageing_rule):
    """A record altered to name another organisation's revision, with every hash made to fit."""
    from app.db import CELL_ID
    from app.models import ApplicabilityEvaluation, FactAssertion, LegalEntity, Subject, Tenant, new_id
    from app.platform import digest
    sid, other, theirs = entity(), f"tenant-rfi-other-{secrets.token_hex(3)}", new_id()
    [value] = says(client, sid, AGEING, True, D(-20))
    e, copy_id = decided(client, sid, ageing_rule), new_id()

    def forge(db):
        row, ev = db.get(FactAssertion, value["revision_id"]), db.get(ApplicabilityEvaluation, e["evaluation_id"])
        db.add(Tenant(tenant_id=other, legal_name=other, contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=f"e{other}"[:36], tenant_id=other, legal_name=other, country="DE", home_cell_id=CELL_ID,
                           subject_id=f"s{other}"[:36]))
        db.flush()
        db.add(Subject(subject_id=f"s{other}"[:36], tenant_id=other, entity_id=f"e{other}"[:36], subject_type="LEGAL_ENTITY",
                       display_name=other))
        db.add(FactAssertion(**{c.key: getattr(row, c.key) for c in FactAssertion.__table__.columns}
                             | {"revision_id": theirs, "lineage_id": new_id(), "tenant_id": other,
                                "subject_id": f"s{other}"[:36], "entity_id": f"e{other}"[:36], "value_boolean": False}))
        bundle = copy.deepcopy(ev.input_bundle)
        bundle["fact_inputs"][0] |= {"fact_assertion_revision_id": theirs, "typed_value_hash": digest({"v": False})}
        db.add(ApplicabilityEvaluation(**{c.key: getattr(ev, c.key) for c in ApplicabilityEvaluation.__table__.columns}
                                       | {"evaluation_id": copy_id, "input_bundle": bundle, "outcome": "DOES_NOT_APPLY",
                                          "input_bundle_hash": digest(bundle), "evaluation_key": f"forged-{copy_id}"}))
    below_the_api(forge)
    r = replayed(client, {"evaluation_id": copy_id})
    assert (r["status"], r["reproduced_outcome"], r["evaluated_from"]) == ("NOT_REPRODUCED", "APPLIES", "RECORD_LOOKUP"), r
    assert {"REDERIVED_BUNDLE", "OUTCOME"} <= set(r["failed_checks"])
    assert reproduced(client, e)


# ================================================================================================ E11: review issues
def adopted(client) -> tuple[str, str, str]:
    """(subject, definition, determination): adopted as APPLIES."""
    if "odef" not in S:
        S["odef"] = definition()
        released(client, body(S["odef"]))
    sid = entity()
    says(client, sid, FLAG, True, D(-40))
    lineage = evaluate(client, sid, S["odef"])["current_determination"]["lineage_id"]
    adopt(client, lineage)
    return sid, S["odef"], lineage


def adopt(client, lineage: str) -> dict:
    return ok(client.post(f"/api/applicability/determinations/{lineage}/attest", headers=H(CCO), json={
        "decision": "ADOPT", "authority_basis": "Board delegation", **attest_pins(client, H(CCO), lineage)}))


def reviews(lineage: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import Issue
    with AdminSession() as db:
        return [(i.issue_id, i.state, i.severity) for i in db.execute(select(Issue).where(
            Issue.tenant_id == TA, Issue.issue_type == "DETERMINATION_REVIEW", Issue.dedupe_key.like(f"detreview:{lineage}:%"))
            .order_by(Issue.created_at, Issue.issue_id)).scalars()]


def revisions(lineage: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination
    with AdminSession() as db:
        return [(d.state, d.outcome, d.needs_review) for d in db.execute(select(ApplicabilityDetermination).where(
            ApplicabilityDetermination.lineage_id == lineage).order_by(ApplicabilityDetermination.record_from_seq)).scalars()]


def links(issue: str) -> list[str]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [e.reason for e in db.execute(select(AuditEvent).where(
            AuditEvent.object_type == "Issue", AuditEvent.object_id == issue, AuditEvent.tenant_id == TA,
            AuditEvent.action == "issue.evaluation_linked").order_by(AuditEvent.record_seq)).scalars()]


def cancel(issue: str) -> None:
    from app.db import AdminSession
    from app.engines import governance
    with AdminSession() as db:
        governance.transition_issue(db, TA, CCO, None, issue, "CANCELLED", reason="probe")
        db.commit()


def test_the_same_finding_raises_one_issue(client):
    sid, odef, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    [(issue, state, severity)] = reviews(lineage)
    assert (state, severity) == ("OPEN", "HIGH") and links(issue) == []
    then = revisions(lineage)
    assert then[-1] == ("ADOPTED", "APPLIES", True)
    evaluations = [evaluate(client, sid, odef) for _ in range(3)]
    assert len({e["evaluation_id"] for e in evaluations}) == 3  # each is still an evaluation of its own
    assert [i for i, *_ in reviews(lineage)] == [issue] and revisions(lineage) == then
    assert [e["evaluation_id"] in reason for e, reason in zip(evaluations, links(issue), strict=True)] == [True] * 3
    adopt(client, lineage)  # still decided on the newest evaluation
    assert revisions(lineage)[-1] == ("ADOPTED", "DOES_NOT_APPLY", False)


def test_a_write_that_leaves_todays_facts_as_they_are_is_the_same_finding(client):
    sid, _, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    says(client, sid, FLAG, True, D(30))  # splits today's value: another revision, the same facts today
    assert len(reviews(lineage)) == 1


def test_an_unknown_fact_is_a_finding_of_its_own_and_raised_once(client):
    sid, odef, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    says(client, sid, FLAG, None, D(-1), kind="WITHDRAWAL")  # now UNCERTAIN
    assert len(reviews(lineage)) == 2
    for _ in range(2):
        assert evaluate(client, sid, odef)["outcome"] == "UNCERTAIN"
    assert len(reviews(lineage)) == 2


def test_a_finding_whose_issue_has_ended_is_raised_again_once(client):
    """An ended issue covers nothing: the decision is still under review (governance.raise_control_issue does the same)."""
    sid, odef, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    cancel(reviews(lineage)[0][0])
    for _ in range(2):
        evaluate(client, sid, odef)
    assert [state for _, state, _ in reviews(lineage)] == ["CANCELLED", "OPEN"]


def test_a_decision_taken_since_starts_a_new_finding(client):
    sid, _, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    adopt(client, lineage)  # DOES_NOT_APPLY; the issue stays open until a person closes it
    says(client, sid, FLAG, True, timedelta(minutes=-5), kind="PROSPECTIVE_CHANGE")
    assert len(reviews(lineage)) == 2 and revisions(lineage)[-1] == ("ADOPTED", "DOES_NOT_APPLY", True)
    adopt(client, lineage)
    says(client, sid, FLAG, False, timedelta(minutes=-1), kind="PROSPECTIVE_CHANGE")
    assert len(reviews(lineage)) == 3 and revisions(lineage)[-1] == ("ADOPTED", "APPLIES", True)


def test_another_organisations_issue_covers_nothing(client):
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation, Issue
    sid, _, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    [(issue, *_)] = reviews(lineage)
    with AdminSession() as db:
        mine = db.get(Issue, issue)
        source, key = mine.source_ref_id, mine.dedupe_key
        assert db.get(ApplicabilityEvaluation, source).tenant_id == TA
        db.add(Issue(tenant_id="demo-elsewhere", title="x", issue_type="DETERMINATION_REVIEW", source_ref_id=source,
                     source_ref_type="ApplicabilityEvaluation", dedupe_key=key))
        db.commit()
    cancel(issue)
    evaluate(client, sid, S["odef"])
    assert [state for _, state, _ in reviews(lineage)] == ["CANCELLED", "OPEN"]


def test_evaluations_at_the_same_moment_raise_one_issue(client):
    from app.db import IS_SQLITE
    if IS_SQLITE:
        pytest.skip("PostgreSQL-only")  # SQLite serialises writers
    sid, odef, lineage = adopted(client)
    says(client, sid, FLAG, False, D(-1), kind="PROSPECTIVE_CHANGE")
    cancel(reviews(lineage)[0][0])
    codes: list[int] = []

    def run():
        codes.append(client.post("/api/applicability/evaluations", headers=H(CCO),
                                 json={"subject_id": sid, "obligation_definition_id": odef}).status_code)
    threads = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert codes == [200] * 4 and [state for _, state, _ in reviews(lineage)] == ["CANCELLED", "OPEN"]
