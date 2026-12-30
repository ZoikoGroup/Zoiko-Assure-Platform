#!/usr/bin/env python3
"""Runs the backend suite as several pytest processes at once and joins their reports into one (see docs/ci-cd.md).

From backend/:

    python -m pytest tests --collect-only -q > LIST
    python ../.github/scripts/pytest_parts.py --parts 4 --collected LIST --junitxml REPORT -- [pytest arguments]

One pytest process uses one processor, however many the machine has. The files that LIST names keep their order and are cut
into consecutive parts with about as many tests each. A file is never divided. Every part has a database of its own:

  * SQLite: tests/conftest.py makes one for each process;
  * PostgreSQL, when ZA_TEST_DATABASE_URL is set: part 1 uses ZA_TEST_DATABASE_URL and ZA_TEST_DATABASE_ADMIN_URL, part 2
    the same names followed by _2, and so on. Each must be on a server of its own, because the tests change roles, which
    belong to a whole server.

It does not decide whether the run is good: junit_gate.py does, from the joined report. Given the same LIST (--collected),
that gate fails when any test did not run. The exit code here is 0 only when every part's was. Standard library only.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

DATABASE = ("ZA_TEST_DATABASE_URL", "ZA_TEST_DATABASE_ADMIN_URL")


def split(listing: str, parts: int) -> list[list[str]]:
    """The files of the collected tests, in order, as at most `parts` consecutive lists with about as many tests each."""
    tests = Counter(line.strip().split("::")[0] for line in listing.splitlines() if ".py::" in line)
    out: list[list[str]] = [[] for _ in range(parts)]
    before, total = 0, sum(tests.values())
    for file, count in tests.items():
        out[(2 * before + count - 1) * parts // (2 * total)].append(file)  # the part its middle test falls in
        before += count
    return [files for files in out if files]


def environments(parts: int) -> list[dict[str, str]]:
    """What each part runs with. On PostgreSQL: its own two URLs, under the names tests/conftest.py reads, and no other's."""
    shared = {k: v for k, v in os.environ.items() if not re.fullmatch(rf"({'|'.join(DATABASE)})_\d+", k)}
    if not os.environ.get(DATABASE[0]):
        return [shared] * parts
    out, servers = [], set()
    for part in range(1, parts + 1):
        names = [name if part == 1 else f"{name}_{part}" for name in DATABASE]
        urls = [os.environ.get(name, "") for name in names]
        if not all(urls):
            sys.exit(f"Part {part} has no PostgreSQL database: set {' and '.join(names)}. No test ran.")
        servers.add(urlsplit(urls[1]).netloc.rpartition("@")[2])
        out.append({**shared, **dict(zip(DATABASE, urls))})
    if len(servers) < parts:
        sys.exit("Two parts are on the same PostgreSQL server. The tests change roles, which belong to a whole server, so "
                 "each part needs a server of its own. No test ran.")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--parts", type=int, required=True)
    ap.add_argument("--collected", type=Path, required=True, metavar="LIST")
    ap.add_argument("--junitxml", type=Path, required=True, metavar="REPORT")
    ap.add_argument("pytest_args", nargs="*")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")

    parts = split(args.collected.read_text(encoding="utf-8"), args.parts)
    if not parts:
        sys.exit(f"{args.collected} names no tests. No test ran.")
    envs = environments(len(parts))
    print(f"{sum(map(len, parts))} test files in {len(parts)} parts at once, on {os.cpu_count()} processors", flush=True)

    started, took = time.monotonic(), {}

    def follow(part: int, process: subprocess.Popen) -> None:
        for line in process.stdout:
            print(f"[{part}] {line.rstrip()}", flush=True)
        process.wait()
        took[part] = time.monotonic() - started

    joined, failed = ET.Element("testsuites"), False
    with tempfile.TemporaryDirectory(prefix="za-parts-") as folder:  # never uploaded: only the joined report is redacted
        reports = [Path(folder, f"{part}.xml") for part in range(1, len(parts) + 1)]
        running: list[subprocess.Popen] = []
        try:
            for files, env, report in zip(parts, envs, reports):
                running.append(subprocess.Popen(
                    [sys.executable, "-m", "pytest", *files, *args.pytest_args, f"--junitxml={report}"], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"))
            followers = [threading.Thread(target=follow, args=(part, p), daemon=True) for part, p in enumerate(running, 1)]
            for f in followers:
                f.start()
            for f in followers:
                f.join()
        finally:  # interrupted, or a part could not start: none is left running
            for p in running:
                if p.poll() is None:
                    p.kill()
        for part, (files, p, report) in enumerate(zip(parts, running, reports), 1):
            try:
                suites = list(ET.parse(report).getroot().iter("testsuite"))
            except (OSError, ET.ParseError):
                suites = []
            joined.extend(suites)
            good = p.returncode == 0 and bool(suites)
            failed |= not good
            print(f"part {part}: {len(files)} files, {sum(int(s.get('tests', 0)) for s in suites)} tests, {took[part]:.0f} s, "
                  + ("passed" if good else f"FAILED (exit code {p.returncode}{'' if suites else ', no report'})"))
    args.junitxml.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(joined).write(args.junitxml, encoding="utf-8", xml_declaration=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
