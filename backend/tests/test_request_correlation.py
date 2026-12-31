"""What one request records carries that request's identifier (SQLite and PostgreSQL).

Controlling text: IAM-REQ-037 "Every material privileged action MUST record principal, effective grant, policy version,
tenant/entity/resource scope, correlation and time"; ZA-EVT-001 envelope "correlationid ... Workflow/request
correlation"; NFR-010.

Defect corrected: platform_audit_event.correlation_id and platform_outbox_event.correlation_id existed and nothing ever
filled them, so an audit record could not be tied to its events, its log lines or the reference a person was given.
"""
from __future__ import annotations

import secrets

from sqlalchemy import select

from conftest import H

HEADER = "X-Assure-Request-Id"


def _recorded(request_id: str) -> tuple[list[str], list[str]]:
    """The actions audited and the events recorded under one request identifier."""
    from app.db import AdminSession
    from app.models import AuditEvent, OutboxEvent
    with AdminSession() as db:
        return (sorted(db.execute(select(AuditEvent.action).where(AuditEvent.correlation_id == request_id)).scalars()),
                sorted(db.execute(select(OutboxEvent.event_type).where(OutboxEvent.correlation_id == request_id)).scalars()))


def _grant(client, **headers):
    return client.post("/api/ai/grants", headers={**H("actor-aigov"), **headers}, json={
        "agent_subject_id": "subj-ai-payables", "action_class": "PREPARE_LETTER", "authority_level": "A1",
        "scope": f"correlation {secrets.token_hex(3)}", "reversibility": "REVERSIBLE"})


def test_a_requests_audit_records_and_events_carry_its_identifier(client):
    first, second = _grant(client), _grant(client)
    assert first.status_code == second.status_code == 200
    assert first.headers[HEADER] != second.headers[HEADER]
    for r in (first, second):
        assert _recorded(r.headers[HEADER]) == (["authority_grant.issued"], ["authority_grant.issued"])


def test_a_refusal_is_recorded_under_its_request(client):
    r = client.post("/api/ai/assets", headers=H("actor-owner"), json={
        "entity_id": "entity-eu", "display_name": "x", "asset_kind": "AGENT", "version_label": "1", "purpose": "x",
        "provider": "x", "model": "x", "environment": "x"})
    assert r.status_code == 403
    assert _recorded(r.headers[HEADER]) == (["authorization.denied"], [])


def test_a_caller_cannot_choose_the_identifier(client):
    """It would let anyone file their actions under another person's request."""
    chosen = secrets.token_hex(16)
    r = _grant(client, **{HEADER: chosen})
    assert r.status_code == 200 and r.headers[HEADER] != chosen
    assert _recorded(chosen) == ([], []) and _recorded(r.headers[HEADER])[0] == ["authority_grant.issued"]


def test_work_outside_a_request_has_none(client):
    from app.db import AdminSession
    from app.platform import audit, emit
    with AdminSession() as db:
        audit(db, action="probe.command", object_type="Probe", object_id="1")
        e = emit(db, event_type="entity.registered", aggregate_type="LegalEntity", aggregate_id="1", tenant_id=None,
                 payload={"home_cell_id": "cell"})
        db.flush()
        assert e.correlation_id is None
        db.rollback()
