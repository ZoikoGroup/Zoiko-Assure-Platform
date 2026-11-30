"""Applicability evaluator purity and outcome derivation from the trace (APP-REQ-002, APP-REQ-007).

ZA-APP-001 APP-REQ-002: "The evaluator MUST be pure and perform no network, database, graph, search or model I/O."
§01: "Evaluator performs zero I/O. Fact resolution finishes first; evaluator receives a frozen EvaluationInputBundle."
§02: the Rule Evaluator owns "Pure typed AST execution + trace tree + missing fact set", never I/O; the coordinator
resolves facts and the persistence adapter commits. §05 "No side effects ... Side effects occur only after persistence
through coordinator/workflow." §17 G1 "Pure evaluator: Dependency/static analysis proves no DB/network/model clients
reachable from evaluator package." ZA-RUL-001 RUL-INV-05.

APP-REQ-007: "The final outcome MUST be derivable from a typed trace tree using the same canonical three-valued logic as
the evaluator." §05 three-valued core: ALL is TRUE when all children are TRUE, FALSE when any child is FALSE, otherwise
UNKNOWN; ANY is TRUE when any child is TRUE, FALSE when all are FALSE, otherwise UNKNOWN; NOT inverts TRUE/FALSE and
keeps UNKNOWN; a predicate is UNKNOWN when a required fact is unavailable. Final mapping TRUE -> APPLIES, FALSE ->
DOES_NOT_APPLY, UNKNOWN -> UNCERTAIN. "Short-circuit execution MAY optimize evaluation, but the trace must distinguish
branches not evaluated because they could not affect the result from branches evaluated as unknown" (ZA-RUL-001: only
where the final result cannot change, recorded as NOT_EVALUATED). §17 G1 "Full deterministic trace reproduces final
outcome".

The evaluator is app/engines/rules.py (`rules.evaluate`); the coordinator is app/engines/applicability.py
(`appl.evaluate`), which may read facts and, when persisting, write the evaluation and what it derives. The derivation
below is this module's own implementation of the §05 table over recorded node results; it never calls the evaluator's
truth logic. Tests only: no evaluator, trace, replay or API behaviour is changed. Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import ast as pyast
import builtins
import copy
import itertools
import json
import secrets
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy import func, select

from app.engines import rules
from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"AEP-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA, TB = f"tenant-aep-{TAG.lower()}", f"tenant-aepb-{TAG.lower()}"
CCO, CCO_B = f"aep-cco-{TAG.lower()}", f"aepb-cco-{TAG.lower()}"
EU, TYPE, COUNT = "entity.established_in_eu", "entity.financial_entity_type", "entity.employee_count"
EA = "2026-06-01T00:00:00Z"  # every live evaluation: an explicit instant inside the rule's valid period
EA_DT = datetime(2026, 6, 1, tzinfo=timezone.utc)
FACTS_FROM = "2024-01-01T00:00:00+00:00"
BACKEND = Path(__file__).resolve().parent.parent
S: dict = {}

TRUE, FALSE, UNKNOWN, NOT_EVALUATED = "TRUE", "FALSE", "UNKNOWN", "NOT_EVALUATED"
OUTCOMES = {TRUE: "APPLIES", FALSE: "DOES_NOT_APPLY", UNKNOWN: "UNCERTAIN"}  # ZA-APP-001 §05 final mapping
STATES = (TRUE, FALSE, UNKNOWN)


# ================================================================================================ inputs
def _fd(data_type, domain=None):
    return {"data_type": data_type, "enum_domain": domain, "status": "RELEASED"}


ENTITY_TYPES = ["CREDIT_INSTITUTION", "PAYMENT_INSTITUTION", "E_MONEY_INSTITUTION", "INVESTMENT_FIRM",
                "ICT_THIRD_PARTY", "NONE"]
FD = {"a": _fd("BOOLEAN"), "b": _fd("BOOLEAN"), "c": _fd("BOOLEAN"), EU: _fd("BOOLEAN"),
      TYPE: _fd("ENUM", ENTITY_TYPES), COUNT: _fd("INTEGER")}
FT = {k: v["data_type"] for k, v in FD.items()}
DORA_SET = "set_dora_financial_entities@1"
SETS = {DORA_SET: {"element_type": "ENUM", "members": ENTITY_TYPES[:4], "hash": "h-dora"}}
CTX = {"effective_at": "2026-06-01"}


def fact(nid, key):
    return {"node_type": "FACT_REF", "node_id": nid, "fact": key}


def const(nid, typ, value):
    return {"node_type": "CONST", "node_id": nid, "type": typ, "value": value}


def pred(nid, op, *args):
    return {"node_type": "PREDICATE", "node_id": nid, "operator": op, "source_mappings": [f"sm_{nid}"],
            "args": list(args)}


def is_true(nid, key):
    return pred(nid, "EQ", fact(f"{nid}f", key), const(f"{nid}c", "BOOLEAN", True))


def logic(kind, nid, *children):
    return {"node_type": kind, "node_id": nid, "source_mappings": [f"sm_{nid}"], "children": list(children)}


def neg(nid, child):
    return {"node_type": "NOT", "node_id": nid, "child": child}


def known(value):
    return {"known": True, "value": value, "revision_id": f"rev-{value}"}


def unknown(reason="MISSING_REQUIRED_FACT"):
    return {"known": False, "reason": reason}


def boolean(state):
    """A BOOLEAN fact input that makes is_true() TRUE / FALSE / UNKNOWN."""
    return unknown() if state == UNKNOWN else known(state == TRUE)


# Nested ALL / ANY / NOT shapes over three BOOLEAN facts (each fact TRUE, FALSE or UNKNOWN), with EXISTS / IS_UNKNOWN.
SHAPES = {
    "ALL(a,b,c)": lambda: logic("ALL", "r", is_true("pa", "a"), is_true("pb", "b"), is_true("pc", "c")),
    "ANY(a,b,c)": lambda: logic("ANY", "r", is_true("pa", "a"), is_true("pb", "b"), is_true("pc", "c")),
    "NOT(a)": lambda: neg("r", is_true("pa", "a")),
    "ALL(a,ANY(b,NOT(c)))": lambda: logic("ALL", "r", is_true("pa", "a"),
                                          logic("ANY", "any", is_true("pb", "b"), neg("not", is_true("pc", "c")))),
    "ANY(ALL(a,b),NOT(c))": lambda: logic("ANY", "r", logic("ALL", "all", is_true("pa", "a"), is_true("pb", "b")),
                                          neg("not", is_true("pc", "c"))),
    "NOT(ANY(a,ALL(b,c)))": lambda: neg("r", logic("ANY", "any", is_true("pa", "a"),
                                                   logic("ALL", "all", is_true("pb", "b"), is_true("pc", "c")))),
    "ALL(ANY(a,b),ANY(NOT(a),c))": lambda: logic(
        "ALL", "r", logic("ANY", "any1", is_true("pa", "a"), is_true("pb", "b")),
        logic("ANY", "any2", neg("not", is_true("pa2", "a")), is_true("pc", "c"))),
    "ANY(EXISTS(a),IS_UNKNOWN(b),ALL(c,NOT(EXISTS(b))))": lambda: logic(
        "ANY", "r", pred("ea", "EXISTS", fact("eaf", "a")), pred("ub", "IS_UNKNOWN", fact("ubf", "b")),
        logic("ALL", "all", is_true("pc", "c"), neg("not", pred("eb", "EXISTS", fact("ebf", "b"))))),
}


def single_match_table() -> dict:
    """A SINGLE_MATCH_VALIDATED decision table compiled to the AST the evaluator runs (rows differ on an EQ column)."""
    compiled, issues = rules.compile_decision_table({
        "decision_table_id": "smt", "table_mode": "SINGLE_MATCH_VALIDATED", "source_mappings": ["sm_smt"],
        "columns": [{"column_id": "type", "fact": TYPE, "operator": "EQ", "value_type": "ENUM"},
                    {"column_id": "est", "fact": EU, "operator": "EQ", "value_type": "BOOLEAN"}],
        "rows": [{"row_id": "R1", "cells": {"type": "CREDIT_INSTITUTION", "est": True}, "source_mappings": ["sm_s1"]},
                 {"row_id": "R2", "cells": {"type": "NONE", "est": True}, "source_mappings": ["sm_s2"]}]})
    assert issues == [], issues
    return compiled


# ================================================================================================ the §05 oracle
def oracle(n: dict, facts: dict) -> str:
    """The §05 truth value of an AST for frozen inputs, evaluated in full (every child), independently of the trace."""
    nt = n["node_type"]
    if nt in ("ALL", "ANY"):
        vals = [oracle(c, facts) for c in n["children"]]
        decisive = FALSE if nt == "ALL" else TRUE
        return decisive if decisive in vals else UNKNOWN if UNKNOWN in vals else (TRUE if nt == "ALL" else FALSE)
    if nt == "NOT":
        return {TRUE: FALSE, FALSE: TRUE, UNKNOWN: UNKNOWN}[oracle(n["child"], facts)]
    assert nt == "PREDICATE", nt
    op, args = n["operator"], n["args"]
    if op in ("EXISTS", "IS_UNKNOWN"):
        is_known = facts[args[0]["fact"]]["known"]
        return (TRUE if is_known else UNKNOWN) if op == "EXISTS" else (FALSE if is_known else TRUE)
    values = []
    for a in args:
        if a["node_type"] == "FACT_REF":
            f = facts[a["fact"]]
            if not f["known"]:
                return UNKNOWN
            values.append(f["value"])
        elif a["node_type"] == "SET_REF":
            values.append(set(SETS[a["set_version_id"]]["members"]))
        else:
            values.append(a["value"])
    left, right = values
    if op == "EQ":
        holds = left == right
    elif op == "GTE":
        holds = left >= right
    elif op == "IN":
        holds = left in right
    else:
        raise AssertionError(f"the oracle does not define operator {op}")
    return TRUE if holds else FALSE


# ================================================================================================ trace derivation
def derive(trace: dict) -> tuple[str, list]:
    """The truth value derived from a recorded trace tree by the §05 table, and every inconsistency found.

    Logical nodes are derived from their children's derived results; a predicate's recorded truth is the leaf (operand
    values may be redacted, §07), checked against its operands' recorded availability: UNKNOWN exactly when a fact
    operand is unknown, and EXISTS / IS_UNKNOWN from whether the fact was known. A NOT_EVALUATED child is accepted only
    after an evaluated sibling that already decided its parent (FALSE under ALL, TRUE under ANY) and carries no
    evaluated children of its own."""
    problems: list = []

    def walk(n: dict, path: str) -> str:
        nt, rec = n.get("node_type"), n.get("result")
        here = f"{path}/{n.get('node_id')}"
        if rec == NOT_EVALUATED:
            if n.get("children"):
                problems.append(("NOT_EVALUATED node carries evaluated children", here))
            return NOT_EVALUATED
        if nt in ("ALL", "ANY"):
            decisive = FALSE if nt == "ALL" else TRUE
            values, decided = [], False
            for c in n.get("children") or []:
                r = walk(c, here)
                if r == NOT_EVALUATED:
                    if not decided:
                        problems.append(("NOT_EVALUATED without an earlier decisive sibling",
                                         f"{here}/{c.get('node_id')}"))
                    continue
                values.append(r)
                decided = decided or r == decisive
            got = decisive if decisive in values else UNKNOWN if UNKNOWN in values else (TRUE if nt == "ALL" else FALSE)
        elif nt == "NOT":
            kids = n.get("children") or []
            if len(kids) != 1:
                problems.append(("NOT node without exactly one child", here))
                return rec
            r = walk(kids[0], here)
            if r == NOT_EVALUATED:
                problems.append(("NOT over a NOT_EVALUATED child", here))
            got = {TRUE: FALSE, FALSE: TRUE, UNKNOWN: UNKNOWN}.get(r, r)
        elif nt == "PREDICATE":
            operands = n.get("children") or []
            fact_known = [c.get("result") != UNKNOWN for c in operands if c.get("node_type") in ("FACT_REF", "SET_REF")]
            if n.get("operator") == "EXISTS":
                got = TRUE if all(fact_known) else UNKNOWN
            elif n.get("operator") == "IS_UNKNOWN":
                got = FALSE if all(fact_known) else TRUE
            elif not all(fact_known):
                got = UNKNOWN  # §05: a predicate over an unavailable fact is UNKNOWN, never TRUE or FALSE
            else:
                got = rec if rec in (TRUE, FALSE) else "TRUE/FALSE"  # all operands known: definitively two-valued
        else:
            problems.append(("node type in a truth position that §05 does not define", here, nt))
            return rec
        if got != rec:
            problems.append(("recorded result is not derivable from its children", here, rec, got))
        return got

    root = walk(trace, "")
    if root not in OUTCOMES:
        problems.append(("root result is not TRUE, FALSE or UNKNOWN", root))
    return root, problems


def assert_derivable(out: dict, outcome_key: str = "outcome") -> str:
    """The evaluator's (or stored) outcome follows from its trace tree: every node derivable, the root recorded as
    derived, and the outcome its §05 mapping."""
    root, problems = derive(out["trace"])
    assert problems == [], problems
    assert out["trace"]["result"] == root and out[outcome_key] == OUTCOMES[root], (out[outcome_key], root)
    return root


def run(ast, facts, sets=None):
    return rules.evaluate(ast, facts, FT, SETS if sets is None else sets, CTX)


def walk(n):
    yield n
    for c in n.get("children") or []:
        yield from walk(c)


# ================================================================================================ A. static purity
# The dependency boundary (ZA-APP-001 §17 G1): from inside the application only the constants module; nothing outside
# the standard library; and no standard-library module that performs or enables network, database, file or process
# I/O, dynamic code loading or a clock (the clock is test_rule_engine_regression_coverage's RUL-REQ-006 check). Any
# other standard-library module (hashing, JSON, dates, decimals, typing, itertools, ...) is computation only.
IO_STDLIB = {"socket", "ssl", "select", "selectors", "asyncio", "http", "urllib", "ftplib", "smtplib", "poplib",
             "imaplib", "nntplib", "telnetlib", "xmlrpc", "wsgiref", "socketserver", "webbrowser", "sqlite3", "dbm",
             "shelve", "os", "io", "pathlib", "shutil", "tempfile", "glob", "fileinput", "subprocess",
             "multiprocessing", "concurrent", "threading", "mmap", "ctypes", "importlib", "runpy", "pkgutil",
             "zipimport", "logging", "time", "zoneinfo"}
EVALUATOR_INTERNAL = {"app.codes"}  # the one evaluator build identifier and controlled constants


def _imports(path: Path, package: str) -> list[tuple[int, str]]:
    """(line, absolute module) of every import statement in a module, relative imports resolved within ``package``."""
    out = []
    for n in pyast.walk(pyast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, pyast.Import):
            out += [(n.lineno, a.name) for a in n.names]
        elif isinstance(n, pyast.ImportFrom):
            if n.level:
                base = package.split(".")[: len(package.split(".")) - (n.level - 1)]
                mod = ".".join(base + ([n.module] if n.module else []))
                out += [(n.lineno, f"{mod}.{a.name}" if not n.module else mod) for a in n.names]
            else:
                out.append((n.lineno, n.module))
    return out


def _boundary_violations(path: Path, package: str, internal_allowed: set) -> list[str]:
    problems = []
    for line, mod in _imports(path, package):
        top = mod.split(".")[0]
        if mod == "__future__":
            continue
        if top == "app":
            if mod not in internal_allowed:
                problems.append(f"{path.name}:{line} imports {mod}: only {sorted(internal_allowed) or 'nothing'} "
                                "from the application may be reachable from the evaluator")
        elif top not in sys.stdlib_module_names:
            problems.append(f"{path.name}:{line} imports {mod}: not in the standard library (no client library may be "
                            "reachable from the evaluator)")
        elif top in IO_STDLIB:
            problems.append(f"{path.name}:{line} imports {mod}: a module that performs or enables I/O")
    return problems


def test_the_evaluator_module_imports_nothing_that_can_perform_io():
    path = BACKEND / "app" / "engines" / "rules.py"
    assert _imports(path, "app.engines"), "no import statement was read: the check would be vacuous"
    assert _boundary_violations(path, "app.engines", EVALUATOR_INTERNAL) == []


@pytest.mark.parametrize("module, package", [("codes.py", "app"), ("__init__.py", "app"),
                                             ("engines/__init__.py", "app.engines")])
def test_the_modules_the_evaluator_loads_bring_in_no_io_dependency(module, package):
    """What importing the evaluator executes besides rules.py: the constants module and the two package initialisers.
    None may import an application module (each would widen the closure) or anything able to perform I/O."""
    assert _boundary_violations(BACKEND / "app" / module, package, set()) == []


# Top-level modules no part of the evaluator closure may load: database drivers and ORM, network and web stacks,
# graph and search clients, model clients, and process / async machinery.
FORBIDDEN_LOADED = {"sqlalchemy", "psycopg", "psycopg2", "asyncpg", "sqlite3", "redis", "alembic", "socket", "ssl",
                    "http", "urllib", "urllib3", "requests", "httpx", "aiohttp", "fastapi", "starlette", "uvicorn",
                    "pydantic", "anthropic", "openai", "boto3", "botocore", "neo4j", "gremlin_python", "py2neo",
                    "elasticsearch", "opensearchpy", "asyncio", "multiprocessing", "subprocess", "concurrent"}


def test_importing_the_evaluator_loads_no_database_network_web_graph_search_or_model_module():
    """A fresh interpreter (isolated: no environment, user site or working-directory path) imports the evaluator; every
    module that import loads is checked, so a dependency reached through any intermediate module is caught too."""
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); before = set(sys.modules); "
            "import app.engines.rules; print(json.dumps(sorted(set(sys.modules) - before)))")
    r = subprocess.run([sys.executable, "-I", "-c", code, str(BACKEND)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    loaded = json.loads(r.stdout.strip().splitlines()[-1])
    forbidden = sorted(m for m in loaded if m.split(".")[0] in FORBIDDEN_LOADED)
    assert forbidden == [], f"importing app.engines.rules loads {forbidden}"
    application = sorted(m for m in loaded if m.split(".")[0] == "app")
    assert application == ["app", "app.codes", "app.engines", "app.engines.rules"], application


# ================================================================================================ B. runtime purity
class IORefused(AssertionError):
    pass


@contextmanager
def io_refused():
    """Every socket, database and file entry point raises while the block runs (only around the evaluator call)."""
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.orm import Session

    def refuse(*args, **kwargs):
        raise IORefused("I/O attempted inside the evaluator")
    targets = [(socket, "socket"), (socket, "create_connection"), (socket, "getaddrinfo"), (builtins, "open"),
               (Session, "execute"), (Session, "scalars"), (Session, "scalar"), (Session, "get"), (Session, "add"),
               (Session, "flush"), (Session, "commit"), (Connection, "execute"), (Engine, "connect")]
    with ExitStack() as stack:
        for owner, name in targets:
            stack.enter_context(mock.patch.object(owner, name, side_effect=refuse))
        yield


def test_the_io_guard_refuses_every_entry_point_it_patches():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    engine = create_engine("sqlite://")
    with io_refused():
        for attempt in (lambda: socket.socket(), lambda: socket.create_connection(("127.0.0.1", 9)),
                        lambda: open(__file__, encoding="utf-8"), lambda: engine.connect(),
                        lambda: Session().execute(select(1)), lambda: Session().get(object, 1)):
            with pytest.raises(IORefused):
                attempt()
    engine.dispose()


RUNTIME_CASES = {  # name -> (AST, frozen fact inputs, expected truth): ALL, ANY, NOT, UNKNOWN and short-circuits
    "all_true": (SHAPES["ALL(a,b,c)"], {"a": boolean(TRUE), "b": boolean(TRUE), "c": boolean(TRUE)}, TRUE),
    "all_false_short_circuit": (SHAPES["ALL(a,b,c)"], {"a": boolean(FALSE), "b": boolean(TRUE), "c": boolean(TRUE)},
                                FALSE),
    "any_true_short_circuit": (SHAPES["ANY(a,b,c)"], {"a": boolean(TRUE), "b": boolean(FALSE), "c": boolean(FALSE)},
                               TRUE),
    "any_unknown": (SHAPES["ANY(a,b,c)"], {"a": boolean(UNKNOWN), "b": boolean(FALSE), "c": boolean(FALSE)}, UNKNOWN),
    "not_unknown": (SHAPES["NOT(a)"], {"a": boolean(UNKNOWN)}, UNKNOWN),
    "nested_mixed": (SHAPES["ALL(a,ANY(b,NOT(c)))"], {"a": boolean(TRUE), "b": boolean(UNKNOWN), "c": boolean(FALSE)},
                     TRUE),
    "set_membership_and_integer": (lambda: logic(
        "ALL", "r", pred("in", "IN", fact("inf", TYPE),
                         {"node_type": "SET_REF", "node_id": "set", "set_version_id": DORA_SET}),
        pred("gte", "GTE", fact("gtef", COUNT), const("gtec", "INTEGER", 250))),
        {TYPE: known("CREDIT_INSTITUTION"), COUNT: known(300)}, TRUE),
    "single_match_table": (single_match_table, {TYPE: known("CREDIT_INSTITUTION"), EU: known(True)}, TRUE),
}


@pytest.mark.parametrize("case", sorted(RUNTIME_CASES))
def test_the_evaluator_runs_with_all_io_refused_and_leaves_its_inputs_unchanged(case):
    build, facts, truth = RUNTIME_CASES[case]
    ast = build()
    expected = run(ast, copy.deepcopy(facts))  # the same inputs evaluated without the guard
    inputs = (ast, facts, dict(FT), copy.deepcopy(SETS), dict(CTX))
    before = copy.deepcopy(inputs)
    with io_refused():
        out = rules.evaluate(*inputs)
    assert (out["truth"], out["outcome"]) == (truth, OUTCOMES[truth])
    assert out == expected
    assert inputs == before  # AST, fact values, fact types, sets and context are not mutated by evaluation


# ================================================================================================ D. derivation (pure)
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_every_node_of_a_nested_all_any_not_trace_derives_from_its_children(shape):
    """Exhaustive: every combination of TRUE / FALSE / UNKNOWN facts. The evaluator's truth and outcome equal the §05
    oracle, and its trace derives them node by node."""
    ast = SHAPES[shape]()
    assert rules.validate(ast, FD, {})["ok"]
    skipped = 0
    for states in itertools.product(STATES, repeat=3):
        facts = {k: boolean(s) for k, s in zip(("a", "b", "c"), states)}
        out = run(ast, facts)
        want = oracle(ast, facts)
        assert (out["truth"], out["outcome"]) == (want, OUTCOMES[want]), (shape, states)
        assert assert_derivable(out) == want, (shape, states)
        skipped += sum(1 for n in walk(out["trace"]) if n.get("result") == NOT_EVALUATED)
    if shape != "NOT(a)":
        assert skipped, f"{shape}: no short-circuit was exercised"


def test_every_node_of_a_single_match_table_trace_derives_from_its_rows():
    ast = single_match_table()
    values = {TYPE: ["CREDIT_INSTITUTION", "NONE", "PAYMENT_INSTITUTION", UNKNOWN], EU: [True, False, UNKNOWN]}
    seen = set()
    for typ, eu in itertools.product(values[TYPE], values[EU]):
        facts = {TYPE: unknown() if typ == UNKNOWN else known(typ), EU: unknown() if eu == UNKNOWN else known(eu)}
        out = run(ast, facts)
        want = oracle(ast, facts)
        assert (out["truth"], out["outcome"]) == (want, OUTCOMES[want]), (typ, eu)
        assert assert_derivable(out) == want, (typ, eu)
        seen.add(want)
    assert seen == set(STATES)


def _tamper(trace: dict, node_id: str, **changes) -> dict:
    t = copy.deepcopy(trace)
    for n in walk(t):
        if n.get("node_id") == node_id:
            n.update(changes)
            return t
    raise AssertionError(node_id)


@pytest.mark.parametrize("tamper", ["internal_result", "skip_without_decisive_sibling", "root_and_outcome",
                                    "predicate_over_unknown_fact"])
def test_the_derivation_rejects_a_trace_that_does_not_follow_the_truth_table(tamper):
    """The derivation is not vacuous: each kind of inconsistency is found in an otherwise valid trace."""
    ast = SHAPES["ALL(a,ANY(b,NOT(c)))"]()
    out = run(ast, {"a": boolean(TRUE), "b": boolean(UNKNOWN), "c": boolean(TRUE)})  # ALL(T, ANY(U, F)) = UNKNOWN
    assert_derivable(out)
    if tamper == "internal_result":
        bad = {**out, "trace": _tamper(out["trace"], "any", result=FALSE)}
    elif tamper == "skip_without_decisive_sibling":
        bad = {**out, "trace": _tamper(out["trace"], "not", result=NOT_EVALUATED, children=[])}
    elif tamper == "root_and_outcome":
        bad = {**out, "trace": _tamper(out["trace"], "r", result=TRUE), "outcome": "APPLIES"}
    else:
        bad = {**out, "trace": _tamper(out["trace"], "pb", result=TRUE)}
    with pytest.raises(AssertionError):
        assert_derivable(bad)


# ================================================================================================ live world
def _ast(t: str) -> dict:
    """ALL(EU established, ANY(credit institution, >= 250 employees), NOT(investment firm))."""
    def mapped(n, sm):
        return {**n, "source_mappings": [f"sm_{t}_{sm}"]}
    return mapped({"node_type": "ALL", "node_id": f"{t}_root", "children": [
        mapped(pred(f"{t}_p1", "EQ", fact(f"{t}_p1f", EU), const(f"{t}_p1c", "BOOLEAN", True)), "p1"),
        mapped({"node_type": "ANY", "node_id": f"{t}_any", "children": [
            mapped(pred(f"{t}_p2", "EQ", fact(f"{t}_p2f", TYPE),
                        const(f"{t}_p2c", "ENUM", "CREDIT_INSTITUTION")), "p2"),
            mapped(pred(f"{t}_p3", "GTE", fact(f"{t}_p3f", COUNT), const(f"{t}_p3c", "INTEGER", 250)), "p3")]}, "any"),
        neg(f"{t}_not", mapped(pred(f"{t}_p4", "EQ", fact(f"{t}_p4f", TYPE), const(f"{t}_p4c", "ENUM",
                                                                                     "INVESTMENT_FIRM")), "p4"))]},
        "root")


def _vectors() -> list[dict]:
    def facts(eu, typ, count):
        return {EU: eu, TYPE: typ, COUNT: count}
    return [{"vector_id": "P", "vector_class": "POSITIVE", "description": "EU credit institution",
             "effective_at": "2025-06-01", "facts": facts(True, "CREDIT_INSTITUTION", 10),
             "expected_outcome": "APPLIES"},
            {"vector_id": "N", "vector_class": "NEGATIVE", "description": "not in the EU", "effective_at": "2025-06-01",
             "facts": facts(False, "CREDIT_INSTITUTION", 10), "expected_outcome": "DOES_NOT_APPLY"},
            {"vector_id": "U", "vector_class": "UNKNOWN", "description": "establishment unknown",
             "effective_at": "2025-06-01", "facts": facts({"unknown": "MISSING_REQUIRED_FACT"}, "PAYMENT_INSTITUTION",
                                                          300), "expected_outcome": "UNCERTAIN"}]


# subject -> (facts written, the rule's §05 outcome for them)
SUBJECTS = {"applies": ({EU: True, TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "APPLIES"),
            "not_in_eu": ({EU: False, TYPE: "CREDIT_INSTITUTION", COUNT: 10}, "DOES_NOT_APPLY"),
            "excluded_type": ({EU: True, TYPE: "INVESTMENT_FIRM", COUNT: 300}, "DOES_NOT_APPLY"),
            "uncertain": ({TYPE: "PAYMENT_INSTITUTION", COUNT: 300}, "UNCERTAIN")}


def _subject(client, name: str, facts: dict) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid, eid = f"s-aep-{name}-{TAG.lower()}", f"e-aep-{name}-{TAG.lower()}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name=f"{name} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    for key, value in facts.items():
        r = client.post(f"/api/subjects/{sid}/facts", headers=H(CCO),
                        json={"fact_key": key, "value": value, "valid_from": FACTS_FROM})
        assert r.status_code == 200, r.text
    return sid


@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Evaluator purity Instrument", jurisdiction="EU",
                          authority="Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        for tid in (TA, TB):
            db.add(Tenant(tenant_id=tid, legal_name=f"{tid} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name="AEP CCO", roles=["CCO"])
        add_principal(db, actor_id=CCO_B, tenant_id=TB, actor_type="HUMAN", display_name="AEP CCO B", roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
        "title": "Evaluator purity Act", "locator": f"OJ L {TAG}/aep", "instrument_identifier": INSTR,
        "raw_text": "Credit institutions established in the Union shall keep a register."})
    assert src.status_code == 200, src.text
    source = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": source["source_id"], "instrument_identifier": INSTR, "requirement_key": f"AEP-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    rv = r.json()
    assert client.post(f"/api/catalog/requirements/{rv['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"AEP_{TAG}", title="Evaluator purity obligation",
                                 instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in rv["provisions"]],
                                 subject_type="LEGAL_ENTITY",
                                 coverage_mode="ENCODED", schedule_kind="CONTINUOUS", material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    p, t = rv["provisions"][0], f"g{secrets.token_hex(3)}"
    maps = [{"source_mapping_id": f"sm_{t}_{n}", "requirement_version_id": rv["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": source["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "p1", "any", "p2", "p3", "p4")]
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": _vectors(),
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"),
                        (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    assert client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"aep-{TAG}", "changelog": "x"}).status_code == 200
    S["subjects"] = {name: _subject(client, name, facts) for name, (facts, _) in SUBJECTS.items()}
    return True


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _engine(sid: str, cutoff: int, *, persist: bool) -> tuple[dict, tuple]:
    """appl.evaluate in its own session at an explicit effective instant and record cutoff. Returns the result as plain
    values (the stored evaluation's ID, outcome and trace when persisted) and the session's pending ORM changes,
    observed before its commit."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.models import ObligationDefinition, Subject
    with AdminSession() as db:
        out = appl.evaluate(db, tenant_id=TA, subject=db.get(Subject, sid),
                            odef=db.get(ObligationDefinition, S["odef"]),
                            effective_at=EA_DT, record_cutoff_seq=cutoff, trigger="EXPLICIT_REQUEST", actor_id=CCO,
                            persist=persist)
        pending = (len(db.new), len(db.dirty), len(db.deleted))
        result = copy.deepcopy(out) if isinstance(out, dict) else {
            "evaluation_id": out.evaluation_id, "outcome": out.outcome, "trace": copy.deepcopy(out.trace),
            "input_bundle_hash": out.input_bundle_hash}
        db.commit()
    return result, pending


def _stored(evaluation_id: str) -> dict:
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation
    with AdminSession() as db:
        e = db.get(ApplicabilityEvaluation, evaluation_id)
        return {"outcome": e.outcome, "trace": copy.deepcopy(e.trace), "record_cutoff_seq": e.record_cutoff_seq,
                "input_bundle_hash": e.input_bundle_hash}


def _post(client, sid: str, **body) -> dict:
    r = client.post("/api/applicability/evaluations", headers=H(CCO),
                    json={"subject_id": sid, "obligation_definition_id": S["odef"], "effective_at": EA, **body})
    assert r.status_code == 200, r.text
    return r.json()


def _plant_conflicting_establishment(sid: str) -> None:
    """A second current, admissible assertion of the subject's EU establishment that disagrees with the first (as a
    second source would record it); written below the API, which closes an overlapping revision instead."""
    from app.db import AdminSession
    from app.models import FactAssertion, FactDefinition, new_id
    from app.platform import next_record_seq
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == EU)).scalar_one()
        cur = db.execute(select(FactAssertion).where(FactAssertion.subject_id == sid,
                                                     FactAssertion.fact_definition_id == fd.fact_definition_id,
                                                     FactAssertion.record_to_seq.is_(None))).scalar_one()
        cols = {c.key: getattr(cur, c.key) for c in FactAssertion.__table__.columns
                if c.key not in ("revision_id", "lineage_id", "record_from_seq", "record_batch_id", "value_boolean")}
        db.add(FactAssertion(**cols, lineage_id=new_id(), record_batch_id=new_id(), value_boolean=not cur.value_boolean,
                             record_from_seq=next_record_seq(db)))
        db.commit()


def _conflicts(sid: str) -> int:
    from app.db import AdminSession
    from app.models import FactConflict
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(FactConflict)
                          .where(FactConflict.subject_id == sid)).scalar_one()


# ================================================================================================ D. derivation (live)
@pytest.mark.parametrize("name", sorted(SUBJECTS))
def test_a_live_evaluation_stores_the_trace_it_returned_and_its_outcome_derives_from_it(client, world, name):
    response = _post(client, S["subjects"][name])
    stored = _stored(response["evaluation_id"])
    assert response["trace"] == stored["trace"] and response["outcome"] == stored["outcome"] == SUBJECTS[name][1]
    assert_derivable(stored)


# ================================================================================================ C. coordinator modes
def test_a_read_only_evaluation_writes_nothing_and_repeats_identically(client, world):
    sid = S["subjects"]["uncertain"]
    k = _seq()
    before = db_fingerprint()
    first, pending_first = _engine(sid, k, persist=False)
    again, pending_again = _engine(sid, k, persist=False)
    assert pending_first == pending_again == (0, 0, 0)  # nothing added, changed or deleted in the session
    assert db_fingerprint() == before  # no evaluation, fact request, determination, event or record sequence
    assert first == again and first["outcome"] == "UNCERTAIN"
    assert_derivable(first)


def test_a_read_only_evaluation_of_conflicting_facts_records_no_conflict(client, world):
    """Fact resolution is the coordinator's: it records a FactConflict only when the evaluation persists."""
    sid = _subject(client, "conflict", {EU: True, TYPE: "CREDIT_INSTITUTION", COUNT: 10})
    _plant_conflicting_establishment(sid)
    k = _seq()
    before = db_fingerprint()
    read, pending = _engine(sid, k, persist=False)
    assert pending == (0, 0, 0) and db_fingerprint() == before and _conflicts(sid) == 0
    eu = next(n for n in walk(read["trace"]) if n.get("fact") == EU)
    assert (read["outcome"], eu["result"], eu["reason_code"]) == ("UNCERTAIN", UNKNOWN, "FACT_CONFLICT")
    assert_derivable(read)
    persisted, _ = _engine(sid, k, persist=True)
    assert _conflicts(sid) == 1 and (persisted["outcome"], persisted["trace"]) == (read["outcome"], read["trace"])


def test_a_persisted_evaluation_stores_what_it_returned_and_is_idempotent_at_its_cutoff(client, world):
    sid = S["subjects"]["applies"]
    k = _seq()
    read, _ = _engine(sid, k, persist=False)
    first, _ = _engine(sid, k, persist=True)
    stored = _stored(first["evaluation_id"])
    returned, persisted = (first["outcome"], first["trace"]), (stored["outcome"], stored["trace"])
    assert returned == persisted == (read["outcome"], read["trace"])
    assert stored["record_cutoff_seq"] == k and first["input_bundle_hash"] == read["input_bundle_hash"]
    after_first = db_fingerprint()
    again, pending = _engine(sid, k, persist=True)
    assert again["evaluation_id"] == first["evaluation_id"] and pending == (0, 0, 0)
    assert db_fingerprint() == after_first  # identical inputs at the same cutoff collapse to the one evaluation
    assert_derivable(stored)


def test_the_api_at_the_same_cutoff_returns_the_same_evaluation_and_writes_nothing(client, world):
    sid = S["subjects"]["not_in_eu"]
    k = _seq()
    first = _post(client, sid, record_cutoff_seq=k)
    after_first = db_fingerprint()
    again = _post(client, sid, record_cutoff_seq=k)
    engine, _ = _engine(sid, k, persist=True)
    assert again["evaluation_id"] == first["evaluation_id"] == engine["evaluation_id"]
    assert db_fingerprint() == after_first
    assert (again["outcome"], again["trace"]) == (first["outcome"], first["trace"]) == \
        (_stored(first["evaluation_id"])["outcome"], _stored(first["evaluation_id"])["trace"])


def test_another_organisation_neither_reads_nor_evaluates_this_organisations_subject(client, world):
    ev = _post(client, S["subjects"]["applies"])
    before = db_fingerprint()
    read = client.get(f"/api/applicability/evaluations/{ev['evaluation_id']}", headers=H(CCO_B))
    assert read.status_code in (403, 404) and ev["evaluation_id"] not in read.text
    r = client.post("/api/applicability/evaluations", headers=H(CCO_B), json={
        "subject_id": S["subjects"]["applies"], "obligation_definition_id": S["odef"], "effective_at": EA})
    assert r.status_code in (403, 404) and db_fingerprint() == before


# ================================================================================================ E. time
def test_an_evaluation_does_not_depend_on_the_wall_clock(client, world, monkeypatch):
    """The effective instant and the record cutoff are explicit; the coordinator's clock is moved far either way."""
    from app.engines import applicability as appl, facts
    sid = S["subjects"]["excluded_type"]
    k = _seq()
    baseline, _ = _engine(sid, k, persist=False)
    for year in (1999, 2099):
        at = datetime(year, 1, 1, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at
        monkeypatch.setattr(appl, "datetime", Clock)
        monkeypatch.setattr(facts, "datetime", Clock)
        moved, _ = _engine(sid, k, persist=False)
        assert moved == baseline, year
    assert baseline["outcome"] == "DOES_NOT_APPLY"
