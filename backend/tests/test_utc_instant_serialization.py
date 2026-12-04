"""Operational instants leave the API as UTC instants with "Z", whatever the database driver or session time zone.

Controlling text:
  * ZA-API-001 v1.0 §03: "Canonical timestamps: RFC 3339/ISO 8601 UTC instants with `Z`; legal dates remain
    `YYYY-MM-DD`."
  * ZA-TIM-001 v1.0 §02: "All OPERATIONAL_INSTANT_RANGE values are normalized to UTC".

Defect fixed (TASK-033): a response that carried a datetime object, not a row serialised by app.platform.to_dict, was
written by FastAPI's encoder with isoformat(): "+00:00" for a computed instant, no offset at all for a SQLite value,
and on PostgreSQL the session TimeZone's offset ("+05:30" under Asia/Kolkata, "-07:00" under America/Los_Angeles). One
expression version was 12:00:00+00:00 in its POST response, 17:30:00+05:30 in GET on PostgreSQL and 12:00:00 on SQLite,
while to_dict rows said 12:00:00Z. The affected responses now pass through app.platform.utc_instants (canonical_json's
datetime rule; a naive value is the UTC instant it names, never host or session local time): expression versions, the
obligation dossier, controls (list, detail, state, evaluate), preview, snapshots, reproduce, historical comparisons,
applicability evaluation provenance, fact profile, fact-change impact, history compare, dashboard, catalogue inbox /
source versions / source diff / requirement history / obligation-definition trace / release impact / release verify.
Stored values, field names, shapes, dates, nulls and temporal selection are unchanged.

Not changed (TASK-033 exclusions and owner decisions): the record watermark's recorded_at (watermark representation),
timestamps written into stored JSON reports (a rule draft's validation_report.validated_at and shadow_report.completed_at)
and Platform/IAM endpoints (auth session/login, platform organisations, connectors, principals' effective access).

Runs on SQLite and PostgreSQL 17. On PostgreSQL every request transaction of this module runs under a non-UTC session
TimeZone (SET LOCAL, so nothing outlives the transaction), whatever the server's own setting.
"""
from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, text

from conftest import H, add_principal

TAG = secrets.token_hex(3).lower()
TA, ENT = f"tenant-uis-{TAG}", f"entity-uis-{TAG}"
SUBJECT = f"s-{ENT}"
OWNER, CCO = f"uis-owner-{TAG}", f"uis-cco-{TAG}"
SEED, SEED_CCO, SEED_OWNER, SEED_SUBJECT = "tenant-zoiko-group", "actor-cco", "actor-owner", "subj-entity-uk"
AUTHOR, LEGAL = "actor-content-analyst", "actor-content-legal"
KEY = "C_ICT_INCIDENT_PROCESS"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
A = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
B = A + timedelta(days=30)
UTC, IST, PST = timezone.utc, timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))
AST = {"node_type": "ALL", "node_id": "root", "rationale": "incident process",
       "children": [{"node_type": "CONTROL", "node_id": "leaf", "control_key": KEY, "rationale": "incident process"}]}
CANONICAL = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
INSTANT_LIKE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
LEGAL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Instant strings this task leaves as they are, by JSON path: the record watermark (watermark representation is excluded
# from TASK-033) and timestamps already written into stored JSON reports (changing them changes stored values).
EXCLUDED = [re.compile(p) for p in (r"\.(as_of|record_watermark|watermark)\.recorded_at$",
                                    r"\.(shadow|shadow_impact)\.completed_at$", r"\.validated_at$")]
ZONE = {"tz": "America/Los_Angeles", "seen": []}
W: dict = {}


# ---------------------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module", autouse=True)
def _non_utc_session(client):
    """PostgreSQL: every request transaction runs under ZONE["tz"] (SET LOCAL: reverted when the transaction ends, and
    the pool resets connections on check-in), so the driver hands back instants at that offset. SQLite: nothing to do;
    its driver hands back naive values."""
    from app.db import IS_POSTGRES, SessionLocal
    if not IS_POSTGRES:
        yield
        return

    def _set_zone(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL TIME ZONE '{ZONE['tz']}'")
        ZONE["seen"].append(connection.exec_driver_sql("SHOW TimeZone").scalar())
    event.listen(SessionLocal, "after_begin", _set_zone)
    yield
    event.remove(SessionLocal, "after_begin", _set_zone)


@pytest.fixture
def wire(monkeypatch):
    """The datetime objects FastAPI's encoder writes during a request (with isoformat(), never canonically)."""
    import fastapi.encoders as enc
    seen: list = []
    original = enc.ENCODERS_BY_TYPE[datetime]

    def record(o):
        seen.append(o)
        return original(o)
    monkeypatch.setitem(enc.ENCODERS_BY_TYPE, datetime, record)
    return seen


@pytest.fixture(scope="module")
def world(client):
    """This module's organisation (an entity, a control owner and a CCO), and the seeded organisation's DORA obligation,
    a control with a passing run, a snapshot of the obligation, and a catalogue source and requirement of its own."""
    from app.db import CELL_ID, AdminSession
    from app.models import (ControlTestPolicy, Instrument, LegalEntity, Subject, Tenant, TestDefinition, TestRun)
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=ENT, tenant_id=TA, legal_name=f"{ENT} AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=SUBJECT))
        db.add(Subject(subject_id=SUBJECT, tenant_id=TA, entity_id=ENT, subject_type="LEGAL_ENTITY", display_name=ENT))
        for aid, role in ((OWNER, "CONTROL_OWNER"), (CCO, "CCO")):
            add_principal(db, actor_id=aid, tenant_id=TA, actor_type="HUMAN", display_name=aid, roles=[role])
        db.add(Instrument(identifier=f"UIS-{TAG}", title="UIS Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    dora = next(o for o in client.get("/api/obligations", headers=H(SEED_CCO)).json()
                if o["definition"]["key"] == "DORA_ICT_RISK_FRAMEWORK")
    W["lineage"], W["odef"] = dora["lineage_id"], dora["obligation_definition_id"]
    with AdminSession() as db:
        run = db.execute(select(TestRun).where(TestRun.tenant_id == SEED, TestRun.result == "PASS")
                         .order_by(TestRun.record_seq, TestRun.test_run_id)).scalars().first()
        pol = db.get(ControlTestPolicy, db.get(TestDefinition, run.test_definition_id).policy_version_id)
        W["control"], W["window"] = pol.control_implementation_id, (_z(run.window_from), _z(run.window_to))
    snap = client.post(f"/api/obligations/{W['lineage']}/snapshots", headers=H(SEED_CCO),
                       json={"period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z"})
    assert snap.status_code == 200, snap.text
    W["snapshot"] = snap.json()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "UIS Act",
        "locator": f"OJ L {TAG}/uis", "instrument_identifier": f"UIS-{TAG}", "raw_text": "Firms shall keep a log."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": f"UIS-{TAG}", "requirement_key": f"UIS-{TAG}-REQ",
        "title": "Log requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep log",
             "regulated_object": "log", "timing": "continuous", "normalized_meaning": "Keep a log.",
             "evidence_expectation": "Log"}]})
    assert rv.status_code == 201, rv.text
    assert client.post(f"/api/catalog/requirements/{rv.json()['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    W["source"], W["requirement"] = src.json()["source_id"], rv.json()["requirement_version_id"]
    W["release"] = client.get("/api/catalog/releases", headers=H(SEED_CCO)).json()[0]["content_release_id"]
    return True


# ---------------------------------------------------------------------------------------------------------- helpers
def _spell(instant: datetime, tz) -> str:
    return instant.astimezone(tz).isoformat().replace("+00:00", "Z")


def _z(v: datetime) -> str:
    from app.platform import ensure_utc
    return _spell(ensure_utc(v), UTC)


def _obligation() -> str:
    """A new adopted obligation (one current revision) of the seeded DORA definition for this module's entity."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, new_id
    from app.platform import next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=SUBJECT,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="uis", attestation_id="uis", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _post_expression(client, lineage, start, end):
    return client.post(f"/api/obligations/{lineage}/expression-versions", headers=H(CCO), json={
        "ast": AST, "valid_from": start, "valid_to": end, "rationale": "UTC serialisation"})


def _versions(client, lineage, actor=OWNER, **params):
    r = client.get(f"/api/obligations/{lineage}/expression-versions", headers=H(actor), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _strings(node, path="$"):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v, f"{path}[*]")
    elif isinstance(node, str):
        yield path, node


def _instants(body) -> tuple[list, list]:
    """(canonical instants, every other instant-looking string not excluded), as (path, value) pairs."""
    canonical, other = [], []
    for path, s in _strings(body):
        if CANONICAL.match(s):
            canonical.append((path, s))
        elif INSTANT_LIKE.match(s) and not any(p.search(path) for p in EXCLUDED):
            other.append((path, s))
    return canonical, other


def _watermark(client) -> int:
    return client.get("/api/watermark", headers=H(SEED_CCO)).json()["record_seq"]


# ---------------------------------------------------------------------------------------------------------- A: expression versions
SPELLINGS = [("utc_z", UTC), ("plus_0530", IST), ("minus_0800", PST)]


@pytest.mark.parametrize("tz", [s[1] for s in SPELLINGS], ids=[s[0] for s in SPELLINGS])
def test_an_expression_version_is_answered_in_canonical_utc_whatever_its_spelling(client, world, tz):
    """POST and GET answer the same canonical UTC instants for [A, B), however the request spelled them."""
    lineage = _obligation()
    p = _post_expression(client, lineage, _spell(A, tz), _spell(B, tz))
    assert p.status_code == 201, p.text
    (g,) = _versions(client, lineage)
    want = ("2026-10-01T12:00:00Z", "2026-10-31T12:00:00Z")
    assert (p.json()["valid_from"], p.json()["valid_to"]) == (g["valid_from"], g["valid_to"]) == want


def test_an_open_ended_expression_version_keeps_its_null_end(client, world):
    lineage = _obligation()
    p = _post_expression(client, lineage, _spell(A, IST), None)
    assert p.status_code == 201, p.text
    (g,) = _versions(client, lineage)
    assert (p.json()["valid_from"], p.json()["valid_to"]) == (g["valid_from"], g["valid_to"]) == ("2026-10-01T12:00:00Z", None)


def test_microseconds_are_kept_in_the_canonical_form(client, world):
    lineage = _obligation()
    p = _post_expression(client, lineage, _spell(A + timedelta(microseconds=1), PST), None)
    assert p.status_code == 201, p.text
    (g,) = _versions(client, lineage)
    assert p.json()["valid_from"] == g["valid_from"] == "2026-10-01T12:00:00.000001Z"


def test_the_expression_version_endpoint_agrees_with_the_dossier(client, world):
    """The dossier lists versions as to_dict rows (always canonical); the endpoint now says the same instants."""
    dossier = client.get(f"/api/obligations/{W['lineage']}", headers=H(SEED_CCO))
    assert dossier.status_code == 200, dossier.text
    rows = {e["expression_version_id"]: (e["valid_from"], e["valid_to"]) for e in dossier.json()["expression_versions"]}
    listed = {e["expression_version_id"]: (e["valid_from"], e["valid_to"]) for e in _versions(client, W["lineage"],
                                                                                             actor=SEED_CCO)}
    assert rows and listed == rows


def test_the_expression_version_response_shape_is_unchanged(client, world):
    lineage = _obligation()
    p = _post_expression(client, lineage, _spell(A, UTC), _spell(B, UTC))
    keys = {"integrity", "expression_version_id", "obligation_lineage_id", "version", "ast", "ast_hash", "rationale",
            "valid_from", "valid_to", "record_seq", "control_mappings"}
    assert set(p.json()) == keys and set(_versions(client, lineage)[0]) == keys | {"in_force_now"}


def test_historical_selection_of_expression_versions_is_unchanged(client, world):
    """as_of_record_seq still selects the versions recorded by then; in_force_now still names the version in force."""
    lineage = _obligation()
    first = _post_expression(client, lineage, _spell(T0, IST), None).json()
    second = _post_expression(client, lineage, _spell(A, PST), None).json()
    assert [v["version"] for v in _versions(client, lineage, as_of_record_seq=first["record_seq"])] == [1]
    now = _versions(client, lineage)
    assert [(v["version"], v["valid_from"], v["in_force_now"]) for v in now] == [
        (1, "2026-01-01T00:00:00Z", False), (2, "2026-10-01T12:00:00Z", True)]
    assert second["version"] == 2


def test_another_organisations_expression_versions_are_not_found(client, world):
    assert client.get(f"/api/obligations/{W['lineage']}/expression-versions", headers=H(OWNER)).status_code == 404


# ---------------------------------------------------------------------------------------------------------- B: driver and session time zone
@pytest.mark.parametrize("zone,offset", [("Asia/Kolkata", timedelta(hours=5, minutes=30)),
                                         ("America/Los_Angeles", timedelta(hours=-7)), ("UTC", timedelta(0))])
def test_postgresql_answers_the_same_wire_value_under_any_session_time_zone(client, world, zone, offset):
    """The driver hands back the stored instant at the session's offset; the wire value is the same in every zone."""
    from app.db import IS_POSTGRES, AdminSession
    from app.models import SatisfactionExpressionVersion
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    ZONE["tz"], ZONE["seen"] = zone, []
    try:
        lineage = _obligation()
        p = _post_expression(client, lineage, _spell(A, IST), _spell(B, PST))
        assert p.status_code == 201, p.text
        (g,) = _versions(client, lineage)
        assert ZONE["seen"] and set(ZONE["seen"]) == {zone}  # the requests really ran in that zone
    finally:
        ZONE["tz"] = "America/Los_Angeles"
    assert (p.json()["valid_from"], g["valid_from"], g["valid_to"]) == (
        "2026-10-01T12:00:00Z", "2026-10-01T12:00:00Z", "2026-10-31T12:00:00Z")
    with AdminSession() as db:
        db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
        raw = db.execute(select(SatisfactionExpressionVersion.valid_from).where(
            SatisfactionExpressionVersion.expression_version_id == p.json()["expression_version_id"])).scalar_one()
    assert raw == A and raw.utcoffset() == offset  # the same instant, at the session's offset


def test_a_naive_driver_value_is_the_utc_instant_it_names_never_host_local_time():
    """SQLite hands back naive values (their wall time is the stored UTC instant). They are written as that instant,
    with no conversion through the host's time zone; offsets are converted; dates, None and strings are untouched."""
    from app.platform import utc_instants
    body = {"naive": datetime(2026, 10, 1, 12, 0), "ist": datetime(2026, 10, 1, 17, 30, tzinfo=IST),
            "pst": [datetime(2026, 10, 1, 4, 0, 0, 1, tzinfo=PST)], "date": date(2027, 1, 2), "none": None,
            "text": "2026-10-01T12:00:00+00:00", "nested": ({"at": datetime(2026, 10, 1, 12, tzinfo=UTC)},)}
    assert utc_instants(body) == {"naive": "2026-10-01T12:00:00Z", "ist": "2026-10-01T12:00:00Z",
                                  "pst": ["2026-10-01T12:00:00.000001Z"], "date": date(2027, 1, 2), "none": None,
                                  "text": "2026-10-01T12:00:00+00:00", "nested": [{"at": "2026-10-01T12:00:00Z"}]}
    assert list(utc_instants(body)) == list(body)  # keys and their order


def test_the_wire_probe_sees_a_raw_datetime():
    """Self-check of the `wire` probe used below: a datetime that reaches FastAPI's encoder is recorded."""
    import fastapi.encoders as enc
    seen = []
    original = enc.ENCODERS_BY_TYPE[datetime]
    enc.ENCODERS_BY_TYPE[datetime] = lambda o: (seen.append(o), original(o))[1]
    try:
        assert enc.jsonable_encoder({"x": [A]}) == {"x": [A.isoformat()]} and seen == [A]
    finally:
        enc.ENCODERS_BY_TYPE[datetime] = original


# ---------------------------------------------------------------------------------------------------------- C: every fixed endpoint
def _calls(client) -> dict:
    lineage, ci, (wf, wt), snap = W["lineage"], W["control"], W["window"], W["snapshot"]
    wm = _watermark(client)
    ev = client.get("/api/applicability/evaluations", headers=H(SEED_CCO)).json()[0]["evaluation_id"]
    return {
        "dossier": ("GET", f"/api/obligations/{lineage}", SEED_CCO, {}),
        "dossier_as_of": ("GET", f"/api/obligations/{lineage}", SEED_CCO, {"params": {"as_of_record_seq": wm}}),
        "controls": ("GET", "/api/controls", SEED_CCO, {}),
        "control_detail": ("GET", f"/api/controls/{ci}", SEED_CCO, {}),
        "control_state": ("GET", f"/api/controls/{ci}/state", SEED_CCO,
                          {"params": {"window_from": wf, "window_to": wt}}),
        "control_evaluate": ("POST", f"/api/controls/{ci}/evaluate", SEED_OWNER,
                             {"json": {"window_from": wf, "window_to": wt}}),
        "preview": ("POST", f"/api/obligations/{lineage}/preview", SEED_CCO,
                    {"json": {"period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z"}}),
        "snapshot": ("POST", f"/api/obligations/{lineage}/snapshots", SEED_CCO,
                     {"json": {"period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z"}}),
        "reproduce": ("GET", f"/api/snapshots/{snap['snapshot_id']}/reproduce", SEED_CCO, {}),
        "historical_comparison": ("POST", f"/api/obligations/{lineage}/historical-comparisons", SEED_CCO, {"json": {
            "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
            "left": {"snapshot_id": snap["snapshot_id"]}, "right": {"record_cutoff_seq": wm}}}),
        "evaluations": ("GET", "/api/applicability/evaluations", SEED_CCO, {}),
        "evaluation": ("GET", f"/api/applicability/evaluations/{ev}", SEED_CCO, {}),
        "evaluate": ("POST", "/api/applicability/evaluations", SEED_CCO,
                     {"json": {"subject_id": SEED_SUBJECT, "obligation_definition_id": W["odef"]}}),
        "fact_profile": ("GET", f"/api/subjects/{SEED_SUBJECT}/facts", SEED_CCO, {}),
        "fact_impact": ("GET", f"/api/subjects/{SEED_SUBJECT}/facts/impact", SEED_CCO,
                        {"params": {"fact_key": "entity.established_in_eu", "valid_from": "2026-01-01T00:00:00Z"}}),
        "history_compare": ("GET", "/api/history/compare", SEED_CCO, {"params": {
            "subject_id": SEED_SUBJECT, "obligation_definition_id": W["odef"], "valid_at": "2026-07-01T00:00:00+05:30",
            "left_seq": wm, "right_seq": wm}}),
        "dashboard": ("GET", "/api/dashboard", SEED_CCO, {}),
        "catalog_inbox": ("GET", "/api/catalog/inbox", AUTHOR, {}),  # a Zoiko platform (content) function
        "source_versions": ("GET", f"/api/catalog/sources/{W['source']}/versions", AUTHOR, {}),
        "source_diff": ("GET", f"/api/catalog/sources/{W['source']}/diff", AUTHOR, {}),
        "requirement_history": ("GET", f"/api/catalog/requirements/{W['requirement']}/history", AUTHOR, {}),
        "definition_trace": ("GET", f"/api/catalog/obligation-definitions/{W['odef']}/trace", SEED_CCO, {}),
        "release_impact": ("GET", f"/api/catalog/releases/{W['release']}/impact", SEED_CCO, {}),
        "release_verify": ("GET", f"/api/catalog/releases/{W['release']}/verify", SEED_CCO, {}),
    }


ENDPOINTS = ["dossier", "dossier_as_of", "controls", "control_detail", "control_state", "control_evaluate", "preview",
             "snapshot", "reproduce", "historical_comparison", "evaluations", "evaluation", "evaluate", "fact_profile",
             "fact_impact", "history_compare", "dashboard", "catalog_inbox", "source_versions", "source_diff",
             "requirement_history", "definition_trace", "release_impact", "release_verify"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_every_fixed_endpoint_writes_only_canonical_utc_instants(client, world, wire, endpoint):
    """No datetime object reaches FastAPI's encoder (it would write isoformat(): naive, +00:00 or the session offset),
    every instant string in the body is a UTC instant with "Z" (outside the excluded fields) and there is one at least."""
    method, url, actor, kw = _calls(client)[endpoint]
    del wire[:]  # the discovery reads above
    r = client.request(method, url, headers=H(actor), **kw)
    assert r.status_code in (200, 201), r.text
    assert wire == [], f"{endpoint}: raw datetimes on the wire: {wire[:5]}"
    canonical, other = _instants(r.json())
    assert other == [], f"{endpoint}: non-canonical instants {other[:5]}"
    assert canonical, f"{endpoint}: no instant in the response"


def test_legal_dates_stay_dates(client, world):
    """ZA-API-001 §03 "legal dates remain YYYY-MM-DD": the trace's requirement and source dates are not instants."""
    r = client.get(f"/api/catalog/obligation-definitions/{W['odef']}/trace", headers=H(SEED_CCO))
    assert r.status_code == 200, r.text
    dates = [s for p, s in _strings(r.json())
             if re.search(r"\.(requirement|source)\.(valid_from|valid_to|effective_date|publication_date)$", p)]
    assert dates and all(LEGAL_DATE.match(s) for s in dates), dates


def test_the_watermark_and_window_shape_of_a_control_state_is_unchanged(client, world):
    """The resolved record watermark keeps its fields; the window is the requested one, now in canonical form."""
    (wf, wt) = W["window"]
    r = client.get(f"/api/controls/{W['control']}/state", headers=H(SEED_CCO),
                   params={"window_from": wf, "window_to": wt})
    assert r.status_code == 200, r.text
    assert set(r.json()["record_watermark"]) == {"cell_id", "record_seq", "perspective"}
    assert r.json()["window"] == [wf, wt]
