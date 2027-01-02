"""BLD-003/025: the evidence report never turns a missing or skipped result into a pass."""
import json
from pathlib import Path

from app.evidox import evidence

JUNIT = """<testsuites><testsuite>{}</testsuite></testsuites>"""


def _junit(tmp_path, cases):
    body = ""
    for n, r in cases.items():
        inner = {"pass": "", "fail": "<failure message='x'/>", "skip": "<skipped/>"}[r]
        body += f"<testcase classname='c' name='{n}'>{inner}</testcase>"
    p = tmp_path / "j.xml"
    p.write_text(JUNIT.format(body), encoding="utf8")
    return p


def _all_pass():
    m = evidence._load("test_mapping.json")["map"]
    return {t: "pass" for e in m.values() for t in e.get("tests", [])}


def _status(rep, cid):
    return next(c["status"] for c in rep["cases"] if c["id"] == cid)


def test_catalogue_is_fully_mapped_and_mapped_tests_really_exist():
    cat, mp = evidence._load("test_catalogue.json"), evidence._load("test_mapping.json")["map"]
    assert set(evidence.catalogue_ids(cat)) == set(mp)
    src = "\n".join(p.read_text(encoding="utf8") for p in Path(__file__).parent.glob("test_*.py"))
    node = (Path(__file__).parents[3] / "frontend/lib/evidox/evidox.test.mjs").read_text(encoding="utf8")
    for cid, e in mp.items():
        for t in e.get("tests", []):
            hay, name = (node, t[5:]) if t.startswith("node:") else (src, "def " + t + "(")
            assert name in hay, f"{cid} maps to a test that does not exist: {t}"


def test_all_green_still_leaves_manual_cases_not_run():
    rep = evidence.build_report(_all_pass())
    assert rep["counts"]["AUTOMATED_PASS"] >= 40 and rep["counts"]["NOT_RUN"] >= 50
    assert rep["merge_gate_ok"] is True                       # merge gate: no failures
    assert evidence.release_problems(rep)                     # release gate: manual evidence missing


def test_failure_skip_missing_and_unmapped_are_not_passes(tmp_path):
    res = _all_pass()
    res["test_read_only_role_cannot_disable"] = "fail"        # UAT-22, CT-09
    res["test_fx07_same_key_same_body_one_case"] = "skip"     # CT-06 (UAT-17 also)
    del res["test_origin_not_allowed"]                        # CT-01 / UAT-02 partially missing
    rep = evidence.build_report(res)
    assert _status(rep, "UAT-22") == "FAIL" and _status(rep, "CT-06") == "BLOCKED" and _status(rep, "CT-01") == "NOT_RUN"
    assert rep["merge_gate_ok"] is False
    cat = evidence._load("test_catalogue.json")
    mp = evidence._load("test_mapping.json")
    mp["map"].pop("UAT-01")
    assert _status(evidence.build_report(_all_pass(), mapping=mp, catalogue=cat), "UAT-01") == "UNMAPPED"
    mp["map"]["UAT-99"] = {"tests": ["x"]}
    assert evidence.build_report(_all_pass(), mapping=mp, catalogue=cat)["problems"]


def test_manual_pass_needs_a_complete_record():
    base = {"case_id": "UAT-25", "result": "PASS", "reviewer": "A. Tester", "reviewed_at_utc": "2026-01-01T00:00:00Z",
            "evidence_ref": "SYNTHETIC-FIXTURE", "build_commit": "abc"}
    for bad in (dict(base, reviewer=""), {k: v for k, v in base.items() if k != "evidence_ref"}, dict(base, result="MAYBE")):
        assert _status(evidence.build_report(_all_pass(), manual={"records": [bad]}), "UAT-25") == "NOT_RUN"
    assert _status(evidence.build_report(_all_pass(), manual={"records": [base]}), "UAT-25") == "PASS"
    assert _status(evidence.build_report(_all_pass(), manual={"records": [dict(base, result="FAIL")]}), "UAT-25") == "FAIL"


def test_shipped_manual_evidence_file_is_empty():
    assert evidence._load("manual_evidence.json")["records"] == []


def test_cli_merge_gate(tmp_path, capsys):
    res = {k: v for k, v in _all_pass().items() if not k.startswith("node:")}
    only_py = _junit(tmp_path, res)
    assert evidence.main(["--pytest-junit", str(only_py), "--check-merge"]) == 1   # node: tests absent => NOT_RUN
    assert evidence.main(["--pytest-junit", str(only_py), "--check-merge", "--skip-node"]) == 0
    bad = _junit(tmp_path, res | {"test_read_only_role_cannot_disable": "fail"})
    assert evidence.main(["--pytest-junit", str(bad), "--check-merge", "--skip-node"]) == 1   # skipping node never hides a failure
    pj = _junit(tmp_path, res)
    nj = tmp_path / "n.xml"
    nj.write_text(JUNIT.format("".join(f"<testcase name='{k[5:]}'/>" for k in _all_pass() if k.startswith("node:"))), encoding="utf8")
    out = tmp_path / "r.json"
    assert evidence.main(["--pytest-junit", str(pj), "--node-junit", str(nj), "--check-merge", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf8"))["merge_gate_ok"] is True


def test_parametrised_cases_fold_into_one_and_the_worst_outcome_wins(tmp_path):
    p = _junit(tmp_path, {"test_a[x]": "pass", "test_a[y]": "fail", "test_b[1]": "pass", "test_b[2]": "pass"})
    assert evidence.parse_junit(p) == {"test_a": "fail", "test_b": "pass"}
