"""TIM-REQ-025: when regulatory content was published or received is not when it legally applies.

Tests only: no application behaviour is changed. Each expected result is taken from the controlled text below.

  * ZA-TIM-001 TIM-REQ-025: "Regulatory content receipt/publication time and legal valid time MUST remain separate."
  * ZA-TIM-001, "Future regulatory changes": "The runtime never substitutes publication date for effective date."
  * ZA-TIM-001, "Catalogue receipt vs legal effect": content_release.valid_from is "When the encoded legal rule is
    intended to apply", global_release.published_at "When Zoiko published/signed the content release", and a cell
    "must not backdate local record time to the global publication time".
  * ZA-TIM-001, "Transitional periods": "Old rule valid until new rule effective date"; TIM-REQ-002: valid ranges are
    half-open [start, end); TIM-REQ-026: future-effective PUBLISHED content does not bind before its valid interval.
  * ZA-RUL-001, rule lifecycle: a RuleVersion is "Binding only when PUBLISHED inside signed ContentRelease", VERIFIED is
    "not binding", and "Any missing required legal review blocks publication".
  * ZA-DOM-001 section 13: "exactly one released rule version is effective for a valid instant".

The times under test: RuleVersion.valid_from and RequirementVersion.valid_from (legal valid time);
ContentRelease.published_at (publication); ContentRelease.cell_received_seq and RuleVersion.record_seq (receipt, as a
record sequence); RegulatorySource.publication_date and effective_date (what the source says about itself).

Covered elsewhere and not repeated: the selection at every boundary of a rule's period and a future version behind one
in force (TIM-REQ-026, tests/test_rule_effective_selection.py); one record sequence for everything a publication writes
(tests/test_rule_publication_atomicity.py). Not decided here: what a retroactive publication does to earlier
determinations (APP-REQ-012 is open), so only which rule version an explicit evaluation binds is asserted; and whether
overlapping periods of one definition must be refused at publication (TIM-REQ-021 rejects "unintended" overlaps, and no
text says which are intended), so only "exactly one" is asserted for them, not which one.

Runs on SQLite and PostgreSQL 17. Every written record is in this module's own instrument and organisation.
"""
from __future__ import annotations

import secrets
from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"PVT-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TENANT, CCO = f"tenant-pvt-{TAG.lower()}", f"pvt-cco-{TAG.lower()}"
SUBJECT, ENTITY = f"s-pvt-{TAG.lower()}", f"e-pvt-{TAG.lower()}"
FACTS = {"entity.established_in_eu": True, "entity.financial_entity_type": "CREDIT_INSTITUTION"}
T = datetime.now(timezone.utc).date()


def day(n: int) -> date:
    return T + timedelta(days=n)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# ------------------------------------------------------------------------------------------------ content
def _source(client, name: str, **dates) -> dict:
    r = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Timing Act",
        "locator": f"OJ L {TAG}/{name}", "instrument_identifier": INSTR,
        "raw_text": f"Credit institutions shall keep a register ({TAG} {name}).", **dates})
    assert r.status_code == 200, r.text
    return r.json()


def _requirement_body(source: dict, key: str, valid_from: str | None) -> dict:
    body = {"source_id": source["source_id"], "instrument_identifier": INSTR, "requirement_key": key,
            "title": "Register requirement", "locator": "Art. 1", "provisions": [
                {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST",
                 "action": "keep register", "regulated_object": "register", "timing": "continuous",
                 "normalized_meaning": "Keep a register.", "evidence_expectation": "Register"}]}
    return body if valid_from is None else {**body, "valid_from": valid_from}


def _requirement(client, source: dict, name: str, valid_from: str = "2024-01-01") -> dict:
    """A verified requirement version of ``source``, so that a rule can be released on it."""
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR),
                    json=_requirement_body(source, f"PVT-{TAG}-{name}", valid_from))
    assert r.status_code == 201, r.text
    v = client.post(f"/api/catalog/requirements/{r.json()['requirement_version_id']}/verify", headers=H(LEGAL))
    assert v.status_code == 200, v.text
    return r.json()


def _definition(name: str, requirement: dict) -> str:
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"PVT_{TAG}_{name}", title=f"Timing {name}", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in requirement["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        return o.obligation_definition_id


def _ast(tag: str) -> dict:
    def pred(nid, fact, typ):
        return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": FACTS[fact]}]}
    return {"node_type": "ALL", "node_id": f"{tag}_root", "source_mappings": [f"sm_{tag}_root"], "children": [
        pred(f"{tag}_1", "entity.established_in_eu", "BOOLEAN"),
        pred(f"{tag}_2", "entity.financial_entity_type", "ENUM")]}


def _vectors() -> list[dict]:
    cases = (("P", "POSITIVE", FACTS, "APPLIES"),
             ("N", "NEGATIVE", {**FACTS, "entity.established_in_eu": False}, "DOES_NOT_APPLY"),
             ("U", "UNKNOWN", {**FACTS, "entity.financial_entity_type": {"unknown": "MISSING_REQUIRED_FACT"}},
              "UNCERTAIN"))
    return [{"vector_id": i, "vector_class": c, "description": c.lower(), "effective_at": "2025-06-01", "facts": f,
             "expected_outcome": o} for i, c, f, o in cases]


def _draft_body(content: dict, valid_from: date | None, valid_to: date | None = None) -> dict:
    tag, req = f"t{secrets.token_hex(3)}", content["requirement"]
    p = req["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{tag}_{n}", "requirement_version_id": req["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": content["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    body = {"obligation_definition_id": content["odef"], "authoring_mode": "AST", "ast": _ast(tag),
            "golden_vectors": _vectors(), "valid_to": valid_to.isoformat() if valid_to else None,
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps}
    return body if valid_from is None else {**body, "valid_from": valid_from.isoformat()}


def _draft(client, content: dict, valid_from: date, valid_to: date | None = None) -> str:
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_draft_body(content, valid_from, valid_to))
    assert d.status_code == 200, d.text
    return d.json()["draft_id"]


def _step(client, did: str, actor: str, step: str) -> None:
    r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
    assert r.status_code == 200, r.text


def _ready_draft(client, content: dict, valid_from: date, valid_to: date | None = None) -> str:
    """A reviewed, shadowed draft of the content's obligation definition, ready for release."""
    did = _draft(client, content, valid_from, valid_to)
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"),
                        (RELEASE, "shadow")):
        _step(client, did, actor, step)
    return did


def _publish(client, did: str, **extra):
    return client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"pvt-{did[:8]}", "changelog": "Timing", **extra})


def _released(client, content: dict, valid_from: date, valid_to: date | None = None) -> str:
    r = _publish(client, _ready_draft(client, content, valid_from, valid_to))
    assert r.status_code == 200, r.text
    return r.json()["rule_version"]["rule_version_id"]


def _content(client, name: str, **dates) -> dict:
    """A source with the given dates of its own, its verified requirement, and an obligation definition on it."""
    src = _source(client, name, **dates)
    req = _requirement(client, src, name)
    return {"source": src, "requirement": req, "odef": _definition(name, req)}


# ------------------------------------------------------------------------------------------------ reads
def _stored(rule_version_id: str):
    """(RuleVersion, its ContentRelease) as stored."""
    from app.db import AdminSession
    from app.models import ContentRelease, RuleVersion
    with AdminSession() as db:
        rv = db.get(RuleVersion, rule_version_id)
        return rv, db.get(ContentRelease, rv.content_release_id)


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _effective(odef: str, on: date) -> str | None:
    """The rule version the catalogue reports in force on ``on``."""
    from app.db import AdminSession
    from app.engines import catalog
    with AdminSession() as db:
        rv = catalog.effective_rule_version(db, odef, on)
        return rv.rule_version_id if rv else None


def _evaluate(client, odef: str, on: date | None = None, cutoff: int | None = None):
    body = {"subject_id": SUBJECT, "obligation_definition_id": odef}
    if on is not None:
        body["effective_at"] = datetime.combine(on, time(12), tzinfo=timezone.utc).isoformat()
    if cutoff is not None:
        body["record_cutoff_seq"] = cutoff
    return client.post("/api/applicability/evaluations", headers=H(CCO), json=body)


def _bound(client, odef: str, on: date, cutoff: int | None = None) -> str:
    r = _evaluate(client, odef, on, cutoff)
    assert r.status_code == 200, r.text
    return r.json()["rule_version_id"]


def _assert_not_effective(r):
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RULE_NOT_EFFECTIVE", r.text


@pytest.fixture(scope="module")
def world(client):
    from app.db import CELL_ID, AdminSession
    from app.models import Instrument, LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Timing Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TENANT, actor_type="HUMAN", display_name="PVT CCO", roles=["CCO"])
        db.add(LegalEntity(entity_id=ENTITY, tenant_id=TENANT, legal_name="PVT Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=SUBJECT))
        db.add(Subject(subject_id=SUBJECT, tenant_id=TENANT, entity_id=ENTITY, subject_type="LEGAL_ENTITY",
                       display_name="PVT Ltd"))
        db.commit()
    for key, value in FACTS.items():
        r = client.post(f"/api/subjects/{SUBJECT}/facts", headers=H(CCO),
                        json={"fact_key": key, "value": value, "valid_from": "2024-01-01T00:00:00Z"})
        assert r.status_code == 200, r.text
    return client


@pytest.fixture(scope="module")
def retroactive(client, world):
    """Two rule versions published today for past periods, the later period first: the order of publication is the
    reverse of the order in which they legally apply. ``before_*`` are record sequences known before each release."""
    content = _content(client, "RETRO")
    before_recent = _seq()
    recent = _released(client, content, day(-100))
    before_early = _seq()
    early = _released(client, content, day(-300), day(-100))
    return {"odef": content["odef"], "recent": recent, "early": early, "before_recent": before_recent,
            "before_early": before_early}


# ------------------------------------------------------------------------------------------------ 1. publication
def test_publishing_today_keeps_a_past_legal_date_and_records_its_own_time(client, world):
    content = _content(client, "PAST")
    did = _ready_draft(client, content, day(-300), day(-10))
    known_before, before = _seq(), datetime.now(timezone.utc)
    r = _publish(client, did)
    after = datetime.now(timezone.utc)
    assert r.status_code == 200, r.text
    rv, release = _stored(r.json()["rule_version"]["rule_version_id"])
    assert (rv.valid_from, rv.valid_to) == (day(-300), day(-10))
    assert before <= _utc(release.published_at) <= after  # the time of publication, not the legal date
    assert release.cell_received_seq == rv.record_seq > known_before  # received now: not backdated either
    # The signed manifest and the answer state the same legal period.
    [signed] = release.manifest["rule_versions"]
    answer = r.json()["rule_version"]
    for stated in (signed, answer):
        assert (stated["valid_from"], stated["valid_to"]) == (day(-300).isoformat(), day(-10).isoformat())


# ------------------------------------------------------------------------------------------------ 2. valid time
def test_current_knowledge_selects_by_legal_date_not_by_order_of_publication(client, retroactive):
    odef = retroactive["odef"]
    for on, expected in ((day(-250), "early"), (day(-50), "recent")):
        assert _bound(client, odef, on) == _effective(odef, on) == retroactive[expected], on


# ------------------------------------------------------------------------------------------------ 3. record time
def test_a_rule_published_later_is_not_known_at_an_earlier_record_cutoff(client, retroactive):
    odef = retroactive["odef"]
    # Before either release nothing was known, whatever the legal date.
    for on in (day(-250), day(-50)):
        _assert_not_effective(_evaluate(client, odef, on, retroactive["before_recent"]))
    # Between the two, only the first release was: the second is not backdated to the period it applies to.
    assert _bound(client, odef, day(-50), retroactive["before_early"]) == retroactive["recent"]
    _assert_not_effective(_evaluate(client, odef, day(-250), retroactive["before_early"]))
    # From the record sequence at which it was received, it is.
    received = _stored(retroactive["early"])[1].cell_received_seq
    assert _bound(client, odef, day(-250), received) == retroactive["early"]


# ------------------------------------------------------------------------------------------------ 4. future date
def test_publication_does_not_bring_a_future_legal_date_forward(client, world):
    content = _content(client, "FUTURE")
    rule = _released(client, content, day(30))
    rv, release = _stored(rule)
    published_on = _utc(release.published_at).date()
    assert rv.valid_from == day(30) > published_on and rv.valid_to is None
    _assert_not_effective(_evaluate(client, content["odef"], published_on))
    _assert_not_effective(_evaluate(client, content["odef"]))  # no date given: now
    assert _effective(content["odef"], published_on) is None and _effective(content["odef"], day(30)) == rule


# ------------------------------------------------------------------------------------------------ 5. source dates
@pytest.mark.parametrize("published, effective", [("2019-03-01", "2021-05-05"), ("2024-06-01", "2025-01-01")],
                         ids=["source_dates_before_valid_from", "source_dates_after_valid_from"])
def test_source_dates_neither_set_nor_change_the_requirements_legal_date(client, world, published, effective):
    from app.db import AdminSession
    from app.models import RegulatorySource, RequirementVersion
    name, before = f"SRC{published[:4]}", datetime.now(timezone.utc)
    source = _source(client, name, publication_date=published, effective_date=effective)
    after = datetime.now(timezone.utc)
    requirement = _requirement(client, source, name, valid_from="2023-02-02")
    assert (requirement["valid_from"], requirement["valid_to"]) == ("2023-02-02", None)
    content = {"source": source, "requirement": requirement, "odef": _definition(name, requirement)}
    _released(client, content, day(-20))  # a release publishes the requirement it rests on, and dates it no differently
    with AdminSession() as db:
        rv = db.get(RequirementVersion, requirement["requirement_version_id"])
        assert (rv.lifecycle, rv.valid_from, rv.valid_to) == ("PUBLISHED", date(2023, 2, 2), None)
        s = db.get(RegulatorySource, source["source_id"])
        assert (s.publication_date, s.effective_date) == (date.fromisoformat(published), date.fromisoformat(effective))
        assert before <= _utc(s.fetched_at) <= after  # received when Assure received it


def test_a_requirement_without_a_legal_date_is_refused_not_dated_from_its_source(client, world):
    from app.db import AdminSession
    from app.models import RequirementVersion
    source = _source(client, "NODATE", publication_date="2019-03-01", effective_date="2021-05-05")
    key = f"PVT-{TAG}-NODATE"
    before = db_fingerprint()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json=_requirement_body(source, key, None))
    assert r.status_code == 422 and [e["loc"] for e in r.json()["detail"]] == [["body", "valid_from"]], r.text
    assert db_fingerprint() == before
    with AdminSession() as db:
        assert db.scalar(select(func.count()).select_from(RequirementVersion)
                         .where(RequirementVersion.requirement_key == key)) == 0


# ------------------------------------------------------------------------------------------------ 6. selection
def test_sources_published_years_apart_give_the_same_rule_selection(client, world):
    legal = day(-60)
    published = {"OLDPUB": "2015-01-15", "NEWPUB": day(-5).isoformat()}  # long before, and after, the legal date
    rules, odefs = {}, {}
    for name, on in published.items():
        content = _content(client, name, publication_date=on)
        assert content["source"]["publication_date"] == on
        rules[name], odefs[name] = _released(client, content, legal), content["odef"]
    assert {n: _stored(r)[0].valid_from for n, r in rules.items()} == dict.fromkeys(published, legal)
    for name, odef in odefs.items():
        _assert_not_effective(_evaluate(client, odef, legal - timedelta(days=1)))  # the day before: neither
        for on in (legal, day(-5), T):
            assert _bound(client, odef, on) == _effective(odef, on) == rules[name], (name, on)


# ------------------------------------------------------------------------------------------------ 7. server-owned
@pytest.mark.parametrize("field, value", [("published_at", "2020-01-01T00:00:00Z"), ("cell_received_seq", 1)])
def test_a_publication_cannot_state_its_own_publication_or_receipt_time(client, world, field, value):
    content = _content(client, f"OWN{field[:4].upper()}")
    did = _ready_draft(client, content, day(-40))
    before = db_fingerprint()
    r = _publish(client, did, **{field: value})
    assert r.status_code == 422, r.text
    assert [(e["type"], e["loc"]) for e in r.json()["detail"]] == [("extra_forbidden", ["body", field])]
    assert db_fingerprint() == before  # no release, rule version, event, audit row or draft change
    # The field alone was the reason: the same draft is released without it, at the server's own time.
    known, start = _seq(), datetime.now(timezone.utc)
    ok = _publish(client, did)
    assert ok.status_code == 200, ok.text
    _, release = _stored(ok.json()["rule_version"]["rule_version_id"])
    assert _utc(release.published_at) >= start and release.cell_received_seq > known


# ------------------------------------------------------------------------------------------------ 8. lifecycle
def test_a_rule_binds_from_its_publication_however_long_ago_its_legal_date(client, world):
    content = _content(client, "STATES")
    odef, did = content["odef"], _draft(client, content, day(-300))

    def not_in_force_and_refused(status: str) -> None:
        from app.db import AdminSession
        from app.models import RuleDraft
        with AdminSession() as db:
            assert db.get(RuleDraft, did).status == status
        for on in (day(-250), T):
            _assert_not_effective(_evaluate(client, odef, on))
            assert _effective(odef, on) is None
        before = db_fingerprint()
        assert _publish(client, did).status_code == 409
        assert db_fingerprint() == before

    not_in_force_and_refused("DRAFT")
    _step(client, did, AUTHOR, "submit-review")
    _step(client, did, PEER, "peer-approve")
    _step(client, did, RELEASE, "shadow")
    not_in_force_and_refused("IN_REVIEW")  # everything but the legal review
    _step(client, did, LEGAL, "legal-approve")
    _assert_not_effective(_evaluate(client, odef, day(-250)))  # VERIFIED: "not binding"
    known_before = _seq()
    r = _publish(client, did)
    assert r.status_code == 200, r.text
    rule = r.json()["rule_version"]["rule_version_id"]
    for on in (day(-250), T):
        assert _bound(client, odef, on) == rule
        _assert_not_effective(_evaluate(client, odef, on, known_before))  # and is not known before its publication


# ------------------------------------------------------------------------------------------------ 9. boundaries
def test_publication_does_not_extend_a_legal_period_that_has_ended(client, world):
    content = _content(client, "ENDED")
    rule = _released(client, content, day(-300), day(-10))  # published today, for a period that ended before today
    for on in (day(-300), day(-11)):  # the first and the last day of [day(-300), day(-10))
        assert _bound(client, content["odef"], on) == _effective(content["odef"], on) == rule, on
    for on in (day(-301), day(-10), T):  # the day before, the end itself (exclusive), the day of publication
        _assert_not_effective(_evaluate(client, content["odef"], on))
        assert _effective(content["odef"], on) is None, on


def test_adjacent_periods_meet_at_the_legal_date_whichever_was_published_first(client, retroactive):
    odef = retroactive["odef"]
    _assert_not_effective(_evaluate(client, odef, day(-301)))
    for on, expected in ((day(-300), "early"), (day(-101), "early"), (day(-100), "recent"), (T, "recent")):
        assert _bound(client, odef, on) == _effective(odef, on) == retroactive[expected], on


def test_the_old_rule_stays_in_force_until_the_new_ones_legal_date(client, world):
    content = _content(client, "SUCCESSOR")
    old = _released(client, content, day(-100), day(30))
    new = _released(client, content, day(30))  # published today, on the same day as the old one
    for on in (day(-100), T):
        assert _bound(client, content["odef"], on) == old
    assert {n: _effective(content["odef"], day(n)) for n in (0, 29, 30, 31)} == {0: old, 29: old, 30: new, 31: new}
    assert (_stored(old)[0].valid_from, _stored(old)[0].valid_to) == (day(-100), day(30))  # publishing changed neither


# ------------------------------------------------------------------------------------------------ 10. overlap
def test_one_rule_is_in_force_at_every_date_of_overlapping_periods(client, world):
    content = _content(client, "OVERLAP")
    first = _released(client, content, day(-100), day(-20))
    second = _released(client, content, day(-60))
    odef = content["odef"]
    for on, expected in ((day(-61), first), (day(-20), second)):  # only one period contains these dates
        assert _bound(client, odef, on) == _effective(odef, on) == expected, on
    shared = {on: _bound(client, odef, on) for on in (day(-60), day(-40), day(-21))}
    assert len(set(shared.values())) == 1 and set(shared.values()) <= {first, second}
    for on, rule in shared.items():  # the evaluation and the catalogue name the same one, every time
        assert _bound(client, odef, on) == _effective(odef, on) == rule, on


# ------------------------------------------------------------------------------------------------ 11. refusals
@pytest.mark.parametrize("end", [day(-40), day(-41)], ids=["empty", "inverted"])
def test_a_requirement_period_that_contains_no_day_is_refused(client, world, end):
    name = f"RANGE{(T - end).days}"
    source = _source(client, name)
    body = _requirement_body(source, f"PVT-{TAG}-{name}", day(-40).isoformat())
    before = db_fingerprint()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={**body, "valid_to": end.isoformat()})
    assert r.status_code == 422, r.text
    assert db_fingerprint() == before
    ok = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={**body, "valid_to": day(-39).isoformat()})
    assert ok.status_code == 201, ok.text  # one day is a period: the range alone was the reason


def test_a_rule_without_a_legal_date_is_refused_not_dated_from_its_publication(client, world):
    content = _content(client, "RULEDATE", publication_date="2019-03-01", effective_date="2021-05-05")
    before = db_fingerprint()
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_draft_body(content, None))
    assert r.status_code == 422 and [e["loc"] for e in r.json()["detail"]] == [["body", "valid_from"]], r.text
    assert db_fingerprint() == before
