"""T2-04: an optional Idempotency-Key on snapshot, exception, compensation and occurrence creation.

Controlling text: ZA-API-001 §08 ("Scope is tenant + endpoint/operation class + key"; "Same key + same request returns
same authoritative result/reference. Same key + materially different body returns 409 `idempotency_conflict`"; "5xx
after unknown commit: Client retries with same key. Server resolves committed result rather than creating another
mutation"; "In progress: Concurrent duplicate may wait"); API-REQ-005 (a reused key with a materially different request
"MUST be rejected and MUST NOT create another" mutation); APP-REQ-016 ("derived workflow creation MUST be idempotent
under retries and concurrency"); ZA-STA-001 §20 test class "Idempotency: Duplicate evaluation/snapshot request". Task:
T2-04 of the 14 December 2026 backend plan ("Optional Idempotency-Key on snapshot, exception, compensation and
occurrence creation, using the existing pattern"; "Same key and body returns the first record; different body gives
409").

Before (16 December 2026): none of the four routes read the header. A retry after a lost answer created a second
snapshot, exception, compensation or occurrence, each with its own record sequence, audit record, event row and outbox
event, and a key reused with another request was ignored.

Now (routers/assurance.py, engines/idempotency.py unchanged, the semantics POST /test-runs, attestation, evaluation
and evidence-conflict opening already use): the request as the action reads it (instants in UTC) is bound to the key in
the organisation's scope; the same key and request return the record the first request created and write nothing; the
key with another request is 409 idempotency_conflict and writes nothing; a concurrent duplicate waits for the first
(PostgreSQL advisory lock, the first lock the request takes); the key is recorded in the creation's own transaction, so
a failed attempt leaves nothing and its retry creates the record once. Without a key nothing changes. A snapshot is
answered on retry with the stored, immutable snapshot (as GET /snapshots/{id} answers it); an exception, compensation
or occurrence with the record as GET reads it now.
"""
from __future__ import annotations

import re
import secrets
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint
from test_lock_order_concurrency import Gate, _blocked_by, deadlocks  # noqa: F401 - fixture

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-idc-{TAG}", f"tenant-idcb-{TAG}"
ENT, SUBJ, ENT_B, SUBJ_B = f"entity-idc-{TAG}", f"subj-idc-{TAG}", f"entity-idcb-{TAG}", f"subj-idcb-{TAG}"
OWNER, CCO, APPROVER = f"idc-owner-{TAG}", f"idc-cco-{TAG}", f"idc-approver-{TAG}"
OWNER_B, CCO_B = f"idcb-owner-{TAG}", f"idcb-cco-{TAG}"
MON, DEV = "C_AI_MONITORING_LOGS", "C_DEVICE_ATTESTATION"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEQUENCE = re.compile(r"^\s*UPDATE platform_record_sequence\b|FROM platform_record_sequence\b.*FOR UPDATE", re.S)


@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        for tid, eid, sid in ((TA, ENT, SUBJ), (TB, ENT_B, SUBJ_B)):
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{eid} AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY",
                           display_name=f"{eid} AG"))
        for aid, tid, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]), (APPROVER, TA, ["RISK_APPROVER"]),
                                (OWNER_B, TB, ["CONTROL_OWNER"]), (CCO_B, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


def _obligation(tenant=TA, entity=ENT, subject=SUBJ) -> str:
    """A fresh adopted obligation whose expression is one CONTROL leaf (MON), so each test counts only its own records."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    ast = {"node_type": "ALL", "node_id": "root", "children": [{"node_type": "CONTROL", "node_id": "leaf", "control_key": MON}]}
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=entity, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id, determination_revision_id="probe",
                                  attestation_id="probe", lifecycle="ADOPTED", valid_from=T0,
                                  record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=tenant, obligation_lineage_id=lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", valid_from=T0,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


# ------------------------------------------------------------------------------------------- the four operations
OPS = {
    "snapshot": dict(
        op="assurance_snapshot.create", id="snapshot_id", actor=CCO, outbox="assurance.snapshot_created",
        insert=re.compile(r"^\s*INSERT INTO assurance_snapshot\b"),
        url=lambda ln: f"/api/obligations/{ln}/snapshots",
        body=lambda ln: {"period_from": "2026-02-01T00:00:00Z", "period_to": "2026-03-01T00:00:00Z"},
        other=lambda ln: {"period_from": "2026-02-01T00:00:00Z", "period_to": "2026-04-01T00:00:00Z"},
        same=lambda ln: {"period_from": "2026-02-01T01:00:00+01:00", "period_to": "2026-03-01T00:00:00Z"}),
    "exception": dict(
        op="exception.request", id="exception_id", actor=OWNER, outbox="exception.requested",
        insert=re.compile(r"^\s*INSERT INTO assurance_exception_revision\b"),
        url=lambda ln: "/api/exceptions",
        body=lambda ln: {"target_type": "OBLIGATION", "target_id": ln, "reason": "Supplier outage under review",
                         "valid_from": "2026-03-01T00:00:00Z", "valid_to": "2026-04-01T00:00:00Z"},
        other=lambda ln: {"target_type": "OBLIGATION", "target_id": ln, "reason": "Another reason entirely",
                          "valid_from": "2026-03-01T00:00:00Z", "valid_to": "2026-04-01T00:00:00Z"},
        same=lambda ln: {"target_type": "OBLIGATION", "target_id": ln, "reason": "Supplier outage under review",
                         "valid_from": "2026-03-01T01:00:00+01:00", "valid_to": "2026-04-01T00:00:00Z"}),
    "compensation": dict(
        op="compensation.propose", id="compensation_id", actor=OWNER, outbox="compensation.submitted",
        insert=re.compile(r"^\s*INSERT INTO assurance_compensation_revision\b"),
        url=lambda ln: "/api/compensations",
        body=lambda ln: {"obligation_lineage_id": ln, "primary_control_key": MON, "compensating_control_keys": [DEV],
                         "equivalence_rationale": "Device attestation evidences the monitoring gap",
                         "valid_from": "2026-03-01T00:00:00Z", "valid_to": "2026-06-01T00:00:00Z"},
        other=lambda ln: {"obligation_lineage_id": ln, "primary_control_key": MON, "compensating_control_keys": [DEV],
                          "equivalence_rationale": "Device attestation evidences the monitoring gap",
                          "valid_from": "2026-03-01T00:00:00Z", "valid_to": "2026-07-01T00:00:00Z"},
        same=lambda ln: {"obligation_lineage_id": ln, "primary_control_key": MON, "compensating_control_keys": [DEV],
                         "equivalence_rationale": "Device attestation evidences the monitoring gap",
                         "valid_from": "2026-03-01T01:00:00+01:00", "valid_to": "2026-06-01T00:00:00Z"}),
    "occurrence": dict(
        op="occurrence.schedule", id="occurrence_id", actor=OWNER, outbox="obligation.occurrence_scheduled",
        insert=re.compile(r"^\s*INSERT INTO assurance_obligation_occurrence\b"),
        url=lambda ln: f"/api/obligations/{ln}/occurrences",
        body=lambda ln: {"window_from": "2026-03-01T00:00:00Z", "due_at": "2026-03-15T00:00:00Z"},
        other=lambda ln: {"window_from": "2026-03-01T00:00:00Z", "due_at": "2026-03-20T00:00:00Z"},
        same=lambda ln: {"window_from": "2026-03-01T01:00:00+01:00", "due_at": "2026-03-15T00:00:00Z"}),
}
NAMES = sorted(OPS)


def _post(c, name: str, lineage: str, body: dict | None = None, key: str | None = None, actor: str | None = None):
    o = OPS[name]
    headers = {**H(actor or o["actor"]), **({"Idempotency-Key": key} if key is not None else {})}
    return c.post(o["url"](lineage), headers=headers, json=body if body is not None else o["body"](lineage))


def _key() -> str:
    return f"idc-{secrets.token_hex(8)}"


def _state(name: str, lineage: str, tenant: str = TA) -> dict:
    """What a creation writes, for this obligation: the records, their event rows, audit records and outbox events, the
    issues snapshots raise, the operation's idempotency records in this organisation, and the record sequence."""
    from app.db import AdminSession
    from app.models import (AssuranceSnapshot, AuditEvent, Compensation, CompensationEvent, ExceptionEvent,
                            ExceptionRecord, IdempotencyRecord, Issue, ObligationOccurrence, ObligationOccurrenceEvent,
                            OutboxEvent)
    from app.platform import current_watermark
    row, ev, col = {"snapshot": (AssuranceSnapshot, None, AssuranceSnapshot.obligation_lineage_id),
                    "exception": (ExceptionRecord, ExceptionEvent, ExceptionRecord.target_id),
                    "compensation": (Compensation, CompensationEvent, Compensation.obligation_lineage_id),
                    "occurrence": (ObligationOccurrence, ObligationOccurrenceEvent,
                                   ObligationOccurrence.obligation_lineage_id)}[name]
    pk = getattr(row, OPS[name]["id"])
    with AdminSession() as db:
        ids = sorted(db.execute(select(pk).where(row.tenant_id == tenant, col == lineage)).scalars())
        n = lambda q: db.execute(select(func.count()).select_from(q.subquery())).scalar()  # noqa: E731
        return {"ids": ids,
                "events": n(select(getattr(ev, OPS[name]["id"])).where(getattr(ev, OPS[name]["id"]).in_(ids)))
                if ev is not None else 0,
                "audit": n(select(AuditEvent.object_id).where(AuditEvent.object_id.in_(ids))),
                "outbox": n(select(OutboxEvent.event_id).where(OutboxEvent.aggregate_id.in_(ids))),
                "issues": n(select(Issue.issue_id).where(Issue.tenant_id == tenant, Issue.dedupe_key.like(f"%:{lineage}"))),
                "keys": n(select(IdempotencyRecord.idempotency_key).where(
                    IdempotencyRecord.tenant_id == tenant, IdempotencyRecord.operation_code == OPS[name]["op"])),
                "seq": current_watermark(db)["record_seq"]}


def _view(c, name: str, record_id: str, lineage: str, actor: str = CCO) -> dict:
    """The record as its own read returns it now: GET /snapshots/{id}, the exception and compensation lists, and the
    obligation dossier's occurrences."""
    if name == "snapshot":
        r = c.get(f"/api/snapshots/{record_id}", headers=H(actor))
    elif name == "occurrence":
        r = c.get(f"/api/obligations/{lineage}", headers=H(actor))
    else:
        r = c.get({"exception": "/api/exceptions", "compensation": "/api/compensations"}[name], headers=H(actor))
    assert r.status_code == 200, r.text
    if name == "snapshot":
        return r.json()
    rows = r.json()["occurrences"] if name == "occurrence" else r.json()
    return next(x for x in rows if x[OPS[name]["id"]] == record_id)


# =========================================================================================== retries (both engines)
@pytest.mark.parametrize("name", NAMES)
def test_the_first_request_with_a_key_creates_one_record_and_answers_as_without_one(client, org, name):
    """Existing API compatibility: with a key the first request creates exactly one record (one event row, audit record
    and outbox event as before) and answers with the same fields as a request without a key; one key is recorded."""
    plain = _obligation()
    r0 = _post(client, name, plain)
    assert r0.status_code == 200, r0.text
    lineage = _obligation()
    before = _state(name, lineage)
    r = _post(client, name, lineage, key=_key())
    assert r.status_code == 200, r.text
    after = _state(name, lineage)
    assert sorted(r.json()) == sorted(r0.json())
    assert after["ids"] == [r.json()[OPS[name]["id"]]] and after["keys"] == before["keys"] + 1
    assert after["outbox"] >= 1 and after["seq"] > before["seq"]
    if name != "snapshot":
        assert (after["events"], after["audit"], after["outbox"]) == (1, 1, 1)


@pytest.mark.parametrize("name", NAMES)
def test_an_identical_retry_returns_the_first_record_and_writes_nothing(client, org, name):
    """ZA-API-001 §08: same key and request, same authoritative result. Nothing is written by the retry: no record,
    event row, audit record, outbox event, issue, key or record sequence (the whole database is unchanged)."""
    lineage, key = _obligation(), _key()
    first = _post(client, name, lineage, key=key)
    assert first.status_code == 200, first.text
    rid = first.json()[OPS[name]["id"]]
    before, fingerprint = _state(name, lineage), db_fingerprint()
    for body in (OPS[name]["body"](lineage), OPS[name]["same"](lineage)):  # the same instants, written differently
        again = _post(client, name, lineage, body=body, key=key)
        assert again.status_code == 200, again.text
        assert again.json()[OPS[name]["id"]] == rid
        assert again.json() == _view(client, name, rid, lineage)
        if name != "snapshot":
            assert again.json() == first.json()
        else:
            assert {k: again.json()[k] for k in ("state", "segments", "snapshot_hash", "dependency_digest",
                                                 "record_cutoff_seq")} == \
                   {k: first.json()[k] for k in ("state", "segments", "snapshot_hash", "dependency_digest",
                                                 "record_cutoff_seq")}
    assert _state(name, lineage) == before and db_fingerprint() == fingerprint


def _approve(client, name: str, rid: str) -> None:
    url, actor = {"exception": (f"/api/exceptions/{rid}/decide", CCO),
                  "compensation": (f"/api/compensations/{rid}/decide", APPROVER)}[name]
    r = client.post(url, headers=H(actor), json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("name", NAMES)
def test_a_retry_after_later_changes_still_returns_the_first_record(client, org, name):
    """The retry is answered from the key, before any check that depends on what happened since: other records were
    written (the record sequence moved, so a new snapshot would read newer knowledge), and an exception or compensation
    was approved (a new proposal would now be checked against the approved compensation's expression version). The
    first record is returned as it is now; nothing new is created."""
    lineage, key = _obligation(), _key()
    first = _post(client, name, lineage, key=key)
    assert first.status_code == 200, first.text
    rid = first.json()[OPS[name]["id"]]
    _obligation()  # an unrelated write: the record sequence moves on
    if name in ("exception", "compensation"):
        _approve(client, name, rid)
    before = _state(name, lineage)
    again = _post(client, name, lineage, key=key)
    assert again.status_code == 200, again.text
    assert again.json()[OPS[name]["id"]] == rid and again.json() == _view(client, name, rid, lineage)
    if name in ("exception", "compensation"):
        assert again.json()["state" if name == "exception" else "status"] == "APPROVED"
    assert _state(name, lineage) == before


@pytest.mark.parametrize("name", NAMES)
def test_the_same_key_with_another_request_is_refused_and_writes_nothing(client, org, name):
    """API-REQ-005: a key reused with a materially different request is 409 idempotency_conflict and creates nothing;
    the first record is untouched. The same request without the key, or with another key, still creates its own."""
    lineage, key = _obligation(), _key()
    first = _post(client, name, lineage, key=key)
    assert first.status_code == 200, first.text
    before, fingerprint = _state(name, lineage), db_fingerprint()
    r = _post(client, name, lineage, body=OPS[name]["other"](lineage), key=key)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error"] == "idempotency_conflict"
    assert _state(name, lineage) == before and db_fingerprint() == fingerprint
    assert _view(client, name, first.json()[OPS[name]["id"]], lineage)[OPS[name]["id"]] == first.json()[OPS[name]["id"]]
    other = _post(client, name, lineage, body=OPS[name]["other"](lineage), key=_key())
    assert other.status_code == 200 and other.json()[OPS[name]["id"]] != first.json()[OPS[name]["id"]], other.text


@pytest.mark.parametrize("name", NAMES)
def test_an_invalid_key_is_refused_before_anything_is_written(client, org, name):
    lineage = _obligation()
    fingerprint = db_fingerprint()
    for key in ("", "k" * 201):
        r = _post(client, name, lineage, key=key)
        assert (r.status_code, r.json()["detail"]["error"]) == (422, "IDEMPOTENCY_KEY_INVALID"), r.text
    assert db_fingerprint() == fingerprint
    r = _post(client, name, lineage, key="k" * 200)  # the longest key the column holds
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("name", NAMES)
def test_a_failed_attempt_leaves_nothing_and_its_retry_creates_the_record_once(client, org, name, monkeypatch):
    """5xx after a partial execution: the record, its event row and audit record were written, then writing the outbox
    event failed. Everything is rolled back, the key included, and the record sequence is where it was; the retry with
    the same key creates the record once, with one of each."""
    import app.engines.assurance as asr
    import app.engines.governance as gov
    from app.main import app
    module = asr if name == "snapshot" else gov
    real, failed = module.emit, []

    def failing(db, **kw):
        if kw.get("event_type") == OPS[name]["outbox"] and not failed:
            failed.append(True)
            raise RuntimeError("probe: the outbox write fails after the record was written")
        return real(db, **kw)
    monkeypatch.setattr(module, "emit", failing)
    api = TestClient(app, raise_server_exceptions=False)
    lineage, key = _obligation(), _key()
    before, fingerprint = _state(name, lineage), db_fingerprint()
    r = _post(api, name, lineage, key=key)
    assert r.status_code == 500 and failed
    assert _state(name, lineage) == before and db_fingerprint() == fingerprint
    r = _post(api, name, lineage, key=key)
    assert r.status_code == 200, r.text
    after = _state(name, lineage)
    assert after["ids"] == [r.json()[OPS[name]["id"]]] and after["keys"] == before["keys"] + 1
    if name != "snapshot":
        assert (after["events"], after["audit"], after["outbox"]) == (1, 1, 1)
    again = _post(api, name, lineage, key=key)
    assert again.json()[OPS[name]["id"]] == r.json()[OPS[name]["id"]] and _state(name, lineage) == after


@pytest.mark.parametrize("name", NAMES)
def test_a_key_is_scoped_to_its_organisation(client, org, name):
    """Scope is tenant + operation + key: another organisation's identical key never returns this organisation's record.
    Sent with this organisation's request it is refused as for any record it cannot see (404); with its own request it
    creates its own record. Each organisation holds its own key record."""
    from app.db import AdminSession
    from app.models import IdempotencyRecord
    lineage, lineage_b, key = _obligation(), _obligation(TB, ENT_B, SUBJ_B), _key()
    first = _post(client, name, lineage, key=key)
    assert first.status_code == 200, first.text
    before = _state(name, lineage)
    b_actor = CCO_B if name == "snapshot" else OWNER_B  # the role that creates it, in the other organisation
    r = _post(client, name, lineage, key=key, actor=b_actor)
    assert r.status_code == 404, r.text
    assert first.json()[OPS[name]["id"]] not in r.text and _state(name, lineage) == before
    own = _post(client, name, lineage_b, key=key, actor=b_actor)
    assert own.status_code == 200, own.text
    assert own.json()[OPS[name]["id"]] != first.json()[OPS[name]["id"]]
    assert _state(name, lineage_b, TB)["ids"] == [own.json()[OPS[name]["id"]]]
    with AdminSession() as db:
        tenants = sorted(db.execute(select(IdempotencyRecord.tenant_id).where(
            IdempotencyRecord.idempotency_key == key, IdempotencyRecord.operation_code == OPS[name]["op"])).scalars())
    assert tenants == sorted([TA, TB])


@pytest.mark.parametrize("name", NAMES)
def test_without_a_key_nothing_changes(client, org, name):
    """Unchanged (whether a key is required is an open API decision, API-REQ-004): two requests without a key are two
    requests, and no key is recorded."""
    lineage = _obligation()
    before = _state(name, lineage)
    a, b = _post(client, name, lineage), _post(client, name, lineage)
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    after = _state(name, lineage)
    assert len(after["ids"]) == 2 and after["keys"] == before["keys"]


# ===================================================================================== concurrency (PostgreSQL only)
@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _waits_on(pid: int) -> str:
    """The kind of lock backend `pid` is waiting for (pg_locks)."""
    from app.db import AdminSession
    with AdminSession() as admin:
        return admin.execute(text("SELECT string_agg(DISTINCT locktype, ',') FROM pg_locks WHERE pid = :p AND NOT granted"),
                             {"p": pid}).scalar_one()


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("second", ["identical", "conflicting"])
def test_a_concurrent_duplicate_waits_for_the_first_then_gets_its_record_or_409(client, org, pg, deadlocks, name,
                                                                                 second):
    """The first request is held right after it inserted its record (holding its key's lock and the record sequence).
    The second, with the same key, waits on the key's lock (pg_locks: advisory), never reaching the record sequence;
    once the first commits it gets the first record (identical request) or 409 idempotency_conflict (another request).
    One record, one event row, one audit record, one outbox event, one key."""
    lineage, key = _obligation(), _key()
    body2 = OPS[name]["body"](lineage) if second == "identical" else OPS[name]["other"](lineage)
    before = _state(name, lineage)
    with Gate(OPS[name]["insert"]) as gate:
        first = gate.start(lambda: _post(client, name, lineage, key=key))
        assert gate.held.wait(60)
        dup = gate.start(lambda: _post(client, name, lineage, body=body2, key=key))
        waiting = _blocked_by(gate.pid, dup)
        assert waiting and _waits_on(waiting) == "advisory"
    assert first.code == 200, first.done().text
    rid = first.done().json()[OPS[name]["id"]]
    if second == "identical":
        assert dup.code == 200 and dup.done().json()[OPS[name]["id"]] == rid, dup.done().text
    else:
        assert (dup.code, dup.done().json()["detail"]["error"]) == (409, "idempotency_conflict")
    after = _state(name, lineage)
    assert after["ids"] == [rid] and after["keys"] == before["keys"] + 1
    if name != "snapshot":
        assert (after["events"], after["audit"], after["outbox"]) == (1, 1, 1)


@pytest.mark.parametrize("name", NAMES)
def test_competing_requests_with_their_own_keys_both_create_without_a_deadlock(client, org, pg, deadlocks, name):
    """Two different requests with different keys at the same moment are two creations: the second waits only for what
    the creation itself serialises (the record sequence, and for occurrences the obligation's decision lock), then
    creates its own record. No deadlock."""
    lineage = _obligation()
    with Gate(OPS[name]["insert"]) as gate:
        first = gate.start(lambda: _post(client, name, lineage, key=_key()))
        assert gate.held.wait(60)
        other = gate.start(lambda: _post(client, name, lineage, body=OPS[name]["other"](lineage), key=_key()))
        assert _blocked_by(gate.pid, other)
    assert first.code == other.code == 200, (first.done().text, other.done().text)
    assert len(_state(name, lineage)["ids"]) == 2


@pytest.mark.parametrize("name", NAMES)
def test_the_key_lock_is_the_first_lock_the_creation_takes(client, org, pg, name):
    """As PostgreSQL receives the statements: the key's advisory lock comes before any other lock of the creation (the
    obligation's decision lock for an occurrence, the issue-raising lock for a snapshot that raises an issue) and before
    the record sequence, as issue raising already takes them; so a retry waits before it holds anything else."""
    from app.db import engine
    lineage, key = _obligation(), _key()
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        kind = None
        if "pg_advisory_xact_lock" in statement:
            kind = "key" if "|idempotency|" in str(parameters) else "other advisory lock"
        elif SEQUENCE.search(statement):
            kind = "record sequence"
        if kind and kind not in taken:
            taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = _post(client, name, lineage, key=key)
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code == 200, r.text
    assert taken[0] == "key" and "record sequence" in taken, taken
    if name == "occurrence":
        assert taken == ["key", "other advisory lock", "record sequence"], taken
