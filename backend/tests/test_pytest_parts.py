"""CI runs this suite as several pytest processes at once (.github/scripts/pytest_parts.py; docs/ci-cd.md). That may change how
long it takes and nothing else: every collected test runs in exactly one part, the joined report says what one run would have
said, no part gets a database that is not its own, and a part that fails or dies fails the run.

The script is run here as CI runs it, as a command, over small suites written by the test, with the real gate
(junit_gate.py) after it. No application, no database: the URLs below lead nowhere and nothing connects to them.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / ".github" / "scripts"
OWNER, RUNTIME = "ZA_TEST_DATABASE_ADMIN_URL", "ZA_TEST_DATABASE_URL"
MADE_UP = "not-a-real-password"

_spec = importlib.util.spec_from_file_location("pytest_parts", SCRIPTS / "pytest_parts.py")
pytest_parts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pytest_parts)


@pytest.fixture
def suite(tmp_path):
    """suite({"test_a": source, ...}) writes the files and collects them; .parts(n, env) runs them in n parts, and .gate()
    puts the joined report through the gate with the collection listing, as CI does. Both return (exit code, output)."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith((OWNER, RUNTIME)) and k != "GITHUB_STEP_SUMMARY"}
    listing, report = tmp_path / "collected.txt", tmp_path / "out" / "report.xml"

    def run(*args, env=None):
        r = subprocess.run([sys.executable, *map(str, args)], cwd=tmp_path, env={**clean, "PYTHONIOENCODING": "utf-8", **(env or {})},
                           capture_output=True, text=True, encoding="utf-8", timeout=120)
        return r.returncode, r.stdout + r.stderr

    class Suite:
        def __call__(self, files):
            (tmp_path / "tests").mkdir()
            for name, source in files.items():
                (tmp_path / "tests" / f"{name}.py").write_text(source, encoding="utf-8")
            listing.write_text(run("-m", "pytest", "tests", "--collect-only", "-q", "-p", "no:cacheprovider")[1], encoding="utf-8")

        def parts(self, n, env=None):
            return run(SCRIPTS / "pytest_parts.py", "--parts", n, "--collected", listing, "--junitxml", report, "--", "-p",
                       "no:cacheprovider", env=env)

        def gate(self, *args):
            return run(SCRIPTS / "junit_gate.py", "--report", report, "--collected", listing, *args)

        def results(self, path=report):
            kinds = ("failure", "error", "skipped")
            return sorted((c.get("classname"), c.get("name"), next((k for k in kinds if c.find(k) is not None), "passed"))
                          for c in ET.parse(path).getroot().iter("testcase"))

        def in_one_run(self):
            run("-m", "pytest", "tests", "-p", "no:cacheprovider", f"--junitxml={tmp_path / 'one.xml'}")
            return self.results(tmp_path / "one.xml")

    return Suite()


@pytest.mark.parametrize("counts, parts", [
    ([5] * 40, 4), ([1, 1, 1, 90, 1, 1, 1], 4), (list(range(1, 60)), 4), ([3, 200, 7], 2), ([1, 1], 4), ([9], 4)])
def test_every_file_is_in_exactly_one_part_and_they_keep_their_order(counts, parts):
    files = [f"tests/test_{i:03}.py" for i in range(len(counts))]
    listing = "".join(f"{f}::test_x[{n}-a.py::b]\n" for f, count in zip(files, counts) for n in range(count))
    out = pytest_parts.split(listing + f"\n{sum(counts)} tests collected in 1.23s\n", parts)
    assert [f for part in out for f in part] == files and all(out) and len(out) <= parts
    # No part is longer than its even share by more than the largest file.
    size = dict(zip(files, counts))
    assert max(sum(size[f] for f in part) for part in out) <= sum(counts) / parts + max(counts)


def test_a_run_in_parts_reports_what_one_run_reports(suite):
    suite({"test_a": "import pytest\n@pytest.mark.parametrize('v', ['x', 'a\\nb', '<&\"é'])\ndef test_v(v): pass\n",
           "test_b": "import pytest\ndef test_s(): pytest.skip('PostgreSQL-only')\ndef test_ok(): pass\n",
           "test_c": "class TestC:\n    def test_in_class(self): pass\n"})
    code, out = suite.parts(3)
    assert code == 0, out
    assert "3 test files in 3 parts at once" in out and out.count(" tests, ") == 3
    assert suite.results() == suite.in_one_run() and len(suite.results()) == 6
    code, out = suite.gate("--allow-skip-reason", "PostgreSQL-only", "--require", "test_a=3")
    assert code == 0, out


def test_a_failure_in_one_part_fails_the_run_and_is_in_the_report(suite):
    suite({"test_a": "def test_ok(): pass\n", "test_b": "def test_no(): assert 1 == 2\n", "test_c": "def test_ok(): pass\n"})
    code, out = suite.parts(3)
    assert code == 1 and "part 2: 1 files, 1 tests" in out and "FAILED (exit code 1)" in out, out
    assert suite.results() == [("tests.test_a", "test_ok", "passed"), ("tests.test_b", "test_no", "failure"),
                               ("tests.test_c", "test_ok", "passed")]
    assert suite.gate()[0] == 1


def test_a_part_that_dies_fails_the_run_and_the_gate_names_its_tests(suite):
    suite({"test_a": "def test_ok(): pass\n", "test_b": "import os\ndef test_first(): pass\ndef test_dies(): os._exit(0)\n"})
    code, out = suite.parts(2)  # it exits with 0, as a crash may
    assert code == 1 and "FAILED (exit code 0, no report)" in out, out
    code, out = suite.gate()
    assert code == 1 and "2 collected test(s) did not run: tests/test_b.py::test_dies, tests/test_b.py::test_first" in out


def test_on_postgresql_every_part_gets_its_own_database_and_no_other(suite):
    def urls(port):
        return [(OWNER, f"postgresql+psycopg://assure:{MADE_UP}@127.0.0.1:{port}/assure_test"),
                (RUNTIME, f"postgresql+psycopg://assure_app:{MADE_UP}@127.0.0.1:{port}/assure_test")]
    check = "import os\ndef test_mine():\n    assert sorted((k, v) for k, v in os.environ.items() if k.startswith('ZA_TEST_DATABASE_')) == {!r}\n"
    own = [urls(1), urls(2)]
    suite({"test_a": check.format(own[0]), "test_b": check.format(own[1])})
    env = dict(own[0]) | {f"{k}_2": v for k, v in own[1]}
    code, out = suite.parts(2, env)
    assert code == 0, out

    same_server = env | {f"{OWNER}_2": env[OWNER], f"{RUNTIME}_2": env[RUNTIME]}
    for bad, why in ((dict(own[0]), "Part 2 has no PostgreSQL database"), (same_server, "on the same PostgreSQL server")):
        code, out = suite.parts(2, bad)
        assert code == 1 and why in out and "No test ran." in out and "[1]" not in out and MADE_UP not in out, out


def test_an_empty_listing_runs_nothing_and_fails(suite):
    suite({"test_a": "x = 1\n"})
    code, out = suite.parts(2)
    assert code == 1 and "names no tests. No test ran." in out
