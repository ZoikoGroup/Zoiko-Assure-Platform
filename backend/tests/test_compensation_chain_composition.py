"""Compensation composition across versions that differ only by compensations (engines/governance.py
_compensation_base, _compensation_chain_head).

Decision (project owner, 2026-12-01, TASK-044), applied without broadening:
  1. versions that differ only because of COMPENSATION nodes may be treated as one base expression for compensation
     composition;
  2. the highest applicable version in that compensation-only chain is the base to wrap;
  3. every compensation node remains bounded by its own effective interval;
  4. versions with different control sets are never merged;
  5. when it cannot be established that versions differ only through compensation nodes, composition fails closed.

Controlling text otherwise unchanged from TASK-036 (tests/test_compensation_expression_temporal.py): ZA-STA-001 §09
(primary_scope, valid_range "compensation cannot apply outside approved interval"), §07 (a compensation creates a new
expression version), STA-REQ-013, STA-REQ-019/021 (released versions immutable, hash-checked).

Pinned here:
  * two overlapping compensations of different controls are approved in either order, and the expression in force
    afterwards applies each compensation exactly over its own interval in both orders;
  * the compensation-derived version is the base when it is the highest of the chain, and the written version starts
    where the chain's period in force starts within the interval;
  * a short compensation no longer blocks a later compensation whose interval crosses its start;
  * a genuine expression change, a different control set, any structural difference other than an approval's
    COMPENSATION node, a COMPENSATION node no approval of this obligation wrote, a version that fails its hash, versions
    whose compensations are not one chain ending in the highest version, or a gap with no expression in force all still
    refuse with 409 COMPENSATED_EXPRESSION_INVALID, and a refused proposal or approval writes nothing.

Every test builds its own obligations on its own organisation; seeded data is only read.
"""
from __future__ import annotations

import copy
import secrets
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA = f"tenant-ccc-{TAG}"
ENT, SUBJ = f"entity-ccc-{TAG}", f"subj-ccc-{TAG}"
OWNER, REVIEWER, CCO = f"ccc-owner-{TAG}", f"ccc-review-{TAG}", f"ccc-cco-{TAG}"
INC, HUM, MON, DEV = "C_ICT_INCIDENT_PROCESS", "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS", "C_DEVICE_ATTESTATION"
INVALID = "COMPENSATED_EXPRESSION_INVALID"


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc)


T0, JAN10, JAN15, JAN16, JAN20, FEB01, FEB10, FEB15, FEB20, MAR01, MAR15, APR01 = (_at(d) for d in (
    "2026-01-01", "2026-01-10", "2026-01-15", "2026-01-16", "2026-01-20", "2026-02-01", "2026-02-10", "2026-02-15",
    "2026-02-20", "2026-03-01", "2026-03-15", "2026-04-01"))


def _iso(d: datetime | None) -> str | None:
    return None if d is None else d.isoformat().replace("+00:00", "Z")


@pytest.fixture(scope="module")
def org(client):
    """One organisation: control owner (proposes), risk approver (approves), CCO (reads the roll-up)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=ENT, tenant_id=TA, legal_name=f"{TA} Bank AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=SUBJ))
        db.add(Subject(subject_id=SUBJ, tenant_id=TA, entity_id=ENT, subject_type="LEGAL_ENTITY",
                       display_name=f"{TA} Bank AG"))
        for aid, roles in ((OWNER, ["CONTROL_OWNER"]), (REVIEWER, ["RISK_APPROVER"]), (CCO, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=TA, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def C(key: str) -> dict:
    return {"node_type": "CONTROL", "node_id": f"n_{key.lower()}", "control_key": key,
            "rationale": "Required by the obligation."}


def ALL(*keys: str) -> dict:
    return {"node_type": "ALL", "node_id": "root", "rationale": "Obligation logic.", "children": [C(k) for k in keys]}


def _obligation(versions) -> str:
    """An ADOPTED obligation lineage with released expression versions [(version, ast, valid_from, valid_to)]."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, new_id
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        from app.platform import next_record_seq
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=SUBJ,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.commit()
    for version, ast, vf, vt in versions:
        _release(lineage, version, ast, vf, vt)
    return lineage


def _release(lineage: str, version: int, ast: dict, valid_from: datetime, valid_to: datetime | None = None) -> None:
    """A released version recorded below the API, with its hash computed as a release computes it (intact)."""
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion
    from app.platform import digest, next_record_seq
    with AdminSession() as db:
        db.add(SatisfactionExpressionVersion(tenant_id=TA, obligation_lineage_id=lineage, version=version, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", valid_from=valid_from,
                                             valid_to=valid_to, record_seq=next_record_seq(db)))
        db.commit()


def _compensation_row(lineage: str, primary: str, status: str, start: datetime, end: datetime | None,
                      keys=(DEV,)) -> str:
    """A compensation record written below the API, in a given status."""
    from app.db import AdminSession
    from app.models import Compensation
    from app.platform import next_record_seq
    with AdminSession() as db:
        c = Compensation(tenant_id=TA, obligation_lineage_id=lineage, primary_control_key=primary,
                         compensating_expression=_compensating(keys), equivalence_rationale="probe compensation record",
                         status=status, valid_from=start, valid_to=end, record_seq=next_record_seq(db),
                         approved_by=REVIEWER if status in ("APPROVED", "REVOKED") else None)
        db.add(c)
        db.commit()
        return c.compensation_id


def _compensating(keys) -> dict:
    kids = [{"node_type": "CONTROL", "node_id": f"comp_{k}", "control_key": k} for k in keys]
    return kids[0] if len(kids) == 1 else {"node_type": "ALL", "node_id": "comp_all", "children": kids}


def _propose(client, lineage: str, start: datetime, end: datetime | None, *, primary: str, keys=(DEV,)):
    body = {"obligation_lineage_id": lineage, "primary_control_key": primary, "compensating_control_keys": list(keys),
            "equivalence_rationale": "The compensating control addresses the same objective for this scope.",
            "valid_from": _iso(start)}
    if end is not None:
        body["valid_to"] = _iso(end)
    return client.post("/api/compensations", headers=H(OWNER), json=body)


def _proposed(client, lineage: str, start, end, **kw) -> str:
    r = _propose(client, lineage, start, end, **kw)
    assert r.status_code == 200, r.text
    return r.json()["compensation_id"]


def _decide(client, cid: str, decision: str = "APPROVE"):
    return client.post(f"/api/compensations/{cid}/decide", headers=H(REVIEWER), json={"decision": decision, "reason": "ok"})


def _approved(client, cid: str) -> None:
    r = _decide(client, cid)
    assert r.status_code == 200 and r.json()["status"] == "APPROVED", r.text


def _versions(lineage: str):
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion as V
    with AdminSession() as db:
        rows = db.execute(select(V).where(V.tenant_id == TA, V.obligation_lineage_id == lineage)
                          .order_by(V.version)).scalars().all()
        for r in rows:
            db.expunge(r)
        return rows


def _range(v) -> tuple:
    from app.platform import ensure_utc
    return ensure_utc(v.valid_from), ensure_utc(v.valid_to)


def _wrap(ast: dict, primary: str, cid: str, keys=(DEV,)) -> dict:
    """``ast`` with its ``primary`` leaf inside cid's COMPENSATION node, exactly as an approval writes it."""
    def walk(n):
        if n.get("node_type") == "CONTROL" and n.get("control_key") == primary:
            return {"node_type": "COMPENSATION", "node_id": f"compensation_{cid[:8]}", "primary": n,
                    "compensating": _compensating(keys), "compensation_id": cid}
        return {**n, "children": [walk(c) for c in n["children"]]} if "children" in n else n
    return walk(copy.deepcopy(ast))


def _active(client, lineage: str, start: datetime, end: datetime) -> dict:
    """{primary control: compensation valid?} for every COMPENSATION node of the one expression in force over [start,
    end), as the roll-up evaluates it."""
    r = client.post(f"/api/obligations/{lineage}/preview", headers=H(CCO),
                    json={"period_from": _iso(start), "period_to": _iso(end)})
    assert r.status_code == 200, r.text
    [segment] = r.json()["segments"]
    out = {}

    def walk(n):
        if n.get("node_type") == "COMPENSATION":
            out[n["children"][0]["control_key"]] = n["compensation"]["valid"]
        for c in n.get("children") or []:
            walk(c)
    walk(segment["expression_trace"])
    return out


def _refused(r, code: str = INVALID, status: int = 409) -> dict:
    assert r.status_code == status, r.text
    assert r.json()["detail"]["error"] == code, r.text
    return r.json()["detail"]


def _state(lineage: str, cid: str) -> dict:
    from app.db import AdminSession
    from app.models import Compensation, CompensationEvent, OutboxEvent
    with AdminSession() as db:
        c = db.get(Compensation, cid)
        return {"versions": [(v.version, v.ast_hash, _range(v)) for v in _versions(lineage)], "status": c.status,
                "events": db.execute(select(func.count()).select_from(CompensationEvent).where(
                    CompensationEvent.compensation_id == cid)).scalar(),
                "outbox": db.execute(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.aggregate_id == cid)).scalar()}


def _two_overlapping(client, first: str):
    """Version 1 = ALL(INC, HUM) from 1 Jan, open-ended; an INC compensation over [15 Jan, 15 Feb) and a HUM compensation
    over [20 Jan, 20 Feb), both proposed, then approved in the given order. Returns (lineage, inc, hum, responses)."""
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    inc = _proposed(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,))
    hum = _proposed(client, lineage, JAN20, FEB20, primary=HUM, keys=(DEV,))
    order = (hum, inc) if first == "HUM" else (inc, hum)
    return lineage, inc, hum, [_decide(client, cid) for cid in order]


# ------------------------------------------------------------------------------------------------ 1-3. approval order
def test_hum_then_inc_is_approved_and_wraps_the_compensation_derived_version(client, org):
    lineage, inc, hum, (r_hum, r_inc) = _two_overlapping(client, "HUM")
    assert (r_hum.status_code, r_inc.status_code) == (200, 200), (r_hum.text, r_inc.text)
    v1, v2, v3 = _versions(lineage)
    assert v2.ast == _wrap(v1.ast, HUM, hum) and _range(v2) == (JAN20, None)
    # The base is version 2 (compensation-derived, the highest of the chain), from where the chain is in force in the
    # interval (15 Jan, version 1's period), open-ended as its base.
    assert v3.ast == _wrap(v2.ast, INC, inc, keys=(MON,)) and _range(v3) == (JAN15, None)


def test_inc_then_hum_is_approved_as_before(client, org):
    lineage, inc, hum, (r_inc, r_hum) = _two_overlapping(client, "INC")
    assert (r_inc.status_code, r_hum.status_code) == (200, 200), (r_inc.text, r_hum.text)
    v1, v2, v3 = _versions(lineage)
    assert v2.ast == _wrap(v1.ast, INC, inc, keys=(MON,)) and _range(v2) == (JAN15, None)
    assert v3.ast == _wrap(v2.ast, HUM, hum) and _range(v3) == (JAN20, None)


@pytest.mark.parametrize("first", ["HUM", "INC"])
def test_both_orders_leave_the_same_expression_content(client, org, first):
    lineage, inc, hum, _ = _two_overlapping(client, first)
    v1, v3 = _versions(lineage)[0], _versions(lineage)[-1]
    assert v3.ast == _wrap(_wrap(v1.ast, INC, inc, keys=(MON,)), HUM, hum)  # node positions do not depend on order


# ------------------------------------------------------------------------------------------- 4. own interval bounds
WINDOWS = [((T0, JAN15), {}), ((JAN15, JAN20), {INC: True}), ((JAN20, FEB15), {INC: True, HUM: True}),
           ((FEB15, FEB20), {INC: False, HUM: True}), ((FEB20, MAR01), {INC: False, HUM: False})]


@pytest.mark.parametrize("first", ["HUM", "INC"])
def test_each_compensation_applies_only_over_its_own_interval_in_either_order(client, org, first):
    lineage, *_ = _two_overlapping(client, first)
    active = {w: {k for k, ok in _active(client, lineage, *w).items() if ok} for w, _ in WINDOWS}
    assert active == {w: {k for k, ok in want.items() if ok} for w, want in WINDOWS}
    if first == "HUM":  # one version from 15 Jan carries both nodes: the HUM node is present, not valid, before 20 Jan
        assert _active(client, lineage, JAN15, JAN20) == {INC: True, HUM: False}


# --------------------------------------------------------------------------------------- 5. one-day compensation
def test_a_one_day_compensation_does_not_block_a_later_interval_crossing_its_start(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    day = _proposed(client, lineage, JAN15, JAN16, primary=INC, keys=(MON,))
    _approved(client, day)
    hum = _proposed(client, lineage, T0, FEB01, primary=HUM)
    _approved(client, hum)
    v1, v2, v3 = _versions(lineage)
    assert v3.ast == _wrap(v2.ast, HUM, hum) and _range(v3) == (T0, None)
    assert {w: _active(client, lineage, *w) for w in ((T0, JAN15), (JAN15, JAN16), (JAN16, FEB01), (FEB01, MAR01))} == {
        (T0, JAN15): {INC: False, HUM: True}, (JAN15, JAN16): {INC: True, HUM: True},
        (JAN16, FEB01): {INC: False, HUM: True}, (FEB01, MAR01): {INC: False, HUM: False}}


def test_a_three_version_chain_is_wrapped_at_its_highest_version(client, org):
    lineage = _obligation([(1, ALL(INC, HUM, MON), T0, None)])
    inc = _proposed(client, lineage, JAN15, FEB15, primary=INC)
    _approved(client, inc)  # version 2 from 15 Jan
    hum = _proposed(client, lineage, JAN20, FEB20, primary=HUM)
    _approved(client, hum)  # version 3 from 20 Jan
    mon = _proposed(client, lineage, JAN10, FEB01, primary=MON)  # versions 1, 2 and 3 are in force over it
    _approved(client, mon)
    v1, v2, v3, v4 = _versions(lineage)
    assert v4.ast == _wrap(v3.ast, MON, mon) and _range(v4) == (JAN10, None)
    assert {w: _active(client, lineage, *w) for w in ((JAN10, JAN15), (JAN15, JAN20), (JAN20, FEB01), (FEB01, FEB15))} == {
        (JAN10, JAN15): {INC: False, HUM: False, MON: True}, (JAN15, JAN20): {INC: True, HUM: False, MON: True},
        (JAN20, FEB01): {INC: True, HUM: True, MON: True}, (FEB01, FEB15): {INC: True, HUM: True, MON: False}}


def test_a_highest_version_lacking_a_compensation_of_a_lower_one_is_refused(client, org):
    base = ALL(INC, HUM, MON)
    lineage = _obligation([(1, base, T0, None)])
    i = _compensation_row(lineage, INC, "APPROVED", JAN15, MAR01)
    h = _compensation_row(lineage, HUM, "APPROVED", FEB01, MAR01)
    _release(lineage, 2, _wrap(_wrap(base, INC, i), HUM, h), FEB01)  # INC and HUM from 1 February
    _release(lineage, 3, _wrap(base, INC, i), JAN15, FEB01)  # the highest number: INC only, until 1 February
    before = db_fingerprint()
    # Versions 1, 3, 2 are in force in that order, each carrying more; but wrapping version 3 would drop HUM in February.
    detail = _refused(_propose(client, lineage, JAN10, FEB15, primary=MON))
    assert "[1, 2, 3]" in detail["message"] and "ending in the highest version" in detail["message"]
    assert db_fingerprint() == before


def _carried_then_dropped(lineage: str) -> str:
    """Version 2 carries an approved HUM compensation over [20 Jan, 1 Feb) only (as an authored version may carry an
    approved node forward over a shorter period); version 1, without it, is in force again from 1 February."""
    hum = _compensation_row(lineage, HUM, "APPROVED", JAN20, FEB20)
    _release(lineage, 2, _wrap(ALL(INC, HUM), HUM, hum), JAN20, FEB01)
    return hum


def test_a_version_with_fewer_compensations_after_one_with_more_inside_the_interval_is_refused(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _carried_then_dropped(lineage)
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,)))
    assert "[1, 2]" in detail["message"] and "fewer of these compensations" in detail["message"]
    assert db_fingerprint() == before


def test_the_written_version_ends_where_the_chain_drops_a_compensation_after_the_interval(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _carried_then_dropped(lineage)
    inc = _proposed(client, lineage, JAN15, _at("2026-01-25"), primary=INC, keys=(MON,))
    _approved(client, inc)
    v1, v2, v3 = _versions(lineage)
    # Never into version 1's later period: the HUM compensation, dropped from 1 February, is not brought back there.
    assert v3.ast == _wrap(v2.ast, INC, inc, keys=(MON,)) and _range(v3) == (JAN15, FEB01)
    assert _active(client, lineage, FEB01, FEB20) == {}


# ---------------------------------------------------------------------------------- 6-7. genuine changes still refuse
def test_a_genuine_expression_change_inside_the_interval_is_still_refused(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, MAR01), (2, ALL(INC, DEV), MAR01, None)])
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, FEB15, MAR15, primary=INC, keys=(MON,)))
    assert "[1, 2]" in detail["message"] and "differ in more than COMPENSATION nodes" in detail["message"]
    assert db_fingerprint() == before


def test_a_different_control_set_is_never_merged_with_a_compensation_chain(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, FEB01), (2, ALL(INC, DEV), FEB01, None)])
    _approved(client, _proposed(client, lineage, FEB10, MAR01, primary=INC, keys=(MON,)))  # version 3 = 2 + INC
    before = db_fingerprint()
    # Versions 2 and 3 are one chain, version 1 has another control set: refused, nothing written.
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=DEV, keys=(MON,)))
    assert "[1, 2, 3]" in detail["message"] and "differ in more than COMPENSATION nodes" in detail["message"]
    assert db_fingerprint() == before


def test_compensations_that_are_not_one_chain_ending_in_the_highest_version_are_refused(client, org):
    lineage = _obligation([(1, ALL(INC, HUM, MON), T0, None)])
    _approved(client, _proposed(client, lineage, MAR01, APR01, primary=HUM))  # version 2 = 1 + HUM, from 1 March
    _approved(client, _proposed(client, lineage, JAN10, JAN20, primary=INC))  # version 3 = 1 + INC, until 1 March
    v1, v2, v3 = _versions(lineage)
    assert (_range(v2), _range(v3)) == ((MAR01, None), (JAN10, MAR01))
    before = db_fingerprint()
    # Over [1 Feb, 15 Mar) versions 3 (INC) and 2 (HUM) are in force: version 3, the highest, lacks version 2's node.
    detail = _refused(_propose(client, lineage, FEB01, MAR15, primary=MON))
    assert "[2, 3]" in detail["message"] and "not one chain" in detail["message"]
    assert db_fingerprint() == before


def test_a_period_with_no_expression_between_chain_versions_is_refused(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, FEB01)])
    hum = _compensation_row(lineage, HUM, "APPROVED", FEB10, MAR01)
    _release(lineage, 2, _wrap(ALL(INC, HUM), HUM, hum), FEB10)  # nothing in force over [1 Feb, 10 Feb)
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,)))
    assert "no expression is in force over part of the interval" in detail["message"]
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------ 8. unrecognised differences refuse
def _variant(case: str, lineage: str, hum: str) -> dict:
    """Version 2's content (ALL(INC, HUM) with the approved HUM compensation) changed one way."""
    ast = _wrap(ALL(INC, HUM), HUM, hum)
    node = ast["children"][1]
    if case == "extra key on the COMPENSATION node":
        node["note"] = "added"
    elif case == "COMPENSATION node_id changed":
        node["node_id"] = "compensation_edited"
    elif case == "compensating branch changed":
        node["compensating"] = _compensating((MON,))
    elif case == "primary is not a CONTROL leaf":
        node["primary"] = {"node_type": "ALL", "node_id": "wrapped_all", "rationale": "x", "children": [C(HUM)]}
    elif case == "node wraps another control than its compensation's primary":
        ast = _wrap(ALL(INC, HUM), INC, hum)
    elif case == "unknown compensation id":
        node["compensation_id"] = "no-such-compensation"
        node["node_id"] = "compensation_no-such-"
    elif case in ("pending compensation", "rejected compensation"):
        cid = _compensation_row(lineage, HUM, case.split()[0].upper().replace("PENDING", "PENDING_APPROVAL"), JAN20, FEB20)
        ast = _wrap(ALL(INC, HUM), HUM, cid)
    elif case == "another obligation's compensation":
        other = _obligation([(1, ALL(INC, HUM), T0, None)])
        ast = _wrap(ALL(INC, HUM), HUM, _compensation_row(other, HUM, "APPROVED", JAN20, FEB20))
    elif case == "rationale of the expression changed":
        ast["rationale"] = "Obligation logic, reworded."
    elif case == "node type changed (ALL to ANY)":
        ast["node_type"] = "ANY"
    elif case == "unknown node type added":
        ast["children"].append({"node_type": "MYSTERY", "node_id": "m"})
    elif case == "identical re-release (no compensation between them)":
        ast = ALL(INC, HUM)
    return ast


CASES = ["extra key on the COMPENSATION node", "COMPENSATION node_id changed", "compensating branch changed",
         "primary is not a CONTROL leaf", "node wraps another control than its compensation's primary",
         "unknown compensation id", "pending compensation", "rejected compensation",
         "another obligation's compensation", "rationale of the expression changed", "node type changed (ALL to ANY)",
         "unknown node type added", "identical re-release (no compensation between them)"]


@pytest.mark.parametrize("case", CASES)
def test_a_difference_that_is_not_an_approved_compensation_is_refused(client, org, case):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    hum = _compensation_row(lineage, HUM, "APPROVED", JAN20, FEB20)
    _release(lineage, 2, _variant(case, lineage, hum), JAN20)
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,)))
    assert "[1, 2]" in detail["message"]
    assert db_fingerprint() == before


GROUP = {"node_type": "ALL", "node_id": "grp", "rationale": "A group carrying a control key.", "control_key": HUM,
         "children": [C(HUM)]}


@pytest.mark.parametrize("case", ["COMPENSATION node around a group, not a CONTROL leaf",
                                  "both versions structurally invalid"])
def test_versions_alike_in_everything_but_not_an_approval_s_node_are_refused(client, org, case):
    """Both versions share the same base, so only the COMPENSATION node shape or the structure check can refuse."""
    if case.startswith("COMPENSATION"):
        base = {**ALL(INC), "children": [C(INC), GROUP]}
        lineage = _obligation([(1, base, T0, None)])
        hum = _compensation_row(lineage, HUM, "APPROVED", JAN20, FEB20)
        wrapped = {**base, "children": [C(INC), {"node_type": "COMPENSATION", "node_id": f"compensation_{hum[:8]}",
                                                 "primary": GROUP, "compensating": _compensating((DEV,)),
                                                 "compensation_id": hum}]}
        why = "is not one a compensation approval writes"
    else:
        base = {**ALL(INC, HUM), "children": [C(INC), C(HUM), {"node_type": "MYSTERY", "node_id": "m"}]}
        lineage = _obligation([(1, base, T0, None)])
        hum = _compensation_row(lineage, HUM, "APPROVED", JAN20, FEB20)
        wrapped = _wrap(base, HUM, hum)
        why = "is not a valid expression"
    _release(lineage, 2, wrapped, JAN20)
    before = db_fingerprint()
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,)))
    assert "[1, 2]" in detail["message"] and why in detail["message"]
    assert db_fingerprint() == before


def test_the_same_content_carrying_the_approved_node_is_recognised(client, org):
    # The control for the cases above: version 2 exactly as the approval writes it is one chain with version 1.
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    hum = _compensation_row(lineage, HUM, "APPROVED", JAN20, FEB20)
    _release(lineage, 2, _wrap(ALL(INC, HUM), HUM, hum), JAN20)
    inc = _proposed(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,))
    _approved(client, inc)
    v1, v2, v3 = _versions(lineage)
    assert v3.ast == _wrap(v2.ast, INC, inc, keys=(MON,)) and _range(v3) == (JAN15, None)


def test_a_revoked_compensations_node_still_counts_as_written_by_an_approval(client, org):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    hum = _proposed(client, lineage, JAN20, FEB20, primary=HUM)
    _approved(client, hum)
    assert _decide(client, hum, "REVOKE").status_code == 200  # revocation writes no version; the node stays, inactive
    inc = _proposed(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,))
    _approved(client, inc)
    v1, v2, v3 = _versions(lineage)
    assert v3.ast == _wrap(v2.ast, INC, inc, keys=(MON,))
    assert _active(client, lineage, JAN20, FEB15) == {INC: True, HUM: False}


# ------------------------------------------------------------------------------------------ 9. integrity hashes
def _tamper(lineage: str, version: int) -> None:
    from sqlalchemy.orm.attributes import flag_modified
    from app.db import AdminSession
    from app.models import SatisfactionExpressionVersion as V
    with AdminSession() as db:
        v = db.execute(select(V).where(V.obligation_lineage_id == lineage, V.version == version)).scalar_one()
        v.ast = {**v.ast, "rationale": "edited in place after release"}
        flag_modified(v, "ast")
        db.commit()


@pytest.mark.parametrize("tampered", [1, 2], ids=["the lower version", "the highest version"])
def test_a_chain_version_that_fails_its_hash_refuses_proposal_and_approval(client, org, tampered):
    lineage = _obligation([(1, ALL(INC, HUM), T0, None)])
    _approved(client, _proposed(client, lineage, JAN20, FEB20, primary=HUM))  # version 2
    inc = _proposed(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,))  # accepted while both are intact
    _tamper(lineage, tampered)
    before, state = db_fingerprint(), _state(lineage, inc)
    detail = _refused(_decide(client, inc))
    assert f"version {tampered} no longer matches its recorded hash" in detail["message"]
    assert db_fingerprint() == before and _state(lineage, inc) == state
    assert (state["status"], state["events"], len(state["versions"])) == ("PENDING_APPROVAL", 1, 2)
    detail = _refused(_propose(client, lineage, JAN15, FEB15, primary=INC, keys=(MON,)))
    assert f"version {tampered} no longer matches its recorded hash" in detail["message"]
    assert db_fingerprint() == before
