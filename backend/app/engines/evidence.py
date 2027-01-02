"""Evidence integrity & chain of custody (ZA-EVD-001).

Acknowledge only after: encrypted payload durably stored -> MANIFEST_CREATED event
appended to the tenant ledger (prev-hash chained) in the same DB transaction.
Erasure appends events; history is never rewritten.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import struct
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import and_, bindparam, func, select, text
from sqlalchemy.orm import Session

from ..db import CELL_ID, DATA_DIR
from ..models import (EvidenceArtifact, EvidenceLedgerEvent, EvidencePackage, Issue, LedgerCheckpoint, LegalHold,
                      TenantLedgerHead, new_id, utcnow)
from ..platform import canonical_json, caused_by, emit, ensure_utc, lock_record_seq, next_record_seq, sha256_hex
from . import custody, keys

log = logging.getLogger(__name__)
OBJECT_DIR = DATA_DIR / "objects"
WORM_DIR = DATA_DIR / "worm"
PACKAGE_DIR = DATA_DIR / "packages"
FOLDERS = (OBJECT_DIR, WORM_DIR, PACKAGE_DIR)
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # one evidence file (POST /evidence/upload)
for _d in FOLDERS:
    _d.mkdir(parents=True, exist_ok=True)

LEDGER_DOMAIN = b"ZOIKO-ASSURE-EVIDENCE-LEDGER-v1"
LEAF_DOMAIN = b"ZOIKO-ASSURE-CHECKPOINT-LEAF-v1"
GENESIS_HASH = "0" * 64
MERKLE_ALGORITHM = "SHA-256/binary/sorted-leaves/odd-carry-up/v1"


def ledger_hash(tenant_id: str, seq: int, prev_hash: str, body: dict) -> str:
    return hashlib.sha256(LEDGER_DOMAIN + tenant_id.encode() + struct.pack(">Q", seq)
                          + bytes.fromhex(prev_hash) + canonical_json(body)).hexdigest()


def event_holds(tenant_id: str, seq: int, prev_hash: str, e) -> bool:
    """Whether a stored event is the one that was appended at `seq` after `prev_hash`. Its type, item and reason are also
    columns of the row, which is what the API shows and the lifecycle is read from, and only the body is in the hash: a
    column that was rewritten in the database used to pass every check (ZA-EVD-001 §05: the ledger detects "deletion,
    insertion or modification of earlier events"). The body has named all three since the first event."""
    body = e.canonical_event_body
    try:
        return (e.ledger_seq == seq and e.previous_event_hash == prev_hash and isinstance(body, dict)
                and ledger_hash(tenant_id, seq, prev_hash, body) == e.event_hash
                and all(canonical_json(getattr(e, k)) == canonical_json(body[k]) for k in ("event_type", "evidence_id", "reason")))
    except (KeyError, TypeError, ValueError):
        return False


def append_ledger_event(db: Session, *, tenant_id: str, evidence_id: str, event_type: str, body: dict,
                        actor_id: str, reason: str | None = None, batch_id: str | None = None) -> EvidenceLedgerEvent:
    """Serialized atomic append under the tenant-head lock (EVD-REQ-005).

    The cell's record-sequence row is taken first (app/platform.py lock_record_seq), then the head: the order of every
    ledger write. A capture and a hold take the record sequence before they append (their record_seq); verification,
    supersession, invalidation and erasure took the head first and the record sequence after it, for their event, so a
    capture and one of them waited for each other and PostgreSQL failed one (P0, 16 December 2026)."""
    lock_record_seq(db)
    head = db.execute(select(TenantLedgerHead).where(TenantLedgerHead.tenant_id == tenant_id).with_for_update()).scalars().first()
    if head is None:
        head = TenantLedgerHead(tenant_id=tenant_id, current_seq=0, current_event_hash=GENESIS_HASH)
        db.add(head)
        db.flush()
    seq = head.current_seq + 1
    full_body = {"event_type": event_type, "evidence_id": evidence_id, "reason": reason, **body}
    full_body = json.loads(canonical_json(full_body))
    h = ledger_hash(tenant_id, seq, head.current_event_hash, full_body)
    ev = EvidenceLedgerEvent(tenant_id=tenant_id, ledger_seq=seq, evidence_id=evidence_id, event_type=event_type,
                             previous_event_hash=head.current_event_hash, event_hash=h, canonical_event_body=full_body,
                             actor_id=actor_id, reason=reason, record_batch_id=batch_id or new_id())
    db.add(ev)
    head.current_seq = seq
    head.current_event_hash = h
    head.updated_at = utcnow()
    db.flush()
    return ev


class EvidenceKeyUnavailable(HTTPException):
    """Evidence cannot be captured without its key (ZA-EVD-001 §25: do not capture, fail explicitly). 503, as for every
    temporary unavailability (ZA-API-001). The answer says neither which key nor why: that is in the server's log."""

    def __init__(self):
        super().__init__(503, {"error": "EVIDENCE_KEY_UNAVAILABLE",
                               "message": "Evidence cannot be captured at the moment. Nothing was stored; try again "
                                          "later or contact your administrator."})


@contextmanager
def _key_for_capture():
    try:
        yield
    except (keys.KeyMaterialError, OSError) as e:  # an OSError's own message holds the path
        log.error("evidence not captured, no usable key: %s", e if isinstance(e, keys.KeyMaterialError)
                  else type(e).__name__)
        raise EvidenceKeyUnavailable() from None


UPLOAD_SOURCE = "upload:"  # an uploaded item's source_system: this and the file name


def field_limit(column: str) -> int:
    """How many characters the database holds of a text that describes an item (PostgreSQL refuses more, SQLite does not)."""
    return EvidenceArtifact.__table__.c[column].type.length


def _require_recordable(stated: dict) -> None:
    """Refuses, before anything is written, what cannot be recorded as given (ZA-API-001 API-REQ-033 field length; ZA-EVD-001
    HUMAN_UPLOAD "original filename/content type"): a text longer than its column or with a NUL character, which
    PostgreSQL would answer with an error, and a blank title or file name. Nothing is shortened. All problems are named at
    once, in the form of FastAPI's own field errors."""
    problems = []
    for column, text in stated.items():
        if not isinstance(text, str):
            continue
        field, label, limit = column, column.replace("_", " "), field_limit(column)
        if column == "source_system" and text.startswith(UPLOAD_SOURCE):
            field, label, limit, text = "file", "file name", limit - len(UPLOAD_SOURCE), text.removeprefix(UPLOAD_SOURCE)
        if field in ("title", "file") and not text.strip():
            kind, why = "string_too_short", "must not be blank"
        elif len(text) > limit:
            kind, why = "string_too_long", f"must have at most {limit} characters; it has {len(text)}"
        elif "\x00" in text:
            kind, why = "value_error", "must not contain a NUL character"
        else:
            continue
        problems.append({"type": kind, "loc": ["body", field], "msg": f"The {label} {why}"})
    if problems:
        raise HTTPException(422, problems)


def _already_captured(db: Session, tenant_id: str, capture_key: str, content: bytes, stated: dict) -> EvidenceArtifact | None:
    """What an earlier, committed capture with this key made. ZA-EVD-001 §03 "Idempotency": a repeated request gets that
    item; another request under the same key is a conflict, in whatever it differs. Only the file used to be compared, so
    the same file sent for another entity or period was answered with the first item, as if it had been captured."""
    art = db.execute(select(EvidenceArtifact).where(EvidenceArtifact.tenant_id == tenant_id,
                                                    EvidenceArtifact.capture_key == capture_key)).scalars().first()
    if art is None:
        return None
    with _key_for_capture():
        same = art.plaintext_hmac == keys.hmac_plaintext(tenant_id, content)
    held = {k: getattr(art, k) for k in stated}
    if not same or {k: ensure_utc(v) if isinstance(v, datetime) else v for k, v in held.items()} != stated:
        raise HTTPException(409, "IDEMPOTENCY_CONFLICT: same capture key with different payload")
    return art


def capture_evidence(db: Session, *, tenant_id: str, entity_id: str, content: bytes, title: str, content_type: str,
                     origin_class: str, acquisition_method: str, provenance_class: str, coverage_from: datetime,
                     coverage_to: datetime, valid_until: datetime, actor_id: str, data_classification: str = "CUSTOMER_CONFIDENTIAL",
                     source_system: str | None = None, source_run_id: str | None = None,
                     source_observed_at: datetime | None = None, source_checksum: str | None = None,
                     idempotency_key: str | None = None) -> EvidenceArtifact:
    capture_key = sha256_hex(f"{tenant_id}|{source_run_id or ''}|{idempotency_key or new_id()}")
    stated = {"entity_id": entity_id, "title": title, "content_type": content_type, "origin_class": origin_class,
              "acquisition_method": acquisition_method, "provenance_class": provenance_class,
              "data_classification": data_classification, "source_system": source_system,
              "coverage_from": ensure_utc(coverage_from), "coverage_to": ensure_utc(coverage_to),
              "valid_until": ensure_utc(valid_until), "source_observed_at": ensure_utc(source_observed_at),
              "source_checksum": source_checksum}
    _require_recordable(stated)
    with _key_for_capture():  # first: under another key even a repeated capture would look like a different payload
        custody.require_own_master_key(db, tenant_id)
    if existing := _already_captured(db, tenant_id, capture_key, content, stated):
        return existing
    evidence_id = new_id()
    with _key_for_capture():
        plaintext_hmac = keys.hmac_plaintext(tenant_id, content)
        ciphertext, wrapped = keys.encrypt_payload(tenant_id, evidence_id, content)
    object_key = new_id().replace("-", "")  # opaque, non-PII object key
    path = OBJECT_DIR / f"{object_key}.bin"
    with open(path, "wb") as f:  # durable upload before manifest commit
        f.write(ciphertext)
        f.flush()
        os.fsync(f.fileno())
    try:
        lock_record_seq(db)  # of two copies of one request at the same moment, the second finds the first one's item here
        if existing := _already_captured(db, tenant_id, capture_key, content, stated):
            path.unlink(missing_ok=True)
            return existing
        seq = next_record_seq(db)
        art = EvidenceArtifact(
            evidence_id=evidence_id, tenant_id=tenant_id, home_cell=CELL_ID, capture_key=capture_key, **stated,
            source_run_id=source_run_id, captured_at=utcnow(), ledger_seq=0, size_bytes=len(content),
            plaintext_hmac=plaintext_hmac, fingerprint_key_version=keys.FINGERPRINT_KEY_VERSION,
            ciphertext_digest=hashlib.sha256(ciphertext).hexdigest(), object_key=object_key, wrapped_dek=wrapped,
            record_seq=seq, uploader_id=actor_id,
            review_status="PENDING_REVIEW" if origin_class == "HUMAN_UPLOAD" else None)
        db.add(art)
        db.flush()
        ev = append_ledger_event(db, tenant_id=tenant_id, evidence_id=evidence_id, event_type="MANIFEST_CREATED",
                                 actor_id=actor_id, body={
                                     "origin_class": origin_class, "acquisition_method": acquisition_method,
                                     "provenance_class": provenance_class, "coverage": [art.coverage_from, art.coverage_to],
                                     "plaintext_hmac": plaintext_hmac, "fingerprint_key_version": keys.FINGERPRINT_KEY_VERSION,
                                     "ciphertext_digest": art.ciphertext_digest, "size_bytes": len(content),
                                     "source_run_id": source_run_id, "source_checksum": source_checksum,
                                     "captured_at": art.captured_at})
        art.ledger_seq = ev.ledger_seq
        emit(db, event_type="evidence.captured", aggregate_type="EvidenceArtifact", aggregate_id=evidence_id,
             tenant_id=tenant_id, entity_id=entity_id, record_seq=seq,
             payload={"ledger_seq": ev.ledger_seq, "event_hash": ev.event_hash, "source_run_id": source_run_id,
                      "origin_class": origin_class})
        db.flush()
        return art
    except Exception:
        path.unlink(missing_ok=True)  # orphan cleanup: payload without committed manifest is not evidence
        raise


# What an item's ledger events make of it. The later entry stands, whatever the order of the events: a successor named for
# invalidated or erased evidence (EVD §13 "supersede/invalidate prior as appropriate") does not make the item usable
# again, and nothing brings an erased payload back (EVD §14 "The current artifact projection is ERASED").
_ENDINGS = {"SUPERSEDED": "SUPERSEDED", "INVALIDATED": "INVALIDATED", "PAYLOAD_ERASED": "ERASED"}
LIFECYCLE_EVENT_TYPES = tuple(_ENDINGS)  # the only events _fold_lifecycle acts on


def _fold_lifecycle(event_types) -> str:
    """An artifact's lifecycle from its ledger event types."""
    seen = set(event_types)
    return next((state for event, state in reversed(_ENDINGS.items()) if event in seen), "ACTIVE")


def lifecycle(db: Session, art: EvidenceArtifact) -> str:
    return _fold_lifecycle(db.execute(select(EvidenceLedgerEvent.event_type).where(
        EvidenceLedgerEvent.tenant_id == art.tenant_id, EvidenceLedgerEvent.evidence_id == art.evidence_id)
        .order_by(EvidenceLedgerEvent.ledger_seq)).scalars())


def lifecycles(db: Session, tenant_id: str, arts: list) -> dict[str, str]:
    """lifecycle() for a tenant's artifacts (or rows with their evidence_id) from one read of its ledger, for list
    views (one query, not one per artifact). Only the event types _fold_lifecycle acts on are read (every other event
    leaves the lifecycle as it was, T1), and for one page only the events of its artifacts."""
    events: dict[str, list[str]] = {}
    q = select(EvidenceLedgerEvent.evidence_id, EvidenceLedgerEvent.event_type).where(
        EvidenceLedgerEvent.tenant_id == tenant_id, EvidenceLedgerEvent.event_type.in_(LIFECYCLE_EVENT_TYPES))
    if len(arts) <= 200:
        q = q.where(EvidenceLedgerEvent.evidence_id.in_([a.evidence_id for a in arts]))
    for evidence_id, event_type in db.execute(q.order_by(EvidenceLedgerEvent.ledger_seq)):
        events.setdefault(evidence_id, []).append(event_type)
    return {a.evidence_id: _fold_lifecycle(events.get(a.evidence_id, ())) for a in arts}


# Whether an item is still what was captured: a dimension of its own, never folded into the lifecycle (EVD-REQ-032).
# ZA-EVD-001 §01 "Integrity verification: VERIFIED, FAILED, NOT_YET_CHECKED".
INTEGRITY_FAILED, NOT_YET_CHECKED = "FAILED", "NOT_YET_CHECKED"


def integrities(db: Session, tenant_id: str, arts: list) -> dict[str, str]:
    """What the latest recorded check of each artifact (verify_evidence) found; NOT_YET_CHECKED where there was none, which
    is no failure. The latest decides: an object restored from a backup and verified is intact again (EVD §16)."""
    q = select(EvidenceLedgerEvent.evidence_id, EvidenceLedgerEvent.canonical_event_body).where(
        EvidenceLedgerEvent.tenant_id == tenant_id, EvidenceLedgerEvent.event_type == "VERIFIED")
    if len(arts) <= 200:
        q = q.where(EvidenceLedgerEvent.evidence_id.in_([a.evidence_id for a in arts]))
    latest = {evidence_id: body["result"] for evidence_id, body in db.execute(q.order_by(EvidenceLedgerEvent.ledger_seq))}
    return {a.evidence_id: latest.get(a.evidence_id, NOT_YET_CHECKED) for a in arts}


def integrity(db: Session, art: EvidenceArtifact) -> str:
    return integrities(db, art.tenant_id, [art])[art.evidence_id]


def condition_from(art, lc: str, at: datetime | None = None, *, integrity: str) -> str:
    """condition() for an artifact (or a row with its valid_until) whose lifecycle and integrity are already known."""
    at = ensure_utc(at) or datetime.now(timezone.utc)
    if lc == "ERASED":
        return "ERASED"
    if lc == "INVALIDATED" or integrity == INTEGRITY_FAILED:  # STA §14 "Evidence integrity check fails: Evidence INVALID"
        return "INVALID"
    if ensure_utc(art.valid_until) < at:
        return "STALE"
    return "CURRENT"


def condition(db: Session, art: EvidenceArtifact, at: datetime | None = None) -> str:
    return condition_from(art, lifecycle(db, art), at, integrity=integrity(db, art))


def active_hold(db: Session, art: EvidenceArtifact) -> LegalHold | None:
    return db.execute(select(LegalHold).where(LegalHold.evidence_id == art.evidence_id,
                                              LegalHold.status == "ACTIVE")).scalars().first()


def _active_holds(tenant_id: str) -> tuple:
    """The tenant's legal holds in force (status ACTIVE): what held_evidence_ids and held_evidence_count read."""
    return LegalHold.tenant_id == tenant_id, LegalHold.status == "ACTIVE"


def held_evidence_ids(db: Session, tenant_id: str) -> set[str]:
    """The tenant's artifacts that active_hold() would find a hold for, in one query (list views)."""
    return set(db.execute(select(LegalHold.evidence_id).where(*_active_holds(tenant_id))).scalars())


def held_evidence_count(db: Session, tenant_id: str) -> int:
    """How many of the tenant's artifacts are under a legal hold in force: the artifacts GET /evidence shows with
    legal_hold true (held_evidence_ids), each counted once however many holds it has, counted in the database (T2 tab
    counts: the Retention & Legal Holds tab)."""
    return db.execute(select(func.count(func.distinct(LegalHold.evidence_id))).select_from(LegalHold)
                      .join(EvidenceArtifact, and_(EvidenceArtifact.evidence_id == LegalHold.evidence_id,
                                                   EvidenceArtifact.tenant_id == tenant_id))
                      .where(*_active_holds(tenant_id))).scalar_one()


def _key_opens_neighbours(db: Session, art: EvidenceArtifact) -> bool:
    """Whether the key in use opens the evidence captured just before and just after this item. If it does and does not
    open this item, the item's own stored key is probably damaged: worth an incident, but no proof, since this one item
    may have been captured under another key. Only a key identifier stored with the evidence could tell. One neighbour is
    not enough: a master key replaced between the two captures opens one side only."""
    others = select(EvidenceArtifact).where(EvidenceArtifact.tenant_id == art.tenant_id,
                                            EvidenceArtifact.wrapped_dek.is_not(None))
    for side in (others.where(EvidenceArtifact.ledger_seq < art.ledger_seq).order_by(EvidenceArtifact.ledger_seq.desc()),
                 others.where(EvidenceArtifact.ledger_seq > art.ledger_seq).order_by(EvidenceArtifact.ledger_seq)):
        other = db.execute(side.limit(1)).scalars().first()
        if other is None:
            return False
        try:
            keys.unwrap_dek(other.tenant_id, other.evidence_id, other.wrapped_dek)
        except keys.KeyMismatchError:
            return False
    return True


def verify_evidence(db: Session, art: EvidenceArtifact, actor_id: str) -> dict:
    """Checks the stored payload and records the outcome. A key that is missing, unreadable or not the evidence's own is
    no evidence damage (ZA-EVD-001 §25: fail explicitly): the check is refused with the key's error and nothing is
    recorded, unless the stored object itself is missing or altered, or the item's stored key is not whole, which no key
    is needed to see."""
    result = {"evidence_id": art.evidence_id, "checks": []}
    ok, why = True, ""
    if art.object_key is None or art.wrapped_dek is None:
        result["checks"].append({"check": "PAYLOAD", "result": "PAYLOAD_ERASED"})
        result["result"] = "PAYLOAD_NOT_AVAILABLE"
        return result
    path = OBJECT_DIR / f"{art.object_key}.bin"
    if not path.exists():
        ok = False
        result["checks"].append({"check": "OBJECT_PRESENT", "result": "FAILED"})
    else:
        ct = path.read_bytes()
        d_ok = hashlib.sha256(ct).hexdigest() == art.ciphertext_digest
        result["checks"].append({"check": "CIPHERTEXT_DIGEST", "result": "VERIFIED" if d_ok else "FAILED"})
        try:
            if len(art.wrapped_dek) != keys.WRAPPED_DEK_BYTES:
                raise ValueError("the stored evidence key is not whole")
            pt = keys.decrypt_payload(art.tenant_id, art.evidence_id, ct, art.wrapped_dek)
            h_ok = keys.hmac_plaintext(art.tenant_id, pt, art.fingerprint_key_version) == art.plaintext_hmac
        except (keys.KeyMaterialError, OSError) as e:
            if isinstance(e, keys.KeyMismatchError) and _key_opens_neighbours(db, art):
                h_ok = False  # it cannot be verified while its neighbours can: reported, with both possible causes
                why = ": its stored key is damaged or it was captured under another key" if d_ok else ""
            elif d_ok:
                raise
            else:
                h_ok = None  # the object is damaged whatever the key; the fingerprint could not be checked
        except Exception:
            h_ok = False
        if h_ok is not None:
            result["checks"].append({"check": "PLAINTEXT_HMAC", "result": "VERIFIED" if h_ok else "FAILED"})
        ok = ok and d_ok and bool(h_ok)
    if not ok:  # erased since it was read here, its object is gone and nothing is damaged
        lock_record_seq(db)
        db.refresh(art)
        if art.object_key is None or art.wrapped_dek is None:
            return verify_evidence(db, art, actor_id)
    result["result"] = "VERIFIED" if ok else "FAILED"
    append_ledger_event(db, tenant_id=art.tenant_id, evidence_id=art.evidence_id, event_type="VERIFIED",
                        actor_id=actor_id, body={"result": result["result"], "checks": result["checks"]})
    emit(db, event_type="evidence.verified", aggregate_type="EvidenceArtifact", aggregate_id=art.evidence_id,
         tenant_id=art.tenant_id, entity_id=art.entity_id, payload={"result": result["result"]})
    if not ok:
        _integrity_incident(db, art.tenant_id, f"Evidence {art.evidence_id} integrity verification FAILED{why}",
                            art.evidence_id, scope="EVIDENCE", entity_id=art.entity_id,
                            failed=[c["check"] for c in result["checks"] if c["result"] != "VERIFIED"])
    return result


def read_payload(art: EvidenceArtifact) -> bytes:
    if art.object_key is None or art.wrapped_dek is None:
        raise HTTPException(410, "Payload erased")
    ct = (OBJECT_DIR / f"{art.object_key}.bin").read_bytes()
    pt = keys.decrypt_payload(art.tenant_id, art.evidence_id, ct, art.wrapped_dek)
    if keys.hmac_plaintext(art.tenant_id, pt, art.fingerprint_key_version) != art.plaintext_hmac:
        raise HTTPException(500, "Integrity failure: plaintext HMAC mismatch")
    return pt


def read_refusal(error: Exception) -> str:
    """Why read_payload refused, for the audit trail: one of a few fixed texts, never the error's own message, which may
    name a storage path. A key failure is not reported as damaged evidence (verify_evidence)."""
    if isinstance(error, keys.KeyMaterialError):
        return "the evidence key is missing or could not be used; the evidence was not checked"
    if isinstance(error, FileNotFoundError):
        return "the stored evidence is missing"
    if isinstance(error, OSError):
        return "the stored evidence or its key could not be read"
    if isinstance(error, (InvalidTag, ValueError, HTTPException)):
        return "the stored evidence does not match what was captured"
    return "the evidence could not be read"


def erase_payload(db: Session, art: EvidenceArtifact, actor_id: str, reason: str) -> Path | None:
    """Records the destruction of the payload and destroys its key (EVD §14). Returns the stored object, which the caller
    deletes with delete_object once the transaction is committed: deleted before, a failure would leave evidence
    destroyed with nothing on record. None: the payload was erased already, and nothing is recorded a second time.

    Holds are looked up under the record-sequence lock, which placing one takes too (governance.place_legal_hold): a hold
    committed by then is seen, and one placed later finds the payload gone."""
    lock_record_seq(db)
    db.refresh(art)
    if art.object_key is None and art.wrapped_dek is None:
        return None
    if active_hold(db, art):
        raise HTTPException(409, "Legal hold active: payload destruction blocked (EVD-REQ-020)")
    append_ledger_event(db, tenant_id=art.tenant_id, evidence_id=art.evidence_id, event_type="ERASE_REQUESTED",
                        actor_id=actor_id, reason=reason, body={})
    stored = OBJECT_DIR / f"{art.object_key}.bin" if art.object_key else None
    art.wrapped_dek = None  # active-store crypto-shred of the per-evidence DEK
    art.object_key = None
    erased = append_ledger_event(
        db, tenant_id=art.tenant_id, evidence_id=art.evidence_id, event_type="PAYLOAD_ERASED",
        actor_id=actor_id, reason=reason,
        body={"destruction": "wrapped DEK destroyed; stored object deleted once this is committed",
              "backup_note": "Immutable backups expire per retention; restores replay erasure tombstones."})
    # ZA-EVD-001 §17 evidence.erased: "destruction result; ledger seq". Why it was erased stays in the ledger and the audit
    # record: a reason can name the person whose data it was (EVT-REQ-025).
    emit(db, event_type="evidence.erased", aggregate_type="EvidenceArtifact", aggregate_id=art.evidence_id,
         tenant_id=art.tenant_id, entity_id=art.entity_id,
         payload={"ledger_seq": erased.ledger_seq, "payload_destroyed": True})
    return stored


def delete_object(stored: Path | None) -> None:
    """Deletes an erased payload's object, after the commit that records the erasure. If it cannot be deleted, what stays
    is ciphertext whose key is destroyed: the erasure stands, and the log names the object for the operator
    (`python -m app.recovery verify` lists such objects too)."""
    if stored is None:
        return
    try:
        stored.unlink(missing_ok=True)
    except OSError as e:
        log.error("the object %s of an erased payload could not be deleted (%s); its key is destroyed", stored.name,
                  type(e).__name__)


# ---------------------------------------------------------------- chain verification
def verify_chain(db: Session, tenant_id: str) -> dict:
    events = db.execute(select(EvidenceLedgerEvent).where(EvidenceLedgerEvent.tenant_id == tenant_id)
                        .order_by(EvidenceLedgerEvent.ledger_seq)).scalars().all()
    head = db.get(TenantLedgerHead, tenant_id)
    prev = GENESIS_HASH
    first_fail = None
    for i, e in enumerate(events, start=1):
        if not event_holds(tenant_id, i, prev, e):
            first_fail = e.ledger_seq
            break
        prev = e.event_hash
    head_ok = head is not None and first_fail is None and head.current_seq == len(events) and head.current_event_hash == prev
    result = "VERIFIED" if (first_fail is None and (head_ok or not events)) else "FAILED"
    if head and result == "VERIFIED":
        head.last_verified_seq = head.current_seq
    if result == "FAILED":
        _integrity_incident(db, tenant_id, f"Tenant ledger verification failed at seq {first_fail or 'head'}", tenant_id,
                            failed=["LEDGER_CHAIN" if first_fail else "LEDGER_HEAD"])
    return {"tenant_id": tenant_id, "events_checked": len(events), "result": result, "first_failing_seq": first_fail,
            "head_seq": head.current_seq if head else 0, "head_hash": head.current_event_hash if head else None,
            "verifier_build": "za-ledger-verifier:1.0.0", "completed_at": utcnow().isoformat()}


def _integrity_incident(db, tenant_id, title, ref_id, *, scope="LEDGER", failed=(), entity_id=None):
    iss = Issue(issue_id=new_id(), tenant_id=tenant_id, title=title, issue_type="INTEGRITY_INCIDENT", severity="CRITICAL",
                priority="P0", source_ref_type="Integrity", source_ref_id=ref_id, dedupe_key=f"integrity:{ref_id}:{title}")
    # ZA-EVD-001 §17 evidence.integrity_failed: "scope; failure code; incident ref; severity" (always SECURITY_CRITICAL)
    incident = emit(db, event_type="evidence.integrity_failed", aggregate_type="Integrity", aggregate_id=ref_id,
                    tenant_id=tenant_id, entity_id=entity_id,
                    payload={"scope": scope, "failed_checks": list(failed), "incident_id": iss.issue_id})
    db.add(iss)
    db.flush()  # assigns its initial state, which the CREATED event records
    # Its creation record, as every other issue producer writes it (governance.record_issue_created), raised by the
    # system; the reason is the helper's default, this incident's own description (the title).
    from .governance import record_issue_created
    with caused_by(db, incident.event_id):
        record_issue_created(db, issue=iss, actor_id="system")


# ---------------------------------------------------------------- Merkle checkpointing
def leaf_hash(tenant_id: str, head_seq: int, head_hash: str) -> str:
    return hashlib.sha256(b"\x00" + LEAF_DOMAIN + tenant_id.encode() + struct.pack(">Q", head_seq)
                          + bytes.fromhex(head_hash)).hexdigest()


def _node(l: str, r: str) -> str:
    return hashlib.sha256(b"\x01" + bytes.fromhex(l) + bytes.fromhex(r)).hexdigest()


def merkle_root_and_proofs(leaves: list[str]) -> tuple[str, list[list[dict]]]:
    proofs: list[list[dict]] = [[] for _ in leaves]
    level = [(h, [i]) for i, h in enumerate(leaves)]
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level), 2):
            if i + 1 == len(level):
                nxt.append(level[i])  # odd leaf carried up unchanged
                continue
            (lh, li), (rh, ri) = level[i], level[i + 1]
            for idx in li:
                proofs[idx].append({"position": "RIGHT", "sibling": rh})
            for idx in ri:
                proofs[idx].append({"position": "LEFT", "sibling": lh})
            nxt.append((_node(lh, rh), li + ri))
        level = nxt
    return level[0][0], proofs


def tenant_leaf(cp: LedgerCheckpoint, tenant_id: str) -> dict | None:
    """The organisation's leaf, when ``cp`` is that organisation's own checkpoint: exactly one leaf, its own. A cell
    checkpoint (several organisations' heads, as POST /ledger/checkpoint took before security review L1) is no single
    organisation's: None, so no organisation-facing response or package is built from one."""
    leaves = cp.leaves if isinstance(cp.leaves, list) else []
    if len(leaves) == 1 and isinstance(leaves[0], dict) and leaves[0].get("tenant_id") == tenant_id:
        return leaves[0]
    return None


# tenant_leaf's test in SQL, for each database the app runs on: exactly one leaf, an object whose tenant_id is the
# organisation's ID as a JSON string. The database then returns the organisation's own checkpoints instead of every
# checkpoint in the cell (T4.11). The JSON path is written out rather than bound, so the statement's expression is the
# same on every call. The CASE keeps json_array_length (which PostgreSQL refuses for a value that is not an array) from
# seeing any other value.
_OWN_CHECKPOINT_SQL = {
    "postgresql": "(CASE WHEN json_typeof(evidence_ledger_checkpoint.leaves) = 'array' "
                  "THEN json_array_length(evidence_ledger_checkpoint.leaves) END = 1 "
                  "AND json_typeof(evidence_ledger_checkpoint.leaves -> 0 -> 'tenant_id') = 'string' "
                  "AND (evidence_ledger_checkpoint.leaves -> 0 ->> 'tenant_id') = :checkpoint_tenant)",
    "sqlite": "(CASE WHEN json_type(evidence_ledger_checkpoint.leaves) = 'array' "
              "THEN json_array_length(evidence_ledger_checkpoint.leaves) END = 1 "
              "AND json_type(evidence_ledger_checkpoint.leaves, '$[0].tenant_id') = 'text' "
              "AND json_extract(evidence_ledger_checkpoint.leaves, '$[0].tenant_id') = :checkpoint_tenant)",
}


def tenant_checkpoints(db: Session, tenant_id: str, *, limit: int | None = None) -> list[tuple[LedgerCheckpoint, dict]]:
    """The organisation's own checkpoints (tenant_leaf), newest first, each with its leaf: with ``limit``, the newest
    ``limit`` of them. evidence_ledger_checkpoint has no tenant column and no RLS (open finding EIP-26), so every
    organisation's checkpoints are in it. The database selects the organisation's own rows by tenant_leaf's test in SQL
    (_OWN_CHECKPOINT_SQL), so other organisations' checkpoints are neither read nor parsed here (T4.11). tenant_leaf is
    still applied to every row read: it remains what keeps another organisation's checkpoints, and the cell checkpoints,
    out of an organisation's view (security review L1)."""
    query = select(LedgerCheckpoint).order_by(LedgerCheckpoint.created_at.desc())
    own_sql = _OWN_CHECKPOINT_SQL.get(db.get_bind().dialect.name)
    if own_sql is not None:
        query = query.where(text(own_sql).bindparams(bindparam("checkpoint_tenant", tenant_id)))
        if limit is not None:
            query = query.limit(limit)
    own = [(cp, leaf) for cp in db.execute(query).scalars() if (leaf := tenant_leaf(cp, tenant_id)) is not None]
    return own if limit is None else own[:limit]


def create_checkpoint(db: Session, *, tenant_id: str | None) -> LedgerCheckpoint | None:
    """A signed Merkle checkpoint of ledger heads, or None when there is nothing new to anchor. Every caller states the
    scope (``tenant_id`` has no default):

    * an organisation (POST /ledger/checkpoint and package builds, in the caller's own tenant context): that
      organisation's head only, selected and updated by its tenant ID here, not by RLS alone (SQLite has none), so no
      other organisation's head is read or changed (security review L1). It is taken when no checkpoint of the
      organisation's own (tenant_leaf) covers its current head, and its window starts where that organisation's own
      previous checkpoint ended (none: now). The event is recorded under that organisation (migration 0005: a tenant
      scope cannot write no-tenant outbox rows) and carries no leaf count.
    * None: the cell checkpoint over every head changed since it was last checkpointed, windowed from the latest
      checkpoint of any scope, for system scope only. No API route takes it (the demo seed does, app/seed.py).

    Both sign the same v1 manifest (checkpoint_manifest), so stored packages and the offline verifier are unchanged."""
    if tenant_id is None:
        heads = db.execute(select(TenantLedgerHead)).scalars().all()
        changed = [h for h in heads if h.current_seq > (h.last_checkpointed_seq or 0)]
        prev = db.execute(select(LedgerCheckpoint).order_by(LedgerCheckpoint.created_at.desc()).limit(1)).scalars().first()
    else:
        head = db.execute(select(TenantLedgerHead).where(TenantLedgerHead.tenant_id == tenant_id)).scalars().first()
        own = tenant_checkpoints(db, tenant_id, limit=1)
        prev, covered = (own[0][0], own[0][1]["head_seq"]) if own else (None, 0)
        changed = [head] if head is not None and head.current_seq > covered else []
    if not changed:
        return None
    changed.sort(key=lambda h: h.tenant_id.encode())  # deterministic leaf ordering
    leaves = [{"tenant_id": h.tenant_id, "head_seq": h.current_seq, "head_hash": h.current_event_hash,
               "leaf": leaf_hash(h.tenant_id, h.current_seq, h.current_event_hash)} for h in changed]
    root, _ = merkle_root_and_proofs([l["leaf"] for l in leaves])
    now = utcnow()
    cp_id = new_id()
    manifest = {"checkpoint_id": cp_id, "cell_id": CELL_ID, "window_start": prev.window_end if prev else now,
                "window_end": now, "merkle_algorithm": MERKLE_ALGORITHM, "merkle_root": root,
                "leaf_count": len(leaves), "leaves": [l["leaf"] for l in leaves]}
    manifest_bytes = canonical_json(manifest)
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    sig = custody.sign(db, manifest_bytes)
    tsa_url = os.environ.get("ZA_TSA_URL")
    tsa_status = "TSA_PENDING"
    tsa_note = ("No RFC 3161 TSA configured (ZA_TSA_URL). Root is cell-signed; external timestamp pending. "
                "No local time is presented as TSA time.") if not tsa_url else f"Queued for TSA {tsa_url}"
    worm = WORM_DIR / f"checkpoint-{cp_id}.json"
    worm.write_bytes(canonical_json({"manifest": manifest, "cell_signature": sig, "signer_key_id": keys.signer_key_id(),
                                     "public_key_pem": keys.public_key_pem(), "tsa_status": tsa_status}))
    os.chmod(worm, 0o444)  # write-once integrity store (dev stand-in for Object Lock)
    cp = LedgerCheckpoint(checkpoint_id=cp_id, cell_id=CELL_ID, window_start=manifest["window_start"], window_end=now,
                          leaf_count=len(leaves), leaves=json.loads(canonical_json(leaves)), merkle_algorithm=MERKLE_ALGORITHM,
                          merkle_root=root, manifest_hash=manifest_hash, cell_signature=sig,
                          signer_key_id=keys.signer_key_id(), tsa_status=tsa_status, tsa_note=tsa_note,
                          worm_object_ref=str(worm.name), status=tsa_status)
    db.add(cp)
    for h in changed:
        h.last_checkpointed_seq = h.current_seq
        h.last_checkpointed_hash = h.current_event_hash
    payload = {"merkle_root": root, "tsa_status": tsa_status}
    if tenant_id is None:  # a cell event (no tenant): never in an organisation's outbox (GET /outbox, migration 0005)
        payload = {"leaf_count": len(leaves), **payload}
    emit(db, event_type="evidence.chain_checkpointed", aggregate_type="LedgerCheckpoint", aggregate_id=cp_id,
         tenant_id=tenant_id, payload=payload)
    db.flush()
    return cp


def checkpoint_manifest(cp: LedgerCheckpoint) -> dict:
    return {"checkpoint_id": cp.checkpoint_id, "cell_id": cp.cell_id, "window_start": cp.window_start,
            "window_end": cp.window_end, "merkle_algorithm": cp.merkle_algorithm, "merkle_root": cp.merkle_root,
            "leaf_count": cp.leaf_count, "leaves": [l["leaf"] for l in cp.leaves]}


# ---------------------------------------------------------------- packages
def build_package(db: Session, *, tenant_id: str, entity_id: str, period_from: datetime, period_to: datetime,
                  evidence: list[EvidenceArtifact], snapshots: list[dict], evaluations: list[dict], ipe: list[dict],
                  chains: list[dict],
                  include_payloads: bool, actor_id: str, record_cutoff_seq: int,
                  current_snapshots: frozenset[str] = frozenset()) -> EvidencePackage:
    """Signed, offline-verifiable assurance package (ZA-EVD-001 §17).

    ``current_snapshots``: the IDs of the snapshots the caller found to be the obligation's current assurance
    (assurance.not_current_because). The signed manifest presents every other one as historical.

    The whole package is one state of the records. Evidence is erased, held, captured and recorded under the record
    sequence, so the build takes it before it reads anything it states, and reads the evidence again once it holds it: a
    payload erased by then is not included and is reported erased, and an erasure that comes later waits until the
    package is recorded. A caller that selects the contents takes it before selecting them (create_package).

    Anchored by one of the organisation's own checkpoints (tenant_leaf), never by a cell checkpoint: the package's
    timestamp/checkpoint.json carries the signed checkpoint manifest, so it holds this organisation's leaf alone and a
    leaf count of 1, and no other organisation's leaf hash or activity count (security review L1)."""
    # The record sequence, then the ledger head (engines/locks.py ORDER; EIP-01): create_checkpoint, verify_chain and
    # append_ledger_event below write the head.
    lock_record_seq(db)
    for art in evidence:
        db.refresh(art)
    cp = create_checkpoint(db, tenant_id=tenant_id)
    if cp is None:  # nothing new since the organisation's latest own checkpoint, which then anchors the package
        own = tenant_checkpoints(db, tenant_id, limit=1)
        cp = own[0][0] if own else None
    leaf = tenant_leaf(cp, tenant_id) if cp is not None else None
    if leaf is None:
        raise HTTPException(409, "Tenant ledger has no checkpoint yet")
    idx = [l["leaf"] for l in cp.leaves].index(leaf["leaf"])
    _, proofs = merkle_root_and_proofs([l["leaf"] for l in cp.leaves])
    chain = db.execute(select(EvidenceLedgerEvent).where(EvidenceLedgerEvent.tenant_id == tenant_id,
                                                         EvidenceLedgerEvent.ledger_seq <= leaf["head_seq"])
                       .order_by(EvidenceLedgerEvent.ledger_seq)).scalars().all()
    package_id = new_id()
    members: dict[str, bytes] = {}
    verification = {"generated_at": utcnow(), "evidence": [], "redactions": [], "ledger": None,
                    "checkpoint": {"checkpoint_id": cp.checkpoint_id, "tsa_status": cp.tsa_status, "tsa_note": cp.tsa_note}}
    ledger_check = verify_chain(db, tenant_id)
    verification["ledger"] = ledger_check["result"]
    if ledger_check["result"] != "VERIFIED":
        raise HTTPException(409, "Ledger verification failed — package generation frozen (integrity incident)")
    for art in evidence:
        if art.ledger_seq > leaf["head_seq"]:
            continue
        entry = {"evidence_id": art.evidence_id, "lifecycle": lifecycle(db, art)}
        if include_payloads and art.object_key and art.wrapped_dek:
            pt = read_payload(art)  # HMAC verified internally before export (EVD-REQ-028)
            members[f"evidence/{art.evidence_id}"] = pt
            entry["plaintext_hmac_verified"] = True
            entry["payload_included"] = True
        else:
            entry["payload_included"] = False
            entry["note"] = "PAYLOAD_NOT_INCLUDED" if art.object_key else "PAYLOAD_ERASED"
        meta = {k: v for k, v in _art_meta(art).items()}
        members[f"manifests/{art.evidence_id}.json"] = canonical_json(meta)
        verification["evidence"].append(entry)
        append_ledger_event(db, tenant_id=tenant_id, evidence_id=art.evidence_id, event_type="EXPORT_INCLUDED",
                            actor_id=actor_id, body={"package_id": package_id})
    members["ledger-proofs/tenant-chain.json"] = canonical_json({
        "tenant_id": tenant_id, "genesis_hash": GENESIS_HASH, "domain": LEDGER_DOMAIN.decode(),
        "events": [{"ledger_seq": e.ledger_seq, "previous_event_hash": e.previous_event_hash, "event_hash": e.event_hash,
                    "canonical_event_body": e.canonical_event_body} for e in chain],
        "checkpointed_head": {"head_seq": leaf["head_seq"], "head_hash": leaf["head_hash"]}})
    members["merkle-proofs/tenant-head-inclusion.json"] = canonical_json({
        "tenant_id": tenant_id, "head_seq": leaf["head_seq"], "head_hash": leaf["head_hash"], "leaf": leaf["leaf"],
        "leaf_domain": LEAF_DOMAIN.decode(), "path": proofs[idx], "merkle_root": cp.merkle_root})
    members["timestamp/checkpoint.json"] = canonical_json({
        "manifest": checkpoint_manifest(cp), "cell_signature": cp.cell_signature, "signer_key_id": cp.signer_key_id,
        "tsa_status": cp.tsa_status, "tsa_token": None, "tsa_note": cp.tsa_note})
    members["assurance/snapshots.json"] = canonical_json(snapshots)
    members["assurance/applicability-evaluations.json"] = canonical_json(evaluations)
    members["assurance/ipe-proof.json"] = canonical_json(ipe)
    members["assurance/proof-chain.json"] = canonical_json(chains)  # one per snapshot (engines/proof_chain.py)
    members["signer-public-key.pem"] = keys.public_key_pem().encode()
    members["verification-report.json"] = canonical_json(verification)
    # What each snapshot says, as of when, and whether that is the obligation's assurance now (since generator 1.2.0):
    # the manifest's own record_cutoff_seq is the package's, not its snapshots' (EVD-REQ-027, TIM-REQ-006).
    presented = [{**{k: s[k] for k in ("snapshot_id", "obligation_lineage_id", "perspective", "record_cutoff_seq", "state",
                                       "snapshot_hash")},
                  "presented_as": "CURRENT" if s["snapshot_id"] in current_snapshots else "HISTORICAL"} for s in snapshots]
    manifest = {"format": "ZA-EVD-PKG/1.0", "package_id": package_id, "tenant_id": tenant_id, "entity_id": entity_id,
                "assurance_period": [ensure_utc(period_from), ensure_utc(period_to)], "record_cutoff_seq": record_cutoff_seq,
                "generator_version": "za-package-generator:1.2.0", "created_at": utcnow(),
                "dictionary_version": "ZA-GLS-001:1.0", "signer_key_id": keys.signer_key_id(),
                "evidence_ids": [a.evidence_id for a in evidence], "snapshot_ids": [s["snapshot_id"] for s in snapshots],
                "snapshots": presented,
                "members": {p: hashlib.sha256(b).hexdigest() for p, b in sorted(members.items())},
                "disclaimer": "Integrity/structural verification only; this package does not assert legal compliance."}
    mbytes = canonical_json(manifest)
    sig = custody.sign(db, mbytes)
    path = PACKAGE_DIR / f"{package_id}.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("package-manifest.json", mbytes)
        z.writestr("SIGNATURE", sig)
        for p, b in sorted(members.items()):
            z.writestr(p, b)
    pkg = EvidencePackage(package_id=package_id, tenant_id=tenant_id, entity_id=entity_id, period_from=period_from,
                          period_to=period_to, record_cutoff_seq=record_cutoff_seq,
                          scope={"evidence_ids": manifest["evidence_ids"], "snapshot_ids": manifest["snapshot_ids"],
                                 "snapshots": presented},
                          manifest_hash=hashlib.sha256(mbytes).hexdigest(), signer_key_id=keys.signer_key_id(),
                          file_ref=path.name, verification_report=json.loads(canonical_json(verification)),
                          created_by=actor_id)
    db.add(pkg)
    emit(db, event_type="evidence.package_signed", aggregate_type="EvidencePackage", aggregate_id=package_id,
         tenant_id=tenant_id, entity_id=entity_id, payload={
             "manifest_hash": pkg.manifest_hash, "signer_key_id": pkg.signer_key_id, "record_cutoff_seq": record_cutoff_seq})
    db.flush()
    # The file is written only once its row and event have flushed, so a build that fails before here leaves no file.
    # The caller removes it if its commit then fails (discard_package_file; EIP-05).
    path.write_bytes(buf.getvalue())
    return pkg


def discard_package_file(pkg: EvidencePackage) -> None:
    """Remove a package file whose row was not committed, so no unrecorded package is left on disk (EIP-05)."""
    (PACKAGE_DIR / pkg.file_ref).unlink(missing_ok=True)


def _held_key_id() -> str | None:
    """The identifier of the signing key held here, or None if there is none (checking a package never creates one)."""
    try:
        return keys.key_id_of(keys.held_public_key())
    except keys.MissingKeyError:
        return None


def stored_package_problems(pkg: EvidencePackage, data: bytes) -> list[str]:
    """Why the stored package file is not the package that was signed and recorded, or [] when it is (EVD-REQ-026: a
    package is immutable after signing).

    The recorded manifest_hash anchors the check: the file's manifest must be that manifest, every member must match
    its signed digest, no unsigned member may be present, and the signature must verify. A package signed with an
    earlier key is checked against its manifest and digests only, since its key is no longer held here."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        mbytes = z.read("package-manifest.json")
        if hashlib.sha256(mbytes).hexdigest() != pkg.manifest_hash:
            return ["the package manifest is not the one recorded when the package was signed"]
        manifest = json.loads(mbytes)
        problems = []
        if len(names) != len(set(names)):
            problems.append("duplicate member names")
        signed = manifest.get("members") or {}
        unexpected = sorted(set(names) - set(signed) - {"package-manifest.json", "SIGNATURE"})
        if unexpected:
            problems.append(f"{len(unexpected)} member(s) not in the signed manifest")
        changed = sorted(p for p, h in signed.items() if p not in names or hashlib.sha256(z.read(p)).hexdigest() != h)
        if changed:
            problems.append(f"{len(changed)} member(s) missing or not matching their signed digest")
        if "SIGNATURE" not in names:
            problems.append("the package signature is missing")
        elif pkg.signer_key_id == _held_key_id() and not keys.verify(mbytes, z.read("SIGNATURE").decode().strip()):
            problems.append("the package signature does not verify")
        return problems
    except (zipfile.BadZipFile, KeyError, ValueError, UnicodeDecodeError, OSError):
        return ["the stored package file is not a readable package"]


def _art_meta(a: EvidenceArtifact) -> dict:
    from ..platform import to_dict
    d = to_dict(a)
    d.pop("object_key", None)
    d.pop("capture_key", None)
    return d
