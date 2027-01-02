"""BR-18: what a domain event is, and that every writer keeps to it (app/events.py, app/platform.py emit).

ZA-EVT-001 v1.0, the text these tests follow: EVT-REQ-001 (state and event in one transaction), -008 (one registered schema
per type), -009/-010 (CloudEvents envelope; `time` is when the fact was recorded), -011 (context from the transaction, not
from the client), -016 (a retry is the same event), -017 (causation), -024/-025 (no secrets, no unnecessary free text),
-034 and §23 (who may see what), -050 (a recorded event is not edited); §§15-19 the catalogue.

Delivery and consumers are in tests/test_event_delivery.py."""
from __future__ import annotations

import ast
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_control_evaluation_integrity import org as control_org  # noqa: F401  (its fixture: an organisation with controls)

APP = Path(__file__).resolve().parent.parent / "app"
TENANT, OTHER = "tenant-zoiko-group", "tenant-authz-b"
TAG = secrets.token_hex(4)

# ZA-EVT-001 §§15-19, all 92 short event types, in the order of the document.
CATALOGUE = """
tenant.created entity.registered entity.cell_assigned entity.cell_migration_started entity.cell_migration_cutover
federation.snapshot_created regulation.version_published requirement.version_published requirement.version_superseded
rule.draft_created rule.validation_failed rule.review_requested rule.verified rule.shadow_requested rule.shadow_completed
content_release.published content_release.activated content_release.corrected rule.superseded
fact.changed fact.requested applicability.evaluated applicability.uncertain_raised applicability.changed
determination.proposed determination.adopted determination.rejected determination.challenged obligation.activated
obligation.revised obligation.occurrence_created obligation.occurrence_due_soon obligation.occurrence_completed
control.evaluated control.state_changed assurance.snapshot_created assurance.state_changed assurance.proof_gap_detected
compensation.approved compensation.expired compensation.revoked exception.approved exception.expired exception.revoked
issue.created issue.closed evidence.captured evidence.verified evidence.invalidated evidence.superseded evidence.erased
evidence.hold_placed evidence.chain_checkpointed evidence.integrity_failed evidence.package_signed
evidence.source_run_completed evidence.ipe_evaluated evidence.ipe_anomaly_detected
connector.certification_changed connector.run_started connector.run_completed connector.run_failed
identity.authenticated identity.authentication_failed identity.linked authority_grant.issued authority_grant.revoked
authority_grant.expired session.revoked privileged_access.granted privileged_access.ended support_access.used
security.authorization_denied security.breakglass_activated security.cross_tenant_canary_triggered
security.connector_scope_changed security.content_signature_failed security.policy_published security.secret_rotated
security.incident_declared privacy.rights_request_received privacy.restriction_applied privacy.deletion_started
privacy.deletion_completed privacy.legal_hold_placed privacy.legal_hold_released privacy.transfer_executed
privacy.change_review_required privacy.classification_changed
temporal.revision_recorded temporal.correction_recorded temporal.retroactive_change_detected""".split()

# The catalogued types nothing writes, by what is missing. One that gets a writer must leave this list.
NOT_WRITTEN = {
    "no such feature": """entity.cell_assigned entity.cell_migration_started entity.cell_migration_cutover
        federation.snapshot_created content_release.activated rule.shadow_requested connector.run_started
        connector.run_completed connector.run_failed privileged_access.granted privileged_access.ended support_access.used
        security.breakglass_activated security.cross_tenant_canary_triggered security.connector_scope_changed
        security.policy_published security.secret_rotated security.incident_declared privacy.rights_request_received
        privacy.restriction_applied privacy.deletion_started privacy.deletion_completed privacy.transfer_executed
        privacy.change_review_required privacy.classification_changed""",
    "time passing causes it, and no timer or workflow runs": """obligation.occurrence_due_soon compensation.expired
        exception.expired authority_grant.expired""",
    "ZA-IPE-001 §18 gives the fact another name (events.NAME_CONFLICT)": """evidence.source_run_completed
        evidence.ipe_evaluated evidence.ipe_anomaly_detected""",
    "its meaning is left open (which ones are material; what risk flags or severity; when to use it)": """
        identity.authenticated identity.authentication_failed security.authorization_denied temporal.revision_recorded"""}


def _wires() -> dict[str, str]:
    """catalogue name -> the type it is recorded as."""
    from app.events import TYPES
    out = {t.wire: t.name for t in TYPES.values() if t.wire}
    out.update({t.wire_if[2]: out.get(t.wire_if[2], t.name) for t in TYPES.values() if t.wire_if})
    return out


def _emits():
    """(file, line, event types, payload keys or None if it is not written out there) of every emit(...) call in app/."""
    for path in sorted(APP.rglob("*.py")):
        if "evidox" in path.parts:  # the assistant's separate product and outbox
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "emit"):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            pattern = "|".join(_names(kw["event_type"]))
            payload = kw["payload"]
            keys = ({getattr(k, "value", None) for k in payload.keys} if isinstance(payload, ast.Dict) else None)
            yield path.relative_to(APP).as_posix(), node.lineno, pattern, keys


def _names(node) -> list[str]:
    """The event type(s) an expression can give, as a regular expression for the parts it computes."""
    if isinstance(node, ast.Constant):
        return [re.escape(node.value)]
    if isinstance(node, ast.IfExp):
        return _names(node.body) + _names(node.orelse)
    if isinstance(node, ast.JoinedStr):
        return ["".join(re.escape(v.value) if isinstance(v, ast.Constant) else r"[a-z_]+" for v in node.values)]
    raise AssertionError(f"an event type is not written out: {ast.dump(node)}")


# ------------------------------------------------------------------------------------------------ registry and catalogue
def test_the_catalogue_and_what_is_covered_of_it():
    from app.events import NAME_CONFLICT, TYPES
    assert len(CATALOGUE) == len(set(CATALOGUE)) == 92
    wires, open_ = _wires(), {n for names in NOT_WRITTEN.values() for n in names.split()}
    assert set(wires) <= set(CATALOGUE)
    assert set(wires) | open_ == set(CATALOGUE) and not set(wires) & open_
    assert (len(wires), len(open_)) == (56, 36)
    recorded_only = {t.name for t in TYPES.values() if t.wire is None}
    assert NAME_CONFLICT <= recorded_only and not recorded_only & set(CATALOGUE)  # a catalogued fact is never kept back
    renamed = {t.name: t.wire for t in TYPES.values() if t.wire and t.wire != t.name}
    assert renamed == {"regulatory.source_ingested": "regulation.version_published",
                       "obligation.adopted": "obligation.activated",
                       "obligation.occurrence_scheduled": "obligation.occurrence_created",
                       "obligation.occurrence_fulfilled": "obligation.occurrence_completed"}


def test_every_writer_names_a_registered_type_and_every_type_has_a_writer():
    from app.events import TYPES
    seen, calls = set(), list(_emits())
    assert len(calls) > 50
    for file, line, pattern, _ in calls:
        found = {n for n in TYPES if re.fullmatch(pattern, n)}
        assert found, f"{file}:{line} writes a type that is not registered: {pattern}"
        seen |= found
    assert seen == set(TYPES), sorted(set(TYPES) - seen)


def test_every_payload_written_out_in_the_code_has_the_fields_its_type_declares():
    """The same check emit makes, for the branches no other test reaches."""
    from app.events import TYPES
    checked = 0
    for file, line, pattern, keys in _emits():
        if keys is None or None in keys:  # built elsewhere, or with a part that is: checked when it runs
            continue
        for t in (t for n, t in TYPES.items() if re.fullmatch(pattern, n)):
            required = {n for n, (_, optional) in t.contract.items() if not optional}
            assert keys <= set(t.contract) and required <= keys, (file, line, t.name, keys ^ required)
            checked += 1
    assert checked > 45


def test_only_three_kinds_of_field_may_carry_a_persons_words():
    """EVT-REQ-025. Each is named as part of the event's minimum payload: ZA-APP-001 §12 (authority basis), ZA-EVD-001 §17
    (reason; authority) and, for the same decision, ZA-EVT-001 §19 legal_hold_placed."""
    from app.events import TYPES
    text = {(t.name, f) for t in TYPES.values() for f, (kind, _) in t.contract.items() if kind == "text"}
    assert text == {("determination.adopted", "authority_basis"), ("determination.rejected", "authority_basis"),
                    ("evidence.invalidated", "reason"), ("evidence.hold_placed", "authority"),
                    ("privacy.legal_hold_placed", "authority")}


def test_what_the_specification_restricts_is_restricted():
    from app.events import CRITICAL, TYPES, security_types
    assert {n for n, t in TYPES.items() if t.visibility == CRITICAL} == {"evidence.integrity_failed",
                                                                       "security.content_signature_failed"}
    assert security_types() == {"evidence.integrity_failed", "security.content_signature_failed", "evidence.hold_placed",
                                "privacy.legal_hold_placed", "privacy.legal_hold_released", "identity.linked",
                                "session.revoked"}


# ------------------------------------------------------------------------------------------------ writing
def _emit(db, **kw):
    from app.platform import emit
    given = {"event_type": "obligation.occurrence_scheduled", "aggregate_type": "ObligationOccurrence",
             "aggregate_id": str(uuid.uuid4()), "tenant_id": TENANT,
             "payload": {"obligation_lineage_id": str(uuid.uuid4()), "due_at": datetime(2027, 1, 1, tzinfo=timezone.utc)}}
    return emit(db, **{**given, **kw})


def _stored(**where):
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        q = select(OutboxEvent).order_by(OutboxEvent.record_seq, OutboxEvent.available_at)
        for k, v in where.items():
            q = q.where(getattr(OutboxEvent, k) == v)
        return db.execute(q).scalars().all()


GOOD = {"obligation_lineage_id": "lineage-1", "due_at": "2027-01-01T00:00:00Z"}


@pytest.mark.parametrize("change, says", [
    ({"event_type": "obligation.invented"}, "not a registered event type"),
    ({"aggregate_type": "Issue"}, "not an event of Issue"),
    ({"payload": {**GOOD, "title": "Quarterly report of J. Smith"}}, "does not declare title"),
    ({"payload": {"due_at": GOOD["due_at"]}}, "obligation_lineage_id is missing"),
    ({"payload": {**GOOD, "obligation_lineage_id": "a sentence, not an identifier"}}, "not a valid id"),
    ({"payload": {**GOOD, "due_at": "next Friday"}}, "not a valid time"),
    ({"payload": {**GOOD, "meta": {"recorded_at": "2020-01-01T00:00:00Z"}}}, "does not declare meta")])
def test_an_event_that_breaks_its_contract_is_refused_with_the_change_it_belongs_to(client, change, says):
    from app.db import AdminSession
    from app.events import EventContractError
    from app.models import AuditEvent
    from app.platform import audit
    change_id, before = str(uuid.uuid4()), len(_stored(tenant_id=TENANT))
    with AdminSession() as db:
        audit(db, action="probe.refused", object_type="Probe", object_id=change_id, tenant_id=TENANT)
        db.flush()
        with pytest.raises(EventContractError) as e:
            _emit(db, **change)
    assert says in str(e.value) and "Smith" not in str(e.value) and "sentence" not in str(e.value)  # names the field only
    with AdminSession() as db:  # EVT-REQ-001: no event, no change
        assert db.execute(select(AuditEvent).where(AuditEvent.object_id == change_id)).first() is None
    assert len(_stored(tenant_id=TENANT)) == before


def test_a_broken_contract_is_the_servers_fault_and_saves_nothing(client, monkeypatch):
    """500, not the 422 that a ValueError gets: the caller sent nothing wrong."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.routers import core
    from test_authorization import db_fingerprint
    real = core.emit
    monkeypatch.setattr(core, "emit", lambda db, **kw: real(db, **{**kw, "payload": {"display_name": "Jo Smith"}}))
    before = db_fingerprint()
    r = TestClient(app, raise_server_exceptions=False).post("/api/org/subjects", headers=H("actor-cco"), json={
        "entity_id": next(s["entity_id"] for s in client.get("/api/org/subjects", headers=H("actor-cco")).json()
                          if s["entity_id"]),
        "subject_type": "PRODUCT_SERVICE", "display_name": f"Contract {TAG}"})
    assert r.status_code == 500 and "Smith" not in r.text
    assert db_fingerprint() == before


@pytest.mark.parametrize("savepoint", [False, True])
def test_a_change_that_is_rolled_back_leaves_no_event(client, savepoint):
    from app.db import AdminSession
    kept, gone = str(uuid.uuid4()), str(uuid.uuid4())
    with AdminSession() as db:
        if savepoint:
            _emit(db, aggregate_id=kept)
            inner = db.begin_nested()
            _emit(db, aggregate_id=gone)
            inner.rollback()
            db.commit()
        else:
            _emit(db, aggregate_id=gone)
            db.flush()
            db.rollback()
            _emit(db, aggregate_id=kept)
            db.commit()
    assert _stored(aggregate_id=gone) == [] and len(_stored(aggregate_id=kept)) == 1


def test_a_recorded_event_cannot_be_edited_or_deleted_but_its_delivery_can(client):
    """EVT-REQ-050. Through the model; what SQL as the runtime role could do needs a migration (reported)."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        eid = _emit(db).event_id
        db.commit()
    for name, value in (("payload", {}), ("event_type", "fact.changed"), ("tenant_id", OTHER), ("record_seq", 1),
                        ("actor_ref", {"actor_id": "other"}), ("aggregate_id", "other")):
        with AdminSession() as db:
            setattr(db.get(OutboxEvent, eid), name, value)
            with pytest.raises(RuntimeError, match="cannot be changed"):
                db.flush()
    with AdminSession() as db:
        db.delete(db.get(OutboxEvent, eid))
        with pytest.raises(RuntimeError, match="cannot be deleted"):
            db.flush()
    with AdminSession() as db:
        ev = db.get(OutboxEvent, eid)
        ev.attempts, ev.available_at = 3, datetime(2030, 1, 1, tzinfo=timezone.utc)
        db.commit()
    [ev] = _stored(event_id=eid)
    assert ev.attempts == 3 and ev.data == {"obligation_lineage_id": ev.data["obligation_lineage_id"],
                                            "due_at": "2027-01-01T00:00:00Z"}


# ------------------------------------------------------------------------------------------------ context
def test_the_envelope(client):
    """§02: the whole of it, and nothing that can differ between two attempts (EVT-REQ-016)."""
    from app import events, logs
    from app.db import CELL_ID, AdminSession
    from app.platform import caused_by, next_record_seq
    agg, lineage, before = str(uuid.uuid4()), str(uuid.uuid4()), datetime.now(timezone.utc)
    with AdminSession() as db:
        seq = next_record_seq(db)
        with caused_by(db, "event-before"):
            ev = _emit(db, aggregate_id=agg, entity_id="entity-1", record_seq=seq, correlation_id="request-1",
                       payload={"obligation_lineage_id": lineage, "due_at": GOOD["due_at"]},
                       actor={"actor_id": "actor-1", "actor_type": "HUMAN", "display_name": "Jo Smith"})
        db.commit()
        eid = ev.event_id
    [ev] = _stored(event_id=eid)
    first = events.envelope(ev)
    assert before <= datetime.fromisoformat(first["time"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    assert first == {
        "specversion": "1.0", "id": eid, "type": "com.zoiko.assure.obligation.occurrence_created",
        "source": f"urn:zoiko:assure:cell:{CELL_ID}:module:obligation", "subject": f"occurrences/{agg}",
        "time": first["time"], "datacontenttype": "application/json",
        "dataschema": "urn:zoiko:assure:event-schema:obligation.occurrence_created:1.0.0", "tenantid": TENANT,
        "entityid": "entity-1", "cellid": CELL_ID, "aggregateid": agg, "schemaversion": 1, "correlationid": "request-1",
        "causationid": "event-before", "recordseq": seq,
        "data": {"obligation_lineage_id": lineage, "due_at": GOOD["due_at"], "meta": {
            "actor": {"type": "HUMAN", "id": "actor-1"}, "dictionary_version": ev.dictionary_version}}}
    assert "Jo Smith" not in json.dumps(ev.actor_ref)  # §03 "Actor privacy minimization"
    with AdminSession() as db:  # a delivery that is tried again moves available_at, never the event's time
        from app.models import OutboxEvent
        row = db.get(OutboxEvent, eid)
        row.available_at, row.attempts = datetime(2031, 1, 1, tzinfo=timezone.utc), 9
        db.commit()
    [again] = _stored(event_id=eid)
    assert events.envelope(again) == first
    assert again.recorded_at == datetime.fromisoformat(first["time"].replace("Z", "+00:00"))
    assert logs.request_id() is None


def test_the_valid_time_is_carried_apart_from_the_recorded_time(client):
    """EVT-REQ-010 and the ZA-TIM-001 distinction: `time` never says when the fact was true."""
    from app import events
    from app.db import AdminSession
    span = ["2020-01-01T00:00:00Z", None]
    with AdminSession() as db:
        ev = _emit(db, event_type="temporal.retroactive_change_detected", aggregate_type="FactAssertion",
                   payload={"affected_valid_period": span, "object_classes": ["ApplicabilityEvaluation"]})
        db.flush()
        env = events.envelope(ev)
        db.rollback()
    assert env["data"]["meta"]["valid_time"] == span and not env["time"].startswith("2020")


@pytest.mark.parametrize("break_it, says", [
    (lambda ev: setattr(ev, "schema_version", 2), "schema version 2 is not supported"),
    (lambda ev: ev.payload.pop("meta"), "no recorded time"),
    (lambda ev: ev.payload.update(extra=1), "does not declare extra"),
    (lambda ev: setattr(ev, "event_type", "ipe.evaluated"), "not an event of|not in the event catalogue")])
def test_a_stored_event_that_does_not_fit_its_type_has_no_envelope(client, break_it, says):
    """EVT-REQ-019: it is refused as it is; nothing is dropped or repaired to make it pass."""
    from app import events
    from app.db import AdminSession
    with AdminSession() as db:
        ev = _emit(db)
        db.flush()
        break_it(ev)
        with pytest.raises(events.EventContractError, match=says):
            events.envelope(ev)
        db.rollback()


def test_who_acted_is_the_authenticated_principal_or_the_service(client):
    """EVT-REQ-011. The person whose request started a cell-wide job is not named to the organisations it reaches."""
    from app.db import SessionLocal, set_principal
    from app.security import system_scope
    with SessionLocal() as db:
        assert _emit(db).actor_ref is None  # nobody is authenticated, and nobody is made up
        set_principal(db, TENANT, "actor-cco", None, "HUMAN")
        assert _emit(db).actor_ref == {"actor_id": "actor-cco", "actor_type": "HUMAN"}
        with system_scope(db, "test"):
            assert _emit(db).actor_ref == {"actor_id": "system", "actor_type": "SERVICE"}
        assert _emit(db).actor_ref["actor_id"] == "actor-cco"
        db.rollback()


def test_a_cause_is_the_immediate_one_and_ends_with_its_block(client):
    from app.db import AdminSession
    from app.platform import caused_by
    cause = lambda ev: ev.payload["meta"].get("causation_id")  # noqa: E731
    with AdminSession() as db:
        root = _emit(db)
        with caused_by(db, root.event_id):
            child = _emit(db)
            with pytest.raises(ZeroDivisionError), caused_by(db, child.event_id):
                grandchild = _emit(db)
                1 / 0
            sibling = _emit(db)
        after = _emit(db)
        db.rollback()
    assert [cause(e) for e in (root, child, grandchild, sibling, after)] == [
        None, root.event_id, child.event_id, root.event_id, None]


def test_events_of_one_aggregate_in_one_batch_are_numbered(client):
    """§03 batch ordinal: without it two events under one record sequence have no order."""
    from app.db import AdminSession
    from app.platform import next_record_seq
    with AdminSession() as db:
        seq, agg = next_record_seq(db), str(uuid.uuid4())
        got = [_emit(db, aggregate_id=agg, record_seq=seq) for _ in range(3)]
        other = _emit(db, record_seq=seq)
        alone = _emit(db, aggregate_id=agg)
        db.rollback()
    assert [e.payload["meta"].get("batch_ordinal") for e in (*got, other, alone)] == [None, 1, 2, None, None]


# ------------------------------------------------------------------------------------------------ the authoritative changes
@pytest.fixture(scope="module")
def world(client):
    """An organisation of its own, with one fact definition."""
    from app.db import CELL_ID, AdminSession
    from app.models import FactDefinition, LegalEntity, Subject, Tenant
    w = {"tenant": f"tenant-evt-{TAG}", "entity": f"entity-evt-{TAG}", "subject": f"subj-evt-{TAG}", "cco": f"evt-cco-{TAG}",
         "fact": f"evt.licensed_{TAG}"}
    with AdminSession() as db:
        db.add(FactDefinition(key=w["fact"], label="Licensed (events)", data_type="BOOLEAN", subject_type="LEGAL_ENTITY",
                              sensitivity="CUSTOMER_INTERNAL", allowed_provenance=["P3_CUSTOMER_ATTESTED"],
                              manual_attestation_policy="ALLOWED"))
        db.add(Tenant(tenant_id=w["tenant"], legal_name="EVT Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=w["cco"], tenant_id=w["tenant"], actor_type="HUMAN", display_name="EVT CCO", roles=["CCO"])
        db.add(LegalEntity(entity_id=w["entity"], tenant_id=w["tenant"], legal_name="EVT Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=w["subject"]))
        db.flush()
        db.add(Subject(subject_id=w["subject"], tenant_id=w["tenant"], entity_id=w["entity"], subject_type="LEGAL_ENTITY",
                       display_name="EVT"))
        db.commit()
    return w


def _causes(evs) -> dict[str, str | None]:
    return {e.event_type: e.payload["meta"].get("causation_id") for e in evs}


def test_a_correction_of_a_fact_is_recorded_as_one(client, world):
    """§19 temporal.correction_recorded, with the ZA-TIM-001 §17 minimum. A first value corrects nothing."""
    url = f"/api/subjects/{world['subject']}/facts"
    body = {"fact_key": world["fact"], "value": True, "valid_from": "2025-01-01T00:00:00Z"}
    assert client.post(url, headers=H(world["cco"]), json=body).status_code == 200
    first = _stored(tenant_id=world["tenant"])
    assert "fact.changed" in {e.event_type for e in first} and "temporal.correction_recorded" not in {e.event_type for e in first}
    r = client.post(url, headers=H(world["cco"]) | {"X-Correlation-Id": "ignored"}, json={
        **body, "value": False, "valid_from": "2025-02-01T00:00:00Z", "valid_to": "2025-03-01T00:00:00Z",
        "change_kind": "RETROACTIVE_CORRECTION", "reason": "Mrs Example had misread the licence"})
    assert r.status_code == 200, r.text
    new = {e.event_type: e for e in _stored(tenant_id=world["tenant"]) if e.event_id not in {x.event_id for x in first}}
    changed, corrected, late = (new[n] for n in ("fact.changed", "temporal.correction_recorded",
                                                 "temporal.retroactive_change_detected"))
    assert corrected.data == {
        "correction_class": "RETROACTIVE_CORRECTION", "corrected_revision_ids": changed.data["closed_revisions"],
        "new_revision_ids": changed.data["new_revisions"],
        "affected_valid_period": ["2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z"]}
    assert corrected.data["corrected_revision_ids"]
    assert _causes([changed, corrected, late]) == {"fact.changed": None, "temporal.correction_recorded": changed.event_id,
                                                   "temporal.retroactive_change_detected": changed.event_id}
    for e in (changed, corrected, late):
        assert (e.entity_id, e.actor_ref) == (world["entity"], {"actor_id": world["cco"], "actor_type": "HUMAN"})
        assert e.correlation_id == r.headers["X-Assure-Request-Id"] and "Example" not in json.dumps(e.payload)
    # The ordinal keeps their order within the one record sequence.
    assert [x.payload["meta"].get("batch_ordinal") for x in (changed, corrected, late)] == [None, 1, 2]


def test_a_control_whose_state_changes_says_so_once(client, control_org):  # noqa: F811
    """§17 control.state_changed: "comparable scope/window". The first result is no change, nor is the same result again,
    nor one for another window."""
    import test_control_evaluation_integrity as cei
    from app.db import AdminSession
    subject = cei._subject()
    ci, (td,) = cei._control(client, subject)
    changes = lambda: _stored(event_type="control.state_changed", aggregate_id=ci)  # noqa: E731
    cei._run(client, td, "PASS", evidence=[cei._evidence(client)])
    before = cei._evaluate(client, ci).json()
    assert before["state"] == "OPERATING" and changes() == [], before
    before = cei._evaluate(client, ci).json()
    [last] = _stored(event_type="control.evaluated", aggregate_id=before["evaluation_id"])
    cutoff = last.data["record_cutoff_seq"]
    cei._evaluate(client, ci, cei.SEP, cei.OCT)
    assert before["state"] == "OPERATING" and changes() == []
    cei._run(client, td, "FAIL")
    after = cei._evaluate(client, ci).json()
    assert after["state"] == "FAILING", after
    [change] = changes()
    assert change.data == {"resource_id": ci, "prior_state": "OPERATING", "new_state": "FAILING",
                           "prior_evaluation_id": before["evaluation_id"], "new_evaluation_id": after["evaluation_id"],
                           "window": ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"], "reason_codes": after["reason_codes"]}
    [evaluated] = _stored(event_type="control.evaluated", aggregate_id=after["evaluation_id"])
    assert _causes([change]) == {"control.state_changed": evaluated.event_id}
    assert (change.tenant_id, change.entity_id) == (cei.TA, cei.ENT)
    cei._evaluate(client, ci)
    assert len(changes()) == 1
    # A look-back at what was known earlier (an older record cutoff) is not a change of today's state.
    from app.engines import assurance as asr
    from app.models import ControlImplementation
    with AdminSession() as db:
        row = db.get(ControlImplementation, ci)
        out = asr.evaluate_control(db, row, cei.OCT, cei.NOV, cutoff + 1, persist=True, emit_event=True)
        db.commit()
    assert out["state"] == "OPERATING" and out["evaluation_id"] not in (before["evaluation_id"], after["evaluation_id"])
    assert len(changes()) == 1


def test_a_legal_hold_is_an_event_of_the_evidence_and_of_the_hold(client):
    import test_governance_projections as gp
    eid = gp._evidence(client)
    hold_id = gp._place_and_release(client, eid)
    [on_evidence] = [e for e in _stored(event_type="evidence.hold_placed", aggregate_id=eid) if e.data["hold_id"] == hold_id]
    placed, released = _stored(aggregate_type="LegalHold", aggregate_id=hold_id)
    assert placed.event_type == "privacy.legal_hold_placed" and released.event_type == "privacy.legal_hold_released"
    assert placed.data == {"hold_id": hold_id, "evidence_id": eid, "authority": "General Counsel"}
    assert _causes([placed]) == {"privacy.legal_hold_placed": on_evidence.event_id}
    assert "litigation probe" not in json.dumps([e.payload for e in (on_evidence, placed, released)])


def test_a_missing_fact_is_asked_for_by_the_request_that_was_opened(client):
    """APP §12. The event named the subject as its FactRequest before."""
    from app.db import AdminSession
    from app.models import FactRequest
    asked = _stored(event_type="fact.requested")
    assert asked  # from the demonstration data
    with AdminSession() as db:
        for e in asked:
            fr = db.get(FactRequest, e.aggregate_id)
            assert fr is not None and e.data["fact_request_id"] == fr.request_id
            assert (fr.tenant_id, fr.subject_id) == (e.tenant_id, e.data["subject_id"])
            assert e.payload["meta"]["causation_id"]


def test_what_an_evaluation_and_an_attestation_lead_to_names_them_as_the_cause(client):
    """evaluated -> proposed, and adopted -> the obligation it activates: for all that the demonstration data recorded."""
    from app import events
    by_id = {e.event_id: e for e in _stored(tenant_id=TENANT)}
    checked = {"determination.proposed": 0, "obligation.adopted": 0}
    for e in by_id.values():
        if e.event_type not in checked:
            continue
        cause = by_id[e.payload["meta"]["causation_id"]]
        if e.event_type == "determination.proposed":
            assert cause.event_type == "applicability.evaluated" and cause.aggregate_id == e.data["evaluation_id"]
        else:
            assert cause.event_type == "determination.adopted"
            for ref in ("determination_revision_id", "attestation_id"):
                assert cause.data[ref] == e.data[ref]
            assert cause.data["obligation_revision_id"] == e.data["obligation_revision_id"]
            wire = "revised" if e.data["prior_lifecycle"] == "ADOPTED" else "activated"
            assert events.envelope(e)["type"] == f"com.zoiko.assure.obligation.{wire}"
        assert e.record_seq == cause.record_seq and e.entity_id == cause.entity_id is not None
        checked[e.event_type] += 1
    assert all(checked.values()), checked


def test_an_issue_raised_by_a_snapshot_is_the_catalogues_issue_created(client, demo_assurance):
    """§17 "created from control/assurance condition": it was written only for an issue a person or a control raised."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, Issue
    with AdminSession() as db:
        raised = db.execute(select(Issue).where(Issue.tenant_id == TENANT, Issue.source_ref_type == "AssuranceSnapshot",
                                                Issue.issue_type.in_(("PROOF_GAP", "OBLIGATION_FAILING", "ASSURANCE_REVIEW")))
                            ).scalars().all()
        assert raised
        for i in raised:
            [e] = _stored(event_type="issue.created", aggregate_id=i.issue_id)
            snap = db.get(AssuranceSnapshot, e.data["assurance_snapshot_id"])
            assert snap is not None and e.data["obligation_lineage_id"] == snap.obligation_lineage_id
            assert e.data["issue_type"] == i.issue_type and i.title not in json.dumps(e.payload)
            [created] = _stored(event_type="assurance.snapshot_created", aggregate_id=snap.snapshot_id)
            assert _causes([e]) == {"issue.created": created.event_id}


def test_signing_out_revokes_the_session_in_an_event(client):
    from app.auth import hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    email, password = f"evt.{TAG}@signout.example", f"Correct-horse-{TAG}"
    with AdminSession() as db:
        a = add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="EVT Sign Out", email=email, roles=["CCO"])
        db.add(AuthCredential(actor_id=a.actor_id, password_hash=hash_password(password)))
        db.commit()
        who = a.actor_id
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    mine = lambda: [e for e in _stored(event_type="session.revoked") if e.data["principal_id"] == who]  # noqa: E731
    assert mine() == []
    assert client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    [e] = mine()
    assert (e.tenant_id, e.aggregate_type, set(e.data)) == (TENANT, "Session", {"principal_id"})
    assert token not in json.dumps(e.payload) and token != e.aggregate_id  # EVT-REQ-024


@pytest.mark.parametrize("link, purpose, role", [("password-reset", "RESET_PASSWORD", "CCO"),
                                                 ("admin-enrolment", "ADMIN_ENROLMENT", "TENANT_OWNER")])
@pytest.mark.parametrize("live", [0, 1, 3])
def test_every_session_a_link_ends_is_announced(client, link, purpose, role, live):
    """Choosing a password with an emailed link signs the account out everywhere. It said so in the audit record only."""
    from app import ratelimit
    from app.db import AdminSession, capability
    from app.models import AuthSession
    from app.registration import RESET_TTL, new_token
    ratelimit.reset()
    now = datetime.now(timezone.utc)
    with AdminSession() as db:
        a, other = (add_principal(db, tenant_id=TENANT, actor_type="HUMAN", display_name="EVT Link", roles=[role],
                                  email=f"evt.{secrets.token_hex(4)}@link.example") for _ in range(2))
        mine = [AuthSession(actor_id=a.actor_id, expires_at=now + timedelta(hours=1)) for _ in range(live)]
        rest = [AuthSession(actor_id=a.actor_id, expires_at=now + timedelta(hours=1), revoked_at=now),
                AuthSession(actor_id=other.actor_id, expires_at=now + timedelta(hours=1))]
        db.add_all(mine + rest)
        with capability(db, "auth"):
            token = new_token(db, purpose, RESET_TTL, actor_id=a.actor_id)
        db.commit()
        who, theirs = a.actor_id, other.actor_id
        ended, not_theirs = {s.session_id for s in mine}, rest[1].session_id
    said = lambda: [e for e in _stored(event_type="session.revoked") if e.data["principal_id"] in (who, theirs)]  # noqa: E731
    use = lambda pw: client.post(f"/api/auth/{link}/confirm", json={"token": token, "new_password": pw})  # noqa: E731
    assert use("weak").status_code == 422 and said() == []  # refused: nothing ended, nothing announced
    assert use(f"Correct-horse-{TAG}").status_code == 200
    events = said()
    assert {e.aggregate_id for e in events} == ended and len(events) == live
    assert all((e.tenant_id, e.aggregate_type, e.data) == (TENANT, "Session", {"principal_id": who}) for e in events)
    assert len({e.record_seq for e in events}) == min(live, 1)
    assert use(f"Correct-horse-2-{TAG}").status_code == 400 and len(said()) == live  # the link works once
    with AdminSession() as db:
        assert all(db.get(AuthSession, s).revoked_at is not None for s in ended)
        assert db.get(AuthSession, not_theirs).revoked_at is None


def test_whatever_ends_a_session_announces_it():
    """Every function that marks sessions revoked records session.revoked itself (iam.record_sessions_revoked)."""
    ends, silent = set(), set()
    for path in sorted(APP.rglob("*.py")):
        for f in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = {n.id for n in ast.walk(f) if isinstance(n, ast.Name)} | {
                n.attr for n in ast.walk(f) if isinstance(n, ast.Attribute)}
            marks = any(isinstance(n, ast.Attribute) and n.attr == "revoked_at" and isinstance(n.ctx, ast.Store)
                        or isinstance(n, ast.keyword) and n.arg == "revoked_at" for n in ast.walk(f))
            if marks and "AuthSession" in names:
                ends.add(f"{path.stem}.{f.name}")
                if "record_sessions_revoked" not in names:
                    silent.add(f"{path.stem}.{f.name}")
    assert {"iam.end_sessions", "step_up._end_other_sessions", "step_up.step_up"} <= ends and silent == set()


def test_a_new_organisation_and_its_entity_are_announced(client):
    """§15 tenant.created, with the ZA-TEN-001 §22 minimum: region, isolation defaults, actor."""
    import platform_helpers as ph
    boss = ph.super_admin(client)
    org = ph.organisation(client, boss, admins=0)
    [created] = _stored(event_type="tenant.created", aggregate_id=org["tenant_id"])
    [entity] = _stored(event_type="entity.registered", tenant_id=org["tenant_id"])
    assert set(created.data) == {"contracting_region", "isolation_tier"} and created.tenant_id == org["tenant_id"]
    assert created.record_seq < entity.record_seq
    assert created.actor_ref["actor_type"] == "HUMAN"


# ------------------------------------------------------------------------------------------------ who sees them
def test_security_events_are_not_in_the_organisations_event_list(client):
    """§23: "only specifically approved event types are exposed to customer administrators"."""
    import test_governance_projections as gp
    from app import events
    eid = gp._evidence(client)
    hold_id = gp._place_and_release(client, eid)
    assert {e.event_type for e in _stored(tenant_id=TENANT)} & events.security_types()
    for url in ("/api/outbox?limit=200", f"/api/outbox?limit=200&event_type=evidence.hold_placed",
                "/api/outbox?limit=200&event_type=privacy.legal_hold_released"):
        r = client.get(url, headers=H("actor-cco"))
        assert r.status_code == 200 and hold_id not in r.text
        assert not {e["event_type"] for e in r.json()} & events.security_types()
    seen = client.get("/api/dashboard", headers=H("actor-cco"))
    assert seen.status_code == 200 and not {e["event_type"] for e in seen.json()["recent_events"]} & events.security_types()
    # The decision itself stays on the audit record, for the same readers as before.
    assert any(a["object_id"] == hold_id for a in client.get("/api/audit?limit=200", headers=H("actor-cco")).json())


def test_an_event_is_its_own_organisations(client):
    from app.db import AdminSession
    with AdminSession() as db:
        mine, theirs, platform = (_emit(db, tenant_id=t).event_id for t in (TENANT, OTHER, None))
        db.commit()
    assert {_stored(event_id=x)[0].tenant_id for x in (mine, theirs, platform)} == {TENANT, OTHER, None}
    got = client.get("/api/outbox?limit=200", headers=H("actor-cco"))
    assert mine in got.text and theirs not in got.text and platform not in got.text


def test_recent_activity_shows_when_it_happened_not_when_delivery_is_tried(client):
    from app.models import OutboxEvent
    at = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc)
    ev = OutboxEvent(payload={"meta": {"recorded_at": "2026-01-02T03:04:05.678000Z"}}, available_at=at + timedelta(days=9))
    assert ev.recorded_at == at
    assert OutboxEvent(payload={"a": 1}, available_at=at).recorded_at == at  # recorded before the time was kept
    from app.db import AdminSession
    with AdminSession() as db:
        eid = _emit(db).event_id
        db.commit()
        recorded, tried = db.get(OutboxEvent, eid).recorded_at, datetime.now(timezone.utc) + timedelta(days=9)
        db.get(OutboxEvent, eid).available_at = tried  # as after an attempt that failed
        db.commit()
        about = db.get(OutboxEvent, eid).aggregate_id
    for url in ("/api/dashboard", "/api/dashboard/summary"):
        [row] = [e for e in client.get(url, headers=H("actor-cco")).json()["recent_events"] if e["aggregate_id"] == about]
        assert datetime.fromisoformat(row["at"].replace("Z", "+00:00")) == recorded, url
