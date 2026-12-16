"""An account deactivation and the sign-in paths that read the account's status (security fix, 16 December 2026).

The defect: federated sign-in (POST /auth/sso/exchange) and password-reset confirmation read the account's status with a
plain read. A deactivation (SA5 BE-02: by the organisation's security administrator, or by the Super Admin for an
Organisation Admin) that committed between that read and their commit was not seen: the federated sign-in left a live
session the deactivation never ended (refused while the account is deactivated, usable again after a reactivation), and
a reset link changed the password of a deactivated account, or gave one that signs in only through a provider a
password. Password sign-in is serialised with a deactivation by the credential row, which both lock; an account with
no password has no credential row.

The fix: both paths read the account row again FOR SHARE (federation.sso_exchange, registration.confirm_password_reset),
under the organisation's scope that row-level security needs for a locking read, before the credential, the
organisation row and the record sequence: a deactivation locks the account row first. Each now runs one after the other
with a deactivation: the request first (its effect stands; the deactivation then ends the account's sessions) or the
deactivation first (the request is refused and writes nothing).

Every overlap is real: API requests on their own PostgreSQL connections, held inside their transaction at the account
row (pg_locks, pg_blocking_pids). Any deadlock PostgreSQL reports to an API transaction fails the test.
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import event, select

from test_federated_sign_in import CLIENT_ID, _start, idp  # noqa: F401  (idp: the mocked provider)
from test_lock_order_concurrency import (REASON, SEQUENCE, Gate, Request, _blocked_by, _column, _confirmed,  # noqa: F401
                                         _live, _org, _session, _waits_for_row_of, api, deadlocks, pg, supers)

TAG = secrets.token_hex(3)
NEW_PW = "Deactivation-Race-5512-q"
ROUNDS = 4

FEDERATED, RESET, RESET_NO_PASSWORD = ("federated sign-in", "password reset", "password reset of an account with no "
                                                                                   "password")
PATHS = (FEDERATED, RESET, RESET_NO_PASSWORD)
SECURITY_ADMIN, SUPER_ADMIN = "security admin", "Super Admin"
LINK_FIRST, DEACTIVATION_FIRST, IN_THE_CHECK = ("request first", "deactivation first",
                                                "deactivation between the status check and the commit")

ANY_ACCOUNT_READ = re.compile(r"FROM org_actor\b", re.S)
ACCOUNT_SHARE = re.compile(r"FROM org_actor\b.*FOR SHARE", re.S)
ACCOUNT_LOCK = re.compile(r"FROM org_actor\b.*FOR UPDATE", re.S)
CREDENTIAL = re.compile(r"FROM auth_credential\b.*FOR UPDATE", re.S)
ORG_SHARE = re.compile(r"FROM org_tenant\b.*FOR SHARE", re.S)
REFUSED = {FEDERATED: (403, "ACCOUNT_UNAVAILABLE"), RESET: (400, "TOKEN_INVALID"),
           RESET_NO_PASSWORD: (400, "TOKEN_INVALID")}
AUDITED_AS = {FEDERATED: "auth.login", RESET: "auth.password_reset", RESET_NO_PASSWORD: "auth.password_reset"}


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, supers, idp, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api, supers=supers, idp=idp)
    ratelimit.reset()


def _mint(actor_id: str) -> str:
    from app.db import AdminSession, capability
    from app.registration import RESET_TTL, new_token
    with AdminSession() as db:
        with capability(db, "auth"):
            raw = new_token(db, "RESET_PASSWORD", RESET_TTL, actor_id=actor_id)
        db.commit()
    return raw


def _drop_password(actor_id: str) -> None:
    """The account signs in only through a provider: no credential row."""
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        db.delete(db.get(AuthCredential, actor_id))
        db.commit()


def _handoff(t, person) -> dict:
    """A federated sign-in of `person` up to its hand-over (the callback answered SIGNED_IN)."""
    from app.db import AdminSession
    from app.models import AuthIdentity
    sub = f"acme|deactivation-{TAG}-{secrets.token_hex(3)}"
    with AdminSession() as db:
        db.add(AuthIdentity(actor_id=person.id, provider="sso", issuer=t.idp.issuer, subject=sub,
                            email_at_link=person.email))
        db.commit()
    binding, q = _start(t.client)
    t.idp.challenge = q["code_challenge"]
    t.idp.claims = {"iss": t.idp.issuer, "aud": CLIENT_ID, "iat": int(time.time()), "exp": int(time.time()) + 300,
                    "nonce": q["nonce"], "sub": sub, "email": person.email, "email_verified": True}
    r = t.client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                     follow_redirects=False)
    assert r.status_code == 303, r.text
    back = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    assert "handoff" in back, back
    return {"handoff": back["handoff"], "binding": binding}


def _scenario(t, path: str, by: str = SECURITY_ADMIN) -> SimpleNamespace:
    """A fresh organisation, the person whose account is deactivated (an analyst, which its security administrator
    manages; an Organisation Admin, which the Super Admin manages), the request about it and the deactivation."""
    o = _org()
    person = o.m if by == SECURITY_ADMIN else o.p
    s = SimpleNamespace(path=path, by=by, org=o, person=person)
    if path == FEDERATED:
        body = _handoff(t, person)
        s.call = lambda: t.api.post("/api/auth/sso/exchange", json=body)
    else:
        if path == RESET_NO_PASSWORD:
            _drop_password(person.id)
        s.token = _mint(person.id)
        s.call = lambda: t.api.post("/api/auth/password-reset/confirm", json={"token": s.token, "new_password": NEW_PW})
    if by == SECURITY_ADMIN:
        tsa = _session(o.t.id).headers
        s.deactivate = lambda: t.api.post(f"/api/principals/{person.id}/deactivate", headers=tsa, json=REASON)
        s.reactivate = lambda: t.api.post(f"/api/principals/{person.id}/reactivate", headers=tsa, json=REASON)
    else:
        s.deactivate = _confirmed(t.api, t.client, t.supers[0], "POST", f"/api/platform/principals/{person.id}/deactivate",
                                  REASON)
        s.reactivate = lambda: _confirmed(t.api, t.client, t.supers[0], "POST",
                                          f"/api/platform/principals/{person.id}/reactivate", REASON)()
    return s


# ============================================================================================================ outcome
def _audit_seqs(action: str, object_id: str) -> list[int]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent.record_seq).where(
            AuditEvent.action == action, AuditEvent.object_id == object_id).order_by(AuditEvent.record_seq)).scalars())


def _token_used(raw: str) -> bool:
    from app.db import AdminSession
    from app.models import AuthToken
    from app.registration import token_hash
    with AdminSession() as db:
        return db.execute(select(AuthToken.used_at).where(AuthToken.token_hash == token_hash(raw))).scalar_one() \
            is not None


def _has_credential(actor_id: str) -> bool:
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        return db.get(AuthCredential, actor_id) is not None


def _check(t, s, request, deactivation) -> bool:
    """What holds once both finished, whichever went first: the account is deactivated, it has no live session, and the
    request either took effect before the deactivation (recorded once, before it) or was refused and wrote nothing.
    After a reactivation nothing from the race is usable: a federated session handed out stays ended; the password is
    the new one only if the reset took effect. Returns whether the request took effect."""
    person = s.person
    assert deactivation.status_code == 200, deactivation.text
    assert _column("Actor", person.id, "status") == "DEACTIVATED" and _live(person.id) == 0
    deactivated_at = _audit_seqs("account.deactivated", person.id)
    assert len(deactivated_at) == 1
    done = _audit_seqs(AUDITED_AS[s.path], person.id)
    if request.status_code == 200:
        assert len(done) == 1 and done[0] < deactivated_at[0], (done, deactivated_at)  # recorded once, before it
        if s.path != FEDERATED:
            assert _token_used(s.token) and _has_credential(person.id)
    else:
        code, error = REFUSED[s.path]
        assert request.status_code == code and request.json()["detail"]["error"] == error, request.text
        assert done == []
        if s.path != FEDERATED:
            assert not _token_used(s.token)  # refused: the link is not spent
        if s.path == RESET_NO_PASSWORD:
            assert not _has_credential(person.id)
    r = s.reactivate()
    assert r.status_code == 200, r.text
    if s.path == FEDERATED and request.status_code == 200:  # the session it handed out ended with the deactivation
        token = request.json()["token"]
        assert t.api.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    if s.path != FEDERATED:
        new_ok = t.api.post("/api/auth/login", json={"email": person.email, "password": NEW_PW}).status_code == 200
        assert new_ok == (request.status_code == 200)
    return request.status_code == 200


# ============================================================================================================== tests
@pytest.mark.parametrize("order", [LINK_FIRST, DEACTIVATION_FIRST, IN_THE_CHECK])
@pytest.mark.parametrize("by", [SECURITY_ADMIN, SUPER_ADMIN])
@pytest.mark.parametrize("path", PATHS)
def test_a_deactivation_and_a_sign_in_path(t, path, by, order):
    """LINK_FIRST: the request is held with the account row FOR SHARE; the deactivation waits for it there (pg_locks),
    then ends the account's sessions. DEACTIVATION_FIRST: the deactivation is held with the account row locked; the
    request waits for it there and is then refused. IN_THE_CHECK (the reported race): the request is held right after
    its plain read of the account; the deactivation needs nothing it holds and completes; the request is then refused
    at its locked read."""
    s = _scenario(t, path, by)
    first, second, at = {LINK_FIRST: (s.call, s.deactivate, ACCOUNT_SHARE),
                         DEACTIVATION_FIRST: (s.deactivate, s.call, ACCOUNT_LOCK),
                         IN_THE_CHECK: (s.call, s.deactivate, ANY_ACCOUNT_READ)}[order]
    with Gate(at) as g:
        one = g.start(first)
        assert g.held.wait(60), one.response and one.response.text
        two = g.start(second)
        waiter = _blocked_by(g.pid, two)
        if order == IN_THE_CHECK:
            assert waiter is None and two.code == 200  # the deactivation needs nothing the request holds yet
        else:
            assert waiter is not None and _waits_for_row_of(waiter) == "org_actor"
    request, deactivation = (one.done(), two.done()) if first is s.call else (two.done(), one.done())
    assert _check(t, s, request, deactivation) == (order == LINK_FIRST)


@pytest.mark.parametrize("path", PATHS)
def test_unforced_overlap(t, path):
    """The request and the deactivation sent at the same moment, ROUNDS times: whichever goes first, the deactivated
    account has no live session and the request either took effect before the deactivation or wrote nothing."""
    from app import ratelimit
    for _ in range(ROUNDS):
        ratelimit.reset()
        s = _scenario(t, path)
        start = threading.Barrier(2)
        sent = [Request(lambda f=f: (start.wait(30), f())[1]) for f in (s.call, s.deactivate)]
        request, deactivation = (r.done() for r in sent)
        _check(t, s, request, deactivation)


@pytest.mark.parametrize("path", PATHS)
def test_each_path_reads_the_account_row_for_share_in_order(t, path):
    """As PostgreSQL receives the statements: the account row FOR SHARE first, then (a reset) the credential, then the
    organisation row FOR SHARE, then the record sequence: the order a deactivation (account, credential, record
    sequence) and a suspension (organisation row, record sequence) take theirs in."""
    from app.db import engine
    s = _scenario(t, path)
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        for kind, pattern in (("account", ACCOUNT_SHARE), ("credential", CREDENTIAL), ("organisation", ORG_SHARE),
                              ("record sequence", SEQUENCE)):
            if pattern.search(statement) and kind not in taken:
                taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = s.call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code == 200, r.text
    assert taken == (["account", "organisation", "record sequence"] if path == FEDERATED
                     else ["account", "credential", "organisation", "record sequence"])


def test_the_paths_answer_as_before(client, supers, idp):
    """No answer changes (both databases): for an active account each path succeeds; for a deactivated one the federated
    sign-in is refused with ACCOUNT_UNAVAILABLE and the reset link with TOKEN_INVALID, writing nothing."""
    from app import ratelimit
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers, idp=idp)
    for deactivated in (False, True):
        for path in PATHS:
            s = _scenario(t, path)
            if deactivated:
                assert s.deactivate().status_code == 200
            r = s.call()
            if not deactivated:
                assert r.status_code == 200, (path, r.text)
                assert len(_audit_seqs(AUDITED_AS[path], s.person.id)) == 1
            else:
                code, error = REFUSED[path]
                assert r.status_code == code and r.json()["detail"]["error"] == error, (path, r.text)
                assert _audit_seqs(AUDITED_AS[path], s.person.id) == [] and _live(s.person.id) == 0
                if path != FEDERATED:
                    assert not _token_used(s.token)
                if path == RESET_NO_PASSWORD:
                    assert not _has_credential(s.person.id)
            ratelimit.reset()
