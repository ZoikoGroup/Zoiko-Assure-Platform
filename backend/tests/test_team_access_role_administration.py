"""Team & Access (frontend app/admin/users/page.tsx; lib/teamAccess.ts): the server guarantees the screen relies on.

The screen adds no endpoint. It composes the organisation's role registry (routers/iam.py; app/iam.py, ZA-IAM-001 §08,
§22, §23) and SA5 BE-02's account status for security administrators. These tests hold the server to what the screen
tells people:

* a role change is the replacement assigned, then the current assignment revoked, each with its reason: both rows,
  their events and audit records remain, and the effective access is the new one at once (§22: assignments are closed,
  never edited);
* a replacement or revocation the administrator could not make is refused and writes nothing (IAM-REQ-021 and the
  per-role rule: an Organisation Admin appoints security administrators, a security administrator every business role,
  and an Organisation Admin's own appointment is the Zoiko Super Admin's);
* nothing of another organisation is reached; an entity scope is one of the organisation's entities;
* the same role at the same scope for an overlapping period is refused as a duplicate; an assignment past its end is
  closed and can be granted again;
* a security administrator deactivates and reactivates a member's account (never their own, never an Organisation
  Admin's): the member's sessions end and sign-in is refused, the roles stay; reactivation is refused to exactly whom
  deactivation is, with the messages the screen words plainly;
* the contracts the screen reads: each directory row carries its account status (GET /actors has no status filter),
  an assignment's rows and events carry who, when and why, a second revocation answers 409 and writes nothing, the
  drawer's reads are refused to anyone without a role administration permission, and there is no replace route;
* concurrently (PostgreSQL): two administrators granting the same role create one assignment, two revoking the same
  assignment close it once, and two changes of the same assignment both apply with the earlier role revoked once
  (the second change's revocation answers 409, which the screen reports as already closed).
"""
from __future__ import annotations

import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_account_lifecycle import _login
from test_authorization import db_fingerprint, denials
from test_lock_order_concurrency import Gate, _blocked_by, _waits_for_row_of, deadlocks  # noqa: F401 - fixture

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-tma-{TAG}", f"tenant-tmab-{TAG}"
E1, E2, EB = f"entity-tma1-{TAG}", f"entity-tma2-{TAG}", f"entity-tmab-{TAG}"
OWNER, SEC, SEC2, CCO = f"tma-owner-{TAG}", f"tma-sec-{TAG}", f"tma-sec2-{TAG}", f"tma-cco-{TAG}"
B_SEC, B_MEMBER = f"tmab-sec-{TAG}", f"tmab-member-{TAG}"
PASSWORD = "Team-access-pass-123"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def org(client):
    from app.auth import hash_password
    from app.db import CELL_ID, AdminSession
    from app.models import AuthCredential, LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        for tid, eid in ((TA, E1), (TA, E2), (TB, EB)):
            sid = f"subj-{eid}"
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{eid} AG", country="DE", home_cell_id=CELL_ID,
                               subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY", display_name=eid))
        for aid, tid, roles in ((OWNER, TA, ["TENANT_OWNER"]), (SEC, TA, ["TENANT_SECURITY_ADMIN"]),
                                (SEC2, TA, ["TENANT_SECURITY_ADMIN"]), (CCO, TA, ["CCO"]),
                                (B_SEC, TB, ["TENANT_SECURITY_ADMIN"]), (B_MEMBER, TB, [])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles,
                          email=f"{aid}@team-access.example")
        db.flush()
        db.add(AuthCredential(actor_id=OWNER, password_hash=hash_password(PASSWORD)))
        db.commit()
    return True


def _member(roles=()) -> dict:
    """A fresh member of organisation A who can sign in (password), holding `roles` organisation-wide."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    aid = f"tma-m{next(_n)}-{TAG}"
    with AdminSession() as db:
        add_principal(db, actor_id=aid, tenant_id=TA, actor_type="HUMAN", display_name=aid, roles=list(roles),
                      email=f"{aid}@team-access.example")
        db.flush()
        db.add(AuthCredential(actor_id=aid, password_hash=hash_password(PASSWORD)))
        db.commit()
    return {"id": aid, "email": f"{aid}@team-access.example", "pw": PASSWORD}


def _assign(c, by, principal, role, scope_type="TENANT", scope_id=None, reason="Needed for the quarterly review", **kw):
    return c.post("/api/role-assignments", headers=H(by), json={"principal_id": principal, "role_code": role,
                                                               "scope_type": scope_type, "scope_id": scope_id,
                                                               "reason": reason, **kw})


def _revoke(c, by, assignment_id, reason="No longer needed"):
    return c.post(f"/api/role-assignments/{assignment_id}/revoke", headers=H(by), json={"reason": reason})


def _assignments(c, principal, by=SEC):
    r = c.get(f"/api/role-assignments?principal_id={principal}&include_closed=true", headers=H(by))
    assert r.status_code == 200, r.text
    return r.json()


def _events(c, assignment_id, by=SEC):
    r = c.get(f"/api/role-assignments/{assignment_id}/events", headers=H(by))
    assert r.status_code == 200, r.text
    return r.json()


def _audit(action: str, object_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.actor_id, AuditEvent.tenant_id, AuditEvent.reason).where(
            AuditEvent.action == action, AuditEvent.object_id == object_id).order_by(AuditEvent.record_seq))]


def _error(r) -> str:
    d = r.json().get("detail")
    return d.get("error", "") if isinstance(d, dict) else str(d)


# =========================================================================================== a change (both engines)
def test_a_change_is_a_new_assignment_then_a_revocation_and_both_stay_in_the_history(client, org):
    """As the screen composes it (lib/teamAccess.ts changeRole): RISK_APPROVER at one legal entity replaces CCO. The CCO
    row is closed, not edited, and keeps its grantor, reason and revocation; each row has its events and audit records;
    the effective access is the new one at once."""
    m = _member()
    first = _assign(client, SEC, m["id"], "CCO", reason="Owns the obligation register")
    assert first.status_code == 201, first.text
    new = _assign(client, SEC, m["id"], "RISK_APPROVER", "LEGAL_ENTITY", E1, reason="Moved to risk approvals")
    assert new.status_code == 201, new.text
    old = _revoke(client, SEC, first.json()["assignment_id"], reason="Replaced by RISK_APPROVER: Moved to risk approvals")
    assert old.status_code == 200, old.text
    rows = {a["assignment_id"]: a for a in _assignments(client, m["id"])}
    cco, risk = rows[first.json()["assignment_id"]], rows[new.json()["assignment_id"]]
    assert (cco["status"], cco["granted_by"], cco["reason"], cco["revoked_by"], cco["revoke_reason"]) == (
        "REVOKED", SEC, "Owns the obligation register", SEC, "Replaced by RISK_APPROVER: Moved to risk approvals")
    assert (risk["status"], risk["scope_type"], risk["scope_id"], risk["in_force"]) == ("ACTIVE", "LEGAL_ENTITY", E1, True)
    assert [e["event_type"] for e in _events(client, cco["assignment_id"])] == ["ASSIGNED", "REVOKED"]
    assert [(e["event_type"], e["actor_id"]) for e in _events(client, risk["assignment_id"])] == [("ASSIGNED", SEC)]
    assert len(_audit("role.assigned", cco["assignment_id"])) == len(_audit("role.revoked", cco["assignment_id"])) == 1
    assert _audit("role.revoked", cco["assignment_id"])[0][:2] == (SEC, TA)
    access = client.get(f"/api/principals/{m['id']}/effective-access", headers=H(SEC)).json()
    assert access["tenant_permissions"] == []  # nothing organisation-wide any more
    from app.security import ROLE_PERMISSIONS
    assert sorted(access["entity_permissions"][E1]) == sorted(ROLE_PERMISSIONS["RISK_APPROVER"])
    me = client.get("/api/me", headers=H(m["id"])).json()
    assert me["roles"] == [] and "attest" not in me["permissions"]


def test_a_replacement_the_administrator_cannot_grant_is_refused_and_writes_nothing(client, org):
    """The per-role rule, refused before anything is written (only the refusal itself is recorded): an Organisation
    Admin grants no business role, a security administrator no security administrator, nobody an Organisation Admin,
    a business role holder nothing, and nobody themselves."""
    m = _member(["CCO"])
    before, denied = db_fingerprint(), denials()
    for by, role, code in ((OWNER, "CCO", "NOT_DELEGABLE_BY_ACTOR"), (SEC, "TENANT_SECURITY_ADMIN", "NOT_DELEGABLE_BY_ACTOR"),
                           (SEC, "TENANT_OWNER", "ROLE_NOT_ASSIGNABLE"), (OWNER, "TENANT_OWNER", "ROLE_NOT_ASSIGNABLE"),
                           (CCO, "RISK_APPROVER", None), (SEC, "EXTERNAL_AUDITOR", "ROLE_NOT_ASSIGNABLE")):
        r = _assign(client, by, m["id"], role)
        assert r.status_code == 403, (by, role, r.text)
    r = _assign(client, SEC, SEC, "CCO")
    assert r.status_code == 403 and "IAM-REQ-021" in r.text  # never oneself
    assert db_fingerprint() == before and denials() == denied + 7


def test_a_revocation_the_administrator_could_not_make_is_refused_and_writes_nothing(client, org):
    """A business role holder revokes nothing; an Organisation Admin no business role; nobody, through the registry,
    the Organisation Admin's own appointment (the Zoiko Super Admin's, so an organisation never loses its last
    Organisation Admin here)."""
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    owner_assignment = next(x["assignment_id"] for x in _assignments(client, OWNER) if x["role_code"] == "TENANT_OWNER")
    before = db_fingerprint()
    assert _revoke(client, CCO, a).status_code == 403
    assert _revoke(client, OWNER, a).status_code == 403
    for by in (SEC, OWNER):
        r = _revoke(client, by, owner_assignment)
        assert r.status_code == 403 and "is not managed through the organisation's role registry" in r.text, r.text
    assert db_fingerprint() == before
    assert [x["status"] for x in _assignments(client, OWNER) if x["role_code"] == "TENANT_OWNER"] == ["ACTIVE"]


def test_an_organisation_admin_appoints_and_removes_a_security_administrator(client, org):
    m = _member()
    r = _assign(client, OWNER, m["id"], "TENANT_SECURITY_ADMIN", reason="Runs access reviews")
    assert r.status_code == 201, r.text
    assert _assign(client, OWNER, m["id"], "TENANT_SECURITY_ADMIN", "LEGAL_ENTITY", E1).status_code == 422  # TENANT only
    assert _revoke(client, SEC, r.json()["assignment_id"]).status_code == 403  # not a security administrator's to revoke
    assert _revoke(client, OWNER, r.json()["assignment_id"]).status_code == 200


def test_nothing_of_another_organisation_is_reached(client, org):
    """Another organisation's principal, assignment or entity answers 404, as one that does not exist."""
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    before = db_fingerprint()
    assert _assign(client, B_SEC, m["id"], "CCO").status_code == 404
    assert _revoke(client, B_SEC, a).status_code == 404
    assert client.get(f"/api/role-assignments/{a}/events", headers=H(B_SEC)).status_code == 404
    assert client.get(f"/api/principals/{m['id']}/effective-access", headers=H(B_SEC)).status_code == 404
    assert client.post(f"/api/principals/{m['id']}/deactivate", headers=H(B_SEC), json={"reason": "Not ours"}).status_code == 404
    assert _assign(client, SEC, B_MEMBER, "CCO").status_code == 404
    assert _assign(client, B_SEC, B_MEMBER, "CCO", "LEGAL_ENTITY", E1).status_code == 404  # A's entity, for B
    assert db_fingerprint() == before
    assert all(x["principal_id"] != m["id"] for x in client.get("/api/role-assignments", headers=H(B_SEC)).json())


def test_an_entity_scope_is_one_of_the_organisations_entities_and_reaches_only_it(client, org):
    m = _member()
    assert _assign(client, SEC, m["id"], "CONTROL_OWNER", "LEGAL_ENTITY", EB).status_code == 404
    assert _assign(client, SEC, m["id"], "CONTROL_OWNER", "LEGAL_ENTITY", None).status_code == 404
    assert _assign(client, SEC, m["id"], "CONTROL_OWNER", "LEGAL_ENTITY", E1).status_code == 201
    access = client.get(f"/api/principals/{m['id']}/effective-access", headers=H(SEC)).json()
    assert list(access["entity_permissions"]) == [E1] and access["tenant_permissions"] == []


def test_the_same_role_at_the_same_scope_twice_is_refused_another_scope_is_not(client, org):
    m = _member()
    first = _assign(client, SEC, m["id"], "CCO")
    assert first.status_code == 201
    dup = _assign(client, SEC2, m["id"], "CCO")
    assert dup.status_code == 409 and "already assigned" in dup.text
    assert _assign(client, SEC, m["id"], "CCO", "LEGAL_ENTITY", E1).status_code == 201  # another scope
    assert _assign(client, SEC, m["id"], "CCO", "LEGAL_ENTITY", E1).status_code == 409
    assert _revoke(client, SEC, first.json()["assignment_id"]).status_code == 200
    again = _assign(client, SEC, m["id"], "CCO")
    assert again.status_code == 201 and again.json()["assignment_id"] != first.json()["assignment_id"]
    assert len(_assignments(client, m["id"])) == 3


def test_an_assignment_past_its_end_is_closed_not_in_force_and_can_be_granted_again(client, org):
    from app.db import AdminSession
    from app.models import RoleAssignment
    from app.platform import next_record_seq
    m = _member()
    now = datetime.now(timezone.utc)
    with AdminSession() as db:  # an assignment granted earlier whose end has passed (the API grants none in the past)
        db.add(RoleAssignment(tenant_id=TA, principal_id=m["id"], role_code="CCO", scope_type="TENANT", scope_id=TA,
                              valid_from=now - timedelta(days=10), valid_to=now - timedelta(days=1), status="ACTIVE",
                              source="ADMIN", granted_by=SEC, reason="Cover during an audit", record_seq=next_record_seq(db)))
        db.commit()
    [listed] = _assignments(client, m["id"])
    assert (listed["status"], listed["in_force"]) == ("ACTIVE", False)
    open_now = client.get(f"/api/role-assignments?principal_id={m['id']}", headers=H(SEC)).json()
    assert open_now == []
    assert client.get(f"/api/principals/{m['id']}/effective-access", headers=H(SEC)).json()["tenant_permissions"] == []
    assert _assign(client, SEC, m["id"], "CCO").status_code == 201  # no overlap with an ended period


# ===================================================================================== account status (both engines)
def test_a_security_administrator_deactivates_and_reactivates_a_members_account(client, org):
    """Deactivation ends the member's sessions and refuses sign-in; the roles stay; reactivation lets them sign in again.
    Never one's own account, never an Organisation Admin's (the Zoiko Super Admin's), never by an Organisation Admin
    (no manage_role_assignments)."""
    m = _member(["CCO"])
    assert _login(client, m).status_code == 200
    r = client.post(f"/api/principals/{m['id']}/deactivate", headers=H(SEC), json={"reason": "Left the company"})
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["sessions_revoked"]) == ("DEACTIVATED", 1)
    assert _login(client, m).status_code in (401, 403)
    assert [a["status"] for a in _assignments(client, m["id"])] == ["ACTIVE"]  # roles kept
    assert client.post(f"/api/principals/{m['id']}/deactivate", headers=H(SEC2), json={"reason": "Again"}).status_code == 409
    r = client.post(f"/api/principals/{m['id']}/reactivate", headers=H(SEC2), json={"reason": "Rehired"})
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE")
    assert _login(client, m).status_code == 200
    assert [x[0] for x in _audit("account.deactivated", m["id"])] == [SEC]
    assert [x[0] for x in _audit("account.reactivated", m["id"])] == [SEC2]
    for by, target in ((SEC, SEC), (SEC, OWNER), (OWNER, m["id"]), (CCO, m["id"])):
        before = db_fingerprint()
        r = client.post(f"/api/principals/{target}/deactivate", headers=H(by), json={"reason": "Not allowed"})
        assert r.status_code == 403, (by, target, r.text)
        assert db_fingerprint() == before
    assert client.post(f"/api/principals/{SEC2}/deactivate", headers=H(SEC), json={"reason": "Not allowed"}).status_code == 403


def test_reactivation_follows_the_same_authority_as_deactivation(client, org):
    """Reactivating is refused to exactly whom deactivating is: anyone without manage_role_assignments, the account's own
    holder, an administrator who could not revoke a role the account holds in force, and another organisation (404).
    Each refusal writes nothing and the account stays deactivated; the refusals carry the server's messages the screen
    words plainly (lib/teamAccess.ts accountRefusal). The answer is the account's identity and status only."""
    m = _member(["CCO"])
    assert client.post(f"/api/principals/{m['id']}/deactivate", headers=H(SEC), json={"reason": "Left the company"}).status_code == 200
    for by, target, status, says in ((OWNER, m["id"], 403, "lacks permission"), (CCO, m["id"], 403, "lacks permission"),
                                     (SEC, SEC, 403, "cannot deactivate or reactivate its own account"),
                                     (SEC, OWNER, 403, "holds TENANT_OWNER, which this actor cannot revoke, so it cannot change "
                                                       "that account's status"),
                                     (B_SEC, m["id"], 404, None)):
        before = db_fingerprint()
        r = client.post(f"/api/principals/{target}/reactivate", headers=H(by), json={"reason": "Not allowed"})
        assert r.status_code == status, (by, target, r.text)
        if says:
            assert says in r.json()["detail"], r.text
        assert db_fingerprint() == before
    row = next(a for a in client.get("/api/actors", headers=H(SEC)).json() if a["actor_id"] == m["id"])
    assert row["status"] == "DEACTIVATED"
    r = client.post(f"/api/principals/{m['id']}/reactivate", headers=H(SEC), json={"reason": "Rehired"})
    assert r.status_code == 200, r.text
    assert r.json() == {"principal_id": m["id"], "display_name": m["id"], "actor_type": "HUMAN", "tenant_id": TA,
                        "status": "ACTIVE", "sessions_revoked": 0}
    again = client.post(f"/api/principals/{m['id']}/reactivate", headers=H(SEC), json={"reason": "Rehired"})
    assert again.status_code == 409 and again.json()["detail"] == "Account is already ACTIVE"
    # a reason the request model refuses is refused before anything is decided (3 to 500 characters once trimmed)
    for reason in ("  ", "ab", "x" * 501):
        assert client.post(f"/api/principals/{m['id']}/deactivate", headers=H(SEC), json={"reason": reason}).status_code == 422


def test_the_directory_rows_carry_the_account_status_the_screen_filters_on(client, org):
    """GET /actors takes no status filter: the screen filters on each row's own status (lib/teamAccess.ts
    filterByStatus), so every row of the organisation carries one and a deactivated account stays listed. Nothing of
    another organisation is listed."""
    m = _member()
    assert client.post(f"/api/principals/{m['id']}/deactivate", headers=H(SEC), json={"reason": "On leave"}).status_code == 200
    rows = client.get("/api/actors", headers=H(SEC)).json()
    assert {r["actor_id"]: r["status"] for r in rows}[m["id"]] == "DEACTIVATED"
    assert all(r["status"] in ("ACTIVE", "DEACTIVATED") for r in rows)
    assert {r["tenant_id"] for r in rows} == {TA} and not {B_SEC, B_MEMBER} & {r["actor_id"] for r in rows}
    found = client.get(f"/api/actors?q={m['id']}", headers=H(SEC)).json()
    assert [(r["actor_id"], r["status"]) for r in found] == [(m["id"], "DEACTIVATED")]
    assert all(r["tenant_id"] == TB for r in client.get("/api/actors", headers=H(B_SEC)).json())


def test_an_assignments_rows_and_history_carry_what_the_screen_shows(client, org):
    """The fields the drawer reads (lib/teamAccess.ts Assignment, AssignmentEvent): who granted and revoked an assignment,
    when and why, and each event as recorded, oldest first, with UTC timestamps. An unknown assignment's history is
    404, as another organisation's is."""
    m = _member()
    until = (datetime.now(timezone.utc) + timedelta(days=30)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    a = _assign(client, SEC, m["id"], "CCO", valid_to=until, reason="Covers the audit").json()["assignment_id"]
    assert _revoke(client, SEC2, a, reason="Audit finished").status_code == 200
    [row] = _assignments(client, m["id"])
    assert {k: row[k] for k in ("assignment_id", "principal_id", "role_code", "scope_type", "status", "in_force", "granted_by",
                                "reason", "revoked_by", "revoke_reason")} == {
        "assignment_id": a, "principal_id": m["id"], "role_code": "CCO", "scope_type": "TENANT", "status": "REVOKED",
        "in_force": False, "granted_by": SEC, "reason": "Covers the audit", "revoked_by": SEC2, "revoke_reason": "Audit finished"}
    # revoking closes the validity at the revocation (never later than the planned end); the history keeps the plan
    assert row["valid_from"].endswith("Z") and row["revoked_at"].endswith("Z") and row["valid_to"] == row["revoked_at"] < until
    events = _events(client, a)
    assert [(e["event_type"], e["actor_id"], e["reason"], e["valid_to"]) for e in events] == [
        ("ASSIGNED", SEC, "Covers the audit", until), ("REVOKED", SEC2, "Audit finished", row["revoked_at"])]
    for e in events:
        assert (e["assignment_id"], e["principal_id"], e["role_code"], e["scope_type"]) == (a, m["id"], "CCO", "TENANT")
        assert e["recorded_at"].endswith("Z") and e["valid_from"].endswith("Z") and e["policy_version"] and e["source"]
        assert e["event_id"] and e["tenant_id"] == TA
    assert events[0]["record_seq"] < events[1]["record_seq"]
    assert client.get("/api/role-assignments/no-such-assignment/events", headers=H(SEC)).status_code == 404


def test_revoking_an_assignment_already_closed_answers_409_and_changes_nothing(client, org):
    """The screen reports a revocation answered 409 as already closed (lib/teamAccess.ts changeRole, retryRevocation):
    the server answers 409 only for an assignment no longer ACTIVE, and writes nothing then."""
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    assert _revoke(client, SEC, a).status_code == 200
    before = db_fingerprint()
    again = _revoke(client, SEC2, a, reason="Replaced by RISK_APPROVER: Moved to risk approvals")
    assert again.status_code == 409 and again.json()["detail"] == "Role assignment is already REVOKED."
    assert db_fingerprint() == before
    assert [e["event_type"] for e in _events(client, a)] == ["ASSIGNED", "REVOKED"]
    assert _revoke(client, SEC, "no-such-assignment").status_code == 404


def test_role_administration_reads_are_refused_without_a_role_administration_permission(client, org):
    """The drawer's reads are served to role administrators only (ROLE_ADMIN; sessions to security administrators):
    a business role holder is refused each, and the refusal is recorded, never served empty."""
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    denied = denials()
    paths = ("/api/roles", f"/api/role-assignments?principal_id={m['id']}&include_closed=true", f"/api/role-assignments/{a}/events",
             f"/api/principals/{m['id']}/effective-access", f"/api/principals/{m['id']}/sessions")
    for path in paths:
        assert client.get(path, headers=H(CCO)).status_code == 403, path
    assert denials() == denied + len(paths)
    # an Organisation Admin (delegate_admin) reads the registry, but a member's sessions are a security administrator's
    assert client.get(f"/api/role-assignments/{a}/events", headers=H(OWNER)).status_code == 200
    assert client.get(f"/api/principals/{m['id']}/sessions", headers=H(OWNER)).status_code == 403


def test_there_is_no_atomic_replacement_a_change_is_the_two_registry_operations(client, org):
    """The screen composes a change from POST /role-assignments and its revoke (lib/teamAccess.ts changeRole): the
    registry has no replace route and its assignment request takes no field naming an assignment to replace."""
    spec = client.app.openapi()
    routes = sorted((path, sorted(ops)) for path, ops in spec["paths"].items() if path.startswith("/api/role-assignments"))
    assert routes == [("/api/role-assignments", ["get", "post"]), ("/api/role-assignments/{assignment_id}/events", ["get"]),
                      ("/api/role-assignments/{assignment_id}/revoke", ["post"])]
    assert spec["components"]["schemas"]["AssignIn"].get("additionalProperties") is False
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    before = db_fingerprint()
    r = _assign(client, SEC, m["id"], "RISK_APPROVER", replaces=a)
    assert r.status_code == 422, r.text
    assert db_fingerprint() == before


# ===================================================================================== concurrency (PostgreSQL only)
@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


ASSIGNED = re.compile(r"^\s*INSERT INTO iam_role_assignment\b")
CLOSED = re.compile(r"^\s*UPDATE iam_role_assignment\b")


def _rows(principal: str, role: str) -> list:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return [(a.status, a.scope_type) for a in db.execute(select(RoleAssignment).where(
            RoleAssignment.principal_id == principal, RoleAssignment.role_code == role)).scalars()]


def test_two_administrators_granting_the_same_role_at_once_create_one_assignment(client, org, pg, deadlocks):
    """The second waits for the principal's row (the first holds it until it commits), then finds the overlapping
    assignment: 201 and 409, one row."""
    m = _member()
    with Gate(ASSIGNED) as gate:
        first = gate.start(lambda: _assign(client, SEC, m["id"], "CCO"))
        assert gate.held.wait(60)
        second = gate.start(lambda: _assign(client, SEC2, m["id"], "CCO"))
        waiting = _blocked_by(gate.pid, second)
        assert waiting and _waits_for_row_of(waiting) == "org_actor"
    assert sorted([first.code, second.code]) == [201, 409]
    assert _rows(m["id"], "CCO") == [("ACTIVE", "TENANT")]


def test_two_administrators_revoking_the_same_assignment_at_once_close_it_once(client, org, pg, deadlocks):
    m = _member()
    a = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    with Gate(CLOSED) as gate:
        first = gate.start(lambda: _revoke(client, SEC, a, "First"))
        assert gate.held.wait(60)
        second = gate.start(lambda: _revoke(client, SEC2, a, "Second"))
        waiting = _blocked_by(gate.pid, second)
        assert waiting and _waits_for_row_of(waiting) == "org_actor"
    assert sorted([first.code, second.code]) == [200, 409]
    assert [e["event_type"] for e in _events(client, a)] == ["ASSIGNED", "REVOKED"]
    assert len(_audit("role.revoked", a)) == 1


def test_two_changes_of_one_assignment_at_once_both_apply_and_revoke_it_once(client, org, pg, deadlocks):
    """Administrator A changes CCO to RISK_APPROVER and is held while its revocation of CCO commits; administrator B
    changes the same CCO to CONTROL_OWNER: B's replacement waits for A (the principal's row), is then granted, and B's
    revocation of CCO answers 409 (already revoked, which the screen reports as already closed). End state: both
    replacements, CCO revoked once, no deadlock."""
    m = _member()
    cco = _assign(client, SEC, m["id"], "CCO").json()["assignment_id"]
    assert _assign(client, SEC, m["id"], "RISK_APPROVER").status_code == 201  # A's replacement, committed
    results: dict = {}

    def change_b():
        results["assign"] = _assign(client, SEC2, m["id"], "CONTROL_OWNER", reason="Moved to control ownership")
        results["revoke"] = _revoke(client, SEC2, cco, "Replaced by CONTROL_OWNER: Moved to control ownership")
        return results["revoke"]
    with Gate(CLOSED) as gate:
        a_revoke = gate.start(lambda: _revoke(client, SEC, cco, "Replaced by RISK_APPROVER: Moved to risk approvals"))
        assert gate.held.wait(60)
        b = gate.start(change_b)
        waiting = _blocked_by(gate.pid, b)
        assert waiting and _waits_for_row_of(waiting) == "org_actor"
    b.done()
    assert a_revoke.code == 200
    assert results["assign"].status_code == 201 and results["revoke"].status_code == 409
    states = {a["role_code"]: a["status"] for a in _assignments(client, m["id"])}
    assert states == {"CCO": "REVOKED", "RISK_APPROVER": "ACTIVE", "CONTROL_OWNER": "ACTIVE"}
    assert len(_audit("role.revoked", cco)) == 1
