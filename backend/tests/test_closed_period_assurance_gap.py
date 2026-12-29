"""An obligation that was closed, or closed and adopted again, stays in the assurance of the periods in which it applied
(audit F-F04 / T1-12, threat T-09).

Until 28 December 2026 it dropped out, and this module recorded that: compute_snapshot took the obligation's valid
ranges from the record-current ADOPTED revisions only, so a closure left none (409 NO_ACTIVE_ASSURANCE for a period in
which the duty applied) and a re-adoption brought back only the second interval. The project's brief of that day directs
the fix ("Preserve historical assurance results when obligations close. Ensure closed obligations do not hide previous
assurance evidence"), as the CTO's recommendation D8 did ("PRESERVE PRIOR APPLICABLE SEGMENTS"). DEC-24's owners
(Applicability owner, Data Architect) have not confirmed it; STA-REQ-032 asks for an ADR for the engine change
(codes.ROLLUP_ENGINE_VERSION rollup-1.1).

What holds now (engines/assurance.applicable_ranges):
  * a closure ends the duty at the closing date; the interval before it is assessed as before;
  * a re-adoption adds an interval, it does not replace the closed one; the gap between them is excluded;
  * a revision that reaches back into a closed interval replaces it (a correction, not a prospective change);
  * a snapshot stored by the earlier engine is reproduced by that engine's rules.

Controlling text (all "Proposed for G1 lock"):
  * ZA-DOM-001 §6.3 CLOSED: "Duty ended and no future occurrence remains; history retained."
  * ZA-TIM-001 TIM-REQ-009: "Prospective supersession MUST be distinguished from correction and MUST NOT imply prior
    error."
  * ZA-STA-001 STA-REQ-015: "Period assurance MUST use ZA-TIM-001 atomic temporal segments and MUST NOT sample only
    the current or period-end state."
  * ZA-TIM-001 TIM-REQ-013: "Period assurance MUST segment the requested period at every material dependency boundary
    and MUST NOT rely solely on period-end/current state."
  * ZA-STA-001 §12 Partial applicability: "Obligation applies only to part of requested reporting period | Roll-up
    covers only the active obligation valid range; report states applicable sub-period and non-applicable remainder."
    That sub-period is what a closure in the middle of a period leaves.
  * ZA-STA-001 §12 roll-up: "No segment because obligation not applicable for entire requested period | No active
    assurance state; return applicability/non-applicability context, not PROVEN."

Ownership: AssuranceSnapshot and period handling belong to another developer (Work Split), who still has to review it.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal, attest_pins
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"CPG-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, CCO = f"tenant-cpg-{TAG.lower()}", f"cpg-cco-{TAG.lower()}"
CONTROL = f"CTRL-{TAG}-CPG"
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
GONE = "OBLIGATION_NOT_APPLICABLE"
S: dict = {}


def NOW() -> datetime:
    return datetime.now(timezone.utc)


def _ts(value) -> datetime:
    d = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _ranges(items) -> list[tuple]:
    return [(_ts(i["segment_range"][0]), _ts(i["segment_range"][1])) for i in items]


# ------------------------------------------------------------------------------------------------ world
def _ast(t: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": f"{t}_{nid}", "operator": "EQ", "source_mappings": [f"sm_{t}_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{t}_{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{t}_{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        pred("eu", EU, "BOOLEAN", True), pred("kind", KIND, "ENUM", "CREDIT_INSTITUTION")]}


def _vectors() -> list[dict]:
    def vec(vid, cls, eu, kind, out):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
                "facts": {EU: eu, KIND: kind}, "expected_outcome": out}
    return [vec("P", "POSITIVE", True, "CREDIT_INSTITUTION", "APPLIES"),
            vec("N", "NEGATIVE", False, "CREDIT_INSTITUTION", "DOES_NOT_APPLY"),
            vec("U", "UNKNOWN", True, {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")]


@pytest.fixture(scope="module")
def world(client):
    """One published rule (APPLIES to EU credit institutions) whose obligation definition carries a one-control
    satisfaction template, so an adopted obligation gets an expression and can be assessed. The control has no
    implementation, so every applicable segment is NOT_PROVEN: the state is not the point, inclusion is."""
    from app.db import AdminSession
    from app.models import ControlDefinition, Instrument, ObligationDefinition, Tenant
    S["client"] = client
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Closed Period Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(ControlDefinition(key=CONTROL, title="Closed period control", objective="Probe.",
                                 category="RISK_MANAGEMENT"))
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="CPG CCO", roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Closed Period Act",
        "locator": f"OJ L {TAG}/cpg", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": INSTR, "requirement_key": f"CPG-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code == 201, rv.text
    req = rv.json()
    assert client.post(f"/api/catalog/requirements/{req['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"CPG_{TAG}_A", title="Closed period obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in req["provisions"]], subject_type="LEGAL_ENTITY",
                                 coverage_mode="ENCODED", schedule_kind="CONTINUOUS", material=True,
                                 satisfaction_template={"node_type": "CONTROL", "node_id": "c", "control_key": CONTROL})
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    t, p = secrets.token_hex(3), req["provisions"][0]

    def m(sid):
        return {"source_mapping_id": sid, "requirement_version_id": req["requirement_version_id"],
                "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
                "source_fingerprint": src.json()["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": _vectors(),
        "valid_from": "2025-01-01", "change_class": "EXECUTABLE_OUTCOME",
        "source_mappings": [m(f"sm_{t}_root"), m(f"sm_{t}_eu"), m(f"sm_{t}_kind")]})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"cpg-{secrets.token_hex(4)}", "changelog": "cpg"})
    assert r.status_code == 200, r.text
    return True


# ------------------------------------------------------------------------------------------------ helpers
def _subject() -> str:
    """A fresh legal entity of the module's organisation, an EU credit institution from 60 days ago."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    n = secrets.token_hex(4)
    sid, eid = f"s-cpg-{n}", f"e-cpg-{n}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name=f"CPG {n} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"CPG {n} Ltd"))
        db.commit()
    for key, value in ((EU, True), (KIND, "CREDIT_INSTITUTION")):
        _fact(sid, key, value, NOW() - timedelta(days=60))
    return sid


def _fact(sid, key, value, valid_from, change_kind="CREATE"):
    body = {"fact_key": key, "value": value, "valid_from": valid_from.isoformat(), "change_kind": change_kind}
    if change_kind != "CREATE":
        body["reason"] = f"{change_kind.lower()} for the closed-period test"
    r = S["client"].post(f"/api/subjects/{sid}/facts", headers=H(CCO), json=body)
    assert r.status_code == 200, r.text


def _evaluate(sid, at=None) -> dict:
    body = {"subject_id": sid, "obligation_definition_id": S["odef"]}
    if at is not None:
        body["effective_at"] = at.isoformat()
    r = S["client"].post("/api/applicability/evaluations", headers=H(CCO), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _attest(lineage) -> dict:
    body = {"decision": "ADOPT", "authority_basis": "Board delegation CPG", **attest_pins(S["client"], H(CCO), lineage)}
    r = S["client"].post(f"/api/applicability/determinations/{lineage}/attest", headers=H(CCO), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _obligations(sid):
    from app.db import AdminSession
    from app.models import ObligationInstance as O
    with AdminSession() as db:
        return db.execute(select(O).where(O.subject_id == sid).order_by(O.record_from_seq)).scalars().all()


def _adopted() -> dict:
    """An obligation adopted on an evaluation dated 30 days ago: ADOPTED, valid from that date, open-ended."""
    sid = _subject()
    ev = _evaluate(sid, NOW() - timedelta(days=30))
    assert ev["outcome"] == "APPLIES", ev
    lineage = ev["current_determination"]["lineage_id"]
    ob = _attest(lineage)["obligation"]
    assert ob["lifecycle"] == "ADOPTED" and ob["valid_to"] is None, ob
    return {"sid": sid, "lineage": lineage, "obligation": ob["lineage_id"], "start": _ts(ob["valid_from"])}


def _close(x) -> datetime:
    """The entity stops being a credit institution from yesterday; the DOES_NOT_APPLY evaluation dated now is adopted
    and closes the obligation prospectively: CLOSED [start, now). Returns where the closed revision ends."""
    _fact(x["sid"], KIND, "PAYMENT_INSTITUTION", NOW() - timedelta(days=1), change_kind="PROSPECTIVE_CHANGE")
    ev = _evaluate(x["sid"])
    assert ev["outcome"] == "DOES_NOT_APPLY", ev
    _attest(x["lineage"])
    [*_, closed] = _obligations(x["sid"])
    assert closed.lifecycle == "CLOSED" and closed.record_to_seq is None
    assert _ts(closed.valid_from) == x["start"]
    return _ts(closed.valid_to)


def _reopen(x) -> datetime:
    """The entity is a credit institution again from now; the APPLIES evaluation is adopted and re-adopts the same
    obligation lineage. Returns the re-adopted revision's start."""
    _fact(x["sid"], KIND, "CREDIT_INSTITUTION", NOW(), change_kind="PROSPECTIVE_CHANGE")
    ev = _evaluate(x["sid"])
    assert ev["outcome"] == "APPLIES", ev
    _attest(x["lineage"])
    [*_, reopened] = _obligations(x["sid"])
    assert reopened.lifecycle == "ADOPTED" and reopened.record_to_seq is None and reopened.valid_to is None
    return _ts(reopened.valid_from)


def _period(frm, to, cutoff=None) -> dict:
    body = {"period_from": frm.isoformat(), "period_to": to.isoformat()}
    if cutoff is not None:
        body["record_cutoff_seq"] = cutoff
    return body


def _preview(x, frm, to, cutoff=None):
    return S["client"].post(f"/api/obligations/{x['obligation']}/preview", headers=H(CCO), json=_period(frm, to, cutoff))


def _assessed(r, frm, to) -> dict:
    """A 200 preview whose whole period is assessed: one NOT_PROVEN segment covering it, nothing excluded."""
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "NOT_PROVEN" and body["excluded_segments"] == [], body
    assert _ranges(body["segments"]) == [(frm, to)]
    return body


def _dropped(r, frm, to, *, at=None) -> list[tuple]:
    """409 NO_ACTIVE_ASSURANCE: every segment of the period excluded as OBLIGATION_NOT_APPLICABLE. Returns the excluded
    ranges (split at `at` when a revision boundary falls inside the period)."""
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["error"] == "NO_ACTIVE_ASSURANCE", d
    assert {e["reason"] for e in d["excluded"]} == {GONE}, d
    expected = [(frm, at), (at, to)] if at is not None else [(frm, to)]
    assert _ranges(d["excluded"]) == expected, d
    return expected


# ------------------------------------------------------------------------------------------------ closure
def test_before_the_closure_a_past_period_inside_the_adopted_interval_is_assessed(world):
    """Baseline: the obligation is assessed over an earlier period of its adopted interval."""
    x = _adopted()
    frm, to = x["start"] + timedelta(days=1), x["start"] + timedelta(days=10)
    _assessed(_preview(x, frm, to), frm, to)


def test_after_a_closure_a_past_period_in_which_the_obligation_applied_is_still_assessed(world):
    """The CLOSED revision records that the obligation applied over the whole period, so it is assessed as before."""
    x = _adopted()
    frm, to = x["start"] + timedelta(days=1), x["start"] + timedelta(days=10)
    before = _assessed(_preview(x, frm, to), frm, to)
    closing_at = _close(x)

    # The obligation's own history still says it applied over the period.
    adopted, closed = _obligations(x["sid"])
    assert (adopted.lifecycle, closed.lifecycle) == ("ADOPTED", "CLOSED")
    assert _ts(closed.valid_from) <= frm and to <= _ts(closed.valid_to) == closing_at

    after = _assessed(_preview(x, frm, to), frm, to)
    assert after["obligation_revision_id"] == closed.revision_id
    assert after["dependency_manifest"]["obligation_revisions"] == [closed.revision_id]
    # A period wholly after the closure has no active assurance.
    _dropped(_preview(x, closing_at, closing_at + timedelta(days=5)), closing_at, closing_at + timedelta(days=5))

    # The same period as known before the closure is unchanged.
    then = _preview(x, frm, to, cutoff=before["record_cutoff_seq"])
    assert then.status_code == 200, then.text
    assert then.json() == before


def test_after_a_closure_a_period_spanning_it_keeps_the_part_where_the_obligation_applied(world):
    """ZA-STA-001 §12: the applicable sub-period up to the closure is assessed, the remainder is reported as not
    applicable."""
    x = _adopted()
    frm = x["start"] + timedelta(days=1)
    to = NOW() + timedelta(days=1)
    before = _assessed(_preview(x, frm, to), frm, to)
    closing_at = _close(x)
    assert frm < closing_at < to
    r = _preview(x, frm, to)
    assert r.status_code == 200, r.text
    assert _ranges(r.json()["segments"]) == [(frm, closing_at)] and r.json()["state"] == "NOT_PROVEN"
    assert _ranges(r.json()["excluded_segments"]) == [(closing_at, to)]
    assert {e["reason"] for e in r.json()["excluded_segments"]} == {GONE}
    assert _preview(x, frm, to, cutoff=before["record_cutoff_seq"]).json() == before


def test_a_snapshot_stored_before_the_closure_is_kept_and_a_new_one_of_the_same_period_can_be_taken(world):
    """The stored snapshot is immutable and reproduces at its own cutoff; the closure hides neither it nor its period."""
    x = _adopted()
    frm, to = x["start"] + timedelta(days=2), x["start"] + timedelta(days=12)
    client = S["client"]
    r = client.post(f"/api/obligations/{x['obligation']}/snapshots", headers=H(CCO), json=_period(frm, to))
    assert r.status_code == 200, r.text
    snap = r.json()
    assert snap["state"] == "NOT_PROVEN" and _ranges(snap["segments"]) == [(frm, to)]
    stored = client.get(f"/api/snapshots/{snap['snapshot_id']}", headers=H(CCO))
    assert stored.status_code == 200, stored.text

    _close(x)

    again = client.get(f"/api/snapshots/{snap['snapshot_id']}", headers=H(CCO))
    assert again.status_code == 200 and again.json() == stored.json()
    rep = client.get(f"/api/snapshots/{snap['snapshot_id']}/reproduce", headers=H(CCO))
    assert rep.status_code == 200, rep.text
    assert (rep.json()["status"], rep.json()["reproduced_state"]) == ("REPRODUCED", "NOT_PROVEN"), rep.text
    new = client.post(f"/api/obligations/{x['obligation']}/snapshots", headers=H(CCO), json=_period(frm, to))
    assert new.status_code == 200, new.text
    assert (new.json()["state"], _ranges(new.json()["segments"])) == ("NOT_PROVEN", [(frm, to)])
    assert new.json()["snapshot_id"] != snap["snapshot_id"]
    rep = client.get(f"/api/snapshots/{new.json()['snapshot_id']}/reproduce", headers=H(CCO)).json()
    assert rep["status"] == "REPRODUCED", rep
    # A period in which it did not apply is still refused, and writes nothing.
    after = NOW() + timedelta(days=1)
    before = db_fingerprint()
    _dropped(client.post(f"/api/obligations/{x['obligation']}/snapshots", headers=H(CCO),
                         json=_period(after, after + timedelta(days=5))), after, after + timedelta(days=5))
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ re-adoption
def test_after_re_adoption_both_applicable_intervals_are_assessed(world):
    """Re-adoption starts at or after the closure (audit F-06) and the first interval is on no current revision, yet the
    obligation applied over it. A period inside it is assessed; one spanning both leaves out only the closed gap."""
    x = _adopted()
    old_from, old_to = x["start"] + timedelta(days=1), x["start"] + timedelta(days=10)
    span_to = NOW() + timedelta(days=1)
    before_old = _assessed(_preview(x, old_from, old_to), old_from, old_to)
    before_span = _assessed(_preview(x, old_from, span_to), old_from, span_to)
    closing_at = _close(x)
    reopened_at = _reopen(x)
    assert [o.lifecycle for o in _obligations(x["sid"])] == ["ADOPTED", "CLOSED", "ADOPTED"]
    assert old_to < closing_at < reopened_at < span_to

    _assessed(_preview(x, old_from, old_to), old_from, old_to)

    r = _preview(x, old_from, span_to)
    assert r.status_code == 200, r.text
    body = r.json()
    assert _ranges(body["excluded_segments"]) == [(closing_at, reopened_at)], body
    assert {e["reason"] for e in body["excluded_segments"]} == {GONE}
    assert _ranges(body["segments"]) == [(old_from, closing_at), (reopened_at, span_to)], body
    assert body["state"] == "NOT_PROVEN"
    # The snapshot names what it rests on: the closed interval's revision and the current one, not the replaced one.
    _, closed, reopened = _obligations(x["sid"])
    assert body["dependency_manifest"]["obligation_revisions"] == sorted([closed.revision_id, reopened.revision_id])

    # As known before the closure, both periods are assessed in full.
    assert _preview(x, old_from, old_to, cutoff=before_old["record_cutoff_seq"]).json() == before_old
    assert _preview(x, old_from, span_to, cutoff=before_span["record_cutoff_seq"]).json() == before_span


# ------------------------------------------------------------------------------------------------ what counts, and whose rules
def _revision(lifecycle, valid_from, valid_to, record_from, record_to=None):
    from app.models import ObligationInstance
    d = lambda n: None if n is None else datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=n)  # noqa: E731
    return ObligationInstance(lifecycle=lifecycle, valid_from=d(valid_from), valid_to=d(valid_to),
                              record_from_seq=record_from, record_to_seq=record_to)


A, C = "ADOPTED", "CLOSED"


@pytest.mark.parametrize("history, cutoff, expected", [
    pytest.param([(A, 0, None, 1)], 9, [(0, None)], id="adopted"),
    pytest.param([(A, 0, None, 1, 5), (C, 0, 100, 5)], 9, [(0, 100)], id="closed"),
    pytest.param([(A, 0, None, 1, 5), (C, 0, 100, 5)], 4, [(0, None)], id="closed later than the cutoff"),
    pytest.param([(A, 0, None, 1, 5), (A, 0, None, 5)], 9, [(0, None)], id="attested again"),
    pytest.param([(A, 0, None, 1, 3), (C, 0, 10, 3, 5), (A, 20, None, 5)], 9, [(0, 10), (20, None)], id="adopted again"),
    pytest.param([(A, 0, None, 1, 3), (C, 0, 10, 3, 5), (A, 10, None, 5)], 9, [(0, 10), (10, None)], id="without a gap"),
    pytest.param([(A, 0, None, 1, 3), (C, 0, 10, 3, 5), (A, 20, None, 5)], 4, [(0, 10)], id="adopted again after the cutoff"),
    pytest.param([(A, 0, None, 1, 2), (C, 0, 10, 2, 3), (A, 20, None, 3, 4), (C, 20, 30, 4, 5), (A, 40, None, 5)], 9,
                 [(0, 10), (20, 30), (40, None)], id="three times"),
    pytest.param([(C, 0, 10, 1, 5), (A, 5, None, 5)], 9, [(5, None)], id="corrected: the next one reaches back into it"),
    pytest.param([(C, 0, 10, 1, 5)], 9, [], id="ended without a successor"),
    pytest.param([(C, 0, None, 1)], 9, [], id="closed without an end"),
    pytest.param([("SUSPENDED", 0, None, 1)], 9, [], id="suspended"),
])
def test_when_an_obligation_applied(client, history, cutoff, expected):
    from app.engines.assurance import applicable_ranges
    ranges, used = applicable_ranges([_revision(*r) for r in history if r[3] <= cutoff], cutoff)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert [((f - start).days, None if t is None else (t - start).days) for f, t in ranges] == expected
    assert len(used) == len(expected)


def test_a_snapshot_of_the_earlier_engine_is_reproduced_by_its_own_rules(world):
    """Stored after a re-adoption by rollup-1.0, which left the first interval out. The engine that runs now would answer
    differently; the stored result is reproduced as what it was, not reported as a mismatch (TIM-REQ-015)."""
    from app import codes
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import AssuranceSnapshot
    [old] = codes.EARLIER_ROLLUP_ENGINES
    x = _adopted()
    frm, to = x["start"] + timedelta(days=1), NOW() + timedelta(days=1)
    _close(x)
    reopened_at = _reopen(x)
    r = S["client"].post(f"/api/obligations/{x['obligation']}/snapshots", headers=H(CCO), json=_period(frm, to))
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["rollup_engine_version"] == codes.ROLLUP_ENGINE_VERSION != old
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, new["snapshot_id"])
        args = dict(tenant_id=TA, obligation_lineage_id=x["obligation"], period_from=s.period_from, period_to=s.period_to,
                    record_cutoff_seq=s.record_cutoff_seq, perspective=s.perspective, actor_id=CCO,
                    evaluated_at=s.created_at)
        then = asr.compute_snapshot(db, **args, persist=False, engine=old)
        assert _ranges(then["segments"]) == [(reopened_at, to)] and then["rollup_engine_version"] == old
        db.rollback()
        with pytest.raises(ValueError, match="only reproduces"):
            asr.compute_snapshot(db, **args, engine=old)  # it never stores a new snapshot
        db.rollback()
        # A snapshot as that engine left it (snapshots are immutable: written here as a new row).
        copy = AssuranceSnapshot(**{c.key: getattr(s, c.key) for c in AssuranceSnapshot.__table__.columns
                                    if c.key != "snapshot_id"})
        copy.rollup_engine_version, copy.dependency_digest = old, then["dependency_digest"]
        copy.segments, copy.dependency_manifest = then["segments"], then["dependency_manifest"]
        db.add(copy)
        db.commit()
        sid = copy.snapshot_id
    rep = S["client"].get(f"/api/snapshots/{sid}/reproduce", headers=H(CCO)).json()
    assert (rep["status"], rep["reproducible"], rep["dependency_digest_match"]) == ("REPRODUCED", True, True), rep
    assert rep["rollup_engine_version"] == {"recorded": old, "running": codes.ROLLUP_ENGINE_VERSION}
