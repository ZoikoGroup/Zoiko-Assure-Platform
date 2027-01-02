"""Destroying a stored payload and the legal holds that forbid it (ZA-EVD-001 §14; EVD-REQ-020..022; PRI-INV-04; WF-EVD-04;
28 December 2026).

The defects, each reproduced here first:
  * the hold was looked up before any lock was taken, so a hold being placed at that moment was not seen and the payload
    under it was destroyed;
  * the stored object was deleted before the transaction that records it was committed, so an erasure that failed left
    evidence destroyed with no ledger event, and still listed as available;
  * a repeated erasure recorded a second destruction of a payload that no longer existed;
  * two releases of one hold were both accepted and recorded;
  * a verification that overlapped an erasure reported the lawfully erased item as damaged (a critical incident);
  * superseding erased or invalidated evidence made it CURRENT again, so it could support a control;
  * an erasure recorded while a package was being built was not seen: the build held what it had read of the item before.
    The signed package then carried the erased payload and reported the item both ERASED and included, or the build
    failed without an answer once the object was gone.
"""
from __future__ import annotations

import json
import threading
import time

import pytest
from sqlalchemy import select, text

from conftest import H
from key_evidence_support import answering, captured, new_organisation, proven_obligation, records

HOLD = {"reason": "Litigation 17/2026", "authority": "General Counsel"}
DSR = {"reason": "Data subject request 5120"}


@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


@pytest.fixture
def item(client, org):
    return captured(client, org)


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)


def _call(client, org, item, action: str, body: dict, actor: str | None = None):
    return answering(client).post(f"/api/evidence/{item.id}/{action}", headers=H(actor or org.cco), json=body)


def _view(client, org, item) -> dict:
    r = client.get(f"/api/evidence/{item.id}", headers=H(org.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _intact(client, org, item) -> None:
    """The payload is stored, readable and unaltered, and nothing says otherwise."""
    assert item.path.read_bytes() == item.stored
    r = client.get(f"/api/evidence/{item.id}/download", headers=H(org.auditor))
    assert (r.status_code, r.content) == (200, item.content)
    assert not {"ERASE_REQUESTED", "PAYLOAD_ERASED"} & set(records(item.id).ledger)


# ------------------------------------------------------------------------------------------------ one after the other
def test_an_erasure_destroys_the_payload_and_records_it_once(client, org, item):
    r = _call(client, org, item, "erase", DSR)
    assert r.status_code == 200, r.text
    assert (r.json()["lifecycle"], r.json()["condition"], r.json()["payload_available"]) == ("ERASED", "ERASED", False)
    assert not item.path.exists()
    assert records(item.id).ledger == ["MANIFEST_CREATED", "ERASE_REQUESTED", "PAYLOAD_ERASED"]

    # A repeated request finds nothing to destroy: the same answer, and no second destruction on record.
    again = _call(client, org, item, "erase", DSR)
    assert again.status_code == 200 and again.json() == r.json()
    after = records(item.id)
    assert after.ledger == ["MANIFEST_CREATED", "ERASE_REQUESTED", "PAYLOAD_ERASED"]
    assert after.outbox.count("evidence.erased") == 1


def test_a_hold_blocks_the_erasure_until_it_is_released(client, org, item):
    assert _call(client, org, item, "hold", HOLD).status_code == 200
    r = _call(client, org, item, "erase", DSR)
    assert r.status_code == 409 and "Legal hold" in r.json()["detail"]
    _intact(client, org, item)
    assert _call(client, org, item, "release-hold", {"reason": "Settled"}).status_code == 200
    assert _call(client, org, item, "erase", DSR).status_code == 200
    assert not item.path.exists()


def test_an_erasure_that_fails_leaves_the_evidence_whole(client, org, item, monkeypatch):
    """Whatever stops the transaction, the payload is destroyed only once its destruction is on record."""
    from app.engines import evidence as evd
    emit = evd.emit

    def failing(db, **kw):
        if kw["event_type"] == "evidence.erased":
            raise RuntimeError("the outbox is unavailable")
        return emit(db, **kw)
    monkeypatch.setattr(evd, "emit", failing)
    assert _call(client, org, item, "erase", DSR).status_code == 500
    monkeypatch.undo()
    _intact(client, org, item)
    assert _view(client, org, item)["payload_available"] is True


def test_an_erasure_that_is_rolled_back_leaves_the_evidence_whole(client, org, item):
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        evd.erase_payload(db, db.get(EvidenceArtifact, item.id), org.cco, "retention")
        db.rollback()
    _intact(client, org, item)


def test_a_payload_that_cannot_be_deleted_stays_unreadable_and_is_logged(client, org, item, monkeypatch, caplog):
    """The key is destroyed with the record; an object left behind is ciphertext nobody can open. The request stands (its
    transaction is committed) and the failure is logged with the object's name for the operator."""
    from pathlib import Path
    unlink = Path.unlink

    def refusing(self, *a, **kw):
        if self == item.path:
            raise PermissionError("in use")
        return unlink(self, *a, **kw)
    monkeypatch.setattr(Path, "unlink", refusing)
    r = _call(client, org, item, "erase", DSR)
    monkeypatch.undo()
    assert r.status_code == 200 and r.json()["lifecycle"] == "ERASED"
    assert item.path.exists() and item.path.name in caplog.text
    r = client.get(f"/api/evidence/{item.id}/download", headers=H(org.auditor))
    assert r.status_code == 410
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        assert db.get(EvidenceArtifact, item.id).wrapped_dek is None
    item.path.unlink()


# ------------------------------------------------------------------------------------------------ lifecycle
@pytest.mark.parametrize("ended, lifecycle, condition", [("erase", "ERASED", "ERASED"),
                                                         ("invalidate", "INVALIDATED", "INVALID")])
def test_superseding_ended_evidence_does_not_bring_it_back(client, org, item, ended, lifecycle, condition):
    """EVD §13 records a successor on invalidated evidence too ("supersede/invalidate prior as appropriate"); the link
    says nothing about the item, which stays what it was."""
    successor = captured(client, org)
    actor = org.cco if ended == "erase" else org.owner
    assert _call(client, org, item, ended, DSR, actor).json()["condition"] == condition
    r = _call(client, org, item, "supersede", {"reason": "Corrected", "successor_evidence_id": successor.id}, org.owner)
    assert r.status_code == 200 and (r.json()["lifecycle"], r.json()["condition"]) == (lifecycle, condition)
    listed = next(x for x in client.get("/api/evidence", headers=H(org.cco)).json() if x["evidence_id"] == item.id)
    assert (listed["lifecycle"], listed["condition"]) == (lifecycle, condition)


@pytest.mark.parametrize("events, expected", [
    ([], "ACTIVE"), (["VERIFIED", "HOLD_PLACED"], "ACTIVE"), (["SUPERSEDED"], "SUPERSEDED"),
    (["SUPERSEDED", "INVALIDATED"], "INVALIDATED"), (["INVALIDATED", "SUPERSEDED"], "INVALIDATED"),
    (["INVALIDATED", "PAYLOAD_ERASED"], "ERASED"), (["PAYLOAD_ERASED", "INVALIDATED"], "ERASED"),
    (["PAYLOAD_ERASED", "SUPERSEDED"], "ERASED")])
def test_the_lifecycle_of_a_history(client, events, expected):
    from app.engines.evidence import _fold_lifecycle
    assert _fold_lifecycle(events) == expected


# ------------------------------------------------------------------------------------------------ at the same moment
def _overlapping(first, request):
    """`first(db)` writes in a transaction of its own; `request()` starts, and once PostgreSQL reports it waiting for
    that transaction, it is committed. Returns the request's answer, or fails if it never had to wait."""
    from app.db import AdminSession
    answer: list = []
    with AdminSession() as db:
        first(db)
        db.flush()
        holder = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
        thread = threading.Thread(target=lambda: answer.append(request()))
        thread.start()
        deadline, waited = time.monotonic() + 20, False
        with AdminSession() as watch:
            while time.monotonic() < deadline and thread.is_alive() and not waited:
                waited = watch.execute(text("SELECT count(*) FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                                       {"h": holder}).scalar_one() > 0
                watch.rollback()
                time.sleep(0.005)
        db.commit()
    thread.join(30)
    assert waited and not thread.is_alive()
    return answer[0]


def test_a_hold_being_placed_stops_an_erasure_at_the_same_moment(client, pg, org, item):
    from app.engines import governance
    r = _overlapping(lambda db: governance.place_legal_hold(db, tenant_id=org.tenant, evidence_id=item.id,
                                                            actor_id=org.cco, authority="General Counsel", reason="Hold"),
                     lambda: _call(client, org, item, "erase", DSR))
    assert r.status_code == 409 and "Legal hold" in r.json()["detail"], r.text
    _intact(client, org, item)


def test_two_erasures_at_the_same_moment_destroy_once(client, pg, org, item):
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    r = _overlapping(lambda db: evd.erase_payload(db, db.get(EvidenceArtifact, item.id), org.cco, "first"),
                     lambda: _call(client, org, item, "erase", DSR))
    assert r.status_code == 200 and r.json()["lifecycle"] == "ERASED"
    assert records(item.id).ledger.count("PAYLOAD_ERASED") == 1
    item.path.unlink(missing_ok=True)  # the first was the engine's own; its caller deletes the object


@pytest.mark.parametrize("authority", [None, "", "  ", "x" * 201])
def test_a_hold_names_the_authority_it_rests_on(client, org, item, authority):
    """ZA-PRI-001 §16: "Scope, authority, reason and duration/review are explicit". Without one, the ledger said "General
    Counsel" for good, here for a hold that the compliance officer placed."""
    before = records(item.id)
    r = _call(client, org, item, "hold", {"reason": "Litigation", **({} if authority is None else {"authority": authority})})
    assert r.status_code == 422 and "authority" in r.text
    assert records(item.id) == before
    assert _call(client, org, item, "erase", DSR).status_code == 200  # nothing is held


@pytest.mark.parametrize("action", ["hold", "release-hold", "erase", "invalidate", "supersede"])
def test_a_reason_of_spaces_is_none(client, org, item, action):
    """What the permanent ledger says about why evidence was held, released, erased or withdrawn (ZA-EVD-001 §04)."""
    before = records(item.id)
    actor = org.owner if action in ("invalidate", "supersede") else org.cco
    r = client.post(f"/api/evidence/{item.id}/{action}", headers=H(actor), json={"reason": "  ", "authority": "Court order"})
    assert r.status_code == 422 and "reason" in r.text
    assert records(item.id) == before


def test_two_releases_at_the_same_moment_release_once(client, pg, org, item):
    from app.engines import governance
    assert _call(client, org, item, "hold", HOLD).status_code == 200
    r = _overlapping(lambda db: governance.release_legal_hold(db, tenant_id=org.tenant, evidence_id=item.id,
                                                              actor_id=org.cco, reason="Settled"),
                     lambda: _call(client, org, item, "release-hold", {"reason": "Settled too"}))
    assert (r.status_code, r.json()["detail"]) == (409, "No active hold")
    events = client.get(f"/api/evidence/{item.id}/holds/events", headers=H(org.cco)).json()
    assert [e["event_type"] for e in events] == ["HOLD_PLACED", "HOLD_RELEASED"]


def test_a_verification_that_overlaps_an_erasure_reports_no_damage(client, org, item, monkeypatch):
    """The verification read the item before it was erased and finds the object gone: erased, not damaged. No critical
    incident, and nothing on the ledger but the erasure."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        art = db.get(EvidenceArtifact, item.id)
        db.commit()  # keeps what it read (the session's rows are not expired), as a request that is under way does
        assert art.object_key is not None
        assert _call(client, org, item, "erase", DSR).status_code == 200
        result = evd.verify_evidence(db, art, org.auditor)
        db.commit()
    assert result["result"] == "PAYLOAD_NOT_AVAILABLE", result
    kept = records(item.id)
    assert kept.issues == [] and "evidence.integrity_failed" not in kept.outbox and "VERIFIED" not in kept.ledger


# ------------------------------------------------------------------------------------------------ package builds
@pytest.fixture
def case(client, org):
    """An obligation PROVEN by one captured item (``case.item``), with its snapshot frozen."""
    x = proven_obligation(client, org)
    x.snapshot = x.freeze()["snapshot_id"]
    return x


def _erase(db, org, item, object_gone: bool) -> None:
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    stored = evd.erase_payload(db, db.get(EvidenceArtifact, item.id), org.cco, "data subject request")
    if object_gone:
        evd.delete_object(stored)


def _says_erased(client, org, case, package) -> None:
    """The package, its report, its manifest and the offline verifier agree: the item is erased and its payload absent."""
    files = case.members(package)
    [entry] = json.loads(files["verification-report.json"])["evidence"]
    assert entry == {"evidence_id": case.item.id, "lifecycle": "ERASED", "payload_included": False, "note": "PAYLOAD_ERASED"}
    assert f"evidence/{case.item.id}" not in files and not any(case.item.content in b for b in files.values())
    assert json.loads(files["package-manifest.json"])["snapshots"][0]["presented_as"] == "HISTORICAL"
    out = client.post(f"/api/packages/{package['package_id']}/verify", headers=H(org.auditor)).json()
    assert out["result"] == "PASS_WITH_WARNINGS"
    assert f"PAYLOAD_NOT_INCLUDED: {case.item.id} (PAYLOAD_ERASED)" in out["warnings"]


@pytest.mark.parametrize("object_gone", [False, True], ids=["the object still stored", "the object gone"])
@pytest.mark.parametrize("named", [True, False], ids=["a named snapshot", "the current assurance"])
def test_a_package_built_during_an_erasure_waits_for_it(client, pg, org, case, named, object_gone):
    """PostgreSQL reports the build waiting for the erasure before the erasure is committed. The obligation is then no
    longer proven, so its snapshot is refused as the current assurance; by name it is packaged without the payload."""
    r = _overlapping(lambda db: _erase(db, org, case.item, object_gone),
                     lambda: case.build(200 if named else 409, **({"snapshot_ids": [case.snapshot]} if named else {})))
    if named:
        _says_erased(client, org, case, r)
    else:
        assert "is no longer the current assurance" in r["detail"]


def test_an_erasure_during_a_package_build_waits_for_it(client, pg, org, case, monkeypatch):
    """The build has the item's payload in hand when the erasure starts: the erasure waits, is recorded after the
    package, and the package is what was true at its record cutoff."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    read, answers, waited = evd.read_payload, [], []

    def reading(art):
        monkeypatch.setattr(evd, "read_payload", read)
        thread = threading.Thread(target=lambda: answers.append(_call(client, org, case.item, "erase", DSR)))
        thread.start()
        answers.append(thread)
        deadline = time.monotonic() + 20
        with AdminSession() as watch:
            while time.monotonic() < deadline and thread.is_alive() and not waited:
                if watch.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                      "AND cardinality(pg_blocking_pids(pid)) > 0")).scalar_one():
                    waited.append(True)
                watch.rollback()
                time.sleep(0.005)
        return read(art)
    monkeypatch.setattr(evd, "read_payload", reading)
    package = case.build()
    thread, = [a for a in answers if isinstance(a, threading.Thread)]
    thread.join(30)
    assert waited and not thread.is_alive() and answers[-1].status_code == 200, answers
    files = case.members(package)
    [entry] = json.loads(files["verification-report.json"])["evidence"]
    assert entry["payload_included"] is True and entry["lifecycle"] != "ERASED"
    assert files[f"evidence/{case.item.id}"] == case.item.content
    assert records(case.item.id).ledger == ["MANIFEST_CREATED", "EXPORT_INCLUDED", "ERASE_REQUESTED", "PAYLOAD_ERASED"]
    assert not case.item.path.exists()
    assert client.post(f"/api/packages/{package['package_id']}/verify", headers=H(org.auditor)).json()["reason_codes"] == []


def test_an_erasure_just_before_the_build_takes_its_lock_is_seen(client, org, case, monkeypatch):
    """The last moment another request can record one, on either database."""
    from app.routers import evidence as route
    lock, erased = route.lock_record_seq, []

    def after_an_erasure(db):
        if not erased:
            erased.append(_call(client, org, case.item, "erase", DSR).status_code)
        lock(db)
    monkeypatch.setattr(route, "lock_record_seq", after_an_erasure)
    package = case.build(snapshot_ids=[case.snapshot])
    assert erased == [200]
    _says_erased(client, org, case, package)
    assert "is no longer the current assurance" in case.build(409)["detail"]


def test_the_builder_reads_the_evidence_again(client, org, item):
    """Whoever calls it, with whatever it read earlier (the item is in the session, not expired, as it was before the
    erasure)."""
    from app.db import AdminSession
    from app.engines import evidence as evd
    from app.models import EvidenceArtifact
    from app.platform import current_watermark, utcnow
    with AdminSession() as db:
        art = db.get(EvidenceArtifact, item.id)
        db.commit()
        assert _call(client, org, item, "erase", DSR).status_code == 200
        assert art.object_key is not None  # what it holds is the state before
        package = evd.build_package(db, tenant_id=org.tenant, entity_id=org.entity, period_from=utcnow(), period_to=utcnow(),
                                    evidence=[art], snapshots=[], evaluations=[], ipe=[], chains=[], include_payloads=True,
                                    actor_id=org.auditor, record_cutoff_seq=current_watermark(db)["record_seq"])
        assert package.verification_report["evidence"] == [
            {"evidence_id": item.id, "lifecycle": "ERASED", "payload_included": False, "note": "PAYLOAD_ERASED"}]
        db.rollback()
        evd.discard_package_file(package)
