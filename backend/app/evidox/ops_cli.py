"""Operator tool for the restricted operations surface (BLD-023). The WF-OPS-01 admin screen is NOT built: it would have the
tenant admin backend call the internal API on an operator's behalf, which needs a change request (service identity, role
mapping) under D-01. Until then operators use this CLI, which calls the real internal endpoints O-01/O-02 over HTTPS with a
service key from the environment (EVIDOX_OPS_KEY), so every action goes through the same server-side authorisation and audit.

    python -m app.evidox.ops_cli --base https://... health
    python -m app.evidox.ops_cli --base https://... disable-generation --incident INC-0001 --reason provider_incident
    python -m app.evidox.ops_cli metrics            # aggregate counters from the local database (needs the DB role; only reads)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def _http(method: str, url: str, headers: dict, body: dict | None):
    req = urllib.request.Request(url, method=method, headers={**headers, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:                      # noqa: S310 (operator-supplied https base)
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def _https_or_this_machine(base: str) -> bool:
    """The key goes to this host. `http://localhost.example.org` and `http://localhost@example.org` are not this machine."""
    try:
        u = urlsplit(base)
        return bool(u.hostname) and (u.scheme == "https" or u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"))
    except ValueError:
        return False


def run(argv, transport=_http, env=None) -> int:
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(prog="evidox-ops")
    p.add_argument("--base", default=env.get("EVIDOX_OPS_BASE", ""))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health"); sub.add_parser("metrics")
    d = sub.add_parser("disable-generation")
    d.add_argument("--incident", required=True)
    d.add_argument("--reason", required=True, choices=["verification_integrity_issue", "provider_incident", "source_incident", "cost_abuse", "other"])
    a = p.parse_args(argv)
    if a.cmd == "metrics":
        from .config import Settings
        from .store import WrongDatabase
        from . import installation, telemetry
        try:
            with installation.database(Settings.from_env(), changes=False) as db:
                out = telemetry.summary(db)
        except WrongDatabase as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 2
        print(json.dumps(out, indent=1))
        return 0
    key = env.get("EVIDOX_OPS_KEY", "")
    if not a.base or not key:
        print("REFUSED: set --base (or EVIDOX_OPS_BASE) and EVIDOX_OPS_KEY", file=sys.stderr)
        return 2
    if not _https_or_this_machine(a.base):
        print("REFUSED: the operations base URL must be https", file=sys.stderr)
        return 2
    h = {"Authorization": f"Bearer {key}"}
    base = a.base.rstrip("/")
    if a.cmd == "health":
        status, js = transport("GET", base + "/internal/v1/evidox/health", h, None)
    else:
        status, js = transport("POST", base + "/internal/v1/evidox/disable-generation", h,
                               {"incident_id": a.incident, "reason_code": a.reason, "requested_state": "disabled"})
    print(json.dumps({"http_status": status, "response": js}, indent=1))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
