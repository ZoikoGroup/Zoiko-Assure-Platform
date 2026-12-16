"""The sign-in abuse controls that exist today, as any later login rate limit must keep them (16 December 2026).

What exists:
- Password sign-in locks an account after ``MAX_FAILURES`` wrong passwords for ``LOCK_MINUTES`` (app/auth.py). Every
  failure (unknown account, wrong password, locked account) gets the same answer (ZA-IAM-001 section 03: no account
  enumeration). Concurrent guesses are serialised on the credential row, so they cannot outrun the failure counter.
- The public account endpoints (registration, verification, onboarding, reset, enrolment, federated hand-over) are
  limited per client address and endpoint group (app/ratelimit.py): the address of the connection, as the ASGI server
  reports it. The application reads no forwarding header itself.

What does not exist yet and is not added here: a per-address limit on POST /auth/login. No approved specification or
decision sets its threshold, window, what it counts, how it combines with the account lockout, or which proxies may
supply the client address (ZA-SEC-001 section 20, ZA-API-001 section 23 and API-REQ-047 state the need, not the values;
all are Proposed). These tests pin down the behaviour such a limit must preserve; they set no threshold of their own
(the limiter's limit below is a test setting).
"""
from __future__ import annotations

import threading
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from test_lock_order_concurrency import PW, Request, _org, api, deadlocks, pg  # noqa: F401

LIMITED = "/api/auth/admin-enrolment/confirm"  # a limited public endpoint that needs no setup: any token is refused


def _limited(client, i: int, headers: dict | None = None):
    return client.post(LIMITED, json={"token": f"no-such-token-{i:04d}", "new_password": "Abuse-Control-123x"},
                       headers=headers or {})


def _failures(actor_id: str) -> list[tuple[str | None, str | None]]:
    """(reason, new_state) of the account's auth.login_failed records, oldest first."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(AuditEvent.reason, AuditEvent.new_state).where(
            AuditEvent.action == "auth.login_failed", AuditEvent.object_id == actor_id).order_by(AuditEvent.record_seq))]


def _credential(actor_id: str):
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        c = db.get(AuthCredential, actor_id)
        db.expunge(c)
        return c


@pytest.fixture
def limit(monkeypatch):
    """The public endpoints' limiter at a small limit, for this test only; counts forgotten before and after."""
    from app import ratelimit
    monkeypatch.setenv("ZA_AUTH_RATE_LIMIT", "3")
    ratelimit.reset()
    yield 3
    ratelimit.reset()


# ================================================================================================== password sign-in
def test_failed_sign_ins_lock_the_account_alike_and_a_correct_password_works_once_the_lock_ends(client):
    """MAX_FAILURES wrong passwords lock the account; every failure, the locked account's correct password and an unknown
    account all get one identical answer. Once the lock has ended, the correct password signs in and clears the count."""
    from app.auth import MAX_FAILURES
    from app.db import AdminSession
    from app.models import AuthCredential
    o = _org()
    person = o.m
    unknown = client.post("/api/auth/login", json={"email": f"unknown.{o.id}@abuse.example", "password": PW})
    answers = [client.post("/api/auth/login", json={"email": person.email, "password": "Wrong-Pass-123x"})
               for _ in range(MAX_FAILURES)]
    locked = client.post("/api/auth/login", json={"email": person.email, "password": PW})
    for r in [*answers, locked]:
        assert r.status_code == unknown.status_code == 401 and r.json() == unknown.json()
    assert _failures(person.id) == [("BAD_PASSWORD", None)] * (MAX_FAILURES - 1) + [("BAD_PASSWORD", "LOCKED"),
                                                                                     ("LOCKED", None)]
    assert _credential(person.id).locked_until is not None
    with AdminSession() as db:  # the lock has ended
        db.execute(update(AuthCredential).where(AuthCredential.actor_id == person.id)
                   .values(locked_until=datetime.now(timezone.utc) - timedelta(minutes=1)))
        db.commit()
    ok = client.post("/api/auth/login", json={"email": person.email, "password": PW})
    assert ok.status_code == 200 and ok.json()["token"], ok.text
    c = _credential(person.id)
    assert c.failed_attempts == 0 and c.locked_until is None


def test_concurrent_wrong_passwords_cannot_outrun_the_lockout(api, pg, deadlocks):
    """Fifteen wrong passwords for one account sent at once: exactly MAX_FAILURES are counted as bad passwords, the
    last of them locks the account, every later one is refused as locked; all answers are the same; the correct
    password is then refused too while the lock lasts."""
    from app.auth import MAX_FAILURES
    o = _org()
    person = o.m
    start = threading.Barrier(15)
    sent = [Request(lambda: (start.wait(30), api.post("/api/auth/login", json={
        "email": person.email, "password": "Wrong-Pass-123x"}))[1]) for _ in range(15)]
    answers = [r.done() for r in sent]
    assert {r.status_code for r in answers} == {401} and len({str(r.json()) for r in answers}) == 1
    failures = _failures(person.id)
    assert Counter(failures) == Counter({("BAD_PASSWORD", None): MAX_FAILURES - 1, ("BAD_PASSWORD", "LOCKED"): 1,
                                         ("LOCKED", None): 15 - MAX_FAILURES}), failures
    assert failures.index(("BAD_PASSWORD", "LOCKED")) == MAX_FAILURES - 1  # the lock comes with the last bad password
    assert api.post("/api/auth/login", json={"email": person.email, "password": PW}).status_code == 401


# ======================================================================= the public endpoints' per-address limiter
def test_the_limiter_counts_each_client_address_separately(client, limit):
    """One address that reaches the limit is refused (429 with Retry-After); another address is not."""
    from app.main import app
    a = TestClient(app, client=("203.0.113.10", 50000))
    b = TestClient(app, client=("203.0.113.20", 50000))
    assert [_limited(a, i).status_code for i in range(limit)] == [400] * limit
    refused = _limited(a, limit)
    assert refused.status_code == 429 and refused.headers.get("retry-after")
    assert refused.json()["detail"]["error"] == "RATE_LIMITED"
    assert _limited(b, 0).status_code == 400


def test_forwarding_headers_from_the_client_do_not_change_the_address_counted(client, limit):
    """A caller cannot escape the limit by sending a different X-Forwarded-For, X-Real-IP or Forwarded header with each
    request: the application counts the connection's address only. (Whether the ASGI server replaces that address from
    a trusted proxy's header is deployment configuration: uvicorn --proxy-headers and FORWARDED_ALLOW_IPS.)"""
    from app.main import app
    c = TestClient(app, client=("203.0.113.30", 50000))
    codes = [_limited(c, i, {"X-Forwarded-For": f"198.51.100.{i}", "X-Real-IP": f"198.51.100.{i}",
                             "Forwarded": f"for=198.51.100.{i}"}).status_code for i in range(limit + 4)]
    assert codes == [400] * limit + [429] * 4


def test_concurrent_requests_never_exceed_the_limit_in_one_process(client, limit):
    """Thirty requests from one address at the same moment: exactly the limit gets through, every other one is 429."""
    from app.main import app
    c = TestClient(app, client=("203.0.113.40", 50000))
    start = threading.Barrier(30)
    sent = [Request(lambda i=i: (start.wait(30), _limited(c, i))[1]) for i in range(30)]
    codes = Counter(r.done().status_code for r in sent)
    assert codes == Counter({400: limit, 429: 30 - limit}), codes
