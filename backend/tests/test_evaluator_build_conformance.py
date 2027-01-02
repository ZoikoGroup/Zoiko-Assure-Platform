"""One evaluator build gives one answer (ZA-APP-001 "Same evaluator build + RuleVersion + EvaluationInputBundle hash MUST
yield byte-equivalent canonical result/trace"; governance/adr/APP-ADR-07.md, draft).

The build is a label set by hand (codes.EVALUATOR_BUILD). On 14 November 2026 answers changed and the label did not, so a
replay could call two different evaluators one build. Here the evaluator answers a fixed corpus, and the digest of what it
says is compared with the one recorded for its build in governance/adr/register.yaml.

When this fails, either the change is a mistake, or the evaluator really answers differently. Then APP-REQ-003 needs a new
build, with a governing decision and its own digest in the register. Never replace the digest of a build that exists."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from app import codes
from app.engines import rules

REGISTER = Path(__file__).resolve().parents[2] / "governance" / "adr" / "register.yaml"
VALUES = {"BOOLEAN": [True, False], "STRING": ["a", "b"], "INTEGER": [1, 2], "DECIMAL": ["1.0", "1.00", "2.5"],
          "DATE": ["2026-01-01", "2026-06-01"], "COUNTRY": ["DE", "US"], "ENUM": ["DEPLOYER", "X"],
          "TIMESTAMP": ["2026-01-01T00:00:00Z", "2026-01-01T02:00:00+02:00", "2026-06-01T00:00:00Z"]}
TYPES = {f"f.{t}": t for t in VALUES} | {"f.SET": "SET<COUNTRY>"}
SETS = {"eu@1": {"element_type": "COUNTRY", "members": ["DE", "FR"]}}
UNKNOWN = [{"known": False, "reason": r} for r in ("MISSING_REQUIRED_FACT", "FACT_CONFLICT")]
# A date, one instant on both sides of a UTC midnight, and the same instant in UTC.
MOMENTS = ("2027-01-01", "2027-01-01T23:30:00-05:00", "2027-01-02T04:30:00Z")


def fact(key):
    return {"node_type": "FACT_REF", "node_id": "f", "fact": key}


def const(kind, value):
    return {"node_type": "CONST", "node_id": "c", "type": kind, "value": value}


def predicate(operator, *args, node_id="p"):
    return {"node_type": "PREDICATE", "node_id": node_id, "operator": operator, "args": list(args), "source_mappings": ["m"]}


def known(*values):
    return [{"known": True, "value": v, "revision_id": "r"} for v in values] + UNKNOWN


def corpus():
    """(name, rule, facts): every operator on every type it takes, every logical node, known and unknown facts."""
    eu = {"node_type": "SET_REF", "node_id": "s", "set_version_id": "eu@1"}
    now = {"node_type": "CONTEXT_REF", "node_id": "e", "key": "effective_at"}
    for kind, values in VALUES.items():
        ordered = ("LT", "LTE", "GT", "GTE") if kind in rules.ORDERED else ()
        tests = [predicate(op, fact(f"f.{kind}"), const(kind, v)) for op in ("EQ", "NEQ", *ordered) for v in values]
        tests += [predicate(op, fact(f"f.{kind}")) for op in ("EXISTS", "IS_UNKNOWN")]
        if ordered:
            tests.append(predicate("BETWEEN_INCL", fact(f"f.{kind}"), const(kind, values[0]), const(kind, values[-1])))
        if kind == "COUNTRY":
            tests += [predicate(op, fact("f.COUNTRY"), eu) for op in ("IN", "NOT_IN")]
        for n, rule in enumerate(tests):
            for k, f in enumerate(known(*values)):
                yield f"{kind}/{n}/{k}", rule, {f"f.{kind}": f}
    for n, rule in enumerate([predicate(op, fact("f.SET"), eu) for op in ("INTERSECTS", "CONTAINS_ALL")]
                             + [predicate("SET_SIZE_GTE", fact("f.SET"), const("INTEGER", 2))]):
        for k, f in enumerate(known(["DE"], ["DE", "FR"], [], ["US"])):
            yield f"SET/{n}/{k}", rule, {"f.SET": f}
    for op in ("DATE_ON_OR_AFTER", "DATE_BEFORE", "EQ", "GTE"):
        for day in ("2027-01-01", "2027-01-02"):
            yield f"effective_at/{op}/{day}", predicate(op, now, const("DATE", day)), {}
    pair = [predicate("EQ", fact("f.BOOLEAN"), const("BOOLEAN", True), node_id="a"),
            predicate("EQ", fact("f.COUNTRY"), const("COUNTRY", "DE"), node_id="b")]
    any_of = {"node_type": "ANY", "node_id": "l", "children": pair}
    for name, rule in {"ALL": {**any_of, "node_type": "ALL"}, "ANY": any_of,
                       "SINGLE_MATCH": {**any_of, "single_match": True},
                       "NOT": {"node_type": "NOT", "node_id": "x", "child": any_of}}.items():
        for i, x in enumerate(known(True, False)):
            for j, y in enumerate(known("DE", "US")):
                yield f"{name}/{i}/{j}", rule, {"f.BOOLEAN": x, "f.COUNTRY": y}


def answers() -> dict:
    said = {}
    for name, rule, facts in corpus():
        for at in MOMENTS:
            try:
                said[f"{name}@{at}"] = rules.evaluate(rule, facts, TYPES, SETS, {"effective_at": at})
            except rules.RuleError as e:  # a refusal is an answer too: two rows of a single-match table both match
                said[f"{name}@{at}"] = {"refused": e.code}
    return said


def digest(said: dict) -> str:
    return hashlib.sha256(json.dumps(said, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def recorded() -> dict:
    register = yaml.safe_load(REGISTER.read_text(encoding="utf-8"))
    return {v["value"]: v["conformance"] for c in register["engine_versions"] if c["constant"] == "EVALUATOR_BUILD"
            for v in c["versions"]}


def test_one_build_gives_one_answer():
    assert digest(answers()) == recorded()[codes.EVALUATOR_BUILD], (
        f"{codes.EVALUATOR_BUILD} no longer answers the conformance corpus as recorded: undo the change, or give the new "
        "behaviour a build and a decision of its own (see this module's first lines)")


def test_no_two_builds_share_a_digest():
    digests = list(recorded().values())
    assert all(isinstance(d, str) and len(d) == 64 for d in digests) and len(set(digests)) == len(digests)


def test_the_corpus_reaches_every_operator_node_and_outcome():
    """A corpus that leaves something out proves nothing about it."""
    used, nodes = set(), set()

    def walk(n):
        nodes.add(n["node_type"])
        used.add(n.get("operator"))
        for c in [*n.get("children", []), *n.get("args", []), *([n["child"]] if "child" in n else [])]:
            walk(c)
    for _, rule, _ in corpus():
        walk(rule)
    assert used - {None} == set(rules.SIGNATURES) and nodes == set(rules.NODE_TYPES)
    said = answers()
    assert {a.get("outcome") for a in said.values()} == {"APPLIES", "DOES_NOT_APPLY", "UNCERTAIN", None}
    assert {a["refused"] for a in said.values() if "refused" in a} == {"RUNTIME_RULE_INVARIANT_BREACH"}


@pytest.mark.parametrize("change", ["answer", "trace", "legal date"])
def test_a_changed_evaluator_under_the_same_build_is_noticed(monkeypatch, change):
    """What went unnoticed on 14 November 2026, and the two smaller changes a digest of outcomes alone would miss."""
    original = rules.evaluate

    def evaluate(rule, facts, types, sets, context):
        if change == "legal date":  # the date as written, as before that day
            return original(rule, facts, types, sets, {"effective_at": context["effective_at"][:10]})
        out = original(rule, facts, types, sets, context)
        if change == "answer" and rule.get("operator") == "NOT_IN" and out["outcome"] == "UNCERTAIN":
            return {**out, "outcome": "APPLIES"}
        return {**out, "trace": {**out["trace"], "note": "x"}} if change == "trace" and rule["node_type"] == "NOT" else out
    monkeypatch.setattr(rules, "evaluate", evaluate)
    assert digest(answers()) != recorded()[codes.EVALUATOR_BUILD]
