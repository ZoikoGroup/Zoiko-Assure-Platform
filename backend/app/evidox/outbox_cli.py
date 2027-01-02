"""Operator worker for the handoff outbox: run-once | status | redrive CASE_REF --actor NAME --reason TEXT.
A real destination adapter (D-05) replaces build_sink(); until then only the mock destination exists.
run-once and redrive change the database, and are refused on any but this installation's own (installation.py)."""
from __future__ import annotations

import argparse
import json
import sys

from . import installation, outbox
from .config import Settings
from .sink import build_sink
from .store import Store, WrongDatabase


def run(argv, settings: Settings | None = None, store: Store | None = None, sink=None) -> int:
    p = argparse.ArgumentParser(prog="evidox-outbox")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run-once"); sub.add_parser("status")
    r = sub.add_parser("redrive"); r.add_argument("case_ref"); r.add_argument("--actor", required=True); r.add_argument("--reason", required=True)
    a = p.parse_args(argv)
    settings = settings or Settings.from_env()
    sink = sink or build_sink(settings)
    if a.cmd == "run-once" and sink is None:
        print("REFUSED: no handoff destination is configured (D-05)", file=sys.stderr); return 2
    try:
        with installation.database(settings, store, changes=a.cmd != "status") as db:
            if a.cmd == "run-once":
                out = outbox.process_due(db, settings, sink)
            elif a.cmd == "status":
                out = outbox.reconcile(db)
            else:
                out = {"redriven": a.case_ref} if outbox.redrive(db, a.case_ref, a.actor, a.reason) else None
    except WrongDatabase as e:
        print(f"REFUSED: {e}", file=sys.stderr); return 2
    if out is None:
        print("REFUSED: nothing to redrive for that case", file=sys.stderr); return 2
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
