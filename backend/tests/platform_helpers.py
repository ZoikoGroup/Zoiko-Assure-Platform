"""Shared helpers for tests that act as the platform's Super Admin (security review D1/D2, migration 0020).

A Super Admin signs in with a password *and* a security key, and confirms every platform write with that key. Nothing
here goes around a server check: the authenticator is a software one (P-256, "none" attestation) and every step uses
the real API, exactly as the browser does:

1. the account is bootstrapped from the environment (temporary password, must change), signs in and changes it;
2. it enrols its first key with a single-use FIRST_KEY code, as the operator command issues it (app/enrolment.py);
3. it confirms the sign-in with the key (POST /auth/step-up), which replaces the session;
4. each platform write asks for a challenge for that action, target and exact request body (POST
   /auth/step-up/action-options) and sends the assertion in the X-Step-Up header with that very body (``write``). A
   confirmation issued ahead of its request (``proof``) names the body it is for: ``json=`` (encoded exactly as the
   test client will encode it, ``body_text``) or ``body=`` (the text itself).

Appointed Organisation Admins never receive a password from anyone: ``enrol_admin`` opens the enrolment link emailed to
them (the development outbox) and chooses their first password, as the person would.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import struct

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

TAG = secrets.token_hex(3)
DOMAIN = "platform-helpers.example"
_n = iter(range(100_000))


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _origin() -> str:
    from app.webauthn_config import relying_party
    return relying_party()[2][0]


class SoftKey:
    """A WebAuthn authenticator in software: an ES256 key pair, a credential ID and a signature counter. `origin`
    defaults to the API's first accepted origin, `rp_id` to the one the options name."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.counter = 0

    def _cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    @staticmethod
    def _client_data(kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def create(self, options: dict, *, origin=None, rp_id=None, uv=True, challenge=None) -> dict:
        pk = options["public_key"]
        cdj = self._client_data("webauthn.create", challenge or pk["challenge"], origin or _origin())
        auth = (hashlib.sha256((rp_id or pk["rp"]["id"]).encode()).digest() + bytes([0x01 | (0x04 if uv else 0) | 0x40])
                + struct.pack(">I", self.counter) + b"\0" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id
                + self._cose())
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(cdj), "attestationObject": b64(att)}}

    def get(self, options: dict, *, origin=None, rp_id=None, uv=True, advance=1, signer=None, challenge=None) -> dict:
        pk = options["public_key"]
        self.counter += advance
        cdj = self._client_data("webauthn.get", challenge or pk["challenge"], origin or _origin())
        auth = (hashlib.sha256((rp_id or pk["rpId"]).encode()).digest() + bytes([0x01 | (0x04 if uv else 0)])
                + struct.pack(">I", self.counter))
        sig = (signer or self.key).sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(cdj), "authenticatorData": b64(auth), "signature": b64(sig)}}


# ----------------------------------------------------------------------------------------------- Super Admin sign-in
def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def bootstrap_super_admin(email: str | None = None) -> dict:
    """A new Super Admin from the bootstrap environment: {"id", "email", "pw"} (a temporary password, must change)."""
    from sqlalchemy import select
    from app.accounts import bootstrap_accounts
    from app.auth import generate_password
    from app.db import AdminSession
    from app.models import Actor
    email, pw = email or f"root.{next(_n)}.{TAG}@{DOMAIN}", generate_password()
    with AdminSession() as db:
        bootstrap_accounts(db, {"ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": email, "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": pw})
        actor_id = db.execute(select(Actor.actor_id).where(Actor.email == email.lower())).scalar_one()
    return {"id": actor_id, "email": email.lower(), "pw": pw}


def enrolment_code(actor_id: str, purpose: str = "FIRST_KEY") -> str:
    """A single-use enrolment code, as the operator command issues it (app/enrolment.py)."""
    from app.db import AdminSession
    from app.enrolment import issue_code
    from app.models import Actor
    with AdminSession() as db:
        code, _ = issue_code(db, actor=db.get(Actor, actor_id), purpose=purpose, issued_by="operator test-suite",
                             reason="Test enrolment")
        db.commit()
    return code


def enrol_key(client, who: dict, key: SoftKey | None = None, label: str | None = None) -> SoftKey:
    """Enrol `who`'s first security key with a fresh FIRST_KEY code."""
    key = key or SoftKey()
    code = enrolment_code(who["id"])
    o = client.post("/api/auth/webauthn/registration/options", headers=who["headers"], json={"enrolment_code": code})
    assert o.status_code == 200, o.text
    r = client.post("/api/auth/webauthn/registration", headers=who["headers"],
                    json={"challenge_id": o.json()["challenge_id"], "credential": key.create(o.json()), "label": label,
                          "enrolment_code": code})
    assert r.status_code == 201, r.text
    return key


def confirm_sign_in(client, who: dict, key: SoftKey | None = None, **kw):
    """POST /auth/step-up with `key` (default: who's); on success `who`'s headers carry the new session's token."""
    key = key or who["key"]
    o = client.post("/api/auth/step-up/options", headers=who["headers"])
    assert o.status_code == 200, o.text
    r = client.post("/api/auth/step-up", headers=who["headers"],
                    json={"challenge_id": o.json()["challenge_id"], "credential": key.get(o.json(), **kw)})
    if r.status_code == 200:
        who["headers"] = bearer(r.json()["token"])
    return r


def sign_in(client, who: dict) -> dict:
    """A password sign-in of `who` (not yet confirmed with a key); returns the login response's JSON."""
    r = client.post("/api/auth/login", json={"email": who["email"], "password": who["pw"]})
    assert r.status_code == 200, r.text
    who["headers"] = bearer(r.json()["token"])
    return r.json()


def super_admin(client, email: str | None = None, *, enrol: bool = True, confirm: bool = True) -> dict:
    """A Super Admin of its own, signed in as a real one is: bootstrap password changed, first key enrolled with an
    operator code, sign-in confirmed with the key. {"id", "email", "pw", "key", "headers"}. `enrol`/`confirm`: stop
    before those steps (the password is changed either way)."""
    from app.auth import generate_password
    who = bootstrap_super_admin(email)
    body = sign_in(client, who)
    assert body["must_change_password"] is True  # a bootstrap password is temporary (D2)
    new = generate_password()
    r = client.post("/api/auth/password", headers=who["headers"],
                    json={"current_password": who["pw"], "new_password": new})
    assert r.status_code == 200, r.text
    who["pw"], who["key"] = new, None
    if enrol:
        who["key"] = enrol_key(client, who)
        if confirm:
            assert confirm_sign_in(client, who).status_code == 200
    return who


_APPROVERS: dict[int, dict] = {}


def second_super_admin(client) -> dict:
    """Another Super Admin (one per test session), the independent approver of appointment requests."""
    if id(client) not in _APPROVERS:
        _APPROVERS[id(client)] = super_admin(client, f"approver.{TAG}@{DOMAIN}")
    return _APPROVERS[id(client)]


# ------------------------------------------------------------------------------------------- confirmed platform writes
_ROUTES: list | None = None


def requirement(method: str, path: str) -> tuple[str | None, str | None]:
    """(the step-up action the route at `path` requires, or None; the target its guard names, or None), read from the
    live operation registry (app/security.py operations)."""
    global _ROUTES
    if _ROUTES is None:
        from app.main import ROUTERS
        from app.security import operations
        _ROUTES = [(o.method, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", o.path) + "$"), o.requirement)
                   for o in operations(ROUTERS)]
    for m, pattern, req in _ROUTES:
        found = pattern.match(path.split("?")[0]) if m == method.upper() else None
        if found:
            if req is None or not req.step_up:
                return None, None
            return req.step_up_action, (found.group(req.step_up_subject) if req.step_up_subject else None)
    return None, None


_UNSET = object()


def body_text(client, payload=_UNSET, *, content: str | bytes | None = None) -> str:
    """The exact body text a request made with ``json=payload`` (or ``content=``) carries: encoded by the test client
    itself, so a confirmation issued for it matches byte for byte. No body: ""."""
    if content is not None:
        return content.decode("utf-8") if isinstance(content, bytes) else content
    if payload is _UNSET:
        return ""
    return client.build_request("POST", "/", json=payload).read().decode("utf-8")


def action_options(client, who: dict, action: str, subject_id: str | None = None, body: str = ""):
    return client.post("/api/auth/step-up/action-options", headers=who["headers"],
                       json={"action": action, "subject_id": subject_id, "body": body})


def proof_header(challenge_id: str, credential: dict) -> str:
    return b64(json.dumps({"challenge_id": challenge_id, "credential": credential}).encode())


def proof(client, who: dict, action: str, subject_id: str | None = None, key: SoftKey | None = None, *,
          json=_UNSET, body: str | None = None, **kw) -> str:
    """An X-Step-Up value confirming `action` on `subject_id`, for the request body ``json=`` (as the test client
    encodes it) or ``body=`` (its text; neither: no body), with `who`'s key (or `key`)."""
    o = action_options(client, who, action, subject_id, body if body is not None else body_text(client, json))
    assert o.status_code == 200, o.text
    return proof_header(o.json()["challenge_id"], (key or who["key"]).get(o.json(), **kw))


def write(client, who: dict, method: str, url: str, **kw):
    """A platform write by Super Admin `who`, confirmed with its key for exactly the action and target the route's guard
    requires and the body it sends (as the browser does after STEP_UP_REQUIRED)."""
    action, subject = requirement(method, url)
    headers = {**who["headers"], **(kw.pop("headers", None) or {})}
    if action:
        sent = body_text(client, kw["json"]) if "json" in kw else body_text(client, content=kw.get("content"))
        headers["X-Step-Up"] = proof(client, who, action, subject, body=sent)
    return client.request(method.upper(), url, headers=headers, **kw)


def post(client, who: dict, url: str, **kw):
    return write(client, who, "POST", url, **kw)


def patch(client, who: dict, url: str, **kw):
    return write(client, who, "PATCH", url, **kw)


# ----------------------------------------------------------------------------- appointed Organisation Admins (D1)
_TOKEN = re.compile(r"/admin-enrolment\?token=([A-Za-z0-9_\-]+)")


def enrolment_link_token(email: str) -> str | None:
    """The token of the latest enrolment link emailed to `email` (development outbox), or None."""
    from app.mailer import outbox_sent
    found = [m for m in outbox_sent if m.to == email.lower() and m.kind == "admin_enrolment"]
    m = _TOKEN.search(found[-1].text) if found else None
    return m.group(1) if m else None


def enrol_admin(client, email: str, password: str | None = None) -> str:
    """Open the enrolment link emailed to `email` and choose `password` (default: a new strong one); returns it."""
    from app import ratelimit
    from app.auth import generate_password
    token = enrolment_link_token(email)
    assert token, f"no enrolment link was emailed to {email}"
    password = password or generate_password()
    ratelimit.reset()  # many organisations are created from one test client address
    r = client.post("/api/auth/admin-enrolment/confirm", json={"token": token, "new_password": password})
    assert r.status_code == 200, r.text
    return password


def appoint(client, who: dict, tenant_id: str, email: str, display_name: str = "Another Admin", *,
            approver: dict | None = None):
    """Appoint an Organisation Admin; for an organisation that already has an active one, the request is approved by
    `approver` (default: the session's second Super Admin). Returns the final response."""
    r = post(client, who, f"/api/platform/organisations/{tenant_id}/admins",
             json={"display_name": display_name, "email": email})
    if r.status_code != 202:
        return r
    appointment = r.json()["appointment"]["appointment_id"]
    return post(client, approver or second_super_admin(client),
                f"/api/platform/organisations/{tenant_id}/admin-appointments/{appointment}/approve",
                json={"reason": "Confirmed with the customer by phone"})


def organisation(client, who: dict, *, admins: int = 1, legal_name: str | None = None, email=None,
                 entity: dict | None = None) -> dict:
    """A fresh ACTIVE organisation and its enrolled admins: {"tenant_id", "record", "admins": [{"id", "email",
    "pw"}]}, the first created with it, the others appointed and independently approved."""
    n = next(_n)
    mk = email or (lambda: f"admin.{next(_n)}.{TAG}@{DOMAIN}")
    first = mk()
    r = post(client, who, "/api/platform/organisations",
             json={"legal_name": legal_name or f"Helper Org {TAG} {n}",
                   "entity": entity or {"legal_name": "Helper Ltd", "country": "GB"},
                   "admin": {"display_name": "First Admin", "email": first}})
    assert r.status_code == 201, r.text
    org = {"tenant_id": r.json()["tenant_id"], "record": r.json(), "admins": []}
    org["admins"].append({"id": r.json()["admins"][0]["actor_id"], "email": first,
                          "pw": enrol_admin(client, first)})
    for _ in range(admins - 1):
        addr = mk()
        rr = appoint(client, who, org["tenant_id"], addr)
        assert rr.status_code == 200, rr.text
        org["record"] = rr.json()
        org["admins"].append({"id": next(a["actor_id"] for a in rr.json()["admins"] if a["email"] == addr),
                              "email": addr, "pw": enrol_admin(client, addr)})
    return org
