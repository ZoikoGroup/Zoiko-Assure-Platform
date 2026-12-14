"""SA5 BE-04: Idempotency-Key on the Super Admin's organisation registry writes (create, rename, status, appoint).

Decision A13 (SA5 decision record), approved as recommended by the project head on 10 December 2026 for
implementation; the Data Architect's, API/Platform Engineering Lead's and Security Architect's sign-off is still open.
ZA-API-001 §08 (Proposed) is the model: "same key + same request returns same authoritative result/reference".

* Required (A13-2, API-REQ-004): a write without a key is refused with 428 IDEMPOTENCY_KEY_REQUIRED and changes nothing.
  A key is 1-200 characters (422 IDEMPOTENCY_KEY_INVALID otherwise), as engines/idempotency.py.
* Scope (A13-1, A13-3): operation + principal + key, in platform_registry_retry (migration 0022), not the per-tenant
  platform_idempotency_record: an organisation being created has no tenant yet. Rows are reachable only under the
  signed ``platform_retry`` capability and only for the principal the context names, so another Super Admin's identical
  key is simply a new key of its own. The session is not part of the scope: a sign-in confirmation replaces the session
  between attempts.
* Fingerprint (A13-4): the operation, its path identifiers and the body after the route's own normalisation (the caller
  builds it). Headers, the session and the X-Step-Up confirmation are not part of it. The key is checked after the route
  guard (routers/platform.py), so each attempt, a retry included, carries a confirmation of its own, which a replay
  spends and records like any other.
* Replay (A13-5, A13-12): the same key and request answer the organisation's record as it is now, with the original
  status code and ``Idempotent-Replayed: true``, and do nothing again: no account, no appointment request, no email.
  Nothing the first answer handed over (the admin's enrolment-link address and expiry, an appointment request) is
  repeated; no credential is ever part of an answer (security review D1).
* In progress and concurrency (A13-6, A13-7): the key is locked for the transaction. A second request with the same key
  waits up to IN_PROGRESS_WAIT_SECONDS for the first to commit or roll back, then replays (or, if the first failed, runs
  itself); after the wait it gets 409 idempotency_in_progress and changes nothing. Different keys for one admin email
  still meet the existing 409 for a taken email.
* Mismatch (A13-8, API-REQ-005): the same key with another request is 409 idempotency_conflict and changes nothing.
* Window (A13-9): REPLAY_WINDOW. After it a request with the key is a new request; its record replaces the old one
  (no row is deleted at runtime). The email rule still stops a duplicate organisation or admin.
* The record is written in the action's own transaction: a failed request leaves none and its retry runs again.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import capability
from ..models import PlatformRetryRecord
from ..platform import ensure_utc
from .idempotency import MAX_KEY, request_hash
from .locks import xact_lock_within

CAPABILITY = "platform_retry"  # migration 0022
REPLAY_WINDOW = timedelta(hours=24)  # A13-9
IN_PROGRESS_WAIT_SECONDS = 10.0  # A13-6
REPLAY_HEADER = "Idempotent-Replayed"

# Operation codes (one per write; the scope's operation class).
CREATE = "platform.organisation.create"
RENAME = "platform.organisation.rename"
STATUS = "platform.organisation.status"
APPOINT = "platform.organisation.admin_appoint"

KEY_REQUIRED = {"error": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "This change needs an Idempotency-Key header: one key per attempt, sent again unchanged on a "
                           "retry of that attempt."}
IN_PROGRESS = {"error": "idempotency_in_progress",
               "message": "A request with this Idempotency-Key is still being processed. Read the record again before "
                          "retrying."}
CONFLICT = {"error": "idempotency_conflict", "message": "This Idempotency-Key was used with a different request."}


@dataclass
class Retry:
    """One write's key: ``replayed`` is the committed result reference and status when the key already completed this
    request (the route answers that and writes nothing); otherwise the route acts and calls ``remember``."""
    principal_id: str
    operation: str
    key: str
    fingerprint: str
    replayed: tuple[str, int] | None = None
    expired: PlatformRetryRecord | None = None

    def remember(self, db, *, result_ref: str, status: int) -> None:
        """Record the key with the result, in the action's transaction (no record if it does not commit)."""
        now = datetime.now(timezone.utc)
        # The action's own pending rows first: an error in them is the action's (e.g. the email index's 409).
        db.flush()
        with capability(db, CAPABILITY):
            if self.expired is not None:  # the window passed: this request takes the key over
                r = self.expired
                r.request_hash, r.result_ref, r.response_status = self.fingerprint, result_ref, status
                r.created_at, r.expires_at = now, now + REPLAY_WINDOW
            else:
                db.add(PlatformRetryRecord(operation_code=self.operation, principal_id=self.principal_id,
                                           idempotency_key=self.key, request_hash=self.fingerprint,
                                           result_ref=result_ref, response_status=status, created_at=now,
                                           expires_at=now + REPLAY_WINDOW))
            try:
                db.flush()
            except IntegrityError:  # only reachable without the advisory lock (SQLite): a racing twin committed first
                db.rollback()
                raise HTTPException(409, IN_PROGRESS) from None


def begin(db, *, principal_id: str, operation: str, key: str | None, request: dict) -> Retry:
    """Check the key before the write reads or changes anything. Refuses a missing key (428), an invalid one (422),
    a key still in use by another request after the wait (409 idempotency_in_progress) and a key used with another
    request (409 idempotency_conflict)."""
    if key is None or key == "":
        raise HTTPException(428, KEY_REQUIRED)
    if len(key) > MAX_KEY or not key.isprintable():
        raise HTTPException(422, {"error": "IDEMPOTENCY_KEY_INVALID",
                                  "message": f"Idempotency-Key must be 1-{MAX_KEY} printable characters"})
    if not xact_lock_within(db, "platform-retry", operation, principal_id, key, seconds=IN_PROGRESS_WAIT_SECONDS):
        raise HTTPException(409, IN_PROGRESS)
    retry = Retry(principal_id=principal_id, operation=operation, key=key, fingerprint=request_hash(request))
    with capability(db, CAPABILITY):
        prior = db.execute(select(PlatformRetryRecord).where(
            PlatformRetryRecord.operation_code == operation, PlatformRetryRecord.principal_id == principal_id,
            PlatformRetryRecord.idempotency_key == key)).scalars().first()
    if prior is None:
        return retry
    if ensure_utc(prior.expires_at) <= datetime.now(timezone.utc):
        retry.expired = prior
        return retry
    if prior.request_hash != retry.fingerprint:
        raise HTTPException(409, CONFLICT)
    retry.replayed = (prior.result_ref, prior.response_status)
    return retry


def mark_replay(response: Response, status: int) -> None:
    """The original status code and the replay marker on a replayed answer."""
    response.status_code = status
    response.headers[REPLAY_HEADER] = "true"
