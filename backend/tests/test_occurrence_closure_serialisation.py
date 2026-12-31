"""Occurrence scheduling is serialised with the attestation that closes its obligation (engines/governance.py
schedule_occurrence; engines/applicability.py attest and _close_obligation).

Controlling text and established contract:
  * ZA-DOM-001 §6.3 CLOSED: "Duty ended and no future occurrence remains". POST /api/obligations/{lineage}/occurrences
    refuses an occurrence falling due at or after a CLOSED revision's valid_to with 409 {"error": "OBLIGATION_CLOSED",
    "message": ...}; an occurrence that fell due while the duty applied is still recorded.
  * The decision-scope lock (engines/applicability.lock_decision: organisation, subject, obligation definition)
    serialises every writer of one determination lineage and its obligation, and is taken before the record sequence (the
    global lock order documented on engines/applicability.lock_decisions). A closing attestation holds it from before it
    reads the determination until it commits.

Pinned here:
  * scheduling takes that same lock once the obligation is found (404 unchanged) and before its record sequence, then
    reads the current revision again, so whichever of the two commits first the other sees. Scheduling that waited for a
    closure, or read the obligation just before a closure committed, is refused exactly as scheduling after the closure
    is (409 OBLIGATION_CLOSED) and writes nothing: no occurrence, occurrence event, audit row, outbox event or record
    sequence;
  * a closure arriving while scheduling holds the lock waits for it, then closes exactly as it does after an occurrence
    committed earlier (the result of the two run one after the other). Whether a closure should also end occurrences
    scheduled before it is not decided, and not changed here;
  * the lock is the obligation's own decision scope: another subject's scope does not block scheduling, and refusals
    that need no lock (another organisation, an unknown obligation, an empty window, missing rights) never wait for it;
  * sequential behaviour, organisation isolation and authorisation are unchanged.

The concurrency tests (PostgreSQL only: SQLite serialises writers and the lock is a no-op there) run two independent API
transactions. One is held at a hook point; that the other waits, and on what (the advisory decision lock, never the
record-sequence row), is read from pg_blocking_pids and pg_locks while it is held, never inferred from timing.
"""
from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from conftest import H, add_principal, attest_pins
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"OCS-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, TB = f"tenant-ocs-{TAG.lower()}", f"tenant-ocsb-{TAG.lower()}"
CCO, OWNER, AUDITOR, B_CCO = (f"ocs-{r}-{TAG.lower()}" for r in ("cco", "owner", "audit", "bcco"))
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
S: dict = {}


def NOW() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value) -> datetime:
    d = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------------------------------------------------ world
def _ast(t: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": f"{t}_{nid}", "operator": "EQ", "source_mappings": [f"sm_{t}_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{t}_{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{t}_{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        pred("eu", EU, "BOOLEAN", True), pred("kind", KIND, "ENUM", "CREDIT_INSTITUTION")]}


def _vectors() -> list[dict]:
    def vec(vid, cls, eu, kind, out):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
                "facts": {EU: eu, KIND: kind}, "expected_outcome": out}
    return [vec("P", "POSITIVE", True, "CREDIT_INSTITUTION", "APPLIES"),
            vec("N", "NEGATIVE", False, "CREDIT_INSTITUTION", "DOES_NOT_APPLY"),
            vec("U", "UNKNOWN", True, {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")]


@pytest.fixture(scope="module")
def world(client):
    """A published rule (APPLIES to EU credit institutions) for one obligation definition; organisation A (CCO, control
    owner, internal auditor) and organisation B (CCO)."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition, Tenant
    S["client"] = client
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Occurrence serialisation instrument", jurisdiction="EU",
                          authority="Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        for aid, tid, roles in ((CCO, TA, ["CCO"]), (OWNER, TA, ["CONTROL_OWNER"]), (AUDITOR, TA, ["INTERNAL_AUDIT"]),
                                (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Occurrence Act",
        "locator": f"OJ L {TAG}/ocs", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall report."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": INSTR, "requirement_key": f"OCS-{TAG}-REQ",
        "title": "Reporting requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "report",
             "regulated_object": "report", "timing": "periodic", "normalized_meaning": "Report periodically.",
             "evidence_expectation": "Report"}]})
    assert rv.status_code == 201, rv.text
    req = rv.json()
    assert client.post(f"/api/catalog/requirements/{req['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"OCS_{TAG}_A", title="Occurrence obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in req["provisions"]], subject_type="LEGAL_ENTITY",
                                 coverage_mode="ENCODED", schedule_kind="CONTINUOUS", material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    t, p = secrets.token_hex(3), req["provisions"][0]

    def m(sid):
        return {"source_mapping_id": sid, "requirement_version_id": req["requirement_version_id"],
                "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
                "source_fingerprint": src.json()["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": _vectors(),
        "valid_from": "2025-01-01", "change_class": "EXECUTABLE_OUTCOME",
        "source_mappings": [m(f"sm_{t}_root"), m(f"sm_{t}_eu"), m(f"sm_{t}_kind")]})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"ocs-{secrets.token_hex(4)}", "changelog": "ocs"})
    assert r.status_code == 200, r.text
    return True


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Concurrent transactions. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ---------------------------------------------------------------------------------------------------------- helpers
def _fact(sid, key, value, valid_from, change_kind="CREATE"):
    body = {"fact_key": key, "value": value, "valid_from": valid_from.isoformat(), "change_kind": change_kind}
    if change_kind != "CREATE":
        body["reason"] = "the entity changed its licence"
    r = S["client"].post(f"/api/subjects/{sid}/facts", headers=H(CCO), json=body)
    assert r.status_code == 200, r.text


def _evaluate(sid) -> dict:
    r = S["client"].post("/api/applicability/evaluations", headers=H(CCO),
                         json={"subject_id": sid, "obligation_definition_id": S["odef"]})
    assert r.status_code == 200, r.text
    return r.json()


def _adopted() -> dict:
    """A fresh EU credit institution of organisation A whose APPLIES determination is adopted: one ADOPTED, open-ended
    obligation (its decision scope: organisation A, this subject, the module's obligation definition)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    n = secrets.token_hex(4)
    sid, eid = f"s-ocs-{n}", f"e-ocs-{n}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name=f"OCS {n} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"OCS {n} Ltd"))
        db.commit()
    for key, value in ((EU, True), (KIND, "CREDIT_INSTITUTION")):
        _fact(sid, key, value, NOW() - timedelta(days=40))
    ev = _evaluate(sid)
    assert ev["outcome"] == "APPLIES", ev
    det = ev["current_determination"]["lineage_id"]
    r = S["client"].post(f"/api/applicability/determinations/{det}/attest", headers=H(CCO),
                         json={"decision": "ADOPT", "authority_basis": "Board delegation OCS",
                               **attest_pins(S["client"], H(CCO), det)})
    assert r.status_code == 200, r.text
    ob = r.json()["obligation"]
    assert (ob["lifecycle"], ob["valid_to"]) == ("ADOPTED", None), ob
    return {"sid": sid, "determination": det, "lineage": ob["lineage_id"], "start": _utc(ob["valid_from"])}


def _flagged(x) -> datetime:
    """The entity stops being a credit institution from yesterday: the newest evaluation is DOES_NOT_APPLY and flags the
    adopted determination for review. Returns where adopting it would close the obligation (its valid_to)."""
    _fact(x["sid"], KIND, "PAYMENT_INSTITUTION", NOW() - timedelta(days=1), change_kind="PROSPECTIVE_CHANGE")
    ev = _evaluate(x["sid"])
    assert ev["outcome"] == "DOES_NOT_APPLY", ev
    closing_at = _utc(ev["effective_at"])
    assert closing_at > x["start"]
    x["revision"] = _determination_revision(x)
    x["evaluation"] = ev["evaluation_id"]  # the newer evaluation that flagged it: the one the closure rests on
    return closing_at


def _determination_revision(x) -> str:
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination as D
    with AdminSession() as db:
        [cur] = db.execute(select(D).where(D.lineage_id == x["determination"], D.record_to_seq.is_(None))).scalars().all()
        assert (cur.state, cur.needs_review) == ("ADOPTED", True), (cur.state, cur.needs_review)
        return cur.revision_id


def _close(c, x):
    """Adopt the flagged DOES_NOT_APPLY revision: the attestation closes the obligation."""
    return c.post(f"/api/applicability/determinations/{x['determination']}/attest", headers=H(CCO),
                  json={"decision": "ADOPT", "authority_basis": "Board delegation OCS", "revision_id": x["revision"],
                        "evaluation_id": x["evaluation"]})


def _schedule(c, lineage, window_from, due_at, actor=CCO):
    return c.post(f"/api/obligations/{lineage}/occurrences", headers=H(actor),
                  json={"window_from": window_from.isoformat(), "due_at": due_at.isoformat()})


def _seq() -> int:
    from app.db import CELL_ID, AdminSession
    from app.models import RecordSequence
    with AdminSession() as db:
        row = db.get(RecordSequence, CELL_ID)
        return row.current_seq if row else 0


def _records(x, since: int) -> dict:
    """The obligation's revisions, its occurrences and occurrence events, organisation A's audit rows and outbox events
    recorded after `since`, and the record sequence."""
    from app.db import AdminSession
    from app.models import (AuditEvent, ObligationInstance as O, ObligationOccurrence as Occ,
                            ObligationOccurrenceEvent as OccEv, OutboxEvent)
    with AdminSession() as db:
        revs = db.execute(select(O).where(O.lineage_id == x["lineage"]).order_by(O.record_from_seq)).scalars().all()
        occs = db.execute(select(Occ).where(Occ.obligation_lineage_id == x["lineage"])).scalars().all()
        return {
            "revisions": [(o.lifecycle, None if o.valid_to is None else _utc(o.valid_to), o.record_from_seq, o.record_to_seq)
                          for o in revs],
            "occurrences": [(_utc(o.due_at), o.record_seq) for o in occs],
            "occurrence_events": [tuple(e) for e in db.execute(select(OccEv.event_type, OccEv.record_seq).where(
                OccEv.obligation_lineage_id == x["lineage"])).all()],
            "audit": sorted(((a, s) for a, s in db.execute(select(AuditEvent.action, AuditEvent.record_seq).where(
                AuditEvent.tenant_id == TA, AuditEvent.record_seq > since)).all()), key=lambda r: (r[1], r[0])),
            "outbox": sorted(((e, s) for e, s in db.execute(select(OutboxEvent.event_type, OutboxEvent.record_seq).where(
                OutboxEvent.tenant_id == TA, OutboxEvent.record_seq > since)).all()), key=lambda r: (r[1], r[0])),
            "record_seq": _seq()}


def _closed_refusal(valid_to: datetime) -> dict:
    return {"detail": {"error": "OBLIGATION_CLOSED", "message": "The obligation is closed; no occurrence can fall due "
                       f"after {_utc(valid_to).isoformat()}."}}


def _closure_only(after: dict, since: int) -> int:
    """`after` holds the closure's records and nothing from scheduling: the CLOSED revision closes the ADOPTED one at the
    closure's single record sequence, the only one taken after `since`; no occurrence, occurrence event, audit row or
    outbox event of scheduling exists. Returns that sequence."""
    [(adopted, _, _, closed_at), (closed, _, seq, current)] = after["revisions"]
    assert (adopted, closed, closed_at, current) == ("ADOPTED", "CLOSED", seq, None), after["revisions"]
    assert seq == since + 1 == after["record_seq"]
    assert after["occurrences"] == [] and after["occurrence_events"] == []
    assert after["audit"] == [("determination.attest", seq)]
    assert {s for _, s in after["outbox"]} == {seq}
    assert "obligation.occurrence_scheduled" not in {e for e, _ in after["outbox"]}
    return seq


# -------------------------------------------------------------------------------------------------------- the race
def _race(monkeypatch, *, first: str, hold: str) -> dict:
    """Transaction A (`first`: "close" or "schedule") is held at `hold`; transaction B (the other) runs meanwhile.

      close:    "before_seq" (inside attest, decision lock held, before its record sequence)
                "after_seq"  (record sequence also held, as it writes the CLOSED revision)
      schedule: "after_read" (it has read the current obligation and holds no lock yet)
                "before_seq" / "after_seq" (decision lock held; just before / just after its record sequence)

    Scheduling asks for an occurrence due 30 days after the closure boundary. Returns both responses, the lock types B
    queued on behind A (from pg_locks / pg_blocking_pids, read while A is held), whether B finished while A was held,
    and the records written."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.engines import governance as gov
    from app.main import app
    x = _adopted()
    closing_at = _flagged(x)
    since = _seq()
    c = TestClient(app, raise_server_exceptions=False)  # a deadlock would surface as a 500, not as a test-thread error
    tl, pids = threading.local(), {}
    held, release = threading.Event(), threading.Event()
    second = "schedule" if first == "close" else "close"

    def pause():  # in the request's worker thread, inside its own open transaction
        held.set()
        assert release.wait(60)

    def at(point: str) -> bool:
        return getattr(tl, "role", None) == first and hold == point and not held.is_set()

    def entry(role, real):
        def run(db, *a, **k):
            tl.role, tl.reads = role, 0
            pids[role] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            return real(db, *a, **k)
        return run

    real_read, real_gov_seq = gov._current_obligation, gov.next_record_seq
    real_appl_seq, real_close = appl.next_record_seq, appl._close_obligation

    def read(db, *a, **k):
        r = real_read(db, *a, **k)
        if getattr(tl, "role", None) == "schedule":
            tl.reads += 1
            if tl.reads == 1 and at("after_read"):
                pause()
        return r

    def gov_seq(db):
        if getattr(tl, "role", None) == "schedule" and at("before_seq"):
            pause()
        v = real_gov_seq(db)
        if getattr(tl, "role", None) == "schedule" and at("after_seq"):
            pause()
        return v

    def appl_seq(db):
        if getattr(tl, "role", None) == "close" and at("before_seq"):
            pause()
        return real_appl_seq(db)

    def close(db, *a, **k):
        if at("after_seq"):
            pause()
        return real_close(db, *a, **k)
    monkeypatch.setattr(gov, "schedule_occurrence", entry("schedule", gov.schedule_occurrence))
    monkeypatch.setattr(appl, "attest", entry("close", appl.attest))
    monkeypatch.setattr(gov, "_current_obligation", read)
    monkeypatch.setattr(gov, "next_record_seq", gov_seq)
    monkeypatch.setattr(appl, "next_record_seq", appl_seq)
    monkeypatch.setattr(appl, "_close_obligation", close)
    calls = {"schedule": lambda: _schedule(c, x["lineage"], closing_at, closing_at + timedelta(days=30)),
             "close": lambda: _close(c, x)}
    out: dict = {}
    a = threading.Thread(target=lambda: out.__setitem__(first, calls[first]()), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__(second, calls[second]()), daemon=True)
    waits: list[str] = []
    try:
        a.start()
        assert held.wait(60), f"{first} never reached its hold point ({hold})"
        b.start()
        deadline = time.monotonic() + 60
        with AdminSession() as admin:
            # B either completes on its own (it needs nothing A holds) or queues behind A; poll for one of the two.
            while time.monotonic() < deadline and b.is_alive():
                if second in pids:
                    waits = sorted(r[0] for r in admin.execute(text(
                        "SELECT locktype FROM pg_locks WHERE pid = :b AND NOT granted AND :a = ANY(pg_blocking_pids(:b))"),
                        {"a": pids[first], "b": pids[second]}).all())
                    if waits:
                        break
                admin.rollback()
                time.sleep(0.02)
        finished_while_held = not b.is_alive()
        assert waits or finished_while_held, f"{second} neither finished nor queued behind {first}"
    finally:
        release.set()
        a.join(60)
        b.join(60)
    assert not a.is_alive() and not b.is_alive()
    return {"schedule": out["schedule"], "close": out["close"], "waits": waits, "finished_while_held": finished_while_held,
            "x": x, "closing_at": closing_at, "since": since, "after": _records(x, since)}


@pytest.mark.parametrize("hold", ["before_seq", "after_seq"])
def test_scheduling_that_arrives_during_a_closure_waits_for_it_and_is_refused(client, world, pg, monkeypatch, hold):
    r = _race(monkeypatch, first="close", hold=hold)
    # It queued on the decision lock, its first lock, never reaching the record-sequence row the closure also holds.
    assert r["waits"] == ["advisory"] and not r["finished_while_held"]
    assert r["close"].status_code == 200, r["close"].text
    assert (r["schedule"].status_code, r["schedule"].json()) == (409, _closed_refusal(r["closing_at"]))
    _closure_only(r["after"], r["since"])


def test_scheduling_that_read_the_obligation_before_a_closure_committed_reads_it_again_and_is_refused(
        client, world, pg, monkeypatch):
    r = _race(monkeypatch, first="schedule", hold="after_read")
    # Scheduling held no lock yet, so the closure did not wait; the read scheduling made before it is not used.
    assert r["finished_while_held"] and r["waits"] == []
    assert r["close"].status_code == 200, r["close"].text
    assert (r["schedule"].status_code, r["schedule"].json()) == (409, _closed_refusal(r["closing_at"]))
    _closure_only(r["after"], r["since"])


@pytest.mark.parametrize("hold", ["before_seq", "after_seq"])
def test_a_closure_that_arrives_during_scheduling_waits_and_then_closes_after_it(client, world, pg, monkeypatch, hold):
    r = _race(monkeypatch, first="schedule", hold=hold)
    assert r["waits"] == ["advisory"] and not r["finished_while_held"]  # the closure's decision lock, held by scheduling
    assert (r["schedule"].status_code, r["close"].status_code) == (200, 200), (r["schedule"].text, r["close"].text)
    after, since = r["after"], r["since"]
    occ_seq = r["schedule"].json()["record_seq"]
    # Exactly the result of scheduling, then closing: the occurrence with its records and its event first, under one
    # record sequence (ZA-EVT-001 §02 recordseq), then the closure at the following one. Ending occurrences scheduled
    # before a closure is an open decision (DOM §6.3); the closure here does what it does after any committed occurrence.
    assert occ_seq == since + 1
    assert after["occurrences"] == [(r["closing_at"] + timedelta(days=30), occ_seq)]
    assert after["occurrence_events"] == [("SCHEDULED", occ_seq)]
    [(adopted, _, _, closed_at), (closed, valid_to, close_seq, current)] = after["revisions"]
    assert (adopted, closed, closed_at, current, valid_to) == ("ADOPTED", "CLOSED", close_seq, None, r["closing_at"])
    assert close_seq == occ_seq + 1 == after["record_seq"]
    assert after["audit"] == [("occurrence.schedule", occ_seq), ("determination.attest", close_seq)]
    assert ("obligation.occurrence_scheduled", occ_seq) in after["outbox"]
    assert {s for e, s in after["outbox"] if e != "obligation.occurrence_scheduled"} == {close_seq}


# ------------------------------------------------------------------------------------- PostgreSQL: the lock itself
def _hold_scope(tenant_id: str, subject_id: str):
    """A separate transaction holding one decision scope (as an attestation of that subject would); returns
    (session, backend pid). The caller rolls it back to release the lock."""
    from app.db import AdminSession
    from app.engines.applicability import lock_decision
    db = AdminSession()
    lock_decision(db, tenant_id, subject_id, S["odef"])
    return db, db.execute(text("SELECT pg_backend_pid()")).scalar()


def _request_in_thread(call):
    """Run one request in its own thread; returns (thread, result holder)."""
    out: dict = {}
    t = threading.Thread(target=lambda: out.__setitem__("r", call()), daemon=True)
    t.start()
    return t, out


def _blocked_by(holder_pid: int, t: threading.Thread) -> list[str]:
    """The lock types of any backend queued behind `holder_pid`, polled until one queues or `t` finishes."""
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    with AdminSession() as admin:
        while time.monotonic() < deadline and t.is_alive():
            rows = admin.execute(text("SELECT l.locktype FROM pg_locks l WHERE NOT l.granted "
                                      "AND :h = ANY(pg_blocking_pids(l.pid))"), {"h": holder_pid}).all()
            if rows:
                return sorted(r[0] for r in rows)
            admin.rollback()
            time.sleep(0.02)
    return []


def test_scheduling_waits_on_its_own_obligations_decision_scope_only(client, world, pg):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    x, other = _adopted(), _adopted()
    start = x["start"]
    # Another subject's scope held: scheduling for this obligation does not wait for it.
    db, pid = _hold_scope(TA, other["sid"])
    try:
        t, out = _request_in_thread(lambda: _schedule(c, x["lineage"], start, start + timedelta(days=10)))
        assert _blocked_by(pid, t) == []
        t.join(60)
        assert not t.is_alive() and out["r"].status_code == 200, out.get("r") and out["r"].text
    finally:
        db.rollback()
        db.close()
    # This obligation's scope held (organisation, subject, definition): scheduling queues on exactly that lock.
    db, pid = _hold_scope(TA, x["sid"])
    try:
        t, out = _request_in_thread(lambda: _schedule(c, x["lineage"], start, start + timedelta(days=20)))
        assert _blocked_by(pid, t) == ["advisory"] and t.is_alive()
    finally:
        db.rollback()
        db.close()
    t.join(60)
    assert out["r"].status_code == 200, out["r"].text
    assert len(_records(x, 0)["occurrences"]) == 2


def test_refusals_that_need_no_lock_never_wait_for_it(client, world, pg):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)
    x = _adopted()
    start = x["start"]
    db, pid = _hold_scope(TA, x["sid"])
    try:
        before = db_fingerprint()
        for call, status in (
                (lambda: _schedule(c, x["lineage"], start, start + timedelta(days=10), actor=B_CCO), 404),
                (lambda: _schedule(c, "no-such-obligation", start, start + timedelta(days=10)), 404),
                (lambda: _schedule(c, x["lineage"], start, start + timedelta(days=10), actor=AUDITOR), 403),
                (lambda: _schedule(c, x["lineage"], start, start), 422)):
            t, out = _request_in_thread(call)
            assert _blocked_by(pid, t) == []
            t.join(60)
            assert not t.is_alive() and out["r"].status_code == status, out.get("r") and out["r"].text
        assert db_fingerprint() == before
    finally:
        db.rollback()
        db.close()


# ---------------------------------------------------------------------------------- sequential (SQLite and PG)
def test_scheduling_on_an_open_obligation_is_recorded_as_before(client, world):
    x = _adopted()
    since = _seq()
    due = x["start"] + timedelta(days=30)
    r = _schedule(client, x["lineage"], x["start"], due, actor=OWNER)  # manage_controls
    assert r.status_code == 200, r.text
    o = r.json()
    assert (o["obligation_lineage_id"], o["tenant_id"], _utc(o["due_at"]), o["fulfilled_at"]) == (
        x["lineage"], TA, due, None)
    after = _records(x, since)
    seq = o["record_seq"]
    assert seq == since + 1 == after["record_seq"]  # one transition, one record sequence (ZA-EVT-001 §02 recordseq)
    assert after["occurrences"] == [(due, seq)] and after["occurrence_events"] == [("SCHEDULED", seq)]
    assert after["audit"] == [("occurrence.schedule", seq)]
    assert after["outbox"] == [("obligation.occurrence_scheduled", seq)]
    assert [rev[0] for rev in after["revisions"]] == ["ADOPTED"]


@pytest.mark.parametrize("offset", [timedelta(days=30), timedelta(0)], ids=["after the boundary", "at the boundary"])
def test_after_a_closure_an_occurrence_due_at_or_after_its_end_is_refused_and_writes_nothing(client, world, offset):
    x = _adopted()
    closing_at = _flagged(x)
    assert _close(client, x).status_code == 200
    before = db_fingerprint()
    r = _schedule(client, x["lineage"], closing_at - timedelta(days=1), closing_at + offset)
    assert (r.status_code, r.json()) == (409, _closed_refusal(closing_at))
    assert db_fingerprint() == before  # no occurrence, event, audit row, outbox event or record sequence


def test_after_a_closure_an_occurrence_that_fell_due_while_the_duty_applied_is_still_recorded(client, world):
    x = _adopted()
    closing_at = _flagged(x)
    assert _close(client, x).status_code == 200
    due = closing_at - timedelta(microseconds=1)
    r = _schedule(client, x["lineage"], x["start"] - timedelta(days=1), due)
    assert r.status_code == 200, r.text
    assert _records(x, 0)["occurrences"] == [(due, r.json()["record_seq"])]


def test_an_empty_window_is_refused_first_whatever_the_obligations_state(client, world):
    x = _adopted()
    before = db_fingerprint()
    r = _schedule(client, x["lineage"], x["start"], x["start"])
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "OCCURRENCE_WINDOW_EMPTY")
    assert db_fingerprint() == before
    closing_at = _flagged(x)
    assert _close(client, x).status_code == 200
    before = db_fingerprint()
    r = _schedule(client, x["lineage"], closing_at + timedelta(days=30), closing_at + timedelta(days=30))
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "OCCURRENCE_WINDOW_EMPTY")
    assert db_fingerprint() == before


def test_an_unknown_obligation_is_not_found_and_nothing_is_written(client, world):
    before = db_fingerprint()
    r = _schedule(client, "no-such-obligation", NOW(), NOW() + timedelta(days=1))
    assert (r.status_code, r.json()) == (404, {"detail": "obligation not found"})
    assert db_fingerprint() == before


def test_another_organisation_cannot_schedule_on_this_obligation(client, world):
    x = _adopted()
    before = db_fingerprint()
    r = _schedule(client, x["lineage"], x["start"], x["start"] + timedelta(days=10), actor=B_CCO)
    assert (r.status_code, r.json()) == (404, {"detail": "obligation not found"})
    assert db_fingerprint() == before


def test_a_principal_without_occurrence_rights_is_refused(client, world):
    x = _adopted()
    before = db_fingerprint()
    r = _schedule(client, x["lineage"], x["start"], x["start"] + timedelta(days=10), actor=AUDITOR)
    assert r.status_code == 403, r.text
    assert db_fingerprint() == before  # denial audit rows are excluded by db_fingerprint; every other write counted
