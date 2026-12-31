"""GET /controls derives every listed control's current state with a fixed number of reads (T4.4, assessment F1).

The list used to derive each row on its own (engines/assurance.control_state_at per control), which read the record
watermark, the policy, its test definitions, the runs of each test, each evidence item and its lifecycle, the
organisation's conflicts, any IPE source run, the policy again and the stored evaluations once per control or per
item: 31 statements plus at least 5 per control on the demo organisation, more for controls with tests and evidence.
engines/assurance.control_states_at now reads each kind of record once for the whole list (ControlReads) and runs the
same derivation on what it read, so the count no longer depends on how many controls are listed.

What these tests hold:
  * every row is the per-control derivation, field for field (state, reason codes, tests, runs, evidence rows,
    dependency digest, stored evaluation ID), at the current cutoff and at historical cutoffs, for controls with
    several tests, PASS / FAIL / ERROR runs, current, stale, invalidated and conflicting evidence, IPE source runs,
    evidence and source runs of another organisation or entity, a K-of-N policy, a broken policy, a control not yet
    in force, a control without a policy and superseded policy versions;
  * test definitions keep their stored order (no record order exists for them; the dependency digest depends on it),
    also when the definitions of several policies are inserted interleaved and out of ID order;
  * a configuration error stays on its own row and never stops the others;
  * a stored evaluation is named only when it records this result, as before;
  * the route's rows (unpaged and paged) carry the per-control state, and the statement count of either path is the
    same for one and for three times as many controls;
  * another organisation's controls and records never enter the list.
Runs on SQLite and PostgreSQL 17 (under row-level security on PostgreSQL, through the API).
"""
from __future__ import annotations

import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from conftest import H, add_principal

TAG = secrets.token_hex(3).lower()
KEYS = ("C_ICT_INCIDENT_PROCESS", "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS", "C_DEVICE_ATTESTATION",
        "C_AI_TRANSPARENCY_NOTICE")  # seeded catalogue control definitions
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP, NOV = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 11, 1, tzinfo=timezone.utc)
T = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)  # the fixed request instant: inside every run's window
WINDOW = (T - timedelta(days=1), T)  # the list's 24-hour window at T


@dataclass(frozen=True)
class Org:
    tenant: str
    entity: str
    entity2: str
    owner: str
    cco: str


A, B, C = (Org(f"tenant-clb{x}-{TAG}", f"entity-clb{x}-{TAG}", f"entity-clb{x}2-{TAG}", f"clb{x}-owner-{TAG}",
               f"clb{x}-cco-{TAG}") for x in "abc")


@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        for o in (A, B, C):
            db.add(Tenant(tenant_id=o.tenant, legal_name=f"{o.tenant} Group", contracting_region="EU"))
            db.flush()
            for ent in (o.entity, o.entity2):
                db.add(LegalEntity(entity_id=ent, tenant_id=o.tenant, legal_name=f"{ent} AG", country="DE",
                                   home_cell_id=CELL_ID, subject_id=f"s-{ent}"))
                db.add(Subject(subject_id=f"s-{ent}", tenant_id=o.tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                               display_name=ent))
            add_principal(db, actor_id=o.owner, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.owner,
                          roles=["CONTROL_OWNER"])
            add_principal(db, actor_id=o.cco, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.cco, roles=["CCO"])
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------ records
def _t(name: str, ipe: bool = False, required: bool = True) -> dict:
    return {"name": name, "source_class": "CONNECTOR" if ipe else "MANUAL", "ipe_required": ipe, "required": required}


def _control(client, o: Org, tests: list[dict], valid_from: datetime = T0, automation: str = "NONE",
             mode: str = "ALL_REQUIRED", k: int | None = None) -> tuple[str, list[str]]:
    """A control on a fresh subject of ``o``: (its ID, its test definition IDs in stored order)."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, Subject, TestDefinition, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=o.tenant, entity_id=o.entity, subject_type="AI_ASSET",
                       display_name=f"probe {sid[:8]}"))
        db.commit()
    body = {"control_key": KEYS[secrets.randbelow(len(KEYS))], "subject_id": sid, "method": "probe",
            "valid_from": valid_from.isoformat(), "aggregation_mode": mode, "automation_requirement": automation,
            "tests": tests}
    if k is not None:
        body["k_threshold"] = k
    r = client.post("/api/controls", headers=H(o.owner), json=body)
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        tds = db.execute(select(TestDefinition.test_definition_id).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalars().all()
    return ci, list(tds)


def _evidence(client, o: Org, coverage_to: datetime = NOV, validity_days: int = 400) -> str:
    """An uploaded evidence item of ``o``'s first entity, valid until ``coverage_to`` + ``validity_days``."""
    r = client.post("/api/evidence/upload", headers=H(o.owner),
                    files={"file": ("record.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": o.entity, "title": "Test record", "coverage_from": SEP.isoformat(),
                          "coverage_to": coverage_to.isoformat(), "validity_days": str(validity_days)})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _run(client, o: Org, td: str, result: str, evidence=()) -> None:
    r = client.post("/api/test-runs", headers=H(o.owner), json={
        "test_definition_id": td, "occurred_at": SEP.isoformat(), "window_from": SEP.isoformat(),
        "window_to": NOV.isoformat(), "result": result, "source_system": "probe", "evidence_ids": list(evidence)})
    assert r.status_code == 200, r.text


def _legacy_run(o: Org, td: str, evidence=(), source_run_id: str | None = None) -> None:
    """A PASS run written below the API, as an import that predates the ingestion scope checks would have."""
    from app.db import AdminSession
    from app.models import TestRun
    from app.platform import next_record_seq
    with AdminSession() as db:
        db.add(TestRun(tenant_id=o.tenant, test_definition_id=td, occurred_at=SEP, window_from=SEP, window_to=NOV,
                       result="PASS", source_system="legacy-import", evidence_ids=list(evidence),
                       source_run_id=source_run_id, record_seq=next_record_seq(db)))
        db.commit()


def _ipe_source_run(tenant: str, entity: str, result: str = "IPE_VERIFIED") -> str:
    """A source run of ``entity`` with a bound IPE evaluation of ``result`` (copies a seeded run's row)."""
    from app.db import AdminSession
    from app.models import IPEEvaluation, SourceRun, new_id
    from app.platform import next_record_seq
    with AdminSession() as db:
        seed = db.execute(select(SourceRun).order_by(SourceRun.record_seq, SourceRun.source_run_id)).scalars().first()
        row = {c.key: getattr(seed, c.key) for c in SourceRun.__mapper__.column_attrs}
        row.update(source_run_id=new_id(), tenant_id=tenant, entity_id=entity, evidence_ids=[],
                   record_seq=next_record_seq(db))
        db.add(SourceRun(**row))
        db.add(IPEEvaluation(tenant_id=tenant, source_run_id=row["source_run_id"],
                             ipe_policy_version_id=row["ipe_policy_version_id"],
                             mapping_contract_version_id=row["mapping_contract_version_id"], completeness_result="PASS",
                             accuracy_result="PASS", overall_result=result, checks=[], reason_codes=[],
                             engine_version="probe"))
        db.commit()
        return row["source_run_id"]


def _broken_control(client, o: Org) -> str:
    """A control whose stored policy predates the API check (K_OF_N k outside 1..N): a configuration error."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    from app.platform import next_record_seq
    ci, _ = _control(client, o, [_t("first")])
    with AdminSession() as db:
        pol = ControlTestPolicy(tenant_id=o.tenant, control_implementation_id=ci, aggregation_mode="K_OF_N_TESTS",
                                k_threshold=5, automation_requirement="NONE", version=2, record_seq=next_record_seq(db))
        db.add(pol)
        db.flush()
        db.add(TestDefinition(tenant_id=o.tenant, policy_version_id=pol.policy_version_id, name="t",
                              source_class="MANUAL"))
        db.commit()
    return ci


def _check(client, o: Org, evidence_id: str, *, damaged: bool) -> None:
    """The integrity check of an item whose stored object is altered, or as it was captured."""
    from app.db import AdminSession
    from app.engines.evidence import OBJECT_DIR
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        path = OBJECT_DIR / f"{db.get(EvidenceArtifact, evidence_id).object_key}.bin"
    stored = path.read_bytes()
    if damaged:
        path.write_bytes(b"altered")
    r = client.post(f"/api/evidence/{evidence_id}/verify", headers=H(o.owner))
    path.write_bytes(stored)
    assert r.status_code == 200 and r.json()["result"] == ("FAILED" if damaged else "VERIFIED"), r.text


def _mix(client, o: Org, other: Org) -> dict[str, str]:
    """One control of every kind the list derives, for ``o`` (``other``: another organisation whose evidence one run
    cites). Name -> control implementation ID, in creation (list) order."""
    made = {}
    ci, (t1, t2) = _control(client, o, [_t("first"), _t("second")])
    _run(client, o, t1, "PASS", [_evidence(client, o), _evidence(client, o)])
    _run(client, o, t2, "PASS", [_evidence(client, o)])
    made["operating"] = ci
    ci, (t1,) = _control(client, o, [_t("only")])
    _run(client, o, t1, "PASS", [_evidence(client, o)])
    _run(client, o, t1, "FAIL")
    made["failing"] = ci
    ci, (t1,) = _control(client, o, [_t("only")])
    _run(client, o, t1, "ERROR")
    made["error"] = ci
    made["not_run"] = _control(client, o, [_t("only")])[0]
    ci, (t1,) = _control(client, o, [_t("only")])
    _run(client, o, t1, "PASS", [_evidence(client, o, coverage_to=SEP + timedelta(days=5), validity_days=1)])
    made["stale"] = ci
    ci, (t1,) = _control(client, o, [_t("only")])
    e = _evidence(client, o)
    _run(client, o, t1, "PASS", [e])
    r = client.post(f"/api/evidence/{e}/invalidate", headers=H(o.owner), json={"reason": "Wrong population"})
    assert r.status_code == 200, r.text
    made["invalidated"] = ci
    # Integrity checks (EVD-REQ-032): the latest one decides, so an item restored after a failed check counts again.
    for name, checks in (("damaged", (False, True)), ("restored", (True, False))):
        ci, (t1,) = _control(client, o, [_t("only")])
        e = _evidence(client, o)
        _run(client, o, t1, "PASS", [e])
        for damaged in checks:
            _check(client, o, e, damaged=damaged)
        made[name] = ci
    ci, (t1,) = _control(client, o, [_t("only")])
    e, e2 = _evidence(client, o), _evidence(client, o)
    _run(client, o, t1, "PASS", [e])
    r = client.post("/api/evidence-conflicts", headers=H(o.owner),
                    json={"member_evidence_ids": [e, e2], "description": "Two records disagree"})
    assert r.status_code == 200, r.text
    made["conflict"] = ci
    for name, tenant, entity, result in (("ipe_verified", o.tenant, o.entity, "IPE_VERIFIED"),
                                         ("ipe_failed", o.tenant, o.entity, "IPE_FAILED"),
                                         ("ipe_other_entity", o.tenant, o.entity2, "IPE_VERIFIED"),
                                         ("ipe_other_org", other.tenant, other.entity, "IPE_VERIFIED")):
        ci, (t1,) = _control(client, o, [_t("ipe", ipe=True)])
        _legacy_run(o, t1, [_evidence(client, o)], _ipe_source_run(tenant, entity, result))
        made[name] = ci
    ci, (t1,) = _control(client, o, [_t("only")])
    _legacy_run(o, t1, [_evidence(client, other)])
    made["foreign_evidence"] = ci
    ci, (t1,) = _control(client, o, [_t("only")], automation="REQUIRED")
    _run(client, o, t1, "PASS", [_evidence(client, o)])
    made["manual_only"] = ci
    ci, (t1, t2, t3) = _control(client, o, [_t("a"), _t("b"), _t("c")], mode="K_OF_N_TESTS", k=2)
    _run(client, o, t1, "PASS", [_evidence(client, o)])
    _run(client, o, t2, "INCONCLUSIVE")
    made["k_of_n"] = ci
    made["broken"] = _broken_control(client, o)
    made["not_in_force"] = _control(client, o, [_t("only")], valid_from=T - timedelta(hours=1))[0]
    return made


def _interleaved_policies(client, o: Org) -> list[str]:
    """Two controls whose second policy versions' test definitions are inserted interleaved and out of ID order, each
    with a PASS run with its own evidence (so the dependency digest depends on the order)."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    from app.platform import next_record_seq
    cis = [_control(client, o, [_t("v1")])[0] for _ in range(2)]
    with AdminSession() as db:
        pols = []
        for ci in cis:
            pol = ControlTestPolicy(tenant_id=o.tenant, control_implementation_id=ci, aggregation_mode="ALL_REQUIRED",
                                    automation_requirement="NONE", version=2, record_seq=next_record_seq(db))
            db.add(pol)
            pols.append(pol)
        db.flush()
        for which, suffix in ((0, "m"), (1, "y"), (0, "a"), (1, "b"), (0, "z")):  # insertion order, not ID order
            db.add(TestDefinition(test_definition_id=f"td-{suffix}-{TAG}-{secrets.token_hex(4)}", tenant_id=o.tenant,
                                  policy_version_id=pols[which].policy_version_id, name=f"{which}-{suffix}",
                                  source_class="MANUAL"))
            db.flush()
        tds = list(db.execute(select(TestDefinition.test_definition_id).where(
            TestDefinition.policy_version_id.in_([p.policy_version_id for p in pols]))).scalars())
        db.commit()
    for td in tds:
        _run(client, o, td, "PASS", [_evidence(client, o)])
    return cis


def _policyless_control(o: Org, like: str) -> str:
    """A control implementation with no test policy (a copy of ``like``'s row on a fresh subject)."""
    from app.db import AdminSession
    from app.models import ControlImplementation, Subject, new_id
    from app.platform import next_record_seq
    with AdminSession() as db:
        src = db.get(ControlImplementation, like)
        sid = new_id()
        db.add(Subject(subject_id=sid, tenant_id=o.tenant, entity_id=o.entity, subject_type="AI_ASSET",
                       display_name=f"probe {sid[:8]}"))
        row = {c.key: getattr(src, c.key) for c in ControlImplementation.__mapper__.column_attrs}
        row.update(control_implementation_id=new_id(), subject_id=sid, record_seq=next_record_seq(db))
        db.add(ControlImplementation(**row))
        db.commit()
        return row["control_implementation_id"]


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _advance() -> None:
    """Move the record watermark on (an unrelated committed write), so the previous watermark is a historical cutoff."""
    from app.db import AdminSession
    from app.platform import next_record_seq
    with AdminSession() as db:
        next_record_seq(db)
        db.commit()


def _fix_clock(monkeypatch, at: datetime = T) -> None:
    """The request instant the control routes read (routers/assurance.py datetime.now)."""
    from app.routers import assurance as router

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    monkeypatch.setattr(router, "datetime", Clock)


def _ids(o: Org) -> list[str]:
    from app.db import AdminSession
    from app.models import ControlImplementation as CI
    with AdminSession() as db:
        return list(db.execute(select(CI.control_implementation_id).where(CI.tenant_id == o.tenant)
                               .order_by(CI.record_seq, CI.control_implementation_id)).scalars())


def _shown(x):
    """A derivation result as compared here: the result dict, or the configuration error's detail."""
    from app.engines import assurance as asr
    return ("CONFIGURATION_ERROR", x.detail) if isinstance(x, asr.AssuranceConfigurationError) else x


def _per_control(ids: list[str], cutoff: int, window=WINDOW) -> list:
    """What GET /controls derived before T4.4: control_state_at for each control on its own."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import ControlImplementation
    out = []
    with AdminSession() as db:
        for ci in ids:
            try:
                out.append(asr.control_state_at(db, db.get(ControlImplementation, ci), *window, cutoff))
            except asr.AssuranceConfigurationError as e:
                out.append(_shown(e))
        db.rollback()
    return out


def _batched(ids: list[str], cutoff: int, window=WINDOW) -> list:
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import ControlImplementation
    with AdminSession() as db:
        cis = db.execute(select(ControlImplementation).where(
            ControlImplementation.control_implementation_id.in_(ids))).scalars().all()
        by_id = {ci.control_implementation_id: ci for ci in cis}
        out = [_shown(x) for x in asr.control_states_at(db, [by_id[i] for i in ids], *window, cutoff)]
        db.rollback()
    return out


@contextmanager
def _statements(bind=None):
    """Every statement sent through ``bind`` (default: the API's engine) while the block runs."""
    from app.db import engine
    bind = bind or engine
    seen: list[str] = []

    def hook(_conn, _cursor, statement, _parameters, _context, _executemany):
        seen.append(statement)
    event.listen(bind, "before_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(bind, "before_cursor_execute", hook)


def _dialect() -> str:
    from app.db import engine
    return engine.dialect.name


# ------------------------------------------------------------------------------------------------ equivalence
@pytest.fixture(scope="module")
def built(client, org):
    """Organisation A with two mixes of every control kind, interleaved policy versions, a policyless control, stored
    evaluations and history that a later cutoff sees differently; organisation B with its own mix. Returns the record
    cutoffs worth deriving at: ``early`` (before A's second mix), ``open`` (a conflict still open), ``middle`` (after
    it was resolved and after history that cannot be placed was written) and ``current``."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.engines import evidence as evd
    from app.models import (ControlEvaluation, ControlImplementation, ControlTestPolicy, EvidenceConflict,
                            TestDefinition)
    from app.platform import next_record_seq
    first = _mix(client, A, B)
    _mix(client, B, A)
    # Recorded after ``early``: a FAIL run of a control that was OPERATING then, and (after ``middle``) a new policy
    # version without runs, so each historical cutoff must leave out what was recorded after it.
    late, (late_td,) = _control(client, A, [_t("only")])
    _run(client, A, late_td, "PASS", [_evidence(client, A)])
    early = _seq()
    _run(client, A, late_td, "FAIL")
    second = _mix(client, A, B)
    interleaved = _interleaved_policies(client, A)
    _policyless_control(A, first["operating"])
    # History a historical cutoff reads differently from the projection: a lifecycle event that cannot be placed in
    # record time, a conflict with no recorded history, and (below) a conflict resolved after ``open``.
    with AdminSession() as db:
        evd.append_ledger_event(db, tenant_id=A.tenant, evidence_id=_evidence_of(db, second["operating"])[0],
                                event_type="INVALIDATED", body={}, actor_id=A.owner,
                                reason="imported without record time")
        db.add(EvidenceConflict(tenant_id=A.tenant, member_evidence_ids=[_evidence_of(db, second["manual_only"])[0]],
                                description="legacy", status="RESOLVED"))
        cited = set(_evidence_of(db, first["conflict"]))
        conflict = next(c for c in db.execute(select(EvidenceConflict).where(
            EvidenceConflict.tenant_id == A.tenant, EvidenceConflict.status == "OPEN")).scalars()
            if cited & set(c.member_evidence_ids or []))
        db.commit()
    open_ = _seq()
    r = client.post(f"/api/evidence-conflicts/{conflict.conflict_id}/resolve", headers=H(A.cco),
                    json={"reason": "Second record was a draft"})
    assert r.status_code == 200, r.text
    middle = _seq()
    with AdminSession() as db:
        pol = ControlTestPolicy(tenant_id=A.tenant, control_implementation_id=late, aggregation_mode="ALL_REQUIRED",
                                automation_requirement="NONE", version=2, record_seq=next_record_seq(db))
        db.add(pol)
        db.flush()
        db.add(TestDefinition(tenant_id=A.tenant, policy_version_id=pol.policy_version_id, name="v2",
                              source_class="MANUAL"))
        db.commit()
    _advance()
    current = _seq()
    # Stored evaluations at the current cutoff: one records this result; a twin with the same digest and an earlier
    # instant records another state, so it must never be named.
    with AdminSession() as db:
        stored = asr.evaluate_control(db, db.get(ControlImplementation, first["operating"]), *WINDOW, current)
        assert stored["state"] == "OPERATING"
        twin = ControlEvaluation(**{c.key: getattr(db.get(ControlEvaluation, stored["evaluation_id"]), c.key)
                                    for c in ControlEvaluation.__mapper__.column_attrs
                                    if c.key not in ("evaluation_id", "created_at")})
        twin.state, twin.created_at = "FAILING", datetime(2020, 1, 1, tzinfo=timezone.utc)
        db.add(twin)
        db.commit()
    assert _seq() == current, "storing an OPERATING evaluation records nothing"
    return {"first": first, "second": second, "interleaved": interleaved, "late": late,
            "cutoffs": {"early": early, "open": open_, "middle": middle, "current": current},
            "stored": stored["evaluation_id"], "twin": twin.evaluation_id}


def _evidence_of(db, ci: str) -> list[str]:
    """The evidence IDs the runs of the control's first policy cite, in record order."""
    from app.models import ControlTestPolicy, TestDefinition, TestRun
    pol = db.execute(select(ControlTestPolicy.policy_version_id).where(
        ControlTestPolicy.control_implementation_id == ci).order_by(ControlTestPolicy.version)).scalars().first()
    tds = db.execute(select(TestDefinition.test_definition_id).where(
        TestDefinition.policy_version_id == pol)).scalars().all()
    runs = db.execute(select(TestRun).where(TestRun.test_definition_id.in_(tds))
                      .order_by(TestRun.record_seq, TestRun.test_run_id)).scalars().all()
    return [e for r in runs for e in (r.evidence_ids or [])]


@pytest.mark.parametrize("which", ["early", "open", "middle", "current"])
def test_every_row_is_the_per_control_derivation(client, built, which):
    """The batched derivation equals control_state_at for every control, field for field, at historical and current
    cutoffs: rows include configuration errors, NOT_EVALUATED rows and the stored evaluation's ID."""
    cutoff = built["cutoffs"][which]
    for o in (A, B):
        ids = _ids(o)
        per, batched = _per_control(ids, cutoff), _batched(ids, cutoff)
        assert len(per) == len(ids) >= 15
        for ci, x, y in zip(ids, per, batched):
            assert y == x, ci
    states = {ci: x for ci, x in zip(_ids(A), _batched(_ids(A), cutoff))}
    errors = [x for x in states.values() if isinstance(x, tuple)]
    assert errors and all(x[1]["code"] == "CONTROL_TEST_POLICY_INVALID" for x in errors)
    seen = {x["state"] for x in states.values() if isinstance(x, dict)}
    assert {"OPERATING", "FAILING", "REQUIRES_REVIEW", "NOT_EVALUATED"} <= seen, seen


def test_the_derivation_covers_every_kind_of_control(client, built):
    """The mixes hold what they say, so the equivalence above is over these cases."""
    cut = built["cutoffs"]
    first, second = built["first"], built["second"]
    names = list(first)
    got = dict(zip(names, _batched([first[n] for n in names], cut["current"])))
    reasons = {n: (x["state"], x["reason_codes"]) for n, x in got.items() if isinstance(x, dict)}
    assert reasons["operating"] == ("OPERATING", [])
    assert reasons["failing"][0] == "FAILING"
    assert "TEST_ERROR" in reasons["error"][1] and "TEST_NOT_RUN" in reasons["not_run"][1]
    assert "STALE_EVIDENCE" in reasons["stale"][1] and "INVALID_EVIDENCE" in reasons["invalidated"][1]
    assert "INVALID_EVIDENCE" in reasons["damaged"][1] and reasons["restored"] == ("OPERATING", [])
    # The same at a historical cutoff, where the checks are placed in record time.
    then = _batched([first["damaged"], first["restored"]], cut["middle"])
    assert "INVALID_EVIDENCE" in then[0]["reason_codes"] and then[1]["state"] == "OPERATING", then
    assert reasons["ipe_verified"] == ("OPERATING", [])
    assert "IPE_FAILED" in reasons["ipe_failed"][1]
    assert "IPE_INCONCLUSIVE" in reasons["ipe_other_entity"][1] and "IPE_INCONCLUSIVE" in reasons["ipe_other_org"][1]
    assert "MISSING_EVIDENCE" in reasons["foreign_evidence"][1]
    assert "MANUAL_EVIDENCE_INSUFFICIENT" in reasons["manual_only"][1]
    assert reasons["not_in_force"] == ("NOT_EVALUATED", ["CONTROL_NOT_IMPLEMENTED"])
    assert isinstance(got["broken"], tuple) and set(got) - set(reasons) == {"broken"}
    # Resolved after ``open``: open as known then, resolved now; the second mix's conflict is still open.
    [then] = _batched([first["conflict"]], cut["open"])
    assert then["state"] == "REQUIRES_REVIEW" and "SOURCE_CONFLICT" in then["reason_codes"], then
    assert got["conflict"]["state"] == "OPERATING"
    assert "SOURCE_CONFLICT" in _batched([second["conflict"]], cut["current"])[0]["reason_codes"]
    # History that cannot be placed in record time: unresolved at a historical cutoff, never invented.
    hist = _batched([second["operating"], second["manual_only"]], cut["middle"])
    assert all("EVIDENCE_HISTORY_UNRESOLVED" in x["reason_codes"] for x in hist), hist
    # Recorded after a cutoff: not read at it.
    by_cut = {k: _batched([built["late"]], c)[0] for k, c in cut.items()}
    assert by_cut["early"]["state"] == "OPERATING" and by_cut["middle"]["state"] == "FAILING", by_cut
    assert (by_cut["current"]["state"], by_cut["current"]["reason_codes"]) == ("NOT_EVALUATED", ["TEST_NOT_RUN"])
    # Not yet recorded at ``early``: A's second mix is not implemented there.
    assert {x["state"] for x in _batched(list(second.values()), cut["early"])} == {"NOT_EVALUATED"}
    assert cut["early"] < cut["open"] < cut["middle"] < cut["current"]


def test_test_definitions_keep_their_stored_order(client, built):
    """No record order exists for test definitions, and the dependency digest depends on theirs: the batched read keeps
    each policy's stored order, also when two policies' definitions were inserted interleaved and out of ID order."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    current = built["cutoffs"]["current"]
    ids = built["interleaved"]
    per, batched = _per_control(ids, current), _batched(ids, current)
    assert batched == per
    with AdminSession() as db:
        for ci, row in zip(ids, batched):
            pol = db.execute(select(ControlTestPolicy).where(ControlTestPolicy.control_implementation_id == ci)
                             .order_by(ControlTestPolicy.version.desc())).scalars().first()
            stored = db.execute(select(TestDefinition.test_definition_id).where(
                TestDefinition.policy_version_id == pol.policy_version_id)).scalars().all()
            assert row["policy_version_id"] == pol.policy_version_id
            assert [t["test_definition_id"] for t in row["tests"]] == list(stored)
            assert list(stored) != sorted(stored), "the setup inserts out of ID order"
            assert row["state"] == "OPERATING" and len(row["tests"]) in (2, 3)


def test_a_stored_evaluation_is_named_only_when_it_records_this_result(client, built):
    current = built["cutoffs"]["current"]
    row = _batched([built["first"]["operating"]], current)[0]
    assert row["evaluation_id"] == built["stored"] != built["twin"]
    assert _batched([built["first"]["failing"]], current)[0]["evaluation_id"] is None


def test_a_configuration_error_stays_on_its_row(client, built):
    """One broken policy never stops the other rows, and its row is the same error object as before."""
    current = built["cutoffs"]["current"]
    ids = _ids(A)
    rows = _batched(ids, current)
    broken = [i for i, x in zip(ids, rows) if isinstance(x, tuple)]
    assert set(broken) == {built["first"]["broken"], built["second"]["broken"]}
    assert all(x[1]["control_implementation_id"] in broken for x in rows if isinstance(x, tuple))
    assert sum(isinstance(x, dict) for x in rows) == len(ids) - 2


def test_an_empty_list_reads_nothing(client, org):
    from app.db import AdminSession, admin_engine
    from app.engines import assurance as asr
    with AdminSession() as db, _statements(admin_engine) as seen:
        assert asr.control_states_at(db, [], *WINDOW, 1) == []
    assert seen == []


# ------------------------------------------------------------------------------------------------ the route
def _list(client, o: Org) -> list[dict]:
    r = client.get("/api/controls", headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _pages(client, o: Org, limit: int) -> list[dict]:
    items, cursor = [], None
    while True:
        r = client.get("/api/controls", headers=H(o.cco), params={"limit": limit, **({"cursor": cursor} if cursor
                                                                                       else {})})
        assert r.status_code == 200, r.text
        body = r.json()
        items += body["items"]
        cursor = body["page"]["next_cursor"]
        if not cursor:
            return items


def test_the_route_rows_carry_the_per_control_state(client, built, monkeypatch):
    """GET /controls (unpaged and paged) shows, for every row, the per-control derivation at the list's watermark."""
    _fix_clock(monkeypatch)
    cutoff = _seq()
    items = _list(client, A)
    assert [x["control_implementation_id"] for x in items] == _ids(A)
    per = _per_control(_ids(A), cutoff)
    for item, x in zip(items, per):
        state = item["current_state"]
        if isinstance(x, tuple):
            assert state == {"state": None, "configuration_error": x[1], "window": "last 24h"}
            continue
        assert state["state"] == x["state"] and state["reason_codes"] == x["reason_codes"]
        assert state["evaluation_id"] == x["evaluation_id"]
        assert state["record_watermark"]["record_seq"] == cutoff
    assert any(x["current_state"].get("evaluation_id") == built["stored"] for x in items)
    assert _pages(client, A, 4) == items


def test_another_organisations_controls_and_records_stay_out(client, built, monkeypatch):
    _fix_clock(monkeypatch)
    a, b = _list(client, A), _list(client, B)
    assert {x["tenant_id"] for x in a} == {A.tenant} and {x["tenant_id"] for x in b} == {B.tenant}
    assert not {x["control_implementation_id"] for x in a} & {x["control_implementation_id"] for x in b}
    rows = {x["control_implementation_id"]: x["current_state"] for x in a}
    first = built["first"]
    assert "MISSING_EVIDENCE" in rows[first["foreign_evidence"]]["reason_codes"]
    assert "IPE_INCONCLUSIVE" in rows[first["ipe_other_org"]]["reason_codes"]


# ------------------------------------------------------------------------------------------------ statement count
# Statements per GET /controls request for organisation C (authentication included): the same for one mix of
# controls (16) and for three (48). Before T4.4 the count grew with every control: for 16 and 64 of these controls,
# 139 and 532 statements on SQLite, 143 and 536 on PostgreSQL. The record watermark is read twice: by the route, which
# fixes the cutoff, and once by the engine, which decides whether that cutoff is already historical (before: once per
# control).
BUDGET = {"sqlite": 19, "postgresql": 23}


def test_the_statement_count_does_not_grow_with_the_number_of_controls(client, org, monkeypatch):
    _fix_clock(monkeypatch)
    one = _mix(client, C, B)

    def count(params=None) -> tuple[int, int]:
        with _statements() as seen:
            r = client.get("/api/controls", headers=H(C.cco), params=params)
        assert r.status_code == 200, r.text
        body = r.json()
        return len(seen), len(body if isinstance(body, list) else body["items"])

    small, small_page = count(), count({"limit": len(one)})
    _mix(client, C, B)
    _mix(client, C, B)
    large, large_page = count(), count({"limit": 3 * len(one)})
    assert (small[1], large[1]) == (len(one), 3 * len(one)) == (small_page[1], large_page[1])
    assert small[0] == large[0], f"unpaged: {small[0]} statements for {small[1]} controls, {large[0]} for {large[1]}"
    assert small_page[0] == large_page[0], f"paged: {small_page[0]} for {small_page[1]}, {large_page[0]} for " \
                                           f"{large_page[1]}"
    assert large[0] <= BUDGET[_dialect()], f"{large[0]} statements on {_dialect()}: over {BUDGET[_dialect()]}"
