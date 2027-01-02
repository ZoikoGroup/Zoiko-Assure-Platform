"""Evidox's own database (never the tenant database). SQLite for mock mode; PostgreSQL elsewhere (own role, own schema).

Stored: hashed session tokens, request-id ledger (text HASH only, never the question), the kill-switch state and its
audit receipts. No raw visitor text, no contact data (D-06 is open; Wave 4 adds the handoff tables after D-05/D-06).
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class PublicSession(Base):
    __tablename__ = "evx_public_session"
    session_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    origin: Mapped[str] = mapped_column(String(200), default="")
    locale: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    request_count: Mapped[int] = mapped_column(Integer, default=0)
    generation_count: Mapped[int] = mapped_column(Integer, default=0)   # model calls spent (BLD-006/017 budget)


class RequestLedger(Base):
    """Idempotency for A-01: the same request_id within the session TTL returns the same response (Doc 05)."""
    __tablename__ = "evx_request_ledger"
    __table_args__ = (UniqueConstraint("session_id", "request_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(40), index=True)
    request_id: Mapped[str] = mapped_column(String(64))
    text_sha256: Mapped[str] = mapped_column(String(64))
    response_id: Mapped[str] = mapped_column(String(40))
    answer_kind: Mapped[str] = mapped_column(String(20))
    response_json: Mapped[str] = mapped_column(Text)   # the public answer envelope only (approved content), never visitor text
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class FlagState(Base):
    """Server-side overrides that can only make the service SAFER at runtime (kill switch). Key/value, one row per key."""
    __tablename__ = "evx_flag_state"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class AuditReceipt(Base):
    """Immutable record of an operator action (O-02). Rows are only ever inserted."""
    __tablename__ = "evx_audit_receipt"
    receipt_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    action: Mapped[str] = mapped_column(String(40))
    incident_id: Mapped[str] = mapped_column(String(64))
    reason_code: Mapped[str] = mapped_column(String(40))
    actor_role: Mapped[str] = mapped_column(String(30))
    correlation_id: Mapped[str] = mapped_column(String(40))
    recorded_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class WrongDatabase(RuntimeError):
    """The database given is not one to work on here. Says why, and never which one: a URL can hold a password."""

    def __init__(self, why: str):
        super().__init__(f"{why}. Nothing was changed.")


class Store:
    def __init__(self, url: str):
        kw = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {"pool_pre_ping": True}
        self.engine = create_engine(url, hide_parameters=True, **kw)  # what a visitor wrote stays out of its errors
        self._sessionmaker = sessionmaker(self.engine, expire_on_commit=False)

    def create_schema(self) -> None:
        """The tables of a mock database: an SQLite file that is new or holds nothing but Evidox's. Any other schema is
        created by reviewed migrations, never by a command or the API process."""
        from .installation import holds_evidox
        if self.engine.dialect.name != "sqlite":
            raise WrongDatabase("Evidox makes its own tables only in a local SQLite file; elsewhere reviewed migrations do")
        with self.engine.begin() as conn:
            holds_evidox(conn)  # refuses a file that is not Evidox's
            Base.metadata.create_all(conn)

    def session(self) -> Session:
        return self._sessionmaker()

    def ping(self) -> bool:
        from sqlalchemy import text
        try:
            with self.engine.connect() as c:
                c.execute(text("SELECT 1"))
            return True
        except Exception:
            return False


class FeedbackRecord(Base):
    """F-01: rating for a response this service issued. No text, no prompt (Doc 05 F-01; D-06)."""
    __tablename__ = "evx_feedback"
    __table_args__ = (UniqueConstraint("session_id", "response_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(40))
    response_id: Mapped[str] = mapped_column(String(40))
    rating: Mapped[str] = mapped_column(String(12))
    reason_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


# ---- Wave 2: source governance (BLD-008..012) -----------------------------------------------------------------------
class Source(Base):
    __tablename__ = "evx_source"
    source_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    canonical_url: Mapped[str] = mapped_column(String(2048))
    title: Mapped[str] = mapped_column(String(300))
    owner_role: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class SourceRevision(Base):
    """One immutable text revision of a source. Only `state` and the approval/revocation columns ever change."""
    __tablename__ = "evx_source_revision"
    __table_args__ = (UniqueConstraint("source_id", "revision"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), index=True)
    revision: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(12))            # draft | in_review | published | revoked
    licence: Mapped[str] = mapped_column(String(20))          # owned | licensed | public_domain
    provenance: Mapped[str] = mapped_column(String(500))
    content_sha256: Mapped[str] = mapped_column(String(64))
    valid_from: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(80))
    submitted_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    approved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class Span(Base):
    __tablename__ = "evx_span"
    span_id: Mapped[str] = mapped_column(String(60), primary_key=True)    # <source_id>:<revision>:<ordinal>
    source_id: Mapped[str] = mapped_column(String(40), index=True)
    revision: Mapped[str] = mapped_column(String(20))
    ordinal: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    text_sha256: Mapped[str] = mapped_column(String(64))


class Revocation(Base):
    """Tombstone. Written even if the revision is not known yet, so an out-of-order or replayed event can never be undone
    by a later publish (BLD-011 AC3)."""
    __tablename__ = "evx_revocation"
    source_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    revision: Mapped[str] = mapped_column(String(20), primary_key=True)
    reason_code: Mapped[str] = mapped_column(String(40))
    revoked_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class FaqRevision(Base):
    """Editorial answer record (the 18 seed intents). DRAFT until independently approved; never auto-published."""
    __tablename__ = "evx_faq_revision"
    __table_args__ = (UniqueConstraint("kb_id", "revision"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kb_id: Mapped[str] = mapped_column(String(20), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    draft_text: Mapped[str] = mapped_column(Text)
    owner: Mapped[str] = mapped_column(String(120))
    high_risk: Mapped[bool] = mapped_column(default=True)
    intended_answer_kind: Mapped[str] = mapped_column(String(20), default="approved_faq")
    capability_stage: Mapped[str | None] = mapped_column(String(10), nullable=True)   # AVAILABLE|PILOT|PLANNED|TARGET
    span_ids: Mapped[str] = mapped_column(Text, default="[]")                         # JSON list
    state: Mapped[str] = mapped_column(String(12), default="DRAFT")                   # DRAFT|IN_REVIEW|APPROVED|REVOKED
    created_by: Mapped[str] = mapped_column(String(80))
    submitted_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    approvals: Mapped[str] = mapped_column(Text, default="[]")                        # JSON [{actor,at}]
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class CorpusRelease(Base):
    __tablename__ = "evx_corpus_release"
    release_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    manifest_json: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    signature: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class ActiveRelease(Base):
    """Single row (id=1): the alias every retrieval pins. Swapping it is one UPDATE in one transaction."""
    __tablename__ = "evx_active_release"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    release_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    epoch: Mapped[int] = mapped_column(Integer, default=0)       # bumped by every activation and revocation (cache key)


class ReleaseActivation(Base):
    __tablename__ = "evx_release_activation"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    release_id: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(12))              # activate | rollback
    actor: Mapped[str] = mapped_column(String(80))
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class EventLog(Base):
    """Durable outbox of produced events (Doc 05 §07 envelope). Payloads carry ids only, never text or contact data."""
    __tablename__ = "evx_event_log"
    event_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(40))
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    occurred_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    correlation_id: Mapped[str] = mapped_column(String(40))
    aggregate_ref: Mapped[str] = mapped_column(String(80))
    payload_json: Mapped[str] = mapped_column(Text)


class ConsumedEvent(Base):
    __tablename__ = "evx_consumed_event"
    event_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    consumed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class EditorialAudit(Base):
    """Who did what to which record, with the reason (BLD-009 AC3). Insert-only."""
    __tablename__ = "evx_editorial_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(80))
    role: Mapped[str] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str] = mapped_column(String(300), default="")
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


# ---- Wave 4: durable handoff (BLD-020/021) ---------------------------------------------------------------------------
class HandoffCase(Base):
    """One visitor-initiated contact request. Contact fields are encrypted at rest; `erased` rows keep only the audit shell."""
    __tablename__ = "evx_handoff_case"
    __table_args__ = (UniqueConstraint("session_id", "idempotency_key"),)
    case_ref: Mapped[str] = mapped_column(String(40), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(40), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))            # HMAC of the canonical request (no plain-text email hash)
    state: Mapped[str] = mapped_column(String(12))                  # accepted | queued | failed | erased
    correlation_id: Mapped[str] = mapped_column(String(40))
    request_id: Mapped[str] = mapped_column(String(64))
    topic: Mapped[str] = mapped_column(String(30))
    notice_version: Mapped[str] = mapped_column(String(80))
    email_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    name_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class OutboxMessage(Base):
    """Delivery work for the support destination. Carries ONLY the case reference; contact data is read (and decrypted) by
    the worker at delivery time, so nothing personal travels on a broad event bus."""
    __tablename__ = "evx_outbox"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_ref: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    state: Mapped[str] = mapped_column(String(12), index=True)      # pending | delivered | quarantined
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(60), nullable=True)   # a code, never provider text
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
