"""GET /dashboard/summary (T1 dashboard API readiness): the organisation dashboard in one read, counted in the database.

The Overview read GET /dashboard and six full lists and counted open work in the browser. This endpoint gives every figure
it shows, at one instant and one record watermark, with a bounded list of the records behind each open-work figure. The
figures follow the product owner's approved definitions:

  1. Evidence gaps: missing, stale and invalid current evidence; superseded evidence excluded.
  2. Obligations due: upcoming, due and overdue outstanding occurrences, apart.
  3. Controls needing action: the latest valid control evaluation, not a 24-hour window.
  4. Decisions to attest: proposed, in review, and adopted-but-flagged determinations eligible for attestation.
  5. Pending approvals: every pending exception and compensation, the viewer's own included, by whose decision it is.

Also: the guard and organisation scope are GET /dashboard's (tenant isolation, entity-scoped and administrator-only roles
refused), the existing responses are unchanged and agree with it, and reading it writes nothing. Every scenario runs in an
organisation of its own, so each count is exactly what the test recorded. Runs on SQLite and on PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal

TAG = secrets.token_hex(4)
NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)
SUMMARY = "/api/dashboard/summary"


# ------------------------------------------------------------------------------------------------ organisations
def _org(name: str, **principals: list[str]) -> dict:
    """An organisation of its own with one legal entity and its subject, and one principal per keyword (name=roles)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    t = {"tenant": f"tenant-dsum-{name}-{TAG}", "entity": f"e-dsum-{name}-{TAG}", "subject": f"s-dsum-{name}-{TAG}"}
    with AdminSession() as db:
        db.add(Tenant(tenant_id=t["tenant"], legal_name=f"{name} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=t["entity"], tenant_id=t["tenant"], legal_name=f"{name} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=t["subject"]))
        db.flush()
        db.add(Subject(subject_id=t["subject"], tenant_id=t["tenant"], entity_id=t["entity"], subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        for key, roles in {"cco": ["CCO"], **principals}.items():
            t[key] = f"dsum-{key}-{name}-{TAG}"
            add_principal(db, actor_id=t[key], tenant_id=t["tenant"], actor_type="HUMAN", display_name=f"{name} {key}",
                          roles=roles)
        db.commit()
    return t


def _summary(client, actor: str) -> dict:
    r = client.get(SUMMARY, headers=H(actor))
    assert r.status_code == 200, r.text
    return r.json()


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _add(*rows):
    from app.db import AdminSession
    with AdminSession() as db:
        for row in rows:
            db.add(row)
        db.commit()
        return [getattr(r, r.__mapper__.primary_key[0].key) for r in rows]


def _next_seq() -> int:
    from app.db import AdminSession
    from app.platform import next_record_seq
    with AdminSession() as db:
        s = next_record_seq(db)
        db.commit()
        return s


# ------------------------------------------------------------------------------------------------ records
def _evidence(t: dict, valid_until: datetime, *events: str) -> str:
    """Evidence captured as the engine captures it, then the given lifecycle ledger events in order."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    with AdminSession() as db:
        art = evd.capture_evidence(db, tenant_id=t["tenant"], entity_id=t["entity"], content=secrets.token_bytes(16),
                                   title="dsum probe", content_type="application/octet-stream", origin_class="SYSTEM_DIRECT",
                                   acquisition_method="API", provenance_class="P1_SYSTEM_DIRECT",
                                   coverage_from=NOW - 200 * DAY, coverage_to=NOW - 100 * DAY, valid_until=valid_until,
                                   actor_id=t["cco"], source_system="probe")
        db.flush()
        for event in events:
            evd.append_ledger_event(db, tenant_id=t["tenant"], evidence_id=art.evidence_id, event_type=event,
                                    actor_id=t["cco"], reason="dsum probe",
                                    body={"successor": "probe"} if event == "SUPERSEDED" else {})
        db.commit()
        return art.evidence_id


def _checked(client, t: dict, evidence_id: str, *results: str) -> str:
    """The item after integrity checks with these results in order: FAILED is found on an altered stored object."""
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    from app.engines.evidence import OBJECT_DIR
    with AdminSession() as db:
        path = OBJECT_DIR / f"{db.get(EvidenceArtifact, evidence_id).object_key}.bin"
    stored = path.read_bytes()
    for result in results:
        path.write_bytes(b"altered" if result == "FAILED" else stored)
        r = client.post(f"/api/evidence/{evidence_id}/verify", headers=H(t["cco"]))
        assert r.status_code == 200 and r.json()["result"] == result, r.text
    path.write_bytes(stored)
    return evidence_id


_variant = iter(range(10 ** 6))


def _control(t: dict, *, valid_from: datetime = NOW - 400 * DAY, valid_to: datetime | None = None) -> str:
    from app.db import AdminSession
    from app.models import ControlDefinition, ControlImplementation
    from app.platform import next_record_seq
    with AdminSession() as db:
        cd = db.execute(select(ControlDefinition).where(ControlDefinition.key == "C_ICT_INCIDENT_PROCESS")).scalar_one()
        ci = ControlImplementation(tenant_id=t["tenant"], entity_id=t["entity"], subject_id=t["subject"],
                                   control_definition_id=cd.control_definition_id, variant=f"dsum-{next(_variant)}",
                                   method="probe", valid_from=valid_from, valid_to=valid_to, record_seq=next_record_seq(db))
        db.add(ci)
        db.commit()
        return ci.control_implementation_id


def _policy(t: dict, ci: str, version: int = 1) -> str:
    from app.models import ControlTestPolicy
    [pv] = _add(ControlTestPolicy(tenant_id=t["tenant"], control_implementation_id=ci, version=version,
                                  record_seq=_next_seq()))
    return pv


def _evaluation(t: dict, ci: str, pv: str, state: str, window_to: datetime, *, reasons=(), cutoff: int | None = None,
                evaluator: str | None = None, window: timedelta = 30 * DAY) -> str:
    from app import codes
    from app.models import ControlEvaluation
    [e] = _add(ControlEvaluation(tenant_id=t["tenant"], control_implementation_id=ci, policy_version_id=pv,
                                 window_from=window_to - window, window_to=window_to,
                                 record_cutoff_seq=_seq() if cutoff is None else cutoff, state=state,
                                 reason_codes=list(reasons), inputs={}, precedence_rule="probe",
                                 evaluator_version=evaluator or codes.CONTROL_EVALUATOR_VERSION,
                                 dependency_digest=secrets.token_hex(32)))
    return e


def _obligation(t: dict, lifecycle: str = "ADOPTED") -> str:
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, new_id
    from app.platform import next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=t["tenant"], entity_id=t["entity"], subject_id=t["subject"],
                                  obligation_definition_id=odef.obligation_definition_id, determination_revision_id="probe",
                                  attestation_id="probe", lifecycle=lifecycle, valid_from=NOW - 400 * DAY,
                                  record_from_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _occurrence(t: dict, lineage: str, window_from: datetime, due_at: datetime, fulfilled: bool = False) -> str:
    from app.models import ObligationOccurrence
    [o] = _add(ObligationOccurrence(tenant_id=t["tenant"], obligation_lineage_id=lineage, window_from=window_from,
                                    due_at=due_at, fulfilled_at=NOW - DAY if fulfilled else None, record_seq=_next_seq()))
    return o


def _applicability(t: dict, odef: str, outcome: str, cutoff: int | None = None) -> str:
    from app.models import ApplicabilityEvaluation
    seq = _next_seq()
    [e] = _add(ApplicabilityEvaluation(tenant_id=t["tenant"], entity_id=t["entity"], subject_id=t["subject"],
                                       obligation_definition_id=odef, rule_version_id="probe", effective_at=NOW,
                                       record_cutoff_seq=seq if cutoff is None else cutoff, evaluator_build="probe",
                                       input_bundle={}, input_bundle_hash="0" * 64, evaluation_key=secrets.token_hex(16),
                                       outcome=outcome, trace={}, missing_facts=[], non_material_unknowns=[],
                                       trigger="TEST", requested_by=t["cco"], record_seq=seq))
    return e


def _determination(t: dict, odef: str, evaluation: str, state: str, outcome: str = "APPLIES", *,
                   needs_review: bool = False, superseded: bool = False) -> tuple[str, str]:
    """(lineage_id, revision_id) of a determination revision recorded below the API."""
    from app.models import ApplicabilityDetermination, new_id
    lineage = new_id()
    seq = _next_seq()
    [rev] = _add(ApplicabilityDetermination(lineage_id=lineage, tenant_id=t["tenant"], subject_id=t["subject"],
                                            obligation_definition_id=odef, evaluation_id=evaluation, outcome=outcome,
                                            state=state, needs_review=needs_review, valid_from=NOW - 30 * DAY,
                                            record_from_seq=seq, record_to_seq=seq + 1 if superseded else None,
                                            actor_id=t["cco"]))
    return lineage, rev


def _issue(t: dict, severity: str = "MEDIUM", state: str = "OPEN", due_at: datetime | None = None,
           created_at: datetime | None = None) -> str:
    from app.models import Issue
    [i] = _add(Issue(tenant_id=t["tenant"], title=f"dsum issue {severity}", issue_type="CONTROL_FAILURE", severity=severity,
                     state=state, source_ref_type="TEST", source_ref_id="probe", due_at=due_at,
                     dedupe_key=f"dsum:{secrets.token_hex(8)}", created_at=created_at or NOW - DAY))
    return i


def _exception(t: dict, requested_by: str, state: str = "PENDING_APPROVAL") -> str:
    from app.models import ExceptionRecord
    [x] = _add(ExceptionRecord(tenant_id=t["tenant"], target_type="CONTROL", target_id="probe", reason="dsum probe",
                               state=state, requested_by=requested_by, valid_from=NOW, valid_to=NOW + 30 * DAY,
                               record_seq=_next_seq()))
    return x


def _compensation(t: dict, proposed_by: str, status: str = "PENDING_APPROVAL") -> str:
    from app.models import Compensation, CompensationEvent
    seq = _next_seq()
    [c] = _add(Compensation(tenant_id=t["tenant"], obligation_lineage_id="probe", primary_control_key="C_ICT_INCIDENT_PROCESS",
                            compensating_expression={}, equivalence_rationale="dsum probe", status=status,
                            valid_from=NOW, record_seq=seq))
    _add(CompensationEvent(compensation_id=c, tenant_id=t["tenant"], event_type="SUBMITTED", from_status=None,
                           to_status="PENDING_APPROVAL", actor_id=proposed_by, obligation_lineage_id="probe",
                           primary_control_key="C_ICT_INCIDENT_PROCESS", record_seq=seq))
    return c


def _anomaly(t: dict, severity: str = "HIGH", decided: bool = False) -> str:
    from app.models import IPEAnomaly
    [a] = _add(IPEAnomaly(tenant_id=t["tenant"], source_run_id="probe", ipe_evaluation_id="probe", check_id="probe",
                          anomaly_class="IPE_DUPLICATE_KEYS", dimension="COMPLETENESS", severity=severity,
                          disposition_code="FALSE_POSITIVE" if decided else None))
    return a


def _fact_request(t: dict, due_at: datetime, status: str = "OPEN") -> str:
    from app.db import AdminSession
    from app.models import FactDefinition, FactRequest
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == "entity.established_in_eu")).scalar_one()
        fr = FactRequest(tenant_id=t["tenant"], subject_id=t["subject"], fact_definition_id=fd.fact_definition_id,
                         reason_code="MISSING_REQUIRED_FACT", owner_role="CCO", due_at=due_at, status=status)
        db.add(fr)
        db.commit()
        return fr.request_id


def _one_of_each(t: dict) -> dict:
    """One open record of every kind the summary counts, and one closed or decided record of each that it must not."""
    ci = _control(t)
    _evaluation(t, ci, _policy(t, ci), "FAILING", NOW - DAY, reasons=["MISSING_EVIDENCE"])
    lineage = _obligation(t)
    odef = f"odef-dsum-{secrets.token_hex(4)}"
    return {
        "control": ci,
        "stale": _evidence(t, NOW - 10 * DAY),
        "occurrence": _occurrence(t, lineage, NOW - 10 * DAY, NOW - DAY),
        "issue": _issue(t, "HIGH"), "closed_issue": _issue(t, "HIGH", state="CLOSED"),
        "exception": _exception(t, t["cco"]), "compensation": _compensation(t, t["cco"]),
        "anomaly": _anomaly(t), "decided_anomaly": _anomaly(t, decided=True),
        "fact": _fact_request(t, NOW + DAY), "resolved_fact": _fact_request(t, NOW + DAY, status="RESOLVED"),
        "determination": _determination(t, odef, _applicability(t, odef, "APPLIES"), "PROPOSED")[0],
    }


# ------------------------------------------------------------------------------------------------ access and scope
def test_the_summary_needs_sign_in_and_an_organisation_wide_read(client):
    t = _org("access", auditor=["EXTERNAL_AUDITOR"], tsa=["TENANT_SECURITY_ADMIN"], scoped=[])
    from app.db import AdminSession
    from app.models import RoleAssignment
    from app.platform import next_record_seq
    from test_authorization import denials
    with AdminSession() as db:  # INTERNAL_AUDIT (read) for the one legal entity only
        db.add(RoleAssignment(tenant_id=t["tenant"], principal_id=t["scoped"], role_code="INTERNAL_AUDIT",
                              scope_type="LEGAL_ENTITY", scope_id=t["entity"], status="ACTIVE", source="TEST",
                              valid_from=NOW - timedelta(hours=1), reason="entity probe", record_seq=next_record_seq(db)))
        db.commit()
    assert client.get(SUMMARY).status_code == 401
    assert client.get(SUMMARY, headers=H("actor-content-analyst")).status_code == 403  # Zoiko staff: no tenant data
    for actor in (t["tsa"], t["scoped"]):  # an access administrator; an entity-scoped reader of an organisation-wide view
        before = denials(actor)
        assert client.get(SUMMARY, headers=H(actor)).status_code == 403
        assert denials(actor) == before + 1, "every refusal is recorded"
    assert client.get(SUMMARY, headers=H(t["cco"])).status_code == 200
    assert client.get(SUMMARY, headers=H(t["auditor"])).status_code == 200  # audit_read, as GET /dashboard


def test_each_organisation_sees_only_its_own_records(client):
    a, b = _org("iso-a"), _org("iso-b")
    ra, rb = _one_of_each(a), _one_of_each(b)
    _issue(b, "CRITICAL")
    _exception(b, b["cco"])
    sa, sb = _summary(client, a["cco"]), _summary(client, b["cco"])
    for s, extra in ((sa, 0), (sb, 1)):
        assert s["issues"]["open"] == 1 + extra
        assert s["approvals"]["exceptions"]["pending"] == 1 + extra
        assert s["approvals"]["compensations"]["pending"] == 1
        assert s["controls"]["needs_action"] == 1 and s["evidence"]["missing"] == 1 and s["evidence"]["stale"] == 1
        assert s["obligation_occurrences"]["overdue"] == 1
        assert s["ipe_anomalies"]["undecided"] == 1 and s["fact_requests"]["open"] == 1
        assert s["decisions"]["awaiting_attestation"] == 1
        assert [e["entity_id"] for e in s["entities"]] == [(a if s is sa else b)["entity"]]
    text_a, text_b = repr(sa), repr(sb)
    for rid in (x for x in rb.values() if isinstance(x, str)):
        assert rid not in text_a, "another organisation's record is never listed"
    for rid in (x for x in ra.values() if isinstance(x, str)):
        assert rid not in text_b


def test_reading_the_summary_writes_nothing(client):
    t = _org("nowrite")
    _one_of_each(t)
    before = _seq()
    _summary(client, t["cco"])
    assert _seq() == before


def test_the_existing_dashboard_responses_are_unchanged_and_agree_with_the_summary(client):
    t = _org("agree")
    _one_of_each(t)
    _occurrence(t, _obligation(t), NOW + 5 * DAY, NOW + 9 * DAY)  # upcoming
    d = client.get("/api/dashboard", headers=H(t["cco"])).json()
    assert set(d) == {"as_of", "denominator_rule", "assurance_totals", "by_entity", "determinations", "open_fact_requests",
                      "obligation_occurrences", "evidence_conditions", "ledger", "open_issues", "connectors",
                      "evidence_by_coverage_month", "test_runs_by_month", "applicability_outcomes", "obligations",
                      "recent_events", "language_note", "provenance"}
    att = client.get("/api/dashboard/attention", headers=H(t["cco"])).json()
    s = _summary(client, t["cco"])
    assert s["obligation_occurrences"]["outstanding"] == d["obligation_occurrences"]["unfulfilled"] == 2
    assert s["obligation_occurrences"]["overdue"] == d["obligation_occurrences"]["overdue"] == 1
    assert s["issues"]["open"] == d["open_issues"]["total"] == att["open_issues"] == 1
    assert s["issues"]["by_severity"] == d["open_issues"]["by_severity"]
    assert s["fact_requests"]["open"] == d["open_fact_requests"] == att["open_fact_requests"] == 1
    assert s["assurance"]["totals"] == d["assurance_totals"]
    assert s["test_runs_by_month"] == d["test_runs_by_month"]
    assert s["recent_events"] == d["recent_events"]
    assert {e["entity_id"] for e in s["entities"]} == {e["entity_id"] for e in d["by_entity"]}
    assert s["language_note"] == d["language_note"]
    assert d["determinations"]["PROPOSED"] == 1 and d["determinations"]["needs_review"] == 0


# ------------------------------------------------------------------------------------------------ 1. evidence gaps
def test_evidence_gaps_are_missing_stale_and_invalid_current_evidence_without_superseded(client):
    t = _org("evidence")
    later, past = NOW + 300 * DAY, NOW - 10 * DAY
    _evidence(t, later)                                    # current and valid: no gap
    stale = _evidence(t, past)                             # stale
    _evidence(t, past, "SUPERSEDED")                       # stale but superseded: excluded
    _evidence(t, later, "SUPERSEDED")                      # superseded: excluded
    invalid = _evidence(t, later, "INVALIDATED")           # invalid
    invalid_stale = _evidence(t, past, "INVALIDATED")      # invalid (INVALID before STALE)
    _evidence(t, past, "PAYLOAD_ERASED")                   # erased: a governed act, not a gap
    reinvalidated = _evidence(t, past, "SUPERSEDED", "INVALIDATED")  # the recorded lifecycle is INVALIDATED
    # The strongest ending stands in either order (engines/evidence.py): superseding never lifts an invalidation.
    still_invalid = _evidence(t, past, "INVALIDATED", "SUPERSEDED")
    # An item whose latest integrity check failed is INVALID too (STA §14), before STALE; one found intact since is not.
    damaged = _checked(client, t, _evidence(t, later), "VERIFIED", "FAILED")
    damaged_stale = _checked(client, t, _evidence(t, past), "FAILED")
    _checked(client, t, _evidence(t, later), "FAILED", "VERIFIED")
    _checked(client, t, _evidence(t, later, "SUPERSEDED"), "FAILED")  # superseded: excluded all the same
    missing = _control(t)                                  # latest valid evaluation records MISSING_EVIDENCE
    _evaluation(t, missing, _policy(t, missing), "NOT_EVALUATED", NOW - DAY, reasons=["MISSING_EVIDENCE", "TEST_NOT_RUN"])
    stale_only = _control(t)                               # needs action, but its evidence is not missing
    _evaluation(t, stale_only, _policy(t, stale_only), "NOT_EVALUATED", NOW - DAY, reasons=["STALE_EVIDENCE"])
    retired = _control(t, valid_to=NOW - 5 * DAY)          # not in force: not counted
    _evaluation(t, retired, _policy(t, retired), "FAILING", NOW - 6 * DAY, reasons=["MISSING_EVIDENCE"])
    e = _summary(client, t["cco"])["evidence"]
    assert (e["missing"], e["stale"], e["invalid"], e["superseded_excluded"]) == (1, 1, 6, 3)
    assert e["gaps"] == 8 == e["missing"] + e["stale"] + e["invalid"]
    assert "superseded" in e["rule"].lower()
    # The stale and invalid figures are the Evidence screen's own rows: condition STALE or INVALID, not superseded.
    rows = client.get("/api/evidence", headers=H(t["cco"])).json()
    shown = {r["evidence_id"] for r in rows if r["condition"] in ("STALE", "INVALID") and r["lifecycle"] != "SUPERSEDED"}
    assert shown == {stale, invalid, invalid_stale, reinvalidated, still_invalid, damaged, damaged_stale}


# ------------------------------------------------------------------------------------------------ 2. obligations due
def test_outstanding_occurrences_are_split_into_upcoming_due_and_overdue(client):
    t = _org("occ")
    adopted, closed = _obligation(t), _obligation(t, lifecycle="CLOSED")
    overdue = _occurrence(t, adopted, NOW - 20 * DAY, NOW - 2 * DAY)
    due = _occurrence(t, adopted, NOW - 3 * DAY, NOW + 4 * DAY)
    _occurrence(t, adopted, NOW + 3 * DAY, NOW + 10 * DAY)                    # upcoming: window not open yet
    _occurrence(t, adopted, NOW - 20 * DAY, NOW - 5 * DAY, fulfilled=True)    # fulfilled: not outstanding
    _occurrence(t, closed, NOW - 20 * DAY, NOW - 5 * DAY)                     # not an adopted obligation
    o = _summary(client, t["cco"])["obligation_occurrences"]
    assert (o["outstanding"], o["overdue"], o["due"], o["upcoming"]) == (3, 1, 1, 1)
    assert [(i["occurrence_id"], i["phase"]) for i in o["items"]] == [(overdue, "OVERDUE"), (due, "DUE")]
    assert all(i["obligation_lineage_id"] == adopted and i["title"] for i in o["items"])
    d = client.get("/api/dashboard", headers=H(t["cco"])).json()["obligation_occurrences"]
    assert (d["unfulfilled"], d["overdue"]) == (o["outstanding"], o["overdue"])


# ------------------------------------------------------------------------------------------------ 3. controls
def test_controls_needing_action_use_the_latest_valid_evaluation_not_a_24_hour_window(client):
    t = _org("controls")
    seq = _seq()

    def control(*evaluations, versions=1, **kw):
        ci = _control(t, **kw)
        pvs = [_policy(t, ci, v) for v in range(1, versions + 1)]
        for state, window_to, extra in evaluations:
            _evaluation(t, ci, pvs[extra.pop("policy", versions) - 1], state, window_to, **extra)
        return ci

    long_ago = control(("FAILING", NOW - 90 * DAY, {}), ("OPERATING", NOW - 40 * DAY, {}))  # operating, tested 40 days ago
    failing = control(("OPERATING", NOW - 40 * DAY, {}), ("FAILING", NOW - DAY, {"reasons": ["TEST_FAIL"]}))
    untested = control()
    old_policy = control(("OPERATING", NOW - DAY, {"policy": 1}), versions=2)              # its policy is superseded
    running = control(("REQUIRES_REVIEW", NOW - 10 * DAY, {}), ("OPERATING", NOW + 10 * DAY, {}))  # window still running
    old_engine = control(("OPERATING", NOW - DAY, {"evaluator": "ZA-STA-001:control-eval-0.9"}))
    control(("FAILING", NOW - 10 * DAY, {}), valid_to=NOW - 5 * DAY)                       # retired: not in force
    newest_knowledge = control(("OPERATING", NOW - DAY, {"cutoff": seq - 1}),
                               ("DEGRADED", NOW - DAY, {"cutoff": seq, "reasons": ["DEGRADATION_RULE"]}))
    c = _summary(client, t["cco"])["controls"]
    assert c["in_force"] == 7 and c["not_in_force"] == 1 and c["needs_action"] == 6
    assert c["by_state"] == {"OPERATING": 1, "DEGRADED": 1, "REQUIRES_REVIEW": 1, "FAILING": 1, "NOT_EVALUATED": 0,
                             "NO_VALID_EVALUATION": 3}
    order = [(i["control_implementation_id"], i["state"]) for i in c["items"]]
    assert order[0] == (failing, "FAILING") and order[1] == (running, "REQUIRES_REVIEW")
    assert {x for x, s in order if s == "NO_VALID_EVALUATION"} == {untested, old_policy, old_engine}
    assert order[-1] == (newest_knowledge, "DEGRADED") and long_ago not in dict(order)
    assert "24-hour" in c["rule"]
    # GET /controls carries the same decision on every row, beside its unchanged 24-hour current_state.
    rows = {r["control_implementation_id"]: r for r in client.get("/api/controls", headers=H(t["cco"])).json()}
    assert {k for k, r in rows.items() if r["needs_action"]} == {failing, untested, old_policy, running, old_engine,
                                                                newest_knowledge}
    assert rows[long_ago]["latest_evaluation"]["state"] == "OPERATING" and rows[untested]["latest_evaluation"] is None
    assert all("current_state" in r for r in rows.values())
    page = client.get("/api/controls", headers=H(t["cco"]), params={"limit": 3}).json()["items"]
    assert all(r["needs_action"] == rows[r["control_implementation_id"]]["needs_action"] for r in page)


# ------------------------------------------------------------------------------------------------ 4. decisions
def test_decisions_to_attest_include_flagged_adoptions_eligible_for_attestation(client):
    t = _org("decisions")
    odef = lambda: f"odef-dsum-{secrets.token_hex(4)}"  # noqa: E731 - a subject and definition pair of its own
    p, r, f, fu, pn, a, rj, sp = (odef() for _ in range(8))
    _determination(t, p, _applicability(t, p, "APPLIES"), "PROPOSED")
    _determination(t, r, _applicability(t, r, "APPLIES"), "IN_REVIEW")
    _determination(t, f, _applicability(t, f, "APPLIES"), "ADOPTED", needs_review=True)
    _applicability(t, f, "DOES_NOT_APPLY")                       # the newer outcome the flag is about: attestable
    flagged_uncertain = _determination(t, fu, _applicability(t, fu, "APPLIES"), "ADOPTED", needs_review=True)
    uncertain = _applicability(t, fu, "UNCERTAIN")               # rests on UNCERTAIN: not eligible
    proposed_newer = _determination(t, pn, _applicability(t, pn, "APPLIES"), "PROPOSED")
    _applicability(t, pn, "UNCERTAIN")                           # a newer evaluation exists: not eligible
    _determination(t, a, _applicability(t, a, "APPLIES"), "ADOPTED")       # decided, not flagged
    _determination(t, rj, _applicability(t, rj, "APPLIES"), "REJECTED")
    _determination(t, sp, _applicability(t, sp, "APPLIES"), "PROPOSED", superseded=True)  # not the current revision
    d = _summary(client, t["cco"])["decisions"]
    assert (d["awaiting_attestation"], d["proposed"], d["in_review"], d["flagged_for_review"]) == (3, 1, 1, 1)
    assert d["not_eligible"] == {"total": 2, "newer_evaluation": 1, "uncertain_outcome": 1}
    # The attestation itself refuses both, as the summary says (nothing is recorded by a refusal).
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination
    with AdminSession() as db:
        ev_newer = db.execute(select(ApplicabilityDetermination.evaluation_id).where(
            ApplicabilityDetermination.revision_id == proposed_newer[1])).scalar_one()
    for (lineage, revision), evaluation in ((proposed_newer, ev_newer), (flagged_uncertain, uncertain)):
        res = client.post(f"/api/applicability/determinations/{lineage}/attest", headers=H(t["cco"]), json={
            "decision": "ADOPT", "authority_basis": "probe", "revision_id": revision, "evaluation_id": evaluation})
        assert res.status_code == 409, res.text


# ------------------------------------------------------------------------------------------------ 5. approvals
def test_pending_approvals_include_the_viewers_own_and_say_whose_decision_it_is(client):
    t = _org("approvals", risk=["RISK_APPROVER"], owner=["CONTROL_OWNER"], auditor=["EXTERNAL_AUDITOR"])
    own_x = _exception(t, t["cco"])
    other_x = _exception(t, t["owner"])
    _exception(t, t["owner"], state="APPROVED")
    cco_c = _compensation(t, t["cco"])
    risk_c = _compensation(t, t["risk"])
    _compensation(t, t["cco"], status="REJECTED")

    def view(actor):
        a = _summary(client, actor)["approvals"]
        assert a["pending"] == 4 == a["exceptions"]["pending"] + a["compensations"]["pending"]
        assert a["awaiting_your_decision"] + a["awaiting_others"] == 4
        return a

    cco = view(t["cco"])  # approve_exception only; cannot approve the exception it requested
    assert {k: cco["exceptions"][k] for k in ("pending", "awaiting_your_decision", "requested_by_you", "awaiting_others")} \
        == {"pending": 2, "awaiting_your_decision": 1, "requested_by_you": 1, "awaiting_others": 1}
    assert {k: cco["compensations"][k] for k in ("pending", "awaiting_your_decision", "proposed_by_you", "awaiting_others")} \
        == {"pending": 2, "awaiting_your_decision": 0, "proposed_by_you": 1, "awaiting_others": 2}
    assert {i["exception_id"]: i["your_action"] for i in cco["exceptions"]["items"]} == {
        own_x: "AWAITING_ANOTHER_APPROVER", other_x: "DECIDE"}
    assert cco["exceptions"]["items"][0]["exception_id"] == other_x, "what the viewer can decide comes first"
    assert {i["compensation_id"]: (i["your_action"], i["proposed_by_you"]) for i in cco["compensations"]["items"]} == {
        cco_c: ("AWAITING_APPROVER", True), risk_c: ("AWAITING_APPROVER", False)}

    risk = view(t["risk"])  # both approval permissions
    assert (risk["exceptions"]["awaiting_your_decision"], risk["compensations"]["awaiting_your_decision"]) == (2, 2)
    assert {i["compensation_id"]: (i["your_action"], i["proposed_by_you"]) for i in risk["compensations"]["items"]} == {
        cco_c: ("DECIDE", False), risk_c: ("DECIDE", True)}

    owner = view(t["owner"])  # requests exceptions, approves nothing
    assert (owner["awaiting_your_decision"], owner["exceptions"]["requested_by_you"]) == (0, 1)
    assert view(t["auditor"])["awaiting_your_decision"] == 0

    # The requester's own approval is refused by the decision route, as `AWAITING_ANOTHER_APPROVER` says.
    r = client.post(f"/api/exceptions/{own_x}/decide", headers=H(t["cco"]), json={"decision": "APPROVE", "reason": "probe"})
    assert r.status_code == 403, r.text


# ------------------------------------------------------------------------------------------------ open-work lists
def test_open_work_is_counted_in_full_and_listed_most_urgent_first_within_the_limit(client):
    from app.routers.dashboard import ITEM_LIMIT
    t = _org("lists", auditor=["EXTERNAL_AUDITOR"])
    for n in range(ITEM_LIMIT + 3):
        _issue(t, "LOW", due_at=NOW + (n + 2) * DAY)
    late = _issue(t, "LOW", due_at=NOW - DAY)
    critical = _issue(t, "CRITICAL", due_at=NOW + 50 * DAY)
    _issue(t, "CRITICAL", state="CANCELLED")
    i = _summary(client, t["cco"])["issues"]
    assert i["open"] == ITEM_LIMIT + 5 and i["overdue"] == 1
    assert i["by_severity"] == {"CRITICAL": 1, "HIGH": 0, "MEDIUM": 0, "LOW": ITEM_LIMIT + 4}
    assert len(i["items"]) == ITEM_LIMIT and [x["issue_id"] for x in i["items"][:2]] == [late, critical]
    for _ in range(2):
        _anomaly(t, "LOW")
    severe = _anomaly(t, "CRITICAL")
    _anomaly(t, "CRITICAL", decided=True)
    overdue_fact = _fact_request(t, NOW - DAY)
    soon_fact = _fact_request(t, NOW + DAY)
    s = _summary(client, t["cco"])
    assert s["ipe_anomalies"]["undecided"] == 3 and s["ipe_anomalies"]["items"][0]["anomaly_id"] == severe
    assert (s["fact_requests"]["open"], s["fact_requests"]["overdue"]) == (2, 1)
    assert [f["request_id"] for f in s["fact_requests"]["items"]] == [overdue_fact, soon_fact]
    assert s["fact_requests"]["items"][0]["fact_label"] and s["fact_requests"]["items"][0]["subject"]
    # Fact requests are listed only to `read`, which GET /fact-requests requires; an auditor gets the counts.
    assert client.get("/api/fact-requests", headers=H(t["auditor"])).status_code == 403
    audit = _summary(client, t["auditor"])["fact_requests"]
    assert (audit["open"], audit["items"]) == (2, None)


@pytest.mark.parametrize("field", ["decisions", "controls", "evidence", "obligation_occurrences", "approvals"])
def test_each_approved_figure_states_its_rule(client, field):
    t = _org(f"rule-{field[:4]}")
    assert _summary(client, t["cco"])[field]["rule"]
