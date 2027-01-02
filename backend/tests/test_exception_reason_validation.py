"""Exception request reason (POST /api/exceptions; routers/assurance.py create_exception).

Controlling text and established contract:
  * ZA-DOM-001 §7.1: an Exception is an "Approved departure with reason, scope, approver and valid period". A blank or
    whitespace-only reason states none.
  * This API refuses every blank required reason the same way: 422 {"error": "REASON_REQUIRED", "message": "A reason is
    required."} (issue raise, assign and close in routers/assurance.py).
  * A missing, null or non-string reason is already refused by request validation (422, the field located in
    detail[*].loc).

Pinned here:
  * empty and whitespace-only reasons (ASCII and Unicode whitespace) are refused for obligation and control targets
    before anything is written: no exception, no exception event, no audit row, no outbox event, no record sequence;
  * a stated reason is accepted and stored exactly as given (surrounding whitespace preserved: whether to trim is not
    decided), with no length limit added (none is specified; the column is Text);
  * the existing refusals (time bounds, target type, unknown target), authorisation and organisation isolation answer as
    before, and the exception lifecycle starts as before (PENDING_APPROVAL, then approval by another principal).
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-erv-{TAG}", f"tenant-ervb-{TAG}"
ENT, SUBJ, ENT_B, SUBJ_B = f"entity-erv-{TAG}", f"subj-erv-{TAG}", f"entity-ervb-{TAG}", f"subj-ervb-{TAG}"
CCO, OWNER, AUDITOR, APPROVER, B_CCO = (f"erv-{r}-{TAG}" for r in ("cco", "owner", "audit", "approver", "bcco"))
BLANK = {"empty": "", "spaces": "   ", "tab and newline": "\t\n ", "unicode spaces": "  　"}
STATED = {"sentence": "Vendor migration window approved by the board.", "one character": "x",
          "surrounding whitespace": "  padded reason  ", "inner newlines": "line one\nline two",
          "long": "r" * 100_000}
REFUSED = {"error": "REASON_REQUIRED", "message": "A reason is required."}
S: dict = {}


@pytest.fixture(scope="module")
def world(client):
    """Organisation A (CCO, control owner, internal auditor, risk approver) with an adopted obligation and a control
    implementation; organisation B (CCO)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, ObligationDefinition, ObligationInstance, Subject, Tenant, new_id
    from app.platform import next_record_seq
    with AdminSession() as db:
        for tid, eid, sid in ((TA, ENT, SUBJ), (TB, ENT_B, SUBJ_B)):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=eid, tenant_id=tid, legal_name=f"{tid} Bank AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.add(Subject(subject_id=sid, tenant_id=tid, entity_id=eid, subject_type="LEGAL_ENTITY",
                           display_name=f"{tid} Bank AG"))
        for aid, tid, roles in ((CCO, TA, ["CCO"]), (OWNER, TA, ["CONTROL_OWNER"]), (AUDITOR, TA, ["INTERNAL_AUDIT"]),
                                (APPROVER, TA, ["RISK_APPROVER"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type="HUMAN", display_name=aid, roles=roles)
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        S["lineage"] = new_id()
        db.add(ObligationInstance(lineage_id=S["lineage"], tenant_id=TA, entity_id=ENT, subject_id=SUBJ,
                                  obligation_definition_id=odef.obligation_definition_id, determination_revision_id="probe",
                                  attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc), record_from_seq=next_record_seq(db)))
        db.commit()
    r = client.post("/api/controls", headers=H(OWNER), json={
        "control_key": "C_ICT_INCIDENT_PROCESS", "subject_id": SUBJ, "method": "probe",
        "valid_from": "2026-01-01T00:00:00Z", "tests": [{"name": "incident process test"}]})
    assert r.status_code == 200, r.text
    S["control"] = r.json()["control_implementation_id"]
    return True


def _body(reason=..., *, target_type: str = "OBLIGATION", target_id: str | None = None, **over) -> dict:
    body = {"target_type": target_type, "target_id": target_id or (S["lineage"] if target_type == "OBLIGATION" else S["control"]),
            "valid_from": "2026-02-01T00:00:00Z", "valid_to": "2026-03-01T00:00:00Z", **over}
    if reason is not ...:
        body["reason"] = reason
    return body


def _create(client, body: dict, actor: str = CCO):
    return client.post("/api/exceptions", headers=H(actor), json=body)


# ------------------------------------------------------------------------------------------------- blank reasons
@pytest.mark.parametrize("target_type", ["OBLIGATION", "CONTROL"])
@pytest.mark.parametrize("reason", list(BLANK.values()), ids=list(BLANK))
def test_a_blank_reason_is_refused_and_nothing_is_written(client, world, reason, target_type):
    before = db_fingerprint()
    r = _create(client, _body(reason, target_type=target_type))
    assert (r.status_code, r.json()) == (422, {"detail": REFUSED})
    assert db_fingerprint() == before  # no exception, event, audit row, outbox event or record sequence


@pytest.mark.parametrize("reason", [..., None, 123, ["a reason"], {"text": "a reason"}, True],
                         ids=["omitted", "null", "number", "list", "object", "boolean"])
def test_a_missing_null_or_non_string_reason_is_refused_by_request_validation(client, world, reason):
    before = db_fingerprint()
    r = _create(client, _body(reason))
    assert r.status_code == 422, r.text
    assert [e["loc"] for e in r.json()["detail"]] == [["body", "reason"]]
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ stated reasons
@pytest.mark.parametrize("reason", list(STATED.values()), ids=list(STATED))
def test_a_stated_reason_is_accepted_and_stored_exactly_as_given(client, world, reason):
    from app.db import AdminSession
    from app.models import ExceptionEvent, ExceptionRecord
    r = _create(client, _body(reason))
    assert r.status_code == 200, r.text
    x = r.json()
    assert (x["reason"], x["state"], x["requested_by"]) == (reason, "PENDING_APPROVAL", CCO)
    with AdminSession() as db:
        assert db.get(ExceptionRecord, x["exception_id"]).reason == reason
        [ev] = db.execute(select(ExceptionEvent).where(ExceptionEvent.exception_id == x["exception_id"])).scalars().all()
        assert (ev.event_type, ev.reason) == ("REQUESTED", reason)


def test_an_accepted_exception_is_approved_as_before(client, world):
    x = _create(client, _body("Board-approved migration window.")).json()
    own = client.post(f"/api/exceptions/{x['exception_id']}/decide", headers=H(CCO), json={"decision": "APPROVE"})
    assert own.status_code == 403  # the requester cannot approve their own exception
    ok = client.post(f"/api/exceptions/{x['exception_id']}/decide", headers=H(APPROVER),
                     json={"decision": "APPROVE", "reason": "Risk accepted for the window."})
    assert ok.status_code == 200 and ok.json()["state"] == "APPROVED", ok.text


# ------------------------------------------------------------------------------------- precedence and access
@pytest.mark.parametrize("over, status, detail", [
    ({"valid_to": "2026-02-01T00:00:00Z"}, 422, "Exception must be time-bounded"),
    ({"target_type": "SUBJECT"}, 422, "target_type must be OBLIGATION or CONTROL"),
], ids=["not time-bounded", "unknown target type"])
def test_the_existing_refusals_keep_their_precedence_over_a_blank_reason(client, world, over, status, detail):
    before = db_fingerprint()
    r = _create(client, _body("   ", **over))
    assert (r.status_code, r.json()["detail"]) == (status, detail)
    assert db_fingerprint() == before


def test_an_unknown_target_is_not_found_whatever_the_reason(client, world):
    before = db_fingerprint()
    for reason in ("", "A stated reason."):
        assert _create(client, _body(reason, target_id="no-such-obligation")).status_code == 404
    assert db_fingerprint() == before


def test_a_principal_without_exception_rights_is_refused_before_the_reason_is_considered(client, world):
    before = db_fingerprint()
    for reason in ("", "A stated reason."):
        assert _create(client, _body(reason), actor=AUDITOR).status_code == 403
    assert db_fingerprint() == before  # the denial audit rows are excluded by db_fingerprint; every other write counted


def test_another_organisation_cannot_request_an_exception_on_this_obligation(client, world):
    before = db_fingerprint()
    for reason in ("", "A stated reason."):
        assert _create(client, _body(reason), actor=B_CCO).status_code == 404
    assert db_fingerprint() == before
