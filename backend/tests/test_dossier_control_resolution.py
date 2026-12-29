"""The Obligation Assurance Dossier resolves its controls at the record watermark it echoes (TIM-REQ-017).

ZA-TIM-001 TIM-REQ-017: "Historical APIs MUST echo the exact resolved RecordWatermark used for the response." §03 CURRENT:
"valid_at = now/today; known_at = latest committed record watermark"; "perspective=CURRENT Server resolves valid point +
current cell watermark; response echoes both resolved values".

GET /obligations/{lineage} reads the current watermark once and echoes it as record_watermark (perspective CURRENT). A
current read resolved each control implementation at an artificial record cutoff (10**15) instead, so an implementation
committed by another transaction after that read and before the resolution (READ COMMITTED: every statement sees the
latest commits) was listed in an answer whose echoed watermark predates it. A current read now resolves at the
watermark it read; an explicit as_of_record_seq is resolved at that cutoff, as before. The valid-time window, the
selection algorithm (engines/assurance._resolve_impl) and the response fields are unchanged.

The concurrent commit is made deterministic: a hook commits it in another session at the dossier's first implementation
resolution, i.e. after the watermark read and before any implementation is resolved. No sleeps, no threads.
Each test builds its own legal entity, subjects and obligations. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-dcr-{TAG}", f"tenant-dcrb-{TAG}"
OWNER, CCO, B_OWNER, B_CCO = f"dcr-owner-{TAG}", f"dcr-cco-{TAG}", f"dcr-b-owner-{TAG}", f"dcr-b-cco-{TAG}"
HUM, MON, INC, DEV = "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS", "C_ICT_INCIDENT_PROCESS", "C_DEVICE_ATTESTATION"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)  # the fixed request instant
DOSSIER_FIELDS = {"obligation", "definition", "subject", "provisions", "determination", "attestation", "revisions",
                  "expression_versions", "controls", "current_assurance", "snapshots", "exceptions", "compensations", "occurrences", "issues",
                  "regulatory_provenance", "decision_history", "as_of_record_seq", "record_watermark",
                  "controls_valid_time", "historical_limitations"}
IMPLEMENTATION_FIELDS = {"control_implementation_id", "tenant_id", "entity_id", "subject_id", "control_definition_id",
                         "variant", "owner_actor_id", "method", "valid_from", "valid_to", "record_seq"}


@pytest.fixture(scope="module")
def org(client):
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        for tenant in (TA, TB):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
        db.flush()
        for aid, tenant, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]),
                                   (B_OWNER, TB, ["CONTROL_OWNER"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    return True


# ------------------------------------------------------------------------------------------------ records
def _entity(tenant: str = TA) -> tuple[str, str, str]:
    """A fresh legal entity of ``tenant``: (entity ID, its LEGAL_ENTITY subject, an AI_ASSET subject of it)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, new_id
    ent, le, sys = new_id(), new_id(), new_id()
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"dcr {ent[:8]} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=le))
        db.add(Subject(subject_id=le, tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                       display_name=f"dcr {ent[:8]} AG"))
        db.add(Subject(subject_id=sys, tenant_id=tenant, entity_id=ent, subject_type="AI_ASSET",
                       display_name=f"dcr system {sys[:8]}"))
        db.commit()
    return ent, le, sys


def _obligation(keys, *, entity: str, subject: str, tenant: str = TA) -> str:
    """An adopted obligation on the seeded DORA definition whose one expression version maps ``keys`` by selector."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    ast = {"node_type": "ALL", "node_id": "root", "rationale": "Obligation logic.",
           "children": [{"node_type": "CONTROL", "node_id": f"n_{k.lower()}", "control_key": k,
                         "rationale": "Required by the obligation."} for k in keys]}
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=entity, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="dcr", attestation_id="dcr", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=tenant, obligation_lineage_id=lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="dcr", valid_from=T0,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _control(client, key: str, subject: str, *, actor: str = OWNER, valid_from: datetime = T0) -> dict:
    """A control implementation created through the API (it takes the next record sequence)."""
    r = client.post("/api/controls", headers=H(actor), json={
        "control_key": key, "subject_id": subject, "method": "dcr", "valid_from": valid_from.isoformat(),
        "tests": [{"name": f"{key} test"}]})
    assert r.status_code == 200, r.text
    return r.json()


def _commit_implementation(key: str, subject: str, entity: str, tenant: str = TA) -> dict:
    """What POST /controls records, committed by another session: the implementation at the next record sequence."""
    from app.db import AdminSession
    from app.models import ControlDefinition, ControlImplementation
    from app.platform import next_record_seq
    with AdminSession() as db:
        cd = db.execute(select(ControlDefinition).where(ControlDefinition.key == key)).scalars().first()
        ci = ControlImplementation(tenant_id=tenant, entity_id=entity, subject_id=subject,
                                   control_definition_id=cd.control_definition_id, owner_actor_id=OWNER,
                                   method="committed during the read", valid_from=T0, record_seq=next_record_seq(db))
        db.add(ci)
        db.commit()
        return {"control_implementation_id": ci.control_implementation_id, "record_seq": ci.record_seq}


def _commit_during_resolution(monkeypatch, key: str, subject: str, entity: str) -> dict:
    """Commits one implementation in another session at the dossier's first implementation resolution: after the
    dossier read its record watermark, before it resolved any implementation. Returns what was committed (filled in
    when the hook fires, once)."""
    from app.engines import assurance as asr
    resolve, committed = asr._resolve_impl, {}

    def hook(*args, **kwargs):
        if not committed:
            committed.update(_commit_implementation(key, subject, entity))
        return resolve(*args, **kwargs)
    monkeypatch.setattr(asr, "_resolve_impl", hook)
    return committed


def _fix_clock(monkeypatch, at: datetime = T) -> None:
    """The request instant the dossier reads (routers/assurance.py datetime.now)."""
    from app.routers import assurance as router

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    monkeypatch.setattr(router, "datetime", Clock)


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _dossier(client, lineage: str, actor: str = CCO, **params) -> dict:
    r = client.get(f"/api/obligations/{lineage}", headers=H(actor), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _impl(d: dict, key: str) -> dict | None:
    return next(c["implementation"] for c in d["controls"] if c["control_key"] == key)


def _watermark(seq: int, perspective: str = "CURRENT") -> dict:
    from app.db import CELL_ID
    return {"cell_id": CELL_ID, "record_seq": seq, "perspective": perspective}


def _jsonable(o):
    """The value as the API writes it (datetimes as UTC instants with "Z", ZA-API-001 §03; app.platform.utc_instants)."""
    from fastapi.encoders import jsonable_encoder
    from app.platform import utc_instants
    return jsonable_encoder(utc_instants(o))


# ------------------------------------------------------------------------------------------------ current watermark
def test_an_implementation_committed_during_a_current_read_is_listed_by_the_next_read(client, org, monkeypatch):
    """Regression: at the artificial cutoff the in-progress read listed an implementation recorded after the watermark
    it echoed. It is now listed only by a read whose watermark covers it."""
    ent, _, sys = _entity()
    lineage = _obligation([HUM], entity=ent, subject=sys)
    assert _impl(_dossier(client, lineage), HUM) is None  # nothing implements the control yet
    seq = _seq()
    committed = _commit_during_resolution(monkeypatch, HUM, sys, ent)
    during = _dossier(client, lineage)
    assert committed["record_seq"] == seq + 1  # the hook fired: committed after the watermark the read took
    assert during["record_watermark"] == _watermark(seq)
    assert _impl(during, HUM) is None
    monkeypatch.undo()
    after = _dossier(client, lineage)
    assert after["record_watermark"]["record_seq"] >= committed["record_seq"]
    assert _impl(after, HUM)["control_implementation_id"] == committed["control_implementation_id"]


@pytest.mark.parametrize("perspective", ["CURRENT", "AS_OF_RECORD_SEQ"])
def test_no_listed_implementation_is_recorded_after_the_echoed_watermark(client, org, monkeypatch, perspective):
    """Every implementation the dossier lists was recorded by the record watermark it echoes, for a current and a
    historical read, also when another implementation is committed while the dossier is read."""
    ent, le, sys = _entity()
    lineage = _obligation([HUM, MON, INC], entity=ent, subject=sys)
    _control(client, MON, le)
    k = _control(client, INC, sys)["record_seq"]
    _control(client, MON, sys)  # recorded after k: the subject's own implementation, preferred once known
    seq = _seq()
    _commit_during_resolution(monkeypatch, HUM, sys, ent)
    d = _dossier(client, lineage, **({"as_of_record_seq": k} if perspective == "AS_OF_RECORD_SEQ" else {}))
    expected = seq if perspective == "CURRENT" else k
    assert d["record_watermark"] == _watermark(expected, perspective)
    listed = [c["implementation"] for c in d["controls"] if c["implementation"]]
    assert listed and all(i["record_seq"] <= d["record_watermark"]["record_seq"] for i in listed)
    assert _impl(d, HUM) is None


def test_a_historical_cutoff_includes_records_at_it_and_excludes_later_ones(client, org):
    """At cutoff K an implementation recorded at K is known and one recorded at K+1 is not (half-open record time;
    ZA-TIM-001 correction join). Unchanged by the fix; the historical path always used the requested cutoff."""
    ent, _, sys = _entity()
    lineage = _obligation([HUM, MON], entity=ent, subject=sys)
    hum, mon = _control(client, HUM, sys), _control(client, MON, sys)
    k = hum["record_seq"]
    assert mon["record_seq"] == k + 1
    before, at_k, after = (_dossier(client, lineage, as_of_record_seq=s) for s in (k - 1, k, k + 1))
    assert (_impl(before, HUM), _impl(before, MON)) == (None, None)
    assert _impl(at_k, HUM)["control_implementation_id"] == hum["control_implementation_id"]
    assert _impl(at_k, MON) is None
    assert [_impl(after, key)["control_implementation_id"] for key in (HUM, MON)] == \
        [hum["control_implementation_id"], mon["control_implementation_id"]]
    assert [d["record_watermark"] for d in (before, at_k, after)] == \
        [_watermark(s, "AS_OF_RECORD_SEQ") for s in (k - 1, k, k + 1)]


def test_with_nothing_recorded_after_the_watermark_the_controls_are_those_of_the_artificial_cutoff(client, org,
                                                                                                    monkeypatch):
    """Compatibility: with nothing committed during the read, every row is recorded by the watermark, so the listed
    controls are exactly what the selection gave at the artificial cutoff: the subject's implementation before its
    legal entity's, the legal entity's alone, none, and one not in force in the window (the selection's fallback)."""
    from app.db import AdminSession
    from app.engines import assurance as asr
    from app.models import ControlDefinition, Subject
    from app.platform import to_dict
    ent, le, sys = _entity()
    lineage = _obligation([HUM, MON, INC, DEV], entity=ent, subject=sys)
    _control(client, HUM, le)
    _control(client, HUM, sys)
    _control(client, MON, le)
    _control(client, DEV, sys, valid_from=T + timedelta(days=30))
    _fix_clock(monkeypatch)
    seq = _seq()
    d = _dossier(client, lineage)
    assert _seq() == seq and d["record_watermark"] == _watermark(seq)
    with AdminSession() as db:
        subject = db.get(Subject, sys)
        expected = []
        for key in sorted((HUM, MON, INC, DEV)):
            ci = asr._resolve_impl(db, TA, key, subject, T - timedelta(days=1), T, 10**15)
            cd = db.execute(select(ControlDefinition).where(ControlDefinition.key == key)).scalars().first()
            expected.append({"control_key": key, "title": cd.title, "implementation": to_dict(ci) if ci else None})
    assert d["controls"] == _jsonable(expected)
    by_key = {c["control_key"]: c["implementation"] for c in d["controls"]}
    assert by_key[HUM]["subject_id"] == sys and by_key[MON]["subject_id"] == le and by_key[INC] is None
    assert by_key[DEV]["subject_id"] == sys


@pytest.mark.parametrize("historical", [False, True])
def test_the_response_shape_perspective_and_valid_time_are_unchanged(client, org, monkeypatch, historical):
    ent, _, sys = _entity()
    lineage = _obligation([HUM, MON], entity=ent, subject=sys)
    k = _control(client, HUM, sys)["record_seq"]
    _fix_clock(monkeypatch)
    seq = _seq()
    d = _dossier(client, lineage, **({"as_of_record_seq": k} if historical else {}))
    assert set(d) == DOSSIER_FIELDS
    assert d["current_assurance"] == (None if historical else {
        "status": "NO_SNAPSHOT", **dict.fromkeys(("state", "snapshot_id", "period_from", "period_to", "perspective",
                                                  "record_cutoff_seq", "created_at", "not_current_because")),
        "valid_at": _jsonable(T), "record_watermark": {k: v for k, v in _watermark(seq).items() if k != "perspective"}})
    assert d["as_of_record_seq"] == (k if historical else None)
    assert d["record_watermark"] == (_watermark(k, "AS_OF_RECORD_SEQ") if historical else _watermark(seq))
    assert d["controls_valid_time"] == _jsonable([T - timedelta(days=1), T])
    assert [set(c) for c in d["controls"]] == [{"control_key", "title", "implementation"}] * 2
    assert set(_impl(d, HUM)) == IMPLEMENTATION_FIELDS and _impl(d, MON) is None
    assert bool(d["historical_limitations"]) is historical


def test_dossier_reads_write_nothing(client, org):
    ent, le, sys = _entity()
    lineage = _obligation([HUM, MON], entity=ent, subject=sys)
    k = _control(client, HUM, sys)["record_seq"]
    _control(client, MON, le)
    before = db_fingerprint()
    first, then = _dossier(client, lineage), _dossier(client, lineage, as_of_record_seq=k)
    assert db_fingerprint() == before  # no record, event, audit row or record sequence from a read
    assert _impl(first, MON) is not None and _impl(then, MON) is None


def test_another_organisation_neither_sees_nor_contributes_implementations(client, org):
    """A row of another organisation is never resolved, even one naming this organisation's subject (tenant filter in
    the query, and row-level security on PostgreSQL); another organisation's dossier read is still a 404."""
    ent, _, sys = _entity()
    lineage = _obligation([HUM, MON], entity=ent, subject=sys)
    mine = _control(client, MON, sys)
    _commit_implementation(HUM, sys, ent, tenant=TB)  # another organisation's row naming this subject
    b_ent, _, b_sys = _entity(TB)
    b_lineage = _obligation([HUM, MON], entity=b_ent, subject=b_sys, tenant=TB)
    theirs = _control(client, HUM, b_sys, actor=B_OWNER)
    d = _dossier(client, lineage)
    assert _impl(d, HUM) is None
    assert _impl(d, MON)["control_implementation_id"] == mine["control_implementation_id"]
    b = _dossier(client, b_lineage, actor=B_CCO)
    assert _impl(b, HUM)["control_implementation_id"] == theirs["control_implementation_id"] and _impl(b, MON) is None
    before = db_fingerprint()
    for params in ({}, {"as_of_record_seq": mine["record_seq"]}):
        assert client.get(f"/api/obligations/{lineage}", headers=H(B_CCO), params=params).status_code == 404
        assert client.get(f"/api/obligations/{b_lineage}", headers=H(CCO), params=params).status_code == 404
    assert db_fingerprint() == before
