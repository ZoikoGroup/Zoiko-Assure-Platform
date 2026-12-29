"""A release installs the very files CI tested (.github/scripts/dependency_lock.py; production readiness, 28 December 2026).
The lock was `pip freeze`: versions without hashes."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / ".github"
A, B = "a" * 64, "b" * 64


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("dependency_lock_under_test", ROOT / "scripts" / "dependency_lock.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def item(name, version, **archive):
    return {"metadata": {"name": name, "version": version}, "download_info": {"url": "https://index.invalid/x.whl",
                                                                              "archive_info": archive}}


REPORT = {"install": [item("PyYAML", "6.0.2", hashes={"sha256": B}), item("typing_extensions", "4.12.2", hashes={"sha256": A})]}


def test_every_installed_package_with_its_hash(script):
    assert script.lock(REPORT, "PyYAML==6.0.2\ntyping-extensions==4.12.2\n") == (
        f"pyyaml==6.0.2 --hash=sha256:{B}\ntyping-extensions==4.12.2 --hash=sha256:{A}\n")


@pytest.mark.parametrize("report, freeze, why", [
    pytest.param(REPORT, "PyYAML==6.0.2\n", "typing-extensions==4.12.2", id="reported-but-gone"),
    pytest.param(REPORT, "PyYAML==6.0.2\ntyping-extensions==4.12.2\nleft-over==1.0\n", "left-over==1.0", id="installed-before"),
    pytest.param(REPORT, "PyYAML==6.0.1\ntyping-extensions==4.12.2\n", "pyyaml==6.0.1", id="another-version"),
    pytest.param(REPORT, "PyYAML @ file:///tmp/x\n", "not a released package", id="from-a-folder"),
    pytest.param(REPORT, "-e git+https://index.invalid/x#egg=x\n", "not a released package", id="editable"),
    pytest.param({"install": [item("x", "1")]}, "x==1\n", "no SHA-256", id="no-hash"),
    pytest.param({"install": [item("x", "1", hashes={"sha256": "a" * 63})]}, "x==1\n", "no SHA-256", id="cut-hash"),
    pytest.param({"install": [item("x", "1", hashes={"md5": "a" * 32})]}, "x==1\n", "no SHA-256", id="weak-hash"),
    pytest.param({"install": []}, "", "nothing is", id="nothing"),
])
def test_no_lock_for_anything_else(script, report, freeze, why):
    with pytest.raises(ValueError, match=None) as e:
        script.lock(report, freeze)
    assert why in str(e.value)


def test_a_refusal_writes_nothing(script, tmp_path, monkeypatch, capsys):
    report, freeze, out = tmp_path / "r.json", tmp_path / "f.txt", tmp_path / "lock.txt"
    monkeypatch.setattr(sys, "argv", ["x", "--report", str(report), "--freeze", str(freeze), "--out", str(out)])
    freeze.write_text("PyYAML==6.0.2\ntyping-extensions==4.12.2\n")
    for bad in ("", "{}", "[]", '{"install": [{}]}'):
        report.write_text(bad)
        assert script.main() == 1 and not out.exists() and "::error" in capsys.readouterr().out
    report.write_text(json.dumps(REPORT))
    assert script.main() == 0 and out.read_bytes().count(b"--hash=sha256:") == 2 and b"\r" not in out.read_bytes()


def test_ci_makes_the_lock_and_the_deployment_insists_on_it():
    ci = (ROOT / "workflows" / "ci.yml").read_text(encoding="utf-8")
    deploy = (ROOT / "workflows" / "deploy-environment.yml").read_text(encoding="utf-8")
    assert "dependency_lock.py" in ci and "pip freeze > \"$RUNNER_TEMP/lock/" not in ci
    [install] = [s for s in deploy.split("- name: ") if s.startswith("Prepare migration tool")]
    assert "--require-hashes" in install and "--only-binary :all:" in install and "--no-deps" in install
