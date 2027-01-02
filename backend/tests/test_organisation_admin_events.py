"""SA5 BE-01/BE-02: the organisation record (GET /platform/organisations/{id}) shows the platform's own account actions.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026) items 1 and 2 ("audit logging ... must be
included"), with SA1 section 6: BE-02 audit account.deactivated / account.reactivated, BE-01 audit
organisation.admin_revoked / role.revoked, and the SA5 testing line "check the audit record of each action". Task
TASK-SA5-BE02-F3 (project head, 8 December 2026).

`admin_events` is the platform's administrative record of one organisation, never that organisation's own audit trail
(routers/platform.py `_detail`). The three SA5 actions are written both by the platform and by the organisation's own
security administration (routers/iam.py), so the record shows them only when a platform principal took the action.

Pinned here: the platform's account.deactivated, account.reactivated and role.revoked records appear exactly as stored;
the existing organisation.* history is unchanged; the organisation's own records of the same actions, and every other
action, stay out; another organisation's records never appear; newest first, at most 50, the response fields and the
route's Super Admin authorisation are unchanged. The expected record is computed independently of the implementation:
the platform actor is identified as the module's Super Admin, not by organisation membership.

TASK-SA5-BE02-F3-R1: the platform principal is identified positively (an account of no organisation), so the records of
a former security admin, of a former Organisation Admin with several revoked roles and a deactivated account, and of a
customer actor whose account row the runtime role removed in its own organisation's scope, all stay out.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import delete, select

from conftest import H
from platform_helpers import appoint, patch, post, super_admin
from test_account_lifecycle import REASON, _member, _org, _status, _token
from test_account_lifecycle import _deactivate as _deactivate_route, _reactivate as _reactivate_route

TAG = secrets.token_hex(3)
SHARED = {"account.deactivated", "account.reactivated", "role.revoked"}
FIELDS = {"action", "actor_id", "prior_state", "new_state", "reason", "recorded_at", "record_seq"}
LIMIT = 50


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module, signed in with its password and security key; each platform write
    below carries a WebAuthn confirmation of that action (security review D2, tests/platform_helpers.py)."""
    return super_admin(client, f"root.{TAG}@admin-events.example")


# ------------------------------------------------------------------------------------------------------------ helpers
def _deactivate(c, who, pid, *, platform=True):
    """The platform route as Super Admin `who` (confirmed with its key), or the organisation's own route with `who` as
    request headers (`platform=False`)."""
    if not platform:
        return _deactivate_route(c, who, pid, platform=False)
    return post(c, who, f"/api/platform/principals/{pid}/deactivate", json={"reason": REASON})


def _reactivate(c, who, pid, *, platform=True):
    if not platform:
        return _reactivate_route(c, who, pid, platform=False)
    return post(c, who, f"/api/platform/principals/{pid}/reactivate", json={"reason": "Returned from leave"})


def _revoke(client, root, tenant_id: str, actor_id: str):
    r = post(client, root, f"/api/platform/organisations/{tenant_id}/admins/{actor_id}/revoke",
             json={"reason": "Left the company"})
    assert r.status_code == 200, r.text
    return r


def _record(client, root, tenant_id: str) -> list[dict]:
    r = client.get(f"/api/platform/organisations/{tenant_id}", headers=root["headers"])
    assert r.status_code == 200, r.text
    return r.json()["admin_events"]


def _stored(tenant_id: str) -> list[dict]:
    """Every audit record of the organisation, newest first, as stored."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [{"record_seq": e.record_seq, "action": e.action, "actor_id": e.actor_id, "prior_state": e.prior_state,
                 "new_state": e.new_state, "reason": e.reason, "object_id": e.object_id, "tenant_id": e.tenant_id}
                for e in db.execute(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
                                    .order_by(AuditEvent.record_seq.desc())).scalars()]


def _expected(tenant_id: str, platform_actor: str) -> list[int]:
    """The record_seqs the organisation record should list, newest first, at most 50 (independent of _detail)."""
    return [e["record_seq"] for e in _stored(tenant_id)
            if e["action"].startswith("organisation.") or e["action"] == "account.bootstrap_created"
            or (e["action"] in SHARED and e["actor_id"] == platform_actor)][:LIMIT]


def _by_seq(tenant_id: str) -> dict[int, dict]:
    return {e["record_seq"]: e for e in _stored(tenant_id)}


def _owner_assignment(principal_id: str) -> str:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return db.execute(select(RoleAssignment.assignment_id).where(
            RoleAssignment.principal_id == principal_id, RoleAssignment.role_code == "TENANT_OWNER")).scalar_one()


def _assignment(principal_id: str, role: str) -> str:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return db.execute(select(RoleAssignment.assignment_id).where(
            RoleAssignment.principal_id == principal_id, RoleAssignment.role_code == role,
            RoleAssignment.status == "ACTIVE")).scalar_one()


def _same_as_stored(event: dict, stored: dict) -> None:
    assert set(event) == FIELDS
    assert {k: event[k] for k in FIELDS - {"recorded_at"}} == {k: stored[k] for k in FIELDS - {"recorded_at"}}


def _roles(principal_id: str) -> dict[str, str]:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return {r.role_code: r.status for r in db.execute(select(RoleAssignment).where(
            RoleAssignment.principal_id == principal_id)).scalars()}


def _appoint(client, grantor: str, principal_id: str, role: str) -> None:
    r = client.post("/api/role-assignments", headers=H(grantor),
                    json={"principal_id": principal_id, "role_code": role, "reason": "Joined the security team"})
    assert r.status_code in (200, 201), r.text


def _revoke_role(client, grantor: str, principal_id: str, role: str, reason: str) -> None:
    r = client.post(f"/api/role-assignments/{_assignment(principal_id, role)}/revoke", headers=H(grantor),
                    json={"reason": reason})
    assert r.status_code == 200, r.text


def _administers(client, admin: str, member: str) -> None:
    """`admin`, as the organisation's security admin, writes all three shared actions about `member`."""
    assert _deactivate(client, H(admin), member, platform=False).status_code == 200
    assert _reactivate(client, H(admin), member, platform=False).status_code == 200
    _revoke_role(client, admin, member, "CONTROL_OWNER", "Moved to another team")


# ============================================================================================================== tests
def test_the_platforms_deactivation_and_reactivation_of_an_admin_are_in_the_record(client, root):
    org = _org(client, root, admins=2)
    t, b = org["tenant_id"], org["admins"][1]["id"]
    d = _deactivate(client, root, b)
    assert d.status_code == 200, d.text
    assert d.json()["admin_events"][0]["action"] == "account.deactivated"  # the route returns the record too
    assert _reactivate(client, root, b).status_code == 200
    record, stored = _record(client, root, t), _by_seq(t)
    [deact] = [e for e in record if e["action"] == "account.deactivated"]
    [react] = [e for e in record if e["action"] == "account.reactivated"]
    for event, prior, new in ((deact, "ACTIVE", "DEACTIVATED"), (react, "DEACTIVATED", "ACTIVE")):
        row = stored[event["record_seq"]]
        _same_as_stored(event, row)
        assert (row["object_id"], row["tenant_id"], event["actor_id"]) == (b, t, root["id"])
        assert (event["prior_state"], event["new_state"]) == (prior, new)
    assert record[0] == react and react["record_seq"] > deact["record_seq"]


def test_the_platforms_revocation_of_an_admin_role_is_in_the_record(client, root):
    org = _org(client, root, admins=2)
    t, b = org["tenant_id"], org["admins"][1]["id"]
    assignment = _owner_assignment(b)
    rv = _revoke(client, root, t, b)
    record, stored = _record(client, root, t), _by_seq(t)
    [revoked] = [e for e in record if e["action"] == "role.revoked"]
    row = stored[revoked["record_seq"]]
    _same_as_stored(revoked, row)
    assert (row["object_id"], revoked["actor_id"], revoked["prior_state"], revoked["new_state"]) == (
        assignment, root["id"], "ACTIVE", "REVOKED")
    assert revoked["reason"].startswith(f"TENANT_OWNER for {b} at TENANT {t}; ")
    assert [e["action"] for e in record[:2]] == ["organisation.admin_revoked", "role.revoked"]  # newest first
    assert rv.json()["admin_events"][:2] == record[:2]
    seqs = [e["record_seq"] for e in record]
    assert len(seqs) == len(set(seqs))  # each stored record once


def test_the_existing_organisation_history_is_unchanged(client, root):
    org = _org(client, root)
    t = org["tenant_id"]
    path = f"/api/platform/organisations/{t}"
    assert patch(client, root, path, json={"legal_name": f"Renamed Org {TAG}"}).status_code == 200
    assert post(client, root, f"{path}/status", json={"status": "SUSPENDED", "reason": "Contract paused"}
                ).status_code == 200
    # The organisation has an active admin, so this appointment is a request a second Super Admin approves (D1).
    assert appoint(client, root, t, f"second.{TAG}@admin-events.example", "Second Admin").status_code == 200
    assert post(client, root, f"{path}/status", json={"status": "ACTIVE", "reason": "Contract resumed"}
                ).status_code == 200
    record, stored = _record(client, root, t), _by_seq(t)
    organisation = [s for s, e in sorted(stored.items(), reverse=True) if e["action"].startswith("organisation.")]
    assert [e["record_seq"] for e in record] == organisation
    assert sorted(e["action"] for e in record) == sorted(
        ["organisation.created", "organisation.admin_appointed", "organisation.admin_appointment_requested",
         "organisation.admin_appointment_approved", "organisation.admin_appointed", "organisation.updated",
         "organisation.status_changed", "organisation.status_changed"])
    for event in record:
        _same_as_stored(event, stored[event["record_seq"]])
    assert "platform.organisation_viewed" in {e["action"] for e in stored.values()}  # recorded, never listed


def test_the_organisations_own_security_administration_stays_out(client, root):
    """The organisation's security admin writes the same three actions: they are its own audit trail, not the
    platform's record, and stay out, as do sign-ins and the platform's own views of the record."""
    org = _org(client, root, admins=2)
    t, c = org["tenant_id"], org["admins"][1]["id"]
    tsa = _member(t, ["TENANT_SECURITY_ADMIN"])["id"]
    member = _member(t, ["CONTROL_OWNER"], password=f"Member-{TAG}-Pw1")
    _token(client, member)  # auth.login under the organisation
    for call in (_deactivate, _reactivate):
        assert call(client, H(tsa), member["id"], platform=False).status_code == 200
    r = client.post(f"/api/role-assignments/{_assignment(member['id'], 'CONTROL_OWNER')}/revoke", headers=H(tsa),
                    json={"reason": "Moved to another team"})
    assert r.status_code == 200, r.text
    _revoke(client, root, t, c)                                                     # the platform removes admin c ...
    assert _deactivate(client, H(tsa), c, platform=False).status_code == 200      # ... the organisation, its account
    record, stored = _record(client, root, t), _stored(t)
    by_tsa = {e["record_seq"] for e in stored if e["actor_id"] == tsa}
    assert {e["action"] for e in stored if e["record_seq"] in by_tsa} == SHARED  # all three exist, written by the TSA
    shown = {e["record_seq"] for e in record}
    assert not shown & by_tsa
    assert {e["action"] for e in stored} >= {"auth.login", "platform.organisation_viewed"}
    assert {e["action"] for e in record} <= SHARED | {"organisation.created", "organisation.admin_appointed",
                                                      "organisation.admin_revoked",
                                                      # a further admin is a request a second Super Admin approves (D1)
                                                      "organisation.admin_appointment_requested",
                                                      "organisation.admin_appointment_approved"}
    assert all(e["actor_id"] == root["id"] for e in record if e["action"] in SHARED)
    assert [e["action"] for e in record if e["action"] in SHARED] == ["role.revoked"]  # c's, by the platform
    assert shown == set(_expected(t, root["id"]))


def test_a_former_security_admins_records_stay_out(client, root):
    """A security admin's records stay out after its role is revoked and its account deactivated: it is still not a
    platform principal, whatever its current roles or status."""
    org = _org(client, root)
    t, a = org["tenant_id"], org["admins"][0]["id"]
    s2 = _member(t, ["TENANT_SECURITY_ADMIN"])["id"]
    s, m = _member(t, [])["id"], _member(t, ["CONTROL_OWNER"])["id"]
    _appoint(client, a, s, "TENANT_SECURITY_ADMIN")                                 # the Organisation Admin appoints s
    _administers(client, s, m)
    _revoke_role(client, a, s, "TENANT_SECURITY_ADMIN", "Left the security team")  # s's role revoked ...
    assert _deactivate(client, H(s2), s, platform=False).status_code == 200        # ... and its account deactivated
    assert (_roles(s), _status(s)) == ({"TENANT_SECURITY_ADMIN": "REVOKED"}, "DEACTIVATED")
    record, stored = _record(client, root, t), _stored(t)
    assert {e["action"] for e in stored if e["actor_id"] == s} == SHARED
    customer = {e["record_seq"] for e in stored if e["action"] in SHARED}  # by s, by a (s's role), by s2 (s's account)
    assert len(customer) == 5 and {e["actor_id"] for e in stored if e["record_seq"] in customer} == {s, a, s2}
    assert not customer & {e["record_seq"] for e in record}
    assert [e["action"] for e in record] == ["organisation.admin_appointed", "organisation.created"]
    assert [e["record_seq"] for e in record] == _expected(t, root["id"])


def test_a_former_organisation_admins_records_stay_out_and_the_platforms_stay_in(client, root):
    """A former Organisation Admin with several revoked roles (TENANT_OWNER by the platform, TENANT_SECURITY_ADMIN by
    the organisation) and a deactivated account: its own records and the organisation's stay out, the platform's three
    records about it stay in, exactly as stored."""
    org = _org(client, root, admins=2)
    t, a, x = org["tenant_id"], org["admins"][0]["id"], org["admins"][1]["id"]
    s2, m = _member(t, ["TENANT_SECURITY_ADMIN"])["id"], _member(t, ["CONTROL_OWNER"])["id"]
    _appoint(client, a, x, "TENANT_SECURITY_ADMIN")                    # x: TENANT_OWNER and TENANT_SECURITY_ADMIN
    _administers(client, x, m)
    assert _deactivate(client, root, x).status_code == 200
    assert _reactivate(client, root, x).status_code == 200
    _revoke(client, root, t, x)                                        # the platform removes x as Organisation Admin
    _revoke_role(client, a, x, "TENANT_SECURITY_ADMIN", "Left the organisation")
    assert _deactivate(client, H(s2), x, platform=False).status_code == 200
    assert (_roles(x), _status(x)) == ({"TENANT_OWNER": "REVOKED", "TENANT_SECURITY_ADMIN": "REVOKED"}, "DEACTIVATED")
    record, stored = _record(client, root, t), _by_seq(t)
    customer = {s for s, e in stored.items() if e["action"] in SHARED and e["actor_id"] != root["id"]}
    assert len(customer) == 5 and {stored[s]["actor_id"] for s in customer} == {x, a, s2}
    assert not customer & {e["record_seq"] for e in record}
    assert [(e["action"], e["actor_id"], stored[e["record_seq"]]["object_id"]) for e in record if e["action"] in SHARED
            ] == [("role.revoked", root["id"], _owner_assignment(x)), ("account.reactivated", root["id"], x),
                  ("account.deactivated", root["id"], x)]
    for event in record:
        _same_as_stored(event, stored[event["record_seq"]])
    assert [e["record_seq"] for e in record] == _expected(t, root["id"])


def test_a_customer_record_whose_account_row_is_gone_is_not_taken_for_the_platform(client, root):
    """The runtime role can remove an account row of its own organisation (no foreign key protects an audit record's
    actor). The records of that actor are still not the platform's: the record is the same before and after."""
    from app.db import SessionLocal, set_tenant_scope
    from app.models import Actor
    org = _org(client, root, admins=2)
    t, b = org["tenant_id"], org["admins"][1]["id"]
    s, m = _member(t, ["TENANT_SECURITY_ADMIN"])["id"], _member(t, ["CONTROL_OWNER"])["id"]
    _administers(client, s, m)
    assert _deactivate(client, root, b).status_code == 200
    before = _record(client, root, t)
    with SessionLocal() as db:  # the API's own database role, in this organisation's scope, as its requests run
        set_tenant_scope(db, t)
        assert db.execute(delete(Actor).where(Actor.actor_id == s)).rowcount == 1
        db.commit()
    after, stored = _record(client, root, t), _stored(t)
    assert after == before
    by_s = {e["record_seq"] for e in stored if e["actor_id"] == s}
    assert len(by_s) == 3 and not by_s & {e["record_seq"] for e in after}
    shared = [(e["action"], e["actor_id"]) for e in after if e["action"] in SHARED]
    assert shared == [("account.deactivated", root["id"])]
    assert [e["record_seq"] for e in after] == _expected(t, root["id"])


def test_another_organisations_records_never_appear(client, root):
    mine, other = _org(client, root, admins=2), _org(client, root, admins=3)
    t, u = mine["tenant_id"], other["tenant_id"]
    assert _deactivate(client, root, mine["admins"][1]["id"]).status_code == 200
    before = _record(client, root, t)
    b, c = other["admins"][1]["id"], other["admins"][2]["id"]
    assert _deactivate(client, root, b).status_code == 200
    assert _reactivate(client, root, b).status_code == 200
    _revoke(client, root, u, c)
    assert post(client, root, f"/api/platform/organisations/{u}/status",
                json={"status": "SUSPENDED", "reason": "Contract paused"}).status_code == 200
    after, theirs = _record(client, root, t), _by_seq(u)
    assert after == before
    assert not {e["record_seq"] for e in after} & set(theirs)
    assert all(_by_seq(t)[e["record_seq"]]["tenant_id"] == t for e in after)
    other_record = _record(client, root, u)  # each organisation's record holds its own
    assert {"account.deactivated", "account.reactivated", "role.revoked"} <= {e["action"] for e in other_record}
    assert all(theirs[e["record_seq"]]["tenant_id"] == u for e in other_record)


def test_newest_first_and_the_50_record_limit_are_unchanged(client, root):
    org = _org(client, root, admins=2)
    t, b = org["tenant_id"], org["admins"][1]["id"]
    # 52 platform account records, after organisation.created, two appointments and the second's request and approval
    for _ in range(26):
        assert _deactivate(client, root, b).status_code == 200
        assert _reactivate(client, root, b).status_code == 200
    record = _record(client, root, t)
    seqs = [e["record_seq"] for e in record]
    assert len(record) == LIMIT and seqs == sorted(seqs, reverse=True) and len(set(seqs)) == LIMIT
    assert seqs == _expected(t, root["id"])
    eligible = [e for e in _stored(t) if e["action"].startswith("organisation.") or e["action"] in SHARED]
    assert len(eligible) == 57 and "organisation.created" not in {e["action"] for e in record}  # oldest beyond 50


def test_only_the_super_admin_reads_the_record_and_its_fields_are_unchanged(client, root):
    org = _org(client, root, admins=2)
    t, a, b = org["tenant_id"], org["admins"][0]["id"], org["admins"][1]["id"]
    assert _deactivate(client, root, b).status_code == 200
    tsa = _member(t, ["TENANT_SECURITY_ADMIN"])["id"]
    staff = _member(None, ["CONTENT_ANALYST"])["id"]
    path = f"/api/platform/organisations/{t}"
    assert client.get(path).status_code == 401
    for caller in (a, tsa, staff):
        assert client.get(path, headers=H(caller)).status_code == 403, caller
    record = _record(client, root, t)
    assert record and all(set(e) == FIELDS for e in record)
    assert "account.deactivated" in {e["action"] for e in record}
