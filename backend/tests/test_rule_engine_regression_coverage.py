"""Rules-engine regression coverage for ZA-RUL-001 RUL-REQ-004, -006, -015, -017, -018, -023 and -025.

Tests only. Every assertion comes from the controlled text below and from what the implementation already does; no
production behaviour is changed and nothing the specification leaves undecided is asserted (see "Not asserted").

Controlling text (ZA-RUL-001 v1.0 unless stated):
  RUL-REQ-004  "Rules MUST execute under three-valued TRUE/FALSE/UNKNOWN semantics consistent with ZA-APP-001".
               §06 ALL, ANY and NOT truth tables; "The evaluator may short-circuit only where the final result cannot
               change ... The trace records NOT_EVALUATED / short-circuit rather than fabricating a truth value. Only
               UNKNOWNs on material paths populate the required missing-fact set". §05 per-operator UNKNOWN propagation
               (IN: "UNKNOWN if left operand or required referenced set unavailable"). §07 ANY_MATCH row states.
               ZA-APP-001 §05 core (n-ary ALL/ANY; Predicate UNKNOWN when a "Required fact [is] unavailable/
               conflicting/invalid"; "Final mapping: TRUE APPLIES, FALSE DOES_NOT_APPLY, UNKNOWN UNCERTAIN") and §03
               output contract (missing_facts, non_material_unknowns). RUL-INV-04 totality.
  RUL-REQ-006  "Binding rules MUST NOT use runtime NOW/current-time functions; temporal logic uses explicit
               context/facts from the frozen input bundle". §05 prohibited "Runtime date functions such as NOW(); rules
               use explicit ContextRef(effective_at) or typed facts so reconstruction is deterministic"; §04
               ContextRefNode "key = effective_at only in v1"; §11 stage 1 "unknown node/operator/field rejected"; §18
               RUL_PROHIBITED_CONSTRUCT, RUL_UNKNOWN_NODE, RUL_UNKNOWN_OPERATOR, RUL_TYPE_MISMATCH; ZA-APP-001 §03
               frozen EvaluationInputBundle.
  RUL-REQ-015  "Compiler normalization MUST preserve legal traceability and node/row origin mapping". §07 tables
               "compile deterministically", rows have a "Stable row_id" and each row "maps to at least one
               source/interpretation reference"; §08 "Compiler-generated normalization nodes inherit origin source
               mappings"; §11 stage 7 canonicalization ("stable node references"); RUL-INV-11 "Decision-table
               compilation must preserve row identity in the evaluation trace".
  RUL-REQ-017  "Every released RuleVersion MUST pass its mandatory GoldenVectorSet on the target evaluator build".
               §13 expected outcome and trace assertions, minimum vector classes, "ZERO TOLERANCE FOR KNOWN MISMATCH";
               §11 stage 9; §15 "Golden vectors: 100% mandatory vectors pass on target evaluator build"; §18
               RUL_GOLDEN_FAILURE; RUL-REQ-020 publication fails closed.
  RUL-REQ-018  "Changing an expected golden-vector result to resolve a failure MUST be treated as a content/legal
               change requiring review". §13 "Updating the expected result to make a test pass is a legal/content
               change and requires reviewer reapproval"; §10 IN_REVIEW "edits create new draft revision and invalidate
               approvals/tests"; §16 separation of duties and post-approval mutation.
  RUL-REQ-023  "Rules MUST reference released compatible FactDefinitions; retired/draft incompatible facts block
               publication". §11 stage 2; §18 RUL_FACT_REF_INVALID "FactDefinition missing, retired or
               incompatible"; §15 "Any unresolved type/schema/reference error blocks publication"; RUL-INV-03/12.
  RUL-REQ-025  "Rule and decision-table row identifiers used in traces MUST remain stable within a RuleVersion and
               survive authoring round-trip". §04 "node_id is stable within a RuleVersion and MUST survive round-trips
               between AST and visual authoring views"; §07 "Stable row_id"; §12 "Decision-table row identity remains
               meaningful"; §14 diff "by stable node ID"; RUL-INV-11.

Not asserted (open owner decisions; nothing here invents or pins them):
  * RUL-REQ-015: the reserved ID namespace and `origin_node_id` of compiler-generated nodes (§04). The compiler names
    nodes row_<row_id>[_<column_id>[_fact|_val|_set]]; only the invariant that no accepted table merges two conditions
    under one id is asserted, not which tables the naming accepts.
  * RUL-REQ-017: vector classes beyond POSITIVE / NEGATIVE / UNKNOWN (§13 Conflict, Boundary, Temporal, Overlap,
    Regression). Publication now re-checks the three mandatory classes it enforces (asserted in the RUL-REQ-017
    section).
  * RUL-REQ-023: FactDefinition version pinning ("compatible"; FactRefNode expected_type/version) and a FactDefinition
    lifecycle. catalog_fact_definition rows are insert-only RELEASED rows (migration 0004), so a definition that is no
    longer RELEASED is presented through the catalogue loader, as tests/test_rule_golden_vector_integrity.py does.
  * RUL-REQ-025: an AST-to-decision-table projection, and the canonical serialization profile of literals
    (RUL-ADR-01: a DECIMAL literal is released in canonicalize()'s spelling, e.g. "5E+7").
Pure tests need no database; the API tests run on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import ast as pyast
import copy
import itertools
import secrets
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.engines import rules
from conftest import H, add_principal, store_refused_draft
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"REC-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, CCO = f"tenant-rec-{TAG.lower()}", f"rec-cco-{TAG.lower()}"
EU, TYPE, COUNT = "entity.established_in_eu", "entity.financial_entity_type", "entity.employee_count"
DORA_SET = "set_dora_financial_entities@1"  # seeded SetVersion, ENUM members CREDIT_INSTITUTION ... INVESTMENT_FIRM
UNK = {"unknown": "MISSING_REQUIRED_FACT"}
OTHER_BUILD = "za-applicability-evaluator:9.9.9-rul-regression-probe"
EA = "2026-06-01T00:00:00Z"  # live evaluations: an explicit instant inside every rule's valid period
TRUTH = ("TRUE", "FALSE", "UNKNOWN")
OUTCOME = {"TRUE": "APPLIES", "FALSE": "DOES_NOT_APPLY", "UNKNOWN": "UNCERTAIN"}
S: dict = {}
_n = iter(range(10**6))


# ================================================================================================ pure helpers
def _fd(data_type, domain=None, status="RELEASED"):
    return {"data_type": data_type, "enum_domain": domain, "status": status}


ENTITY_TYPES = ["CREDIT_INSTITUTION", "PAYMENT_INSTITUTION", "E_MONEY_INSTITUTION", "INVESTMENT_FIRM",
                "ICT_THIRD_PARTY", "NONE"]
FD = {"a": _fd("BOOLEAN"), "b": _fd("BOOLEAN"), "c": _fd("BOOLEAN"), "e": _fd("BOOLEAN"),
      "n": _fd("INTEGER"), "lo": _fd("INTEGER"), "hi": _fd("INTEGER"), "x": _fd("DECIMAL"), "d": _fd("DATE"),
      "ts": _fd("TIMESTAMP"), "role": _fd("ENUM", ["DEPLOYER", "PROVIDER"]), "cc": _fd("SET<COUNTRY>"),
      EU: _fd("BOOLEAN"), TYPE: _fd("ENUM", ENTITY_TYPES), COUNT: _fd("INTEGER")}
FT = {k: v["data_type"] for k, v in FD.items()}
SETS = {DORA_SET: {"element_type": "ENUM", "members": ENTITY_TYPES[:4], "hash": "h-dora"}}
CTX = {"effective_at": "2027-06-01"}


def fact(nid, key):
    return {"node_type": "FACT_REF", "node_id": nid, "fact": key}


def const(nid, typ, value):
    return {"node_type": "CONST", "node_id": nid, "type": typ, "value": value}


def ctx_ref(nid):
    return {"node_type": "CONTEXT_REF", "node_id": nid, "key": "effective_at"}


def pred(nid, op, *args, sm=("sm",)):
    return {"node_type": "PREDICATE", "node_id": nid, "operator": op, "source_mappings": list(sm), "args": list(args)}


def eq(nid, key, typ, value, sm=("sm",)):
    return pred(nid, "EQ", fact(f"{nid}f", key), const(f"{nid}c", typ, value), sm=sm)


def is_true(nid, key):
    return eq(nid, key, "BOOLEAN", True)


def node(kind, nid, *children, sm=("sm_root",)):
    return {"node_type": kind, "node_id": nid, "source_mappings": list(sm), "children": list(children)}


def neg(nid, child):
    return {"node_type": "NOT", "node_id": nid, "child": child}


def known(value):
    return {"known": True, "value": value, "revision_id": f"rev-{value}"}


def unknown(reason="MISSING_REQUIRED_FACT"):
    return {"known": False, "reason": reason}


def state(s):
    """A BOOLEAN fact input that makes is_true() evaluate to `s` (TRUE / FALSE / UNKNOWN)."""
    return unknown() if s == "UNKNOWN" else known(s == "TRUE")


def run(ast, facts, ctx=CTX, sets=None):
    return rules.evaluate(ast, facts, FT, SETS if sets is None else sets, ctx)


def walk(n):
    """Every node object of an AST or trace, depth first, in source order."""
    if isinstance(n, dict):
        yield n
        for k in ("children", "args"):
            for c in n.get(k) or []:
                yield from walk(c)
        if isinstance(n.get("child"), dict):
            yield from walk(n["child"])


def by_id(n) -> dict:
    return {x["node_id"]: x for x in walk(n) if "node_id" in x}


def results(trace) -> dict:
    return {t["node_id"]: t.get("result") for t in walk(trace)}


def issue_at(rep: dict) -> set:
    return {(i["code"], i["node_id"]) for i in rep["issues"]}


def table(t="dt", *, rows=None, mode="ANY_MATCH"):
    """ANY_MATCH unless `mode`: R1 an EU credit institution; R2 an EU entity of at least 250 employees; R3 an EU entity
    of a DORA financial-entity type (SetRef cell). Each row and the table carry their own source mapping."""
    return {"decision_table_id": f"{t}_dt", "table_mode": mode, "source_mappings": [f"sm_{t}_root"],
            "columns": [{"column_id": "est", "fact": EU, "operator": "EQ", "value_type": "BOOLEAN"},
                        {"column_id": "type", "fact": TYPE, "operator": "EQ", "value_type": "ENUM"},
                        {"column_id": "count", "fact": COUNT, "operator": "GTE", "value_type": "INTEGER"},
                        {"column_id": "sector", "fact": TYPE, "operator": "IN", "value_type": "ENUM"}],
            "rows": rows if rows is not None else [
                {"row_id": "R1", "cells": {"est": True, "type": "CREDIT_INSTITUTION", "count": "ANY", "sector": "ANY"},
                 "source_mappings": [f"sm_{t}_R1"], "row_note": "EU credit institutions"},
                {"row_id": "R2", "cells": {"est": True, "type": "ANY", "count": 250, "sector": "ANY"},
                 "source_mappings": [f"sm_{t}_R2"]},
                {"row_id": "R3", "cells": {"est": True, "type": "ANY", "count": "ANY",
                                           "sector": {"set_version_id": DORA_SET}},
                 "source_mappings": [f"sm_{t}_R3"]}]}


def compiled(t="dt", **kw) -> dict:
    ast, issues = rules.compile_decision_table(table(t, **kw))
    assert issues == [], issues
    return ast


def entity_facts(eu, typ, count) -> dict:
    """Resolved inputs for the table's three facts; "UNKNOWN" makes one unresolved."""
    return {k: (unknown() if v == "UNKNOWN" else known(v)) for k, v in ((EU, eu), (TYPE, typ), (COUNT, count))}


ENTITY_STATES = list(itertools.product((True, False, "UNKNOWN"), ("CREDIT_INSTITUTION", "NONE", "UNKNOWN"),
                                       (10, 250, "UNKNOWN")))


# ================================================================================================ RUL-REQ-004
def _core(kind: str, states) -> str:
    """ZA-APP-001 §05 "Three-valued logic core", transcribed: ALL is TRUE when all children are TRUE, FALSE when any
    child is FALSE, otherwise (no FALSE and at least one UNKNOWN) UNKNOWN; ANY is TRUE when any child is TRUE, FALSE
    when all children are FALSE, otherwise UNKNOWN."""
    if kind == "ALL":
        return "FALSE" if "FALSE" in states else "UNKNOWN" if "UNKNOWN" in states else "TRUE"
    return "TRUE" if "TRUE" in states else "UNKNOWN" if "UNKNOWN" in states else "FALSE"


@pytest.mark.parametrize("arity", [3, 4])
@pytest.mark.parametrize("kind", ["ALL", "ANY"])
def test_rul004_n_ary_all_and_any_follow_the_app_three_valued_core(kind, arity):
    """Every combination of child states for 3 and 4 children (the 2-child tables are tests/test_engines.py): outcome,
    trace root and the §05 final mapping agree with the APP §05 core."""
    keys = ["a", "b", "c", "e"][:arity]
    ast = node(kind, "r", *[is_true(f"p{i}", k) for i, k in enumerate(keys)])
    assert rules.validate(ast, FD, {})["ok"]
    for combo in itertools.product(TRUTH, repeat=arity):
        out = run(ast, {k: state(s) for k, s in zip(keys, combo)})
        expected = _core(kind, combo)
        assert (out["truth"], out["outcome"], out["trace"]["result"]) == (expected, OUTCOME[expected], expected), combo


def test_rul004_not_inverts_known_values_and_keeps_unknown():
    once = neg("n", is_true("p", "a"))
    twice = neg("n2", neg("n1", is_true("p", "a")))
    for s, expected in (("TRUE", "FALSE"), ("FALSE", "TRUE"), ("UNKNOWN", "UNKNOWN")):
        out = run(once, {"a": state(s)})
        assert (out["truth"], out["outcome"]) == (expected, OUTCOME[expected]), s
        assert out["missing_facts"] == (["a"] if s == "UNKNOWN" else []), s
        assert run(twice, {"a": state(s)})["truth"] == s  # NOT(NOT(x)) is x, UNKNOWN included


# operator -> (arguments, known inputs, the truth they give). Every FACT_REF argument is made UNKNOWN in turn.
OPERATORS = {
    "EQ": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 5}, "TRUE"),
    "NEQ": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 5}, "FALSE"),
    "LT": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 4}, "TRUE"),
    "LTE": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 6}, "FALSE"),
    "GT": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 5}, "FALSE"),
    "GTE": ([fact("f", "n"), const("k", "INTEGER", 5)], {"n": 5}, "TRUE"),
    "BETWEEN_INCL": ([fact("f", "n"), fact("l", "lo"), fact("h", "hi")], {"n": 10, "lo": 10, "hi": 20}, "TRUE"),
    "IN": ([fact("f", "role"), const("k", "SET<ENUM>", ["DEPLOYER"])], {"role": "PROVIDER"}, "FALSE"),
    "NOT_IN": ([fact("f", "role"), const("k", "SET<ENUM>", ["DEPLOYER"])], {"role": "PROVIDER"}, "TRUE"),
    "INTERSECTS": ([fact("f", "cc"), const("k", "SET<COUNTRY>", ["DE", "FR"])], {"cc": ["FR", "IT"]}, "TRUE"),
    "CONTAINS_ALL": ([fact("f", "cc"), const("k", "SET<COUNTRY>", ["DE", "FR"])], {"cc": ["FR", "IT"]}, "FALSE"),
    "SET_SIZE_GTE": ([fact("f", "cc"), const("k", "INTEGER", 2)], {"cc": ["FR", "IT"]}, "TRUE"),
    "DATE_ON_OR_AFTER": ([fact("f", "d"), const("k", "DATE", "2027-01-01")], {"d": "2027-01-01"}, "TRUE"),
    "DATE_BEFORE": ([fact("f", "d"), const("k", "DATE", "2027-01-01")], {"d": "2027-01-01"}, "FALSE"),
}
# The unknown reasons the fact resolver produces (engines/facts.resolve_fact):
# APP §05 "unavailable/conflicting/invalid".
RESOLVER_REASONS = ("MISSING_REQUIRED_FACT", "FACT_CONFLICT", "FACT_EXPIRED", "LOW_PROVENANCE", "UNSUPPORTED_SOURCE")


@pytest.mark.parametrize("op", sorted(OPERATORS))
def test_rul004_every_operator_is_two_valued_on_known_input_and_unknown_on_any_unknown_operand(op):
    args, inputs, truth = OPERATORS[op]
    ast = pred("p", op, *args)
    assert rules.validate(ast, FD, {})["ok"], rules.validate(ast, FD, {})["issues"]
    out = run(ast, {k: known(v) for k, v in inputs.items()})
    assert (out["truth"], out["outcome"], out["missing_facts"]) == (truth, OUTCOME[truth], [])
    for i, missing in enumerate(sorted(inputs)):
        reason = RESOLVER_REASONS[i % len(RESOLVER_REASONS)]
        out = run(ast, {k: (unknown(reason) if k == missing else known(v)) for k, v in inputs.items()})
        p = out["trace"]
        assert (out["truth"], out["outcome"], p["result"], p["reason_code"]) == \
            ("UNKNOWN", "UNCERTAIN", "UNKNOWN", reason)
        assert out["missing_facts"] == [missing] and out["non_material_unknowns"] == []
        assert [c["result"] for c in p["children"]
                if c["node_type"] == "FACT_REF" and c["fact"] == missing] == ["UNKNOWN"]


def test_rul004_every_resolver_unknown_reason_is_unknown_never_false():
    ast = is_true("p", "a")
    for reason in RESOLVER_REASONS:
        out = run(ast, {"a": unknown(reason)})
        assert (out["truth"], out["outcome"], out["trace"]["reason_code"]) == ("UNKNOWN", "UNCERTAIN", reason)
        out = run(neg("n", ast), {"a": unknown(reason)})  # nor TRUE through a negation
        assert out["truth"] == "UNKNOWN" and out["missing_facts"] == ["a"]


def test_rul004_an_unavailable_set_version_makes_membership_unknown_never_false():
    """§05 IN "UNKNOWN if left operand or required referenced set unavailable" (NOT_IN: "UNKNOWN propagates")."""
    sets = {"set_roles@1": {"element_type": "ENUM", "members": ["DEPLOYER"], "hash": "h"}}
    for op, member_truth in (("IN", "TRUE"), ("NOT_IN", "FALSE")):
        ast = pred("p", op, fact("f", "role"),
                   {"node_type": "SET_REF", "node_id": "s", "set_version_id": "set_roles@1"})
        assert rules.validate(ast, FD, sets)["ok"]
        assert run(ast, {"role": known("DEPLOYER")}, sets=sets)["truth"] == member_truth
        out = run(ast, {"role": known("DEPLOYER")}, sets={})
        trace = by_id(out["trace"])
        assert (out["truth"], out["outcome"], trace["p"]["reason_code"]) == ("UNKNOWN", "UNCERTAIN", "RULE_GAP"), op
        assert trace["s"]["result"] == "UNKNOWN"
        assert out["missing_facts"] == []  # APP §03 missing_facts are FactDefinition IDs; a set is not one


@pytest.mark.parametrize("kind, decisive", [("ALL", "FALSE"), ("ANY", "TRUE")])
def test_rul004_a_short_circuit_is_recorded_as_not_evaluated_never_as_a_truth_value(kind, decisive):
    facts = {"a": state(decisive), "b": state("UNKNOWN"), "c": state("UNKNOWN")}
    first = run(node(kind, "r", is_true("p1", "a"), is_true("p2", "b"), is_true("p3", "c")), facts)
    assert first["truth"] == decisive and first["trace"]["children"][0]["result"] == decisive
    for t in first["trace"]["children"][1:]:
        assert t["result"] == "NOT_EVALUATED" and t["short_circuit_reason"] and "children" not in t, t
    # Not evaluated, so not encountered: no missing and no non-material fact is claimed for them.
    assert first["missing_facts"] == [] and first["non_material_unknowns"] == []
    # Decisive child last: every sibling is evaluated, and the unknowns met are non-material (APP §03).
    last = run(node(kind, "r", is_true("p1", "b"), is_true("p2", "c"), is_true("p3", "a")), facts)
    assert last["truth"] == decisive
    assert [t["result"] for t in last["trace"]["children"]] == ["UNKNOWN", "UNKNOWN", decisive]
    assert last["missing_facts"] == [] and last["non_material_unknowns"] == ["b", "c"]


def test_rul004_only_unknowns_on_material_paths_are_missing_facts():
    U, F, T = state("UNKNOWN"), state("FALSE"), state("TRUE")
    inner = node("ALL", "in", is_true("p1", "a"), is_true("p2", "b"))  # FALSE whatever a is, once b is FALSE
    out = run(node("ANY", "r", inner, is_true("p3", "c")), {"a": U, "b": F, "c": U})
    assert (out["outcome"], out["missing_facts"], out["non_material_unknowns"]) == ("UNCERTAIN", ["c"], ["a"])
    # A fact unknown on a material and a non-material path is a missing fact only.
    out = run(node("ANY", "r", node("ALL", "in", is_true("p1", "a"), is_true("p2", "b")), is_true("p3", "a")),
              {"a": U, "b": F})
    assert (out["outcome"], out["missing_facts"], out["non_material_unknowns"]) == ("UNCERTAIN", ["a"], [])
    # NOT keeps materiality.
    out = run(neg("n", node("ALL", "in", is_true("p1", "a"), is_true("p2", "b"))), {"a": U, "b": T})
    assert (out["outcome"], out["missing_facts"]) == ("UNCERTAIN", ["a"])
    # A definite result has no missing fact.
    out = run(node("ALL", "r", is_true("p1", "a"), is_true("p2", "b")), {"a": U, "b": F})
    assert (out["outcome"], out["missing_facts"], out["non_material_unknowns"]) == ("DOES_NOT_APPLY", [], ["a"])


def test_rul004_an_any_match_table_follows_the_section_07_row_states():
    """§07 ANY_MATCH: at least one row TRUE -> TRUE; every row FALSE -> FALSE; no TRUE and at least one UNKNOWN ->
    UNKNOWN. Three rows, each one fact, every combination of row states."""
    t = {"decision_table_id": "am", "table_mode": "ANY_MATCH", "source_mappings": ["sm_am"],
         "columns": [{"column_id": k, "fact": k, "operator": "EQ", "value_type": "BOOLEAN"} for k in ("a", "b", "c")],
         "rows": [{"row_id": f"R{i}", "cells": {k: (True if k == own else "ANY") for k in ("a", "b", "c")},
                   "source_mappings": [f"sm_R{i}"]} for i, own in enumerate(("a", "b", "c"), 1)]}
    ast, issues = rules.compile_decision_table(t)
    assert issues == [] and rules.validate(ast, FD, {})["ok"]
    for combo in itertools.product(TRUTH, repeat=3):
        out = run(ast, {k: state(s) for k, s in zip(("a", "b", "c"), combo)})
        expected = "TRUE" if "TRUE" in combo else "UNKNOWN" if "UNKNOWN" in combo else "FALSE"
        assert (out["truth"], out["outcome"]) == (expected, OUTCOME[expected]), combo
        for row, s in zip(out["trace"]["children"], combo):
            assert row["result"] in (s, "NOT_EVALUATED"), (combo, row)


def test_rul004_every_valid_typed_input_yields_exactly_one_of_the_three_outcomes():
    """RUL-INV-04: any valid typed input yields TRUE, FALSE or UNKNOWN (APPLIES / DOES_NOT_APPLY / UNCERTAIN only,
    APP-REQ-001/020), the trace root carries it, and an outcome is UNCERTAIN exactly when a fact is materially
    missing."""
    ast = node("ALL", "r", node("ANY", "any", pred("p1", "GTE", fact("p1f", "n"), const("p1c", "INTEGER", 250)),
                                pred("p2", "IN", fact("p2f", "role"), const("p2c", "SET<ENUM>", ["DEPLOYER"]))),
               neg("not", is_true("p3", "a")))
    assert rules.validate(ast, FD, {})["ok"]
    seen = set()
    for n, role, a in itertools.product((249, 250, "UNKNOWN"), ("DEPLOYER", "PROVIDER", "UNKNOWN"), TRUTH):
        facts = {"n": unknown() if n == "UNKNOWN" else known(n),
                 "role": unknown() if role == "UNKNOWN" else known(role), "a": state(a)}
        out = run(ast, facts)
        assert out["truth"] in TRUTH and out["outcome"] == OUTCOME[out["truth"]] == OUTCOME[out["trace"]["result"]]
        assert (out["truth"] == "UNKNOWN") == bool(out["missing_facts"]), (n, role, a, out["missing_facts"])
        assert not set(out["missing_facts"]) & set(out["non_material_unknowns"])
        seen.add(out["outcome"])
    assert seen == {"APPLIES", "DOES_NOT_APPLY", "UNCERTAIN"}


# ================================================================================================ RUL-REQ-006
def _on_or_after(left, right=None, *, op="DATE_ON_OR_AFTER", **extra):
    return {"node_type": "PREDICATE", "node_id": "p", "operator": op, "source_mappings": ["sm_p"],
            "args": [left, right if right is not None else const("k", "DATE", "2027-01-01")], **extra}


def _context(key=None, **extra):
    n = {"node_type": "CONTEXT_REF", "node_id": "c", **extra}
    if key is not None:
        n["key"] = key
    return n


# case -> (AST, the §18 code it is refused with, the node the issue names)
TIME_CONSTRUCTS = {
    "context_key_now": (_on_or_after(_context("now")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_NOW": (_on_or_after(_context("NOW")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_today": (_on_or_after(_context("today")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_current_date": (_on_or_after(_context("current_date")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_record_cutoff": (_on_or_after(_context("record_cutoff")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_other_spelling": (_on_or_after(_context("EFFECTIVE_AT")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "context_key_missing": (_on_or_after(_context()), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "now_field_on_a_predicate": (_on_or_after(_context("effective_at"), now=True), "RUL_PROHIBITED_CONSTRUCT", "p"),
    "NOW_field_on_a_context_ref": (_on_or_after(_context("effective_at", NOW="()")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "function_field": (_on_or_after(_context("effective_at", function="today")), "RUL_PROHIBITED_CONSTRUCT", "c"),
    "now_node": (_on_or_after({"node_type": "NOW", "node_id": "c"}), "RUL_UNKNOWN_NODE", "c"),
    "current_date_node": (_on_or_after({"node_type": "CURRENT_DATE", "node_id": "c"}), "RUL_UNKNOWN_NODE", "c"),
    "now_operator": (_on_or_after(_context("effective_at"), op="NOW"), "RUL_UNKNOWN_OPERATOR", "p"),
    "days_since_now_operator": (_on_or_after(fact("c", "d"), op="DAYS_SINCE_NOW"), "RUL_UNKNOWN_OPERATOR", "p"),
    "date_literal_now": (_on_or_after(_context("effective_at"), const("k", "DATE", "now")), "RUL_TYPE_MISMATCH", "k"),
    "date_literal_today": (_on_or_after(_context("effective_at"), const("k", "DATE", "today")), "RUL_TYPE_MISMATCH",
                           "k"),
    "timestamp_literal_now": (_on_or_after(fact("c", "ts"), const("k", "TIMESTAMP", "now"), op="GTE"),
                              "RUL_TYPE_MISMATCH", "k"),
}


@pytest.mark.parametrize("case", sorted(TIME_CONSTRUCTS))
def test_rul006_a_runtime_time_construct_is_refused_at_validation(case):
    ast, code, at = TIME_CONSTRUCTS[case]
    rep = rules.validate(ast, FD, {})
    assert rep["ok"] is False and (code, at) in issue_at(rep), rep["issues"]


def test_rul006_the_explicit_context_ref_and_typed_date_facts_validate():
    for ast in (_on_or_after(ctx_ref("c")), _on_or_after(fact("c", "d")),
                pred("p", "GTE", fact("f", "ts"), const("k", "TIMESTAMP", "2027-01-01T00:00:00Z"))):
        rep = rules.validate(ast, FD, {})
        assert rep["ok"] and rep["error_count"] == 0, rep["issues"]


class _NoClock(datetime):
    @classmethod
    def now(cls, tz=None):
        raise AssertionError("the rule engine read the current time (datetime.now)")

    @classmethod
    def utcnow(cls):
        raise AssertionError("the rule engine read the current time (datetime.utcnow)")

    @classmethod
    def today(cls):
        raise AssertionError("the rule engine read the current date (datetime.today)")


class _NoToday(date):
    @classmethod
    def today(cls):
        raise AssertionError("the rule engine read the current date (date.today)")


@pytest.fixture
def clockless(monkeypatch):
    """The rule engine with every current-time entry point of its date/time classes refusing to answer."""
    monkeypatch.setattr(rules, "datetime", _NoClock)
    monkeypatch.setattr(rules, "date", _NoToday)


# (operator, threshold, effective_at, truth). The wall clock (2026 or later) would answer the opposite in every row.
CONTEXT_CASES = [("DATE_ON_OR_AFTER", "2030-01-01", "2029-12-31", "FALSE"),
                 ("DATE_ON_OR_AFTER", "2030-01-01", "2030-01-01", "TRUE"),
                 ("DATE_ON_OR_AFTER", "2030-01-01", "2030-01-01T00:00:00Z", "TRUE"),
                 ("DATE_BEFORE", "2000-01-01", "1999-12-31", "TRUE"),
                 ("DATE_BEFORE", "2000-01-01", "2000-01-01T00:00:00+00:00", "FALSE")]


@pytest.mark.parametrize("op, threshold, at, truth", CONTEXT_CASES)
def test_rul006_the_stated_effective_at_alone_decides_a_temporal_rule(clockless, op, threshold, at, truth):
    ast = pred("p", op, ctx_ref("c"), const("k", "DATE", threshold))
    assert rules.validate(ast, FD, {})["ok"]
    out = run(ast, {}, ctx={"effective_at": at})
    assert (out["truth"], by_id(out["trace"])["c"]["display_value"]) == (truth, at[:10])
    assert run(ast, {}, ctx={"effective_at": at}) == out  # deterministic: the same input, the same result and trace


@pytest.mark.parametrize("value", [None, "", "now", "today", "NOW()", "CURRENT_DATE"])
def test_rul006_a_missing_or_symbolic_effective_at_is_an_error_never_today(clockless, value):
    ast = pred("p", "DATE_ON_OR_AFTER", ctx_ref("c"), const("k", "DATE", "2000-01-01"))
    with pytest.raises(rules.RuleError) as e:
        run(ast, {}, ctx={"effective_at": value})
    assert e.value.code == "RUL_TYPE_MISMATCH"


def test_rul006_a_rule_without_context_ref_reads_no_time_at_all(clockless):
    for s in TRUTH:
        assert run(is_true("p", "a"), {"a": state(s)}, ctx={})["truth"] == s


def test_rul006_compilation_validation_hashing_and_golden_vectors_read_no_clock(clockless):
    ast = node("ALL", "r", pred("p1", "DATE_ON_OR_AFTER", ctx_ref("c"), const("k", "DATE", "2030-01-01")),
               pred("p2", "GTE", fact("f2", "ts"), const("k2", "TIMESTAMP", "2029-01-01T00:00:00Z")),
               pred("p3", "LT", fact("f3", "d"), const("k3", "DATE", "2031-01-01")))
    tbl, issues = rules.compile_decision_table(table("clk"))
    assert issues == [] and rules.validate(tbl, FD, SETS)["ok"] and rules.validate(ast, FD, {})["ok"]
    assert rules.ast_hash(ast, {}) == rules.ast_hash(rules.canonicalize(ast), {})
    facts = {"ts": "2029-06-01T10:00:00+02:00", "d": "2030-06-01"}
    vectors = [{"vector_id": v, "vector_class": c, "effective_at": at, "facts": facts, "expected_outcome": out}
               for v, c, at, out in (("P", "POSITIVE", "2030-01-01", "APPLIES"),
                                     ("N", "NEGATIVE", "2029-12-31T23:59:59Z", "DOES_NOT_APPLY"),
                                     ("B", "BOUNDARY", "2030-01-01T03:00:00+05:00", "DOES_NOT_APPLY"))]
    vectors.append({"vector_id": "U", "vector_class": "UNKNOWN", "effective_at": "2030-01-01",
                    "facts": {**facts, "ts": UNK}, "expected_outcome": "UNCERTAIN"})
    report = rules.run_golden_vectors(ast, vectors, FD, {})
    assert report["all_passed"] and not report["missing_mandatory_classes"], report


CLOCK_CALLS = {"now", "utcnow", "today", "time", "time_ns", "monotonic", "monotonic_ns", "perf_counter",
               "perf_counter_ns", "process_time", "localtime", "gmtime", "ctime"}


def test_rul006_the_rule_engine_module_calls_no_clock():
    """The pure evaluator, validator and compiler (app/engines/rules.py) import no time module and call no current-time
    function; the coordinator freezes effective_at into the input bundle before the evaluator runs (APP §03)."""
    tree = pyast.parse(Path(rules.__file__).read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in pyast.walk(tree) if isinstance(n, pyast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in pyast.walk(tree) if isinstance(n, pyast.ImportFrom) and n.module}
    assert not imported & {"time", "zoneinfo", "calendar"}, imported
    called = set()
    for n in pyast.walk(tree):
        if isinstance(n, pyast.Call):
            f = n.func
            called.add(f.attr if isinstance(f, pyast.Attribute) else f.id if isinstance(f, pyast.Name) else None)
    assert not called & CLOCK_CALLS, called & CLOCK_CALLS


# ================================================================================================ RUL-REQ-015
def _traceable(n) -> list:
    """Every identifier and legal-provenance field of every node, with its position in the tree."""
    out = []

    def go(x, path):
        if not isinstance(x, dict):
            return
        out.append((path, x.get("node_id"), x.get("node_type"), x.get("row_id"), x.get("source_mappings"),
                    x.get("inherits_mapping"), x.get("decision_table"), x.get("single_match"), x.get("fact"),
                    x.get("operator"), x.get("set_version_id"), x.get("key"), x.get("type")))
        for k in ("children", "args"):
            for i, c in enumerate(x.get(k) or []):
                go(c, (*path, k, i))
        if "child" in x:
            go(x["child"], (*path, "child"))
    go(n, ())
    return out


def _decimal_rule() -> dict:
    return node("ALL", "dr", pred("d1", "GTE", fact("d1f", "x"), const("d1c", "DECIMAL", "50000000.00"), sm=["sm_d1"]),
                neg("dn", {**pred("d2", "GTE", fact("d2f", "x"), const("d2c", "DECIMAL", "100000000.50"), sm=[]),
                           "inherits_mapping": True}), sm=["sm_dr"])


def _single_match_table() -> dict:
    ast, issues = rules.compile_decision_table({
        "decision_table_id": "smt", "table_mode": "SINGLE_MATCH_VALIDATED", "source_mappings": ["sm_smt"],
        "columns": [{"column_id": "type", "fact": TYPE, "operator": "EQ", "value_type": "ENUM"},
                    {"column_id": "est", "fact": EU, "operator": "EQ", "value_type": "BOOLEAN"}],
        "rows": [{"row_id": "R1", "cells": {"type": "CREDIT_INSTITUTION", "est": True}, "source_mappings": ["sm_s1"]},
                 {"row_id": "R2", "cells": {"type": "NONE", "est": True}, "source_mappings": ["sm_s2"]}]})
    assert issues == []
    return ast


def test_rul015_every_compiled_node_maps_back_to_one_table_row_and_column():
    from app.engines.catalog import _walk
    t = table("o")
    ast = compiled("o")
    assert rules.validate(ast, FD, SETS)["ok"]
    assert (ast["node_type"], ast["node_id"], ast["source_mappings"], ast["decision_table"]) == \
        ("ANY", "o_dt", ["sm_o_root"], True)
    cols = {c["column_id"]: c for c in t["columns"]}
    assert [r["row_id"] for r in ast["children"]] == [r["row_id"] for r in t["rows"]]  # authored order and ids kept
    for row, out in zip(t["rows"], ast["children"]):
        rid = row["row_id"]
        assert (out["node_type"], out["node_id"], out["row_id"], out["source_mappings"]) == \
            ("ALL", f"row_{rid}", rid, row["source_mappings"])
        conditions = [c for c in cols if row["cells"][c] != "ANY"]  # an explicit ANY cell compiles to no condition
        assert [p["node_id"] for p in out["children"]] == [f"row_{rid}_{c}" for c in conditions]
        for p, cid in zip(out["children"], conditions):
            left, right = p["args"]
            cell = row["cells"][cid]
            assert (p["operator"], left["fact"], left["node_id"]) == (cols[cid]["operator"], cols[cid]["fact"],
                                                                     f"row_{rid}_{cid}_fact")
            if isinstance(cell, dict):
                assert (right["node_type"], right["node_id"], right["set_version_id"]) == \
                    ("SET_REF", f"row_{rid}_{cid}_set", cell["set_version_id"])
            else:
                assert (right["node_type"], right["node_id"], right["type"], right["value"]) == \
                    ("CONST", f"row_{rid}_{cid}_val", cols[cid]["value_type"], cell)
            assert (p["source_mappings"], p["inherits_mapping"]) == ([], True)
    ids = [n["node_id"] for n in walk(ast)]
    assert len(ids) == len(set(ids))
    # §08: a generated predicate inherits the source mapping of its own row, never another row's or only the table's.
    assert {n["node_id"]: refs for n, refs in _walk(ast) if n["node_type"] == "PREDICATE"} == {
        "row_R1_est": ("sm_o_R1",), "row_R1_type": ("sm_o_R1",), "row_R2_est": ("sm_o_R2",),
        "row_R2_count": ("sm_o_R2",), "row_R3_est": ("sm_o_R3",), "row_R3_sector": ("sm_o_R3",)}


@pytest.mark.parametrize("shape", ["any_match_table", "single_match_table", "ast_with_decimal_literals"])
def test_rul015_canonical_normalization_keeps_every_identifier_and_mapping(shape):
    authored = {"any_match_table": lambda: compiled("cn"), "single_match_table": _single_match_table,
                "ast_with_decimal_literals": _decimal_rule}[shape]()
    canon = rules.canonicalize(authored)
    assert _traceable(canon) == _traceable(authored)
    for a, c in zip(walk(authored), walk(canon)):
        if a.get("node_type") == "CONST":  # only a DECIMAL literal's spelling may change, never its value
            assert (Decimal(c["value"]) == Decimal(a["value"])) if a["type"] == "DECIMAL" else c["value"] == a["value"]
    assert rules.canonicalize(canon) == canon and rules.ast_hash(canon, {}) == rules.ast_hash(authored, {})


def _without_literal_spelling(trace):
    """The trace without the CONST display text (a DECIMAL literal is shown in its canonical spelling; RUL-ADR-01)."""
    t = copy.deepcopy(trace)
    for n in walk(t):
        if n.get("node_type") == "CONST":
            n.pop("display_value", None)
    return t


def test_rul015_the_canonical_artifact_explains_every_outcome_with_the_authored_nodes():
    cases = [(compiled("tr"), [entity_facts(*s) for s in ENTITY_STATES]),
             (_single_match_table(), [entity_facts(eu, typ, 10) for eu, typ, _ in ENTITY_STATES]),
             (_decimal_rule(), [{"x": known(v)} for v in ("50000000", "49999999.99", "100000000.50")]
              + [{"x": unknown()}])]
    for authored, inputs in cases:
        canon = rules.canonicalize(authored)
        for facts in inputs:
            try:
                a = run(authored, facts)
            except rules.RuleError as e:  # a SINGLE_MATCH invariant breach is the same error on both artifacts
                with pytest.raises(rules.RuleError) as again:
                    run(canon, facts)
                assert (again.value.code, again.value.node_id) == (e.code, e.node_id)
                continue
            c = run(canon, facts)
            assert (c["truth"], c["missing_facts"], c["non_material_unknowns"]) == \
                (a["truth"], a["missing_facts"], a["non_material_unknowns"])
            assert _without_literal_spelling(c["trace"]) == _without_literal_spelling(a["trace"])


def test_rul015_generated_identifiers_never_merge_two_conditions():
    """Row "A_b" with column "c" and row "A" with column "b_c" are different conditions whose generated names coincide.
    Whatever naming the owner settles (origin_node_id is open), an accepted table never carries two nodes under one id;
    a refusal names the duplicate (§18 RUL_SCHEMA_INVALID)."""
    t = {"decision_table_id": "col", "table_mode": "ANY_MATCH", "source_mappings": ["sm_col"],
         "columns": [{"column_id": "c", "fact": "a", "operator": "EQ", "value_type": "BOOLEAN"},
                     {"column_id": "b_c", "fact": "b", "operator": "EQ", "value_type": "BOOLEAN"}],
         "rows": [{"row_id": "A_b", "cells": {"c": True, "b_c": "ANY"}, "source_mappings": ["sm_1"]},
                  {"row_id": "A", "cells": {"c": "ANY", "b_c": True}, "source_mappings": ["sm_2"]}]}
    ast, _ = rules.compile_decision_table(t)
    rep = rules.validate(ast, FD, {})
    ids = [n["node_id"] for n in walk(ast)]
    duplicated = {i for i in ids if ids.count(i) > 1}
    assert not (rep["ok"] and duplicated)
    assert {("RUL_SCHEMA_INVALID", d) for d in duplicated} <= issue_at(rep)
    # Names that do not coincide are accepted, each condition under its own node.
    t["columns"][1]["column_id"] = "d"
    for r in t["rows"]:
        r["cells"] = {("d" if k == "b_c" else k): v for k, v in r["cells"].items()}
    ast, issues = rules.compile_decision_table(t)
    ids = [n["node_id"] for n in walk(ast)]
    assert issues == [] and rules.validate(ast, FD, {})["ok"] and len(ids) == len(set(ids))


# ================================================================================================ RUL-REQ-025
def test_rul025_compilation_is_deterministic_and_a_row_is_identified_by_its_row_id():
    first = compiled("id")
    assert compiled("id") == first
    t = table("id")
    for r in t["rows"]:  # key order is presentation only
        r["cells"] = dict(reversed(list(r["cells"].items())))
    t["columns"] = [dict(reversed(list(c.items()))) for c in t["columns"]]
    assert rules.compile_decision_table(t) == (first, [])
    reordered = table("id")
    reordered["rows"].reverse()  # "Drag reorder changes presentation only" (WF-RUL-02)
    moved, issues = rules.compile_decision_table(reordered)
    assert issues == [] and {r["row_id"]: r for r in moved["children"]} == {r["row_id"]: r for r in first["children"]}
    for s in ENTITY_STATES:
        a, b = run(first, entity_facts(*s)), run(moved, entity_facts(*s))
        assert a["outcome"] == b["outcome"], s  # ANY_MATCH: row order is not precedence (§12)
        ra = {r["row_id"]: r for r in a["trace"]["children"] if r["result"] != "NOT_EVALUATED"}
        rb = {r["row_id"]: r for r in b["trace"]["children"] if r["result"] != "NOT_EVALUATED"}
        for rid in ra.keys() & rb.keys():
            assert ra[rid] == rb[rid], (s, rid)


def _two_rows(first_id, second_id) -> dict:
    return {"decision_table_id": "rid", "table_mode": "ANY_MATCH", "source_mappings": ["sm_rid"],
            "columns": [{"column_id": "c", "fact": "a", "operator": "EQ", "value_type": "BOOLEAN"}],
            "rows": [{"row_id": first_id, "cells": {"c": True}, "source_mappings": ["sm_1"]},
                     {"row_id": second_id, "cells": {"c": False}, "source_mappings": ["sm_2"]}]}


@pytest.mark.parametrize("first, second, at", [("R1", "R1", "row_R1"), ("", "R2", "row_"), ("  ", "R2", "row_  ")])
def test_rul025_a_row_id_that_is_repeated_or_blank_is_refused(first, second, at):
    ast, issues = rules.compile_decision_table(_two_rows(first, second))
    rep = rules.validate(ast, FD, {})
    assert rep["ok"] is False and ("RUL_SCHEMA_INVALID", at) in issue_at(rep), rep["issues"]
    assert rules.validate(rules.compile_decision_table(_two_rows("R1", "R2"))[0], FD, {})["ok"]


@pytest.mark.parametrize("row_id", [7, None])
def test_rul025_a_row_without_a_string_row_id_is_never_compiled(row_id):
    t = _two_rows("R1", "R2")
    t["rows"][0]["row_id"] = row_id
    ast, issues = rules.compile_decision_table(t)
    assert ast is None and [i["code"] for i in issues] == ["RUL_SCHEMA_INVALID"]


def test_rul025_node_ids_in_an_ast_are_required_strings_and_unique():
    good = node("ALL", "r", is_true("p1", "a"), is_true("p2", "b"))
    assert rules.validate(good, FD, {})["ok"]
    repeated = node("ALL", "r", is_true("p1", "a"), {**is_true("p2", "b"), "node_id": "p1"})
    assert ("RUL_SCHEMA_INVALID", "p1") in issue_at(rules.validate(repeated, FD, {}))
    for bad in (None, 7):
        p = is_true("p2", "b")
        p.pop("node_id") if bad is None else p.update(node_id=bad)
        rep = rules.validate(node("ALL", "r", is_true("p1", "a"), p), FD, {})
        assert rep["ok"] is False and "RUL_SCHEMA_INVALID" in {i["code"] for i in rep["issues"]}, bad


def test_rul025_every_trace_of_one_artifact_uses_its_identifiers():
    ast = rules.canonicalize(compiled("st"))
    nodes = by_id(ast)
    for s in ENTITY_STATES:
        out = run(ast, entity_facts(*s))
        assert run(ast, entity_facts(*s)) == out, s
        for t in walk(out["trace"]):
            src = nodes[t["node_id"]]
            assert (t["node_type"], t.get("row_id")) == (src["node_type"], src.get("row_id")), (s, t)
        assert [r["row_id"] for r in out["trace"]["children"]] == ["R1", "R2", "R3"]


# ================================================================================================ API world
def _maps(ids) -> list[dict]:
    p = S["rv"]["provisions"][0]
    return [{"source_mapping_id": i, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for i in ids]


def _cited(ast) -> list:
    return sorted({ref for n in walk(ast) for ref in n.get("source_mappings") or []})


def _vec(vid, cls, facts, expected, at="2025-06-01", **extra):
    return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": at, "facts": facts,
            "expected_outcome": expected, **extra}


def _base_ast(t) -> dict:  # APPLIES iff established in the EU and a credit institution
    return node("ALL", f"{t}_root", eq(f"{t}_1", EU, "BOOLEAN", True, sm=[f"sm_{t}_1"]),
                eq(f"{t}_2", TYPE, "ENUM", "CREDIT_INSTITUTION", sm=[f"sm_{t}_2"]), sm=[f"sm_{t}_root"])


BASE_VECTORS = [_vec("P", "POSITIVE", {EU: True, TYPE: "CREDIT_INSTITUTION"}, "APPLIES"),
                _vec("N", "NEGATIVE", {EU: False, TYPE: "CREDIT_INSTITUTION"}, "DOES_NOT_APPLY"),
                _vec("U", "UNKNOWN", {EU: UNK, TYPE: "CREDIT_INSTITUTION"}, "UNCERTAIN")]
TABLE_VECTORS = [_vec("P", "POSITIVE", {EU: True, TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "APPLIES"),
                 _vec("N", "NEGATIVE", {EU: False, TYPE: "CREDIT_INSTITUTION", COUNT: 300}, "DOES_NOT_APPLY"),
                 _vec("U", "UNKNOWN", {EU: UNK, TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "UNCERTAIN")]


def _tag() -> str:
    return f"q{next(_n)}{secrets.token_hex(2)}"


def _ast_body(odef, ast, vectors=None, **over) -> dict:
    return {"obligation_definition_id": odef, "authoring_mode": "AST", "ast": ast,
            "golden_vectors": copy.deepcopy(BASE_VECTORS if vectors is None else vectors), "valid_from": "2024-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": _maps(_cited(ast)), **over}


def _table_body(odef, tbl, vectors=None) -> dict:
    ast, _ = rules.compile_decision_table(tbl)
    return {"obligation_definition_id": odef, "authoring_mode": "DECISION_TABLE", "decision_table": tbl,
            "golden_vectors": copy.deepcopy(TABLE_VECTORS if vectors is None else vectors), "valid_from": "2024-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": _maps(_cited(ast))}


def _odef() -> str:
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"REC_{TAG}_{next(_n)}", title="Rule regression obligation",
                                 instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        return o.obligation_definition_id


def _create(client, body) -> str:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _step(client, did, step, actor=None):
    actor = actor or {"submit-review": AUTHOR, "peer-approve": PEER, "legal-approve": LEGAL, "shadow": RELEASE}[step]
    return client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))


def _verified(client, body, *, shadow=True) -> str:
    did = _create(client, body)
    for step in ("submit-review", "peer-approve", "legal-approve") + (("shadow",) if shadow else ()):
        r = _step(client, did, step)
        assert r.status_code == 200, (step, r.text)
    return did


def _publish(client, did):
    return client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"rec-{secrets.token_hex(4)}", "changelog": "rule regression coverage"})


def _published(client, body) -> tuple[str, dict]:
    did = _verified(client, body)
    r = _publish(client, did)
    assert r.status_code == 200, r.text
    return did, r.json()


def _draft(did):
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        db.expunge(d)
        return d


def _ledger() -> tuple:
    """Record sequence, audit and outbox rows, rule versions and releases: what a refused gate leaves unchanged."""
    from app.db import AdminSession
    from app.models import AuditEvent, ContentRelease, OutboxEvent, RuleVersion
    from app.platform import current_watermark
    with AdminSession() as db:
        n = lambda m: db.execute(select(func.count()).select_from(m)).scalar()  # noqa: E731
        return current_watermark(db)["record_seq"], n(AuditEvent), n(OutboxEvent), n(RuleVersion), n(ContentRelease)


def _releases() -> tuple:
    return _ledger()[3:]


def _subject(name: str, facts: dict) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid, eid = f"s-rec-{name}-{TAG.lower()}", f"e-rec-{name}-{TAG.lower()}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name=f"{name} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    for key, value in facts.items():
        r = S["client"].post(f"/api/subjects/{sid}/facts", headers=H(CCO), json={
            "fact_key": key, "value": value, "valid_from": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat()})
        assert r.status_code == 200, r.text
    return sid


# subject -> (facts written, live outcome of the world's table rule at EA)
SUBJECTS = {"ci": ({EU: True, TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "APPLIES"),
            "large": ({EU: True, TYPE: "NONE", COUNT: 300}, "APPLIES"),
            "small": ({EU: True, TYPE: "NONE", COUNT: 10}, "DOES_NOT_APPLY"),
            "unknown_eu": ({TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "UNCERTAIN")}


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument, Tenant
    S["client"] = client
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Rule regression Instrument", jurisdiction="EU",
                          authority="Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="REC CCO", roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
        "title": "Rule regression Act", "locator": f"OJ L {TAG}/rec", "instrument_identifier": INSTR,
        "raw_text": "Financial entities shall keep an ICT register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"REC-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    S["rv"] = r.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    S["subjects"] = {name: _subject(name, facts) for name, (facts, _) in SUBJECTS.items()}
    S["dt_tag"] = _tag()
    S["dt_table"] = table(S["dt_tag"])
    S["dt_odef"] = _odef()
    S["dt_draft"], pub = _published(client, _table_body(S["dt_odef"], S["dt_table"]))
    S["dt_rv"] = pub["rule_version"]["rule_version_id"]
    return True


def _live(client, odef, sid, ea=EA) -> dict:
    r = client.post("/api/applicability/evaluations", headers=H(CCO),
                    json={"subject_id": sid, "obligation_definition_id": odef, "effective_at": ea})
    assert r.status_code == 200, r.text
    return r.json()


def _evaluation(client, evaluation_id) -> dict:
    r = client.get(f"/api/applicability/evaluations/{evaluation_id}", headers=H(CCO))
    assert r.status_code == 200, r.text
    return r.json()


def _version(client, rv_id) -> dict:
    r = client.get(f"/api/rules/versions/{rv_id}", headers=H(AUTHOR))
    assert r.status_code == 200, r.text
    return r.json()


def _changed_evaluator(monkeypatch) -> None:
    """Another evaluator build, simulated as tests/test_evaluator_build_replay_governance.py does: the build identifier
    names it and its EQ answers the opposite of the released build's."""
    from app import codes
    real = rules._apply
    monkeypatch.setattr(codes, "EVALUATOR_BUILD", OTHER_BUILD)
    monkeypatch.setattr(rules, "_apply", lambda op, v: (not real(op, v)) if op == "EQ" else real(op, v))


# ------------------------------------------------------------------------------------------------ RUL-REQ-004 (live)
def test_rul004_live_evaluation_gives_the_pure_evaluators_outcome_trace_and_missing_facts(client, world):
    from app.db import AdminSession
    from app.engines import applicability as appl
    ast = _version(client, S["dt_rv"])["canonical_ast"]
    with AdminSession() as db:
        sets = appl.load_sets(db)
    for name, (facts, outcome) in SUBJECTS.items():
        live = _live(client, S["dt_odef"], S["subjects"][name])
        pure = rules.evaluate(ast, {k: known(facts[k]) if k in facts else unknown() for k in (EU, TYPE, COUNT)}, FT,
                              sets, {"effective_at": EA[:10]})
        assert live["outcome"] == pure["outcome"] == outcome, name
        assert results(live["trace"]) == results(pure["trace"]), name
        assert live["missing_facts"] == pure["missing_facts"] == ([EU] if outcome == "UNCERTAIN" else []), name


# ------------------------------------------------------------------------------------------------ RUL-REQ-006 (API)
def _time_pred(t, case) -> tuple[dict, str, str]:
    c = {"node_type": "CONTEXT_REF", "node_id": f"{t}_c", "key": "effective_at"}
    if case == "context_key_now":
        return pred(f"{t}_p", "DATE_ON_OR_AFTER", {**c, "key": "now"}, const(f"{t}_k", "DATE", "2027-01-01"),
                    sm=[f"sm_{t}_p"]), "RUL_PROHIBITED_CONSTRUCT", f"{t}_c"
    if case == "now_operator":
        return pred(f"{t}_p", "NOW", c, sm=[f"sm_{t}_p"]), "RUL_UNKNOWN_OPERATOR", f"{t}_p"
    return pred(f"{t}_p", "DATE_ON_OR_AFTER", c, const(f"{t}_k", "DATE", "today"), sm=[f"sm_{t}_p"]), \
        "RUL_TYPE_MISMATCH", f"{t}_k"


@pytest.mark.parametrize("case", ["context_key_now", "now_operator", "date_literal_today"])
def test_rul006_a_draft_using_runtime_time_never_reaches_review_or_release(client, world, case):
    t = _tag()
    p, code, at = _time_pred(t, case)
    ast = node("ALL", f"{t}_root", eq(f"{t}_1", EU, "BOOLEAN", True, sm=[f"sm_{t}_1"]), p, sm=[f"sm_{t}_root"])
    body = _ast_body(_odef(), ast)
    did = _create(client, body) if case == "date_literal_today" else store_refused_draft(client, body, AUTHOR)
    released = _releases()
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert rep["ok"] is False and (code, at) in issue_at(rep) and rep["error_count"] == 1, rep["issues"]
    assert _draft(did).status == "VALIDATION_FAILED"
    assert client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR)).status_code == 422
    sandbox = client.post(f"/api/rules/drafts/{did}/sandbox", headers=H(AUTHOR),
                          json={"facts": {EU: True}, "effective_at": "2027-06-01"})
    assert sandbox.status_code == 422 and (code, at) in issue_at(sandbox.json()["detail"]["validation"])
    r = _step(client, did, "submit-review")
    assert r.status_code == 409 and r.json()["detail"]["error"] == code, r.text
    assert _publish(client, did).status_code == 409
    assert _draft(did).status == "VALIDATION_FAILED" and _releases() == released


def test_rul006_live_evaluation_decides_on_the_frozen_effective_at_and_replays(client, world):
    """Both instants are after the wall clock: a rule that read the current date could not tell them apart."""
    t, odef = _tag(), _odef()
    ast = node("ALL", f"{t}_root", eq(f"{t}_1", EU, "BOOLEAN", True, sm=[f"sm_{t}_1"]),
               pred(f"{t}_2", "DATE_ON_OR_AFTER", ctx_ref(f"{t}_c"), const(f"{t}_d", "DATE", "2030-01-01"),
                    sm=[f"sm_{t}_2"]), sm=[f"sm_{t}_root"])
    vectors = [_vec("P", "POSITIVE", {EU: True}, "APPLIES", at="2030-01-01"),
               _vec("N", "NEGATIVE", {EU: True}, "DOES_NOT_APPLY", at="2029-12-31"),
               _vec("U", "UNKNOWN", {EU: UNK}, "UNCERTAIN", at="2030-01-01")]
    _published(client, _ast_body(odef, ast, vectors))
    for instant, outcome in (("2029-12-31T23:59:59Z", "DOES_NOT_APPLY"), ("2030-01-01T00:00:00Z", "APPLIES")):
        ev = _live(client, odef, S["subjects"]["ci"], instant)
        assert ev["outcome"] == outcome and by_id(ev["trace"])[f"{t}_c"]["display_value"] == instant[:10], ev
        view = _evaluation(client, ev["evaluation_id"])
        frozen = datetime.fromisoformat(view["input_bundle"]["effective_at"].replace("Z", "+00:00"))
        assert frozen == datetime.fromisoformat(instant.replace("Z", "+00:00"))
        assert (view["outcome"], view["replay"]["status"]) == (outcome, "REPRODUCED"), view["replay"]


# ------------------------------------------------------------------------------------------------ RUL-REQ-015 (API)
def test_rul015_a_released_table_keeps_row_origin_in_its_rule_version_and_live_traces(client, world):
    tbl, rv = S["dt_table"], _version(client, S["dt_rv"])
    ast = rv["canonical_ast"]
    assert ast == rules.canonicalize(rules.compile_decision_table(tbl)[0])
    assert {m["source_mapping_id"] for m in rv["source_mappings"]} == set(_cited(ast))
    rows = {r["row_id"]: r for r in tbl["rows"]}
    cols = {c["column_id"]: c for c in tbl["columns"]}
    nodes = by_id(ast)
    for name in SUBJECTS:
        trace = _live(client, S["dt_odef"], S["subjects"][name])["trace"]
        assert (trace["node_id"], trace["source_mappings"]) == (tbl["decision_table_id"], tbl["source_mappings"])
        for row in trace["children"]:
            assert row["node_id"] == f"row_{row['row_id']}" and row["row_id"] in rows, row
            if row["result"] == "NOT_EVALUATED":
                continue
            assert row["source_mappings"] == rows[row["row_id"]]["source_mappings"], (name, row)
            for p in row["children"]:
                cid = p["node_id"][len(row["node_id"]) + 1:]
                assert cid in cols and p["operator"] == cols[cid]["operator"], (name, p)
                assert p["children"][0]["fact"] == cols[cid]["fact"] and p["node_id"] in nodes, (name, p)


# ------------------------------------------------------------------------------------------------ RUL-REQ-017
def test_rul017_vectors_matching_outcome_and_trace_assertions_pass_review(client, world):
    t = _tag()
    vectors = copy.deepcopy(BASE_VECTORS)
    vectors[0]["trace_assertions"] = {f"{t}_root": "TRUE", f"{t}_1": "TRUE", f"{t}_2": "TRUE"}
    vectors[1]["trace_assertions"] = {f"{t}_root": "FALSE", f"{t}_1": "FALSE", f"{t}_2": "NOT_EVALUATED"}
    did = _create(client, _ast_body(_odef(), _base_ast(t), vectors))
    r = _step(client, did, "submit-review")
    assert r.status_code == 200 and r.json()["status"] == "IN_REVIEW", r.text
    from app import codes
    report = _draft(did).vector_report
    assert report["all_passed"] and report["passed"] == 3 and not report["missing_mandatory_classes"]
    assert report["evaluator_build"] == codes.EVALUATOR_BUILD


def _refused_review(client, did) -> dict:
    before = _ledger()
    r = _step(client, did, "submit-review")
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "RUL_GOLDEN_FAILURE", detail
    assert _ledger() == before  # no record sequence, audit, outbox, rule version or release
    d = _draft(did)
    assert (d.status, d.peer_reviewer_id, d.legal_reviewer_id) == ("DRAFT", None, None)
    return detail["vectors"]


def test_rul017_a_wrong_expected_outcome_fails_review_and_writes_no_release(client, world):
    t = _tag()
    vectors = copy.deepcopy(BASE_VECTORS)
    vectors[1]["expected_outcome"] = "APPLIES"  # well formed, but not what the rule decides
    did = _create(client, _ast_body(_odef(), _base_ast(t), vectors))
    report = _refused_review(client, did)
    assert not report["all_passed"] and report["passed"] == 2
    [failed] = [r for r in report["results"] if not r["passed"]]
    assert (failed["vector_id"], failed["expected"], failed["actual"]) == ("N", "APPLIES", "DOES_NOT_APPLY")


@pytest.mark.parametrize("vector, assertion, got", [
    (0, ("2", "FALSE"), "TRUE"),             # a decisive node in the wrong state
    (1, ("2", "FALSE"), "NOT_EVALUATED"),    # a short-circuited node asserted as evaluated
    (0, ("no_such_node", "TRUE"), None)])    # a node the trace does not contain
def test_rul017_a_trace_assertion_mismatch_fails_review_although_the_outcome_matches(client, world, vector, assertion,
                                                                                   got):
    t = _tag()
    node_id = f"{t}_{assertion[0]}" if assertion[0] != "no_such_node" else "no_such_node"
    vectors = copy.deepcopy(BASE_VECTORS)
    vectors[vector]["trace_assertions"] = {node_id: assertion[1]}
    did = _create(client, _ast_body(_odef(), _base_ast(t), vectors))
    report = _refused_review(client, did)
    [failed] = [r for r in report["results"] if not r["passed"]]
    assert failed["expected"] == failed["actual"] == vectors[vector]["expected_outcome"]
    assert failed["trace_mismatches"] == [{"node_id": node_id, "expected": assertion[1], "got": got}]


@pytest.mark.parametrize("missing", ["POSITIVE", "NEGATIVE", "UNKNOWN"])
def test_rul017_each_minimum_vector_class_is_required_for_review(client, world, missing):
    vectors = [v for v in BASE_VECTORS if v["vector_class"] != missing]
    did = _create(client, _ast_body(_odef(), _base_ast(_tag()), vectors))
    report = _refused_review(client, did)
    assert report["all_passed"] and report["missing_mandatory_classes"] == [missing]


def test_rul017_an_empty_vector_set_never_passes(client, world):
    did = _create(client, _ast_body(_odef(), _base_ast(_tag()), []))
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 200 and (r.json()["total"], r.json()["all_passed"]) == (0, False), r.text
    report = _refused_review(client, did)
    assert report["missing_mandatory_classes"] == ["NEGATIVE", "POSITIVE", "UNKNOWN"]


def test_rul017_publication_reruns_the_vectors_on_the_publishing_evaluator_build(client, world, monkeypatch):
    """The review-time report is not relied on: publication runs the mandatory vectors again on the build that
    publishes. On a build that answers differently the release is refused and nothing is written; on the target build it
    is released with the build and counts recorded in the signed manifest."""
    from app import codes
    did = _verified(client, _ast_body(_odef(), _base_ast(_tag())))
    before = db_fingerprint()
    _changed_evaluator(monkeypatch)
    r = _publish(client, did)
    assert r.status_code == 409 and r.json()["detail"] == "Mandatory golden-vector failure blocks publication", r.text
    assert db_fingerprint() == before and _draft(did).status == "VERIFIED"
    monkeypatch.undo()
    r = _publish(client, did)
    assert r.status_code == 200, r.text
    rv, manifest = r.json()["rule_version"], r.json()["content_release"]["manifest"]
    assert manifest["golden_vector_result"] == {"total": 3, "passed": 3, "evaluator_build": codes.EVALUATOR_BUILD}
    assert rv["golden_vectors"] == _draft(did).golden_vectors
    from app.db import AdminSession
    from app.engines import applicability as appl
    with AdminSession() as db:
        again = rules.run_golden_vectors(rv["canonical_ast"], rv["golden_vectors"], appl.load_fact_defs(db),
                                         appl.load_sets(db))
    assert again["all_passed"] and not again["missing_mandatory_classes"]


def test_rul017_a_verified_draft_whose_vectors_were_emptied_is_not_published(client, world):
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _verified(client, _ast_body(_odef(), _base_ast(_tag())))
    with AdminSession() as db:  # below the API: no route changes a verified draft's vectors
        db.get(RuleDraft, did).golden_vectors = []
        db.commit()
    before = db_fingerprint()
    r = _publish(client, did)
    assert r.status_code == 409 and r.json()["detail"] == "Mandatory golden-vector failure blocks publication", r.text
    assert db_fingerprint() == before and _draft(did).status == "VERIFIED"


@pytest.mark.parametrize("gap", ["POSITIVE", "NEGATIVE", "UNKNOWN", "unclassified"])
def test_rul017_a_verified_draft_missing_a_mandatory_vector_class_is_not_published(client, world, gap):
    """§13 "Minimum vector classes per RuleVersion", §23 G1 "Minimum vector classes enforced", RUL-REQ-020 fail closed.
    Publication re-ran the vectors but not the class check, so a VERIFIED draft whose stored vectors lost a class (below
    the API; no route changes a verified draft's vectors) was released with every remaining vector passing. A vector
    stored without a class counts for none. The same draft publishes once its full set is back."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _verified(client, _ast_body(_odef(), _base_ast(_tag())))
    full = _draft(did).golden_vectors
    if gap == "unclassified":
        reduced, missing = [{k: v for k, v in x.items() if k != "vector_class"} if x["vector_class"] == "UNKNOWN" else x
                            for x in full], "UNKNOWN"
    else:
        reduced, missing = [x for x in full if x["vector_class"] != gap], gap
    with AdminSession() as db:
        db.get(RuleDraft, did).golden_vectors = reduced
        db.commit()
    before = db_fingerprint()
    r = _publish(client, did)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert (detail["error"], detail["missing_mandatory_classes"]) == ("RUL_GOLDEN_FAILURE", [missing]), detail
    assert db_fingerprint() == before and _draft(did).status == "VERIFIED"
    with AdminSession() as db:
        db.get(RuleDraft, did).golden_vectors = full
        db.commit()
    r = _publish(client, did)
    assert r.status_code == 200, r.text
    assert r.json()["content_release"]["manifest"]["golden_vector_result"]["total"] == 3


# ------------------------------------------------------------------------------------------------ RUL-REQ-018
def _reset(d) -> tuple:
    return (d.status, d.peer_reviewer_id, d.legal_reviewer_id, d.validation_report, d.vector_report, d.shadow_report)


def test_rul018_correcting_an_expected_result_after_a_failure_needs_a_new_review(client, world):
    odef, t = _odef(), _tag()
    wrong = copy.deepcopy(BASE_VECTORS)
    wrong[1]["expected_outcome"] = "APPLIES"
    did = _create(client, _ast_body(odef, _base_ast(t), wrong))
    assert _step(client, did, "submit-review").status_code == 409
    corrected = _ast_body(odef, _base_ast(t))
    before = db_fingerprint()
    assert client.put(f"/api/rules/drafts/{did}", headers=H(CCO), json=corrected).status_code == 403
    assert db_fingerprint() == before  # only content authors change a vector (the refusal's own audit row aside)
    r = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=corrected)
    assert r.status_code == 200 and r.json()["revision"] == _draft(did).revision == 2, r.text
    assert _reset(_draft(did)) == ("DRAFT", None, None, None, None, None)
    assert _step(client, did, "submit-review").status_code == 200
    assert _step(client, did, "peer-approve", AUTHOR).status_code == 403  # the author cannot review the change
    assert _step(client, did, "legal-approve").status_code == 409  # legal review only after peer review
    assert _step(client, did, "peer-approve").status_code == 200
    r = _step(client, did, "legal-approve")
    assert r.status_code == 200 and r.json()["status"] == "VERIFIED", r.text


def test_rul018_changing_expected_results_of_a_verified_draft_to_pass_requires_full_re_review(client, world,
                                                                                            monkeypatch):
    odef, t = _odef(), _tag()
    did = _verified(client, _ast_body(odef, _base_ast(t)))
    _changed_evaluator(monkeypatch)
    assert _publish(client, did).status_code == 409  # the vectors fail on the new build
    flipped = _ast_body(odef, _base_ast(t), [{**v, "expected_outcome": "DOES_NOT_APPLY"} for v in BASE_VECTORS])
    r = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=flipped)  # expected results changed to pass
    assert r.status_code == 200, r.text
    d = _draft(did)
    assert d.revision == 2 and _reset(d) == ("DRAFT", None, None, None, None, None)
    before = db_fingerprint()
    assert _publish(client, did).status_code == 409
    assert _step(client, did, "shadow").status_code == 409
    assert _step(client, did, "peer-approve").status_code == 409
    assert _step(client, did, "legal-approve").status_code == 409
    assert db_fingerprint() == before and _draft(did).status == "DRAFT"
    r = _step(client, did, "submit-review")
    assert r.status_code == 200 and r.json()["status"] == "IN_REVIEW", r.text
    assert _draft(did).vector_report["evaluator_build"] == OTHER_BUILD
    assert _step(client, did, "peer-approve", AUTHOR).status_code == 403
    assert _step(client, did, "peer-approve").status_code == 200
    assert _step(client, did, "legal-approve").json()["status"] == "VERIFIED"


def test_rul018_changing_a_trace_expectation_invalidates_an_approval_in_progress(client, world):
    odef, t = _odef(), _tag()
    did = _create(client, _ast_body(odef, _base_ast(t)))
    assert _step(client, did, "submit-review").status_code == 200
    assert _step(client, did, "peer-approve").status_code == 200
    vectors = copy.deepcopy(BASE_VECTORS)
    vectors[0]["trace_assertions"] = {f"{t}_2": "TRUE"}
    assert client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR),
                      json=_ast_body(odef, _base_ast(t), vectors)).status_code == 200
    assert _reset(_draft(did))[:3] == ("DRAFT", None, None)
    before = db_fingerprint()
    r = _step(client, did, "legal-approve")
    assert r.status_code == 409 and r.json()["detail"] == "Requires IN_REVIEW with peer approval", r.text
    assert db_fingerprint() == before


def test_rul018_a_released_expected_result_cannot_be_changed(client, world):
    did, rv = S["dt_draft"], _version(client, S["dt_rv"])
    flipped = _table_body(S["dt_odef"], S["dt_table"],
                          [{**v, "expected_outcome": "UNCERTAIN"} for v in TABLE_VECTORS])
    before = db_fingerprint()
    r = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json=flipped)
    assert r.status_code == 409, r.text
    assert _step(client, did, "submit-review").status_code == 409
    assert db_fingerprint() == before
    assert _draft(did).status == "PUBLISHED" and _version(client, S["dt_rv"])["golden_vectors"] == rv["golden_vectors"]


# ------------------------------------------------------------------------------------------------ RUL-REQ-023
def _references(fact_key) -> dict:
    """A FactDefinition referenced from each place a rule can reference one: name -> (AST, FACT_REF node)."""
    t = {"decision_table_id": "fr", "table_mode": "ANY_MATCH", "source_mappings": ["sm_fr"],
         "columns": [{"column_id": "v", "fact": fact_key, "operator": "GTE", "value_type": "INTEGER"},
                     {"column_id": "a", "fact": "a", "operator": "EQ", "value_type": "BOOLEAN"}],
         "rows": [{"row_id": "R1", "cells": {"v": 5, "a": "ANY"}, "source_mappings": ["sm_1"]},
                  {"row_id": "R2", "cells": {"v": "ANY", "a": True}, "source_mappings": ["sm_2"]}]}
    return {"comparison": (pred("p", "GTE", fact("f", fact_key), const("k", "INTEGER", 5)), "f"),
            "exists": (pred("p", "EXISTS", fact("f", fact_key)), "f"),
            "between_bound": (pred("p", "BETWEEN_INCL", fact("v", "lo"), const("k", "INTEGER", 1), fact("f", fact_key)),
                              "f"),
            "under_not": (neg("n", pred("p", "GTE", fact("f", fact_key), const("k", "INTEGER", 5))), "f"),
            "table_column": (rules.compile_decision_table(t)[0], "row_R1_v_fact")}


@pytest.mark.parametrize("status", ["DRAFT", "RETIRED", "WITHDRAWN"])
def test_rul023_a_fact_definition_that_is_not_released_is_refused_wherever_it_is_referenced(status):
    defs = {**FD, "n": {**FD["n"], "status": status}}
    for name, (ast, at) in _references("n").items():
        assert rules.validate(ast, FD, {})["ok"], name  # the same rule over the RELEASED definition is valid
        rep = rules.validate(ast, defs, {})
        assert rep["ok"] is False and ("RUL_FACT_REF_INVALID", at) in issue_at(rep), (name, rep["issues"])


def test_rul023_a_missing_fact_definition_is_refused():
    for name, (ast, at) in _references("no.such.fact").items():
        rep = rules.validate(ast, FD, {})
        assert rep["ok"] is False and ("RUL_FACT_REF_INVALID", at) in issue_at(rep), (name, rep["issues"])
    # A table row that does not use the column (ANY) references nothing.
    ast = _references("no.such.fact")["table_column"][0]
    assert {i["node_id"] for i in rules.validate(ast, FD, {})["issues"] if i["code"] == "RUL_FACT_REF_INVALID"} == \
        {"row_R1_v_fact"}


def _not_released(monkeypatch, status: str) -> None:
    """The catalogue as validation reads it, with TYPE's FactDefinition in `status` (insert-only RELEASED rows cannot
    change in the database; tests/test_rule_golden_vector_integrity.py presents a retired one the same way)."""
    from app.engines import applicability as appl
    real = appl.load_fact_defs

    def load(db):
        defs = real(db)
        return {**defs, TYPE: {**defs[TYPE], "status": status}}
    monkeypatch.setattr(appl, "load_fact_defs", load)


@pytest.mark.parametrize("status", ["DRAFT", "RETIRED"])
def test_rul023_a_draft_referencing_an_unreleased_fact_never_reaches_review(client, world, monkeypatch, status):
    t = _tag()
    did = _create(client, _ast_body(_odef(), _base_ast(t)))
    released = _releases()
    _not_released(monkeypatch, status)
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert rep["ok"] is False and ("RUL_FACT_REF_INVALID", f"{t}_2f") in issue_at(rep), rep["issues"]
    assert _draft(did).status == "VALIDATION_FAILED"
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 422 and ("RUL_FACT_REF_INVALID", f"{t}_2f") in issue_at(r.json()["detail"]["validation"])
    r = client.post(f"/api/rules/drafts/{did}/sandbox", headers=H(AUTHOR),
                    json={"facts": {EU: True, TYPE: "CREDIT_INSTITUTION"}, "effective_at": "2025-06-01"})
    assert r.status_code == 422, r.text
    r = _step(client, did, "submit-review")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_FACT_REF_INVALID", r.text
    assert _draft(did).status == "VALIDATION_FAILED" and _releases() == released
    monkeypatch.undo()  # the same content over the RELEASED definition validates and enters review
    assert client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()["ok"] is True
    assert _step(client, did, "submit-review").status_code == 200


def test_rul023_a_fact_no_longer_released_blocks_approval_shadow_and_publication(client, world, monkeypatch):
    t = _tag()
    did = _create(client, _ast_body(_odef(), _base_ast(t)))
    assert _step(client, did, "submit-review").status_code == 200
    for step in ("peer-approve", "legal-approve", "shadow"):
        _not_released(monkeypatch, "RETIRED")
        before = db_fingerprint()
        r = _step(client, did, step)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_FACT_REF_INVALID", (step, r.text)
        assert db_fingerprint() == before
        monkeypatch.undo()
        assert _step(client, did, step).status_code == 200, step
    _not_released(monkeypatch, "RETIRED")
    before = db_fingerprint()
    r = _publish(client, did)
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Validation failure blocks publication", r.text
    assert db_fingerprint() == before and _draft(did).status == "VERIFIED"
    monkeypatch.undo()
    r = _publish(client, did)
    assert r.status_code == 200 and r.json()["rule_version"]["required_facts"] == sorted([EU, TYPE]), r.text


# ------------------------------------------------------------------------------------------------ RUL-REQ-025 (API)
def test_rul025_identifiers_survive_the_round_trip_between_table_ast_and_release(client, world):
    odef = _odef()
    tbl = table(_tag())
    did_t = _create(client, _table_body(odef, tbl))
    first = client.get(f"/api/rules/drafts/{did_t}", headers=H(AUTHOR)).json()["compiled_ast"]
    # Saved again (a new revision): the same identifiers.
    r = client.put(f"/api/rules/drafts/{did_t}", headers=H(AUTHOR), json=_table_body(odef, tbl))
    assert r.status_code == 200 and r.json()["revision"] == 2
    assert client.get(f"/api/rules/drafts/{did_t}", headers=H(AUTHOR)).json()["compiled_ast"] == first
    # The compiled AST re-authored as an AST draft: the same executable, nodes and traces.
    did_a = _create(client, _ast_body(odef, first, TABLE_VECTORS))
    vt = client.post(f"/api/rules/drafts/{did_t}/validate", headers=H(AUTHOR)).json()
    va = client.post(f"/api/rules/drafts/{did_a}/validate", headers=H(AUTHOR)).json()
    assert vt["ok"] and va["ok"] and vt["canonical_ast_hash"] == va["canonical_ast_hash"], (vt["issues"], va["issues"])
    diff = client.get(f"/api/rules/diff?a={did_t}&b={did_a}", headers=H(AUTHOR)).json()
    assert (diff["added"], diff["removed"], diff["changed"], diff["facts_added"], diff["facts_removed"]) == \
        ([], [], [], [], [])
    for facts in ({EU: True, TYPE: "NONE", COUNT: 300}, {EU: UNK, TYPE: "CREDIT_INSTITUTION", COUNT: 10}):
        a, b = (client.post(f"/api/rules/drafts/{d}/sandbox", headers=H(AUTHOR),
                            json={"facts": facts, "effective_at": "2025-06-01"}) for d in (did_t, did_a))
        assert a.status_code == b.status_code == 200 and a.json()["trace"] == b.json()["trace"], (a.text, b.text)
    # The released RuleVersion re-authored: the same hash and no node added, removed or changed.
    rv = _version(client, S["dt_rv"])
    did_r = _create(client, _ast_body(odef, rv["canonical_ast"], TABLE_VECTORS))
    vr = client.post(f"/api/rules/drafts/{did_r}/validate", headers=H(AUTHOR)).json()
    assert vr["ok"] and vr["canonical_ast_hash"] == rv["ast_hash"], vr["issues"]
    diff = client.get(f"/api/rules/diff?a={S['dt_rv']}&b={did_r}", headers=H(AUTHOR)).json()
    assert (diff["added"], diff["removed"], diff["changed"]) == ([], [], [])


def test_rul025_live_traces_of_one_rule_version_keep_its_row_identifiers_and_replay(client, world):
    ast = _version(client, S["dt_rv"])["canonical_ast"]
    nodes = by_id(ast)
    for name, (_, outcome) in SUBJECTS.items():
        sid = S["subjects"][name]
        first = _live(client, S["dt_odef"], sid)
        later = _live(client, S["dt_odef"], sid, "2026-07-01T00:00:00Z")  # another evaluation of the same version
        assert first["rule_version_id"] == later["rule_version_id"] == S["dt_rv"]
        assert first["evaluation_id"] != later["evaluation_id"] and first["trace"] == later["trace"], name
        assert [r["row_id"] for r in first["trace"]["children"]] == ["R1", "R2", "R3"]
        for t in walk(first["trace"]):
            assert (t["node_type"], t.get("row_id")) == (nodes[t["node_id"]]["node_type"],
                                                         nodes[t["node_id"]].get("row_id")), (name, t)
        view = _evaluation(client, first["evaluation_id"])
        assert (view["outcome"], view["trace"], view["replay"]["status"]) == (outcome, first["trace"], "REPRODUCED")


def test_rul025_a_changed_row_keeps_its_identifiers_in_the_semantic_diff(client, world):
    tbl = copy.deepcopy(S["dt_table"])
    tbl["rows"][1]["cells"]["count"] = 500
    did = _create(client, _table_body(_odef(), tbl))
    diff = client.get(f"/api/rules/diff?a={S['dt_rv']}&b={did}", headers=H(AUTHOR)).json()
    assert (diff["added"], diff["removed"]) == ([], [])
    assert [(c["node_id"], c["before"]["value"], c["after"]["value"]) for c in diff["changed"]] == \
        [("row_R2_count_val", 250, 500)]
