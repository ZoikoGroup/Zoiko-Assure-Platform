"""Commercial Estate C0.3 Scope B, preliminary hardening of app/iam.py provision_roles (decision CD-04):

  * no commercial staff role for an organisation principal;
  * no commercial staff role for an account that is not ACTIVE (SA5 BE-02 deactivation);
  * no mix of staff-role families on one Zoiko staff account (commercial roles only, or none), counting the roles in
    force and the roles requested;
  * a refusal is whole and comes before anything is written: no assignment, history event, audit record or record
    sequence number;
  * every other provisioning (bootstrap, Organisation Admin appointment, demo seed, test principals) is unchanged.

Each test works in its own session and rolls it back, so nothing it creates outlives it. Staff-role grant and
revocation, routes and database policies are not part of this hardening.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

TENANT = "tenant-zoiko-group"
COMMERCIAL = ("COMMERCIAL_OPERATIONS", "COMMERCIAL_APPROVER", "FINANCE_CONTROLLER", "PARTNER_MANAGER",
              "COMMERCIAL_AUDITOR")


@pytest.fixture
def db(client):
    """A session on the isolated test database, rolled back afterwards."""
    from app.db import AdminSession
    s = AdminSession()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


def _actor(db, name, *, tenant=None, status="ACTIVE", roles=()):
    from app.iam import provision_roles
    from app.models import Actor
    a = Actor(actor_id=f"ph-{name}-{uuid.uuid4().hex[:8]}", tenant_id=tenant, actor_type="HUMAN",
              display_name=f"Provisioning probe {name}", roles=[], status=status)
    db.add(a)
    db.flush()
    if roles:
        provision_roles(db, a, list(roles), source="TEST", reason="hardening test setup")
    return a


def _state(db, actor_id) -> tuple:
    """Everything provision_roles writes for `actor_id`, and the record sequence it draws from."""
    from app.models import AuditEvent, RecordSequence, RoleAssignment, RoleAssignmentEvent
    count = lambda model, *where: db.execute(select(func.count()).select_from(model).where(*where)).scalar()  # noqa: E731
    return (count(RoleAssignment, RoleAssignment.principal_id == actor_id),
            count(RoleAssignmentEvent, RoleAssignmentEvent.principal_id == actor_id),
            count(AuditEvent, AuditEvent.action == "role.assigned", AuditEvent.reason.contains(actor_id)),
            tuple(db.execute(select(RecordSequence.cell_id, RecordSequence.current_seq)
                             .order_by(RecordSequence.cell_id)).all()))


def _refused(db, actor, roles, match):
    from app.iam import ProvisioningRefused, provision_roles
    before = _state(db, actor.actor_id)
    with pytest.raises(ProvisioningRefused, match=match):
        provision_roles(db, actor, list(roles), source="TEST", reason="hardening probe")
    assert not db.new, "a refused request left pending writes"
    assert _state(db, actor.actor_id) == before, "a refused request wrote something"


# ------------------------------------------------------------------------------------------------ the three safeguards
def test_an_organisation_user_is_never_provisioned_a_commercial_role(db):
    user = _actor(db, "org", tenant=TENANT, roles=["CONTROL_OWNER"])
    for role in COMMERCIAL:
        _refused(db, user, [role], "for Zoiko staff accounts only")
    # refused whole: an organisation role in the same request is not written either
    _refused(db, user, ["CCO", "COMMERCIAL_APPROVER"], "for Zoiko staff accounts only")
    # a new organisation user (no role yet), as an appointment would create it
    _refused(db, _actor(db, "org-new", tenant=TENANT), ["FINANCE_CONTROLLER"], "for Zoiko staff accounts only")


def test_a_deactivated_account_is_never_provisioned_a_commercial_role(db):
    staff = _actor(db, "staff-off", status="DEACTIVATED")
    for role in COMMERCIAL:
        _refused(db, staff, [role], "it is DEACTIVATED, not ACTIVE")
    # the same account once ACTIVE again is accepted (the status is read at provisioning time)
    staff.status = "ACTIVE"
    db.flush()
    from app.iam import provision_roles
    assert [a.role_code for a in provision_roles(db, staff, ["COMMERCIAL_AUDITOR"], source="TEST", reason="ok")] == [
        "COMMERCIAL_AUDITOR"]


def test_staff_role_families_are_never_mixed_on_one_account(db):
    from app.iam import close_assignment, provision_roles
    # in one request
    _refused(db, _actor(db, "mix-one"), ["COMMERCIAL_OPERATIONS", "CONTENT_ANALYST"], "never mixed")
    # a commercial role for an account holding another family's role, and the reverse
    for held, requested in ((["SUPER_ADMIN"], ["FINANCE_CONTROLLER"]),
                            (["CONTENT_ANALYST"], ["COMMERCIAL_APPROVER"]),
                            (["CONNECTOR_CERTIFICATION_MANAGER"], ["PARTNER_MANAGER"]),
                            (["PARTNER_MANAGER"], ["CONTENT_ANALYST"]),
                            (["COMMERCIAL_AUDITOR"], ["SUPER_ADMIN"])):
        _refused(db, _actor(db, "mix", roles=held), requested, "never mixed")
    # one family is fine: further commercial roles for a commercial account
    staff = _actor(db, "same-family", roles=["COMMERCIAL_OPERATIONS"])
    assert [a.role_code for a in provision_roles(db, staff, ["COMMERCIAL_AUDITOR"], source="TEST", reason="ok")] == [
        "COMMERCIAL_AUDITOR"]
    # only roles in force count: once the commercial role is revoked (close_assignment), another family may follow
    former = _actor(db, "former", roles=["PARTNER_MANAGER"])
    closer = _actor(db, "closer")
    from app.iam import active_assignments
    for a in active_assignments(db, former):
        close_assignment(db, a, actor=closer, reason="hardening test", authority=[])
    db.flush()
    assert [a.role_code for a in provision_roles(db, former, ["CONTENT_ANALYST"], source="TEST", reason="ok")] == [
        "CONTENT_ANALYST"]


# ------------------------------------------------------------------------------------------- unchanged behaviour
def test_valid_provisioning_is_unchanged(db):
    from app.iam import AUTHZ_POLICY_VERSION, provision_roles
    from app.models import AuditEvent, RoleAssignmentEvent
    cases = [  # (tenant, roles) as the bootstrap, appointment, seed and test principals provision them
        (TENANT, ["TENANT_OWNER"]),                         # Organisation Admin appointment (SA5)
        (TENANT, ["CCO", "CONTROL_OWNER"]),                 # seed / test organisation people
        (None, ["SUPER_ADMIN"]),                            # one-time bootstrap
        (None, ["CONTENT_ANALYST", "ENCODING_ENGINEER"]),    # content staff
        (None, ["CONNECTOR_CERTIFICATION_MANAGER"]),        # connector certification staff
        (None, ["COMMERCIAL_OPERATIONS", "COMMERCIAL_APPROVER"]),  # an ACTIVE commercial staff account
    ]
    for tenant, roles in cases:
        actor = _actor(db, "valid", tenant=tenant)
        out = provision_roles(db, actor, roles, source="TEST", reason="unchanged behaviour")
        scope = "TENANT" if tenant else "PLATFORM"
        assert [(a.role_code, a.tenant_id, a.scope_type, a.scope_id, a.status, a.source, a.valid_to) for a in out] == [
            (r, tenant, scope, tenant, "ACTIVE", "TEST", None) for r in roles], roles
        events = db.execute(select(RoleAssignmentEvent).where(RoleAssignmentEvent.principal_id == actor.actor_id)
                            .order_by(RoleAssignmentEvent.record_seq)).scalars().all()
        assert [(e.event_type, e.role_code, e.policy_version) for e in events] == [
            ("ASSIGNED", r, AUTHZ_POLICY_VERSION) for r in roles]
        audits = db.execute(select(AuditEvent.new_state).where(AuditEvent.action == "role.assigned",
                                                               AuditEvent.reason.contains(actor.actor_id))).scalars()
        assert sorted(audits) == sorted(f"{r}@{scope}" for r in roles)
        assert actor.roles == sorted(roles)  # the org_actor.roles cache
