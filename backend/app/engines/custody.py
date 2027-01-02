"""Whether the keys stored here are this installation's own, asked where they are about to be used (ZA-EVD-001 §9, §25;
ZA-SEC-001 §14). A key file that was replaced, or restored from another installation, is a perfectly usable key: only what
the installation already holds tells that it is another one. Provisioning asks the same across all organisations
(app/key_provisioning.py), for an operator; here it is asked by the API, which sees one organisation at a time.

Nothing here creates, replaces, changes or deletes a key. The messages are for the log and name no key material, no
identifier derived from a secret key, and no path."""
from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import ContentRelease, EvidenceArtifact
from . import keys

log = logging.getLogger(__name__)
_reported: str | None = None  # the problem last written to the log: a health check asks every few seconds


def oldest_keyed(db: Session, tenant_id: str) -> list:
    """The organisation's three oldest items whose evidence key is stored, whole: (tenant, evidence, wrapped key)."""
    return db.execute(select(EvidenceArtifact.tenant_id, EvidenceArtifact.evidence_id, EvidenceArtifact.wrapped_dek)
                      .where(EvidenceArtifact.tenant_id == tenant_id,
                             func.length(EvidenceArtifact.wrapped_dek) == keys.WRAPPED_DEK_BYTES)
                      .order_by(EvidenceArtifact.record_seq).limit(3)).all()


def require_own_master_key(db: Session, tenant_id: str) -> None:
    """Raises KeyMismatchError if the master key in use is not the one that the organisation's evidence is under. What is
    captured under another one cannot be read once the right key is back, and until then nothing older can be.

    The oldest items tell, not the newest: whatever was captured since a replacement opens with the replacement. One that
    opens is enough, so one or two damaged items stop nothing. Two cases stay open, and only a key identifier kept with
    the installation could close them (what it may be is not decided): an organisation without evidence has nothing to
    compare, and one whose second or third item was captured under the replacement, before this was asked, looks as if
    its first were damaged. Provisioning looks at the oldest alone and reports that (`--check`)."""
    oldest = oldest_keyed(db, tenant_id)
    for item in oldest:
        try:
            keys.unwrap_dek(*item)
            return
        except keys.KeyMismatchError:
            continue
    if oldest:
        raise keys.KeyMismatchError("the master key in use opens none of the organisation's oldest evidence: it is not "
                                    "this installation's key, or that evidence is damaged")


def release_signers(db: Session) -> set[str]:
    """The public identifiers of the keys that signed the content releases, which every organisation shares."""
    return set(db.execute(select(ContentRelease.signer_key_id).distinct()).scalars())


def require_own_signing_key(db: Session) -> None:
    """Raises KeyMismatchError if the signing key in use signed none of the installation's content releases. A checkpoint,
    package or release is immutable once signed, and nobody could verify it with the key that the installation publishes.
    Before the first release there is nothing to compare."""
    signers = release_signers(db)
    if signers and keys.signer_key_id() not in signers:
        raise keys.KeyMismatchError("the signing key in use signed none of this installation's content releases: it is not "
                                    "this installation's key")


def sign(db: Session, data: bytes) -> str:
    """keys.sign, with the installation's own key only."""
    require_own_signing_key(db)
    return keys.sign(data)


def problem(folders: Iterable[Path], room: int) -> str | None:
    """Why this process could not store or sign evidence now, as a code for GET /api/health, or None: both keys must be
    stored, usable and still the ones this process works with, and `folders` writable with `room` bytes free. The log
    says which key and why, once for each change. Whose keys they are is asked where they are used (above)."""
    global _reported
    found, why = _problem(folders, room)
    if found != _reported:
        _reported = found
        if found:
            log.error("evidence storage: %s: %s", found, why)
        else:
            log.warning("evidence storage: usable again")
    return found


def _problem(folders: Iterable[Path], room: int) -> tuple[str | None, str]:
    try:
        keys.require_stored_master()
        keys.stored_signing_key()
    except (keys.KeyMaterialError, OSError) as e:  # an OSError's own message holds the path
        return "KEY_UNAVAILABLE", str(e) if isinstance(e, keys.KeyMaterialError) else type(e).__name__
    try:
        for folder in folders:
            if not os.access(folder, os.W_OK | os.X_OK):
                return "STORAGE_NOT_WRITABLE", f"the {folder.name} folder is missing or cannot be written"
            if shutil.disk_usage(folder).free < room:
                return "STORAGE_FULL", f"less than {room} bytes are free for the {folder.name} folder"
    except OSError as e:
        return "STORAGE_UNAVAILABLE", type(e).__name__
    return None, ""


def report_at_start_up(db: Session, folders: Iterable[Path], room: int) -> None:
    """The keys' state in the start-up log, before anybody finds out by a refused capture. It never stops the API: what is
    stored can still be read, and a new installation is provisioned after its first start-up as well. Read-only."""
    problem(folders, room)
    try:
        require_own_signing_key(db)
    except keys.KeyMismatchError as e:
        log.error("nothing will be signed: %s", e)
    except (keys.KeyMaterialError, OSError):
        pass  # no usable key: said above
    for name in keys.readable_by_others():
        log.warning("%s may be read or changed by other accounts of this machine: it should be its owner's only (0600)",
                    name)
