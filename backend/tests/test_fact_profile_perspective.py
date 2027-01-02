"""The fact profile names the temporal perspective of the coordinates it answered at (GET /subjects/{id}/facts).

Controlling text:
  * ZA-TIM-001 v1.0 §01 "Four user-facing temporal perspectives": CURRENT "valid_at = now/today; known_at = latest
    committed record watermark"; RECONSTRUCTED_NOW "What does Assure now believe was true at past valid time V after
    later corrections? valid_at = V; known_at = current watermark"; "Current means current on both axes".
  * ZA-API-001 v1.0 §10 Temporal API contract: "Reconstructed past: Past valid_at, current watermark; response
    perspective=reconstructed_now".

Fixed here (TASK-023 R3 / TASK-025 F2): a valid_at earlier than the request's current instant, given without known_seq,
was answered at the current watermark (the reconstructed answer, correct) but labelled CURRENT. It is labelled
RECONSTRUCTED_NOW now. The request's current instant is read once: it is both the default valid time and what a given
valid_at is compared with.

Unchanged and pinned here as today's behaviour, not as settled contract: no coordinates is CURRENT; a valid_at at or
after the request instant without known_seq stays CURRENT (its perspective is an open owner decision, TASK-025 D5);
known_seq alone stays CUSTOM_BITEMPORAL with valid_at defaulted to the request instant (request contract open, D1); both
coordinates stay CUSTOM_BITEMPORAL. Fact selection, the record watermark, the response fields and the reads' writes
(none) are unchanged. Date-only and naive timestamps are not exercised (separate open decision): every instant here is
timezone-aware. Runs on SQLite and PostgreSQL 17.
"""
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-fpp-a-{TAG}", f"tenant-fpp-b-{TAG}"
CCO, CCO_B = f"fpp-cco-a-{TAG}", f"fpp-cco-b-{TAG}"
FACT = f"fpp.licensed_{TAG}"  # this module's BOOLEAN LEGAL_ENTITY fact: no rule needs it, so writes lock nothing else
US = timedelta(microseconds=1)
T0, T1, T2 = (datetime(2025, 1, 1, tzinfo=timezone.utc), datetime(2025, 2, 1, tzinfo=timezone.utc),
              datetime(2025, 3, 1, tzinfo=timezone.utc))
V_CORRECTED = datetime(2025, 2, 15, tzinfo=timezone.utc)  # inside [T1, T2), which a later correction made false
V_UNCHANGED = datetime(2025, 1, 15, tzinfo=timezone.utc)  # before T1: never corrected
NOW = datetime(2026, 6, 1, 12, 0, 0, 500000, tzinfo=timezone.utc)  # the fixed request instant
IST, PST = timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))
S: dict = {}


@pytest.fixture(scope="module")
def world(client):
    """One legal entity with FACT true from T0 (recorded at s1), then retroactively corrected to false over [T1, T2)
    (recorded at s2): current knowledge says false at V_CORRECTED, knowledge as of s1 says true."""
    from app.db import CELL_ID, AdminSession
    from app.models import FactDefinition, LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(FactDefinition(key=FACT, label="Licensed (perspective tests)", data_type="BOOLEAN",
                              subject_type="LEGAL_ENTITY", sensitivity="CUSTOMER_INTERNAL",
                              allowed_provenance=["P3_CUSTOMER_ATTESTED"], manual_attestation_policy="ALLOWED"))
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="FPP CCO A", roles=["CCO"])
        add_principal(db, actor_id=CCO_B, tenant_id=TB, actor_type="HUMAN", display_name="FPP CCO B", roles=["CCO"])
        sid, eid = f"s-fpp-{TAG}", f"e-fpp-{TAG}"
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name="FPP Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY", display_name="FPP"))
        db.commit()
    S["sid"] = sid
    r = client.post(f"/api/subjects/{sid}/facts", headers=H(CCO),
                    json={"fact_key": FACT, "value": True, "valid_from": T0.isoformat()})
    assert r.status_code == 200, r.text
    S["s1"] = _seq()
    r = client.post(f"/api/subjects/{sid}/facts", headers=H(CCO), json={
        "fact_key": FACT, "value": False, "valid_from": T1.isoformat(), "valid_to": T2.isoformat(),
        "change_kind": "RETROACTIVE_CORRECTION", "reason": "perspective tests"})
    assert r.status_code == 200, r.text
    S["s2"] = _seq()
    assert S["s2"] == S["s1"] + 1
    return True


@pytest.fixture
def clock(monkeypatch):
    """The request instant the fact profile reads (routers/applicability.py datetime.now), fixed at NOW."""
    from app.routers import applicability as router

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)
    monkeypatch.setattr(router, "datetime", Clock)
    return NOW


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _params(valid_at=None, known_seq=None) -> dict:
    p = {}
    if valid_at is not None:
        p["valid_at"] = valid_at.isoformat()
    if known_seq is not None:
        p["known_seq"] = known_seq
    return p


def _read(client, actor=CCO, **coords):
    return client.get(f"/api/subjects/{S['sid']}/facts", headers=H(actor), params=_params(**coords))


def _profile(client, **coords) -> dict:
    """The echoed coordinates and the FACT resolution of one fact-profile read."""
    r = _read(client, **coords)
    assert r.status_code == 200, r.text
    body = r.json()
    (row,) = [f for f in body["facts"] if f["fact_key"] == FACT]
    res = row["resolution"]
    return {"perspective": body["perspective"], "value": res["value"] if res["known"] else None,
            "revision_id": res.get("revision_id")}


def _instant(v) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _selected_at(valid_at, known_seq) -> str | None:
    """The revision engines/facts.resolve_fact selects at exactly these coordinates, read independently of the API."""
    from app.db import AdminSession
    from app.engines.facts import resolve_fact
    from app.models import FactDefinition, Subject
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == FACT)).scalars().one()
        r = resolve_fact(db, tenant_id=TA, subject=db.get(Subject, S["sid"]), fd=fd, effective_at=_instant(valid_at),
                         known_seq=known_seq, create_conflicts=False)
    return r.get("revision_id")


# ------------------------------------------------------------------------------------------------- the four requests
def test_no_coordinates_is_current_at_the_request_instant(client, world, clock):
    got = _profile(client)
    assert got["perspective"]["perspective"] == "CURRENT"
    assert _instant(got["perspective"]["valid_at"]) == NOW and got["perspective"]["known_seq"] == _seq()
    assert got["value"] is True  # NOW is after the corrected interval


PAST = [("a_corrected_past_instant", V_CORRECTED), ("one_microsecond_before_the_request", NOW - US),
        ("a_past_instant_written_at_+05:30", V_CORRECTED.astimezone(IST))]


@pytest.mark.parametrize("valid_at", [p[1] for p in PAST], ids=[p[0] for p in PAST])
def test_a_past_valid_at_without_known_seq_is_reconstructed_now(client, world, clock, valid_at):
    """The fix: valid_at = V (past), known_at = current watermark is RECONSTRUCTED_NOW (TIM §01, API §10)."""
    got = _profile(client, valid_at=valid_at)
    assert got["perspective"]["perspective"] == "RECONSTRUCTED_NOW"
    assert _instant(got["perspective"]["valid_at"]) == valid_at and got["perspective"]["known_seq"] == _seq()


AT_NOW = [("utc", NOW), ("written_at_-08:00", NOW.astimezone(PST))]


@pytest.mark.parametrize("valid_at", [p[1] for p in AT_NOW], ids=[p[0] for p in AT_NOW])
def test_a_valid_at_equal_to_the_request_instant_keeps_current(client, world, clock, valid_at):
    """Not earlier than the request instant, whatever its offset spelling: unchanged (CURRENT)."""
    got = _profile(client, valid_at=valid_at)
    assert got["perspective"]["perspective"] == "CURRENT" and got["perspective"]["known_seq"] == _seq()


FUTURE = [("one_microsecond_after_the_request", NOW + US), ("a_year_after_the_request", NOW + timedelta(days=365))]


@pytest.mark.parametrize("valid_at", [p[1] for p in FUTURE], ids=[p[0] for p in FUTURE])
def test_a_future_valid_at_without_known_seq_keeps_its_existing_label(client, world, clock, valid_at):
    """Today's behaviour, pinned so that any change is deliberate. No controlled text names a perspective for a future
    valid time at the current watermark (TASK-025 D5); this is not a statement that CURRENT is right."""
    got = _profile(client, valid_at=valid_at)
    assert got["perspective"]["perspective"] == "CURRENT" and _instant(got["perspective"]["valid_at"]) == valid_at


def test_both_coordinates_keep_custom_bitemporal(client, world, clock):
    then = _profile(client, valid_at=V_CORRECTED, known_seq=S["s1"])
    now = _profile(client, valid_at=V_CORRECTED, known_seq=S["s2"])
    assert then["perspective"]["perspective"] == now["perspective"]["perspective"] == "CUSTOM_BITEMPORAL"
    assert (then["perspective"]["known_seq"], now["perspective"]["known_seq"]) == (S["s1"], S["s2"])
    assert (then["value"], now["value"]) == (True, False)


def test_known_seq_alone_keeps_its_existing_label(client, world, clock):
    """Today's behaviour, pinned: valid_at defaults to the request instant and the label is CUSTOM_BITEMPORAL. The
    request contract for a record cutoff alone is an open owner decision (TASK-025 D1)."""
    got = _profile(client, known_seq=S["s1"])
    assert got["perspective"]["perspective"] == "CUSTOM_BITEMPORAL"
    assert _instant(got["perspective"]["valid_at"]) == NOW and got["perspective"]["known_seq"] == S["s1"]


# ------------------------------------------------------------------------------------------ what the label describes
def test_the_reconstructed_answer_is_current_knowledge_about_the_past(client, world, clock):
    """RECONSTRUCTED_NOW answers with what Assure now believes about V: the correction recorded after the first write
    applies, where knowledge as of s1 (before the correction) still says true."""
    reconstructed = _profile(client, valid_at=V_CORRECTED)
    as_known_at_s1 = _profile(client, valid_at=V_CORRECTED, known_seq=S["s1"])
    untouched = _profile(client, valid_at=V_UNCHANGED)
    assert reconstructed["perspective"]["perspective"] == "RECONSTRUCTED_NOW" and reconstructed["value"] is False
    assert reconstructed["perspective"]["known_seq"] == S["s2"] == _seq()
    assert as_known_at_s1["value"] is True and reconstructed["revision_id"] != as_known_at_s1["revision_id"]
    assert untouched["perspective"]["perspective"] == "RECONSTRUCTED_NOW" and untouched["value"] is True


COMBINATIONS = [("none", {}), ("past_valid_at", {"valid_at": V_CORRECTED}), ("valid_at_now", {"valid_at": NOW}),
                ("future_valid_at", {"valid_at": NOW + timedelta(days=30)}), ("known_seq_s1", {"known_seq": "s1"}),
                ("both_s1", {"valid_at": V_CORRECTED, "known_seq": "s1"}),
                ("both_s2", {"valid_at": V_CORRECTED, "known_seq": "s2"})]


def _coords(spec: dict) -> dict:
    """COMBINATIONS name the record cutoffs "s1" / "s2", whose values exist only once the world is written."""
    return {k: (S[v] if k == "known_seq" else v) for k, v in spec.items()}


def test_the_echoed_coordinates_reproduce_the_selected_revision(client, world, clock):
    """The echo is the query that was run: resolving FACT independently at the echoed (valid_at, known_seq) selects the
    revision the response shows, for every combination of coordinates."""
    for name, spec in COMBINATIONS:
        got = _profile(client, **_coords(spec))
        echo = got["perspective"]
        assert got["revision_id"] is not None, name
        assert _selected_at(echo["valid_at"], echo["known_seq"]) == got["revision_id"], name


def test_repeated_reads_return_the_same_labels_and_values_and_write_nothing(client, world, clock):
    before = db_fingerprint()
    for name, spec in COMBINATIONS:
        first = _read(client, **_coords(spec)).json()
        for _ in range(2):
            assert _read(client, **_coords(spec)).json() == first, name
    assert db_fingerprint() == before


def test_another_organisation_is_refused_for_every_combination(client, world, clock):
    before = db_fingerprint()
    for name, spec in COMBINATIONS:
        assert _read(client, actor=CCO_B, **_coords(spec)).status_code == 404, name
    assert db_fingerprint() == before  # denial audit rows are netted out by db_fingerprint
    assert _profile(client, valid_at=V_CORRECTED)["perspective"]["perspective"] == "RECONSTRUCTED_NOW"


def test_with_the_real_clock(client, world):
    """Without a fixed clock: a past instant is RECONSTRUCTED_NOW, no coordinates is CURRENT at the request instant."""
    assert _profile(client, valid_at=V_CORRECTED)["perspective"]["perspective"] == "RECONSTRUCTED_NOW"
    before = datetime.now(timezone.utc)
    got = _profile(client)
    after = datetime.now(timezone.utc)
    assert got["perspective"]["perspective"] == "CURRENT" and before <= _instant(got["perspective"]["valid_at"]) <= after
    future = datetime.now(timezone.utc) + timedelta(days=365)
    assert _profile(client, valid_at=future)["perspective"]["perspective"] == "CURRENT"
