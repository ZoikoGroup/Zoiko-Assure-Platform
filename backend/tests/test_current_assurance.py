"""What a screen shows as an obligation's current assurance state (engines/current_assurance.py).

Defect fixed (audit finding H-A): the dashboard, the obligation register and the dossier showed the state of the newest
stored snapshot, whatever it stated. A PROVEN result stayed on every screen after a failing test had been recorded, and
a look-back at an earlier record (AS_KNOWN_THEN) replaced a newer FAILING result with the PROVEN of the past, while a
proof package for the same period was refused. Now each of them states the result a package would be built from, and
none when there is no such result (ZA-STA-001 STA-REQ-028, §15 SUPERSEDED_FOR_CURRENT_VIEW; ZA-TIM-001 §01, §10
stale_indicator). Every test here reads the screens on a day inside the obligations' one period, so that period is the
current one; which period is, when there are several, is tests/test_current_period.py's. Pinned here:

  * the dashboard, the register, the dossier and a proof package agree, through a failure, a new snapshot and a look-back;
  * a result that is missing, overtaken, altered or of an earlier engine is no state at all, never PROVEN;
  * the stored snapshots are untouched and stay listed;
  * the check that reads the newer records once for every obligation gives the answer of the exact one, which computes a
    period again (asr.not_current_because), for each kind of record a snapshot rests on;
  * it takes the same number of statements however many obligations there are;
  * assurance.state_changed compares results of one period that state current knowledge, and nothing else.

Runs on SQLite and on PostgreSQL 17.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from conftest import H
from key_evidence_support import captured, new_organisation, proven_obligation, today_is

STATES = ("PROVEN", "NOT_PROVEN", "FAILING", "REQUIRES_REVIEW")
NOVEMBER = ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")
AUGUST = ("2026-08-01T00:00:00Z", "2026-09-01T00:00:00Z")


@pytest.fixture(autouse=True)
def within_the_quarter(monkeypatch):
    today_is(monkeypatch, 2026, 8, 20)


def _utc(*ymd) -> datetime:
    return datetime(*ymd, tzinfo=timezone.utc)


def _get(client, o, path: str):
    r = client.get(f"/api{path}", headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _shown(client, o, x) -> SimpleNamespace:
    """The obligation's current state on every screen, which must be one answer, and what its package request says."""
    dashboard, register, dossier = _get(client, o, "/dashboard"), _get(client, o, "/obligations"), _get(client, o, f"/obligations/{x.lineage}")
    [listed] = [i for i in dashboard["obligations"] if i["lineage_id"] == x.lineage]
    [source] = [i for i in dashboard["provenance"]["assurance_states"] if i["obligation_lineage_id"] == x.lineage]
    [row] = [i for i in register if i["lineage_id"] == x.lineage]
    states = {"dashboard": listed["state"], "dashboard source": source["state"],
              "register": row["current_assurance"]["state"], "dossier": dossier["current_assurance"]["state"]}
    assert len(set(states.values())) == 1, states
    state = states["register"]
    snapshot = row["latest_snapshot"]
    assert row["current_assurance"]["snapshot_id"] == dossier["current_assurance"]["snapshot_id"] == (
        snapshot and snapshot["snapshot_id"]) == (source["snapshot"] and source["snapshot"]["snapshot_id"])
    # No state without a reason, and no reason beside a state.
    for reason in (listed["not_current_because"], source["not_current_because"], row["current_assurance"]["not_current_because"],
                   dossier["current_assurance"]["not_current_because"]):
        assert (reason is None) == (state is not None or snapshot is None), (state, reason)
    assert (listed["period_split_pct"] is None) == (state is None)
    [entity] = dashboard["by_entity"]
    assert entity["assurance_counts"] == dashboard["assurance_totals"]
    assert sum(entity["assurance_counts"].values()) == entity["denominator"]
    package = client.post("/api/packages", headers=H(o.auditor), json={
        "entity_id": o.entity, "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
        "obligation_lineage_ids": [x.lineage]})
    assert package.status_code in (200, 409), package.text
    assert (package.status_code == 200) == (state is not None), (package.text, state)
    return SimpleNamespace(state=state, counts=entity["assurance_counts"], snapshot=snapshot, dossier=dossier,
                           because=dossier["current_assurance"]["not_current_because"])


def _counted(**one) -> dict:
    return {**dict.fromkeys((*STATES, "NOT_CURRENT", "NO_SNAPSHOT", "PERIOD_AMBIGUOUS"), 0), **one}


def _stored(x) -> dict:
    from app.db import AdminSession
    from app.models import AssuranceSnapshot
    from app.platform import to_dict
    with AdminSession() as db:
        return {s.snapshot_id: json.dumps(to_dict(s), sort_keys=True, default=str) for s in db.execute(
            select(AssuranceSnapshot).where(AssuranceSnapshot.obligation_lineage_id == x.lineage)).scalars()}


# ------------------------------------------------------------------------------------------------ the screens
def test_every_screen_states_what_a_package_would_be_built_from(client):
    o = new_organisation()
    x = proven_obligation(client, o)
    now = _shown(client, o, x)
    assert (now.state, now.because, now.counts) == (None, None, _counted(NO_SNAPSHOT=1))

    proven = x.freeze()
    now = _shown(client, o, x)
    assert (proven["state"], now.state, now.counts) == ("PROVEN", "PROVEN", _counted(PROVEN=1))

    x.test("FAIL", [x.item.id])  # nothing frozen since: the PROVEN result is overtaken, not current
    now = _shown(client, o, x)
    assert (now.state, now.counts) == (None, _counted(NOT_CURRENT=1))
    assert now.because == "the obligation is FAILING now, not PROVEN"
    assert now.snapshot["state"] == "PROVEN"  # what it said when it was frozen, as before

    failing = x.freeze()
    assert failing["state"] == "FAILING" and _shown(client, o, x).counts == _counted(FAILING=1)

    before = _stored(x)
    back = x.freeze(perspective="AS_KNOWN_THEN", record_cutoff_seq=proven["record_cutoff_seq"])
    assert (back["state"], back["perspective"]) == ("PROVEN", "AS_KNOWN_THEN")
    now = _shown(client, o, x)  # the newest snapshot there is, but of the past
    assert (now.state, now.snapshot["snapshot_id"], now.counts) == ("FAILING", failing["snapshot_id"], _counted(FAILING=1))

    # The history is all there, and nothing in it was rewritten.
    assert [(s["snapshot_id"], s["state"], s["perspective"]) for s in now.dossier["snapshots"]] == [
        (back["snapshot_id"], "PROVEN", "AS_KNOWN_THEN"), (failing["snapshot_id"], "FAILING", failing["perspective"]),
        (proven["snapshot_id"], "PROVEN", proven["perspective"])]
    after = _stored(x)
    assert {k: after[k] for k in before} == before and set(after) - set(before) == {back["snapshot_id"]}


def test_a_look_back_alone_is_no_current_assurance(client):
    o = new_organisation()
    x = proven_obligation(client, o)
    for perspective in ("AS_KNOWN_THEN", "CUSTOM_BITEMPORAL"):
        assert x.freeze(perspective=perspective)["state"] == "PROVEN"
    now = _shown(client, o, x)
    assert (now.state, now.snapshot, now.counts) == (None, None, _counted(NO_SNAPSHOT=1))
    assert len(now.dossier["snapshots"]) == 2


def test_a_historical_dossier_states_no_current_assurance(client):
    o = new_organisation()
    x = proven_obligation(client, o)
    x.freeze()
    seq = _get(client, o, f"/obligations/{x.lineage}")["record_watermark"]["record_seq"]
    past = _get(client, o, f"/obligations/{x.lineage}?as_of_record_seq={seq}")
    assert past["current_assurance"] is None and [s["state"] for s in past["snapshots"]] == ["PROVEN"]


@pytest.mark.parametrize("changed, because", [
    ({"state": "PROVEN", "snapshot_hash": "0" * 64}, "its content no longer matches its recorded hash"),
    ({"rollup_engine_version": "assurance-engine/0.9"}, "it was computed by an earlier engine (assurance-engine/0.9)")])
def test_an_altered_result_or_an_earlier_engines_is_not_current(client, changed, because):
    """The newest snapshot is still the one named, and an older intact one is not shown in its place."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, new_id
    o = new_organisation()
    x = proven_obligation(client, o)
    x.freeze()
    with AdminSession() as db:
        s = db.get(AssuranceSnapshot, x.freeze()["snapshot_id"])
        copy = {c.key: getattr(s, c.key) for c in s.__table__.columns}
        db.add(AssuranceSnapshot(**{**copy, "snapshot_id": new_id(), "record_cutoff_seq": s.record_cutoff_seq + 1, **changed}))
        db.commit()
    [row] = _get(client, o, "/obligations")
    assert row["current_assurance"]["state"] is None and row["current_assurance"]["not_current_because"] == because
    assert _get(client, o, "/dashboard")["assurance_totals"] == _counted(NOT_CURRENT=1)
    assert _get(client, o, "/dashboard/summary")["assurance"]["totals"] == _counted(NOT_CURRENT=1)


def test_a_page_of_the_register_states_the_same(client):
    o = new_organisation()
    current, overtaken, never = (proven_obligation(client, o) for _ in range(3))
    current.freeze(), overtaken.freeze()
    overtaken.test("FAIL", [overtaken.item.id])
    whole = {i["lineage_id"]: i["current_assurance"] for i in _get(client, o, "/obligations")}
    assert {k: v["state"] for k, v in whole.items()} == {current.lineage: "PROVEN", overtaken.lineage: None, never.lineage: None}
    paged, cursor = {}, None
    while True:
        page = _get(client, o, "/obligations?limit=1" + (f"&cursor={cursor}" if cursor else ""))
        paged |= {i["lineage_id"]: i["current_assurance"] for i in page["items"]}
        cursor = page["page"]["next_cursor"]
        if not cursor:
            break
    assert paged == whole


# ------------------------------------------------------------------------------------------------ against the exact check
def _exact(x) -> tuple[str | None, str | None]:
    """(the shared selection's reason, the exact comparison's) for the obligation's current snapshot."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.engines.current_assurance import current_assurance
    from app.models import ObligationInstance
    with AdminSession() as db:
        tenant = db.execute(select(ObligationInstance.tenant_id).where(ObligationInstance.lineage_id == x.lineage)).scalars().first()
        a = current_assurance(db, tenant)[x.lineage]
        assert current_assurance(db, tenant, [x.lineage]) == {x.lineage: a}
        exact = asr.not_current_because(db, a.snapshot, "probe")
        db.rollback()
        return a.not_current_because, exact


def _add(row) -> None:
    from app.db import AdminSession
    from app.platform import next_record_seq
    with AdminSession() as db:
        row(db, next_record_seq(db))
        db.commit()


class _Change:
    """One change each, made after the obligation's snapshot was frozen: (what is done, whether the snapshot is overtaken)."""

    def __init__(self, client, o, x, y):
        self.client, self.o, self.x, self.y = client, o, x, y

    def post(self, path, body, actor=None, **kw):
        r = self.client.post(f"/api{path}", headers=H(actor or self.o.owner), json=body, **kw)
        assert r.status_code in (200, 201), r.text
        return r.json()

    def nothing(self):
        return False

    def another_organisations_failure(self):
        other = new_organisation()
        z = proven_obligation(self.client, other)
        z.test("FAIL", [z.item.id])
        return False

    def a_failing_test(self):
        self.x.test("FAIL", [self.x.item.id])
        return True

    def a_passing_test(self):
        self.x.test("PASS", [self.x.item.id])
        return True

    def a_test_of_a_later_period(self):
        ev = captured(self.client, self.o, coverage_from=NOVEMBER[0], coverage_to=NOVEMBER[1], validity_days="400")
        self.x.test("FAIL", [ev.id], window=NOVEMBER)
        return False

    def a_test_of_another_subject_for_the_whole_period(self):
        self.y.test("FAIL", [])
        return False

    def a_test_of_another_subject_inside_the_period(self):
        self.y.test("PASS", [], window=AUGUST)
        return True

    def a_test_of_another_subject_for_the_same_part_of_the_period(self):
        self.y.test("PASS", [], window=AUGUST)  # split there already, by the subject's own test (below)
        return False

    def another_subjects_test_whose_evidence_splits_the_period(self):
        ev = captured(self.client, self.o, coverage_from=AUGUST[0], coverage_to=NOVEMBER[1], validity_days="400")
        self.y.test("PASS", [ev.id], window=NOVEMBER)
        return True

    def another_subjects_control_from_before_the_period(self):
        proven_obligation(self.client, self.o)
        return False

    def another_subjects_control_from_inside_the_period(self):
        from app.models import ControlImplementation, Subject, new_id

        def row(db, seq):
            mine = db.execute(select(ControlImplementation).where(ControlImplementation.subject_id == self.x.subject)).scalar_one()
            subject = new_id()
            db.add(Subject(subject_id=subject, tenant_id=self.o.tenant, entity_id=self.o.entity, subject_type="AI_ASSET",
                           display_name="another"))
            db.add(ControlImplementation(tenant_id=self.o.tenant, entity_id=self.o.entity, subject_id=subject, method="probe",
                                         control_definition_id=mine.control_definition_id, valid_from=_utc(2026, 8, 1),
                                         record_seq=seq))
        _add(row)
        return True

    def a_control_of_its_legal_entity(self):
        self.post("/controls", {"control_key": "C_ICT_INCIDENT_PROCESS", "subject_id": f"s-{self.o.entity}", "method": "probe",
                                "valid_from": "2026-01-01T00:00:00Z", "automation_requirement": "NONE",
                                "tests": [{"name": "probe", "source_class": "MANUAL"}]})
        return False  # the subject's own control still comes first

    def evidence_withdrawn(self):
        self.post(f"/evidence/{self.x.item.id}/invalidate", {"reason": "probe"})
        return True

    def evidence_replaced(self):
        new = captured(self.client, self.o)
        self.post(f"/evidence/{self.x.item.id}/supersede", {"reason": "probe", "successor_evidence_id": new.id})
        return False  # superseded evidence still proves what it proved (engines/assurance.py _evidence_admissible)

    def evidence_checked(self):
        assert self.post(f"/evidence/{self.x.item.id}/verify", {})["result"] == "VERIFIED"
        return False

    def evidence_found_damaged(self):
        self.x.item.path.write_bytes(b"altered")
        assert self.post(f"/evidence/{self.x.item.id}/verify", {})["result"] == "FAILED"
        return True

    def evidence_damaged_and_restored(self):
        intact = self.x.item.path.read_bytes()
        self.evidence_found_damaged()
        self.x.item.path.write_bytes(intact)
        return self.evidence_checked()

    def other_evidence_found_damaged(self):
        other = captured(self.client, self.o)
        other.path.write_bytes(b"altered")
        assert self.post(f"/evidence/{other.id}/verify", {})["result"] == "FAILED"
        return False

    def evidence_disputed(self):
        self.post("/evidence-conflicts", {"member_evidence_ids": [self.x.item.id], "description": "probe"})
        return True

    def evidence_disputed_and_settled(self):
        c = self.post("/evidence-conflicts", {"member_evidence_ids": [self.x.item.id], "description": "probe"})
        self.post(f"/evidence-conflicts/{c['conflict_id']}/resolve", {"reason": "probe"}, self.o.cco)
        return False

    def other_evidence_disputed(self):
        self.post("/evidence-conflicts", {"member_evidence_ids": [captured(self.client, self.o).id], "description": "p"})
        return False

    def an_exception(self, target_type="OBLIGATION", target=None, **period):
        self.post("/exceptions", {"target_type": target_type, "target_id": target or self.x.lineage, "reason": "probe",
                                  "valid_from": "2026-06-01T00:00:00Z", "valid_to": "2026-12-01T00:00:00Z", **period})
        return True

    def _control(self, x) -> str:
        from app.db import AdminSession
        from app.models import ControlImplementation
        with AdminSession() as db:
            return db.execute(select(ControlImplementation.control_implementation_id).where(
                ControlImplementation.subject_id == x.subject)).scalar_one()

    def an_exception_on_its_control(self):
        return self.an_exception("CONTROL", self._control(self.x))

    def an_exception_on_another_subjects_control(self):
        self.an_exception("CONTROL", self._control(self.y), valid_from="2026-08-01T00:00:00Z")
        return False

    def an_exception_on_another_obligation(self):
        self.an_exception(target=self.y.lineage, valid_from="2026-08-01T00:00:00Z")
        return False

    def a_decision_on_an_exception(self):
        self.post(f"/exceptions/{self.x.exception}/decide", {"decision": "APPROVE", "reason": "probe"}, self.o.cco)
        return True

    def an_occurrence(self):
        self.post(f"/obligations/{self.x.lineage}/occurrences", {"window_from": "2026-07-01T00:00:00Z",
                                                                 "due_at": "2026-08-15T00:00:00Z"})
        return True

    def an_occurrence_fulfilled(self):
        self.post(f"/occurrences/{self.x.occurrence}/fulfil", {"fulfilled_at": "2026-08-10T00:00:00Z",
                                                               "evidence_ids": [self.x.item.id]})
        return False  # its expression does not use occurrences

    def a_new_expression(self):
        from app.models import SatisfactionExpressionVersion
        from app.platform import digest

        def row(db, seq):
            e = db.execute(select(SatisfactionExpressionVersion).where(
                SatisfactionExpressionVersion.obligation_lineage_id == self.x.lineage)).scalar_one()
            ast = {**e.ast, "node_id": "n1"}
            db.add(SatisfactionExpressionVersion(tenant_id=self.o.tenant, obligation_lineage_id=self.x.lineage, version=2,
                                                 ast=ast, ast_hash=digest(ast), rationale="probe", record_seq=seq,
                                                 valid_from=e.valid_from))
        _add(row)
        return True

    def a_compensation(self):
        from app.models import Compensation
        _add(lambda db, seq: db.add(Compensation(
            tenant_id=self.o.tenant, obligation_lineage_id=self.x.lineage, primary_control_key="C_ICT_INCIDENT_PROCESS",
            compensating_expression={"node_type": "CONTROL", "node_id": "c", "control_key": "C_ICT_INCIDENT_PROCESS"},
            equivalence_rationale="probe", valid_from=_utc(2026, 6, 1), record_seq=seq)))
        return True

    def the_obligation_closed(self):
        from app.models import ObligationInstance

        def row(db, seq):
            db.execute(select(ObligationInstance).where(ObligationInstance.lineage_id == self.x.lineage,
                                                        ObligationInstance.record_to_seq.is_(None))).scalar_one().record_to_seq = seq
        _add(row)
        return True

    def the_obligation_revised(self):
        from app.models import ObligationInstance, new_id

        def row(db, seq):
            old = db.execute(select(ObligationInstance).where(ObligationInstance.lineage_id == self.x.lineage,
                                                              ObligationInstance.record_to_seq.is_(None))).scalar_one()
            held = {c.key: getattr(old, c.key) for c in old.__table__.columns}
            old.record_to_seq = seq
            db.flush()
            db.add(ObligationInstance(**{**held, "revision_id": new_id(), "record_from_seq": seq, "record_to_seq": None}))
        _add(row)
        return True


CHANGES = [n for n in vars(_Change) if not n.startswith("_") and n != "post"]


@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


@pytest.mark.parametrize("change", CHANGES)
def test_the_quick_check_gives_the_exact_answer(client, change):
    """In an organisation with a second obligation that shares the control: other subjects' records are read too."""
    o = new_organisation()
    x, y = proven_obligation(client, o), proven_obligation(client, o)
    c = _Change(client, o, x, y)
    if change == "a_decision_on_an_exception":
        c.an_exception()
        [e] = _get(client, o, "/exceptions")
        x.exception = e["exception_id"]
    if change == "a_test_of_another_subject_for_the_same_part_of_the_period":
        x.test("PASS", [x.item.id], window=AUGUST)
    if change == "an_occurrence_fulfilled":
        c.an_occurrence()
        [occurrence] = _get(client, o, f"/obligations/{x.lineage}")["occurrences"]
        x.occurrence = occurrence["occurrence_id"]
    assert x.freeze()["state"] == "PROVEN" and _exact(x) == (None, None)
    overtaken = getattr(c, change)()
    quick, exact = _exact(x)
    assert (quick is not None, exact is not None) == (overtaken, overtaken), (quick, exact)


def test_an_occurrence_that_falls_due_overtakes_the_result(client, monkeypatch):
    """The one change no record makes: pending until its due time, missed after it."""
    from app.engines import assurance as asr
    from app.models import ObligationOccurrence, ObligationOccurrenceEvent, SatisfactionExpressionVersion, new_id
    from app.platform import digest
    o = new_organisation()
    x = proven_obligation(client, o)
    due = _utc(2026, 8, 21)

    def rows(db, seq):
        e = db.execute(select(SatisfactionExpressionVersion).where(
            SatisfactionExpressionVersion.obligation_lineage_id == x.lineage)).scalar_one()
        ast = {"node_type": "OCCURRENCES", "node_id": "o"}
        db.add(SatisfactionExpressionVersion(tenant_id=o.tenant, obligation_lineage_id=x.lineage, version=2, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", record_seq=seq, valid_from=e.valid_from))
        common = dict(occurrence_id=new_id(), tenant_id=o.tenant, obligation_lineage_id=x.lineage,
                      window_from=due - timedelta(days=20), due_at=due, record_seq=seq)
        db.add(ObligationOccurrence(**common))
        db.flush()
        db.add(ObligationOccurrenceEvent(event_type="SCHEDULED", actor_id=o.owner, **common))
    _add(rows)

    def on(at: datetime):  # the engine decides at the same moment as the screens whether it is due
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at
        monkeypatch.setattr(asr, "datetime", Clock)
    on(today_is(monkeypatch, 2026, 8, 20))
    assert x.freeze()["state"] == "NOT_PROVEN" and _exact(x) == (None, None)
    on(today_is(monkeypatch, 2026, 8, 22))
    assert _exact(x) == ("the obligation is FAILING now, not NOT_PROVEN",) * 2


# ------------------------------------------------------------------------------------------------ cost
def test_the_statements_do_not_grow_with_the_obligations(client, org):
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.engines.current_assurance import current_assurance

    def read():
        with AdminSession() as db:
            n, bind = [], db.connection()
            hook = lambda *a: n.append(1)  # noqa: E731
            event.listen(bind, "before_cursor_execute", hook)
            try:
                return current_assurance(db, org.tenant), len(n)
            finally:
                event.remove(bind, "before_cursor_execute", hook)
    computed = []
    real = asr.compute_snapshot
    for _ in range(2):  # each frozen before the next one's control and test are recorded
        proven_obligation(client, org).freeze()
    asr.compute_snapshot = lambda *a, **k: computed.append(1) or real(*a, **k)
    try:
        two, statements = read()
        others = [proven_obligation(client, org) for _ in range(4)]
        for x in others:
            x.freeze()
        computed.clear()
        six, same = read()
        assert statements == same <= 15 and not computed  # nothing is computed again when nothing can have changed it
        others[0].test("FAIL", [others[0].item.id])
        overtaken, still = read()
        assert still == same and not computed  # nor when it certainly has
    finally:
        asr.compute_snapshot = real
    assert (len(two), len(six)) == (2, 6) and {a.state for a in six.values()} == {"PROVEN"}
    assert {k for k, a in overtaken.items() if a.state is None} == {others[0].lineage}


# ------------------------------------------------------------------------------------------------ assurance.state_changed
def test_state_changed_compares_results_of_one_period_that_state_current_knowledge(client):
    """ZA-EVT-001 §17: "New comparable snapshot changes assurance state". A look-back used to announce FAILING ->
    PROVEN, and the first result of another period a change from this one's."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    o = new_organisation()
    x = proven_obligation(client, o)
    proven = x.freeze()
    x.test("FAIL", [x.item.id])
    failing = x.freeze()
    x.freeze(perspective="AS_KNOWN_THEN", record_cutoff_seq=proven["record_cutoff_seq"])
    again = x.freeze()  # compared with the FAILING result, not with the look-back
    ev = captured(client, o, coverage_from=NOVEMBER[0], coverage_to=NOVEMBER[1], validity_days="400")
    x.test("PASS", [ev.id], window=NOVEMBER)
    other = x.freeze(period_from=NOVEMBER[0], period_to=NOVEMBER[1])
    assert (failing["state"], again["state"], other["state"]) == ("FAILING", "FAILING", "PROVEN")
    with AdminSession() as db:
        events = db.execute(select(OutboxEvent).where(OutboxEvent.tenant_id == o.tenant,
                                                      OutboxEvent.event_type == "assurance.state_changed")).scalars().all()
        created = {e.aggregate_id: e.data["period"] for e in db.execute(select(OutboxEvent).where(
            OutboxEvent.tenant_id == o.tenant, OutboxEvent.event_type == "assurance.snapshot_created")).scalars()}
        assert [(e.aggregate_id, e.data) for e in events] == [(failing["snapshot_id"], {  # ZA-EVT-001 §30
            "obligation_lineage_id": failing["obligation_lineage_id"], "period": created[failing["snapshot_id"]],
            "prior_snapshot_id": proven["snapshot_id"], "new_snapshot_id": failing["snapshot_id"], "prior_state": "PROVEN",
            "new_state": "FAILING", "rollup_engine_version": failing["rollup_engine_version"],
            "reason_codes": failing["reason_codes"], "dependency_digest": failing["dependency_digest"]})]
        assert len(created) == 5  # every snapshot is still announced, look-backs included
