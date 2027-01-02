"""Ledger and outbox list limits (T4.8): GET /ledger and GET /outbox take a bounded `limit`, and a limit outside the
bounds is refused with 422 instead of reading the whole ledger or outbox. Nothing else about either list changes.

Pinned here:
  * Bounds: both take 1 to 200, as every paginated list (/ledger 200 by default, /outbox 100). T4.8 first allowed 0 to
    1000 ledger events and 10000 outbox events; since both lists have a cursor, older events are reached with it, not
    with a larger page. Before T4.8 /ledger took any integer: a negative limit returned the whole ledger on SQLite and
    was a server error on PostgreSQL. The defaults are unchanged, and the published contract states the bounds.
  * Reach: following the cursor from the first page lists every event of the organisation, once each, in the same order
    (the filters and the cursor's own rules are in tests/test_outbox_and_ledger_pages.py).
  * Order and completeness: a page is the organisation's newest `limit` events, newest first, with none skipped. Ledger
    events are consecutive ledger sequence numbers down from the head. Outbox events are the organisation's newest by
    record sequence, while another organisation's events are recorded in between.
  * Organisations: another organisation's events are never listed, at the largest page either.
  * PostgreSQL only: in A's database context, a request naming B's organisation reads none of B's ledger events, ledger
    head or outbox events at the largest page. In A's own context the lists are the API's.
"""
from __future__ import annotations

import json
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal

TAG = secrets.token_hex(3)
CAPTURES = 12  # evidence captured per organisation, alternating between the two (one ledger and one outbox event each)
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
MAX = 200  # the largest page of either list
BOUNDS = [(path, limit, status) for path in ("/api/ledger", "/api/outbox")
          for limit, status in ((-1, 422), (0, 422), (1, 200), (MAX, 200), (MAX + 1, 422), (100000, 422))]


@dataclass
class Org:
    name: str
    tenant: str
    entity: str
    cco: str
    evidence: list = field(default_factory=list)


def _org(name: str) -> Org:
    """An organisation of its own: a legal entity and its subject, and a Chief Compliance Officer."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    o = Org(name, f"tenant-lol-{name}-{TAG}", f"e-lol-{name}-{TAG}", f"lol-cco-{name}-{TAG}")
    subject = f"s-lol-{name}-{TAG}"
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name=f"LOL {name} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=o.entity, tenant_id=o.tenant, legal_name=f"LOL {name} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=subject))
        db.flush()
        db.add(Subject(subject_id=subject, tenant_id=o.tenant, entity_id=o.entity, subject_type="LEGAL_ENTITY",
                       display_name=f"LOL {name} AG"))
        add_principal(db, actor_id=o.cco, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.cco, roles=["CCO"])
        db.commit()
    return o


def _capture(o: Org) -> None:
    """Evidence captured as the engine captures it, in a transaction of its own: one ledger event and one outbox event."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    with AdminSession() as db:
        art = evd.capture_evidence(db, tenant_id=o.tenant, entity_id=o.entity, content=secrets.token_bytes(16),
                                   title="lol probe", content_type="application/octet-stream", origin_class="SYSTEM_DIRECT",
                                   acquisition_method="API", provenance_class="P1_SYSTEM_DIRECT",
                                   coverage_from=NOW - 200 * DAY, coverage_to=NOW - 100 * DAY, valid_until=NOW + 100 * DAY,
                                   actor_id=o.cco, source_system="probe")
        db.commit()
        o.evidence.append(art.evidence_id)


@pytest.fixture(scope="module")
def orgs(client):  # noqa: ARG001
    a, b = _org("a"), _org("b")
    for _ in range(CAPTURES):  # alternating, so each organisation's record sequences have the other's in between
        _capture(a)
        _capture(b)
    return {"a": a, "b": b}


def _get(client, path: str, o: Org, **params):
    r = client.get(path, params=params, headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _wire(value):
    """A value as these routes write it in a JSON response (FastAPI's encoder), read back."""
    from fastapi.encoders import jsonable_encoder
    return json.loads(json.dumps(jsonable_encoder(value)))


@contextmanager
def _api_session(context: Org, asked: Org | None = None):
    """A session as the API opens it (its session factory; the database context it signs for `context`'s Chief
    Compliance Officer) and the request context for `asked`'s organisation (`context`'s if not given)."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, context.tenant, context.cco)
        yield Ctx(db=db, actor=Actor(actor_id=context.cco, tenant_id=(asked or context).tenant, actor_type="HUMAN"))


def _own_events(o: Org) -> tuple[int, list[int], set[str], set[str]]:
    """The organisation's ledger head sequence, its outbox record sequences (newest first), and the IDs of its ledger and
    outbox events, read by tenant ID in an owner session."""
    from app.db import AdminSession
    from app.models import EvidenceLedgerEvent, OutboxEvent, TenantLedgerHead
    with AdminSession() as db:
        head = db.get(TenantLedgerHead, o.tenant).current_seq
        outbox = db.execute(select(OutboxEvent.event_id, OutboxEvent.record_seq).where(OutboxEvent.tenant_id == o.tenant)
                            .order_by(OutboxEvent.record_seq.desc())).all()
        ledger = set(db.execute(select(EvidenceLedgerEvent.event_id)
                                .where(EvidenceLedgerEvent.tenant_id == o.tenant)).scalars())
    return head, [s for _i, s in outbox], ledger, {i for i, _s in outbox}


# --------------------------------------------------------------------------------------------------------------- tests
@pytest.mark.parametrize("path,limit,status", BOUNDS)
def test_a_limit_outside_the_bounds_is_refused(client, orgs, path, limit, status):
    r = client.get(path, params={"limit": limit}, headers=H(orgs["a"].cco))
    assert r.status_code == status, r.text
    if status == 422:
        [problem] = r.json()["detail"]
        assert problem["loc"] == ["query", "limit"], problem
        assert problem["type"] == ("less_than_equal" if limit > 0 else "greater_than_equal"), problem


def test_the_published_contract_states_the_bounds_and_the_defaults(client):
    spec = client.app.openapi()

    def limit(path):
        [p] = [p for p in spec["paths"][path]["get"]["parameters"] if p["name"] == "limit"]
        return {k: p["schema"].get(k) for k in ("type", "minimum", "maximum", "default")}
    assert limit("/api/ledger") == {"type": "integer", "minimum": 1, "maximum": MAX, "default": 200}
    assert limit("/api/outbox") == {"type": "integer", "minimum": 1, "maximum": MAX, "default": 100}


def test_a_page_is_the_newest_events_in_order_with_none_skipped(client, orgs):
    a = orgs["a"]
    head, seqs, ledger_ids, outbox_ids = _own_events(a)
    assert head == CAPTURES and len(seqs) >= CAPTURES
    whole = _get(client, "/api/ledger", a)
    assert [e["ledger_seq"] for e in whole["events"]] == list(range(head, 0, -1))
    assert {e["event_id"] for e in whole["events"]} == ledger_ids
    for k in (1, 5, head, MAX):
        page = _get(client, "/api/ledger", a, limit=k)
        assert [e["ledger_seq"] for e in page["events"]] == list(range(head, max(head - k, 0), -1)), k
        assert page["events"] == whole["events"][:k]
        assert {x: page[x] for x in ("head", "checkpoints", "signer_key_id")} == \
            {x: whole[x] for x in ("head", "checkpoints", "signer_key_id")}
    for k in (1, 5, len(seqs), MAX):
        page = _get(client, "/api/outbox", a, limit=k)
        assert [e["record_seq"] for e in page] == seqs[:k], k
        assert {e["event_id"] for e in page} <= outbox_ids
    assert {e["event_id"] for e in _get(client, "/api/outbox", a, limit=MAX)} == outbox_ids
    assert _get(client, "/api/outbox", a) == _get(client, "/api/outbox", a, limit=100)


def test_the_cursor_reaches_every_older_event(client, orgs):
    a = orgs["a"]
    head, seqs, _ledger_ids, _outbox_ids = _own_events(a)
    for path, params, rows, page_of, key, expected in (
            ("/api/ledger", {}, "events", "events_page", "ledger_seq", list(range(head, 0, -1))),
            ("/api/outbox", {"paged": True}, "items", "page", "record_seq", seqs)):
        seen, cursor = [], None
        while True:
            page = _get(client, path, a, limit=5, **params, **({"cursor": cursor} if cursor else {}))
            assert 0 < len(page[rows]) <= 5
            seen += [e[key] for e in page[rows]]
            cursor = page[page_of]["next_cursor"]
            if cursor is None:
                break
        assert seen == expected, path


def test_another_organisations_events_are_never_listed(client, orgs):
    for me, other in (("a", "b"), ("b", "a")):
        o, x = orgs[me], orgs[other]
        _head, _seqs, ledger_ids, outbox_ids = _own_events(o)
        ledger = _get(client, "/api/ledger", o, limit=MAX)
        outbox = _get(client, "/api/outbox", o, limit=MAX)
        assert ledger["head"]["tenant_id"] == o.tenant
        assert {e["event_id"] for e in ledger["events"]} == ledger_ids
        assert {e["event_id"] for e in outbox} == outbox_ids
        assert {e["tenant_id"] for e in ledger["events"]} == {e["tenant_id"] for e in outbox} == {o.tenant}
        assert not {e["evidence_id"] for e in ledger["events"]} & set(x.evidence)
        assert not {e["aggregate_id"] for e in outbox} & set(x.evidence)


@pytest.fixture
def pg(client):  # noqa: ARG001
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def test_row_level_security_keeps_the_largest_page_to_the_organisation(client, orgs, pg):  # noqa: ARG001
    from app.models import EvidenceLedgerEvent, TenantLedgerHead
    from app.routers import core
    from app.routers import evidence as routes
    a, b = orgs["a"], orgs["b"]
    with _api_session(a, asked=b) as ctx:  # A's database context, a request naming B's organisation
        assert core.outbox(limit=MAX, cursor=None, event_type=None, ctx=ctx) == []
        assert ctx.db.get(TenantLedgerHead, b.tenant) is None
        assert ctx.db.execute(select(EvidenceLedgerEvent).where(EvidenceLedgerEvent.tenant_id == b.tenant)
                              .order_by(EvidenceLedgerEvent.ledger_seq.desc()).limit(MAX)).scalars().all() == []
    with _api_session(a) as ctx:  # A's own context: the API's lists
        assert _wire(core.outbox(limit=MAX, cursor=None, event_type=None, ctx=ctx)) == _get(client, "/api/outbox", a, limit=MAX)
        mine, api = _wire(routes.ledger(limit=MAX, cursor=None, event_type=None, ctx=ctx)), _get(client, "/api/ledger", a, limit=MAX)
        assert (mine["head"], mine["events"]) == (api["head"], api["events"]) and len(api["events"]) == CAPTURES
