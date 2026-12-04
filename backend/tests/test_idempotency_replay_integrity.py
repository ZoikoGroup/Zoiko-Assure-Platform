"""Idempotency persistence and replay integrity for determination attestation and challenge, and for evaluation requests
(engines/idempotency.py).

Evaluation requests (APP-REQ-016 "Evaluation requests ... MUST be idempotent under retries and concurrency"; APP §06 "exact
replay returns the previously committed evaluation response or equivalent reference"; ZA-API-001 §08): without a key
nothing changed, and that included a retry of a request that left effective_at and record_cutoff_seq to their defaults
recording a second evaluation, because the first evaluation's own write moved the watermark. POST
/applicability/evaluations now takes the optional Idempotency-Key with the engine's semantics: a retry replays the
committed evaluation, another request under the key is 409 idempotency_conflict, keys are per tenant and operation and
never expire, a concurrent duplicate waits (PostgreSQL), and a failed request records no key. Fact writes and
evaluate-all do not take the key (they are not part of this change).

Persistence: platform_idempotency_record is unique on (tenant, operation, key), tenant-isolated by row-level security,
written in the action's own transaction; concurrent duplicates serialise on an advisory lock over the same scope.
Replay: the committed result, not the records as they are now. An attestation's determination and obligation revisions
were current when it committed (record_to_seq null); a later revision closes them in record time, which the replay used to
report as part of the original response. Challenges and attestations are not changed after commit.

What the storage cannot give: the response itself is not stored (result_ref only), and on PostgreSQL nothing stops an
UPDATE of a determination, obligation or challenge row or of the key record; the replay is the committed result only as
long as those rows are not altered and the serialisation is unchanged. Exact replay independent of current rows needs an
immutable response snapshot (a schema change, not made here). The key stays optional. Runs on SQLite and PostgreSQL 17;
concurrency on PostgreSQL only.
"""
from __future__ import annotations

import secrets
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from conftest import H, add_principal, attest_pins, attest_pins_db
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"IRI-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, TB = f"tenant-iria-{TAG.lower()}", f"tenant-irib-{TAG.lower()}"
CCO, CCO_B = f"iri-cco-{TAG.lower()}", f"irib-cco-{TAG.lower()}"
CONTROL = f"CTRL-{TAG}-IRI"
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
BASIS = "Board delegation IRI"
S: dict = {}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


# ------------------------------------------------------------------------------------------------ pure
def test_request_hashes_are_deterministic_and_bind_every_material_field():
    from app.engines.idempotency import request_hash
    base = {"determination_lineage_id": "l1", "decision": "ADOPT", "authority_basis": "Board", "reason": None,
            "revision_id": None, "evaluation_id": None}
    assert request_hash(base) == request_hash(dict(reversed(list(base.items())))) == request_hash(dict(base))
    changed = {k: request_hash({**base, k: v}) for k, v in (("determination_lineage_id", "l2"), ("decision", "REJECT"),
                                                          ("authority_basis", "Other"), ("reason", "r"),
                                                          ("revision_id", "x"), ("evaluation_id", "y"))}
    assert len(set(changed.values()) | {request_hash(base)}) == 7  # every field is material
    assert request_hash({**base, "authority_basis": "Délégation"}) == request_hash({**base, "authority_basis": "Délégation"})


# ------------------------------------------------------------------------------------------------ world
def _ast(t: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": f"{t}_{nid}", "operator": "EQ", "source_mappings": [f"sm_{t}_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{t}_{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{t}_{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        pred("eu", EU, "BOOLEAN", True), pred("kind", KIND, "ENUM", "CREDIT_INSTITUTION")]}


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import ControlDefinition, Instrument, ObligationDefinition, Tenant
    S["client"] = client
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Replay Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(ControlDefinition(key=CONTROL, title="Replay control", objective="Probe.", category="RISK_MANAGEMENT"))
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="IRI CCO", roles=["CCO"])
        add_principal(db, actor_id=CCO_B, tenant_id=TB, actor_type="HUMAN", display_name="IRI CCO B", roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Replay Act",
        "locator": f"OJ L {TAG}/iri", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    source = src.json()
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": source["source_id"], "instrument_identifier": INSTR, "requirement_key": f"IRI-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code == 201, rv.text
    rv = rv.json()
    assert client.post(f"/api/catalog/requirements/{rv['requirement_version_id']}/verify", headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"IRI_{TAG}", title="Replay obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in rv["provisions"]], subject_type="LEGAL_ENTITY",
                                 coverage_mode="ENCODED", schedule_kind="CONTINUOUS", material=True,
                                 satisfaction_template={"node_type": "CONTROL", "node_id": "c", "control_key": CONTROL})
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    t, p = secrets.token_hex(3), rv["provisions"][0]

    def m(sid):
        return {"source_mapping_id": sid, "requirement_version_id": rv["requirement_version_id"],
                "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
                "source_fingerprint": source["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}

    def vec(vid, cls, eu, kind, out):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
                "facts": {EU: eu, KIND: kind}, "expected_outcome": out}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(t), "valid_from": "2025-01-01",
        "change_class": "EXECUTABLE_OUTCOME",
        "golden_vectors": [vec("P", "POSITIVE", True, "CREDIT_INSTITUTION", "APPLIES"),
                           vec("N", "NEGATIVE", False, "CREDIT_INSTITUTION", "DOES_NOT_APPLY"),
                           vec("U", "UNKNOWN", True, {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")],
        "source_mappings": [m(f"sm_{t}_root"), m(f"sm_{t}_eu"), m(f"sm_{t}_kind")]})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE), json={"label": f"iri-{TAG}", "changelog": "iri"})
    assert r.status_code == 200, r.text
    return True


def _proposed(name, tenant=TA, actor=CCO) -> dict:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid = f"s-{name}-{TAG.lower()}"[:36]
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"e-{sid}"[:36], tenant_id=tenant, legal_name=f"{name} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=sid))
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=f"e-{sid}"[:36], subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    for key, value in ((EU, True), (KIND, "CREDIT_INSTITUTION")):
        _fact(sid, key, value, actor=actor)
    ev = S["client"].post("/api/applicability/evaluations", headers=H(actor),
                          json={"subject_id": sid, "obligation_definition_id": S["odef"]})
    assert ev.status_code == 200 and ev.json()["current_determination"]["state"] == "PROPOSED", ev.text
    return {"sid": sid, "lineage": ev.json()["current_determination"]["lineage_id"], "actor": actor}


def _fact(sid, key, value, *, actor=CCO, change=False):
    body = {"fact_key": key, "value": value, "valid_from": (NOW() - timedelta(days=1 if change else 40)).isoformat()}
    if change:
        body |= {"change_kind": "PROSPECTIVE_CHANGE", "reason": "Changed"}
    r = S["client"].post(f"/api/subjects/{sid}/facts", headers=H(actor), json=body)
    assert r.status_code == 200, r.text


def _flag(x, kind):
    """A newer evaluation with another result flags the adopted determination; returns its current revision ID."""
    _fact(x["sid"], KIND, kind, actor=x["actor"], change=True)
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination
    with AdminSession() as db:
        [cur] = db.execute(select(ApplicabilityDetermination).where(
            ApplicabilityDetermination.lineage_id == x["lineage"],
            ApplicabilityDetermination.record_to_seq.is_(None))).scalars().all()
        assert cur.needs_review, cur.state
        return cur.revision_id


def _post(lineage, path, body, key=None, actor=CCO):
    return S["client"].post(f"/api/applicability/determinations/{lineage}/{path}",
                            headers={**H(actor), **({"Idempotency-Key": key} if key else {})}, json=body)


_SENT_PINS: dict = {}


def _attest(lineage, key=None, actor=CCO, **extra):
    """An attestation pinned with the revision the actor reads as current and the evaluation it rests on (both required);
    `extra` may name other pins. A keyed request repeats the pins it was first sent with, as a client retrying the same
    request does, so a retry after the determination moved on is still the same request."""
    pins = _SENT_PINS.get((lineage, key)) if key else None
    if pins is None:
        pins = {**attest_pins(S["client"], H(actor), lineage), **{k: v for k, v in extra.items()
                                                                   if k in ("revision_id", "evaluation_id")}}
        if key:
            _SENT_PINS[(lineage, key)] = pins
    return _post(lineage, "attest", {"decision": "ADOPT", "authority_basis": BASIS, **pins, **extra}, key, actor)


def _challenge(lineage, key=None, actor=CCO, detail="The entity type is wrong"):
    return _post(lineage, "challenge", {"challenge_class": "FACT_WRONG", "detail": detail}, key, actor)


def _keys(key, tenant=None) -> int:
    from app.db import admin_engine
    q = "SELECT count(*) FROM platform_idempotency_record WHERE idempotency_key = :k" + (" AND tenant_id = :t" if tenant else "")
    with admin_engine.connect() as c:
        return c.execute(text(q), {"k": key, "t": tenant}).scalar()


def _writes(lineage) -> tuple:
    from app.db import admin_engine
    with admin_engine.connect() as c:
        def one(sql):
            return c.execute(text(sql), {"l": lineage}).scalar()
        return (one("SELECT count(*) FROM governance_attestation a JOIN applicability_determination_revision d "
                    "ON d.revision_id = a.target_revision_id WHERE d.lineage_id = :l"),
                one("SELECT count(*) FROM applicability_determination_challenge WHERE determination_lineage_id = :l"),
                one("SELECT count(*) FROM platform_audit_event WHERE object_id = :l"),
                one("SELECT count(*) FROM platform_outbox_event WHERE aggregate_id = :l"))


# ------------------------------------------------------------------------------------------------ replay integrity
def test_replay_after_a_later_obligation_revision_returns_the_original_result(client, world):
    """The attestation's determination and obligation revisions are superseded by a re-adoption (ADOPTED -> ADOPTED);
    the replay still answers what was committed (both current, record_to_seq null) and writes nothing."""
    x = _proposed("replay-revision")
    key = f"rev-{secrets.token_hex(8)}"
    original = _attest(x["lineage"], key)
    assert original.status_code == 200, original.text
    from app.db import AdminSession
    from app.engines.facts import assert_fact
    from app.models import FactDefinition, Subject
    with AdminSession() as db:  # an UNCERTAIN evaluation flags the adoption; the facts come back; it is re-adopted
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == KIND)).scalars().one()
        assert_fact(db, tenant_id=TA, subject=db.get(Subject, x["sid"]), fd=fd, value=None, valid_from=NOW() - timedelta(days=2),
                    valid_to=None, provenance_class="P3_CUSTOMER_ATTESTED", source_ref=None, actor_id=CCO,
                    change_kind="WITHDRAWAL", reason="Pending")
        db.commit()
    assert client.post("/api/applicability/evaluations", headers=H(CCO), json={
        "subject_id": x["sid"], "obligation_definition_id": S["odef"]}).json()["outcome"] == "UNCERTAIN"
    _fact(x["sid"], KIND, "CREDIT_INSTITUTION", change=True)
    assert _attest(x["lineage"]).status_code == 200  # a new obligation revision supersedes the original one
    before = db_fingerprint()
    replay = _attest(x["lineage"], key)
    assert replay.status_code == 200 and replay.json() == original.json(), (replay.json(), original.json())
    assert db_fingerprint() == before


def test_replay_after_closure_and_reopening_returns_the_original_result(client, world):
    x = _proposed("replay-close")
    key = f"close-{secrets.token_hex(8)}"
    original = _attest(x["lineage"], key)
    assert original.status_code == 200, original.text
    assert _attest(x["lineage"], revision_id=_flag(x, "PAYMENT_INSTITUTION")).status_code == 200   # CLOSED
    assert _attest(x["lineage"], revision_id=_flag(x, "CREDIT_INSTITUTION")).status_code == 200    # ADOPTED again
    before = db_fingerprint()
    replay = _attest(x["lineage"], key)
    assert replay.status_code == 200 and replay.json() == original.json(), (replay.json(), original.json())
    assert db_fingerprint() == before
    # A closing attestation's replay has no obligation, as its original response.
    y = _proposed("replay-closing")
    assert _attest(y["lineage"]).status_code == 200
    ckey = f"closing-{secrets.token_hex(8)}"
    closing = _attest(y["lineage"], ckey, revision_id=_flag(y, "PAYMENT_INSTITUTION"))
    assert closing.status_code == 200 and closing.json()["obligation"] is None
    assert _attest(y["lineage"], revision_id=_flag(y, "CREDIT_INSTITUTION")).status_code == 200
    assert _attest(y["lineage"], ckey, revision_id=closing.json()["attestation"]["target_revision_id"]).json() == closing.json()


def test_challenge_replays_are_unaffected_by_later_challenges_and_attestation(client, world):
    x = _proposed("replay-challenge")
    key = f"ch-{secrets.token_hex(8)}"
    original = _challenge(x["lineage"], key)  # PROPOSED -> IN_REVIEW
    assert original.status_code == 200, original.text
    assert _challenge(x["lineage"], detail="Another point").status_code == 200   # another challenge
    assert _attest(x["lineage"]).status_code == 200                              # then adopted
    before, writes = db_fingerprint(), _writes(x["lineage"])
    replay = _challenge(x["lineage"], key)
    assert replay.status_code == 200 and replay.json() == original.json()
    assert db_fingerprint() == before and _writes(x["lineage"]) == writes  # no second IN_REVIEW, record or event


def test_a_lost_response_is_recovered_as_committed_even_after_later_changes(client, world, monkeypatch):
    from app.routers import applicability as router
    x = _proposed("replay-lost")
    key = f"lost-{secrets.token_hex(8)}"
    real, calls = router.to_dict, []

    def fail_once(obj):
        if not calls:
            calls.append(obj)
            raise RuntimeError("simulated failure after commit, before the response")
        return real(obj)
    monkeypatch.setattr(router, "to_dict", fail_once)
    with pytest.raises(RuntimeError):
        _attest(x["lineage"], key)
    monkeypatch.undo()
    first = _attest(x["lineage"], key)  # the committed result, recovered
    assert first.status_code == 200 and first.json()["determination"]["record_to_seq"] is None
    assert _attest(x["lineage"], revision_id=_flag(x, "PAYMENT_INSTITUTION")).status_code == 200  # closed later
    assert _attest(x["lineage"], key).json() == first.json()
    assert _writes(x["lineage"])[0] == 2 and _keys(key) == 1  # the original adoption and the closure: one each


# ------------------------------------------------------------------------------------------------ persistence integrity
def test_keys_are_scoped_by_tenant_and_operation(client, world):
    key = f"scope-{secrets.token_hex(8)}"
    a = _proposed("scope-a")
    b = _proposed("scope-b", TB, CCO_B)
    ra = _attest(a["lineage"], key)
    rb = _attest(b["lineage"], key, actor=CCO_B)  # another organisation, the same key: its own attestation
    assert ra.status_code == rb.status_code == 200
    assert ra.json()["attestation"]["attestation_id"] != rb.json()["attestation"]["attestation_id"]
    assert (_keys(key, TA), _keys(key, TB)) == (1, 1)
    before = db_fingerprint()
    # Never a replay of another organisation's result: B's key names B's request, so A's determination is a conflict.
    leak = _attest(a["lineage"], key, actor=CCO_B)
    assert leak.status_code == 409 and leak.json()["detail"]["error"] == "idempotency_conflict", leak.text
    assert "attestation" not in leak.text
    assert db_fingerprint() == before
    # Another operation is another scope, in both directions.
    c = _proposed("scope-c")
    ck = f"scope-op-{secrets.token_hex(8)}"
    assert _challenge(c["lineage"], ck).status_code == 200
    adopted = _attest(c["lineage"], ck)
    assert adopted.status_code == 200 and adopted.json()["determination"]["state"] == "ADOPTED"
    assert _challenge(a["lineage"], key).status_code == 200  # the attest key, used for a challenge
    assert _keys(ck) == 2 and _keys(key, TA) == 2


def test_a_database_error_before_commit_leaves_no_key_and_the_retry_commits_once(client, world, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.engines import idempotency
    x = _proposed("db-failure")
    key = f"dbfail-{secrets.token_hex(8)}"
    real = idempotency.remember

    def remember_then_fail(*a, **k):
        real(*a, **k)  # the key row is written (flushed) in the transaction, then the database fails
        raise OperationalError("COMMIT", {}, Exception("simulated database failure before commit"))
    monkeypatch.setattr(idempotency, "remember", remember_then_fail)
    before = db_fingerprint()
    with pytest.raises(OperationalError):
        _attest(x["lineage"], key)
    assert db_fingerprint() == before and _keys(key) == 0  # no orphaned key, attestation, audit row or event
    monkeypatch.undo()
    first, again = _attest(x["lineage"], key), _attest(x["lineage"], key)
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    assert _writes(x["lineage"])[0] == 1 and _keys(key) == 1


def test_an_error_in_the_actions_own_rows_is_never_reported_as_an_idempotency_conflict(client, world, monkeypatch):
    """The key's insert is flushed with the action's pending audit and outbox rows; any integrity error among them was
    caught as the key's own and answered 409 idempotency_conflict (only when a key was sent). It is the action's error
    and propagates as without a key; nothing is written; the retry commits once."""
    from sqlalchemy.exc import IntegrityError

    from app.engines import applicability as appl
    x = _proposed("own-row-error")
    key = f"own-{secrets.token_hex(8)}"
    real = appl.emit

    def broken_event(*a, **k):
        ev = real(*a, **k)
        if k.get("event_type") == "determination.adopted":
            ev.event_type = None  # NOT NULL: the action's own row fails at the next flush
        return ev
    monkeypatch.setattr(appl, "emit", broken_event)
    before = db_fingerprint()
    with pytest.raises(IntegrityError):
        _attest(x["lineage"], key)
    with pytest.raises(IntegrityError):
        _attest(x["lineage"])  # the same failure without a key, for comparison
    assert db_fingerprint() == before and _keys(key) == 0
    monkeypatch.undo()
    assert _attest(x["lineage"], key).status_code == 200 and _writes(x["lineage"])[0] == 1


# ------------------------------------------------------------------------------------------------ evaluation requests
EVALUATE = "POST /applicability/evaluations"  # the key's operation class (routers/applicability.EVALUATE_OPERATION)


def _evaluable(name, tenant=TA, actor=CCO) -> str:
    """A legal entity subject of `tenant` with both rule facts recorded (an evaluation APPLIES) and no evaluation yet."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid = f"s-{name}-{TAG.lower()}"[:36]
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"e-{sid}"[:36], tenant_id=tenant, legal_name=f"{name} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=sid))
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=f"e-{sid}"[:36], subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    for key, value in ((EU, True), (KIND, "CREDIT_INSTITUTION")):
        _fact(sid, key, value, actor=actor)
    return sid


def _evaluate(sid, key=None, actor=CCO, **body):
    return S["client"].post("/api/applicability/evaluations",
                            headers={**H(actor), **({"Idempotency-Key": key} if key else {})},
                            json={"subject_id": sid, "obligation_definition_id": S["odef"], **body})


def _evaluations(sid) -> int:
    from app.db import admin_engine
    with admin_engine.connect() as c:
        return c.execute(text("SELECT count(*) FROM applicability_evaluation WHERE subject_id = :s"), {"s": sid}).scalar()


def _evaluation_keys(evaluation_ids) -> int:
    """Idempotency records of the evaluation operation that name any of `evaluation_ids`."""
    from app.db import admin_engine
    with admin_engine.connect() as c:
        return sum(c.execute(text("SELECT count(*) FROM platform_idempotency_record WHERE operation_code = :o "
                                  "AND result_ref = :r"), {"o": EVALUATE, "r": i}).scalar() for i in evaluation_ids)


def test_an_evaluation_request_without_a_key_is_unchanged(client, world):
    """No key, no change: a request pinned to a record cutoff collapses onto the same evaluation by its evaluation_key; a
    retry left to the defaults is evaluated again at the moved watermark and recorded as another evaluation (what the key
    exists to prevent); no idempotency record is written; a keyed response has exactly the same fields."""
    sid = _evaluable("ev-nokey")
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        pinned = current_watermark(db)["record_seq"]
    at = (NOW() - timedelta(days=1)).isoformat()
    a = _evaluate(sid, record_cutoff_seq=pinned, effective_at=at)
    b = _evaluate(sid, record_cutoff_seq=pinned, effective_at=at)
    assert a.status_code == b.status_code == 200 and a.json()["evaluation_id"] == b.json()["evaluation_id"]
    c, d = _evaluate(sid), _evaluate(sid)
    assert c.status_code == d.status_code == 200
    assert len({a.json()["evaluation_id"], c.json()["evaluation_id"], d.json()["evaluation_id"]}) == 3
    assert _evaluations(sid) == 3
    assert _evaluation_keys([a.json()["evaluation_id"], c.json()["evaluation_id"], d.json()["evaluation_id"]]) == 0
    keyed = _evaluate(_evaluable("ev-nokey-shape"), f"shape-{secrets.token_hex(8)}")
    assert keyed.status_code == 200 and set(keyed.json()) == set(c.json())


def test_a_retry_with_the_same_key_replays_the_committed_evaluation(client, world):
    """The request leaves effective_at and the record cutoff to their defaults (the retry that used to record a second
    evaluation). The retry returns the same response, byte for byte, and writes nothing. After the facts change (the
    fact write re-evaluates the subject itself), the retry still returns the committed evaluation, not a new answer: the
    evaluation is immutable; its current_determination is the determination as it is now, as on any read of it."""
    sid = _evaluable("ev-replay")
    key = f"ev-replay-{secrets.token_hex(8)}"
    first = _evaluate(sid, key)
    assert first.status_code == 200 and first.json()["outcome"] == "APPLIES", first.text
    before = db_fingerprint()
    again = _evaluate(sid, key)
    assert again.status_code == 200 and again.text == first.text
    assert db_fingerprint() == before and _evaluations(sid) == 1 and _keys(key, TA) == 1
    _fact(sid, KIND, "PAYMENT_INSTITUTION", change=True)  # the subject's own re-evaluation (FACT_CHANGED)
    count = _evaluations(sid)
    later = _evaluate(sid, key)
    assert later.status_code == 200 and _evaluations(sid) == count and _keys(key, TA) == 1
    committed = {k: v for k, v in first.json().items() if k != "current_determination"}
    assert {k: v for k, v in later.json().items() if k != "current_determination"} == committed
    assert later.json()["outcome"] == "APPLIES" and _evaluate(sid).json()["outcome"] == "DOES_NOT_APPLY"


def test_the_same_key_with_another_request_is_a_conflict_and_records_nothing(client, world):
    """Another trigger, effective instant, record cutoff or subject under a used key: 409 idempotency_conflict, nothing
    written. The same instant written with another offset is the same request (the evaluation reads it in UTC)."""
    sid, other = _evaluable("ev-conflict"), _evaluable("ev-conflict-2")
    key = f"ev-conflict-{secrets.token_hex(8)}"
    at = "2026-06-01T12:00:00+00:00"
    first = _evaluate(sid, key, effective_at=at)
    assert first.status_code == 200, first.text
    same = _evaluate(sid, key, effective_at="2026-06-01T14:00:00+02:00")
    assert same.status_code == 200 and same.json()["evaluation_id"] == first.json()["evaluation_id"]
    before = db_fingerprint()
    for changed in ({"effective_at": at, "trigger": "SCHEDULED_REVIEW"}, {"effective_at": "2026-06-01T12:00:01+00:00"},
                    {"effective_at": at, "record_cutoff_seq": 1}):
        r = _evaluate(sid, key, **changed)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "idempotency_conflict", (changed, r.text)
    r = _evaluate(other, key, effective_at=at)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "idempotency_conflict", r.text
    assert db_fingerprint() == before and _evaluations(sid) == 1 and _evaluations(other) == 0


def test_evaluation_keys_are_independent_per_organisation(client, world):
    """One key in two organisations: two independent evaluations and two records, never a replay or a conflict across
    them. Another organisation's subject under the key is not found (404) before the key is looked at: nothing of the
    other organisation's evaluation is returned and nothing is written."""
    a, b = _evaluable("ev-org-a"), _evaluable("ev-org-b", TB, CCO_B)
    key = f"ev-org-{secrets.token_hex(8)}"
    ra = _evaluate(a, key)
    rb = _evaluate(b, key, actor=CCO_B)  # the same key, another request: B's own evaluation, not A's conflict
    assert ra.status_code == rb.status_code == 200 and ra.json()["evaluation_id"] != rb.json()["evaluation_id"]
    assert (_keys(key, TA), _keys(key, TB)) == (1, 1)
    before = db_fingerprint()
    leak = _evaluate(a, key, actor=CCO_B)
    assert leak.status_code == 404 and ra.json()["evaluation_id"] not in leak.text, leak.text
    assert db_fingerprint() == before and (_keys(key, TA), _keys(key, TB)) == (1, 1)
    assert _evaluate(b, key, actor=CCO_B).json()["evaluation_id"] == rb.json()["evaluation_id"]  # B's replay is B's


def test_a_failed_evaluation_records_no_key_and_its_retry_evaluates_once(client, world, monkeypatch):
    """A refused evaluation (no rule version in force on the instant: 409 RULE_NOT_EFFECTIVE) records no key, so its
    retry is refused the same way, not as a conflict. A database failure after the key is written rolls both back; the
    retry then evaluates once and the next retry replays it."""
    from sqlalchemy.exc import OperationalError

    from app.engines import idempotency
    sid = _evaluable("ev-failure")
    key = f"ev-fail-{secrets.token_hex(8)}"
    before = db_fingerprint()
    for _ in range(2):
        r = _evaluate(sid, key, effective_at="2020-01-01T00:00:00+00:00")
        assert r.status_code == 409 and r.json()["detail"]["error"] == "RULE_NOT_EFFECTIVE", r.text
    assert db_fingerprint() == before and _keys(key) == 0
    real = idempotency.remember

    def remember_then_fail(*a, **k):
        real(*a, **k)  # the key row is written (flushed) with the evaluation, then the database fails
        raise OperationalError("COMMIT", {}, Exception("simulated database failure before commit"))
    monkeypatch.setattr(idempotency, "remember", remember_then_fail)
    with pytest.raises(OperationalError):
        _evaluate(sid, key)
    assert db_fingerprint() == before and _keys(key) == 0 and _evaluations(sid) == 0
    monkeypatch.undo()
    first, again = _evaluate(sid, key), _evaluate(sid, key)
    assert first.status_code == again.status_code == 200 and first.text == again.text
    assert _evaluations(sid) == 1 and _keys(key) == 1


def test_an_evaluation_key_does_not_expire(client, world):
    """Retention is unchanged: the engine keeps keys and never expires them (no expiry exists), so a key recorded long
    ago still replays its evaluation and is not removed or replaced."""
    sid = _evaluable("ev-retention")
    key = f"ev-keep-{secrets.token_hex(8)}"
    first = _evaluate(sid, key)
    from sqlalchemy import update

    from app.db import AdminSession
    from app.models import IdempotencyRecord
    with AdminSession() as db:  # through the column's own type, so the timestamp binds as on every other write
        aged = db.execute(update(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == key)
                          .values(created_at=NOW() - timedelta(days=3650))).rowcount
        db.commit()
    assert aged == 1
    again = _evaluate(sid, key)
    assert again.status_code == 200 and again.text == first.text and _evaluations(sid) == 1 and _keys(key) == 1


def test_fact_writes_and_evaluate_all_do_not_take_the_key(client, world):
    """Scope: only POST /applicability/evaluations takes the key in this change. A fact write and evaluate-all sent with
    an Idempotency-Key behave exactly as without one (each request is processed and no key is recorded); idempotent fact
    writes and evaluate-all remain open (APP-REQ-016 fact writes, TASK-021)."""
    from app.db import admin_engine
    sid = _evaluable("ev-scope")
    key = f"ev-scope-{secrets.token_hex(8)}"
    body = {"fact_key": "entity.microenterprise", "value": False, "valid_from": (NOW() - timedelta(days=5)).isoformat()}
    for _ in range(2):
        r = S["client"].post(f"/api/subjects/{sid}/facts", headers={**H(CCO), "Idempotency-Key": key}, json=body)
        assert r.status_code == 200 and r.json()["revisions"], r.text
    with admin_engine.connect() as c:
        revisions = c.execute(text("SELECT count(*) FROM applicability_fact_assertion_revision r "
                                   "JOIN catalog_fact_definition d ON d.fact_definition_id = r.fact_definition_id "
                                   "WHERE r.subject_id = :s AND d.key = 'entity.microenterprise'"), {"s": sid}).scalar()
    assert revisions == 2 and _keys(key) == 0
    r = S["client"].post(f"/api/applicability/evaluate-all?subject_id={sid}", headers={**H(CCO), "Idempotency-Key": key})
    assert r.status_code == 200 and _keys(key) == 0 and _evaluations(sid) >= 1


# ------------------------------------------------------------------------------------------------ concurrency (PostgreSQL 17)
@pytest.fixture
def pg(world):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # advisory locks and concurrent transactions; reason required by the CI gate
    return True


def _engine_attest(lineage, key, tenant=TA, actor=CCO, basis=BASIS):
    from app.db import SessionLocal, set_principal
    from app.engines import applicability as appl
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, tenant, actor)
        r = appl.attest(db, ctx=Ctx(db=db, actor=db.get(Actor, actor)), determination_lineage_id=lineage,
                        decision="ADOPT", authority_basis=basis, idempotency_key=key,
                        **attest_pins_db(db, tenant, lineage))
        db.commit()
        return r["attestation"].attestation_id


def _race(monkeypatch, first, second, hold: str = "_activate_obligation"):
    """`first` runs in thread A and is held inside engines/applicability.`hold` (by default _activate_obligation: after the
    key lock, the decision lock and the record sequence); `second` runs in thread B. Returns both results and whether B
    was still waiting while A was held."""
    from app.engines import applicability as appl
    held, release = threading.Event(), threading.Event()
    real = getattr(appl, hold)

    def holding(*a, **k):
        if threading.current_thread().name == "A":
            held.set()
            assert release.wait(30)
        return real(*a, **k)
    monkeypatch.setattr(appl, hold, holding)
    out = {}

    def run(name, fn):
        try:
            out[name] = ("ok", fn())
        except HTTPException as e:
            out[name] = (e.status_code, e.detail)
        except Exception as e:  # noqa: BLE001 - reported by the assertions
            out[name] = ("error", repr(e))
    a = threading.Thread(target=run, args=("A", first), name="A")
    a.start()
    assert held.wait(30), "thread A never reached the critical section"
    b = threading.Thread(target=run, args=("B", second), name="B")
    b.start()
    b.join(1.5)
    waited = b.is_alive()
    release.set()
    a.join(60)
    b.join(60)
    return out, waited


def test_concurrent_conflicting_requests_with_one_key_commit_one_and_refuse_the_other(client, world, pg, monkeypatch):
    x = _proposed("race-conflict")
    key = f"race-{secrets.token_hex(8)}"
    out, waited = _race(monkeypatch, lambda: _engine_attest(x["lineage"], key),
                        lambda: _engine_attest(x["lineage"], key, basis="Another delegation"))
    assert waited and out["A"][0] == "ok", out
    assert out["B"][0] == 409 and out["B"][1]["error"] == "idempotency_conflict", out  # decided on the key, after A
    assert _writes(x["lineage"])[0] == 1 and _keys(key) == 1


def test_one_key_in_two_organisations_concurrently_is_two_independent_requests(client, world, pg, monkeypatch):
    key = f"race-tenants-{secrets.token_hex(8)}"
    a = _proposed("race-tenant-a")
    b = _proposed("race-tenant-b", TB, CCO_B)
    out, _ = _race(monkeypatch, lambda: _engine_attest(a["lineage"], key),
                   lambda: _engine_attest(b["lineage"], key, TB, CCO_B))
    assert out["A"][0] == out["B"][0] == "ok" and out["A"][1] != out["B"][1], out
    assert (_keys(key, TA), _keys(key, TB)) == (1, 1)


def _router_evaluate(sid, key, tenant=TA, actor=CCO, **body) -> str:
    """POST /applicability/evaluations as the route runs it, in this thread's own session (as _engine_attest)."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.routers.applicability import EvalIn, request_evaluation
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, tenant, actor)
        out = request_evaluation(EvalIn(subject_id=sid, obligation_definition_id=S["odef"], **body),
                                 ctx=Ctx(db=db, actor=db.get(Actor, actor)), idempotency_key=key)
        return out["evaluation_id"]


def test_concurrent_identical_evaluations_with_one_key_record_one(client, world, pg, monkeypatch):
    """A is held after recording its evaluation (inside _derive, under the key lock); B, the same request under the same
    key, waits on the key and then replays A's evaluation. Without the key handling B evaluated again at the moved
    watermark and recorded a second evaluation."""
    sid = _evaluable("ev-race-same")
    key = f"ev-race-{secrets.token_hex(8)}"
    out, waited = _race(monkeypatch, lambda: _router_evaluate(sid, key), lambda: _router_evaluate(sid, key),
                        hold="_derive")
    assert waited and out["A"][0] == out["B"][0] == "ok" and out["A"][1] == out["B"][1], out
    assert _evaluations(sid) == 1 and _keys(key, TA) == 1


def test_concurrent_different_evaluations_with_one_key_commit_one_and_refuse_the_other(client, world, pg, monkeypatch):
    sid = _evaluable("ev-race-conflict")
    key = f"ev-race-c-{secrets.token_hex(8)}"
    out, waited = _race(monkeypatch, lambda: _router_evaluate(sid, key),
                        lambda: _router_evaluate(sid, key, trigger="SCHEDULED_REVIEW"), hold="_derive")
    assert waited and out["A"][0] == "ok", out
    assert out["B"][0] == 409 and out["B"][1]["error"] == "idempotency_conflict", out  # decided on the key, after A
    assert _evaluations(sid) == 1 and _keys(key, TA) == 1


def test_one_evaluation_key_in_two_organisations_concurrently_is_two_independent_requests(client, world, pg,
                                                                                          monkeypatch):
    key = f"ev-race-org-{secrets.token_hex(8)}"
    a, b = _evaluable("ev-race-org-a"), _evaluable("ev-race-org-b", TB, CCO_B)
    out, _ = _race(monkeypatch, lambda: _router_evaluate(a, key), lambda: _router_evaluate(b, key, TB, CCO_B),
                   hold="_derive")
    assert out["A"][0] == out["B"][0] == "ok" and out["A"][1] != out["B"][1], out
    assert (_keys(key, TA), _keys(key, TB)) == (1, 1) and _evaluations(a) == _evaluations(b) == 1
