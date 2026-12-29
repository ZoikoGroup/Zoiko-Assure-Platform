"""Operator tool for the editorial workflow (WF-KB-01/01B stand-in). Usage: python -m app.evidox.editorial_cli --help

Identity here is asserted on the command line (--actor/--role): it is a controlled operator surface, NOT an
authentication boundary. Separation of duties is still enforced on the names. Binding actors to the existing admin IAM
and exposing the workflow in the restricted admin UI needs a change request against the frozen six-endpoint contract.
Every action is written to evx_editorial_audit. Every command except READS_ONLY changes the database, and is refused on any
but this installation's own (installation.py); faq-show and status change nothing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from . import corpus, editorial, installation
from .config import Settings
from .store import ActiveRelease, FaqRevision, Store, WrongDatabase

SEED = Path(__file__).parent / "governance" / "seed_faq_draft.json"
READS_ONLY = frozenset({"faq-show", "status"})


def _parse(argv):
    p = argparse.ArgumentParser(prog="evidox-editorial")
    p.add_argument("--actor", required=True)
    p.add_argument("--role", required=True, choices=editorial.ROLES)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("import-seed")
    s = sub.add_parser("source-add");      s.add_argument("file", help="JSON file with the add_source_revision arguments")
    for n in ("source-submit", "source-approve"):
        s = sub.add_parser(n); s.add_argument("source_id"); s.add_argument("revision")
        if n == "source-approve": s.add_argument("--reason", required=True)
    s = sub.add_parser("source-revoke");   s.add_argument("source_id"); s.add_argument("revision"); s.add_argument("--reason-code", required=True)
    s = sub.add_parser("faq-edit");        s.add_argument("kb_id"); s.add_argument("--stage"); s.add_argument("--spans", nargs="*")
    for n in ("faq-submit", "faq-show"):
        s = sub.add_parser(n); s.add_argument("kb_id")
    for n in ("faq-approve", "faq-reject"):
        s = sub.add_parser(n); s.add_argument("kb_id"); s.add_argument("--reason", required=True)
    s = sub.add_parser("release-build");   s.add_argument("release_id")
    s = sub.add_parser("release-activate"); s.add_argument("release_id")
    sub.add_parser("release-rollback")
    sub.add_parser("status")
    return p.parse_args(argv)


def run(argv, settings: Settings | None = None, store: Store | None = None) -> int:
    a = _parse(argv)
    settings = settings or Settings.from_env()
    who = editorial.Actor(a.actor, a.role)
    changes = a.cmd not in READS_ONLY
    try:
        with installation.database(settings, store, changes=changes, creates=changes) as db:
            out = _dispatch(db, settings, who, a)
        print(json.dumps(out, indent=1, default=str))
        return 0
    except (editorial.GovernanceError, WrongDatabase) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


def _dispatch(db, settings, who, a):
    c = a.cmd
    if c == "import-seed":
        return {"imported_as_DRAFT": editorial.import_seed(db, who, json.loads(SEED.read_text(encoding="utf-8"))["records"])}
    if c == "source-add":
        d = json.loads(Path(a.file).read_text(encoding="utf-8"))
        for k in ("valid_from", "valid_to"):
            if d.get(k): d[k] = dt.datetime.fromisoformat(d[k].replace("Z", "+00:00"))
        r = editorial.add_source_revision(db, settings, who, **d)
        return {"source": f"{r.source_id}:{r.revision}", "state": r.state, "content_sha256": r.content_sha256}
    if c == "source-submit":  editorial.submit_source_revision(db, who, a.source_id, a.revision); return {"ok": True}
    if c == "source-approve": editorial.approve_source_revision(db, who, a.source_id, a.revision, a.reason); return {"ok": True}
    if c == "source-revoke":  return corpus.revoke_source_revision(db, who, a.source_id, a.revision, a.reason_code)
    if c == "faq-edit":       editorial.edit_faq(db, who, a.kb_id, stage=a.stage, span_ids=a.spans); return {"ok": True}
    if c == "faq-submit":     editorial.submit_faq(db, who, a.kb_id); return {"ok": True}
    if c == "faq-approve":    return {"state": editorial.approve_faq(db, who, a.kb_id, a.reason)}
    if c == "faq-reject":     editorial.reject_faq(db, who, a.kb_id, a.reason); return {"ok": True}
    if c == "faq-show":
        f = editorial._faq(db, a.kb_id)
        return {"kb_id": f.kb_id, "revision": f.revision, "state": f.state, "stage": f.capability_stage,
                "approvals": json.loads(f.approvals), "blockers": editorial.faq_blockers(db, f)}
    if c == "release-build":    return {"digest": corpus.build_release(db, settings, who, a.release_id).digest}
    if c == "release-activate": corpus.activate_release(db, settings, who, a.release_id); return {"active": a.release_id}
    if c == "release-rollback": return {"active": corpus.rollback_release(db, settings, who)}
    if c == "status":
        # Asking for the active release writes its row when there is none yet, and this only reads.
        rel = corpus.active_release(db, settings) if db.get(ActiveRelease, 1) else None
        counts: dict[str, int] = {}
        for f in db.query(FaqRevision):
            counts[f.state] = counts.get(f.state, 0) + 1
        return {"active_release": rel.release_id if rel else None, "faq_states": counts,
                "servable_records": len(corpus.servable_records(db, settings)) if rel else 0}


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
