"""H-01 durable, idempotent, consented handoff (BLD-020). 'accepted' means ONE thing: the case and its outbox row are
committed in this service's database. It never means a person has responded. If the destination is not configured, or the
commit fails, the visitor gets a truthful error and NO case reference exists."""
from __future__ import annotations

import secrets

from email_validator import EmailNotValidError, validate_email
from sqlalchemy.exc import IntegrityError

from . import casecrypt, events, policy
from .config import Settings
from .schemas import HandoffRequest
from .store import HandoffCase, OutboxMessage, utcnow


class HandoffRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def canonical_email(raw: str) -> str:
    try:
        return validate_email(raw.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        raise HandoffRefused(422, "invalid_email", "Please enter a valid email address.")


def submit(db, settings: Settings, session, idem_key: str, body: HandoffRequest, correlation_id: str) -> dict:
    if settings.notice_version and body.privacy_notice_version != settings.notice_version:
        raise HandoffRefused(409, "notice_outdated", "The privacy notice has been updated. Please reload and review it before sending.")
    if not settings.notice_version:
        raise HandoffRefused(503, "handoff_unavailable", "Contact requests are not available right now.")
    email = canonical_email(body.contact_email)
    name = " ".join(body.name.split()) if body.name else None
    message = " ".join(body.visitor_message.split()) if body.visitor_message else None
    for field_ in (name, message):
        if field_ and policy.contains_sensitive(field_):
            raise HandoffRefused(422, "sensitive_input_detected", "Please remove passwords, keys or card numbers from your message. Nothing has been stored.")
    fp = casecrypt.fingerprint(settings, {"email": email, "name": name, "topic": body.topic, "message": message,
                                          "notice": body.privacy_notice_version})
    existing = db.query(HandoffCase).filter_by(session_id=session.session_id, idempotency_key=idem_key).one_or_none()
    if existing is not None:
        return _replay(existing, fp)
    if db.query(HandoffCase).filter_by(session_id=session.session_id).count() >= settings.handoffs_per_session:
        raise HandoffRefused(429, "handoff_limit", "You have reached the limit for contact requests in this conversation.")
    case = HandoffCase(case_ref="EVX-CASE-" + secrets.token_hex(6).upper(), session_id=session.session_id, idempotency_key=idem_key,
                       fingerprint=fp, state="accepted", correlation_id=correlation_id, request_id=body.request_id, topic=body.topic,
                       notice_version=body.privacy_notice_version, email_enc=casecrypt.encrypt(settings, email),
                       name_enc=casecrypt.encrypt(settings, name), message_enc=casecrypt.encrypt(settings, message), created_at=utcnow())
    db.add(case)
    db.add(OutboxMessage(case_ref=case.case_ref, state="pending", attempts=0, next_attempt_at=utcnow(), created_at=utcnow()))
    events.emit(db, "evidox.handoff.requested", body.request_id, {"request_id": body.request_id, "form_notice_version": body.privacy_notice_version}, correlation_id)
    events.emit(db, "evidox.handoff.accepted", case.case_ref, {"case_ref": case.case_ref, "correlation_id": correlation_id, "status": "accepted"}, correlation_id)
    try:
        db.commit()                      # <- the durable acceptance point
    except IntegrityError:               # a concurrent identical retry won the race: resolve to its case
        db.rollback()
        winner = db.query(HandoffCase).filter_by(session_id=session.session_id, idempotency_key=idem_key).one()
        return _replay(winner, fp)
    return {"case_reference": case.case_ref, "state": "accepted", "correlation_id": case.correlation_id}


def _replay(case: HandoffCase, fp: str) -> dict:
    if case.fingerprint != fp:
        raise HandoffRefused(409, "idempotency_conflict", "This request key was already used for a different request.")
    return {"case_reference": case.case_ref, "state": "accepted", "correlation_id": case.correlation_id}


def erase_case(db, case_ref: str) -> bool:
    """Rights/retention erase (D-06 supplies when/why): contact fields are destroyed, the audit shell and the fact that a
    case existed remain. Pending delivery is cancelled so nothing is sent after erasure."""
    case = db.get(HandoffCase, case_ref)
    if case is None:
        return False
    case.email_enc = case.name_enc = case.message_enc = None
    case.state = "erased"
    ob = db.query(OutboxMessage).filter_by(case_ref=case_ref).one_or_none()
    if ob is not None and ob.state == "pending":
        ob.state, ob.last_error = "quarantined", "erased"
    return True
