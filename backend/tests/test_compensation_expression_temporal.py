"""Compensation approval wraps the SatisfactionExpressionVersion in force over the compensation interval
(engines/governance.py _compensation_base, compensation_problems, decide_compensation).

Requirements exercised: ZA-STA-001 §09 (primary_scope "Exact control/obligation branch being compensated"; valid_range
"Bitemporal scope; compensation cannot apply outside approved interval"), §07 ("Changing control membership, node type,
K threshold or compensation equivalence creates a new expression version with valid/record time"), STA-REQ-013
(compensating controls explicitly modelled, approved, scoped, bitemporal), STA-REQ-019/021 (released versions immutable;
snapshots pin exact versions); ZA-DOM-001 §9.2 (a corrected mapping is a new revision and prior snapshots keep the old
one); ZA-TIM-001 §02 (half-open valid ranges), TIM-REQ-015 (an earlier perspective is reproducible).

Pinned here:
  * the base is the version the evaluator uses over the compensation interval (the highest version in force on each
    piece of it, as compute_snapshot's in_force and satisfaction.in_force_at choose), never merely the highest version
    number: an approval changes only that version's compensated branch;
  * the compensated version is numbered after every existing version, is valid from the later of the compensation start
    and its base's start, and ends where its base stops being in force (the base's own valid_to, or the start of a
    higher version that takes over first): it never extends the base and never displaces a later version;
  * an interval in force under more than one version is refused (409 COMPENSATED_EXPRESSION_INVALID), at proposal and at
    approval, and a refused approval writes nothing (no version, no status change, no event, no outbox row);
  * validation and approval use the same base (primary-branch and hash checks included);
  * revocation, earlier snapshots and other organisations' versions are unaffected.

Every test builds its own obligations on its own organisation; seeded data is only read.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-cet-{TAG}", f"tenant-cetb-{TAG}"
ENT, SUBJ, ENT_B, SUBJ_B = f"entity-cet-{TAG}", f"subj-cet-{TAG}", f"entity-cetb-{TAG}", f"subj-cetb-{TAG}"
OWNER, REVIEWER, CCO = f"cet-owner-{TAG}", f"cet-review-{TAG}", f"cet-cco-{TAG}"
B_OWNER, B_REVIEWER = f"cetb-owner-{TAG}", f"cetb-review-{TAG}"
INC, HUM, MON, DEV = "C_ICT_INCIDENT_PROCESS", "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS", "C_DEVICE_ATTESTATION"


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


T0, JAN15, FEB01, FEB10, FEB15, MAR01, APR01 = (_at(d) for d in (
    "2026-01-01", "2026-01-15", "2026-02-01", "2026-02-10", "2026-02-15", "2026-03-01", "2026-04-01"))


def _iso(d: datetime | None) -> str | None:
    return None if d is None else d.isoformat().replace("+00:00", "Z")


def _utc(d: datetime | None) -> datetime | None:
    from app.platform import ensure_utc
    return ensure_utc(d)


@pytest.fixture(scope="module")
def org(client):
    """Organisation A (owner, risk approver, CCO) and organisation B (owner, risk approver)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        if db.get(Tenant, TA):  # test_compensation_separation_of_duties.py uses the same organisation
            return True
        for tid, eid, sid in ((TA, ENT, SUBJ), (TB, ENT_B, SUBJ_B)):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{tid} Bank AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY",
                           display_name=f"{tid} Bank AG"))
        for aid, tid, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (REVIEWER, TA, ["RISK_APPROVER"]), (CCO, TA, ["CCO"]),
                                (B_OWNER, TB, ["CONTROL_OWNER"]), (B_REVIEWER, TB, ["RISK_APPROVER"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def C(key: str) -> dict:
    return {"node_type": "CONTROL", "node_id": f"n_{key.lower()}", "control_key": key,
            "rationale": "Required by the obligation."}


def ALL(*keys: str) -> dict:
    return {"node_type": "ALL", "node_id": "root", "rationale": "Obligation logic.", "children": [C(k) for k in keys]}


def _obligation(versions, *, tenant=TA, entity=ENT, subject=SUBJ) -> str:
    """An ADOPTED obligation lineage on the seeded DORA definition with released expression versions
    [(version, ast, valid_from, valid_to)], as tests/test_control_mappings.py builds them."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=entity, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        for version, ast, vf, vt in versions:
            db.add(SatisfactionExpressionVersion(tenant_id=tenant, obligation_lineage_id=lineage, version=version,
                                                 ast=ast, ast_hash=digest(ast), rationale="probe", valid_from=vf,
                                                 valid_to=vt, record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _author(client, lineage: str, ast: dict, valid_from: datetime, valid_to: datetime | None = None) -> dict:
    """A version released through the API (the Assurance Reviewer's authoring path, STA §22)."""
    body = {"ast": ast, "valid_from": _iso(valid_from), "rationale": "Mapping reviewed by assurance."}
    if valid_to is not None:
        body["valid_to"] = _iso(valid_to)
    r = client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(REVIEWER), json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _propose(client, lineage: str, start: datetime | str, end: datetime | str | None = None, *, primary: str = INC,
             keys=(MON,), actor: str = OWNER):
    body = {"obligation_lineage_id": lineage, "primary_control_key": primary, "compensating_control_keys": list(keys),
            "equivalence_rationale": "Monitoring logs address the same objective for this scope.",
            "valid_from": start if isinstance(start, str) else _iso(start)}
    if end is not None:
        body["valid_to"] = end if isinstance(end, str) else _iso(end)
    return client.post("/api/compensations", headers=H(actor), json=body)


def _proposed(client, lineage: str, start, end=None, **kw) -> str:
    r = _propose(client, lineage, start, end, **kw)
    assert r.status_code == 200, r.text
    return r.json()["compensation_id"]


def _decide(client, cid: str, decision: str = "APPROVE", actor: str = REVIEWER):
    return client.post(f"/api/compensations/{cid}/decide", headers=H(actor), json={"decision": decision, "reason": "ok"})


def _approved(client, cid: str) -> dict:
    r = _decide(client, cid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"
    return r.json()


def _versions(lineage: str, tenant: str = TA):
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion
    with AdminSession() as db:
        rows = db.execute(select(SatisfactionExpressionVersion).where(
            SatisfactionExpressionVersion.tenant_id == tenant,
            SatisfactionExpressionVersion.obligation_lineage_id == lineage)
            .order_by(SatisfactionExpressionVersion.version)).scalars().all()
        for r in rows:
            db.expunge(r)
        return rows


def _wrapped(base_ast: dict, cid: str) -> dict:
    """base_ast with its INC leaf inside cid's COMPENSATION node, everything else unchanged."""
    children = []
    for n in base_ast["children"]:
        if n["control_key"] == INC:
            n = {"node_type": "COMPENSATION", "node_id": f"compensation_{cid[:8]}", "primary": n,
                 "compensating": {"node_type": "CONTROL", "node_id": f"comp_{MON}", "control_key": MON},
                 "compensation_id": cid}
        children.append(n)
    return {**base_ast, "children": children}


def _range(v) -> tuple:
    return _utc(v.valid_from), _utc(v.valid_to)


def _preview(client, lineage: str, start: datetime, end: datetime, **extra):
    return client.post(f"/api/obligations/{lineage}/preview", headers=H(CCO),
                       json={"period_from": _iso(start), "period_to": _iso(end), **extra})


def _segments(client, lineage: str, start: datetime, end: datetime, **extra) -> list[tuple]:
    """(from, to, version, sorted control keys of the leaves evaluated) per segment."""
    r = _preview(client, lineage, start, end, **extra)
    assert r.status_code == 200, r.text
    number = {v.expression_version_id: v.version for v in _versions(lineage)}
    return [(s["segment_range"][0][:10], s["segment_range"][1][:10], number[s["expression_version_id"]],
             sorted(l["control_key"] for l in s["leaf_evaluations"])) for s in r.json()["segments"]]


def _comp_trace(segment: dict) -> dict:
    def find(n):
        if n.get("node_type") == "COMPENSATION":
            return n
        for c in n.get("children") or []:
            if (hit := find(c)) is not None:
                return hit
        return None
    return find(segment["expression_trace"])["compensation"]


def _refused(r, status: int, code: str) -> dict:
    assert r.status_code == status, r.text
    detail = r.json()["detail"]
    assert detail["error"] == code, r.text
    return detail


def _state(lineage: str, cid: str | None = None) -> dict:
    """What a refused approval must leave as it was: the lineage's versions, the compensation, its events and outbox."""
    from app.db import AdminSession
    from app.models import Compensation, CompensationEvent, OutboxEvent
    with AdminSession() as db:
        out = {"versions": [(v.version, v.ast_hash, _range(v)) for v in _versions(lineage)]}
        if cid:
            c = db.get(Compensation, cid)
            out.update(status=c.status, approved_by=c.approved_by,
                       events=db.execute(select(func.count()).select_from(CompensationEvent).where(
                           CompensationEvent.compensation_id == cid)).scalar(),
                       outbox=db.execute(select(func.count()).select_from(OutboxEvent).where(
                           OutboxEvent.aggregate_id == cid)).scalar())
        return out


def _tamper(lineage: str, version: int) -> None:
    """A released version altered in place after release (its stored hash no longer matches)."""
    from sqlalchemy.orm.attributes import flag_modified
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion
    with AdminSession() as db:
        v = db.execute(select(SatisfactionExpressionVersion).where(
            SatisfactionExpressionVersion.obligation_lineage_id == lineage,
            SatisfactionExpressionVersion.version == version)).scalar_one()
        v.ast = {**v.ast, "children": [*v.ast["children"], C(DEV)]}
        flag_modified(v, "ast")
        db.commit()


# ------------------------------------------------------------------------------------------------ 1. the base in force
def test_the_version_in_force_over_the_interval_is_wrapped_not_the_highest_numbered(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _author(client, lineage, ALL(INC, DEV), MAR01)  # version 2: the control set from 1 March
    assert _segments(client, lineage, T0, FEB01) == [("2026-01-01", "2026-02-01", 1, sorted([INC, HUM]))]
    cid = _proposed(client, lineage, JAN15, FEB15)
    _approved(client, cid)
    v1, v2, v3 = _versions(lineage)
    assert v3.version == 3 and v3.ast == _wrapped(v1.ast, cid)  # version 1's branches, never version 2's
    assert _range(v3) == (JAN15, MAR01)
    # January keeps HUMAN_OVERSIGHT; DEVICE_ATTESTATION is not in force before 1 March.
    assert _segments(client, lineage, T0, FEB01) == [
        ("2026-01-01", "2026-01-15", 1, sorted([INC, HUM])), ("2026-01-15", "2026-02-01", 3, sorted([INC, MON, HUM]))]


def test_a_later_version_still_takes_over_at_its_own_start(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _author(client, lineage, ALL(INC, DEV), MAR01)
    march = _segments(client, lineage, MAR01, APR01)
    assert march == [("2026-03-01", "2026-04-01", 2, sorted([INC, DEV]))]
    cid = _proposed(client, lineage, JAN15, FEB15)
    _approved(client, cid)
    # Version 1 is open-ended, but version 2 is in force from 1 March: the compensated version ends there, so it never
    # displaces version 2 (its number is the highest, so an open end would put version 1's branches into March).
    assert _range(_versions(lineage)[-1]) == (JAN15, MAR01)
    assert _segments(client, lineage, MAR01, APR01) == march
    # After the compensation ends, the compensated version is in force but its compensating path is not.
    seg = _preview(client, lineage, FEB15, MAR01).json()["segments"]
    assert [s["segment_range"] for s in seg] == [[_iso(FEB15), _iso(MAR01)]]
    trace = _comp_trace(seg[0])
    assert (trace["valid"], trace["reason"]) == (False, "COMPENSATION_EXPIRED")


# --------------------------------------------------------------------------------------------- 2. open-ended base
@pytest.mark.parametrize("end", [None, MAR01], ids=["open-ended-compensation", "bounded-compensation"])
def test_a_single_open_ended_base_still_gives_the_next_version_open_ended(client, org, end):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    cid = _proposed(client, lineage, FEB01, end)
    _approved(client, cid)
    v1, v2 = _versions(lineage)
    assert v2.version == 2 and v2.ast == _wrapped(v1.ast, cid)
    assert _range(v2) == (FEB01, None)  # as before: the compensated version outlives the compensation; comp_fn bounds it
    assert _segments(client, lineage, T0, MAR01)[0] == ("2026-01-01", "2026-02-01", 1, sorted([INC, HUM]))


# ------------------------------------------------------------------------------------------------ 3. bounded base
@pytest.mark.parametrize("end", [FEB15, None], ids=["bounded-compensation", "open-ended-compensation"])
def test_a_bounded_base_keeps_its_end_and_is_never_stretched(client, org, end):
    lineage = _obligation([(1, ALL(INC, HUM), T0, APR01)])  # retired from 1 April
    after_retirement = _preview(client, lineage, APR01, _at("2026-05-01"))
    assert after_retirement.status_code == 409 and after_retirement.json()["detail"]["code"] == "NO_EXPRESSION_IN_FORCE"
    cid = _proposed(client, lineage, JAN15, end)
    _approved(client, cid)
    v1, v2 = _versions(lineage)
    assert v2.ast == _wrapped(v1.ast, cid) and _range(v2) == (JAN15, APR01)  # never None
    still = _preview(client, lineage, APR01, _at("2026-05-01"))
    assert still.status_code == 409 and still.json()["detail"]["code"] == "NO_EXPRESSION_IN_FORCE"


# ------------------------------------------------------------------------------------------------ 4. spanning interval
@pytest.mark.parametrize("start, end", [(FEB15, _at("2026-03-15")), (JAN15, None),
                                        (MAR01 - timedelta(microseconds=1), APR01)],
                         ids=["across-the-boundary", "open-ended-over-a-later-version", "one-microsecond-before"])
def test_a_proposal_spanning_two_versions_is_refused_and_writes_nothing(client, org, start, end):
    lineage = _obligation([(1, ALL(INC, HUM), T0, MAR01), (2, ALL(INC, DEV), MAR01, None)])
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, start, end), 409, "COMPENSATED_EXPRESSION_INVALID")
    assert "[1, 2]" in detail["message"]
    assert db_fingerprint() == before


def test_an_approval_spanning_two_versions_is_refused_and_writes_nothing(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, MAR01), (2, ALL(INC, DEV), MAR01, None)])
    cid = _proposed(client, lineage, JAN15, FEB15)  # within version 1 when proposed
    _author(client, lineage, ALL(INC, MON), FEB01, MAR01)  # version 3, in force from 1 February
    state, before = _state(lineage, cid), db_fingerprint()
    detail = _refused(_decide(client, cid), 409, "COMPENSATED_EXPRESSION_INVALID")
    assert "[1, 3]" in detail["message"] and [p["code"] for p in detail["problems"]] == ["COMPENSATED_EXPRESSION_INVALID"]
    assert db_fingerprint() == before
    assert _state(lineage, cid) == state and state["status"] == "PENDING_APPROVAL" and state["approved_by"] is None
    assert len(state["versions"]) == 3 and state["events"] == 1  # SUBMITTED only: no APPROVED event, no new version


# ------------------------------------------------------------------------------------------------ 5. validation base
def test_validation_uses_the_version_in_force_not_the_highest_numbered(client, org):
    # The primary is a leaf of the version in force, not of the later one: accepted, and that version is wrapped.
    early = _obligation([(1, ALL(INC, HUM), T0, None)])
    _author(client, early, ALL(DEV, MON), MAR01)
    cid = _proposed(client, early, JAN15, FEB15)
    _approved(client, cid)
    assert _versions(early)[-1].ast == _wrapped(_versions(early)[0].ast, cid)
    # The primary is a leaf of the later version only: refused for the earlier interval, accepted for its own.
    late = _obligation([(1, ALL(HUM, MON), T0, None)])
    _author(client, late, ALL(INC, DEV), MAR01)
    before = db_fingerprint()
    detail = _refused(_propose(client, late, JAN15, FEB15), 409, "PRIMARY_CONTROL_NOT_IN_EXPRESSION")
    assert "(version 1)" in detail["message"]
    assert db_fingerprint() == before
    cid = _proposed(client, late, MAR01, APR01)
    _approved(client, cid)
    v1, v2, v3 = _versions(late)
    assert v3.ast == _wrapped(v2.ast, cid) and _range(v3) == (MAR01, None)


def test_the_integrity_check_is_on_the_version_in_force(client, org):
    # A later version altered in place is not the one wrapped: the approval copies the intact version in force.
    lineage = _obligation([(1, ALL(INC, HUM), T0, None), (2, ALL(INC, DEV), MAR01, None)])
    cid = _proposed(client, lineage, JAN15, FEB15)
    _tamper(lineage, 2)
    _approved(client, cid)
    assert _versions(lineage)[-1].ast == _wrapped(_versions(lineage)[0].ast, cid)
    # The version in force altered in place: refused before anything is written.
    other = _obligation([(1, ALL(INC, HUM), T0, None), (2, ALL(INC, DEV), MAR01, None)])
    cid = _proposed(client, other, JAN15, FEB15)
    _tamper(other, 1)
    state, before = _state(other, cid), db_fingerprint()
    detail = _refused(_decide(client, cid), 409, "SATISFACTION_EXPRESSION_HASH_MISMATCH")
    assert "(version 1)" in detail["message"]
    assert db_fingerprint() == before and _state(other, cid) == state


# ------------------------------------------------------------------------------------------------ 6. revocation
def test_revocation_still_withdraws_the_compensated_branch(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _author(client, lineage, ALL(INC, DEV), MAR01)
    cid = _proposed(client, lineage, JAN15, FEB15)
    _approved(client, cid)
    cutoff = client.get(f"/api/compensations/{cid}/events", headers=H(CCO)).json()[-1]["record_seq"]
    versions = _state(lineage)["versions"]
    revoked = _decide(client, cid, "REVOKE")
    assert revoked.status_code == 200 and revoked.json()["status"] == "REVOKED"
    assert _state(lineage)["versions"] == versions  # revocation writes no version

    def trace(**extra):
        r = _preview(client, lineage, JAN15, FEB01, **extra)
        assert r.status_code == 200, r.text
        return _comp_trace(r.json()["segments"][-1])
    then, now = trace(record_cutoff_seq=cutoff), trace()
    assert (then["status"], then["valid"]) == ("APPROVED", True)
    assert (now["status"], now["valid"], now["reason"]) == ("REVOKED", False, "COMPENSATION_EXPIRED")
    assert _decide(client, cid, "REVOKE").status_code == 409  # only an APPROVED compensation can be revoked


# ------------------------------------------------------------------------------------------------ 7. reproducibility
def test_a_snapshot_taken_before_the_approval_still_reproduces(client, org):
    from app.db import AdminSession
    from app.models import AssuranceSnapshot
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _author(client, lineage, ALL(INC, DEV), MAR01)
    snap = client.post(f"/api/obligations/{lineage}/snapshots", headers=H(CCO),
                       json={"period_from": _iso(T0), "period_to": _iso(APR01)})
    assert snap.status_code == 200, snap.text
    snap = snap.json()
    _approved(client, _proposed(client, lineage, JAN15, FEB15))
    then = _preview(client, lineage, T0, APR01, record_cutoff_seq=snap["record_cutoff_seq"])
    assert then.status_code == 200, then.text
    assert [(s["segment_range"], s["expression_version_id"]) for s in then.json()["segments"]] == \
        [(s["segment_range"], s["expression_version_id"]) for s in snap["segments"]]
    assert then.json()["dependency_digest"] == snap["dependency_digest"]
    with AdminSession() as db:
        assert db.get(AssuranceSnapshot, snap["snapshot_id"]).snapshot_hash == snap["snapshot_hash"]
    # Current knowledge: version 1, the compensated version until its base stops being in force, then version 2 from
    # 1 March (the roll-up coalesces the compensated version's adjacent segments with an equal signature).
    assert [(f, t, v) for f, t, v, _ in _segments(client, lineage, T0, APR01)] == [
        ("2026-01-01", "2026-01-15", 1), ("2026-01-15", "2026-03-01", 3), ("2026-03-01", "2026-04-01", 2)]


# ------------------------------------------------------------------------------------------------ 8. boundaries
def test_version_boundaries_are_half_open(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, MAR01), (2, ALL(INC, DEV), MAR01, None)])
    # Ending exactly where version 2 starts: version 1 alone is in force over [1 Feb, 1 Mar).
    cid = _proposed(client, lineage, FEB01, MAR01)
    _approved(client, cid)
    v1, v2, v3 = _versions(lineage)
    assert v3.ast == _wrapped(v1.ast, cid) and _range(v3) == (FEB01, MAR01)
    # Starting exactly where version 2 starts: version 2 alone (version 3 ends at 1 March, exclusive).
    cid = _proposed(client, lineage, MAR01, APR01)
    _approved(client, cid)
    v4 = _versions(lineage)[-1]
    assert v4.version == 4 and v4.ast == _wrapped(v2.ast, cid) and _range(v4) == (MAR01, None)


def test_a_short_higher_version_inside_the_interval_is_one_more_version_in_force(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None), (2, ALL(INC, DEV), FEB01, FEB10)])
    detail = _refused(_propose(client, lineage, JAN15, FEB15), 409, "COMPENSATED_EXPRESSION_INVALID")
    assert "[1, 2]" in detail["message"]
    # After version 2 ends version 1 is in force again; it is the base, and nothing higher follows it.
    cid = _proposed(client, lineage, FEB10, MAR01)
    _approved(client, cid)
    v1, _, v3 = _versions(lineage)
    assert v3.ast == _wrapped(v1.ast, cid) and _range(v3) == (FEB10, None)


def test_a_compensation_starting_before_any_version_is_wrapped_from_its_base_start(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), FEB01, None)])  # no expression before 1 February
    before = _preview(client, lineage, T0, FEB01)
    assert before.status_code == 409 and before.json()["detail"]["code"] == "NO_EXPRESSION_IN_FORCE"
    cid = _proposed(client, lineage, JAN15, FEB15)
    _approved(client, cid)
    v1, v2 = _versions(lineage)
    assert v2.ast == _wrapped(v1.ast, cid) and _range(v2) == (FEB01, None)  # never earlier than its base
    after = _preview(client, lineage, T0, FEB01)
    assert after.status_code == 409 and after.json()["detail"]["code"] == "NO_EXPRESSION_IN_FORCE"


def test_no_version_in_force_during_the_interval_is_refused(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), MAR01, None)])
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, JAN15, FEB15), 409, "NO_EXPRESSION_TO_COMPENSATE")
    assert "in force during the compensation interval" in detail["message"]
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ 9. atomicity
def test_a_refused_approval_leaves_the_compensation_versions_and_outbox_unchanged(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    cid = _proposed(client, lineage, JAN15, FEB15)
    _author(client, lineage, ALL(HUM, MON), T0)  # version 2, in force throughout, without the primary
    state, before = _state(lineage, cid), db_fingerprint()
    detail = _refused(_decide(client, cid), 409, "PRIMARY_CONTROL_NOT_IN_EXPRESSION")
    assert "(version 2)" in detail["message"]
    assert db_fingerprint() == before and _state(lineage, cid) == state
    assert state["status"] == "PENDING_APPROVAL" and state["outbox"] == 1  # compensation.submitted only


# ------------------------------------------------------------------------------------------------ 10. tenant isolation
def test_another_organisations_versions_are_never_selected_or_counted(client, org):
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion
    from app.platform import digest, next_record_seq
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    foreign = ALL(DEV, MON)
    with AdminSession() as db:  # organisation B's row under the same lineage id: higher number, in force throughout
        db.add(SatisfactionExpressionVersion(tenant_id=TB, obligation_lineage_id=lineage, version=7, ast=foreign,
                                             ast_hash=digest(foreign), rationale="other organisation", valid_from=T0,
                                             valid_to=None, record_seq=next_record_seq(db)))
        db.commit()
    other = _obligation([(1, ALL(DEV), T0, None)])  # another obligation of the same organisation
    cid = _proposed(client, lineage, JAN15, FEB15)
    # Organisation B can neither approve A's compensation nor propose one on A's obligation.
    before = db_fingerprint()
    assert _decide(client, cid, actor=B_REVIEWER).status_code == 404
    assert _propose(client, lineage, JAN15, FEB15, actor=B_OWNER).status_code == 404
    assert db_fingerprint() == before
    _approved(client, cid)
    v1, v2 = _versions(lineage)
    assert (v2.version, v2.ast, _range(v2)) == (2, _wrapped(v1.ast, cid), (JAN15, None))
    [b] = _versions(lineage, tenant=TB)
    assert (b.version, b.ast) == (7, foreign)
    assert [v.version for v in _versions(other)] == [1]
