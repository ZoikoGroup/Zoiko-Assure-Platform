"""The CI gate over pytest reports (.github/scripts/junit_gate.py; docs/ci-cd.md) refuses every run that proves nothing.

pytest exits 0 when tests are skipped, so this gate is what turns "the PostgreSQL proofs did not run" into a red job (CTO
directive ZA-CTO-RESP-2026-12-22, "Enforcement for every floor": "Fail on missing, skipped, xfail or deselected mandatory
cases"). It is run here as CI runs it, as a command, over small reports written by the test, and once over a report and a
collection listing that pytest itself wrote. No application, no database.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

GATE = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "junit_gate.py"
SQLITE = "requires PostgreSQL"
BODY = {"passed": "", "failed": '<failure message="no"/>', "error": '<error message="no"/>'}


@pytest.fixture
def gate(tmp_path):
    """gate(cases, *args) writes a report of (classname, name, status) cases and runs the gate over it: (exit code,
    summary JSON, output). A status outside BODY is the reason of a skip."""
    def run(cases, *args, report=None, env=None):
        path = tmp_path / "report.xml"
        if report is None:
            report = "<testsuites><testsuite>" + "".join(
                f"<testcase classname={quoteattr(c)} name={quoteattr(n)}>"
                f"{BODY[s] if s in BODY else f'<skipped message={quoteattr(s)}/>'}</testcase>" for c, n, s in cases
            ) + "</testsuite></testsuites>"
        if cases is not None or report:
            path.write_text(report, encoding="utf-8")
        summary = tmp_path / "out" / "summary.json"
        summary.unlink(missing_ok=True)
        clean = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
        r = subprocess.run([sys.executable, str(GATE), "--report", str(path), "--summary-json", str(summary), *args],
                           env={**clean, "PYTHONIOENCODING": "utf-8", **(env or {})}, capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
        return r.returncode, json.loads(summary.read_text(encoding="utf-8")) if summary.exists() else None, r.stdout + r.stderr
    run.path = tmp_path / "report.xml"
    run.dir = tmp_path
    return run


RLS = [("tests.test_rls", "test_a", "passed"), ("tests.test_rls", "test_b", "passed")]


def test_a_complete_run_passes_and_records_every_result(gate):
    code, summary, _ = gate(RLS, "--require", "test_rls=2", "--no-skips", "--context", "commit=abc", "--context", "roles=a=b")
    assert code == 0 and summary["gate"] == "PASS" and summary["problems"] == []
    assert summary["tests"] == {"tests/test_rls.py::test_a": "passed", "tests/test_rls.py::test_b": "passed"}
    assert summary["context"] == {"commit": "abc", "roles": "a=b"}
    assert summary["required"] == [{"module": "test_rls", "passed": 2, "ran": 2, "needed": 2}]


@pytest.mark.parametrize("cases, args, problem", [
    pytest.param([*RLS, ("tests.test_x", "test_c", "failed")], [], "1 test(s) failed or errored", id="failure"),
    pytest.param([*RLS, ("tests.test_x", "test_c", "error")], [], "1 test(s) failed or errored", id="error"),
    pytest.param(RLS, ["--require", "test_rls=3"], "test_rls: 2 passed of 2 run, 3 required", id="below-the-floor"),
    pytest.param([*RLS, ("tests.test_rls", "test_c", SQLITE)], ["--require", "test_rls=2"],
                 "test_rls: 2 passed of 3 run", id="floor-met-but-one-skipped"),
    pytest.param(RLS, ["--require", "test_gone=1"], "test_gone: 0 passed of 0 run", id="module-disappeared"),
    pytest.param([("tests.test_rls_coverage", "test_a", "passed")], ["--require", "test_rls=1"],
                 "test_rls: 0 passed of 0 run", id="a-longer-module-name-does-not-count"),
    pytest.param([*RLS, ("tests.test_x", "test_c", SQLITE)], ["--no-skips"], "1 test(s) skipped", id="skip"),
    pytest.param([*RLS, ("tests.test_x", "test_c", "flaky")], ["--allow-skip-reason", SQLITE],
                 "1 test(s) skipped for an unexpected reason", id="other-skip-reason"),
    pytest.param([], [], "the report contains no tests", id="empty-report"),
])
def test_a_run_that_proves_less_fails(gate, cases, args, problem):
    code, summary, out = gate(cases, *args)
    assert code == 1 and summary["gate"] == "FAIL", out
    assert len(summary["problems"]) == 1 and summary["problems"][0].startswith(problem), summary["problems"]


def test_only_the_named_skip_reason_is_tolerated(gate):
    code, summary, _ = gate([*RLS, ("tests.test_x", "test_c", SQLITE)], "--allow-skip-reason", SQLITE)
    assert code == 0 and (summary["passed"], summary["skipped"]) == (2, 1)


@pytest.mark.parametrize("report, problem", [(None, "no test report at"), ("<testsuites><test", "unreadable test report")],
                         ids=["missing", "cut-short"])
def test_a_missing_or_unreadable_report_fails(gate, report, problem):
    code, summary, _ = gate(None, report=report or "")
    assert code == 1 and summary["problems"][0].startswith(problem) and summary["total"] == 0


@pytest.mark.parametrize("listing, problem", [
    pytest.param("tests/test_rls.py::test_a\ntests/test_rls.py::test_b\n\n2 tests collected in 0.1s\n", None, id="same"),
    pytest.param("tests/test_rls.py::test_a\ntests/test_rls.py::test_b\ntests/test_rls.py::test_c\n",
                 "1 collected test(s) did not run: tests/test_rls.py::test_c", id="one-did-not-run"),
    pytest.param("tests/test_rls.py::test_a\n", "1 test(s) ran that were not collected: tests/test_rls.py::test_b", id="one-extra"),
    pytest.param("tests/test_rls.py::test_a\ntests/test_rls.py::test_b\n\n2/3 tests collected (1 deselected) in 0.1s\n",
                 "tests were deselected at collection", id="deselected"),
    pytest.param(None, "no collection listing at", id="no-listing"),
])
def test_every_collected_test_must_have_run(gate, listing, problem):
    path = gate.dir / "collected.txt"
    if listing is not None:
        path.write_text(listing, encoding="utf-8")
    code, summary, _ = gate(RLS, "--collected", str(path))
    if problem is None:
        assert (code, summary["problems"]) == (0, [])
    else:
        assert code == 1 and len(summary["problems"]) == 1 and summary["problems"][0].startswith(problem), summary["problems"]


def test_an_empty_collection_listing_fails(gate):
    path = gate.dir / "collected.txt"
    path.write_text("no tests collected in 0.1s\n", encoding="utf-8")
    code, summary, _ = gate(RLS, "--collected", str(path))
    assert code == 1 and summary["problems"][0] == "the collection listing names no tests"


def test_a_random_token_in_a_test_id_is_matched_by_count_not_by_value(gate):
    """Collection and execution are two processes, so a parameter built from secrets.token_hex differs between them."""
    path = gate.dir / "collected.txt"
    path.write_text("tests/test_x.py::test_c[t-ab12cd]\ntests/test_x.py::test_c[t-0011ff]\n", encoding="utf-8")
    ran = [("tests.test_x", "test_c[t-999999]", "passed"), ("tests.test_x", "test_c[t-beefed]", "passed")]
    assert gate(ran, "--collected", str(path))[0] == 0
    code, summary, _ = gate(ran[:1], "--collected", str(path))
    assert code == 1 and summary["problems"][0].startswith("1 collected test(s) did not run")


def test_pytests_own_report_and_listing_agree(gate):
    """The IDs this gate rebuilds from a report are the ones `pytest --collect-only -q` prints: classes, parameters with
    dots, slashes and brackets, and subdirectories included. An xfail that passes is a failure under CI's strict setting."""
    root = gate.dir / "suite"
    (root / "tests" / "sub").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "test_one.py").write_text(
        "import pytest\n"
        "class TestGroup:\n    def test_in_class(self): pass\n"
        "@pytest.mark.parametrize('v', ['a.b', 'x/y', '[z]', 'p q'])\ndef test_values(v): pass\n", encoding="utf-8")
    (root / "tests" / "sub" / "test_two.py").write_text("def test_nested(): pass\n", encoding="utf-8")

    def pytest_run(*args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
        return subprocess.run([sys.executable, "-m", "pytest", "tests", "-p", "no:cacheprovider", *args], cwd=root, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)
    listing = gate.dir / "collected.txt"
    listing.write_text(pytest_run("--collect-only", "-q").stdout, encoding="utf-8")
    assert pytest_run(f"--junitxml={gate.path}").returncode == 0
    report = gate.path.read_text(encoding="utf-8")
    args = ("--collected", str(listing), "--require", "test_one=5", "--require", "test_two=1", "--no-skips")
    code, summary, out = gate(None, *args, report=report)
    assert code == 0 and summary["passed"] == 6, out

    with (root / "tests" / "test_one.py").open("a", encoding="utf-8") as fh:
        fh.write("@pytest.mark.xfail(reason='known')\ndef test_fixed_meanwhile(): pass\n")
    assert pytest_run(f"--junitxml={gate.path}", "-o", "xfail_strict=true").returncode == 1
    code, summary, _ = gate(None, report=gate.path.read_text(encoding="utf-8"))
    assert code == 1 and summary["failed"] == 1


def test_database_passwords_are_removed_from_the_report_before_it_is_uploaded(gate):
    password = "s3cret-owner-password"
    report = (f'<testsuites><testsuite><testcase classname="tests.test_rls" name="test_a"><system-out>postgresql://assure:'
              f'{password}@127.0.0.1/x and {password}</system-out></testcase></testsuite></testsuites>')
    code, _, out = gate(None, "--redact-env", "GATE_TEST_URL", "--redact-env", "GATE_TEST_UNSET", report=report,
                        env={"GATE_TEST_URL": f"postgresql+psycopg://assure:{password}@127.0.0.1/x"})
    assert code == 0 and password not in out and "Redacted 2 credential occurrence(s)" in out
    assert password not in gate.path.read_text(encoding="utf-8")
