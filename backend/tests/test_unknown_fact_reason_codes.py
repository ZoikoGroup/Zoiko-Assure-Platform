"""GLS-REQ-008: "Unknown/missing material facts MUST use explicit reason codes; semantic nulls are prohibited."

Controlling text:
  * ZA-GLS-001 §08 (missingness, uncertainty and reason codes) and §13 GLS-REQ-008; the registry is codes.REASON_CODES
    (served by GET /api/dictionary). §12: adding a reason code is a governed change (domain owner + QA).
  * ZA-APP-001 §06 FactRequest.reason_code: "MISSING_REQUIRED_FACT, FACT_CONFLICT, SOURCE_UNAVAILABLE, ACCESS_DENIED,
    OUTSIDE_RETENTION, UNSUPPORTED_SOURCE, LOW_PROVENANCE or other GLS-approved code."
  * ZA-RUL-001 §05 EXISTS: "TRUE when an admissible resolved value exists; FALSE when FactDefinition policy establishes
    legitimate absence as known absence; UNKNOWN for unresolved/conflict/source-failure unless FactDefinition
    distinguishes known absence."

Two gaps closed:
  1. The evaluator made EXISTS FALSE for an unknown fact whose reason was KNOWN_ABSENT, a code the registry does not
     define and the fact resolver never gives; no FactDefinition models known absence. A real evaluation never reached
     it; a golden vector or sandbox fixture naming that undeclared code did, and so certified an answer (FALSE, and TRUE
     under NOT) that no evaluation can produce. The branch is removed: an unresolved fact is UNKNOWN under EXISTS.
  2. FactRequest.reason_code, the one persisted reason code of an unknown fact a workflow acts on, was stored as its
     writer gave it. Its writes now go through codes.assert_reason_code (models._reason_coded): exact, case-sensitive
     membership in REASON_CODES, as codes.assert_code is for the state dimensions (GLS-REQ-001, test_controlled_code_
     writers); an unregistered code raises ValueError and nothing is stored; None is left to the column's NOT NULL.
Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import inspect
import re
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3)
TA, TB = f"tenant-urc-a-{TAG}", f"tenant-urc-b-{TAG}"
CCO_A, CCO_B = f"urc-cco-a-{TAG}", f"urc-cco-b-{TAG}"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
INSTR = f"URC-{TAG.upper()}-REG"
F, FX, FP = f"urc{TAG}.flag", f"urc{TAG}.expiring", f"urc{TAG}.system_only"  # plain / expiry 1 day / P1 only
SEED_FACT = "entity.established_in_eu"  # a released BOOLEAN FactDefinition of the seed
NOW = datetime.now(timezone.utc).replace(microsecond=0)
GLS_08 = {"MISSING_REQUIRED_FACT", "FACT_CONFLICT", "SOURCE_UNAVAILABLE", "ACCESS_DENIED", "NOT_COLLECTED",
          "OUTSIDE_RETENTION", "ERASED_BY_POLICY", "UNSUPPORTED_SOURCE", "LOW_PROVENANCE", "POPULATION_INCOMPLETE",
          "RULE_GAP", "CONTENT_CORRECTION_PENDING"}  # the reason codes ZA-GLS-001 §08 tabulates
RESOLVER_REASONS = {"MISSING_REQUIRED_FACT", "FACT_CONFLICT", "FACT_EXPIRED", "LOW_PROVENANCE", "UNSUPPORTED_SOURCE"}
UNREGISTERED = ("KNOWN_ABSENT", "NOT_A_CODE", "missing_required_fact", "Missing_Required_Fact",
                " MISSING_REQUIRED_FACT", "MISSING_REQUIRED_FACT ", "", "UNCERTAIN", "IPE_COUNT_MISMATCH")
W: dict = {}


def _iso(d: datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------------------------------------ the registry
def test_the_registry_is_the_dictionarys_and_defines_no_known_absence(client):
    """REASON_CODES carries every §08 code, in the machine-code form, and nothing named KNOWN_ABSENT; GET /api/dictionary
    serves exactly it (unchanged contract)."""
    from app import codes
    assert GLS_08 <= set(codes.REASON_CODES) and RESOLVER_REASONS <= set(codes.REASON_CODES)
    assert "KNOWN_ABSENT" not in codes.REASON_CODES
    assert all(re.fullmatch(r"[A-Z][A-Z0-9_]*", c) for c in codes.REASON_CODES)
    r = client.get("/api/dictionary")
    assert r.status_code == 200 and r.json()["reason_codes"] == codes.REASON_CODES, r.text


def test_assert_reason_code_is_exact_membership():
    """Every registered code is returned as given; anything else, including another spelling, a padded copy, a state
    code and another registry's code, is a ValueError naming only the value. Nothing is trimmed or upper-cased."""
    from app import codes
    for code in sorted(codes.REASON_CODES):
        assert codes.assert_reason_code(code) == code
    for bad in UNREGISTERED:
        with pytest.raises(ValueError) as e:
            codes.assert_reason_code(bad)
        assert str(e.value) == f"Undeclared reason code: {bad}"


# ------------------------------------------------------------------------------- EXISTS over an unresolved fact
def _exists(nid="x"):
    return {"node_type": "PREDICATE", "node_id": nid, "operator": "EXISTS", "source_mappings": [f"sm_{nid}"],
            "args": [{"node_type": "FACT_REF", "node_id": f"{nid}_f", "fact": SEED_FACT}]}


def _not_exists():
    return {"node_type": "NOT", "node_id": "n", "source_mappings": ["sm_n"], "child": _exists()}


def _run(ast, fact: dict | None) -> dict:
    from app.engines import rules
    facts = {} if fact is None else {SEED_FACT: fact}
    return rules.evaluate(ast, facts, {SEED_FACT: "BOOLEAN"}, {}, {"effective_at": "2027-12-02"})


def _node(trace: dict, nid: str) -> dict:
    if trace.get("node_id") == nid:
        return trace
    for c in trace.get("children") or ([trace["child"]] if trace.get("child") else []):
        if (found := _node(c, nid)) is not None:
            return found
    return None


def test_exists_over_an_unresolved_fact_is_unknown_whatever_its_reason():
    """Every registered reason, the undeclared KNOWN_ABSENT and an absent input: EXISTS is UNKNOWN with the reason
    carried, and NOT EXISTS is UNKNOWN too: never FALSE, never coerced to APPLIES (GLS-REQ-007, RUL §05)."""
    from app import codes
    for reason in ("KNOWN_ABSENT", *sorted(codes.REASON_CODES), None):
        fact = None if reason is None else {"known": False, "reason": reason}
        want = reason or "MISSING_REQUIRED_FACT"
        for ast in (_exists(), _not_exists()):
            out = _run(ast, fact)
            node = _node(out["trace"], "x")
            assert (out["outcome"], node["result"], node.get("reason_code")) == ("UNCERTAIN", "UNKNOWN", want), (
                reason, ast["node_type"], out["outcome"], node)


def test_exists_and_is_unknown_on_a_resolved_fact_are_unchanged():
    is_unknown = {**_exists(), "operator": "IS_UNKNOWN"}
    for value in (True, False):
        known = {"known": True, "value": value, "revision_id": "r"}
        assert (_run(_exists(), known)["outcome"], _run(_not_exists(), known)["outcome"]) == ("APPLIES", "DOES_NOT_APPLY")
        assert _run(is_unknown, known)["outcome"] == "DOES_NOT_APPLY"
    for reason in ("KNOWN_ABSENT", "MISSING_REQUIRED_FACT"):
        assert _run(is_unknown, {"known": False, "reason": reason})["outcome"] == "APPLIES"


def test_a_golden_vector_can_no_longer_certify_known_absence(client):
    """A vector naming the undeclared KNOWN_ABSENT used to pass with DOES_NOT_APPLY under EXISTS (and APPLIES under NOT
    EXISTS); it now fails, because the outcome is UNCERTAIN, as every evaluation of an unresolved fact is."""
    from app.db import AdminSession
    from app.engines import applicability as appl, rules
    with AdminSession() as db:
        fds, sets = appl.load_fact_defs(db), appl.load_sets(db)

    def vec(expected, reason="KNOWN_ABSENT"):
        # T2-02: one ID per vector (the two UNCERTAIN vectors used to share "v-UNCERTAIN", so only the later was checked)
        return {"vector_id": f"v-{expected}-{reason}", "effective_at": "2027-12-02",
                "facts": {SEED_FACT: {"unknown": reason}}, "expected_outcome": expected}
    for ast, claimed in ((_exists(), "DOES_NOT_APPLY"), (_not_exists(), "APPLIES")):
        res = {r["vector_id"]: r for r in rules.run_golden_vectors(ast, [vec(claimed), vec("UNCERTAIN"),
                                                                       vec("UNCERTAIN", "MISSING_REQUIRED_FACT")],
                                                                   fds, sets)["results"]}
        own = res[f"v-{claimed}-KNOWN_ABSENT"]
        assert (own["passed"], own["actual"]) == (False, "UNCERTAIN"), res
        assert res["v-UNCERTAIN-KNOWN_ABSENT"]["passed"] is True, res
        assert res["v-UNCERTAIN-MISSING_REQUIRED_FACT"]["passed"] is True, res


@pytest.fixture(scope="module")
def dora(client):
    from app.db import AdminSession
    from app.models import ObligationDefinition
    with AdminSession() as db:
        return db.execute(select(ObligationDefinition.obligation_definition_id).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalars().one()


def test_the_sandbox_answers_an_unresolved_fact_as_unknown_and_writes_nothing(client, dora):
    for ast, known_outcome in ((_exists(), "APPLIES"), (_not_exists(), "DOES_NOT_APPLY")):
        r = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
            "obligation_definition_id": dora, "authoring_mode": "AST", "ast": ast, "valid_from": "2026-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": []})
        assert r.status_code == 200, r.text
        did = r.json()["draft_id"]
        before = db_fingerprint()
        for fact, want in (({"unknown": "KNOWN_ABSENT"}, "UNCERTAIN"), ({"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN"),
                           (True, known_outcome)):
            r = client.post(f"/api/rules/drafts/{did}/sandbox", headers=H(AUTHOR),
                            json={"facts": {SEED_FACT: fact}, "effective_at": "2027-12-02"})
            assert r.status_code == 200 and r.json()["outcome"] == want, (ast["node_type"], fact, r.text)
        assert db_fingerprint() == before


# ------------------------------------------------------------------------------- FactRequest.reason_code: model
def test_every_registered_reason_code_is_stored_as_written():
    from app import codes
    from app.models import FactRequest
    first = sorted(codes.REASON_CODES)[0]
    obj = FactRequest(reason_code=first)
    for code in sorted(codes.REASON_CODES):
        assert FactRequest(reason_code=code).reason_code == code
        obj.reason_code = code
        assert obj.reason_code == code


def test_an_unregistered_reason_code_is_refused_and_never_replaced():
    from app.models import FactRequest
    obj = FactRequest(reason_code="MISSING_REQUIRED_FACT")
    for bad in UNREGISTERED:
        with pytest.raises(ValueError, match=f"^Undeclared reason code: {re.escape(bad)}$"):
            FactRequest(reason_code=bad)
        with pytest.raises(ValueError):
            obj.reason_code = bad
        assert obj.reason_code == "MISSING_REQUIRED_FACT"


def _request_row(**values):
    from app.models import FactRequest
    return FactRequest(**{"tenant_id": TA, "subject_id": f"s-urc-{secrets.token_hex(4)}", "fact_definition_id": "fd-x",
                          "owner_role": "REGULATORY_ANALYST", "due_at": NOW, "linked_evaluation_ids": [], **values})


@pytest.mark.parametrize("how", ["missing", "null"])
def test_a_missing_or_null_reason_code_is_refused_by_the_column_and_nothing_is_stored(client, world, how):
    """Unchanged contract: reason_code is NOT NULL (no default); None is not a reason code and is not replaced by one.
    The same row with a registered code is stored (the column is the only thing refusing it)."""
    from sqlalchemy.exc import IntegrityError

    from app.db import AdminSession
    before = db_fingerprint()
    with AdminSession() as db:
        db.add(_request_row(reason_code="MISSING_REQUIRED_FACT"))
        db.flush()
        db.rollback()
        db.add(_request_row(**({} if how == "missing" else {"reason_code": None})))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    assert db_fingerprint() == before


def test_a_stored_request_cannot_be_given_an_unregistered_code(client, world):
    from app.db import AdminSession
    from app.models import FactRequest
    sid = _subject()
    assert _evaluate(sid, F)["outcome"] == "UNCERTAIN"
    [rid] = [r["request_id"] for r in _requests(sid)]
    before = db_fingerprint()
    with AdminSession() as db:
        fr = db.get(FactRequest, rid)
        with pytest.raises(ValueError, match="^Undeclared reason code: KNOWN_ABSENT$"):
            fr.reason_code = "KNOWN_ABSENT"
        assert fr.reason_code == "MISSING_REQUIRED_FACT" and fr not in db.dirty
        db.commit()
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------- FactRequest.reason_code: writer
def _publish(client, key: str, fact: str, requirement: dict, src: dict) -> str:
    """ObligationDefinition `key` whose rule is EQ(fact, True); returns its ID."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=key, title=f"Reason {key}", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in requirement["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        odef = o.obligation_definition_id
    t, p = f"urc{secrets.token_hex(3)}", requirement["provisions"][0]
    ast = {"node_type": "PREDICATE", "node_id": f"{t}_p", "operator": "EQ", "source_mappings": [f"sm_{t}_p"],
           "args": [{"node_type": "FACT_REF", "node_id": f"{t}_pf", "fact": fact},
                    {"node_type": "CONST", "node_id": f"{t}_pc", "type": "BOOLEAN", "value": True}]}
    maps = [{"source_mapping_id": f"sm_{t}_p", "requirement_version_id": requirement["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": src["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}]

    def vec(vid, cls, value, expected):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
                "facts": {fact: value}, "expected_outcome": expected}
    body = {"obligation_definition_id": odef, "authoring_mode": "AST", "valid_from": "2024-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps, "ast": ast,
            "golden_vectors": [vec("P", "POSITIVE", True, "APPLIES"), vec("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                               vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")]}
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    did = r.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"urc-{secrets.token_hex(4)}", "changelog": "reason code writer"})
    assert r.status_code == 200, r.text
    return odef


@pytest.fixture(scope="module")
def world(client):
    """Organisations A and B with a CCO each; three boolean facts (plain, expiring after a day, system-sourced only)
    and one published rule EQ(fact, True) per fact."""
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, Tenant
    with AdminSession() as db:
        for t in (TA, TB):
            db.add(Tenant(tenant_id=t, legal_name=f"{t} Group", contracting_region="EU"))
        for key, extra in ((F, {}), (FX, {"expiry_days": 1}), (FP, {"allowed_provenance": ["P1_SYSTEM_DIRECT"]})):
            db.add(FactDefinition(key=key, label=f"label {key}", data_type="BOOLEAN", subject_type="LEGAL_ENTITY",
                                  sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED", **extra))
        for aid, tenant in ((CCO_A, TA), (CCO_B, TB)):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=["CCO"])
        db.add(Instrument(identifier=INSTR, title="Reason Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Reason Act",
        "locator": f"OJ L {TAG}/urc", "instrument_identifier": INSTR, "raw_text": "Entities shall keep a register."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": INSTR, "requirement_key": f"URC-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code in (200, 201), rv.text
    assert client.post(f"/api/catalog/requirements/{rv.json()['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    W["odef"] = {k: _publish(client, f"URC_{TAG.upper()}_{n}", k, rv.json(), src.json())
                 for n, k in (("F", F), ("X", FX), ("P", FP))}
    W["client"] = client
    return True


def _subject(tenant: str = TA) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    n = secrets.token_hex(4)
    sid, eid = f"s-urc-{n}", f"e-urc-{n}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=tenant, legal_name=f"URC {n} Ltd", country="DE",
                           home_cell_id=CELL_ID, subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=tenant, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"URC {n} Ltd"))
        db.commit()
    return sid


def _actor(tenant: str) -> str:
    return CCO_A if tenant == TA else CCO_B


def _evaluate(sid, key: str, at: datetime = NOW, tenant: str = TA, status: int = 200):
    r = W["client"].post("/api/applicability/evaluations", headers=H(_actor(tenant)),
                         json={"subject_id": sid, "obligation_definition_id": W["odef"][key], "effective_at": _iso(at)})
    assert r.status_code == status, r.text
    return r.json()


def _write(sid, key: str, tenant: str = TA) -> None:
    r = W["client"].post(f"/api/subjects/{sid}/facts", headers=H(_actor(tenant)),
                         json={"fact_key": key, "value": True, "valid_from": _iso(NOW - timedelta(days=400)),
                               "change_kind": "CREATE"})
    assert r.status_code == 200, r.text


def _requests(sid) -> list[dict]:
    """Every FactRequest of `sid`, as stored."""
    from app.db import AdminSession
    from app.models import FactRequest
    with AdminSession() as db:
        return [{"request_id": r.request_id, "reason_code": r.reason_code, "status": r.status,
                 "linked": list(r.linked_evaluation_ids or [])}
                for r in db.execute(select(FactRequest).where(FactRequest.subject_id == sid)
                                    .order_by(FactRequest.created_at, FactRequest.request_id)).scalars()]


def _second_source(sid: str, key: str, value) -> None:
    """A second current assertion of `key` for `sid` with another value over the same valid time."""
    from app.db import AdminSession
    from app.engines.facts import typed_columns
    from app.models import FactAssertion, FactDefinition, new_id
    from app.platform import next_record_seq
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == key)).scalars().one()
        cur = db.execute(select(FactAssertion).where(FactAssertion.subject_id == sid,
                                                     FactAssertion.fact_definition_id == fd.fact_definition_id,
                                                     FactAssertion.record_to_seq.is_(None))).scalars().one()
        row = {c.name: getattr(cur, c.name) for c in FactAssertion.__table__.columns}
        row.update(typed_columns(fd, value), revision_id=new_id(), lineage_id=new_id(), record_batch_id=new_id(),
                   record_from_seq=next_record_seq(db), source_ref="second-source-import")
        db.add(FactAssertion(**row))
        db.commit()


SETUPS = {  # reason -> (fact, what is recorded first, how far ahead the evaluation looks)
    "MISSING_REQUIRED_FACT": (F, lambda sid: None, 0),
    "FACT_CONFLICT": (F, lambda sid: (_write(sid, F), _second_source(sid, F, False)), 0),
    "FACT_EXPIRED": (FX, lambda sid: _write(sid, FX), 10),
    "LOW_PROVENANCE": (FP, lambda sid: _write(sid, FP), 0),  # customer-attested; the definition takes P1 only
}


@pytest.mark.parametrize("reason", sorted(SETUPS))
def test_each_reason_the_resolver_gives_is_stored_on_the_request_as_given(client, world, reason):
    """Through POST /applicability/evaluations: the evaluation's unknown fact, the request it raises (response, store
    and GET /fact-requests/{id}) carry the resolver's own registered code."""
    fact, record, days = SETUPS[reason]
    sid = _subject()
    record(sid)
    ev = _evaluate(sid, fact, NOW + timedelta(days=days))
    assert ev["outcome"] == "UNCERTAIN" and ev["missing_facts"] == [fact], ev
    assert ev["input_bundle"]["unknown_facts"] == [{"fact_definition": fact, "reason_code": reason}]
    [req] = _requests(sid)
    assert (req["reason_code"], req["status"], req["linked"]) == (reason, "OPEN", [ev["evaluation_id"]])
    r = client.get(f"/api/fact-requests/{req['request_id']}", headers=H(CCO_A))
    assert r.status_code == 200 and r.json()["fact_request"]["reason_code"] == reason, r.text


def test_every_reason_the_resolver_and_the_writer_can_give_is_registered(client, world):
    """The reasons are literals in facts.resolve_fact (and the evaluator's and the writer's default); each is a
    registered code. UNSUPPORTED_SOURCE (no subject holds the fact) is shown directly: no API subject reaches it here."""
    from app import codes
    from app.db import AdminSession
    from app.engines import applicability, facts, rules
    from app.models import FactDefinition, Subject
    given = {a or b for a, b in re.findall(r'"reason": "([A-Z_]+)"|if rejected else "([A-Z_]+)"',
                                           inspect.getsource(facts.resolve_fact))}
    assert given == RESOLVER_REASONS and given <= set(codes.REASON_CODES)
    assert '"reason": "MISSING_REQUIRED_FACT"' in inspect.getsource(rules)
    assert 'reasons.get(key, "MISSING_REQUIRED_FACT")' in inspect.getsource(applicability._fact_requests)
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == F)).scalars().one()
        orphan = Subject(subject_id="s-urc-orphan", tenant_id=TA, entity_id=None, subject_type="AI_SYSTEM",
                         display_name="orphan")
        r = facts.resolve_fact(db, tenant_id=TA, subject=orphan, fd=fd, effective_at=NOW, known_seq=0,
                               create_conflicts=False)
        assert (r["known"], r["reason"]) == (False, "UNSUPPORTED_SOURCE")


@pytest.mark.parametrize("reason", ["KNOWN_ABSENT", "missing_required_fact"])
def test_an_unregistered_reason_is_refused_through_the_api_and_nothing_is_stored(client, world, monkeypatch, reason):
    """Were the resolver to give a code the registry does not define, the request write refuses it inside the
    evaluation and the app's existing ValueError handler answers it (422 {"detail": "Undeclared reason code: ..."},
    the controlled-code convention): no evaluation, request, event or sequence is stored. Unpatched, the same
    evaluation raises the request with its registered code."""
    from app.engines import applicability as appl
    real = appl.resolve_fact

    def resolver(db, *, fd, **kw):
        out = real(db, fd=fd, **kw)
        return {**out, "known": False, "reason": reason} if fd.key == F else out
    sid = _subject()
    monkeypatch.setattr(appl, "resolve_fact", resolver)
    before = db_fingerprint()
    r = W["client"].post("/api/applicability/evaluations", headers=H(CCO_A),
                         json={"subject_id": sid, "obligation_definition_id": W["odef"][F], "effective_at": _iso(NOW)})
    assert (r.status_code, r.json()) == (422, {"detail": f"Undeclared reason code: {reason}"}), r.text
    assert db_fingerprint() == before
    monkeypatch.setattr(appl, "resolve_fact", real)
    assert _evaluate(sid, F)["outcome"] == "UNCERTAIN"
    assert [x["reason_code"] for x in _requests(sid)] == ["MISSING_REQUIRED_FACT"]


# ------------------------------------------------------------------------------- isolation and compatibility
def test_another_organisation_neither_raises_nor_reads_the_request(client, world):
    a, b = _subject(TA), _subject(TB)
    assert _evaluate(b, F, tenant=TB)["outcome"] == "UNCERTAIN"
    before = db_fingerprint()
    _evaluate(a, F, tenant=TB, status=404)  # another organisation's subject
    r = client.post("/api/applicability/evaluations", headers=H(AUTHOR),
                    json={"subject_id": a, "obligation_definition_id": W["odef"][F]})
    assert r.status_code == 403, r.text  # content staff never evaluate a customer subject
    assert db_fingerprint() == before and _requests(a) == []
    assert _evaluate(a, F)["outcome"] == "UNCERTAIN"
    [ra], [rb] = _requests(a), _requests(b)
    assert client.get(f"/api/fact-requests/{ra['request_id']}", headers=H(CCO_B)).status_code == 404
    assert client.get(f"/api/fact-requests/{rb['request_id']}", headers=H(CCO_A)).status_code == 404
    listed = client.get("/api/fact-requests", headers=H(CCO_B))
    assert listed.status_code == 200, listed.text
    ids = {x["request_id"] for x in listed.json()}
    assert rb["request_id"] in ids and ra["request_id"] not in ids


def test_every_stored_request_carries_a_registered_reason_code(client, world):
    """The seed's requests and every request this session's tests raised, through the same writer."""
    from app import codes
    from app.db import AdminSession
    from app.models import FactRequest
    with AdminSession() as db:
        stored = db.execute(select(FactRequest.reason_code)).scalars().all()
    assert stored and set(stored) <= set(codes.REASON_CODES), sorted(set(stored) - set(codes.REASON_CODES))
