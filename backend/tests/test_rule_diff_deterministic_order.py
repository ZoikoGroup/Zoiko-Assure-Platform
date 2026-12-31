"""Deterministic order of the semantic rule diff (GET /rules/diff; routers/rules.py _ast_node_diff).

Controlling text: ZA-RUL-001 §14 "Semantic diff output": the AST section is "Added/removed/changed nodes by stable node
ID"; §04 node_id is the node's identity (validation accepts only string IDs, engines/rules.py).

The defect: "added", "removed" and "changed" were built from set operations on node-ID key views. A set of strings
iterates in hash order, and Python randomises string hashing per process (PYTHONHASHSEED), so the same two rules diffed
by two server processes, or by one process after a restart, listed the same nodes in different orders. The fix orders
each of the three lists by node_id. facts_added / facts_removed were already sorted, source_mappings_changed is a
boolean; neither changes. Membership, comparison and the response shape are unchanged.

Pinned here:
  * the underlying condition (set iteration order of node IDs differs between interpreter processes) is reproduced;
  * the AST section is identical across processes with different hash seeds, and identical when the nodes appear in a
    different order in the ASTs;
  * each list is in node_id (string) order; contents equal an independent reference; the response keys are unchanged;
  * empty and single-element sections; a draft that has not passed validation and holds a non-string node_id is still
    diffed (strings first, then the others), never a server error.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import secrets
import subprocess
import sys

import pytest

from conftest import H, store_refused_draft

TAG = secrets.token_hex(3).upper()
INSTR = f"RDD-{TAG}-REG"
AUTHOR = "actor-content-analyst"
BACKEND = pathlib.Path(__file__).resolve().parents[1]
SEEDS = [0, 1, 2, 3, 4, 5]
RESPONSE_KEYS = ["added", "removed", "changed", "facts_added", "facts_removed", "source_mappings_changed"]
# Added after the existing keys by the WF-RUL-03 before/after and per-mapping sections (tests/test_rule_diff_sides.py);
# the response is still pinned key for key, in order.
ADDED_KEYS = ["before", "after", "source_mapping_changes"]
S: dict = {}


# ------------------------------------------------------------------------------------------------------------ helpers
def _pred(nid: str, value) -> dict:
    return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
            "args": [{"node_type": "FACT_REF", "node_id": f"{nid}_f", "fact": "entity.established_in_eu"},
                     {"node_type": "CONST", "node_id": f"{nid}_c", "type": "BOOLEAN", "value": value}]}


def _ast(children: list[dict]) -> dict:
    return {"node_type": "ANY", "node_id": "root", "source_mappings": ["sm_root"], "children": children}


# Node IDs chosen so that document order, insertion order and string order all differ (string order: "B2" < "a7" <
# "m_3" < "n10" < "n9" < "z1": upper case before lower case, "n10" before "n9").
def _pair() -> tuple[dict, dict]:
    """a: root + z1, n9, a7, q5, c8. b: z1, a7, q5, c8 changed (constant value), n9 removed, m_3, B2, n10 added."""
    a = _ast([_pred("z1", True), _pred("n9", True), _pred("a7", True), _pred("q5", True), _pred("c8", True)])
    b = _ast([_pred("m_3", True), _pred("z1", False), _pred("a7", False), _pred("B2", True), _pred("q5", False),
              _pred("n10", True), _pred("c8", False)])
    return a, b


def _ids(section: list[dict]) -> list:
    return [n["node_id"] for n in section]


def _child_env(tmp_path, seed: int) -> dict:
    """A child interpreter that can import the app but can reach no real database: a throwaway SQLite URL (which the app
    accepts only with ZA_ALLOW_SQLITE=1, set here whichever database this test run itself uses; the child never
    connects), never backend/.env, no PostgreSQL or Redis URLs, its own hash seed."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ZA_TEST_DATABASE", "ZA_RLS_TEST_DATABASE", "DATABASE_")) and k != "REDIS_URL"}
    env.update(PYTHONHASHSEED=str(seed), ZA_SKIP_DOTENV="1", PYTHONDONTWRITEBYTECODE="1", ZA_ALLOW_SQLITE="1",
               DATABASE_URL=f"sqlite:///{(tmp_path / f'child-{seed}.db').as_posix()}")
    return env


def _run_child(tmp_path, seed: int, script: str, *args: str) -> str:
    p = subprocess.run([sys.executable, "-c", script, str(BACKEND), *args], cwd=str(BACKEND),
                       env=_child_env(tmp_path, seed), capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr[-2000:]
    return p.stdout.strip().splitlines()[-1]


@pytest.fixture(scope="module")
def world(client):
    """An instrument and an obligation definition the drafts are written for."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = Instrument(identifier=INSTR, title="Diff order instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe")
        db.add(inst)
        db.flush()
        o = ObligationDefinition(key=f"RDD_{TAG}_ODEF", title="Diff order definition", instrument_id=inst.instrument_id,
                                 provision_ids=[], subject_type="LEGAL_ENTITY", coverage_mode="ENCODED",
                                 schedule_kind="CONTINUOUS", material=True)
        db.add(o)
        db.flush()
        S["odef"] = o.obligation_definition_id
        db.commit()
    return True


def _draft(client, ast: dict, *, refused: bool = False) -> str:
    body = {"obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": ast, "valid_from": "2024-01-01",
            "golden_vectors": [], "source_mappings": [], "change_class": "EXECUTABLE_OUTCOME"}
    if refused:  # not saved any more (a node ID of another type); stored as before
        return store_refused_draft(client, body, AUTHOR)
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _diff(client, a: str, b: str) -> dict:
    r = client.get(f"/api/rules/diff?a={a}&b={b}", headers=H(AUTHOR))
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------------------- 1. the root cause, reproduced
def test_the_underlying_condition_set_order_of_node_ids_differs_between_processes(tmp_path):
    """What the old code relied on: the iteration order of a set difference of node-ID key views. Across interpreter
    processes with different hash seeds it is not one order."""
    script = ("import json, sys\n"
              "ia = dict.fromkeys(['root', 'z1', 'n9', 'a7'])\n"
              "ib = dict.fromkeys(['root', 'm_3', 'z1', 'a7', 'B2', 'n10', 'x4', 'k8'])\n"
              "print(json.dumps(list(ib.keys() - ia.keys())))")
    orders = {_run_child(tmp_path, seed, script) for seed in SEEDS}
    assert len(orders) > 1, orders


# ------------------------------------------------------------------------------------- 2. identical across processes
def test_the_ast_section_is_identical_across_processes_with_different_hash_seeds(tmp_path):
    from app.routers.rules import _ast_node_diff
    a, b = _pair()
    script = ("import json, sys\n"
              "sys.path.insert(0, sys.argv[1])\n"
              "from app.routers.rules import _ast_node_diff\n"
              "print(json.dumps(_ast_node_diff(json.loads(sys.argv[2]), json.loads(sys.argv[3]))))")
    outputs = {_run_child(tmp_path, seed, script, json.dumps(a), json.dumps(b)) for seed in SEEDS}
    assert len(outputs) == 1, outputs
    assert json.loads(outputs.pop()) == _ast_node_diff(a, b)  # and the same as in this process


def test_the_section_does_not_depend_on_the_order_nodes_appear_in(client):
    from app.routers.rules import _ast_node_diff
    a, b = _pair()
    a_reordered = copy.deepcopy(a)
    a_reordered["children"].reverse()
    b_reordered = copy.deepcopy(b)
    b_reordered["children"] = [b_reordered["children"][i] for i in (3, 0, 6, 2, 5, 1, 4)]
    first = _ast_node_diff(a, b)
    assert _ast_node_diff(a_reordered, b_reordered) == first
    for _ in range(3):  # repeated in one process too
        assert _ast_node_diff(copy.deepcopy(a), copy.deepcopy(b)) == first


# ------------------------------------------------------------------------------- 3. node_id order, contents unchanged
def test_each_list_is_in_node_id_order_and_holds_exactly_the_reference_nodes(client):
    from app.routers.rules import _ast_node_diff, _index
    a, b = _pair()
    out = _ast_node_diff(a, b)
    ia, ib = _index(a, {}), _index(b, {})
    # Independent reference membership: which IDs exist on one side only, and which shared node differs as stored.
    added_ref = {k for k in ib if k not in ia}
    removed_ref = {k for k in ia if k not in ib}
    changed_ref = {k for k in ia if k in ib and ia[k] != ib[k]}
    assert _ids(out["added"]) == sorted(added_ref) == ["B2", "B2_c", "B2_f", "m_3", "m_3_c", "m_3_f", "n10", "n10_c",
                                                       "n10_f"]
    assert _ids(out["removed"]) == sorted(removed_ref) == ["n9", "n9_c", "n9_f"]
    assert [c["node_id"] for c in out["changed"]] == sorted(changed_ref) == ["a7_c", "c8_c", "q5_c", "z1_c"]
    assert out["changed"][3] == {"node_id": "z1_c", "before": ia["z1_c"], "after": ib["z1_c"]}
    assert out["added"][0] == ib["B2"]  # nodes are reported as before: the node without its children


def test_the_api_lists_nodes_in_node_id_order_with_the_same_keys_and_contents(client, world):
    from app.routers.rules import _ast_node_diff
    a, b = _pair()
    da, db_ = _draft(client, a), _draft(client, b)
    out = _diff(client, da, db_)
    assert list(out) == RESPONSE_KEYS + ADDED_KEYS
    assert {k: out[k] for k in ("added", "removed", "changed")} == _ast_node_diff(a, b)
    for k in ("added", "removed"):
        assert _ids(out[k]) == sorted(_ids(out[k]))
    assert [c["node_id"] for c in out["changed"]] == sorted(c["node_id"] for c in out["changed"])
    assert (out["facts_added"], out["facts_removed"], out["source_mappings_changed"]) == ([], [], False)
    assert all(_diff(client, da, db_) == out for _ in range(3))
    reverse = _diff(client, db_, da)  # the reverse diff swaps added and removed, still in node_id order
    assert (_ids(reverse["added"]), _ids(reverse["removed"])) == (_ids(out["removed"]), _ids(out["added"]))


# ------------------------------------------------------------------------------------- 4. empty and single element
def test_a_rule_diffed_with_itself_has_empty_sections(client, world):
    a, _ = _pair()
    da = _draft(client, a)
    out = _diff(client, da, da)
    assert {k: out[k] for k in RESPONSE_KEYS} == {"added": [], "removed": [], "changed": [], "facts_added": [],
                                                  "facts_removed": [], "source_mappings_changed": False}


def test_single_element_sections(client):
    from app.routers.rules import _ast_node_diff
    one = {"node_type": "CONST", "node_id": "only", "type": "BOOLEAN", "value": True}
    assert _ast_node_diff({}, one) == {"added": [one], "removed": [], "changed": []}
    assert _ast_node_diff(one, {}) == {"added": [], "removed": [one], "changed": []}
    flipped = {**one, "value": False}
    assert _ast_node_diff(one, flipped) == {"added": [], "removed": [],
                                            "changed": [{"node_id": "only", "before": one, "after": flipped}]}


# ------------------------------------------------------------------------------- 5. a draft that has not been validated
def test_a_draft_holding_a_non_string_node_id_is_still_diffed_in_a_fixed_order(client, world, tmp_path):
    """Validation refuses non-string IDs (RUL_SCHEMA_INVALID), but a stored draft may hold one and the diff reads any
    draft: no server error, strings first in string order, then the others by type and spelling, in every process."""
    from app.routers.rules import _ast_node_diff
    a = _ast([_pred("z1", True)])
    b = _ast([_pred("z1", True), {"node_type": "CONST", "node_id": 7, "type": "BOOLEAN", "value": True},
              {"node_type": "CONST", "node_id": "b1", "type": "BOOLEAN", "value": True},
              {"node_type": "CONST", "node_id": None, "type": "BOOLEAN", "value": True}])
    out = _diff(client, _draft(client, a), _draft(client, b, refused=True))
    assert _ids(out["added"]) == ["b1", None, 7]  # str first; then NoneType < int by type name
    script = ("import json, sys\n"
              "sys.path.insert(0, sys.argv[1])\n"
              "from app.routers.rules import _ast_node_diff\n"
              "print(json.dumps(_ast_node_diff(json.loads(sys.argv[2]), json.loads(sys.argv[3]))))")
    outputs = {_run_child(tmp_path, seed, script, json.dumps(a), json.dumps(b)) for seed in SEEDS[:3]}
    assert outputs == {json.dumps(_ast_node_diff(a, b))}
