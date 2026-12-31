"""T2-13: limit and cursor on the assurance list routes, default response unchanged.

The 14 December 2026 backend plan, T2-13 (gap F-F06 "lists unpaginated"; the audit names /obligations, /issues,
/exceptions, /compensations, /controls and /risk-acceptances, against TIM-REQ-018 and API-REQ-012): "Add limit and cursor
to assurance list routes, default response unchanged"; acceptance "Stable paging under concurrent writes".

What is tested, against routers/assurance.py (T2-13 block) and app/pagination.py:
  * without ``limit`` and ``cursor`` each route answers exactly as before: the bare list, every row, the old order;
  * with either, the ZA-API-001 §04 envelope; walked at quiescence, the pages together are exactly the default list;
  * rows inserted and updated between pages are neither repeated nor passed over, and no row recorded after the first
    page's watermark is listed (TIM-REQ-018), on five lists. /risk-acceptances is the documented exception: its rows
    carry no record sequence, so a row recorded mid-walk that sorts after the page read is listed; nothing repeats or is
    passed over;
  * an obligation revised mid-walk keeps its place and is shown as the revision current at the watermark;
  * the controls' derived state keeps the first page's record cutoff and window on every page;
  * the cursor is bound to organisation, list, sort and page size, and is refused when expired or altered (§11);
  * authorization, entity scoping and tenant isolation are as they were; reads write nothing;
  * a page of the register reads a fixed number of statements;
  * PostgreSQL: a write still in flight while the first page is read is not listed once it commits.
Each test builds or reads its own organisations' rows; nothing here depends on the demo data.
"""
from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from conftest import H, add_principal
from key_evidence_support import today_is
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-alp-{TAG}", f"tenant-alpb-{TAG}"
CCO, OWNER, APPROVER, TSA, E_READER = (f"alp-cco-{TAG}", f"alp-owner-{TAG}", f"alp-approver-{TAG}", f"alp-tsa-{TAG}",
                                       f"alp-e-{TAG}")
B_CCO = f"alpb-cco-{TAG}"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
OLDEST = T0 - timedelta(days=400)   # sorts after every seeded row in the newest-first lists
NEWEST = T0 + timedelta(days=400)   # sorts before every seeded row in them
ID = {"/api/obligations": "revision_id", "/api/controls": "control_implementation_id",
      "/api/exceptions": "exception_id", "/api/compensations": "compensation_id", "/api/issues": "issue_id",
      "/api/risk-acceptances": "risk_acceptance_id"}
ROUTES = list(ID)
PINNED = [r for r in ROUTES if r != "/api/risk-acceptances"]
SORT = {"/api/exceptions": "valid_from:desc,exception_id"}
W: dict = {}


@pytest.fixture(autouse=True)
def _read_at_one_instant(monkeypatch):
    """Each register row states the instant its current assurance was read at, so reads are compared at the same one: that
    of the register's reference (test_obligation_register_queries.py)."""
    today_is(monkeypatch, 2026, 3, 20)


# ---------------------------------------------------------------------------------------------------------- the world
def _ids(rows, route):
    return [r[ID[route]] for r in rows]


def _seq(db) -> int:
    from app.platform import next_record_seq
    return next_record_seq(db)


@pytest.fixture(scope="module")
def world(client):
    """Organisation TA with seven or more rows in every list (some tied on the primary sort), organisation TB with a few;
    each row written as its producer writes it (through the API where the API creates it)."""
    from app.db import CELL_ID, AdminSession
    from app.engines import governance
    from app.models import (Compensation, ControlDefinition, ControlImplementation, Issue, LegalEntity,
                            ObligationDefinition, ObligationInstance, RiskAcceptance, Subject, Tenant, new_id)
    with AdminSession() as db:
        for tenant in (TA, TB):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
        db.flush()
        for aid, tenant, roles in ((CCO, TA, ["CCO"]), (OWNER, TA, ["CONTROL_OWNER"]), (APPROVER, TA, ["RISK_APPROVER"]),
                                   (TSA, TA, ["TENANT_SECURITY_ADMIN"]), (E_READER, TA, []), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one().obligation_definition_id
        cdef = db.execute(select(ControlDefinition).where(
            ControlDefinition.key == "C_AI_MONITORING_LOGS")).scalar_one().control_definition_id
        W["odef"], W["cdef"] = odef, cdef
        for tenant in (TA, TB):
            ent, le = new_id(), new_id()
            db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"alp {ent[:8]} AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=le))
            db.add(Subject(subject_id=le, tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                           display_name=f"alp {ent[:8]} AG"))
            assets = [new_id() for _ in range(12)]
            for s in assets:
                db.add(Subject(subject_id=s, tenant_id=tenant, entity_id=ent, subject_type="AI_ASSET",
                               display_name=f"alp system {s[:8]}"))
            W[tenant] = {"entity": ent, "subject": le, "assets": assets}
        db.flush()

        def obligation(tenant, seq):
            o = ObligationInstance(lineage_id=new_id(), tenant_id=tenant, entity_id=W[tenant]["entity"],
                                   subject_id=W[tenant]["subject"], obligation_definition_id=odef,
                                   determination_revision_id=new_id(), attestation_id=new_id(), lifecycle="ADOPTED",
                                   valid_from=T0, record_from_seq=seq)
            db.add(o)
            return o
        tied = _seq(db)
        lineages = [obligation(TA, tied).lineage_id for _ in range(3)]  # three adopted at one record sequence
        lineages += [obligation(TA, _seq(db)).lineage_id for _ in range(5)]
        for _ in range(2):
            obligation(TB, _seq(db))
        W["lineages"] = lineages

        tied = _seq(db)  # three control implementations recorded at one sequence (no policy: a configuration error)
        for s in W[TA]["assets"][8:11]:
            db.add(ControlImplementation(tenant_id=TA, entity_id=W[TA]["entity"], subject_id=s, control_definition_id=cdef,
                                         method="tied", valid_from=T0, record_seq=tied))
        db.add(ControlImplementation(tenant_id=TB, entity_id=W[TB]["entity"], subject_id=W[TB]["assets"][0],
                                     control_definition_id=cdef, method="b", valid_from=T0, record_seq=_seq(db)))

        def compensation(tenant, lineage, valid_from):
            db.add(Compensation(tenant_id=tenant, obligation_lineage_id=lineage, primary_control_key="C_HUMAN_OVERSIGHT",
                                compensating_expression={"node_type": "ALL", "node_id": "root", "children": []},
                                equivalence_rationale="probe", valid_from=valid_from, record_seq=_seq(db)))
        for i, days in enumerate((5, 5, 5, 4, 3, 2, 1, 0)):
            compensation(TA, lineages[i], T0 + timedelta(days=days))
        for _ in range(2):
            compensation(TB, new_id(), T0)

        def issue(tenant, created_at):
            iss = Issue(tenant_id=tenant, title="Pagination probe issue", issue_type="CONTROL_FAILURE",
                        source_ref_type="Probe", source_ref_id=new_id(), dedupe_key=new_id(), created_at=created_at)
            db.add(iss)
            db.flush()
            governance.record_issue_created(db, issue=iss, actor_id="system")
            return iss
        for days in (5, 5, 5, 4, 3, 2, 1, 0):
            issue(TA, T0 + timedelta(days=days))
        for _ in range(2):
            issue(TB, T0)
        db.add(RiskAcceptance(tenant_id=TB, scope_ref="b", residual_risk_statement="b", approver_id=B_CCO, valid_from=T0))
        db.commit()
    # Readers scoped to one legal entity, granted through the role registry as an organisation would.
    r = client.post("/api/role-assignments", headers=H(TSA), json={
        "principal_id": E_READER, "role_code": "CCO", "scope_type": "LEGAL_ENTITY", "scope_id": W[TA]["entity"],
        "reason": "Entity-scoped reader for the pagination tests"})
    assert r.status_code == 201, r.text
    for s in W[TA]["assets"][:5]:  # five controls through the API, each recorded at its own sequence
        r = client.post("/api/controls", headers=H(OWNER), json={
            "control_key": "C_HUMAN_OVERSIGHT", "subject_id": s, "method": "probe", "valid_from": T0.isoformat(),
            "automation_requirement": "NONE", "tests": [{"name": "probe", "source_class": "MANUAL"}]})
        assert r.status_code == 200, r.text
    for i, days in enumerate((5, 5, 5, 4, 3, 2, 1, 0)):  # exceptions and risk acceptances through the API, three tied
        start = T0 + timedelta(days=days)
        r = client.post("/api/exceptions", headers=H(CCO), json={
            "target_type": "OBLIGATION", "target_id": lineages[i], "reason": f"probe {i}",
            "valid_from": start.isoformat(), "valid_to": (start + timedelta(days=30)).isoformat()})
        assert r.status_code == 200, r.text
        r = client.post("/api/risk-acceptances", headers=H(APPROVER), json={
            "scope_ref": f"probe {i}", "residual_risk_statement": "Accepted for the probe.", "valid_from": start.isoformat()})
        assert r.status_code == 200, r.text
    r = client.post("/api/exceptions", headers=H(B_CCO), json={
        "target_type": "CONTROL", "target_id": _ids(client.get("/api/controls", headers=H(B_CCO)).json(),
                                                    "/api/controls")[0],
        "reason": "b", "valid_from": T0.isoformat(), "valid_to": (T0 + timedelta(days=1)).isoformat()})
    assert r.status_code == 200, r.text
    return True


def _walk(client, route, limit, actor=CCO, between=None) -> list[dict]:
    """Every page of one walk, ``between()`` run once after the first page."""
    pages, cursor = [], None
    while True:
        params = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        r = client.get(route, headers=H(actor), params=params)
        assert r.status_code == 200, r.text
        pages.append(r.json())
        if between is not None and len(pages) == 1:
            between()
        cursor = pages[-1]["page"]["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 100


def _items(pages) -> list[dict]:
    return [i for p in pages for i in p["items"]]


def _comparable(route, items):
    """Items as compared across reads: the controls' derived window is the time of the read."""
    if route != "/api/controls":
        return items
    out = json.loads(json.dumps(items))
    for i in out:
        i["current_state"].pop("window_from", None)
        i["current_state"].pop("window_to", None)
    return out


# ------------------------------------------------------------------------------------------------- default unchanged
def _reference(route, tenant):
    """The list as the route built it before T2-13, read independently of it. Since BR-38 an exception also says what its
    recorded state amounts to now (ZA-GLS-001 §07 EXPIRED "Approved interval ended"; ZA-STA-001 WF-STA-04)."""
    from app.db import AdminSession
    from app.models import Compensation, ControlImplementation, ExceptionRecord, Issue, RiskAcceptance
    from app.platform import ensure_utc, to_dict
    from test_obligation_register_queries import _reference as register_reference
    plain = {"/api/exceptions": (ExceptionRecord, (ExceptionRecord.valid_from.desc(), ExceptionRecord.exception_id)),
             "/api/compensations": (Compensation, (Compensation.valid_from.desc(), Compensation.compensation_id)),
             "/api/issues": (Issue, (Issue.created_at.desc(), Issue.issue_id)),
             "/api/risk-acceptances": (RiskAcceptance, (RiskAcceptance.valid_from.desc(),
                                                         RiskAcceptance.risk_acceptance_id)),
             "/api/controls": (ControlImplementation, (ControlImplementation.record_seq,
                                                       ControlImplementation.control_implementation_id))}
    with AdminSession() as db:
        if route == "/api/obligations":
            return json.loads(json.dumps(register_reference(db, tenant), default=str))
        model, order = plain[route]

        def item(x) -> dict:
            if model is not ExceptionRecord:
                return to_dict(x)
            ended = x.state == "APPROVED" and ensure_utc(x.valid_to) <= datetime.now(timezone.utc)
            return {**to_dict(x), "effective_state": "EXPIRED" if ended else x.state}
        return json.loads(json.dumps([item(x) for x in db.execute(
            select(model).where(model.tenant_id == tenant).order_by(*order)).scalars()], default=str))


@pytest.mark.parametrize("route", ROUTES)
def test_without_limit_or_cursor_the_answer_is_the_unchanged_bare_list(client, world, route):
    r = client.get(route, headers=H(CCO))
    assert r.status_code == 200, r.text
    got = r.json()
    assert isinstance(got, list) and len(got) >= 7
    ref = _reference(route, TA)
    if route == "/api/controls":  # the item is the row plus its definition, subject and derived state, as before, and
        # (T1, additive) its latest valid evaluation and whether it needs action (engines/control_status)
        assert [{k: i[k] for k in ref[0]} for i in got] == ref
        assert all(set(i) == set(ref[0]) | {"definition", "subject", "current_state", "latest_evaluation", "needs_action"}
                   for i in got)
    else:  # the register is exactly the per-row result; the four governance lists exactly their rows
        assert got == ref
    if route == "/api/obligations":
        assert all(i["record_to_seq"] is None for i in got)


# ---------------------------------------------------------------------------------------------- pages at quiescence
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("limit", [1, 2, 3])
def test_the_pages_together_are_exactly_the_default_list(client, world, route, limit):
    default = client.get(route, headers=H(CCO)).json()
    pages = _walk(client, route, limit)
    assert _comparable(route, _items(pages)) == _comparable(route, default)
    first = pages[0]["page"]
    assert set(pages[0]) == {"items", "page"} and set(first) == {"next_cursor", "has_more", "watermark", "limit"}
    assert first["watermark"]["perspective"] == "CURRENT" and isinstance(first["watermark"]["record_seq"], int)
    for p in pages:
        assert p["page"]["watermark"] == first["watermark"] and p["page"]["limit"] == limit
        assert p["page"]["has_more"] is (p["page"]["next_cursor"] is not None)
    assert all(len(p["items"]) == limit for p in pages[:-1]) and 1 <= len(pages[-1]["items"]) <= limit
    assert pages[-1]["page"]["has_more"] is False


@pytest.mark.parametrize("route", ROUTES)
def test_a_page_larger_than_the_list_is_one_page_and_the_maximum_is_accepted(client, world, route):
    default = client.get(route, headers=H(CCO)).json()
    for limit in (len(default), 200):
        pages = _walk(client, route, limit)
        assert len(pages) == 1 and pages[0]["page"]["next_cursor"] is None and pages[0]["page"]["has_more"] is False
        assert _comparable(route, pages[0]["items"]) == _comparable(route, default)


# ------------------------------------------------------------------------------------- concurrent writes between pages
def _write_between(route) -> dict:
    """Rows inserted where a later page would list them, and rows on later pages updated, as their producers do.
    Returns {"new": IDs recorded after the first page (never listed on a pinned walk), "late": the one new
    /risk-acceptances row that sorts after the first page, "changed": {ID: expected value after the update}}."""
    from app.db import AdminSession
    from app.engines import governance
    from app.models import Compensation, ControlImplementation, Issue, ObligationInstance, new_id
    default = W["client"].get(route, headers=H(CCO)).json()
    later = default[-2]  # on a later page for every limit used
    out = {"new": [], "late": None, "changed": {}}
    if route == "/api/risk-acceptances":
        for when in (OLDEST, NEWEST):
            r = W["client"].post(route, headers=H(APPROVER), json={
                "scope_ref": "mid-walk", "residual_risk_statement": "Recorded mid-walk.", "valid_from": when.isoformat()})
            assert r.status_code == 200, r.text
            out["new"].append(r.json()["risk_acceptance_id"])
        out["late"] = out["new"][0]
        return out
    if route == "/api/exceptions":
        for when in (OLDEST, NEWEST):
            r = W["client"].post(route, headers=H(CCO), json={
                "target_type": "OBLIGATION", "target_id": W["lineages"][0], "reason": "mid-walk",
                "valid_from": when.isoformat(), "valid_to": (when + timedelta(days=1)).isoformat()})
            assert r.status_code == 200, r.text
            out["new"].append(r.json()["exception_id"])
        pending = next(x for x in reversed(default) if x["state"] == "PENDING_APPROVAL")
        r = W["client"].post(f"/api/exceptions/{pending['exception_id']}/decide", headers=H(APPROVER),
                             json={"decision": "APPROVE"})
        assert r.status_code == 200, r.text
        out["changed"][pending["exception_id"]] = ("state", "APPROVED")
        return out
    with AdminSession() as db:
        if route == "/api/obligations":
            # A lineage on a later page is revised (its revision closed, the next recorded at the same sequence, as every
            # lifecycle change does), and a new lineage is adopted.
            k = _seq(db)
            old = db.get(ObligationInstance, later["revision_id"])
            old.record_to_seq = k
            db.add(ObligationInstance(lineage_id=old.lineage_id, tenant_id=TA, entity_id=old.entity_id,
                                      subject_id=old.subject_id, obligation_definition_id=old.obligation_definition_id,
                                      determination_revision_id=old.determination_revision_id,
                                      attestation_id=old.attestation_id, owner_actor_id=CCO, lifecycle="ADOPTED",
                                      valid_from=old.valid_from, record_from_seq=k))
            new = ObligationInstance(lineage_id=new_id(), tenant_id=TA, entity_id=W[TA]["entity"],
                                     subject_id=W[TA]["subject"], obligation_definition_id=W["odef"],
                                     determination_revision_id=new_id(), attestation_id=new_id(), lifecycle="ADOPTED",
                                     valid_from=T0, record_from_seq=_seq(db))
            db.add(new)
            db.flush()
            out["new"].append(new.revision_id)
            out["changed"][later["revision_id"]] = ("record_to_seq", None)
        elif route == "/api/controls":
            ci = ControlImplementation(tenant_id=TA, entity_id=W[TA]["entity"], subject_id=W[TA]["assets"][11],
                                       control_definition_id=W["cdef"], method="mid-walk", valid_from=T0,
                                       record_seq=_seq(db))
            db.add(ci)
            db.flush()
            out["new"].append(ci.control_implementation_id)
        elif route == "/api/compensations":
            c = Compensation(tenant_id=TA, obligation_lineage_id=W["lineages"][0], primary_control_key="C_HUMAN_OVERSIGHT",
                             compensating_expression={"node_type": "ALL", "node_id": "root", "children": []},
                             equivalence_rationale="mid-walk", valid_from=OLDEST, record_seq=_seq(db))
            db.add(c)
            db.get(Compensation, later["compensation_id"]).status = "REJECTED"
            db.flush()
            out["new"].append(c.compensation_id)
            out["changed"][later["compensation_id"]] = ("status", "REJECTED")
        elif route == "/api/issues":
            iss = Issue(tenant_id=TA, title="Mid-walk issue", issue_type="CONTROL_FAILURE", source_ref_type="Probe",
                        source_ref_id=new_id(), dedupe_key=new_id(), created_at=OLDEST)
            db.add(iss)
            db.flush()
            governance.record_issue_created(db, issue=iss, actor_id="system")
            db.get(Issue, later["issue_id"]).state = "IN_REMEDIATION"
            out["new"].append(iss.issue_id)
            out["changed"][later["issue_id"]] = ("state", "IN_REMEDIATION")
        db.commit()
    return out


@pytest.mark.parametrize("route", ROUTES)
def test_writes_between_pages_neither_repeat_nor_pass_over_rows(client, world, route):
    """The acceptance: stable paging under concurrent writes. On a pinned list the walk is exactly the list as it was
    when the walk began; /risk-acceptances lists the one new row that sorts after the first page, in its place."""
    W["client"] = client
    before = client.get(route, headers=H(CCO)).json()
    done = {}
    pages = _walk(client, route, 2, between=lambda: done.update(_write_between(route)))
    walked = _ids(_items(pages), route)
    after = _ids(client.get(route, headers=H(CCO)).json(), route)
    assert len(walked) == len(set(walked)), "a row was listed twice"
    assert all(n in after for n in done["new"]), "the writes did not happen"
    if route in PINNED:
        assert walked == _ids(before, route)
        assert not set(done["new"]) & set(walked)
    else:
        assert [i for i in walked if i not in done["new"]] == _ids(before, route)
        assert walked == _ids(before, route) + [done["late"]]  # the OLDEST one sorts last; the NEWEST one is not listed
    items = {i[ID[route]]: i for i in _items(pages)}
    for row_id, (field, value) in done["changed"].items():
        assert items[row_id][field] == value  # the row stays in its place, shown as read (as at W for a revision)
    assert all(p["page"]["watermark"] == pages[0]["page"]["watermark"] for p in pages)
    if route == "/api/controls":  # later pages still derive the state at the first page's watermark, not the new one
        cutoffs = {i["current_state"]["record_watermark"]["record_seq"] for p in pages[1:] for i in p["items"]
                   if "record_watermark" in i["current_state"]}
        assert cutoffs == {pages[0]["page"]["watermark"]["record_seq"]}


def test_an_obligation_revised_mid_walk_is_listed_as_the_revision_current_at_the_watermark(client, world):
    W["client"] = client
    before = client.get("/api/obligations", headers=H(CCO)).json()
    pages = _walk(client, "/api/obligations", 3, between=lambda: W.update(rev=_write_between("/api/obligations")))
    revised = next(iter(W["rev"]["changed"]))
    walked = {i["revision_id"]: i for i in _items(pages)}
    then = next(i for i in before if i["revision_id"] == revised)
    # Its current assurance is always as known at the read, which for this page is after the revision, and says so.
    seen, first = (i["current_assurance"].pop("record_watermark") for i in (walked[revised], then))
    assert seen["cell_id"] == first["cell_id"] and seen["record_seq"] > first["record_seq"]
    assert walked[revised] == then  # the revision, its place and its record_to_seq exactly as at the watermark
    now = [i for i in client.get("/api/obligations", headers=H(CCO)).json() if i["lineage_id"] == then["lineage_id"]]
    assert len(now) == 1 and now[0]["revision_id"] != revised and now[0]["owner_actor_id"] == CCO


def test_control_pages_keep_the_first_pages_record_cutoff_and_window(client, world):
    import time
    pages = []
    cursor = None
    while True:
        r = client.get("/api/controls", headers=H(CCO), params={"limit": 1, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        pages.append(r.json())
        cursor = pages[-1]["page"]["next_cursor"]
        if cursor is None:
            break
        time.sleep(0.002)  # later pages are read at a later instant
    seq = pages[0]["page"]["watermark"]["record_seq"]
    states = [i["current_state"] for p in pages for i in p["items"] if i["current_state"].get("state")]
    assert len(states) >= 5
    assert {(s["window_from"], s["window_to"]) for s in states} == {(states[0]["window_from"], states[0]["window_to"])}
    assert all(s["record_watermark"] == {"cell_id": s["record_watermark"]["cell_id"], "record_seq": seq,
                                         "perspective": "CURRENT"} for s in states)


# ------------------------------------------------------------------------------------------------------ the cursor
def _first_cursor(client, route, limit=2, actor=CCO) -> str:
    r = client.get(route, headers=H(actor), params={"limit": limit})
    assert r.status_code == 200, r.text
    assert r.json()["page"]["next_cursor"]
    return r.json()["page"]["next_cursor"]


def _refused(r, code="invalid_cursor"):
    assert r.status_code == 400 and r.json()["detail"]["error"] == code, r.text


@pytest.mark.parametrize("route", ROUTES)
def test_a_cursor_is_bound_to_its_organisation_list_and_page_size(client, world, route):
    cursor = _first_cursor(client, route)
    _refused(client.get(route, headers=H(B_CCO), params={"limit": 2, "cursor": cursor}))   # another organisation
    other = ROUTES[(ROUTES.index(route) + 1) % len(ROUTES)]
    _refused(client.get(other, headers=H(CCO), params={"limit": 2, "cursor": cursor}))     # another list
    _refused(client.get(route, headers=H(CCO), params={"limit": 3, "cursor": cursor}))     # another page size
    _refused(client.get(route, headers=H(CCO), params={"cursor": cursor}))                 # the default page size
    body, sig = cursor.split(".")
    flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
    for bad in (f"{flipped}.{sig}", f"{body}.{sig[::-1]}", "not-a-cursor", body):
        _refused(client.get(route, headers=H(CCO), params={"limit": 2, "cursor": bad}))
    ok = client.get(route, headers=H(CCO), params={"limit": 2, "cursor": cursor})
    assert ok.status_code == 200, ok.text


def test_an_expired_or_foreign_layout_cursor_is_refused_and_a_cursor_alone_continues_at_the_default_size(client, world):
    import time
    from app import pagination
    first = client.get("/api/exceptions", headers=H(CCO)).json()
    row = first[0]
    seq = client.get("/api/exceptions", headers=H(CCO), params={"limit": 1}).json()["page"]["watermark"]["record_seq"]
    scope = f"assurance-exceptions:{TA}"

    def make(limit, position, **kw):
        fp = pagination.query_fingerprint({"limit": limit, "sort": SORT["/api/exceptions"]})
        return pagination.encode_cursor(scope=scope, query=fp, position=position, watermark=seq, **kw)
    position = [row["valid_from"].replace("Z", "+00:00"), row["exception_id"]]
    expired = make(2, position, now=time.time() - 2 * pagination.CURSOR_TTL_SECONDS)
    _refused(client.get("/api/exceptions", headers=H(CCO), params={"limit": 2, "cursor": expired}), "cursor_expired")
    for layout in ([row["exception_id"]], [1, row["exception_id"]], [position[0], row["exception_id"], 3], "x"):
        _refused(client.get("/api/exceptions", headers=H(CCO), params={"limit": 2, "cursor": make(2, layout)}))
    alone = client.get("/api/exceptions", headers=H(CCO), params={"cursor": make(50, position)})
    assert alone.status_code == 200, alone.text
    assert alone.json()["page"]["limit"] == 50 and _ids(alone.json()["items"], "/api/exceptions") == \
        _ids(first[1:], "/api/exceptions")
    # The controls' cursor must carry the first page's window; one without it is not this list's cursor.
    cfp = pagination.query_fingerprint({"limit": 2, "sort": "record_seq,control_implementation_id"})
    for context in (None, {}, {"window_to": "yesterday"}, {"window_to": 5}):
        bad = pagination.encode_cursor(scope=f"assurance-controls:{TA}", query=cfp, position=[0, ""], watermark=seq,
                                       context=context)
        _refused(client.get("/api/controls", headers=H(CCO), params={"limit": 2, "cursor": bad}))


@pytest.mark.parametrize("route", ROUTES)
def test_limit_and_cursor_are_validated(client, world, route):
    for params in ({"limit": 0}, {"limit": 201}, {"limit": -1}, {"limit": "x"}, {"limit": 2.5}, {"cursor": ""},
                   {"cursor": "a" * 2049}):
        r = client.get(route, headers=H(CCO), params=params)
        assert r.status_code == 422, (params, r.text)


# ------------------------------------------------------------------------------- authorization and tenant isolation
@pytest.mark.parametrize("route", ROUTES)
def test_authorization_entity_scope_and_tenant_isolation_are_unchanged(client, world, route):
    cursor = _first_cursor(client, route)
    fingerprint = db_fingerprint()
    for actor in (TSA, E_READER):  # no dossier read; dossier read for one legal entity only (no entity on a list)
        n = denials(actor)
        for params in ({}, {"limit": 2}, {"limit": 2, "cursor": cursor}):
            r = client.get(route, headers=H(actor), params=params)
            assert r.status_code == 403, (actor, params, r.text)
        assert denials(actor) == n + 3
    assert db_fingerprint() == fingerprint  # refusals record only their denial rows; reads write nothing
    mine, theirs = _ids(_items(_walk(client, route, 1)), route), _ids(_items(_walk(client, route, 1, actor=B_CCO)), route)
    assert mine and theirs and not set(mine) & set(theirs)
    assert _ids(client.get(route, headers=H(B_CCO)).json(), route) == theirs
    assert db_fingerprint() == fingerprint


# --------------------------------------------------------------------------------------------------- statement count
def test_a_register_page_reads_a_fixed_number_of_statements(client, world):
    from app.db import AdminSession
    from app.routers.assurance import obligations

    def measure(limit):
        with AdminSession() as db:
            db.expunge_all()
            n = []
            bind = db.connection()
            hook = lambda *a: n.append(1)  # noqa: E731
            event.listen(bind, "before_cursor_execute", hook)
            try:
                out = obligations(limit=limit, cursor=None, ctx=SimpleNamespace(db=db, tenant=TA))
            finally:
                event.remove(bind, "before_cursor_execute", hook)
            db.rollback()
            return len(n), out
    small, page2 = measure(2)
    large, page6 = measure(6)
    assert len(page2["items"]) == 2 and len(page6["items"]) == 6
    # The page's watermark, revisions, definitions, subjects, the latest watermark (a later page's is not the page's),
    # the snapshots, exception counts.
    assert small == large == 7


# ------------------------------------------------------------------------------------------------ PostgreSQL only
def test_a_write_in_flight_while_the_first_page_is_read_is_not_listed_after_it_commits(client, world):
    """A real concurrent writer: its exception (valid_from sorting onto a later page) and its record sequence are held
    uncommitted while the first page is read, then committed before the next. The record sequence is allocated under a
    row lock held to commit (platform.next_record_seq), so the first page's watermark is below it and the row is never
    listed. The first page is not blocked by the writer's lock."""
    from app.db import IS_POSTGRES, AdminSession
    from app.engines import governance
    if not IS_POSTGRES:  # needs a second concurrent transaction and the record-sequence row lock
        pytest.skip("PostgreSQL-only")  # verbatim: the CI backend-unit gate's --allow-skip-reason
    before = _ids(client.get("/api/exceptions", headers=H(CCO)).json(), "/api/exceptions")
    writer = AdminSession()
    try:
        # A day before OLDEST, so it sorts strictly last: an earlier test's mid-walk exception is dated OLDEST, and a tie
        # on valid_from would fall to the random exception_id.
        x, _ = governance.request_exception(writer, tenant_id=TA, actor_id=CCO, target_type="OBLIGATION",
                                            target_id=W["lineages"][1], reason="in flight",
                                            valid_from=OLDEST - timedelta(days=1), valid_to=OLDEST)
        writer.flush()
        held_seq, held_id = x.record_seq, x.exception_id
        got: dict = {}
        reader = threading.Thread(target=lambda: got.update(
            r=client.get("/api/exceptions", headers=H(CCO), params={"limit": 2})))
        reader.start()
        reader.join(60)
        assert not reader.is_alive(), "the first page waited for the writer"
        first = got["r"].json()
        assert first["page"]["watermark"]["record_seq"] < held_seq
        writer.commit()
    finally:
        writer.close()
    pages = [first]
    while pages[-1]["page"]["next_cursor"]:
        r = client.get("/api/exceptions", headers=H(CCO), params={"limit": 2, "cursor": pages[-1]["page"]["next_cursor"]})
        assert r.status_code == 200, r.text
        pages.append(r.json())
    walked = _ids(_items(pages), "/api/exceptions")
    assert walked == before and held_id not in walked
    assert _ids(client.get("/api/exceptions", headers=H(CCO)).json(), "/api/exceptions")[-1] == held_id
