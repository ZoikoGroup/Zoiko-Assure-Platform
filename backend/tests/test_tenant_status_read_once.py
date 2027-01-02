"""T4.3: an authenticated request reads its organisation once (runs on SQLite and PostgreSQL 17).

Every request with a principal decides three things from its organisation's status (app/auth.py tenant_status): whether
the session may still be used (SUSPENDED and REJECTED end it: resolve_token), whether the organisation awaits review
(403 ORGANISATION_PENDING_REVIEW: app/security.py get_ctx), and whether it is active (403 otherwise). Each of the three
checks read the organisation row again, so every request read one row three times (T4 performance assessment). Now
get_ctx decides all three from one read, made in the request's own transaction under its principal's database
context. Nothing is kept between requests: the next request reads the row again, so a status change applies at once.

Pinned here:
* the statement budget: the organisation is read once per request, 2 statements fewer on every route for a session
  token (1 fewer for the test-only identity header);
* the answer for every organisation status, for a session token and for the test-only identity header;
* that nothing is reused across requests;
* sign-in, its refusals and their audit records, and the sign-in's locking read and lock-order sites;
* that a permission refusal is still recorded;
* that the one read is the principal's own organisation, and that another organisation's data stays out of reach.
"""
from __future__ import annotations

import inspect
import re
from contextlib import contextmanager

import pytest
from sqlalchemy import event, func, select

from conftest import H, add_principal

TENANT_A, USER_A, EMAIL_A = "tenant-t43-a", "t43-user-a", "t43.a@test.example"  # its status changes per test
TENANT_B, USER_B, EMAIL_B = "tenant-t43-b", "t43-user-b", "t43.b@test.example"  # always ACTIVE
PLATFORM = "actor-content-analyst"  # Zoiko content staff: no organisation
ACTIVE, PENDING, SUSPENDED, REJECTED = "ACTIVE", "PENDING_REVIEW", "SUSPENDED", "REJECTED"
ORG_READ = re.compile(r"\bFROM org_tenant\b", re.I)

# Statements per authenticated GET /api/watermark. Before T4.3 the organisation row was read three times on the
# session-token path and twice on the identity-header path. PostgreSQL also counts the signed database context: a
# nonce and the context stamps of each transaction (app/db.py _stamp).
BEFORE = {("sqlite", "token"): 8, ("sqlite", "header"): 5, ("postgresql", "token"): 12, ("postgresql", "header"): 9}
BUDGET = {key: n - (2 if key[1] == "token" else 1) for key, n in BEFORE.items()}


def _dialect() -> str:
    from app.db import engine
    return engine.dialect.name


@pytest.fixture(scope="module")
def people(client):
    """Two organisations of our own with one CCO each, signed-in sessions revoked afterwards. Idempotent, so a
    persistent PostgreSQL test database can run the module again."""
    from app.auth import DEMO_PASSWORD, hash_password
    from app.db import CELL_ID, AdminSession
    from app.models import Actor, AuthCredential, Tenant
    with AdminSession() as db:
        for tenant, name in ((TENANT_A, "T4.3 Org A"), (TENANT_B, "T4.3 Org B")):
            if db.get(Tenant, tenant) is None:
                db.add(Tenant(tenant_id=tenant, legal_name=name, contracting_region=CELL_ID))
                db.flush()
        for aid, tenant, email in ((USER_A, TENANT_A, EMAIL_A), (USER_B, TENANT_B, EMAIL_B)):
            if db.get(Actor, aid) is None:
                add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, email=email,
                              roles=["CCO"])
            cred = db.get(AuthCredential, aid) or AuthCredential(actor_id=aid)
            cred.password_hash, cred.failed_attempts, cred.locked_until, cred.must_change = (
                hash_password(DEMO_PASSWORD), 0, None, False)
            db.merge(cred)
        db.commit()
    _set_status(TENANT_A, ACTIVE)
    yield DEMO_PASSWORD
    _set_status(TENANT_A, ACTIVE)
    _revoke_sessions()


def _set_status(tenant_id: str, status: str) -> None:
    """Changes the organisation row only, below the API: its sessions are not revoked, as for a session that escaped
    the suspension's revocation, so the per-request checks are what decides."""
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        db.get(Tenant, tenant_id).status = status
        db.commit()


def _revoke_sessions() -> None:
    from datetime import datetime, timezone
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        for s in db.execute(select(AuthSession).where(AuthSession.actor_id.in_((USER_A, USER_B)),
                                                      AuthSession.revoked_at.is_(None))).scalars():
            s.revoked_at = datetime.now(timezone.utc)
        db.commit()


def _login(client, email: str, password: str):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def _token(client, email: str, password: str) -> dict:
    r = _login(client, email, password)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@contextmanager
def _statements():
    """Every statement the API's engine sends while the block runs, with its parameters."""
    from app.db import engine
    seen: list[tuple[str, object]] = []

    def hook(_conn, _cursor, statement, parameters, _context, _executemany):
        seen.append((statement, parameters))
    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _org_reads(seen) -> list[tuple[str, object]]:
    return [(s, p) for s, p in seen if ORG_READ.search(s)]


def _names(params, value: str) -> bool:
    values = params.values() if isinstance(params, dict) else params
    return value in tuple(values)


def _audit_count(actor_id: str, action: str | None = None) -> int:
    from app.db import AdminSession
    from app.models import AuditEvent
    q = select(func.count()).select_from(AuditEvent).where(AuditEvent.actor_id == actor_id)
    if action:
        q = q.where(AuditEvent.action == action)
    with AdminSession() as db:
        return db.execute(q).scalar_one()


def _latest_audit(actor_id: str, action: str):
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(AuditEvent).where(AuditEvent.actor_id == actor_id, AuditEvent.action == action)
                          .order_by(AuditEvent.record_seq.desc())).scalars().first()


# ------------------------------------------------------------------------------------------------ statement budget
@pytest.mark.parametrize("identity", ["token", "header"])
def test_an_authenticated_request_reads_its_organisation_once_within_the_statement_budget(client, people, identity):
    headers = _token(client, EMAIL_A, people) if identity == "token" else H(USER_A)
    counts = []
    for _ in range(3):  # the same count on every request
        with _statements() as seen:
            r = client.get("/api/watermark", headers=headers)
        assert r.status_code == 200, r.text
        reads = _org_reads(seen)
        assert len(reads) == 1, f"organisation read {len(reads)} times: {[s for s, _ in reads]}"
        assert _names(reads[0][1], TENANT_A), "the one read is of the principal's own organisation"
        counts.append(len(seen))
    key = (_dialect(), identity)
    assert len(set(counts)) == 1, counts
    assert counts[0] <= BUDGET[key], (
        f"{counts[0]} statements on {key}: over the budget of {BUDGET[key]} (before T4.3: {BEFORE[key]})")


# Organisation reads per request behind get_ctx: one for authentication (three before T4.3), plus the route's own read
# where its answer is built from the organisation row (the people directory and the organisation record).
ROUTE_ORG_READS = {"/api/watermark": 1, "/api/dashboard/attention": 1, "/api/actors": 2, "/api/org/tenant": 2}


def test_every_route_behind_get_ctx_reads_the_organisation_once_for_authentication(client, people):
    headers = _token(client, EMAIL_A, people)
    for path, expected in ROUTE_ORG_READS.items():
        with _statements() as seen:
            r = client.get(path, headers=headers)
        assert r.status_code == 200, (path, r.text)
        assert len(_org_reads(seen)) == expected, (path, [s for s, _ in _org_reads(seen)])


def test_platform_staff_have_no_organisation_to_read(client, people):
    with _statements() as seen:
        r = client.get("/api/watermark", headers=H(PLATFORM))
    assert r.status_code == 200, r.text
    assert _org_reads(seen) == []


# ------------------------------------------------------------------------------------------------ every status
TOKEN_ANSWERS = {
    ACTIVE: (200, None),
    PENDING: (403, "ORGANISATION_PENDING_REVIEW"),
    SUSPENDED: (401, "Your organisation's access is suspended"),
    REJECTED: (401, "Your organisation's access is suspended"),
}
HEADER_ANSWERS = {
    ACTIVE: (200, None),
    PENDING: (403, "ORGANISATION_PENDING_REVIEW"),
    SUSPENDED: (403, "This organisation is suspended; access is disabled."),
    REJECTED: (403, "This organisation is suspended; access is disabled."),
}


def _detail(r) -> str | None:
    if r.status_code == 200:
        return None
    d = r.json()["detail"]
    return d["error"] if isinstance(d, dict) else d


@pytest.mark.parametrize("status", list(TOKEN_ANSWERS))
def test_a_session_token_gets_its_organisations_answer_for_every_status(client, people, status):
    headers = _token(client, EMAIL_A, people)  # signed in while ACTIVE
    _set_status(TENANT_A, status)
    try:
        before = _audit_count(USER_A)
        r = client.get("/api/watermark", headers=headers)
        assert (r.status_code, _detail(r)) == TOKEN_ANSWERS[status], r.text
        assert _audit_count(USER_A) == before, "these refusals are not audit records, as before"
    finally:
        _set_status(TENANT_A, ACTIVE)


@pytest.mark.parametrize("status", list(HEADER_ANSWERS))
def test_the_identity_header_gets_its_organisations_answer_for_every_status(client, people, status):
    _set_status(TENANT_A, status)
    try:
        r = client.get("/api/watermark", headers=H(USER_A))
        assert (r.status_code, _detail(r)) == HEADER_ANSWERS[status], r.text
    finally:
        _set_status(TENANT_A, ACTIVE)


def test_nothing_is_reused_across_requests_a_status_change_applies_to_the_next_one(client, people):
    headers = _token(client, EMAIL_A, people)
    try:
        for status in (ACTIVE, SUSPENDED, ACTIVE, PENDING, ACTIVE, REJECTED, ACTIVE):
            _set_status(TENANT_A, status)
            r = client.get("/api/watermark", headers=headers)
            assert (r.status_code, _detail(r)) == TOKEN_ANSWERS[status], (status, r.text)
    finally:
        _set_status(TENANT_A, ACTIVE)


def test_another_organisations_status_is_not_ours(client, people):
    headers_b = _token(client, EMAIL_B, people)
    _set_status(TENANT_A, SUSPENDED)
    try:
        assert client.get("/api/watermark", headers=headers_b).status_code == 200
        assert client.get("/api/watermark", headers=H(USER_B)).status_code == 200
    finally:
        _set_status(TENANT_A, ACTIVE)


# ------------------------------------------------------------------------------------------------ sign-in
def test_sign_in_answers_and_records_every_status_as_before(client, people):
    try:
        r = _login(client, EMAIL_A, people)
        assert r.status_code == 200 and r.json()["actor"]["tenant_status"] == ACTIVE, r.text
        assert _latest_audit(USER_A, "auth.login").reason is None

        _set_status(TENANT_A, PENDING)
        r = _login(client, EMAIL_A, people)
        assert r.status_code == 200 and r.json()["actor"]["tenant_status"] == PENDING, r.text
        assert _latest_audit(USER_A, "auth.login").reason == "organisation pending review"
        pending = {"Authorization": f"Bearer {r.json()['token']}"}
        assert client.get("/api/auth/session", headers=pending).json()["actor"]["tenant_status"] == PENDING
        assert _detail(client.get("/api/watermark", headers=pending)) == "ORGANISATION_PENDING_REVIEW"

        _set_status(TENANT_A, SUSPENDED)
        n = _audit_count(USER_A, "auth.login_refused_suspended")
        r = _login(client, EMAIL_A, people)
        assert (r.status_code, _detail(r)) == (403, "Sign-in is disabled because this organisation is suspended")
        assert _audit_count(USER_A, "auth.login_refused_suspended") == n + 1

        _set_status(TENANT_A, REJECTED)
        n = _audit_count(USER_A, "auth.login_refused_rejected")
        r = _login(client, EMAIL_A, people)
        assert (r.status_code, _detail(r)) == (403, "ORGANISATION_REJECTED")
        assert _audit_count(USER_A, "auth.login_refused_rejected") == n + 1
    finally:
        _set_status(TENANT_A, ACTIVE)
    n = _audit_count(USER_A, "auth.login_failed")
    r = _login(client, EMAIL_A, people + "-wrong")
    assert (r.status_code, _detail(r)) == (401, "Email or password is incorrect")
    assert _audit_count(USER_A, "auth.login_failed") == n + 1
    assert _latest_audit(USER_A, "auth.login_failed").reason == "BAD_PASSWORD"
    assert _login(client, EMAIL_A, people).status_code == 200  # the failure counter is reset by a sign-in


def test_sign_in_still_reads_its_organisation_with_a_lock(client, people):
    with _statements() as seen:
        r = _login(client, EMAIL_A, people)
    assert r.status_code == 200, r.text
    reads = [s for s, _ in _org_reads(seen)]
    assert reads, "sign-in reads its organisation"
    if _dialect() == "postgresql":  # SQLite has no row locks; PostgreSQL renders the FOR SHARE
        assert any(re.search(r"\bFOR SHARE\b", s) for s in reads), reads


def test_the_locking_read_and_its_lock_order_site_are_unchanged():
    from app import auth
    from app.engines.locks import LOCKS
    src = inspect.getsource(auth.tenant_status)
    assert 'with_for_update={"read": True} if lock else None' in src and "populate_existing=lock" in src
    login = inspect.getsource(auth._login)
    assert login.index("status = tenant_status(db, actor, lock=True)") < login.index(
        "if not tenant_signin_allowed(db, actor):")
    assert "auth.py:tenant_status" in LOCKS["org_tenant"].sites


def test_the_status_is_read_under_the_principals_own_context_before_it_is_used():
    from app import auth
    src = inspect.getsource(auth.resolve_token_with_status)
    assert src.index("set_principal(db, actor.tenant_id, actor.actor_id, sess.session_id, actor.actor_type)") < src.index(
        "status = tenant_status(db, actor)")
    assert inspect.getsource(auth.resolve_token).count("resolve_token_with_status(db, token)") == 1


# ------------------------------------------------------------------------------------------------ refusals, isolation
def test_a_permission_refusal_is_still_recorded(client, people):
    headers = _token(client, EMAIL_A, people)
    n = _audit_count(USER_A, "authorization.denied")
    r = client.get("/api/platform/organisations", headers=headers)
    assert r.status_code == 403, r.text
    assert _audit_count(USER_A, "authorization.denied") == n + 1


def test_the_one_read_is_the_principals_own_organisation_and_others_stay_out_of_reach(client, people):
    headers_b = _token(client, EMAIL_B, people)
    with _statements() as seen:
        r = client.get("/api/org/tenant", headers=headers_b)
    assert r.status_code == 200, r.text
    assert r.json()["tenant"]["tenant_id"] == TENANT_B
    for _, params in _org_reads(seen):
        assert _names(params, TENANT_B), "only organisation B's row is read for its own person"
    obligations = client.get("/api/obligations", headers=headers_b)
    assert obligations.status_code == 200, obligations.text
    body = obligations.json()
    rows = body["items"] if isinstance(body, dict) else body
    assert all(o.get("tenant_id") in (None, TENANT_B) for o in rows), "no other organisation's obligations"
