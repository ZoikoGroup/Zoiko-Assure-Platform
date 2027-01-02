"""AST node identity findings of static validation (app/engines/rules.py validate; POST /rules/drafts/{id}/validate).

Tests only: this module pins behaviour that already exists, as authorised by the project head for this task (a task
authorisation, not an approval of ZA-RUL-001, which remains "Proposed for G1 rule-language lock"). No application code
was changed.

The behaviour pinned (engines/rules.py, validate's node walk):
  * a node whose node_id is absent, None or "" is reported RUL_SCHEMA_INVALID, severity ERROR, node_id null,
    "Every node requires node_id.";
  * a node whose node_id is a truthy non-string is reported RUL_SCHEMA_INVALID, severity ERROR, node_id null,
    "node_id must be a string, not <repr>." and is never raised, even when the value is unhashable;
  * a falsy non-string node_id (0, False, [], {}) is reported RUL_SCHEMA_INVALID, severity ERROR, node_id null (the
    message is not pinned here);
  * a string node_id already used elsewhere in the AST is reported once per further occurrence, RUL_SCHEMA_INVALID,
    severity ERROR, node_id = that ID, "Duplicate node_id <id>."; the first occurrence is not reported. This includes
    the compiled AST of a decision table whose row and column IDs concatenate to the same node ID;
  * these findings are ERRORs, so validation is not ok; POST /validate answers 200 with the finding in its report,
    stores the report and moves the draft to VALIDATION_FAILED, gives no canonical hash, and a later valid revision
    validates ok again.
Not pinned (no decision exists): case sensitivity, whitespace-only IDs, allowed characters or length.
"""
from __future__ import annotations

import copy
import secrets

import pytest
from sqlalchemy import select

from conftest import H, store_refused_draft

TAG = secrets.token_hex(3).upper()
INSTR = f"NID-{TAG}-REG"
AUTHOR, LEGAL = "actor-content-analyst", "actor-content-legal"
FD = {"a": {"data_type": "BOOLEAN", "enum_domain": None, "status": "RELEASED"},
      "b": {"data_type": "BOOLEAN", "enum_domain": None, "status": "RELEASED"}}
MISSING = "Every node requires node_id."
S: dict = {}


# ------------------------------------------------------------------------------------------------- engine helpers
def _pred(nid, f_id, c_id, fact="a", value=True) -> dict:
    return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
            "args": [{"node_type": "FACT_REF", "node_id": f_id, "fact": fact},
                     {"node_type": "CONST", "node_id": c_id, "type": "BOOLEAN", "value": value}]}


def _rule() -> dict:
    """A valid rule with unique string node IDs: root r, predicates p1 and p2, each with a FACT_REF and a CONST."""
    return {"node_type": "ANY", "node_id": "r", "source_mappings": ["sm_r"], "children": [
        _pred("p1", "p1_f", "p1_c", "a", True), _pred("p2", "p2_f", "p2_c", "b", False)]}


def _validate(ast: dict) -> dict:
    from app.engines import rules
    return rules.validate(ast, FD, {})


def _identity(rep: dict) -> list[dict]:
    """The node-identity findings of a validation report, in report order."""
    return [i for i in rep["issues"] if i["code"] == "RUL_SCHEMA_INVALID" and (
        i["message"] == MISSING or i["message"].startswith(("node_id must be a string", "Duplicate node_id ")))]


POSITIONS = {  # where in _rule() the node ID is changed
    "root": lambda a: a,
    "predicate": lambda a: a["children"][0],
    "fact_ref": lambda a: a["children"][0]["args"][0],
    "const": lambda a: a["children"][1]["args"][1],
}


# ------------------------------------------------------------------------------------------------- engine: control
def test_a_rule_with_unique_string_node_ids_has_no_identity_finding():
    rep = _validate(_rule())
    assert _identity(rep) == []
    assert rep["ok"] is True


# ------------------------------------------------------------------------------------------------- engine: missing
@pytest.mark.parametrize("position", list(POSITIONS))
@pytest.mark.parametrize("form", ["absent", "None", "empty string"])
def test_a_missing_node_id_is_reported_once_as_a_schema_error(position, form):
    ast = _rule()
    node = POSITIONS[position](ast)
    if form == "absent":
        del node["node_id"]
    else:
        node["node_id"] = {"None": None, "empty string": ""}[form]
    rep = _validate(ast)
    assert _identity(rep) == [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "node_id": None, "message": MISSING}]
    assert rep["ok"] is False


# --------------------------------------------------------------------------------------------- engine: not a string
@pytest.mark.parametrize("value", [7, 1.5, True, ["p1"], {"id": "p1"}],
                         ids=["int", "float", "bool true", "list (unhashable)", "object (unhashable)"])
def test_a_non_string_node_id_is_reported_never_raised(value):
    ast = _rule()
    ast["children"][0]["node_id"] = value
    rep = _validate(ast)  # never raises, even for an unhashable value
    assert _identity(rep) == [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "node_id": None,
                               "field": "node_id", "message": f"node_id must be a string, not {value!r}."}]
    assert rep["ok"] is False


@pytest.mark.parametrize("value", [0, False, [], {}], ids=["zero", "bool false", "empty list", "empty object"])
def test_a_falsy_non_string_node_id_is_still_a_schema_error(value):
    ast = _rule()
    ast["children"][0]["node_id"] = value
    rep = _validate(ast)
    found = _identity(rep)
    assert [(i["code"], i["severity"], i["node_id"]) for i in found] == [("RUL_SCHEMA_INVALID", "ERROR", None)]
    assert rep["ok"] is False


# ------------------------------------------------------------------------------------------------ engine: duplicates
def _dup(nid: str) -> dict:
    return {"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "node_id": nid, "message": f"Duplicate node_id {nid}."}


@pytest.mark.parametrize("where", ["sibling predicates", "parent and child", "fact_ref and const of one predicate",
                                   "nodes in different branches"])
def test_a_repeated_node_id_is_reported_once_with_that_id(where):
    ast = _rule()
    if where == "sibling predicates":
        ast["children"][1]["node_id"] = "p1"
    elif where == "parent and child":
        ast["children"][0]["node_id"] = "r"
    elif where == "fact_ref and const of one predicate":
        ast["children"][0]["args"][1]["node_id"] = "p1_f"
    else:
        ast["children"][1]["args"][0]["node_id"] = "p1_c"
    repeated = {"sibling predicates": "p1", "parent and child": "r", "fact_ref and const of one predicate": "p1_f",
                "nodes in different branches": "p1_c"}[where]
    rep = _validate(ast)
    assert _identity(rep) == [_dup(repeated)]
    assert rep["ok"] is False


def test_each_further_occurrence_is_reported_and_the_first_is_not():
    ast = _rule()
    ast["children"][0]["args"][1]["node_id"] = "p1_f"   # second use of p1_f
    ast["children"][1]["args"][0]["node_id"] = "p1_f"   # third use of p1_f
    ast["children"][1]["node_id"] = "r"                  # second use of r
    found = _identity(_validate(ast))
    assert sorted((i["node_id"], i["message"]) for i in found) == sorted(
        [("p1_f", "Duplicate node_id p1_f."), ("p1_f", "Duplicate node_id p1_f."), ("r", "Duplicate node_id r.")])


def test_a_compiled_decision_table_whose_ids_collide_is_reported_as_duplicates():
    """Row "A_b" with column "c" and row "A" with column "b_c" both compile to node IDs row_A_b_c*: the compiler accepts
    the table and static validation reports each repeated compiled ID."""
    from app.engines import rules
    cols = ["c", "b_c"]
    table = {"decision_table_id": "dt", "table_mode": "ANY_MATCH", "source_mappings": ["sm"],
             "columns": [{"column_id": c, "fact": "a", "operator": "EQ", "value_type": "BOOLEAN"} for c in cols],
             "rows": [{"row_id": "A_b", "cells": {"c": True, "b_c": True}, "source_mappings": ["sm"]},
                      {"row_id": "A", "cells": {"c": False, "b_c": True}, "source_mappings": ["sm"]}]}
    ast, compile_issues = rules.compile_decision_table(table)
    assert ast is not None and compile_issues == []
    found = _identity(rules.validate(ast, FD, {}))
    assert sorted(i["node_id"] for i in found) == ["row_A_b_c", "row_A_b_c_fact", "row_A_b_c_val"]
    assert all(i == _dup(i["node_id"]) for i in found)


# ----------------------------------------------------------------------------------------------- API: POST /validate
def _api_pred(nid: str, fact: str, typ: str, value) -> dict:
    return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
            "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                     {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}]}


def _body() -> dict:
    """A draft that validates cleanly: two predicates on seeded facts, every node's mapping recorded."""
    t, p = f"n{secrets.token_hex(3)}", S["rv"]["provisions"][0]
    ast = {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        _api_pred(f"{t}_1", "entity.established_in_eu", "BOOLEAN", True),
        _api_pred(f"{t}_2", "entity.financial_entity_type", "ENUM", "CREDIT_INSTITUTION")]}
    maps = [{"source_mapping_id": sid, "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for sid in (f"sm_{t}_root", f"sm_{t}_1", f"sm_{t}_2")]
    return {"obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": ast, "golden_vectors": [],
            "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps, "_t": t}


def _draft(client, body: dict) -> str:
    payload = {k: v for k, v in body.items() if k != "_t"}
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=payload)
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _validate_api(client, did: str):
    return client.post(f"/api/rules/drafts/{did}/validate", headers=H(AUTHOR))


def _row(did: str):
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        db.expunge(d)
        return d


@pytest.fixture(scope="module")
def world(client):
    """A verified requirement and an obligation definition the drafts are written for."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Node identity instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Node Identity Act",
        "locator": f"OJ L {TAG}/nid", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"NID-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    S["rv"] = r.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"NID_{TAG}_ODEF", title="Node identity definition", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.flush()
        S["odef"] = o.obligation_definition_id
        db.commit()
    return True


def test_the_control_draft_validates_ok(client, world):
    did = _draft(client, _body())
    r = _validate_api(client, did)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert (rep["ok"], _identity(rep), rep["error_count"]) == (True, [], 0)
    assert rep["canonical_ast_hash"] is not None and _row(did).status == "DRAFT"


@pytest.mark.parametrize("defect", ["duplicate", "missing", "not a string"])
def test_validate_reports_the_identity_finding_and_marks_the_draft_failed(client, world, defect):
    body = _body()
    t, ast = body["_t"], body["ast"]
    if defect == "duplicate":
        ast["children"][1]["node_id"] = f"{t}_1"
        expected = [_dup(f"{t}_1")]
    elif defect == "missing":
        del ast["children"][0]["args"][1]["node_id"]
        expected = [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "node_id": None, "message": MISSING}]
    else:
        ast["children"][0]["args"][0]["node_id"] = 7
        expected = [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "node_id": None, "field": "node_id",
                     "message": "node_id must be a string, not 7."}]
    did = store_refused_draft(client, {k: v for k, v in body.items() if k != "_t"}, AUTHOR) \
        if defect == "not a string" else _draft(client, body)
    r = _validate_api(client, did)
    assert r.status_code == 200, r.text  # a report, never a refusal or a server error
    rep = r.json()
    assert _identity(rep) == expected
    assert {i["code"] for i in rep["issues"] if i["severity"] == "ERROR"} == {"RUL_SCHEMA_INVALID"}
    assert (rep["ok"], rep["error_count"], rep["canonical_ast_hash"]) == (False, 1, None)
    d = _row(did)
    assert d.status == "VALIDATION_FAILED"
    assert _identity(d.validation_report) == expected  # the stored report carries the same finding


def test_a_corrected_revision_validates_ok_again(client, world):
    body = _body()
    good = copy.deepcopy(body)
    body["ast"]["children"][1]["node_id"] = f"{body['_t']}_1"
    did = _draft(client, body)
    assert _validate_api(client, did).json()["ok"] is False
    assert _row(did).status == "VALIDATION_FAILED"
    r = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR), json={k: v for k, v in good.items() if k != "_t"})
    assert r.status_code == 200, r.text
    rep = _validate_api(client, did).json()
    assert (rep["ok"], _identity(rep)) == (True, [])
    assert _row(did).status == "DRAFT"
