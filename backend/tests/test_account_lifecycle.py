"""SA5 BE-02 account deactivation/reactivation and BE-01 Organisation Admin revocation.

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026) items 1 and 2, with SA1 section 6:
  BE-02 "Account status on org_actor, plus POST /platform/principals/{id}/deactivate and /reactivate (staff and
  Organisation Admins) and a tenant equivalent for security admins"; "Deactivated accounts are refused at sign-in and in
  get_ctx; sessions are revoked at once"; permission manage_organisations / manage_role_assignments; audit
  account.deactivated, account.reactivated.
  BE-01 "Revoke a TENANT_OWNER assignment and end that person's sessions. Refuse to leave an active organisation with no
  admin unless a replacement is named"; permission "manage_organisations + step-up"; audit organisation.admin_revoked,
  role.revoked.

Pinned here: the behaviour above, refusals that write nothing, rollback on failure, and (PostgreSQL) that deactivation
and sign-in serialise on the credential row and that two removals cannot leave an active organisation without an admin.

Choices made where SA1 is silent, each pinned so a decision changes a test, not hidden behaviour: a reason of 3-500
characters on every status change; a deactivated account gets the generic sign-in failure; nobody changes their own
account's status; the tenant route reaches only accounts whose every role the caller could revoke; the zero-admin rule
counts ACTIVE accounts only and covers deactivation too. Zoiko platform staff accounts (migration 0021) are tested in
test_platform_staff_accounts.py. BE-01 is tested here at the service, under a session that has stepped up; its route and the step-up
itself (app/step_up.py, migrations 0016 and 0020) are tested in test_step_up_webauthn.py and
test_platform_admin_security.py; here each platform write carries a WebAuthn confirmation from the module's Super Admin
(tests/platform_helpers.py), and refused requests are fingerprinted after that confirmation was issued.
"""
from __future__ import annotations

import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from conftest import H, add_principal
from platform_helpers import post
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3)
DOMAIN = "account-lifecycle.example"
REASON = "Leaver: access ended by HR ticket"
LAST_ADMIN = "An active organisation must keep at least one active Organisation Admin; appoint a replacement first"
SELF = "A principal cannot deactivate or reactivate its own account."
SIGN_IN_FAILED = "Email or password is incorrect"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module and signed in with its password and security key (security review
    D2: tests/platform_helpers.py). Each platform write below carries a WebAuthn confirmation of that action."""
    from platform_helpers import super_admin
    who = super_admin(client, f"root.{TAG}@{DOMAIN}")
    _ROOT.update(who, client=client)
    _SESSIONS[who["id"]] = _session_of(who["headers"])
    return who


_ROOT: dict = {}


def _session_of(headers: dict) -> str:
    from app.auth import token_hash
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return db.execute(select(AuthSession.session_id).where(
            AuthSession.token_hash == token_hash(headers["Authorization"][7:]))).scalar_one()


_DEFAULT_REASON = {"principal.deactivate": REASON, "principal.reactivate": "Returned from leave"}


def _confirm(c, action: str, subject: str | None, reason: str | None = None, *, body: dict | None = None) -> dict:
    """The module Super Admin's headers with a WebAuthn confirmation of `action` on `subject`, for the request body
    `body` (default: {"reason": `reason`}, which defaults as _deactivate and _reactivate do). Taken before a fingerprint:
    issuing the challenge is a write of its own (POST /auth/step-up/action-options)."""
    from platform_helpers import proof
    body = body if body is not None else {"reason": reason if reason is not None else _DEFAULT_REASON[action]}
    return {**_ROOT["headers"], "X-Step-Up": proof(c, _ROOT, action, subject, json=body)}


def _with_confirmation(c, headers: dict, action: str, subject: str, reason: str) -> dict:
    """`headers`, with a confirmation added when they are the module Super Admin's and carry none yet."""
    if headers.get("X-Step-Up") or headers.get("Authorization") != _ROOT.get("headers", {}).get("Authorization"):
        return headers
    return _confirm(c, action, subject, reason)


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _addr() -> str:
    return f"user.{next(_n)}.{TAG}@{DOMAIN}"


def _org(client, root, admins: int = 1) -> dict:
    """A fresh organisation and its admins: [{"id", "email", "pw"}], the first created with it, the others appointed
    and approved by a second Super Admin; each chose their password through the enrolment link emailed to them."""
    from platform_helpers import organisation
    return organisation(client, root, admins=admins, legal_name=f"Lifecycle Org {TAG} {next(_n)}", email=_addr,
                        entity={"legal_name": "Lifecycle Ltd", "country": "GB"})


def _member(tenant_id: str | None, roles: list[str], *, password: str | None = None) -> dict:
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    with AdminSession() as db:
        a = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name="Lifecycle Member", email=_addr(),
                          roles=roles)
        if password:
            db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(password)))
        db.commit()
        return {"id": a.actor_id, "email": a.email, "pw": password}


def _login(client, who: dict):
    return client.post("/api/auth/login", json={"email": who["email"], "password": who["pw"]})


def _token(client, who: dict) -> dict:
    r = _login(client, who)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _deactivate(c, headers, pid, reason=REASON, *, platform=True):
    if platform:
        headers = _with_confirmation(c, headers, "principal.deactivate", pid, reason)
    return c.post(f"/api/{'platform/' if platform else ''}principals/{pid}/deactivate", headers=headers,
                  json={"reason": reason})


def _reactivate(c, headers, pid, reason="Returned from leave", *, platform=True):
    if platform:
        headers = _with_confirmation(c, headers, "principal.reactivate", pid, reason)
    return c.post(f"/api/{'platform/' if platform else ''}principals/{pid}/reactivate", headers=headers,
                  json={"reason": reason})


def _status(pid: str) -> str:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.get(Actor, pid).status


def _live(pid: str) -> int:
    from app.db import AdminSession
    from app.models import AuthSession
    with AdminSession() as db:
        return len(db.execute(select(AuthSession.session_id).where(AuthSession.actor_id == pid,
                                                                   AuthSession.revoked_at.is_(None))).all())


def _audit(action: str, object_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(
            select(AuditEvent.actor_id, AuditEvent.tenant_id, AuditEvent.prior_state, AuditEvent.new_state,
                   AuditEvent.reason).where(AuditEvent.action == action, AuditEvent.object_id == object_id)
            .order_by(AuditEvent.record_seq))]


def _owner_assignments(pid: str) -> list:
    from app.db import AdminSession
    from app.models import RoleAssignment
    with AdminSession() as db:
        return db.execute(select(RoleAssignment).where(RoleAssignment.principal_id == pid,
                                                       RoleAssignment.role_code == "TENANT_OWNER")).scalars().all()


def _waiting_on(admin, holder_pid: int) -> list[int]:
    return admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                         {"h": holder_pid}).scalars().all()


def _wait_until_blocked(holder_pid: int, alive) -> list[int]:
    from app.db import AdminSession
    deadline = time.monotonic() + 60
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            waiting = _waiting_on(admin, holder_pid)
            if waiting:
                return waiting
            admin.rollback()
            time.sleep(0.02)
    return []


# ======================================================================================== BE-02: platform (both engines)
def test_deactivation_ends_sessions_and_refuses_the_account_until_reactivated(client, root):
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    t1, _t2 = _token(client, b), _token(client, b)
    assert client.get("/api/auth/session", headers=t1).status_code == 200
    r = _deactivate(client, root["headers"], b["id"])
    assert r.status_code == 200, r.text
    assert next(a for a in r.json()["admins"] if a["actor_id"] == b["id"])["status"] == "DEACTIVATED"
    assert _status(b["id"]) == "DEACTIVATED" and _live(b["id"]) == 0
    assert client.get("/api/auth/session", headers=t1).status_code == 401
    failed = _login(client, b)
    assert (failed.status_code, failed.json()["detail"]) == (401, SIGN_IN_FAILED)  # the generic answer
    assert _audit("auth.login_failed", b["id"])[-1][4] == "DEACTIVATED"
    [(actor, tenant, prior, new, reason)] = _audit("account.deactivated", b["id"])
    assert (actor, tenant, prior, new) == (root["id"], org["tenant_id"], "ACTIVE", "DEACTIVATED")
    assert reason.startswith(REASON) and "(2 session(s) revoked)" in reason
    assert [a.status for a in _owner_assignments(b["id"])] == ["ACTIVE"]  # the role itself is BE-01's
    r = _reactivate(client, root["headers"], b["id"])
    assert r.status_code == 200, r.text
    assert _status(b["id"]) == "ACTIVE"
    assert client.get("/api/auth/session", headers=t1).status_code == 401  # no session comes back
    assert _login(client, b).status_code == 200
    [(actor, tenant, prior, new, reason)] = _audit("account.reactivated", b["id"])
    assert (actor, tenant, prior, new, reason.split(";")[0]) == (root["id"], org["tenant_id"], "DEACTIVATED", "ACTIVE",
                                                                 "Returned from leave")


def test_repeated_requests_are_409_and_change_nothing(client, root):
    org = _org(client, root, admins=2)
    b = org["admins"][1]["id"]
    assert _deactivate(client, root["headers"], b).status_code == 200
    h = _confirm(client, "principal.deactivate", b)
    before = db_fingerprint()
    r = _deactivate(client, h, b)
    assert (r.status_code, r.json()["detail"]) == (409, "Account is already DEACTIVATED")
    assert db_fingerprint() == before
    assert _reactivate(client, root["headers"], b).status_code == 200
    h = _confirm(client, "principal.reactivate", b)
    before = db_fingerprint()
    r = _reactivate(client, h, b)
    assert (r.status_code, r.json()["detail"]) == (409, "Account is already ACTIVE")
    assert db_fingerprint() == before


def test_an_active_organisation_keeps_an_active_admin(client, root):
    single = _org(client, root)
    h = _confirm(client, "principal.deactivate", single["admins"][0]["id"])
    before = db_fingerprint()
    r = _deactivate(client, h, single["admins"][0]["id"])
    assert (r.status_code, r.json()["detail"]) == (409, LAST_ADMIN)
    assert db_fingerprint() == before
    pair = _org(client, root, admins=2)
    a, b = (x["id"] for x in pair["admins"])
    assert _deactivate(client, root["headers"], b).status_code == 200
    assert _deactivate(client, root["headers"], a).status_code == 409  # a deactivated admin does not count
    assert post(client, root, f"/api/platform/organisations/{pair['tenant_id']}/status",
                json={"status": "SUSPENDED", "reason": "Contract paused"}).status_code == 200
    assert _deactivate(client, root["headers"], a).status_code == 200  # the rule is for ACTIVE organisations


def test_the_platform_routes_reach_organisation_admins_and_staff_only(client, root):
    org = _org(client, root)
    member = _member(org["tenant_id"], ["CONTROL_OWNER"])
    # Zoiko platform staff accounts (SA5 BE-02, migration 0021) are tested in test_platform_staff_accounts.py; the
    # caller's own account is never its own to deactivate or reactivate.
    cases = [(pid, status, detail, call, _confirm(client, f"principal.{call.__name__[1:]}", pid))
             for pid, status, detail in (("no-such-principal", 404, "principal not found"),
                                         (member["id"], 404, "principal not found"),  # INV-14: not the Super Admin's
                                         (root["id"], 403, SELF))
             for call in (_deactivate, _reactivate)]
    before = db_fingerprint()
    for pid, status, detail, call, h in cases:
        r = call(client, h, pid)
        assert (r.status_code, r.json()["detail"]) == (status, detail), (pid, call.__name__)
    assert db_fingerprint() == before
    assert _status(member["id"]) == _status(root["id"]) == "ACTIVE"


@pytest.mark.parametrize("body", [{}, {"reason": "ab"}, {"reason": "x" * 501}, {"reason": REASON, "status": "x"}])
def test_invalid_requests_are_refused_before_anything_is_written(client, root, body):
    org = _org(client, root, admins=2)
    h = _confirm(client, "principal.deactivate", org["admins"][1]["id"], body=body)
    before = db_fingerprint()
    r = client.post(f"/api/platform/principals/{org['admins'][1]['id']}/deactivate", headers=h, json=body)
    assert r.status_code == 422, r.text
    assert db_fingerprint() == before


def test_organisation_roles_cannot_use_the_platform_routes(client, root):
    org = _org(client, root, admins=2)
    a, b = (x["id"] for x in org["admins"])
    before, denied = db_fingerprint(), denials(a)
    for call in (_deactivate, _reactivate):
        assert call(client, H(a), b).status_code == 403
    assert db_fingerprint() == before and denials(a) - denied == 2


def test_a_session_that_escaped_revocation_is_still_refused(client, root):
    """get_ctx's own check (SA1 "refused ... in get_ctx"), independent of the revocation: a live session row of a
    deactivated account, as one written below the API would be, is refused on every request."""
    from datetime import datetime, timedelta, timezone
    from app.auth import issue_token
    from app.db import AdminSession
    from app.models import AuthSession
    org = _org(client, root, admins=2)
    b = org["admins"][1]["id"]
    assert _deactivate(client, root["headers"], b).status_code == 200
    with AdminSession() as db:
        s = AuthSession(actor_id=b, expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        token = issue_token(s)
        db.add(s)
        db.commit()
    tok = {"Authorization": f"Bearer {token}"}
    for r in (client.get("/api/auth/session", headers=tok), client.get("/api/me", headers=tok)):
        assert (r.status_code, r.json()["detail"]) == (401, "Session is no longer valid; sign in again")


def test_a_deactivated_principal_is_refused_on_the_development_identity_path(client, root):
    org = _org(client, root, admins=2)
    b = org["admins"][1]["id"]
    assert client.get("/api/me", headers=H(b)).status_code == 200
    assert _deactivate(client, root["headers"], b).status_code == 200
    r = client.get("/api/me", headers=H(b))
    assert (r.status_code, r.json()["detail"]) == (401, "Unknown actor")


def test_a_failure_after_the_status_change_rolls_everything_back(client, root, monkeypatch):
    from app import iam
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    _token(client, b)
    real = iam.audit

    def failing(db, **kw):
        if kw.get("action") == "account.deactivated":
            raise RuntimeError("probe: failure after the status change and session revocation")
        return real(db, **kw)
    monkeypatch.setattr(iam, "audit", failing)
    h = _confirm(client, "principal.deactivate", b["id"])
    before = db_fingerprint()
    r = _deactivate(TestClient(client.app, raise_server_exceptions=False), h, b["id"])
    assert r.status_code == 500
    assert db_fingerprint() == before
    assert _status(b["id"]) == "ACTIVE" and _live(b["id"]) == 1


# ======================================================================================== BE-02: tenant (both engines)
def test_a_security_admin_deactivates_and_reactivates_a_member(client, root):
    org = _org(client, root)
    tsa = _member(org["tenant_id"], ["TENANT_SECURITY_ADMIN"])
    member = _member(org["tenant_id"], ["CONTROL_OWNER"], password=f"Member-{TAG}-Pw1")
    tok = _token(client, member)
    r = _deactivate(client, H(tsa["id"]), member["id"], platform=False)
    assert r.status_code == 200, r.text
    assert r.json() == {"principal_id": member["id"], "display_name": "Lifecycle Member", "actor_type": "HUMAN",
                        "tenant_id": org["tenant_id"], "status": "DEACTIVATED", "sessions_revoked": 1}
    assert client.get("/api/auth/session", headers=tok).status_code == 401
    assert _login(client, member).status_code == 401
    [(actor, tenant, prior, new, reason)] = _audit("account.deactivated", member["id"])
    assert (actor, tenant, prior, new) == (tsa["id"], org["tenant_id"], "ACTIVE", "DEACTIVATED")
    assert "(1 session(s) revoked); authority " in reason
    r = _reactivate(client, H(tsa["id"]), member["id"], platform=False)
    assert (r.status_code, r.json()["status"], r.json()["sessions_revoked"]) == (200, "ACTIVE", 0)
    assert _login(client, member).status_code == 200
    assert len(_audit("account.reactivated", member["id"])) == 1


def test_a_security_admin_reaches_neither_itself_nor_admin_accounts_nor_other_organisations(client, root):
    org, other = _org(client, root), _org(client, root)
    tsa = _member(org["tenant_id"], ["TENANT_SECURITY_ADMIN"])
    peer = _member(org["tenant_id"], ["TENANT_SECURITY_ADMIN"])
    outsider = _member(other["tenant_id"], ["CONTROL_OWNER"])
    before, denied = db_fingerprint(), denials(tsa["id"])
    for pid, status in ((tsa["id"], 403), (org["admins"][0]["id"], 403), (peer["id"], 403), (outsider["id"], 404),
                        ("no-such-principal", 404)):
        r = _deactivate(client, H(tsa["id"]), pid, platform=False)
        assert r.status_code == status, (pid, r.text)
    assert db_fingerprint() == before and denials(tsa["id"]) - denied == 3
    assert {_status(p) for p in (tsa["id"], org["admins"][0]["id"], peer["id"], outsider["id"])} == {"ACTIVE"}


@pytest.mark.parametrize("roles", [["CONTROL_OWNER"], ["TENANT_OWNER"], ["CCO"]])
def test_roles_without_manage_role_assignments_cannot_use_the_tenant_routes(client, root, roles):
    org = _org(client, root)
    caller, target = _member(org["tenant_id"], roles), _member(org["tenant_id"], ["CONTROL_OWNER"])
    before = db_fingerprint()
    for call in (_deactivate, _reactivate):
        assert call(client, H(caller["id"]), target["id"], platform=False).status_code == 403
    assert db_fingerprint() == before


@pytest.mark.parametrize("reason", ["   ", " \t\n ", " ab "])
def test_blank_or_padded_reasons_are_refused_on_every_status_route(client, root, reason):
    """The reason is trimmed before its 3-500 character check, as revoke_org_admin trims it: whitespace alone, or a
    reason that reaches 3 characters only through padding, is 422 with nothing written (no blank audit reason), on the
    platform and tenant deactivation and reactivation routes alike."""
    org = _org(client, root, admins=2)
    admin, tsa = org["admins"][1]["id"], _member(org["tenant_id"], ["TENANT_SECURITY_ADMIN"])
    member = _member(org["tenant_id"], ["CONTROL_OWNER"])["id"]
    routes = ((_confirm(client, "principal.deactivate", admin, reason), admin, True), (H(tsa["id"]), member, False))
    before = db_fingerprint()
    for _ in range(2):  # a refused request does not spend its confirmation: the same request is refused the same way
        for headers, pid, platform in routes:  # again, never as a confirmation already used
            r = _deactivate(client, headers, pid, reason, platform=platform)
            assert r.status_code == 422, r.text
    assert db_fingerprint() == before
    # the confirmation is for that body only (security review D2), so the valid request gets its own
    for headers, pid, platform in ((root["headers"], admin, True), (H(tsa["id"]), member, False)):
        assert _deactivate(client, headers, pid, platform=platform).status_code == 200
    routes = ((_confirm(client, "principal.reactivate", admin, reason), admin, True), (H(tsa["id"]), member, False))
    before = db_fingerprint()
    for headers, pid, platform in routes:
        r = _reactivate(client, headers, pid, reason, platform=platform)
        assert r.status_code == 422, r.text
    assert db_fingerprint() == before
    assert {_status(admin), _status(member)} == {"DEACTIVATED"}


# ============================================================================================= BE-02: PostgreSQL races
@pytest.mark.parametrize("first", ["deactivation", "sign-in"])
def test_deactivation_and_sign_in_serialise_on_the_credential(client, root, monkeypatch, pg, first):
    from app import auth, iam
    from app.main import app
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    held, release, state = threading.Event(), threading.Event(), {}
    if first == "deactivation":
        real = iam.end_sessions

        def hold(db, principal_id):  # the credential row is locked by now
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
            return real(db, principal_id)
        monkeypatch.setattr(iam, "end_sessions", hold)
    else:
        real_check = auth.check_password

        def hold(password, stored):  # sign-in has locked the credential and read the status; now it checks the password
            if password == b["pw"] and stored != auth._DUMMY_HASH and not held.is_set():
                held.set()
                assert release.wait(60)
            return real_check(password, stored)
        monkeypatch.setattr(auth, "check_password", hold)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    h = _confirm(client, "principal.deactivate", b["id"])
    t_deact = threading.Thread(target=lambda: out.__setitem__("deact", _deactivate(c, h, b["id"])),
                               daemon=True)
    t_login = threading.Thread(target=lambda: out.__setitem__("login", _login(c, b)), daemon=True)
    first_t, second_t = (t_deact, t_login) if first == "deactivation" else (t_login, t_deact)
    try:
        first_t.start()
        assert held.wait(60)
        second_t.start()
        if first == "deactivation":
            waiting = _wait_until_blocked(state["pid"], second_t.is_alive)
        else:
            from app.db import AdminSession
            deadline, waiting = time.monotonic() + 60, []
            with AdminSession() as admin:
                while time.monotonic() < deadline and not waiting:
                    waiting = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
                                                 "AND cardinality(pg_blocking_pids(pid)) > 0")).scalars().all()
                    admin.rollback()
                    time.sleep(0.02)
        assert len(waiting) == 1, "the second request must queue behind the first on the credential row"
    finally:
        release.set()
        t_deact.join(60)
        t_login.join(60)
    assert out["deact"].status_code == 200, out["deact"].text
    assert _status(b["id"]) == "DEACTIVATED" and _live(b["id"]) == 0
    if first == "deactivation":
        assert (out["login"].status_code, out["login"].json()["detail"]) == (401, SIGN_IN_FAILED)
    else:  # the sign-in committed its session first; the deactivation then revoked it
        assert out["login"].status_code == 200
        tok = {"Authorization": f"Bearer {out['login'].json()['token']}"}
        assert client.get("/api/auth/session", headers=tok).status_code == 401
        assert "(1 session(s) revoked)" in _audit("account.deactivated", b["id"])[0][4]


def test_two_deactivations_cannot_leave_an_active_organisation_without_an_admin(client, root, monkeypatch, pg):
    from app.main import app
    from app.routers import platform as plat
    org = _org(client, root, admins=2)
    a, b = (x["id"] for x in org["admins"])
    held, release, state = threading.Event(), threading.Event(), {}
    real = plat.set_account_status

    def hold(db, principal, status, **kw):  # the first passed the zero-admin check under the organisation lock
        if not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return real(db, principal, status, **kw)
    monkeypatch.setattr(plat, "set_account_status", hold)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    # The second removal comes from another Super Admin: one Super Admin's writes already queue on its own security
    # key's row, which would hide the organisation lock under test.
    from platform_helpers import proof, second_super_admin
    other = second_super_admin(client)
    ha = _confirm(client, "principal.deactivate", a)
    hb = {**other["headers"], "X-Step-Up": proof(client, other, "principal.deactivate", b, json={"reason": REASON})}
    ta = threading.Thread(target=lambda: out.__setitem__("a", _deactivate(c, ha, a)), daemon=True)
    tb = threading.Thread(target=lambda: out.__setitem__("b", _deactivate(c, hb, b)), daemon=True)
    try:
        ta.start()
        assert held.wait(60)
        tb.start()
        assert len(_wait_until_blocked(state["pid"], tb.is_alive)) == 1
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert out["a"].status_code == 200, out["a"].text
    assert (out["b"].status_code, out["b"].json()["detail"]) == (409, LAST_ADMIN)
    assert (_status(a), _status(b)) == ("DEACTIVATED", "ACTIVE")


# ==================================================================================== BE-01: revocation (service level)
_SESSIONS: dict[str, str] = {}  # actor -> its key-confirmed session (the module's Super Admin)


def _session(actor_id: str, *, stepped_up: bool) -> str:
    """A session row for `actor_id`, as sign-in and (if `stepped_up`) a WebAuthn step-up leave it."""
    from datetime import datetime, timedelta, timezone
    from app.db import AdminSession
    from app.models import AuthSession
    now = datetime.now(timezone.utc)
    with AdminSession() as admin:
        sess = AuthSession(actor_id=actor_id, token_hash=secrets.token_hex(32), expires_at=now + timedelta(hours=12),
                           step_up_at=now if stepped_up else None)
        admin.add(sess)
        admin.commit()
        return sess.session_id


def _ctx(actor_id: str, *, session_id: str | None = None, step_up_proof: str | None = None):
    """The request context get_ctx builds for `actor_id`: under `session_id`, or the key-confirmed session of the
    module's Super Admin, or (anyone else) no session, as the development identity header gives; with the request's
    X-Step-Up confirmation, if any."""
    from app.db import SessionLocal, capability, set_principal
    from app.models import Actor
    from app.security import Ctx
    sid = session_id or _SESSIONS.get(actor_id)
    db = SessionLocal()
    with capability(db, "auth"):
        actor = db.get(Actor, actor_id)
    set_principal(db, actor.tenant_id, actor.actor_id, sid)
    return Ctx(db=db, actor=actor, route="TEST platform.revoke_org_admin", step_up_proof=step_up_proof)


def _revocation_proof(principal_id: str) -> str:
    """The module Super Admin's WebAuthn confirmation of revoking `principal_id` (taken before a fingerprint)."""
    from platform_helpers import proof
    return proof(_ROOT["client"], _ROOT, "organisation.revoke_admin", principal_id)


def _revoke(actor_id: str, tenant_id: str, principal_id: str, reason: str = "Left the company", *,
            proof: str | None = None):
    from app.routers.platform import revoke_org_admin
    if proof is None and actor_id == _ROOT.get("id"):
        proof = _revocation_proof(principal_id)
    ctx = _ctx(actor_id, step_up_proof=proof)
    try:
        out = revoke_org_admin(ctx, tenant_id, principal_id, reason)
        ctx.db.commit()
        return out
    finally:
        ctx.db.close()


def _code(fn) -> tuple[int, object]:
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        fn()
    return e.value.status_code, e.value.detail


def test_revocation_closes_the_role_ends_sessions_and_is_audited(client, root):
    from app.db import AdminSession
    from app.models import Actor, RoleAssignmentEvent
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    tok = _token(client, b)
    out = _revoke(root["id"], org["tenant_id"], b["id"], "  Left the company  ")
    [a] = _owner_assignments(b["id"])
    assert out == {"principal_id": b["id"], "revoked_assignments": [a.assignment_id], "sessions_revoked": 1}
    assert (a.status, a.revoked_by, a.revoke_reason) == ("REVOKED", root["id"], "Left the company")
    assert a.valid_to is not None and a.revoked_record_seq is not None
    with AdminSession() as db:
        events = db.execute(select(RoleAssignmentEvent.event_type).where(
            RoleAssignmentEvent.assignment_id == a.assignment_id).order_by(RoleAssignmentEvent.record_seq)).scalars().all()
        assert events == ["ASSIGNED", "REVOKED"]
        assert db.get(Actor, b["id"]).roles == [] and db.get(Actor, b["id"]).status == "ACTIVE"
    [(actor, tenant, prior, new, reason)] = _audit("role.revoked", a.assignment_id)
    assert (actor, tenant, prior, new) == (root["id"], org["tenant_id"], "ACTIVE", "REVOKED")
    assert reason.startswith("TENANT_OWNER for ") and reason.endswith("; Left the company")
    [(actor, tenant, prior, new, reason)] = _audit("organisation.admin_revoked", b["id"])
    assert (actor, tenant, prior, new, reason) == (root["id"], org["tenant_id"], "TENANT_OWNER", "REVOKED",
                                                   f"Left the company (1 session(s) revoked); session "
                                                   f"{_SESSIONS[root['id']]}")  # BE-01 F1 (D5): the session acting
    assert client.get("/api/auth/session", headers=tok).status_code == 401 and _live(b["id"]) == 0
    admins = client.get(f"/api/platform/organisations/{org['tenant_id']}", headers=root["headers"]).json()["admins"]
    assert [x["actor_id"] for x in admins] == [org["admins"][0]["id"]]


@pytest.mark.parametrize("reason", [None, "", "   ", "ab", "x" * 501])
def test_revocation_needs_a_reason(client, root, reason):
    org = _org(client, root, admins=2)
    x = _revocation_proof(org["admins"][1]["id"])
    before = db_fingerprint()
    assert _code(lambda: _revoke(root["id"], org["tenant_id"], org["admins"][1]["id"], reason, proof=x))[0] == 422
    assert db_fingerprint() == before


def test_revocation_keeps_an_admin_in_an_active_organisation(client, root):
    org = _org(client, root)
    a = org["admins"][0]["id"]
    x = _revocation_proof(a)
    before = db_fingerprint()
    assert _code(lambda: _revoke(root["id"], org["tenant_id"], a, proof=x)) == (409, LAST_ADMIN)
    assert db_fingerprint() == before
    assert post(client, root, f"/api/platform/organisations/{org['tenant_id']}/status",
                json={"status": "SUSPENDED", "reason": "Offboarding"}).status_code == 200
    assert _revoke(root["id"], org["tenant_id"], a)["sessions_revoked"] == 0


def test_revocation_authorisation_and_scope(client, root):
    org, other = _org(client, root, admins=2), _org(client, root, admins=2)
    b = org["admins"][1]["id"]
    member = _member(org["tenant_id"], ["CONTROL_OWNER"])
    analyst = _member(None, ["CONTENT_ANALYST"])
    cases = [(tenant, pid, _revocation_proof(pid)) for tenant, pid in (
        (other["tenant_id"], b), (org["tenant_id"], member["id"]), (org["tenant_id"], "nobody"))]
    x = _revocation_proof(b)
    before = db_fingerprint()
    assert _code(lambda: _revoke(org["admins"][0]["id"], org["tenant_id"], b))[0] == 403  # PLATFORM_FUNCTION
    assert _code(lambda: _revoke(analyst["id"], org["tenant_id"], b))[0] == 403  # no manage_organisations
    for tenant, pid, proof in cases:
        assert _code(lambda: _revoke(root["id"], tenant, pid, proof=proof)) == (404, "Organisation Admin not found")
    assert _code(lambda: _revoke(root["id"], "no-such-organisation", b, proof=x)) == (404, "Organisation not found")
    assert db_fingerprint() == before
    assert [a.status for a in _owner_assignments(b)] == ["ACTIVE"]


def test_a_revocation_failure_rolls_everything_back(client, root, monkeypatch):
    from app.routers import platform as plat
    org = _org(client, root, admins=2)
    b = org["admins"][1]
    _token(client, b)

    def failing(db, principal_id):
        raise RuntimeError("probe: failure after the role was closed")
    monkeypatch.setattr(plat, "end_sessions", failing)
    x = _revocation_proof(b["id"])
    before = db_fingerprint()
    with pytest.raises(RuntimeError, match="probe"):
        _revoke(root["id"], org["tenant_id"], b["id"], proof=x)
    assert db_fingerprint() == before and _live(b["id"]) == 1


def test_concurrent_revocations_keep_one_admin(client, root, monkeypatch, pg):
    from app.routers import platform as plat
    org = _org(client, root, admins=2)
    a, b = (x["id"] for x in org["admins"])
    held, release, state = threading.Event(), threading.Event(), {}
    real = plat.close_assignment

    def hold(db, assignment, **kw):  # the first passed the zero-admin check under the organisation lock
        if not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return real(db, assignment, **kw)
    monkeypatch.setattr(plat, "close_assignment", hold)
    out: dict = {}
    # The second revocation comes from another Super Admin (its own key row; see above).
    from platform_helpers import proof, second_super_admin
    other = second_super_admin(client)
    _SESSIONS[other["id"]] = _session_of(other["headers"])
    by = {a: (root["id"], _revocation_proof(a)), b: (other["id"], proof(client, other, "organisation.revoke_admin", b))}

    def run(key, pid):
        try:
            out[key] = _revoke(by[pid][0], org["tenant_id"], pid, proof=by[pid][1])
        except Exception as e:  # noqa: BLE001 - the refusal is the expected outcome for one of them
            out[key] = e
    ta, tb = threading.Thread(target=run, args=("a", a), daemon=True), threading.Thread(target=run, args=("b", b),
                                                                                         daemon=True)
    try:
        ta.start()
        assert held.wait(60)
        tb.start()
        assert len(_wait_until_blocked(state["pid"], tb.is_alive)) == 1
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert isinstance(out["a"], dict)
    assert (getattr(out["b"], "status_code", None), getattr(out["b"], "detail", None)) == (409, LAST_ADMIN)
    assert [x.status for x in _owner_assignments(a)] == ["REVOKED"]
    assert [x.status for x in _owner_assignments(b)] == ["ACTIVE"]


def test_the_service_refuses_without_a_step_up_and_writes_nothing(client, root):
    """SA1 BE-01 "manage_organisations + step-up": the service makes the decision too, so it cannot be called around
    its route. Since migration 0020 that decision needs a WebAuthn confirmation of revoking this very admin: a stepped-up
    session alone, or a confirmation of revoking someone else, is refused. The route is tested in
    test_step_up_webauthn.py, the confirmation itself in test_platform_admin_security.py."""
    from app.routers.platform import REVOKE_ORG_ADMIN, revoke_org_admin
    assert REVOKE_ORG_ADMIN.step_up and REVOKE_ORG_ADMIN.permissions == ("manage_organisations",)
    assert (REVOKE_ORG_ADMIN.step_up_action, REVOKE_ORG_ADMIN.step_up_subject) == ("organisation.revoke_admin",
                                                                                   "actor_id")
    org = _org(client, root, admins=2)
    a, b = org["admins"]
    _token(client, b)
    ctx = _ctx(root["id"], session_id=_session(root["id"], stepped_up=True))
    try:
        before, refused = db_fingerprint(), denials(root["id"])
        status, detail = _code(lambda: revoke_org_admin(ctx, org["tenant_id"], b["id"], "Left the company"))
    finally:
        ctx.db.close()
    assert (status, detail["error"], detail["action"], detail["subject_id"]) == (
        403, "STEP_UP_REQUIRED", "organisation.revoke_admin", b["id"])
    assert db_fingerprint() == before and denials(root["id"]) == refused + 1
    # a confirmation of revoking another admin does not revoke this one
    ctx = _ctx(root["id"], step_up_proof=_revocation_proof(a["id"]))
    try:
        status, detail = _code(lambda: revoke_org_admin(ctx, org["tenant_id"], b["id"], "Left the company"))
    finally:
        ctx.db.close()
    assert (status, detail["error"]) == (403, "STEP_UP_FAILED")
    assert [x.status for x in _owner_assignments(b["id"])] == ["ACTIVE"] and _live(b["id"]) == 1
