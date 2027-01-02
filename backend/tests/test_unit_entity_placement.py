"""A unit stays under a legal entity of its own organisation (BR-37, 30 December 2026).

The defect: POST /org/subjects looked up the parent of a new unit only within the organisation, so a unit of one legal
entity could be stored under another entity's unit. Below the route nothing was checked at all: the model stored a unit
with an entity of another organisation, with one that does not exist, or with none.

ZA-TEN-001 TEN-REQ-003 "Business units, activities, products/services and environments MUST remain beneath their real
legal entity"; ZA-PRD-001 FR-ORG-002; ZA-DAT-001 §04 "the database still constrains subject type and tenant/entity
scope" (a unit has one table, org_subject_registry). The check runs before a flush, for every writer that uses the model.
No route moves a unit to another entity, so moves are tested at the model, where a service would make them.
"""
from __future__ import annotations

import secrets
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from conftest import H, add_principal
from key_evidence_support import answering
from test_authorization import db_fingerprint

NO_ENTITY = "The legal entity was not found in this organisation. Nothing was saved."
NO_PARENT = "The parent unit was not found in this organisation. Nothing was saved."
OTHER_ENTITY = ("The parent unit belongs to another legal entity. Choose a parent under the same legal entity as the "
                "unit. Nothing was saved.")
OTHER_ORGANISATION = "A unit cannot be moved to another organisation. Nothing was saved."
LEFT_BEHIND = "Other units sit under this unit and would stay with the previous legal entity. Nothing was saved."
UNIT_TYPES = ["AI_ASSET", "BUSINESS_UNIT", "CONTRACT_THIRD_PARTY", "ENVIRONMENT", "PRODUCT_SERVICE", "REGULATED_ACTIVITY"]


@pytest.fixture(scope="module")
def org(client):
    """Organisation x with legal entities a and b, organisation y with c; each entity with its own subject and a unit."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    tag = secrets.token_hex(3)
    o = SimpleNamespace(x=f"br37-x-{tag}", y=f"br37-y-{tag}", cco=f"br37-cco-{tag}", ai=f"br37-ai-{tag}",
                        cco_y=f"br37-ccoy-{tag}", owner=f"br37-own-{tag}", tag=tag)
    with AdminSession() as db:
        for t in (o.x, o.y):
            db.add(Tenant(tenant_id=t, legal_name=t, contracting_region="EU"))
        db.flush()
        for key, t in (("a", o.x), ("b", o.x), ("c", o.y)):
            entity, own, unit = f"ent-{key}-{tag}", f"own-{key}-{tag}", f"unit-{key}-{tag}"
            db.add(LegalEntity(entity_id=entity, tenant_id=t, legal_name=f"Entity {key}", country="DE",
                               home_cell_id=CELL_ID, subject_id=own))
            db.add(Subject(subject_id=own, tenant_id=t, entity_id=entity, subject_type="LEGAL_ENTITY",
                           display_name=f"Entity {key}"))
            db.add(Subject(subject_id=unit, tenant_id=t, entity_id=entity, subject_type="BUSINESS_UNIT",
                           display_name=f"Unit {key}", parent_subject_id=own))
            setattr(o, key, SimpleNamespace(entity=entity, own=own, unit=unit))
        db.flush()
        for actor, t, role in ((o.cco, o.x, "CCO"), (o.ai, o.x, "AI_GOVERNANCE_LEAD"), (o.owner, o.x, "TENANT_OWNER"),
                               (o.cco_y, o.y, "CCO")):
            add_principal(db, actor_id=actor, tenant_id=t, actor_type="HUMAN", display_name=actor, roles=[role])
        db.commit()
    return o


def _post(client, o, entity, parent=None, subject_type="BUSINESS_UNIT", actor=None):
    body = {"entity_id": entity, "subject_type": subject_type, "display_name": "Placement probe"}
    if parent is not None:
        body["parent_subject_id"] = parent
    return answering(client).post("/api/org/subjects", headers=H(actor or o.cco), json=body)


def _unit(o, place, parent=None, *, tenant=None, **fields):
    from app.models import Subject
    return Subject(**{"tenant_id": tenant or o.x, "entity_id": place.entity, "subject_type": "BUSINESS_UNIT",
                      "display_name": "Placement probe", "parent_subject_id": parent, **fields})


def _saved(o, place, parent=None, **fields) -> str:
    from app.db import AdminSession
    with AdminSession() as db:
        s = _unit(o, place, parent, **fields)
        db.add(s)
        db.commit()
        return s.subject_id


def _placement(*subject_ids) -> list[tuple]:
    from app.db import AdminSession
    from app.models import Subject
    with AdminSession() as db:
        rows = {r[0]: tuple(r[1:]) for r in db.execute(
            select(Subject.subject_id, Subject.tenant_id, Subject.entity_id, Subject.parent_subject_id)
            .where(Subject.subject_id.in_(subject_ids)))}
    return [rows.get(i) for i in subject_ids]


def _session(kind: str, tenant: str):
    """The two ways the application writes: the API's own session, under row-level security, and an operator's."""
    from app.db import AdminSession, SessionLocal, set_tenant_scope
    if kind == "operator":
        return AdminSession()
    db = SessionLocal()
    set_tenant_scope(db, tenant)
    return db


def _refused(kind, tenant, message, write) -> None:
    """``write(db)`` is refused with ``message`` when it is flushed, and leaves no row of any table changed."""
    from app.models import UnitPlacementError
    before = db_fingerprint()
    with _session(kind, tenant) as db:
        with pytest.raises(UnitPlacementError) as refused:
            write(db)
            db.commit()
        assert str(refused.value) == message
        db.rollback()
    assert db_fingerprint() == before


both_sessions = pytest.mark.parametrize("kind", ["api", "operator"])


# ------------------------------------------------------------------------------------------------ POST /org/subjects
@pytest.mark.parametrize("subject_type", UNIT_TYPES)
def test_a_unit_is_created_under_its_own_entity(client, org, subject_type):
    from app.routers.core import SUBJECT_TYPES
    assert sorted(SUBJECT_TYPES) == UNIT_TYPES
    for place in (org.a, org.b):
        for parent, stored in ((None, place.own), (place.own, place.own), (place.unit, place.unit)):
            r = _post(client, org, place.entity, parent, subject_type)
            assert r.status_code == 200, r.text
            assert _placement(r.json()["subject_id"]) == [(org.x, place.entity, stored)]


@pytest.mark.parametrize("subject_type", UNIT_TYPES)
@pytest.mark.parametrize("parent", ["own", "unit"])
def test_a_unit_is_not_created_under_another_entity_of_the_organisation(client, org, subject_type, parent):
    before = db_fingerprint()
    for place, other in ((org.a, org.b), (org.b, org.a)):
        r = _post(client, org, place.entity, getattr(other, parent), subject_type)
        assert (r.status_code, r.json()) == (422, {"detail": OTHER_ENTITY})
    assert db_fingerprint() == before


@pytest.mark.parametrize("parent", ["", None])
def test_no_parent_means_the_entity_itself(client, org, parent):
    r = answering(client).post("/api/org/subjects", headers=H(org.cco), json={
        "entity_id": org.b.entity, "subject_type": "BUSINESS_UNIT", "display_name": "No parent", "parent_subject_id": parent})
    assert r.status_code == 200, r.text
    assert r.json()["parent_subject_id"] == org.b.own


def test_another_organisations_entity_or_parent_is_not_found(client, org):
    """The same answer as for an ID that does not exist: it does not say that the other organisation has it."""
    before = db_fingerprint()
    for entity in (org.c.entity, "no-such-entity", org.a.own, org.x):
        for parent in (None, org.a.own, org.c.own):
            r = _post(client, org, entity, parent)
            assert (r.status_code, r.json()) == (404, {"detail": "entity not found"}), (entity, parent)
    for parent in (org.c.own, org.c.unit, "no-such-unit", org.a.entity):
        r = _post(client, org, org.a.entity, parent)
        assert (r.status_code, r.json()) == (404, {"detail": "parent subject not found"}), parent
    r = _post(client, org, org.a.entity, org.a.own, actor=org.cco_y)  # and the other way round
    assert (r.status_code, r.json()) == (404, {"detail": "entity not found"})
    assert db_fingerprint() == before


@pytest.mark.parametrize("entity", [None, "", "   ", "e" * 37, "e\x00", 7, ["x"], {"entity_id": "x"}])
def test_a_malformed_entity_identifier_is_refused(client, org, entity):
    before = db_fingerprint()
    r = _post(client, org, entity)
    assert r.status_code == 422, r.text
    assert [e["loc"] for e in r.json()["detail"]] == [["body", "entity_id"]]
    assert db_fingerprint() == before


@pytest.mark.parametrize("field", ["display_name", "parent_subject_id"])
def test_a_nul_character_is_refused_like_any_other_invalid_text(client, org, field):
    """PostgreSQL cannot hold one: it was an error 500 there, and accepted on SQLite."""
    before = db_fingerprint()
    r = answering(client).post("/api/org/subjects", headers=H(org.cco), json={
        "entity_id": org.a.entity, "subject_type": "BUSINESS_UNIT", "display_name": "Unit", field: "un\x00it"})
    assert r.status_code == 422, r.text
    assert [(e["loc"], e["msg"]) for e in r.json()["detail"]] == [
        (["body", field], "Value error, must not contain a NUL character")]
    assert db_fingerprint() == before


def test_a_refused_unit_does_not_stop_the_next_valid_one(client, org):
    assert _post(client, org, org.a.entity, org.b.own).status_code == 422
    r = _post(client, org, org.a.entity, org.a.unit)
    assert r.status_code == 200, r.text
    assert _placement(r.json()["subject_id"]) == [(org.x, org.a.entity, org.a.unit)]


# ------------------------------------------------------------------------------------- the other routes that add units
def test_an_ai_asset_is_registered_under_an_entity_of_its_organisation(client, org):
    def register(entity):
        return answering(client).post("/api/ai/assets", headers=H(org.ai), json={
            "entity_id": entity, "display_name": "Placement probe", "asset_kind": "MODEL", "version_label": "1",
            "purpose": "probe", "provider": "probe", "model": "probe", "environment": "test"})
    before = db_fingerprint()
    for entity in (org.c.entity, "no-such-entity", ""):
        assert register(entity).status_code == 404, entity
    for entity in ("e\x00", "e" * 37, None):
        assert register(entity).status_code == 422, entity
    assert db_fingerprint() == before
    r = register(org.b.entity)
    assert r.status_code == 200, r.text
    assert _placement(r.json()["subject_id"]) == [(org.x, org.b.entity, None)]


def test_a_new_entity_gets_its_own_subject_and_takes_units(client, org):
    e = client.post("/api/org/entities", headers=H(org.owner), json={"legal_name": "Third entity", "country": "FR"}).json()
    assert _placement(e["subject_id"]) == [(org.x, e["entity_id"], None)]
    r = _post(client, org, e["entity_id"])
    assert r.status_code == 200, r.text
    assert _placement(r.json()["subject_id"]) == [(org.x, e["entity_id"], e["subject_id"])]
    assert _post(client, org, e["entity_id"], org.a.unit).status_code == 422
    assert _post(client, org, org.a.entity, e["subject_id"]).status_code == 422


def test_every_organisation_still_sees_only_its_own_units(client, org):
    mine = {s["subject_id"]: s for s in client.get("/api/org/subjects", headers=H(org.cco)).json()}
    other = {s["subject_id"]: s for s in client.get("/api/org/subjects", headers=H(org.cco_y)).json()}
    assert {org.a.unit, org.b.unit} <= set(mine) and set(other) == {org.c.own, org.c.unit}
    assert {s["tenant_id"] for s in mine.values()} == {org.x}


# ------------------------------------------------------------------------------------------- writes below the routes
@both_sessions
def test_a_service_cannot_add_a_misplaced_unit(client, org, kind):
    for message, make in [
        (NO_ENTITY, lambda: _unit(org, org.c)),
        (NO_ENTITY, lambda: _unit(org, org.c, org.c.own)),
        (NO_ENTITY, lambda: _unit(org, org.a, entity_id="no-such-entity")),
        (NO_ENTITY, lambda: _unit(org, org.a, entity_id="")),
        (NO_ENTITY, lambda: _unit(org, org.a, entity_id=None)),
        (NO_PARENT, lambda: _unit(org, org.a, org.c.own)),
        (NO_PARENT, lambda: _unit(org, org.a, "no-such-unit")),
        (NO_PARENT, lambda: _unit(org, org.a, "")),
        (OTHER_ENTITY, lambda: _unit(org, org.a, org.b.own)),
        (OTHER_ENTITY, lambda: _unit(org, org.a, org.b.unit)),
        (OTHER_ENTITY, lambda: _unit(org, org.b, org.a.own, subject_type="LEGAL_ENTITY")),
    ]:
        _refused(kind, org.x, message, lambda db: db.add(make()))


@both_sessions
def test_nothing_written_with_a_misplaced_unit_is_kept(client, org, kind):
    """The valid unit and the event of the same transaction go too, whether or not they were flushed before."""
    from app.platform import emit

    def write(db, flush_first):
        good = _unit(org, org.a, org.a.own)
        db.add(good)
        if flush_first:
            db.flush()
            emit(db, event_type="subject.registered", aggregate_type="Subject", aggregate_id=good.subject_id,
                 tenant_id=org.x, entity_id=org.a.entity, payload={"subject_type": "BUSINESS_UNIT"})
        db.add(_unit(org, org.a, org.b.own))
    _refused(kind, org.x, OTHER_ENTITY, lambda db: write(db, True))
    _refused(kind, org.x, OTHER_ENTITY, lambda db: write(db, False))


@both_sessions
def test_rows_of_the_same_write_are_checked_against_each_other(client, org, kind):
    from app.db import CELL_ID
    from app.models import LegalEntity
    entity, own = f"new-{kind}-{org.tag}", f"new-own-{kind}-{org.tag}"
    place = SimpleNamespace(entity=entity)
    with _session(kind, org.x) as db:
        db.add_all([_unit(org, place, f"mid-{own}"), _unit(org, place, own, subject_id=f"mid-{own}"),
                    _unit(org, place, subject_id=own, subject_type="LEGAL_ENTITY"),
                    LegalEntity(entity_id=entity, tenant_id=org.x, legal_name="Together", country="DE",
                                home_cell_id=CELL_ID, subject_id=own)])
        db.commit()
    assert _placement(own, f"mid-{own}") == [(org.x, entity, None), (org.x, entity, own)]
    top = f"top-{kind}-{org.tag}"
    _refused(kind, org.x, OTHER_ENTITY, lambda db: db.add_all([_unit(org, org.a, subject_id=top), _unit(org, org.b, top)]))
    # An entity that is itself still without an ID does not stand in for a unit's missing entity.
    _refused(kind, org.x, NO_ENTITY, lambda db: db.add_all([
        LegalEntity(tenant_id=org.x, legal_name="No ID yet", country="DE", home_cell_id=CELL_ID),
        _unit(org, org.a, entity_id=None)]))


# --------------------------------------------------------------------------------------- moving a unit to another entity
def _move(subject_id, **fields):
    from app.models import Subject

    def write(db):
        s = db.get(Subject, subject_id)
        assert s is not None
        for k, v in fields.items():
            setattr(s, k, v)
    return write


@both_sessions
def test_a_unit_moves_to_another_entity_of_its_organisation(client, org, kind):
    moved, no_parent = _saved(org, org.a, org.a.own), _saved(org, org.a)
    with _session(kind, org.x) as db:
        _move(moved, entity_id=org.b.entity, parent_subject_id=org.b.unit)(db)
        _move(no_parent, entity_id=org.b.entity)(db)
        db.commit()
    assert _placement(moved, no_parent) == [(org.x, org.b.entity, org.b.unit), (org.x, org.b.entity, None)]
    assert _placement(org.a.own, org.a.unit, org.b.own, org.b.unit) == [
        (org.x, org.a.entity, None), (org.x, org.a.entity, org.a.own),
        (org.x, org.b.entity, None), (org.x, org.b.entity, org.b.own)]


@both_sessions
def test_a_unit_does_not_move_to_an_invalid_place(client, org, kind):
    unit = _saved(org, org.a, org.a.own)
    for message, fields in [
        (NO_ENTITY, {"entity_id": org.c.entity}),
        (NO_ENTITY, {"entity_id": org.c.entity, "parent_subject_id": org.c.own}),
        (NO_ENTITY, {"entity_id": "no-such-entity"}),
        (NO_ENTITY, {"entity_id": ""}),
        (NO_ENTITY, {"entity_id": None}),
        (OTHER_ENTITY, {"entity_id": org.b.entity}),                # its parent would stay with the previous entity
        (OTHER_ENTITY, {"parent_subject_id": org.b.own}),           # only the parent changes
        (OTHER_ENTITY, {"entity_id": org.b.entity, "parent_subject_id": org.a.unit}),
        (NO_PARENT, {"parent_subject_id": org.c.own}),
        (NO_PARENT, {"parent_subject_id": "no-such-unit"}),
    ]:
        _refused(kind, org.x, message, _move(unit, **fields))
        assert _placement(unit) == [(org.x, org.a.entity, org.a.own)], fields


@both_sessions
def test_a_unit_does_not_move_to_another_organisation(client, org, kind):
    """Not even to a place that is valid there: what is recorded about the unit stays with its organisation."""
    unit = _saved(org, org.a, org.a.own)
    for fields in ({}, {"entity_id": org.c.entity}, {"entity_id": org.c.entity, "parent_subject_id": org.c.own},
                   {"entity_id": org.c.entity, "parent_subject_id": None}):
        _refused(kind, org.x, OTHER_ORGANISATION, _move(unit, tenant_id=org.y, **fields))
    assert _placement(unit) == [(org.x, org.a.entity, org.a.own)]


@both_sessions
def test_the_units_below_a_moved_unit_are_not_left_behind(client, org, kind):
    top = _saved(org, org.a, org.a.own)
    low = _saved(org, org.a, top)
    lowest = _saved(org, org.a, low)
    before = _placement(top, low, lowest)
    to_b = _move(top, entity_id=org.b.entity, parent_subject_id=org.b.own)
    _refused(kind, org.x, LEFT_BEHIND, to_b)

    def only_the_next_level(db):
        to_b(db)
        _move(low, entity_id=org.b.entity)(db)
    _refused(kind, org.x, LEFT_BEHIND, only_the_next_level)
    assert _placement(top, low, lowest) == before
    with _session(kind, org.x) as db:  # the whole branch together
        only_the_next_level(db)
        _move(lowest, entity_id=org.b.entity)(db)
        db.commit()
    assert _placement(top, low, lowest) == [(org.x, org.b.entity, org.b.own), (org.x, org.b.entity, top),
                                            (org.x, org.b.entity, low)]
    with _session(kind, org.x) as db:  # or a unit goes back once nothing is under it
        _move(low, parent_subject_id=org.b.own)(db)
        _move(top, entity_id=org.a.entity, parent_subject_id=org.a.own)(db)
        db.commit()
    assert _placement(top, low) == [(org.x, org.a.entity, org.a.own), (org.x, org.b.entity, org.b.own)]


def test_a_unit_moves_within_its_entity_with_the_units_below_it(client, org):
    top, other = _saved(org, org.a, org.a.own), _saved(org, org.a, org.a.own)
    low = _saved(org, org.a, top)
    with _session("api", org.x) as db:
        _move(top, parent_subject_id=other)(db)
        db.commit()
    assert _placement(top, low) == [(org.x, org.a.entity, other), (org.x, org.a.entity, top)]


def test_a_parent_moved_by_somebody_else_is_checked_where_it_is_now(client, org):
    from app.models import Subject, UnitPlacementError
    parent = _saved(org, org.a, org.a.own)
    with _session("api", org.x) as db:
        remembered = db.get(Subject, parent)
        db.commit()
        with _session("operator", org.x) as other:
            _move(parent, entity_id=org.b.entity, parent_subject_id=org.b.own)(other)
            other.commit()
        assert remembered.entity_id == org.a.entity and db.get(Subject, parent) is remembered  # out of date by now
        db.add(_unit(org, org.a, parent))
        with pytest.raises(UnitPlacementError, match="another legal entity"):
            db.commit()


# ------------------------------------------------------------------------------------------- what is already recorded
def test_a_unit_misplaced_before_the_check_can_still_be_edited_and_corrected(client, org):
    from app.db import AdminSession
    from app.models import Subject
    unit = f"old-{org.tag}"
    with AdminSession() as db:  # as the route stored it before: written past the model
        db.execute(insert(Subject).values(subject_id=unit, tenant_id=org.x, entity_id=org.a.entity, active=True,
                                          subject_type="BUSINESS_UNIT", display_name="Old", parent_subject_id=org.b.own))
        db.commit()
    with _session("api", org.x) as db:
        _move(unit, display_name="Renamed", active=False)(db)
        db.commit()
    assert _placement(unit) == [(org.x, org.a.entity, org.b.own)]  # left as it is: nothing is corrected silently
    assert unit in {s["subject_id"] for s in client.get("/api/org/subjects", headers=H(org.cco)).json()}
    with _session("api", org.x) as db:
        _move(unit, parent_subject_id=org.a.own)(db)
        db.commit()
    assert _placement(unit) == [(org.x, org.a.entity, org.a.own)]


def test_records_made_before_a_move_keep_the_entity_they_were_made_under(client, org):
    from app.db import AdminSession
    from app.models import FactAssertion, OutboxEvent
    asset = _post(client, org, org.a.entity, org.a.unit, "AI_ASSET").json()["subject_id"]

    def recorded():
        with AdminSession() as db:
            return ([(f.revision_id, f.entity_id, f.value_text, f.record_to_seq) for f in db.execute(
                         select(FactAssertion).where(FactAssertion.subject_id == asset)).scalars()],
                    [(e.event_id, e.entity_id) for e in db.execute(
                        select(OutboxEvent).where(OutboxEvent.aggregate_id == asset)).scalars()])
    r = client.post(f"/api/subjects/{asset}/facts", headers=H(org.cco), json={
        "fact_key": "ai.role", "value": "DEPLOYER", "valid_from": "2026-01-01T00:00:00Z"})
    assert r.status_code == 200, r.text
    facts, events = before = recorded()
    assert {f[1] for f in facts} == {e[1] for e in events} == {org.a.entity}
    history = client.get(f"/api/subjects/{asset}/facts/history", headers=H(org.cco)).json()
    _refused("api", org.x, OTHER_ENTITY, _move(asset, entity_id=org.b.entity))
    with _session("api", org.x) as db:
        _move(asset, entity_id=org.b.entity, parent_subject_id=org.b.unit)(db)
        db.commit()
    assert _placement(asset) == [(org.x, org.b.entity, org.b.unit)]
    assert recorded() == before
    assert client.get(f"/api/subjects/{asset}/facts/history", headers=H(org.cco)).json() == history


def test_every_unit_of_the_seeded_organisation_is_under_its_own_entity(client):
    from app.db import AdminSession
    from app.models import LegalEntity, Subject
    from app.seed import DEMO_TENANT_ID
    with AdminSession() as db:
        entities = dict(db.execute(select(LegalEntity.entity_id, LegalEntity.tenant_id)).all())
        units = {s.subject_id: s for s in db.execute(select(Subject).where(Subject.tenant_id == DEMO_TENANT_ID)).scalars()}
    assert {"subj-bu-payments", "subj-act-payments", "subj-env-prod-eu", "subj-ai-payables"} <= set(units)
    for s in units.values():
        assert entities[s.entity_id] == s.tenant_id
        assert s.parent_subject_id is None or units[s.parent_subject_id].entity_id == s.entity_id
