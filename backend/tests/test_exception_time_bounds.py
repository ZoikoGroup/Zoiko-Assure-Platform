"""An exception is requested for a non-empty, time-bounded valid range (POST /exceptions).

Controlling text:
  * ZA-GLS-001 v1.0 canonical terms: an Exception is a "Time-bounded approved departure from a required control or
    treatment"; §07 exception workflow APPROVED: "Authorized exception is active for its exact scope and time interval".
  * ZA-TIM-001 v1.0 §08: Exception.valid_range "Exact period/scope for which approved exception governs treatment";
    §02 / TIM-REQ-002: valid ranges are canonical half-open [start, end); "Empty range: Prohibited for authoritative
    assertions"; operational instants are normalised to UTC.

Today's behaviour, which no test pinned (28 tests post exceptions, none with an empty or inverted range): routers/
assurance.create_exception refuses valid_to <= valid_from with 422 "Exception must be time-bounded" before anything is
read or written, whatever the target, and valid_to is required (no open end). Tests only: nothing in the application
changes. How accepted bounds are stored (as UTC instants, whatever the offset spelling) is pinned by
tests/test_instant_utc_storage.py. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-etb-{TAG}", f"tenant-etbb-{TAG}"
ENT, ENT_B = f"entity-etb-{TAG}", f"entity-etbb-{TAG}"
OWNER, B_OWNER = f"etb-owner-{TAG}", f"etb-b-owner-{TAG}"
KEY = "C_ICT_INCIDENT_PROCESS"  # a seeded catalogue control definition
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
US = timedelta(microseconds=1)
IST, PST = timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))
REFUSAL = "Exception must be time-bounded"
W: dict = {}


@pytest.fixture(scope="module")
def world(client):
    """Two organisations, each with a legal entity, an adopted obligation and a control implementation (the two
    exception target types)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tenant, ent in ((TA, ENT), (TB, ENT_B)):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"{ent} AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=f"s-{ent}"))
            db.add(Subject(subject_id=f"s-{ent}", tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                           display_name=ent))
        for aid, tenant in ((OWNER, TA), (B_OWNER, TB)):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid,
                          roles=["CONTROL_OWNER"])  # holds request_exception (app/security.py)
        db.commit()
    for side, tenant, ent, owner in (("a", TA, ENT, OWNER), ("b", TB, ENT_B, B_OWNER)):
        W[f"{side}_OBLIGATION"] = _obligation(tenant, ent)
        W[f"{side}_CONTROL"] = _control(client, f"s-{ent}", owner)
    return True


def _obligation(tenant: str, ent: str) -> str:
    """An adopted obligation (one current revision) of the seeded DORA definition for the entity's subject."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, new_id
    from app.platform import next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=ent, subject_id=f"s-{ent}",
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="etb", attestation_id="etb", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _control(client, subject: str, owner: str) -> str:
    r = client.post("/api/controls", headers=H(owner), json={
        "control_key": KEY, "subject_id": subject, "method": "etb", "valid_from": T0.isoformat(),
        "tests": [{"name": "required"}]})
    assert r.status_code == 200, r.text
    return r.json()["control_implementation_id"]


def _request(client, target_type: str, target_id: str, valid_from, valid_to=None, *, owner=OWNER, omit_to=False):
    body = {"target_type": target_type, "target_id": target_id, "reason": "Maintenance window",
            "valid_from": valid_from if isinstance(valid_from, str) else valid_from.isoformat()}
    if not omit_to:
        body["valid_to"] = valid_to if isinstance(valid_to, str) else valid_to.isoformat()
    return client.post("/api/exceptions", headers=H(owner), json=body)


def _exceptions_for(target_id: str) -> list:
    from app.db import AdminSession
    from app.models import ExceptionRecord
    with AdminSession() as db:
        return db.execute(select(ExceptionRecord).where(ExceptionRecord.target_id == target_id)).scalars().all()


def _instant(v) -> datetime:
    """A response string or a stored value as a UTC instant. A stored value is naive on SQLite (its wall time is the
    stored UTC instant, as app.platform.ensure_utc reads it), never local time."""
    from app.platform import ensure_utc
    return ensure_utc(v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00")))


TARGETS = ["OBLIGATION", "CONTROL"]
EMPTY_OR_INVERTED = [
    ("empty", T, T),
    ("inverted_by_a_microsecond", T, T - US),
    ("one_instant_in_two_offsets", T.astimezone(IST), T.astimezone(PST)),
]


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("valid_from,valid_to", [c[1:] for c in EMPTY_OR_INVERTED], ids=[c[0] for c in EMPTY_OR_INVERTED])
def test_an_empty_or_inverted_range_is_refused_and_writes_nothing(client, world, target, valid_from, valid_to):
    """TIM §02: an empty range is prohibited; the two spellings of one instant are one instant (UTC normalisation),
    so [T at +05:30, T at -08:00) is empty too. Refused before anything is written: no exception, event, audit row,
    outbox event or record sequence."""
    target_id = W[f"a_{target}"]
    before = db_fingerprint()
    r = _request(client, target, target_id, valid_from, valid_to)
    assert r.status_code == 422 and r.json()["detail"] == REFUSAL, r.text
    assert db_fingerprint() == before and _exceptions_for(target_id) == []


def test_an_exception_without_an_end_is_refused(client, world):
    """Time-bounded: valid_to is required; an open-ended exception is refused at the request schema."""
    target_id = W["a_OBLIGATION"]
    before = db_fingerprint()
    r = _request(client, "OBLIGATION", target_id, T, omit_to=True)
    assert r.status_code == 422 and any(e["loc"][-1] == "valid_to" for e in r.json()["detail"]), r.text
    assert db_fingerprint() == before


@pytest.mark.parametrize("target", TARGETS)
def test_the_shortest_non_empty_range_is_accepted_and_stored_exactly(client, world, target):
    """[T, T + 1 microsecond) is non-empty: it is recorded, pending approval, with exactly those UTC bounds."""
    target_id = W[f"a_{target}"]
    r = _request(client, target, target_id, T, T + US)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["state"], body["target_type"], body["target_id"]) == ("PENDING_APPROVAL", target, target_id)
    assert (_instant(body["valid_from"]), _instant(body["valid_to"])) == (T, T + US)
    stored = {x.exception_id: x for x in _exceptions_for(target_id)}[body["exception_id"]]
    assert (_instant(stored.valid_from), _instant(stored.valid_to)) == (T, T + US)


@pytest.mark.parametrize("target", TARGETS)
def test_another_organisations_target_answers_as_an_unknown_one(client, world, target):
    """Isolation: with a valid range, another organisation's target is not found (404) and nothing is written; with an
    empty range the refusal is the same 422, word for word, for its own and another organisation's target, so the
    refusal tells the caller nothing about the other organisation's records."""
    other = W[f"b_{target}"]
    before = db_fingerprint()
    assert _request(client, target, other, T, T + timedelta(days=1)).status_code == 404
    mine = _request(client, target, W[f"a_{target}"], T, T)
    theirs = _request(client, target, other, T, T)
    assert (mine.status_code, mine.json()) == (theirs.status_code, theirs.json()) == (422, {"detail": REFUSAL})
    assert db_fingerprint() == before and _exceptions_for(other) == []
