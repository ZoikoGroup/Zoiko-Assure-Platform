"""Whoever proposed a compensation cannot approve it (ZA-IAM-001 §10 "Compensation designer/control owner vs. final
assurance approval"; IAM-REQ-034; STA-REQ-013; 28 December 2026).

Reproduced first: a person holding both the Control Owner and the Risk Approver role proposed a compensation and approved
it alone, and the control it replaces no longer had to operate. An exception refused that already. IAM §10 asks for the
independent review "where policy marks material"; no such policy exists, so every compensation counts as material until
its owner says otherwise."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint
from test_compensation_expression_temporal import (ALL, FEB01, HUM, INC, OWNER, REVIEWER, TA, TAG, T0, _decide,  # noqa: F401
                                                   _obligation, _proposed, _versions, org)

BOTH, OTHER = f"cet-both-{TAG}", f"cet-other-{TAG}"


@pytest.fixture(scope="module")
def people(client, org):  # noqa: F811
    """BOTH may propose and approve; so may OTHER."""
    from app.db import AdminSession
    with AdminSession() as db:
        for actor in (BOTH, OTHER):
            add_principal(db, actor_id=actor, tenant_id=TA, actor_type="HUMAN", display_name=actor,
                          roles=["CONTROL_OWNER", "RISK_APPROVER"])
        db.commit()


@pytest.fixture
def lineage(client, people):
    return _obligation([(1, ALL(INC, HUM), T0, None)])


def _events(client, cid: str) -> list[tuple]:
    return [(e["event_type"], e["actor_id"]) for e in client.get(f"/api/compensations/{cid}/events", headers=H(BOTH)).json()]


def test_the_proposer_cannot_approve_and_nothing_changes(client, lineage):
    cid = _proposed(client, lineage, FEB01, actor=BOTH)
    before = db_fingerprint()
    r = _decide(client, cid, actor=BOTH)
    assert (r.status_code, r.json()["detail"]) == (403, "Proposer cannot approve own compensation")
    assert db_fingerprint() == before and [v.version for v in _versions(lineage)] == [1]


@pytest.mark.parametrize("approver", [OTHER, REVIEWER])
def test_someone_else_can_and_is_named(client, lineage, approver):
    cid = _proposed(client, lineage, FEB01, actor=BOTH)
    r = _decide(client, cid, actor=approver)
    assert r.status_code == 200 and (r.json()["status"], r.json()["approved_by"]) == ("APPROVED", approver)
    assert _events(client, cid) == [("SUBMITTED", BOTH), ("APPROVED", approver)]
    assert [v.version for v in _versions(lineage)] == [1, 2]


def test_the_proposer_may_withdraw_what_is_theirs(client, lineage):
    """Rejecting or revoking only removes an alternative path, as for an exception; the primary control stands again."""
    rejected = _proposed(client, lineage, FEB01, actor=BOTH)
    assert _decide(client, rejected, "REJECT", BOTH).json()["status"] == "REJECTED"
    revoked = _proposed(client, lineage, FEB01, actor=BOTH)
    assert _decide(client, revoked, actor=OTHER).status_code == 200
    assert _decide(client, revoked, "REVOKE", BOTH).json()["status"] == "REVOKED"


def test_a_compensation_whose_proposer_is_not_on_record_cannot_be_approved(client, lineage):
    """Written before the history existed, or below the application: nobody can show that the approver is someone else."""
    from app.db import AdminSession
    from app.models import Compensation
    from app.platform import next_record_seq
    cid = _proposed(client, lineage, FEB01, actor=OWNER)
    with AdminSession() as db:
        known = db.execute(select(Compensation).where(Compensation.compensation_id == cid)).scalar_one()
        copy = Compensation(tenant_id=TA, obligation_lineage_id=lineage, primary_control_key=known.primary_control_key,
                            compensating_expression=known.compensating_expression,
                            equivalence_rationale=known.equivalence_rationale, valid_from=known.valid_from,
                            record_seq=next_record_seq(db))
        db.add(copy)
        db.commit()
        unknown = copy.compensation_id
    before = db_fingerprint()
    r = _decide(client, unknown, actor=REVIEWER)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "COMPENSATION_PROPOSER_UNKNOWN", r.text
    assert db_fingerprint() == before
    assert _decide(client, unknown, "REJECT", REVIEWER).json()["status"] == "REJECTED"
