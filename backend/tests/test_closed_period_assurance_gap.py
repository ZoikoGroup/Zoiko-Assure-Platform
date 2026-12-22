"""T1-12 (audit F-F04, threat T-09): after an obligation is closed or re-adopted, does period assurance of an earlier
period, one in which the obligation applied, drop that obligation? Characterisation only, no fix: the result goes to
DEC-24 (owners: Applicability owner, Data Architect), which is open.

Result: YES, it drops out. Every assertion below pins TODAY'S behaviour so that a fix decided under DEC-24 changes these
tests deliberately, not silently. None of them states what the behaviour should be.

What happens (engines/assurance.compute_snapshot):
  * It reads the obligation revisions that are record-current at the cutoff and takes the obligation's active valid
    ranges from the ADOPTED ones only.
  * A closure (engines/applicability._close_obligation) record-closes the ADOPTED revision and records a CLOSED
    revision valid [start, closing date). At any cutoff after the closure, the only current revision is CLOSED, so
    there is no active range at all.
  * Every segment of a period before the closure is then excluded as OBLIGATION_NOT_APPLICABLE, even though the CLOSED
    revision itself records that the obligation applied over that period. A period wholly before the closure gets
    409 NO_ACTIVE_ASSURANCE.
  * Re-adoption (_activate_obligation) starts the new ADOPTED revision at or after the closure. The earlier applicable
    interval stays excluded, so a period spanning both keeps only the re-adopted part. This is a second mechanism:
    after re-adoption the CLOSED revision is not record-current either, so counting a CLOSED revision's valid range as
    applicable would change the closure cases below but not the re-adoption case (checked with an in-memory mutant).
  * The same period read at a record cutoff before the closure (AS_KNOWN_THEN) still includes the obligation, and a
    snapshot stored before the closure is unchanged and reproduces. Only new reads at a later cutoff drop it.

Controlling text (all "Proposed for G1 lock"; none is resolved here):
  * ZA-STA-001 STA-REQ-015: "Period assurance MUST use ZA-TIM-001 atomic temporal segments and MUST NOT sample only
    the current or period-end state."
  * ZA-TIM-001 TIM-REQ-013: "Period assurance MUST segment the requested period at every material dependency boundary
    and MUST NOT rely solely on period-end/current state."
  * ZA-STA-001 §12 Partial applicability: "Obligation applies only to part of requested reporting period | Roll-up
    covers only the active obligation valid range; report states applicable sub-period and non-applicable remainder."
    It does not say whether a CLOSED revision's valid range is an "active obligation valid range" for periods before
    the closure. That is the open question (DEC-24).
  * ZA-STA-001 §12 roll-up: "No segment because obligation not applicable for entire requested period | No active
    assurance state; return applicability/non-applicability context, not PROVEN."

Ownership: AssuranceSnapshot and period handling belong to another developer (Work Split). This module only reads
through the public preview and snapshot routes and changes no application code.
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


def test_after_a_closure_a_past_period_in_which_the_obligation_applied_drops_out(world):
    """CURRENT BEHAVIOUR (DEC-24): the CLOSED revision records that the obligation applied over the whole period, yet
    period assurance at the current cutoff excludes every segment of it and answers 409 NO_ACTIVE_ASSURANCE."""
    x = _adopted()
    frm, to = x["start"] + timedelta(days=1), x["start"] + timedelta(days=10)
    before = _assessed(_preview(x, frm, to), frm, to)
    closing_at = _close(x)

    # The obligation's own history still says it applied over the period.
    adopted, closed = _obligations(x["sid"])
    assert (adopted.lifecycle, closed.lifecycle) == ("ADOPTED", "CLOSED")
    assert _ts(closed.valid_from) <= frm and to <= _ts(closed.valid_to) == closing_at

    _dropped(_preview(x, frm, to), frm, to)

    # The same period as known before the closure is unchanged: only the later knowledge state drops it.
    then = _preview(x, frm, to, cutoff=before["record_cutoff_seq"])
    assert then.status_code == 200, then.text
    assert then.json() == before


def test_after_a_closure_a_period_spanning_it_loses_the_part_where_the_obligation_applied(world):
    """CURRENT BEHAVIOUR (DEC-24): the part of the period before the closure, where the obligation applied, is excluded
    as well as the part after it. ZA-STA-001 §12 reports an applicable sub-period and a non-applicable remainder; here
    there is no applicable sub-period."""
    x = _adopted()
    frm = x["start"] + timedelta(days=1)
    to = NOW() + timedelta(days=1)
    before = _assessed(_preview(x, frm, to), frm, to)
    closing_at = _close(x)
    assert frm < closing_at < to
    _dropped(_preview(x, frm, to), frm, to, at=closing_at)
    assert _preview(x, frm, to, cutoff=before["record_cutoff_seq"]).json() == before


def test_a_snapshot_stored_before_the_closure_is_kept_but_a_new_one_of_the_same_period_is_refused(world):
    """CURRENT BEHAVIOUR (DEC-24): the stored snapshot is immutable and still reproduces at its own cutoff; a new
    snapshot of the same period after the closure is refused with 409 NO_ACTIVE_ASSURANCE and writes nothing."""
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
    before = db_fingerprint()
    _dropped(client.post(f"/api/obligations/{x['obligation']}/snapshots", headers=H(CCO), json=_period(frm, to)),
             frm, to)
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ re-adoption
def test_after_re_adoption_the_earlier_applicable_interval_stays_out_of_period_assurance(world):
    """CURRENT BEHAVIOUR (DEC-24): re-adoption starts at or after the closure (audit F-06), and the record-current
    revisions no longer cover the first adopted interval. A period wholly inside that interval still drops out, and a
    period spanning both intervals keeps only the re-adopted part."""
    x = _adopted()
    old_from, old_to = x["start"] + timedelta(days=1), x["start"] + timedelta(days=10)
    span_to = NOW() + timedelta(days=1)
    before_old = _assessed(_preview(x, old_from, old_to), old_from, old_to)
    before_span = _assessed(_preview(x, old_from, span_to), old_from, span_to)
    closing_at = _close(x)
    reopened_at = _reopen(x)
    assert [o.lifecycle for o in _obligations(x["sid"])] == ["ADOPTED", "CLOSED", "ADOPTED"]
    assert old_to < closing_at <= reopened_at < span_to

    _dropped(_preview(x, old_from, old_to), old_from, old_to)

    r = _preview(x, old_from, span_to)
    assert r.status_code == 200, r.text
    body = r.json()
    # The excluded part is the whole first adopted interval inside the period, not only the closed gap.
    assert _ranges(body["excluded_segments"]) == [(old_from, reopened_at)], body
    assert {e["reason"] for e in body["excluded_segments"]} == {GONE}
    assert _ranges(body["segments"]) == [(reopened_at, span_to)] and body["state"] == "NOT_PROVEN", body

    # As known before the closure, both periods are assessed in full.
    assert _preview(x, old_from, old_to, cutoff=before_old["record_cutoff_seq"]).json() == before_old
    assert _preview(x, old_from, span_to, cutoff=before_span["record_cutoff_seq"]).json() == before_span
