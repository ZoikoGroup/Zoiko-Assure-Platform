"""A capture repeated under its Idempotency key (ZA-EVD-001 §03 "Idempotency": "if capture_key already COMMITTED: return
existing evidence_id + ledger_seq; if same key with different immutable request fingerprint: reject IDEMPOTENCY_CONFLICT";
EVD-REQ-038 "idempotent under retries ... and duplicate upstream delivery"; 28 December 2026).

The defects, reproduced here first:
  * only the file was compared, so the same file sent again under the same key for another entity or another period was
    answered with the first item, as if it had been captured: evidence that did not exist for that entity;
  * two copies of one request at the same moment: the second was an unhandled error 500;
  * a connector run had no key at all: a retry after a lost answer was a second run with its own evidence and test result.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from conftest import H
from key_evidence_support import new_organisation, upload
from test_evidence_erasure_and_holds import _overlapping, pg  # noqa: F401
from test_ipe_required_checks import RUNS, _payload, _users, world  # noqa: F401

FILE = b"KEI-PLAINTEXT-retry"
AUG = datetime(2026, 8, 1, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def org(client):
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity
    o = new_organisation()
    o.second = f"{o.entity[:20]}-2-{secrets.token_hex(4)}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=o.second, tenant_id=o.tenant, legal_name="Second AG", country="DE", home_cell_id=CELL_ID))
        db.commit()
    return o


def _stored(o) -> tuple[int, int]:
    """The organisation's items, and the objects in the evidence folder."""
    from app.db import AdminSession
    from app.engines.evidence import OBJECT_DIR
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        n = db.execute(select(func.count()).select_from(EvidenceArtifact).where(EvidenceArtifact.tenant_id == o.tenant)).scalar_one()
    return n, sum(1 for _ in OBJECT_DIR.glob("*.bin"))


def test_a_repeated_request_is_answered_with_the_item_it_made(client, org):
    key = secrets.token_hex(8)
    first = upload(client, org, FILE, idempotency_key=key)
    before = _stored(org)
    again = upload(client, org, FILE, idempotency_key=key)
    assert first.status_code == again.status_code == 200 and again.json() == first.json()
    assert _stored(org) == before


@pytest.mark.parametrize("change", [
    {"entity_id": "second"}, {"coverage_from": "2026-06-01T00:00:00Z"}, {"coverage_to": "2026-08-02T00:00:00Z"},
    {"validity_days": "30"}, {"title": "Another title"}, {"data_classification": "RESTRICTED"}], ids=lambda c: next(iter(c)))
def test_another_request_under_the_same_key_is_a_conflict(client, org, change):
    key = secrets.token_hex(8)
    assert upload(client, org, FILE, idempotency_key=key).status_code == 200
    before = _stored(org)
    if "entity_id" in change:
        change = {"entity_id": org.second}
    r = upload(client, org, FILE, idempotency_key=key, **change)
    assert r.status_code == 409 and "IDEMPOTENCY_CONFLICT" in r.text, r.text
    assert _stored(org) == before


@pytest.mark.parametrize("content, answer", [(FILE, 200), (b"another file", 409)])
def test_two_requests_with_one_key_at_the_same_moment(client, pg, org, content, answer):  # noqa: F811
    from app.engines import evidence as evd
    key, made = secrets.token_hex(8), []

    def first(db):
        made.append(evd.capture_evidence(
            db, tenant_id=org.tenant, entity_id=org.entity, content=FILE, title="Key and evidence probe",
            content_type="text/plain", origin_class="HUMAN_UPLOAD", acquisition_method="FILE_UPLOAD",
            provenance_class="P4_MANUAL_UNATTESTED", coverage_from=datetime(2026, 7, 1, tzinfo=timezone.utc), coverage_to=AUG,
            valid_until=AUG + timedelta(days=90), actor_id=org.owner, source_system="upload:e.txt", idempotency_key=key).evidence_id)
    items, objects = _stored(org)
    r = _overlapping(first, lambda: upload(client, org, content, idempotency_key=key))
    assert r.status_code == answer, r.text
    assert "IDEMPOTENCY_CONFLICT" in r.text if answer == 409 else r.json()["evidence_id"] == made[0]
    assert _stored(org) == (items + 1, objects + 1)


# ---------------------------------------------------------------------------------------------------- connector runs
def _recorded(tenant: str) -> dict[str, int]:
    """How much of everything a run writes the organisation has."""
    from app.db import AdminSession
    from app.models import (AuditEvent, EvidenceArtifact, EvidenceLedgerEvent, IPEEvaluation, OutboxEvent,
                            PopulationManifest, SourceRun, TestRun)
    with AdminSession() as db:
        return {m.__tablename__: db.execute(select(func.count()).select_from(m).where(m.tenant_id == tenant)).scalar_one()
                for m in (SourceRun, PopulationManifest, IPEEvaluation, EvidenceArtifact, EvidenceLedgerEvent, TestRun,
                          OutboxEvent, AuditEvent)}


@pytest.fixture
def run(client, world):  # noqa: F811
    """run(key, **changes): one connector run through the API, with the test its evidence answers; run.tenant."""
    from app.db import AdminSession
    from app.models import ConnectorInstallation, TestDefinition
    with AdminSession() as db:
        tenant = db.get(ConnectorInstallation, world["installation"]).tenant_id
        test = next(t.test_definition_id for t in db.execute(select(TestDefinition).where(
            TestDefinition.tenant_id == tenant)).scalars() if t.criterion)

    def send(key: str | None, payload: dict | None = None, **changes):
        return client.post(RUNS, headers={**H("actor-owner"), **({"Idempotency-Key": key} if key is not None else {})},
                           json={"installation_id": world["installation"], "ipe_policy_version_id": world["full"],
                                 "test_definition_id": test, "payload": payload or _payload(_users(3)), **changes})
    send.tenant = tenant
    return send


def test_a_repeated_connector_run_is_answered_with_the_run_it_made(client, run):
    """FR-CON-003 "Connector runs are idempotent"; ZA-IPE-001 §05 REQUESTED "idempotency key"; EVD-REQ-038 "connector
    crashes". Before, each retry was another run, evidence item, ledger event and test result."""
    key = secrets.token_hex(8)
    first = run(key)
    assert first.status_code == 200 and first.json()["test_run"], first.text
    before = _recorded(run.tenant)
    again = run(key)
    assert again.status_code == 200 and again.json() == first.json(), again.text
    assert _recorded(run.tenant) == before


def test_the_answer_stays_the_runs_own_result(client, run):
    """What is recorded about the run afterwards (a re-evaluation, another result over its evidence) is not what the
    first request made."""
    key = secrets.token_hex(8)
    first = run(key, test_definition_id=None).json()
    assert first["test_run"] is None
    source_run = first["source_run"]["source_run_id"]
    assert client.post(f"{RUNS}/{source_run}/evaluate-ipe", headers=H("actor-audit"), json={}).status_code == 200
    second = run(secrets.token_hex(8)).json()["test_run"]
    from app.db import AdminSession
    from app.models import TestRun
    from app.platform import next_record_seq
    with AdminSession() as db:
        t = db.get(TestRun, second["test_run_id"])
        db.add(TestRun(tenant_id=t.tenant_id, test_definition_id=t.test_definition_id, occurred_at=t.occurred_at,
                       window_from=t.window_from, window_to=t.window_to, result=t.result, source_system=t.source_system,
                       source_run_id=source_run, evidence_ids=[first["evidence_id"]], record_seq=next_record_seq(db)))
        db.commit()
    again = run(key, test_definition_id=None)
    assert again.status_code == 200 and again.json() == first, again.text


@pytest.mark.parametrize("change", ["payload", "test", "policy"])
def test_another_run_under_the_same_key_is_a_conflict(client, run, world, change):  # noqa: F811
    key = secrets.token_hex(8)
    assert run(key).status_code == 200
    before = _recorded(run.tenant)
    r = {"payload": lambda: run(key, _payload(_users(4))), "test": lambda: run(key, test_definition_id=None),
         "policy": lambda: run(key, ipe_policy_version_id=world["zero_rows_empty"])}[change]()
    assert r.status_code == 409 and r.json()["detail"]["error"] == "idempotency_conflict", r.text
    assert _recorded(run.tenant) == before


def test_a_refused_run_does_not_use_up_its_key(client, run):
    key = secrets.token_hex(8)
    future = {**_payload(_users(3)), "coverage_to": "2099-01-01T00:00:00Z"}
    before = _recorded(run.tenant)
    assert run(key, future).status_code == 422
    assert _recorded(run.tenant) == before
    assert run(key).status_code == 200


@pytest.mark.parametrize("key", ["", "k" * 201])
def test_an_unusable_key_is_refused(client, run, key):
    before = _recorded(run.tenant)
    r = run(key)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "IDEMPOTENCY_KEY_INVALID", r.text
    assert _recorded(run.tenant) == before


def test_without_a_key_each_request_is_a_run_of_its_own(client, run):
    assert run(None).json()["source_run"]["source_run_id"] != run(None).json()["source_run"]["source_run_id"]


def test_two_copies_of_one_run_at_the_same_moment_make_one(client, pg, run):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    before, key = _recorded(run.tenant), secrets.token_hex(8)
    with ThreadPoolExecutor(4) as pool:
        answers = [f.result() for f in [pool.submit(run, key) for _ in range(4)]]
    assert [r.status_code for r in answers] == [200] * 4, [r.text[:200] for r in answers]
    assert len({r.json()["source_run"]["source_run_id"] for r in answers}) == 1
    from app.models import EvidenceArtifact, SourceRun
    after = _recorded(run.tenant)
    for m in (SourceRun, EvidenceArtifact):
        assert after[m.__tablename__] == before[m.__tablename__] + 1
