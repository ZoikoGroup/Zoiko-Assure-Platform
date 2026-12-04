"""Residual-risk statement of a risk acceptance (POST /api/risk-acceptances; routers/assurance.py accept_risk).

Controlling text:
  * ZA-GLS-001 canonical terms: "Risk Acceptance: Explicit acceptance of residual risk by authorized customer authority.
    Separate from an exception and separate from assurance state."
  * ZA-DAT-001: governance.risk_acceptance_revision carries "risk scope, residual-risk statement, approver, valid/record
    time".
  * ZA-STA-001 STA-REQ-024: risk acceptance remains separate from assurance state and exception treatment.
A blank or whitespace-only statement accepts nothing explicitly.

Pinned here:
  * empty and whitespace-only statements (ASCII and Unicode whitespace) are refused with 422
    {"error": "RESIDUAL_RISK_STATEMENT_REQUIRED", ...} before anything is written: no risk acceptance, no audit row, no
    record sequence;
  * a missing, null or non-string statement is refused by request validation as before (the field is required);
  * a stated statement is accepted and stored exactly as given (surrounding whitespace preserved: whether to trim is not
    decided), with no length limit added (none is specified);
  * the existing period refusal keeps its precedence, authorisation (approve_exception, human principals only) answers
    before validation, unknown fields are still refused, and organisations stay isolated.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-rrs-{TAG}", f"tenant-rrsb-{TAG}"
APPROVER, CCO, OWNER, AGENT, B_CCO = (f"rrs-{r}-{TAG}" for r in ("approver", "cco", "owner", "agent", "bcco"))
BLANK = {"empty": "", "spaces": "   ", "tab and newline": "\t\n ", "unicode spaces": "　  "}
STATED = {"sentence": "Residual vendor-concentration risk accepted until the migration completes.",
          "one character": "x", "surrounding whitespace": "  Accepted by the board.  ",
          "long": "Residual risk accepted. " * 400}
REFUSED = {"error": "RESIDUAL_RISK_STATEMENT_REQUIRED", "message": "A residual risk statement is required."}
RESPONSE_KEYS = {"risk_acceptance_id", "tenant_id", "scope_ref", "residual_risk_statement", "approver_id", "valid_from",
                 "valid_to"}


@pytest.fixture(scope="module")
def world(client):
    """Organisation A (risk approver, CCO, control owner, AI agent holding RISK_APPROVER) and organisation B (CCO)."""
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        for aid, tid, kind, roles in ((APPROVER, TA, "HUMAN", ["RISK_APPROVER"]), (CCO, TA, "HUMAN", ["CCO"]),
                                      (OWNER, TA, "HUMAN", ["CONTROL_OWNER"]), (AGENT, TA, "AI_AGENT", ["RISK_APPROVER"]),
                                      (B_CCO, TB, "HUMAN", ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tid, actor_type=kind, display_name=aid, roles=roles)
        db.commit()
    return True


def _body(statement=..., **over) -> dict:
    body = {"scope_ref": f"vendor-concentration-{TAG}", "valid_from": "2026-02-01T00:00:00Z",
            "valid_to": "2026-08-01T00:00:00Z", **over}
    if statement is not ...:
        body["residual_risk_statement"] = statement
    return body


def _accept(client, body: dict, actor: str = APPROVER):
    return client.post("/api/risk-acceptances", headers=H(actor), json=body)


def _audit_rows(risk_acceptance_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(AuditEvent).where(AuditEvent.object_id == risk_acceptance_id)).scalars().all()


# ------------------------------------------------------------------------------------------------ blank statements
@pytest.mark.parametrize("statement", list(BLANK.values()), ids=list(BLANK))
@pytest.mark.parametrize("actor", ["APPROVER", "CCO"])
def test_a_blank_statement_is_refused_and_nothing_is_written(client, world, statement, actor):
    before = db_fingerprint()
    r = _accept(client, _body(statement), actor={"APPROVER": APPROVER, "CCO": CCO}[actor])
    assert (r.status_code, r.json()) == (422, {"detail": REFUSED})
    assert db_fingerprint() == before  # no risk acceptance, audit row or record sequence


def test_a_blank_statement_is_refused_for_an_open_ended_acceptance_too(client, world):
    before = db_fingerprint()
    r = _accept(client, _body("  ", valid_to=None))
    assert (r.status_code, r.json()) == (422, {"detail": REFUSED})
    assert db_fingerprint() == before


@pytest.mark.parametrize("statement", [..., None, 123, ["accepted"], {"text": "accepted"}, True],
                         ids=["omitted", "null", "number", "list", "object", "boolean"])
def test_a_missing_null_or_non_string_statement_is_refused_by_request_validation(client, world, statement):
    before = db_fingerprint()
    r = _accept(client, _body(statement))
    assert r.status_code == 422, r.text
    assert [e["loc"] for e in r.json()["detail"]] == [["body", "residual_risk_statement"]]
    assert db_fingerprint() == before


# ----------------------------------------------------------------------------------------------- stated statements
@pytest.mark.parametrize("statement", list(STATED.values()), ids=list(STATED))
def test_a_stated_statement_is_accepted_and_stored_exactly_as_given(client, world, statement):
    from app.db import AdminSession
    from app.models import RiskAcceptance
    r = _accept(client, _body(statement))
    assert r.status_code == 200, r.text
    x = r.json()
    assert (x["residual_risk_statement"], x["approver_id"], x["tenant_id"]) == (statement, APPROVER, TA)
    with AdminSession() as db:
        assert db.get(RiskAcceptance, x["risk_acceptance_id"]).residual_risk_statement == statement
    [row] = _audit_rows(x["risk_acceptance_id"])
    assert row.action == "risk_acceptance.create"


def test_an_existing_valid_request_is_answered_as_before(client, world):
    """The request shape existing callers send, and the response and listing they read, are unchanged."""
    r = _accept(client, _body("Residual risk accepted for the review period.", valid_to=None), actor=CCO)
    assert r.status_code == 200, r.text
    x = r.json()
    assert RESPONSE_KEYS <= set(x), sorted(x)
    assert (x["scope_ref"], x["valid_from"], x["valid_to"], x["approver_id"]) == (
        f"vendor-concentration-{TAG}", "2026-02-01T00:00:00Z", None, CCO)
    listed = client.get("/api/risk-acceptances", headers=H(APPROVER))
    assert listed.status_code == 200
    assert x["risk_acceptance_id"] in {a["risk_acceptance_id"] for a in listed.json()}


# ------------------------------------------------------------------------------------- precedence and access
def test_the_period_refusal_keeps_its_precedence_over_a_blank_statement(client, world):
    before = db_fingerprint()
    r = _accept(client, _body("   ", valid_to="2026-02-01T00:00:00Z"))
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "RISK_ACCEPTANCE_PERIOD_EMPTY")
    assert db_fingerprint() == before


@pytest.mark.parametrize("actor", ["OWNER", "AGENT"])
@pytest.mark.parametrize("statement", ["   ", "Residual risk accepted."], ids=["blank", "stated"])
def test_authorisation_answers_before_the_statement_is_read(client, world, actor, statement):
    """A role without approve_exception, and an AI agent even with it (human principals only), are refused whatever the
    statement says."""
    before = db_fingerprint()
    r = _accept(client, _body(statement), actor={"OWNER": OWNER, "AGENT": AGENT}[actor])
    assert r.status_code == 403, r.text
    assert db_fingerprint() == before


def test_unknown_fields_are_still_refused(client, world):
    before = db_fingerprint()
    r = _accept(client, _body("Residual risk accepted.", note="not a field"))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "note"], r.text
    assert db_fingerprint() == before


def test_organisations_stay_isolated(client, world):
    x = _accept(client, _body("Residual risk accepted for organisation A only.")).json()
    seen_by_b = client.get("/api/risk-acceptances", headers=H(B_CCO))
    assert seen_by_b.status_code == 200
    assert x["risk_acceptance_id"] not in {a["risk_acceptance_id"] for a in seen_by_b.json()}
