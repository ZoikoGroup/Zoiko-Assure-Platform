"""Development key hierarchy standing in for regional KMS/HSM (ZA-EVD-001 §9).

Purpose-separated keys (EVD-REQ-012):
  * master  -> HKDF -> per-tenant KEK  (wraps per-evidence DEKs; AES-256-GCM)
  * master  -> HKDF -> per-tenant Evidence Fingerprint Key (HMAC-SHA-256 only)
  * Ed25519 cell signing key (checkpoints, packages, content releases) — never encrypts.
Production replaces this module with KMS/HSM calls; key material never leaves it.

Neither key is ever created by using it: only app/key_provisioning.py, run by an operator, creates one.

Where the keys are (app/environment.py `provider_problem`). This build has one key storage, files under ZA_DATA_DIR, for
development and test. A deployed application may not hold root key material, only "request cryptographic operations"
(ZA-SEC-001 §14), so a deployed environment gets no key at all here: it never falls back to files. A managed provider
goes behind the names other modules already use: encrypt_payload and unwrap_dek/decrypt_payload (wrap and unwrap an
evidence key), hmac_plaintext, sign, held_public_key, and the two create functions. Which provider, how its keys are
named and how they rotate are not decided (ZA-ADR-001 OPEN-01), and the operations it offers settle how these are split,
so none is assumed.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .. import environment
from ..db import DATA_DIR

KEY_DIR = DATA_DIR / "keys"
KEY_DIR.mkdir(parents=True, exist_ok=True)
FINGERPRINT_KEY_VERSION = "efk-v1"
KEK_VERSION = "kek-v1"
# The least master key material accepted: 256 bits, as this module generates and as the 256-bit keys derived from it need.
# An engineering choice; no controlled specification states a length.
MASTER_KEY_MIN_BYTES = 32
WRAPPED_DEK_BYTES = 12 + 32 + 16  # encrypt_payload: nonce, evidence key, authentication tag; never another length


class KeyMaterialError(RuntimeError):
    """Stored key material is missing or not fit for its purpose: nothing is encrypted, signed or identified with it, and
    the files are left as they are. The message names the reason and the file or evidence, never key contents.
    Deliberately not a ValueError: app/main.py answers those 422, as if the caller's request were at fault."""


class MissingKeyError(KeyMaterialError):
    """There is no such key file."""


class KeyExistsError(KeyMaterialError):
    """There is already such a key file; it was left as it is."""


class KeyMismatchError(KeyMaterialError):
    """The key in use does not open a stored evidence key: it is another key, or the stored evidence key is damaged."""


class KeyProviderError(KeyMaterialError):
    """This environment has no key storage that this build may use: no key was read, created or used."""


def require_provider() -> None:
    """Raises unless the local files that this module works on are the key storage here. A managed provider is refused as
    well, even one that is supported by name: its operations are not built, and files never stand in for it."""
    if problem := environment.provider_problem():
        raise KeyProviderError(problem)
    if environment.key_provider() in environment.MANAGED_PROVIDERS:
        raise KeyProviderError("the managed key provider named here has no key operations in this build; local key files "
                               "are never used in its place")


def _stored_master() -> bytes:
    """The master key as stored now, never a new one: a new one could not open existing evidence (ZA-EVD-001 §25)."""
    require_provider()
    p = KEY_DIR / "master.key"
    try:
        key = p.read_bytes()
    except FileNotFoundError:
        raise MissingKeyError(f"{p.name} is missing") from None
    if len(key) < MASTER_KEY_MIN_BYTES:  # never padded, trimmed or replaced: that would change every derived key
        raise KeyMaterialError(f"{p.name} holds {len(key)} bytes; at least {MASTER_KEY_MIN_BYTES} are required")
    return key


@lru_cache
def _master() -> bytes:
    return _stored_master()


def master_is_stored() -> bool:
    """Whether a usable master key is stored now. A key file that cannot be read or used raises: it is not "no key"."""
    try:
        _stored_master()
    except MissingKeyError:
        return False
    return True


def create_master() -> None:
    """Store a new master key where there is none, or raise KeyExistsError. Only app/key_provisioning.py calls this: it
    knows whether the installation ever had a key, which this module cannot."""
    _store_new(KEY_DIR / "master.key", os.urandom(32))


def _store_new(final: Path, key: bytes) -> None:
    """Store a key where there is none, or raise KeyExistsError.

    The key is written to a file of its own and then linked to its name, which the system does in one step and refuses
    if the name exists. So nobody ever reads half a key, an interrupted run leaves either no key or the whole one, and
    of two runs only one succeeds. A file system without hard links is refused (OSError), not handled less safely."""
    require_provider()
    unfinished = final.with_name(f".{final.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(unfinished, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(unfinished, final)
        except FileExistsError:
            raise KeyExistsError(f"{final.name} already exists") from None
    finally:
        with suppress(OSError):
            unfinished.unlink()
    if os.name == "posix":  # make the new name itself durable; Windows has no equivalent call
        folder = os.open(final.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def _derive(label: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"zoiko-assure-kms-dev", info=label.encode()).derive(_master())


def tenant_kek(tenant_id: str) -> bytes:
    return _derive(f"KEK|{tenant_id}|{KEK_VERSION}")


def tenant_fingerprint_key(tenant_id: str, version: str = FINGERPRINT_KEY_VERSION) -> bytes:
    return _derive(f"EFK|{tenant_id}|{version}")


def hmac_plaintext(tenant_id: str, data: bytes, version: str = FINGERPRINT_KEY_VERSION) -> str:
    return hmac.new(tenant_fingerprint_key(tenant_id, version), data, hashlib.sha256).hexdigest()


def require_stored_master() -> None:
    """Raises unless the master key this process works with is still the stored one. This process keeps the key in memory,
    and evidence captured after its file was lost or changed could not be read after a restart."""
    if not hmac.compare_digest(_stored_master(), _master()):
        raise KeyMaterialError("master.key is not the key this process started with")


def encrypt_payload(tenant_id: str, evidence_id: str, plaintext: bytes) -> tuple[bytes, bytes]:
    """Envelope encryption with a unique per-evidence DEK and bound associated data. New evidence is protected only by a
    key that is still stored (`require_stored_master`)."""
    require_stored_master()
    dek = AESGCM.generate_key(bit_length=256)
    aad = f"{tenant_id}|{evidence_id}|enc-v1".encode()
    nonce = os.urandom(12)
    ciphertext = nonce + AESGCM(dek).encrypt(nonce, plaintext, aad)
    wnonce = os.urandom(12)
    wrapped = wnonce + AESGCM(tenant_kek(tenant_id)).encrypt(wnonce, dek, f"DEK|{evidence_id}".encode())
    return ciphertext, wrapped


def unwrap_dek(tenant_id: str, evidence_id: str, wrapped: bytes) -> bytes:
    kek = AESGCM(tenant_kek(tenant_id))
    try:
        return kek.decrypt(wrapped[:12], wrapped[12:], f"DEK|{evidence_id}".encode())
    except (InvalidTag, ValueError) as e:  # ValueError: too short to hold a nonce
        raise KeyMismatchError(f"the master key in use does not open the stored key of evidence {evidence_id}") from e


def decrypt_payload(tenant_id: str, evidence_id: str, ciphertext: bytes, wrapped: bytes) -> bytes:
    dek = unwrap_dek(tenant_id, evidence_id, wrapped)
    aad = f"{tenant_id}|{evidence_id}|enc-v1".encode()
    return AESGCM(dek).decrypt(ciphertext[:12], ciphertext[12:], aad)


SIGNING_KEY_FILE = KEY_DIR / "cell-signing-ed25519.pem"


def _stored_signing_key() -> Ed25519PrivateKey:
    """The signing key as stored now, never a new one: a replacement would be published as the key of what was signed
    before, and could verify none of it."""
    require_provider()
    p = SIGNING_KEY_FILE
    try:
        pem = p.read_bytes()  # a file that cannot be read keeps its own OSError
    except FileNotFoundError:
        raise MissingKeyError(f"{p.name} is missing") from None
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except TypeError:  # the library's answer to an encrypted key given no password
        raise KeyMaterialError(f"{p.name} is password-protected") from None
    except (ValueError, UnsupportedAlgorithm):
        raise KeyMaterialError(f"{p.name} is not a readable PEM private key") from None
    if not isinstance(key, Ed25519PrivateKey):  # key_id_of labels every key "ed25519:"
        raise KeyMaterialError(f"{p.name} is not an Ed25519 private key")
    return key


@lru_cache
def signing_key() -> Ed25519PrivateKey:
    return _stored_signing_key()


def signing_key_is_stored() -> bool:
    """Whether a usable signing key is stored now; like master_is_stored."""
    try:
        _stored_signing_key()
    except MissingKeyError:
        return False
    return True


def create_signing_key() -> None:
    """Store a new signing key where there is none, or raise KeyExistsError; like create_master."""
    _store_new(SIGNING_KEY_FILE, Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def public_key_pem() -> str:
    """The key a new signature is made with."""
    return public_pem_of(held_public_key())


def key_id_of(pub: Ed25519PublicKey) -> str:
    """The key identifier releases record: algorithm prefix + truncated SHA-256 of the raw public key."""
    raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "ed25519:" + hashlib.sha256(raw).hexdigest()[:16]


def signer_key_id() -> str:
    """The key a new signature is made with."""
    return key_id_of(held_public_key())


# ---------------------------------------------------------------- the public part, for verification (A9b)
# Verification must never create, replace or expose a private key.
def held_public_key() -> Ed25519PublicKey:
    """The cell signing key's public part; MissingKeyError if there is no key (no key is generated)."""
    return signing_key().public_key()


def existing_public_key() -> Ed25519PublicKey | None:
    """The cell signing key's public part if a key already exists; None otherwise (no key is generated)."""
    if not SIGNING_KEY_FILE.exists():
        return None
    return signing_key().public_key()


def public_pem_of(pub: Ed25519PublicKey) -> str:
    return pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def verify_with(pub: Ed25519PublicKey, data: bytes, signature: bytes) -> bool:
    try:
        pub.verify(signature, data)
        return True
    except Exception:  # noqa: BLE001 - any failure is "not verified"; the caller reports INVALID
        return False


def stored_signing_key() -> Ed25519PrivateKey:
    """The key this process signs with; raises unless it is still the stored one. This process keeps it in memory, and what
    it signed after its file was lost or changed would name a key that nobody holds after a restart."""
    key = signing_key()
    if key_id_of(_stored_signing_key().public_key()) != key_id_of(key.public_key()):
        raise KeyMaterialError(f"{SIGNING_KEY_FILE.name} is not the key this process started with")
    return key


def sign(data: bytes) -> str:
    """Sign with the installation's key, never a new one (app/key_provisioning.py creates it), and only while that key is
    still stored."""
    return stored_signing_key().sign(data).hex()


def readable_by_others() -> list[str]:
    """The key files that other accounts of this machine may read or change (POSIX; Windows keeps no such mode bits). They
    are created 0600, and a copy or a restore can lose that. Read-only: a mode is reported, never changed."""
    if os.name != "posix":
        return []
    return [p.name for p in (KEY_DIR / "master.key", SIGNING_KEY_FILE) if p.exists() and p.stat().st_mode & 0o077]


def verify(data: bytes, signature_hex: str, public_pem: str | None = None) -> bool:
    pub: Ed25519PublicKey = (serialization.load_pem_public_key(public_pem.encode()) if public_pem
                             else signing_key().public_key())
    try:
        pub.verify(bytes.fromhex(signature_hex), data)
        return True
    except Exception:
        return False
