"""An attestation names the exact determination revision it decides and the evaluation the decision rests on: both pins
are required, and nothing falls back to the current state when one is missing.

Authority: implemented under the project head's task-specific authorisation (3 December 2026) of mandatory attestation
pins; ZA-APP-001 and ZA-API-001 are still "Proposed for G1 ... lock", so this is not formal approval of either. Sources:
APP §12 "POST /determinations/{id}/attest: Adopt/reject exact determination revision"; APP §13 "Material attestation
requires named human actor, ... authority basis and exact determination revision"; APP §16 "stale/superseded revision
cannot be silently attested"; the APP §09 attestation statement "based on ApplicabilityEvaluation [ID]"; ZA-API-001 §14
"Idempotency-Key + target ETag/revision".

What a pin must equal is the existing engine rule (engines/applicability.attest), not a new one: the revision pin is the
current revision of the lineage; the evaluation pin is that revision's own evaluation, except for an ADOPTED revision
flagged for review, which is re-decided on the latest evaluation of its subject and obligation definition. Refusals use
the codes the endpoint already has: a missing, empty, null or over-long pin is FastAPI's request-validation 422; a blank
one is a 422 sentence, as a blank authority basis is; any other value that is not the pin the engine would use is 409
STALE_DETERMINATION_REVISION / STALE_EVALUATION, whether it is stale, unknown or another context's. Telling unknown,
foreign and stale apart would need codes no spec defines (and would answer whether another organisation's identifier
exists), so none is invented. Runs on SQLite and PostgreSQL 17; the concurrent case on PostgreSQL only.
"""
from __future__ import annotations

import secrets
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"AMP-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, TB = f"tenant-ampa-{TAG.lower()}", f"tenant-ampb-{TAG.lower()}"
CCO, CCO_B = f"ampa-cco-{TAG.lower()}", f"ampb-cco-{TAG.lower()}"
CONTROL = f"CTRL-{TAG}-AMP"
EU, KIND = "entity.established_in_eu", "entity.financial_entity_type"
BASIS = "Board delegation AMP"
S: dict = {}
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
STALE_REVISION = ("STALE_DETERMINATION_REVISION", "current_revision_id", "message")
STALE_EVALUATION = ("STALE_EVALUATION", "evaluation_id", "message")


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
        db.add(Instrument(identifier=INSTR, title="Pinned attestation instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(ControlDefinition(key=CONTROL, title="Pinned attestation control", objective="Probe.", category="RISK_MANAGEMENT"))
        for tenant, actor, name in ((TA, CCO, "AMP CCO A"), (TB, CCO_B, "AMP CCO B")):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
            db.flush()
            add_principal(db, actor_id=actor, tenant_id=tenant, actor_type="HUMAN", display_name=name, roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Pinned Act",
        "locator": f"OJ L {TAG}/amp", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    source = src.json()
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": source["source_id"], "instrument_identifier": INSTR, "requirement_key": f"AMP-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code == 201, rv.text
    rv = rv.json()
    assert client.post(f"/api/catalog/requirements/{rv['requirement_version_id']}/verify", headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"AMP_{TAG}", title="Pinned attestation obligation", instrument_id=inst.instrument_id,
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
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE), json={"label": f"amp-{TAG}", "changelog": "amp"})
    assert r.status_code == 200, r.text
    return True


def _fact(sid, key, value, actor=CCO, *, change=False):
    body = {"fact_key": key, "value": value, "valid_from": (NOW() - timedelta(days=1 if change else 40)).isoformat()}
    if change:
        body |= {"change_kind": "PROSPECTIVE_CHANGE", "reason": "Changed"}
    r = S["client"].post(f"/api/subjects/{sid}/facts", headers=H(actor), json=body)
    assert r.status_code == 200, r.text


def _evaluate(sid, actor=CCO):
    r = S["client"].post("/api/applicability/evaluations", headers=H(actor),
                         json={"subject_id": sid, "obligation_definition_id": S["odef"]})
    assert r.status_code == 200, r.text
    return r.json()


def _proposed(name, tenant=TA, actor=CCO) -> dict:
    """A PROPOSED APPLIES determination. Its pins are read from the evaluation response, as the frontend reads them
    (`current_determination` of POST/GET /applicability/evaluations)."""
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
        _fact(sid, key, value, actor)
    ev = _evaluate(sid, actor)
    det = ev["current_determination"]
    assert (ev["outcome"], det["state"], det["evaluation_id"]) == ("APPLIES", "PROPOSED", ev["evaluation_id"]), det
    return {"sid": sid, "ev": ev, "lineage": det["lineage_id"],
            "pins": {"revision_id": det["revision_id"], "evaluation_id": det["evaluation_id"]}}


def _post(lineage, body, actor=CCO, key=None):
    return S["client"].post(f"/api/applicability/determinations/{lineage}/attest",
                            headers={**H(actor), **({"Idempotency-Key": key} if key else {})}, json=body)


def _attest(lineage, pins, decision="ADOPT", actor=CCO, key=None, **extra):
    return _post(lineage, {"decision": decision, "authority_basis": BASIS, **pins, **extra}, actor, key)


def _revisions(lineage):
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination as D
    with AdminSession() as db:
        return db.execute(select(D).where(D.lineage_id == lineage).order_by(D.record_from_seq)).scalars().all()


def _current(lineage):
    [cur] = [r for r in _revisions(lineage) if r.record_to_seq is None]
    return cur


def _newest_recorded_evaluation(sid):
    """The most recently recorded evaluation of the subject and definition, read from the table (not through the
    engine's selection): in these scenarios, the one that flagged the adopted determination for review."""
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation as E
    with AdminSession() as db:
        return db.execute(select(E.evaluation_id).where(E.subject_id == sid, E.obligation_definition_id == S["odef"])
                          .order_by(E.record_seq.desc())).scalars().first()


def _attestations(lineage):
    """The attestations of one determination lineage, oldest first, as stored."""
    from app.db import AdminSession
    from app.models import AdoptionAttestation as A
    from app.models import ApplicabilityDetermination as D
    with AdminSession() as db:
        ids = select(D.revision_id).where(D.lineage_id == lineage)
        return [{c.name: getattr(a, c.name) for c in A.__table__.columns}
                for a in db.execute(select(A).where(A.target_revision_id.in_(ids)).order_by(A.record_seq)).scalars()]


def _recorded_with(lineage, attestation) -> object:
    """The determination revision an attestation recorded (same lineage, same record sequence)."""
    [rev] = [r for r in _revisions(lineage) if r.record_from_seq == attestation["record_seq"]]
    return rev


def _coded(r, code, *keys):
    d = r.json().get("detail")
    return r.status_code == 409 and isinstance(d, dict) and d.get("error") == code and all(k in d for k in keys)


def _validation(r, field):
    d = r.json().get("detail")
    return r.status_code == 422 and isinstance(d, list) and any(field in e["loc"] for e in d)


def _flagged(x) -> dict:
    """Adopt `x`, then a newer DOES_NOT_APPLY evaluation flags the adopted determination for review. Returns the flagged
    revision, the evaluation it was adopted on and the newer evaluation that flagged it."""
    r = _attest(x["lineage"], x["pins"])
    assert r.status_code == 200, r.text
    adopted_on = r.json()["determination"]["evaluation_id"]
    _fact(x["sid"], KIND, "PAYMENT_INSTITUTION", change=True)
    cur = _current(x["lineage"])
    assert (cur.state, cur.needs_review, cur.evaluation_id) == ("ADOPTED", True, adopted_on)
    newer = _newest_recorded_evaluation(x["sid"])
    assert newer != adopted_on
    return {"revision": cur.revision_id, "adopted_on": adopted_on, "newer": newer}


# ------------------------------------------------------------------------------------------------ accepted
def test_an_attestation_with_both_pins_is_accepted_and_records_exactly_them(client, world):
    x = _proposed("both")
    r = _attest(x["lineage"], x["pins"])
    assert r.status_code == 200, r.text
    body = r.json()
    [att] = _attestations(x["lineage"])
    assert att["attestation_id"] == body["attestation"]["attestation_id"]
    # The revision pin is the revision the attestation targets; the evaluation pin is the evaluation of the determination
    # revision recorded with it, and the evaluation the signed statement names.
    assert att["target_revision_id"] == x["pins"]["revision_id"]
    recorded = _recorded_with(x["lineage"], att)
    assert (recorded.revision_id, recorded.state, recorded.evaluation_id) == (
        body["determination"]["revision_id"], "ADOPTED", x["pins"]["evaluation_id"])
    assert f"based on ApplicabilityEvaluation {x['pins']['evaluation_id']} " in att["statement"]
    assert body["obligation"]["determination_revision_id"] == recorded.revision_id


def test_the_frontend_request_is_accepted_as_it_sends_it(client, world):
    """frontend/components/AttestModal.tsx sends {decision, authority_basis, reason, revision_id, evaluation_id}, the pins
    taken from GET /applicability/determinations (or an evaluation's current_determination) as received."""
    x = _proposed("frontend")
    listed = client.get("/api/applicability/determinations", headers=H(CCO)).json()
    [det] = [d for d in listed if d["lineage_id"] == x["lineage"]]
    assert (det["revision_id"], det["evaluation_id"]) == (x["pins"]["revision_id"], x["pins"]["evaluation_id"])
    r = _post(x["lineage"], {"decision": "ADOPT", "authority_basis": BASIS, "reason": None,
                             "revision_id": det["revision_id"], "evaluation_id": det["evaluation_id"]})
    assert r.status_code == 200, r.text
    assert r.json()["determination"]["state"] == "ADOPTED"


def test_a_rejection_is_pinned_the_same_way(client, world):
    x = _proposed("reject")
    assert client.post(f"/api/applicability/determinations/{x['lineage']}/challenge", headers=H(CCO),
                       json={"challenge_class": "FACT_WRONG", "detail": "Kind is wrong"}).status_code == 200
    in_review = _current(x["lineage"])
    assert in_review.state == "IN_REVIEW" and in_review.revision_id != x["pins"]["revision_id"]
    # the PROPOSED revision the caller first read is superseded by the challenge: refused, nothing written
    before = db_fingerprint()
    stale = _attest(x["lineage"], x["pins"], "REJECT", reason="Declined")
    assert _coded(stale, *STALE_REVISION) and stale.json()["detail"]["current_revision_id"] == in_review.revision_id
    assert db_fingerprint() == before
    ok = _attest(x["lineage"], {"revision_id": in_review.revision_id, "evaluation_id": in_review.evaluation_id},
                 "REJECT", reason="Declined")
    assert ok.status_code == 200, ok.text
    [att] = _attestations(x["lineage"])
    assert (att["target_revision_id"], att["decision"]) == (in_review.revision_id, "DECLINED")
    assert _recorded_with(x["lineage"], att).evaluation_id == in_review.evaluation_id


# ------------------------------------------------------------------------------------------------ refused: missing / malformed
def test_a_missing_empty_or_malformed_pin_is_refused_and_writes_nothing(client, world):
    x = _proposed("malformed")
    p, rev, ev = x["lineage"], x["pins"]["revision_id"], x["pins"]["evaluation_id"]
    base = {"decision": "ADOPT", "authority_basis": BASIS}
    blank = ("revision_id is required (APP §12/§13: the exact determination revision and the evaluation the decision "
             "rests on)")
    cases = [
        ({**base, "evaluation_id": ev}, lambda r: _validation(r, "revision_id")),                     # revision missing
        ({**base, "revision_id": rev}, lambda r: _validation(r, "evaluation_id")),                    # evaluation missing
        (base, lambda r: _validation(r, "revision_id") and _validation(r, "evaluation_id")),          # both missing
        ({**base, "revision_id": "", "evaluation_id": ev}, lambda r: _validation(r, "revision_id")),  # empty
        ({**base, "revision_id": rev, "evaluation_id": ""}, lambda r: _validation(r, "evaluation_id")),
        ({**base, "revision_id": None, "evaluation_id": ev}, lambda r: _validation(r, "revision_id")),  # null
        ({**base, "revision_id": rev, "evaluation_id": None}, lambda r: _validation(r, "evaluation_id")),
        ({**base, "revision_id": 12345, "evaluation_id": ev}, lambda r: _validation(r, "revision_id")),  # not a string
        ({**base, "revision_id": rev, "evaluation_id": ["x"]}, lambda r: _validation(r, "evaluation_id")),
        ({**base, "revision_id": "r" * 37, "evaluation_id": ev}, lambda r: _validation(r, "revision_id")),  # too long
        ({**base, "revision_id": rev, "evaluation_id": "e" * 37}, lambda r: _validation(r, "evaluation_id")),
        ({**base, "revision_id": "   ", "evaluation_id": ev},                                          # blank
         lambda r: r.status_code == 422 and r.json()["detail"] == blank),
        ({**base, "revision_id": rev, "evaluation_id": "\t "},
         lambda r: r.status_code == 422 and r.json()["detail"].startswith("evaluation_id is required")),
        ({**base, "revision_id": " ", "evaluation_id": " "},
         lambda r: r.status_code == 422 and r.json()["detail"].startswith("revision_id and evaluation_id are required")),
        # well-formed strings that are not the pins: identifiers are compared exactly, as the engine always has
        ({**base, "revision_id": "not-a-revision", "evaluation_id": ev}, lambda r: _coded(r, *STALE_REVISION)),
        ({**base, "revision_id": rev.upper(), "evaluation_id": ev}, lambda r: _coded(r, *STALE_REVISION)),
        ({**base, "revision_id": rev, "evaluation_id": "not-an-evaluation"}, lambda r: _coded(r, *STALE_EVALUATION)),
        ({**base, "revision_id": rev, "evaluation_id": ev.upper()}, lambda r: _coded(r, *STALE_EVALUATION)),
    ]
    before = db_fingerprint()
    failures = [(b, r.status_code, r.text[:200]) for b, check in cases if not check(r := _post(p, b))]
    assert not failures, failures
    # a keyed request missing a pin leaves no key behind either
    key = f"amp-missing-{secrets.token_hex(6)}"
    assert _validation(_post(p, {**base, "evaluation_id": ev}, key=key), "revision_id")
    assert db_fingerprint() == before
    assert _current(p).state == "PROPOSED" and _attestations(p) == []
    # the request that names both pins is still accepted afterwards
    assert _attest(p, x["pins"], key=key).status_code == 200


# ------------------------------------------------------------------------------------------------ refused: unknown / foreign / mismatched
def test_unknown_and_other_context_pins_are_refused_without_revealing_the_other_context(client, world):
    x = _proposed("ctx-a")
    sibling = _proposed("ctx-sibling")                     # same organisation, another subject's lineage
    foreign = _proposed("ctx-foreign", TB, CCO_B)          # another organisation
    p, rev, ev = x["lineage"], x["pins"]["revision_id"], x["pins"]["evaluation_id"]
    before = db_fingerprint()
    revision_cases = {"unknown": "00000000-0000-4000-8000-000000000000",
                      "sibling": sibling["pins"]["revision_id"], "foreign": foreign["pins"]["revision_id"]}
    evaluation_cases = {"unknown": "00000000-0000-4000-8000-000000000001",
                        "sibling": sibling["pins"]["evaluation_id"], "foreign": foreign["pins"]["evaluation_id"]}
    revision_refusals = {k: _attest(p, {"revision_id": v, "evaluation_id": ev}) for k, v in revision_cases.items()}
    evaluation_refusals = {k: _attest(p, {"revision_id": rev, "evaluation_id": v}) for k, v in evaluation_cases.items()}
    for kind, r in revision_refusals.items():
        assert _coded(r, *STALE_REVISION), (kind, r.text)
        assert r.json()["detail"]["current_revision_id"] == rev, kind  # only this lineage's own revision is named
        assert revision_cases[kind] not in r.text, kind
    for kind, r in evaluation_refusals.items():
        assert _coded(r, *STALE_EVALUATION), (kind, r.text)
        assert r.json()["detail"]["evaluation_id"] == ev, kind
        assert evaluation_cases[kind] not in r.text, kind
    # An unknown and another organisation's identifier are answered identically: no existence oracle.
    assert revision_refusals["unknown"].json() == revision_refusals["foreign"].json()
    assert evaluation_refusals["unknown"].json() == evaluation_refusals["foreign"].json()
    # Another organisation's own, correct pins on its own lineage do not reach this one, nor this one's on its lineage.
    assert _attest(foreign["lineage"], x["pins"]).status_code == 404
    assert _attest(p, foreign["pins"], actor=CCO_B).status_code == 404
    assert db_fingerprint() == before
    assert [_attestations(lin) for lin in (p, sibling["lineage"], foreign["lineage"])] == [[], [], []]


def test_a_revision_with_an_evaluation_it_does_not_rest_on_is_refused(client, world):
    """A newer evaluation refreshes the PROPOSED determination into a new revision on the newer evaluation: the old
    revision, the old evaluation and any mix of old and new are refused; only the matching pair is accepted."""
    x = _proposed("mismatch")
    _fact(x["sid"], EU, True, change=True)   # same result, newer knowledge: a refreshed PROPOSED revision
    cur = _current(x["lineage"])
    assert cur.state == "PROPOSED" and cur.revision_id != x["pins"]["revision_id"]
    assert cur.evaluation_id != x["pins"]["evaluation_id"]
    old, new = x["pins"], {"revision_id": cur.revision_id, "evaluation_id": cur.evaluation_id}
    before = db_fingerprint()
    assert _coded(_attest(x["lineage"], old), *STALE_REVISION)                                         # both stale
    assert _coded(_attest(x["lineage"], {**new, "evaluation_id": old["evaluation_id"]}), *STALE_EVALUATION)  # old evaluation
    assert _coded(_attest(x["lineage"], {**old, "evaluation_id": new["evaluation_id"]}), *STALE_REVISION)    # old revision
    assert db_fingerprint() == before and _attestations(x["lineage"]) == []
    r = _attest(x["lineage"], new)
    assert r.status_code == 200, r.text
    [att] = _attestations(x["lineage"])
    assert att["target_revision_id"] == new["revision_id"]
    assert _recorded_with(x["lineage"], att).evaluation_id == new["evaluation_id"]


def test_a_flagged_adoption_is_re_decided_on_the_newer_evaluation_only(client, world):
    """An ADOPTED revision flagged for review still carries the evaluation it was adopted on; the decision rests on the
    newer evaluation that flagged it, so that is the evaluation pin. The revision's own evaluation is refused."""
    x = _proposed("flagged")
    f = _flagged(x)
    before = db_fingerprint()
    own = _attest(x["lineage"], {"revision_id": f["revision"], "evaluation_id": f["adopted_on"]})
    assert _coded(own, *STALE_EVALUATION) and own.json()["detail"]["evaluation_id"] == f["newer"], own.text
    assert _coded(_attest(x["lineage"], {"revision_id": x["pins"]["revision_id"], "evaluation_id": f["newer"]}),
                  *STALE_REVISION)  # the revision it was adopted from is superseded by the flag
    assert db_fingerprint() == before
    r = _attest(x["lineage"], {"revision_id": f["revision"], "evaluation_id": f["newer"]})
    assert r.status_code == 200, r.text
    second = _attestations(x["lineage"])[-1]
    assert second["target_revision_id"] == f["revision"]
    assert _recorded_with(x["lineage"], second).evaluation_id == f["newer"]
    assert f"based on ApplicabilityEvaluation {f['newer']} " in second["statement"]


# ------------------------------------------------------------------------------------------------ history
def test_earlier_attestations_keep_their_pins_when_later_ones_are_made(client, world):
    x = _proposed("history")
    f = _flagged(x)                                   # attestation 1: pins of the PROPOSED revision
    first_before = _attestations(x["lineage"])[0]
    first_revision = _recorded_with(x["lineage"], first_before)
    assert _attest(x["lineage"], {"revision_id": f["revision"], "evaluation_id": f["newer"]}).status_code == 200
    first_after, second = _attestations(x["lineage"])
    assert first_after == first_before                  # the stored attestation is unchanged, pins included
    assert first_after["target_revision_id"] == x["pins"]["revision_id"]
    again = _recorded_with(x["lineage"], first_after)
    assert (again.revision_id, again.evaluation_id, again.state) == (
        first_revision.revision_id, x["pins"]["evaluation_id"], "ADOPTED")
    assert (second["target_revision_id"], _recorded_with(x["lineage"], second).evaluation_id) == (f["revision"], f["newer"])
    # The historical pins cannot be attested again: the determination is settled (the state check precedes the pins).
    before = db_fingerprint()
    again = _attest(x["lineage"], x["pins"])
    assert _coded(again, "DETERMINATION_TRANSITION_NOT_PERMITTED", "from_state"), again.text
    assert db_fingerprint() == before and _attestations(x["lineage"]) == [first_after, second]


def test_stored_attestations_cannot_be_rewritten_by_the_application_role(client, world):
    """governance_attestation is append-only below the application (migration 0003): its pins cannot be rewritten."""
    from app.db import IS_POSTGRES, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the append-only trigger; reason required by the CI gate
    from conftest import stamp
    x = _proposed("immutable")
    assert _attest(x["lineage"], x["pins"]).status_code == 200
    [att] = _attestations(x["lineage"])
    from sqlalchemy.exc import DBAPIError
    for column, value in (("target_revision_id", x["pins"]["revision_id"][:-1] + "0"), ("statement", "rewritten")):
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                stamp(conn, TA, actor=CCO)
                conn.execute(text(f"UPDATE governance_attestation SET {column} = :v WHERE attestation_id = :a"),
                             {"v": value, "a": att["attestation_id"]})
    assert _attestations(x["lineage"]) == [att]


# ------------------------------------------------------------------------------------------------ retries
def test_a_keyed_retry_repeats_the_pins_and_other_pins_under_the_key_are_refused(client, world):
    x = _proposed("retry")
    key = f"amp-retry-{secrets.token_hex(6)}"
    first = _attest(x["lineage"], x["pins"], key=key)
    assert first.status_code == 200, first.text
    before = db_fingerprint()
    again = _attest(x["lineage"], x["pins"], key=key)          # the same request after the commit: its result
    assert again.status_code == 200 and again.json()["attestation"] == first.json()["attestation"]
    cur = _current(x["lineage"])                               # the pins are material: other pins under the key are refused
    clash = _attest(x["lineage"], {"revision_id": cur.revision_id, "evaluation_id": cur.evaluation_id}, key=key)
    assert clash.status_code == 409 and clash.json()["detail"]["error"] == "idempotency_conflict", clash.text
    assert db_fingerprint() == before and len(_attestations(x["lineage"])) == 1


# ------------------------------------------------------------------------------------------------ engine boundary
def _ctx(db, tenant=TA, actor=CCO):
    from app.db import set_principal
    from app.models import Actor
    from app.security import Ctx
    set_principal(db, tenant, actor)
    return Ctx(db=db, actor=db.get(Actor, actor))


def test_the_engine_has_no_unpinned_path(client, world):
    """engines/applicability.attest takes no default for either pin and refuses a blank one before reading anything."""
    from app.db import SessionLocal
    from app.engines import applicability as appl
    x = _proposed("engine")
    before = db_fingerprint()
    with SessionLocal() as db:
        with pytest.raises(TypeError, match="expected_revision_id"):
            appl.attest(db, ctx=_ctx(db), determination_lineage_id=x["lineage"], decision="ADOPT", authority_basis=BASIS)
        for rev, ev, missing in ((None, x["pins"]["evaluation_id"], "revision_id is required"),
                                 (x["pins"]["revision_id"], "", "evaluation_id is required"),
                                 ("  ", None, "revision_id and evaluation_id are required")):
            with pytest.raises(HTTPException) as e:
                appl.attest(db, ctx=_ctx(db), determination_lineage_id=x["lineage"], decision="ADOPT",
                            authority_basis=BASIS, expected_revision_id=rev, expected_evaluation_id=ev)
            assert e.value.status_code == 422 and e.value.detail.startswith(missing), e.value.detail
        db.rollback()
    assert db_fingerprint() == before
    with SessionLocal() as db:
        r = appl.attest(db, ctx=_ctx(db), determination_lineage_id=x["lineage"], decision="ADOPT", authority_basis=BASIS,
                        expected_revision_id=x["pins"]["revision_id"], expected_evaluation_id=x["pins"]["evaluation_id"])
        db.commit()
        assert (r["attestation"].target_revision_id, r["determination"].evaluation_id) == (
            x["pins"]["revision_id"], x["pins"]["evaluation_id"])


# ------------------------------------------------------------------------------------------------ concurrency (PostgreSQL 17)
@pytest.fixture
def pg(world):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # concurrent transactions; reason required by the CI gate
    return True


def test_a_revision_changed_while_the_attestation_waits_is_refused_not_attested(client, world, pg, monkeypatch):
    """Thread A challenges the determination (PROPOSED -> IN_REVIEW, a new revision) and is held inside the decision
    lock; thread B attests the revision it read before, pinned with its evaluation. B waits for the lock, reads the
    determination again, finds it changed and is refused: the attestation is never applied to content it did not name."""
    from app.db import SessionLocal
    from app.engines import applicability as appl
    from app.routers.applicability import ChallengeIn, challenge
    x = _proposed("race")
    held, release = threading.Event(), threading.Event()
    real = appl._new_det_revision

    def holding(*a, **k):
        if threading.current_thread().name == "A":
            held.set()
            assert release.wait(30)
        return real(*a, **k)
    monkeypatch.setattr(appl, "_new_det_revision", holding)
    out = {}

    def run(name, fn):
        try:
            out[name] = ("ok", fn())
        except HTTPException as e:
            out[name] = (e.status_code, e.detail)
        except Exception as e:  # noqa: BLE001 - reported by the assertions
            out[name] = ("error", repr(e))

    def challenged():
        with SessionLocal() as db:
            return challenge(x["lineage"], ChallengeIn(challenge_class="FACT_WRONG", detail="race"), _ctx(db))["challenge_id"]

    def attested():
        with SessionLocal() as db:
            r = appl.attest(db, ctx=_ctx(db), determination_lineage_id=x["lineage"], decision="ADOPT", authority_basis=BASIS,
                            expected_revision_id=x["pins"]["revision_id"],
                            expected_evaluation_id=x["pins"]["evaluation_id"])
            db.commit()
            return r["attestation"].attestation_id
    a = threading.Thread(target=run, args=("A", challenged), name="A")
    a.start()
    assert held.wait(30), "thread A never reached the critical section"
    b = threading.Thread(target=run, args=("B", attested), name="B")
    b.start()
    b.join(1.5)
    waited = b.is_alive()
    release.set()
    a.join(60)
    b.join(60)
    assert waited and out["A"][0] == "ok", out
    assert out["B"][0] == 409 and out["B"][1]["error"] == "STALE_DETERMINATION_REVISION", out
    cur = _current(x["lineage"])
    assert cur.state == "IN_REVIEW" and out["B"][1]["current_revision_id"] == cur.revision_id
    assert _attestations(x["lineage"]) == []
