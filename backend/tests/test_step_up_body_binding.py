"""Security review D2: a platform write's WebAuthn confirmation is bound to the exact request body.

POST /auth/step-up/action-options takes the action, its target and the exact text of the request body. The challenge it
issues is 32 random bytes followed by the SHA-256 digest of that body, so the security key signs the digest; the route
guard reads the raw body it received and accepts the confirmation only if its digest is the one signed
(app/step_up.py consume_action_proof, BODY_MISMATCH). The answer also says what the person is about to confirm (the
action in words, its target, and the values in the body), which the browser shows before asking for the key.

Each case below confirms one body and sends another for the same action, target and session: an organisation review
decision, an organisation status, an appointment's details, an organisation's creation, a byte-for-byte variant. Each is
refused (403 STEP_UP_FAILED), changes nothing, records BODY_MISMATCH, and spends the challenge.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets

import pytest
from sqlalchemy import func, select

from platform_helpers import action_options, body_text, enrolment_link_token, organisation, post, proof, super_admin
from test_platform_admin_security import _pending, _step_up_failures

ORGS = "/api/platform/organisations"


@pytest.fixture(scope="module")
def root(client):
    return super_admin(client)


def _addr() -> str:
    return f"bound.{secrets.token_hex(4)}@body-binding.example"


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _refused_as_mismatch(r, root) -> None:
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED"), r.text
    assert "different values" in r.json()["detail"]["message"]
    assert _step_up_failures(root["id"])[-1] == "BODY_MISMATCH"


def _tenant(tenant_id: str):
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        t = db.get(Tenant, tenant_id)
        return (t.status, t.legal_name)


def _appointments(tenant_id: str) -> int:
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AdminAppointment)
                          .where(AdminAppointment.tenant_id == tenant_id)).scalar_one()


def _organisations_named(name: str) -> int:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Tenant).where(Tenant.legal_name == name)).scalar_one()


def _accounts(email: str) -> int:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Actor)
                          .where(func.lower(Actor.email) == email.lower())).scalar_one()


# ============================================================================================ the challenge itself
def test_the_challenge_carries_the_digest_of_the_exact_body_and_says_what_is_confirmed(client, root):
    org = organisation(client, root)
    text = body_text(client, {"status": "SUSPENDED", "reason": "Unpaid invoices"})
    o = action_options(client, root, "organisation.status", org["tenant_id"], text)
    assert o.status_code == 200, o.text
    o = o.json()
    raw = _b64decode(o["public_key"]["challenge"])
    digest = hashlib.sha256(text.encode()).digest()
    assert len(raw) == 64 and raw[32:] == digest, "32 random bytes, then the body's SHA-256: the key signs the digest"
    assert o["body_sha256"] == digest.hex()
    assert (o["action"], o["subject_id"], o["label"]) == ("organisation.status", org["tenant_id"],
                                                          "Change an organisation's status")
    assert o["target"] == {"kind": "Organisation", "id": org["tenant_id"]}
    assert o["values"] == [{"label": "New status", "value": "SUSPENDED"}]
    # two challenges for the same body differ (the random half), and are each single-use (expiry: 120 s)
    o2 = action_options(client, root, "organisation.status", org["tenant_id"], text).json()
    assert o2["public_key"]["challenge"] != o["public_key"]["challenge"] and o2["body_sha256"] == o["body_sha256"]
    assert o2["public_key"]["timeout"] == 120_000


def test_every_confirmed_action_shows_its_label_and_the_values_it_confirms(client, root):
    from app.security import STEP_UP_ACTIONS, STEP_UP_DISPLAY
    assert set(STEP_UP_DISPLAY) == set(STEP_UP_ACTIONS) and len(STEP_UP_ACTIONS) == 11  # T4-11: recovery_request.reject
    for action, (label, shows) in STEP_UP_DISPLAY.items():
        assert label and label[0].isupper(), action
        assert all(name and path for name, path in shows), action
    org = organisation(client, root)
    creation = {"legal_name": "Shown Ltd", "entity": {"legal_name": "Shown Holdings Ltd", "country": "GB",
                                                      "registration_ref": "SC123"},
                "admin": {"display_name": "Sam Shown", "email": "sam@shown.example"}}
    cases = [
        ("organisation.create", None, creation,
         [("Legal name", "Shown Ltd"), ("Legal entity", "Shown Holdings Ltd"), ("Country", "GB"),
          ("Registration reference", "SC123"), ("Organisation Admin", "Sam Shown"),
          ("Organisation Admin email", "sam@shown.example")]),
        ("organisation.edit", org["tenant_id"], {"legal_name": "New Name Ltd"}, [("New legal name", "New Name Ltd")]),
        ("organisation.review", org["tenant_id"], {"decision": "REJECT", "reason": "Not a business"},
         [("Decision", "REJECT"), ("Reason", "Not a business")]),
        ("organisation.appoint_admin", org["tenant_id"], {"display_name": "Ann", "email": "ann@shown.example"},
         [("Name", "Ann"), ("Email", "ann@shown.example")]),
        ("principal.deactivate", org["admins"][0]["id"], {"reason": "Left"}, [("Reason", "Left")]),
    ]
    for action, subject, body, shown in cases:
        o = action_options(client, root, action, subject, body_text(client, body))
        assert o.status_code == 200, o.text
        assert o.json()["label"] == STEP_UP_DISPLAY[action][0]
        assert [(v["label"], v["value"]) for v in o.json()["values"]] == shown, action
    # a body that is not a JSON object shows no values (the route refuses it); a field not given is left out
    assert action_options(client, root, "organisation.edit", org["tenant_id"], "not json").json()["values"] == []
    o = action_options(client, root, "organisation.create", None, body_text(client, {"legal_name": "Only Ltd"}))
    assert o.json()["values"] == [{"label": "Legal name", "value": "Only Ltd"}]


def test_action_options_refuse_a_body_too_large_or_missing(client, root):
    org = organisation(client, root)
    r = action_options(client, root, "organisation.edit", org["tenant_id"], "x" * 16_385)
    assert r.status_code == 422
    r = client.post("/api/auth/step-up/action-options", headers=root["headers"],
                    json={"action": "organisation.edit", "subject_id": org["tenant_id"]})
    assert r.status_code == 422, "the body the confirmation is for must be named"


# ============================================================================================== modified bodies
def test_a_modified_body_is_refused_for_the_same_action_target_and_session(client, root):
    org = organisation(client, root)
    tid, url = org["tenant_id"], f"{ORGS}/{org['tenant_id']}"
    confirmed = {"legal_name": "Confirmed Name Ltd"}
    x = proof(client, root, "organisation.edit", tid, json=confirmed)
    r = client.patch(url, headers={**root["headers"], "X-Step-Up": x}, json={"legal_name": "Swapped Name Ltd"})
    _refused_as_mismatch(r, root)
    assert _tenant(tid)[1] == org["record"]["legal_name"]
    # the challenge is spent by the refusal: not even the body it was for gets through with it now
    r = client.patch(url, headers={**root["headers"], "X-Step-Up": x}, json=confirmed)
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED")
    assert _step_up_failures(root["id"])[-1] == "CHALLENGE_ALREADY_USED"
    # byte for byte: the same values with other spacing, or in another key order, are another body
    for variant in ('{"legal_name": "Confirmed Name Ltd"}', '{ "legal_name":"Confirmed Name Ltd" }'):
        x = proof(client, root, "organisation.edit", tid, json=confirmed)
        r = client.patch(url, headers={**root["headers"], "X-Step-Up": x, "Content-Type": "application/json"},
                         content=variant)
        _refused_as_mismatch(r, root)
    two = {"status": "SUSPENDED", "reason": "Order test"}
    x = proof(client, root, "organisation.status", tid, json=two)
    r = client.post(f"{url}/status", headers={**root["headers"], "X-Step-Up": x, "Content-Type": "application/json"},
                    content=json.dumps({"reason": "Order test", "status": "SUSPENDED"}, separators=(",", ":")))
    _refused_as_mismatch(r, root)
    assert _tenant(tid) == ("ACTIVE", org["record"]["legal_name"])
    # the exact body confirmed is accepted, and recorded with its digest
    x = proof(client, root, "organisation.edit", tid, json=confirmed)
    r = client.patch(url, headers={**root["headers"], "X-Step-Up": x}, json=confirmed)
    assert (r.status_code, r.json()["legal_name"]) == (200, "Confirmed Name Ltd"), r.text
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        last = db.execute(select(AuditEvent.reason).where(AuditEvent.action == "auth.step_up_action",
                                                          AuditEvent.actor_id == root["id"])
                          .order_by(AuditEvent.record_seq.desc())).scalars().first()
    digest = hashlib.sha256(body_text(client, confirmed).encode()).hexdigest()
    assert last.startswith(f"action organisation.edit on {tid}; body sha256 {digest}; credential ")


def test_a_changed_review_decision_is_refused(client, root):
    org = _pending(client, root)
    tid, url = org["tenant_id"], f"{ORGS}/{org['tenant_id']}/review"
    for confirmed, sent in (({"decision": "APPROVE", "reason": "KYC passed"},
                             {"decision": "REJECT", "reason": "KYC passed"}),
                            ({"decision": "REJECT", "reason": "Not a business"},
                             {"decision": "APPROVE", "reason": "Not a business"}),
                            ({"decision": "APPROVE", "reason": "KYC passed"},
                             {"decision": "APPROVE", "reason": "KYC passed after a call"})):
        x = proof(client, root, "organisation.review", tid, json=confirmed)
        _refused_as_mismatch(client.post(url, headers={**root["headers"], "X-Step-Up": x}, json=sent), root)
        assert _tenant(tid)[0] == "PENDING_REVIEW"
    r = post(client, root, url, json={"decision": "APPROVE", "reason": "KYC passed"})
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE"), r.text


def test_a_changed_appointment_decision_or_reason_is_refused(client, root):
    from platform_helpers import second_super_admin
    org = organisation(client, root)
    email = _addr()
    r = post(client, root, f"{ORGS}/{org['tenant_id']}/admins", json={"display_name": "Ann Request", "email": email})
    assert r.status_code == 202, r.text
    appt = r.json()["appointment"]["appointment_id"]
    base = f"{ORGS}/{org['tenant_id']}/admin-appointments/{appt}"
    approver = second_super_admin(client)
    # a reason other than the one confirmed
    x = proof(client, approver, "organisation.approve_admin_appointment", appt, json={"reason": "Checked by phone"})
    r = client.post(f"{base}/approve", headers={**approver["headers"], "X-Step-Up": x},
                    json={"reason": "Checked by email"})
    _refused_as_mismatch(r, approver)
    # a confirmation to approve does not reject, and one to reject does not approve, with the same body
    x = proof(client, approver, "organisation.approve_admin_appointment", appt, json={"reason": "Checked by phone"})
    r = client.post(f"{base}/reject", headers={**approver["headers"], "X-Step-Up": x}, json={"reason": "Checked by phone"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "STEP_UP_FAILED")
    assert _step_up_failures(approver["id"])[-1] == "WRONG_ACTION"
    assert _accounts(email) == 0 and enrolment_link_token(email) is None
    r = post(client, approver, f"{base}/approve", json={"reason": "Checked by phone"})
    assert (r.status_code, r.json()["appointment"]["status"]) == (200, "APPROVED"), r.text


def test_a_changed_organisation_status_is_refused(client, root):
    org = organisation(client, root)
    tid, url = org["tenant_id"], f"{ORGS}/{org['tenant_id']}/status"
    email = org["admins"][0]["email"]
    token = client.post("/api/auth/login", json={"email": email, "password": org["admins"][0]["pw"]}).json()["token"]
    # a harmless confirmation (the status it already has) is not a suspension
    x = proof(client, root, "organisation.status", tid, json={"status": "ACTIVE", "reason": "No change"})
    r = client.post(url, headers={**root["headers"], "X-Step-Up": x}, json={"status": "SUSPENDED", "reason": "No change"})
    _refused_as_mismatch(r, root)
    assert _tenant(tid)[0] == "ACTIVE"
    assert client.get("/api/auth/session", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    # nor is a suspension confirmed with one reason sent with another
    x = proof(client, root, "organisation.status", tid, json={"status": "SUSPENDED", "reason": "Unpaid invoices"})
    r = client.post(url, headers={**root["headers"], "X-Step-Up": x}, json={"status": "SUSPENDED", "reason": "Fraud"})
    _refused_as_mismatch(r, root)
    assert _tenant(tid)[0] == "ACTIVE"
    r = post(client, root, url, json={"status": "SUSPENDED", "reason": "Unpaid invoices"})
    assert (r.status_code, r.json()["status"]) == (200, "SUSPENDED"), r.text


def test_changed_appointment_details_are_refused(client, root):
    org = organisation(client, root)
    tid, url = org["tenant_id"], f"{ORGS}/{org['tenant_id']}/admins"
    confirmed_email, other_email = _addr(), _addr()
    confirmed = {"display_name": "Ann Appointee", "email": confirmed_email}
    for sent in ({"display_name": "Ann Appointee", "email": other_email},  # another address
                 {"display_name": "Someone Else", "email": confirmed_email},  # another name
                 {"display_name": "Ann Appointee", "email": confirmed_email.upper()}):  # the address, written otherwise
        x = proof(client, root, "organisation.appoint_admin", tid, json=confirmed)
        _refused_as_mismatch(client.post(url, headers={**root["headers"], "X-Step-Up": x}, json=sent), root)
    assert _appointments(tid) == 0 and _accounts(other_email) == 0 and _accounts(confirmed_email) == 0
    assert enrolment_link_token(other_email) is None and enrolment_link_token(confirmed_email) is None
    # the details confirmed go through (a request: the organisation already has an active admin, D1)
    x = proof(client, root, "organisation.appoint_admin", tid, json=confirmed)
    r = client.post(url, headers={**root["headers"], "X-Step-Up": x}, json=confirmed)
    assert (r.status_code, r.json()["appointment"]["email"]) == (202, confirmed_email), r.text


def test_a_changed_organisation_creation_is_refused(client, root):
    name, email = f"Bound Org {secrets.token_hex(3)}", _addr()
    confirmed = {"legal_name": name, "entity": {"legal_name": f"{name} Ltd", "country": "GB"},
                 "admin": {"display_name": "First Admin", "email": email}}
    other_email = _addr()
    variants = [
        {**confirmed, "admin": {"display_name": "First Admin", "email": other_email}},  # another first admin
        {**confirmed, "legal_name": f"{name} Two"},  # another organisation
        {**confirmed, "entity": {"legal_name": f"{name} Ltd", "country": "US"}},  # another country
    ]
    for sent in variants:
        x = proof(client, root, "organisation.create", json=confirmed)
        _refused_as_mismatch(client.post(ORGS, headers={**root["headers"], "X-Step-Up": x}, json=sent), root)
    assert _organisations_named(name) == _organisations_named(f"{name} Two") == 0
    assert _accounts(email) == _accounts(other_email) == 0 and enrolment_link_token(other_email) is None
    x = proof(client, root, "organisation.create", json=confirmed)
    r = client.post(ORGS, headers={**root["headers"], "X-Step-Up": x}, json=confirmed)
    assert r.status_code == 201, r.text
    assert _organisations_named(name) == 1 and enrolment_link_token(email)
