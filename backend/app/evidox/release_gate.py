"""BLD-027: GO / NO-GO computed from evidence, never asserted.

Inputs: ADR register (D-01..D-08), evidence report (evidence.py), drill packets (drills.py), traceability, gate definitions and
signed approvals. A gate opens only when ALL of its conditions hold. The overall decision is GO only when all ten gates are
open, every traceability ticket is ACCEPTED, and every approval names the same real build commit as the evidence.
This tool cannot approve anything: approvals are records a named human adds.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

from . import evidence

GOV = Path(__file__).parent / "governance"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _j(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf8"))


def gate_digest(gate: dict, adr: dict, report: dict, drills: dict) -> str:
    """Digest of exactly the evidence a signer is approving. Any change to it invalidates the signature."""
    adrs = {d["decision_id"]: d for d in adr.get("decisions", [])}
    cases = {c["id"]: c["status"] for c in report.get("cases", [])}
    doc = {"gate": gate["id"], "build_commit": report.get("build_commit"),
           "adrs": [[i, adrs.get(i, {}).get("status"), adrs.get(i, {}).get("evidence_digest"), adrs.get(i, {}).get("revision")] for i in gate["required_adrs"]],
           "cases": [[i, cases.get(i)] for i in gate["required_cases"]],
           "drills": [[i, drills.get(i)] for i in gate["required_drills"]]}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _utc(s) -> bool:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return False
    return t.tzinfo is not None and t.utcoffset() == dt.timedelta(0)


def approval_problems(gate: dict, a: dict | None, digest: str, build: str) -> list[str]:
    if a is None:
        return ["no signed approval record"]
    out = []
    if not (isinstance(a.get("approver"), str) and a["approver"].strip()):
        out.append("approval has no named approver")
    if a.get("role") not in gate["signoff_roles"]:
        out.append(f"approver role must be one of {gate['signoff_roles']}")
    if not _utc(a.get("approved_at_utc")):
        out.append("approval time is not a UTC ISO-8601 timestamp")
    if a.get("build_commit") != build:
        out.append("approval is for a different build commit than the evidence")
    if not (isinstance(a.get("evidence_digest"), str) and HEX64.match(a["evidence_digest"])):
        out.append("approval has no evidence digest")
    elif a["evidence_digest"] != digest:
        out.append("evidence has changed since it was approved (digest mismatch)")
    return out


def decide(*, adr: dict, report: dict, drills: dict, traceability: dict, gates: dict, approvals: dict) -> dict:
    """drills: runbook id -> PASS|FAIL. Returns {decision, gates:{id:{open, blockers}}, global_blockers}."""
    adrs = {d["decision_id"]: d for d in adr.get("decisions", [])}
    cases = {c["id"]: c["status"] for c in report.get("cases", [])}
    build = report.get("build_commit", "unknown")
    appr: dict[str, dict] = {}
    for a in approvals.get("approvals", []):
        if isinstance(a, dict) and isinstance(a.get("gate_id"), str):
            appr[a["gate_id"]] = a                     # latest record per gate supersedes
    glob = []
    if build in ("", "unknown", None):
        glob.append("evidence report has no build commit")
    if report.get("problems"):
        glob.append("evidence report has mapping problems: " + "; ".join(report["problems"]))
    not_acc = [t["id"] for t in traceability.get("tickets", []) if t.get("status") != "ACCEPTED"]
    if not_acc:
        glob.append(f"{len(not_acc)} traceability tickets are not ACCEPTED ({', '.join(not_acc[:6])}{'...' if len(not_acc) > 6 else ''})")
    out = {}
    for g in gates["gates"]:
        b = []
        for i in g["required_adrs"]:
            d = adrs.get(i)
            if d is None:
                b.append(f"{i}: missing from the ADR register")
            elif d.get("status") != "APPROVED":
                b.append(f"{i}: {d.get('status')}")
            elif not (d.get("approved_by") and d.get("evidence_digest") and d.get("recorded_at_utc")):
                b.append(f"{i}: APPROVED without approver, time and evidence digest")
        for i in g["required_cases"]:
            if cases.get(i) not in ("AUTOMATED_PASS", "PASS"):
                b.append(f"{i}: {cases.get(i, 'MISSING')}")
        for i in g["required_drills"]:
            if drills.get(i) != "PASS":
                b.append(f"drill {i}: {drills.get(i, 'NOT_RUN')}")
        digest = gate_digest(g, adr, report, drills)
        b += approval_problems(g, appr.get(g["id"]), digest, build)
        out[g["id"]] = {"open": not b, "blockers": b, "digest": digest}
    go = not glob and all(v["open"] for v in out.values())
    return {"decision": "GO" if go else "NO-GO", "global_blockers": glob, "gates": out}


def load_drills(directory: str | Path | None) -> dict:
    out = {}
    if directory and Path(directory).is_dir():
        for p in sorted(Path(directory).glob("RB-*.json")):
            try:
                d = _j(p)
                if d.get("runbook") == p.stem:
                    out[p.stem] = d.get("result") if d.get("schema") == "evidox-drill-packet/1" else "INVALID"
            except (OSError, ValueError):
                out[p.stem] = "INVALID"
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evidox-release-gate")
    ap.add_argument("--evidence", required=True, help="report from evidence.py --out")
    ap.add_argument("--drills", help="directory of drill packets")
    ap.add_argument("--adr", default=str(GOV / "adr_register.json"))
    ap.add_argument("--approvals", default=str(GOV / "approvals.json"))
    ap.add_argument("--digests", action="store_true", help="print each gate's evidence digest (what a signer approves)")
    a = ap.parse_args(argv)
    r = decide(adr=_j(a.adr), report=_j(a.evidence), drills=load_drills(a.drills), traceability=_j(GOV / "traceability.json"),
               gates=_j(GOV / "gates.json"), approvals=_j(a.approvals))
    print(f"DECISION: {r['decision']}")
    for g in r["global_blockers"]:
        print("  GLOBAL:", g)
    for gid, v in r["gates"].items():
        print(f"  {gid}: {'OPEN' if v['open'] else 'CLOSED'}" + (f" digest={v['digest']}" if a.digests else ""))
        for b in v["blockers"][:5]:
            print("      -", b)
        if len(v["blockers"]) > 5:
            print(f"      ... {len(v['blockers']) - 5} more")
    return 0 if r["decision"] == "GO" else 1


if __name__ == "__main__":
    sys.exit(main())
