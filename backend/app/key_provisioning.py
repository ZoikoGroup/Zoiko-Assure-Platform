"""Provisioning of the installation's two keys (ZA-EVD-001 §9, §25; ZA-TEN-001 §15; ZA-SEC-001 §14): the evidence master
key, which protects the evidence of every organisation, and the cell signing key, which signs checkpoints, evidence
packages and content releases. An operator creates each once, here:

    python -m app.migrate provision-evidence-key --operator NAME
    python -m app.migrate provision-signing-key --operator NAME

run where the API's persistent ZA_DATA_DIR is mounted and with the migration role; with ``--check`` instead of an
operator they only report, for a deployment to stop on (exit 0: provisioned). (The demo fixture, ZA_DEMO_MODE=1,
needs both for its own evidence and releases and provisions them the same way before it fills an empty database:
app/seed.py.) The API never creates one: without its key, a capture (app/engines/evidence.py) or a signature is refused.

Whether the installation ever had a key is read from what it cannot lose together with the key file:

* the platform audit record this module writes (``evidence_key.provisioned``, ``signing_key.provisioned``: append-only,
  of no organisation);
* what the key was used for, which also covers installations whose key is older than this record. The master key: any
  organisation's evidence ledger, which is append-only and outlives erasure, and any stored evidence object. The signing
  key: any checkpoint, package or content release, and any stored checkpoint or package file.

    key stored   record or use   provisioning
    no           neither         creates the key, then records it
    yes          no record       records the key that is there: a run interrupted before its record, or an older
                                 installation. Refused if it is not the installation's key
    yes          record          refused: already provisioned
    no           either          refused: the key is lost. Restore it; a new one could neither open the evidence nor
                                 verify what was signed

Whose key it is: a master key opens the oldest evidence. A signing key has a public identifier (GET /trust/public-key),
which its record and everything it signed name: it is the one on record or, with none on record, one that signed.

The key is stored before it is recorded, so an interrupted run leaves one of these states, and running it again resolves
it. Nothing here replaces, changes or deletes a key; replacing one deliberately (rotation, a key lost for good) has no
approved procedure. Records and messages never hold key material, an identifier derived from a secret key, or a path (the
command itself shows its operator the data folder it works on)."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .db import CELL_ID, IS_POSTGRES
from .engines import keys
from .engines.evidence import OBJECT_DIR, PACKAGE_DIR, WORM_DIR
from .engines.locks import xact_lock
from .models import (AuditEvent, ContentRelease, EvidenceArtifact, EvidenceLedgerEvent, EvidencePackage,
                     LedgerCheckpoint)
from .platform import audit

log = logging.getLogger(__name__)
CREATED, ADOPTED = "CREATED", "ADOPTED"
# What `state` finds; the other states are the refusals below.
READY, NOT_RECORDED, NOT_PROVISIONED = "ALREADY_PROVISIONED", "NOT_RECORDED", "NOT_PROVISIONED"


@dataclass(frozen=True)
class Key:
    """One of the installation's keys, as the table above needs to know it."""
    name: str                              # for the operator
    action: str                            # of its audit records
    object_type: str
    without: str                           # what an installation without it cannot do
    a_new_one: str                         # why a lost one is not replaced
    not_ours: str
    is_stored: Callable[[], bool]          # raises for a stored key that cannot be read or used
    create: Callable[[], None]
    was_used: Callable[[Session], bool]
    is_ours: Callable[[Session], bool]     # asked only while a usable key is stored
    record_as: Callable[[], str]           # the object its audit record names

    def reason(self, code: str) -> str:
        return {
            "ALREADY_PROVISIONED": f"The {self.name} is already provisioned. Nothing was changed.",
            "KEY_LOST": f"This installation has had a key of this kind ({self.name}), and it is not stored here. Restore "
                        f"it from backup, or run this where the API keeps its data. {self.a_new_one}",
            "KEY_UNUSABLE": f"The stored {self.name} cannot be read or used. It was left as it is.",
            "KEY_CONFLICT": f"The stored {self.name} {self.not_ours} It was left as it is.",
            "CONCURRENT_RUN": f"Another run stored the {self.name} at the same time. Run this again to record it.",
            "NOT_STORED": f"The {self.name} could not be stored. Run this again once its storage works.",
        }[code]


class ProvisioningRefused(RuntimeError):
    """Provisioning is refused; no stored key was replaced or changed."""

    def __init__(self, code: str, key: Key):
        self.code = code
        super().__init__(key.reason(code))


def _record_of(db: Session, key: Key) -> str | None:
    """What the installation's record of the key names, or None if the key is not on record."""
    return db.execute(select(AuditEvent.object_id).where(
        AuditEvent.action == f"{key.action}.provisioned", AuditEvent.tenant_id.is_(None))
        .order_by(AuditEvent.record_seq).limit(1)).scalar()


def _has_evidence(db: Session) -> bool:
    return (db.execute(select(EvidenceLedgerEvent.evidence_id).limit(1)).first() is not None
            or any(OBJECT_DIR.glob("*.bin")))


def _opens_oldest_evidence(db: Session) -> bool:
    """The oldest evidence whose key is stored was captured under the installation's own key. Newer evidence does not
    tell: anything captured since another key took its place opens with that key."""
    oldest = db.execute(select(EvidenceArtifact.tenant_id, EvidenceArtifact.evidence_id, EvidenceArtifact.wrapped_dek)
                        .where(EvidenceArtifact.wrapped_dek.is_not(None))
                        .order_by(EvidenceArtifact.record_seq).limit(1)).first()
    try:
        return oldest is None or bool(keys.unwrap_dek(*oldest))
    except keys.KeyMismatchError:
        return False


EVIDENCE_KEY = Key(
    name="evidence master key", action="evidence_key", object_type="EvidenceMasterKey",
    without="evidence cannot be captured", a_new_one="A new key could not open the existing evidence.",
    not_ours="does not open this installation's oldest evidence: it is another key, or that evidence is damaged.",
    is_stored=lambda: keys.master_is_stored(), create=lambda: keys.create_master(),
    was_used=_has_evidence, is_ours=_opens_oldest_evidence, record_as=lambda: CELL_ID)


def _signers(db: Session) -> set[str]:
    """The identifiers of the keys that signed what this installation has on record."""
    return {s for signed in (LedgerCheckpoint, EvidencePackage, ContentRelease)
            for s in db.execute(select(signed.signer_key_id).distinct()).scalars()}


def _has_signed(db: Session) -> bool:
    return bool(_signers(db)) or any(WORM_DIR.glob("checkpoint-*.json")) or any(PACKAGE_DIR.glob("*.zip"))


def _is_the_signer(db: Session) -> bool:
    held, on_record = keys.signer_key_id(), _record_of(db, SIGNING_KEY)
    return held == on_record if on_record else held in (_signers(db) or {held})


SIGNING_KEY = Key(
    name="signing key", action="signing_key", object_type="CellSigningKey",
    without="no checkpoint, evidence package or content release can be signed",
    a_new_one="A new key could not verify what was signed before.",
    not_ours="is not the one on record or, with none on record, signed nothing that this installation has signed.",
    is_stored=lambda: keys.signing_key_is_stored(), create=lambda: keys.create_signing_key(),
    was_used=_has_signed, is_ours=_is_the_signer, record_as=lambda: keys.signer_key_id())


def recorded(db: Session, key: Key = EVIDENCE_KEY) -> bool:
    """Whether the installation's key is on record."""
    return _record_of(db, key) is not None


def _require_whole_installation(db: Session, key: Key) -> None:
    """Row-level security shows the runtime role one organisation at most: evidence of the others would look absent."""
    if IS_POSTGRES and not db.execute(text("SELECT pg_has_role(current_user, 'assure_migrator', 'USAGE')")).scalar():
        raise RuntimeError(f"The {key.name} is provisioned with the migration role (DATABASE_ADMIN_URL) only.")


def _log_cause(key: Key, e: Exception) -> None:
    """The operator's log says why, but an OSError's own message holds the path."""
    log.error("%s: %s", key.name, e if isinstance(e, keys.KeyMaterialError) else type(e).__name__)


def state(db: Session, key: Key = EVIDENCE_KEY) -> str:
    """The table above, read only: READY, NOT_RECORDED, NOT_PROVISIONED, or why provisioning would be refused. Raises
    KeyProviderError where this build has no key storage (app/engines/keys.py)."""
    _require_whole_installation(db, key)
    keys.require_provider()
    try:
        stored = key.is_stored()
    except (keys.KeyMaterialError, OSError) as e:
        _log_cause(key, e)
        return "KEY_UNUSABLE"
    if not stored:
        return "KEY_LOST" if recorded(db, key) or key.was_used(db) else NOT_PROVISIONED
    if not key.is_ours(db):
        return "KEY_CONFLICT"
    return READY if recorded(db, key) else NOT_RECORDED


def _provision(db: Session, key: Key = EVIDENCE_KEY) -> str:
    found = state(db, key)
    if found == NOT_RECORDED:
        return ADOPTED
    if found != NOT_PROVISIONED:
        raise ProvisioningRefused(found, key)
    try:
        key.create()
    except (keys.KeyExistsError, OSError) as e:
        _log_cause(key, e)
        raise ProvisioningRefused("CONCURRENT_RUN" if isinstance(e, keys.KeyExistsError) else "NOT_STORED", key) from None
    return CREATED


def provision(db: Session, *, by: str, key: Key = EVIDENCE_KEY) -> str:
    """Create the installation's key, or record one that is there already: CREATED or ADOPTED, committed. Refuses
    everything else (ProvisioningRefused), and records the refusal. `db` holds nothing uncommitted."""
    _require_whole_installation(db, key)
    xact_lock(db, "evidence-key")  # one run at a time, for either key, until the record is committed
    try:
        outcome = _provision(db, key)
    except ProvisioningRefused as e:
        db.rollback()
        try:
            _record(db, key, "provisioning_refused", CELL_ID, e.code, by)
        except SQLAlchemyError:  # the refusal stands without its record
            log.exception("could not record the refused provisioning of the %s", key.name)
            db.rollback()
        raise
    try:
        _record(db, key, "provisioned", key.record_as(), outcome, by)
    except SQLAlchemyError:
        db.rollback()
        raise RuntimeError(f"The {key.name} is stored but could not be recorded. Run this again to record it.") from None
    return outcome


def _record(db: Session, key: Key, what: str, object_id: str, new: str, by: str) -> None:
    audit(db, action=f"{key.action}.{what}", object_type=key.object_type, object_id=object_id, new=new, reason=f"By {by}")
    db.commit()


def ensure(db: Session, *, by: str) -> None:
    """`provision`, for a trusted step that also runs where the key is provisioned already (the demo fixture)."""
    if not (recorded(db) and keys.master_is_stored()):
        provision(db, by=by)


def ensure_signing_key(db: Session, *, by: str) -> None:
    """`ensure`, for the signing key."""
    if not (recorded(db, SIGNING_KEY) and keys.signing_key_is_stored()):
        provision(db, by=by, key=SIGNING_KEY)
