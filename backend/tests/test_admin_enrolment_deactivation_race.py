"""Admin-enrolment confirmation and an account deactivation (security fix, 16 December 2026).

The defect: POST /auth/admin-enrolment/confirm read the appointed Organisation Admin's account with a plain read. A
Super Admin's deactivation of that account (SA5 BE-02) that committed between that read and the enrolment's commit was
not seen: the link set the first password of a deactivated account, which then signed in once the account was
reactivated. Password sign-in and a password reset are serialised with a deactivation by the credential row or the
account row; an appointed admin has no credential row yet.

The fix (registration.confirm_admin_enrolment): the account row is read again FOR SHARE, under the organisation's scope
that row-level security needs for a locking read, after the link and before the credential, the organisation row and
the record sequence: the order a deactivation (account, credential, record sequence) takes them in. The two now run one
after the other: the enrolment first (the password stands; the deactivation then ends the account's sessions) or the
deactivation first (the enrolment is refused, writes nothing and leaves its link unspent).

The link keeps its rules: single use, expiry, only the latest link works, and a refusal reads TOKEN_INVALID.

Every overlap is real: API requests on their own PostgreSQL connections, held inside their transaction at the account
row (pg_locks, pg_blocking_pids). Any deadlock PostgreSQL reports to an API transaction fails the test.
"""
from __future__ import annotations

import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, update

from test_lock_order_concurrency import (REASON, SEQUENCE, Gate, Request, _blocked_by, _column, _confirmed,  # noqa: F401
                                         _live, _org, _waits_for_row_of, api, deadlocks, pg, supers)

TAG = secrets.token_hex(3)
NEW_PW = "Enrolment-Race-7731-k"
ROUNDS = 4

ENROLMENT_FIRST, DEACTIVATION_FIRST, IN_THE_CHECK = ("enrolment first", "deactivation first",
                                                     "deactivation between the status check and the commit")
ANY_ACCOUNT_READ = re.compile(r"FROM org_actor\b", re.S)
ACCOUNT_SHARE = re.compile(r"FROM org_actor\b.*FOR SHARE", re.S)
ACCOUNT_LOCK = re.compile(r"FROM org_actor\b.*FOR UPDATE", re.S)
LINK = re.compile(r"FROM auth_token\b.*FOR UPDATE", re.S)
CREDENTIAL = re.compile(r"FROM auth_credential\b.*FOR UPDATE", re.S)
ORG_SHARE = re.compile(r"FROM org_tenant\b.*FOR SHARE", re.S)


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, supers, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api, supers=supers)
    ratelimit.reset()


def _issue_link(actor_id: str) -> str:
    """An enrolment link for the account, issued as an appointment issues it (earlier unused links retired)."""
    from fastapi import BackgroundTasks
    from app.db import AdminSession
    from app.models import Actor
    from app.registration import send_admin_enrolment  # the email is queued on the tasks, never sent here
    from app import registration
    raw = {}
    real = registration.new_token

    def keep(db, purpose, ttl, **kw):  # the link is emailed only; the test reads it as it is made
        raw["token"] = real(db, purpose, ttl, **kw)
        return raw["token"]
    registration.new_token = keep
    try:
        with AdminSession() as db:
            send_admin_enrolment(db, BackgroundTasks(), db.get(Actor, actor_id), "Enrolment Race Ltd")
            db.commit()
    finally:
        registration.new_token = real
    return raw["token"]


def _scenario(t) -> SimpleNamespace:
    """A fresh organisation, an appointed Organisation Admin who has not enrolled (no password), their link, and the
    Super Admin's deactivation and reactivation of that account."""
    from app.db import AdminSession
    from conftest import add_principal
    o = _org()
    email = f"appointed.{TAG}.{secrets.token_hex(3)}@enrolment-race.example"
    with AdminSession() as db:
        a = add_principal(db, tenant_id=o.id, actor_type="HUMAN", display_name="Appointed Admin", email=email,
                          roles=["TENANT_OWNER"])
        db.commit()
        person = SimpleNamespace(id=a.actor_id, email=email)
    s = SimpleNamespace(org=o, person=person, token=_issue_link(person.id))
    s.enrol = lambda: t.api.post("/api/auth/admin-enrolment/confirm", json={"token": s.token, "new_password": NEW_PW})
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


def _has_password(actor_id: str) -> bool:
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuthCredential).where(
            AuthCredential.actor_id == actor_id)).scalar_one() == 1


def _signs_in(t, s, password: str) -> bool:
    return t.api.post("/api/auth/login", json={"email": s.person.email, "password": password}).status_code == 200


def _check(t, s, enrolment, deactivation) -> bool:
    """What holds once both finished, whichever went first: the account is deactivated with no live session, and the
    enrolment either took effect before the deactivation (password set once, link spent, recorded once and before it) or
    was refused and wrote nothing, leaving its link unspent. After a reactivation the password is the enrolment's only if
    the enrolment took effect; otherwise the unspent link completes enrolment, once. Returns whether it took effect."""
    from app.registration import TOKEN_INVALID
    assert deactivation.status_code == 200, deactivation.text
    assert _column("Actor", s.person.id, "status") == "DEACTIVATED" and _live(s.person.id) == 0
    deactivated_at = _audit_seqs("account.deactivated", s.person.id)
    enrolled_at = _audit_seqs("auth.admin_enrolment_completed", s.person.id)
    assert len(deactivated_at) == 1
    if enrolment.status_code == 200:
        assert enrolment.json()["status"] == "ENROLMENT_COMPLETE"
        assert len(enrolled_at) == 1 and enrolled_at[0] < deactivated_at[0], (enrolled_at, deactivated_at)
        assert _token_used(s.token) and _has_password(s.person.id)
    else:
        assert enrolment.status_code == 400 and enrolment.json()["detail"] == TOKEN_INVALID, enrolment.text
        assert enrolled_at == [] and not _token_used(s.token) and not _has_password(s.person.id)
    assert s.reactivate().status_code == 200
    took_effect = enrolment.status_code == 200
    assert _signs_in(t, s, NEW_PW) == took_effect
    if not took_effect:  # the unspent link still works for the active account, and only once
        assert s.enrol().status_code == 200 and _signs_in(t, s, NEW_PW)
        assert s.enrol().status_code == 400
        assert len(_audit_seqs("auth.admin_enrolment_completed", s.person.id)) == 1
    return took_effect


# ============================================================================================================== tests
@pytest.mark.parametrize("order", [ENROLMENT_FIRST, DEACTIVATION_FIRST, IN_THE_CHECK])
def test_an_enrolment_and_a_deactivation(t, order):
    """ENROLMENT_FIRST: the enrolment is held with the account row FOR SHARE; the deactivation waits for it there
    (pg_locks), then ends the account's sessions. DEACTIVATION_FIRST: the deactivation is held with the account row
    locked; the enrolment waits for it there and is then refused. IN_THE_CHECK (the reported race): the enrolment is held
    right after its plain read of the account; the deactivation needs nothing it holds and completes; the enrolment is
    refused at its locked read."""
    s = _scenario(t)
    first, second, at = {ENROLMENT_FIRST: (s.enrol, s.deactivate, ACCOUNT_SHARE),
                         DEACTIVATION_FIRST: (s.deactivate, s.enrol, ACCOUNT_LOCK),
                         IN_THE_CHECK: (s.enrol, s.deactivate, ANY_ACCOUNT_READ)}[order]
    with Gate(at) as g:
        one = g.start(first)
        assert g.held.wait(60), one.response and one.response.text
        two = g.start(second)
        waiter = _blocked_by(g.pid, two)
        if order == IN_THE_CHECK:
            assert waiter is None and two.code == 200  # the deactivation needs nothing the enrolment holds yet
        else:
            assert waiter is not None and _waits_for_row_of(waiter) == "org_actor"
    enrolment, deactivation = (one.done(), two.done()) if first is s.enrol else (two.done(), one.done())
    assert _check(t, s, enrolment, deactivation) == (order == ENROLMENT_FIRST)


def test_unforced_overlap(t):
    """The enrolment and the deactivation sent at the same moment, ROUNDS times: whichever goes first, the deactivated
    account has no live session and the enrolment either took effect before the deactivation or wrote nothing."""
    from app import ratelimit
    for _ in range(ROUNDS):
        ratelimit.reset()
        s = _scenario(t)
        start = threading.Barrier(2)
        sent = [Request(lambda f=f: (start.wait(30), f())[1]) for f in (s.enrol, s.deactivate)]
        enrolment, deactivation = (r.done() for r in sent)
        _check(t, s, enrolment, deactivation)


def _taken(call, kinds) -> tuple[list[str], object]:
    from app.db import engine
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        for kind, matches in kinds:
            if matches(statement, parameters) and kind not in taken:
                taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    return taken, r


def test_the_enrolment_takes_its_locks_in_order(t):
    """As PostgreSQL receives the statements: the link, then the account row FOR SHARE, then the credential, then the
    organisation row FOR SHARE, then the record sequence."""
    s = _scenario(t)
    taken, r = _taken(s.enrol, [(k, lambda st, p, rx=rx: bool(rx.search(st))) for k, rx in (
        ("link", LINK), ("account", ACCOUNT_SHARE), ("credential", CREDENTIAL), ("organisation", ORG_SHARE),
        ("record sequence", SEQUENCE))])
    assert r.status_code == 200, r.text
    assert taken == ["link", "account", "credential", "organisation", "record sequence"]


def test_the_deactivation_takes_the_account_before_the_credential_and_the_sequence(t):
    """The Super Admin's deactivation takes the organisation's admin lock, the account row, its credential, then the
    record sequence: the same account, credential, record-sequence order, so the two never wait for each other in a
    circle."""
    s = _scenario(t)
    taken, r = _taken(s.deactivate, [
        ("admin lock", lambda st, p: "pg_advisory_xact_lock(" in st and "|organisation-admins|" in str(p)),
        ("account", lambda st, p: bool(ACCOUNT_LOCK.search(st))), ("credential", lambda st, p: bool(CREDENTIAL.search(st))),
        ("record sequence", lambda st, p: bool(SEQUENCE.search(st)))])
    assert r.status_code == 200, r.text
    assert taken == ["admin lock", "account", "credential", "record sequence"]


# ======================================================================= the link's rules, unchanged (both databases)
def test_a_link_works_once_and_not_after_it_expires(client, supers):
    """Single use: the link sets the first password once; the same link again is TOKEN_INVALID and changes nothing. An
    expired link is TOKEN_INVALID, writes nothing and stays unspent."""
    from app import ratelimit
    from app.db import AdminSession
    from app.models import AuthToken
    from app.registration import TOKEN_INVALID, token_hash
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers)
    s = _scenario(t)
    assert s.enrol().status_code == 200 and _token_used(s.token) and _has_password(s.person.id)
    again = s.enrol()
    assert again.status_code == 400 and again.json()["detail"] == TOKEN_INVALID
    assert len(_audit_seqs("auth.admin_enrolment_completed", s.person.id)) == 1

    s = _scenario(t)
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        db.execute(update(AuthToken).where(AuthToken.token_hash == token_hash(s.token))
                   .values(created_at=now - timedelta(hours=2), expires_at=now - timedelta(hours=1)))
        db.commit()
    r = s.enrol()
    assert r.status_code == 400 and r.json()["detail"] == TOKEN_INVALID
    assert not _token_used(s.token) and not _has_password(s.person.id)
    ratelimit.reset()


def test_a_new_link_retires_the_earlier_one(client, supers):
    """Only the latest link works: issuing a second link spends the first, which then reads TOKEN_INVALID."""
    from app import ratelimit
    from app.registration import TOKEN_INVALID
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers)
    s = _scenario(t)
    first, s.token = s.token, _issue_link(s.person.id)
    assert _token_used(first)
    r = client.post("/api/auth/admin-enrolment/confirm", json={"token": first, "new_password": NEW_PW})
    assert r.status_code == 400 and r.json()["detail"] == TOKEN_INVALID and not _has_password(s.person.id)
    assert s.enrol().status_code == 200 and _has_password(s.person.id)
    ratelimit.reset()


def test_a_deactivated_account_cannot_enrol(client, supers):
    """A deactivated account's link is TOKEN_INVALID, sets no password and is not spent; once the account is reactivated
    the same link completes enrolment, once."""
    from app import ratelimit
    from app.registration import TOKEN_INVALID
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers)
    s = _scenario(t)
    assert s.deactivate().status_code == 200
    r = s.enrol()
    assert r.status_code == 400 and r.json()["detail"] == TOKEN_INVALID
    assert not _has_password(s.person.id) and not _token_used(s.token)
    assert _audit_seqs("auth.admin_enrolment_completed", s.person.id) == []
    assert s.reactivate().status_code == 200
    assert s.enrol().status_code == 200 and s.enrol().status_code == 400
    ratelimit.reset()
