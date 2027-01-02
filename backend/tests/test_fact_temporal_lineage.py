"""Fact-lineage temporal regression coverage: the bitemporal FactAssertion write and read paths (engines/facts.py
assert_fact / resolve_fact, POST and GET /subjects/{id}/facts).

Controlling text (ZA-TIM-001 v1.0):
  * §02, TIM-REQ-002: every valid range is canonical half-open [start, end); an empty range is prohibited; operational
    instants are normalised to UTC (a source offset is provenance only).
  * §03, TIM-REQ-005: a cell-local monotonic record_seq orders knowledge; one atomic temporal change is one
    record_batch_id (§03, §04).
  * §04-§05, TIM-REQ-007/008: a correction closes the prior record slice and inserts the replacement and surviving
    segments in one transaction; what Assure knew before stays queryable.
  * §06 and §11 correction join, TIM-REQ-006: a read at record cutoff K sees exactly the revisions with
    record_from_seq <= K < record_to_seq; a late-arriving fact is invisible before it was recorded.
  * §18, TIM-REQ-020: the revisions and their outbox events (fact.changed, temporal.retroactive_change_detected) commit
    in one transaction. TIM-REQ-021 and §23 Concurrency: current revisions of one lineage never overlap in valid time,
    also when corrections compete.
  * §18 RLS and §23 Security: a historical read never bypasses organisation isolation.

These tests pin today's behaviour, which the TASK-023 investigation found correct on SQLite and PostgreSQL 17; they
change none of it. Out of scope (owner decisions recorded by TASK-023): the RecordWatermark recorded_at representation
(TIM-ADR-01), record_seq on snapshots and control evaluations and "latest" ordering, perspective labels and read
defaults, database exclusion constraints, the FactAssertion conflict policy across sources (APP-ADR-05), the event
catalogue and RuleVersion overlap. The lineage key exercised here (organisation + subject + fact definition, every
overlap carved) is the current behaviour, not a decision on cross-source conflicts.

The module's own fact definition (FACT) is needed by no rule, so a write of it re-evaluates and locks nothing else: the
record sequence it takes is the only one, whatever other modules have published. One concurrency case uses the seeded
entity.established_in_eu, which published rules need, to cover the decision-scope locks a fact write with dependents
takes first. PostgreSQL-only tests (concurrent transactions, column limits) skip on SQLite with the reason the CI gate
requires.
"""
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-ftl-a-{TAG}", f"tenant-ftl-b-{TAG}"
CCO, CCO_B = f"ftl-cco-a-{TAG}", f"ftl-cco-b-{TAG}"
FACT = f"ftl.licensed_{TAG}"         # this module's BOOLEAN LEGAL_ENTITY fact: no rule needs it
EU = "entity.established_in_eu"      # seeded; needed by published rules (decision-scope locks on write)
US = timedelta(microseconds=1)
D = timedelta(days=30)
T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
T1, T2, T3 = T0 + D, T0 + 2 * D, T0 + 3 * D
MISSING = "UNKNOWN:MISSING_REQUIRED_FACT"
IST, PST = timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import FactDefinition, Tenant
    with AdminSession() as db:
        db.add(FactDefinition(key=FACT, label="Licensed (fact-lineage tests)", data_type="BOOLEAN",
                              subject_type="LEGAL_ENTITY", sensitivity="CUSTOMER_INTERNAL",
                              allowed_provenance=["P3_CUSTOMER_ATTESTED"], manual_attestation_policy="ALLOWED"))
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="FTL CCO A", roles=["CCO"])
        add_principal(db, actor_id=CCO_B, tenant_id=TB, actor_type="HUMAN", display_name="FTL CCO B", roles=["CCO"])
        db.commit()
    return True


@pytest.fixture
def pg(world):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # concurrent transactions, row locks and column limits; reason required by CI gate
    return True


# ------------------------------------------------------------------------------------------------------------- helpers
def _entity(name: str, tenant: str = TA) -> str:
    """A new legal entity of ``tenant`` and its LEGAL_ENTITY subject, with no facts, evaluations or dependents."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    u = f"{name}-{secrets.token_hex(2)}-{TAG}"
    sid, eid = f"s-ftl-{u}", f"e-ftl-{u}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=tenant, legal_name=f"{name} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=eid, subject_type="LEGAL_ENTITY", display_name=name))
        db.commit()
    return sid


def _fact(client, sid, value, valid_from, valid_to=None, *, kind="CREATE", reason=None, actor=CCO, key=FACT):
    """POST a fact. ``valid_from`` / ``valid_to`` are datetimes (sent in their own offset) or ready ISO strings."""
    body = {"fact_key": key, "value": value, "change_kind": kind,
            "valid_from": valid_from if isinstance(valid_from, str) else valid_from.isoformat()}
    if valid_to is not None:
        body["valid_to"] = valid_to if isinstance(valid_to, str) else valid_to.isoformat()
    if reason:
        body["reason"] = reason
    return client.post(f"/api/subjects/{sid}/facts", headers=H(actor), json=body)


def _ok(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def _revisions(sid, *, current_only: bool = True, key: str = FACT) -> list[dict]:
    """The subject's revisions of ``key`` as stored (instants as UTC), ordered by valid start, then revision ID."""
    from app.db import AdminSession
    from app.engines.facts import assertion_value
    from app.models import FactAssertion, FactDefinition
    from app.platform import ensure_utc
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == key)).scalars().one()
        q = select(FactAssertion).where(FactAssertion.subject_id == sid,
                                        FactAssertion.fact_definition_id == fd.fact_definition_id)
        if current_only:
            q = q.where(FactAssertion.record_to_seq.is_(None))
        rows = [{"rev": a.revision_id, "lineage": a.lineage_id, "vf": ensure_utc(a.valid_from),
                 "vt": ensure_utc(a.valid_to), "v": assertion_value(a), "rf": a.record_from_seq, "rt": a.record_to_seq,
                 "batch": a.record_batch_id, "kind": a.change_kind, "correction_of": a.correction_of_revision_id}
                for a in db.execute(q).scalars()]
    return sorted(rows, key=lambda r: (r["vf"], r["rev"]))


def _slices(sid, key: str = FACT) -> list[tuple]:
    """The current knowledge of the subject's fact: (valid_from, valid_to, value) per current revision."""
    return [(r["vf"], r["vt"], r["v"]) for r in _revisions(sid, key=key)]


def _no_overlap(slices) -> bool:
    """No two half-open [from, to) ranges share an instant (None = unbounded)."""
    for i, (af, at, _) in enumerate(slices):
        for bf, bt, _ in slices[i + 1:]:
            if (bt is None or af < bt) and (at is None or bf < at):
                return False
    return True


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _read(client, sid, valid_at, known_seq=None, actor=CCO):
    params = {"valid_at": valid_at.isoformat()}
    if known_seq is not None:
        params["known_seq"] = known_seq
    return client.get(f"/api/subjects/{sid}/facts", headers=H(actor), params=params)


def _value_at(client, sid, valid_at, known_seq=None, key: str = FACT):
    """The fact's value resolved at (valid_at, known_seq), or UNKNOWN:<reason>."""
    (row,) = [f for f in _ok(_read(client, sid, valid_at, known_seq))["facts"] if f["fact_key"] == key]
    res = row["resolution"]
    return res["value"] if res["known"] else f"UNKNOWN:{res['reason']}"


def _events(lineage) -> list[dict]:
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return [{"type": e.event_type, "seq": e.record_seq, "payload": e.payload} for e in db.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == lineage)
            .order_by(OutboxEvent.record_seq, OutboxEvent.event_type)).scalars()]


def _instant(v) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


# -------------------------------------------------------------------- half-open intervals and boundaries (TIM-REQ-002)
@pytest.fixture(scope="module")
def adjacent(client, world):
    """[T0, T1) true and [T1, T2) false, written as two independent CREATEs that share the boundary T1."""
    sid = _entity("adjacent")
    _ok(_fact(client, sid, True, T0, T1))
    _ok(_fact(client, sid, False, T1, T2))
    return sid


def test_adjacent_ranges_share_a_boundary_without_overlap_gap_or_closure(adjacent):
    assert _slices(adjacent) == [(T0, T1, True), (T1, T2, False)]
    # The second write did not overlap the first ([T0, T1) and [T1, T2) share no instant): nothing was closed.
    assert all(r["rt"] is None for r in _revisions(adjacent, current_only=False))


EDGES = [("t0-1us", T0 - US, MISSING), ("t0", T0, True), ("t1-1us", T1 - US, True), ("t1", T1, False),
         ("t1+1us", T1 + US, False), ("t2-1us", T2 - US, False), ("t2", T2, MISSING)]


@pytest.mark.parametrize("at,expected", [e[1:] for e in EDGES], ids=[e[0] for e in EDGES])
def test_reads_follow_half_open_boundaries_at_each_edge(client, adjacent, at, expected):
    """Start inclusive, end exclusive, at microsecond precision: T-1us, T and T+1us around every boundary."""
    assert _value_at(client, adjacent, at) == expected


SHAPES = [
    ("one_microsecond_overlap", (T0, T1, True), (T1 - US, T2, False), [(T0, T1 - US, True), (T1 - US, T2, False)]),
    ("nested", (T0, T3, True), (T1, T2, False), [(T0, T1, True), (T1, T2, False), (T2, T3, True)]),
    ("partial_overlap_at_start", (T1, T3, True), (T0, T2, False), [(T0, T2, False), (T2, T3, True)]),
    ("partial_overlap_at_end", (T0, T2, True), (T1, T3, False), [(T0, T1, True), (T1, T3, False)]),
    ("identical", (T0, T1, True), (T0, T1, False), [(T0, T1, False)]),
    ("covering", (T1, T2, True), (T0, T3, False), [(T0, T3, False)]),
    ("open_ended", (T0, None, True), (T1, None, False), [(T0, T1, True), (T1, None, False)]),
    ("open_ended_over_bounded", (T1, T2, True), (T0, None, False), [(T0, None, False)]),
]


@pytest.mark.parametrize("first,second,expected", [s[1:] for s in SHAPES], ids=[s[0] for s in SHAPES])
def test_an_overlapping_correction_is_carved_and_the_prior_knowledge_stays_readable(client, world, first, second,
                                                                                     expected):
    """TIM-REQ-021 / §05: the current revisions never overlap; the overlapped revision is closed at the correction's
    record sequence, unchanged (TIM-REQ-007), and a read at the earlier cutoff still returns it."""
    sid = _entity("shape")
    _ok(_fact(client, sid, first[2], first[0], first[1]))
    (old,) = _revisions(sid)
    k_before = _seq()
    _ok(_fact(client, sid, second[2], second[0], second[1], kind="CORRECTION", reason="regression"))
    k_after = _seq()
    current = _slices(sid)
    assert current == expected and _no_overlap(current)
    assert {r["rf"] for r in _revisions(sid)} == {k_after}
    closed = {r["rev"]: r for r in _revisions(sid, current_only=False)}[old["rev"]]
    assert (closed["vf"], closed["vt"], closed["v"], closed["rf"], closed["rt"]) == (
        first[0], first[1], first[2], old["rf"], k_after)
    inside_first = first[0] + timedelta(days=1)
    assert _value_at(client, sid, inside_first, k_before) == first[2]


def test_equivalent_non_utc_spellings_of_one_instant_are_one_boundary(client, world):
    """§02: instants are normalised to UTC; +05:30 and -08:00 spellings of T1 meet [T0, T1) exactly and carve at the
    same instant as the UTC spelling would."""
    sid = _entity("offsets")
    _ok(_fact(client, sid, True, T0, T1))
    _ok(_fact(client, sid, False, T1.astimezone(IST), T2.astimezone(PST)))
    assert _slices(sid) == [(T0, T1, True), (T1, T2, False)]
    assert all(r["rt"] is None for r in _revisions(sid, current_only=False))  # adjacency, not overlap
    _ok(_fact(client, sid, True, (T1 - US).astimezone(PST), (T1 + US).astimezone(IST), kind="CORRECTION",
              reason="regression"))
    current = _slices(sid)
    assert current == [(T0, T1 - US, True), (T1 - US, T1 + US, True), (T1 + US, T2, False)] and _no_overlap(current)
    for at in (T1, T1.astimezone(IST), T1.astimezone(PST)):
        assert _value_at(client, sid, at) is True
    for at in (T1 + US, (T1 + US).astimezone(PST)):
        assert _value_at(client, sid, at) is False


def test_an_empty_or_inverted_range_is_refused_and_writes_nothing(client, world):
    sid = _entity("empty")
    before, k = db_fingerprint(), _seq()
    assert _fact(client, sid, True, T0, T0).status_code == 422
    assert _fact(client, sid, True, T1, T0).status_code == 422
    assert _fact(client, sid, True, T1.astimezone(IST), T1.astimezone(PST)).status_code == 422  # one instant twice
    assert db_fingerprint() == before and _seq() == k
    _ok(_fact(client, sid, True, T0, T0 + US))  # the shortest non-empty range is accepted
    assert _slices(sid) == [(T0, T0 + US, True)]
    assert (_value_at(client, sid, T0), _value_at(client, sid, T0 + US)) == (True, MISSING)


# ------------------------------------------------------- one temporal change, one record sequence (TIM-REQ-005 / 020)
def test_one_write_is_one_record_seq_one_batch_and_its_events(client, world):
    sid = _entity("batch")
    k0 = _seq()
    _ok(_fact(client, sid, True, T0, T3))
    (first,) = _revisions(sid)
    assert first["rf"] == _seq() == k0 + 1 and first["kind"] == "CREATE"
    _ok(_fact(client, sid, False, T1, T2, kind="RETROACTIVE_CORRECTION", reason="regression"))
    k = _seq()
    assert k == first["rf"] + 1  # the whole correction consumed exactly one record sequence
    new = [r for r in _revisions(sid, current_only=False) if r["rf"] == k]
    assert len(new) == 3 and {r["rf"] for r in _revisions(sid)} == {k}
    assert len({r["batch"] for r in new}) == 1 and new[0]["batch"] != first["batch"]
    assert sorted(r["kind"] for r in new) == ["RETROACTIVE_CORRECTION", "SPLIT", "SPLIT"]
    (corr,) = [r for r in new if r["kind"] == "RETROACTIVE_CORRECTION"]
    assert corr["correction_of"] == first["rev"]
    (closed,) = [r for r in _revisions(sid, current_only=False) if r["rt"] is not None]
    assert closed["rev"] == first["rev"] and closed["rt"] == k
    assert {r["lineage"] for r in _revisions(sid, current_only=False)} == {first["lineage"]}
    evs = _events(first["lineage"])
    assert sorted((e["seq"], e["type"]) for e in evs) == [
        (first["rf"], "fact.changed"), (k, "fact.changed"), (k, "temporal.correction_recorded"),
        (k, "temporal.retroactive_change_detected")]
    created, changed = (next(e["payload"] for e in evs if (e["type"], e["seq"]) == ("fact.changed", seq)) for seq in (first["rf"], k))
    late = next(e["payload"] for e in evs if e["type"] == "temporal.retroactive_change_detected")
    assert (created["new_revisions"], created["closed_revisions"]) == ([first["rev"]], [])
    assert sorted(changed["new_revisions"]) == sorted(r["rev"] for r in new)
    assert changed["closed_revisions"] == [first["rev"]] and changed["change_kind"] == "RETROACTIVE_CORRECTION"
    assert changed["subject_id"] == sid and changed["fact_definition"] == FACT
    assert [_instant(v) for v in changed["valid_range"]] == [T1, T2]
    assert [_instant(v) for v in late["affected_valid_period"]] == [T1, T2]


@pytest.mark.parametrize("where", ["after_the_outbox_insert", "instead_of_the_outbox_insert"])
def test_a_failure_at_the_outbox_leaves_no_revision_event_or_record_sequence(client, world, monkeypatch, where):
    """TIM-REQ-020: the closure of the prior revision, the replacement segments and the event are one transaction."""
    import app.engines.facts as facts
    sid = _entity("atomic")
    _ok(_fact(client, sid, True, T0, T3))
    real = facts.emit

    def failing(db, **kw):
        if where == "after_the_outbox_insert":
            real(db, **kw)
            db.flush()
        raise RuntimeError("injected failure at the outbox")
    monkeypatch.setattr(facts, "emit", failing)
    before, k = db_fingerprint(), _seq()
    with pytest.raises(RuntimeError, match="injected failure at the outbox"):
        _fact(client, sid, False, T1, T2, kind="CORRECTION", reason="regression")
    monkeypatch.setattr(facts, "emit", real)
    assert db_fingerprint() == before and _seq() == k
    assert _slices(sid) == [(T0, T3, True)] and all(r["rt"] is None for r in _revisions(sid, current_only=False))
    _ok(_fact(client, sid, False, T1, T2, kind="CORRECTION", reason="regression"))  # a retry commits it once
    assert _slices(sid) == [(T0, T1, True), (T1, T2, False), (T2, T3, True)] and _seq() == k + 1


def test_a_database_refusal_of_the_event_row_rolls_back_the_revisions(client, world, pg, monkeypatch):
    """The same on the database side: PostgreSQL refuses the outbox row (an entity ID longer than its column) at flush,
    and the revisions written before it in the transaction are rolled back with it."""
    import app.engines.facts as facts
    sid = _entity("atomic-db")
    _ok(_fact(client, sid, True, T0, T3))
    real = facts.emit
    monkeypatch.setattr(facts, "emit", lambda db, **kw: real(db, **{**kw, "entity_id": "x" * 200}))
    before, k = db_fingerprint(), _seq()
    try:
        status = _fact(client, sid, False, T1, T2, kind="CORRECTION", reason="regression").status_code
    except Exception as e:  # noqa: BLE001 - the driver error may surface as raised or as a 500
        status = type(e).__name__
    monkeypatch.setattr(facts, "emit", real)
    assert status != 200
    assert db_fingerprint() == before and _seq() == k and _slices(sid) == [(T0, T3, True)]


# --------------------------------------------------------------------- historical reads on the record axis (TIM-REQ-006)
def test_a_read_at_cutoff_k_is_unchanged_by_later_writes_and_writes_nothing(client, world):
    sid = _entity("stable")
    _ok(_fact(client, sid, True, T0, T3))
    k = _seq()
    points = (T0 - US, T0, T1, T2, T3 - US, T3)
    at_k = [_ok(_read(client, sid, p, k))["facts"] for p in points]
    _ok(_fact(client, sid, False, T1, T2, kind="RETROACTIVE_CORRECTION", reason="regression"))
    _ok(_fact(client, sid, False, T2, kind="PROSPECTIVE_CHANGE", reason="regression"))
    _ok(_fact(client, sid, True, T0 - D, T0, kind="LATE_ARRIVAL", reason="regression"))
    before = db_fingerprint()
    again = [_ok(_read(client, sid, p, k))["facts"] for p in points]
    assert again == at_k
    assert [_value_at(client, sid, p, k) for p in points] == [MISSING, True, True, True, True, MISSING]
    assert [_value_at(client, sid, p) for p in points] == [True, True, False, False, False, False]
    assert db_fingerprint() == before  # historical and current reads record nothing


def test_a_correction_is_invisible_at_k_minus_one_and_visible_at_its_own_k(client, world):
    """§11 correction join: AS_KNOWN_THEN excludes revisions first recorded after K, even where they reach the past."""
    sid = _entity("correction")
    k_empty = _seq()
    _ok(_fact(client, sid, True, T0))
    s1 = _seq()
    _ok(_fact(client, sid, False, T1, T2, kind="RETROACTIVE_CORRECTION", reason="regression"))
    s2 = _seq()
    inside, outside = T1 + timedelta(days=1), T3
    grid = {k: (_value_at(client, sid, inside, k), _value_at(client, sid, outside, k))
            for k in (k_empty, s1 - 1, s1, s2 - 1, s2)}
    assert grid[k_empty] == grid[s1 - 1] == (MISSING, MISSING)
    assert grid[s1] == grid[s2 - 1] == (True, True)
    assert grid[s2] == (False, True)
    assert (_value_at(client, sid, inside), _value_at(client, sid, outside)) == (False, True)


def test_a_late_arrival_is_invisible_before_it_was_recorded(client, world):
    """§05 LATE_ARRIVAL / §06: a fact recorded now for a past valid range is invisible to a read at an earlier K."""
    sid = _entity("late")
    _ok(_fact(client, sid, True, T0 - 2 * D, T0 - D, kind="LATE_ARRIVAL", reason="regression"))
    (r,) = _revisions(sid)
    assert r["kind"] == "LATE_ARRIVAL"
    at = T0 - D - timedelta(days=5)
    assert (_value_at(client, sid, at, r["rf"] - 1), _value_at(client, sid, at, r["rf"])) == (MISSING, True)
    assert _value_at(client, sid, T0 - D) == MISSING  # its end stays exclusive


def test_another_organisation_can_neither_read_any_coordinate_nor_write(client, world):
    sid = _entity("isolation")
    _ok(_fact(client, sid, True, T0))
    k = _seq()
    other = _entity("isolation-b", tenant=TB)
    _ok(_fact(client, other, False, T0, actor=CCO_B))
    before = db_fingerprint()
    for actor, target in ((CCO_B, sid), (CCO, other)):
        assert _read(client, target, T1, actor=actor).status_code == 404
        assert _read(client, target, T1, k, actor=actor).status_code == 404  # time travel does not bypass isolation
        assert client.get(f"/api/subjects/{target}/facts/history", headers=H(actor)).status_code == 404
        assert client.get(f"/api/subjects/{target}/facts/impact", headers=H(actor),
                          params={"fact_key": FACT, "valid_from": T1.isoformat()}).status_code == 404
        assert _fact(client, target, None, T1, kind="WITHDRAWAL", reason="x", actor=actor).status_code == 404
    assert db_fingerprint() == before  # refusals write nothing (denial audit rows are netted out)
    assert _slices(sid) == [(T0, None, True)] and _slices(other) == [(T0, None, False)]
    assert _value_at(client, sid, T1, k) is True


# ----------------------------------------------------------- concurrency on PostgreSQL (TIM-REQ-005 / 021, §23)
def _hold_after_record_seq(monkeypatch, names):
    """Each thread in ``names`` pauses right after it takes its record sequence (facts.next_record_seq), holding the
    cell's sequence row, until released. Returns {name: (taken, release)} events and the sequences taken."""
    import app.engines.facts as facts
    real = facts.next_record_seq
    gates = {n: (threading.Event(), threading.Event()) for n in names}
    taken: dict[str, int] = {}

    def holding(db):
        s = real(db)
        name = threading.current_thread().name
        if name in gates:
            taken[name] = s
            gates[name][0].set()
            assert gates[name][1].wait(60), f"{name} was never released"
        return s
    monkeypatch.setattr(facts, "next_record_seq", holding)
    return gates, taken


def _write_in_thread(sid, key, value, valid_from, out, pids, name):
    """One fact write through the endpoint function, in its own session (as one API request), recording its backend."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.routers.applicability import FactIn, assert_fact_ep
    from app.security import Ctx
    try:
        with SessionLocal() as db:
            set_principal(db, TA, CCO)
            pids[name] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            r = assert_fact_ep(sid, FactIn(fact_key=key, value=value, valid_from=valid_from, change_kind="CREATE"),
                               Ctx(db=db, actor=db.get(Actor, CCO)))
            out[name] = ("ok", [x["revision_id"] for x in r["revisions"]])
    except HTTPException as e:
        out[name] = (e.status_code, e.detail)
    except Exception as e:  # noqa: BLE001 - reported by the assertion, never swallowed silently
        out[name] = ("error", repr(e))


def _statement_blocked_by(pids, waiter: str, holder: str, timeout: float = 30.0) -> str:
    """The statement ``waiter``'s backend is waiting in while ``holder``'s backend blocks it (pg_blocking_pids), or ""
    if that never happens within the timeout."""
    from app.db import engine
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if waiter in pids and holder in pids:
            with engine.connect() as c:  # a new transaction each time: a fresh pg_stat_activity snapshot
                row = c.execute(text("SELECT :h = ANY(pg_blocking_pids(:w)), query FROM pg_stat_activity WHERE pid = :w"),
                                {"h": pids[holder], "w": pids[waiter]}).first()
            if row is not None and row[0]:
                return row[1]
        time.sleep(0.05)
    return ""


CONCURRENCY = [
    # (case id, same subject, fact key, the statement B waits in while A holds the record sequence)
    ("same_lineage_no_dependents", True, FACT, "UPDATE platform_record_sequence"),
    ("different_subjects", False, FACT, "UPDATE platform_record_sequence"),
    ("same_lineage_with_dependents", True, EU, "SELECT pg_advisory_xact_lock"),
]


@pytest.mark.parametrize("same_subject,key,waits_in", [c[1:] for c in CONCURRENCY], ids=[c[0] for c in CONCURRENCY])
def test_concurrent_overlapping_writes_serialise(client, world, pg, monkeypatch, same_subject, key, waits_in):
    """Writer A holds the cell's record sequence; writer B is blocked by A until A commits: on the sequence row itself
    for a fact no rule needs, or before it on A's decision-scope lock when the fact has dependents
    (applicability.lock_decisions takes those first). Either way B cannot take a number and the committed watermark
    does not move until A commits, so record order is commit order; B then reads A's revision and carves it (one
    lineage, no overlapping current revisions). A read at A's cutoff is the same before and after B commits."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.models import FactDefinition, Subject
    sa = _entity("race-a")
    sb = sa if same_subject else _entity("race-b")
    with AdminSession() as db:  # the precondition each case relies on: dependents (scope locks) or none
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == key)).scalars().one()
        plan = appl.fact_impact_plan(db, tenant_id=TA, holder=db.get(Subject, sa), fd=fd)
    assert bool(plan) == (key == EU), plan
    gates, taken = _hold_after_record_seq(monkeypatch, ["ftl-writer-a", "ftl-writer-b"])
    out: dict = {}
    pids: dict = {}
    k0 = _seq()
    a = threading.Thread(target=_write_in_thread, args=(sa, key, True, T0, out, pids, "ftl-writer-a"),
                         name="ftl-writer-a")
    b = threading.Thread(target=_write_in_thread, args=(sb, key, False, T1, out, pids, "ftl-writer-b"),
                         name="ftl-writer-b")
    try:
        a.start()
        assert gates["ftl-writer-a"][0].wait(60), out
        assert _seq() == k0  # A's number is not part of the committed watermark yet
        b.start()
        assert _statement_blocked_by(pids, "ftl-writer-b", "ftl-writer-a").startswith(waits_in), out
        assert not gates["ftl-writer-b"][0].is_set() and _seq() == k0
        gates["ftl-writer-a"][1].set()
        a.join(60)
        assert gates["ftl-writer-b"][0].wait(60), out
        k_a = taken["ftl-writer-a"]
        assert _seq() == k_a and taken["ftl-writer-b"] == k_a + 1
        read_before_b = _value_at(client, sb, T1 + timedelta(days=1), k_a, key=key)
        gates["ftl-writer-b"][1].set()
        b.join(60)
    finally:  # never leave a writer holding the cell's record sequence, whatever failed above
        for _, release in gates.values():
            release.set()
        for t in (a, b):
            if t.ident is not None:
                t.join(60)
    assert out["ftl-writer-a"][0] == "ok" and out["ftl-writer-b"][0] == "ok", out
    assert _seq() == taken["ftl-writer-b"]
    assert _value_at(client, sb, T1 + timedelta(days=1), k_a, key=key) == read_before_b
    assert _no_overlap(_slices(sa, key)) and _no_overlap(_slices(sb, key))
    if same_subject:
        assert read_before_b is True
        assert _slices(sa, key) == [(T0, T1, True), (T1, None, False)]
        revs = _revisions(sa, current_only=False, key=key)
        assert len({r["lineage"] for r in revs}) == 1
        (closed,) = [r for r in revs if r["rt"] is not None]
        assert (closed["rf"], closed["rt"]) == (k_a, k_a + 1)
    else:
        assert read_before_b == MISSING
        assert _slices(sa, key) == [(T0, None, True)] and _slices(sb, key) == [(T1, None, False)]
