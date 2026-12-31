"""GET /outbox and GET /ledger are bounded, and every record stays reachable by cursor; GET /evidence and
GET /ipe/source-runs can be read in pages (SQLite and PostgreSQL).

Controlling text: ZA-API-001 §04 collection envelope, §11; API-REQ-012 "Cursor pagination MUST use a stable total order
and MUST preserve temporal/projection context across pages"; API-REQ-023 filters are allowlisted and typed.

Defects corrected:
  * GET /outbox had no maximum: one request could read the whole table.
  * GET /ledger had neither bound: any number of rows, and `limit=-1` was an error 500 on PostgreSQL (LIMIT must not be
    negative) and the whole ledger on SQLite.
  * Nothing older than the page could be read, so a ledger longer than it could not be reviewed event by event.
  * Outbox events recorded with one record sequence had no order among themselves.
  * GET /evidence and GET /ipe/source-runs, which every connector run makes longer, could only be read whole, with two or
    more queries for every row.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from conftest import H, add_principal

MAX = 200
TOTAL = 230  # more than one page may hold


def _organisation(db, name: str) -> tuple[str, str]:
    from app.db import CELL_ID
    from app.models import LegalEntity, Tenant, new_id
    tid, reader = new_id(), f"olp-{uuid.uuid4().hex[:24]}"
    db.add(Tenant(tenant_id=tid, legal_name=f"{name} {reader}", contracting_region="EU", status="ACTIVE"))
    db.flush()
    db.add(LegalEntity(tenant_id=tid, legal_name=f"{name} Ltd", country="GB", home_cell_id=CELL_ID))
    db.flush()
    add_principal(db, actor_id=reader, tenant_id=tid, actor_type="HUMAN", display_name=reader,
                  email=f"{reader}@olp.example", roles=["CCO"])
    return tid, reader


# Registered types (EVT-REQ-008), with the least their contracts accept (app/events.py).
EVENTS = {"assurance.issue_created": ("Issue", {"issue_type": "PROBE", "severity": "LOW"}),
          "assurance.issue_transitioned": ("Issue", {"from_state": "OPEN", "to_state": "TRIAGED"}),
          "entity.registered": ("LegalEntity", {"home_cell_id": "cell"})}


def _event(db, event_type: str, aggregate_id: str, tenant_id: str, **kw) -> None:
    from app.platform import emit
    aggregate_type, payload = EVENTS[event_type]
    emit(db, event_type=event_type, aggregate_type=aggregate_type, aggregate_id=aggregate_id, tenant_id=tenant_id,
         payload=payload, **kw)


@pytest.fixture(scope="module")
def org(client):
    """An organisation with TOTAL outbox events (three of them recorded with one record sequence) and TOTAL ledger
    events, and another organisation with one of each."""
    from app.db import AdminSession
    from app.models import EvidenceLedgerEvent
    from app.platform import next_record_seq

    def fill(db, tid: str, n: int) -> None:
        for i in range(n):
            db.add(EvidenceLedgerEvent(
                tenant_id=tid, ledger_seq=i + 1, evidence_id=f"olp-evidence-{i}",
                event_type="VERIFIED" if i % 5 else "CAPTURED", previous_event_hash=f"{i:064x}", event_hash=f"{i + 1:064x}",
                canonical_event_body={}, actor_id="olp", record_batch_id="olp"))
        for i in range(n - 3 if n > 3 else n):
            _event(db, "assurance.issue_transitioned" if i % 2 else "assurance.issue_created", f"{i}", tid)
        if n > 3:
            shared = next_record_seq(db)
            for i in range(3):
                _event(db, "entity.registered", f"shared-{i}", tid, record_seq=shared)
    with AdminSession() as db:
        (a, a_reader), (b, b_reader) = _organisation(db, "Pages A"), _organisation(db, "Pages B")
        db.commit()
        fill(db, a, TOTAL)
        fill(db, b, 1)
        db.commit()
    return SimpleNamespace(a=a, b=b, reader=a_reader, other=b_reader)


def _get(client, path: str, actor: str, expect: int = 200, **params):
    r = client.get(f"/api{path}", params=params, headers=H(actor))
    assert r.status_code == expect, r.text
    return r.json()


@pytest.mark.parametrize("path", ["/outbox", "/ledger"])
@pytest.mark.parametrize("limit", ["-1", "0", str(MAX + 1), "10000", "x"])
def test_a_limit_outside_the_page_bounds_is_refused(client, org, path, limit):
    _get(client, path, org.reader, 422, limit=limit)


def test_the_plain_answers_are_what_they_were(client, org):
    """Existing consumers: a bare list of the 100 newest events; the ledger object with its 200 newest events."""
    events = _get(client, "/outbox", org.reader)
    assert isinstance(events, list) and len(events) == 100
    assert [e["record_seq"] for e in events] == sorted((e["record_seq"] for e in events), reverse=True)
    assert len(_get(client, "/outbox", org.reader, limit=150)) == 150  # the Connectors screen's request
    ledger = _get(client, "/ledger", org.reader)
    assert {"head", "events", "checkpoints", "signer_key_id"} <= set(ledger)
    assert [e["ledger_seq"] for e in ledger["events"]] == list(range(TOTAL, TOTAL - MAX, -1))


def _walk(client, path: str, actor: str, limit: int, between=None, **params) -> list[dict]:
    items, page, extra = [], None, {"paged": "true"} if path == "/outbox" else {}
    while page is None or page["next_cursor"]:
        cursor = {"cursor": page["next_cursor"]} if page else {}
        d = _get(client, path, actor, limit=limit, **params, **extra, **cursor)
        got, page = (d["items"], d["page"]) if path == "/outbox" else (d["events"], d["events_page"])
        assert len(got) <= limit and page["limit"] == limit and page["has_more"] is (page["next_cursor"] is not None)
        items += got
        if between:
            between()
    return items


@pytest.mark.parametrize("limit", [7, 100, MAX])
def test_every_ledger_event_is_reached_once_in_order(client, org, limit):
    seen = _walk(client, "/ledger", org.reader, limit)
    assert [e["ledger_seq"] for e in seen] == list(range(TOTAL, 0, -1))
    assert {e["tenant_id"] for e in seen} == {org.a}


@pytest.mark.parametrize("limit", [2, 100, MAX])  # 2 splits the three events of one record sequence over two pages
def test_every_outbox_event_is_reached_once_while_others_are_recorded(client, org, limit):
    from app.db import AdminSession
    before = {e["event_id"] for e in _walk(client, "/outbox", org.reader, MAX)}

    def write():
        with AdminSession() as db:
            _event(db, "entity.registered", "later", org.a)
            db.commit()
    seen = [e["event_id"] for e in _walk(client, "/outbox", org.reader, limit, between=write)]
    assert len(seen) == len(set(seen)) and set(seen) == before


def test_filters_are_exact_and_typed(client, org):
    odd = _walk(client, "/outbox", org.reader, MAX, event_type="assurance.issue_created")
    assert len(odd) == 114 and {e["event_type"] for e in odd} == {"assurance.issue_created"}
    captured = _walk(client, "/ledger", org.reader, 20, event_type="CAPTURED")
    assert len(captured) == TOTAL // 5 and {e["event_type"] for e in captured} == {"CAPTURED"}
    for path, value in (("/outbox", "assurance.%"), ("/outbox", "x' OR 1=1"), ("/ledger", "captured"), ("/ledger", "%")):
        _get(client, path, org.reader, 422, event_type=value)


@pytest.mark.parametrize("path", ["/outbox", "/ledger"])
def test_a_cursor_belongs_to_its_organisation_list_filter_and_page_size(client, org, path):
    def cursor(p, **params):
        d = _get(client, p, org.reader, limit=5, **({"paged": "true"} if p == "/outbox" else {}), **params)
        return (d["page"] if p == "/outbox" else d["events_page"])["next_cursor"]
    mine = cursor(path)
    _get(client, path, org.reader, limit=5, cursor=mine)
    _get(client, path, org.other, 400, limit=5, cursor=mine)
    _get(client, path, org.reader, 400, limit=6, cursor=mine)
    _get(client, path, org.reader, 400, limit=5, cursor=mine[:-2] + "AA")
    _get(client, path, org.reader, 400, limit=5, cursor=cursor("/ledger" if path == "/outbox" else "/outbox"))
    _get(client, path, org.reader, 400, limit=5, cursor=mine,
         event_type="assurance.issue_created" if path == "/outbox" else "CAPTURED")


def test_another_organisation_sees_its_own_records_only(client, org):
    assert {e["tenant_id"] for e in _walk(client, "/outbox", org.other, 50)} == {org.b}
    assert [e["tenant_id"] for e in _walk(client, "/ledger", org.other, 50)] == [org.b]


# ------------------------------------------------------------------------------------------------ evidence, source runs
@pytest.fixture(scope="module")
def runs(client):
    """An organisation with seven connector runs, each with its evidence and IPE result, and three uploads; and another
    with nothing."""
    from app.db import AdminSession
    from app.engines import ipe
    from app.models import (ConnectorDefinition, ConnectorInstallation, ExtractionContractVersion, IPEPolicyVersion,
                            LegalEntity)
    from sqlalchemy import select
    from test_ipe_required_checks import _payload, _users
    with AdminSession() as db:
        (tid, reader), (_, other) = _organisation(db, "Pages C"), _organisation(db, "Pages D")
        owner = f"olp-owner-{reader[4:]}"
        add_principal(db, actor_id=owner, tenant_id=tid, actor_type="HUMAN", display_name=owner, roles=["CONTROL_OWNER"])
        entity = db.execute(select(LegalEntity.entity_id).where(LegalEntity.tenant_id == tid)).scalar_one()
        connector = db.execute(select(ConnectorDefinition).join(
            ExtractionContractVersion, ExtractionContractVersion.connector_id == ConnectorDefinition.connector_id)).scalars().first()
        i = ConnectorInstallation(tenant_id=tid, entity_id=entity, connector_id=connector.connector_id,
                                  granted_scopes=["Directory.Read.All"], credential_ref="vault://probe", schedule_days=1)
        db.add(i)
        db.flush()
        policy = db.execute(select(IPEPolicyVersion)).scalars().first()
        for n in range(7):
            ipe.execute_source_run(db, tenant_id=tid, installation=i, payload=_payload(_users(n + 1)), actor_id="olp",
                                   ipe_policy=policy)
        db.commit()
    for n in range(3):
        r = client.post("/api/evidence/upload", headers=H(owner), files={"file": ("e.txt", b"%d" % n, "text/plain")},
                        data={"entity_id": entity, "title": f"Upload {n}", "coverage_from": "2026-07-01T00:00:00Z",
                              "coverage_to": "2026-08-01T00:00:00Z"})
        assert r.status_code == 200, r.text
    return SimpleNamespace(evidence=10, runs=7, reader=reader, other=other)


LISTS = {"/evidence": "evidence", "/ipe/source-runs": "runs"}


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("limit", [1, 4, 200])
def test_the_pages_hold_exactly_what_the_whole_list_holds(client, runs, path, limit):
    whole = _get(client, path, runs.reader)
    assert isinstance(whole, list) and len(whole) == getattr(runs, LISTS[path])  # unchanged for existing consumers
    items, cursor = [], {}
    while cursor is not None:
        d = _get(client, path, runs.reader, limit=limit, **cursor)
        assert 0 < len(d["items"]) <= limit and d["page"]["has_more"] is (d["page"]["next_cursor"] is not None)
        items += d["items"]
        cursor = {"cursor": d["page"]["next_cursor"]} if d["page"]["next_cursor"] else None
    assert items == whole
    if path == "/ipe/source-runs":
        assert all(r["ipe"]["overall_result"] and r["connector"] for r in items)
    else:
        assert sum(bool(e.get("ipe_result")) for e in items) == runs.runs


@pytest.mark.parametrize("path", LISTS)
def test_these_lists_refuse_a_wrong_page_and_another_organisation(client, runs, path):
    for bad in ("0", "-1", "201", "x"):
        _get(client, path, runs.reader, 422, limit=bad)
    cursor = _get(client, path, runs.reader, limit=2)["page"]["next_cursor"]
    _get(client, path, runs.other, 400, limit=2, cursor=cursor)
    _get(client, path, runs.reader, 400, limit=3, cursor=cursor)
    assert _get(client, path, runs.other) == [] and _get(client, path, runs.other, limit=5)["items"] == []


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("params", [{}, {"limit": 200}])
def test_a_longer_list_needs_no_more_queries(client, runs, path, params):
    from sqlalchemy import event

    from app.db import engine
    seen = []

    def count(conn, cursor, statement, *_):
        seen.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        def queries(**p):
            seen.clear()
            _get(client, path, runs.reader, **p)
            return len(seen)
        assert queries(limit=5) == queries(limit=10)  # the first three items are uploads, without a run to look up
        assert queries(**params) <= 20
    finally:
        event.remove(engine, "before_cursor_execute", count)
