"""T2-02: every golden vector of a rule has a non-empty, unique vector_id; a vector without one never passes.

Controlling text: ZA-RUL-001 §13 GoldenVector "vector_id: Stable ID; regression defects keep permanent vectors"; §11
stage 9 "Golden execution: Run all mandatory vectors"; §15 / RUL-REQ-017 / RUL-REQ-020 (a mandatory golden-vector failure
blocks publication, fail closed); §18 RUL_SCHEMA_INVALID ("Draft does not conform to RuleSchemaVersion") and
RUL_GOLDEN_FAILURE. Task: T2-02 of the 14 December 2026 backend plan ("Require a non-empty, unique vector_id on every
golden vector"; "Missing or duplicate IDs refuse validation and publish").

Before (16 December 2026): run_golden_vectors never looked at vector_id. A vector without one, with an empty one, with a
number or an object for one, or with the ID of another vector of the same rule ran and passed, so drafts carrying such
vectors passed review and were published (TASK-045 probe, 2 December).

Now (app/engines/rules.py vector_id_problems, run by run_golden_vectors, which /test, submit-review, publish and the
seed all use): a vector_id is checked as the engine already checks its other stable identifiers, a decision-table row_id
(§07 "Stable row_id": a non-empty string) and a node_id (unique within its AST): it must be a string that is not empty
or only whitespace, and no earlier vector of the set may have the same one. A vector that fails is a failed vector
carrying RUL_SCHEMA_INVALID on field vector_id and is never evaluated, exactly as a vector with any other malformed field
(tests/test_rule_golden_vector_integrity.py), so each path answers in its existing format. IDs are compared and stored
exactly as written: no format, character set, length limit, case folding or trimming is applied, because ZA-RUL-001
specifies none (those are open Regulatory Content Engine decisions, not made here).
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import func, select

from conftest import H
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"GVI-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
EU, TYPE = "entity.established_in_eu", "entity.financial_entity_type"
UNK = {"unknown": "MISSING_REQUIRED_FACT"}
W: dict = {}
SEED_IDS = {"HR-POS-1", "HR-NEG-1", "HR-NEG-2", "HR-UNK-1", "HR-UNK-2", "TR-POS-1", "TR-NEG-1", "TR-UNK-1", "D-POS-1",
            "D-NEG-1", "D-UNK-1"}

_MISSING = object()  # a vector with no vector_id key at all


def _vec(vid, cls="POSITIVE", facts=None, expected="APPLIES", **extra):
    out = {"vector_class": cls, "description": f"vector {vid!r}", "effective_at": "2025-06-01",
           "facts": facts if facts is not None else {EU: True, TYPE: "CREDIT_INSTITUTION"}, "expected_outcome": expected,
           **extra}
    return out if vid is _MISSING else {"vector_id": vid, **out}


def _set(p="P", n="N", u="U") -> list:
    """The three mandatory classes, passing, with the given IDs."""
    return [_vec(p), _vec(n, "NEGATIVE", {EU: False, TYPE: "CREDIT_INSTITUTION"}, "DOES_NOT_APPLY"),
            _vec(u, "UNKNOWN", {EU: UNK, TYPE: "CREDIT_INSTITUTION"}, "UNCERTAIN")]


def _ast(t: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"],
            "children": [pred(f"{t}_1", EU, "BOOLEAN", True), pred(f"{t}_2", TYPE, "ENUM", "CREDIT_INSTITUTION")]}


# ------------------------------------------------------------------------------------------------ the engine (pure)
def _run(vectors) -> dict:
    from app.engines import rules
    fdefs = {EU: {"data_type": "BOOLEAN", "enum_domain": None},
             TYPE: {"data_type": "ENUM", "enum_domain": ["CREDIT_INSTITUTION", "PAYMENT_INSTITUTION"]}}
    return rules.run_golden_vectors(_ast("e"), vectors, fdefs, {})


def _id_issues(result: dict) -> list[str]:
    return [i["message"] for i in result.get("issues", []) if i.get("field") == "vector_id"]


VALID = {
    "plain": ["HR-POS-1", "HR-NEG-1", "HR-UNK-1"],
    "one-character": ["P", "N", "U"],
    "long": ["P" * 4096, "N" * 4096, "U" * 4096],
    "punctuation-spaces-and-unicode": ["vector 1: EU/credit", "Ω-négatif", "u_1.2#x"],
    "case-variants-are-distinct": ["p", "P", "U"],
    "surrounding-spaces-are-kept": [" P", "P", "P "],
}


@pytest.mark.parametrize("case", sorted(VALID))
def test_valid_ids_pass_and_are_reported_exactly_as_written(case):
    """Any non-empty string, unique by exact comparison: no format, length limit, case folding or trimming is applied
    (none is specified), so case variants and spaced variants are different IDs, and the report names each vector by the
    ID it was given."""
    ids = VALID[case]
    rep = _run(_set(*ids))
    assert rep["all_passed"] and rep["passed"] == 3 and not rep["missing_mandatory_classes"], rep
    assert [r["vector_id"] for r in rep["results"]] == ids and all("issues" not in r for r in rep["results"])


INVALID = {
    "missing": _MISSING, "null": None, "empty": "", "space": " ", "tab-and-newline": "\t\n",
    "unicode-spaces": "  ", "zero": 0, "integer": 7, "decimal": 1.5, "true": True, "false": False,
    "empty-list": [], "list": ["P"], "empty-object": {}, "object": {"id": "P"},
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_a_missing_empty_or_non_string_id_fails_its_vector_which_is_never_evaluated(case, monkeypatch):
    """The vector fails with RUL_SCHEMA_INVALID on field vector_id and is not evaluated; the valid vectors still run and
    pass; the set does not pass."""
    from app.engines import rules
    vectors = _set() + [_vec(INVALID[case], "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")]
    calls = []
    real = rules.evaluate
    monkeypatch.setattr(rules, "evaluate", lambda *a, **k: calls.append(1) or real(*a, **k))
    rep = _run(vectors)
    assert len(calls) == 3  # the three valid vectors only
    assert (rep["all_passed"], rep["passed"], rep["failed"]) == (False, 3, 1)
    bad = rep["results"][3]
    assert bad["passed"] is False and bad["error"] == "RUL_SCHEMA_INVALID" and "actual" not in bad
    assert [(i["code"], i["field"]) for i in bad["issues"]] == [("RUL_SCHEMA_INVALID", "vector_id")]
    assert bad["vector_id"] == (None if INVALID[case] is _MISSING else INVALID[case])


def test_a_repeated_id_fails_every_later_vector_with_it():
    """As a repeated node_id: the first vector with an ID runs, every later one with the same ID fails ("Duplicate
    vector_id") and is not evaluated, so the set never passes."""
    rep = _run(_set("P", "N", "U") + [_vec("P"), _vec("N", "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY"),
                                      _vec("P")])
    assert [r["passed"] for r in rep["results"]] == [True, True, True, False, False, False]
    assert [_id_issues(r) for r in rep["results"][3:]] == [["Duplicate vector_id 'P': each golden vector of a rule has "
                                                            "its own stable ID (ZA-RUL-001 §13)."],
                                                           ["Duplicate vector_id 'N': each golden vector of a rule has "
                                                            "its own stable ID (ZA-RUL-001 §13)."],
                                                           ["Duplicate vector_id 'P': each golden vector of a rule has "
                                                            "its own stable ID (ZA-RUL-001 §13)."]]
    assert not rep["all_passed"] and all("actual" not in r for r in rep["results"][3:])
    # an invalid ID never takes a place: a later vector with a valid ID is not a duplicate of an empty or missing one
    rep = _run([_vec(""), _vec(_MISSING)] + _set())
    assert [r["passed"] for r in rep["results"]] == [False, False, True, True, True]


def test_an_id_problem_is_reported_with_the_vectors_other_problems():
    """A vector with no ID and other malformed fields reports every problem; its §18 code is the first one's, the
    other problems listed as before."""
    bad = {k: v for k, v in _vec(_MISSING, facts={EU: "yes", "entity.no_such_fact": 1}).items()
           if k != "effective_at"}
    rep = _run(_set() + [bad])
    r = rep["results"][3]
    assert r["error"] == "RUL_SCHEMA_INVALID"
    assert [(i["code"], i["field"]) for i in r["issues"]] == [
        ("RUL_SCHEMA_INVALID", "vector_id"), ("RUL_SCHEMA_INVALID", "effective_at"),
        ("RUL_TYPE_MISMATCH", "facts"), ("RUL_FACT_REF_INVALID", "facts")]


@pytest.mark.parametrize("vector", ["x", None, 5, ["P"]])
def test_a_vector_that_is_not_an_object_is_reported_as_before(vector):
    """It has no ID to check: one problem ("must be an object"), as before."""
    r = _run(_set() + [vector])["results"][3]
    assert [i["message"] for i in r["issues"]] == ["A golden vector must be an object."] and r["vector_id"] is None


def test_the_check_needs_no_database_and_changes_no_input():
    import copy
    from app.engines import rules
    vectors = _set(" P", "p", "") + [_vec("p")]
    kept = copy.deepcopy(vectors)
    problems = rules.vector_id_problems(vectors)
    assert vectors == kept
    assert [[i["message"] for i in p] for p in problems] == [
        [], [], ["vector_id must be a non-empty string: every golden vector has a stable ID (ZA-RUL-001 §13); "
                 "got ''."],
        ["Duplicate vector_id 'p': each golden vector of a rule has its own stable ID (ZA-RUL-001 §13)."]]


# ------------------------------------------------------------------------------------------------- the API (both engines)
@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Vector ID Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Vector ID Act",
        "locator": f"OJ L {TAG}/gvi", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    W["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": W["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"GVI-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    W["rv"] = r.json()
    assert client.post(f"/api/catalog/requirements/{W['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"GVI_{TAG}", title="Vector ID obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in W["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        W["odef"] = o.obligation_definition_id
    return True


def _body(vectors) -> dict:
    t, p = f"g{secrets.token_hex(3)}", W["rv"]["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{t}_{n}", "requirement_version_id": W["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": W["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    return {"obligation_definition_id": W["odef"], "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": vectors,
            "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps}


def _create(client, vectors) -> str:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body(vectors))
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _review(client, did: str) -> None:
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    assert client.post(f"/api/rules/drafts/{did}/shadow", headers=H(RELEASE)).status_code == 200


def _publish(client, did):
    return client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"gvi-{secrets.token_hex(4)}", "changelog": "x"})


def _draft(did):
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        db.expunge(d)
        return d


def _ledger() -> tuple:
    """Record sequence, audit, outbox, rule versions and releases: what a refused operation must leave unchanged."""
    from app.db import AdminSession
    from app.models import AuditEvent, ContentRelease, OutboxEvent, RuleVersion
    from app.platform import current_watermark
    with AdminSession() as db:
        n = lambda m: db.execute(select(func.count()).select_from(m)).scalar()  # noqa: E731
        return current_watermark(db)["record_seq"], n(AuditEvent), n(OutboxEvent), n(RuleVersion), n(ContentRelease)


BAD_SETS = {  # case -> (the draft's vectors, the index of the failing vector)
    "missing": (_set() + [_vec(_MISSING, "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")], 3),
    "empty": (_set() + [_vec("", "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")], 3),
    "blank": (_set() + [_vec("   ", "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")], 3),
    "number": (_set() + [_vec(12, "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")], 3),
    "duplicate": (_set() + [_vec("N", "NEGATIVE", {EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY")], 3),
    "all-without": ([{k: v for k, v in x.items() if k != "vector_id"} for x in _set()], 0),
}


@pytest.mark.parametrize("case", sorted(BAD_SETS))
def test_the_test_run_reports_the_invalid_id_and_does_not_pass(client, world, case):
    vectors, at = BAD_SETS[case]
    did = _create(client, vectors)
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["all_passed"] is False and rep["results"][at]["error"] == "RUL_SCHEMA_INVALID"
    assert any(i["field"] == "vector_id" for i in rep["results"][at]["issues"])
    assert _draft(did).vector_report == rep  # stored as returned, as for any failing vector


@pytest.mark.parametrize("case", sorted(BAD_SETS))
def test_review_is_refused_and_writes_no_record(client, world, case):
    """submit-review answers 409 RUL_GOLDEN_FAILURE with the failing vector; the draft stays DRAFT, unreviewed, and no
    record sequence, audit, outbox, rule version or release is written (the failing report is kept, as for any failing
    vector)."""
    vectors, at = BAD_SETS[case]
    did = _create(client, vectors)
    before = _ledger()
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "RUL_GOLDEN_FAILURE" and detail["vectors"]["all_passed"] is False
    assert detail["vectors"]["results"][at]["error"] == "RUL_SCHEMA_INVALID"
    assert _ledger() == before
    d = _draft(did)
    assert (d.status, d.peer_reviewer_id, d.legal_reviewer_id) == ("DRAFT", None, None)


@pytest.mark.parametrize("case", ["missing", "empty", "number", "duplicate"])
def test_publication_refuses_a_verified_draft_with_invalid_stored_ids_and_writes_nothing(client, world, case):
    """A draft verified before the check (or written below the API) can hold vectors without valid IDs: publication
    re-runs them, refuses 409, and writes nothing at all; once the IDs are corrected (an edit, so a new review) the same
    draft publishes, carrying the IDs exactly as written."""
    from app.db import AdminSession
    from app.models import RuleDraft, RuleVersion
    did = _create(client, _set())
    _review(client, did)
    vectors, _ = BAD_SETS[case]
    with AdminSession() as db:
        db.get(RuleDraft, did).golden_vectors = vectors
        db.commit()
    before = db_fingerprint()
    r = _publish(client, did)
    assert r.status_code == 409 and "golden-vector failure" in r.text, r.text
    assert db_fingerprint() == before and _draft(did).status == "VERIFIED"
    # the refusal is the vector ID's, not another field's: the same vectors, run, fail on vector_id only
    rep = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR)).json()
    failing = [r for r in rep["results"] if not r["passed"]]
    assert len(failing) == 1 and [i["field"] for i in failing[0]["issues"]] == ["vector_id"], rep
    fixed = _set("P-1", "N-1", "U-1")
    d = _draft(did)
    body = {**_body(fixed), "ast": d.ast, "source_mappings": d.source_mappings}
    assert client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=body).status_code == 200
    _review(client, did)
    r = _publish(client, did)
    assert r.status_code == 200, r.text
    with AdminSession() as db:
        rv = db.execute(select(RuleVersion).where(RuleVersion.draft_id == did)).scalars().one()
        assert [v["vector_id"] for v in rv.golden_vectors] == ["P-1", "N-1", "U-1"]


def test_drafts_keep_ids_exactly_as_written_and_cannot_advance_without_valid_ones(client, world):
    """A draft holds its vectors as written, as for every other vector field: create and edit never rewrite an ID
    (spaces and case kept); the ID, like the rest of a vector, is checked when the vectors run (§11 stage 9). An edit
    that removes the IDs therefore saves, and the draft cannot pass a test run or enter review until it has them again."""
    ids = [" P ", "n", "U"]
    did = _create(client, _set(*ids))
    got = client.get(f"/api/rules/drafts/{did}", headers=H(AUTHOR)).json()
    assert [v["vector_id"] for v in got["golden_vectors"]] == ids
    assert client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR)).json()["all_passed"] is True
    d = _draft(did)
    without = [{k: v for k, v in x.items() if k != "vector_id"} for x in _set()]
    body = {**_body(without), "ast": d.ast, "source_mappings": d.source_mappings}
    assert client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=body).status_code == 200
    assert client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR)).json()["all_passed"] is False
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "RUL_GOLDEN_FAILURE")
    body = {**_body(_set(*ids)), "ast": d.ast, "source_mappings": d.source_mappings}
    assert client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=body).status_code == 200
    assert client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR)).status_code == 200


def test_the_sandbox_needs_no_vector_id(client, world):
    """A sandbox fixture is not a golden vector (its API has no vector_id): unchanged, it runs as "sandbox"."""
    did = _create(client, _set())
    before = db_fingerprint()
    r = client.post(f"/api/rules/drafts/{did}/sandbox", headers=H(AUTHOR),
                    json={"facts": {EU: True, TYPE: "CREDIT_INSTITUTION"}, "effective_at": "2025-06-01"})
    assert r.status_code == 200 and r.json()["outcome"] == "APPLIES", r.text
    assert r.json()["vector_probe"]["vector_id"] == "sandbox" and db_fingerprint() == before


def test_seeded_published_vectors_keep_their_ids_and_still_pass(client):
    """Existing valid IDs are unchanged: every seeded published RuleVersion's vectors have unique non-empty IDs and,
    re-run under the check, pass with exactly those IDs."""
    from app.db import AdminSession
    from app.engines import applicability as appl, rules
    from app.models import RuleVersion
    with AdminSession() as db:
        fdefs, sets = appl.load_fact_defs(db), appl.load_sets(db)
        seeded = [rv for rv in db.execute(select(RuleVersion)).scalars()
                  if rv.golden_vectors and {v.get("vector_id") for v in rv.golden_vectors} <= SEED_IDS]
        assert len(seeded) >= 3
        for rv in seeded:
            ids = [v["vector_id"] for v in rv.golden_vectors]
            assert len(ids) == len(set(ids)) and not any(rules.vector_id_problems(rv.golden_vectors))
            rep = rules.run_golden_vectors(rv.canonical_ast, rv.golden_vectors, fdefs, sets)
            assert rep["all_passed"], (rv.rule_version_id, rep)
            assert [r["vector_id"] for r in rep["results"]] == ids
