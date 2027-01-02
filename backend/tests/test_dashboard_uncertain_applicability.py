"""GET /dashboard: `by_entity[].uncertain_evaluations` reports UNCERTAIN applicability, the latest evaluation of each
subject and obligation definition, as `applicability_outcomes` does (ZA-STA-001 STA-REQ-031: "Executive percentages MUST
declare their denominator and MUST report UNCERTAIN applicability separately rather than silently excluding it").

Defect fixed: every UNCERTAIN evaluation ever recorded was counted, so a pair evaluated UNCERTAIN and since resolved still
counted, and a pair evaluated UNCERTAIN three times counted three times. Each subject and definition now counts once, when
its latest evaluation is UNCERTAIN.

"Latest" is the evaluation made with the newest knowledge, as engines/applicability.latest_evaluation selects it for the
determination, the fact-change impact and the rule-publication impact: the highest record cutoff, then the latest recorded
(record_seq, allocated to each evaluation from the cell's record sequence). An evaluation requested later at an earlier
record cutoff is history ("what did Assure know then?", TIM-REQ-006), never the current applicability; applicability_outcomes
now selects the latest the same way (it used the record sequence alone), so the two figures always agree.

Every scenario runs in a tenant of its own. Facts are written through the fact engine, which re-evaluates nothing, so the
only evaluations are the ones each test requests, in the order it requests them. Runs on SQLite and on PostgreSQL 17.

Provenance (ZA-STA-001 STA-REQ-028 "Current-state caches MUST reference the authoritative immutable evaluation/snapshot ID
and watermark"; §12 "carries its ID/watermark"; ZA-TIM-001 TIM-REQ-030 and §03/§16: the CURRENT perspective, echoing the
resolved valid point and watermark). The dashboard showed derived states (assurance state per obligation and per entity,
applicability outcomes, UNCERTAIN counts) with no reference to the snapshot or evaluation they came from, and picked a
lineage's latest snapshot on created_at alone (physical row order on a tie), unlike the obligation register and the
assurance engine (created_at, then snapshot ID). It now names, in `provenance`, exactly the records each figure used, with
their own temporal coordinates, and says its perspective in as_of; every existing field is unchanged.

Since then (H-A, tests/test_current_assurance.py) a snapshot that newer records have overtaken, or that is not intact,
gives no state: it is counted NOT_CURRENT and not_current_because says why. The state shown is that of the period containing
today (tests/test_current_period.py). The snapshots written here are of a period that does, are intact, and nothing newer
is recorded about their obligations, so each states the current assurance.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal

TAG = secrets.token_hex(4)
INSTR = f"DUA-{TAG.upper()}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
NOW = datetime.now(timezone.utc)
S: dict = {}
ENTITY_FIELDS = {"entity_id", "legal_name", "country", "home_cell_id", "denominator", "assurance_counts",
                 "uncertain_evaluations"}


# ------------------------------------------------------------------------------------------------ world
def _ast(t: str) -> dict:
    """ALL(established in the EU, credit institution): EU false decides it (DOES_NOT_APPLY), EU true with the entity type
    unknown is UNCERTAIN, both true is APPLIES."""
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


def _definition(name: str) -> str:
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"DUA_{TAG.upper()}_{name}", title=f"Dashboard obligation {name}",
                                 instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        return o.obligation_definition_id


def _publish(client, odef: str) -> None:
    t, p = secrets.token_hex(3), S["rv"]["provisions"][0]

    def m(sid):
        return {"source_mapping_id": sid, "requirement_version_id": S["rv"]["requirement_version_id"],
                "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
                "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": odef, "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": _vectors(),
        "valid_from": "2025-01-01", "change_class": "EXECUTABLE_OUTCOME",
        "source_mappings": [m(f"sm_{t}_root"), m(f"sm_{t}_eu"), m(f"sm_{t}_kind")]})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"dua-{secrets.token_hex(4)}", "changelog": "dua"})
    assert r.status_code == 200, r.text


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument
    S["client"] = client
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Dashboard Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Dashboard Act",
        "locator": f"OJ L {TAG}/dua", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"DUA-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code == 201, rv.text
    S["rv"] = rv.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    S["A"], S["B"] = _definition("A"), _definition("B")
    _publish(client, S["A"])
    _publish(client, S["B"])
    return True


# ------------------------------------------------------------------------------------------------ helpers
def _tenant(name: str) -> dict:
    """A tenant of its own with a CCO principal: its dashboard holds only what the test records."""
    from app.db import AdminSession
    from app.models import Tenant
    tenant, user = f"tenant-dua-{name}-{TAG}", f"dua-cco-{name}-{TAG}"
    with AdminSession() as db:
        db.add(Tenant(tenant_id=tenant, legal_name=f"{name} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=user, tenant_id=tenant, actor_type="HUMAN", display_name=f"{name} CCO", roles=["CCO"])
        db.commit()
    return {"tenant": tenant, "user": user}


def _subject(t: dict, name: str) -> tuple[str, str]:
    """A legal entity of the tenant and its LEGAL_ENTITY subject: (subject_id, entity_id)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid, eid = f"s-dua-{name}-{TAG}", f"e-dua-{name}-{TAG}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=t["tenant"], legal_name=f"{name} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=t["tenant"], entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    return sid, eid


def _fact(t: dict, sid: str, key: str, value, change_kind: str = "CREATE") -> None:
    """Record a fact over the last 40 days onwards through the fact engine (no re-evaluation is triggered)."""
    from app.db import AdminSession
    from app.engines.facts import assert_fact
    from app.models import FactDefinition, Subject
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == key)).scalars().one()
        assert_fact(db, tenant_id=t["tenant"], subject=db.get(Subject, sid), fd=fd, value=value,
                    valid_from=NOW - timedelta(days=40), valid_to=None, provenance_class="P3_CUSTOMER_ATTESTED",
                    source_ref=None, actor_id=t["user"], change_kind=change_kind,
                    reason=None if change_kind == "CREATE" else f"{change_kind.lower()} in test")
        db.commit()


def _evaluate(t: dict, sid: str, odef: str, expected: str, cutoff: int | None = None) -> dict:
    """Request (and record) an evaluation of `sid` against `odef` for now, at `cutoff` (default: current knowledge)."""
    body = {"subject_id": sid, "obligation_definition_id": odef, "effective_at": NOW.isoformat()}
    if cutoff is not None:
        body["record_cutoff_seq"] = cutoff
    r = S["client"].post("/api/applicability/evaluations", headers=H(t["user"]), json=body)
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == expected, r.json()["outcome"]
    return r.json()


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _dashboard(t: dict) -> tuple[dict, dict]:
    """(entity_id -> uncertain_evaluations, applicability_outcomes) from the tenant's dashboard. Both figures rest on the
    same latest evaluations, so the entities' UNCERTAIN counts always add up to the UNCERTAIN outcomes (every subject
    here belongs to one of the tenant's legal entities); the response fields are unchanged."""
    r = S["client"].get("/api/dashboard", headers=H(t["user"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert all(set(e) == ENTITY_FIELDS for e in body["by_entity"]), body["by_entity"]
    assert set(body["applicability_outcomes"]) == {"APPLIES", "DOES_NOT_APPLY", "UNCERTAIN"}
    per_entity = {e["entity_id"]: e["uncertain_evaluations"] for e in body["by_entity"]}
    outcomes = body["applicability_outcomes"]
    assert sum(per_entity.values()) == outcomes["UNCERTAIN"], (per_entity, outcomes)
    return per_entity, outcomes


def _outcomes(applies=0, does_not_apply=0, uncertain=0) -> dict:
    return {"APPLIES": applies, "DOES_NOT_APPLY": does_not_apply, "UNCERTAIN": uncertain}


# ------------------------------------------------------------------------------------------------ the defect
def test_an_uncertain_evaluation_since_resolved_is_not_counted(client, world):
    """Each pair was UNCERTAIN, then evaluated again with an outcome (APPLIES once the entity type is recorded,
    DOES_NOT_APPLY once EU is corrected to false): neither counts. The old count was 1 for each entity."""
    t = _tenant("resolved")
    x, ex = _subject(t, "res-x")
    y, ey = _subject(t, "res-y")
    for sid in (x, y):
        _fact(t, sid, EU, True)
        _evaluate(t, sid, S["A"], "UNCERTAIN")
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    _evaluate(t, x, S["A"], "APPLIES")
    _fact(t, y, EU, False, change_kind="CORRECTION")
    _evaluate(t, y, S["A"], "DOES_NOT_APPLY")
    assert _dashboard(t) == ({ex: 0, ey: 0}, _outcomes(applies=1, does_not_apply=1))


def test_a_pair_whose_latest_evaluation_is_uncertain_is_counted(client, world):
    """APPLIES first; the entity type is then withdrawn and the next evaluation is UNCERTAIN: the pair counts once."""
    t = _tenant("became")
    x, ex = _subject(t, "bec-x")
    _fact(t, x, EU, True)
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    _evaluate(t, x, S["A"], "APPLIES")
    _fact(t, x, KIND, None, change_kind="WITHDRAWAL")
    _evaluate(t, x, S["A"], "UNCERTAIN")
    assert _dashboard(t) == ({ex: 1}, _outcomes(uncertain=1))


def test_repeated_uncertain_evaluations_of_one_pair_count_once(client, world):
    """Three UNCERTAIN evaluations of the same subject and definition (three records): one UNCERTAIN pair. The old count
    was 3."""
    t = _tenant("repeat")
    x, ex = _subject(t, "rep-x")
    _fact(t, x, EU, True)
    ids = {_evaluate(t, x, S["A"], "UNCERTAIN")["evaluation_id"] for _ in range(3)}
    assert len(ids) == 3  # three evaluations were recorded, not one collapsed by its evaluation key
    assert _dashboard(t) == ({ex: 1}, _outcomes(uncertain=1))


# ------------------------------------------------------------------------------------------------ independence
def test_each_definition_of_a_subject_is_counted_on_its_own(client, world):
    """One subject, two definitions: both UNCERTAIN count 2 for the entity; once definition A is evaluated APPLIES only
    B counts; once B is too, nothing does."""
    t = _tenant("defs")
    x, ex = _subject(t, "defs-x")
    _fact(t, x, EU, True)
    _evaluate(t, x, S["A"], "UNCERTAIN")
    _evaluate(t, x, S["B"], "UNCERTAIN")
    assert _dashboard(t) == ({ex: 2}, _outcomes(uncertain=2))
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    _evaluate(t, x, S["A"], "APPLIES")
    assert _dashboard(t) == ({ex: 1}, _outcomes(applies=1, uncertain=1))
    _evaluate(t, x, S["B"], "APPLIES")
    assert _dashboard(t) == ({ex: 0}, _outcomes(applies=2))


def test_each_subject_is_counted_on_its_own(client, world):
    """Two subjects: X's latest evaluation is UNCERTAIN, Y's was UNCERTAIN and is now DOES_NOT_APPLY. Only X counts."""
    t = _tenant("subjects")
    x, ex = _subject(t, "subj-x")
    y, ey = _subject(t, "subj-y")
    for sid in (x, y):
        _fact(t, sid, EU, True)
        _evaluate(t, sid, S["A"], "UNCERTAIN")
    _fact(t, y, EU, False, change_kind="CORRECTION")
    _evaluate(t, y, S["A"], "DOES_NOT_APPLY")
    assert _dashboard(t) == ({ex: 1, ey: 0}, _outcomes(does_not_apply=1, uncertain=1))


def test_another_tenants_evaluations_never_count(client, world):
    """Tenant A's pair was UNCERTAIN and now APPLIES; tenant B's pair is UNCERTAIN (twice), for the same definition.
    Each dashboard counts its own tenant's latest evaluations only and lists only its own entities."""
    a, b = _tenant("iso-a"), _tenant("iso-b")
    xa, ea = _subject(a, "iso-xa")
    xb, eb = _subject(b, "iso-xb")
    _fact(a, xa, EU, True)
    _evaluate(a, xa, S["A"], "UNCERTAIN")
    _fact(b, xb, EU, True)
    _evaluate(b, xb, S["A"], "UNCERTAIN")
    _evaluate(b, xb, S["A"], "UNCERTAIN")
    _fact(a, xa, KIND, "CREDIT_INSTITUTION")
    _evaluate(a, xa, S["A"], "APPLIES")
    assert _dashboard(a) == ({ea: 0}, _outcomes(applies=1))
    assert _dashboard(b) == ({eb: 1}, _outcomes(uncertain=1))
    r = S["client"].post("/api/applicability/evaluations", headers=H(a["user"]), json={
        "subject_id": xb, "obligation_definition_id": S["A"], "effective_at": NOW.isoformat()})
    assert r.status_code == 404  # nor can A evaluate B's subject
    assert _dashboard(b) == ({eb: 1}, _outcomes(uncertain=1))


def test_no_evaluation_history_counts_zero(client, world):
    """A legal entity that was never evaluated: 0, and no applicability outcomes."""
    t = _tenant("empty")
    _, ex = _subject(t, "empty-x")
    assert _dashboard(t) == ({ex: 0}, _outcomes())


# ------------------------------------------------------------------------------------------------ newest knowledge
def test_the_latest_evaluation_is_the_newest_knowledge_not_the_last_recorded(client, world):
    """An evaluation requested after the current one, at an earlier record cutoff ("what did Assure know then?"), is
    history, not the current applicability (engines/applicability.latest_evaluation, TIM-REQ-006). X: APPLIES with current
    knowledge, then UNCERTAIN as known before the entity type was recorded: not counted. Y: UNCERTAIN with current knowledge
    (the type withdrawn), then APPLIES as known before the withdrawal: counted. Both figures say so; with the record
    sequence alone, both would have taken the historical answer instead."""
    t = _tenant("knowledge")
    x, ex = _subject(t, "kn-x")
    y, ey = _subject(t, "kn-y")
    _fact(t, x, EU, True)
    before_type = _seq()
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    _evaluate(t, x, S["A"], "APPLIES")
    then_x = _evaluate(t, x, S["A"], "UNCERTAIN", cutoff=before_type)
    _fact(t, y, EU, True)
    _fact(t, y, KIND, "CREDIT_INSTITUTION")
    before_withdrawal = _seq()
    _fact(t, y, KIND, None, change_kind="WITHDRAWAL")
    _evaluate(t, y, S["A"], "UNCERTAIN")
    then_y = _evaluate(t, y, S["A"], "APPLIES", cutoff=before_withdrawal)
    assert (then_x["record_cutoff_seq"], then_y["record_cutoff_seq"]) == (before_type, before_withdrawal)
    assert _dashboard(t) == ({ex: 0, ey: 1}, _outcomes(applies=1, uncertain=1))


def _engine_view(t: dict, entities: dict[str, str]) -> tuple[dict, dict]:
    """What engines/applicability.latest_evaluation says for every subject (subject_id -> entity_id) and both
    definitions, in the shape _dashboard returns."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    want_entity, want_outcomes = dict.fromkeys(entities.values(), 0), _outcomes()
    with AdminSession() as db:
        for sid, eid in entities.items():
            for odef in (S["A"], S["B"]):
                ev = appl.latest_evaluation(db, t["tenant"], sid, odef)
                if ev is not None:
                    want_outcomes[ev.outcome] += 1
                    want_entity[eid] += ev.outcome == "UNCERTAIN"
    return want_entity, want_outcomes


def test_both_figures_count_what_the_engine_calls_the_latest_evaluation(client, world):
    """A mixed tenant (three subjects, two definitions, histories with resolved, repeated and as-known-then evaluations):
    uncertain_evaluations per entity and applicability_outcomes are exactly what engines/applicability.latest_evaluation
    returns for each evaluated subject and definition."""
    t = _tenant("oracle")
    (x, ex), (y, ey), (z, ez) = _subject(t, "or-x"), _subject(t, "or-y"), _subject(t, "or-z")
    for sid in (x, y, z):
        _fact(t, sid, EU, True)
        _evaluate(t, sid, S["A"], "UNCERTAIN")
    early = _seq()
    _evaluate(t, x, S["B"], "UNCERTAIN")
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    _evaluate(t, x, S["A"], "APPLIES")
    _evaluate(t, x, S["A"], "UNCERTAIN", cutoff=early)  # history
    _fact(t, y, EU, False, change_kind="CORRECTION")
    _evaluate(t, y, S["B"], "DOES_NOT_APPLY")
    _evaluate(t, z, S["A"], "UNCERTAIN")
    _evaluate(t, z, S["B"], "UNCERTAIN")
    want = _engine_view(t, {x: ex, y: ey, z: ez})
    assert want == ({ex: 1, ey: 1, ez: 2}, _outcomes(applies=1, does_not_apply=1, uncertain=4))  # x: B; y: A; z: A, B
    assert _dashboard(t) == want


def test_two_evaluations_at_one_record_cutoff_are_ordered_as_the_engine_orders_them(client, world):
    """Two evaluations of a pair can share a record cutoff when they are for different instants (the facts start 40 days
    ago, so 100 days ago the pair is UNCERTAIN and today it APPLIES). latest_evaluation then takes the one recorded last
    (record_seq); the dashboard follows the engine, in both recording orders, whatever that order means for valid time
    (which this test leaves to the engine)."""
    t = _tenant("cutoff")
    x, ex = _subject(t, "cut-x")
    y, ey = _subject(t, "cut-y")
    for sid in (x, y):
        _fact(t, sid, EU, True)
        _fact(t, sid, KIND, "CREDIT_INSTITUTION")
    cutoff, earlier = _seq(), (NOW - timedelta(days=100)).isoformat()

    def at(sid, effective_at, expected):
        r = S["client"].post("/api/applicability/evaluations", headers=H(t["user"]), json={
            "subject_id": sid, "obligation_definition_id": S["A"], "effective_at": effective_at,
            "record_cutoff_seq": cutoff})
        assert r.status_code == 200 and r.json()["outcome"] == expected, r.text
        assert r.json()["record_cutoff_seq"] == cutoff
    at(x, earlier, "UNCERTAIN")
    at(x, NOW.isoformat(), "APPLIES")
    at(y, NOW.isoformat(), "APPLIES")
    at(y, earlier, "UNCERTAIN")
    want = _engine_view(t, {x: ex, y: ey})
    assert _dashboard(t) == want


# ------------------------------------------------------------------------------------------------ provenance
TOP_LEVEL = {"as_of", "denominator_rule", "assurance_totals", "by_entity", "determinations", "open_fact_requests",
             "obligation_occurrences", "evidence_conditions", "ledger", "open_issues", "connectors",
             "evidence_by_coverage_month", "test_runs_by_month", "applicability_outcomes", "obligations",
             "recent_events", "language_note"}  # the response before provenance was added
OBLIGATION_FIELDS = {"lineage_id", "title", "key", "subject", "lifecycle", "status", "state", "period", "period_split_pct",
                     "not_current_because"}


def _body(t: dict, actor: str | None = None) -> dict:
    r = S["client"].get("/api/dashboard", headers=H(actor or t["user"]))
    assert r.status_code == 200, r.text
    return r.json()


def _instant(v) -> datetime:
    """A serialised instant as an aware UTC datetime (SQLite returns naive UTC values)."""
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def _obligation(t: dict, sid: str, eid: str, lifecycle: str = "ADOPTED") -> tuple[str, str]:
    """A current obligation of definition A for the subject (written directly; the dashboard reads current revisions)."""
    from app.db import AdminSession
    from app.models import ObligationInstance
    seq = _seq()
    with AdminSession() as db:
        o = ObligationInstance(lineage_id=f"lin-{secrets.token_hex(8)}", tenant_id=t["tenant"], entity_id=eid,
                               subject_id=sid, obligation_definition_id=S["A"], determination_revision_id="det-probe",
                               attestation_id="att-probe", lifecycle=lifecycle, valid_from=NOW - timedelta(days=400),
                               record_from_seq=seq)
        db.add(o)
        db.commit()
        return o.lineage_id, o.revision_id


def _snapshot(t: dict, eid: str, obligation: tuple[str, str], *, snapshot_id: str, state: str, created_at: datetime,
              cutoff: int, perspective: str = "RECONSTRUCTED_NOW", days: int = 90) -> dict:
    """A frozen assurance snapshot of the obligation, written directly (the engine's columns and hashes, no segments)."""
    from app import codes
    from app.db import AdminSession
    from app.engines.assurance import _snapshot_hash
    from app.models import AssuranceSnapshot
    from app.platform import digest
    period = (NOW - timedelta(days=days), NOW + timedelta(days=2))  # it contains today
    with AdminSession() as db:
        db.add(AssuranceSnapshot(snapshot_id=snapshot_id, tenant_id=t["tenant"], entity_id=eid,
                                 obligation_lineage_id=obligation[0], obligation_revision_id=obligation[1],
                                 period_from=period[0], period_to=period[1], record_cutoff_seq=cutoff,
                                 perspective=perspective, expression_version_id="expr-probe",
                                 rollup_engine_version=codes.ROLLUP_ENGINE_VERSION, state=state, segments=[],
                                 dependency_manifest={}, dependency_digest=digest({}),
                                 snapshot_hash=_snapshot_hash(state, [], digest({}), *period, cutoff),
                                 created_by=t["user"], created_at=created_at))
        db.commit()
    return {"snapshot_id": snapshot_id, "state": state, "record_cutoff_seq": cutoff, "perspective": perspective,
            "period": period, "created_at": created_at}


def _assurance(body: dict) -> dict:
    return {a["obligation_lineage_id"]: a for a in body["provenance"]["assurance_states"]}


def test_snapshot_derived_states_name_the_snapshot_they_show(client, world):
    """Each current obligation's displayed state, period and per-entity count come from its latest snapshot, and the
    provenance names that snapshot with its ID, record cutoff, perspective, valid period and creation time: not the
    older one, and none at all (null, counted NO_SNAPSHOT) for an obligation that has no snapshot. A closed obligation is
    listed with its own snapshot but is not in the ADOPTED counts."""
    t = _tenant("prov-snap")
    x, ex = _subject(t, "pv-snap-x")
    older_at, newer_at = NOW - timedelta(days=2), NOW - timedelta(days=1)
    with_two, without, closed = _obligation(t, x, ex), _obligation(t, x, ex), _obligation(t, x, ex, "CLOSED")
    _snapshot(t, ex, with_two, snapshot_id=f"snap-{secrets.token_hex(6)}", state="FAILING", created_at=older_at,
              cutoff=_seq())
    used = _snapshot(t, ex, with_two, snapshot_id=f"snap-{secrets.token_hex(6)}", state="PROVEN", created_at=newer_at,
                     cutoff=_seq(), perspective="CURRENT")
    for_closed = _snapshot(t, ex, closed, snapshot_id=f"snap-{secrets.token_hex(6)}", state="NOT_PROVEN",
                           created_at=newer_at, cutoff=_seq())
    body = _body(t)
    prov = _assurance(body)
    assert set(prov) == {with_two[0], without[0], closed[0]}
    shown = prov[with_two[0]]
    assert (shown["state"], shown["lifecycle"], shown["entity_id"]) == ("PROVEN", "ADOPTED", ex)
    snap = shown["snapshot"]
    assert (snap["snapshot_id"], snap["record_cutoff_seq"], snap["perspective"]) == (
        used["snapshot_id"], used["record_cutoff_seq"], "CURRENT")
    assert (_instant(snap["period_from"]), _instant(snap["period_to"]), _instant(snap["created_at"])) == (
        _instant(used["period"][0]), _instant(used["period"][1]), _instant(newer_at))
    assert set(snap) == {"snapshot_id", "record_cutoff_seq", "perspective", "period_from", "period_to", "created_at"}
    assert (prov[without[0]]["state"], prov[without[0]]["snapshot"]) == (None, None)
    assert prov[closed[0]]["snapshot"]["snapshot_id"] == for_closed["snapshot_id"]
    # Consistent with the figures shown: the obligation list and the ADOPTED counts are these snapshots' states.
    listed = {o["lineage_id"]: o for o in body["obligations"]}
    for lineage, p in prov.items():
        assert listed[lineage]["state"] == p["state"]
        assert listed[lineage]["period"] == (None if p["snapshot"] is None else
                                             [p["snapshot"]["period_from"], p["snapshot"]["period_to"]])
    [entity] = [e for e in body["by_entity"] if e["entity_id"] == ex]
    assert entity["denominator"] == 2
    assert entity["assurance_counts"] == {"PROVEN": 1, "NOT_PROVEN": 0, "FAILING": 0, "REQUIRES_REVIEW": 0,
                                          "NOT_CURRENT": 0, "NO_SNAPSHOT": 1, "PERIOD_AMBIGUOUS": 0}


def test_snapshots_created_at_one_instant_follow_the_registers_order(client, world):
    """Two snapshots of one lineage created at the same instant: the one with the greater snapshot ID is the latest, as
    the obligation register and the assurance engine order them (created_at, then snapshot ID, both descending). The
    dashboard chose by physical row order before. Its state, provenance and the register agree."""
    t = _tenant("prov-tie")
    x, ex = _subject(t, "pv-tie-x")
    obligation = _obligation(t, x, ex)
    base, at = secrets.token_hex(6), NOW - timedelta(hours=3)
    _snapshot(t, ex, obligation, snapshot_id=f"snap-{base}-a", state="FAILING", created_at=at, cutoff=_seq())
    _snapshot(t, ex, obligation, snapshot_id=f"snap-{base}-b", state="PROVEN", created_at=at, cutoff=_seq())
    body = _body(t)
    shown = _assurance(body)[obligation[0]]
    assert (shown["state"], shown["snapshot"]["snapshot_id"]) == ("PROVEN", f"snap-{base}-b")
    register = S["client"].get("/api/obligations", headers=H(t["user"]))
    assert register.status_code == 200, register.text
    [row] = [o for o in register.json() if o["lineage_id"] == obligation[0]]
    assert row["latest_snapshot"]["snapshot_id"] == f"snap-{base}-b"


def test_evaluation_derived_states_name_the_evaluations_they_count(client, world):
    """applicability_outcomes and the per-entity UNCERTAIN counts are counted from the latest evaluation of each subject
    and definition; the provenance lists exactly those evaluations (not the older ones) with their ID, outcome, effective
    instant, record cutoff and record_seq, and the figures recount from it."""
    t = _tenant("prov-eval")
    x, ex = _subject(t, "pv-ev-x")
    y, ey = _subject(t, "pv-ev-y")
    for sid in (x, y):
        _fact(t, sid, EU, True)
    old_x = _evaluate(t, x, S["A"], "UNCERTAIN")
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    new_x = _evaluate(t, x, S["A"], "APPLIES")
    new_y = _evaluate(t, y, S["A"], "UNCERTAIN")
    y_b = _evaluate(t, y, S["B"], "UNCERTAIN")
    body = _body(t)
    prov = body["provenance"]["applicability_outcomes"]
    assert [p["evaluation_id"] for p in prov] == [e["evaluation_id"] for e in sorted(
        (new_x, new_y, y_b), key=lambda e: (e["subject_id"], e["obligation_definition_id"]))]
    assert old_x["evaluation_id"] not in {p["evaluation_id"] for p in prov}
    for p in prov:
        source = next(e for e in (new_x, new_y, y_b) if e["evaluation_id"] == p["evaluation_id"])
        assert (p["subject_id"], p["obligation_definition_id"], p["outcome"], p["record_cutoff_seq"], p["record_seq"]) == (
            source["subject_id"], source["obligation_definition_id"], source["outcome"], source["record_cutoff_seq"],
            source["record_seq"])
        assert _instant(p["effective_at"]) == _instant(source["effective_at"])
        assert p["entity_id"] == {x: ex, y: ey}[p["subject_id"]]
    counted = {o: sum(p["outcome"] == o for p in prov) for o in ("APPLIES", "DOES_NOT_APPLY", "UNCERTAIN")}
    assert body["applicability_outcomes"] == counted
    assert {e["entity_id"]: e["uncertain_evaluations"] for e in body["by_entity"]} == {
        eid: sum(p["outcome"] == "UNCERTAIN" and p["entity_id"] == eid for p in prov) for eid in (ex, ey)}


def test_a_newer_record_that_was_not_used_is_never_referenced(client, world):
    """An evaluation requested after the current one at an earlier record cutoff is the newest record of the pair but
    not its current applicability (newest knowledge first): the provenance names the evaluation actually counted, whose
    record_seq is the older one, never the newest record."""
    t = _tenant("prov-newer")
    x, _ = _subject(t, "pv-new-x")
    _fact(t, x, EU, True)
    before_type = _seq()
    _fact(t, x, KIND, "CREDIT_INSTITUTION")
    used = _evaluate(t, x, S["A"], "APPLIES")
    newer = _evaluate(t, x, S["A"], "UNCERTAIN", cutoff=before_type)
    assert newer["record_seq"] > used["record_seq"] and newer["record_cutoff_seq"] < used["record_cutoff_seq"]
    [p] = _body(t)["provenance"]["applicability_outcomes"]
    assert (p["evaluation_id"], p["outcome"], p["record_seq"], p["record_cutoff_seq"]) == (
        used["evaluation_id"], "APPLIES", used["record_seq"], used["record_cutoff_seq"])


def test_an_evaluation_for_another_valid_time_is_shown_with_its_own_valid_time(client, world):
    """Selection is the engine's, unchanged: at one record cutoff the later-recorded evaluation is the latest whatever
    instant it is for. Such an evaluation (here one for 100 days ago, and one for 30 days ahead) is no longer presented
    as if it were for now: its effective_at is in the provenance, next to the dashboard's own CURRENT perspective and
    valid_at, so a reader sees the evaluation is not for the present instant."""
    t = _tenant("prov-valid")
    x, _ = _subject(t, "pv-vt-x")
    y, _ = _subject(t, "pv-vt-y")
    for sid in (x, y):
        _fact(t, sid, EU, True)
        _fact(t, sid, KIND, "CREDIT_INSTITUTION")
    cutoff = _seq()
    past, future = NOW - timedelta(days=100), NOW + timedelta(days=30)

    def at(sid, when, expected):
        r = S["client"].post("/api/applicability/evaluations", headers=H(t["user"]), json={
            "subject_id": sid, "obligation_definition_id": S["A"], "effective_at": when.isoformat(),
            "record_cutoff_seq": cutoff})
        assert r.status_code == 200 and r.json()["outcome"] == expected, r.text
        return r.json()
    at(x, NOW, "APPLIES")
    historical = at(x, past, "UNCERTAIN")  # facts start 40 days ago
    at(y, NOW, "APPLIES")
    ahead = at(y, future, "APPLIES")
    body = _body(t)
    assert body["as_of"]["perspective"] == "CURRENT"
    prov = {p["subject_id"]: p for p in body["provenance"]["applicability_outcomes"]}
    assert (prov[x]["evaluation_id"], _instant(prov[x]["effective_at"])) == (historical["evaluation_id"], _instant(past))
    assert (prov[y]["evaluation_id"], _instant(prov[y]["effective_at"])) == (ahead["evaluation_id"], _instant(future))
    assert all(_instant(p["effective_at"]) != _instant(body["as_of"]["valid_at"]) for p in prov.values())


def test_existing_fields_are_unchanged_and_provenance_is_only_added(client, world):
    """Compatibility: every field the dashboard returned is still there, with the same shape; as_of keeps its watermark
    and valid_at and adds the perspective; the only new top-level key is provenance."""
    t = _tenant("prov-compat")
    x, ex = _subject(t, "pv-cmp-x")
    _fact(t, x, EU, True)
    _evaluate(t, x, S["A"], "UNCERTAIN")
    _obligation(t, x, ex)
    body = _body(t)
    assert set(body) == TOP_LEVEL | {"provenance"}
    assert set(body["as_of"]) == {"cell_id", "record_seq", "recorded_at", "valid_at", "perspective"}
    assert all(set(e) == ENTITY_FIELDS for e in body["by_entity"])
    assert all(set(o) == OBLIGATION_FIELDS for o in body["obligations"])
    assert set(body["provenance"]) == {"assurance_states", "applicability_outcomes"}
    assert _dashboard(t) == ({ex: 1}, _outcomes(uncertain=1))  # the figures themselves are as before


def test_missing_provenance_is_empty_or_null_never_invented(client, world):
    """No evaluation and no obligation: both lists are empty. An obligation without a snapshot: snapshot null, state null.
    No value a record does not hold is shown (a snapshot reference carries no recorded_at, which the snapshot does not
    store)."""
    t = _tenant("prov-empty")
    assert _body(t)["provenance"] == {"assurance_states": [], "applicability_outcomes": []}
    x, ex = _subject(t, "pv-emp-x")
    obligation = _obligation(t, x, ex)
    assert _body(t)["provenance"]["assurance_states"] == [{"obligation_lineage_id": obligation[0], "entity_id": ex,
                                                           "lifecycle": "ADOPTED", "status": "NO_SNAPSHOT", "state": None,
                                                           "not_current_because": None, "snapshot": None}]


def test_provenance_never_crosses_organisations(client, world):
    """Another organisation's dashboard names none of this organisation's evaluations, snapshots or obligations, and
    knowing an ID gives no access (404); the dashboard still requires a reader of the organisation's records (401
    without a session, 403 for content staff)."""
    a, b = _tenant("prov-iso-a"), _tenant("prov-iso-b")
    xa, ea = _subject(a, "pv-iso-xa")
    _fact(a, xa, EU, True)
    ev = _evaluate(a, xa, S["A"], "UNCERTAIN")
    obligation = _obligation(a, xa, ea)
    snap = _snapshot(a, ea, obligation, snapshot_id=f"snap-{secrets.token_hex(6)}", state="PROVEN",
                     created_at=NOW - timedelta(hours=1), cutoff=_seq())
    mine = json.dumps(_body(a)["provenance"])
    assert ev["evaluation_id"] in mine and snap["snapshot_id"] in mine and obligation[0] in mine
    theirs = json.dumps(_body(b))
    for secret in (ev["evaluation_id"], snap["snapshot_id"], obligation[0], obligation[1], xa, ea):
        assert secret not in theirs, secret
    assert S["client"].get(f"/api/applicability/evaluations/{ev['evaluation_id']}", headers=H(b["user"])).status_code == 404
    assert S["client"].get("/api/dashboard").status_code == 401
    assert S["client"].get("/api/dashboard", headers=H(AUTHOR)).status_code == 403
