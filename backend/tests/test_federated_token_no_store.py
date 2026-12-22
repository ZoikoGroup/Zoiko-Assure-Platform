"""No cache keeps an answer that hands over a secret (T4-12, F-C05): federated sign-in and onboarding.

Every successful answer of federated sign-in (app/federation.py) and onboarding (app/registration.py) that carries a
session's bearer token or a one-time token says ``Cache-Control: no-store``, as the password sign-in answer does
(app/auth.py login):

* the provider callback's redirect, whose address carries the one-time handoff code (GET, and Apple's form POST; a
  refused outcome's handoff too, since it is the same code);
* POST /auth/sso/exchange: SIGNED_IN (a session), ONBOARDING (an onboarding token), LINK_REQUIRED (a link ticket);
* POST /auth/onboarding (a session), after a federated or a password registration;
* POST /auth/login when it hands over an onboarding token or connects a federated identity (it already did).

Each secret works once: a second exchange, callback or onboarding answers without any secret, as before. The bodies and
status codes are unchanged, no secret reaches a log record, and the answers that hand over no secret (start, options,
registration, verification, password reset, refusals) are left as they were, without the header.

The federated callback's lock order is unchanged: it still writes a replaced registration's retired verification links
after the record sequence (T4-08 H2, an open owner decision, characterised here and not resolved).

The suspension and deactivation races of federated sign-in are proven on PostgreSQL by
test_organisation_suspension_sign_in_race and test_account_deactivation_sign_in_race.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import add_principal
from test_federated_sign_in import (CLIENT_ID, STRONG, TENANT, _email, _fresh_limits, _register, _start,  # noqa: F401
                                    idp)

SECRETS = ("token", "onboarding_token", "link_ticket", "handoff")
SESSION_KEYS = {"token", "expires_at", "actor", "must_change_password", "mfa"}
H2 = re.compile(r"^lock order: 'auth_token' \(rank \d+\) taken while 'platform_record_sequence' \(rank \d+\) is held")


def _organisation() -> dict:
    return {"name": f"No-Store Holdings {secrets.token_hex(3)}", "country": "GB", "industry": "OTHER", "size": "1-49",
            "phone": "+44 20 7946 0002"}


def _person(email: str, *, password: bool = False, subject: str | None = None, issuer: str | None = None) -> str:
    """An active account of the demo organisation: with a password, and/or connected to the provider's `subject`."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential, AuthIdentity
    with AdminSession() as db:
        a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="No Store Member", email=email,
                          roles=["CONTROL_OWNER"])
        if password:
            db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        if subject:
            db.add(AuthIdentity(actor_id=a.actor_id, provider="sso", issuer=issuer, subject=subject, email_at_link=email,
                                created_at=datetime.now(timezone.utc)))
        db.commit()
        return a.actor_id


def _flow(client, idp, claims: dict, *, form: bool = False) -> SimpleNamespace:
    """Start, let the provider answer with `claims`, follow its callback (GET, or the form POST Apple uses) and, if it
    handed over a handoff code, exchange it."""
    binding, q = _start(client)
    idp.challenge = q["code_challenge"]
    idp.claims = {"iss": idp.issuer, "aud": CLIENT_ID, "iat": int(time.time()), "exp": int(time.time()) + 300,
                  "nonce": q["nonce"], **claims}
    params = {"code": "good-code", "state": q["state"]}
    callback = (client.post("/api/auth/sso/sso/callback", data=params, follow_redirects=False) if form
                else client.get("/api/auth/sso/sso/callback", params=params, follow_redirects=False))
    assert callback.status_code == 303
    back = {k: v[0] for k, v in parse_qs(urlparse(callback.headers["location"]).query).items()}
    exchange = (client.post("/api/auth/sso/exchange", json={"handoff": back["handoff"], "binding": binding})
                if "handoff" in back else None)
    return SimpleNamespace(callback=callback, back=back, exchange=exchange, binding=binding, state=q["state"])


def _no_store(r) -> bool:
    return r.headers.get("cache-control") == "no-store"


def _no_secret(r) -> bool:
    """Neither a header nor the body carries a secret (an error answer's body is {"detail": ...})."""
    body = r.json()
    return "cache-control" not in r.headers and not any(k in body for k in SECRETS) and not any(
        k in (body.get("detail") if isinstance(body.get("detail"), dict) else {}) for k in SECRETS)


# ===================================================================================================== federated
@pytest.mark.parametrize("via", ["GET", "form POST"])
@pytest.mark.parametrize("outcome", ["SIGNED_IN", "ONBOARDING", "LINK_REQUIRED"])
def test_every_federated_answer_that_hands_over_a_secret_is_never_cached(client, idp, caplog, outcome, via):
    """The callback's redirect (its address carries the handoff code) and the exchange answer (a session, an onboarding
    token or a link ticket) say no-store; the bodies are as before, and no secret reaches a log record."""
    caplog.set_level(logging.DEBUG)  # every logger, SQL statements and their parameters included
    email, subject = _email("nostore"), f"acme|nostore-{secrets.token_hex(4)}"
    if outcome == "SIGNED_IN":
        _person(email, subject=subject, issuer=idp.issuer)
    elif outcome == "LINK_REQUIRED":
        _person(email, password=True)
    f = _flow(client, idp, {"sub": subject, "email": email, "email_verified": True}, form=via == "form POST")
    assert _no_store(f.callback) and "handoff" in f.back
    assert f.exchange.status_code == 200, f.exchange.text
    assert _no_store(f.exchange)
    out = f.exchange.json()
    secret = {"SIGNED_IN": "token", "ONBOARDING": "onboarding_token", "LINK_REQUIRED": "link_ticket"}[outcome]
    assert set(out) == {"SIGNED_IN": SESSION_KEYS | {"next"},
                        "ONBOARDING": {"onboarding_required", "onboarding_token", "registration"},
                        "LINK_REQUIRED": {"link_required", "email", "provider", "provider_label", "link_ticket"}}[outcome]
    assert out[secret]
    for value in (f.back["handoff"], out[secret]):
        assert value not in caplog.text


def test_a_refused_federated_outcome_hands_over_only_its_handoff(client, idp):
    """A provider that doesn't vouch for the address registers nobody: the callback still hands over a handoff code (so
    the page can show why), which is never cached; the refusal itself carries no secret and is unchanged."""
    f = _flow(client, idp, {"sub": f"acme|refused-{secrets.token_hex(4)}", "email": _email("refused"),
                            "email_verified": False})
    assert _no_store(f.callback) and "handoff" in f.back
    assert f.exchange.status_code == 403 and f.exchange.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"
    assert _no_secret(f.exchange)


def test_a_federated_secret_is_handed_over_once_and_a_replay_carries_none(client, idp):
    """A second exchange of the same handoff, and a second callback with the same state, are refused as before, with no
    secret (and no header) in their answers."""
    email, subject = _email("replay"), f"acme|replay-{secrets.token_hex(4)}"
    _person(email, subject=subject, issuer=idp.issuer)
    f = _flow(client, idp, {"sub": subject, "email": email, "email_verified": True})
    assert f.exchange.status_code == 200 and _no_store(f.exchange)
    again = client.post("/api/auth/sso/exchange", json={"handoff": f.back["handoff"], "binding": f.binding})
    assert again.status_code == 400 and again.json()["detail"]["error"] == "SSO_HANDOFF_INVALID"
    assert _no_secret(again)
    callback = client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": f.state},
                          follow_redirects=False)
    assert callback.status_code == 303 and "cache-control" not in callback.headers
    back = parse_qs(urlparse(callback.headers["location"]).query)
    assert back == {"error": ["SSO_STATE_INVALID"]}


def test_the_sign_in_that_connects_a_federated_identity_is_never_cached(client, idp):
    """LINK_REQUIRED: the account's password, with the ticket, signs in and connects the identity; that answer (a
    session) says no-store, and the ticket works once."""
    email, subject = _email("link"), f"acme|link-{secrets.token_hex(4)}"
    actor_id = _person(email, password=True)
    f = _flow(client, idp, {"sub": subject, "email": email, "email_verified": True})
    ticket = f.exchange.json()["link_ticket"]
    ok = client.post("/api/auth/login", json={"email": email, "password": STRONG, "link_ticket": ticket})
    assert ok.status_code == 200 and set(ok.json()) == SESSION_KEYS and _no_store(ok)
    assert ok.json()["actor"]["actor_id"] == actor_id
    again = client.post("/api/auth/login", json={"email": email, "password": STRONG, "link_ticket": ticket})
    assert again.status_code == 409 and again.json()["detail"]["error"] == "LINK_INVALID" and _no_secret(again)


# ==================================================================================================== onboarding
@pytest.mark.parametrize("registered_by", ["provider", "password"])
def test_every_onboarding_answer_that_hands_over_a_secret_is_never_cached(client, idp, registered_by):
    """The answer that hands over the onboarding token (the federated exchange, or sign-in with the password of a
    verified registration without organisation details) and the onboarding answer (a session) say no-store; the token
    works once, and its replay carries no secret."""
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthRegistration
    email = _email("onboard")
    if registered_by == "provider":
        f = _flow(client, idp, {"sub": f"acme|onboard-{secrets.token_hex(4)}", "email": email, "email_verified": True})
        handed = f.exchange
    else:
        now = datetime.now(timezone.utc)
        with AdminSession() as db:
            db.add(AuthRegistration(email=email, display_name="Legacy Registrant", password_hash=hash_password(STRONG),
                                    terms_version="t", terms_accepted_at=now, created_at=now, updated_at=now,
                                    email_verified_at=now, failed_attempts=0))
            db.commit()
        handed = client.post("/api/auth/login", json={"email": email, "password": STRONG})
    assert handed.status_code == 200 and _no_store(handed)
    assert set(handed.json()) == {"onboarding_required", "onboarding_token", "registration"}
    body = {"onboarding_token": handed.json()["onboarding_token"], "organisation": _organisation(),
            "accept_terms": True, "accept_privacy": True}
    r = client.post("/api/auth/onboarding", json=body)
    assert r.status_code == 200, r.text
    assert set(r.json()) == SESSION_KEYS and _no_store(r)
    assert r.json()["actor"]["tenant_status"] == "PENDING_REVIEW"
    again = client.post("/api/auth/onboarding", json=body)
    assert again.status_code == 400 and again.json()["detail"]["error"] == "TOKEN_INVALID" and _no_secret(again)


def test_an_onboarding_refusal_is_unchanged(client):
    """A refused onboarding (an unknown token) carries no secret and no header, as before."""
    r = client.post("/api/auth/onboarding", json={"onboarding_token": "not-a-real-onboarding-token",
                                                  "organisation": _organisation()})
    assert r.status_code == 400 and _no_secret(r)


# ============================================================================================== no secret, no change
def test_answers_that_hand_over_no_secret_are_unchanged(client, idp):
    """Starting a federated sign-in, the options, registration, verification and the password reset hand over no secret
    (each emailed link goes by email only): none of them gained the header."""
    from test_self_registration import _link_token, _mail
    start = client.post("/api/auth/sso/sso/start", json={"binding_hash": "a" * 64})
    assert start.status_code == 200 and set(start.json()) == {"authorize_url"} and "cache-control" not in start.headers
    options = client.get("/api/auth/options")
    assert options.status_code == 200 and "cache-control" not in options.headers

    email = _email("plain")
    r = _register(client, email)
    assert r.status_code == 202 and r.json() == {"status": "VERIFICATION_SENT", "email": email}
    assert "cache-control" not in r.headers
    token = _link_token(_mail(email, "verify_email"), "/verify-email")
    r = client.post("/api/auth/register/verify", json={"token": token, "password": STRONG})
    assert r.status_code == 200 and r.json()["status"] == "REGISTERED" and _no_secret(r)

    member = _email("reset")
    _person(member, password=True)
    r = client.post("/api/auth/password-reset/request", json={"email": member})
    assert r.status_code == 202 and r.json() == {"status": "RESET_SENT"} and "cache-control" not in r.headers
    token = _link_token(_mail(member, "reset_password"), "/reset-password")
    r = client.post("/api/auth/password-reset/confirm", json={"token": token, "new_password": "Brand-New-Pass-2026"})
    assert r.status_code == 200 and r.json() == {"status": "PASSWORD_RESET"} and "cache-control" not in r.headers

    bad = client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": "no-such-state"},
                     follow_redirects=False)
    assert bad.status_code == 303 and "cache-control" not in bad.headers
    assert parse_qs(urlparse(bad.headers["location"]).query) == {"error": ["SSO_STATE_INVALID"]}


# ======================================================================================================= lock order
@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def test_the_federated_callback_still_writes_retired_links_after_the_record_sequence(client, idp, pg):
    """T4-08 H2, an open owner decision, characterised and not resolved. A vouched-for federated sign-in that replaces an
    unverified registration retires its verification links (registration._retire_tokens) and then audits: the audit
    takes the record sequence (platform.next_record_seq, which writes pending changes only after its UPDATE) before the
    retired token rows are written, while registration._locked_registration documents the token before the record
    sequence. This order is unchanged, and it is the only departure from the registry on this path. When the owner
    decides, this test changes with the decision.

    PostgreSQL only: SQLite cannot tell whether a SELECT ... FOR UPDATE matched a row, so the tracker would also count
    the callback's lookup of a registration by identity, which matches none here, as a held lock."""
    from app.engines.locks import track_lock_order
    email = _email("h2")
    assert _register(client, email).status_code == 202  # unverified, with a live verification link
    with track_lock_order(strict=False) as tracker:
        f = _flow(client, idp, {"sub": f"acme|h2-{secrets.token_hex(4)}", "email": email, "email_verified": True})
    assert f.exchange.status_code == 200 and f.exchange.json()["onboarding_required"] is True
    assert tracker.violations, "the retired links are no longer written after the record sequence: see T4-08 H2"
    assert all(H2.match(v) for v in tracker.violations), tracker.violations
