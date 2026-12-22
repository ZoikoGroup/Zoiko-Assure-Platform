"""T4-03: GET /audit refuses a page larger than the maximum every paginated list already uses (runs on SQLite and
PostgreSQL).

GET /audit is the organisation's legacy plain-list audit read (100 newest records by default). Its `limit` had a lower
bound (1) but no upper one, so a caller could ask the database for any number of rows. It now takes AUDIT_PAGE_MAX
(200), the maximum GET /audit-events already enforces and the same value as LIST_PAGE_MAX, REQ_PAGE_MAX and
SUBJECT_APPLICABILITY_PAGE_MAX: a larger limit is refused with 422 exactly as zero and negative limits already were.
Everything else is unchanged: the default, the newest-first ordering, the plain-list response shape, the tenant scope
and who may read it.

GET /outbox and GET /ledger are not changed here (see the T4-03 report): an existing caller of /outbox asks for more
than 200, and /ledger belongs to the evidence area.
"""
import itertools

import pytest
from sqlalchemy import select

from conftest import H, add_principal

TAG = "t403"
_n = itertools.count(1)
EVENTS = 230  # more than the maximum, so a capped page is visibly a strict subset


def _tenant(db, name: str) -> str:
    from app.db import CELL_ID
    from app.models import LegalEntity, Tenant, new_id
    tid = new_id()
    db.add(Tenant(tenant_id=tid, legal_name=f"{name} {TAG} {next(_n)}", contracting_region="EU", status="ACTIVE"))
    db.flush()
    db.add(LegalEntity(tenant_id=tid, legal_name=f"{name} Ltd", country="GB", home_cell_id=CELL_ID))
    db.flush()
    return tid


def _actor(db, tenant_id: str | None, roles: list[str]) -> str:
    import uuid
    aid = f"{TAG}-{uuid.uuid4().hex[:24]}"  # org_actor.actor_id is varchar(36)
    add_principal(db, actor_id=aid, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Probe {aid}",
                  email=f"{aid}@limit-cap.example", roles=roles)
    return aid


@pytest.fixture(scope="module")
def orgs(client):
    """Organisation A with more audit records than one page may hold, a reader and a security administrator (no
    workforce read); organisation B with a reader and a few records of its own; a Super Admin (no organisation)."""
    from types import SimpleNamespace
    from app.db import AdminSession
    from app.platform import audit
    o = SimpleNamespace()
    with AdminSession() as db:
        o.a, o.b = _tenant(db, "Limit Cap A"), _tenant(db, "Limit Cap B")
        o.a_reader, o.a_tsa = _actor(db, o.a, ["CCO"]), _actor(db, o.a, ["TENANT_SECURITY_ADMIN"])
        o.b_reader, o.super = _actor(db, o.b, ["CCO"]), _actor(db, None, ["SUPER_ADMIN"])
        db.commit()
    with AdminSession() as db:  # after the principals, so every record below is newer than their provisioning
        for i in range(EVENTS):
            audit(db, action="probe.limit_cap", object_type="probe", object_id=f"a-{i}", tenant_id=o.a)
        for i in range(3):
            audit(db, action="probe.limit_cap", object_type="probe", object_id=f"b-{i}", tenant_id=o.b)
        db.commit()
    return o


def _newest(tenant_id: str, n: int) -> list[str]:
    """What GET /audit has always returned: the organisation's n newest records by record sequence."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent.id).where(AuditEvent.tenant_id == tenant_id)
                               .order_by(AuditEvent.record_seq.desc()).limit(n)).scalars())


def _get(client, actor=None, **params):
    return client.get("/api/audit", params=params, headers=H(actor) if actor else {})


def _refusal_types(r) -> set[str]:
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert all(d["loc"] == ["query", "limit"] for d in detail), detail
    return {d["type"] for d in detail}


# ------------------------------------------------------------------------------------------------ the maximum
def test_the_maximum_is_the_one_every_paginated_list_uses():
    from app.routers.applicability import SUBJECT_APPLICABILITY_PAGE_MAX
    from app.routers.assurance import LIST_PAGE_MAX
    from app.routers.catalog import REQ_PAGE_MAX
    from app.routers.core import AUDIT_PAGE_MAX
    assert AUDIT_PAGE_MAX == LIST_PAGE_MAX == REQ_PAGE_MAX == SUBJECT_APPLICABILITY_PAGE_MAX == 200


def test_the_published_contract_states_the_bounds():
    from app.main import app
    op = app.openapi()["paths"]["/api/audit"]["get"]
    (limit,) = [p for p in op["parameters"] if p["name"] == "limit"]
    assert (limit["in"], limit["required"]) == ("query", False)
    assert {k: limit["schema"][k] for k in ("type", "default", "minimum", "maximum")} == {
        "type": "integer", "default": 100, "minimum": 1, "maximum": 200}
    assert "no upper bound" not in op.get("description", "").lower()
    # GET /audit-events keeps its own default and the same maximum
    (ev_limit,) = [p for p in app.openapi()["paths"]["/api/audit-events"]["get"]["parameters"] if p["name"] == "limit"]
    assert {k: ev_limit["schema"][k] for k in ("default", "minimum", "maximum")} == {
        "default": 50, "minimum": 1, "maximum": 200}


# ------------------------------------------------------------------------------------------------ refused limits
@pytest.mark.parametrize("limit", [201, 202, 1000, 10000])
def test_a_limit_above_the_maximum_is_refused(client, orgs, limit):
    r = _get(client, orgs.a_reader, limit=limit)
    assert _refusal_types(r) == {"less_than_equal"}
    assert r.json()["detail"][0]["ctx"] == {"le": 200}


@pytest.mark.parametrize("limit", [0, -1, -200])
def test_zero_and_negative_limits_are_refused_as_before(client, orgs, limit):
    r = _get(client, orgs.a_reader, limit=limit)
    assert _refusal_types(r) == {"greater_than_equal"}
    assert r.json()["detail"][0]["ctx"] == {"ge": 1}


@pytest.mark.parametrize("limit", ["abc", "1.5", ""])
def test_a_non_integer_limit_is_refused_as_before(client, orgs, limit):
    assert _get(client, orgs.a_reader, limit=limit).status_code == 422


def test_a_refused_limit_reads_nothing_and_changes_nothing(client, orgs):
    before = _newest(orgs.a, EVENTS + 50)
    for limit in (201, 0, -1):
        assert _get(client, orgs.a_reader, limit=limit).status_code == 422
    assert _newest(orgs.a, EVENTS + 50) == before


# ------------------------------------------------------------------------------------------------ accepted limits
def test_the_default_is_unchanged(client, orgs):
    r = _get(client, orgs.a_reader)
    assert r.status_code == 200
    assert [e["id"] for e in r.json()] == _newest(orgs.a, 100)


def test_the_maximum_itself_is_accepted(client, orgs):
    r = _get(client, orgs.a_reader, limit=200)
    assert r.status_code == 200
    assert [e["id"] for e in r.json()] == _newest(orgs.a, 200)


@pytest.mark.parametrize("limit", [1, 2, 50, 99, 100, 101, 150, 199])
def test_in_range_limits_return_the_same_newest_first_page(client, orgs, limit):
    rows = _get(client, orgs.a_reader, limit=limit).json()
    assert [e["id"] for e in rows] == _newest(orgs.a, limit)
    seqs = [e["record_seq"] for e in rows]
    assert seqs == sorted(seqs, reverse=True) and len(set(seqs)) == len(seqs)


def test_a_limit_beyond_the_records_returns_them_all(client, orgs):
    rows = _get(client, orgs.b_reader, limit=200).json()
    assert [e["id"] for e in rows] == _newest(orgs.b, 200)
    assert 3 <= len(rows) < 200


def test_the_response_is_still_a_plain_list_of_full_records(client, orgs):
    from app.models import AuditEvent
    body = _get(client, orgs.a_reader, limit=200).json()
    assert isinstance(body, list)
    columns = {c.key for c in AuditEvent.__table__.columns}
    assert all(set(e) == columns for e in body)
    assert {e["tenant_id"] for e in body} == {orgs.a}
    assert all(e["recorded_at"].endswith("Z") for e in body)


# ------------------------------------------------------------------------------------------------ authorization
def test_each_organisation_still_reads_only_its_own_records(client, orgs):
    a_ids = {e["id"] for e in _get(client, orgs.a_reader, limit=200).json()}
    b_ids = {e["id"] for e in _get(client, orgs.b_reader, limit=200).json()}
    assert a_ids and b_ids and not a_ids & b_ids
    assert b_ids == set(_newest(orgs.b, 200))


@pytest.mark.parametrize("who,status", [("a_tsa", 403), ("super", 403), (None, 401)])
def test_callers_without_the_read_are_refused_as_before(client, orgs, who, status):
    actor = getattr(orgs, who) if who else None
    # The caller is refused before the limit is looked at, so an out-of-range limit tells a refused caller nothing.
    for limit in (None, 1, 200, 201, 10000, 0, -1):
        assert _get(client, actor, **({} if limit is None else {"limit": limit})).status_code == status, limit
