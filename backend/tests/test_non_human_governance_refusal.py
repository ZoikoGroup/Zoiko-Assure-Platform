"""TIMSTA-21: agent and service principals cannot perform restricted human-governance operations.

Operations (app/routers/assurance.py):
  * compensation decisions: POST /compensations/{id}/decide (APPROVE, REJECT, REVOKE), guarded
    authorize("approve_compensation", human=True);
  * expression-version release: POST /obligations/{lineage}/expression-versions, guarded
    authorize("assurance_review", human=True, entity=OBLIGATION);
  * risk acceptance: POST /risk-acceptances, guarded authorize("approve_exception", human=True).

Controlling text:
  * ZA-STA-001 STA-REQ-029: "AI systems MUST NOT directly set, override or approve control/assurance states,
    compensations or material exceptions."
  * ZA-STA-001 §23 "Approval separation": System/AI column "No" for "Approve compensation" and "No autonomous release"
    for "Change SatisfactionExpression".
  * ZA-IAM-001 IAM-REQ-029: "Workloads and API clients MUST NOT satisfy human attestation or dual-human approval
    requirements"; IAM-REQ-030 / ZA-PRD-001 FR-AI-004: agent authority only by an explicit grant per action class and
    scope; §07 "Default DENY. An absent policy/grant never implies access."
  * ZA-GLS-001: "Risk Acceptance: Explicit acceptance of residual risk by authorized customer authority."

Mechanism (app/security.py Ctx.check): every AGENT is refused AGENT_WITHOUT_GRANT (agent identities are not yet bound to
grants); a route guarded with human=True refuses every other non-HUMAN principal HUMAN_REQUIRED. Both run in the route
guard, before the request body is read or any record is looked up.

Pinned here, for AGENT and SERVICE principals that hold the role conferring the operation's permission (RISK_APPROVER:
approve_compensation, assurance_review, approve_exception), so the refusal is the principal type's, not a missing
permission's:
  * each operation answers 403 with the expected reason code, recorded as authorization.denied in the principal's own
    organisation, and writes nothing else (no decision, no compensation event, no expression version, no risk
    acceptance, no audit or outbox row, no other record-sequence use);
  * the compensation and the expression stay as they were, and a human then completes the same operation as before;
  * a non-human principal of another organisation is refused the same way, before anything about the target is read,
    and a human of another organisation still gets 404 (tenant isolation unchanged);
  * the three route guards declare the human requirement.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-nhg-{TAG}", f"tenant-nhgb-{TAG}"
ENT, SUBJ, ENT_B, SUBJ_B = f"entity-nhg-{TAG}", f"subj-nhg-{TAG}", f"entity-nhgb-{TAG}", f"subj-nhgb-{TAG}"
OWNER, APPROVER = f"nhg-owner-{TAG}", f"nhg-approver-{TAG}"
B_APPROVER = f"nhgb-approver-{TAG}"
KINDS = ("AGENT", "SERVICE")
NON_HUMAN = {kind: f"nhg-{kind.lower()}-{TAG}" for kind in KINDS}
B_NON_HUMAN = {kind: f"nhgb-{kind.lower()}-{TAG}" for kind in KINDS}
EXPECTED_DENIAL = {"AGENT": "AGENT_WITHOUT_GRANT", "SERVICE": "HUMAN_REQUIRED"}
INC, HUM, MON = "C_ICT_INCIDENT_PROCESS", "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS"


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


T0, FEB01, MAR01, JUN01 = (_at(d) for d in ("2026-01-01", "2026-02-01", "2026-03-01", "2026-06-01"))


def _iso(d: datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


@pytest.fixture(scope="module")
def org(client):
    """Organisation A: a control owner, a human risk approver, and an AGENT and a SERVICE principal each holding
    RISK_APPROVER. Organisation B: a human risk approver and its own AGENT and SERVICE risk approvers."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tid, eid, sid in ((TA, ENT, SUBJ), (TB, ENT_B, SUBJ_B)):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{tid} Bank AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY",
                           display_name=f"{tid} Bank AG"))
        people = [(OWNER, TA, "HUMAN", ["CONTROL_OWNER"]), (APPROVER, TA, "HUMAN", ["RISK_APPROVER"]),
                  (B_APPROVER, TB, "HUMAN", ["RISK_APPROVER"])]
        people += [(NON_HUMAN[k], TA, k, ["RISK_APPROVER"]) for k in KINDS]
        people += [(B_NON_HUMAN[k], TB, k, ["RISK_APPROVER"]) for k in KINDS]
        for aid, tid, kind, roles in people:
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type=kind, display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _control(key: str) -> dict:
    return {"node_type": "CONTROL", "node_id": f"n_{key.lower()}", "control_key": key,
            "rationale": "Required by the obligation."}


def _all(*keys: str) -> dict:
    return {"node_type": "ALL", "node_id": "root", "rationale": "Obligation logic.",
            "children": [_control(k) for k in keys]}


def _obligation() -> str:
    """An ADOPTED obligation lineage of organisation A on the seeded DORA definition, with expression version 1
    (ALL of INC and HUM) in force from T0, built as tests/test_compensation_expression_temporal.py builds them."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage, ast = new_id(), _all(INC, HUM)
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=SUBJ,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=TA, obligation_lineage_id=lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", valid_from=T0, valid_to=None,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _proposed(client, lineage: str) -> str:
    """A compensation of INC by MON over February, proposed by the control owner (PENDING_APPROVAL)."""
    r = client.post("/api/compensations", headers=H(OWNER), json={
        "obligation_lineage_id": lineage, "primary_control_key": INC, "compensating_control_keys": [MON],
        "equivalence_rationale": "Monitoring logs address the same objective for this scope.",
        "valid_from": _iso(FEB01), "valid_to": _iso(MAR01)})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "PENDING_APPROVAL"
    return r.json()["compensation_id"]


def _decide(client, cid: str, decision: str, actor: str):
    return client.post(f"/api/compensations/{cid}/decide", headers=H(actor),
                       json={"decision": decision, "reason": "Reviewed against the equivalence rationale."})


def _compensation(cid: str) -> tuple:
    """(status, approved_by, decision events recorded)."""
    from app.db import AdminSession
    from app.models import Compensation, CompensationEvent
    with AdminSession() as db:
        c = db.get(Compensation, cid)
        events = db.execute(select(func.count()).select_from(CompensationEvent)
                            .where(CompensationEvent.compensation_id == cid)).scalar()
        return c.status, c.approved_by, events


def _versions(lineage: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion as V
    with AdminSession() as db:
        return [(v.version, v.ast_hash, v.valid_from, v.valid_to) for v in db.execute(
            select(V).where(V.obligation_lineage_id == lineage).order_by(V.version)).scalars()]


def _risk_acceptances(tenant: str) -> int:
    from app.db import AdminSession
    from app.models import RiskAcceptance
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(RiskAcceptance)
                          .where(RiskAcceptance.tenant_id == tenant)).scalar()


def _last_denial(actor: str) -> tuple | None:
    """(reason code, organisation) of the actor's latest recorded refusal."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        row = db.execute(select(AuditEvent).where(AuditEvent.action == "authorization.denied",
                                                  AuditEvent.actor_id == actor)
                         .order_by(AuditEvent.record_seq.desc())).scalars().first()
        return (row.new_state, row.tenant_id) if row else None


def _new_version_body(rationale: str = "Mapping reviewed by assurance.") -> dict:
    return {"ast": _all(INC, HUM, MON), "valid_from": _iso(JUN01), "rationale": rationale}


def _risk_body() -> dict:
    return {"scope_ref": f"vendor-concentration-{TAG}", "valid_from": "2026-02-01T00:00:00Z",
            "valid_to": "2026-08-01T00:00:00Z",
            "residual_risk_statement": "Residual vendor-concentration risk accepted until the migration completes."}


def _refused(r, actor: str, kind: str, tenant: str = TA) -> None:
    assert r.status_code == 403, r.text
    assert _last_denial(actor) == (EXPECTED_DENIAL[kind], tenant)


# ------------------------------------------------------------------------------------------- compensation decisions
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("decision", ["APPROVE", "REJECT"])
def test_a_non_human_risk_approver_cannot_decide_a_pending_compensation(client, org, kind, decision):
    lineage = _obligation()
    cid = _proposed(client, lineage)
    state, versions = _compensation(cid), _versions(lineage)
    before = db_fingerprint()
    _refused(_decide(client, cid, decision, NON_HUMAN[kind]), NON_HUMAN[kind], kind)
    assert db_fingerprint() == before  # only the refusal's own authorization.denied record is written
    assert _compensation(cid) == state == ("PENDING_APPROVAL", None, state[2])
    assert _versions(lineage) == versions  # no compensated expression version


@pytest.mark.parametrize("kind", KINDS)
def test_a_non_human_risk_approver_cannot_revoke_an_approved_compensation(client, org, kind):
    lineage = _obligation()
    cid = _proposed(client, lineage)
    assert _decide(client, cid, "APPROVE", APPROVER).status_code == 200
    state, versions = _compensation(cid), _versions(lineage)
    assert state[:2] == ("APPROVED", APPROVER)
    before = db_fingerprint()
    _refused(_decide(client, cid, "REVOKE", NON_HUMAN[kind]), NON_HUMAN[kind], kind)
    assert db_fingerprint() == before
    assert (_compensation(cid), _versions(lineage)) == (state, versions)


@pytest.mark.parametrize("kind", KINDS)
def test_after_a_refused_decision_a_human_still_approves_the_compensation(client, org, kind):
    lineage = _obligation()
    cid = _proposed(client, lineage)
    assert _decide(client, cid, "APPROVE", NON_HUMAN[kind]).status_code == 403
    r = _decide(client, cid, "APPROVE", APPROVER)
    assert r.status_code == 200, r.text
    assert _compensation(cid)[:2] == ("APPROVED", APPROVER)
    assert [v[0] for v in _versions(lineage)] == [1, 2]  # approval releases the compensated version, as before


# ------------------------------------------------------------------------------------------ expression versions
@pytest.mark.parametrize("kind", KINDS)
def test_a_non_human_reviewer_cannot_release_an_expression_version(client, org, kind):
    lineage = _obligation()
    versions = _versions(lineage)
    before = db_fingerprint()
    r = client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(NON_HUMAN[kind]),
                    json=_new_version_body())
    _refused(r, NON_HUMAN[kind], kind)
    assert db_fingerprint() == before
    assert _versions(lineage) == versions


@pytest.mark.parametrize("kind", KINDS)
def test_a_non_human_reviewer_is_refused_before_the_body_is_validated(client, org, kind):
    """The guard answers first: an invalid body (blank rationale, unknown field) still gets the principal refusal."""
    lineage = _obligation()
    before = db_fingerprint()
    r = client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(NON_HUMAN[kind]),
                    json={**_new_version_body(rationale=""), "unexpected": True})
    _refused(r, NON_HUMAN[kind], kind)
    assert db_fingerprint() == before


def test_a_human_reviewer_still_releases_an_expression_version(client, org):
    lineage = _obligation()
    r = client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(APPROVER), json=_new_version_body())
    assert r.status_code == 201, r.text
    assert [v[0] for v in _versions(lineage)] == [1, 2]


# ------------------------------------------------------------------------------------------------- risk acceptance
@pytest.mark.parametrize("kind", KINDS)
def test_a_non_human_risk_approver_cannot_accept_risk(client, org, kind):
    count = _risk_acceptances(TA)
    before = db_fingerprint()
    _refused(client.post("/api/risk-acceptances", headers=H(NON_HUMAN[kind]), json=_risk_body()),
             NON_HUMAN[kind], kind)
    assert db_fingerprint() == before
    assert _risk_acceptances(TA) == count


def test_a_human_risk_approver_still_accepts_risk(client, org):
    count = _risk_acceptances(TA)
    r = client.post("/api/risk-acceptances", headers=H(APPROVER), json=_risk_body())
    assert r.status_code == 200, r.text
    assert (r.json()["approver_id"], r.json()["tenant_id"]) == (APPROVER, TA)
    assert _risk_acceptances(TA) == count + 1


# ------------------------------------------------------------------------------------------------ tenant isolation
@pytest.mark.parametrize("kind", KINDS)
def test_another_organisations_non_human_principal_is_refused_without_reading_the_target(client, org, kind):
    """Refused by principal type in the guard, before the compensation or obligation is looked up: the same 403 and
    reason whether or not the target exists, recorded in the principal's own organisation (B)."""
    lineage = _obligation()
    cid = _proposed(client, lineage)
    state, versions, risks_a, risks_b = _compensation(cid), _versions(lineage), _risk_acceptances(TA), _risk_acceptances(TB)
    before = db_fingerprint()
    aid = B_NON_HUMAN[kind]
    for path, body in ((f"/api/compensations/{cid}/decide", {"decision": "APPROVE", "reason": "x"}),
                       ("/api/compensations/no-such-compensation/decide", {"decision": "APPROVE", "reason": "x"}),
                       (f"/api/obligations/{lineage}/expression-versions", _new_version_body()),
                       ("/api/obligations/no-such-obligation/expression-versions", _new_version_body()),
                       ("/api/risk-acceptances", _risk_body())):
        _refused(client.post(path, headers=H(aid), json=body), aid, kind, tenant=TB)
    assert db_fingerprint() == before
    assert (_compensation(cid), _versions(lineage)) == (state, versions)
    assert (_risk_acceptances(TA), _risk_acceptances(TB)) == (risks_a, risks_b)


def test_another_organisations_human_still_cannot_reach_the_targets(client, org):
    """Existing behaviour: a human risk approver of organisation B gets 404 for A's compensation and obligation."""
    lineage = _obligation()
    cid = _proposed(client, lineage)
    state, versions = _compensation(cid), _versions(lineage)
    assert _decide(client, cid, "APPROVE", B_APPROVER).status_code == 404
    r = client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(B_APPROVER), json=_new_version_body())
    assert r.status_code == 404, r.text
    assert (_compensation(cid), _versions(lineage)) == (state, versions)


# ------------------------------------------------------------------------------------------------- route guards
@pytest.mark.parametrize("method,path,permission", [
    ("POST", "/api/compensations/{comp_id}/decide", "approve_compensation"),
    ("POST", "/api/obligations/{lineage}/expression-versions", "assurance_review"),
    ("POST", "/api/risk-acceptances", "approve_exception"),
])
def test_each_restricted_route_guard_requires_a_human(method, path, permission):
    from app.main import ROUTERS
    from app.security import operations
    ops = [op for op in operations(ROUTERS) if (op.method, op.path) == (method, path)]
    assert len(ops) == 1, ops
    req = ops[0].requirement
    assert req is not None and req.human is True and req.permissions == (permission,)
