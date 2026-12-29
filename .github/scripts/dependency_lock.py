#!/usr/bin/env python3
"""Writes the lock of the packages that CI tested, with the SHA-256 of the very files it installed.

`pip freeze` names versions only, so a release installed from it takes whatever file the index serves under that version on
the day. pip's own installation report says which file each package came from, and its hash; `pip install --require-hashes`
then accepts nothing else. The lock must name exactly what `pip freeze` finds installed, or none is written.

    python -m pip install --report report.json -r requirements.txt && python -m pip freeze > freeze.txt
    python dependency_lock.py --report report.json --freeze freeze.txt --out lock.txt

Tested by backend/tests/test_dependency_lock.py."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


def pin(name: str, version: str) -> str:
    return f"{re.sub(r'[-_.]+', '-', name).lower()}=={version}"


def lock(report: dict, freeze: str) -> str:
    hashes = {}
    for item in report["install"]:
        key = pin(item["metadata"]["name"], item["metadata"]["version"])
        sha = ((item["download_info"].get("archive_info") or {}).get("hashes") or {}).get("sha256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError(f"{key}: the installation report has no SHA-256 for it")
        hashes[key] = sha
    lines = [line.strip() for line in freeze.splitlines() if line.strip() and not line.startswith("#")]
    if odd := [line for line in lines if not re.fullmatch(r"[\w.-]+==[\w.!+-]+", line)]:
        raise ValueError(f"not a released package with a version: {odd[0]}")
    installed = {pin(*line.split("==")) for line in lines}
    if not installed or installed != set(hashes):
        raise ValueError("what is installed is not what the report says was installed: "
                         + (", ".join(sorted(installed ^ set(hashes))) or "nothing is"))
    return "".join(f"{key} --hash=sha256:{hashes[key]}\n" for key in sorted(hashes))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("report", "freeze", "out"):
        ap.add_argument(f"--{name}", required=True, type=Path)
    args = ap.parse_args()
    try:
        text = lock(json.loads(args.report.read_text(encoding="utf-8")), args.freeze.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"::error title=Dependency lock::{type(e).__name__}: {e}")
        return 1
    args.out.write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(text.splitlines())} packages, each with the hash of the file that was installed: {args.out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
