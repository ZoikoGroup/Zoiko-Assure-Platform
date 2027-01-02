"""Federated sign-in with OpenID Connect (app/federation.py, migration 0018), against a mocked identity provider.

The provider's discovery document and token endpoint are served by an httpx.MockTransport, which also checks the PKCE
verifier against the challenge sent in the authorization URL. Covered: a first sign-in creates the account through
onboarding and a second signs in to the same account (no duplicate); an email that already has an account is never
linked automatically (the account's password connects it); the hand-over is bound to the starting browser and works
once; nonce, audience, issuer and state are checked; a provider that doesn't vouch for the email address registers
nobody, and Microsoft emails are never trusted as verified; a vouched-for sign-in replaces an unverified registration
of the address entirely; demo mode never gives its password to an account that signs in only through a provider;
platform accounts never sign in through a provider; Apple's client secret is a valid ES256 JWT.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import func, select

from conftest import add_principal

STRONG = "Federated-Pass-2026"
ORGANISATION = {"name": "Impostor Holdings", "country": "GB", "industry": "OTHER", "size": "1-49",
                "phone": "+44 20 7946 0001"}
TENANT = "tenant-zoiko-group"
CLIENT_ID = "za-test-client"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeIdP:
    """A minimal OpenID provider. `claims` is what the next ID token says; the test fills in the nonce."""

    def __init__(self, issuer: str):
        self.issuer, self.claims, self.challenge, self.token_requests = issuer, {}, None, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": self.issuer,
                                             "authorization_endpoint": "https://idp.example/authorize",
                                             "token_endpoint": "https://idp.example/token"})
        if request.url.path == "/token":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            verifier = form["code_verifier"][0]
            if _b64(hashlib.sha256(verifier.encode()).digest()) != self.challenge or form["code"][0] != "good-code":
                return httpx.Response(400, json={"error": "invalid_grant"})
            body = _b64(json.dumps({"alg": "RS256"}).encode()) + "." + _b64(json.dumps(self.claims).encode()) + ".sig"
            return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": body})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def _fresh_limits():
    from app import ratelimit
    ratelimit.reset()
    yield
    ratelimit.reset()


@pytest.fixture
def idp(monkeypatch):
    from app import federation
    fake = FakeIdP("https://login.company.example")
    monkeypatch.setenv("ZA_OIDC_SSO_ISSUER", fake.issuer)
    monkeypatch.setenv("ZA_OIDC_SSO_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("ZA_OIDC_SSO_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("ZA_OIDC_SSO_LABEL", "Acme SSO")
    monkeypatch.setattr(federation, "_transport", httpx.MockTransport(fake.handler))
    federation._discovery.clear()
    yield fake
    federation._discovery.clear()


def _email(tag):
    return f"sso-{tag}-{secrets.token_hex(4)}@federated.example"


def _start(client, provider="sso", binding=None, nxt=None):
    binding = binding or secrets.token_urlsafe(32)
    r = client.post(f"/api/auth/sso/{provider}/start",
                    json={"binding_hash": hashlib.sha256(binding.encode()).hexdigest(), "next": nxt})
    assert r.status_code == 200, r.text
    q = parse_qs(urlparse(r.json()["authorize_url"]).query)
    return binding, {k: v[0] for k, v in q.items()}


def _sign_in(client, idp, claims, *, provider="sso", code="good-code", binding=None, exchange_binding=None, nxt=None):
    """Start, let the provider answer with `claims`, follow the callback; return (callback query, exchange response)."""
    binding, q = _start(client, provider, binding, nxt)
    idp.challenge = q["code_challenge"]
    idp.claims = {"iss": idp.issuer, "aud": CLIENT_ID, "iat": int(time.time()), "exp": int(time.time()) + 300,
                  "nonce": q["nonce"], **claims}
    r = client.get(f"/api/auth/sso/{provider}/callback", params={"code": code, "state": q["state"]},
                   follow_redirects=False)
    assert r.status_code == 303
    target = urlparse(r.headers["location"])
    assert target.path == "/login/sso"
    back = {k: v[0] for k, v in parse_qs(target.query).items()}
    if "handoff" not in back:
        return back, None
    return back, client.post("/api/auth/sso/exchange",
                             json={"handoff": back["handoff"], "binding": exchange_binding or binding})


def _mail(to, kind):
    from app.mailer import outbox_sent
    found = [m for m in outbox_sent if m.to == to and m.kind == kind]
    return found[-1] if found else None


def _bearer(t):
    return {"Authorization": f"Bearer {t}"}


def _verify_link(email):
    """The token in the latest verification email to `email`."""
    message = _mail(email, "verify_email")
    return parse_qs(urlparse(re.search(r"https?://\S+/verify-email\?\S+", message.text).group(0)).query)["token"][0]


def _register(client, email, password=STRONG):
    return client.post("/api/auth/register", json={"display_name": "Robin Owner", "email": email, "password": password,
                                                   "accept_terms": True, "accept_privacy": True,
                                                   "organisation": ORGANISATION})


def test_a_first_federated_sign_in_creates_the_account_and_the_next_signs_in_to_it(client, idp):
    from app.db import AdminSession
    from app.models import Actor, AuthCredential, AuthIdentity
    email = _email("new")
    claims = {"sub": "acme|1001", "email": email, "email_verified": True, "name": "Robin Federated"}
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["onboarding_required"] is True and "token" not in out
    assert out["registration"] == {"email": email, "display_name": "Robin Federated", "company_name": None,
                                   "job_title": None, "terms_accepted": False, "privacy_accepted": False,
                                   "organisation": None, "method": "provider", "provider": "sso"}
    onboard = {"onboarding_token": out["onboarding_token"]}
    organisation = {"name": "Federated Holdings", "country": "IE", "industry": "INSURANCE", "size": "1-49",
                    "phone": "+353 1 555 0100"}
    r = client.post("/api/auth/onboarding", json=onboard)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "ORGANISATION_REQUIRED"
    onboard["organisation"] = organisation
    r = client.post("/api/auth/onboarding", json={**onboard, "job_title": "DPO"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "TERMS_REQUIRED"
    r = client.post("/api/auth/onboarding", json={**onboard, "job_title": "DPO", "accept_terms": True})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "PRIVACY_REQUIRED"
    r = client.post("/api/auth/onboarding", json={**onboard, "job_title": "DPO", "accept_terms": True,
                                                  "accept_privacy": True})
    assert r.status_code == 200, r.text
    me = r.json()["actor"]  # signed in, to an organisation awaiting review: no module until it is approved
    assert me["roles"] == ["TENANT_OWNER"] and me["display_name"] == "Robin Federated"
    assert me["tenant_status"] == "PENDING_REVIEW"
    assert client.get("/api/me", headers=_bearer(r.json()["token"])).status_code == 403

    # The second sign-in with the same identity is an ordinary sign-in to the same account, with the requested page.
    _, r = _sign_in(client, idp, claims, nxt="/obligations")
    assert r.status_code == 200 and r.json()["token"] and r.json()["next"] == "/obligations"
    assert r.json()["actor"]["actor_id"] == me["actor_id"]
    with AdminSession() as db:
        assert db.execute(select(func.count()).select_from(Actor).where(Actor.email == email)).scalar() == 1
        assert db.get(AuthCredential, me["actor_id"]) is None  # no password: it signs in through the provider
        ident = db.execute(select(AuthIdentity).where(AuthIdentity.actor_id == me["actor_id"])).scalar_one()
        assert (ident.issuer, ident.subject, ident.provider) == (idp.issuer, "acme|1001", "sso")
        assert ident.last_used_at is not None


def test_an_email_that_has_an_account_is_connected_only_by_its_password(client, idp):
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import Actor, AuthCredential, AuthIdentity
    email = _email("existing")
    with AdminSession() as db:
        a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="Existing Member", email=email,
                          roles=["CONTROL_OWNER"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        db.commit()
        actor_id = a.actor_id
    claims = {"sub": "acme|2002", "email": email, "email_verified": True}
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 200
    out = r.json()
    assert out["link_required"] is True and out["email"] == email and out["provider_label"] == "Acme SSO"
    ticket = out["link_ticket"]
    # A wrong password neither signs in nor connects anything; the ticket survives for the right password.
    bad = client.post("/api/auth/login", json={"email": email, "password": "Wrong-Pass-2026", "link_ticket": ticket})
    assert bad.status_code == 401
    ok = client.post("/api/auth/login", json={"email": email, "password": STRONG, "link_ticket": ticket})
    assert ok.status_code == 200 and ok.json()["actor"]["actor_id"] == actor_id
    again = client.post("/api/auth/login", json={"email": email, "password": STRONG, "link_ticket": ticket})
    assert again.status_code == 409 and again.json()["detail"]["error"] == "LINK_INVALID"  # the ticket is spent
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 200 and r.json()["actor"]["actor_id"] == actor_id  # now an ordinary sign-in
    with AdminSession() as db:
        assert db.execute(select(func.count()).select_from(Actor).where(Actor.email == email)).scalar() == 1
        assert db.execute(select(AuthIdentity).where(AuthIdentity.actor_id == actor_id)).scalar_one().subject == "acme|2002"


def test_a_link_ticket_only_connects_the_account_with_that_email(client, idp):
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    owner, other = _email("owner"), _email("other")
    with AdminSession() as db:
        for addr in (owner, other):
            a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name=addr[:20], email=addr,
                              roles=["CONTROL_OWNER"])
            db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(STRONG)))
        db.commit()
    _, r = _sign_in(client, idp, {"sub": "acme|3003", "email": owner, "email_verified": True})
    ticket = r.json()["link_ticket"]
    r = client.post("/api/auth/login", json={"email": other, "password": STRONG, "link_ticket": ticket})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "LINK_INVALID"


def test_the_handoff_works_once_and_only_in_the_browser_that_started(client, idp):
    email = _email("bound")
    claims = {"sub": "acme|4004", "email": email, "email_verified": True}
    back, r = _sign_in(client, idp, claims, exchange_binding="another-browser-binding-value")
    assert r.status_code == 400 and r.json()["detail"]["error"] == "SSO_HANDOFF_INVALID"
    binding, q = _start(client)
    idp.challenge = q["code_challenge"]
    idp.claims = {"iss": idp.issuer, "aud": CLIENT_ID, "exp": int(time.time()) + 300, "nonce": q["nonce"], **claims}
    loc = client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                     follow_redirects=False).headers["location"]
    handoff = parse_qs(urlparse(loc).query)["handoff"][0]
    assert client.post("/api/auth/sso/exchange", json={"handoff": handoff, "binding": binding}).status_code == 200
    assert client.post("/api/auth/sso/exchange", json={"handoff": handoff, "binding": binding}).status_code == 400
    # The state is single use: the provider's redirect cannot be replayed.
    again = client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                       follow_redirects=False)
    assert parse_qs(urlparse(again.headers["location"]).query) == {"error": ["SSO_STATE_INVALID"]}


@pytest.mark.parametrize("change, reason", [
    ({"nonce": "not-the-nonce"}, "SSO_NONCE_MISMATCH"),
    ({"aud": "someone-else"}, "SSO_AUDIENCE_MISMATCH"),
    ({"iss": "https://evil.example"}, "SSO_ISSUER_MISMATCH"),
    ({"exp": 1000}, "SSO_TOKEN_EXPIRED"),
])
def test_id_token_claims_are_checked(client, idp, change, reason):
    from app.db import AdminSession
    from app.models import AuditEvent
    binding, q = _start(client)
    idp.challenge = q["code_challenge"]
    idp.claims = {"iss": idp.issuer, "aud": CLIENT_ID, "exp": int(time.time()) + 300, "nonce": q["nonce"],
                  "sub": "acme|5005", "email": _email("claims"), "email_verified": True, **change}
    loc = client.get("/api/auth/sso/sso/callback", params={"code": "good-code", "state": q["state"]},
                     follow_redirects=False).headers["location"]
    r = client.post("/api/auth/sso/exchange", json={"handoff": parse_qs(urlparse(loc).query)["handoff"][0],
                                                    "binding": binding})
    assert r.status_code == 403 and r.json()["detail"]["error"] == reason
    with AdminSession() as db:
        assert db.execute(select(AuditEvent).where(AuditEvent.action == "auth.sso_failed",
                                                   AuditEvent.reason == f"sso: {reason}")).first() is not None


def test_a_wrong_code_or_a_denied_consent_signs_nobody_in(client, idp):
    _, r = _sign_in(client, idp, {"sub": "acme|6006", "email": _email("code"), "email_verified": True}, code="bad")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_TOKEN_REJECTED"
    binding, q = _start(client)
    loc = client.get("/api/auth/sso/sso/callback", params={"error": "access_denied", "state": q["state"]},
                     follow_redirects=False).headers["location"]
    r = client.post("/api/auth/sso/exchange", json={"handoff": parse_qs(urlparse(loc).query)["handoff"][0],
                                                    "binding": binding})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "PROVIDER_DENIED"


def test_a_provider_that_does_not_vouch_for_the_email_registers_nobody(client, idp):
    """Without the provider's assertion that the address is verified, a federated sign-in creates no registration and
    sends no link: a link would show only that the mailbox's owner opened it, not that the identity is theirs. A pending
    password registration of the address is left as it was; once its account exists, the provider is connected by the
    account's password."""
    from app.db import AdminSession
    from app.models import AuthRegistration
    email = _email("unverified")
    claims = {"sub": "acme|7007", "email": email}  # no email_verified claim
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"
    assert _mail(email, "verify_email") is None
    with AdminSession() as db:
        assert db.execute(select(AuthRegistration).where(AuthRegistration.email == email)).first() is None
    assert _register(client, email).status_code == 202
    token = _verify_link(email)
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"
    r = client.post("/api/auth/register/verify", json={"token": token, "password": STRONG})  # the link still works
    assert r.status_code == 200 and r.json()["status"] == "REGISTERED"
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 200 and r.json()["link_required"] is True  # connected only by the account's password


def test_a_federated_registration_begun_without_a_verified_email_cannot_be_completed_by_link(client, idp):
    """A registration a provider began without vouching for the address (as sign-in allowed before): its emailed link
    can't complete it, and its identity continues only once the provider vouches for the address."""
    from app.db import AdminSession
    from app.models import Actor, AuthRegistration
    from app.registration import VERIFY_TTL, new_token
    email, now = _email("legacy"), datetime.now(timezone.utc)
    with AdminSession() as db:
        reg = AuthRegistration(email=email, display_name="Legacy Federated", created_at=now, updated_at=now,
                               failed_attempts=0, provider="sso", identity_issuer=idp.issuer,
                               identity_subject="acme|7070")
        db.add(reg)
        db.flush()
        token = new_token(db, "VERIFY_EMAIL", VERIFY_TTL, registration_id=reg.registration_id)
        db.commit()
    for body in ({"token": token}, {"token": token, "password": STRONG}):
        r = client.post("/api/auth/register/verify", json=body)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"
    claims = {"sub": "acme|7070", "email": email}
    _, r = _sign_in(client, idp, claims)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"
    _, r = _sign_in(client, idp, {**claims, "email_verified": True})  # now the provider vouches for the address
    assert r.status_code == 200 and r.json()["onboarding_required"] is True
    with AdminSession() as db:
        assert db.execute(select(Actor).where(Actor.email == email)).first() is None


def test_a_vouched_for_sign_in_replaces_an_unverified_registration_of_the_address_entirely(client, idp):
    """Someone registered the address with their own password and organisation; its owner then signs in with a provider
    that vouches for the address. Nothing of the earlier registration carries over, and its link stops working."""
    email = _email("replaced")
    assert _register(client, email).status_code == 202
    planted = _verify_link(email)
    _, r = _sign_in(client, idp, {"sub": "acme|9009", "email": email, "email_verified": True, "name": "Robin Owner"})
    assert r.status_code == 200 and r.json()["onboarding_required"] is True
    assert r.json()["registration"] == {"email": email, "display_name": "Robin Owner", "company_name": None,
                                        "job_title": None, "terms_accepted": False, "privacy_accepted": False,
                                        "organisation": None, "method": "provider", "provider": "sso"}
    r = client.post("/api/auth/register/verify", json={"token": planted, "password": STRONG})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "TOKEN_INVALID"
    assert client.post("/api/auth/login", json={"email": email, "password": STRONG}).status_code == 401


def test_demo_passwords_never_reach_an_account_that_signs_in_only_through_a_provider(client, idp):
    """Demo mode gives its shared password only to the synthetic fixture (app/auth.py ensure_demo_credentials;
    tests/test_demo_mode.py). An account created by a federated sign-in has no password of its own: it must never be
    given the demo one, so the demo password can never sign in as it, and it is never in the demo account list."""
    from app import auth
    from app.db import AdminSession
    from app.models import AuthCredential
    email = _email("demo")
    _, r = _sign_in(client, idp, {"sub": f"acme|demo-{secrets.token_hex(4)}", "email": email, "email_verified": True,
                                  "name": "Dana Federated"})
    assert r.status_code == 200, r.text
    organisation = {"name": "Federated Demo Probe Ltd", "country": "GB", "industry": "INSURANCE", "size": "1-49",
                    "phone": "+44 20 7946 0002"}
    r = client.post("/api/auth/onboarding", json={"onboarding_token": r.json()["onboarding_token"],
                                                  "organisation": organisation, "accept_terms": True,
                                                  "accept_privacy": True})
    assert r.status_code == 200, r.text
    actor_id = r.json()["actor"]["actor_id"]
    with AdminSession() as db:
        assert db.get(AuthCredential, actor_id) is None  # it signs in only through the provider
        auth.ensure_demo_credentials(db)  # what `python -m app.migrate upgrade` runs with ZA_DEMO_MODE=1
    with AdminSession() as db:
        assert db.get(AuthCredential, actor_id) is None
    assert client.post("/api/auth/login", json={"email": email, "password": auth.DEMO_PASSWORD}).status_code == 401
    listed = client.get("/api/auth/demo-accounts")
    assert listed.status_code == 200 and email not in listed.text and organisation["name"] not in listed.text


def test_platform_accounts_never_sign_in_through_a_provider(client, idp):
    from app.db import AdminSession
    email = _email("platform")
    with AdminSession() as db:
        add_principal(db, tenant_id=None, actor_type="HUMAN", display_name="Platform Person", email=email,
                      roles=["SUPER_ADMIN"])
        db.commit()
    _, r = _sign_in(client, idp, {"sub": "acme|8008", "email": email, "email_verified": True})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "ACCOUNT_NOT_ELIGIBLE"


def test_microsoft_emails_are_never_trusted_as_verified(client, monkeypatch):
    from app import federation
    tid = "11111111-2222-3333-4444-555555555555"
    fake = FakeIdP(f"https://login.microsoftonline.com/{tid}/v2.0")
    original = fake.handler

    def handler(request):  # Microsoft's multi-tenant discovery names a templated issuer
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
                                             "authorization_endpoint": "https://login.microsoftonline.com/authorize",
                                             "token_endpoint": "https://login.microsoftonline.com/token"})
        return original(request)
    monkeypatch.setenv("ZA_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("ZA_OIDC_MICROSOFT_CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(federation, "_transport", httpx.MockTransport(handler))
    federation._discovery.clear()
    email = _email("msft")
    _, r = _sign_in(client, fake, {"sub": "ms-sub-1", "tid": tid, "email": email, "email_verified": True},
                    provider="microsoft")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_EMAIL_UNVERIFIED"  # so it registers nobody
    # The issuer must be the one for the token's own tenant.
    _, r = _sign_in(client, fake, {"sub": "ms-sub-2", "tid": tid, "email": _email("msft"),
                                   "iss": "https://login.microsoftonline.com/99999999-2222-3333-4444-555555555555/v2.0"},
                    provider="microsoft")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "SSO_ISSUER_MISMATCH"
    federation._discovery.clear()


def test_unconfigured_providers_are_unavailable(client):
    r = client.post("/api/auth/sso/google/start", json={"binding_hash": "a" * 64})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "PROVIDER_UNAVAILABLE"
    assert client.post("/api/auth/sso/nonsense/start", json={"binding_hash": "a" * 64}).status_code == 404
    r = client.get("/api/auth/sso/google/callback", params={"code": "x", "state": "y"}, follow_redirects=False)
    assert r.status_code == 303 and "error=SSO_STATE_INVALID" in r.headers["location"]


def test_apple_client_secret_is_an_es256_jwt_signed_with_the_team_key(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from app import federation
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "AuthKey_TEST.p8"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    for k, v in {"ZA_OIDC_APPLE_CLIENT_ID": "com.example.assure", "ZA_OIDC_APPLE_TEAM_ID": "TEAM123456",
                 "ZA_OIDC_APPLE_KEY_ID": "KEY1234567", "ZA_OIDC_APPLE_PRIVATE_KEY_FILE": str(path)}.items():
        monkeypatch.setenv(k, v)
    p = federation.provider("apple")
    assert p is not None and p.form_post and p.scope == "openid email name"
    jwt = federation._apple_client_secret(p)
    head, body, sig = jwt.split(".")
    pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
    assert json.loads(pad(head)) == {"alg": "ES256", "kid": "KEY1234567"}
    claims = json.loads(pad(body))
    assert (claims["iss"], claims["sub"], claims["aud"]) == ("TEAM123456", "com.example.assure", "https://appleid.apple.com")
    assert 0 < claims["exp"] - claims["iat"] <= 300
    raw = pad(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key.public_key().verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if invalid
