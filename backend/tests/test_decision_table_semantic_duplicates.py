"""Decision-table duplicate rows are detected by meaning, not by spelling.

Controlling text: ZA-RUL-001 §18 "RUL_DECISION_DUPLICATE_ROW: Semantically duplicate row detected" (an ERROR: "Blocks
review/release"); §11 stage 6 "Decision-table analysis: ... duplicate rows"; §21 "Decision tables: ... duplicate rows
detected"; §03 types and literals (DECIMAL "Exact decimal arithmetic", literal "Canonical decimal string; exponent
notation prohibited"; TIMESTAMP "Offset-aware canonical instant"; SET<T> a set of T; INTEGER "No implicit decimal/string
coercion"; STRING "case/normalization policy explicit in FactDefinition" and Text "canonical Unicode normalization defined
by RuleSchemaVersion", neither of which is defined); §15 / RUL-REQ-020 (publication fails closed on validation errors).

Two cells are one condition when both are valid literals of the column type and the evaluator compares them equal
(rules._literal_ok, rules._coerce); everything else is compared as written, as before. The compiled AST and its hash are
unchanged. Pure validation: identical on SQLite and PostgreSQL 17 (the module runs on both).

Unknown keys (RUL-REQ-001; ZA-RUL-001 §11 stage 1 "Schema parse: RuleDraft conforms to RuleSchemaVersion; unknown
node/operator/field rejected"; §07 decision-table fields). The compiler read only the keys it knew and ignored every other
one, so a misspelled key changed the rule without an error: a column {"operater": "GTE"} compiled as EQ (the column's
default operator), a row's {"negate": true} vanished, and a misspelled table_mode was dropped. Every key of the table, of
each column, of each row and of a set-reference cell is now one the RuleSchemaVersion defines, or the table is refused
with RUL_SCHEMA_INVALID before anything is compiled, so nothing downstream (validation, vectors, diff) sees a misread
table. The keys accepted are those the compiler reads plus the §07 fields that execute nothing (row_note,
mutual_exclusivity_assertion, and row_result, whose only defined value is MATCH); valid tables compile exactly as before.

Explicit columns (ZA-RUL-001 §07 input_columns: "Each column has explicit operator and expected type"; RUL-INV-10). A
column without an operator compiled as EQ and one without a value_type as ENUM, with no issue at all: an author who meant
"at least" and left the operator out got "exactly". Such a column is refused with RUL_SCHEMA_INVALID before compilation;
a column stating both compiles exactly as before, and a stated but invalid value is still reported by validation.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import func, select

from conftest import H, store_refused_draft
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"DTD-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
EU = "entity.established_in_eu"
TURN = f"dtd.{TAG.lower()}.turnover"  # a DECIMAL FactDefinition (ZA-APP-001 §04 data_type)
S: dict = {}


def _table(value_type: str, a, b, *, operator: str = "EQ", mode: str = "ANY_MATCH") -> dict:
    return {"table_mode": mode, "decision_table_id": "dt",
            "columns": [{"column_id": "c", "fact": "f", "value_type": value_type, "operator": operator}],
            "rows": [{"row_id": "r1", "cells": {"c": a}, "source_mappings": ["s"]},
                     {"row_id": "r2", "cells": {"c": b}, "source_mappings": ["s"]}]}


def _codes(table: dict) -> set:
    from app.engines import rules
    return {i["code"] for i in rules.compile_decision_table(table)[1]}


# ------------------------------------------------------------------------------------------------ the compiler
SAME = {  # two spellings of one value of the column type; both valid literals
    "decimal_trailing_zero": ("DECIMAL", "GTE", "50000000.0", "50000000.00"),
    "timestamp_same_instant_other_offset": ("TIMESTAMP", "GTE", "2027-01-01T00:00:00Z", "2027-01-01T01:00:00+01:00"),
    "set_same_members_other_order": ("SET<COUNTRY>", "INTERSECTS", ["DE", "FR"], ["FR", "DE"]),
}


@pytest.mark.parametrize("case", list(SAME))
def test_two_spellings_of_one_value_are_a_duplicate_row(case):
    """They were compared as text, so an ANY_MATCH table carrying both rows passed decision-table analysis."""
    value_type, op, a, b = SAME[case]
    assert "RUL_DECISION_DUPLICATE_ROW" in _codes(_table(value_type, a, b, operator=op))


@pytest.mark.parametrize("value_type, op, a, b", [
    ("DECIMAL", "GTE", "50000000.0", "50000000.01"),
    ("TIMESTAMP", "GTE", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00+01:00"),  # one hour apart
    ("SET<COUNTRY>", "INTERSECTS", ["DE", "FR"], ["DE"]),
    ("STRING", "EQ", "Credit", "credit"),  # no case policy is defined: compared as written, as the evaluator does
    ("INTEGER", "GTE", 1, 2),
], ids=["decimal", "timestamp", "set", "string-case", "integer"])
def test_different_values_stay_distinct_rows(value_type, op, a, b):
    """Guard (passes before and after): genuinely different values, and text the specification gives no equality
    policy for, are never merged."""
    assert "RUL_DECISION_DUPLICATE_ROW" not in _codes(_table(value_type, a, b, operator=op))


@pytest.mark.parametrize("value_type, valid, invalid", [
    ("INTEGER", 1, "01"), ("INTEGER", 1, 1.0), ("INTEGER", 1, True),
    ("DECIMAL", "1", "1E0"), ("TIMESTAMP", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00"),
], ids=["integer-text", "integer-float", "integer-bool", "decimal-exponent", "timestamp-no-offset"])
def test_an_invalid_literal_is_a_type_error_never_a_duplicate_of_an_equal_valid_value(value_type, valid, invalid):
    """Guard (passes before and after): no coercion. An invalid spelling is refused as a literal (RUL_TYPE_MISMATCH)
    and is not merged with the valid value it would coerce to."""
    from app.engines import rules
    ast, issues = rules.compile_decision_table(_table(value_type, valid, invalid, operator="GTE"))
    fd = {"f": {"data_type": value_type, "enum_domain": None, "status": "RELEASED"}}
    codes = {i["code"] for i in issues + rules.validate(ast, fd, {})["issues"]}
    assert "RUL_TYPE_MISMATCH" in codes and "RUL_DECISION_DUPLICATE_ROW" not in codes, codes


def test_compilation_and_its_hash_are_unchanged():
    """Guard: the compiled AST of a table with differently spelled cells is byte-for-byte what the compiler produced
    before this change (the canonical hash below was computed on the previous implementation); only analysis changed."""
    from app.engines import rules
    table = {"table_mode": "ANY_MATCH", "decision_table_id": "dt_guard", "source_mappings": ["sm_dt"],
             "columns": [{"column_id": "c_eu", "fact": "entity.established_in_eu", "value_type": "BOOLEAN",
                          "operator": "EQ"},
                         {"column_id": "c_t", "fact": "turnover", "value_type": "DECIMAL", "operator": "GTE"},
                         {"column_id": "c_at", "fact": "reported_at", "value_type": "TIMESTAMP", "operator": "GTE"}],
             "rows": [{"row_id": "r1", "cells": {"c_eu": True, "c_t": "1.0", "c_at": "ANY"}, "source_mappings": ["sm_r1"]},
                      {"row_id": "r2", "cells": {"c_eu": True, "c_t": "1.00", "c_at": "2027-01-01T01:00:00+01:00"},
                       "source_mappings": ["sm_r2"]},
                      {"row_id": "r3", "cells": {"c_eu": "ANY", "c_t": "2.5", "c_at": "2027-01-01T00:00:00Z"},
                       "source_mappings": ["sm_r3"]}]}
    ast, issues = rules.compile_decision_table(table)
    assert not issues
    assert rules.ast_hash(rules.canonicalize(ast), {}) == "04d1fcd9d25cd12b4a9087647d77f7a280de8a23470985a3dbd97243db57ebcd"


# ------------------------------------------------------------------------------------------------ the API gates
@pytest.fixture(scope="module")
def world(client):
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, ObligationDefinition
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Duplicate Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(FactDefinition(key=TURN, label="Annual turnover", data_type="DECIMAL", subject_type="LEGAL_ENTITY",
                              sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Duplicate Act",
        "locator": f"OJ L {TAG}/dtd", "instrument_identifier": INSTR, "raw_text": "Large institutions shall report."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"DTD-{TAG}-REQ",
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
        o = ObligationDefinition(key=f"DTD_{TAG}", title="Duplicate obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    return True


def _draft(client) -> str:
    """ANY_MATCH: established in the EU with turnover at least 50 000 000, written twice ("50000000.0" / ".00")."""
    t, p = secrets.token_hex(3), S["rv"]["provisions"][0]
    table = {"table_mode": "ANY_MATCH", "decision_table_id": f"dt_{t}", "source_mappings": [f"sm_{t}_dt"],
             "columns": [{"column_id": "c_eu", "fact": EU, "value_type": "BOOLEAN", "operator": "EQ"},
                         {"column_id": "c_t", "fact": TURN, "value_type": "DECIMAL", "operator": "GTE"}],
             "rows": [{"row_id": rid, "cells": {"c_eu": True, "c_t": v}, "source_mappings": [f"sm_{t}_{rid}"]}
                      for rid, v in (("r1", "50000000.0"), ("r2", "50000000.00"))]}
    maps = [{"source_mapping_id": ref, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for ref in (f"sm_{t}_dt", f"sm_{t}_r1", f"sm_{t}_r2")]
    vec = lambda vid, cls, eu, out: {"vector_id": vid, "vector_class": cls, "description": vid,  # noqa: E731
                                     "effective_at": "2026-07-01", "facts": {EU: eu, TURN: "60000000"},
                                     "expected_outcome": out}
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "DECISION_TABLE", "decision_table": table,
        "golden_vectors": [vec("P", "POSITIVE", True, "APPLIES"), vec("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                           vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")],
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps})
    assert d.status_code == 200, d.text
    return d.json()["draft_id"]


def _records() -> tuple:
    """The audit trail, the outbox and the record sequence: what a refusal must not write."""
    from app.db import AdminSession
    from app.models import AuditEvent, OutboxEvent, RecordSequence
    with AdminSession() as db:
        return (db.execute(select(func.count()).select_from(AuditEvent)).scalar_one(),
                db.execute(select(func.count()).select_from(OutboxEvent)).scalar_one(),
                [r.current_seq for r in db.execute(select(RecordSequence)).scalars()])


def test_review_refuses_a_semantically_duplicate_row_before_any_vector_runs(client, world):
    """The draft passed review (every vector passes: the rows are one condition written twice). It is refused at
    static validation with RUL_DECISION_DUPLICATE_ROW, before golden execution, with no audit, outbox or sequence write."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did = _draft(client)
    before = _records()
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_DECISION_DUPLICATE_ROW", r.text
    assert _records() == before
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)


def test_shadow_and_publication_refuse_a_draft_verified_before_the_check(client, world):
    """A draft that reached VERIFIED while duplicate rows were compared as text (below the API here) is refused by the
    shadow run and by publication (RUL §15 fail closed), and neither writes anything."""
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
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE), json={"label": f"dtd-{TAG}", "changelog": "x"})
    assert r.status_code == 409 and r.json()["detail"]["message"] == "Validation failure blocks publication", r.text
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------ unknown keys
FDK = {"n": {"data_type": "INTEGER", "enum_domain": None, "status": "RELEASED"},
       "e": {"data_type": "ENUM", "enum_domain": ["A", "B"], "status": "RELEASED"},
       "b": {"data_type": "BOOLEAN", "enum_domain": None, "status": "RELEASED"},
       "d": {"data_type": "DATE", "enum_domain": None, "status": "RELEASED"},
       "s": {"data_type": "SET<COUNTRY>", "enum_domain": None, "status": "RELEASED"}}


def _keyed() -> dict:
    """A valid SINGLE_MATCH_VALIDATED table using every accepted key: column c_n states GTE / INTEGER, column c_e states
    EQ / ENUM (every column states both, ZA-RUL-001 §07; see the explicit-column tests below) and separates the rows;
    row r1 carries the §07 non-executable fields."""
    return {"decision_table_id": "dt_k", "table_mode": "SINGLE_MATCH_VALIDATED", "source_mappings": ["sm_k"],
            "mutual_exclusivity_assertion": "Rows differ on the entity kind (A / B).",
            "columns": [{"column_id": "c_n", "fact": "n", "operator": "GTE", "value_type": "INTEGER"},
                        {"column_id": "c_e", "fact": "e", "operator": "EQ", "value_type": "ENUM"}],
            "rows": [{"row_id": "r1", "cells": {"c_n": 10, "c_e": "A"}, "source_mappings": ["sm_r1"],
                      "row_note": "Large kind-A entities.", "row_result": "MATCH"},
                     {"row_id": "r2", "cells": {"c_n": "ANY", "c_e": "B"}, "source_mappings": ["sm_r2"]}]}


def _compile(table: dict) -> tuple:
    from app.engines import rules
    return rules.compile_decision_table(table)


def _schema_refusal(table: dict) -> list[dict]:
    """The table is refused before compilation: no AST, and every issue is RUL_SCHEMA_INVALID."""
    ast, issues = _compile(table)
    assert ast is None and issues and {i["code"] for i in issues} == {"RUL_SCHEMA_INVALID"}, (ast, issues)
    return issues


def test_every_accepted_key_compiles_and_the_non_executable_ones_change_nothing():
    """Positive: the table compiles with no issue and validates; each column compiles with the operator and type it states;
    the §07 fields that execute nothing (mutual_exclusivity_assertion, row_note, row_result MATCH) leave the compiled AST
    exactly as it is without them."""
    from app.engines import rules
    ast, issues = _compile(_keyed())
    assert issues == [] and ast["node_id"] == "dt_k" and ast["single_match"] is True
    assert ast["source_mappings"] == ["sm_k"] and [r["source_mappings"] for r in ast["children"]] == [["sm_r1"], ["sm_r2"]]
    preds = {p["node_id"]: p for r in ast["children"] for p in r["children"]}
    assert (preds["row_r1_c_n"]["operator"], preds["row_r1_c_n"]["args"][1]["type"]) == ("GTE", "INTEGER")
    assert (preds["row_r1_c_e"]["operator"], preds["row_r1_c_e"]["args"][1]["type"]) == ("EQ", "ENUM")  # as stated
    assert rules.validate(ast, FDK, {})["ok"]
    bare = _keyed()
    del bare["mutual_exclusivity_assertion"], bare["rows"][0]["row_note"], bare["rows"][0]["row_result"]
    assert _compile(bare) == (ast, [])


def test_an_unknown_table_key_is_refused():
    t = _keyed()
    t["hit_policy"] = "FIRST"
    issues = _schema_refusal(t)
    assert len(issues) == 1 and "'hit_policy'" in issues[0]["message"] and issues[0]["message"].startswith("Decision table")


def test_an_unknown_column_key_is_refused():
    t = _keyed()
    t["columns"][1]["label"] = "Entity kind"
    issues = _schema_refusal(t)
    assert len(issues) == 1 and "column c_e" in issues[0]["message"] and "'label'" in issues[0]["message"]


def test_an_unknown_row_key_is_refused():
    """A row's {"negate": true} used to vanish: the row still matched exactly as if it were not there."""
    t = _keyed()
    t["rows"][1]["negate"] = True
    issues = _schema_refusal(t)
    assert len(issues) == 1 and issues[0]["node_id"] == "row_r2" and "'negate'" in issues[0]["message"]


def test_a_misspelled_operator_key_is_refused_not_compiled_as_equality():
    """{"operater": "GTE"} compiled, with no issue at all, as EQ (the default for a column without an operator): a rule
    meant as "at least 10" applied only to exactly 10. It is refused, as an unknown key and as a column with no explicit
    operator (ZA-RUL-001 §07); spelled right, it compiles as GTE."""
    t = _keyed()
    t["columns"][0] = {"column_id": "c_n", "fact": "n", "operater": "GTE", "value_type": "INTEGER"}
    issues = _schema_refusal(t)
    assert len(issues) == 2 and all("column c_n" in i["message"] for i in issues)
    assert "'operater'" in issues[0]["message"] and "no explicit operator" in issues[1]["message"]
    t["columns"][0] = {"column_id": "c_n", "fact": "n", "operator": "GTE", "value_type": "INTEGER"}
    ast, issues = _compile(t)
    assert issues == [] and ast["children"][0]["children"][0]["operator"] == "GTE"


def test_a_set_reference_cell_carries_only_its_set_version_and_row_result_is_match_only():
    """A set-reference cell is {"set_version_id": ...} (as the seeded table writes it); a key beside it used to be dropped.
    row_result: §07 "For applicability table: MATCH only", so any other result is refused rather than ignored."""
    ok = {"table_mode": "ANY_MATCH", "columns": [{"column_id": "c", "fact": "e", "operator": "IN", "value_type": "ENUM"}],
          "rows": [{"row_id": "r1", "cells": {"c": {"set_version_id": "sv@1"}}, "source_mappings": ["s"]}]}
    ast, issues = _compile(ok)
    assert issues == [] and ast["children"][0]["children"][0]["args"][1] == {
        "node_type": "SET_REF", "node_id": "row_r1_c_set", "set_version_id": "sv@1"}
    ok["rows"][0]["cells"]["c"]["negate"] = True
    issues = _schema_refusal(ok)
    assert len(issues) == 1 and issues[0]["node_id"] == "row_r1" and "'negate'" in issues[0]["message"]
    t = _keyed()
    t["rows"][0]["row_result"] = "NO_MATCH"
    issues = _schema_refusal(t)
    assert len(issues) == 1 and issues[0]["node_id"] == "row_r1" and "row_result" in issues[0]["message"]


def test_several_unknown_keys_are_all_reported_in_a_fixed_order():
    """Every unknown key is reported, one issue each: the table's keys in sorted order, then each column and each row in
    table order (a row's cells after its own keys). The order of keys in the submitted objects changes nothing."""
    t = _keyed()
    t.update({"zeta": 1, "alpha": 2})
    t["columns"][0]["operater"] = "GTE"
    t["rows"][0].update({"weight": 2, "negate": True})
    t["rows"][1]["cells"]["c_e"] = {"set_version_id": "sv@1", "except": ["B"]}
    issues = _schema_refusal(t)
    keys = [i["message"].split("'")[1] for i in issues]
    assert keys == ["alpha", "zeta", "operater", "negate", "weight", "except"], keys
    shuffled = {k: t[k] for k in reversed(list(t))}
    shuffled["rows"] = [{k: r[k] for k in reversed(list(r))} for r in t["rows"]]
    assert _schema_refusal(shuffled) == issues and _schema_refusal(t) == issues


TABLE_OPERATORS = {  # every OperatorSetVersion 1.0 operator, with a column it can take
    "EQ": ("b", "BOOLEAN", True), "NEQ": ("b", "BOOLEAN", False),
    "LT": ("n", "INTEGER", 10), "LTE": ("n", "INTEGER", 10), "GT": ("n", "INTEGER", 10), "GTE": ("n", "INTEGER", 10),
    "DATE_ON_OR_AFTER": ("d", "DATE", "2027-01-01"), "DATE_BEFORE": ("d", "DATE", "2027-01-01"),
    "IN": ("e", "SET<ENUM>", ["A"]), "NOT_IN": ("e", "SET<ENUM>", ["A"]),
    "INTERSECTS": ("s", "SET<COUNTRY>", ["DE"]), "CONTAINS_ALL": ("s", "SET<COUNTRY>", ["DE"]),
    "SET_SIZE_GTE": ("s", "INTEGER", 2),
    "BETWEEN_INCL": ("n", "INTEGER", 10), "EXISTS": ("b", "BOOLEAN", True), "IS_UNKNOWN": ("b", "BOOLEAN", True)}
NOT_TWO_ARGUMENT = {"BETWEEN_INCL", "EXISTS", "IS_UNKNOWN"}  # a table cell is always (fact, value): refused by validate


@pytest.mark.parametrize("op", list(TABLE_OPERATORS))
def test_every_operator_compiles_and_validates_as_before(op):
    """Each operator compiles into its own predicate with no compiler issue. The two-argument ones validate cleanly; the
    other three are refused by validate's arity check (RUL_SCHEMA_INVALID), exactly as before this change."""
    from app.engines import rules
    from app.engines.rules import SIGNATURES
    assert set(TABLE_OPERATORS) == set(SIGNATURES)  # the whole OperatorSetVersion
    fact, value_type, value = TABLE_OPERATORS[op]
    ast, issues = _compile({"table_mode": "ANY_MATCH", "decision_table_id": "dt", "source_mappings": ["sm"],
                            "columns": [{"column_id": "c", "fact": fact, "operator": op, "value_type": value_type}],
                            "rows": [{"row_id": "r1", "cells": {"c": value}, "source_mappings": ["sm_r1"]}]})
    assert issues == [] and ast["children"][0]["children"][0]["operator"] == op
    errors = {i["code"] for i in rules.validate(ast, FDK, {})["issues"] if i["severity"] == "ERROR"}
    assert errors == ({"RUL_SCHEMA_INVALID"} if op in NOT_TWO_ARGUMENT else set()), errors


def test_the_frontend_skeleton_is_accepted():
    """frontend/app/rules/[id]/page.tsx starts a decision-table draft from {table_mode, columns, rows}: no key problem
    (the empty table is still reported by validate, as before)."""
    from app.engines import rules
    skeleton = {"table_mode": "ANY_MATCH", "columns": [], "rows": []}
    assert rules.decision_table_shape_problems(skeleton) == []
    ast, issues = _compile(skeleton)
    assert ast is not None and issues == []


def test_every_released_decision_table_still_compiles_to_its_released_ast(client):
    """Every published decision-table rule version (the seeded DORA scope table among them) still compiles from its draft
    with no issue into the canonical AST it was released with; the seeded one still validates and passes its vectors."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.engines import rules
    from app.models import RuleDraft, RuleVersion
    with AdminSession() as db:
        pairs = db.execute(select(RuleVersion, RuleDraft).join(RuleDraft, RuleDraft.draft_id == RuleVersion.draft_id)
                           .where(RuleDraft.authoring_mode == "DECISION_TABLE")).all()
        fdefs, sets = appl.load_fact_defs(db), appl.load_sets(db)
    assert any(d.decision_table.get("decision_table_id") == "dt_dora_scope" for _, d in pairs)
    for rv, d in pairs:
        ast, issues = rules.compile_decision_table(d.decision_table)
        assert issues == [], (rv.rule_version_id, issues)
        assert rules.canonical_bytes(rules.canonicalize(ast)) == rules.canonical_bytes(rv.canonical_ast), rv.rule_version_id
        if d.decision_table.get("decision_table_id") == "dt_dora_scope":
            assert rules.validate(ast, fdefs, sets)["ok"]
            assert rules.run_golden_vectors(ast, d.golden_vectors, fdefs, sets)["all_passed"]


def _keyed_draft(client, turnover: dict | None = None, *, refused: bool = False) -> tuple[str, dict]:
    """A valid SINGLE_MATCH_VALIDATED draft over the world's facts (EU, turnover >= 50 000 000), every accepted key used;
    `turnover` replaces the turnover column. Returns (draft_id, the table as submitted). `refused`: the API refuses to
    save it, so it is stored as one saved before that (store_refused_draft)."""
    t, p = secrets.token_hex(3), S["rv"]["provisions"][0]
    turnover = turnover or {"column_id": "c_t", "fact": TURN, "operator": "GTE", "value_type": "DECIMAL"}
    table = {"decision_table_id": f"dt_{t}", "table_mode": "SINGLE_MATCH_VALIDATED", "source_mappings": [f"sm_{t}_dt"],
             "mutual_exclusivity_assertion": "Rows differ on establishment in the EU.",
             "columns": [{"column_id": "c_eu", "fact": EU, "value_type": "BOOLEAN", "operator": "EQ"}, turnover],
             "rows": [{"row_id": "r1", "cells": {"c_eu": True, "c_t": "50000000"}, "source_mappings": [f"sm_{t}_r1"],
                       "row_note": "EU entities at the threshold.", "row_result": "MATCH"},
                      {"row_id": "r2", "cells": {"c_eu": False, "c_t": "100000000"}, "source_mappings": [f"sm_{t}_r2"]}]}
    maps = [{"source_mapping_id": ref, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for ref in (f"sm_{t}_dt", f"sm_{t}_r1", f"sm_{t}_r2")]
    vec = lambda vid, cls, eu, out: {"vector_id": vid, "vector_class": cls, "description": vid,  # noqa: E731
                                     "effective_at": "2026-07-01", "facts": {EU: eu, TURN: "60000000"},
                                     "expected_outcome": out}
    body = {
        "obligation_definition_id": S["odef"], "authoring_mode": "DECISION_TABLE", "decision_table": table,
        "golden_vectors": [vec("P", "POSITIVE", True, "APPLIES"), vec("N", "NEGATIVE", False, "DOES_NOT_APPLY"),
                           vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, "UNCERTAIN")],
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps}
    if refused:
        return store_refused_draft(client, body, AUTHOR), table
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert d.status_code == 200, d.text
    return d.json()["draft_id"], table


def test_a_stored_draft_saved_back_unchanged_stays_valid(client, world):
    """The workbench (frontend/app/rules/workbench/page.tsx) saves a vector by PUTting the stored decision_table back as
    it is. A draft using every accepted key validates, is saved back unchanged, and validates to the same AST."""
    did, table = _keyed_draft(client)
    first = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert first["ok"], first["issues"]
    d = client.get(f"/api/rules/drafts/{did}", headers=H(AUTHOR)).json()
    assert d["decision_table"] == table
    r = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json={
        "obligation_definition_id": d["obligation_definition_id"], "authoring_mode": d["authoring_mode"],
        "ast": d.get("ast"), "decision_table": d["decision_table"], "source_mappings": d["source_mappings"],
        "golden_vectors": d["golden_vectors"], "valid_from": d["valid_from"], "valid_to": d.get("valid_to"),
        "change_class": d["change_class"]})
    assert r.status_code == 200, r.text
    again = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert again["ok"] and again["compiled_ast"] == first["compiled_ast"]


def test_the_api_refuses_a_misspelled_operator_with_rul_schema_invalid(client, world):
    """Through the drafts API: the draft is not saved (422); stored before that, validation reports RUL_SCHEMA_INVALID naming the key (and no compiled AST), the vector run
    is refused (422 RUL_SCHEMA_INVALID), and review is refused (409 RUL_SCHEMA_INVALID) before any vector runs."""
    from app.db import AdminSession
    from app.models import RuleDraft
    did, _ = _keyed_draft(client, {"column_id": "c_t", "fact": TURN, "operater": "GTE", "value_type": "DECIMAL"},
                          refused=True)
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert rep["ok"] is False and "compiled_ast" not in rep
    assert [i["code"] for i in rep["issues"]] == ["RUL_SCHEMA_INVALID"] * 2 and "'operater'" in rep["issues"][0]["message"]
    assert "no explicit operator" in rep["issues"][1]["message"]
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 422 and r.json()["detail"]["error"] == "RUL_SCHEMA_INVALID", r.text
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_SCHEMA_INVALID", r.text
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)


# ------------------------------------------------------------------- §07 explicit operator and expected type
def test_a_column_without_an_operator_is_refused_not_compiled_as_equality():
    """The author meant "at least 10" and left the operator out: it compiled, with no issue, as EQ ("exactly 10"). It is
    refused now (one issue naming the column and the key); stating GTE compiles as GTE."""
    t = _keyed()
    t["columns"][0] = {"column_id": "c_n", "fact": "n", "value_type": "INTEGER"}
    issues = _schema_refusal(t)
    assert len(issues) == 1 and "column c_n has no explicit operator" in issues[0]["message"]
    assert "node_id" not in issues[0] or issues[0]["node_id"] is None
    t["columns"][0]["operator"] = "GTE"
    ast, issues = _compile(t)
    assert issues == [] and ast["children"][0]["children"][0]["operator"] == "GTE"


def test_a_column_without_a_value_type_is_refused_not_compiled_as_enum():
    """A column without its expected type compiled its literals as ENUM. It is refused; stating INTEGER compiles the
    literal as INTEGER."""
    t = _keyed()
    t["columns"][0] = {"column_id": "c_n", "fact": "n", "operator": "GTE"}
    issues = _schema_refusal(t)
    assert len(issues) == 1 and "column c_n has no explicit value_type" in issues[0]["message"]
    t["columns"][0]["value_type"] = "INTEGER"
    ast, issues = _compile(t)
    assert issues == [] and ast["children"][0]["children"][0]["args"][1]["type"] == "INTEGER"


def test_every_missing_operator_and_type_is_reported_in_a_fixed_order():
    """Every missing key is one issue: columns in table order, operator before value_type, after any unknown key (the
    order _unknown_key_problems gives), whatever the order the keys were written in."""
    t = _keyed()
    t["columns"] = [{"column_id": "c_n", "fact": "n"}, {"fact": "e", "operator": "EQ", "column_id": "c_e"}]
    t["columns"][0]["label"] = "Size"
    issues = _schema_refusal(t)
    assert [i["message"].split(";")[0] for i in issues] == [
        "Decision-table column c_n has unknown key 'label'", "Decision-table column c_n has no explicit operator",
        "Decision-table column c_n has no explicit value_type", "Decision-table column c_e has no explicit value_type"]


def test_a_stated_but_invalid_operator_or_type_is_still_reported_by_validation():
    """The new check is about keys that are absent. A stated value compiles as written and is judged where it always was:
    an unknown operator by validation (RUL_UNKNOWN_OPERATOR), an unknown type by type checking (RUL_TYPE_MISMATCH)."""
    from app.engines import rules
    for key, value, code in (("operator", "BOGUS", "RUL_UNKNOWN_OPERATOR"), ("value_type", "WIDGET", "RUL_TYPE_MISMATCH")):
        t = _keyed()
        t["columns"][0][key] = value
        ast, issues = _compile(t)
        assert ast is not None and issues == [], (key, issues)
        assert code in {i["code"] for i in rules.validate(ast, FDK, {})["issues"]}, key


def test_the_seeded_decision_table_states_every_operator_and_type(client):
    """The seeded DORA scope table (app/seed.py) states the operator and the expected type of every column, compiles with
    no issue, and compiles to the canonical AST its rule version was released with: the type made explicit there (ENUM,
    the fact's own data type and the former default) changed nothing."""
    from app.db import AdminSession
    from app.engines import rules
    from app.models import FactDefinition, RuleDraft, RuleVersion
    with AdminSession() as db:
        data_type = {f.key: f.data_type for f in db.execute(select(FactDefinition)).scalars()}
        drafts = [d for d in db.execute(select(RuleDraft).where(RuleDraft.authoring_mode == "DECISION_TABLE")).scalars()
                  if (d.decision_table or {}).get("decision_table_id") == "dt_dora_scope"]
        assert drafts, "the seeded DORA decision table is missing"
        for d in drafts:
            assert all("operator" in c and "value_type" in c for c in d.decision_table["columns"]), d.decision_table
            # Each stated type is its fact's own data type (a set-reference column's type never reaches the AST, so
            # only this pins the value the seed states).
            assert {c["column_id"]: c["value_type"] for c in d.decision_table["columns"]} == {
                c["column_id"]: data_type[c["fact"]] for c in d.decision_table["columns"]}
            ast, issues = rules.compile_decision_table(d.decision_table)
            assert issues == [], issues
            released = db.execute(select(RuleVersion).where(RuleVersion.draft_id == d.draft_id)).scalars().all()
            assert released and all(rv.canonical_ast == rules.canonicalize(ast) for rv in released)


@pytest.mark.parametrize("missing", ["operator", "value_type"])
def test_the_api_refuses_a_column_without_an_operator_or_type_with_rul_schema_invalid(client, world, missing):
    """Through the drafts API: validation reports one RUL_SCHEMA_INVALID naming the column and the key (no compiled AST),
    the vector run is refused (422) and review is refused (409) before any vector runs; the same draft with the column
    complete validates."""
    from app.db import AdminSession
    from app.models import RuleDraft
    column = {"column_id": "c_t", "fact": TURN, "operator": "GTE", "value_type": "DECIMAL"}
    del column[missing]
    did, _ = _keyed_draft(client, column)
    rep = client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR)).json()
    assert rep["ok"] is False and "compiled_ast" not in rep
    assert [i["code"] for i in rep["issues"]] == ["RUL_SCHEMA_INVALID"]
    assert f"column c_t has no explicit {missing}" in rep["issues"][0]["message"]
    r = client.post(f"/api/rules/drafts/{did}/test", headers=H(AUTHOR))
    assert r.status_code == 422 and r.json()["detail"]["error"] == "RUL_SCHEMA_INVALID", r.text
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "RUL_SCHEMA_INVALID", r.text
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)
    complete, _ = _keyed_draft(client)
    assert client.post(f"/api/rules/drafts/{complete}/validate", headers=H(AUTHOR)).json()["ok"] is True
