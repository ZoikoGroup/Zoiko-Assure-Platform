"""One lock order for an email address (P0, 15 December 2026): the address's account-email lock, then its registration,
then that registration's links (auth_token), then the record sequence.

The defect: email verification and onboarding completion locked their link, then the registration, and took the
account-email advisory lock only as they created the account, after the record sequence. Super Admin organisation
creation (routers/platform.py _email_taken), self-registration (registration.register) and a federated callback
(federation._resolve) take that lock first; resending a link, a password-reset request and a federated handoff lock the
registration before its links. Each of them against a verification or an onboarding of the same address could wait for
the other until PostgreSQL failed one of them (40P01); every pair below deadlocked, in each order, before the fix.

The order now (registration._locked_registration): verification and onboarding read the link and its registration
without a lock (neither a registration's address nor a link's registration ever changes), take the account-email lock,
lock the registration and then the link, as every other path does.

Every overlap is real: API requests on their own PostgreSQL connections. The first request is stopped inside its
transaction right after it takes one of its locks (``GATES``), at each of its locks from the first one the other request
also needs; the second is let go, and the test waits until PostgreSQL reports it blocked by the first
(pg_blocking_pids) and reads from pg_locks what it waits for; an unrelated organisation's write is sent behind them.
Then: the first request won and the second got its business answer, the loser left nothing behind, each audit record
and event of the winner is there exactly once, a repeated request changes nothing, and no lock is held or awaited.
``test_unforced_*`` sends both requests at once, repeatedly, with no gate. Any deadlock PostgreSQL reports to an API
transaction fails the test (``deadlocks``).
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import event, func, or_, select, text

from test_federated_sign_in import CLIENT_ID, STRONG, _mail, _start, idp  # noqa: F401  (idp: the mocked provider)
from test_lock_order_concurrency import (SEQUENCE, Gate, Request, _confirmed, _org, _save, _session, _stored,  # noqa: F401
                                         _waits_for_row_of, api, deadlocks, pg, supers)

TAG = secrets.token_hex(3)
_n = iter(range(100_000))
ROUNDS = 4  # unforced overlaps per pair

VERIFY, CREATE, CALLBACK, REGISTER, ONBOARDING, RESEND, RESET, HANDOFF = (
    "email verification", "Super Admin organisation creation", "federated callback", "self-registration",
    "onboarding completion", "link resend", "password-reset request", "second federated handoff")
EMAIL, REGISTRATION, LINK, SEQ = "account-email lock", "registration row", "link row", "record sequence"

# The pairs, and the registration both requests meet at: "password" (registered with a password, not verified yet, one
# emailed link) or "federated" (started with a provider, verified, handed to onboarding). The first four are the pairs
# of the brief; the last three meet at the registration and its links only.
PAIRS = {
    "verification x Super Admin creation": (VERIFY, CREATE, "password"),
    "verification x federated callback": (VERIFY, CALLBACK, "password"),
    "self-registration x verification": (REGISTER, VERIFY, "password"),
    "onboarding x federated callback": (ONBOARDING, CALLBACK, "federated"),
    "verification x link resend": (VERIFY, RESEND, "password"),
    "verification x password-reset request": (VERIFY, RESET, "password"),
    "onboarding x second federated handoff": (ONBOARDING, HANDOFF, "federated"),
}


def _locks(op: str, kind: str) -> tuple[str, ...]:
    """The locks `op` takes, in the order it takes them (test_each_request_takes_its_locks_in_order)."""
    if op == CALLBACK:  # its audit record takes the sequence; the link it retires is written at the flush after that
        return (EMAIL, REGISTRATION, SEQ, LINK) if kind == "password" else (EMAIL, REGISTRATION, SEQ)
    return {VERIFY: (EMAIL, REGISTRATION, LINK, SEQ), ONBOARDING: (EMAIL, REGISTRATION, LINK, SEQ),
            REGISTER: (EMAIL, REGISTRATION, LINK, SEQ), CREATE: (EMAIL, SEQ),
            RESEND: (REGISTRATION, LINK, SEQ), RESET: (REGISTRATION, LINK, SEQ), HANDOFF: (REGISTRATION, LINK, SEQ)}[op]


def _contested(first: str, second: str, kind: str) -> str:
    """The first lock `second` takes that `first` also takes: where the second waits while the first holds it."""
    mine = _locks(first, kind)
    return next(lock for lock in _locks(second, kind) if lock in mine)


def _forced_cases():
    for name, (a, b, kind) in PAIRS.items():
        for first, second in ((a, b), (b, a)):
            mine = _locks(first, kind)
            for gate in mine[mine.index(_contested(first, second, kind)):]:
                yield pytest.param(name, first, second, gate, id=f"{name}: {first} first, held at its {gate}")


# ============================================================================================================== locks
REGISTRATION_ROW = re.compile(r"FROM auth_registration\s+WHERE auth_registration\.(registration_id|email) = .*FOR UPDATE",
                              re.S)
LINK_ROW = re.compile(r"FROM auth_token\s+WHERE .*FOR UPDATE|^\s*UPDATE auth_token\b", re.S)


class _EmailGate(Gate):
    """Holds the first request right after it takes an account-email lock."""

    def __init__(self):
        super().__init__(re.compile(r"pg_advisory_xact_lock\("))

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        if "|account-email|" in str(parameters):
            super()._after(conn, cursor, statement, parameters, context, executemany)


GATES = {EMAIL: _EmailGate, REGISTRATION: lambda: Gate(REGISTRATION_ROW), LINK: lambda: Gate(LINK_ROW),
         SEQ: lambda: Gate(SEQUENCE)}


def _kind_of(statement: str, parameters) -> str | None:
    if "pg_advisory_xact_lock(" in statement and "|account-email|" in str(parameters):
        return EMAIL
    for kind, pattern in ((REGISTRATION, REGISTRATION_ROW), (LINK, LINK_ROW), (SEQ, SEQUENCE)):
        if pattern.search(statement):
            return kind
    return None


def _email_key(email: str) -> tuple[int, int]:
    """(classid, objid) of the address's account-email lock as pg_locks shows it (engines/locks.py xact_lock)."""
    from app.db import AdminSession
    from app.engines.locks import _NAMESPACE
    from app.platform import sha256_hex
    with AdminSession() as admin:
        k = admin.execute(text("SELECT hashtextextended(:k, 0)"),
                          {"k": f"{_NAMESPACE}|account-email|{sha256_hex(email)}"}).scalar_one()
    return (k >> 32) & 0xFFFFFFFF, k & 0xFFFFFFFF


def _email_locks(pid: int, email: str) -> list[bool]:
    """`granted` of each account-email lock of `email` that backend `pid` holds or waits for."""
    from app.db import AdminSession
    classid, objid = _email_key(email)
    with AdminSession() as admin:
        return list(admin.execute(text("SELECT granted FROM pg_locks WHERE pid = :p AND locktype = 'advisory' AND "
                                       "classid = :c AND objid = :o AND objsubid = 1"),
                                  {"p": pid, "c": classid, "o": objid}).scalars())


def _waiting_for_email(pid: int, email: str) -> bool:
    """Whether backend `pid` waits for the address's account-email lock and for nothing else."""
    from app.db import AdminSession
    with AdminSession() as admin:
        waits = admin.execute(text("SELECT count(*) FROM pg_locks WHERE pid = :p AND NOT granted"),
                              {"p": pid}).scalar_one()
    return waits == 1 and _email_locks(pid, email) == [False]


def _blocked_by(holder: int, *, at_least: int, alive) -> list[int]:
    """The backends PostgreSQL reports blocked by `holder` (pg_blocking_pids), once there are `at_least` of them or no
    request is still running."""
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    found: list[int] = []
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            found = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid)) "
                                       "ORDER BY backend_start"), {"h": holder}).scalars().all()
            if len(found) >= at_least:
                break
            admin.rollback()
            time.sleep(0.005)
    return found


def _quiet(email: str) -> None:
    """No backend waits for any lock, and nobody holds the address's account-email lock any more."""
    from app.db import AdminSession
    classid, objid = _email_key(email)
    with AdminSession() as admin:
        assert admin.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one() == 0
        assert admin.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = :c AND "
                                  "objid = :o"), {"c": classid, "o": objid}).scalar_one() == 0


# ========================================================================================================== scenarios
@pytest.fixture
def t(client, api, supers, idp, pg, deadlocks):
    from app import ratelimit
    ratelimit.reset()
    yield SimpleNamespace(client=client, api=api, supers=supers, idp=idp)
    ratelimit.reset()


def _organisation(name: str) -> dict:
    return {"name": name, "country": "IE", "industry": "INSURANCE", "size": "1-49", "phone": "+353 1 555 0100"}


def _register(api, email: str, org: str):
    return api.post("/api/auth/register", json={"display_name": "Robin Owner", "email": email, "password": STRONG,
                                                "accept_terms": True, "accept_privacy": True,
                                                "organisation": _organisation(org)})


def _link(email: str) -> str:
    """The token in the latest verification email to `email`."""
    message = _mail(email, "verify_email")
    return parse_qs(urlparse(re.search(r"https?://\S+/verify-email\?\S+", message.text).group(0)).query)["token"][0]


def _claims(idp, q: dict, sub: str, email: str) -> None:
    """What the mocked provider says in its next ID token: `sub` with the verified address `email`."""
    idp.challenge = q["code_challenge"]
    idp.claims = {"iss": idp.issuer, "aud": CLIENT_ID, "iat": int(time.time()), "exp": int(time.time()) + 300,
                  "nonce": q["nonce"], "sub": sub, "email": email, "email_verified": True, "name": "Robin Federated"}


def _handoff(t, sub: str, email: str) -> dict:
    """A federated sign-in of `sub` up to its hand-over (the callback done): the exchange request's body."""
    binding, q = _start(t.client)
    _claims(t.idp, q, sub, email)
    r = t.client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                     follow_redirects=False)
    assert r.status_code == 303, r.text
    return {"handoff": parse_qs(urlparse(r.headers["location"]).query)["handoff"][0], "binding": binding}


def _scenario(t, kind: str) -> SimpleNamespace:
    """A fresh address with the registration of `kind`, and the names of everything a request may create for it."""
    n = next(_n)
    c = SimpleNamespace(kind=kind, email=f"owner.{TAG}.{n}@account-email.example", sub=f"acme|{TAG}-{n}",
                        other_sub=f"acme|{TAG}-{n}-other", key=f"email-order-{TAG}-{n}", state=None,
                        reg_org=f"Registered {TAG} {n}", again_org=f"Registered again {TAG} {n}",
                        sa_org=f"Created {TAG} {n}", onb_org=f"Onboarded {TAG} {n}")
    c.org_names = (c.reg_org, c.again_org, c.sa_org, c.onb_org)
    if kind == "password":
        assert _register(t.client, c.email, c.reg_org).status_code == 202
        c.link = _link(c.email)
    else:
        r = t.client.post("/api/auth/sso/exchange", json=_handoff(t, c.sub, c.email))
        assert r.status_code == 200 and r.json()["onboarding_required"], r.text
        c.onboarding = r.json()["onboarding_token"]
    return c


def _create_body(c) -> dict:
    return {"legal_name": c.sa_org, "entity": {"legal_name": f"{c.sa_org} Ltd", "country": "GB"},
            "admin": {"display_name": "First Admin", "email": c.email}}


def _call(t, c, op: str):
    """The request `op` about `c`'s address, ready to send (its confirmation, flow or hand-over made now)."""
    api = t.api
    if op == VERIFY:
        return lambda: api.post("/api/auth/register/verify", json={"token": c.link, "password": STRONG})
    if op == CREATE:
        return _confirmed(api, t.client, t.supers[0], "POST", "/api/platform/organisations", _create_body(c),
                          headers={"Idempotency-Key": c.key})
    if op == CALLBACK:  # another identity with the same address
        _, q = _start(t.client)
        c.state = q["state"]

        def callback():
            _claims(t.idp, q, c.other_sub, c.email)
            return api.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                           follow_redirects=False)
        return callback
    if op == REGISTER:
        return lambda: _register(api, c.email, c.again_org)
    if op == ONBOARDING:
        return lambda: api.post("/api/auth/onboarding", json={
            "onboarding_token": c.onboarding, "organisation": _organisation(c.onb_org), "accept_terms": True,
            "accept_privacy": True})
    if op == RESEND:
        return lambda: api.post("/api/auth/register/resend", json={"email": c.email})
    if op == RESET:
        return lambda: api.post("/api/auth/password-reset/request", json={"email": c.email})
    if op == HANDOFF:
        body = _handoff(t, c.sub, c.email)
        return lambda: api.post("/api/auth/sso/exchange", json=body)
    raise AssertionError(op)


def _unrelated(t) -> SimpleNamespace:
    """A save of another organisation's analyst: it needs the record sequence and nothing of the address."""
    o = _org()
    name = f"Unrelated {TAG} {next(_n)}"
    return SimpleNamespace(org=o, name=name, call=_save(t.api, o, _session(o.m.id).headers, name))


# ============================================================================================================ outcome
def _state(c) -> SimpleNamespace:
    from app.db import AdminSession
    from app.models import (Actor, AuthFederationFlow, AuthIdentity, AuthRegistration, AuthToken, RoleAssignment,
                            Tenant)
    from app.registration import token_hash
    with AdminSession() as db:
        s = SimpleNamespace(
            actors=db.execute(select(Actor.actor_id, Actor.tenant_id).where(func.lower(Actor.email) == c.email)).all(),
            tenants={name: db.execute(select(Tenant.tenant_id).where(Tenant.legal_name == name)).scalars().all()
                     for name in c.org_names},
            reg=db.execute(select(AuthRegistration).where(AuthRegistration.email == c.email)).scalars().one_or_none(),
            flow=(db.execute(select(AuthFederationFlow).where(AuthFederationFlow.state_hash == token_hash(c.state)))
                  .scalars().one() if c.state else None))
        s.links = {p: db.execute(select(AuthToken.token_hash, AuthToken.used_at).where(
            AuthToken.registration_id == s.reg.registration_id, AuthToken.purpose == p)).all() if s.reg else []
            for p in ("VERIFY_EMAIL", "ONBOARDING")}
        s.owner_roles = (db.execute(select(func.count()).select_from(RoleAssignment).where(
            RoleAssignment.principal_id == s.actors[0].actor_id, RoleAssignment.role_code == "TENANT_OWNER"))
            .scalar_one() if s.actors else 0)
        s.identity = (db.execute(select(AuthIdentity.actor_id).where(AuthIdentity.subject == c.sub)).scalar()
                      if c.kind == "federated" else None)
    return s


def _audits(action: str, *object_ids: str | None) -> int:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == action, AuditEvent.object_id.in_([o for o in object_ids if o]))).scalar_one()


def _reasons(action: str, object_id: str) -> list[str | None]:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return list(db.execute(select(AuditEvent.reason).where(AuditEvent.action == action,
                                                               AuditEvent.object_id == object_id)).scalars())


def _entity_events(tenant_id: str) -> int:
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.tenant_id == tenant_id, OutboxEvent.event_type == "entity.registered")).scalar_one()


def _unused(s, purpose: str) -> int:
    return sum(1 for _, used in s.links[purpose] if used is None)


def _link_used(s, raw: str) -> bool:
    from app.registration import token_hash
    return [used is not None for h, used in s.links["VERIFY_EMAIL"] if h == token_hash(raw)] == [True]


def _winner(name: str, c, r: dict) -> str:
    """Which request of the pair decided the address, read from the answers (and the flow, for the callback)."""
    a, b, _ = PAIRS[name]
    if VERIFY in (a, b):
        return VERIFY if r[VERIFY].status_code == 200 else (b if a == VERIFY else a)
    if b == CALLBACK:
        return ONBOARDING if _state(c).flow.outcome == "LINK_REQUIRED" else CALLBACK
    return ONBOARDING if r[ONBOARDING].status_code == 200 else HANDOFF


def _check(t, name: str, c, r: dict, winner: str) -> None:
    """What the database holds once both requests of `name` finished and `winner` decided the address: the winner's
    records exactly once, nothing of the loser, and a repeated request changes nothing."""
    from app.registration import _attempt_ref
    s = _state(c)
    # Every pair: at most one account, made with its organisation, each recorded once; no other organisation.
    created = {n: ids for n, ids in s.tenants.items() if ids}
    assert all(len(ids) == 1 for ids in created.values()), created
    assert len(s.actors) == len(created) <= 1, (s.actors, created)
    for (tenant_id,) in created.values():
        assert _audits("organisation.self_registered", tenant_id) + _audits("organisation.created", tenant_id) == 1
        assert _entity_events(tenant_id) == 1
    if s.actors:
        actor_id, tenant_id = s.actors[0]
        assert [tenant_id] == [ids[0] for ids in created.values()]
        assert _audits("account.self_registered", actor_id) + _audits("organisation.admin_appointed", actor_id) == 1
        assert s.owner_roles == 1
    reg_id = s.reg.registration_id
    codes = {op: resp.status_code for op, resp in r.items()}

    if name == "verification x Super Admin creation":
        if winner == VERIFY:
            assert codes == {VERIFY: 200, CREATE: 409}, r
            assert r[VERIFY].json()["status"] == "REGISTERED" and r[CREATE].json()["detail"] == \
                "An account with this email already exists"
            assert list(created) == [c.reg_org] and s.reg.actor_id == s.actors[0][0]
            assert _audits("auth.email_verified", reg_id) == 1
        else:
            assert codes == {CREATE: 201, VERIFY: 409} and r[VERIFY].json()["detail"]["error"] == "ACCOUNT_EXISTS", r
            assert list(created) == [c.sa_org] and r[CREATE].json()["tenant_id"] == created[c.sa_org][0]
            # The refused verification is rolled back whole: not verified, nothing audited, its link unused.
            assert s.reg.completed_at is None and s.reg.email_verified_at is None
            assert _audits("auth.email_verified", reg_id) == 0 and _unused(s, "VERIFY_EMAIL") == 1
        # The same creation again, with its Idempotency-Key: the stored answer, or the same refusal; nothing new.
        again = _call(t, c, CREATE)()
        if winner == CREATE:
            assert again.status_code == 201 and again.headers.get("Idempotent-Replayed") == "true", again.text
            assert again.json()["tenant_id"] == created[c.sa_org][0]
        else:
            assert again.status_code == 409, again.text
        assert _state(c).tenants == s.tenants

    elif name == "verification x federated callback":
        if winner == VERIFY:
            assert codes == {VERIFY: 200, CALLBACK: 303} and s.flow.outcome == "LINK_REQUIRED", (r, s.flow.outcome)
            assert list(created) == [c.reg_org] and s.reg.actor_id == s.actors[0][0]
            assert _audits("auth.registration_requested", reg_id) == 1 and _audits("auth.email_verified", reg_id) == 1
        else:
            # The provider vouched for the address first: the password registration was replaced and its link stopped.
            assert codes == {CALLBACK: 303, VERIFY: 400} and r[VERIFY].json()["detail"]["error"] == "TOKEN_INVALID"
            assert s.flow.outcome == "ONBOARDING" and s.flow.registration_id == reg_id
            assert s.reg.password_hash is None and s.reg.identity_subject == c.other_sub
            assert s.reg.email_verified_at is not None and s.reg.completed_at is None and not created
            assert _audits("auth.registration_requested", reg_id) == 2 and _audits("auth.email_verified", reg_id) == 0
            assert _link_used(s, c.link)
        assert _audits("auth.sso_failed", s.flow.flow_id) == 0

    elif name == "self-registration x verification":
        if winner == REGISTER:
            assert codes == {REGISTER: 202, VERIFY: 400} and r[VERIFY].json()["detail"]["error"] == "TOKEN_INVALID"
            assert s.reg.company_name == c.again_org and s.reg.email_verified_at is None and not created
            assert _link_used(s, c.link) and _unused(s, "VERIFY_EMAIL") == 1
            assert _audits("auth.registration_requested", reg_id) == 2
        else:
            assert codes == {VERIFY: 200, REGISTER: 202}, r
            assert list(created) == [c.reg_org] and s.reg.actor_id == s.actors[0][0]
            assert _reasons("auth.registration_refused", _attempt_ref(c.email)) == ["ACCOUNT_EXISTS"]
            assert _audits("auth.registration_requested", reg_id) == 1

    elif name == "onboarding x federated callback":
        assert codes == {ONBOARDING: 200, CALLBACK: 303}, r
        assert list(created) == [c.onb_org] and s.reg.actor_id == s.actors[0][0] == s.identity
        if winner == ONBOARDING:
            assert s.flow.outcome == "LINK_REQUIRED" and _audits("auth.sso_failed", s.flow.flow_id) == 0
        else:
            assert (s.flow.outcome, s.flow.reason) == ("REFUSED", "REGISTRATION_IN_PROGRESS")
            assert _audits("auth.sso_failed", s.flow.flow_id) == 1

    elif name == "verification x link resend":
        if winner == VERIFY:
            assert codes == {VERIFY: 200, RESEND: 202} and list(created) == [c.reg_org], r
            assert _audits("auth.verification_resent", reg_id) == 0 and _unused(s, "VERIFY_EMAIL") == 0
        else:
            assert codes == {RESEND: 202, VERIFY: 400} and not created, r
            assert _audits("auth.verification_resent", reg_id) == 1
            assert _link_used(s, c.link) and _unused(s, "VERIFY_EMAIL") == 1

    elif name == "verification x password-reset request":
        if winner == VERIFY:
            assert codes == {VERIFY: 200, RESET: 202} and list(created) == [c.reg_org], r
            # Recorded once: as an unknown address, or for the new account if it was committed before the lookup.
            assert _audits("auth.password_reset_requested", _attempt_ref(c.email), s.actors[0][0]) == 1
            assert _unused(s, "VERIFY_EMAIL") == 0
        else:
            assert codes == {RESET: 202, VERIFY: 400} and not created, r
            assert _reasons("auth.password_reset_requested", _attempt_ref(c.email)) == ["REGISTRATION_UNVERIFIED"]
            assert _link_used(s, c.link) and _unused(s, "VERIFY_EMAIL") == 1

    elif name == "onboarding x second federated handoff":
        if winner == ONBOARDING:
            assert codes == {ONBOARDING: 200, HANDOFF: 400}, r
            assert r[HANDOFF].json()["detail"]["error"] == "SSO_HANDOFF_INVALID"
            assert list(created) == [c.onb_org] and s.identity == s.actors[0][0]
            assert _audits("auth.onboarding_started", reg_id) == 1 and _unused(s, "ONBOARDING") == 0
        else:
            assert codes == {HANDOFF: 200, ONBOARDING: 400} and r[HANDOFF].json()["onboarding_required"], r
            assert r[ONBOARDING].json()["detail"]["error"] == "TOKEN_INVALID" and not created
            assert _audits("auth.onboarding_started", reg_id) == 2 and _unused(s, "ONBOARDING") == 1
    else:
        raise AssertionError(name)

    if VERIFY in r and winner == VERIFY:  # the link again: spent, refused, nothing written
        assert t.api.post("/api/auth/register/verify", json={"token": c.link, "password": STRONG}).status_code == 400
        assert len(_state(c).actors) == 1


# ============================================================================================================== tests
@pytest.mark.parametrize("name,first,second,gate", list(_forced_cases()))
def test_forced_overlap(t, name, first, second, gate):
    """`first` is held right after it takes its `gate` lock; `second` waits for it at the lock both need (pg_locks), an
    unrelated organisation's write is queued behind them; then all finish in order, with no deadlock."""
    kind = PAIRS[name][2]
    c = _scenario(t, kind)
    one_call, two_call = _call(t, c, first), _call(t, c, second)
    other = _unrelated(t)
    with GATES[gate]() as g:
        one = g.start(one_call)
        assert g.held.wait(60), one.response and one.response.text
        if EMAIL in _locks(first, kind):  # the holder has the address's lock (pg_locks), whatever it holds besides
            assert _email_locks(g.pid, c.email) == [True]
        two = g.start(two_call)
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked, f"{second} never waited for {first}: {two.done().text}"
        waiter = blocked[0]
        if _contested(first, second, kind) == EMAIL:
            assert _waiting_for_email(waiter, c.email), "the second request waits for something else"
        else:
            assert _waits_for_row_of(waiter) == "auth_registration"
        third = Request(other.call)
        if gate == SEQ:  # the unrelated write queues behind the holder of the record sequence
            assert len(_blocked_by(g.pid, at_least=2, alive=third.is_alive)) == 2
    r = {first: one.done(), second: two.done()}
    assert third.done().status_code == 200, third.response.text
    assert _stored(other.org, other.name) == (1, 1)
    _quiet(c.email)
    assert _winner(name, c, r) == first
    _check(t, name, c, r, first)


@pytest.mark.parametrize("name", list(PAIRS))
def test_unforced_overlap(t, name):
    """Both requests and an unrelated organisation's write sent at the same moment, ROUNDS times: whichever decides the
    address, the other gets its business answer, nothing is written twice and nothing deadlocks."""
    from app import ratelimit
    a, b, kind = PAIRS[name]
    seen = set()
    for _ in range(ROUNDS):
        ratelimit.reset()
        c = _scenario(t, kind)
        calls = {a: _call(t, c, a), b: _call(t, c, b)}
        other = _unrelated(t)
        start = threading.Barrier(3)
        sent = {op: Request(lambda f=f: (start.wait(30), f())[1]) for op, f in {**calls, "other": other.call}.items()}
        r = {op: req.done() for op, req in sent.items()}
        assert r.pop("other").status_code == 200 and _stored(other.org, other.name) == (1, 1)
        _quiet(c.email)
        winner = _winner(name, c, r)
        seen.add(winner)
        _check(t, name, c, r, winner)
    assert seen <= {a, b}


@pytest.mark.parametrize("op,kind", [(VERIFY, "password"), (CREATE, "password"), (CALLBACK, "password"),
                                     (REGISTER, "password"), (RESEND, "password"), (RESET, "password"),
                                     (ONBOARDING, "federated"), (CALLBACK, "federated"), (HANDOFF, "federated")])
def test_each_request_takes_its_locks_in_order(t, op, kind):
    """The order of the lock map, as PostgreSQL receives the statements: the account-email lock (where taken), then the
    registration, then its link, then the record sequence (a federated callback writes the link it retires at the
    flush its audit record starts). No request takes the account-email lock after any other of these locks for the
    first time; verification and onboarding take it again inside complete_registration, where it is already theirs."""
    from app.db import engine
    c = _scenario(t, kind)
    call = _call(t, c, op)
    taken: list[str] = []

    def seen(conn, cursor, statement, parameters, context, executemany):
        kind_ = _kind_of(statement, parameters)
        if kind_ and kind_ not in taken:
            taken.append(kind_)
    event.listen(engine, "before_cursor_execute", seen)
    try:
        r = call()
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert r.status_code in (200, 201, 202, 303), r.text
    assert tuple(taken) == _locks(op, kind)


def test_a_failed_verification_leaves_nothing_and_its_waiter_goes_on(t):
    """Verification fails after it took every lock (at the record sequence): it is rolled back whole, the Super Admin
    creation that waited for the address then creates the account; the registration is neither verified nor completed
    and its link is unused."""
    c = _scenario(t, "password")
    verify, create = _call(t, c, VERIFY), _call(t, c, CREATE)
    with Gate(SEQUENCE, fail=True) as g:
        one = g.start(verify)
        assert g.held.wait(60)
        two = g.start(create)
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked and _waiting_for_email(blocked[0], c.email)
    assert (one.code, two.code) == (500, 201), two.response.text
    _quiet(c.email)
    s = _state(c)
    assert list(n for n, ids in s.tenants.items() if ids) == [c.sa_org] and len(s.actors) == 1
    assert s.reg.email_verified_at is None and s.reg.completed_at is None and _unused(s, "VERIFY_EMAIL") == 1
    assert _audits("auth.email_verified", s.reg.registration_id) == 0


def test_a_failed_onboarding_leaves_nothing_and_a_retry_completes_it(t):
    """Onboarding fails after it took every lock: nothing of it remains (no organisation, account, identity or spent
    link), the callback that waited is refused as for any registration in progress, and the same onboarding request
    sent again completes it."""
    c = _scenario(t, "federated")
    onboarding, callback = _call(t, c, ONBOARDING), _call(t, c, CALLBACK)
    with Gate(SEQUENCE, fail=True) as g:
        one = g.start(onboarding)
        assert g.held.wait(60)
        two = g.start(callback)
        blocked = _blocked_by(g.pid, at_least=1, alive=two.is_alive)
        assert blocked and _waiting_for_email(blocked[0], c.email)
    assert (one.code, two.code) == (500, 303)
    _quiet(c.email)
    s = _state(c)
    assert not s.actors and not any(s.tenants.values()) and s.identity is None and s.reg.completed_at is None
    assert _unused(s, "ONBOARDING") == 1 and (s.flow.outcome, s.flow.reason) == ("REFUSED", "REGISTRATION_IN_PROGRESS")
    r = onboarding()
    assert r.status_code == 200, r.text
    s = _state(c)
    assert len(s.actors) == 1 and s.identity == s.actors[0][0] and list(n for n, ids in s.tenants.items() if ids) == \
        [c.onb_org]
    assert _audits("account.self_registered", s.actors[0][0]) == 1


def test_links_are_refused_as_before(client):
    """The new lock order changes no answer: an unknown link, a link of the other kind and a spent link are each
    TOKEN_INVALID, at verification and at onboarding (both databases)."""
    from app import ratelimit
    ratelimit.reset()
    n = next(_n)
    email = f"refusals.{TAG}.{n}@account-email.example"
    assert _register(client, email, f"Refusals {TAG} {n}").status_code == 202
    link = _link(email)
    unknown = secrets.token_urlsafe(32)
    for token in (unknown, link):
        r = client.post("/api/auth/onboarding", json={"onboarding_token": token, "accept_terms": True,
                                                      "accept_privacy": True})
        assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID", r.text
    r = client.post("/api/auth/register/verify", json={"token": unknown, "password": STRONG})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID", r.text
    r = client.post("/api/auth/register/verify", json={"token": link, "password": STRONG})
    assert r.status_code == 200 and r.json()["status"] == "REGISTERED", r.text
    r = client.post("/api/auth/register/verify", json={"token": link, "password": STRONG})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID", r.text
    ratelimit.reset()
