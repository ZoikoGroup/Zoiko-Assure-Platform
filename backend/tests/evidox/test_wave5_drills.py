"""BLD-026: every runbook has a scripted technical drill that passes on the synthetic mock environment, and a drill that
cannot prove its assertions reports FAIL (never a silent pass)."""
import json

import pytest

from app.evidox import drills


@pytest.mark.parametrize("rb", list(drills.DRILLS))
def test_drill_passes_and_packet_is_honest(rb, tmp_path):
    p = drills.run_drill(rb, tmp_path)
    assert p["result"] == "PASS", [s for s in p["steps"] if not s["ok"]]
    assert p["environment"] == "synthetic-mock" and p["staging_evidence"] is False and len(p["steps"]) >= 2
    assert all(s["t_utc"] and s["actor"] and s["action"] for s in p["steps"])
    blob = json.dumps(p)
    for secret in (drills.READ_KEY, drills.INCIDENT_KEY, "drill.visitor@example.com"):
        assert secret not in blob                               # packets are shareable


def test_every_catalogue_runbook_has_a_drill():
    from app.evidox import evidence
    assert {r["id"] for r in evidence._load("test_catalogue.json")["runbooks"]} == set(drills.DRILLS)


def test_a_failing_assertion_or_crash_is_a_fail(tmp_path, monkeypatch):
    def broken(d):
        d.step("x", "a", "b", False)
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    monkeypatch.setitem(drills.DRILLS, "RB-01", broken)
    assert drills.run_drill("RB-01", tmp_path / "a")["result"] == "FAIL"

    def crash(d):
        raise RuntimeError("boom")
    monkeypatch.setitem(drills.DRILLS, "RB-01", crash)
    assert drills.run_drill("RB-01", tmp_path / "b")["result"] == "FAIL"


def test_cli_writes_packets(tmp_path):
    assert drills.main(["--out", str(tmp_path / "o"), "RB-07"]) == 0
    assert json.loads((tmp_path / "o" / "RB-07.json").read_text(encoding="utf8"))["result"] == "PASS"
