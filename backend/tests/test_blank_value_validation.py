"""Whitespace-only values on the platform and IAM routes are refused, not stored as empty strings (TASK-059).

Authority: project-head task authorisation for TASK-059 only (4 December 2026). It is not an approval of the Proposed
ZA specifications. The rule pinned here is the routes' own declared minimum lengths: names of 2-200 or 2-120 characters
and reasons of 3-500 characters, measured after leading and trailing whitespace is removed, as SA5's AccountStatusIn
already does.

Models: routers/platform.py OrganisationIn, EntitySpec, AdminSpec, OrganisationEdit and StatusIn; routers/iam.py
AssignIn and RevokeIn. Each is exercised through its route. A refused request must leave every row of every table
unchanged (tests/test_authorization.py db_fingerprint), including audit rows, outbox events and the append-only role
assignment events. A padded valid value is accepted and stored trimmed. The models' other fields keep their contract:
a padded country, status, role code or principal ID is refused as before, not trimmed.

Security review D2 (migration 0020): the Super Admin signs in with a security key and confirms every platform write with
it (tests/platform_helpers.py). The guard runs before the body is read, so a refused request carries a confirmation too;
each is issued before the fingerprint is taken. Organisation Admins receive an enrolment link, not a password (D1).
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from platform_helpers import appoint, enrol_admin, patch, post, proof, requirement, super_admin
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
DOMAIN = "blank-values.example"
REASON = "Quarterly access review"
_n = iter(range(10_000))


def _blanks(limit: int) -> list[str]:
    """Whitespace only: spaces; tabs and newlines; Unicode spaces; and one as long as the field allows."""
    return ["   ", "\t\t", "\n\r\n", " \t\n   ", (" \t\n" * limit)[:limit]]


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module, signed in with its password and security key."""
    return super_admin(client, f"root.{TAG}@{DOMAIN}")


def _confirmed(client, root, method: str, url: str, bodies: list) -> list[dict]:
    """Request headers, one per body in `bodies`, each confirming the write at `url` with root's key for exactly that
    body (the confirmation is bound to the request body; send each with its own body)."""
    action, subject = requirement(method, url)
    assert action, url
    return [{**root["headers"], "X-Step-Up": proof(client, root, action, subject, json=b)} for b in bodies]


# ------------------------------------------------------------------------------------------------------------ helpers
def _addr() -> str:
    return f"user.{next(_n)}.{TAG}@{DOMAIN}"


def _org_body(**over) -> dict:
    body = {"legal_name": f"Blank Values Org {TAG} {next(_n)}",
            "entity": {"legal_name": "Blank Values Ltd", "country": "GB"},
            "admin": {"display_name": "First Admin", "email": _addr()}}
    for path, value in over.items():
        *parents, leaf = path.split(".")
        target = body
        for p in parents:
            target = target[p]
        target[leaf] = value
    return body


def _org(client, root) -> dict:
    r = post(client, root, "/api/platform/organisations", json=_org_body())
    assert r.status_code == 201, r.text
    return r.json()


def _member(tenant_id: str, roles: list[str]) -> str:
    from app.db import AdminSession
    with AdminSession() as db:
        a = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name="Blank Values Member",
                          email=_addr(), roles=roles)
        db.commit()
        return a.actor_id


def _refused(r, *loc: str, kind: str = "string_too_short") -> None:
    """422 for exactly one reason: the named body field."""
    assert r.status_code == 422, r.text
    assert [(e["loc"], e["type"]) for e in r.json()["detail"]] == [(["body", *loc], kind)], r.text


def _get(model, key):
    from app.db import AdminSession
    with AdminSession() as db:
        row = db.get(model, key)
        db.expunge_all()
        return row


def _audit_reasons(action: str, object_id: str) -> list[str]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent.reason).where(AuditEvent.action == action,
                                                               AuditEvent.object_id == object_id)
                               .order_by(AuditEvent.record_seq)).scalars())


def _event_reasons(assignment_id: str) -> list[tuple[str, str]]:
    from app.db import AdminSession
    from app.models import RoleAssignmentEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(
            select(RoleAssignmentEvent.event_type, RoleAssignmentEvent.reason)
            .where(RoleAssignmentEvent.assignment_id == assignment_id).order_by(RoleAssignmentEvent.record_seq))]


@pytest.fixture
def team(client, root):
    """An organisation with a security administrator and a member without roles (IAM routes, header identity)."""
    org = _org(client, root)
    return {"tenant_id": org["tenant_id"], "tsa": _member(org["tenant_id"], ["TENANT_SECURITY_ADMIN"]),
            "member": _member(org["tenant_id"], [])}


def _assign(client, team, reason, **over):
    body = {"principal_id": team["member"], "role_code": "CONTROL_OWNER", "reason": reason, **over}
    return client.post("/api/role-assignments", headers=H(team["tsa"]), json=body)


# ----------------------------------------------------------------------------------------------- platform: refusals
@pytest.mark.parametrize("field,limit", [("legal_name", 200), ("entity.legal_name", 200), ("admin.display_name", 120)],
                         ids=["OrganisationIn.legal_name", "EntitySpec.legal_name", "AdminSpec.display_name"])
def test_blank_names_are_refused_before_an_organisation_is_created(client, root, field, limit):
    bodies = [_org_body(**{field: blank}) for blank in _blanks(limit)]
    confirmed = _confirmed(client, root, "POST", "/api/platform/organisations", bodies)
    before = db_fingerprint()  # no organisation, entity, subject, account, credential, audit row or outbox event
    for body, headers in zip(bodies, confirmed):
        _refused(client.post("/api/platform/organisations", headers=headers, json=body), *field.split("."))
    assert db_fingerprint() == before


def test_a_blank_display_name_is_refused_before_an_admin_is_appointed(client, root):
    org = _org(client, root)
    url = f"/api/platform/organisations/{org['tenant_id']}/admins"
    bodies = [{"display_name": blank, "email": _addr()} for blank in _blanks(120)]
    confirmed = _confirmed(client, root, "POST", url, bodies)
    before = db_fingerprint()
    for body, headers in zip(bodies, confirmed):
        _refused(client.post(url, headers=headers, json=body), "display_name")
    assert db_fingerprint() == before


def test_a_blank_legal_name_is_refused_and_the_organisation_keeps_its_name(client, root):
    from app.models import Tenant
    org = _org(client, root)
    url = f"/api/platform/organisations/{org['tenant_id']}"
    bodies = [{"legal_name": blank} for blank in _blanks(200)]
    confirmed = _confirmed(client, root, "PATCH", url, bodies)
    before = db_fingerprint()
    for body, headers in zip(bodies, confirmed):
        _refused(client.patch(url, headers=headers, json=body), "legal_name")
    assert db_fingerprint() == before
    assert _get(Tenant, org["tenant_id"]).legal_name == org["legal_name"]


@pytest.mark.parametrize("target", ["SUSPENDED", "ACTIVE"])
def test_a_blank_status_reason_changes_no_status_session_or_audit(client, root, target):
    from app.models import Tenant
    org = _org(client, root)
    t = org["tenant_id"]
    email = org["admins"][0]["email"]
    admin = client.post("/api/auth/login", json={"email": email, "password": enrol_admin(client, email)})
    assert admin.status_code == 200, admin.text
    session = {"Authorization": f"Bearer {admin.json()['token']}"}
    url = f"/api/platform/organisations/{t}/status"
    if target == "ACTIVE":  # a reactivation needs a suspended organisation
        r = post(client, root, url, json={"status": "SUSPENDED", "reason": "Contract paused"})
        assert r.status_code == 200, r.text
    prior = _get(Tenant, t).status
    bodies = [{"status": target, "reason": blank} for blank in _blanks(500)]
    confirmed = _confirmed(client, root, "POST", url, bodies)
    before = db_fingerprint()
    for body, headers in zip(bodies, confirmed):
        _refused(client.post(url, headers=headers, json=body), "reason")
    assert db_fingerprint() == before  # no status change, no organisation.status_changed row, no session revoked
    assert _get(Tenant, t).status == prior != target
    if target == "SUSPENDED":
        assert client.get("/api/auth/session", headers=session).status_code == 200


# ------------------------------------------------------------------------------------------- platform: valid values
def test_padded_valid_platform_values_are_accepted_and_stored_trimmed(client, root):
    from app.models import Actor, LegalEntity, Subject, Tenant
    name = f"Padded Org {TAG}"
    r = post(client, root, "/api/platform/organisations", json=_org_body(**{
        "legal_name": f" \t{name}\n ", "entity.legal_name": "\n  Padded Ltd\t", "admin.display_name": "\t Pat Admin  "}))
    assert r.status_code == 201, r.text
    org = r.json()
    t, [admin] = org["tenant_id"], org["admins"]
    [entity] = org["entities"]
    assert (org["legal_name"], entity["legal_name"], admin["display_name"]) == (name, "Padded Ltd", "Pat Admin")
    assert _get(Tenant, t).legal_name == name
    stored = _get(LegalEntity, entity["entity_id"])
    assert stored.legal_name == _get(Subject, stored.subject_id).display_name == "Padded Ltd"
    assert _get(Actor, admin["actor_id"]).display_name == "Pat Admin"
    assert _audit_reasons("organisation.created", t) == [f"Organisation {name} provisioned in {entity['home_cell_id']}"]

    # Appointing a second admin: AdminSpec on its own route (requested, then approved by another Super Admin, D1).
    r = appoint(client, root, t, _addr(), "  Sam Second\r\n")
    assert r.status_code == 200, r.text
    assert sorted(a["display_name"] for a in r.json()["admins"]) == ["Pat Admin", "Sam Second"]

    # Editing: a padded new name is stored trimmed; the same name padded is no change at all.
    r = patch(client, root, f"/api/platform/organisations/{t}", json={"legal_name": f"\t{name} Renamed  "})
    assert (r.status_code, r.json()["legal_name"]) == (200, f"{name} Renamed"), r.text
    assert _audit_reasons("organisation.updated", t) == [f"Legal name changed from {name!r} to {name + ' Renamed'!r}"]
    same = {"legal_name": f"  {name} Renamed\n"}
    [headers] = _confirmed(client, root, "PATCH", f"/api/platform/organisations/{t}", [same])
    before = db_fingerprint()
    r = client.patch(f"/api/platform/organisations/{t}", headers=headers, json=same)
    assert (r.status_code, r.json()["legal_name"]) == (200, f"{name} Renamed"), r.text
    assert db_fingerprint() == before

    # Status: a padded reason is recorded trimmed (no live session here, so no revocation suffix).
    r = post(client, root, f"/api/platform/organisations/{t}/status",
             json={"status": "SUSPENDED", "reason": "\n  Contract paused\t "})
    assert (r.status_code, r.json()["status"]) == (200, "SUSPENDED"), r.text
    assert _audit_reasons("organisation.status_changed", t) == ["Contract paused"]


def test_the_length_limits_apply_to_the_trimmed_value(client, root):
    from app.models import Tenant
    org = _org(client, root)
    url = f"/api/platform/organisations/{org['tenant_id']}"
    _refused(patch(client, root, url, json={"legal_name": "  A \t"}), "legal_name")  # 1 character
    assert patch(client, root, url, json={"legal_name": "\t AB  "}).json()["legal_name"] == "AB"
    longest = "N" * 200
    r = patch(client, root, url, json={"legal_name": f"  {longest}  "})  # 200 characters once trimmed
    assert (r.status_code, r.json()["legal_name"]) == (200, longest), r.text
    _refused(patch(client, root, url, json={"legal_name": "N" * 201}), "legal_name", kind="string_too_long")
    assert _get(Tenant, org["tenant_id"]).legal_name == longest
    _refused(post(client, root, f"{url}/status", json={"status": "SUSPENDED", "reason": " ab\n"}), "reason")
    assert _get(Tenant, org["tenant_id"]).status == "ACTIVE"


# ---------------------------------------------------------------------------------------------------- IAM: refusals
def test_a_blank_assignment_reason_writes_no_assignment_event_or_audit(client, team):
    from app.db import AdminSession
    from app.models import RoleAssignment
    before = db_fingerprint()
    for blank in _blanks(500):
        _refused(_assign(client, team, blank), "reason")
    _refused(_assign(client, team, " ab \t"), "reason")  # 2 characters once trimmed
    assert db_fingerprint() == before  # no iam_role_assignment(_event) row, no role.assigned audit row
    with AdminSession() as db:
        assert db.execute(select(RoleAssignment).where(RoleAssignment.principal_id == team["member"])).first() is None


def test_a_blank_revocation_reason_leaves_the_assignment_in_force(client, team):
    from app.models import RoleAssignment
    r = _assign(client, team, REASON)
    assert r.status_code == 201, r.text
    aid = r.json()["assignment_id"]
    before = db_fingerprint()
    for blank in _blanks(500):
        _refused(client.post(f"/api/role-assignments/{aid}/revoke", headers=H(team["tsa"]), json={"reason": blank}),
                 "reason")
    assert db_fingerprint() == before  # no revocation event, no role.revoked audit row
    assert _get(RoleAssignment, aid).status == "ACTIVE"
    assert _event_reasons(aid) == [("ASSIGNED", REASON)]
    assert _audit_reasons("role.revoked", aid) == []


# ------------------------------------------------------------------------------------------------ IAM: valid values
def test_padded_valid_iam_reasons_are_stored_trimmed(client, team):
    from app.models import RoleAssignment
    r = _assign(client, team, f"\t  {REASON} \n")
    assert (r.status_code, r.json()["reason"]) == (201, REASON), r.text
    aid = r.json()["assignment_id"]
    assert _get(RoleAssignment, aid).reason == REASON
    [assigned] = _audit_reasons("role.assigned", aid)
    assert assigned.endswith(f"; {REASON}")

    r = client.post(f"/api/role-assignments/{aid}/revoke", headers=H(team["tsa"]),
                    json={"reason": "\r\n Leaver: HR ticket 59  "})
    assert (r.status_code, r.json()["revoke_reason"]) == (200, "Leaver: HR ticket 59"), r.text
    assert _get(RoleAssignment, aid).revoke_reason == "Leaver: HR ticket 59"
    assert _event_reasons(aid) == [("ASSIGNED", REASON), ("REVOKED", "Leaver: HR ticket 59")]
    [revoked] = _audit_reasons("role.revoked", aid)
    assert revoked.endswith("; Leaver: HR ticket 59")


# ------------------------------------------------------------------------------------- other fields: contract unchanged
def test_padded_identifiers_and_codes_are_still_refused_not_trimmed(client, root, team):
    status = f"/api/platform/organisations/{team['tenant_id']}/status"
    padded_country, padded_status = _org_body(**{"entity.country": " GB "}), {"status": " SUSPENDED ", "reason": REASON}
    [create] = _confirmed(client, root, "POST", "/api/platform/organisations", [padded_country])
    [change] = _confirmed(client, root, "POST", status, [padded_status])
    before = db_fingerprint()
    _refused(client.post("/api/platform/organisations", headers=create, json=padded_country),
             "entity", "country", kind="string_too_long")
    _refused(client.post(status, headers=change, json=padded_status), "status", kind="literal_error")
    r = _assign(client, team, REASON, role_code=" CONTROL_OWNER ")
    assert (r.status_code, r.json()["detail"]) == (422, "Unknown role ' CONTROL_OWNER '"), r.text
    # A 36-character ID padded to 38 is over the field's limit, as it is today; it is not trimmed into a valid one.
    _refused(_assign(client, team, REASON, principal_id=f" {team['member']} "), "principal_id", kind="string_too_long")
    assert db_fingerprint() == before
