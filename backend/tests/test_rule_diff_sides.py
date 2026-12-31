"""WF-RUL-03 semantic rule diff (GET /rules/diff): the before / after sides and the source-mapping section by mapping.

Authority: the project head's task-specific authorisation (3 December 2026) of work on WF-RUL-03 only. ZA-RUL-001 v1.0,
which holds WF-RUL-03 and §14 "Semantic diff output", is "Proposed for G1 rule-language lock" and is not treated as an
effective specification. What is added rests on existing contracts alone:

  * `before` / `after`: each compared side's stored record, in the representation GET /rules/versions/{id} and
    GET /rules/drafts/{id} already return, limited to identity, valid time and, for a RuleVersion (which stores them at
    publication), ast_hash, rule_schema_version, operator_set_version and set_refs. A draft stores none of those four, so
    none is reported for it: which hash and versions stand for a draft is an open owner decision.
  * `source_mapping_changes`: mappings matched by source_mapping_id, the identity validation enforces (each record a dict
    with an ID, no ID twice: catalog.draft_source_mapping_problems), compared as stored records (the comparison
    `source_mappings_changed` already makes), each list in source_mapping_id order as the AST section is in node_id
    order; null for a side without that identity.

Not implemented, pending owner decisions: any change class, a draft's hash and versions, a field-level (locator /
rationale) reading of a changed mapping, and the dependency section. The six existing keys keep their values; the
response is still pinned key for key (test_rule_diff_deterministic_order). Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import secrets
import subprocess
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from conftest import H, store_refused_draft
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"RDS-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TENANT_READER, NO_ROUTES = "actor-cco", "actor-agent"
EU = "entity.established_in_eu"
TURN = f"rds.{TAG.lower()}.turnover"
LEGACY_KEYS = ["added", "removed", "changed", "facts_added", "facts_removed", "source_mappings_changed"]
VERSION_KEYS = ["rule_version_id", "obligation_definition_id", "version", "valid_from", "valid_to", "ast_hash",
                "rule_schema_version", "operator_set_version", "set_refs"]
DRAFT_KEYS = ["draft_id", "obligation_definition_id", "revision", "valid_from", "valid_to"]
BACKEND = pathlib.Path(__file__).resolve().parents[1]
S: dict = {}


# ------------------------------------------------------------------------------------------------------------ world
@pytest.fixture(scope="module")
def world(client):
    """Two published RuleVersions of one obligation definition (V2 changes V1's threshold) whose rule cites three
    source mappings, one per node it decides on."""
    from app.db import AdminSession
    from app.models import FactDefinition, Instrument, ObligationDefinition
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Rule diff sides instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(FactDefinition(key=TURN, label="Annual turnover", data_type="DECIMAL", subject_type="LEGAL_ENTITY",
                              sensitivity="CUSTOMER_INTERNAL", manual_attestation_policy="ALLOWED"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Diff sides Act",
        "locator": f"OJ L {TAG}/rds", "instrument_identifier": INSTR, "raw_text": "Large institutions shall report."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RDS-{TAG}-REQ",
        "title": "Reporting requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "report",
             "regulated_object": "report", "timing": "annual", "normalized_meaning": "Report annually.",
             "evidence_expectation": "Report"}]})
    assert r.status_code in (200, 201), r.text
    S["req"] = r.json()
    assert client.post(f"/api/catalog/requirements/{S['req']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RDS_{TAG}", title="Rule diff sides obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["req"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    S["v1"] = _release(client, _body("1000000", "2000000", "500000"))
    S["v2"] = _release(client, {**_body_from(S["v1"]), "ast": _with_threshold(S["v1"]["canonical_ast"], "3000000"),
                                "golden_vectors": _vectors("4000000", "2000000")})
    assert S["v1"]["version"] < S["v2"]["version"] and S["v1"]["ast_hash"] != S["v2"]["ast_hash"]
    return True


def _mapping(sid: str, **over) -> dict:
    p = S["req"]["provisions"][0]
    return {"source_mapping_id": sid, "requirement_version_id": S["req"]["requirement_version_id"],
            "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
            "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL, **over}


def _vectors(above: str, below: str) -> list:
    def vec(vid, cls, eu, turn, out):
        return {"vector_id": vid, "vector_class": cls, "description": vid, "effective_at": "2026-07-01",
                "facts": {EU: eu, TURN: turn}, "expected_outcome": out}
    return [vec("P", "POSITIVE", True, above, "APPLIES"), vec("N", "NEGATIVE", True, below, "DOES_NOT_APPLY"),
            vec("U", "UNKNOWN", {"unknown": "MISSING_REQUIRED_FACT"}, above, "UNCERTAIN")]


def _body(threshold: str, above: str, below: str) -> dict:
    """ALL(established in the EU, turnover >= threshold), each decision node citing its own source mapping."""
    t = TAG.lower()
    ast = {"node_type": "ALL", "node_id": f"{t}_root", "source_mappings": [f"sm_{t}_root"], "children": [
        {"node_type": "PREDICATE", "node_id": f"{t}_eu", "operator": "EQ", "source_mappings": [f"sm_{t}_eu"], "args": [
            {"node_type": "FACT_REF", "node_id": f"{t}_euf", "fact": EU},
            {"node_type": "CONST", "node_id": f"{t}_euc", "type": "BOOLEAN", "value": True}]},
        {"node_type": "PREDICATE", "node_id": f"{t}_t", "operator": "GTE", "source_mappings": [f"sm_{t}_t"], "args": [
            {"node_type": "FACT_REF", "node_id": f"{t}_tf", "fact": TURN},
            {"node_type": "CONST", "node_id": f"{t}_tc", "type": "DECIMAL", "value": threshold}]}]}
    return {"obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": ast, "valid_from": "2024-01-01",
            "change_class": "EXECUTABLE_OUTCOME", "golden_vectors": _vectors(above, below),
            "source_mappings": [_mapping(f"sm_{t}_root"), _mapping(f"sm_{t}_eu"), _mapping(f"sm_{t}_t")]}


def _with_threshold(ast: dict, threshold: str) -> dict:
    ast = copy.deepcopy(ast)
    ast["children"][1]["args"][1]["value"] = threshold
    return ast


def _body_from(rv: dict, **over) -> dict:
    """A draft body copying a released version's content as stored (`over` replaces any field)."""
    return {"obligation_definition_id": rv["obligation_definition_id"], "authoring_mode": "AST",
            "ast": copy.deepcopy(rv["canonical_ast"]), "golden_vectors": rv["golden_vectors"],
            "source_mappings": copy.deepcopy(rv["source_mappings"]), "valid_from": rv["valid_from"],
            "change_class": "SOURCE_MAPPING", **over}


def _draft(client, body: dict) -> str:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body)
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _release(client, body: dict) -> dict:
    """Publish `body` through every gate; the stored RuleVersion as GET /rules/versions/{id} serves it."""
    did = _draft(client, body)
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    pub = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                      json={"label": f"rds-{secrets.token_hex(4)}", "changelog": "x"})
    assert pub.status_code == 200, pub.text
    return client.get(f"/api/rules/versions/{pub.json()['rule_version']['rule_version_id']}", headers=H(AUTHOR)).json()


def _mapped(client, mappings: list) -> str:
    """A draft holding V1's content with these source mappings (never validated: the diff reads any draft)."""
    return _draft(client, _body_from(S["v1"], source_mappings=mappings))


def _get(client, path: str, actor: str = AUTHOR):
    return client.get(f"/api/rules/{path}", headers=H(actor))


def _diff(client, a: str, b: str, actor: str = AUTHOR) -> dict:
    r = _get(client, f"diff?a={a}&b={b}", actor)
    assert r.status_code == 200, r.text
    return r.json()


def _v1_maps() -> list:
    return copy.deepcopy(S["v1"]["source_mappings"])


def _ids(entries: list) -> list:
    return [e["source_mapping_id"] for e in entries]


NO_CHANGE = {"added": [], "removed": [], "changed": []}


# ------------------------------------------------------------------------------------------------ before / after
def test_a_version_diffed_with_itself_names_it_on_both_sides_and_changes_nothing(client, world):
    v1 = S["v1"]
    out = _diff(client, v1["rule_version_id"], v1["rule_version_id"])
    side = {k: v1[k] for k in VERSION_KEYS}  # exactly what GET /rules/versions/{id} serves for these fields
    assert out["before"] == out["after"] == side and list(out["before"]) == VERSION_KEYS
    assert {k: out[k] for k in LEGACY_KEYS} == {**NO_CHANGE, "facts_added": [], "facts_removed": [],
                                                "source_mappings_changed": False}
    assert out["source_mapping_changes"] == NO_CHANGE


def test_two_versions_are_named_with_their_stored_hashes_versions_and_valid_time(client, world):
    from app.routers.rules import _ast_node_diff
    v1, v2 = S["v1"], S["v2"]
    out = _diff(client, v1["rule_version_id"], v2["rule_version_id"])
    assert out["before"] == {k: v1[k] for k in VERSION_KEYS} and out["after"] == {k: v2[k] for k in VERSION_KEYS}
    assert (out["before"]["version"], out["after"]["version"]) == (v1["version"], v2["version"])
    assert out["before"]["ast_hash"] != out["after"]["ast_hash"]  # the threshold changed the executable
    # The existing sections are what they were: computed independently from the stored rows.
    assert {k: out[k] for k in ("added", "removed", "changed")} == _ast_node_diff(v1["canonical_ast"], v2["canonical_ast"])
    assert [c["node_id"] for c in out["changed"]] == [f"{TAG.lower()}_tc"]
    assert (out["facts_added"], out["facts_removed"], out["source_mappings_changed"]) == (
        sorted(set(v2["required_facts"]) - set(v1["required_facts"])),
        sorted(set(v1["required_facts"]) - set(v2["required_facts"])), v1["source_mappings"] != v2["source_mappings"])
    assert out["source_mapping_changes"] == NO_CHANGE
    back = _diff(client, v2["rule_version_id"], v1["rule_version_id"])  # a is before, b is after
    assert (back["before"], back["after"]) == (out["after"], out["before"])


def test_schema_and_operator_set_versions_are_each_sides_own(client, world):
    """Every release so far is published under this build's versions, so two stored versions differing in them are
    stood in for by unsaved copies of V1 that differ only there: each side reports its own record's values."""
    from app.db import AdminSession
    from app.models import RuleVersion
    from app.routers.rules import diff
    with AdminSession() as db:
        row = db.get(RuleVersion, S["v1"]["rule_version_id"])
        cols = {c.key: getattr(row, c.key) for c in RuleVersion.__table__.columns}

    def copy_of(rid, **over):
        return RuleVersion(**{**copy.deepcopy(cols), "rule_version_id": rid, **over})
    base = copy_of("rv-base")
    schema = copy_of("rv-schema", rule_schema_version="9.1")
    operator = copy_of("rv-operator", operator_set_version="9.2")
    rows = {r.rule_version_id: r for r in (base, schema, operator)}
    ctx = SimpleNamespace(db=SimpleNamespace(get=lambda model, key: rows.get(key) if model is RuleVersion else None))
    for other, field, value in ((schema, "rule_schema_version", "9.1"), (operator, "operator_set_version", "9.2")):
        out = diff(base.rule_version_id, other.rule_version_id, ctx=ctx)
        assert out["before"][field] == cols[field] != value and out["after"][field] == value
        untouched = [k for k in VERSION_KEYS if k not in (field, "rule_version_id")]
        assert {k: out["before"][k] for k in untouched} == {k: out["after"][k] for k in untouched}
        assert (out["added"], out["removed"], out["changed"], out["source_mapping_changes"]) == ([], [], [], NO_CHANGE)


def test_a_draft_side_reports_only_what_a_draft_stores(client, world):
    did = _mapped(client, _v1_maps())
    out = _diff(client, S["v1"]["rule_version_id"], did)
    draft = _get(client, f"drafts/{did}").json()
    assert out["after"] == {k: draft[k] for k in DRAFT_KEYS} and list(out["after"]) == DRAFT_KEYS
    # no hash, schema/operator/set versions or declared class is reported for a draft (open decisions), and nothing of
    # its review or shadow state
    assert out["after"]["revision"] == 1 and out["source_mapping_changes"] == NO_CHANGE
    edited = client.put(f"/api/rules/drafts/{did}", headers=H(AUTHOR),
                        json=_body_from(S["v1"], source_mappings=_v1_maps()[:2]))
    assert edited.status_code == 200, edited.text
    again = _diff(client, S["v1"]["rule_version_id"], did)
    assert again["after"] == {k: _get(client, f"drafts/{did}").json()[k] for k in DRAFT_KEYS}
    assert again["after"]["revision"] == 2 and again["before"] == out["before"]
    assert _ids(again["source_mapping_changes"]["removed"]) == [f"sm_{TAG.lower()}_t"]


# ------------------------------------------------------------------------------------------------ source mappings
def test_each_source_mapping_addition_removal_and_change_is_reported_with_its_record(client, world):
    t, v1 = TAG.lower(), S["v1"]["rule_version_id"]
    maps = _v1_maps()
    extra = _mapping(f"sm_{t}_extra")
    added = _diff(client, v1, _mapped(client, maps + [extra]))["source_mapping_changes"]
    assert added == {"added": [extra], "removed": [], "changed": []}
    removed = _diff(client, v1, _mapped(client, [m for m in maps if m["source_mapping_id"] != f"sm_{t}_eu"]))
    assert removed["source_mapping_changes"] == {"added": [], "removed": [maps[1]], "changed": []}
    relocated = copy.deepcopy(maps)
    relocated[2]["authoritative_reference"] = "Art. 1(2)"
    changed = _diff(client, v1, _mapped(client, relocated))
    assert changed["source_mapping_changes"] == {"added": [], "removed": [], "changed": [
        {"source_mapping_id": f"sm_{t}_t", "before": maps[2], "after": relocated[2]}]}
    assert all(d["source_mappings_changed"] for d in (removed, changed))  # the existing flag agrees


def test_several_simultaneous_changes_are_listed_in_source_mapping_id_order(client, world):
    from app.routers.rules import _node_order
    t, v1 = TAG.lower(), S["v1"]["rule_version_id"]
    maps = _v1_maps()
    root, eu, turn = copy.deepcopy(maps)
    root["mapping_type"], turn["reviewer"] = "INTERPRETATION", PEER
    new_z, new_a, new_m = _mapping(f"sm_{t}_zz"), _mapping(f"sm_{t}_Aa"), _mapping(f"sm_{t}_mm")
    after = [new_z, turn, new_m, root, new_a]  # eu removed; root and turn changed; three added, none in id order
    out = _diff(client, v1, _mapped(client, after))
    sec = out["source_mapping_changes"]
    assert _ids(sec["added"]) == sorted([new_z["source_mapping_id"], new_a["source_mapping_id"], new_m["source_mapping_id"]],
                                        key=_node_order) == [f"sm_{t}_Aa", f"sm_{t}_mm", f"sm_{t}_zz"]
    assert sec["added"] == [new_a, new_m, new_z] and sec["removed"] == [eu]
    assert sec["changed"] == [{"source_mapping_id": f"sm_{t}_root", "before": maps[0], "after": root},
                              {"source_mapping_id": f"sm_{t}_t", "before": maps[2], "after": turn}]
    # the same records in another insertion order give the same section
    assert _diff(client, v1, _mapped(client, list(reversed(after))))["source_mapping_changes"] == sec
    # and the reverse diff swaps the sides
    back = _diff(client, _mapped(client, after), v1)["source_mapping_changes"]
    assert (back["added"], back["removed"]) == (sec["removed"], sec["added"])
    assert back["changed"] == [{"source_mapping_id": c["source_mapping_id"], "before": c["after"], "after": c["before"]}
                               for c in sec["changed"]]


def test_reordered_mappings_change_no_mapping_while_the_existing_flag_keeps_its_meaning(client, world):
    """source_mappings_changed has always compared the stored lists, order included; it is unchanged. The per-mapping
    section matches by ID, so a reordering changes no mapping."""
    out = _diff(client, S["v1"]["rule_version_id"], _mapped(client, list(reversed(_v1_maps()))))
    assert out["source_mappings_changed"] is True and out["source_mapping_changes"] == NO_CHANGE


def _child_env(tmp_path, seed: int) -> dict:
    """As test_rule_diff_deterministic_order: a child interpreter that imports the app but reaches no database."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ZA_TEST_DATABASE", "ZA_RLS_TEST_DATABASE", "DATABASE_")) and k != "REDIS_URL"}
    env.update(PYTHONHASHSEED=str(seed), ZA_SKIP_DOTENV="1", PYTHONDONTWRITEBYTECODE="1", ZA_ALLOW_SQLITE="1",
               DATABASE_URL=f"sqlite:///{(tmp_path / f'child-{seed}.db').as_posix()}")
    return env


def test_the_section_is_identical_across_processes_with_different_hash_seeds(client, world, tmp_path):
    from app.routers.rules import _source_mapping_diff
    t = TAG.lower()
    a = _v1_maps() + [_mapping(f"sm_{t}_{c}") for c in "qwertyuiop"]
    b = [_mapping(f"sm_{t}_{c}") for c in "asdfghjklzxcvbnm"] + [{**m, "reviewer": PEER} for m in _v1_maps()]
    script = ("import json, sys\n"
              "sys.path.insert(0, sys.argv[1])\n"
              "from app.routers.rules import _source_mapping_diff\n"
              "print(json.dumps(_source_mapping_diff(json.loads(sys.argv[2]), json.loads(sys.argv[3]))))")
    outputs = set()
    for seed in (0, 1, 2, 3):
        p = subprocess.run([sys.executable, "-c", script, str(BACKEND), json.dumps(a), json.dumps(b)], cwd=str(BACKEND),
                           env=_child_env(tmp_path, seed), capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr[-2000:]
        outputs.add(p.stdout.strip().splitlines()[-1])
    assert outputs == {json.dumps(_source_mapping_diff(a, b))}


@pytest.mark.parametrize("bad", [
    pytest.param(lambda m: m + [copy.deepcopy(m[0])], id="duplicate-id"),
    pytest.param(lambda m: m + [{**m[0], "source_mapping_id": None}], id="missing-id"),
    pytest.param(lambda m: m + [{**m[0], "source_mapping_id": ""}], id="empty-id"),
    pytest.param(lambda m: m + ["not a record"], id="not-a-dict"),
    pytest.param(lambda m: m + [{**m[0], "source_mapping_id": ["x"]}], id="unhashable-id"),
])
def test_a_side_without_per_mapping_identity_gets_no_mapping_section_and_no_error(client, world, bad):
    """Validation refuses such a draft (RULE_SOURCE_MAPPING_DUPLICATE / _ID_MISSING / _MALFORMED), but the diff reads any
    draft: the per-mapping section is null on either side, everything else is still reported."""
    v1, did = S["v1"]["rule_version_id"], _mapped(client, bad(_v1_maps()))
    for a, b in ((v1, did), (did, v1)):
        out = _diff(client, a, b)
        assert out["source_mapping_changes"] is None and out["source_mappings_changed"] is True
        assert list(out) == LEGACY_KEYS + ["before", "after", "source_mapping_changes"]
        assert out["changed"] == []
        assert [s.get("rule_version_id") or s.get("draft_id") for s in (out["before"], out["after"])] == [a, b]


def test_mapping_identity_and_order_follow_the_existing_conventions():
    from app.routers.rules import _source_mapping_diff
    rec = {"source_mapping_id": "x"}
    assert _source_mapping_diff([], []) == NO_CHANGE
    assert _source_mapping_diff(None, []) is None and _source_mapping_diff([], {"x": 1}) is None  # not a list
    assert _source_mapping_diff([rec], [rec, {**rec}]) is None  # an ID twice
    # validation does not require string IDs: any other ID follows the strings, as non-string node IDs do (_node_order)
    other = [{"source_mapping_id": 7}, {"source_mapping_id": "b"}, {"source_mapping_id": "a"}]
    assert _ids(_source_mapping_diff([], other)["added"]) == ["a", "b", 7]


# ------------------------------------------------------------------------------------------------ errors and access
def test_unknown_or_missing_versions_keep_the_existing_errors(client, world):
    v1 = S["v1"]["rule_version_id"]
    for a, b, unknown in ((v1, "no-such-rule", "no-such-rule"), ("no-such-rule", v1, "no-such-rule")):
        r = _get(client, f"diff?a={a}&b={b}")
        assert (r.status_code, r.json()["detail"]) == (404, unknown)
    for query in (f"diff?a={v1}", f"diff?b={v1}", "diff"):
        assert _get(client, query).status_code == 422


def test_readers_get_the_same_catalogue_diff_and_nothing_organisation_or_review_specific(client, world):
    did = _mapped(client, _v1_maps()[:1])
    before = db_fingerprint()
    as_author = _diff(client, S["v1"]["rule_version_id"], did)
    assert _diff(client, S["v1"]["rule_version_id"], did, TENANT_READER) == as_author  # global catalogue content
    assert _get(client, f"diff?a={S['v1']['rule_version_id']}&b={did}", NO_ROUTES).status_code == 403
    for side in (as_author["before"], as_author["after"]):
        assert not {"shadow_report", "validation_report", "vector_report", "author_id", "peer_reviewer_id",
                    "legal_reviewer_id", "change_class", "status"} & side.keys()
    assert db_fingerprint() == before  # the diff reads; it writes nothing


# ------------------------------------------------------------------------------------------------ unvalidated drafts
def _fr(nid: str, fact) -> dict:
    return {"node_type": "FACT_REF", "node_id": nid, "fact": fact}


def _any(children) -> dict:
    return {"node_type": "ANY", "node_id": "root", "children": children}


_PLAIN = _any([_fr("f0", "a.fact")])
_ROOT = {"node_type": "ANY", "node_id": "root"}
# Shapes validation refuses (RUL_SCHEMA_INVALID) but a stored draft may hold; each with the diff from _PLAIN to it:
# nodes as for a node without an ID or a child that is not a dict, facts named only by a hashable `fact`, any other fact
# ordered after the strings as node IDs are (_node_order).
_UNVALIDATED = {
    "facts-of-mixed-type": (_any([_fr("f1", "b.fact"), _fr("f2", 5)]),
                            ["f1", "f2"], ["f0"], ["b.fact", 5], ["a.fact"]),
    "fact-ref-without-fact": (_any([{"node_type": "FACT_REF", "node_id": "f1"}]), ["f1"], ["f0"], [], ["a.fact"]),
    "fact-ref-with-null-fact": (_any([_fr("f1", None)]), ["f1"], ["f0"], [None], ["a.fact"]),  # as before: listed, not dropped
    "unhashable-fact": (_any([_fr("f1", ["x"])]), ["f1"], ["f0"], [], ["a.fact"]),
    "unhashable-node-id": (_any([{"node_type": "CONST", "node_id": ["x"], "type": "BOOLEAN", "value": True}]),
                           [], ["f0"], [], ["a.fact"]),
    "children-not-a-list": ({**_ROOT, "children": 5}, [], ["f0"], [], ["a.fact"]),
}


@pytest.mark.parametrize("shape", sorted(_UNVALIDATED))
def test_a_draft_validation_would_refuse_is_still_diffed_never_a_server_error(client, world, shape):
    """The diff reads any stored draft (test_rule_diff_deterministic_order pins this for non-string node IDs). These shapes
    raised a server error; each is refused by validation, so no release holds one."""
    ast, added, removed, facts_added, facts_removed = _UNVALIDATED[shape]
    body = {**_body_from(S["v1"]), "ast": ast}
    plain = _draft(client, {**body, "ast": _PLAIN})
    # Only a shape that lacks something is still saved; one of the wrong type may be stored from before it was refused.
    odd = _draft(client, body) if shape.startswith("fact-ref-") else store_refused_draft(client, body, AUTHOR)
    out = _diff(client, plain, odd)
    assert ([n["node_id"] for n in out["added"]], [n["node_id"] for n in out["removed"]], out["changed"]) == (
        added, removed, [])
    assert (out["facts_added"], out["facts_removed"]) == (facts_added, facts_removed)
    back = _diff(client, odd, plain)
    assert (back["facts_added"], back["facts_removed"]) == (facts_removed, facts_added)
    assert _diff(client, odd, odd)["added"] == [] and _diff(client, odd, odd)["facts_added"] == []
    v = client.post(f"/api/rules/drafts/{odd}/validate", headers=H(AUTHOR))
    assert v.status_code == 200 and v.json()["ok"] is False, v.text
