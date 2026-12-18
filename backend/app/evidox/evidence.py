"""Evidence report (BLD-003 / BLD-025): catalogue id -> automated test results or signed manual record.

Statuses: AUTOMATED_PASS, PASS (manual, reviewer recorded), FAIL, BLOCKED (a mapped test was skipped),
NOT_RUN (no result / no manual record), UNMAPPED (id has no mapping entry).
Nothing here invents a pass: a missing result is NOT_RUN, never a success.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

GOV = Path(__file__).parent / "governance"
MANUAL_FIELDS = ("case_id", "result", "reviewer", "reviewed_at_utc", "evidence_ref", "build_commit")


def _load(name: str) -> dict:
    return json.loads((GOV / name).read_text(encoding="utf8"))


def parse_junit(path: str | Path, prefix: str = "") -> dict[str, str]:
    """testcase name -> pass|fail|skip. If a name repeats, the worst outcome wins."""
    rank = {"pass": 0, "skip": 1, "fail": 2}
    out: dict[str, str] = {}
    for tc in ET.parse(str(path)).getroot().iter("testcase"):
        r = "pass"
        if tc.find("failure") is not None or tc.find("error") is not None:
            r = "fail"
        elif tc.find("skipped") is not None:
            r = "skip"
        name = prefix + re.sub(r"\[.*\]$", "", tc.get("name", ""), flags=re.S)   # parametrised cases fold into one: worst wins
        if name not in out or rank[r] > rank[out[name]]:
            out[name] = r
    return out


def catalogue_ids(cat: dict) -> list[str]:
    return [x["id"] for k in ("baseline", "contract", "uat") for x in cat[k]]


def valid_manual(rec: dict) -> bool:
    return (all(isinstance(rec.get(f), str) and rec[f].strip() for f in MANUAL_FIELDS)
            and rec["result"] in ("PASS", "FAIL"))


def build_report(results: dict[str, str], *, mapping: dict | None = None, catalogue: dict | None = None,
                 manual: dict | None = None, build_commit: str = "unknown") -> dict:
    cat = catalogue or _load("test_catalogue.json")
    mp = (mapping or _load("test_mapping.json"))["map"]
    recs = {}
    for r in (manual or _load("manual_evidence.json")).get("records", []):
        if isinstance(r, dict) and valid_manual(r):
            recs[r["case_id"]] = r  # later records supersede earlier ones
    cases, problems = [], []
    for cid in catalogue_ids(cat):
        e = mp.get(cid)
        if e is None:
            cases.append({"id": cid, "status": "UNMAPPED", "detail": "no mapping entry"})
            continue
        if e.get("manual"):
            r = recs.get(cid)
            st = "NOT_RUN" if r is None else ("PASS" if r["result"] == "PASS" else "FAIL")
            cases.append({"id": cid, "status": st, "kind": "manual", "reviewer": r and r["reviewer"], "detail": e.get("reason")})
            continue
        tests = e.get("tests") or []
        seen = [results.get(t) for t in tests]
        missing = [t for t, s in zip(tests, seen) if s is None]
        if not tests:
            st = "UNMAPPED"
        elif "fail" in seen:
            st = "FAIL"
        elif "skip" in seen:
            st = "BLOCKED"
        elif missing:
            st = "NOT_RUN"
        else:
            st = "AUTOMATED_PASS"
        cases.append({"id": cid, "status": st, "kind": "automated", "tests": tests, "missing": missing})
    for cid in mp:
        if cid not in set(catalogue_ids(cat)):
            problems.append(f"mapping entry {cid} is not in the catalogue")
    counts: dict[str, int] = {}
    for c in cases:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return {"schema": "evidox-evidence-report/1", "build_commit": build_commit, "counts": counts,
            "cases": cases, "problems": problems, "merge_gate_ok": not merge_problems(cases, problems)}


def merge_problems(cases: list[dict], problems: list[str] | None = None, *, skip_node: bool = False) -> list[str]:
    """skip_node: the job has no Node results (the frontend job runs and gates those tests itself)."""
    out = list(problems or [])
    for c in cases:
        if c["status"] in ("FAIL", "UNMAPPED", "BLOCKED"):
            out.append(f"{c['id']}: {c['status']}")
        elif c["status"] == "NOT_RUN" and c.get("kind") == "automated":
            if skip_node and all(m.startswith("node:") for m in c.get("missing", [])):
                continue
            out.append(f"{c['id']}: mapped test(s) produced no result: {', '.join(c.get('missing', []))}")
    return out


def release_problems(report: dict) -> list[str]:
    """Release gate: every case needs a real pass, automated or manually signed."""
    out = list(report.get("problems", []))
    out += [f"{c['id']}: {c['status']}" for c in report["cases"] if c["status"] not in ("AUTOMATED_PASS", "PASS")]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evidox-evidence")
    ap.add_argument("--pytest-junit", action="append", default=[])
    ap.add_argument("--node-junit", action="append", default=[])
    ap.add_argument("--build-commit", default="unknown")
    ap.add_argument("--out")
    ap.add_argument("--skip-node", action="store_true", help="do not require node: test results (checked by the frontend job)")
    ap.add_argument("--check-merge", action="store_true", help="exit 1 on FAIL / UNMAPPED / BLOCKED / automated NOT_RUN")
    a = ap.parse_args(argv)
    results: dict[str, str] = {}
    for p in a.pytest_junit:
        results.update(parse_junit(p))
    for p in a.node_junit:
        results.update(parse_junit(p, "node:"))
    rep = build_report(results, build_commit=a.build_commit)
    if a.out:
        Path(a.out).write_text(json.dumps(rep, indent=1), encoding="utf8")
    print(json.dumps(rep["counts"], sort_keys=True))
    if a.check_merge:
        probs = merge_problems(rep["cases"], rep["problems"], skip_node=a.skip_node)
        for p in probs:
            print("MERGE-BLOCK:", p, file=sys.stderr)
        return 1 if probs else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
