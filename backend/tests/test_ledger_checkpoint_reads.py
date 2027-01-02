"""Organisation checkpoint reads select the organisation's own checkpoints in the database (T4.11).

evidence_ledger_checkpoint has no tenant column and no RLS (open finding EIP-26): every organisation's checkpoints, and
the cell checkpoints, are in the one table. Before T4.11, tenant_checkpoints read every one of them, newest first, and
kept the organisation's own in Python (tenant_leaf), so GET /ledger, GET /evidence/{id}, POST /ledger/checkpoint and
package builds read and parsed the whole table, and slowed as other organisations checkpointed. It now selects the
organisation's own checkpoints in SQL, by tenant_leaf's test written for each database (_OWN_CHECKPOINT_SQL).
GET /ledger reads the newest 20 of them, and an organisation checkpoint or a package anchor reads the newest one, by
LIMIT. tenant_leaf is still applied to every row read. Schema, indexes, RLS and permissions are unchanged. Pinned here,
on SQLite and PostgreSQL 17:

  * Equivalence: the SQL test selects exactly the rows tenant_leaf accepts, over every shape a leaf list can take: cell
    checkpoints, an empty list, an object, a list of strings, a number or null as the tenant ID, near misses of the ID,
    a non-ASCII ID and quotes in the ID.
  * Same results: tenant_checkpoints returns what the full read returned, the same rows with the same leaves in the
    same order, with and without a limit, with 5,000 other organisations' and cell checkpoints in the table.
  * Same responses: GET /ledger, GET /evidence/{id} and POST /ledger/checkpoint respond byte for byte as with the full
    read, with other organisations' and cell checkpoints between the organisation's own.
  * Reads: those routes read the organisation's own checkpoints only (GET /ledger its newest 20 and POST its newest
    one), in one statement that carries the organisation's ID; tenant_leaf still sees each row read.
  * Organisations: an organisation is never shown another organisation's checkpoint or a cell checkpoint.
  * Windows: an organisation checkpoint's window starts where the organisation's own previous checkpoint ended, with
    other organisations' checkpoints, and a cell checkpoint holding the organisation's leaf, newer than that one.
  * PostgreSQL only: as the runtime role, in an organisation's signed database context, only the organisation's own
    checkpoints reach the application, with 5,000 other organisations' checkpoints in the table.

The rows this module adds directly are other organisations' checkpoints, cell checkpoints and leaf-list shapes, none of
them an existing organisation's own, each older than a real checkpoint taken after it, so no later checkpoint's window
starts from one. They are removed when the module ends (_remove_added). The 5,000-row volumes are added in transactions
that are rolled back.
"""
from __future__ import annotations

import json
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import bindparam, delete, event, insert, select, text

from conftest import H, add_principal

TAG = secrets.token_hex(3)
OWN = 22  # the organisation's own checkpoints: more than GET /ledger shows
LISTED = 20  # GET /ledger: the organisation's newest 20 checkpoints
FOREIGN = 12  # other organisations with checkpoints among the rows this module adds
VOLUME = 5_000  # other organisations' and cell checkpoints in a rolled-back volume (T4.1 measured with 5,000)
NO_NEW = {"message": "No new ledger events since this organisation's last checkpoint"}
HEAD_HASH = "ab" * 32
DEMO_CCO = "actor-cco"  # the demo organisation's Chief Compliance Officer


@dataclass
class Org:
    tenant: str
    entity: str
    cco: str
    evidence: list = field(default_factory=list)  # evidence IDs, one captured before each of its checkpoints
    checkpoints: list = field(default_factory=list)  # its own checkpoint IDs, oldest first
    foreign: dict = field(default_factory=dict)  # another organisation's tenant ID -> its checkpoint IDs, oldest first
    added: dict = field(default_factory=dict)  # every row this module added directly: checkpoint ID -> what it is


def _org() -> Org:
    """An organisation of its own: a legal entity and its subject, and a Chief Compliance Officer."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    o = Org(f"tenant-ckr-{TAG}", f"e-ckr-{TAG}", f"ckr-cco-{TAG}")
    subject = f"s-ckr-{TAG}"
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name="CKR Probe Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=o.entity, tenant_id=o.tenant, legal_name="CKR Probe AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=subject))
        db.flush()
        db.add(Subject(subject_id=subject, tenant_id=o.tenant, entity_id=o.entity, subject_type="LEGAL_ENTITY",
                       display_name="CKR Probe AG"))
        add_principal(db, actor_id=o.cco, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.cco, roles=["CCO"])
        db.commit()
    return o


def _capture(o: Org) -> str:
    """Evidence captured as the engine captures it, in a transaction of its own: it moves the organisation's ledger
    head."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        art = evd.capture_evidence(db, tenant_id=o.tenant, entity_id=o.entity, content=secrets.token_bytes(16),
                                   title="ckr probe", content_type="application/octet-stream",
                                   origin_class="SYSTEM_DIRECT", acquisition_method="API",
                                   provenance_class="P1_SYSTEM_DIRECT",
                                   coverage_from=now - timedelta(days=60), coverage_to=now - timedelta(days=30),
                                   valid_until=now + timedelta(days=90), actor_id=o.cco, source_system="probe")
        db.commit()
        return art.evidence_id


def _call(client, method: str, path: str, o: Org) -> bytes:
    r = client.request(method, path, headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.content


def _leaf(tenant, seq: int = 1) -> dict:
    from app.engines.evidence import leaf_hash
    return {"tenant_id": tenant, "head_seq": seq, "head_hash": HEAD_HASH,
            "leaf": leaf_hash(tenant, seq, HEAD_HASH) if isinstance(tenant, str) else HEAD_HASH}


def _row(checkpoint_id: str, leaves, created: datetime) -> dict:
    """A checkpoint row as this module adds it directly. It is not signed: no route verifies a checkpoint it does not
    show, and none of these is shown to any organisation."""
    from app.db import CELL_ID
    from app.engines.evidence import MERKLE_ALGORITHM
    return {"checkpoint_id": checkpoint_id, "cell_id": CELL_ID, "window_start": created, "window_end": created,
            "leaf_count": len(leaves) if isinstance(leaves, list) else 1, "leaves": leaves,
            "merkle_algorithm": MERKLE_ALGORITHM, "merkle_root": "0" * 64, "manifest_hash": "0" * 64,
            "cell_signature": "test row, not signed", "signer_key_id": "test", "tsa_status": "TSA_PENDING",
            "tsa_note": None, "worm_object_ref": "test", "status": "TSA_PENDING", "created_at": created}


def _shapes(t: str) -> dict:
    """Leaf lists that are not `t`'s own checkpoint, however close to one (tenant_leaf: exactly one leaf, an object
    whose tenant_id is the organisation's ID)."""
    other = f"tenant-ckr-other-{TAG}"
    return {"two leaves, its own first": [_leaf(t), _leaf(other)],
            "two leaves, its own second": [_leaf(other), _leaf(t)], "its leaf twice": [_leaf(t), _leaf(t, 2)],
            "an empty list": [], "an object": _leaf(t), "a list of its ID": [t], "a list in a list": [[_leaf(t)]],
            "no tenant_id": [{"tenant": t, "head_seq": 1}],
            "a null tenant_id": [_leaf(None)], "a number tenant_id": [_leaf(12345)], "a list tenant_id": [_leaf([t])],
            "its ID and a space": [_leaf(t + " ")], "its ID in capitals": [_leaf(t.upper())], "a JSON string": t,
            "a JSON number": 7, "JSON true": True}


def _full_read(db, tenant_id: str) -> list:
    """tenant_checkpoints as it was before T4.11, frozen here as the reference: every checkpoint in the cell, newest
    first, the organisation's own kept in Python."""
    from app.engines.evidence import tenant_leaf
    from app.models import LedgerCheckpoint
    rows = db.execute(select(LedgerCheckpoint).order_by(LedgerCheckpoint.created_at.desc())).scalars().all()
    return [(cp, leaf) for cp in rows if (leaf := tenant_leaf(cp, tenant_id)) is not None]


def _full_read_limited(db, tenant_id: str, *, limit: int | None = None) -> list:
    rows = _full_read(db, tenant_id)
    return rows if limit is None else rows[:limit]


def _ids(pairs) -> list:
    return [(cp.checkpoint_id, leaf) for cp, leaf in pairs]


def _own_sql(db, tenant_id: str):
    """The SQL test tenant_checkpoints applies, on its own."""
    from app.engines import evidence as evd
    own = evd._OWN_CHECKPOINT_SQL[db.get_bind().dialect.name]
    return text(own).bindparams(bindparam("checkpoint_tenant", tenant_id))


@contextmanager
def _rolled_back():
    from app.db import AdminSession
    with AdminSession() as db:
        try:
            yield db
        finally:
            db.rollback()


def _span(db, o: Org) -> tuple:
    """When the organisation took its first and its OWN-th checkpoint."""
    from app.models import LedgerCheckpoint
    return tuple(db.get(LedgerCheckpoint, c).created_at for c in (o.checkpoints[0], o.checkpoints[OWN - 1]))


def _volume(db, o: Org, tag: str) -> list:
    """VOLUME rows between the organisation's first and OWN-th checkpoints: 50 other organisations' own checkpoints,
    every 25th row a cell checkpoint (every 50th holding the organisation's leaf) and every 100th a leaf-list shape."""
    tenants = [f"tenant-ckr-{tag}{k:02d}-{TAG}" for k in range(50)]
    shapes = list(_shapes(o.tenant).values())
    first, last = _span(db, o)
    step = (last - first) / (VOLUME + 1)
    assert step >= timedelta(microseconds=1), "every row has a creation time of its own"
    rows = []
    for i in range(VOLUME):
        if i % 100 == 99:
            leaves = shapes[(i // 100) % len(shapes)]
        elif i % 25 == 24:
            named = {tenants[i % 50], tenants[(i + 1) % 50], *([o.tenant] if i % 50 == 49 else [])}
            leaves = [_leaf(t, i + 1) for t in sorted(named)]
        else:
            leaves = [_leaf(tenants[i % 50], i + 1)]
        rows.append(_row(f"ckr-{TAG}-{tag}{i:05d}", leaves, first + step * (i + 1)))
    return rows


@pytest.fixture(scope="module")
def world(client):
    """The organisation's OWN checkpoints, each taken through the API after an evidence capture. Between each two of
    them, rows added directly: a cell checkpoint holding the organisation's leaf at the later one's head (an evidence
    record shown a cell checkpoint instead of its own would show this one), 20 checkpoints of other organisations, and a
    leaf-list shape."""
    from app.db import AdminSession
    from app.models import LedgerCheckpoint
    o = _org()
    for _ in range(OWN):
        o.evidence.append(_capture(o))
        r = client.post("/api/ledger/checkpoint", headers=H(o.cco))
        assert r.status_code == 200, r.text
        o.checkpoints.append(r.json()["checkpoint_id"])
    foreign, shapes = [f"tenant-ckr-c{k:02d}-{TAG}" for k in range(FOREIGN)], list(_shapes(o.tenant).items())
    with AdminSession() as db:
        own = {cp.checkpoint_id: (cp.created_at, leaf["head_seq"]) for cp, leaf in _full_read(db, o.tenant)}
        assert list(own)[::-1] == o.checkpoints, "the organisation's own checkpoints, as it took them"
        rows, n = [], 0
        for i in range(1, OWN):
            (lo, _), (hi, seq) = own[o.checkpoints[i - 1]], own[o.checkpoints[i]]
            step = (hi - lo) / 24
            rows.append(_row(f"ckr-{TAG}-cell{i:02d}", [_leaf(o.tenant, seq), _leaf(foreign[i % FOREIGN], seq)],
                             lo + step))
            o.added[rows[-1]["checkpoint_id"]] = "cell"
            for j in range(2, 22):
                t = foreign[n % FOREIGN]
                rows.append(_row(f"ckr-{TAG}-f{n:04d}", [_leaf(t, n + 1)], lo + step * j))
                o.added[rows[-1]["checkpoint_id"]] = "foreign"
                o.foreign.setdefault(t, []).append(rows[-1]["checkpoint_id"])
                n += 1
            name, leaves = shapes[i % len(shapes)]
            rows.append(_row(f"ckr-{TAG}-s{i:02d}", leaves, lo + step * 23))
            o.added[rows[-1]["checkpoint_id"]] = name
        db.execute(insert(LedgerCheckpoint), rows)
        db.commit()
    yield o
    _remove_added(o)


def _remove_added(o) -> None:
    """The rows added directly name organisations and leaf shapes that no real checkpoint holds, so they do not outlive
    this module: the recovery check (app/recovery.py) reads every checkpoint of the installation. The table is
    append-only, so on PostgreSQL its owner suspends the triggers for this one delete."""
    from app.db import IS_POSTGRES, AdminSession
    from app.models import LedgerCheckpoint
    with AdminSession() as db:
        if IS_POSTGRES:
            db.execute(text("ALTER TABLE evidence_ledger_checkpoint DISABLE TRIGGER USER"))
        db.execute(delete(LedgerCheckpoint).where(LedgerCheckpoint.checkpoint_id.in_(sorted(o.added))))
        if IS_POSTGRES:
            db.execute(text("ALTER TABLE evidence_ledger_checkpoint ENABLE TRIGGER USER"))
        db.commit()


# --------------------------------------------------------------------------------------------------------- equivalence
def test_the_sql_test_selects_exactly_the_rows_tenant_leaf_accepts(client, world):
    from app.engines import evidence as evd
    from app.models import LedgerCheckpoint
    o = world
    unusual = [f"tenant-ckr-\u00fc-{TAG}", f"tenant-ckr-'q\"-{TAG}"]  # a non-ASCII ID; quotes, bound and never inlined
    with _rolled_back() as db:
        first, last = _span(db, o)
        rows = []
        for k, t in enumerate([o.tenant, *unusual]):
            for name, leaves in _shapes(t).items():
                rows.append(_row(f"ckr-{TAG}-q{len(rows):03d}", leaves, first + (last - first) * (len(rows) + 1) / 64))
            if k:  # the unusual IDs' own checkpoints
                rows += [_row(f"ckr-{TAG}-q{len(rows) + s:03d}", [_leaf(t, s + 1)],
                              last - timedelta(microseconds=k * 10 + s)) for s in range(3)]
        db.execute(insert(LedgerCheckpoint), rows)
        everything = db.execute(select(LedgerCheckpoint)).scalars().all()
        own = {}
        for t in [o.tenant, *unusual, f"tenant-ckr-other-{TAG}", o.tenant.upper(), o.tenant + " ", "12345", "7", "",
                  "x' OR '1'='1", json.dumps([o.tenant])]:  # a number or a list as the tenant ID is no ID's
            accepted = {cp.checkpoint_id for cp in everything if evd.tenant_leaf(cp, t) is not None}
            selected = set(db.execute(select(LedgerCheckpoint.checkpoint_id).where(_own_sql(db, t))).scalars())
            assert selected == accepted, (t, sorted(selected ^ accepted))
            assert _ids(evd.tenant_checkpoints(db, t)) == _ids(_full_read(db, t)), t
            own[t] = len(accepted)
    assert own[o.tenant] == OWN and [own[t] for t in unusual] == [3, 3]
    for t, shape in ((o.tenant.upper(), "its ID in capitals"), (o.tenant + " ", "its ID and a space")):
        # its near misses are those IDs' own checkpoints: here, and among the rows the module added
        assert own[t] == 1 + list(o.added.values()).count(shape), (t, own[t])
    assert not any(own[t] for t in ("12345", "7", "", "x' OR '1'='1", json.dumps([o.tenant]),
                                    f"tenant-ckr-other-{TAG}")), own


def test_tenant_checkpoints_returns_what_the_full_read_returned(client, world):
    from app.engines import evidence as evd
    from app.models import LedgerCheckpoint
    o = world
    with _rolled_back() as db:
        db.execute(insert(LedgerCheckpoint), _volume(db, o, "v"))
        compared = {}
        for t in [o.tenant, f"tenant-ckr-v00-{TAG}", f"tenant-ckr-v37-{TAG}", f"tenant-ckr-c03-{TAG}",
                  f"tenant-ckr-none-{TAG}"]:
            full = _ids(_full_read(db, t))
            assert _ids(evd.tenant_checkpoints(db, t)) == full, t
            for n in (0, 1, LISTED, len(full) + 1):
                assert _ids(evd.tenant_checkpoints(db, t, limit=n)) == full[:n], (t, n)
            compared[t] = len(full)
    assert compared[o.tenant] == OWN and compared[f"tenant-ckr-none-{TAG}"] == 0
    assert compared[f"tenant-ckr-v00-{TAG}"] > LISTED and compared[f"tenant-ckr-c03-{TAG}"] > 0, compared


# --------------------------------------------------------------------------------------------------------- the routes
def _paths(o: Org) -> list:
    shown = (o.evidence[0], o.evidence[1], o.evidence[OWN // 2], o.evidence[OWN - 1])
    return [("GET", "/api/ledger"), ("GET", "/api/ledger?limit=1"), *[("GET", f"/api/evidence/{e}") for e in shown],
            ("POST", "/api/ledger/checkpoint")]


def test_the_routes_respond_as_they_did_with_the_full_read(client, world, monkeypatch):
    from app import pagination
    from app.engines import evidence as evd
    o = world
    at = time.time()  # a next-page cursor states its expiry in whole seconds: both reads are made at one instant
    monkeypatch.setattr(pagination, "time", SimpleNamespace(time=lambda: at))
    now = {p: _call(client, *p, o) for p in _paths(o)}
    monkeypatch.setattr(evd, "tenant_checkpoints", _full_read_limited)
    before = {p: _call(client, *p, o) for p in _paths(o)}
    monkeypatch.undo()
    assert before == now
    ledger = json.loads(now[("GET", "/api/ledger")])
    assert [c["checkpoint_id"] for c in ledger["checkpoints"]] == o.checkpoints[::-1][:LISTED]
    assert json.loads(now[("GET", "/api/ledger?limit=1")])["checkpoints"] == ledger["checkpoints"]
    for i in (0, 1, OWN // 2, OWN - 1):  # the earliest of its own checkpoints that covers it
        shown = json.loads(now[("GET", f"/api/evidence/{o.evidence[i]}")])["checkpoint"]
        assert shown["checkpoint_id"] == o.checkpoints[i], i
    assert json.loads(now[("POST", "/api/ledger/checkpoint")]) == NO_NEW


@contextmanager
def _statements():
    """Every statement the API's sessions send, with its parameters."""
    from app.db import engine
    sent = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        sent.append((statement, parameters))
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _values(parameters) -> list:
    return list(parameters.values()) if isinstance(parameters, dict) else list(parameters or ())


@pytest.mark.parametrize("method,path,limit", [("GET", "/api/ledger", LISTED), ("POST", "/api/ledger/checkpoint", 1),
                                               ("GET", "evidence", None)], ids=["ledger", "checkpoint", "evidence"])
def test_the_routes_read_the_organisations_own_checkpoints_only(client, world, monkeypatch, method, path, limit):
    from app.engines import evidence as evd
    o = world
    real, parsed = evd.tenant_leaf, []
    monkeypatch.setattr(evd, "tenant_leaf", lambda cp, t: parsed.append(cp.checkpoint_id) or real(cp, t))
    with _statements() as sent:
        _call(client, method, f"/api/evidence/{o.evidence[0]}" if path == "evidence" else path, o)
    reads = [(s, p) for s, p in sent if "evidence_ledger_checkpoint" in s]
    assert len(reads) == 1, reads  # one statement reads checkpoints
    statement, parameters = reads[0]
    assert o.tenant in _values(parameters), parameters  # and names the organisation
    newest = o.checkpoints[::-1]
    assert parsed == (newest if limit is None else newest[:limit])  # tenant_leaf sees each row read: its own only
    if limit is None:
        assert " LIMIT " not in statement
    else:
        assert " LIMIT " in statement and limit in _values(parameters), parameters


def test_no_organisation_is_shown_another_organisations_or_a_cell_checkpoint(client, world):
    from app.db import AdminSession
    from app.engines import evidence as evd
    o = world
    demo = client.get("/api/ledger", headers=H(DEMO_CCO))
    assert demo.status_code == 200, demo.text
    assert not {c["checkpoint_id"] for c in demo.json()["checkpoints"]} & (set(o.checkpoints) | set(o.added))
    shown = json.loads(_call(client, "GET", "/api/ledger", o))["checkpoints"]
    assert {c["checkpoint_id"] for c in shown} <= set(o.checkpoints)
    with AdminSession() as db:
        assert [cp.checkpoint_id for cp, _ in evd.tenant_checkpoints(db, o.tenant)] == o.checkpoints[::-1]
        for t, ids in o.foreign.items():  # another organisation's own: its single-leaf checkpoints, never a cell one
            assert [cp.checkpoint_id for cp, _ in evd.tenant_checkpoints(db, t)] == ids[::-1], t
        assert evd.tenant_checkpoints(db, f"tenant-ckr-other-{TAG}") == []  # named only in two-leaf shapes


def test_an_organisation_checkpoint_starts_where_its_own_previous_one_ended(client, world):
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.models import LedgerCheckpoint, TenantLedgerHead
    o = world
    previous = json.loads(_call(client, "GET", "/api/ledger", o))["checkpoints"][0]
    assert previous["checkpoint_id"] == o.checkpoints[-1]
    with AdminSession() as db:  # newer than it: other organisations' checkpoints, and a cell holding its leaf ahead
        start = db.get(LedgerCheckpoint, o.checkpoints[-1]).created_at
        now = datetime.now(timezone.utc) if start.tzinfo else datetime.now(timezone.utc).replace(tzinfo=None)
        step = (now - start) / 8
        assert step > timedelta(0)
        newer = [_row(f"ckr-{TAG}-n{k}", [_leaf(f"tenant-ckr-c{k:02d}-{TAG}", 10 ** 6)], start + step * (k + 1))
                 for k in range(5)]
        newer.append(_row(f"ckr-{TAG}-ncell", [_leaf(o.tenant, 10 ** 6), _leaf(f"tenant-ckr-other-{TAG}", 10 ** 6)],
                          start + step * 7))
        db.execute(insert(LedgerCheckpoint), newer)
        db.commit()
    o.added.update({r["checkpoint_id"]: "newer" for r in newer})
    o.evidence.append(_capture(o))
    r = client.post("/api/ledger/checkpoint", headers=H(o.cco))  # a cell's leaf at a later head covers nothing of it
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["checkpoint_id"] not in o.added and out["window_start"] == previous["window_end"]
    o.checkpoints.append(out["checkpoint_id"])
    with AdminSession() as db:
        head, cp = db.get(TenantLedgerHead, o.tenant), db.get(LedgerCheckpoint, out["checkpoint_id"])
        assert [leaf["tenant_id"] for leaf in cp.leaves] == [o.tenant]
        assert cp.leaves[0]["head_seq"] == head.current_seq == head.last_checkpointed_seq
        assert [c.checkpoint_id for c, _ in evd.tenant_checkpoints(db, o.tenant, limit=1)] == [out["checkpoint_id"]]
    assert json.loads(_call(client, "POST", "/api/ledger/checkpoint", o)) == NO_NEW


# ------------------------------------------------------------------------------------------------------ PostgreSQL only
@pytest.fixture
def pg(client):  # noqa: ARG001
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


@contextmanager
def _api_session(tenant: str, actor: str):
    """A session as the API opens it: its session factory (the runtime role) and the database context it signs for
    `actor` in `tenant`, with the request context for the same organisation."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, tenant, actor)
        yield Ctx(db=db, actor=Actor(actor_id=actor, tenant_id=tenant, actor_type="HUMAN"))


def test_only_the_organisations_own_checkpoints_reach_the_runtime_role(client, world, pg):  # noqa: ARG001
    from app.db import admin_engine, engine
    from app.engines import evidence as evd
    from app.models import LedgerCheckpoint
    from app.routers import evidence as routes
    o = world
    returned = []

    def count(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        if "FROM evidence_ledger_checkpoint" in statement and statement.lstrip().upper().startswith("SELECT"):
            returned.append(cursor.rowcount)  # the rows the statement returned to the application
    with _api_session(o.tenant, o.cco) as ctx:
        assert ctx.db.execute(text("SELECT current_user")).scalar() == engine.url.username != admin_engine.url.username
        ctx.db.execute(insert(LedgerCheckpoint), _volume(ctx.db, o, "p"))  # rolled back below
        total = ctx.db.execute(select(LedgerCheckpoint.checkpoint_id)).all()
        event.listen(engine, "after_cursor_execute", count)
        try:
            newest = [cp.checkpoint_id for cp, _ in evd.tenant_checkpoints(ctx.db, o.tenant, limit=LISTED)]
            every = [cp.checkpoint_id for cp, _ in evd.tenant_checkpoints(ctx.db, o.tenant)]
            view = [c["checkpoint_id"] for c in routes.ledger(limit=1, cursor=None, event_type=None, ctx=ctx)["checkpoints"]]
        finally:
            event.remove(engine, "after_cursor_execute", count)
        ctx.db.rollback()
    assert len(total) > VOLUME + len(o.added)
    assert newest == view == o.checkpoints[::-1][:LISTED]
    assert every == o.checkpoints[::-1]
    assert returned == [LISTED, len(o.checkpoints), LISTED], returned
    with _api_session("tenant-zoiko-group", DEMO_CCO) as ctx:  # the demo organisation's context: none of these
        shown = {c["checkpoint_id"] for c in routes.ledger(limit=1, cursor=None, event_type=None, ctx=ctx)["checkpoints"]}
    assert not shown & (set(o.checkpoints) | set(o.added))
