"""Commercial Estate C0.3 Scope A: the commercial permission families and the Zoiko commercial staff roles (decisions
CD-04 and CD-05).

What is proved here:
  * the five staff roles hold exactly their approved permissions, all from the commercial families, and no two of them
    share one (separation of duties);
  * no other role holds a commercial permission, the Super Admin included, and no commercial role holds "read", a read
    class or any assurance, regulatory, evidence, content or registry permission;
  * billing_* is reserved: no role holds it yet;
  * no route mixes commercial and other permissions in one guard, so no existing route accepts a commercial permission;
  * no organisation can assign a commercial role (not in ASSIGNABILITY; refused and recorded, nothing written), so the
    organisation role catalogue and the generated frontend/lib/screen-access.json roles are unchanged;
  * a commercial role recorded for an organisation principal below the API confers nothing (fail closed);
  * a commercial staff principal sees only its own permissions and is refused on organisation, content and
    Super Admin routes.

Not here: granting or revoking these roles (C0.3 Scope B), the commercial tables and their RLS (Scope C).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import H, add_principal
from test_authorization import db_fingerprint, denials
from test_role_registry import TSA, USER2, _latest_audit, assign, principals  # noqa: F401  (principals: fixture)

TENANT = "tenant-zoiko-group"
COMMERCIAL = {  # CD-04 as approved: role -> its permissions
    "COMMERCIAL_OPERATIONS": {"commercial_draft"},
    "COMMERCIAL_APPROVER": {"commercial_approve"},
    "FINANCE_CONTROLLER": {"finance_read", "finance_manage"},
    "PARTNER_MANAGER": {"partner_manage"},
    "COMMERCIAL_AUDITOR": {"commercial_audit_read"},
}
STAFF = {role: f"com-staff-{role.lower().replace('_', '-')}" for role in COMMERCIAL}  # Zoiko staff (tenant_id NULL)
ORG_HOLDER = "com-org-holder"  # an organisation principal with commercial roles recorded below the API


def _commercial(perms) -> set[str]:
    from app.security import COMMERCIAL_PERMISSION_PREFIXES
    return {p for p in perms if p.startswith(COMMERCIAL_PERMISSION_PREFIXES)}


# ------------------------------------------------------------------------------------------------- the role catalogue
def test_each_commercial_staff_role_holds_exactly_its_approved_permissions():
    from app.security import COMMERCIAL_PERMISSION_PREFIXES, COMMERCIAL_STAFF_ROLES, ROLE_PERMISSIONS
    assert COMMERCIAL_PERMISSION_PREFIXES == ("commercial_", "finance_", "partner_", "billing_")
    assert COMMERCIAL_STAFF_ROLES == set(COMMERCIAL)
    assert {role: ROLE_PERMISSIONS[role] for role in COMMERCIAL} == COMMERCIAL
    held = [p for role in COMMERCIAL for p in ROLE_PERMISSIONS[role]]
    assert len(held) == len(set(held)), "two commercial roles share a permission (separation of duties)"


def test_commercial_and_other_permissions_never_mix_in_a_role():
    from app.security import COMMERCIAL_STAFF_ROLES, ROLE_PERMISSIONS
    for role, perms in ROLE_PERMISSIONS.items():
        commercial = _commercial(perms)
        if role in COMMERCIAL_STAFF_ROLES:
            assert perms and commercial == perms, f"{role} holds non-commercial {sorted(perms - commercial)}"
        else:
            assert not commercial, f"{role} holds commercial {sorted(commercial)}"


def test_no_commercial_role_holds_read_or_any_read_class():
    from app.security import (CONTENT_READERS, DOSSIER_READ, EXTERNAL_AUDITOR_PERMISSIONS, PLATFORM_READERS, READ,
                              ROLE_PERMISSIONS)
    read_classes = {*READ, *DOSSIER_READ, *CONTENT_READERS, *PLATFORM_READERS, *EXTERNAL_AUDITOR_PERMISSIONS}
    assert "read" in read_classes
    for role in COMMERCIAL:
        assert not ROLE_PERMISSIONS[role] & read_classes, role
    assert not _commercial(read_classes), "a commercial permission joined an existing read class"


def test_super_admin_is_unchanged_and_holds_no_commercial_permission():
    from app.security import ROLE_PERMISSIONS
    assert ROLE_PERMISSIONS["SUPER_ADMIN"] == {"manage_organisations"}
    assert ROLE_PERMISSIONS["CONNECTOR_CERTIFICATION_MANAGER"] == {"certify_connectors"}


def test_billing_family_is_reserved_for_a_later_phase():
    from app.security import ROLE_PERMISSIONS
    assert not [(role, p) for role, perms in ROLE_PERMISSIONS.items() for p in perms if p.startswith("billing_")]


def test_no_route_mixes_commercial_and_other_permissions():
    """A guard accepts commercial permissions only (a later commercial route) or none at all, so no existing
    organisation, content or registry route can be reached through a commercial role."""
    from app.main import ROUTERS
    from app.security import operations
    ops = [op for op in operations(ROUTERS) if op.requirement is not None]
    assert len(ops) > 100
    mixed = [f"{op.method} {op.path}" for op in ops
             if _commercial(op.requirement.permissions)
             and _commercial(op.requirement.permissions) != set(op.requirement.permissions)]
    assert mixed == []
    reach = [f"{op.method} {op.path}" for op in ops if _commercial(op.requirement.permissions)]
    assert reach == [], "no commercial route exists in Scope A"


# ------------------------------------------------------------------------------------- not an organisation role
def test_commercial_roles_are_outside_the_organisation_role_registry():
    from app.iam import ASSIGNABILITY
    assert not set(ASSIGNABILITY) & set(COMMERCIAL)
    # tests/test_sidebar_integration.py generates screen-access.json "roles" from ASSIGNABILITY + TENANT_OWNER.
    from test_sidebar_integration import tenant_role_permissions
    assert not set(tenant_role_permissions()) & set(COMMERCIAL)


def test_no_organisation_can_assign_a_commercial_role(client, principals):  # noqa: F811
    from app.iam import AUTHZ_POLICY_VERSION
    before = db_fingerprint()
    wrong = []
    for role in COMMERCIAL:
        n = denials(TSA)
        r = assign(client, TSA, USER2, role)
        ev = _latest_audit("authorization.denied", actor_id=TSA)
        if r.status_code != 403 or denials(TSA) != n + 1 or ev is None or ev.new_state != "ROLE_NOT_ASSIGNABLE":
            wrong.append((role, r.status_code, r.text[:200]))
    assert not wrong, wrong
    assert db_fingerprint() == before  # refused and recorded; nothing else written
    catalogue = client.get("/api/roles", headers=H(TSA))
    assert catalogue.status_code == 200, catalogue.text
    assert not {r["role_code"] for r in catalogue.json()["roles"]} & set(COMMERCIAL)
    assert catalogue.json()["policy_version"] == AUTHZ_POLICY_VERSION


def test_a_commercial_role_recorded_for_an_organisation_principal_confers_nothing(client):
    """No API or operator path records one; if a row appears anyway (a faulty grant path, a direct write) it is not
    authority: no permission, no role in /me, not in the org_actor.roles cache."""
    from app.db import AdminSession
    from app.iam import active_assignments
    from app.models import Actor, RoleAssignment
    from app.platform import next_record_seq
    from app.security import ROLE_PERMISSIONS
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    with AdminSession() as db:
        if db.get(Actor, ORG_HOLDER) is None:
            add_principal(db, actor_id=ORG_HOLDER, tenant_id=TENANT, actor_type="HUMAN",
                          display_name="Commercial role probe", roles=["CONTROL_OWNER"])
            for role in COMMERCIAL:
                db.add(RoleAssignment(tenant_id=TENANT, principal_id=ORG_HOLDER, role_code=role, scope_type="TENANT",
                                      scope_id=TENANT, valid_from=start, status="ACTIVE", source="TEST",
                                      reason="planted below the API", record_seq=next_record_seq(db)))
            db.commit()
        holder = db.get(Actor, ORG_HOLDER)
        assert [a.role_code for a in active_assignments(db, holder)] == ["CONTROL_OWNER"]
    me = client.get("/api/me", headers=H(ORG_HOLDER))
    assert me.status_code == 200, me.text
    assert me.json()["roles"] == ["CONTROL_OWNER"]
    assert set(me.json()["permissions"]) == ROLE_PERMISSIONS["CONTROL_OWNER"]
    assert not {a["role_code"] for a in me.json()["role_assignments"]} & set(COMMERCIAL)


# ------------------------------------------------------------------------------------------ commercial staff at runtime
@pytest.fixture(scope="module")
def staff(client):
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        for role, aid in STAFF.items():
            if db.get(Actor, aid) is None:
                add_principal(db, actor_id=aid, tenant_id=None, actor_type="HUMAN",
                              display_name=f"Commercial staff probe ({role})", roles=[role])
        db.commit()
    return STAFF


def test_commercial_staff_hold_only_their_permissions_and_reach_no_existing_route(client, staff):
    probes = ("/api/evidence",               # the organisation's records (read)
              "/api/actors",                 # the people directory (read, content, registry or role admin)
              "/api/rules/drafts",           # content operations
              "/api/roles",                  # organisation role administration
              "/api/platform/organisations")  # the Super Admin's organisation registry
    wrong = []
    for role, aid in staff.items():
        me = client.get("/api/me", headers=H(aid))
        assert me.status_code == 200, me.text
        assert me.json()["tenant_id"] is None
        assert me.json()["roles"] == [role]
        assert set(me.json()["permissions"]) == COMMERCIAL[role]
        assert [a["scope_type"] for a in me.json()["role_assignments"]] == ["PLATFORM"]
        for path in probes:
            n = denials(aid)
            r = client.get(path, headers=H(aid))
            if r.status_code != 403 or denials(aid) != n + 1:
                wrong.append((role, path, r.status_code))
    assert not wrong, wrong
