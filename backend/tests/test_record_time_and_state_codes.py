"""TIMSTA-21, remaining part: record time belongs to the server, and no state says "compliant".

Tests only: no application behaviour is changed. Each expected result is taken from the controlled text below.

A. ZA-TIM-001 TIM-REQ-004: "Assure record time MUST be assigned by the authoritative server/database write path and MUST
   NOT be client-backdatable." tests/test_request_hardening.py already refuses unknown fields on every typed body, and
   record_seq/recorded_at by name; here every record-time column of the schema, on every way into a write (typed body,
   form, query, header), and the values the server stores.
B. TIM-REQ-011: "Source-system recorded timestamps MAY be retained as provenance but MUST NOT substitute for Assure
   record time." TIM-REQ-005: the record sequence orders knowledge. tests/test_test_results.py covers a retest; here what
   a control's state was known to be at a past record sequence.
C. ZA-STA-001 STA-REQ-002: "The system MUST NOT persist COMPLIANT / NON_COMPLIANT or EXCEPTED as authoritative assurance
   states." ZA-GLS-001 GLS-REQ-002: "No authoritative object may store a generic COMPLIANT / NON_COMPLIANT state."

Runs on SQLite and PostgreSQL 17. Every written record is in this module's own organisation.
"""
from __future__ import annotations

import ast as pyast
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import String, func, select

from conftest import H, add_principal

BACKEND = Path(__file__).resolve().parent.parent
TAG = secrets.token_hex(3).lower()
T, ENT, SUBJ = f"tenant-rts-{TAG}", f"entity-rts-{TAG}", f"subj-rts-{TAG}"
OWNER, CCO = f"rts-owner-{TAG}", f"rts-cco-{TAG}"
WINDOW = {"window_from": "2026-09-01T00:00:00Z", "window_to": "2026-10-01T00:00:00Z"}
LONG_AGO = "2001-01-01T00:00:00Z"
# The columns that say when Assure recorded something, whatever the table: the clock value and the record sequence.
RECORD_TIME_SUFFIXES = ("record_seq", "record_to_seq", "ledger_seq", "recorded_at", "created_at")
FORBIDDEN_STATES = {"COMPLIANT", "NON_COMPLIANT", "NONCOMPLIANT", "EXCEPTED"}


@pytest.fixture(scope="module")
def world(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=T, legal_name=f"{T} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=ENT, tenant_id=T, legal_name=f"{ENT} AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=SUBJ))
        db.add(Subject(subject_id=SUBJ, tenant_id=T, entity_id=ENT, subject_type="LEGAL_ENTITY", display_name=ENT))
        add_principal(db, actor_id=OWNER, tenant_id=T, actor_type="HUMAN", display_name=OWNER, roles=["CONTROL_OWNER"])
        add_principal(db, actor_id=CCO, tenant_id=T, actor_type="HUMAN", display_name=CCO, roles=["CCO"])
        db.commit()
    return client


def _control(client) -> tuple[str, str]:
    """A control with one required manual test, on a new system of the entity: (implementation, test definition)."""
    from app.db import AdminSession
    from app.models import Subject
    sid = f"sys-rts-{secrets.token_hex(6)}"
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=T, entity_id=ENT, subject_type="AI_ASSET", display_name=sid))
        db.commit()
    r = client.post("/api/controls", headers=H(OWNER), json=_control_body(sid))
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    d = client.get(f"/api/controls/{ci}", headers=H(OWNER)).json()
    return ci, d["tests"][0]["test_definition_id"]


def _control_body(subject_id: str) -> dict:
    return {"control_key": "C_ACCESS_REVIEW", "subject_id": subject_id, "method": "probe", "valid_from": "2026-01-01T00:00:00Z",
            "automation_requirement": "NONE", "tests": [{"name": "access review test", "source_class": "MANUAL"}]}


def _upload(client, **extra):
    r = client.post("/api/evidence/upload", headers=H(OWNER),
                    files={"file": ("e.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": ENT, "title": "Record time evidence", "coverage_from": "2026-09-01T00:00:00Z",
                          "coverage_to": "2026-11-01T00:00:00Z", "validity_days": "120", **extra})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _run_body(td: str, result: str, occurred_at: str, **extra) -> dict:
    return {"test_definition_id": td, "occurred_at": occurred_at, **WINDOW, "result": result, "source_system": "probe", **extra}


def _run(client, *args, **extra) -> dict:
    r = client.post("/api/test-runs", headers=H(OWNER), json=_run_body(*args, **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _watermark() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _rows(model) -> int:
    from app.db import AdminSession
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(model).where(model.tenant_id == T)).scalar()


# ------------------------------------------------------------------------------------- A. record time is the server's
def _is_record_time(name: str) -> bool:
    return name.replace("-", "_").lower().endswith(RECORD_TIME_SUFFIXES)


def _inputs(doc: dict):
    """(operation, input name) for every named input of every operation that is not a plain read: body and form
    properties at any depth, and path, query, header and cookie parameters."""
    def walk(schema, seen=()):
        ref = schema.get("$ref")
        if ref:
            if ref not in seen:
                yield from walk(doc["components"]["schemas"][ref.rsplit("/", 1)[-1]], (*seen, ref))
            return
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            for part in schema.get(key) or ():
                yield from walk(part, seen)
        for name, sub in (schema.get("properties") or {}).items():
            yield name
            yield from walk(sub, seen)
        for key in ("items", "additionalProperties"):
            if isinstance(schema.get(key), dict):
                yield from walk(schema[key], seen)
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in ("get", "head", "options"):
                continue
            for p in op.get("parameters") or ():
                yield f"{method.upper()} {path}", p["name"]
            for content in ((op.get("requestBody") or {}).get("content") or {}).values():
                for name in walk(content.get("schema") or {}):
                    yield f"{method.upper()} {path}", name


def test_no_write_takes_a_record_time_from_the_caller(client):
    """TIM-REQ-004 over every write, new ones included. A record *cutoff* (record_cutoff_seq) only chooses what a
    derivation may read, and is not one of these names."""
    from app.models import Base
    columns = {c.name for t in Base.metadata.tables.values() for c in t.columns if _is_record_time(c.name)}
    assert {"record_seq", "record_to_seq", "revoked_record_seq", "recorded_at", "created_at", "ledger_seq"} <= columns
    inputs = set(_inputs(client.app.openapi()))
    assert len({op for op, _ in inputs}) >= 90 and ("POST /api/evidence/upload", "coverage_from") in inputs  # the walk sees them
    assert sorted((op, name) for op, name in inputs if _is_record_time(name)) == []


@pytest.mark.parametrize("field, value", [("record_seq", 1), ("recorded_at", LONG_AGO), ("created_at", LONG_AGO),
                                          ("record_to_seq", 1)])
def test_a_backdated_record_is_refused_and_nothing_is_written(world, field, value):
    from app.models import ControlImplementation, FactAssertion, TestRun
    _, td = _control(world)
    before = [_rows(m) for m in (FactAssertion, ControlImplementation, TestRun)]
    for actor, path, body in (
            (CCO, f"/api/subjects/{SUBJ}/facts", {"fact_key": "entity.established_in_eu", "value": True,
                                                  "valid_from": "2024-01-01T00:00:00Z"}),
            (OWNER, "/api/controls", _control_body(SUBJ)),
            (OWNER, "/api/test-runs", _run_body(td, "FAIL", "2026-09-02T00:00:00Z"))):
        r = world.post(path, headers=H(actor), json={**body, field: value})
        assert r.status_code == 422, (path, r.text)
        assert [e["type"] for e in r.json()["detail"] if e["loc"][-1] == field] == ["extra_forbidden"], (path, r.text)
    assert [_rows(m) for m in (FactAssertion, ControlImplementation, TestRun)] == before


def test_an_upload_is_recorded_at_the_servers_time_whatever_the_form_says(world):
    """A form has no closed schema, so extra form fields are dropped, not refused: they must also not be stored."""
    from app.db import AdminSession
    from app.models import EvidenceArtifact, EvidenceLedgerEvent
    from app.platform import ensure_utc
    slack, before = timedelta(seconds=1), datetime.now(timezone.utc)
    eid = _upload(world, recorded_at=LONG_AGO, created_at=LONG_AGO, captured_at=LONG_AGO, ledger_seq="1", record_seq="1")
    second = _upload(world)
    after = datetime.now(timezone.utc)
    with AdminSession() as db:
        first, later = db.get(EvidenceArtifact, eid), db.get(EvidenceArtifact, second)
        for value in (first.recorded_at, first.captured_at):
            assert before - slack <= ensure_utc(value) <= after + slack
        assert later.ledger_seq > first.ledger_seq
        [manifest] = db.execute(select(EvidenceLedgerEvent).where(EvidenceLedgerEvent.evidence_id == eid)).scalars().all()
        assert manifest.ledger_seq == first.ledger_seq


# ------------------------------------------------------------------------------- B. a source's time is provenance only
@pytest.mark.parametrize("claimed", ["2026-09-01T00:00:00Z", "2026-09-30T00:00:00Z"], ids=["earlier", "later"])
def test_what_was_known_follows_the_record_sequence_not_the_claimed_time(world, claimed):
    """A failure recorded after an evidenced pass, claimed to have happened before or after it: at the pass's record
    sequence it was not known, and from its own it is."""
    ci, td = _control(world)
    good = _run(world, td, "PASS", "2026-09-15T00:00:00Z", evidence_ids=[_upload(world)])
    known_then = _watermark()
    bad = _run(world, td, "FAIL", claimed)
    assert good["record_seq"] <= known_then < bad["record_seq"] <= _watermark()
    assert datetime.fromisoformat(bad["occurred_at"]) == datetime.fromisoformat(claimed)  # kept, as the source's statement

    def state(**as_of):
        r = world.get(f"/api/controls/{ci}/state", headers=H(OWNER), params={**WINDOW, **as_of})
        assert r.status_code == 200, r.text
        return r.json()["state"]
    assert state(as_of_record_seq=known_then) == "OPERATING"
    assert state(as_of_record_seq=bad["record_seq"]) == state() == "FAILING"


# ------------------------------------------------------------------------------------------- C. no "compliant" state
def _code(text: str) -> str:
    return text.strip().upper().replace("-", "_").replace(" ", "_")


def test_the_dictionary_and_the_code_guard_know_no_compliance_state():
    from app import codes
    for dimension, values in codes.DIMENSIONS.items():
        assert not FORBIDDEN_STATES & {_code(v) for v in values}, dimension
        for state in sorted(FORBIDDEN_STATES):
            with pytest.raises(ValueError):
                codes.assert_code(dimension, state)


def test_no_application_code_or_migration_writes_a_compliance_state():
    """Every string literal that is one of the codes, in any spelling; prose that mentions the words is not one."""
    files = [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "migrations").rglob("*.py")]
    assert len(files) >= 100
    found = [f"{f.relative_to(BACKEND).as_posix()}:{n.lineno}" for f in files
             for n in pyast.walk(pyast.parse(f.read_text(encoding="utf-8-sig")))
             if isinstance(n, pyast.Constant) and isinstance(n.value, str) and _code(n.value) in FORBIDDEN_STATES]
    assert found == []


def test_no_stored_record_or_snapshot_holds_a_compliance_state(world):
    """Every short text column of every table, after this module's evaluations and an assurance snapshot; and the JSON a
    snapshot and a control evaluation keep. The states that are stored come from the dictionary."""
    from app import codes
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, Base, ControlEvaluation
    ci, td = _control(world)
    _run(world, td, "FAIL", "2026-09-02T00:00:00Z")
    r = world.post(f"/api/controls/{ci}/evaluate", headers=H(OWNER), json=WINDOW)
    assert r.status_code == 200 and r.json()["state"] == "FAILING", r.text
    held, checked = [], 0
    with AdminSession() as db:
        for table in Base.metadata.sorted_tables:
            for column in table.columns:
                if not isinstance(column.type, String):
                    continue
                checked += 1
                n = db.execute(select(func.count()).select_from(table).where(
                    func.upper(func.replace(func.replace(column, "-", "_"), " ", "_")).in_(sorted(FORBIDDEN_STATES)))).scalar()
                held += [f"{table.name}.{column.name}"] * bool(n)
        evaluations = db.execute(select(ControlEvaluation)).scalars().all()
        snapshots = db.execute(select(AssuranceSnapshot)).scalars().all()
        assert evaluations and snapshots
        assert {e.state for e in evaluations} <= set(codes.DIMENSIONS["control_operating_state"])
        assert {s.state for s in snapshots} <= set(codes.DIMENSIONS["assurance_state"])
        for row in (*evaluations, *snapshots):
            stored = json.dumps({c.name: getattr(row, c.key) for c in type(row).__table__.columns}, default=str)
            held += [f"{type(row).__name__} JSON" for s in FORBIDDEN_STATES if f'"{s}"' in stored.upper()]
    assert checked >= 300 and held == []
