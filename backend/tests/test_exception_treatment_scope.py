"""Exception treatments and dependencies stay within the obligation's own scope (TASK-014).

Defect corrected: compute_snapshot selected exceptions targeting the obligation or ANY control implementation of the
expression's control keys in the organisation. An exception approved for subject X's implementation of a control was
therefore reported on subject Y's obligation (period and segment treatments), entered Y's dependency manifest and
digest, split Y's segments at its valid range and fed Y's history problems, merely because both subjects implement
the control.

Controlling text:
  * ZA-GLS-001 §07 Exception APPROVED: "Authorized exception is active for its exact scope and time interval".
  * ZA-TIM-001 Exception.valid_range: "Exact period/scope for which approved exception governs treatment".
  * ZA-STA-001 §19 ExceptionTreatmentRef: "Exact exception revision(s) applicable to period/segment"; §11 segment inputs
    "Controls: Exact ControlImplementation ... active for segment" and "Exception treatment: Exact exception version,
    reported separately"; STA-REQ-021 (every snapshot pins exact dependency revisions); STA-REQ-014 and §10 (an
    exception never alters assurance state).
Association implemented: an exception is a treatment of a segment when it targets the obligation itself or a control
implementation that segment evaluated; it is a dependency, period treatment and history entry of a snapshot when it
targets the obligation or an implementation any of its segments evaluated. No precedence or inheritance rule is added.

A snapshot's dependency digest also pins each control evaluation's digest, which includes its record cutoff; so a
digest at a later cutoff differs by construction. "Unchanged" below therefore means: the same dependency manifest apart
from control_evaluation_digests, and a digest that is exactly the earlier manifest with only those pins replaced.
Each test builds its own subjects, controls and obligations. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-ets-{TAG}", f"tenant-etsb-{TAG}"
ENT, ENT_B = f"entity-ets-{TAG}", f"entity-etsb-{TAG}"
OWNER, CCO, B_OWNER, B_CCO = f"ets-owner-{TAG}", f"ets-cco-{TAG}", f"ets-b-owner-{TAG}", f"ets-b-cco-{TAG}"
KEY = "C_ICT_INCIDENT_PROCESS"  # seeded catalogue control definition, implemented by every subject below
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP, OCT, NOV = (datetime(2026, m, 1, tzinfo=timezone.utc) for m in (9, 10, 11))
MID = datetime(2026, 10, 16, tzinfo=timezone.utc)
INNER = (datetime(2026, 10, 10, tzinfo=timezone.utc), datetime(2026, 10, 20, tzinfo=timezone.utc))
AST = {"node_type": "ALL", "node_id": "all",
       "children": [{"node_type": "CONTROL", "node_id": "leaf", "control_key": KEY}]}
_n = iter(range(10**6))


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
        for aid, tenant, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]),
                                   (B_OWNER, TB, ["CONTROL_OWNER"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------ records
def _entity(tenant=TA) -> tuple[str, str]:
    """A fresh legal entity of ``tenant`` with its LEGAL_ENTITY subject: (entity_id, subject_id)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    ent = f"entity-ets-{TAG}-{next(_n)}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"{ent} AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=f"s-{ent}"))
        db.flush()
        db.add(Subject(subject_id=f"s-{ent}", tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                       display_name=ent))
        db.commit()
    return ent, f"s-{ent}"


def _subject(entity=ENT, tenant=TA) -> str:
    from app.db import AdminSession
    from app.models import Subject, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=entity, subject_type="AI_ASSET",
                       display_name=sid[:8]))
        db.commit()
    return sid


def _control(client, subject, valid_from=T0, owner=OWNER) -> tuple[str, str]:
    """(control implementation, its one required test) of KEY for ``subject``."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    r = client.post("/api/controls", headers=H(owner), json={
        "control_key": KEY, "subject_id": subject, "method": "probe", "valid_from": valid_from.isoformat(),
        "automation_requirement": "NONE", "tests": [{"name": "required", "source_class": "MANUAL"}]})
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        td = db.execute(select(TestDefinition.test_definition_id).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalar_one()
    return ci, td


def _run(client, td, result, entity=ENT, owner=OWNER):
    evidence = []
    if result == "PASS":
        r = client.post("/api/evidence/upload", headers=H(owner),
                        files={"file": ("proof.txt", secrets.token_bytes(16), "text/plain")},
                        data={"entity_id": entity, "title": "Probe record", "coverage_from": SEP.isoformat(),
                              "coverage_to": NOV.isoformat(), "validity_days": "300"})
        assert r.status_code == 200, r.text
        evidence = [r.json()["evidence_id"]]
    r = client.post("/api/test-runs", headers=H(owner), json={
        "test_definition_id": td, "occurred_at": OCT.isoformat(), "window_from": OCT.isoformat(),
        "window_to": NOV.isoformat(), "result": result, "source_system": "probe", "evidence_ids": evidence})
    assert r.status_code == 200, r.text


def _obligation(subject, entity=ENT, tenant=TA) -> str:
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=entity, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=tenant, obligation_lineage_id=lineage, version=1, ast=AST,
                                             ast_hash=digest(AST), rationale="probe", valid_from=T0,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _holder(client, result, entity=ENT):
    """A subject holding its own implementation of KEY with one run over October, and an obligation mapping KEY."""
    subject = _subject(entity)
    ci, td = _control(client, subject)
    _run(client, td, result, entity)
    return {"subject": subject, "ci": ci, "obligation": _obligation(subject, entity)}


def _exception(client, target_type, target_id, start=OCT, end=NOV, owner=OWNER) -> str:
    r = client.post("/api/exceptions", headers=H(owner), json={
        "target_type": target_type, "target_id": target_id, "reason": "approved deviation",
        "valid_from": start.isoformat(), "valid_to": end.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["exception_id"]


def _decide(client, exception_id, decision, actor=CCO):
    r = client.post(f"/api/exceptions/{exception_id}/decide", headers=H(actor),
                    json={"decision": decision, "reason": "board"})
    assert r.status_code == 200, r.text


def _period(client, lineage, *, persist=False, start=OCT, end=NOV, cutoff=None, actor=CCO):
    body = {"period_from": start.isoformat(), "period_to": end.isoformat()}
    if cutoff is not None:
        body["record_cutoff_seq"] = cutoff
    route = "snapshots" if persist else "preview"
    return client.post(f"/api/obligations/{lineage}/{route}", headers=H(actor), json=body)


def _ok(response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()


def _seen(r: dict) -> dict:
    """Where a snapshot reports exceptions: period treatments, segment treatments, dependencies and history."""
    return {"period": sorted(t["exception_id"] for t in r["exception_treatments"]),
            "segments": sorted({t["exception_id"] for s in r["segments"] for t in s["exception_treatments"]}),
            "dependencies": sorted(r["dependency_manifest"]["exceptions"]),
            "history": sorted(x["exception_id"] for x in r["historical_state"]["exceptions"])}


NOTHING = {"period": [], "segments": [], "dependencies": [], "history": []}


def _manifest(r: dict) -> dict:
    """The dependency manifest without the control evaluation digests (each pins its record cutoff)."""
    return {k: v for k, v in r["dependency_manifest"].items() if k != "control_evaluation_digests"}


def _only_the_cutoff_pins_differ(earlier: dict, later: dict) -> bool:
    """The later digest is exactly the earlier manifest with only the cutoff-pinned control evaluation digests
    replaced: nothing else in the dependencies moved."""
    from app.platform import digest
    rebuilt = {**earlier["dependency_manifest"],
               "control_evaluation_digests": later["dependency_manifest"]["control_evaluation_digests"]}
    return digest(rebuilt) == later["dependency_digest"] and digest(later["dependency_manifest"]) == \
        later["dependency_digest"]


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


# ------------------------------------------------------------------------------------------------ the reproduction
def test_another_subjects_control_exception_is_never_this_obligations(client, org):
    x, y = _holder(client, "FAIL"), _holder(client, "PASS")
    y_before = _ok(_period(client, y["obligation"]))
    exc = _exception(client, "CONTROL", x["ci"], *INNER)  # its range lies inside the period
    _decide(client, exc, "APPROVE")
    rx, ry = _ok(_period(client, x["obligation"])), _ok(_period(client, y["obligation"]))
    # X: the exception belongs to its evaluated implementation, everywhere it is reported; its state is unchanged.
    assert _seen(rx) == {k: [exc] for k in NOTHING}
    assert rx["state"] == "FAILING" and rx["exception_treatments"][0]["state"] == "APPROVED"
    # Y: maps the same control, but evaluated its own implementation, so X's exception appears nowhere.
    assert ry["segments"][0]["leaf_evaluations"][0]["control_implementation_id"] == y["ci"]
    assert _seen(ry) == NOTHING and ry["state"] == y_before["state"] == "PROVEN"
    # Not even a segment boundary: Y's segmentation (raw count and merged segments) ignores X's exception range.
    assert (ry["segments"], ry["segment_count"]) == (y_before["segments"], y_before["segment_count"])
    assert _manifest(ry) == _manifest(y_before) and _only_the_cutoff_pins_differ(y_before, ry)
    # Persisted: the frozen rows say the same.
    from app.db import AdminSession
    from app.models import AssuranceSnapshot
    sx, sy = _ok(_period(client, x["obligation"], persist=True)), _ok(_period(client, y["obligation"], persist=True))
    with AdminSession() as db:
        fx, fy = db.get(AssuranceSnapshot, sx["snapshot_id"]), db.get(AssuranceSnapshot, sy["snapshot_id"])
        assert [t["exception_id"] for t in fx.exception_treatments] == [exc]
        assert fx.dependency_manifest["exceptions"] == [exc]
        assert fy.exception_treatments == [] and fy.dependency_manifest["exceptions"] == []
        assert all(s["exception_treatments"] == [] for s in fy.segments)
        assert (fx.state, fy.state) == ("FAILING", "PROVEN")


def test_changing_or_revoking_the_other_subjects_exception_never_moves_this_obligations_dependencies(client, org):
    x, y = _holder(client, "FAIL"), _holder(client, "PASS")
    before = _ok(_period(client, y["obligation"]))
    exc = _exception(client, "CONTROL", x["ci"], *INNER)  # PENDING_APPROVAL
    stages = [_ok(_period(client, y["obligation"]))]
    _decide(client, exc, "APPROVE")
    stages.append(_ok(_period(client, y["obligation"])))
    approved_x = _ok(_period(client, x["obligation"]))
    _decide(client, exc, "REVOKE")
    stages.append(_ok(_period(client, y["obligation"])))
    for r in stages:
        assert _seen(r) == NOTHING and _manifest(r) == _manifest(before) and _only_the_cutoff_pins_differ(before, r)
        assert (r["state"], r["reason_codes"]) == (before["state"], before["reason_codes"])
        assert (r["segments"], r["segment_count"]) == (before["segments"], before["segment_count"])
    # The same lifecycle is X's own treatment history: in its dependencies throughout, a segment treatment only while
    # approved, and the period treatment states the exception's state.
    revoked_x = _ok(_period(client, x["obligation"]))
    assert _seen(approved_x)["segments"] == [exc] and _seen(revoked_x)["segments"] == []
    assert _seen(revoked_x)["dependencies"] == [exc] and revoked_x["exception_treatments"][0]["state"] == "REVOKED"
    # Determinism: one cutoff, one digest.
    assert _ok(_period(client, y["obligation"]))["dependency_digest"] == stages[-1]["dependency_digest"]


def test_several_subjects_and_exceptions_each_stay_with_their_own_obligation(client, org):
    x, y, z = _holder(client, "FAIL"), _holder(client, "PASS"), _holder(client, "FAIL")
    x_approved, x_pending = _exception(client, "CONTROL", x["ci"]), _exception(client, "CONTROL", x["ci"], MID, NOV)
    _decide(client, x_approved, "APPROVE")
    y_control, y_obligation = _exception(client, "CONTROL", y["ci"]), _exception(client, "OBLIGATION", y["obligation"])
    for e in (y_control, y_obligation):
        _decide(client, e, "APPROVE")
    z_rejected = _exception(client, "CONTROL", z["ci"])
    _decide(client, z_rejected, "REJECT")
    rx, ry, rz = (_ok(_period(client, h["obligation"])) for h in (x, y, z))
    assert _seen(rx) == {"period": sorted([x_approved, x_pending]), "segments": [x_approved],
                         "dependencies": sorted([x_approved, x_pending]), "history": sorted([x_approved, x_pending])}
    both = sorted([y_control, y_obligation])
    assert _seen(ry) == {"period": both, "segments": both, "dependencies": both, "history": both}
    assert _seen(rz) == {"period": [z_rejected], "segments": [], "dependencies": [z_rejected], "history": [z_rejected]}
    assert {t["exception_id"]: t["state"] for t in rx["exception_treatments"]} == \
        {x_approved: "APPROVED", x_pending: "PENDING_APPROVAL"}
    assert (rx["state"], ry["state"], rz["state"]) == ("FAILING", "PROVEN", "FAILING")  # never altered (STA-REQ-014)


def test_an_entity_level_implementation_exception_follows_the_segments_that_evaluated_it(client, org):
    """A subject without its own implementation is evaluated on its legal entity's (_resolve_impl). An exception on
    that implementation is a treatment exactly where it was evaluated: before the subject's own implementation takes
    over, never after, and never for another entity's obligations."""
    ent, ent_subject = _entity()
    entity_ci, _ = _control(client, ent_subject)
    subject = _subject(ent)
    own_ci, _ = _control(client, subject, valid_from=MID)
    lineage = _obligation(subject, ent)
    on_entity, on_own = _exception(client, "CONTROL", entity_ci), _exception(client, "CONTROL", own_ci)
    for e in (on_entity, on_own):
        _decide(client, e, "APPROVE")
    r = _ok(_period(client, lineage))
    by_impl = {s["leaf_evaluations"][0]["control_implementation_id"]: s for s in r["segments"]}
    assert set(by_impl) == {entity_ci, own_ci}
    assert [t["exception_id"] for t in by_impl[entity_ci]["exception_treatments"]] == [on_entity]
    assert [t["exception_id"] for t in by_impl[own_ci]["exception_treatments"]] == [on_own]
    assert by_impl[entity_ci]["segment_range"][1] == by_impl[own_ci]["segment_range"][0] == "2026-10-16T00:00:00Z"
    assert _seen(r)["dependencies"] == sorted([on_entity, on_own]) == _seen(r)["period"]
    # Before the subject's own implementation is in force it is not evaluated, so its exception is not a dependency.
    early = _ok(_period(client, lineage, end=MID))
    assert _seen(early) == {k: [on_entity] for k in NOTHING}
    # An obligation of another entity of the same organisation never sees either.
    other = _holder(client, "PASS")
    assert _seen(_ok(_period(client, other["obligation"]))) == NOTHING


def test_historical_cutoffs_and_frozen_snapshots_keep_their_own_treatments(client, org):
    x, y = _holder(client, "FAIL"), _holder(client, "PASS")
    exc = _exception(client, "CONTROL", x["ci"])
    requested = _seq()
    _decide(client, exc, "APPROVE")
    frozen_x = _ok(_period(client, x["obligation"], persist=True))
    frozen_y = _ok(_period(client, y["obligation"], persist=True))
    _decide(client, exc, "REVOKE")
    then = _ok(_period(client, x["obligation"], cutoff=requested))  # requested, not yet approved
    assert then["exception_treatments"][0]["state"] == "PENDING_APPROVAL" and _seen(then)["segments"] == []
    at_freeze = _ok(_period(client, x["obligation"], cutoff=frozen_x["record_cutoff_seq"]))
    assert _seen(at_freeze) == {k: [exc] for k in NOTHING}
    assert at_freeze["exception_treatments"][0]["state"] == "APPROVED"
    assert _seen(_ok(_period(client, y["obligation"], cutoff=requested))) == NOTHING
    for frozen in (frozen_x, frozen_y):
        rep = _ok(client.get(f"/api/snapshots/{frozen['snapshot_id']}/reproduce", headers=H(CCO)))
        assert (rep["status"], rep["dependency_digest_match"]) == ("REPRODUCED", True), rep
    assert _seen(frozen_y) == NOTHING


def test_another_organisations_exception_and_obligation_stay_separate(client, org):
    y = _holder(client, "PASS")
    b_subject = _subject(ENT_B, TB)
    b_ci, b_td = _control(client, b_subject, owner=B_OWNER)
    _run(client, b_td, "FAIL", ENT_B, owner=B_OWNER)
    b_lineage = _obligation(b_subject, ENT_B, TB)
    b_exc = _exception(client, "CONTROL", b_ci, owner=B_OWNER)
    _decide(client, b_exc, "APPROVE", actor=B_CCO)
    assert _seen(_ok(_period(client, y["obligation"]))) == NOTHING
    assert _seen(_ok(_period(client, b_lineage, actor=B_CCO))) == {k: [b_exc] for k in NOTHING}
    before = db_fingerprint()
    assert _period(client, y["obligation"], actor=B_CCO).status_code == 404
    assert _period(client, b_lineage, actor=CCO).status_code == 404
    assert client.post("/api/exceptions", headers=H(B_OWNER), json={
        "target_type": "CONTROL", "target_id": y["ci"], "reason": "x", "valid_from": OCT.isoformat(),
        "valid_to": NOV.isoformat()}).status_code == 404
    assert db_fingerprint() == before


def test_an_obligation_level_exception_is_still_reported_everywhere(client, org):
    """Unchanged behaviour: an exception on the obligation itself is its treatment in every overlapping segment, a
    period treatment, a dependency and a history entry, and never changes the state."""
    y = _holder(client, "FAIL")
    exc = _exception(client, "OBLIGATION", y["obligation"], OCT, MID)
    _decide(client, exc, "APPROVE")
    r = _ok(_period(client, y["obligation"]))
    assert _seen(r) == {k: [exc] for k in NOTHING} and r["state"] == "FAILING"
    with_treatment = [s for s in r["segments"] if s["exception_treatments"]]
    assert [s["segment_range"] for s in with_treatment] == [["2026-10-01T00:00:00Z", "2026-10-16T00:00:00Z"]]
