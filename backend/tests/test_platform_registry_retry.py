"""SA5 BE-04: Idempotency-Key on the Super Admin's organisation registry writes (SA5 acceptance criterion 3: a retried
organisation creation does not create a second organisation).

Authority: SA5 Backend Implementation Approval (3 December 2026) item 4; decision A13 approved as recommended by the
project head on 10 December 2026 for implementation (owners' sign-off still open). engines/platform_retry.py and
migration 0022 carry the field-by-field mapping. Every write here also carries a WebAuthn confirmation of that one
action, target and exact body from a Super Admin whose sign-in was confirmed with its key (security review D2, migration
0020; tests/platform_helpers.py): the key is checked after that guard, so each attempt, a retry included, carries its
own confirmation. Pinned here, per A13 field:

 2  every one of the four writes refuses a missing key (428) and an invalid one (422), writing nothing;
 4  the fingerprint is the normalised request: a retry that differs only in what the route normalises is the same;
 5  a retry answers the organisation's record as it is now, with the original status code and the replay marker,
    and creates, renames, changes, appoints or requests nothing again, and sends no second enrolment email;
12  ... and never repeats what the first answer handed over (the enrolment link's address and expiry, the appointment
    request); no answer ever carries a credential (security review D1);
 3  keys belong to the Super Admin who sent them: another Super Admin's identical key is its own new request;
 8  the same key with another request is 409 idempotency_conflict and writes nothing;
 9  the record keeps the reference and the status for 24 hours; after that the key is a new request;
    a refused write leaves no record, so its corrected retry runs;
6,7 (PostgreSQL) a key still held by another transaction is 409 idempotency_in_progress after the wait, writing
    nothing; two requests with one key at once create one organisation, and the second answers the replay;
10  (PostgreSQL) rows are reachable only under the signed capability and only for the principal the context names.
"""
from __future__ import annotations

import itertools
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from conftest import OMIT_IDEMPOTENCY_KEY
from platform_helpers import SoftKey, post, proof, super_admin, write

TAG = secrets.token_hex(3)
DOMAIN = "registry-retry.example"
_n = itertools.count(1)
REPLAYED = "idempotent-replayed"
HANDED_OVER = ("admin_enrolment", "appointment")  # what a first answer may hand over; a replay never repeats either


def _super_admin(client, label: str) -> dict:
    who = super_admin(client, f"{label}.{TAG}@{DOMAIN}")
    who["actor_id"] = who["id"]
    return who


@pytest.fixture(scope="module")
def root(client):
    return _super_admin(client, "root")


@pytest.fixture(scope="module")
def other_root(client):
    return _super_admin(client, "other-root")


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _key() -> str:
    return f"key-{TAG}-{next(_n)}"


def _with_key(headers: dict, key: str | None) -> dict:
    return {**headers, **({"Idempotency-Key": key} if key is not None else {OMIT_IDEMPOTENCY_KEY: "1"})}


def _org_body(name: str, email: str, country: str = "GB") -> dict:
    return {"legal_name": name, "entity": {"legal_name": f"{name} Ltd", "country": country},
            "admin": {"display_name": "First Admin", "email": email}}


def _new_name() -> str:
    return f"Retry Org {TAG} {next(_n)}"


def _addr() -> str:
    return f"admin.{TAG}.{next(_n)}@{DOMAIN}"


def _send(c, who: dict, method: str, url: str, key: str | None, body: dict):
    """A registry write by `who`, confirmed with its key for exactly `body`, sent with Idempotency-Key `key` (None: no
    key header at all)."""
    return write(c, who, method, url, json=body, headers=_with_key({}, key))


def _create(c, who: dict, key: str | None, body: dict):
    return _send(c, who, "POST", "/api/platform/organisations", key, body)


def _confirmed_create(client, who: dict, key: str, body: dict, signer: SoftKey | None = None) -> dict:
    """Headers for a create sent later (e.g. from another thread): the key and a confirmation issued now, signed with
    `who`'s key or `signer`."""
    return {**_with_key(who["headers"], key),
            "X-Step-Up": proof(client, who, "organisation.create", None, key=signer, json=body)}


def _another_key(client, who: dict) -> SoftKey:
    """A second security key enrolled for `who`, authorised by its first key (an ADD_KEY challenge of the session)."""
    o = client.post("/api/auth/webauthn/registration/options", headers=who["headers"])
    assert o.status_code == 200 and "authorisation" in o.json(), o.text
    o = o.json()
    second = SoftKey()
    r = client.post("/api/auth/webauthn/registration", headers=who["headers"], json={
        "challenge_id": o["challenge_id"], "credential": second.create(o), "label": "Second key",
        "authorisation": {"challenge_id": o["authorisation"]["challenge_id"],
                          "credential": who["key"].get(o["authorisation"])}})
    assert r.status_code == 201, r.text
    return second


def _org(client, root) -> dict:
    r = _create(client, root, _key(), _org_body(_new_name(), _addr()))
    assert r.status_code == 201, r.text
    return r.json()


def _named(name: str) -> int:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Tenant).where(Tenant.legal_name == name)).scalar()


def _accounts(email: str) -> int:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Actor).where(func.lower(Actor.email) == email.lower())).scalar()


def _appointment_requests(email: str) -> int:
    from app.db import AdminSession
    from app.models import AdminAppointment
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AdminAppointment).where(
            AdminAppointment.email == email.lower())).scalar()


def _enrolment_emails(email: str) -> int:
    from app.mailer import outbox_sent
    return sum(1 for m in outbox_sent if m.to == email.lower() and m.kind == "admin_enrolment")


def _record(principal_id: str, key: str):
    from app.db import AdminSession
    from app.models import PlatformRetryRecord
    with AdminSession() as db:
        rows = db.execute(select(PlatformRetryRecord).where(PlatformRetryRecord.principal_id == principal_id,
                                                            PlatformRetryRecord.idempotency_key == key)).scalars().all()
        db.expunge_all()
        return rows


def _audits(tenant_id: str, action: str) -> int:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.tenant_id == tenant_id, AuditEvent.action == action)).scalar()


def _get(client, root, tenant_id: str) -> dict:
    r = client.get(f"/api/platform/organisations/{tenant_id}", headers=root["headers"])
    assert r.status_code == 200, r.text
    return r.json()


def _write(client, root, route: str, tenant_id: str, key: str | None, **kw):
    """One of the three writes on an existing organisation."""
    base = f"/api/platform/organisations/{tenant_id}"
    if route == "rename":
        return _send(client, root, "PATCH", base, key, {"legal_name": kw.get("name", _new_name())})
    if route == "status":
        return _send(client, root, "POST", f"{base}/status", key, {"status": kw.get("status", "SUSPENDED"),
                                                                   "reason": kw.get("reason", "Retry test")})
    return _send(client, root, "POST", f"{base}/admins", key, {"display_name": "Second Admin",
                                                               "email": kw.get("email") or _addr()})


def _without_an_active_admin(client, root) -> dict:
    """An organisation with no active Organisation Admin (suspended, its only admin deactivated), where an appointment
    takes effect at once (201) instead of waiting for a second Super Admin (202)."""
    org = _org(client, root)
    assert _write(client, root, "status", org["tenant_id"], _key()).status_code == 200
    r = post(client, root, f"/api/platform/principals/{org['admins'][0]['actor_id']}/deactivate",
             json={"reason": "No longer with the customer"})
    assert r.status_code == 200, r.text
    return org


# ------------------------------------------------------------------------------------------------- A13-2: key required
def test_create_without_a_key_is_refused_with_428_and_writes_nothing(client, root):
    name, email = _new_name(), _addr()
    r = _create(client, root, None, _org_body(name, email))
    assert r.status_code == 428, r.text
    assert r.json()["detail"]["error"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert _named(name) == 0 and _accounts(email) == 0


@pytest.mark.parametrize("route", ["rename", "status", "appoint"])
def test_each_change_to_an_organisation_without_a_key_is_refused_with_428_and_writes_nothing(client, root, route):
    org = _org(client, root)
    before = _get(client, root, org["tenant_id"])
    email = _addr()
    r = _write(client, root, route, org["tenant_id"], None, email=email)
    assert r.status_code == 428, r.text
    assert r.json()["detail"]["error"] == "IDEMPOTENCY_KEY_REQUIRED"
    after = _get(client, root, org["tenant_id"])
    assert (after["legal_name"], after["status"], after["admins"]) == (before["legal_name"], before["status"],
                                                                        before["admins"])
    assert _accounts(email) == 0


@pytest.mark.parametrize("key", ["", "k" * 201])
def test_an_empty_or_overlong_key_is_refused_and_writes_nothing(client, root, key):
    name = _new_name()
    r = _create(client, root, key, _org_body(name, _addr()))
    assert r.status_code == (428 if key == "" else 422), r.text
    assert _named(name) == 0


# ---------------------------------------------------------------------------- A13-5, A13-12: replay, nothing repeated
def test_a_retried_create_returns_the_same_organisation_once_and_sends_no_second_link(client, root):
    key, name, email = _key(), _new_name(), _addr()
    first = _create(client, root, key, _org_body(name, email))
    assert first.status_code == 201, first.text
    assert first.json()["admin_enrolment"]["email"] == email and REPLAYED not in first.headers
    assert _enrolment_emails(email) == 1
    second = _create(client, root, key, _org_body(name, email))
    assert second.status_code == 201, second.text
    assert second.headers.get(REPLAYED) == "true"
    body = second.json()
    assert body["tenant_id"] == first.json()["tenant_id"]
    assert not any(k in body for k in HANDED_OVER)
    assert [a["email"] for a in body["admins"]] == [email]
    assert _named(name) == 1 and _accounts(email) == 1 and _enrolment_emails(email) == 1
    assert _audits(body["tenant_id"], "organisation.created") == 1
    assert _audits(body["tenant_id"], "organisation.admin_appointed") == 1


def test_a_retried_appointment_appoints_once_and_sends_no_second_link(client, root):
    org, key, email = _without_an_active_admin(client, root), _key(), _addr()
    first = _write(client, root, "appoint", org["tenant_id"], key, email=email)
    assert first.status_code == 201 and first.json()["admin_enrolment"]["email"] == email, first.text
    second = _write(client, root, "appoint", org["tenant_id"], key, email=email)
    assert second.status_code == 201 and second.headers.get(REPLAYED) == "true", second.text
    assert not any(k in second.json() for k in HANDED_OVER)
    assert email in [a["email"] for a in second.json()["admins"]]
    assert _accounts(email) == 1 and _enrolment_emails(email) == 1
    assert _audits(org["tenant_id"], "organisation.admin_appointed") == 2  # the first admin and this one, once


def test_a_retried_appointment_request_is_requested_once(client, root):
    org, key, email = _org(client, root), _key(), _addr()  # it has an active admin: a second Super Admin decides
    first = _write(client, root, "appoint", org["tenant_id"], key, email=email)
    assert first.status_code == 202 and first.json()["appointment"]["email"] == email, first.text
    second = _write(client, root, "appoint", org["tenant_id"], key, email=email)
    assert second.status_code == 202 and second.headers.get(REPLAYED) == "true", second.text
    assert not any(k in second.json() for k in HANDED_OVER)
    assert [a["email"] for a in second.json()["admin_appointments"]] == [email]  # the record lists the one request
    assert _appointment_requests(email) == 1 and _accounts(email) == 0
    assert _audits(org["tenant_id"], "organisation.admin_appointment_requested") == 1


def test_a_retried_rename_and_status_change_replay_instead_of_repeating(client, root):
    org = _org(client, root)
    key, name = _key(), _new_name()
    assert _write(client, root, "rename", org["tenant_id"], key, name=name).status_code == 200
    again = _write(client, root, "rename", org["tenant_id"], key, name=name)
    assert again.status_code == 200 and again.headers.get(REPLAYED) == "true" and again.json()["legal_name"] == name
    assert _audits(org["tenant_id"], "organisation.updated") == 1
    key = _key()
    assert _write(client, root, "status", org["tenant_id"], key).status_code == 200
    # Without the key this would be 409 "already SUSPENDED"; with it, the first attempt's result.
    again = _write(client, root, "status", org["tenant_id"], key)
    assert again.status_code == 200 and again.headers.get(REPLAYED) == "true" and again.json()["status"] == "SUSPENDED"
    assert _audits(org["tenant_id"], "organisation.status_changed") == 1


def test_a_rename_to_the_current_name_records_no_key(client, root):
    org, key = _org(client, root), _key()
    r = _write(client, root, "rename", org["tenant_id"], key, name=org["legal_name"])
    assert r.status_code == 200 and REPLAYED not in r.headers, r.text
    assert _record(root["actor_id"], key) == []  # no change, so nothing written at all


def test_a_replay_answers_the_record_as_it_is_now(client, root):
    key, name, email = _key(), _new_name(), _addr()
    created = _create(client, root, key, _org_body(name, email)).json()
    renamed = _new_name()
    assert _write(client, root, "rename", created["tenant_id"], _key(), name=renamed).status_code == 200
    replay = _create(client, root, key, _org_body(name, email))
    assert replay.status_code == 201 and replay.json()["legal_name"] == renamed


def test_the_retry_record_holds_the_reference_and_status_only(client, root):
    key, name, email = _key(), _new_name(), _addr()
    first = _create(client, root, key, _org_body(name, email)).json()
    (row,) = _record(root["actor_id"], key)
    assert (row.operation_code, row.result_ref, row.response_status) == ("platform.organisation.create",
                                                                         first["tenant_id"], 201)
    assert len(row.request_hash) == 64 and email not in row.request_hash  # a digest, never the request itself
    from app.platform import ensure_utc
    assert ensure_utc(row.expires_at) - ensure_utc(row.created_at) == timedelta(hours=24)


# --------------------------------------------------------------------------------------------- A13-4: the fingerprint
def test_a_retry_differing_only_in_what_the_route_normalises_is_the_same_request(client, root):
    key, name, email = _key(), _new_name(), _addr()
    first = _create(client, root, key, _org_body(name, email, country="gb"))
    assert first.status_code == 201, first.text
    padded = {"legal_name": f"  {name} ", "entity": {"legal_name": f" {name} Ltd ", "country": "GB",
                                                       "registration_ref": "   "},
              "admin": {"display_name": " First Admin ", "email": f" {email.upper()} "}}
    second = _create(client, root, key, padded)
    assert second.status_code == 201 and second.headers.get(REPLAYED) == "true", second.text
    assert _named(name) == 1


# ------------------------------------------------------------------------------------------------ A13-8: key mismatch
def test_the_same_key_with_another_request_is_409_and_writes_nothing(client, root):
    key, name, email = _key(), _new_name(), _addr()
    assert _create(client, root, key, _org_body(name, email)).status_code == 201
    other_name, other_email = _new_name(), _addr()
    r = _create(client, root, key, _org_body(other_name, other_email))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "idempotency_conflict", r.text
    assert _named(other_name) == 0 and _accounts(other_email) == 0


def test_a_key_is_scoped_to_its_operation(client, root):
    org, key = _org(client, root), _key()
    assert _write(client, root, "rename", org["tenant_id"], key).status_code == 200
    r = _write(client, root, "status", org["tenant_id"], key)
    assert r.status_code == 200 and REPLAYED not in r.headers  # another operation: its own new request


# --------------------------------------------------------------------------------------------- A13-3: key ownership
def test_another_super_admins_identical_key_is_its_own_request(client, root, other_root):
    key, name, email = _key(), _new_name(), _addr()
    mine = _create(client, root, key, _org_body(name, email))
    assert mine.status_code == 201
    theirs = _create(client, other_root, key, _org_body(name, email))
    # Not my result replayed to them: their own request, which the email rule refuses.
    assert theirs.status_code == 409 and REPLAYED not in theirs.headers, theirs.text
    assert mine.json()["tenant_id"] not in theirs.text
    assert _named(name) == 1 and _record(other_root["actor_id"], key) == []


# ------------------------------------------------------------------------------- failures, corrected retries, window
def test_a_refused_write_leaves_no_record_and_its_corrected_retry_runs(client, root):
    org, key = _org(client, root), _key()
    taken = org["admins"][0]["email"]
    refused = _write(client, root, "appoint", org["tenant_id"], key, email=taken)
    assert refused.status_code == 409, refused.text
    assert _record(root["actor_id"], key) == []
    fixed = _write(client, root, "appoint", org["tenant_id"], key, email=_addr())
    assert fixed.status_code == 202 and REPLAYED not in fixed.headers, fixed.text  # a request: the org has an admin


def test_after_the_replay_window_the_key_is_a_new_request(client, root):
    from app.db import AdminSession
    from app.models import PlatformRetryRecord
    org, key = _org(client, root), _key()
    assert _write(client, root, "rename", org["tenant_id"], key, name=_new_name()).status_code == 200
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    with AdminSession() as db:
        db.execute(update(PlatformRetryRecord).where(PlatformRetryRecord.idempotency_key == key)
                   .values(created_at=past - timedelta(hours=24), expires_at=past))
        db.commit()
    later = _new_name()
    r = _write(client, root, "rename", org["tenant_id"], key, name=later)  # another request: no conflict, it runs
    assert r.status_code == 200 and REPLAYED not in r.headers and r.json()["legal_name"] == later, r.text
    (row,) = _record(root["actor_id"], key)  # the one record, taken over by this request
    from app.platform import ensure_utc
    assert ensure_utc(row.expires_at) > datetime.now(timezone.utc) + timedelta(hours=23)


# -------------------------------------------------------------------------------- PostgreSQL: in progress, at once, RLS
def _lock_key(operation: str, principal_id: str, key: str) -> str:
    return "|".join(("zoiko-assure:regulatory-core", "platform-retry", operation, principal_id, key))


def test_a_key_held_by_another_transaction_is_409_in_progress_after_the_wait(client, pg, root, monkeypatch):
    from app.db import AdminSession
    from app.engines import platform_retry
    monkeypatch.setattr(platform_retry, "IN_PROGRESS_WAIT_SECONDS", 0.5)
    key, name, email = _key(), _new_name(), _addr()
    with AdminSession() as holder:  # another transaction holds the key, as a request still running would
        holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                       {"k": _lock_key(platform_retry.CREATE, root["actor_id"], key)})
        started = time.monotonic()
        r = _create(client, root, key, _org_body(name, email))
        waited = time.monotonic() - started
        holder.rollback()
    assert r.status_code == 409 and r.json()["detail"]["error"] == "idempotency_in_progress", r.text
    assert waited >= 0.5
    assert _named(name) == 0 and _accounts(email) == 0 and _record(root["actor_id"], key) == []
    after = _create(client, root, key, _org_body(name, email))  # released: the request runs
    assert after.status_code == 201 and REPLAYED not in after.headers, after.text


def test_two_requests_with_one_key_at_once_create_one_organisation(client, pg, root):
    from app.db import AdminSession
    from app.engines import platform_retry
    from app.main import app
    key, name, email = _key(), _new_name(), _addr()
    c = TestClient(app, raise_server_exceptions=False)
    out: list = []
    body = _org_body(name, email)
    # Each attempt carries a confirmation of its own (a confirmation authorises one request), issued before either runs,
    # and signed with a key of its own. One key's signature counter rises with each signature and the server takes it
    # under a row lock (step_up._check_assertion), so two confirmations of one key would serialise the requests before
    # they reach the retry lock, and the earlier signature would be refused as a counter rollback if used second.
    signers = (root["key"], _another_key(client, root))
    confirmed = [_confirmed_create(client, root, key, body, signer) for signer in signers]
    with AdminSession() as holder:  # both requests queue on the key, then go one after the other
        holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                       {"k": _lock_key(platform_retry.CREATE, root["actor_id"], key)})
        threads = [threading.Thread(target=lambda h=h: out.append(c.post("/api/platform/organisations", headers=h,
                                                                         json=body)), daemon=True)
                   for h in confirmed]
        for t in threads:
            t.start()
        time.sleep(0.5)
        holder.rollback()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads) and len(out) == 2
    assert sorted(r.status_code for r in out) == [201, 201], [r.text for r in out]
    fresh = [r for r in out if REPLAYED not in r.headers]
    replay = [r for r in out if r.headers.get(REPLAYED) == "true"]
    assert len(fresh) == 1 and len(replay) == 1
    assert fresh[0].json()["admin_enrolment"]["email"] == email
    assert not any(k in replay[0].json() for k in HANDED_OVER) and _enrolment_emails(email) == 1
    assert fresh[0].json()["tenant_id"] == replay[0].json()["tenant_id"]
    assert _named(name) == 1 and _accounts(email) == 1


def test_retry_rows_are_reachable_only_under_the_capability_and_by_their_principal(client, pg, root, other_root):
    from app.db import SessionLocal, capability, set_principal
    from app.models import PlatformRetryRecord
    key = _key()
    _create(client, root, key, _org_body(_new_name(), _addr()))
    q = select(func.count()).select_from(PlatformRetryRecord).where(PlatformRetryRecord.idempotency_key == key)
    seen = {}
    with SessionLocal() as db:  # the runtime role, with a verified context
        for who, actor in (("owner", root["actor_id"]), ("other", other_root["actor_id"])):
            set_principal(db, None, actor)
            seen[f"{who} without capability"] = db.execute(q).scalar()
            with capability(db, "platform_retry"):
                seen[f"{who} with capability"] = db.execute(q).scalar()
                n = db.execute(update(PlatformRetryRecord).where(PlatformRetryRecord.idempotency_key == key)
                               .values(expires_at=datetime.now(timezone.utc))).rowcount
                seen[f"{who} update"] = n
            db.rollback()
    assert seen == {"owner without capability": 0, "owner with capability": 1, "owner update": 1,
                    "other without capability": 0, "other with capability": 0, "other update": 0}
