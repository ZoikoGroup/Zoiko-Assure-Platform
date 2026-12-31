"""Decision tables written directly as AST: table identity, metadata integrity and semantic duplicate rows.

Controlling text (ZA-RUL-001): §18 "RUL_DECISION_DUPLICATE_ROW: Semantically duplicate row detected" and
RUL_SCHEMA_INVALID; §11 stage 1 (schema), stage 6 "Decision-table analysis: ... duplicate rows"; §07 (rows: "Stable
row_id"); §04 (the AST is authoritative; the decision-table editor is a projection of it); §03 typed literals; RUL-INV-11 /
RUL-REQ-025 (row identity in the AST and trace); §15 / RUL-REQ-020 (publication fails closed on validation errors).

The specification defines rows only in the decision-table authoring view. How a table is recognised in an AST, which
metadata is refused, and when two AST rows are the same are team-lead implementation decisions (rules._ast_table_issues):
  TL-1  a table is an ANY node with decision_table true; its rows are its children, ALL nodes with a string row_id (the
        compiler's own output shape), wherever the table sits;
  TL-2  any other use of that metadata is RUL_SCHEMA_INVALID;
  TL-3  two rows are duplicates when their conditions are the same in source order: same operators, facts and set
        references, literals equal as decision-table cells are (rules._cell_key). No reordering, no operator
        equivalence, no flattening of nested logic.
The §11 stage-5 lint "duplicate/redundant conditions" for ordinary AST logic is not implemented (no severity or code is
defined). Pure validation, identical on SQLite and PostgreSQL 17 (the module runs on both).

SINGLE_MATCH exclusivity (RUL-REQ-013 "SINGLE_MATCH_VALIDATED tables MUST prove/test mutual exclusivity"; §11 stage 6
"SINGLE_MATCH exclusivity proof"; §18 RUL_DECISION_OVERLAP "SINGLE_MATCH table cannot prove/validate exclusivity"; §07
"Publication should have prevented it"). Only the decision-table compiler ran the proof, so a single-match node written
as AST passed validation, review and publication with rows that can both match, and failed only at runtime
(RUNTIME_RULE_INVARIANT_BREACH). rules.validate now runs the compiler's proof, unchanged, on every ANY node with
single_match true: two rows are exclusive when both compare one input by EQ with a constant, the constants distinct by
value; a row is an ALL of conditions (TL-1) or a single PREDICATE, a column condition is EQ(FactRef f, Constant of type T),
the column (f, T). Anything else proves nothing and the pair is RUL_DECISION_OVERLAP, reported exactly as the compiler
reports it.
"""
from __future__ import annotations

import copy
import secrets

import pytest
from sqlalchemy import func, select

from conftest import H
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"RAD-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
EU = "entity.established_in_eu"
TURN = f"rad.{TAG.lower()}.turnover"
S: dict = {}

FD = {"eu": {"data_type": "BOOLEAN", "enum_domain": None, "status": "RELEASED"},
      "t": {"data_type": "DECIMAL", "enum_domain": None, "status": "RELEASED"},
      "at": {"data_type": "TIMESTAMP", "enum_domain": None, "status": "RELEASED"},
      "d": {"data_type": "DATE", "enum_domain": None, "status": "RELEASED"},
      "c": {"data_type": "SET<COUNTRY>", "enum_domain": None, "status": "RELEASED"},
      "n": {"data_type": "INTEGER", "enum_domain": None, "status": "RELEASED"}}
_ids = iter(range(10**9))


def _p(fact, op, typ, val):
    i = next(_ids)
    return {"node_type": "PREDICATE", "node_id": f"p{i}", "operator": op,
            "args": [{"node_type": "FACT_REF", "node_id": f"p{i}f", "fact": fact},
                     {"node_type": "CONST", "node_id": f"p{i}c", "type": typ, "value": val}]}


def _row(rid, *conds, **extra):
    return {"node_type": "ALL", "node_id": f"row_{rid}", "row_id": rid, "source_mappings": [f"sm_{rid}"],
            "children": list(conds), **extra}


def _table(*rows, **extra):
    return {"node_type": "ANY", "node_id": "dt", "decision_table": True, "source_mappings": ["sm_dt"],
            "children": list(rows), **extra}


def _eu():
    return _p("eu", "EQ", "BOOLEAN", True)


def _codes(ast) -> set:
    from app.engines import rules
    return {i["code"] for i in rules.validate(ast, FD, {})["issues"] if i["severity"] == "ERROR"}


# ------------------------------------------------------------------------------------------------ duplicate rows
DUPLICATES = {
    "identical": lambda: _table(_row("r1", _eu(), _p("t", "GTE", "DECIMAL", "1.5")),
                                _row("r2", _eu(), _p("t", "GTE", "DECIMAL", "1.5"))),
    "decimal_trailing_zero": lambda: _table(_row("r1", _eu(), _p("t", "GTE", "DECIMAL", "1.0")),
                                            _row("r2", _eu(), _p("t", "GTE", "DECIMAL", "1.00"))),
    "timestamp_same_instant_other_offset": lambda: _table(
        _row("r1", _p("at", "GTE", "TIMESTAMP", "2027-01-01T00:00:00Z")),
        _row("r2", _p("at", "GTE", "TIMESTAMP", "2027-01-01T01:00:00+01:00"))),
    "set_same_members_other_order": lambda: _table(_row("r1", _p("c", "INTERSECTS", "SET<COUNTRY>", ["DE", "FR"])),
                                                   _row("r2", _p("c", "INTERSECTS", "SET<COUNTRY>", ["FR", "DE"]))),
    "same_nested_logic": lambda: _table(*[_row(r, _eu(), {"node_type": "NOT", "node_id": f"not_{r}",
                                                          "child": _p("t", "LT", "DECIMAL", "0")}) for r in ("r1", "r2")]),
    "single_match_table": lambda: _table(_row("r1", _p("t", "GTE", "DECIMAL", "2")),
                                         _row("r2", _p("t", "GTE", "DECIMAL", "2.0")), single_match=True),
    "table_nested_in_ordinary_logic": lambda: {"node_type": "ALL", "node_id": "root", "source_mappings": ["sm_root"],
                                               "children": [_eu(), _table(_row("r1", _p("t", "GTE", "DECIMAL", "3")),
                                                                          _row("r2", _p("t", "GTE", "DECIMAL", "3.0")))]},
}


@pytest.mark.parametrize("case", list(DUPLICATES))
def test_duplicate_rows_of_an_ast_table_are_refused(case):
    """Every one of these validated: AST tables had no duplicate-row analysis at all, identical rows included."""
    assert "RUL_DECISION_DUPLICATE_ROW" in _codes(DUPLICATES[case]())


DISTINCT = {
    "different_decimal": (_row("r1", _p("t", "GTE", "DECIMAL", "1.0")), _row("r2", _p("t", "GTE", "DECIMAL", "1.01"))),
    "different_instant": (_row("r1", _p("at", "GTE", "TIMESTAMP", "2027-01-01T00:00:00Z")),
                          _row("r2", _p("at", "GTE", "TIMESTAMP", "2027-01-01T00:00:00+01:00"))),
    "different_set": (_row("r1", _p("c", "INTERSECTS", "SET<COUNTRY>", ["DE", "FR"])),
                      _row("r2", _p("c", "INTERSECTS", "SET<COUNTRY>", ["DE"]))),
    "operator_identity_kept": (_row("r1", _p("d", "DATE_ON_OR_AFTER", "DATE", "2027-01-01")),
                               _row("r2", _p("d", "GTE", "DATE", "2027-01-01"))),
    "condition_order_kept": (_row("r1", _eu(), _p("t", "GTE", "DECIMAL", "1")),
                             _row("r2", _p("t", "GTE", "DECIMAL", "1"), _eu())),
    "nested_logic_not_flattened": (_row("r1", _eu(), {"node_type": "ALL", "node_id": "inner", "children": [
                                       _p("t", "GTE", "DECIMAL", "1"), _p("t", "LT", "DECIMAL", "9")]}),
                                   _row("r2", _eu(), _p("t", "GTE", "DECIMAL", "1"), _p("t", "LT", "DECIMAL", "9"))),
}


@pytest.mark.parametrize("case", list(DISTINCT))
def test_rows_that_differ_or_need_an_undecided_equivalence_stay_distinct(case):
    """Guard (passes before and after): different values stay distinct, and no equivalence the specification does not
    define is assumed (operator labels, condition order, nested versus flat conjunction)."""
    assert _codes(_table(*copy.deepcopy(DISTINCT[case]))) == set()


@pytest.mark.parametrize("valid, invalid", [("1", "1E0"), ("2027-01-01T00:00:00Z", "2027-01-01T00:00:00")],
                         ids=["decimal-exponent", "timestamp-no-offset"])
def test_an_invalid_literal_is_a_type_error_never_a_duplicate_of_the_value_it_resembles(valid, invalid):
    """Guard: no coercion. The invalid spelling is refused as a literal and is not merged with the valid row."""
    typ, fact = ("DECIMAL", "t") if valid == "1" else ("TIMESTAMP", "at")
    codes = _codes(_table(_row("r1", _p(fact, "GTE", typ, valid)), _row("r2", _p(fact, "GTE", typ, invalid))))
    assert "RUL_TYPE_MISMATCH" in codes and "RUL_DECISION_DUPLICATE_ROW" not in codes, codes


def test_ordinary_logic_is_never_read_as_a_table():
    """Guard: an ANY over two identical ALL branches, without table metadata, is ordinary logic. It is not a decision
    table, so it is not refused as duplicate rows (redundant ordinary conditions are the undefined §11 stage-5 lint)."""
    branch = lambda: {"node_type": "ALL", "node_id": f"b{next(_ids)}", "children": [_eu(), _p("t", "GTE", "DECIMAL", "1")]}  # noqa: E731
    assert _codes({"node_type": "ANY", "node_id": "root", "source_mappings": ["sm_root"], "children": [branch(), branch()]}) == set()


# ------------------------------------------------------------------------------------------------ table metadata
FORGED = {
    "flag_on_all_node": lambda: {"node_type": "ALL", "node_id": "root", "decision_table": True, "source_mappings": ["s"],
                                 "children": [_eu(), _p("t", "GTE", "DECIMAL", "1")]},
    "flag_not_a_boolean": lambda: _table(_row("r1", _eu()), _row("r2", _p("t", "GTE", "DECIMAL", "1")), decision_table="yes"),
    "table_child_not_a_row": lambda: _table(_row("r1", _eu()), _p("t", "GTE", "DECIMAL", "1")),
    "row_outside_a_table": lambda: {"node_type": "ANY", "node_id": "root", "source_mappings": ["s"], "children": [
        _row("r1", _eu()), _row("r2", _p("t", "GTE", "DECIMAL", "1"))]},
    "row_id_not_a_string": lambda: _table(_row("r1", _eu()), {**_row("x", _p("t", "GTE", "DECIMAL", "1")), "row_id": 7}),
    "row_id_repeated": lambda: _table(_row("r1", _eu()), {**_row("r1", _p("t", "GTE", "DECIMAL", "1")), "node_id": "row_b"}),
}


@pytest.mark.parametrize("case", list(FORGED))
def test_table_metadata_that_does_not_describe_a_table_is_refused(case):
    """The compiler's table metadata was accepted anywhere and in any form: a flag on an ALL node or with a non-boolean
    value, a non-row child, rows outside a table, non-string or repeated row IDs (ambiguous row identity in traces)."""
    assert "RUL_SCHEMA_INVALID" in _codes(FORGED[case]())


def test_validation_changes_neither_the_ast_nor_its_canonical_hash():
    """Guard: the hash below was computed on the implementation before this change; validation only reads the AST."""
    from app.engines import rules
    ast = _table(_row("r1", {**_eu(), "node_id": "r1a"}, {**_p("t", "GTE", "DECIMAL", "1.0"), "node_id": "r1b"}),
                 _row("r2", {**_eu(), "node_id": "r2a"}, {**_p("at", "GTE", "TIMESTAMP", "2027-01-01T01:00:00+01:00"),
                                                          "node_id": "r2b"}))
    for row in ast["children"]:  # the same literal IDs as the fixture the reference hash was computed on
        for pred in row["children"]:
            pred["args"][0]["node_id"], pred["args"][1]["node_id"] = f"{pred['node_id']}f", f"{pred['node_id']}c"
    before = copy.deepcopy(ast)
    assert rules.validate(ast, FD, {})["ok"] and ast == before
    assert rules.ast_hash(rules.canonicalize(ast), {}) == "d3a1798ab9eb639a7a87d494683f1ffc981c9a9a6ec7979229be078087326278"


# ------------------------------------------------------------------------------------------------ the API lifecycle
@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, ObligationDefinition
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Raw table Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(FactDefinition(key=TURN, label="Annual turnover", data_type="DECIMAL", subject_type="LEGAL_ENTITY",
                              sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Raw table Act",
        "locator": f"OJ L {TAG}/rad", "instrument_identifier": INSTR, "raw_text": "Large institutions shall report."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RAD-{TAG}-REQ",
        "title": "Reporting requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "report",
             "regulated_object": "report", "timing": "annual", "normalized_meaning": "Report annually.",
             "evidence_expectation": "Report"}]})
    assert r.status_code in (200, 201), r.text
    S["rv"] = r.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RAD_{TAG}", title="Raw table obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    return True


def _draft(client) -> str:
    """AST mode: a decision table with the row "established in the EU and turnover >= 50 000 000" written twice."""
    t, p = secrets.token_hex(3), S["rv"]["provisions"][0]

    def row(rid, threshold):
        return {"node_type": "ALL", "node_id": f"row_{t}_{rid}", "row_id": rid, "source_mappings": [f"sm_{t}_{rid}"],
                "children": [
                    {"node_type": "PREDICATE", "node_id": f"{t}_{rid}_eu", "operator": "EQ", "args": [
                        {"node_type": "FACT_REF", "node_id": f"{t}_{rid}_euf", "fact": EU},
                        {"node_type": "CONST", "node_id": f"{t}_{rid}_euc", "type": "BOOLEAN", "value": True}]},
                    {"node_type": "PREDICATE", "node_id": f"{t}_{rid}_t", "operator": "GTE", "args": [
                        {"node_type": "FACT_REF", "node_id": f"{t}_{rid}_tf", "fact": TURN},
                        {"node_type": "CONST", "node_id": f"{t}_{rid}_tc", "type": "DECIMAL", "value": threshold}]}]}
    ast = {"node_type": "ANY", "node_id": f"{t}_dt", "decision_table": True, "source_mappings": [f"sm_{t}_dt"],
           "children": [row("r1", "50000000.0"), row("r2", "50000000.00")]}
    maps = [{"source_mapping_id": ref, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for ref in (f"sm_{t}_dt", f"sm_{t}_r1", f"sm_{t}_r2")]
    vec = lambda vid, cls, eu, out: {"vector_id": vid, "vector_class": cls, "description": vid,  # noqa: E731
                                     "effective_at": "2026-07-01", "facts": {EU: eu, TURN: "60000000"},
                                     "expected_outcome": out}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": ast,
        "golden_vectors": [vec("P", "POSITIVE", True, "APPLIES"), vec("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                           vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")],
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps})
    assert d.status_code == 200, d.text
    return d.json()["draft_id"]


def _records() -> tuple:
    from app.db import AdminSession
    from app.models import AuditEvent, OutboxEvent, RecordSequence
    with AdminSession() as db:
        return (db.execute(select(func.count()).select_from(AuditEvent)).scalar_one(),
                db.execute(select(func.count()).select_from(OutboxEvent)).scalar_one(),
                [r.current_seq for r in db.execute(select(RecordSequence)).scalars()])


def test_draft_validation_and_review_refuse_duplicate_ast_rows(client, world):
    """The AST-mode draft passed validation and review with every vector passing. Draft validation now reports the
    duplicate; review refuses it before any vector runs, with no audit, outbox or record-sequence write."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _draft(client)
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert not rep["ok"] and "RUL_DECISION_DUPLICATE_ROW" in {i["code"] for i in rep["issues"]}, rep
    before = _records()
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_DUPLICATE_ROW", r.text
    assert _records() == before
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)


def test_shadow_and_publication_refuse_an_ast_table_verified_before_the_check(client, world):
    """A draft that reached VERIFIED before AST tables were analysed (set below the API here) is refused by the shadow run
    and by publication (RUL §15 fail closed); nothing is written."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _draft(client)
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        d.status, d.peer_reviewer_id, d.legal_reviewer_id = "VERIFIED", PEER, LEGAL
        db.commit()
    before = db_fingerprint()
    r = client.post(f"/api/rules/drafts/{did}/shadow", headers=H(RELEASE))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_DUPLICATE_ROW", r.text
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE), json={"label": f"rad-{TAG}", "changelog": "x"})
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Validation failure blocks publication", r.text
    assert db_fingerprint() == before


def test_a_released_compiled_table_re_authored_as_ast_is_not_misread(client, world):
    """Guard: the seeded DORA decision table's released canonical AST (the compiler's shape) is what an AST-mode "new
    draft from the current version" starts from; it validates with no table-metadata or duplicate-row error."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.engines import rules
    from app.models import ContentRelease, RuleVersion
    with AdminSession() as db:
        cr = db.execute(select(ContentRelease).where(ContentRelease.label == "CR-2026-DORA-001")).scalars().one()
        rv = db.get(RuleVersion, cr.manifest["rule_versions"][0]["rule_version_id"])
        assert rv.canonical_ast.get("decision_table") is True
        rep = rules.validate(rv.canonical_ast, appl.load_fact_defs(db), appl.load_sets(db))
    assert rep["ok"], rep["issues"]


# ------------------------------------------------------------------------------------------------ SINGLE_MATCH proof
def _overlaps(ast) -> list[dict]:
    from app.engines import rules
    return [i for i in rules.validate(ast, FD, {})["issues"] if i["code"] == "RUL_DECISION_OVERLAP"]


def _single(*rows, **extra):
    return _table(*rows, single_match=True, **extra)


EXCLUSIVE = {
    "distinct_eq_constants": lambda: _single(_row("r1", _eu(), _p("t", "GTE", "DECIMAL", "1")),
                                             _row("r2", _p("eu", "EQ", "BOOLEAN", False), _p("t", "GTE", "DECIMAL", "1"))),
    "distinct_by_value": lambda: _single(_row("r1", _p("t", "EQ", "DECIMAL", "1.5")),
                                         _row("r2", _p("t", "EQ", "DECIMAL", "2.50"))),
    "one_of_two_columns_distinct": lambda: _single(_row("r1", _eu(), _p("n", "EQ", "INTEGER", 1)),
                                                   _row("r2", _eu(), _p("n", "EQ", "INTEGER", 2))),
    "three_rows_pairwise": lambda: _single(*[_row(f"r{v}", _p("n", "EQ", "INTEGER", v)) for v in (1, 2, 3)]),
    "predicate_rows_without_table_metadata": lambda: {
        "node_type": "ANY", "node_id": "sm", "single_match": True, "source_mappings": ["sm_sm"],
        "children": [_p("n", "EQ", "INTEGER", 1), _p("n", "EQ", "INTEGER", 2)]},
}


@pytest.mark.parametrize("case", list(EXCLUSIVE))
def test_a_proven_single_match_ast_validates(case):
    """Every pair of rows differs on an EQ condition by value: the proof holds and the AST validates (these passed before
    too; the proof must not refuse them)."""
    from app.engines import rules
    rep = rules.validate(EXCLUSIVE[case](), FD, {})
    assert rep["ok"] and not _overlaps(EXCLUSIVE[case]()), rep["issues"]


UNPROVEN = {  # (AST, the unproven pairs as the issues name them)
    "different_facts": (lambda: _single(_row("r1", _eu()), _row("r2", _p("n", "EQ", "INTEGER", 1))), [("r1", "r2")]),
    "range_conditions_only": (lambda: _single(_row("r1", _p("t", "GTE", "DECIMAL", "1")),
                                              _row("r2", _p("t", "GTE", "DECIMAL", "2"))), [("r1", "r2")]),
    "one_value_two_spellings": (lambda: _single(_row("r1", _p("t", "EQ", "DECIMAL", "1.0")),
                                                _row("r2", _p("t", "EQ", "DECIMAL", "1.00"))), [("r1", "r2")]),
    "third_row_overlaps_one": (lambda: _single(_row("r1", _p("n", "EQ", "INTEGER", 1)),
                                               _row("r2", _p("n", "EQ", "INTEGER", 2)),
                                               _row("r3", _p("t", "GTE", "DECIMAL", "0"))), [("r1", "r3"), ("r2", "r3")]),
    "nested_condition_not_read": (lambda: _single(
        _row("r1", {"node_type": "ALL", "node_id": "inner", "children": [_p("n", "EQ", "INTEGER", 1), _eu()]}),
        _row("r2", _p("n", "EQ", "INTEGER", 2))), [("r1", "r2")]),
    "reversed_arguments_not_read": (lambda: _single(
        _row("r1", {"node_type": "PREDICATE", "node_id": "rev", "operator": "EQ", "args": [
            {"node_type": "CONST", "node_id": "revc", "type": "INTEGER", "value": 1},
            {"node_type": "FACT_REF", "node_id": "revf", "fact": "n"}]}),
        _row("r2", _p("n", "EQ", "INTEGER", 2))), [("r1", "r2")]),
    "predicate_rows_on_different_facts": (lambda: {
        "node_type": "ANY", "node_id": "sm", "single_match": True, "source_mappings": ["sm_sm"],
        "children": [_eu(), _p("n", "EQ", "INTEGER", 1)]}, "predicates"),
}


@pytest.mark.parametrize("case", list(UNPROVEN))
def test_a_single_match_ast_without_an_exclusivity_proof_is_refused(case):
    """Each validated before (no proof ran on AST content). Now every pair the proof cannot establish is
    RUL_DECISION_OVERLAP on the first row's node: conditions on different facts, ranges, one value written twice, a third
    row overlapping the others, and conditions the proof does not read (nested logic, reversed arguments), which fail
    safe rather than being assumed exclusive."""
    build, pairs = UNPROVEN[case]
    ast = build()
    issues = _overlaps(ast)
    node_of = {r.get("row_id") or r["node_id"]: r["node_id"] for r in ast["children"]}
    if pairs == "predicates":  # PREDICATE rows are named by their node_id
        pairs = [(ast["children"][0]["node_id"], ast["children"][1]["node_id"])]
    assert [(i["message"], i["node_id"], i["severity"]) for i in issues] == [
        (f"Rows {a} and {b} are not provably exclusive.", node_of[a], "ERROR") for a, b in pairs], issues


def test_the_ast_proof_is_the_compilers_and_a_compiled_table_is_not_reported_twice():
    """A SINGLE_MATCH_VALIDATED table compiled to AST gets the same verdict from both: an exclusive table nothing, an
    overlapping one exactly the compiler's issues (identical code, wording and node), which draft validation merges as
    one."""
    from app.engines import rules

    def table(b):
        return {"table_mode": "SINGLE_MATCH_VALIDATED", "decision_table_id": "dt",
                "columns": [{"column_id": "c_n", "fact": "n", "value_type": "INTEGER", "operator": "EQ"},
                            {"column_id": "c_t", "fact": "t", "value_type": "DECIMAL", "operator": "GTE"}],
                "rows": [{"row_id": "r1", "cells": {"c_n": 1, "c_t": "ANY"}, "source_mappings": ["s"]},
                         {"row_id": "r2", "cells": {"c_n": b, "c_t": "5"}, "source_mappings": ["s"]}]}
    for other, overlapping in ((2, False), ("ANY", True)):
        ast, compiled = rules.compile_decision_table(table(other))
        from_compiler = [i for i in compiled if i["code"] == "RUL_DECISION_OVERLAP"]
        assert bool(from_compiler) is overlapping and _overlaps(ast) == from_compiler, (other, compiled)


def test_an_invalid_literal_is_refused_by_type_checking_exactly_as_in_a_compiled_table():
    """The proof compares constants as the compiler does (_distinct_values, unchanged): an invalid INTEGER literal "01"
    is not coerced, so it reads as distinct from 2 in a compiled table and in AST alike, and neither reports an overlap.
    The rule still cannot pass: validation refuses the literal itself (RUL_TYPE_MISMATCH)."""
    from app.engines import rules
    table = {"table_mode": "SINGLE_MATCH_VALIDATED",
             "columns": [{"column_id": "c", "fact": "n", "value_type": "INTEGER", "operator": "EQ"}],
             "rows": [{"row_id": "r1", "cells": {"c": "01"}, "source_mappings": ["s"]},
                      {"row_id": "r2", "cells": {"c": 2}, "source_mappings": ["s"]}]}
    compiled, issues = rules.compile_decision_table(table)
    authored = _single(_row("r1", _p("n", "EQ", "INTEGER", "01")), _row("r2", _p("n", "EQ", "INTEGER", 2)))
    for ast, own in ((compiled, issues), (authored, [])):
        rep = rules.validate(ast, FD, {})
        codes = {i["code"] for i in own + rep["issues"]}
        assert not rep["ok"] and "RUL_TYPE_MISMATCH" in codes and "RUL_DECISION_OVERLAP" not in codes, codes


def test_malformed_single_match_metadata_is_refused_deterministically_and_proves_nothing():
    """Malformed metadata keeps its schema error (single_match not a boolean, or on an ALL node) and the proof is not run
    on it; a child that is not a node proves nothing. The same input gives the same issues, in the same order."""
    from app.engines import rules
    cases = {
        "not_a_boolean": _table(_row("r1", _p("n", "EQ", "INTEGER", 1)), _row("r2", _eu()), single_match="true"),
        "on_an_all_node": {"node_type": "ALL", "node_id": "all", "single_match": True, "source_mappings": ["s"],
                           "children": [_p("n", "EQ", "INTEGER", 1), _eu()]},
        "child_not_a_node": {"node_type": "ANY", "node_id": "sm", "single_match": True, "source_mappings": ["s"],
                             "children": [_p("n", "EQ", "INTEGER", 1), "R2"]},
    }
    for name, ast in cases.items():
        first = rules.validate(copy.deepcopy(ast), FD, {})["issues"]
        assert first == rules.validate(copy.deepcopy(ast), FD, {})["issues"], name
        codes = {i["code"] for i in first}
        assert "RUL_SCHEMA_INVALID" in codes, (name, first)
        overlap = [i for i in first if i["code"] == "RUL_DECISION_OVERLAP"]
        if name == "child_not_a_node":
            assert [i["message"] for i in overlap] == [
                f"Rows {ast['children'][0]['node_id']} and child 1 are not provably exclusive."], first
        else:
            assert overlap == [], (name, first)


def test_logic_without_single_match_is_unaffected():
    """Guard: overlapping branches are ordinary ANY semantics without single_match, in a table (ANY_MATCH) or not."""
    from app.engines import rules
    rows = (_row("r1", _eu()), _row("r2", _p("n", "EQ", "INTEGER", 1)))
    for ast in (_table(*copy.deepcopy(rows)), {"node_type": "ANY", "node_id": "any", "source_mappings": ["s"],
                                               "children": [_eu(), _p("n", "EQ", "INTEGER", 1)]}):
        assert rules.validate(ast, FD, {})["ok"] and not _overlaps(ast)


def test_the_proof_is_deterministic_reads_only_and_names_no_values():
    """The same AST, with its keys in any order, gives the same issues; validation leaves the AST (and so its canonical
    hash) unchanged; an issue names the rows only, never the constants compared."""
    from app.engines import rules
    ast = UNPROVEN["third_row_overlaps_one"][0]()
    before = copy.deepcopy(ast)
    issues = rules.validate(ast, FD, {})["issues"]
    assert ast == before

    def reverse(n):
        if isinstance(n, dict):
            return {k: reverse(n[k]) for k in reversed(list(n))}
        return [reverse(x) for x in n] if isinstance(n, list) else n
    assert rules.validate(reverse(copy.deepcopy(ast)), FD, {})["issues"] == issues
    assert rules.ast_hash(rules.canonicalize(ast), {}) == rules.ast_hash(rules.canonicalize(before), {})
    overlap = _overlaps(ast)
    assert [i["message"] for i in overlap] == ["Rows r1 and r3 are not provably exclusive.",
                                               "Rows r2 and r3 are not provably exclusive."]
    assert all(set(i) == {"code", "severity", "node_id", "message"} for i in overlap)


def test_every_seeded_rule_still_validates(client):
    """Compatibility: the seeded releases (AI Act and DORA, AST and decision table) validate with no issue."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.engines import rules
    from app.models import ContentRelease, RuleVersion
    labels = ("CR-2026-AIA-001", "CR-2026-AIA-002", "CR-2026-DORA-001", "CR-2026-DORA-002")
    with AdminSession() as db:
        fdefs, sets = appl.load_fact_defs(db), appl.load_sets(db)
        for label in labels:
            cr = db.execute(select(ContentRelease).where(ContentRelease.label == label)).scalars().one()
            for ref in cr.manifest["rule_versions"]:
                rep = rules.validate(db.get(RuleVersion, ref["rule_version_id"]).canonical_ast, fdefs, sets)
                assert rep["ok"] and not [i for i in rep["issues"] if i["severity"] == "ERROR"], (label, rep["issues"])


def _single_draft(client, *, proven: bool) -> str:
    """AST mode, SINGLE_MATCH over two rows: (EU, turnover >= 50 000 000) and (turnover >= 100 000 000), which an EU
    entity with 200 000 000 meets both of; `proven` adds EU false to the second row, so the rows differ on EU. Every
    golden vector passes either way (vectors cannot show the overlap)."""
    t, p = secrets.token_hex(3), S["rv"]["provisions"][0]

    def eq_eu(rid, value):
        return {"node_type": "PREDICATE", "node_id": f"{t}_{rid}_eu", "operator": "EQ", "args": [
            {"node_type": "FACT_REF", "node_id": f"{t}_{rid}_euf", "fact": EU},
            {"node_type": "CONST", "node_id": f"{t}_{rid}_euc", "type": "BOOLEAN", "value": value}]}

    def turnover(rid, threshold):
        return {"node_type": "PREDICATE", "node_id": f"{t}_{rid}_t", "operator": "GTE", "args": [
            {"node_type": "FACT_REF", "node_id": f"{t}_{rid}_tf", "fact": TURN},
            {"node_type": "CONST", "node_id": f"{t}_{rid}_tc", "type": "DECIMAL", "value": threshold}]}
    r2 = [eq_eu("r2", False)] if proven else []
    ast = {"node_type": "ANY", "node_id": f"{t}_dt", "decision_table": True, "single_match": True,
           "source_mappings": [f"sm_{t}_dt"], "children": [
               {"node_type": "ALL", "node_id": f"row_{t}_r1", "row_id": "r1", "source_mappings": [f"sm_{t}_r1"],
                "children": [eq_eu("r1", True), turnover("r1", "50000000")]},
               {"node_type": "ALL", "node_id": f"row_{t}_r2", "row_id": "r2", "source_mappings": [f"sm_{t}_r2"],
                "children": [*r2, turnover("r2", "100000000")]}]}
    maps = [{"source_mapping_id": ref, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for ref in (f"sm_{t}_dt", f"sm_{t}_r1", f"sm_{t}_r2")]
    vec = lambda vid, cls, eu, turn, out: {"vector_id": vid, "vector_class": cls, "description": vid,  # noqa: E731
                                           "effective_at": "2026-07-01", "facts": {EU: eu, TURN: turn},
                                           "expected_outcome": out}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": ast,
        "golden_vectors": [vec("P", "POSITIVE", True, "60000000", "APPLIES"),
                           vec("N", "NEGATIVE", True, "1", "DOES_NOT_APPLY"),
                           vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "60000000", "UNCERTAIN")],
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps})
    assert d.status_code == 200, d.text
    return d.json()["draft_id"]


def test_validation_vectors_and_review_refuse_an_unproven_single_match_ast(client, world):
    """It passed validation and review with every vector passing. Now draft validation reports RUL_DECISION_OVERLAP on
    the first row; the vector run is refused before any vector runs (422, the validation report attached); review is
    refused with RUL_DECISION_OVERLAP and no audit, outbox or record-sequence write. A tenant's staff cannot reach
    content validation at all."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _single_draft(client, proven=False)
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    overlap = [i for i in rep["issues"] if i["code"] == "RUL_DECISION_OVERLAP"]
    assert not rep["ok"] and [i["message"] for i in overlap] == ["Rows r1 and r2 are not provably exclusive."], rep
    assert overlap[0]["node_id"].endswith("_r1") and overlap[0]["node_id"].startswith("row_")
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 422 and "RUL_DECISION_OVERLAP" in {i["code"] for i in r.json()["detail"]["validation"]["issues"]}
    before = _records()
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_OVERLAP", r.text
    assert _records() == before
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)
    assert client.post(f"/api/rules/drafts/{did}/validate", headers=H("actor-cco")).status_code == 403


def test_approval_shadow_and_publication_refuse_an_unproven_single_match_reviewed_before_the_check(client, world):
    """Drafts that reached review or VERIFIED before AST content was proven (set below the API here): peer approval,
    the shadow run and publication each refuse them (RUL §10, §15 fail closed), and nothing is written."""
    from app.db import AdminSession
    from app.models import RuleDraft
    in_review, verified = _single_draft(client, proven=False), _single_draft(client, proven=False)
    with AdminSession() as db:
        db.get(RuleDraft, in_review).status = "IN_REVIEW"
        v = db.get(RuleDraft, verified)
        v.status, v.peer_reviewer_id, v.legal_reviewer_id = "VERIFIED", PEER, LEGAL
        db.commit()
    before = db_fingerprint()
    r = client.post(f"/api/rules/drafts/{in_review}/peer-approve", headers=H(PEER))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_OVERLAP", r.text
    r = client.post(f"/api/rules/drafts/{verified}/shadow", headers=H(RELEASE))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_OVERLAP", r.text
    r = client.post(f"/api/rules/drafts/{verified}/publish", headers=H(RELEASE),
                    json={"label": f"rad-sm-{TAG}", "changelog": "x"})
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Validation failure blocks publication", r.text
    assert db_fingerprint() == before


def test_a_proven_single_match_ast_passes_every_gate_to_publication(client, world):
    """Guard: the same rule with its rows separated on EU is proven and goes through review, both approvals, the shadow
    run and publication."""
    did = _single_draft(client, proven=True)
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE), json={"label": f"rad-ok-{TAG}", "changelog": "x"})
    assert r.status_code == 200, r.text
