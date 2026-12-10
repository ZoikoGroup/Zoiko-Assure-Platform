"""Demo mode is confined to the synthetic Customer Zero fixture (app/seed.py DEMO_ACCOUNTS; app/auth.py
demo_fixture_account, ensure_demo_credentials and the /auth/demo-accounts list).

The public demo account list shows only the fixture's own sign-in accounts, with values from the fixture definition,
and the demo password is only ever given to those accounts. Real accounts, Super Admins, self-registered, SSO-linked
and deactivated accounts and look-alikes never qualify, and neither does an account under a fixture id that no longer
matches its definition: it fails closed, as does a check that errors or cannot see identity-provider links. Existing
passwords are never replaced. /api/health reports demo mode, which the post-deployment check requires to be off
(tests/test_deploy_healthcheck.py). The real flows are covered too: a self-registered owner and its Super Admin
reviewer (test_self_registration.py) and an account that signs in only through a provider (test_federated_sign_in.py).

Probe accounts live in organisations of their own, and the allowlist is extended only through monkeypatch, so the
fixture's own rows are never changed here.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import select

from conftest import add_principal

# The fixture as verified on 10 December 2026 by seeding a throwaway database: 15 accounts in one organisation or none.
# Changing the allowlist means changing this table deliberately.
CUSTOMER_ZERO = "tenant-zoiko-group"
FIXTURE = {  # id: (organisation, account type)
    "actor-cco": (CUSTOMER_ZERO, "HUMAN"),
    "actor-gc": (CUSTOMER_ZERO, "HUMAN"),
    "actor-analyst": (CUSTOMER_ZERO, "HUMAN"),
    "actor-owner": (CUSTOMER_ZERO, "HUMAN"),
    "actor-audit": (CUSTOMER_ZERO, "HUMAN"),
    "actor-aigov": (CUSTOMER_ZERO, "HUMAN"),
    "actor-admin": (CUSTOMER_ZERO, "HUMAN"),
    "actor-risk": (CUSTOMER_ZERO, "HUMAN"),
    "actor-svc": (CUSTOMER_ZERO, "SERVICE"),
    "actor-agent": (CUSTOMER_ZERO, "AGENT"),
    "actor-ext-auditor": (CUSTOMER_ZERO, "EXTERNAL_AUDITOR"),
    "actor-content-analyst": (None, "HUMAN"),
    "actor-encoder": (None, "HUMAN"),
    "actor-content-legal": (None, "HUMAN"),
    "actor-release": (None, "HUMAN"),
}
SIGN_IN = {aid for aid, (_, kind) in FIXTURE.items() if kind in ("HUMAN", "EXTERNAL_AUDITOR")}


def _tag() -> str:
    return secrets.token_hex(4)


def _organisation(db, tag: str) -> str:
    from app.models import Tenant
    tenant_id = f"tenant-demo-probe-{tag}"
    db.add(Tenant(tenant_id=tenant_id, legal_name=f"Demo Probe Holdings {tag}", contracting_region="UK"))
    db.flush()
    return tenant_id


def _link_identity(db, actor_id: str, tag: str) -> None:
    from app.models import AuthIdentity
    db.add(AuthIdentity(actor_id=actor_id, provider="sso", issuer="https://idp.demo-probe.example",
                        subject=f"probe|{actor_id}|{tag}"))


def _passwords(db) -> dict[str, str]:
    from app.models import AuthCredential
    return dict(db.execute(select(AuthCredential.actor_id, AuthCredential.password_hash)).all())


def _listed(client):
    r = client.get("/api/auth/demo-accounts")
    assert r.status_code == 200, r.text
    return r


# ------------------------------------------------------------------------------------------------ the allowlist
def test_the_allowlist_is_exactly_the_verified_fixture_and_matches_what_was_seeded(client):
    from app.db import AdminSession
    from app.models import Actor, Tenant
    from app.seed import DEMO_ACCOUNTS, DEMO_TENANT_ID, demo_email
    assert {aid: (d.tenant_id, d.actor_type) for aid, d in DEMO_ACCOUNTS.items()} == FIXTURE
    assert DEMO_TENANT_ID == CUSTOMER_ZERO and len(SIGN_IN) == 13
    assert all(demo_email(aid) == f"{aid}@zoiko.example" for aid in FIXTURE)
    with AdminSession() as db:
        assert db.get(Tenant, CUSTOMER_ZERO).legal_name == "Zoiko Group (Customer Zero)"
        for aid, d in DEMO_ACCOUNTS.items():
            a = db.get(Actor, aid)
            assert (a.tenant_id, a.actor_type, a.email, a.display_name) == (
                d.tenant_id, d.actor_type, demo_email(aid), d.display_name), aid


# ------------------------------------------------------------------------------------------------ the public list
def test_the_demo_list_shows_only_fixture_accounts_and_only_fixture_values(client):
    from app.auth import DEMO_PASSWORD, hash_password
    from app.db import AdminSession
    from app.models import ACCOUNT_DEACTIVATED, AuthCredential
    from app.seed import DEMO_ACCOUNTS, demo_email
    tag = _tag()
    with AdminSession() as db:
        tenant_id = _organisation(db, tag)
        owner = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Olivia Owner {tag}",
                              email=f"owner-{tag}@demo-probe.example", roles=["TENANT_OWNER"])
        super_admin = add_principal(db, tenant_id=None, actor_type="HUMAN", display_name=f"Sasha Super {tag}",
                                    email=f"super-{tag}@demo-probe.example", roles=["SUPER_ADMIN"])
        sso = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Sam Federated {tag}",
                            email=f"sso-{tag}@demo-probe.example", roles=["CCO"])
        gone = add_principal(db, tenant_id=tenant_id, actor_type="EXTERNAL_AUDITOR", display_name=f"Gale Gone {tag}",
                             email=f"gone-{tag}@demo-probe.example", roles=[])
        lookalike = add_principal(db, actor_id=f"actor-lookalike-{tag}", tenant_id=tenant_id, actor_type="HUMAN",
                                  display_name=f"Lou Lookalike {tag}", email=f"actor-lookalike-{tag}@zoiko.example",
                                  roles=["CCO"])
        _link_identity(db, sso.actor_id, tag)
        gone.status = ACCOUNT_DEACTIVATED
        probes = (owner, super_admin, sso, gone, lookalike)
        for a in probes:  # each could sign in with a password, so only the rule keeps it off the list
            db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(DEMO_PASSWORD)))
        db.commit()
        private = [a.email for a in probes] + [a.display_name for a in probes]

    r = _listed(client)
    accounts = r.json()["accounts"]
    assert accounts, "the fixture's own sign-in accounts are listed"
    for entry in accounts:  # every value comes from the fixture definition, nothing from the database row
        aid = entry["email"].removesuffix("@zoiko.example")
        assert aid in SIGN_IN, entry
        d = DEMO_ACCOUNTS[aid]
        assert entry == {"email": demo_email(aid), "display_name": d.display_name, "roles": list(d.roles)}
    for leak in (*private, tag, "demo-probe", "Demo Probe Holdings", "Zoiko Group", "Customer Zero", "tenant",
                 "SUPER_ADMIN", "TENANT_OWNER", "actor_type", "password"):
        assert leak not in r.text, leak


@pytest.mark.parametrize("change", [None, "email", "organisation", "type", "name", "deactivated", "identity"])
def test_an_allowlisted_account_that_differs_from_its_definition_gets_nothing(client, monkeypatch, change):
    """Fail closed: an account under an allowlisted id is a demo account only while it matches its definition
    exactly. `None` is the control: the same probe, unchanged, is provisioned and listed."""
    from app import auth, seed
    from app.db import AdminSession
    from app.models import ACCOUNT_DEACTIVATED, AuthCredential
    tag = _tag()
    aid = f"actor-probe-{tag}"
    with AdminSession() as db:
        tenant_id, other_tenant = _organisation(db, tag), _organisation(db, _tag())
        definition = seed.DemoAccount(aid, tenant_id, "HUMAN", f"Pat Probe {tag}", ("CCO",), None)
        actual = {"tenant_id": tenant_id, "actor_type": "HUMAN", "display_name": definition.display_name,
                  "email": seed.demo_email(aid)}
        actual.update({"email": {"email": f"someone-{tag}@real-company.example"},
                       "organisation": {"tenant_id": other_tenant},
                       "type": {"actor_type": "EXTERNAL_AUDITOR"},
                       "name": {"display_name": f"A Real Person {tag}"}}.get(change, {}))
        a = add_principal(db, actor_id=aid, roles=[], **actual)
        if change == "deactivated":
            a.status = ACCOUNT_DEACTIVATED
        if change == "identity":
            _link_identity(db, aid, tag)
        db.commit()
    monkeypatch.setattr(seed, "DEMO_ACCOUNTS", {**seed.DEMO_ACCOUNTS, aid: definition})

    with AdminSession() as db:
        before = _passwords(db)
        auth.ensure_demo_credentials(db)
        after = _passwords(db)
    assert {k: after[k] for k in before} == before  # no existing password is replaced
    assert (aid in after) is (change is None), change

    if change is not None:  # a password of its own (never the demo one) does not put it on the list either
        with AdminSession() as db:
            db.add(AuthCredential(actor_id=aid, password_hash=auth.hash_password(f"Own-Password-{tag}")))
            db.commit()
    text = _listed(client).text
    assert (seed.demo_email(aid) in text) is (change is None), change
    assert change is None or (actual["email"] not in text and actual["display_name"] not in text)


def test_demo_passwords_never_reach_real_sso_only_or_lookalike_accounts(client):
    from app import auth
    from app.db import AdminSession
    tag = _tag()
    with AdminSession() as db:
        tenant_id = _organisation(db, tag)
        no_password = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Nia Nopass {tag}",
                                    email=f"nopass-{tag}@demo-probe.example", roles=["CCO"])
        sso_only = add_principal(db, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Sol Federated {tag}",
                                 email=f"sso-only-{tag}@demo-probe.example", roles=["TENANT_OWNER"])
        lookalike = add_principal(db, actor_id=f"actor-lookalike-{tag}", tenant_id=tenant_id, actor_type="HUMAN",
                                  display_name=f"Lou Lookalike {tag}", email=f"actor-lookalike-{tag}@zoiko.example",
                                  roles=["CCO"])
        _link_identity(db, sso_only.actor_id, tag)
        db.commit()
        targets = {a.actor_id: a.email for a in (no_password, sso_only, lookalike)}

    with AdminSession() as db:
        before = _passwords(db)
        auth.ensure_demo_credentials(db)
        after = _passwords(db)
    assert not set(targets) & set(after)  # none of them was given a password
    assert {k: after[k] for k in before} == before  # every existing password hash is unchanged
    assert set(after) - set(before) <= SIGN_IN  # anything new belongs to a fixture sign-in account
    for email in targets.values():
        r = client.post("/api/auth/login", json={"email": email, "password": auth.DEMO_PASSWORD})
        assert r.status_code == 401, (email, r.text)


# ------------------------------------------------------------------------------------------------ fail closed
def test_a_check_that_fails_part_way_provisions_nothing_and_lists_nothing(client, monkeypatch):
    from app import auth, seed
    from app.db import AdminSession
    tag = _tag()
    first, second = f"actor-probe-a-{tag}", f"actor-probe-b-{tag}"
    with AdminSession() as db:
        tenant_id = _organisation(db, tag)
        definitions = {}
        for aid in (first, second):
            definitions[aid] = seed.DemoAccount(aid, tenant_id, "HUMAN", f"Probe {aid}", ("CCO",), None)
            add_principal(db, actor_id=aid, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Probe {aid}",
                          email=seed.demo_email(aid), roles=[])
        db.commit()
    monkeypatch.setattr(seed, "DEMO_ACCOUNTS", {**seed.DEMO_ACCOUNTS, **definitions})
    check = auth.demo_fixture_account

    def failing(db, a):
        if a is not None and a.actor_id == second:
            raise RuntimeError("identity-provider lookup failed")
        return check(db, a)

    monkeypatch.setattr(auth, "demo_fixture_account", failing)
    with AdminSession() as db, pytest.raises(RuntimeError):
        auth.ensure_demo_credentials(db)
    with AdminSession() as db:
        assert first not in _passwords(db)  # the account checked before the failure was not committed either
    with pytest.raises(RuntimeError):
        client.get("/api/auth/demo-accounts")  # an error is never answered with a partial list


def test_without_sight_of_identity_links_no_account_qualifies(client, monkeypatch):
    """On PostgreSQL the runtime role sees identity-provider links only inside the signed auth capability (migration
    0018, FORCE RLS). Outside it a linked account would look unlinked, so no account can qualify there."""
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    from app import auth, seed
    from app.db import AdminSession, SessionLocal, capability, set_system_scope
    from app.models import Actor, AuthIdentity
    tag = _tag()
    linked_id, unlinked_id = f"actor-probe-l-{tag}", f"actor-probe-u-{tag}"
    with AdminSession() as db:
        tenant_id = _organisation(db, tag)
        definitions = {}
        for aid in (linked_id, unlinked_id):
            definitions[aid] = seed.DemoAccount(aid, tenant_id, "HUMAN", f"Probe {aid}", ("CCO",), None)
            add_principal(db, actor_id=aid, tenant_id=tenant_id, actor_type="HUMAN", display_name=f"Probe {aid}",
                          email=seed.demo_email(aid), roles=[])
        _link_identity(db, linked_id, tag)
        db.commit()
    monkeypatch.setattr(seed, "DEMO_ACCOUNTS", {**seed.DEMO_ACCOUNTS, **definitions})

    with SessionLocal() as db:  # the runtime role, as the API uses it
        set_system_scope(db, True)
        with capability(db, "auth"):
            linked, unlinked = db.get(Actor, linked_id), db.get(Actor, unlinked_id)
            assert (auth.demo_fixture_account(db, linked), auth.demo_fixture_account(db, unlinked)) == (False, True)
        # Outside the capability the link is hidden, which is why the check refuses rather than trusting the silence.
        assert db.execute(select(AuthIdentity).where(AuthIdentity.actor_id == linked_id)).first() is None
        assert (auth.demo_fixture_account(db, linked), auth.demo_fixture_account(db, unlinked)) == (False, False)


# ------------------------------------------------------------------------------------------------ health
def test_health_reports_whether_demo_mode_is_on(client, monkeypatch):
    from app import auth
    assert client.get("/api/health").json()["demo_mode"] is True  # this test run is a demo (tests/conftest.py)
    monkeypatch.setattr(auth, "DEMO_MODE", False)
    assert client.get("/api/health").json()["demo_mode"] is False
