"""BR-07: a rule holding anything the rule language does not have is never saved, reviewed, released, signed or evaluated.

ZA-RUL-001 §11 stage 1 ("RuleDraft conforms to RuleSchemaVersion; unknown node/operator/field rejected"), §16 ("closed
schema and operator registry"), §21 ("Malformed/unknown fields rejected; canonical valid examples accepted"; "Old
RuleVersion ... can be replayed"), RUL-REQ-020 (publication fails closed). A field no node type has used to be stored,
hashed and signed while executing nothing, so an author's misspelled condition was released without an error.
"""
from __future__ import annotations

import copy
import json
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal, store_refused_draft
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"RSS-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TEN, CCO = f"tenant-rss-{TAG.lower()}", f"rss-cco-{TAG.lower()}"
EU, TYPE = "entity.established_in_eu", "entity.financial_entity_type"
FD = {EU: {"data_type": "BOOLEAN", "enum_domain": None, "status": "RELEASED"},
      TYPE: {"data_type": "ENUM", "enum_domain": ["CREDIT_INSTITUTION"], "status": "RELEASED"}}
FT = {k: v["data_type"] for k, v in FD.items()}
UNKNOWN = {"unknown": "MISSING_REQUIRED_FACT"}
S: dict = {}
_n = iter(range(10**6))


def _pred(nid, fact, typ, value, operator="EQ", **more) -> dict:
    return {"node_type": "PREDICATE", "node_id": nid, "operator": operator, "source_mappings": [f"sm_{nid}"],
            "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                     {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}], **more}


def _ast(t="r") -> dict:
    return {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        _pred(f"{t}_a", EU, "BOOLEAN", True), _pred(f"{t}_b", TYPE, "ENUM", "CREDIT_INSTITUTION")]}


def _table(t="t") -> dict:
    return {"decision_table_id": f"{t}_dt", "table_mode": "ANY_MATCH", "source_mappings": [f"sm_{t}_root"],
            "columns": [{"column_id": "c_eu", "fact": EU, "operator": "EQ", "value_type": "BOOLEAN"},
                        {"column_id": "c_ty", "fact": TYPE, "operator": "EQ", "value_type": "ENUM"}],
            "rows": [{"row_id": "1", "cells": {"c_eu": True, "c_ty": "CREDIT_INSTITUTION"}, "source_mappings": [f"sm_{t}_a"]}]}


def _vectors() -> list:
    return [{"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2025-06-01",
             "facts": {EU: eu, TYPE: "CREDIT_INSTITUTION"}, "expected_outcome": out}
            for vid, cls, eu, out in (("P", "POSITIVE", True, "APPLIES"), ("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                                      ("U", "UNKNOWN", UNKNOWN, "UNCERTAIN"))]


def _at(ast, *path):
    for p in path:
        ast = ast[p]
    return ast


A = ("children", 0)
# What a rule may not state: (change to a valid AST, §18 code, node it is reported on, field named)
STATED = {
    "top_level_field": (lambda a: a.update(label="EU banks"), "RUL_SCHEMA_INVALID", "r_root", "label"),
    "top_level_field_with_null": (lambda a: a.update(note=None), "RUL_SCHEMA_INVALID", "r_root", "note"),
    "nested_misspelled_field": (lambda a: _at(a, *A).update(operater="GTE"), "RUL_SCHEMA_INVALID", "r_a", "operater"),
    "spec_operand_names": (lambda a: _at(a, *A).update(left={"node_type": "FACT_REF"}), "RUL_SCHEMA_INVALID", "r_a", "left"),
    "fact_ref_field": (lambda a: _at(a, *A, "args", 0).update(expected_type="ENUM"), "RUL_SCHEMA_INVALID", "r_af",
                       "expected_type"),
    "const_field": (lambda a: _at(a, *A, "args", 1).update(unit="EUR"), "RUL_SCHEMA_INVALID", "r_ac", "unit"),
    "children_on_a_predicate": (lambda a: _at(a, *A).update(children=[]), "RUL_SCHEMA_INVALID", "r_a", "children"),
    "table_flag_on_a_predicate": (lambda a: _at(a, *A).update(decision_table=False), "RUL_SCHEMA_INVALID", "r_a",
                                  "decision_table"),
    "prohibited_field": (lambda a: _at(a, *A, "args", 1).update(SQL="select 1"), "RUL_PROHIBITED_CONSTRUCT", "r_ac", "SQL"),
    "unknown_operator": (lambda a: _at(a, *A).update(operator="MATCHES"), "RUL_UNKNOWN_OPERATOR", "r_a", "operator"),
    "operator_in_lower_case": (lambda a: _at(a, *A).update(operator="eq"), "RUL_UNKNOWN_OPERATOR", "r_a", "operator"),
    "unknown_node_type": (lambda a: _at(a, *A).update(node_type="XOR"), "RUL_UNKNOWN_NODE", "r_a", "node_type"),
    "children_not_a_list": (lambda a: a.update(children={"a": 1}), "RUL_SCHEMA_INVALID", "r_root", "children"),
    "children_an_empty_text": (lambda a: a.update(children=""), "RUL_SCHEMA_INVALID", "r_root", "children"),
    "child_not_a_node": (lambda a: a["children"].append("EU"), "RUL_SCHEMA_INVALID", None, "children"),
    "args_not_a_list": (lambda a: _at(a, *A).update(args={"fact": EU}), "RUL_SCHEMA_INVALID", "r_a", "args"),
    "arg_not_a_node": (lambda a: _at(a, *A).update(args=[EU, True]), "RUL_SCHEMA_INVALID", None, "args"),
    "flag_as_text": (lambda a: _at(a, *A).update(inherits_mapping="false"), "RUL_SCHEMA_INVALID", "r_a", "inherits_mapping"),
    "mappings_as_text": (lambda a: a.update(source_mappings="sm_r_root"), "RUL_SCHEMA_INVALID", "r_root", "source_mappings"),
    "fact_not_a_key": (lambda a: _at(a, *A, "args", 0).update(fact=[EU]), "RUL_FACT_REF_INVALID", "r_af", "fact"),
    "literal_type_not_a_name": (lambda a: _at(a, *A, "args", 1).update(type=5), "RUL_SCHEMA_INVALID", "r_ac", "type"),
    "context_key_now": (lambda a: _at(a, *A)["args"].__setitem__(1, {"node_type": "CONTEXT_REF", "node_id": "r_x",
                                                                     "key": "now"}),
                        "RUL_PROHIBITED_CONSTRUCT", "r_x", "key"),
    # below an operand error the rest of the branch is still read
    "unknown_field_below_an_unknown_operator": (
        lambda a: (_at(a, *A).update(operator="MATCHES"), _at(a, *A, "args", 0).update(alias="eu")),
        "RUL_SCHEMA_INVALID", "r_af", "alias"),
    "unknown_field_below_a_missing_operand": (
        lambda a: (_at(a, *A)["args"].pop(), _at(a, *A, "args", 0).update(alias="eu")),
        "RUL_SCHEMA_INVALID", "r_af", "alias"),
}
# What a draft may still lack or have wrong while it is written: saved, and stopped by validation.
UNFINISHED = {
    "empty_root": lambda a: a.update(children=[]),
    "missing_operand": lambda a: _at(a, *A)["args"].pop(),
    "missing_operator": lambda a: _at(a, *A).pop("operator"),
    "missing_node_type": lambda a: _at(a, *A).pop("node_type"),
    "missing_node_id": lambda a: _at(a, *A).pop("node_id"),
    "null_literal": lambda a: _at(a, *A, "args", 1).update(value=None),
    "unknown_fact": lambda a: _at(a, *A, "args", 0).update(fact="entity.not_defined"),
    "type_mismatch": lambda a: _at(a, *A, "args", 1).update(value="yes"),
    "duplicate_node_id": lambda a: _at(a, "children", 1).update(node_id="r_a"),
}


def _changed(change, ast=None) -> dict:
    a = ast or _ast()
    change(a)
    return a


# ------------------------------------------------------------------------------------------------ validation
@pytest.mark.parametrize("case", sorted(STATED))
def test_validation_reports_what_the_rule_language_does_not_have(case):
    from app.engines import rules
    change, code, node_id, field = STATED[case]
    rep = rules.validate(_changed(change), FD, {})
    assert rep["ok"] is False
    assert (code, node_id, field) in {(i["code"], i["node_id"], i.get("field")) for i in rep["issues"]}, rep["issues"]


@pytest.mark.parametrize("nt", ["ALL", "ANY", "NOT", "PREDICATE", "FACT_REF", "CONST", "SET_REF", "CONTEXT_REF"])
def test_every_node_type_is_closed_and_the_message_names_its_fields(nt):
    from app.engines import rules
    assert set(rules.NODE_FIELDS) == rules.NODE_TYPES
    issues = [i for i in rules.validate({"node_type": nt, "node_id": "n", "zeta": 1, "alpha": 2}, FD, {})["issues"]
              if "unknown field" in i["message"]]
    assert [i["field"] for i in issues] == ["alpha", "zeta"]  # one per field, in a fixed order
    assert all(i["severity"] == "ERROR" and i["node_id"] == "n" for i in issues)
    assert all(f in issues[0]["message"] for f in rules.NODE_COMMON_FIELDS | rules.NODE_FIELDS[nt])


def test_valid_formats_stay_valid_with_their_hash():
    """Every accepted form: AST, table, row and single-match metadata, NOT, set, context, explicit false and null flags."""
    from app.engines import rules
    sets = {"sv": {"element_type": "ENUM", "members": ["CREDIT_INSTITUTION"], "hash": "h"}}
    rich = {"node_type": "ALL", "node_id": "x", "source_mappings": ["s"], "children": [
        {"node_type": "NOT", "node_id": "n", "child": _pred("p1", EU, "BOOLEAN", False, inherits_mapping=False)},
        {"node_type": "ANY", "node_id": "y", "single_match": False, "children": [
            _pred("p2", EU, "BOOLEAN", True, compiler_generated=True), _pred("p3", EU, "BOOLEAN", False)]},
        {"node_type": "PREDICATE", "node_id": "p4", "operator": "IN", "inherits_mapping": True, "source_mappings": None,
         "args": [{"node_type": "FACT_REF", "node_id": "f4", "fact": TYPE},
                  {"node_type": "SET_REF", "node_id": "s4", "set_version_id": "sv"}]},
        {"node_type": "PREDICATE", "node_id": "p5", "operator": "DATE_ON_OR_AFTER",
         "args": [{"node_type": "CONTEXT_REF", "node_id": "c5", "key": "effective_at"},
                  {"node_type": "CONST", "node_id": "k5", "type": "DATE", "value": "2025-01-01"}]}]}
    compiled, issues = rules.compile_decision_table(_table())
    assert issues == []
    single, issues = rules.compile_decision_table({**_table("u"), "table_mode": "SINGLE_MATCH_VALIDATED"})
    assert issues == [] and single["single_match"] is True
    for ast in (_ast(), rich, compiled, single):
        rep = rules.validate(ast, FD, sets)
        assert rep["ok"], rep["issues"]
        assert rules.draft_schema_problems(ast, None, []) == [] and rules.execution_problem(ast) is None
        assert rules.unknown_field_problems(ast) == []
    # The hash input is unchanged: a rule released before this check keeps the hash it was signed with (§12).
    assert rules.ast_hash(_ast(), {}) == "b2fcad39a2e4bce3bae58d35957f74ea53486ac9081bca6be5a4f1bf7e04e680"


def test_every_seeded_release_still_conforms_and_keeps_its_hash(client):
    from app.db import AdminSession
    from app.engines import applicability as appl, rules
    from app.models import RuleDraft, RuleVersion
    with AdminSession() as db:
        fd, sets = appl.load_fact_defs(db), appl.load_sets(db)
        seeded = [(rv, d) for rv, d in db.execute(select(RuleVersion, RuleDraft).join(
            RuleDraft, RuleDraft.draft_id == RuleVersion.draft_id).where(RuleDraft.author_id == "actor-encoder"))]
        assert len(seeded) >= 3
        for rv, d in seeded:
            assert rules.validate(rv.canonical_ast, fd, sets)["ok"], rv.rule_version_id
            assert rules.draft_schema_problems(d.ast, d.decision_table, d.golden_vectors) == []
            assert rules.ast_hash(rv.canonical_ast, {r["set_version_id"]: r["sha256"] for r in rv.set_refs}) == rv.ast_hash
            assert rules.run_golden_vectors(rv.canonical_ast, rv.golden_vectors, fd, sets)["all_passed"]
            appl.require_rule_schema(rv)


# ------------------------------------------------------------------------------------------------ golden vectors
def test_a_vector_with_an_unknown_field_fails_instead_of_passing_unchecked():
    """A misspelled trace_assertions was ignored: the vector passed although its trace expectation is wrong."""
    from app.engines import rules
    good = {**_vectors()[0], "trace_assertions": {"r_a": "TRUE"}, "review_status": "LEGAL_REVIEWED"}
    assert rules.run_golden_vectors(_ast(), [good], FD, {})["all_passed"]
    bad = {**_vectors()[0], "trace_assertion": {"r_a": "FALSE"}}
    out = rules.run_golden_vectors(_ast(), [bad], FD, {})
    assert out["all_passed"] is False
    r = out["results"][0]
    assert r["error"] == "RUL_SCHEMA_INVALID" and r["issues"][0]["field"] == "trace_assertion"


# ------------------------------------------------------------------------------------------------ the evaluator
FACTS = {EU: {"known": True, "value": False}, TYPE: {"known": True, "value": "CREDIT_INSTITUTION"}}


def _const(change):
    return lambda n: change(n["args"][1])


@pytest.mark.parametrize("change, code", [
    (lambda n: n.update(operator="MATCHES"), "RUL_UNKNOWN_OPERATOR"),
    (lambda n: n.update(node_type="XOR"), "RUL_UNKNOWN_NODE"),
    (lambda n: n.update(args=n["args"][:1]), "RUL_SCHEMA_INVALID"),
    (lambda n: n.update(args="x"), "RUL_SCHEMA_INVALID"),
    (lambda n: n.pop("node_id"), "RUL_SCHEMA_INVALID"),
    (lambda n: (n.clear(), n.update(node_type="ALL", node_id="e", children=[])), "RUL_SCHEMA_INVALID"),
    (lambda n: (n.clear(), n.update(node_type="FACT_REF", node_id="e", fact=EU)), "RUL_UNKNOWN_NODE"),
    (lambda n: n["args"].__setitem__(1, _pred("e", EU, "BOOLEAN", True)), "RUL_UNKNOWN_NODE"),
    (_const(lambda c: c.update(type="WORD")), "RUL_SCHEMA_INVALID"),
    (_const(lambda c: c.pop("value")), "RUL_SCHEMA_INVALID"),
    (_const(lambda c: (c.clear(), c.update(node_type="CONTEXT_REF", node_id="e", key="now"))), "RUL_PROHIBITED_CONSTRUCT"),
    (_const(lambda c: (c.clear(), c.update(node_type="SET_REF", node_id="e"))), "RUL_SCHEMA_INVALID"),
], ids=["operator", "node-type", "operand-count", "operands-text", "no-node-id", "no-children", "value-as-condition",
        "condition-as-value", "literal-type", "literal-without-value", "context-key", "set-unnamed"])
def test_an_unsupported_structure_is_refused_even_where_the_evaluator_would_not_reach_it(change, code):
    """The first condition is FALSE, so the ALL is decided before the second is read: the rule gave an outcome."""
    from app.engines import rules
    ast = _ast()
    assert rules.evaluate(ast, FACTS, FT, {}, {"effective_at": "2025-06-01"})["outcome"] == "DOES_NOT_APPLY"
    change(ast["children"][1])
    with pytest.raises(rules.RuleError) as e:
        rules.evaluate(ast, FACTS, FT, {}, {"effective_at": "2025-06-01"})
    assert e.value.code == code


# ------------------------------------------------------------------------------------------------ the API
@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Rule Schema Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TEN, legal_name=f"{TEN} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TEN, actor_type="HUMAN", display_name="RSS CCO", roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Rule Schema Act",
        "locator": f"OJ L {TAG}/rss", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RSS-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 3", "valid_from": "2025-01-01", "provisions": [
            {"locator": "Art. 3(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert rv.status_code in (200, 201), rv.text
    S["rv"] = rv.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    return True


def _definition() -> str:
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RSS_{TAG}_{next(_n)}", title="Rule schema obligation", subject_type="LEGAL_ENTITY",
                                 instrument_id=inst.instrument_id, coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]], material=True)
        db.add(o)
        db.commit()
        return o.obligation_definition_id


def _body(ast=None, table=None, *, odef=None, tag="r", **more) -> dict:
    p = S["rv"]["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{tag}_{m}", "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for m in ("root", "a", "b")]
    return {"obligation_definition_id": odef or _definition(), "authoring_mode": "DECISION_TABLE" if table else "AST",
            "ast": ast, "decision_table": table, "golden_vectors": _vectors(), "source_mappings": maps,
            "valid_from": "2025-01-01", "change_class": "EXECUTABLE_OUTCOME", **more}


def _step(client, did, step):
    actor = {"validate": AUTHOR, "test": AUTHOR, "sandbox": AUTHOR, "submit-review": AUTHOR, "peer-approve": PEER,
             "legal-approve": LEGAL, "shadow": RELEASE, "publish": RELEASE}[step]
    body = {"publish": {"label": f"rss-{did[:8]}", "changelog": "x"},
            "sandbox": {"facts": {EU: True}, "effective_at": "2025-06-01"}}.get(step)
    return client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor), **({"json": body} if body else {}))


def _publish(client, body) -> dict:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    for step in ("submit-review", "peer-approve", "legal-approve", "shadow", "publish"):
        done = _step(client, r.json()["draft_id"], step)
        assert done.status_code == 200, (step, done.text)
    return done.json()["rule_version"]


def _refusal(r, code, field, status=422) -> None:
    assert r.status_code == status, r.text
    d = r.json()["detail"]
    assert d["message"] and d["error"] in {i["code"] for i in d["validation"]["issues"]}
    assert (code, field) in {(i["code"], i.get("field")) for i in d["validation"]["issues"]}, d
    assert d["validation"]["ok"] is False and d["validation"]["error_count"] >= 1


@pytest.mark.parametrize("case", sorted(STATED))
def test_saving_refuses_it_and_writes_nothing(client, world, case):
    change, code, _, field = STATED[case]
    good = _body(_ast())
    kept = client.post("/api/rules/drafts", headers=H(AUTHOR), json=good).json()
    bad = {**good, "ast": _changed(change)}
    before = db_fingerprint()
    _refusal(client.post("/api/rules/drafts", headers=H(AUTHOR), json=bad), code, field)
    _refusal(client.put(f"/api/rules/drafts/{kept['draft_id']}", headers=H(AUTHOR), json=bad), code, field)
    assert db_fingerprint() == before


@pytest.mark.parametrize("change, code, field", [
    (lambda b: b["decision_table"].update(hit_policy="FIRST"), "RUL_SCHEMA_INVALID", "hit_policy"),
    (lambda b: b["decision_table"]["columns"][0].update(operater="GTE"), "RUL_SCHEMA_INVALID", "operater"),
    (lambda b: b["decision_table"]["columns"][0].update(operator="LIKE"), "RUL_UNKNOWN_OPERATOR", "operator"),
    (lambda b: b["decision_table"]["rows"][0].update(comment="x"), "RUL_SCHEMA_INVALID", "comment"),
    (lambda b: b["decision_table"]["rows"][0].update(row_result="NO_MATCH"), "RUL_SCHEMA_INVALID", "row_result"),
    (lambda b: b["decision_table"]["rows"][0]["cells"].update(c_ty={"set_version_id": "s", "negate": True}),
     "RUL_SCHEMA_INVALID", "negate"),
    (lambda b: b["decision_table"].update(rows={"1": {}}), "RUL_SCHEMA_INVALID", "rows"),
    (lambda b: b["decision_table"].update(columns=["c_eu"]), "RUL_SCHEMA_INVALID", "columns"),
    (lambda b: b["golden_vectors"][0].update(trace_assertion={}), "RUL_SCHEMA_INVALID", "trace_assertion"),
], ids=["table", "column", "operator", "row", "row-result", "cell", "rows-object", "column-text", "vector"])
def test_saving_refuses_it_in_a_decision_table_or_vector(client, world, change, code, field):
    body = _body(table=_table("r"))
    kept = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert kept.status_code == 200, kept.text
    bad = copy.deepcopy(body)
    change(bad)
    before = db_fingerprint()
    _refusal(client.post("/api/rules/drafts", headers=H(AUTHOR), json=bad), code, field)
    _refusal(client.put(f"/api/rules/drafts/{kept.json()['draft_id']}", headers=H(AUTHOR), json=bad), code, field)
    assert db_fingerprint() == before


@pytest.mark.parametrize("case", sorted(UNFINISHED))
def test_an_unfinished_rule_is_saved_and_stopped_by_validation(client, world, case):
    """§10: a DRAFT is "Editable"; VALIDATION_FAILED "cannot advance". The rule page starts from an ALL without children."""
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body(_changed(UNFINISHED[case])))
    assert r.status_code == 200, r.text
    did = r.json()["draft_id"]
    assert _step(client, did, "validate").json()["ok"] is False
    assert _step(client, did, "submit-review").status_code == 409


@pytest.mark.parametrize("mode", ["AST", "DECISION_TABLE"])
def test_a_draft_without_a_rule_is_refused_like_any_other(client, world, mode):
    """An AST draft saved with no AST failed validation with no issue at all, and its review was a server error."""
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body(authoring_mode=mode))
    assert r.status_code == 200, r.text
    did = r.json()["draft_id"]
    rep = _step(client, did, "validate").json()
    assert rep["ok"] is False and [i["code"] for i in rep["issues"]] == ["RUL_SCHEMA_INVALID"]
    for step, status in (("test", 422), ("sandbox", 422), ("submit-review", 409)):
        _refusal(_step(client, did, step), "RUL_SCHEMA_INVALID", None, status)


def _set_status(did, status) -> None:
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        d.status, d.peer_reviewer_id = status, PEER if status == "VERIFIED" else d.peer_reviewer_id
        d.legal_reviewer_id = LEGAL if status == "VERIFIED" else None
        db.commit()


@pytest.mark.parametrize("case", ["top_level_field", "spec_operand_names", "const_field", "unknown_operator",
                                  "args_not_a_list"])
def test_no_stage_accepts_a_draft_stored_before_it_was_refused(client, world, monkeypatch, case):
    """Every path to a release, from the state it starts in: each refuses with the same code, the approvals, the shadow
    run and the publication change no row at all, and nothing is ever signed."""
    from app.engines import custody
    signed = []
    monkeypatch.setattr(custody, "sign", lambda *a, **k: signed.append(a))
    change, code, _, field = STATED[case]
    did = store_refused_draft(client, _body(_changed(change)), AUTHOR)
    rep = _step(client, did, "validate").json()
    assert rep["ok"] is False and (code, field) in {(i["code"], i.get("field")) for i in rep["issues"]}
    assert rep["canonical_ast_hash"] is None
    _refusal(_step(client, did, "test"), code, field)
    r = _step(client, did, "sandbox")
    assert r.status_code == 422 and code in {i["code"] for i in r.json()["detail"]["validation"]["issues"]}
    _refusal(_step(client, did, "submit-review"), code, field, 409)
    for status, step in (("IN_REVIEW", "peer-approve"), ("VERIFIED", "shadow"), ("VERIFIED", "publish")):
        _set_status(did, status)
        before = db_fingerprint()
        _refusal(_step(client, did, step), code, field, 409)
        assert db_fingerprint() == before, step
    _set_status(did, "VERIFIED")
    from app.db import AdminSession
    from app.models import RuleDraft, RuleVersion
    with AdminSession() as db:
        db.get(RuleDraft, did).status = "IN_REVIEW"
        db.commit()
    before = db_fingerprint()
    _refusal(_step(client, did, "legal-approve"), code, field, 409)
    assert db_fingerprint() == before
    with AdminSession() as db:
        assert db.execute(select(RuleVersion).where(RuleVersion.draft_id == did)).scalars().all() == []
    assert signed == []


def test_valid_rules_are_saved_published_and_evaluated_as_before(client, world):
    for body in (_body(_ast()), _body(table=_table("r"))):
        rv = _publish(client, body)
        assert rv["version"] == 1 and rv["status"] == "PUBLISHED"
        sid = _subject(client)
        out = _evaluate(client, sid, body["obligation_definition_id"])
        assert out.status_code == 200 and out.json()["outcome"] == "APPLIES", out.text


# ------------------------------------------------------------------------------------------------ released earlier
def _release_below_the_api(base: dict, ast: dict) -> str:
    """The next RuleVersion of `base`'s definition holding `ast`, correctly hashed and signed, as an earlier build could
    have released it."""
    from app.db import AdminSession
    from app.engines import keys, rules
    from app.models import ContentRelease, RuleVersion, new_id
    from app.platform import canonical_json, next_record_seq, sha256_hex
    with AdminSession() as db:
        prev = db.get(RuleVersion, base["rule_version_id"])
        seq, rv_id, cr_id, h = next_record_seq(db), new_id(), new_id(), rules.ast_hash(ast, {})
        db.add(RuleVersion(rule_version_id=rv_id, obligation_definition_id=prev.obligation_definition_id,
                           version=prev.version + 1, valid_from=prev.valid_from, valid_to=None, coverage_mode="ENCODED",
                           rule_schema_version="1.0", operator_set_version="1.0", canonical_ast=rules.canonicalize(ast),
                           ast_hash=h, required_facts=prev.required_facts, set_refs=[], source_mappings=prev.source_mappings,
                           golden_vectors=prev.golden_vectors, status="PUBLISHED", content_release_id=cr_id, record_seq=seq))
        db.flush()
        manifest = json.loads(canonical_json({"label": f"rss-{rv_id[:8]}", "set_refs": [], "rule_versions": [
            {"rule_version_id": rv_id, "ast_sha256": h, "rule_schema_version": "1.0", "operator_set_version": "1.0",
             "valid_from": prev.valid_from.isoformat(), "valid_to": None}]}))
        mb = canonical_json(manifest)
        db.add(ContentRelease(content_release_id=cr_id, label=f"rss-{rv_id[:8]}", manifest=manifest,
                              manifest_hash=sha256_hex(mb), signature=keys.sign(mb), signer_key_id=keys.signer_key_id(),
                              changelog="probe", released_by=RELEASE, cell_received_seq=seq))
        db.commit()
        return rv_id


def _subject(client) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid = f"s-rss-{TAG.lower()}-{next(_n)}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=f"e-{sid}", tenant_id=TEN, legal_name=f"{sid} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.add(Subject(subject_id=sid, tenant_id=TEN, entity_id=f"e-{sid}", subject_type="LEGAL_ENTITY",
                       display_name=f"{sid} Ltd"))
        db.commit()
    at = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    for key, value in ((EU, True), (TYPE, "CREDIT_INSTITUTION")):
        assert client.post(f"/api/subjects/{sid}/facts", headers=H(CCO),
                           json={"fact_key": key, "value": value, "valid_from": at}).status_code == 200
    return sid


def _evaluate(client, sid, odef):
    return client.post("/api/applicability/evaluations", headers=H(CCO),
                       json={"subject_id": sid, "obligation_definition_id": odef})


@pytest.mark.parametrize("case", ["nested_misspelled_field", "prohibited_field", "unknown_operator"])
def test_an_earlier_release_that_does_not_conform_decides_nothing_new(client, world, case):
    """An error, never an outcome and never a fallback to the conforming version before it (APP-REQ-006/019); a corrected
    release restores evaluation."""
    odef = _definition()
    v1 = _publish(client, _body(_ast(), odef=odef))
    sid = _subject(client)
    change, code, _, field = STATED[case]
    bad = _release_below_the_api(v1, _changed(change))
    before = db_fingerprint()
    r = _evaluate(client, sid, odef)
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert (d["error"], d["reason"], d["rule_version_id"]) == ("SCHEMA_INCOMPATIBLE", code, bad)
    assert d["validation"]["issues"][0]["code"] == code
    assert db_fingerprint() == before
    v3 = _publish(client, _body(_ast(), odef=odef))
    r = _evaluate(client, sid, odef)
    assert r.status_code == 200 and r.json()["rule_version_id"] == v3["rule_version_id"], r.text


def test_a_decision_recorded_under_such_a_release_still_replays(client, world, monkeypatch):
    """§21 "Historical: Old RuleVersion ... can be replayed after newer releases without reinterpretation": the extra field
    changed no result, so the recorded decision is read and reproduced exactly."""
    from app.engines import applicability as appl
    odef = _definition()
    v1 = _publish(client, _body(_ast(), odef=odef))
    sid = _subject(client)
    old = _release_below_the_api(v1, _changed(STATED["top_level_field"][0]))
    with monkeypatch.context() as earlier_build:  # the build that recorded it made no such check
        earlier_build.setattr(appl, "require_rule_schema", lambda rv: None)
        e = _evaluate(client, sid, odef)
        assert e.status_code == 200 and e.json()["rule_version_id"] == old, e.text
    r = client.get(f"/api/applicability/evaluations/{e.json()['evaluation_id']}", headers=H(CCO))
    assert r.status_code == 200 and r.json()["outcome"] == "APPLIES"
    assert r.json()["replay"]["status"] == "REPRODUCED", r.json()["replay"]
