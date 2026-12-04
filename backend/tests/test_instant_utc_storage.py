"""Operational instants are stored as the UTC instants they name, whatever offset a request spells them in.

Controlling text:
  * ZA-TIM-001 v1.0 §02: "Timezone: All OPERATIONAL_INSTANT_RANGE values are normalized to UTC; source timezone/offset
    may be retained as provenance"; "Half-open intervals: All ranges use [start, end)"; "Empty range: Prohibited for
    authoritative assertions" (TIM-REQ-002).
  * ZA-DAT-001 v1.0 §02: "`timestamptz` for instants; never timezone-less timestamp for authoritative events".
  * ZA-API-001 v1.0 §03: "Canonical timestamps: RFC 3339/ISO 8601 UTC instants with `Z`".

Defect fixed (TASK-032): eight core write paths stored a request's instants exactly as parsed. PostgreSQL timestamptz
normalises them; the SQLite runtime keeps the wall time and drops the offset, so 12:00Z sent as 17:30+05:30 was stored
as 17:30 and read back as 17:30Z. The create response (12:00Z) and every later read disagreed, lists ordered by these
columns came back misordered, a fulfilment made exactly at its due time was marked late, and an idempotent retry
answered other instants than the first response. Each path now converts to UTC before it stores (app.platform.
ensure_utc, the reading every range check already used): POST /exceptions (and the events its decisions copy),
/compensations (and the expression version its approval writes), /risk-acceptances, /controls, /test-runs,
/obligations/{lineage}/expression-versions, /obligations/{lineage}/occurrences and /occurrences/{id}/fulfil. The range
checks already compared UTC instants; their refusals of an empty range spelled in two offsets are pinned here too.

Not decided here (owner: ZA-API-001, API/Platform Engineering Lead): whether an instant without an offset is refused or,
as every check reads it today, taken as UTC. No test below sends one. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, ENT = f"tenant-ius-{TAG}", f"entity-ius-{TAG}"
SUBJECT = f"s-{ENT}"
OWNER, CCO, RISK = f"ius-owner-{TAG}", f"ius-cco-{TAG}", f"ius-risk-{TAG}"
KEY, OTHER_KEY = "C_ICT_INCIDENT_PROCESS", "C_DEVICE_ATTESTATION"  # seeded catalogue control definitions
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
A = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
B = A + timedelta(days=30)
US = timedelta(microseconds=1)
UTC, IST, PST = timezone.utc, timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))
AST = {"node_type": "ALL", "node_id": "root", "rationale": "incident process",
       "children": [{"node_type": "CONTROL", "node_id": "leaf", "control_key": KEY, "rationale": "incident process"}]}
W: dict = {}


@pytest.fixture(scope="module")
def world(client):
    """One organisation: a legal entity, its control owner, a CCO and a risk approver, an evidence artifact of the
    entity, an adopted obligation, an obligation with a released expression and a control with one test."""
    from app.db import CELL_ID, AdminSession
    from app.engines import evidence as evd
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=ENT, tenant_id=TA, legal_name=f"{ENT} AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=SUBJECT))
        db.add(Subject(subject_id=SUBJECT, tenant_id=TA, entity_id=ENT, subject_type="LEGAL_ENTITY", display_name=ENT))
        for aid, role in ((OWNER, "CONTROL_OWNER"), (CCO, "CCO"), (RISK, "RISK_APPROVER")):
            add_principal(db, actor_id=aid, tenant_id=TA, actor_type="HUMAN", display_name=aid, roles=[role])
        db.commit()
    with AdminSession() as db:
        art = evd.capture_evidence(db, tenant_id=TA, entity_id=ENT, content=secrets.token_bytes(16), title="ius proof",
                                   content_type="application/octet-stream", origin_class="SYSTEM_DIRECT",
                                   acquisition_method="API", provenance_class="P1_SYSTEM_DIRECT", coverage_from=T0,
                                   coverage_to=A, valid_until=B + timedelta(days=365), actor_id=OWNER,
                                   source_system="ius")
        W["EVIDENCE"] = art.evidence_id
        db.commit()
    W["OBLIGATION"] = _obligation()
    W["EXPRESSED"] = _expressed_obligation(client)
    r = _post_control(client, _subject(), _z(T0))
    assert r.status_code == 200, r.text
    W["TEST_DEFINITION"] = _test_definition_of(r.json()["control_implementation_id"])
    return True


# ---------------------------------------------------------------------------------------------------------- helpers
def _spell(instant: datetime, tz) -> str:
    """The instant written at another UTC offset (RFC 3339); UTC itself is written with Z."""
    return instant.astimezone(tz).isoformat().replace("+00:00", "Z")


def _z(instant: datetime) -> str:
    return _spell(instant, UTC)


def _instant(v) -> datetime:
    """A response string or a stored value as a UTC instant. A stored value is naive on SQLite (its wall time is the
    stored UTC instant, as app.platform.ensure_utc reads it), never local time."""
    from app.platform import ensure_utc
    return ensure_utc(v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00")))


def _rows(model, **where) -> list:
    from app.db import AdminSession
    with AdminSession() as db:
        q = select(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return db.execute(q).scalars().all()


def _obs(sources: dict, **fields: str) -> dict:
    """{"<source>.<field>": (value, "start" | "end")} for each source: a response or list item (a dict) or a stored row."""
    return {f"{name}.{f}": (src[f] if isinstance(src, dict) else getattr(src, f), which)
            for name, src in sources.items() for f, which in fields.items()}


def _check(obs: dict, start: datetime, end: datetime) -> None:
    got = {k: _instant(v) for k, (v, _) in obs.items()}
    assert got == {k: start if which == "start" else end for k, (_, which) in obs.items()}


def _obligation() -> str:
    """A new adopted obligation (one current revision) of the seeded DORA definition for the entity."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, new_id
    from app.platform import next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=SUBJECT,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="ius", attestation_id="ius", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _expressed_obligation(client) -> str:
    """A new obligation whose released expression names KEY as a CONTROL leaf (what a compensation compensates)."""
    lineage = _obligation()
    r = _post_expression(client, lineage, _z(T0), None)
    assert r.status_code == 201, r.text
    return lineage


def _subject() -> str:
    """A new subject of the entity: one implementation per control definition and subject (INV-08)."""
    from app.db import AdminSession
    from app.models import Subject, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=ENT, subject_type="AI_ASSET", display_name="ius asset"))
        db.commit()
    return sid


def _test_definition_of(control_implementation_id: str) -> str:
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == control_implementation_id)).scalar_one()
        return db.execute(select(TestDefinition.test_definition_id).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalar_one()


# ---------------------------------------------------------------------------------------------------------- requests
def _post_exception(client, start, end):
    return client.post("/api/exceptions", headers=H(OWNER), json={
        "target_type": "OBLIGATION", "target_id": W["OBLIGATION"], "reason": "Maintenance window",
        "valid_from": start, "valid_to": end})


def _post_compensation(client, start, end, lineage=None):
    return client.post("/api/compensations", headers=H(OWNER), json={
        "obligation_lineage_id": lineage or W["EXPRESSED"], "primary_control_key": KEY,
        "compensating_control_keys": [OTHER_KEY],
        "equivalence_rationale": "Device attestation gives equivalent incident detection assurance.",
        "valid_from": start, "valid_to": end})


def _post_risk(client, start, end):
    return client.post("/api/risk-acceptances", headers=H(CCO), json={
        "scope_ref": f"ius-{TAG}", "residual_risk_statement": "Residual incident detection risk accepted.",
        "valid_from": start, "valid_to": end})


def _post_control(client, subject, start):
    return client.post("/api/controls", headers=H(OWNER), json={
        "control_key": KEY, "subject_id": subject, "method": "ius", "valid_from": start, "tests": [{"name": "required"}]})


def _post_test_run(client, start, end, *, test_definition=None, occurred_at=None, key=None):
    headers = {**H(OWNER), **({"Idempotency-Key": key} if key else {})}
    return client.post("/api/test-runs", headers=headers, json={
        "test_definition_id": test_definition or W["TEST_DEFINITION"], "occurred_at": occurred_at or end,
        "window_from": start, "window_to": end, "result": "PASS", "source_system": "ius", "evidence_ids": []})


def _post_expression(client, lineage, start, end):
    return client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(CCO), json={
        "ast": AST, "valid_from": start, "valid_to": end, "rationale": "UTC storage"})


def _post_occurrence(client, start, end):
    return client.post(f"/api/obligations/{W['OBLIGATION']}/occurrences", headers=H(OWNER),
                       json={"window_from": start, "due_at": end})


# ---------------------------------------------------------------------------------------------------------- write paths
# Each writes once with the instants as spelled and returns what was stored and what every read answers.
def _exception(client, start, end):
    """Requested, then approved: both events copy the stored range."""
    from app.models import ExceptionEvent, ExceptionRecord
    r = _post_exception(client, start, end)
    assert r.status_code == 200, r.text
    xid = r.json()["exception_id"]
    d = client.post(f"/api/exceptions/{xid}/decide", headers=H(CCO), json={"decision": "APPROVE", "reason": "agreed"})
    assert d.status_code == 200, d.text
    (x,) = _rows(ExceptionRecord, exception_id=xid)
    stored_events = {e.event_type: e for e in _rows(ExceptionEvent, exception_id=xid)}
    (listed,) = [e for e in client.get("/api/exceptions", headers=H(OWNER)).json() if e["exception_id"] == xid]
    events = {e["event_type"]: e for e in client.get(f"/api/exceptions/{xid}/events", headers=H(OWNER)).json()}
    return _obs({"response": r.json(), "stored": x, "stored REQUESTED event": stored_events["REQUESTED"],
                 "stored APPROVED event": stored_events["APPROVED"], "listed": listed,
                 "listed APPROVED event": events["APPROVED"]}, valid_from="start", valid_to="end")


def _compensation(client, start, end):
    """Proposed, then approved: approval releases an expression version that starts when the compensation does."""
    from app.models import Compensation, SatisfactionExpressionVersion
    lineage = _expressed_obligation(client)  # its own: once approved, KEY is no longer a compensable leaf
    r = _post_compensation(client, start, end, lineage)
    assert r.status_code == 200, r.text
    cid = r.json()["compensation_id"]
    d = client.post(f"/api/compensations/{cid}/decide", headers=H(RISK), json={"decision": "APPROVE", "reason": "ok"})
    assert d.status_code == 200, d.text
    (c,) = _rows(Compensation, compensation_id=cid)
    (listed,) = [x for x in client.get("/api/compensations", headers=H(OWNER)).json() if x["compensation_id"] == cid]
    newest = max(_rows(SatisfactionExpressionVersion, obligation_lineage_id=lineage), key=lambda e: e.version)
    (newest_listed,) = [v for v in client.get(f"/api/obligations/{lineage}/expression-versions", headers=H(OWNER)).json()
                        if v["expression_version_id"] == newest.expression_version_id]
    return {**_obs({"response": r.json(), "stored": c, "listed": listed}, valid_from="start", valid_to="end"),
            **_obs({"approved expression version (stored)": newest,
                    "approved expression version (listed)": newest_listed}, valid_from="start")}


def _risk_acceptance(client, start, end):
    from app.models import RiskAcceptance
    r = _post_risk(client, start, end)
    assert r.status_code == 200, r.text
    rid = r.json()["risk_acceptance_id"]
    (stored,) = _rows(RiskAcceptance, risk_acceptance_id=rid)
    (listed,) = [x for x in client.get("/api/risk-acceptances", headers=H(OWNER)).json()
                 if x["risk_acceptance_id"] == rid]
    return _obs({"response": r.json(), "stored": stored, "listed": listed}, valid_from="start", valid_to="end")


def _control(client, start, end):
    """A control implementation has a start only."""
    from app.models import ControlImplementation
    r = _post_control(client, _subject(), start)
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    (stored,) = _rows(ControlImplementation, control_implementation_id=ci)
    detail = client.get(f"/api/controls/{ci}", headers=H(OWNER)).json()["implementation"]
    return _obs({"response": r.json(), "stored": stored, "detail": detail}, valid_from="start")


def _test_run(client, start, end):
    """Run over [start, end), occurring at its end."""
    from app.models import TestRun
    r = _post_test_run(client, start, end)
    assert r.status_code == 200, r.text
    rid = r.json()["test_run_id"]
    (stored,) = _rows(TestRun, test_run_id=rid)
    detail = client.get(f"/api/test-runs/{rid}", headers=H(OWNER)).json()["test_run"]
    return _obs({"response": r.json(), "stored": stored, "detail": detail},
                occurred_at="end", window_from="start", window_to="end")


def _expression_version(client, start, end):
    from app.models import SatisfactionExpressionVersion
    lineage = _obligation()  # its own: the same expression and period again is refused as EXPRESSION_UNCHANGED
    r = _post_expression(client, lineage, start, end)
    assert r.status_code == 201, r.text
    eid = r.json()["expression_version_id"]
    (stored,) = _rows(SatisfactionExpressionVersion, expression_version_id=eid)
    (listed,) = [v for v in client.get(f"/api/obligations/{lineage}/expression-versions", headers=H(OWNER)).json()
                 if v["expression_version_id"] == eid]
    return _obs({"response": r.json(), "stored": stored, "listed": listed}, valid_from="start", valid_to="end")


def _occurrence(client, start, end):
    """Required window [start, end): due at its end."""
    from app.models import ObligationOccurrence, ObligationOccurrenceEvent
    r = _post_occurrence(client, start, end)
    assert r.status_code == 200, r.text
    oid = r.json()["occurrence_id"]
    (stored,) = _rows(ObligationOccurrence, occurrence_id=oid)
    (event,) = _rows(ObligationOccurrenceEvent, occurrence_id=oid)
    (listed,) = client.get(f"/api/occurrences/{oid}/events", headers=H(OWNER)).json()
    return _obs({"response": r.json(), "stored": stored, "stored SCHEDULED event": event, "listed SCHEDULED event": listed},
                window_from="start", due_at="end")


def _fulfilment(client, start, end):
    """Scheduled for [start, end) and fulfilled exactly at its due time: on time (late only after due_at)."""
    from app.models import ObligationOccurrence, ObligationOccurrenceEvent
    r = _post_occurrence(client, start, end)
    assert r.status_code == 200, r.text
    oid = r.json()["occurrence_id"]
    f = client.post(f"/api/occurrences/{oid}/fulfil", headers=H(OWNER),
                    json={"fulfilled_at": end, "evidence_ids": [W["EVIDENCE"]]})
    assert f.status_code == 200, f.text
    (stored,) = _rows(ObligationOccurrence, occurrence_id=oid)
    stored_events = {e.event_type: e for e in _rows(ObligationOccurrenceEvent, occurrence_id=oid)}
    listed = {e["event_type"]: e for e in client.get(f"/api/occurrences/{oid}/events", headers=H(OWNER)).json()}
    assert (stored_events["FULFILLED"].is_late, listed["FULFILLED"]["is_late"]) == (False, False)
    return _obs({"response": f.json(), "stored": stored, "stored FULFILLED event": stored_events["FULFILLED"],
                 "listed FULFILLED event": listed["FULFILLED"]}, window_from="start", due_at="end", fulfilled_at="end")


PATHS = {"exception": _exception, "compensation": _compensation, "risk_acceptance": _risk_acceptance,
         "control": _control, "test_run": _test_run, "expression_version": _expression_version,
         "occurrence": _occurrence, "fulfilment": _fulfilment}
SPELLINGS = [("start_plus0530_end_minus0800", IST, PST), ("start_minus0800_end_plus0530", PST, IST),
             ("both_utc_z", UTC, UTC)]


# ---------------------------------------------------------------------------------------------------------- tests
@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.parametrize("tz_start,tz_end", [s[1:] for s in SPELLINGS], ids=[s[0] for s in SPELLINGS])
def test_each_write_path_stores_and_answers_the_utc_instants(client, world, path, tz_start, tz_end):
    """TIM §02: [A, B) spelled at +05:30 / -08:00 (or as Z) is stored as the UTC instants A and B, and the create
    response, the stored row (and the events copying it) and every later read all answer A and B."""
    _check(PATHS[path](client, _spell(A, tz_start), _spell(B, tz_end)), A, B)


@pytest.mark.parametrize("path", [p for p in PATHS if p != "control"])
def test_the_shortest_range_spelled_in_two_offsets_is_kept_exactly(client, world, path):
    """[A, A + 1 microsecond), its ends spelled at different offsets, is non-empty and is kept to the microsecond."""
    _check(PATHS[path](client, _spell(A, IST), _spell(A + US, PST)), A, A + US)


REFUSALS = [
    ("compensation", _post_compensation, "COMPENSATION_PERIOD_EMPTY"),
    ("risk_acceptance", _post_risk, "RISK_ACCEPTANCE_PERIOD_EMPTY"),
    ("expression_version", lambda client, s, e: _post_expression(client, W["EXPRESSED"], s, e), "EXPRESSION_PERIOD_EMPTY"),
    ("occurrence", _post_occurrence, "OCCURRENCE_WINDOW_EMPTY"),
    ("test_run", _post_test_run, "TEST_RUN_WINDOW_EMPTY"),
]


@pytest.mark.parametrize("post,code", [r[1:] for r in REFUSALS], ids=[r[0] for r in REFUSALS])
def test_an_empty_range_spelled_in_two_offsets_is_refused_and_writes_nothing(client, world, post, code):
    """[A at +05:30, A at -08:00) is one instant twice: an empty range, refused (TIM §02) before anything is written.
    (POST /exceptions: tests/test_exception_time_bounds.py.)"""
    before = db_fingerprint()
    r = post(client, _spell(A, IST), _spell(A, PST))
    assert r.status_code == 422 and r.json()["detail"]["error"] == code, r.text
    assert db_fingerprint() == before


def _listing_ids(client, listing: str, starts: list[str]) -> tuple[list[str], list[str]]:
    """Writes one record per start (each ending at B) and returns (their ids, the listing's ids in its order)."""
    if listing == "exceptions":
        ids = [_post_exception(client, s, _z(B)).json()["exception_id"] for s in starts]
        return ids, [x["exception_id"] for x in client.get("/api/exceptions", headers=H(OWNER)).json()]
    if listing == "compensations":
        lineage = _expressed_obligation(client)
        ids = [_post_compensation(client, s, _z(B), lineage).json()["compensation_id"] for s in starts]
        return ids, [x["compensation_id"] for x in client.get("/api/compensations", headers=H(OWNER)).json()]
    if listing == "risk-acceptances":
        ids = [_post_risk(client, s, _z(B)).json()["risk_acceptance_id"] for s in starts]
        return ids, [x["risk_acceptance_id"] for x in client.get("/api/risk-acceptances", headers=H(OWNER)).json()]
    # a control's test runs, occurring at each start
    r = _post_control(client, _subject(), _z(T0))
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    td = _test_definition_of(ci)
    ids = [_post_test_run(client, _z(T0), s, test_definition=td, occurred_at=s).json()["test_run_id"] for s in starts]
    (test,) = client.get(f"/api/controls/{ci}", headers=H(OWNER)).json()["tests"]
    return ids, [x["test_run_id"] for x in test["runs"]]


@pytest.mark.parametrize("listing", ["exceptions", "compensations", "risk-acceptances", "control test runs"])
def test_lists_order_by_the_instant_not_by_its_spelling(client, world, listing):
    """Newest first (valid_from descending; a control's runs by occurred_at descending) is the order of the instants.
    12:00Z at -08:00, 13:00Z at +05:30 and 14:00Z as Z are listed 14:00, 13:00, 12:00; their wall times (04:00, 18:30,
    14:00) would list 13:00 first."""
    starts = [_spell(A, PST), _spell(A + timedelta(hours=1), IST), _spell(A + timedelta(hours=2), UTC)]
    ids, listed = _listing_ids(client, listing, starts)
    assert [i for i in listed if i in ids] == ids[::-1]


def test_a_retried_test_run_spelled_at_other_offsets_is_the_same_run_with_the_same_instants(client, world):
    """API-001 §08: the normalised request hash reads instants in UTC, so a retry spelling them at other offsets is a
    replay. It answers what the first response answered, from the one stored run."""
    from app.models import TestRun
    key = f"ius-{TAG}-replay"
    first = _post_test_run(client, _spell(A, IST), _spell(B, PST), key=key)
    again = _post_test_run(client, _z(A), _z(B), key=key)
    assert (first.status_code, again.status_code) == (200, 200), (first.text, again.text)
    assert again.json() == first.json()
    (stored,) = _rows(TestRun, test_run_id=first.json()["test_run_id"])
    assert (_instant(stored.window_from), _instant(stored.window_to), _instant(stored.occurred_at)) == (A, B, B)
