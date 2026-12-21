"""Security review L4: an Organisation Admin cannot read any organisation's platform record, and learns nothing from trying.

GET /api/platform/organisations/{tenant_id} is a Zoiko platform function (app/routers/platform.py get_organisation,
SUPER_ADMIN_ONLY). An organisation principal is refused by app/security.py ``Ctx.check`` (PLATFORM_FUNCTION) before
anything about the requested organisation is looked up. So a TENANT_OWNER gets the same 403, with the same body, for
its own organisation, another organisation and an ID that names no organisation: the answer reveals nothing about
which organisations exist. Each refusal is recorded once as ``authorization.denied`` under the caller's own
organisation (``Ctx.deny``), and nothing else in the database changes.

Checked with the development identity header (as the route matrix in tests/test_authorization.py) and with a real
bearer session from POST /api/auth/login, the path a browser uses. Test data lives in this session's isolated
database (tests/conftest.py); backend/.env is never read.
"""
import uuid

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal
from test_authorization import db_fingerprint, denials

OWN_TENANT = "tenant-zoiko-group"  # the synthetic Customer Zero organisation
OTHER_TENANT = "tenant-l4-other"
OWNER, OWNER_EMAIL = "l4-tenant-owner", "l4.owner@test.example"
ROUTE = "GET /api/platform/organisations/{tenant_id}"
REFUSAL = {"detail": "This is a Zoiko platform function; organisation roles cannot perform it."}


@pytest.fixture(scope="module")
def owner_password(client):
    """An Organisation Admin (TENANT_OWNER) of the synthetic organisation with its own password, and a second
    organisation it does not belong to."""
    from app.auth import DEMO_PASSWORD, hash_password
    from app.db import CELL_ID, AdminSession
    from app.models import Actor, AuthCredential, Tenant
    with AdminSession() as db:
        if db.get(Tenant, OTHER_TENANT) is None:
            db.add(Tenant(tenant_id=OTHER_TENANT, legal_name="L4 Other Group", contracting_region=CELL_ID))
            db.flush()
        if db.get(Actor, OWNER) is None:
            add_principal(db, actor_id=OWNER, tenant_id=OWN_TENANT, actor_type="HUMAN", display_name="L4 Owner",
                          email=OWNER_EMAIL, roles=["TENANT_OWNER"])
        cred = db.get(AuthCredential, OWNER) or AuthCredential(actor_id=OWNER)
        cred.password_hash, cred.failed_attempts, cred.locked_until, cred.must_change = (
            hash_password(DEMO_PASSWORD), 0, None, False)
        db.merge(cred)
        db.commit()
    return DEMO_PASSWORD


def _latest_denial():
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(AuditEvent).where(AuditEvent.action == "authorization.denied",
                                                   AuditEvent.actor_id == OWNER)
                          .order_by(AuditEvent.record_seq.desc())).scalars().first()


def _audit_rows_of(tenant_id: str) -> int:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent)
                          .where(AuditEvent.tenant_id == tenant_id)).scalar()


@pytest.mark.parametrize("transport", ["dev-header", "bearer-session"])
def test_an_organisation_admin_gets_one_identical_refusal_for_any_organisation_id(client, owner_password, transport):
    from app.db import AdminSession
    from app.models import Tenant

    token = None
    if transport == "bearer-session":
        r = client.post("/api/auth/login", json={"email": OWNER_EMAIL, "password": owner_password})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
    else:
        headers = H(OWNER)
    try:
        random_id = str(uuid.uuid4())
        with AdminSession() as db:  # the three IDs really differ: two organisations exist, the random one does not
            assert db.get(Tenant, OWN_TENANT) is not None and db.get(Tenant, OTHER_TENANT) is not None
            assert db.get(Tenant, random_id) is None
        me = client.get("/api/me", headers=headers)
        assert me.status_code == 200 and me.json()["roles"] == ["TENANT_OWNER"], me.text
        access_before = {k: me.json()[k] for k in ("tenant_id", "roles", "permissions", "role_assignments")}

        before, other_trail = db_fingerprint(), _audit_rows_of(OTHER_TENANT)
        answers = []
        for tenant_id in (OWN_TENANT, OTHER_TENANT, random_id):
            refused_before = denials(OWNER)
            r = client.get(f"/api/platform/organisations/{tenant_id}", headers=headers)
            answers.append((r.status_code, r.json()))
            # exactly one refusal record per request, and the right one
            assert denials(OWNER) - refused_before == 1, tenant_id
            ev = _latest_denial()
            assert (ev.object_type, ev.object_id, ev.new_state, ev.tenant_id, ev.actor_type) == (
                "Endpoint", ROUTE, "PLATFORM_FUNCTION", OWN_TENANT, "HUMAN"), tenant_id
            assert ev.reason == REFUSAL["detail"]
            if token:
                assert token not in f"{ev.object_id} {ev.reason}"  # IAM-REQ-043: no credential in the audit trail

        # one answer for all three: same status, same body, nothing that tells the IDs apart
        assert answers == [(403, REFUSAL)] * 3, answers
        # nothing else was written: no record read or created, no role, permission or session changed
        assert db_fingerprint() == before
        assert _audit_rows_of(OTHER_TENANT) == other_trail  # the probed organisation's trail is untouched
        me = client.get("/api/me", headers=headers).json()
        assert {k: me[k] for k in access_before} == access_before
    finally:
        if token:
            client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
