"""What limits a caller before and without a sign-in (production readiness, 28 December 2026): attempts per address, guesses
of a password from a session, the size of a request body, whose address counts behind a proxy, and work that must not hold
up everybody else (app/ratelimit.py, app/limits.py, app/auth.py, app/routers/evidence.py; ZA-SEC-001 §20, API-REQ-033, -047).

The defects: one address could try to sign in without a limit across accounts; a session could guess its account's
password without a limit; every route read a request body of any size into memory before it looked at the session; an IPv6
customer had 2^64 addresses to be counted under; an API told to trust every proxy counted whatever address the caller wrote;
a captured file's disk and database work ran on the event loop, so one upload that waited for a lock stopped the whole API.

The figures: tests set their own limits. That the defaults are 30 in 600 seconds is the setting the public endpoints had."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from key_evidence_support import new_organisation, upload

LOGIN, WRONG = "/api/auth/login", "Wrong-Pass-123x"


@pytest.fixture
def limit(monkeypatch):
    monkeypatch.setenv("ZA_AUTH_RATE_LIMIT", "3")
    return 3


@pytest.fixture
def person(client):
    """An account of its own with a password, and a way to sign in from any address."""
    import secrets
    from types import SimpleNamespace

    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    o, tag, password = new_organisation(), secrets.token_hex(4), "Right-Pass-123x"
    with AdminSession() as db:
        from app.models import Actor
        a = db.get(Actor, o.cco)
        a.email = f"rp-{tag}@abuse.example"
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(password)))
        db.commit()

    def sign_in(given=password, address="203.0.113.50"):
        return TestClient(client.app, client=(address, 50000)).post(LOGIN, json={"email": f"rp-{tag}@abuse.example",
                                                                                 "password": given})
    return SimpleNamespace(id=o.cco, password=password, sign_in=sign_in)


def _unknown(client, i: int, address="203.0.113.50"):
    return TestClient(client.app, client=(address, 50000)).post(LOGIN, json={"email": f"nobody-{i}@abuse.example",
                                                                             "password": WRONG})


def _records(actor_id: str, action: str) -> list[tuple]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [(a.reason, a.new_state) for a in db.query(AuditEvent).filter(
            AuditEvent.object_id == actor_id, AuditEvent.action == action).order_by(AuditEvent.record_seq)]


# ------------------------------------------------------------------------------------------------ sign-in, per address
def test_an_address_that_keeps_failing_to_sign_in_is_refused_and_others_are_not(client, limit, person):
    assert [_unknown(client, i).status_code for i in range(limit + 2)] == [401] * limit + [429] * 2
    refused = person.sign_in()  # the right password too, or a guess that succeeds would show
    assert refused.status_code == 429 and refused.json()["detail"]["error"] == "RATE_LIMITED"
    assert 1 <= int(refused.headers["retry-after"]) <= 600 and "token" not in refused.text
    assert person.sign_in(address="203.0.113.51").status_code == 200
    assert _records(person.id, "auth.login_failed") == []  # refused before the account was looked up


def test_sign_ins_that_succeed_use_up_nothing(client, limit, person):
    """Colleagues behind one office address: only their failures count together."""
    assert {person.sign_in().status_code for _ in range(limit * 3)} == {200}
    assert [_unknown(client, i).status_code for i in range(limit + 1)] == [401] * limit + [429]


@pytest.mark.parametrize("seconds_each", [0, 60])  # what one sign-in takes, on the clock and without waiting
def test_an_address_may_try_again_when_the_window_has_passed(client, limit, person, monkeypatch, seconds_each):
    """The 600-second window of each failed sign-in runs from that sign-in. All of them still count 599 s after a moment
    before the first, and none does 601 s after a moment after the last, however slow the computer is. (Both were
    measured from after the last one, so the first had already expired where three sign-ins took over a second.)"""
    from app import ratelimit
    real, ahead = time.monotonic, [0.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: real() + ahead[0])
    before_the_first = time.monotonic()
    for i in range(limit):
        assert _unknown(client, i).status_code == 401
        ahead[0] += seconds_each
    after_the_last = time.monotonic()
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: before_the_first + 599)
    assert person.sign_in().status_code == 429
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: after_the_last + 601)
    assert person.sign_in().status_code == 200


def test_the_account_lockout_still_holds_across_addresses(client, person):
    from app.auth import MAX_FAILURES
    assert {person.sign_in(WRONG, f"203.0.113.{60 + i}").status_code for i in range(MAX_FAILURES)} == {401}
    assert person.sign_in(address="203.0.113.90").status_code == 401  # the right password, while locked


@pytest.mark.parametrize("error, counted", [(HTTPException(401), True), (HTTPException(403), False),
                                            (RuntimeError("database"), False), (None, False)])
def test_only_a_refused_attempt_counts(limit, error, counted):
    from types import SimpleNamespace

    from app import ratelimit
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.70"))
    for _ in range(limit):
        try:
            with ratelimit.failures(request, "unit"):
                if error:
                    raise error
        except (HTTPException, RuntimeError) as e:
            assert e is error
    if counted:
        with pytest.raises(HTTPException, match="RATE_LIMITED"), ratelimit.failures(request, "unit"):
            raise AssertionError("the work ran")
    else:
        with ratelimit.failures(request, "unit"):
            pass


def test_attempts_at_the_same_moment_do_not_outrun_the_limit(limit):
    from types import SimpleNamespace

    from app import ratelimit
    request, start, seen = SimpleNamespace(client=SimpleNamespace(host="203.0.113.71")), threading.Barrier(40), []

    def attempt():
        start.wait(30)
        try:
            with ratelimit.failures(request, "unit"):
                time.sleep(0.2)
                raise HTTPException(401)
        except HTTPException as e:
            seen.append(e.status_code)
    threads = [threading.Thread(target=attempt) for _ in range(40)]
    [t.start() for t in threads], [t.join(30) for t in threads]
    assert Counter(seen) == {401: limit, 429: 40 - limit}


# ------------------------------------------------------------------------------------------------ guesses from a session
def test_a_session_cannot_guess_its_accounts_password_without_a_limit(client, person):
    from app.auth import LOCK_MINUTES, MAX_FAILURES
    from app.db import AdminSession
    from app.models import AuthCredential
    headers = {"Authorization": f"Bearer {person.sign_in().json()['token']}"}

    def change(current, new="Newer-Pass-123x"):
        return client.post("/api/auth/password", headers=headers, json={"current_password": current, "new_password": new})
    answers = [change(WRONG) for _ in range(MAX_FAILURES)]
    assert {r.status_code for r in answers} == {403}
    assert [isinstance(r.json()["detail"], dict) for r in answers] == [False] * (MAX_FAILURES - 1) + [True]
    locked = change(person.password)  # the right one is not told apart while the lock lasts
    assert locked.status_code == 403 and locked.json()["detail"]["error"] == "PASSWORD_LOCKED"
    assert person.sign_in().status_code == 401  # one lock for the account, wherever the guesses were made
    assert _records(person.id, "auth.password_change_failed") == [("BAD_CURRENT_PASSWORD", None)] * (MAX_FAILURES - 1) + [
        ("BAD_CURRENT_PASSWORD", "LOCKED"), ("LOCKED", None)]
    assert client.get("/api/me", headers=headers).status_code == 200  # the session itself goes on
    with AdminSession() as db:
        cred = db.get(AuthCredential, person.id)
        cred.locked_until -= timedelta(minutes=LOCK_MINUTES, seconds=1)
        db.commit()
    assert change(person.password).status_code == 200


def test_the_right_password_clears_the_count(client, person):
    from app.auth import MAX_FAILURES
    headers = {"Authorization": f"Bearer {person.sign_in().json()['token']}"}
    current = person.password
    for turn in range(2):
        for _ in range(MAX_FAILURES - 1):
            assert client.post("/api/auth/password", headers=headers, json={
                "current_password": WRONG, "new_password": "Newer-Pass-123x"}).status_code == 403
        new = f"Newer-Pass-123x{turn}"
        assert client.post("/api/auth/password", headers=headers, json={
            "current_password": current, "new_password": new}).status_code == 200
        current = new


# ------------------------------------------------------------------------------------------------ whose address counts
@pytest.mark.parametrize("host, counted_as", [
    ("203.0.113.5", "203.0.113.5"), ("::ffff:203.0.113.5", "203.0.113.5"),
    ("2001:db8:1:2::1", "2001:db8:1:2::/64"), ("2001:0DB8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
    ("2001:db8:1:3::1", "2001:db8:1:3::/64"), ("::1", "::/64"), ("fe80::1%eth0", "fe80::/64"),
    ("testclient", "testclient"), (None, "unknown"), ("", "unknown"), ("x" * 5000, "x" * 64)])
def test_whom_an_address_is_counted_as(host, counted_as):
    from app.ratelimit import client_address
    assert client_address(host) == counted_as


def test_a_network_of_addresses_is_one_caller(client, limit):
    assert [_unknown(client, i, f"2001:db8:7:7::{i + 1:x}").status_code for i in range(limit + 2)] == [401] * 3 + [429] * 2
    assert _unknown(client, 9, "2001:db8:7:8::1").status_code == 401


@pytest.mark.parametrize("trusted, peer, forwarded, limited", [
    ("10.0.0.5", "10.0.0.5", "198.51.100.{i}, 203.0.113.80", True),      # what the caller wrote stands before the proxy's
    ("10.0.0.5", "10.0.0.5", "203.0.113.80", True),
    ("10.0.0.5", "203.0.113.80", "198.51.100.{i}", True),                 # not through the proxy: the header is ignored
    ("10.0.0.5", "10.0.0.5", "203.0.113.{i}", False),                     # different callers through one proxy
    ("127.0.0.1,::1", "172.18.0.1", "198.51.100.{i}", True),              # uvicorn's default, as in Docker
    ("*", "203.0.113.80", "198.51.100.{i}", False)])                      # why a deployed API refuses `*`
def test_the_address_behind_a_proxy(client, limit, trusted, peer, forwarded, limited):
    """uvicorn's own middleware, as it is in front of the application."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    c = TestClient(ProxyHeadersMiddleware(client.app, trusted_hosts=trusted), client=(peer, 50000))
    codes = [c.post(LOGIN, json={"email": f"nobody-{i}@abuse.example", "password": WRONG},
                    headers={"X-Forwarded-For": forwarded.format(i=i + 1)}).status_code for i in range(limit + 2)]
    assert codes == [401] * limit + ([429] * 2 if limited else [401] * 2)


@pytest.mark.parametrize("environ, argv, found", [
    ({}, [], None), ({"FORWARDED_ALLOW_IPS": "10.0.0.5,10.1.0.0/16"}, [], None),
    ({"FORWARDED_ALLOW_IPS": "*"}, [], "trusts every address"), ({"FORWARDED_ALLOW_IPS": "10.0.0.5, *"}, [], "trusts every"),
    ({"FORWARDED_ALLOW_IPS": "0.0.0.0/0"}, [], "trusts every"), ({"FORWARDED_ALLOW_IPS": "::/0"}, [], "trusts every"),
    ({}, ["uvicorn", "app.main:app", "--forwarded-allow-ips", "*"], "trusts every"),
    ({}, ["uvicorn", "app.main:app", "--forwarded-allow-ips=*"], "trusts every"),
    ({"FORWARDED_ALLOW_IPS": "*"}, ["uvicorn", "app.main:app", "--forwarded-allow-ips=10.0.0.5"], None),  # as uvicorn does
    ({"ZA_AUTH_RATE_LIMIT": "0"}, [], "turns the rate limit"), ({"ZA_AUTH_RATE_LIMIT": "-1"}, [], "turns the rate limit"),
    ({"ZA_AUTH_RATE_LIMIT": "thirty"}, [], None), ({"ZA_AUTH_RATE_LIMIT": ""}, [], None)])
def test_what_makes_the_limits_useless_is_found(environ, argv, found):
    from app.ratelimit import problems
    said = problems(environ, argv)
    assert (said == []) if found is None else (len(said) == 1 and found in said[0])


@pytest.mark.parametrize("window", ["", "0", "-5", "nan", "inf", "ten"])
def test_a_window_that_is_none_does_not_switch_the_limit_off(window):
    from app.ratelimit import _limit
    assert _limit({"ZA_AUTH_RATE_WINDOW_SECONDS": window}) == (30, 600.0)


@pytest.mark.parametrize("environment, starts", [("development", True), ("staging", False), ("production", False)])
def test_a_deployed_api_does_not_start_when_callers_choose_their_address(environment, starts, tmp_path):
    env = {**os.environ, "ZA_ENVIRONMENT": environment, "FORWARDED_ALLOW_IPS": "*", "ZA_DATA_DIR": str(tmp_path),
           "ZA_CORS": "https://assure.example", "ZA_WEBAUTHN_RP_ID": "assure.example", "ZA_WEBAUTHN_RP_NAME": "Assure",
           "ZA_WEBAUTHN_ORIGINS": "https://assure.example", "ZA_DEV_IDENTITY_HEADER": "0", "ZA_DEMO_MODE": "0"}
    r = subprocess.run([sys.executable, "-c", "import app.main"], env=env, capture_output=True, text=True, timeout=120)
    assert (r.returncode == 0) == starts, r.stderr[-600:]
    assert ("Accepted on a local machine only" if starts else "Refusing to start: FORWARDED_ALLOW_IPS") in r.stderr


def test_the_memory_of_addresses_is_bounded_and_keeps_who_is_active(monkeypatch, limit):
    from types import SimpleNamespace

    from app import ratelimit
    monkeypatch.setattr(ratelimit, "MAX_TRACKED", 50)

    def hit(host):
        try:
            ratelimit.check(SimpleNamespace(client=SimpleNamespace(host=host)), "unit")
            return 200
        except HTTPException as e:
            return e.status_code
    assert [hit("203.0.113.99") for _ in range(limit)] == [200] * limit
    for i in range(2000):
        assert hit(f"10.0.{i // 250}.{i % 250}") == 200
        if i % 20 == 0:
            assert hit("203.0.113.99") == 429  # it goes on, so it is not forgotten
    assert len(ratelimit._hits) == 50


# ------------------------------------------------------------------------------------------------ the size of a request
def _chunks(size: int, read: list):
    """A body without a Content-Length; `read` counts what the API took."""
    while size > 0:
        piece = b"x" * min(size, 65536)
        size -= len(piece)
        read[0] += len(piece)
        yield piece


@pytest.mark.parametrize("path", [LOGIN, "/api/sources", "/api/no-such-route", "/api/me"])
def test_no_route_reads_a_body_without_a_limit(client, path):
    from app.limits import DEFAULT_BYTES
    r = client.post(path, content=b"x" * (DEFAULT_BYTES + 1), headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 413 and r.json() == {"detail": f"Request body exceeds the {DEFAULT_BYTES} byte limit"}
    assert r.headers["access-control-allow-origin"] == "http://localhost:5173"  # the browser may read it
    read = [0]
    r = client.post(path, content=_chunks(DEFAULT_BYTES * 4, read), headers={"Content-Type": "application/json"})
    assert r.status_code in (413, 404, 405)  # a route that reads no body answers without it
    r = client.post(path, content=b" " * (DEFAULT_BYTES - 2) + b"{}", headers={"Content-Type": "application/json"})
    assert r.status_code in (401, 404, 405, 422)  # exactly the limit: read, and refused for its own reasons


def test_a_body_is_not_read_past_the_limit():
    """Without a true Content-Length the reading stops at the limit."""
    import asyncio

    from app.limits import BodyLimit
    pulls, sent = [0], []

    async def receive():
        pulls[0] += 1
        return {"type": "http.request", "body": b"x" * 100, "more_body": True}

    async def reads_all(scope, receive, send):
        while True:
            await receive()

    async def send(message):
        sent.append(message)
    asyncio.run(BodyLimit(reads_all, {}, default=1000)({"type": "http", "path": "/any", "headers": []}, receive, send))
    assert pulls == [11] and sent[0]["status"] == 413


def test_an_evidence_file_keeps_its_own_limit(client):
    from app.engines.evidence import MAX_UPLOAD_BYTES
    from app.limits import DEFAULT_BYTES
    o = new_organisation()
    assert upload(client, o, b"x" * (DEFAULT_BYTES + 1)).status_code == 200  # larger than any other request may be
    r = upload(client, o, b"x" * (MAX_UPLOAD_BYTES + 1))
    assert r.status_code == 413 and r.json()["detail"] == "Payload too large"
    r = upload(client, o, b"x" * (MAX_UPLOAD_BYTES + 100_000))  # refused before it is read, whoever sends it
    assert r.status_code == 413 and r.json()["detail"].startswith("Upload exceeds")


@pytest.mark.parametrize("value, limit", [(None, 5 * 1024 * 1024), ("", 5 * 1024 * 1024), ("65536", 65536),
                                          (" 1000000 ", 1000000), ("65535", None), ("0", None), ("-1", None),
                                          ("5MB", None), ("1e7", None), ("²", None)])
def test_the_setting_of_the_limit(value, limit):
    from app.limits import default_limit
    environ = {} if value is None else {"ZA_MAX_REQUEST_BYTES": value}
    if limit:
        assert default_limit(environ) == limit
    else:
        with pytest.raises(ValueError, match="ZA_MAX_REQUEST_BYTES must be a whole number of bytes"):
            default_limit(environ)


# ------------------------------------------------------------------------------------------------ work for others to wait on
def test_the_public_verifier_is_limited_per_address(client, limit):
    c = TestClient(client.app, client=("203.0.113.120", 50000))
    codes = [c.post("/api/packages/verify-upload", files={"file": ("p.zip", b"no package")}).status_code
             for _ in range(limit + 1)]
    assert codes == [200] * limit + [429]


def test_only_a_few_packages_are_verified_at_a_time(client, monkeypatch):
    from types import SimpleNamespace

    from app.routers import evidence
    lock, running, most = threading.Lock(), [0], [0]

    def verify(data, pem):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        if data == b"fails":
            raise ValueError("synthetic")
        return {"result": "OK"}
    monkeypatch.setattr(evidence, "_load_verifier", lambda: SimpleNamespace(limits=lambda: {"archive": 1000}, verify=verify))
    codes = []
    threads = [threading.Thread(target=lambda d=d: codes.append(client.post(
        "/api/packages/verify-upload", files={"file": ("p.zip", d)}).status_code)) for d in [b"ok", b"fails"] * 4]
    [t.start() for t in threads], [t.join(30) for t in threads]
    assert sorted(codes) == [200] * 4 + [422] * 4 and most[0] == 2  # a failure gives its place back


def test_an_upload_that_waits_for_a_lock_does_not_stop_the_api(client):
    """Another transaction holds the cell's record sequence, as every write does for a moment."""
    from sqlalchemy import text

    from app.db import IS_POSTGRES, AdminSession
    from app.platform import lock_record_seq
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # no row locks to wait for; the reason the CI backend-unit gate allows
    o, answers = new_organisation(), []
    client.get("/api/health")
    with AdminSession() as db:
        lock_record_seq(db)
        waiting = threading.Thread(target=lambda: answers.append(upload(client, o, b"payload").status_code))
        waiting.start()
        with AdminSession() as watch:
            for _ in range(100):
                blocked = watch.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                             "AND cardinality(pg_blocking_pids(pid)) > 0")).scalar()
                watch.rollback()
                if blocked:
                    break
                time.sleep(0.1)
        assert blocked == 1
        asked = threading.Thread(target=lambda: answers.append(client.get("/api/dictionary").status_code))
        asked.start()
        asked.join(10)
        others = list(answers)
        db.rollback()
    waiting.join(30), asked.join(30)
    assert others == [200] and answers == [200, 200]
