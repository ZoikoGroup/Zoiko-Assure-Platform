"""A suspension and the sign-in paths that read the organisation's status (security fix, 16 December 2026).

The defect: federated sign-in (POST /auth/sso/exchange), password-reset confirmation and admin-enrolment confirmation
read the organisation's status with a plain read. A suspension that committed between that read and their commit was
not seen: the federated sign-in left a live session that the suspension never ended (refused while the organisation is
suspended, usable again after a reactivation), and a reset or an enrolment link set a password or activated the account
of a suspended organisation. Password sign-in reads the organisation row FOR SHARE (app/auth.py tenant_status), and a
suspension updates that row before it ends the organisation's sessions, so the two run one after the other.

The fix: the three paths read the row FOR SHARE too (federation.sso_exchange; registration._organisation_still_open,
after the credential row, the order sign-in takes them in). Each of them and a suspension now run one after the other:
the link first (its effect stands; the suspension then ends the person's sessions) or the suspension first (the link is
refused and writes nothing).

Every overlap is real: API requests on their own PostgreSQL connections, held inside their transaction at the
organisation row (pg_locks, pg_blocking_pids). Any deadlock PostgreSQL reports to an API transaction fails the test.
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
                                         _live, _org, _suspend, _waits_for_row_of, api, deadlocks, pg, supers)

TAG = secrets.token_hex(3)
NEW_PW = "Suspension-Race-4821-z"
ROUNDS = 4

FEDERATED, RESET, ENROLMENT = "federated sign-in", "password-reset confirmation", "admin-enrolment confirmation"
PATHS = (FEDERATED, RESET, ENROLMENT)
LINK_FIRST, SUSPENSION_FIRST, IN_THE_CHECK = ("link first", "suspension first",
                                              "suspension between the status check and the commit")

ANY_ORG_READ = re.compile(r"FROM org_tenant\b", re.S)
ORG_SHARE = re.compile(r"FROM org_tenant\b.*FOR SHARE", re.S)
ORG_UPDATE = re.compile(r"^\s*UPDATE org_tenant\b", re.S)
CREDENTIAL = re.compile(r"FROM auth_credential\b.*FOR UPDATE", re.S)
REFUSED = {FEDERATED: (403, "ORGANISATION_SUSPENDED"), RESET: (400, "TOKEN_INVALID"), ENROLMENT: (400, "TOKEN_INVALID")}
AUDITED_AS = {FEDERATED: "auth.login", RESET: "auth.password_reset", ENROLMENT: "auth.admin_enrolment_completed"}


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, supers, idp, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api, supers=supers, idp=idp)
    ratelimit.reset()


def _mint(purpose: str, actor_id: str) -> str:
    from app.db import AdminSession, capability
    from app.registration import ADMIN_ENROLMENT_TTL, RESET_TTL, new_token
    with AdminSession() as db:
        with capability(db, "auth"):
            raw = new_token(db, purpose, RESET_TTL if purpose == "RESET_PASSWORD" else ADMIN_ENROLMENT_TTL,
                            actor_id=actor_id)
        db.commit()
    return raw


def _appointed(o) -> SimpleNamespace:
    """An Organisation Admin of `o` appointed but not enrolled yet: no password."""
    from app.db import AdminSession
    from conftest import add_principal
    email = f"appointed.{TAG}.{secrets.token_hex(3)}@suspension-race.example"
    with AdminSession() as db:
        a = add_principal(db, tenant_id=o.id, actor_type="HUMAN", display_name="Appointed Admin", email=email,
                          roles=["TENANT_OWNER"])
        db.commit()
        return SimpleNamespace(id=a.actor_id, email=email)


def _handoff(t, o) -> dict:
    """A federated sign-in of `o`'s analyst up to its hand-over (the callback answered SIGNED_IN)."""
    from app.db import AdminSession
    from app.models import AuthIdentity
    sub = f"acme|suspension-{TAG}-{secrets.token_hex(3)}"
    with AdminSession() as db:
        db.add(AuthIdentity(actor_id=o.m.id, provider="sso", issuer=t.idp.issuer, subject=sub, email_at_link=o.m.email))
        db.commit()
    binding, q = _start(t.client)
    t.idp.challenge = q["code_challenge"]
    t.idp.claims = {"iss": t.idp.issuer, "aud": CLIENT_ID, "iat": int(time.time()), "exp": int(time.time()) + 300,
                    "nonce": q["nonce"], "sub": sub, "email": o.m.email, "email_verified": True}
    r = t.client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                     follow_redirects=False)
    assert r.status_code == 303, r.text
    back = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    assert "handoff" in back, back
    return {"handoff": back["handoff"], "binding": binding}


def _scenario(t, path: str) -> SimpleNamespace:
    """A fresh ACTIVE organisation, the person the link is for and the request, ready to send."""
    o = _org()
    s = SimpleNamespace(path=path, org=o, person=o.m)
    if path == FEDERATED:
        body = _handoff(t, o)
        s.call = lambda: t.api.post("/api/auth/sso/exchange", json=body)
    elif path == RESET:
        s.token = _mint("RESET_PASSWORD", o.m.id)
        s.call = lambda: t.api.post("/api/auth/password-reset/confirm", json={"token": s.token, "new_password": NEW_PW})
    else:
        s.person = _appointed(o)
        s.token = _mint("ADMIN_ENROLMENT", s.person.id)
        s.call = lambda: t.api.post("/api/auth/admin-enrolment/confirm",
                                    json={"token": s.token, "new_password": NEW_PW})
    s.suspend = _suspend(t.api, t.client, t.supers[0], o)
    return s


# ============================================================================================================ outcome
def _audit_seqs(action: str, object_id: str, **where) -> list[int]:
    from app.db import AdminSession
    from app.models import AuditEvent
    q = select(AuditEvent.record_seq).where(AuditEvent.action == action, AuditEvent.object_id == object_id)
    for column, value in where.items():
        q = q.where(getattr(AuditEvent, column) == value)
    with AdminSession() as db:
        return list(db.execute(q.order_by(AuditEvent.record_seq)).scalars())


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


def _reactivate(t, o) -> None:
    r = _confirmed(t.api, t.client, t.supers[0], "POST", f"/api/platform/organisations/{o.id}/status",
                   {"status": "ACTIVE", **REASON})()
    assert r.status_code == 200, r.text


def _check(t, s, link, suspension) -> bool:
    """What holds once both finished, whichever went first: the organisation is suspended, the person has no live
    session, and the link either took effect before the suspension (recorded once, before it) or was refused and wrote
    nothing. After a reactivation nothing from the race is usable: the federated session stays ended; the password is
    the one the winner left. Returns whether the link took effect."""
    o, person = s.org, s.person
    assert suspension.status_code == 200, suspension.text
    assert _column("Tenant", o.id, "status") == "SUSPENDED" and _live(person.id) == 0
    suspended_at = _audit_seqs("organisation.status_changed", o.id, new_state="SUSPENDED")
    assert len(suspended_at) == 1
    linked = _audit_seqs(AUDITED_AS[s.path], person.id)
    if link.status_code == 200:
        assert len(linked) == 1 and linked[0] < suspended_at[0], (linked, suspended_at)  # recorded once, before it
        if s.path != FEDERATED:
            assert _token_used(s.token)
        if s.path == ENROLMENT:
            assert _has_credential(person.id)
    else:
        code, error = REFUSED[s.path]
        assert link.status_code == code and link.json()["detail"]["error"] == error, link.text
        assert linked == []
        if s.path != FEDERATED:
            assert not _token_used(s.token)  # refused: the link is not spent
        if s.path == ENROLMENT:
            assert not _has_credential(person.id)
    _reactivate(t, o)
    if s.path == FEDERATED and link.status_code == 200:  # the session it handed out ended with the suspension
        token = link.json()["token"]
        assert t.api.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    if s.path == RESET:  # the password is the new one only if the reset took effect
        new_ok = t.api.post("/api/auth/login", json={"email": person.email, "password": NEW_PW}).status_code == 200
        assert new_ok == (link.status_code == 200)
    return link.status_code == 200


# ============================================================================================================== tests
@pytest.mark.parametrize("order", [LINK_FIRST, SUSPENSION_FIRST, IN_THE_CHECK])
@pytest.mark.parametrize("path", PATHS)
def test_a_suspension_and_a_sign_in_path(t, path, order):
    """LINK_FIRST: the link is held with the organisation row FOR SHARE; the suspension waits for it there (pg_locks),
    then ends the person's sessions. SUSPENSION_FIRST: the suspension is held with the row updated; the link waits for
    it there and is then refused. IN_THE_CHECK (the reported race): the link is held right after its first read of the
    row and the suspension runs; a federated sign-in now holds the row there, so the suspension waits for it; a reset or
    an enrolment link read it without a lock, the suspension completes, and the link is refused at its locked read."""
    s = _scenario(t, path)
    first, second, at = {LINK_FIRST: (s.call, s.suspend, ORG_SHARE), SUSPENSION_FIRST: (s.suspend, s.call, ORG_UPDATE),
                         IN_THE_CHECK: (s.call, s.suspend, ANY_ORG_READ)}[order]
    with Gate(at) as g:
        one = g.start(first)
        assert g.held.wait(60), one.response and one.response.text
        two = g.start(second)
        waiter = _blocked_by(g.pid, two)
        if order == IN_THE_CHECK and path != FEDERATED:
            assert waiter is None and two.code == 200  # the suspension needs nothing the link holds yet
        else:
            assert waiter is not None and _waits_for_row_of(waiter) == "org_tenant"
    link, suspension = (one.done(), two.done()) if first is s.call else (two.done(), one.done())
    took_effect = _check(t, s, link, suspension)
    assert took_effect == (order == LINK_FIRST or (order == IN_THE_CHECK and path == FEDERATED))


@pytest.mark.parametrize("path", PATHS)
def test_unforced_overlap(t, path):
    """The link and the suspension sent at the same moment, ROUNDS times: whichever goes first, no live session is left
    to the suspended organisation and the link either took effect before the suspension or wrote nothing."""
    from app import ratelimit
    for _ in range(ROUNDS):
        ratelimit.reset()
        s = _scenario(t, path)
        start = threading.Barrier(2)
        sent = [Request(lambda f=f: (start.wait(30), f())[1]) for f in (s.call, s.suspend)]
        link, suspension = (r.done() for r in sent)
        _check(t, s, link, suspension)


@pytest.mark.parametrize("path", PATHS)
def test_each_path_reads_the_organisation_row_for_share_in_order(t, path):
    """As PostgreSQL receives the statements: a reset or an enrolment link locks the credential, then reads the
    organisation row FOR SHARE, then takes the record sequence; a federated sign-in reads the row FOR SHARE, then takes
    the record sequence (password sign-in's order: credential, organisation row, record sequence)."""
    from app.db import engine
    s = _scenario(t, path)
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        for kind, pattern in (("credential", CREDENTIAL), ("organisation row FOR SHARE", ORG_SHARE),
                              ("record sequence", SEQUENCE)):
            if pattern.search(statement) and kind not in taken:
                taken.append(kind)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = s.call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code == 200, r.text
    expected = ["organisation row FOR SHARE", "record sequence"]
    assert taken == (expected if path == FEDERATED else ["credential", *expected])


def test_the_paths_answer_as_before(client, supers, idp):
    """No answer changes (both databases): for an active organisation each path succeeds; for a suspended one the
    federated sign-in is refused with ORGANISATION_SUSPENDED and the links with TOKEN_INVALID, writing nothing."""
    from app import ratelimit
    ratelimit.reset()
    t = SimpleNamespace(client=client, api=client, supers=supers, idp=idp)
    for suspended in (False, True):
        for path in PATHS:
            s = _scenario(t, path)
            if suspended:
                assert s.suspend().status_code == 200
            r = s.call()
            if not suspended:
                assert r.status_code == 200, (path, r.text)
                assert len(_audit_seqs(AUDITED_AS[path], s.person.id)) == 1
            else:
                code, error = REFUSED[path]
                assert r.status_code == code and r.json()["detail"]["error"] == error, (path, r.text)
                assert _audit_seqs(AUDITED_AS[path], s.person.id) == [] and _live(s.person.id) == 0
                if path != FEDERATED:
                    assert not _token_used(s.token)
            ratelimit.reset()
