"""SA-04 (approved backend change request "Cross-Organisation Appointment Visibility", option A): the Organisation
Admin appointment requests still awaiting a second Super Admin's decision, in the Super Admin organisation registry.

GET /platform/organisations gives every organisation its `pending_appointments`: the requests that are PENDING and
expire after now, with exactly seven fields, every one of them (no cap), soonest expiry first and then appointment_id,
and [] for an organisation with none, whatever its status, and for a REJECTED organisation: its rejection is final and
approving its requests is refused, so none is listed, and none is decided for anyone either (pre-push audit M4).
Every organisation record the platform answers (GET /platform/organisations/{id} and every write's answer, a replayed
one included) carries the same list, built by the same function (app/routers/platform.py _pending_appointments). The
registry reads the requests inside its one documented system_scope block and stays one platform audit record; a record
reads them in the organisation's own scope.
Appointment instants (pending, history and a write's `appointment`) are UTC instants with "Z" (SA-04 review).
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text

from conftest import H
from platform_helpers import bearer, organisation, patch, post, second_super_admin, sign_in, super_admin
from test_authorization import denials

ORGS = "/api/platform/organisations"
FIELDS = ("appointment_id", "display_name", "email", "status", "requested_by", "requested_at", "expires_at")
REGISTRY_FIELDS = {"tenant_id", "legal_name", "status", "contracting_region", "isolation_tier", "created_at",
                   "entities", "cells", "admins", "profile", "pending_appointments"}
# ZA-API-001 §03 canonical instant, as tests/test_utc_instant_serialization.py checks it.
CANONICAL = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
INSTANTS = ("requested_at", "expires_at", "decided_at")
ZONE = "Asia/Kolkata"  # a non-UTC session TimeZone (+05:30)


@pytest.fixture(scope="module")
def root(client):
    return super_admin(client)


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


@pytest.fixture
def non_utc_session(client):
    """PostgreSQL: every request transaction of the test runs under ZONE (SET LOCAL, reverted when the transaction
    ends), so the driver hands instants back at +05:30, as in tests/test_utc_instant_serialization.py. Yields the zones
    the requests really ran in. SQLite: nothing to do (its driver hands back naive values)."""
    from sqlalchemy import event
    from app.db import IS_POSTGRES, SessionLocal
    seen: list[str] = []
    if not IS_POSTGRES:
        yield seen
        return

    def _set_zone(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL TIME ZONE '{ZONE}'")
        seen.append(connection.exec_driver_sql("SHOW TimeZone").scalar())
    event.listen(SessionLocal, "after_begin", _set_zone)
    try:
        yield seen
    finally:
        event.remove(SessionLocal, "after_begin", _set_zone)


def _addr(tag: str = "") -> str:
    return f"pending.{tag}{secrets.token_hex(4)}@sa04.example"


def _org(client, root, *, admins: int = 1) -> dict:
    """A fresh ACTIVE organisation (platform_helpers.organisation) whose legal name holds a unique search token `q`."""
    q = f"sa04-{secrets.token_hex(5)}"
    org = organisation(client, root, admins=admins, legal_name=f"Pending Probe {q} Ltd")
    org["q"] = q
    return org


def _request(client, who, tenant_id: str, email: str | None = None, name: str = "Proposed Admin", **kw) -> dict:
    """Ask to appoint an Organisation Admin to an organisation that already has an active one: the 202 answer."""
    r = post(client, who, f"{ORGS}/{tenant_id}/admins", json={"display_name": name, "email": email or _addr()}, **kw)
    assert r.status_code == 202, r.text
    assert r.json()["appointment"]["status"] == "PENDING"
    return r.json()


def _decide(client, tenant_id: str, appointment_id: str, decision: str):
    """The second, independent Super Admin approves or rejects a request."""
    return post(client, second_super_admin(client),
                f"{ORGS}/{tenant_id}/admin-appointments/{appointment_id}/{decision}",
                json={"reason": "Confirmed with the customer by phone"})


def _registry(client, who, **params) -> dict[str, dict]:
    r = client.get(ORGS, headers=who["headers"], params=params)
    assert r.status_code == 200, r.text
    return {o["tenant_id"]: o for o in r.json()}


def _ids(entries: list[dict]) -> list[str]:
    return [p["appointment_id"] for p in entries]


def _at(value: str) -> datetime:
    """An API timestamp as an instant in UTC, whichever offset notation the JSON used."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _facts(entries: list[dict]) -> list[tuple]:
    """What each listed request says, timestamps as instants: comparable between a write's answer (its new rows as the
    request built them) and a later read (as the database returns them). Checks the exact seven fields."""
    for p in entries:
        assert set(p) == set(FIELDS) and p["status"] == "PENDING", p
    return [tuple(_at(p[f]) if f.endswith("_at") else p[f] for f in FIELDS) for p in entries]


def _matches_history(record: dict) -> None:
    """Each pending request is shown exactly as the same record's `admin_appointments` entry (its 20 most recent
    requests) shows it: the same names and the same value formats."""
    history = {a["appointment_id"]: a for a in record["admin_appointments"]}
    for p in record["pending_appointments"]:
        if p["appointment_id"] in history:
            assert {f: history[p["appointment_id"]][f] for f in FIELDS} == p


def _consistent(client, who, org: dict, answer: dict) -> list[str]:
    """A write's answer lists the same pending requests as the registry and the organisation's record list now, and
    those two (both read afresh) agree exactly. Returns the listed appointment IDs."""
    tid = org["tenant_id"]
    listed = _registry(client, who, q=org["q"])[tid]["pending_appointments"]
    record = client.get(f"{ORGS}/{tid}", headers=who["headers"])
    assert record.status_code == 200, record.text
    assert record.json()["pending_appointments"] == listed
    _facts(listed)
    # character for character: instants are written as UTC with "Z" however each row was obtained (SA-04 review)
    assert answer["pending_appointments"] == listed
    _matches_history(answer)
    _matches_history(record.json())
    return _ids(listed)


def _set_times(appointment_id: str, *, expires_at: datetime, requested_at: datetime | None = None) -> None:
    """Move a request's clock (test setup only, as test_platform_admin_security does)."""
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        row = db.get(AdminAppointment, appointment_id)
        if requested_at is not None:
            row.requested_at = requested_at
        row.expires_at = expires_at
        db.commit()


def _awaiting_review(tenant_id: str) -> None:
    """Put an organisation where a self-registration leaves it (test setup only, as in test_platform_admin_security)."""
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        db.get(Tenant, tenant_id).status = "PENDING_REVIEW"
        db.commit()


def _audit(action: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [(e.actor_id, e.tenant_id, e.object_id, e.reason) for e in db.execute(
            select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.record_seq)).scalars()]


def _organisation_audit_rows() -> int:
    """How many audit records belong to some organisation (tenant_id set), across every organisation."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent)
                          .where(AuditEvent.tenant_id.is_not(None))).scalar_one()


# ================================================================================================== who may read them
def test_only_a_key_confirmed_super_admin_reads_pending_requests(client, root):
    org, other = _org(client, root), _org(client, root)
    tid = org["tenant_id"]
    asked = _request(client, root, tid)["appointment"]
    assert _ids(_registry(client, root, q=org["q"])[tid]["pending_appointments"]) == [asked["appointment_id"]]
    owner = org["admins"][0]
    token = client.post("/api/auth/login", json={"email": owner["email"], "password": owner["pw"]}).json()["token"]
    # an Organisation Admin (its own and another organisation), organisation people, platform staff, services, agents
    for headers in (bearer(token), H("actor-cco"), H("actor-admin"), H("actor-content-analyst"), H("actor-svc"),
                    H("actor-agent")):
        for path in (ORGS, f"{ORGS}/{tid}", f"{ORGS}/{other['tenant_id']}"):
            r = client.get(path, headers=headers)
            assert r.status_code == 403, (headers, path, r.text)
            assert asked["appointment_id"] not in r.text and asked["email"] not in r.text
    # each refusal is one audited decision, as before
    for actor in ("actor-cco", "actor-admin", "actor-content-analyst"):
        before = denials(actor)
        assert client.get(ORGS, headers=H(actor)).status_code == 403
        assert denials(actor) - before == 1, actor
    # a Super Admin whose sign-in is not yet confirmed with its key reads nothing either
    unconfirmed = super_admin(client, confirm=False)
    sign_in(client, unconfirmed)
    for path in (ORGS, f"{ORGS}/{tid}"):
        r = client.get(path, headers=unconfirmed["headers"])
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "MFA_REQUIRED"), path
        assert asked["appointment_id"] not in r.text


# ====================================================================================================== the list
def test_each_organisation_lists_only_its_own_pending_requests_soonest_expiry_first(client, root):
    a, b, c = _org(client, root), _org(client, root), _org(client, root)
    a1, a2, a3 = (_request(client, root, a["tenant_id"])["appointment"] for _ in range(3))
    b1 = _request(client, root, b["tenant_id"], name="Another Proposed Admin")["appointment"]
    # a1 expires last; a2 and a3 expire at the same instant, so appointment_id orders them
    now = datetime.now(timezone.utc)
    _set_times(a1["appointment_id"], expires_at=now + timedelta(hours=60))
    for x in (a2, a3):
        _set_times(x["appointment_id"], expires_at=now + timedelta(hours=10))
    everything = _registry(client, root)
    assert all(isinstance(o["pending_appointments"], list) for o in everything.values())  # always there, never null
    assert all(set(o) == REGISTRY_FIELDS for o in everything.values())
    assert _ids(everything[a["tenant_id"]]["pending_appointments"]) == (
        sorted([a2["appointment_id"], a3["appointment_id"]]) + [a1["appointment_id"]])
    assert _ids(everything[b["tenant_id"]]["pending_appointments"]) == [b1["appointment_id"]]
    assert everything[c["tenant_id"]]["pending_appointments"] == []  # none: an empty array
    # exactly the seven fields, saying what the request said
    [shown] = everything[b["tenant_id"]]["pending_appointments"]
    assert set(shown) == set(FIELDS)
    assert (shown["status"], shown["email"], shown["display_name"], shown["requested_by"]) == (
        "PENDING", b1["email"], "Another Proposed Admin", root["id"])
    assert (_at(shown["requested_at"]), _at(shown["expires_at"])) == (_at(b1["requested_at"]), _at(b1["expires_at"]))
    for leaked in ("requested_session_id", "decided_by", "decided_at", "decided_session_id", "decision_reason",
                   "actor_id"):
        assert all(leaked not in p for o in everything.values() for p in o["pending_appointments"]), leaked
    # every request is listed under its own organisation only
    owner = {a1["appointment_id"]: a["tenant_id"], a2["appointment_id"]: a["tenant_id"],
             a3["appointment_id"]: a["tenant_id"], b1["appointment_id"]: b["tenant_id"]}
    where = [(p["appointment_id"], tid) for tid, o in everything.items() for p in o["pending_appointments"]
             if p["appointment_id"] in owner]
    assert sorted(where) == sorted(owner.items())
    # each record lists what the registry lists, as its own admin_appointments history shows each request
    for org in (a, b, c):
        record = client.get(f"{ORGS}/{org['tenant_id']}", headers=root["headers"]).json()
        assert record["pending_appointments"] == everything[org["tenant_id"]]["pending_appointments"]
        _matches_history(record)


def test_decided_and_expired_requests_are_not_pending_and_a_renewed_request_is_listed_once(client, root):
    org = _org(client, root)
    tid = org["tenant_id"]
    approved, rejected, expired, waiting = (_request(client, root, tid)["appointment"] for _ in range(4))
    r = _decide(client, tid, approved["appointment_id"], "approve")
    assert r.status_code == 200 and r.json()["appointment"]["status"] == "APPROVED", r.text
    assert approved["appointment_id"] not in _ids(r.json()["pending_appointments"])
    r = _decide(client, tid, rejected["appointment_id"], "reject")
    assert r.status_code == 200 and r.json()["appointment"]["status"] == "REJECTED", r.text
    assert rejected["appointment_id"] not in _ids(r.json()["pending_appointments"])
    now = datetime.now(timezone.utc)
    _set_times(expired["appointment_id"], requested_at=now - timedelta(hours=80), expires_at=now - timedelta(hours=8))
    assert _ids(_registry(client, root, q=org["q"])[tid]["pending_appointments"]) == [waiting["appointment_id"]]
    record = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    assert record["pending_appointments"] == _registry(client, root, q=org["q"])[tid]["pending_appointments"]
    # the history is unchanged: every request, the expired one shown as EXPIRED
    assert {a["appointment_id"]: a["status"] for a in record["admin_appointments"]} == {
        approved["appointment_id"]: "APPROVED", rejected["appointment_id"]: "REJECTED",
        expired["appointment_id"]: "EXPIRED", waiting["appointment_id"]: "PENDING"}
    # an expired request still cannot be approved (unchanged rule) and stays off the list
    r = _decide(client, tid, expired["appointment_id"], "approve")
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "APPOINTMENT_EXPIRED")
    # asking again for the same person: only the new request is listed
    renewed = _request(client, root, tid, email=expired["email"], name=expired["display_name"])
    listed = _registry(client, root, q=org["q"])[tid]["pending_appointments"]
    assert _ids(listed) == [waiting["appointment_id"], renewed["appointment"]["appointment_id"]]
    assert [p["email"] for p in listed].count(expired["email"]) == 1
    assert _ids(renewed["pending_appointments"]) == _ids(listed)


def test_more_than_twenty_pending_requests_are_all_listed(client, root):
    org = _org(client, root)
    tid = org["tenant_id"]
    made = [_request(client, root, tid)["appointment"]["appointment_id"] for _ in range(22)]
    listed = _registry(client, root, q=org["q"])[tid]["pending_appointments"]
    assert len(listed) == 22 and set(_ids(listed)) == set(made)
    order = [(_at(p["expires_at"]), p["appointment_id"]) for p in listed]
    assert order == sorted(order)
    record = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    assert record["pending_appointments"] == listed
    assert len(record["admin_appointments"]) == 20  # the history keeps its 20 most recent requests (unchanged)


def test_a_request_is_pending_until_the_instant_it_expires(client, root):
    """The shared function, at the boundary _decidable_appointment uses: listed before expires_at, not at it."""
    from app.db import AdminSession
    from app.models import AdminAppointment
    from app.platform import ensure_utc
    from app.routers.platform import _pending_appointments
    org = _org(client, root)
    tid = org["tenant_id"]
    asked = _request(client, root, tid)["appointment"]["appointment_id"]
    with AdminSession() as db:
        expires = ensure_utc(db.get(AdminAppointment, asked).expires_at)
        assert _ids(_pending_appointments(db, [tid], expires - timedelta(microseconds=1))[tid]) == [asked]
        assert _pending_appointments(db, [tid], expires) == {tid: []}
        assert _pending_appointments(db, [], expires) == {}


def test_appointment_instants_are_utc_with_z_wherever_they_appear(client, root, non_utc_session):
    """SA-04 review: `pending_appointments`, `admin_appointments` and a write's `appointment` write each instant as the
    UTC instant with "Z" (ZA-API-001 §03), the same text for a request built in the answering request and one read
    back under a non-UTC PostgreSQL session TimeZone, and the instant the database holds."""
    from app.db import IS_POSTGRES, AdminSession
    from app.models import AdminAppointment
    from app.platform import ensure_utc
    org = _org(client, root)
    tid = org["tenant_id"]
    made = _request(client, root, tid)  # its new request is built in this very request
    approve, reject = (_request(client, root, tid)["appointment"]["appointment_id"] for _ in range(2))
    approved = _decide(client, tid, approve, "approve")
    rejected = _decide(client, tid, reject, "reject")
    assert approved.status_code == rejected.status_code == 200, (approved.text, rejected.text)
    record = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    listed = _registry(client, root, q=org["q"])[tid]
    answers = (made, approved.json(), rejected.json(), record, listed)
    shown: dict[tuple[str, str], set[str]] = {}
    for answer in answers:
        entries = [*answer["pending_appointments"], *answer.get("admin_appointments", []),
                   *([answer["appointment"]] if "appointment" in answer else [])]
        for e in entries:
            for f in INSTANTS:
                if f in e and e[f] is not None:
                    assert CANONICAL.match(e[f]), (f, e[f])
                    shown.setdefault((e["appointment_id"], f), set()).add(e[f])
    # every appearance of an instant is the same text
    assert all(len(texts) == 1 for texts in shown.values()), shown
    # ... and names the instant the database holds
    with AdminSession() as db:
        for (appointment_id, f), (value,) in shown.items():
            assert _at(value) == ensure_utc(getattr(db.get(AdminAppointment, appointment_id), f)), (appointment_id, f)
    assert {f for (_, f) in shown} == set(INSTANTS)  # decided_at included (approval and rejection)
    if IS_POSTGRES:
        assert non_utc_session and set(non_utc_session) == {ZONE}  # the requests really ran at +05:30


# ===================================================================================== every organisation record
def test_every_organisation_record_carries_the_same_pending_requests(client, root):
    """Creation, request (and its replay), rename (and its replay), status changes, an admin deactivated, reactivated
    and removed, approval, rejection, an immediate appointment and both review decisions: each answer lists exactly
    what the registry and the organisation's record list at that moment."""
    from app.engines.platform_retry import REPLAY_HEADER
    a = _org(client, root, admins=2)
    tid = a["tenant_id"]
    assert a["record"]["pending_appointments"] == []  # the second admin's approval answered with nothing pending
    created = _org(client, root)
    assert created["record"]["pending_appointments"] == [] and "admin_enrolment" in created["record"]
    assert _consistent(client, root, created, created["record"]) == []

    # a request (202), and a retry of it with the same Idempotency-Key: replayed, not asked twice
    key, body = secrets.token_hex(16), {"display_name": "Proposed Admin", "email": _addr("replayed.")}
    first = post(client, root, f"{ORGS}/{tid}/admins", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 202, first.text
    p1 = first.json()["appointment"]["appointment_id"]
    assert _consistent(client, root, a, first.json()) == [p1]
    again = post(client, root, f"{ORGS}/{tid}/admins", json=body, headers={"Idempotency-Key": key})
    assert (again.status_code, again.headers.get(REPLAY_HEADER)) == (202, "true"), again.text
    assert "appointment" not in again.json()
    assert _consistent(client, root, a, again.json()) == [p1]
    p2 = _request(client, root, tid)["appointment"]["appointment_id"]

    # rename, and its replay
    key, body = secrets.token_hex(16), {"legal_name": f"Pending Probe {a['q']} Renamed Ltd"}
    renamed = patch(client, root, f"{ORGS}/{tid}", json=body, headers={"Idempotency-Key": key})
    assert renamed.status_code == 200 and renamed.json()["legal_name"] == body["legal_name"], renamed.text
    assert _consistent(client, root, a, renamed.json()) == [p1, p2]
    again = patch(client, root, f"{ORGS}/{tid}", json=body, headers={"Idempotency-Key": key})
    assert (again.status_code, again.headers.get(REPLAY_HEADER)) == (200, "true"), again.text
    assert _consistent(client, root, a, again.json()) == [p1, p2]

    # status changes
    for status in ("SUSPENDED", "ACTIVE"):
        r = post(client, root, f"{ORGS}/{tid}/status", json={"status": status, "reason": "SA-04 probe"})
        assert r.status_code == 200 and r.json()["status"] == status, r.text
        assert _consistent(client, root, a, r.json()) == [p1, p2]

    # an Organisation Admin deactivated, reactivated and removed
    other = a["admins"][1]["id"]
    for action in ("deactivate", "reactivate"):
        r = post(client, root, f"/api/platform/principals/{other}/{action}", json={"reason": "SA-04 probe"})
        assert r.status_code == 200, r.text
        assert _consistent(client, root, a, r.json()) == [p1, p2]
    r = post(client, root, f"{ORGS}/{tid}/admins/{other}/revoke", json={"reason": "SA-04 probe"})
    assert r.status_code == 200 and r.json()["revocation"]["principal_id"] == other, r.text
    assert _consistent(client, root, a, r.json()) == [p1, p2]

    # each decision takes its request off the list in its own answer
    r = _decide(client, tid, p1, "approve")
    assert r.status_code == 200 and r.json()["appointment"]["status"] == "APPROVED", r.text
    assert _consistent(client, root, a, r.json()) == [p2]
    r = _decide(client, tid, p2, "reject")
    assert r.status_code == 200 and r.json()["appointment"]["status"] == "REJECTED", r.text
    assert _consistent(client, root, a, r.json()) == []

    # with no active Organisation Admin left, an appointment takes effect at once (201); a request still waits
    b = _org(client, root)
    waiting = _request(client, root, b["tenant_id"])["appointment"]["appointment_id"]
    r = post(client, root, f"{ORGS}/{b['tenant_id']}/status", json={"status": "SUSPENDED", "reason": "SA-04 probe"})
    assert r.status_code == 200, r.text
    assert _consistent(client, root, b, r.json()) == [waiting]
    r = post(client, root, f"/api/platform/principals/{b['admins'][0]['id']}/deactivate",
             json={"reason": "Left the company"})
    assert r.status_code == 200, r.text
    assert _consistent(client, root, b, r.json()) == [waiting]
    r = post(client, root, f"{ORGS}/{b['tenant_id']}/admins",
             json={"display_name": "Replacement Admin", "email": _addr("replacement.")})
    assert r.status_code == 201 and "admin_enrolment" in r.json(), r.text
    assert _consistent(client, root, b, r.json()) == [waiting]

    # a registration review: approved, the request is still listed; rejected (final: approving it is refused), it is
    # listed nowhere, in the review's own answer included (pre-push audit M4; see the test below)
    for decision, status, listed in (("APPROVE", "ACTIVE", True), ("REJECT", "REJECTED", False)):
        org = _org(client, root)
        asked = _request(client, root, org["tenant_id"])["appointment"]["appointment_id"]
        _awaiting_review(org["tenant_id"])
        r = post(client, root, f"{ORGS}/{org['tenant_id']}/review",
                 json={"decision": decision, "reason": "KYC checked"})
        assert r.status_code == 200 and r.json()["status"] == status, r.text
        assert _consistent(client, root, org, r.json()) == ([asked] if listed else [])


# ========================================================================== a rejected organisation (pre-push audit M4)
def test_a_rejected_organisation_leaves_no_actionable_request_and_none_is_decided_for_anyone(client, root):
    """Rejecting a registration is final, and approving a request of a REJECTED organisation is refused
    (REJECTED_FINAL). So its requests are not pending anywhere a Super Admin acts from (the registry, every record, the
    review's answer), while another organisation's still are. Nothing is decided automatically: the request stays
    PENDING in the table and in the record's history, untouched, and lapses when its window closes."""
    from app.db import AdminSession
    from app.models import AdminAppointment
    from app.routers.platform import REJECTED_FINAL
    org, other = _org(client, root), _org(client, root)
    tid = org["tenant_id"]
    asked = _request(client, root, tid)["appointment"]["appointment_id"]
    kept = _request(client, root, other["tenant_id"])["appointment"]["appointment_id"]
    columns = ("status", "decided_by", "decided_at", "decided_session_id", "decision_reason", "actor_id", "expires_at")

    def row() -> dict:
        with AdminSession() as db:
            a = db.get(AdminAppointment, asked)
            return {c: getattr(a, c) for c in columns}

    _awaiting_review(tid)
    # awaiting review, it is still a request a second Super Admin may decide, so it is listed
    assert _ids(_registry(client, root, q=org["q"])[tid]["pending_appointments"]) == [asked]
    untouched = row()
    assert untouched["status"] == "PENDING" and untouched["decided_by"] is None

    r = post(client, root, f"{ORGS}/{tid}/review", json={"decision": "REJECT", "reason": "Could not verify"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED", r.text
    # listed nowhere: the review's answer, the record and the registry, unfiltered and filtered, all say []
    assert _consistent(client, root, org, r.json()) == []
    assert _registry(client, root, status="REJECTED", q=org["q"])[tid]["pending_appointments"] == []
    everything = _registry(client, root)
    assert everything[tid]["pending_appointments"] == []
    assert _ids(everything[other["tenant_id"]]["pending_appointments"]) == [kept]  # another organisation's: unchanged
    # not decided for anyone: still PENDING in the record's history and in the table, exactly as it was
    record = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    history = {a["appointment_id"]: a for a in record["admin_appointments"]}
    kept_open = history[asked]
    assert (kept_open["status"], kept_open["decided_by"], kept_open["actor_id"]) == ("PENDING", None, None)
    assert row() == untouched
    # and nobody can be appointed by it: the second Super Admin's approval is refused as final, no account is created
    admins = [a["actor_id"] for a in record["admins"]]
    r = _decide(client, tid, asked, "approve")
    assert (r.status_code, r.json()["detail"]) == (409, REJECTED_FINAL), r.text
    assert row() == untouched
    after = client.get(f"{ORGS}/{tid}", headers=root["headers"]).json()
    assert [a["actor_id"] for a in after["admins"]] == admins and after["pending_appointments"] == []


# ================================================================================================= audit and filters
def test_the_registry_read_stays_one_platform_record_and_writes_nothing_under_any_organisation(client, root):
    from app.db import CELL_ID
    org = _org(client, root)
    tid = org["tenant_id"]
    _request(client, root, tid)
    reads, rows = len(_audit("platform.organisation_registry_read")), _organisation_audit_rows()
    listed = client.get(ORGS, headers=root["headers"])
    assert listed.status_code == 200
    assert len({o["tenant_id"]: o for o in listed.json()}[tid]["pending_appointments"]) == 1
    after = _audit("platform.organisation_registry_read")
    assert len(after) == reads + 1
    # one platform record (no organisation), its reason in the unchanged format
    assert after[-1] == (root["id"], None, CELL_ID, f"{len(listed.json())} organisation(s) listed")
    assert _organisation_audit_rows() == rows  # no organisation audit entry, for this or any other organisation
    filtered = client.get(ORGS, headers=root["headers"], params={"status": "ACTIVE", "q": org["q"]})
    assert [o["tenant_id"] for o in filtered.json()] == [tid] and len(filtered.json()[0]["pending_appointments"]) == 1
    assert _audit("platform.organisation_registry_read")[-1][3] == (
        "1 organisation(s) listed (filters: status=ACTIVE, name search)")
    assert _organisation_audit_rows() == rows
    # reading the record is still recorded under the organisation, as before
    assert client.get(f"{ORGS}/{tid}", headers=root["headers"]).status_code == 200
    assert _audit("platform.organisation_viewed")[-1][:3] == (root["id"], tid, tid)
    assert _organisation_audit_rows() == rows + 1


def test_status_and_name_filters_still_choose_the_organisations_listed(client, root):
    active, suspended = _org(client, root), _org(client, root)
    a = _request(client, root, active["tenant_id"])["appointment"]["appointment_id"]
    s = _request(client, root, suspended["tenant_id"])["appointment"]["appointment_id"]
    assert post(client, root, f"{ORGS}/{suspended['tenant_id']}/status",
                json={"status": "SUSPENDED", "reason": "SA-04 probe"}).status_code == 200
    by_name = _registry(client, root, q=active["q"].upper())  # case-insensitive, as before
    assert list(by_name) == [active["tenant_id"]] and _ids(by_name[active["tenant_id"]]["pending_appointments"]) == [a]
    only_suspended = _registry(client, root, status="SUSPENDED")
    assert all(o["status"] == "SUSPENDED" and set(o) == REGISTRY_FIELDS for o in only_suspended.values())
    assert suspended["tenant_id"] in only_suspended and active["tenant_id"] not in only_suspended
    assert _ids(only_suspended[suspended["tenant_id"]]["pending_appointments"]) == [s]
    assert _registry(client, root, status="SUSPENDED", q=active["q"]) == {}
    for params in ({"status": "DELETED"}, {"q": ""}, {"q": "x" * 101}):
        assert client.get(ORGS, headers=root["headers"], params=params).status_code == 422, params


# =================================================================================== PostgreSQL: org_admin_appointment
def test_pending_requests_are_read_only_in_their_own_organisations_scope_or_the_system_scope(client, root, pg):
    """Forced RLS (migration 0020): with no scope no request is visible; an organisation's scope shows only its own;
    only the signed system flag shows every organisation's. That is why the registry reads them inside its documented
    system_scope block and a record reads them in the organisation's own scope."""
    from app.db import AdminSession, SessionLocal, engine, set_tenant_scope
    from app.models import AdminAppointment
    from app.routers.platform import _pending_appointments
    from app.security import system_scope
    from conftest import stamp
    a, b = _org(client, root), _org(client, root)
    pa = _request(client, root, a["tenant_id"])["appointment"]["appointment_id"]
    pb = _request(client, root, b["tenant_id"])["appointment"]["appointment_id"]
    with AdminSession() as db:
        every = db.execute(select(func.count()).select_from(AdminAppointment)).scalar_one()
    count = text("SELECT count(*) FROM org_admin_appointment")
    ours = text("SELECT appointment_id FROM org_admin_appointment WHERE appointment_id IN (:a, :b)")
    with engine.connect() as c:
        with c.begin():  # no database context at all
            assert c.execute(count).scalar() == 0
        with c.begin():
            stamp(c, None)  # a signed context naming no organisation: a platform principal's own scope
            assert c.execute(count).scalar() == 0
        with c.begin():
            stamp(c, a["tenant_id"])
            assert c.execute(text("SELECT count(*) FROM org_admin_appointment WHERE tenant_id <> :t"),
                             {"t": a["tenant_id"]}).scalar() == 0
            assert c.execute(ours, {"a": pa, "b": pb}).scalars().all() == [pa]
        with c.begin():
            stamp(c, None, flags={"system"})
            assert c.execute(count).scalar() == every
            assert sorted(c.execute(ours, {"a": pa, "b": pb}).scalars().all()) == sorted([pa, pb])
    # the shared function, under each scope a request can hold
    now, ids = datetime.now(timezone.utc), [a["tenant_id"], b["tenant_id"]]
    with SessionLocal() as db:
        assert _pending_appointments(db, ids, now) == {a["tenant_id"]: [], b["tenant_id"]: []}
        with system_scope(db, "SA-04 test: every organisation's pending appointment requests"):
            both = _pending_appointments(db, ids, now)
        assert (_ids(both[a["tenant_id"]]), _ids(both[b["tenant_id"]])) == ([pa], [pb])
        set_tenant_scope(db, a["tenant_id"])
        own = _pending_appointments(db, ids, now)
        assert (_ids(own[a["tenant_id"]]), own[b["tenant_id"]]) == ([pa], [])
        db.rollback()
