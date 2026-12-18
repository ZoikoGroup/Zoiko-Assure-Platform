"""BLD-027: the go/no-go is computed. The repository as shipped is NO-GO; only a complete, matching, signed fixture is GO."""
import copy
import json

from app.evidox import evidence, release_gate as rg

SYN = "SYNTHETIC-FIXTURE"


def j(n):
    return rg._j(rg.GOV / n)


def green_report(build="deadbeef"):
    cat, mp = evidence._load("test_catalogue.json"), evidence._load("test_mapping.json")
    res = {t: "pass" for e in mp["map"].values() for t in e.get("tests", [])}
    recs = [{"case_id": c, "result": "PASS", "reviewer": "Synthetic Reviewer", "reviewed_at_utc": "2026-01-01T00:00:00Z",
             "evidence_ref": SYN, "build_commit": build} for c, e in mp["map"].items() if e.get("manual")]
    return evidence.build_report(res, manual={"records": recs}, build_commit=build)


def approved_adr():
    a = copy.deepcopy(j("adr_register.json"))
    for d in a["decisions"]:
        d.update(status="APPROVED", approved_by=["Synthetic Approver"], recorded_at_utc="2026-01-01T00:00:00Z", evidence_digest="a" * 64)
    return a


def fixture(build="deadbeef"):
    rep, adr = green_report(build), approved_adr()
    drills = {f"RB-0{i}": "PASS" for i in range(1, 8)}
    tr = copy.deepcopy(j("traceability.json"))
    for t in tr["tickets"]:
        t["status"] = "ACCEPTED"
    gates = j("gates.json")
    appr = {"approvals": [{"gate_id": g["id"], "approver": "Synthetic Signer", "role": g["signoff_roles"][0], "approved_at_utc": "2026-01-02T00:00:00Z",
                           "build_commit": build, "evidence_digest": rg.gate_digest(g, adr, rep, drills)} for g in gates["gates"]]}
    return dict(adr=adr, report=rep, drills=drills, traceability=tr, gates=gates, approvals=appr)


def test_repository_as_shipped_is_no_go_with_explicit_blockers():
    rep = evidence.build_report({}, build_commit="abc")
    r = rg.decide(adr=j("adr_register.json"), report=rep, drills={}, traceability=j("traceability.json"), gates=j("gates.json"), approvals=j("approvals.json"))
    assert r["decision"] == "NO-GO" and not any(g["open"] for g in r["gates"].values())
    assert any("D-01: OPEN" in b for b in r["gates"]["G02"]["blockers"]) and r["global_blockers"]
    assert j("approvals.json")["approvals"] == []


def test_every_gate_in_the_catalogue_is_defined_and_references_real_ids():
    gates, cat = j("gates.json")["gates"], evidence._load("test_catalogue.json")
    assert [g["id"] for g in gates] == [g["id"] for g in cat["gates"]]
    ids, adrs = set(evidence.catalogue_ids(cat)), {d["decision_id"] for d in j("adr_register.json")["decisions"]}
    for g in gates:
        assert set(g["required_cases"]) <= ids and set(g["required_adrs"]) <= adrs and set(g["required_drills"]) <= {r["id"] for r in cat["runbooks"]}


def test_complete_signed_synthetic_fixture_is_go():
    r = rg.decide(**fixture())
    assert r["decision"] == "GO", r


def test_each_missing_ingredient_blocks():
    base = fixture()
    cases = {}
    f = copy.deepcopy(base); f["adr"]["decisions"][0]["status"] = "OPEN"; cases["open adr"] = f
    f = copy.deepcopy(base); f["adr"]["decisions"][2]["evidence_digest"] = None; cases["adr no evidence"] = f
    f = copy.deepcopy(base); f["drills"]["RB-04"] = "FAIL"; cases["drill fail"] = f
    f = copy.deepcopy(base); f["traceability"]["tickets"][0]["status"] = "IN REVIEW"; cases["ticket"] = f
    f = copy.deepcopy(base); f["approvals"]["approvals"].pop(); cases["missing signature"] = f
    f = copy.deepcopy(base); f["report"]["cases"][0]["status"] = "NOT_RUN"; cases["case not run"] = f
    f = copy.deepcopy(base); f["report"]["build_commit"] = "unknown"; cases["no build"] = f
    for name, f in cases.items():
        assert rg.decide(**f)["decision"] == "NO-GO", name


def test_tampered_or_stale_approvals_do_not_count():
    base = fixture()
    for mut, why in ((lambda a: a.update(evidence_digest="0" * 64), "digest"), (lambda a: a.update(approver=""), "approver"),
                     (lambda a: a.update(role="Intern"), "role"), (lambda a: a.update(approved_at_utc="yesterday"), "time"),
                     (lambda a: a.update(build_commit="other"), "build"), (lambda a: a.update(evidence_digest="xyz"), "format")):
        f = copy.deepcopy(base); mut(f["approvals"]["approvals"][3])
        r = rg.decide(**f)
        assert r["decision"] == "NO-GO" and not r["gates"][f["approvals"]["approvals"][3]["gate_id"]]["open"], why


def test_evidence_changed_after_signing_invalidates_the_signature():
    f = fixture()
    f["report"]["cases"] = [dict(c, status="AUTOMATED_PASS") if c["status"] == "PASS" else c for c in f["report"]["cases"]]
    # PASS->AUTOMATED_PASS leaves the gates open on evidence, but G03's digest input changed -> its signature is stale
    r = rg.decide(**f)
    assert r["decision"] == "NO-GO" and any("digest mismatch" in b for g in r["gates"].values() for b in g["blockers"])


def test_cli_exit_codes_and_digest_listing(tmp_path, capsys):
    rep = tmp_path / "r.json"
    rep.write_text(json.dumps(evidence.build_report({}, build_commit="abc")), encoding="utf8")
    assert rg.main(["--evidence", str(rep), "--digests"]) == 1
    out = capsys.readouterr().out
    assert "DECISION: NO-GO" in out and "digest=" in out
