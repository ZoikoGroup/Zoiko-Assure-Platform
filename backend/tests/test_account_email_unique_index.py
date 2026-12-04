"""SA5 BE-03: email uniqueness enforced by the database (migration 0014; app/models.py ACTOR_EMAIL_INDEX).

Authority: SA5 Backend Implementation Approval (Vijay Kumar, 3 December 2026) item 3, with SA1 section 6 BE-03 "Unique
index on lower(org_actor.email), with an IntegrityError mapped to 409".

Pinned here:
  * below the API, the index refuses a second account whose email equals another's once lower-cased, in the same
    organisation, another one, or none (platform staff); NULL emails are not compared;
  * the index compares lower(email) only: surrounding whitespace is not removed by it (the API trims before it writes;
    a trimming rule in the database is an open normalisation decision);
  * the API maps a violation of this index, and only of this index, to the existing 409, after rolling the whole
    request back (organisation, entity and subject included);
  * PostgreSQL: with the API's own address lock disabled, two concurrent creations of one address still leave exactly
    one account; the second waits on the index entry of the first's uncommitted row and is answered 409;
  * migration 0014 refuses, changing nothing and naming no address, while duplicates exist; it applies once they are
    gone; 0015 refuses to downgrade while an account is DEACTIVATED.
"""
from __future__ import annotations

import secrets
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
DOMAIN = "email-index.example"
TAKEN = "An account with this email already exists"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module and signed in."""
    from app.accounts import bootstrap_accounts
    from app.auth import generate_password
    from app.db import AdminSession
    email, pw = f"root.{TAG}@{DOMAIN}", generate_password()
    with AdminSession() as db:
        bootstrap_accounts(db, {"ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": email, "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": pw})
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"headers": {"Authorization": f"Bearer {r.json()['token']}"}}


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _addr() -> str:
    return f"user.{next(_n)}.{TAG}@{DOMAIN}"


def _create(c, root, name: str, email: str):
    return c.post("/api/platform/organisations", headers=root["headers"],
                  json={"legal_name": name, "entity": {"legal_name": f"{name} Ltd", "country": "GB"},
                        "admin": {"display_name": "Index Probe Admin", "email": email}})


def _org(client, root) -> str:
    r = _create(client, root, f"Index Org {TAG} {next(_n)}", _addr())
    assert r.status_code == 201, r.text
    return r.json()["tenant_id"]


def _holders(email: str) -> list:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.execute(select(Actor.actor_id).where(func.lower(Actor.email) == email.lower())).all()


def _named(legal_name: str) -> int:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Tenant).where(Tenant.legal_name == legal_name)).scalar()


def _insert(db, email, tenant_id=None):
    from app.models import Actor
    db.add(Actor(tenant_id=tenant_id, actor_type="HUMAN", display_name="Index Probe", email=email, roles=[]))
    db.flush()


def _index_named(exc: IntegrityError) -> bool:
    from app.models import ACTOR_EMAIL_INDEX
    name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return name == ACTOR_EMAIL_INDEX or ACTOR_EMAIL_INDEX in str(exc.orig)


# ------------------------------------------------------------------------------------- the index itself (both engines)
@pytest.mark.parametrize("second", ["same-organisation", "other-organisation", "platform"])
def test_the_index_refuses_a_letter_case_variant_in_any_scope(client, root, second):
    from app.db import AdminSession
    a, b = _org(client, root), _org(client, root)
    email = _addr()
    with AdminSession() as db:
        _insert(db, email, a)
        with pytest.raises(IntegrityError) as e:
            _insert(db, email.upper(), {"same-organisation": a, "other-organisation": b, "platform": None}[second])
        assert _index_named(e.value)
        db.rollback()
    assert _holders(email) == []


def test_the_index_does_not_trim_and_ignores_missing_emails(client, root):
    """What the index alone decides: whitespace variants are different values to it (the API trims before writing), and
    accounts without an email are never compared. Rolled back: nothing is left behind."""
    from app.db import AdminSession
    org, email = _org(client, root), _addr()
    with AdminSession() as db:
        _insert(db, email, org)
        _insert(db, f"  {email.upper()} ", org)  # accepted by the index
        _insert(db, None, org)
        _insert(db, None, org)
        db.rollback()
    assert _holders(email) == []


def test_only_this_index_is_recognised_as_the_email_conflict():
    from app.routers.platform import _email_index_violation
    pg_named = lambda name: IntegrityError("INSERT", {}, SimpleNamespace(diag=SimpleNamespace(constraint_name=name)))  # noqa: E731
    assert _email_index_violation(pg_named("uq_org_actor_email_lower"))
    assert not _email_index_violation(pg_named("org_actor_pkey"))
    sqlite = lambda msg: IntegrityError("INSERT", {}, Exception(msg))  # noqa: E731
    assert _email_index_violation(sqlite("UNIQUE constraint failed: index 'uq_org_actor_email_lower'"))
    assert not _email_index_violation(sqlite("UNIQUE constraint failed: org_actor.actor_id"))


# --------------------------------------------------------------------------- the API's mapping to 409 (both engines)
@pytest.mark.parametrize("path", ["create", "appoint"])
def test_an_index_violation_is_the_existing_409_and_rolls_the_request_back(client, root, monkeypatch, path):
    """The address check is bypassed (as for any writer the check does not cover), so the insert itself meets the index.
    The answer is the address check's own 409, and nothing the request wrote before the insert survives."""
    from app.routers import platform as plat
    org, email = _org(client, root), _addr()
    r = client.post(f"/api/platform/organisations/{org}/admins", headers=root["headers"],
                    json={"display_name": "Holder", "email": email})
    assert r.status_code == 201, r.text
    monkeypatch.setattr(plat, "_email_taken", lambda db, address: False)
    name = f"Index Refused {TAG} {next(_n)}"
    before = db_fingerprint()
    rr = (_create(client, root, name, email.upper()) if path == "create" else
          client.post(f"/api/platform/organisations/{org}/admins", headers=root["headers"],
                      json={"display_name": "Second", "email": f" {email.upper()} "}))
    assert rr.status_code == 409, rr.text
    assert rr.json()["detail"] == TAKEN
    assert db_fingerprint() == before
    assert len(_holders(email)) == 1 and _named(name) == 0


def test_another_integrity_error_is_not_turned_into_the_email_409(client, root, monkeypatch):
    from app.routers import platform as plat
    org = _org(client, root)
    monkeypatch.setattr(plat, "_email_index_violation", lambda e: False)
    monkeypatch.setattr(plat, "_email_taken", lambda db, address: False)
    email = _addr()
    assert client.post(f"/api/platform/organisations/{org}/admins", headers=root["headers"],
                       json={"display_name": "Holder", "email": email}).status_code == 201
    c = TestClient(client.app, raise_server_exceptions=False)
    r = c.post(f"/api/platform/organisations/{org}/admins", headers=root["headers"],
               json={"display_name": "Second", "email": email})
    assert r.status_code == 500  # not answered as a duplicate address unless it is this index
    assert len(_holders(email)) == 1


# --------------------------------------------------------------------- concurrency without the address lock (PostgreSQL)
def test_the_index_alone_keeps_one_account_when_two_creations_race(client, root, monkeypatch, pg):
    from app.db import AdminSession
    from app.main import app
    from app.routers import platform as plat
    monkeypatch.setattr(plat, "xact_lock", lambda *a, **k: None)  # the API's own serialisation is off: the index decides
    email = _addr()
    names = {"A": f"Race Index A {TAG}", "B": f"Race Index B {TAG}"}
    held, release, guard = threading.Event(), threading.Event(), threading.Lock()
    pids: dict[str, int] = {}
    real_check, real_provision = plat._email_taken, plat.provision_roles

    def check(db, address):
        with guard:
            role = "B" if "A" in pids else "A"
            pids[role] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            db.info["probe_role"] = role
        return real_check(db, address)

    def provision(db, actor, *a, **k):  # runs right after the account row was inserted (still uncommitted)
        if db.info.get("probe_role") == "A":
            held.set()
            assert release.wait(60)
        return real_provision(db, actor, *a, **k)
    monkeypatch.setattr(plat, "_email_taken", check)
    monkeypatch.setattr(plat, "provision_roles", provision)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    ta = threading.Thread(target=lambda: out.__setitem__("A", _create(c, root, names["A"], email)), daemon=True)
    tb = threading.Thread(target=lambda: out.__setitem__("B", _create(c, root, names["B"], email.upper())), daemon=True)
    waiting = None
    try:
        ta.start()
        assert held.wait(60), "A never inserted its account"
        tb.start()
        deadline = time.monotonic() + 60
        with AdminSession() as admin:
            while time.monotonic() < deadline and tb.is_alive():
                if "B" in pids and admin.execute(text("SELECT :a = ANY(pg_blocking_pids(:b))"),
                                                 {"a": pids["A"], "b": pids["B"]}).scalar():
                    waiting = admin.execute(text("SELECT locktype FROM pg_locks WHERE pid = :b AND NOT granted"),
                                            {"b": pids["B"]}).scalars().all()
                    break
                admin.rollback()
                time.sleep(0.02)
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert waiting == ["transactionid"], "B must wait on A's uncommitted index entry, not on an advisory lock"
    assert out["A"].status_code == 201, out["A"].text
    assert out["B"].status_code == 409 and out["B"].json()["detail"] == TAKEN
    assert len(_holders(email)) == 1
    assert _named(names["A"]) == 1 and _named(names["B"]) == 0


# ------------------------------------------------------------------------------------------- migrations (PostgreSQL)
@pytest.fixture
def schema(pg):
    from app.db import admin_engine
    name = "za_sa5_" + secrets.token_hex(4)
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{name}"')
    yield name
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')  # this test's throwaway schema only


def _up(schema, target="head"):
    from app import migrate
    return migrate.upgrade(target, schema=schema, provision_role=False)


def _sql(schema, sql, **params):
    from app.db import admin_engine
    with admin_engine.begin() as c:
        c.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        return c.execute(text(sql), params)


def test_0014_refuses_over_duplicates_without_naming_them_and_applies_once_they_are_gone(schema):
    from app import migrate
    _up(schema, "0013")
    first, second = f"Dup.{TAG}@{DOMAIN}", f"dup.{TAG}@{DOMAIN}"
    for i, email in enumerate((first, second)):
        _sql(schema, "INSERT INTO org_actor (actor_id, actor_type, display_name, email, roles) "
                     "VALUES (:i, 'HUMAN', 'Dup', :e, '[]')", i=f"dup-{i}", e=email)
    with pytest.raises(RuntimeError, match=r"Refusing to apply 0014: 1 email address\(es\)") as e:
        _up(schema)
    assert first.lower() not in str(e.value).lower()
    st = migrate.status(schema=schema)
    assert (st.kind, st.revision) == (migrate.BEHIND, "0013")  # nothing applied, 0015 included
    assert _sql(schema, "SELECT count(*) FROM org_actor").scalar() == 2  # no account touched
    _sql(schema, "DELETE FROM org_actor WHERE actor_id = 'dup-1'")  # test-only remediation in this throwaway schema
    _, after = _up(schema)
    assert (after.kind, after.revision) == (migrate.CURRENT, migrate.head_revision())
    with pytest.raises(Exception, match="uq_org_actor_email_lower"):
        _sql(schema, "INSERT INTO org_actor (actor_id, actor_type, display_name, email, roles) "
                     "VALUES ('dup-2', 'HUMAN', 'Dup', :e, '[]')", e=second.upper())


def test_0015_downgrade_refuses_while_an_account_is_deactivated_and_both_revisions_round_trip(schema):
    from app import migrate
    _up(schema)
    _sql(schema, "INSERT INTO org_actor (actor_id, actor_type, display_name, email, roles, status) "
                 "VALUES ('off-1', 'HUMAN', 'Off', :e, '[]', 'DEACTIVATED')", e=f"off.{TAG}@{DOMAIN}")
    with pytest.raises(RuntimeError, match=r"Refusing to downgrade 0015: 1 account\(s\) are DEACTIVATED"):
        migrate.downgrade("0013", confirm=True, schema=schema)
    assert migrate.status(schema=schema).revision == migrate.head_revision()
    assert _sql(schema, "SELECT status FROM org_actor WHERE actor_id = 'off-1'").scalar() == "DEACTIVATED"
    with pytest.raises(Exception, match="ck_org_actor_status"):
        _sql(schema, "UPDATE org_actor SET status = 'SUSPENDED' WHERE actor_id = 'off-1'")
    _sql(schema, "UPDATE org_actor SET status = 'ACTIVE' WHERE actor_id = 'off-1'")
    assert migrate.downgrade("0013", confirm=True, schema=schema).revision == "0013"
    cols = _sql(schema, "SELECT column_name FROM information_schema.columns WHERE table_schema = :s "
                        "AND table_name = 'org_actor'", s=schema).scalars().all()
    idx = _sql(schema, "SELECT indexname FROM pg_indexes WHERE schemaname = :s AND tablename = 'org_actor'",
               s=schema).scalars().all()
    assert "status" not in cols and "uq_org_actor_email_lower" not in idx
    _, after = _up(schema)
    assert after.revision == migrate.head_revision()
