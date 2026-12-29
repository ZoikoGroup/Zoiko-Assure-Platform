"""Two sources that disagree about a fact are a conflict; the later write never silently wins (SQLite and PostgreSQL).

Controlling text:
  * ZA-DOM-001: "Conflicting authoritative feeds must become UNKNOWN/CONFLICT, not be silently resolved by source
    precedence."
  * ZA-APP-001 §04 step 5 "If multiple active admissible assertions disagree, create/use FactConflict. Unless the
    definition has an approved deterministic precedence rule, resolved value = UNKNOWN / FACT_CONFLICT", step 6 "Latest
    record wins is prohibited unless explicitly encoded in source policy"; APP-REQ-004, APP-REQ-005; §04 provenance
    classes, P5_INFERRED_AI "proposal only"; FactConflict "resolution does not delete candidates".
  * ZA-TIM-001 §06 "Conflicting sources": both revisions are visible.

Defects corrected (engines/facts.py assert_fact): a new assertion closed every current revision it overlapped, whoever
had recorded it. So a certified connector's value was replaced by a later attestation (and the reverse) without a reason
or a conflict, FactDefinition.conflict_policy was never reached, and an AI proposal closed the attested value it could
not replace, which left the fact unknown. No route lets a connector or an agent write a fact today (agents are refused
everywhere), so the rule is proven on the engine every fact write goes through.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal

TAG = secrets.token_hex(3)
TA, CCO = f"tenant-fsc-{TAG}", f"fsc-cco-{TAG}"
KEY = f"fsc{TAG}.flag"
P1, P2, P3, P4, P5 = ("P1_SYSTEM_DIRECT", "P2_SYSTEM_DERIVED", "P3_CUSTOMER_ATTESTED", "P4_MANUAL_UNATTESTED",
                      "P5_INFERRED_AI")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SINCE = NOW - timedelta(days=30)
UNKNOWN_CONFLICT = (None, "FACT_CONFLICT")


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import FactDefinition, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="CCO", roles=["CCO"])
        db.add(FactDefinition(key=KEY, label=KEY, data_type="BOOLEAN", subject_type="LEGAL_ENTITY"))
        db.commit()
    return True


@pytest.fixture
def subject(client, world):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid = f"s-{secrets.token_hex(6)}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"e{sid}", tenant_id=TA, legal_name=sid, country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=f"e{sid}", subject_type="LEGAL_ENTITY", display_name=sid))
        db.commit()
    return sid


def _write(sid, value, provenance, source=None, kind="CREATE", since=SINCE, until=None) -> str | None:
    """One fact write, as a connector (P1/P2), a person (P3) or an AI proposal (P5) records it: the new revision."""
    from app.db import AdminSession
    from app.engines.facts import assert_fact
    from app.models import FactDefinition, Subject
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == KEY)).scalars().one()
        made = assert_fact(db, tenant_id=TA, subject=db.get(Subject, sid), fd=fd, value=value, valid_from=since,
                           valid_to=until, provenance_class=provenance, source_ref=source, actor_id=CCO, change_kind=kind,
                           reason=None if kind == "CREATE" else "probe")
        db.commit()
        return made[-1].revision_id if made else None


def _resolved(sid, at=NOW, policy: str | None = None, record: bool = False) -> tuple:
    """(value, reason unknown) of the fact at ``at``."""
    from app.db import AdminSession
    from app.engines.facts import resolve_fact
    from app.models import FactDefinition, Subject
    from app.platform import current_watermark
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == KEY)).scalars().one()
        if policy:
            fd.conflict_policy = policy  # not committed: this resolution only
        r = resolve_fact(db, tenant_id=TA, subject=db.get(Subject, sid), fd=fd, effective_at=at,
                         known_seq=current_watermark(db)["record_seq"], create_conflicts=record)
        if record:
            db.commit()
        return r.get("value"), r.get("reason")


def _conflicts(sid) -> list[tuple]:
    from app.db import AdminSession
    from app.models import FactConflict
    with AdminSession() as db:
        return [(c.status, sorted(c.candidate_revision_ids)) for c in db.execute(
            select(FactConflict).where(FactConflict.subject_id == sid)
            .order_by(FactConflict.created_at, FactConflict.conflict_id)).scalars()]


REGISTER, LICENCES = "company register", "licence register"


@pytest.mark.parametrize("first,second", [
    ((P1, REGISTER), (P3, None)), ((P3, None), (P1, REGISTER)),        # a system and a person, either way round
    ((P1, REGISTER), (P1, LICENCES)), ((P1, REGISTER), (P2, REGISTER)),  # two authoritative feeds; direct and derived
])
def test_sources_that_disagree_are_a_conflict_whichever_was_recorded_last(subject, first, second):
    a = _write(subject, True, *first)
    assert _resolved(subject) == (True, None)
    b = _write(subject, False, *second)
    assert _resolved(subject, record=True) == UNKNOWN_CONFLICT
    assert _conflicts(subject) == [("OPEN", sorted([a, b]))]


@pytest.mark.parametrize("provenance,source", [(P1, REGISTER), (P3, None), (P3, "questionnaire")])
def test_a_source_supersedes_what_it_said_itself(subject, provenance, source):
    _write(subject, True, provenance, source)
    _write(subject, False, provenance, source)
    assert _resolved(subject) == (False, None) and _conflicts(subject) == []


def test_a_persons_attestations_are_one_source_whatever_document_they_name(subject):
    _write(subject, True, P3, "questionnaire")
    _write(subject, False, P3, "articles of association")
    assert _resolved(subject) == (False, None)


def test_sources_that_agree_are_no_conflict(subject):
    _write(subject, True, P1, REGISTER)
    _write(subject, True, P3)
    assert _resolved(subject, record=True) == (True, None) and _conflicts(subject) == []


def test_the_conflict_covers_the_days_both_sources_speak_of_and_no_others(subject):
    _write(subject, True, P1, REGISTER)
    _write(subject, False, P3, since=NOW - timedelta(days=10), until=NOW - timedelta(days=5))
    assert _resolved(subject, NOW - timedelta(days=20)) == (True, None)
    assert _resolved(subject, NOW - timedelta(days=7)) == UNKNOWN_CONFLICT
    assert _resolved(subject, NOW - timedelta(days=5)) == (True, None)  # half-open


@pytest.mark.parametrize("policy", ["ERROR_TO_UNKNOWN", "LATEST_WINS", "SOURCE_PRECEDENCE", "", "error_to_unknown"])
def test_no_conflict_policy_picks_a_value(subject, policy):
    """No precedence rule is approved, so whatever a definition names, a conflict is UNKNOWN (fail closed)."""
    _write(subject, True, P1, REGISTER)
    _write(subject, False, P3)
    assert _resolved(subject, policy=policy) == UNKNOWN_CONFLICT


@pytest.mark.parametrize("kind", ["CORRECTION", "PROSPECTIVE_CHANGE"])
def test_a_change_with_a_reason_decides_the_conflict_and_keeps_its_record(subject, kind):
    """The way out: a change names the recorded knowledge as wrong or superseded, with a reason, and closes it. The
    conflict stays on record as resolved, with its candidates, and a later one is recorded as its own."""
    a, b = _write(subject, True, P1, REGISTER), _write(subject, False, P3)
    _resolved(subject, record=True)
    c = _write(subject, False, P3, kind=kind)
    assert _resolved(subject, record=True) == (False, None)
    assert _conflicts(subject) == [("RESOLVED", sorted([a, b]))]
    d = _write(subject, True, P1, REGISTER)
    assert _resolved(subject, record=True) == UNKNOWN_CONFLICT
    assert _conflicts(subject) == [("RESOLVED", sorted([a, b])), ("OPEN", sorted([c, d]))]


@pytest.mark.parametrize("kind", ["CREATE", "CORRECTION", "WITHDRAWAL"])
@pytest.mark.parametrize("provenance,source", [(P1, REGISTER), (P3, None)])
def test_an_ai_proposal_never_displaces_an_assertion(subject, provenance, source, kind):
    """Before the fix the proposal closed the attested revision: the fact became unknown (LOW_PROVENANCE)."""
    _write(subject, True, provenance, source)
    _write(subject, False, P5, "model proposal", kind=kind)
    assert _resolved(subject, record=True) == (True, None) and _conflicts(subject) == []


def test_an_assertion_replaces_an_ai_proposal(subject):
    from app.db import AdminSession
    from app.models import FactAssertion
    proposal = _write(subject, False, P5, "model proposal")
    assert _resolved(subject) == (None, "LOW_PROVENANCE")
    _write(subject, True, P3)
    assert _resolved(subject) == (True, None)
    with AdminSession() as db:
        assert db.get(FactAssertion, proposal).record_to_seq is not None


def test_an_inadmissible_source_is_no_side_of_a_conflict(subject):
    """An unattested entry (P4) is not in the definition's allowed provenance: it neither conflicts nor displaces."""
    _write(subject, True, P3)
    _write(subject, False, P4)
    assert _resolved(subject, record=True) == (True, None) and _conflicts(subject) == []


def test_the_fact_profile_shows_the_conflict_until_it_is_decided(client, subject):
    def shown():
        r = client.get(f"/api/subjects/{subject}/facts", headers=H(CCO))
        assert r.status_code == 200, r.text
        row = next(f for f in r.json()["facts"] if f["fact_key"] == KEY)
        return row["resolution"], [c["status"] for c in r.json()["conflicts"]]

    def attest(value, **extra):
        r = client.post(f"/api/subjects/{subject}/facts", headers=H(CCO), json={
            "fact_key": KEY, "value": value, "valid_from": SINCE.isoformat(), **extra})
        assert r.status_code == 200, r.text
    system = _write(subject, True, P1, REGISTER)
    attest(False)
    _resolved(subject, record=True)
    resolution, conflicts = shown()
    assert (resolution["known"], resolution["reason"]) == (False, "FACT_CONFLICT") and conflicts == ["OPEN"]
    assert system in resolution["candidates"] and len(resolution["candidates"]) == 2
    attest(False, change_kind="CORRECTION", reason="the register entry is out of date")
    resolution, conflicts = shown()
    assert (resolution["known"], resolution["value"]) == (True, False) and conflicts == []
