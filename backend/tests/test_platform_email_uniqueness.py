"""Account email uniqueness on the Super Admin registry paths (routers/platform.py ``_email_taken``; SA1 BE-03).

Behaviour as implemented (the uniqueness policy itself is not an approved contract): creating an organisation and
appointing an Organisation Admin refuse an address that any account already uses, in any organisation or none, compared
after trimming and lower-casing, with 409 "An account with this email already exists". A refusal writes nothing.

Pinned here:
  * a letter-case variant is the same address, whether in the request or in a stored row; an address held in another
    organisation, or by a Zoiko platform account, is refused as well; the refused request writes nothing
    (db_fingerprint);
  * concurrent requests for one address are serialised (PostgreSQL only; SQLite serialises writers itself). Request A
    is held just after its check found the address free. Request B, for the same address in other letter case, then
    queues behind A on the address lock (read from pg_blocking_pids and pg_locks while A is held, never inferred from
    timing). Once A has committed, B is refused and writes nothing, and exactly one account holds the address.

The database itself enforces the rule since migration 0014 (SA5 BE-03, approved 3 December 2026: unique index on
lower(email)); tests/test_account_email_unique_index.py pins the index. Still open: normalisation beyond trim and
lower-case (the index does not trim), and whether the address lock stays now that the index exists.
"""
from __future__ import annotations

import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
DOMAIN = "email-unique.example"
TAKEN = "An account with this email already exists"
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def root(client):
    """A Super Admin bootstrapped for this module and signed in with its password and security key; each platform
    write carries a WebAuthn confirmation (security review D2, tests/platform_helpers.py)."""
    from platform_helpers import super_admin
    who = super_admin(client, f"root.{TAG}@{DOMAIN}")
    assert client.get("/api/me", headers=who["headers"]).json()["permissions"] == ["manage_organisations"]
    return who


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Concurrent transactions. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _creation(name: str, email: str) -> dict:
    return {"legal_name": name, "entity": {"legal_name": f"{name} Ltd", "country": "GB"},
            "admin": {"display_name": "Probe Admin", "email": email}}


def _appointment(email: str) -> dict:
    return {"display_name": "Probe Admin", "email": email}


def _create(c, root, name: str, email: str, *, proof: str | None = None):
    """Create an organisation; `proof`: a confirmation issued beforehand for this very body (default: one issued now)."""
    from platform_helpers import proof as confirm
    body = _creation(name, email)
    return c.post("/api/platform/organisations",
                  headers={**root["headers"], "X-Step-Up": proof or confirm(c, root, "organisation.create", json=body)},
                  json=body)


def _appoint(c, root, tenant_id: str, email: str, *, proof: str | None = None):
    """Appoint (or, for an organisation with an active admin, ask to appoint) an admin; `proof` as for _create."""
    from platform_helpers import proof as confirm
    body = _appointment(email)
    return c.post(f"/api/platform/organisations/{tenant_id}/admins",
                  headers={**root["headers"],
                           "X-Step-Up": proof or confirm(c, root, "organisation.appoint_admin", tenant_id, json=body)},
                  json=body)


def _confirmation(client, who, path: str, tenant_id: str | None, name: str, email: str) -> str:
    """A confirmation issued beforehand for the create (organisation `name`) or appointment of `email`, for exactly the
    body _create or _appoint will send."""
    from platform_helpers import proof
    return (proof(client, who, "organisation.create", json=_creation(name, email)) if path == "create" else
            proof(client, who, "organisation.appoint_admin", tenant_id, json=_appointment(email)))


def _org(client, root) -> str:
    """A fresh organisation (its first admin has an address of its own)."""
    n = next(_n)
    r = _create(client, root, f"Uniqueness Org {TAG} {n}", f"first.{n}.{TAG}@{DOMAIN}")
    assert r.status_code == 201, r.text
    return r.json()["tenant_id"]


def _holders(email: str) -> list[tuple[str, str | None]]:
    """(actor_id, tenant_id) of every account using `email`, compared case-insensitively."""
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(select(Actor.actor_id, Actor.tenant_id)
                                             .where(func.lower(Actor.email) == email.lower()))]


def _people(tenant_id: str) -> int:
    from app.db import AdminSession
    from app.models import Actor
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Actor).where(Actor.tenant_id == tenant_id)).scalar()


def _named(legal_name: str) -> int:
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(Tenant).where(Tenant.legal_name == legal_name)).scalar()


def _refused(r) -> None:
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == TAKEN


# ------------------------------------------------------------------------------------------- sequential (both engines)
@pytest.mark.parametrize("path", ["create", "appoint"])
@pytest.mark.parametrize("holder", ["letter_case_variant", "other_organisation", "platform_account", "stored_in_mixed_case"])
def test_an_address_already_in_use_is_refused_with_409_and_nothing_is_written(client, root, path, holder):
    n = next(_n)
    held_in = _org(client, root)
    if holder == "platform_account":
        held, asked = root["email"], root["email"].upper()
    elif holder == "stored_in_mixed_case":
        # Every account path here stores the address lower-cased; a row stored otherwise (earlier data, a direct
        # write) still holds its address: the comparison is case-insensitive on both sides.
        from app.db import AdminSession
        from conftest import add_principal
        held = f"Stored.{n}.{TAG.upper()}@Email-Unique.example"
        with AdminSession() as db:
            add_principal(db, actor_id=f"mixed-{TAG}-{n}", tenant_id=held_in, actor_type="HUMAN",
                          display_name="Stored In Mixed Case", email=held)
            db.commit()
        asked = held.lower()
    else:
        held = f"held.{n}.{TAG}@{DOMAIN}"
        from platform_helpers import appoint  # requested, then approved by a second Super Admin (security review D1)
        assert appoint(client, root, held_in, held).status_code == 200
        asked = f"Held.{n}.{TAG.upper()}@Email-Unique.EXAMPLE" if holder == "letter_case_variant" else held
    target = held_in if holder == "letter_case_variant" else _org(client, root)
    holders = _holders(held)
    assert len(holders) == 1
    name = f"Refused Org {TAG} {n}"
    x = _confirmation(client, root, path, target, name, asked)  # issued before the fingerprint: a write of its own
    before = db_fingerprint()
    _refused(_create(client, root, name, asked, proof=x) if path == "create" else
             _appoint(client, root, target, asked, proof=x))
    assert db_fingerprint() == before  # no organisation, account, role, credential, audit row or sequence number
    assert _holders(held) == holders and _named(name) == 0


# ------------------------------------------------------------------------------------- PostgreSQL: concurrent pairs
def _race(client, root, monkeypatch, first: str, second: str) -> dict:
    """Request A (`first`: "create" or "appoint") for a new address is held just after its check found the address free;
    request B (`second`) for the same address in upper case runs meanwhile. Returns both responses, whether B was blocked
    by A and on which kind of lock, and what each side would have created."""
    from app.db import AdminSession
    from app.main import app
    from app.routers import platform as plat
    from platform_helpers import post, second_super_admin
    n = next(_n)
    email = f"race.{n}.{TAG}@{DOMAIN}"
    orgs = {"A": _org(client, root), "B": _org(client, root)}
    for tid in orgs.values():  # no active admin left, so an appointment takes effect at once (security review D1)
        admin = next(a["actor_id"] for a in client.get(f"/api/platform/organisations/{tid}", headers=root["headers"])
                     .json()["admins"])
        assert post(client, root, f"/api/platform/organisations/{tid}/status",
                    json={"status": "SUSPENDED", "reason": "Race probe"}).status_code == 200
        assert post(client, root, f"/api/platform/principals/{admin}/deactivate",
                    json={"reason": "Race probe"}).status_code == 200
    # A and B are two Super Admins, each with a confirmation issued beforehand: one Super Admin's writes queue on its
    # own security key's row, which would serialise them before the address lock under test.
    who = {"A": root, "B": second_super_admin(client)}
    names = {"A": f"Race A {TAG} {n}", "B": f"Race B {TAG} {n}"}
    addresses = {"A": email, "B": email.upper()}
    proofs = {role: _confirmation(client, who[role], kind, orgs[role], names[role], addresses[role])
              for role, kind in (("A", first), ("B", second))}
    people = {k: _people(v) for k, v in orgs.items()}
    c = TestClient(app, raise_server_exceptions=False)  # a deadlock would surface as a 500, not as a test-thread error
    held, release, order = threading.Event(), threading.Event(), threading.Lock()
    pids: dict[str, int] = {}
    real = plat._email_taken

    def taken(db, address):  # runs in the request's worker thread, in the request's own transaction
        with order:
            role = "B" if "A" in pids else "A"
            pids[role] = db.execute(text("SELECT pg_backend_pid()")).scalar()
        out = real(db, address)
        if role == "A":
            held.set()
            assert release.wait(60)
        return out
    monkeypatch.setattr(plat, "_email_taken", taken)

    def call(role, kind):
        address = addresses[role]
        return (_create(c, who[role], names[role], address, proof=proofs[role]) if kind == "create" else
                _appoint(c, who[role], orgs[role], address, proof=proofs[role]))
    out: dict = {}
    a = threading.Thread(target=lambda: out.__setitem__("A", call("A", first)), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__("B", call("B", second)), daemon=True)
    blocked = lock = None
    try:
        a.start()
        assert held.wait(60), "A never reached its hold point"
        b.start()
        deadline = time.monotonic() + 60
        with AdminSession() as admin:
            # B either completes on its own (it needs nothing A holds) or queues behind A; poll for one of the two.
            while time.monotonic() < deadline and b.is_alive():
                if "B" in pids:
                    blocked = admin.execute(text("SELECT :a = ANY(pg_blocking_pids(:b))"),
                                            {"a": pids["A"], "b": pids["B"]}).scalar()
                    if blocked:
                        lock = admin.execute(text("SELECT locktype FROM pg_locks WHERE pid = :b AND NOT granted"),
                                             {"b": pids["B"]}).scalar()
                        break
                admin.rollback()
                time.sleep(0.02)
        assert blocked or not b.is_alive(), "B neither finished nor queued behind A"
    finally:
        release.set()
        a.join(60)
        b.join(60)
    assert not a.is_alive() and not b.is_alive()
    return {"A": out["A"], "B": out["B"], "blocked": bool(blocked), "lock": lock, "email": email, "orgs": orgs,
            "people": people, "names": names}


@pytest.mark.parametrize("first,second", [("create", "create"), ("create", "appoint"), ("appoint", "create"),
                                          ("appoint", "appoint")])
def test_concurrent_requests_for_one_address_are_serialised_and_the_later_is_refused(client, pg, root, monkeypatch,
                                                                                     first, second):
    r = _race(client, root, monkeypatch, first, second)
    assert r["blocked"] and r["lock"] == "advisory"  # B queued on the address lock, before reading anything
    assert r["A"].status_code == 201, r["A"].text
    _refused(r["B"])
    holders = _holders(r["email"])
    assert len(holders) == 1  # exactly one account holds the address
    a_org = r["A"].json()["tenant_id"]
    assert holders[0][1] == a_org  # ... and it is A's
    if first == "appoint":
        assert a_org == r["orgs"]["A"]
    # B wrote nothing: no organisation under its name, no new person in its target organisation.
    assert _named(r["names"]["B"]) == 0
    assert _people(r["orgs"]["B"]) == r["people"]["B"]
