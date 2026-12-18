"""Field encryption and request fingerprints for handoff cases (D-06 open: key custody is a placeholder until approved).
Fernet = AES-128-CBC + HMAC-SHA256. The key comes from EVIDOX_CASE_ENCRYPTION_KEY; mock mode derives a fixed, obviously
non-secret key so local runs work. A non-mock process refuses to start without a real key when handoff is enabled."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


def _key(settings: Settings) -> bytes:
    if settings.case_encryption_key:
        return settings.case_encryption_key.encode()
    if settings.mode == "mock":
        return base64.urlsafe_b64encode(hashlib.sha256(b"evidox-mock-case-key-not-for-production").digest())
    raise RuntimeError("no case encryption key configured")


def encrypt(settings: Settings, value: str | None) -> str | None:
    return None if value is None else Fernet(_key(settings)).encrypt(value.encode()).decode()


def decrypt(settings: Settings, token: str | None) -> str | None:
    if token is None:
        return None
    try:
        return Fernet(_key(settings)).decrypt(token.encode()).decode()
    except InvalidToken:
        raise ValueError("case field cannot be decrypted")


def fingerprint(settings: Settings, payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(_key(settings), body.encode(), hashlib.sha256).hexdigest()
