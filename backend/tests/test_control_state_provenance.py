"""Control list and detail state provenance (STA-REQ-028, DAT-REQ-019).

ZA-STA-001 STA-REQ-028: "Current-state caches MUST reference the authoritative immutable evaluation/snapshot ID and
watermark and MUST NOT become independent authority." ZA-DAT-001 DAT-REQ-019: "Current projections MUST reference
immutable authoritative evaluation/snapshot + watermark and MUST be rebuildable."

GET /controls (current_state, a 24-hour convenience view) and GET /controls/{id} (evaluation_preview) derived a control
state at an artificial record cutoff (10**15) and said nothing about what it rested on. They now derive it at the
current record watermark and name it exactly as GET /controls/{id}/state does (engines/assurance.control_state_at):
the stored immutable evaluation with exactly these inputs and this result (null when none is stored), the record
watermark {cell_id, record_seq, perspective CURRENT} and the exact window instants. The state, reason codes and every
existing field keep their meaning; a configuration error is still the same error object, never a state.

Note on identity: an evaluation stored through POST /controls/{id}/evaluate is followed by its own control.evaluated
outbox event, which takes the next record sequence, so a later current read is at a later cutoff and does not name it
(GET /controls/{id}/state behaves the same; it names it at as_of_record_seq). The tests store with the engine, at the
current watermark and with nothing recorded after it, to prove the identification itself.
Each test builds its own subject and control; the request instant is fixed where the window matters. Runs on SQLite and
PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-csp-{TAG}", f"tenant-cspb-{TAG}"
ENT, ENT_B = f"entity-csp-{TAG}", f"entity-cspb-{TAG}"
OWNER, CCO, B_CCO = f"csp-owner-{TAG}", f"csp-cco-{TAG}", f"csp-b-cco-{TAG}"
KEY = "C_ICT_INCIDENT_PROCESS"  # seeded catalogue control definition
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP, NOV = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 11, 1, tzinfo=timezone.utc)
T = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)  # the fixed request instant: inside every run's window
NOTE = "Convenience view; authoritative state is the immutable ControlEvaluation."
LIST_FIELDS = {"state", "reason_codes", "window", "note", "evaluation_id", "record_watermark", "window_from",
               "window_to"}
PREVIEW_FIELDS = {"state", "reason_codes", "tests", "precedence_rule", "policy_version_id", "aggregation_mode",
                  "automation_requirement", "dependency_digest", "evaluation_id", "record_watermark", "window_from",
                  "window_to"}


@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for tenant, ent in ((TA, ENT), (TB, ENT_B)):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
            db.flush()
            db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"{ent} AG", country="DE",
                               home_cell_id=CELL_ID, subject_id=f"s-{ent}"))
            db.add(Subject(subject_id=f"s-{ent}", tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                           display_name=ent))
        for aid, tenant, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------ records
def _control(client, result: str | None) -> str:
    """A control on a fresh subject with one required test whose one run over Sep-Oct 2026 has ``result`` (a PASS
    carries current evidence); None = no run."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, Subject, TestDefinition, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=ENT, subject_type="AI_ASSET", display_name=sid[:8]))
        db.commit()
    r = client.post("/api/controls", headers=H(OWNER), json={
        "control_key": KEY, "subject_id": sid, "method": "probe", "valid_from": T0.isoformat(),
        "automation_requirement": "NONE", "tests": [{"name": "required", "source_class": "MANUAL"}]})
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        td = db.execute(select(TestDefinition.test_definition_id).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalar_one()
    if result is not None:
        evidence = []
        if result == "PASS":
            up = client.post("/api/evidence/upload", headers=H(OWNER),
                             files={"file": ("proof.txt", secrets.token_bytes(16), "text/plain")},
                             data={"entity_id": ENT, "title": "Probe record", "coverage_from": SEP.isoformat(),
                                   "coverage_to": NOV.isoformat(), "validity_days": "300"})
            assert up.status_code == 200, up.text
            evidence = [up.json()["evidence_id"]]
        run = client.post("/api/test-runs", headers=H(OWNER), json={
            "test_definition_id": td, "occurred_at": SEP.isoformat(), "window_from": SEP.isoformat(),
            "window_to": NOV.isoformat(), "result": result, "source_system": "probe", "evidence_ids": evidence})
        assert run.status_code == 200, run.text
    return ci


def _broken_control(client) -> str:
    """A control whose stored policy predates the API check (K_OF_N k outside 1..N): a configuration error."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    from app.platform import next_record_seq
    ci = _control(client, None)
    with AdminSession() as db:
        pol = ControlTestPolicy(tenant_id=TA, control_implementation_id=ci, aggregation_mode="K_OF_N_TESTS",
                                k_threshold=5, automation_requirement="NONE", version=2, record_seq=next_record_seq(db))
        db.add(pol)
        db.flush()
        db.add(TestDefinition(tenant_id=TA, policy_version_id=pol.policy_version_id, name="t", source_class="MANUAL"))
        db.commit()
    return ci


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _fix_clock(monkeypatch, at: datetime = T) -> None:
    """The request instant the control routes read (routers/assurance.py datetime.now)."""
    from app.routers import assurance as router

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    monkeypatch.setattr(router, "datetime", Clock)


def _engine(ci: str, a: datetime, b: datetime, cutoff: int, persist: bool = False) -> dict:
    """The engine's own answer for this control, window and cutoff (persist=True stores the evaluation)."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import ControlImplementation
    with AdminSession() as db:
        out = asr.evaluate_control(db, db.get(ControlImplementation, ci), a, b, cutoff, persist=persist)
        db.commit()
    return out


def _listed(client, ci: str, actor=CCO) -> dict:
    r = client.get("/api/controls", headers=H(actor))
    assert r.status_code == 200, r.text
    return next(c for c in r.json() if c["control_implementation_id"] == ci)["current_state"]


def _preview(client, ci: str, days: int = 1, actor=CCO) -> dict:
    r = client.get(f"/api/controls/{ci}", headers=H(actor), params={"days": days})
    assert r.status_code == 200, r.text
    return r.json()


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _watermark(seq: int) -> dict:
    from app.db import CELL_ID
    return {"cell_id": CELL_ID, "record_seq": seq, "perspective": "CURRENT"}


# ------------------------------------------------------------------------------------------------ provenance
def test_the_control_list_names_its_watermark_window_and_authority(client, org, monkeypatch):
    ci = _control(client, "PASS")
    _fix_clock(monkeypatch)
    seq = _seq()
    row = _listed(client, ci)
    assert set(row) == LIST_FIELDS
    assert (row["state"], row["reason_codes"], row["window"], row["note"]) == ("OPERATING", [], "last 24h", NOTE)
    assert row["record_watermark"] == _watermark(seq)
    assert (_at(row["window_from"]), _at(row["window_to"])) == (T - timedelta(days=1), T)
    assert row["evaluation_id"] is None  # no evaluation is stored with exactly these inputs


def test_the_control_detail_names_its_watermark_window_and_authority(client, org, monkeypatch):
    ci = _control(client, "PASS")
    _fix_clock(monkeypatch)
    seq = _seq()
    body = _preview(client, ci, days=7)
    p = body["evaluation_preview"]
    assert set(p) == PREVIEW_FIELDS and body["window_days"] == 7
    assert (p["state"], p["evaluation_id"], p["record_watermark"]) == ("OPERATING", None, _watermark(seq))
    assert (_at(p["window_from"]), _at(p["window_to"])) == (T - timedelta(days=7), T)


@pytest.mark.parametrize("view", ["list", "detail"])
def test_an_evaluation_stored_with_identical_inputs_is_named_exactly(client, org, monkeypatch, view):
    ci = _control(client, "PASS")
    seq = _seq()
    stored = _engine(ci, T - timedelta(days=1), T, seq, persist=True)["evaluation_id"]
    other_window = _engine(ci, T - timedelta(days=2), T, seq, persist=True)["evaluation_id"]
    assert _seq() == seq and stored and other_window and stored != other_window  # nothing recorded since
    _fix_clock(monkeypatch)
    named = _listed(client, ci)["evaluation_id"] if view == "list" else \
        _preview(client, ci, days=1)["evaluation_preview"]["evaluation_id"]
    assert named == stored


def test_an_evaluation_stored_at_an_earlier_cutoff_is_not_the_current_one(client, org, monkeypatch):
    """The record cutoff is part of an evaluation's inputs: after any later record, the current view is derived at a
    later watermark and names nothing, while the historical read at the stored cutoff still names it."""
    ci = _control(client, "PASS")
    seq = _seq()
    stored = _engine(ci, T - timedelta(days=1), T, seq, persist=True)["evaluation_id"]
    _control(client, None)  # an unrelated record takes the next record sequences
    _fix_clock(monkeypatch)
    later = _seq()
    row = _listed(client, ci)
    assert later > seq and (row["evaluation_id"], row["record_watermark"]) == (None, _watermark(later))
    then = client.get(f"/api/controls/{ci}/state", headers=H(CCO), params={
        "window_from": (T - timedelta(days=1)).isoformat(), "window_to": T.isoformat(), "as_of_record_seq": seq})
    assert then.status_code == 200 and then.json()["evaluation_id"] == stored, then.text


@pytest.mark.parametrize("result, state", [("PASS", "OPERATING"), ("FAIL", "FAILING"), (None, "NOT_EVALUATED")])
def test_state_and_fields_are_those_of_the_original_derivation(client, org, monkeypatch, result, state):
    """Regression against the artificial cutoff: the state, reason codes, tests, rule and policy fields are exactly what
    the engine derived at 10**15; only the dependency digest moves, to the one at the real watermark (it pins the
    cutoff), which is what lets a stored evaluation be named."""
    ci = _control(client, result)
    _fix_clock(monkeypatch)
    seq = _seq()
    a, b = T - timedelta(days=1), T
    old, now = _engine(ci, a, b, 10**15), _engine(ci, a, b, seq)
    row, p = _listed(client, ci), _preview(client, ci, days=1)["evaluation_preview"]
    assert (row["state"], row["reason_codes"]) == (old["state"], old["reason_codes"]) and row["state"] == state
    same = ("state", "reason_codes", "tests", "precedence_rule", "policy_version_id", "aggregation_mode",
            "automation_requirement")
    assert {k: p[k] for k in same} == _jsonable({k: old[k] for k in same})
    assert p["dependency_digest"] == now["dependency_digest"] != old["dependency_digest"]


def _jsonable(o):
    """The value as the response encoder renders it (datetimes as the API writes them: UTC instants with "Z", ZA-API-001
    §03, app.platform.utc_instants since TASK-033)."""
    from fastapi.encoders import jsonable_encoder
    from app.platform import utc_instants
    return jsonable_encoder(utc_instants(o))


def test_output_is_deterministic_at_one_watermark_and_reads_write_nothing(client, org, monkeypatch):
    ci = _control(client, "FAIL")
    _fix_clock(monkeypatch)
    before = db_fingerprint()
    first_row, first_detail = _listed(client, ci), _preview(client, ci, days=3)
    again_row, again_detail = _listed(client, ci), _preview(client, ci, days=3)
    assert db_fingerprint() == before  # no evaluation, issue, event or record sequence from a read
    assert (first_row, first_detail) == (again_row, again_detail)


def test_the_real_request_instant_bounds_the_window(client, org):
    ci = _control(client, "PASS")
    start = datetime.now(timezone.utc)
    row, body = _listed(client, ci), _preview(client, ci, days=30)
    end = datetime.now(timezone.utc)
    for frm, to, span in ((row["window_from"], row["window_to"], 1),
                          (body["evaluation_preview"]["window_from"], body["evaluation_preview"]["window_to"], 30)):
        assert start <= _at(to) <= end and _at(to) - _at(frm) == timedelta(days=span)


def test_a_configuration_error_keeps_its_exact_shape(client, org, monkeypatch):
    ci = _broken_control(client)
    _fix_clock(monkeypatch)
    row = _listed(client, ci)
    assert set(row) == {"state", "configuration_error", "window"} and row["state"] is None
    assert row["window"] == "last 24h" and row["configuration_error"]["code"] == "CONTROL_TEST_POLICY_INVALID"
    p = _preview(client, ci, days=1)["evaluation_preview"]
    assert p == {"state": None, "configuration_error": row["configuration_error"]}
    for error in (row["configuration_error"], p["configuration_error"]):
        assert not {"evaluation_id", "record_watermark", "window_from", "window_to"} & set(error)


def test_another_organisation_sees_neither_the_control_nor_its_provenance(client, org):
    ci = _control(client, "PASS")
    before = db_fingerprint()
    listed = client.get("/api/controls", headers=H(B_CCO))
    assert listed.status_code == 200 and ci not in {c["control_implementation_id"] for c in listed.json()}
    assert client.get(f"/api/controls/{ci}", headers=H(B_CCO)).status_code == 404
    assert db_fingerprint() == before
