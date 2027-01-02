"""GET /dashboard/tab-counts (T2 tab counts): the counts the organisation's page tabs show, counted in the database.

The pages counted their lists in the browser, if at all; no organisation tab showed a count. This read gives each tab's
count in one request per page view, with the rule it follows. The product owner's definitions:

  exceptions, compensations   pending approvals, the viewer's own included (T1 approved rule 5)
  issues                      open issues
  risk_acceptances            in force now
  evidence_conflicts          open conflicts
  ipe_anomalies               undecided anomalies
  legal_holds                 evidence under a legal hold in force
  decisions                   decisions eligible for attestation (T1 approved rule 4)
  obligations                 adopted obligations
  people, invitations         active people; open invitations, apart

Also: every count the summary or the alerts bell shows agrees with them; each count is given only to those its tab's
list is served to (and a count left out is never a recorded refusal); the organisation scope is the caller's own; the
read writes nothing and takes the same number of queries whatever the number of records; and the obligation register
counts only the exceptions in force (pending approvals apart). Every scenario runs in an organisation of its own, so each
count is exactly what the test recorded. Runs on SQLite and on PostgreSQL 17 (tests/test_dashboard_tab_counts_rls.py
proves the organisation boundary below the API on PostgreSQL).
"""
from __future__ import annotations

import secrets
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import event

from conftest import H, add_principal
from test_dashboard_summary import (DAY, NOW, TAG, _add, _anomaly, _applicability, _compensation, _determination,
                                    _evidence, _exception, _issue, _next_seq, _obligation, _one_of_each, _org, _seq,
                                    _summary)

TAB_COUNTS = "/api/dashboard/tab-counts"
SECTIONS = ("exceptions", "compensations", "issues", "risk_acceptances", "evidence_conflicts", "ipe_anomalies",
            "legal_holds", "decisions", "obligations", "people", "invitations")


def _counts(client, actor: str, *sections: str) -> dict:
    """The tab counts `actor` is given (every section they may have when none is named)."""
    query = "&".join(f"section={s}" for s in sections)
    r = client.get(f"{TAB_COUNTS}?{query}" if query else TAB_COUNTS, headers=H(actor))
    assert r.status_code == 200, r.text
    return r.json()


def _list(client, actor: str, path: str) -> list:
    r = client.get(f"/api{path}", headers=H(actor))
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------------------------------ records
def _risk(t: dict, valid_from, valid_to=None) -> str:
    from app.models import RiskAcceptance
    [r] = _add(RiskAcceptance(tenant_id=t["tenant"], scope_ref="tc probe", residual_risk_statement="tc probe",
                              approver_id=t["cco"], valid_from=valid_from, valid_to=valid_to))
    return r


def _conflict(t: dict, status: str = "OPEN") -> str:
    from app.models import EvidenceConflict
    [c] = _add(EvidenceConflict(tenant_id=t["tenant"], member_evidence_ids=["tc-a", "tc-b"], description="tc probe",
                                status=status, disposition="tc probe" if status == "RESOLVED" else None))
    return c


def _hold(t: dict, evidence_id: str, status: str = "ACTIVE") -> str:
    from app.models import LegalHold
    [h] = _add(LegalHold(tenant_id=t["tenant"], evidence_id=evidence_id, authority="tc probe", reason="tc probe",
                         status=status, placed_by=t["cco"], released_at=NOW if status == "RELEASED" else None))
    return h


_n = iter(range(10 ** 6))


def _principal(t: dict, actor_type: str = "HUMAN", status: str = "ACTIVE", roles: tuple = ()) -> str:
    """Another principal of the organisation, of `actor_type`, with the account `status`."""
    from app.db import AdminSession
    from app.models import Actor
    actor_id = f"tc-{next(_n)}-{TAG}"
    with AdminSession() as db:
        add_principal(db, actor_id=actor_id, tenant_id=t["tenant"], actor_type=actor_type, display_name=f"tc {actor_id}",
                      roles=list(roles))
        db.get(Actor, actor_id).status = status
        db.commit()
    return actor_id


def _invitation(t: dict, status: str = "PENDING", expired: bool = False) -> str:
    from app.models import Invitation
    created = NOW - 3 * DAY if expired else NOW - timedelta(hours=1)
    closed = ({"accepted_at": NOW, "accepted_actor_id": t["cco"]} if status == "ACCEPTED"
              else {"revoked_at": NOW, "revoked_by": t["cco"]} if status == "REVOKED" else {})
    [i] = _add(Invitation(tenant_id=t["tenant"], email=f"tc-{next(_n)}-{TAG}@probe.invalid", display_name="tc invitee",
                          reason="tc probe", status=status, invited_by=t["cco"], created_at=created,
                          expires_at=created + DAY, token_hash=secrets.token_hex(32), last_sent_by=t["cco"], **closed))
    return i


def _obligation_exception(t: dict, lineage: str, state: str, valid_from, valid_to) -> str:
    from app.models import ExceptionRecord
    [x] = _add(ExceptionRecord(tenant_id=t["tenant"], target_type="OBLIGATION", target_id=lineage, reason="tc probe",
                               state=state, requested_by=t["cco"], valid_from=valid_from, valid_to=valid_to,
                               record_seq=_next_seq()))
    return x


@contextmanager
def _statements():
    """How many statements the API sends through its engine inside the block."""
    from app.db import engine
    sent: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        sent.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", record)


# ------------------------------------------------------------------------------------------------ access and scope
def test_tab_counts_need_sign_in_and_an_organisation_permission(client):
    t = _org("tc-access", auditor=["EXTERNAL_AUDITOR"], tsa=["TENANT_SECURITY_ADMIN"], none=[], scoped=[])
    from app.db import AdminSession
    from app.models import RoleAssignment
    from app.platform import next_record_seq
    from test_authorization import denials
    with AdminSession() as db:  # INTERNAL_AUDIT (read) for the one legal entity only
        db.add(RoleAssignment(tenant_id=t["tenant"], principal_id=t["scoped"], role_code="INTERNAL_AUDIT",
                              scope_type="LEGAL_ENTITY", scope_id=t["entity"], status="ACTIVE", source="TEST",
                              valid_from=NOW - timedelta(hours=1), reason="entity probe", record_seq=next_record_seq(db)))
        db.commit()
    assert client.get(TAB_COUNTS).status_code == 401
    for actor in ("actor-content-analyst", t["none"], t["scoped"]):  # Zoiko staff; no role; an entity-scoped reader
        before = denials(actor)
        assert client.get(TAB_COUNTS, headers=H(actor)).status_code == 403
        assert denials(actor) == before + 1, "every refusal is recorded"
    for actor in (t["cco"], t["auditor"], t["tsa"]):  # read; audit_read; manage_role_assignments
        assert client.get(TAB_COUNTS, headers=H(actor)).status_code == 200


def test_each_count_is_given_only_to_those_its_list_is_served_to(client):
    """A count follows the access rule of the list under its tab: given exactly when that list's own read answers the
    caller, and left out (not refused: nothing is recorded) otherwise."""
    from app.routers.dashboard import TAB_LISTS
    from test_authorization import denials
    t = _org("tc-perms", auditor=["EXTERNAL_AUDITOR"], tsa=["TENANT_SECURITY_ADMIN"], owner=["TENANT_OWNER"],
             risk=["RISK_APPROVER"])
    assert tuple(TAB_LISTS) == SECTIONS
    given = {}
    for key in ("cco", "auditor", "tsa", "owner", "risk"):
        actor = t[key]
        before = denials(actor)
        given[key] = list(_counts(client, actor)["counts"])
        assert denials(actor) == before, "a count left out is never a recorded refusal"
        served = [s for s, path in TAB_LISTS.items() if client.get(f"/api{path}", headers=H(actor)).status_code == 200]
        assert given[key] == served, key
    everything_but_people = [s for s in SECTIONS if s not in ("people", "invitations")]
    assert given["owner"] == list(SECTIONS)
    assert given["cco"] == given["risk"] == [*everything_but_people, "people"]
    assert given["auditor"] == everything_but_people  # the directory and invitations are not served to audit_read
    assert given["tsa"] == ["people", "invitations"]  # an access administrator reads no assurance records


def test_tab_count_readers_are_the_permissions_the_counted_lists_accept(client):
    from app.iam import ASSIGNABILITY
    from app.main import ROUTERS
    from app.routers.dashboard import TAB_COUNT_READERS, TAB_LISTS
    from app.security import ROLE_PERMISSIONS, operations
    ops = {(o.method, o.path): o for o in operations(ROUTERS)}
    # The roles an organisation principal can hold: those an organisation grants, and its Organisation Admin.
    tenant_perms = set().union(*(ROLE_PERMISSIONS[r] for r in {*ASSIGNABILITY, "TENANT_OWNER"}))
    accepted = set()
    for path in TAB_LISTS.values():
        req = ops[("GET", f"/api{path}")].requirement
        assert req is not None and not req.platform and not req.human, path
        accepted |= set(req.permissions)
    assert set(TAB_COUNT_READERS) == accepted & tenant_perms
    assert ops[("GET", TAB_COUNTS)].requirement.permissions == TAB_COUNT_READERS


def test_each_organisation_counts_only_its_own_records(client):
    a, b = _org("tc-iso-a", owner=["TENANT_OWNER"]), _org("tc-iso-b", owner=["TENANT_OWNER"])
    for t in (a, b):
        _one_of_each(t)
        _risk(t, NOW - DAY)
        _conflict(t)
        _hold(t, _evidence(t, NOW + 300 * DAY))
        _invitation(t)
    _issue(b, "CRITICAL")
    _exception(b, b["cco"])
    _conflict(b)
    _principal(b)
    ca, cb = _counts(client, a["owner"])["counts"], _counts(client, b["owner"])["counts"]
    for c, extra in ((ca, 0), (cb, 1)):
        assert c["issues"]["open"] == 1 + extra
        assert c["exceptions"]["pending"] == 1 + extra and c["compensations"]["pending"] == 1
        assert c["evidence_conflicts"]["open"] == 1 + extra
        assert c["people"]["active"] == 2 + extra  # the CCO and the owner (and B's extra person)
        assert c["risk_acceptances"]["in_force"] == c["legal_holds"]["active"] == c["invitations"]["open"] == 1
        assert c["ipe_anomalies"]["undecided"] == c["decisions"]["awaiting_attestation"] == 1
        assert c["obligations"]["adopted"] == 1


def test_reading_tab_counts_writes_nothing(client):
    t = _org("tc-nowrite", owner=["TENANT_OWNER"])
    _one_of_each(t)
    before = _seq()
    _counts(client, t["owner"])
    assert _seq() == before


def test_tab_counts_take_the_same_number_of_queries_however_many_records(client):
    """Counted in the database: no query per record, so four of everything costs what one does."""
    small, large = _org("tc-q1", owner=["TENANT_OWNER"]), _org("tc-q4", owner=["TENANT_OWNER"])
    for t, n in ((small, 1), (large, 4)):
        for _ in range(n):
            _one_of_each(t)
            _risk(t, NOW - DAY)
            _conflict(t)
            _hold(t, _evidence(t, NOW + 300 * DAY))
            _invitation(t)
            _principal(t)
    for t in (small, large):  # anything read once per process or per principal is read before counting
        _counts(client, t["owner"])
    sent = {}
    for t in (small, large):
        with _statements() as statements:
            c = _counts(client, t["owner"])["counts"]
        sent[t["tenant"]] = len(statements)
        assert c["issues"]["open"] == c["decisions"]["awaiting_attestation"] == (1 if t is small else 4)
    assert sent[small["tenant"]] == sent[large["tenant"]], sent


def test_sections_can_be_named_and_an_unknown_one_is_refused(client):
    t = _org("tc-sections")
    c = _counts(client, t["cco"], "issues", "exceptions", "issues")
    assert list(c["counts"]) == list(c["rules"]) == ["exceptions", "issues"]  # in the read's order, once each
    assert client.get(f"{TAB_COUNTS}?section=everything", headers=H(t["cco"])).status_code == 422
    assert set(c["as_of"]) == {"cell_id", "record_seq", "valid_at", "perspective"}


@pytest.mark.parametrize("section", SECTIONS)
def test_each_count_states_its_rule(client, section):
    t = _org(f"tc-rule-{section[:6]}", owner=["TENANT_OWNER"])
    c = _counts(client, t["owner"], section)
    assert list(c["counts"]) == [section] and c["rules"][section]


# ------------------------------------------------------------------------------------------------ the definitions
def test_exceptions_and_compensations_count_pending_approvals_as_the_summary_does(client):
    t = _org("tc-approvals", risk=["RISK_APPROVER"], ctl=["CONTROL_OWNER"])
    _exception(t, t["cco"])                        # the CCO's own request: pending, but not the CCO's to approve
    _exception(t, t["ctl"])
    _exception(t, t["ctl"], state="APPROVED")      # decided: not pending
    _exception(t, t["ctl"], state="REJECTED")
    _compensation(t, t["cco"])
    _compensation(t, t["cco"], status="APPROVED")
    for actor in (t["cco"], t["risk"], t["ctl"]):
        c = _counts(client, actor)["counts"]
        a = _summary(client, actor)["approvals"]
        assert c["exceptions"] == {k: v for k, v in a["exceptions"].items() if k != "items"}
        assert c["compensations"] == {k: v for k, v in a["compensations"].items() if k != "items"}
        assert (c["exceptions"]["pending"], c["compensations"]["pending"]) == (2, 1)
    cco = _counts(client, t["cco"])["counts"]["exceptions"]
    assert (cco["awaiting_your_decision"], cco["requested_by_you"]) == (1, 1)  # My Work: not your own requests
    assert _counts(client, t["ctl"])["counts"]["exceptions"]["awaiting_your_decision"] == 0  # may not approve
    # The Exceptions and Compensations tabs list these, among every other state.
    assert sum(x["state"] == "PENDING_APPROVAL" for x in _list(client, t["cco"], "/exceptions")) == 2
    assert sum(x["status"] == "PENDING_APPROVAL" for x in _list(client, t["cco"], "/compensations")) == 1


def test_issues_count_open_issues_as_the_summary_and_the_alerts_do(client):
    t = _org("tc-issues")
    for state in ("OPEN", "TRIAGED", "IN_REMEDIATION", "PENDING_VERIFICATION", "CLOSED", "CANCELLED"):
        _issue(t, "HIGH", state=state)
    c = _counts(client, t["cco"], "issues")["counts"]["issues"]
    assert c["open"] == 4  # closed and cancelled issues are not open
    assert c["open"] == _summary(client, t["cco"])["issues"]["open"]
    assert c["open"] == client.get("/api/dashboard/attention", headers=H(t["cco"])).json()["open_issues"]
    assert c["open"] == client.get("/api/dashboard", headers=H(t["cco"])).json()["open_issues"]["total"]
    assert c["open"] == sum(i["state"] not in ("CLOSED", "CANCELLED") for i in _list(client, t["cco"], "/issues"))


def test_risk_acceptances_count_those_in_force_now(client):
    t = _org("tc-risks")
    _risk(t, NOW - 30 * DAY)                       # open-ended: in force
    _risk(t, NOW - 30 * DAY, NOW + 30 * DAY)       # in force until later
    _risk(t, NOW - 30 * DAY, NOW - DAY)            # expired
    _risk(t, NOW + DAY, NOW + 30 * DAY)            # not started yet
    assert _counts(client, t["cco"], "risk_acceptances")["counts"]["risk_acceptances"] == {"in_force": 2}
    rows = _list(client, t["cco"], "/risk-acceptances")
    assert len(rows) == 4  # the tab lists all four, with their validity


def test_evidence_conflicts_count_open_conflicts(client):
    t = _org("tc-conflicts")
    _conflict(t)
    _conflict(t)
    _conflict(t, "RESOLVED")
    c = _counts(client, t["cco"], "evidence_conflicts")["counts"]["evidence_conflicts"]
    assert c == {"open": 2}
    assert c["open"] == sum(x["status"] == "OPEN" for x in _list(client, t["cco"], "/evidence-conflicts"))


def test_ipe_counts_undecided_anomalies_as_the_summary_does(client):
    t = _org("tc-ipe")
    _anomaly(t, "HIGH")
    _anomaly(t, "LOW")
    _anomaly(t, "CRITICAL", decided=True)
    c = _counts(client, t["cco"], "ipe_anomalies")["counts"]["ipe_anomalies"]
    assert c == {"undecided": 2} and c["undecided"] == _summary(client, t["cco"])["ipe_anomalies"]["undecided"]
    assert c["undecided"] == sum(not a["disposition_code"] for a in _list(client, t["cco"], "/ipe/anomalies"))


def test_legal_holds_count_evidence_under_a_hold_in_force(client):
    t = _org("tc-holds")
    later = NOW + 300 * DAY
    held, twice, released = _evidence(t, later), _evidence(t, later), _evidence(t, later)
    _evidence(t, later)                            # never held
    _hold(t, held)
    _hold(t, twice)
    _hold(t, twice)                                # two holds in force on one record: one record under hold
    _hold(t, released, "RELEASED")
    c = _counts(client, t["cco"], "legal_holds")["counts"]["legal_holds"]
    assert c == {"active": 2}
    rows = _list(client, t["cco"], "/evidence")  # what the Retention & Legal Holds tab lists
    assert {e["evidence_id"] for e in rows if e["legal_hold"]} == {held, twice}


def test_decisions_count_those_eligible_for_attestation_as_the_summary_does(client):
    t = _org("tc-decisions")
    odef = lambda: f"odef-tc-{secrets.token_hex(4)}"  # noqa: E731 - a subject and definition pair of its own
    p, f, pn, a = (odef() for _ in range(4))
    _determination(t, p, _applicability(t, p, "APPLIES"), "PROPOSED")
    _determination(t, f, _applicability(t, f, "APPLIES"), "ADOPTED", needs_review=True)
    _determination(t, pn, _applicability(t, pn, "APPLIES"), "PROPOSED")
    _applicability(t, pn, "UNCERTAIN")             # a newer evaluation exists: not eligible
    _determination(t, a, _applicability(t, a, "APPLIES"), "ADOPTED")  # decided, not flagged
    c = _counts(client, t["cco"], "decisions")["counts"]["decisions"]
    d = _summary(client, t["cco"])["decisions"]
    assert c == {"awaiting_attestation": 2, "not_eligible": 1}
    assert (c["awaiting_attestation"], c["not_eligible"]) == (d["awaiting_attestation"], d["not_eligible"]["total"])


def test_current_obligations_count_adopted_obligations_as_the_register_does(client):
    t = _org("tc-obligations")
    _obligation(t)
    _obligation(t)
    _obligation(t, lifecycle="CLOSED")
    c = _counts(client, t["cco"], "obligations")["counts"]["obligations"]
    rows = _list(client, t["cco"], "/obligations")
    assert c == {"adopted": 2} and len(rows) == 3
    assert c["adopted"] == sum(o["lifecycle"] == "ADOPTED" for o in rows)  # the register's Adopted figure


def test_people_count_active_people_and_open_invitations_apart(client):
    t = _org("tc-people", tsa=["TENANT_SECURITY_ADMIN"])
    _principal(t, "EXTERNAL_AUDITOR", roles=("EXTERNAL_AUDITOR",))  # a person who signs in
    _principal(t, status="DEACTIVATED")
    _principal(t, "AGENT")
    _principal(t, "SERVICE")
    _invitation(t)
    _invitation(t, expired=True)                   # still open: it can be resent or withdrawn
    _invitation(t, "ACCEPTED")
    _invitation(t, "REVOKED")
    c = _counts(client, t["tsa"], "people", "invitations")["counts"]
    assert c == {"people": {"active": 3}, "invitations": {"open": 2}}  # the CCO, the security admin, the auditor
    people = [a for a in _list(client, t["tsa"], "/actors")
              if a["actor_type"] in ("HUMAN", "EXTERNAL_AUDITOR") and (a["status"] or "ACTIVE") == "ACTIVE"]
    assert c["people"]["active"] == len(people)
    assert c["invitations"]["open"] == len(_list(client, t["tsa"], "/invitations?status=OPEN"))


# ------------------------------------------------------------------------------------------------ the register
def test_the_register_counts_the_exceptions_in_force_and_pending_approvals_apart(client):
    """Product-owner decision (T2): the register's open exceptions are the approved exceptions active now; expired, not
    yet started, revoked and rejected ones are not counted, and a request awaiting approval is a pending approval."""
    t = _org("tc-register")
    lineage = _obligation(t)
    _obligation_exception(t, lineage, "APPROVED", NOW - 10 * DAY, NOW + 10 * DAY)  # in force: counted
    _obligation_exception(t, lineage, "APPROVED", NOW - 30 * DAY, NOW - DAY)       # expired
    _obligation_exception(t, lineage, "APPROVED", NOW + DAY, NOW + 10 * DAY)       # not started yet
    _obligation_exception(t, lineage, "REVOKED", NOW - 10 * DAY, NOW + 10 * DAY)
    _obligation_exception(t, lineage, "REJECTED", NOW - 10 * DAY, NOW + 10 * DAY)
    _obligation_exception(t, lineage, "PENDING_APPROVAL", NOW - 10 * DAY, NOW + 10 * DAY)
    [row] = [o for o in _list(client, t["cco"], "/obligations") if o["lineage_id"] == lineage]
    assert row["open_exceptions"] == 1
    page = client.get("/api/obligations", headers=H(t["cco"]), params={"limit": 50}).json()["items"]
    assert [o["open_exceptions"] for o in page if o["lineage_id"] == lineage] == [1]
    assert _counts(client, t["cco"], "exceptions")["counts"]["exceptions"]["pending"] == 1  # apart, as a pending approval
