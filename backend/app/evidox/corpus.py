"""Signed public corpus releases, atomic activation, revocation (BLD-010/011). A release is ONE immutable row (manifest +
digest + HMAC signature), so a partially built release cannot exist; activation is a single-row UPDATE. Every read path
re-derives eligibility from live source state, so a revocation is effective immediately, before any rebuild.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json

from . import events
from .config import Settings
from .editorial import Actor, GovernanceError, _aware, audit, need_role
from .store import (ActiveRelease, CorpusRelease, FaqRevision, ReleaseActivation, Revocation, SourceRevision, Span, Source,
                    utcnow)

MOCK_SIGNING_KEY = "mock-signing-key-not-for-production-use-0000"


# ---- eligibility -----------------------------------------------------------------------------------------------------
def revision_eligibility(db, source_id: str, revision: str, now: dt.datetime | None = None) -> str | None:
    """None when the revision may be cited right now, else the reason it may not."""
    now = now or utcnow()
    if db.get(Revocation, (source_id, revision)):
        return "revoked"
    r = db.query(SourceRevision).filter_by(source_id=source_id, revision=revision).first()
    if r is None:
        return "unknown revision"
    if r.state != "published":
        return f"not published ({r.state})"
    if r.licence not in ("owned", "licensed", "public_domain"):
        return "no valid licence"
    if _aware(r.valid_from) > now:
        return "not yet effective"
    if r.valid_to is not None and _aware(r.valid_to) <= now:
        return "expired"
    return None


def span_eligibility(db, span_id: str, now: dt.datetime | None = None) -> str | None:
    sp = db.get(Span, span_id)
    if sp is None:
        return "unknown span"
    return revision_eligibility(db, sp.source_id, sp.revision, now)


# ---- signing ---------------------------------------------------------------------------------------------------------
def _key(settings: Settings) -> bytes:
    if settings.release_signing_key:
        return settings.release_signing_key.encode()
    if settings.mode == "mock":
        return MOCK_SIGNING_KEY.encode()
    raise GovernanceError("no release signing key configured")


def canonical(manifest: dict) -> str:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sign(settings: Settings, manifest: dict) -> tuple[str, str]:
    body = canonical(manifest)
    return hashlib.sha256(body.encode()).hexdigest(), hmac.new(_key(settings), body.encode(), hashlib.sha256).hexdigest()


def verify_release(settings: Settings, rel: CorpusRelease) -> str | None:
    digest = hashlib.sha256(rel.manifest_json.encode()).hexdigest()
    if digest != rel.digest:
        return "manifest digest mismatch"
    expect = hmac.new(_key(settings), rel.manifest_json.encode(), hashlib.sha256).hexdigest()
    return None if hmac.compare_digest(expect, rel.signature) else "signature invalid"


# ---- build / activate / rollback ---------------------------------------------------------------------------------------
def build_release(db, settings: Settings, actor: Actor, release_id: str) -> CorpusRelease:
    need_role(actor, "release_manager")
    if db.get(CorpusRelease, release_id):
        raise GovernanceError("release ids are immutable and cannot be reused")
    now = utcnow()
    records = []
    for f in db.query(FaqRevision).filter_by(state="APPROVED").order_by(FaqRevision.kb_id):
        spans = json.loads(f.span_ids)
        if why := [x for x in (span_eligibility(db, s, now) for s in spans) if x]:
            raise GovernanceError(f"{f.kb_id} is approved but not releasable: {why[0]}")
        srcs = []
        for sid in spans:
            sp = db.get(Span, sid)
            rev = db.query(SourceRevision).filter_by(source_id=sp.source_id, revision=sp.revision).one()
            srcs.append({"span_id": sid, "source_id": sp.source_id, "revision": sp.revision, "licence": rev.licence,
                         "url": db.get(Source, sp.source_id).canonical_url,
                         "title": db.get(Source, sp.source_id).title, "text_sha256": sp.text_sha256})
        records.append({"kb_id": f.kb_id, "faq_revision": f.revision, "answer_kind": f.intended_answer_kind,
                        "stage": f.capability_stage, "text": f.draft_text,
                        "text_sha256": hashlib.sha256(f.draft_text.encode()).hexdigest(), "sources": srcs,
                        "approved_by": [a["actor"] for a in json.loads(f.approvals)]})
    if not records:
        raise GovernanceError("nothing is approved; an empty release is not allowed")
    manifest = {"release_id": release_id, "schema": "evidox-corpus-manifest/1", "built_at": now.isoformat(), "records": records}
    digest, sig = sign(settings, manifest)
    rel = CorpusRelease(release_id=release_id, manifest_json=canonical(manifest), digest=digest, signature=sig,
                        created_by=actor.name, created_at=now)
    db.add(rel)
    audit(db, actor, "release.build", release_id)
    db.flush()
    return rel


def _release_fully_eligible(db, settings: Settings, rel: CorpusRelease) -> str | None:
    if bad := verify_release(settings, rel):
        return bad
    for rec in json.loads(rel.manifest_json)["records"]:
        for s in rec["sources"]:
            if why := revision_eligibility(db, s["source_id"], s["revision"]):
                return f"{rec['kb_id']} source {s['span_id']} is {why}"
    return None


def _active_row(db) -> ActiveRelease:
    row = db.get(ActiveRelease, 1)
    if row is None:
        row = ActiveRelease(id=1, release_id=None, epoch=0)
        db.add(row)
        db.flush()
    return row


def activate_release(db, settings: Settings, actor: Actor, release_id: str, *, action: str = "activate") -> None:
    """Atomic alias swap. Verifies signature and that EVERY source is eligible now; non-mock modes also need ADR D-03."""
    need_role(actor, "release_manager")
    if settings.mode != "mock":
        from .readiness import adr_problems
        if any(p.startswith("D-03") for p in adr_problems(settings)):
            raise GovernanceError("ADR D-03 is not APPROVED; a corpus cannot be activated")
    rel = db.get(CorpusRelease, release_id)
    if rel is None:
        raise GovernanceError("unknown release")
    if bad := _release_fully_eligible(db, settings, rel):
        raise GovernanceError(f"release not eligible: {bad}")
    row = _active_row(db)
    row.release_id, row.epoch = release_id, row.epoch + 1
    db.add(ReleaseActivation(release_id=release_id, action=action, actor=actor.name, at=utcnow()))
    audit(db, actor, f"release.{action}", release_id)
    CACHE.invalidate()


def rollback_release(db, settings: Settings, actor: Actor) -> str:
    """Re-activate the most recent earlier signed release that is still fully eligible. History is never rewritten."""
    need_role(actor, "release_manager")
    cur = _active_row(db).release_id
    tried = []
    for a in db.query(ReleaseActivation).order_by(ReleaseActivation.id.desc()):
        if a.release_id == cur or a.release_id in tried:
            continue
        tried.append(a.release_id)
        rel = db.get(CorpusRelease, a.release_id)
        if rel and _release_fully_eligible(db, settings, rel) is None:
            activate_release(db, settings, actor, a.release_id, action="rollback")
            return a.release_id
    raise GovernanceError("no earlier eligible signed release to roll back to")


# ---- reading the active release ------------------------------------------------------------------------------------------
class ReleaseCache:
    """Per-process cache keyed by the epoch in the database. A revocation or activation bumps the epoch, so any process
    that re-reads the epoch (cheap single-row read) drops its copy; `invalidate()` drops the local one at once."""

    def __init__(self):
        self._key, self._value = None, None

    def invalidate(self):
        self._key = self._value = None

    def get(self, db, settings: Settings):
        row = _active_row(db)
        key = (str(db.get_bind().url), row.epoch, row.release_id)      # never reuse another database's copy
        if self._key != key:
            self._key, self._value = key, (db.get(CorpusRelease, row.release_id) if row.release_id else None)
        return self._value


CACHE = ReleaseCache()


def active_release(db, settings: Settings) -> CorpusRelease | None:
    rel = CACHE.get(db, settings)
    if rel and verify_release(settings, rel):      # a tampered stored release is treated as no release (fail closed)
        return None
    return rel


def servable_records(db, settings: Settings, now: dt.datetime | None = None) -> list[dict]:
    """Records of the active release whose every source is eligible RIGHT NOW. This is the only approved-content view
    retrieval (Wave 3) may use; drafts, expired, unlicensed and revoked material can never appear here."""
    rel = active_release(db, settings)
    if rel is None:
        return []
    out = []
    for rec in json.loads(rel.manifest_json)["records"]:
        faq = db.query(FaqRevision).filter_by(kb_id=rec["kb_id"], revision=rec["faq_revision"]).first()
        if faq is None or faq.state != "APPROVED":        # withdrawn/revoked answers leave service at once (RB-02)
            continue
        if all(revision_eligibility(db, s["source_id"], s["revision"], now) is None for s in rec["sources"]):
            out.append(rec)
    return out


def recheck_at_commit(db, span_ids: list[str], pinned_release_id: str | None) -> bool:
    """BLD-011 AC2 / A5: called after verification, immediately before a response is issued. False means suppress it."""
    row = db.get(ActiveRelease, 1)
    if row is None or row.release_id != pinned_release_id:
        return False                      # the release changed or was withdrawn mid-generation
    return all(span_eligibility(db, s) is None for s in span_ids)


# ---- revocation ----------------------------------------------------------------------------------------------------------
def revoke_source_revision(db, actor: Actor, source_id: str, revision: str, reason_code: str) -> dict:
    """Authoritative `source.revoked`: emit, then consume through the same idempotent path every consumer uses."""
    need_role(actor, "reviewer", "release_manager")
    if not reason_code.strip():
        raise GovernanceError("a reason code is required")
    rel_ids = _affected_release_ids(db, source_id, revision)
    eid = events.emit(db, "source.revoked", source_id, {"source_id": source_id, "revision": revision,
                      "revoked_at": utcnow().isoformat(), "reason_code": reason_code, "affected_release_ids": rel_ids})
    audit(db, actor, "source.revoke", f"{source_id}:{revision}", reason_code)
    return consume_source_revoked(db, {"event_id": eid, "event_type": "source.revoked", "schema_version": 1,
                                       "payload": {"source_id": source_id, "revision": revision, "reason_code": reason_code}})


def _affected_release_ids(db, source_id: str, revision: str) -> list[str]:
    return [r.release_id for r in db.query(CorpusRelease)
            if any(x["source_id"] == source_id and x["revision"] == revision
                   for rec in json.loads(r.manifest_json)["records"] for x in rec["sources"])]


def consume_source_revoked(db, envelope: dict) -> dict:
    """Idempotent, order-independent consumer. Duplicates are acknowledged with no effect; an event for a revision we have
    not seen yet still writes the tombstone, so a later publish of it is refused. Revocation is monotonic."""
    if envelope.get("event_type") != "source.revoked" or int(envelope.get("schema_version", 0)) != events.SUPPORTED_SCHEMA_MAJOR:
        raise GovernanceError("unsupported event type or schema version")
    eid = envelope["event_id"]
    p = envelope["payload"]
    if not events.mark_consumed(db, eid):
        return {"status": "duplicate_ignored", "event_id": eid}
    key = (p["source_id"], p["revision"])
    if db.get(Revocation, key) is None:
        db.add(Revocation(source_id=key[0], revision=key[1], reason_code=p.get("reason_code", "unspecified"), revoked_at=utcnow()))
    rev = db.query(SourceRevision).filter_by(source_id=key[0], revision=key[1]).first()
    if rev is not None and rev.state != "revoked":
        rev.state, rev.revoked_at = "revoked", utcnow()
    # FAQ records resting on the revoked revision can no longer stay APPROVED
    for f in db.query(FaqRevision).filter(FaqRevision.state.in_(("APPROVED", "IN_REVIEW"))):
        if any(s.startswith(f"{key[0]}:{key[1]}:") for s in json.loads(f.span_ids)):
            f.state = "REVOKED" if f.state == "APPROVED" else "DRAFT"
            if f.state == "DRAFT":
                f.approvals = "[]"
    row = _active_row(db)
    row.epoch += 1                    # every process re-reads the active release on its next request
    CACHE.invalidate()
    events.emit(db, "evidox.source.revoked", p["source_id"], {"source_ref": p["source_id"], "revision": p["revision"],
                "release_refs": _affected_release_ids(db, *key), "cache_invalidation_status": "invalidated"})
    return {"status": "applied", "event_id": eid}
