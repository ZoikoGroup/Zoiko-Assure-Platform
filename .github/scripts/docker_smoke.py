#!/usr/bin/env python3
"""End-to-end check of the Docker stack (docker-compose.yml, docs/docker.md). Used by the `docker` job of ci.yml, and by hand:

    python .github/scripts/docker_smoke.py

It builds the images and runs the stack in a Compose project of its own (PROJECT), with new passwords, the synthetic demo
organisation, and volumes that it deletes at the end. A stack started as documented, its volumes, images and .env are not
touched, but it cannot run at the same time on the same ports: set ZA_FRONTEND_PORT, ZA_API_PORT and ZA_EVIDOX_PORT to
others, or stop it first.

What it shows: the stack refuses to start without passwords, before the migration and as another environment; the images
hold no private file and do not start a deployed environment; owner credential, database, Redis and Evidox stay where they
belong; the frontend's address may call the API and no other; the API works without Redis; and evidence, keys and sessions
are still there when every container has been replaced. Exit 0 only if every check passes. Standard library only; needs
Docker with Compose 2.24 or later. No password is printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROJECT, TAG = "zoiko-assure-smoke", "smoke"
PORTS = {n: os.environ.get(n) or d for n, d in (("ZA_FRONTEND_PORT", "5173"), ("ZA_API_PORT", "8000"), ("ZA_EVIDOX_PORT", "8081"))}
FRONTEND, API = f"http://localhost:{PORTS['ZA_FRONTEND_PORT']}", f"http://localhost:{PORTS['ZA_API_PORT']}"
EVIDOX = f"http://localhost:{PORTS['ZA_EVIDOX_PORT']}"
PROFILES = ("--profile", "redis", "--profile", "evidox", "--profile", "operator")
SECRETS = {n: secrets.token_hex(24) for n in ("ZA_DB_SUPERUSER_PASSWORD", "ZA_DB_OWNER_PASSWORD", "ZA_DB_APP_PASSWORD",
                                              "ZA_REDIS_PASSWORD")} | {"ZA_DEMO_PASSWORD": "Aa1" + secrets.token_hex(16)}
SETTINGS = SECRETS | PORTS | {
    "ZA_IMAGE_TAG": TAG, "ZA_DEMO_MODE": "1", "EVIDOX_PUBLIC_V1_ENABLED": "true",
    "REDIS_URL": f"redis://default:{SECRETS['ZA_REDIS_PASSWORD']}@redis:6379/0"}
# Nothing of the caller's own shell may reach the stack: only what the docker command itself needs.
SHELL = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "EVIDOX_", "REDIS_", "NEXT_PUBLIC_", "GROQ_", "COMPOSE_",
                                                                  "DATABASE_", "POSTGRES_"))}
failed: list[str] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{f': {detail}' if detail else ''}", flush=True)
    if not ok:
        failed.append(name)


def clean(text: str) -> str:
    for value in SECRETS.values():
        text = text.replace(value, "***")
    return text


def run(*command: str, ok: bool = True, env_file: str | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(command, cwd=ROOT, env=SHELL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=900)
    if ok and r.returncode:
        raise RuntimeError(f"{clean(' '.join(command))}: exit {r.returncode}\n{clean(r.stdout + r.stderr)[-3000:]}")
    return r


def http(method: str, url: str, body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def form(fields: dict, content: bytes) -> tuple[bytes, dict]:
    b = uuid.uuid4().hex
    parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="smoke.bin"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n")
    return b"".join(parts) + f"--{b}--\r\n".encode(), {"Content-Type": f"multipart/form-data; boundary={b}"}


def together(*checks) -> list:
    """The results of checks that do not depend on each other, a few at a time: most of the time goes into starting containers."""
    with ThreadPoolExecutor(4) as pool:
        return [f.result() for f in [pool.submit(c) for c in checks]]


def main(env_file: Path) -> None:
    def compose(*args: str, ok: bool = True) -> subprocess.CompletedProcess:
        return run("docker", "compose", "--env-file", str(env_file), "-p", PROJECT, *PROFILES, *args, ok=ok)

    def inside(service: str, *command: str, ok: bool = True) -> subprocess.CompletedProcess:
        return compose("exec", "-T", service, *command, ok=ok)

    # ---- the configuration
    blank = env_file.with_name("blank.env")
    blank.write_text("")
    r = run("docker", "compose", "--env-file", str(blank), "config", "-q", ok=False)
    record("no password has a default", r.returncode != 0 and "is missing a value" in r.stderr)
    services = json.loads(compose("config", "--format", "json").stdout)["services"]
    published = {n: s.get("ports", []) for n, s in services.items()}
    record("only the frontend, the API and Evidox are published, on this machine alone",
           {n for n, p in published.items() if p} == {"frontend", "backend", "evidox"}
           and all(p["host_ip"] == "127.0.0.1" for ps in published.values() for p in ps))
    record("only `operator` is given the owner credential",
           {n for n, s in services.items() if (s.get("environment") or {}).get("DATABASE_ADMIN_URL")} == {"operator"})
    record("no container is privileged, keeps a capability or may gain one",
           all(not s.get("privileged") and s.get("cap_drop") == ["ALL"] and s.get("security_opt") == ["no-new-privileges:true"]
               for s in services.values()))
    compose("build", "--quiet")

    # ---- the images
    backend, frontend = f"zoiko-assure-backend:{TAG}", f"zoiko-assure-frontend:{TAG}"

    def contents(image: str) -> None:
        found = run("docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c",
                    "id -u; find /app /var/lib/zoiko-assure -type f \\( -name '.env*' -o -name '*.key' -o -name '*.pem' -o -name "
                    "'*.db' -o -name 'conftest.py' -o -name '*.test.mjs' \\) 2> /dev/null; true").stdout.split()
        held = run("docker", "image", "inspect", image, "--format", "{{json .Config.Env}}").stdout
        names = {e.split("=", 1)[0] for e in json.loads(held)}
        record(f"{image}: not root, no key, .env, database or test in it, no setting of an installation",
               len(found) == 1 and found[0] != "0"
               and not names & {"ZA_ENVIRONMENT", "DATABASE_URL", "DATABASE_ADMIN_URL", "ZA_DB_CONTEXT_KEY"}, " ".join(found[1:]))

    def refuses(why: str, *given: str) -> None:
        r = run("docker", "run", "--rm", "--network", "none", "-e", "DATABASE_URL=postgresql+psycopg://assure_app@localhost/none",
                *given, backend, ok=False)
        record(f"the backend image alone refuses to start: {why}",
               r.returncode != 0 and why in " ".join((r.stdout + r.stderr).split()))

    together(lambda: contents(backend), lambda: contents(frontend), lambda: refuses("ZA_ENVIRONMENT is not set"),
             lambda: refuses("needs managed key storage", "-e", "ZA_ENVIRONMENT=production", "-e", "ZA_CORS=https://a.example",
                             "-e", "ZA_WEBAUTHN_RP_ID=a.example", "-e", "ZA_WEBAUTHN_ORIGINS=https://a.example"),
             lambda: compose("up", "-d", "--wait", "postgres"))

    # ---- a new installation
    def once(service: str, *args: str, environment: str = "") -> subprocess.CompletedProcess:
        return compose("run", "--rm", "--no-deps", *(("-e", f"ZA_ENVIRONMENT={environment}") if environment else ()), service, *args,
                       ok=False)

    api, other = together(lambda: once("backend"), lambda: once("operator", "app.migrate", "upgrade", environment="test"))
    record("the API refuses a database that nobody has migrated",
           api.returncode != 0 and "app.migrate upgrade" in api.stdout + api.stderr)
    record("a migration for another environment is refused", other.returncode == 2 and "as a development database" in other.stderr)
    r = once("operator", "app.migrate", "upgrade")
    record("the database is migrated by the operator command", r.returncode == 0, "" if r.returncode == 0 else clean(r.stderr)[-500:])
    check, evidence_key, signing_key = together(
        lambda: once("operator", "app.migrate", "check"), lambda: once("operator", "app.migrate", "provision-evidence-key", "--check"),
        lambda: once("operator", "app.migrate", "provision-signing-key", "--check"))
    record("head revision, no drift, RLS forced on every tenant table", check.returncode == 0 and "check passed" in check.stdout)
    record("both keys are provisioned and on record", evidence_key.returncode == signing_key.returncode == 0)

    # ---- the whole stack
    services_up = ("postgres", "redis", "backend", "evidox", "frontend")
    compose("up", "-d", "--wait", *services_up)
    record("every container is healthy", True, ", ".join(services_up))
    status, _, body = http("GET", f"{API}/api/health")
    health = json.loads(body)
    record("the API reports PostgreSQL and Redis healthy", status == 200 and health["status"] == "ok"
           and health["components"]["redis"]["state"] == "healthy")
    status, headers, body = http("GET", f"{FRONTEND}/login")
    policy = headers.get("Content-Security-Policy-Report-Only", "")
    record("the frontend serves its pages, built for this API", status == 200 and b"<html" in body and API in policy
           and headers.get("X-Frame-Options") == "DENY")
    ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"}
    allowed = http("OPTIONS", f"{API}/api/auth/login", headers=ask | {"Origin": FRONTEND})
    other = http("OPTIONS", f"{API}/api/auth/login", headers=ask | {"Origin": "http://localhost:9999"})
    record("the browser may call the API from the frontend's address only", allowed[0] == 200
           and allowed[1].get("Access-Control-Allow-Origin") == FRONTEND and not other[1].get("Access-Control-Allow-Origin"))
    status, _, _ = http("GET", f"{API}/api/me", headers={"X-Actor-Id": "actor-owner"})
    record("the development identity header is off", status == 401)

    # ---- isolation
    reach = "import socket, sys\ntry: socket.create_connection((sys.argv[1], int(sys.argv[2])), 3)\nexcept OSError: sys.exit(9)"
    js = "require('net').connect(5432, 'postgres').on('connect', () => process.exit(0)).on('error', () => process.exit(9))"
    rows = "from app.db import engine\nfrom sqlalchemy import text\nwith engine.connect() as c:\n" \
           " print(c.execute(text('SELECT count(*) FROM evidence_artifact')).scalar(), " \
           "c.execute(text('SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user')).scalar())"
    wrong, *closed, holds, page, seed, unseen, there = together(
        lambda: once("backend", environment="test"),
        *(lambda h=h, p=p: inside("evidox", "python", "-c", reach, h, p, ok=False)
          for h, p in (("postgres", "5432"), ("redis", "6379"), ("backend", "8000"))),
        lambda: inside("evidox", "sh", "-c", "env | grep -E '^(DATABASE|REDIS|ZA_DB)' || ls /var/lib/zoiko-assure/keys", ok=False),
        lambda: inside("frontend", "node", "-e", js, ok=False),
        lambda: inside("evidox", "python", "-m", "app.evidox.editorial_cli", "--actor", "erin", "--role", "editor", "import-seed", ok=False),
        lambda: inside("backend", "python", "-c", rows),
        lambda: inside("postgres", "psql", "-XqtA", "-U", "postgres", "-d", "assure_docker", "-c", "SELECT count(*) FROM evidence_artifact"))
    record("the API refuses the database of another environment",
           wrong.returncode != 0 and "as a development database" in wrong.stdout + wrong.stderr)
    record("Evidox cannot reach PostgreSQL, Redis or the API", [r.returncode for r in closed] == [9, 9, 9])
    record("Evidox holds no platform credential or file", holds.returncode != 0)
    record("the frontend cannot reach PostgreSQL", page.returncode == 9)
    record("the Evidox commands work on Evidox's own database", seed.returncode == 0)
    record("without a signed tenant context the runtime role sees no evidence, although there is some",
           unseen.stdout.split() == ["0", "False"] and int(there.stdout) > 0, f"{there.stdout.strip()} artefacts")
    session = {"locale": "en-GB", "ui_context": {"page": "public-home"}}
    status, _, _ = http("POST", f"{EVIDOX}/public/v1/evidox/sessions", json.dumps(session).encode(),
                        {"Content-Type": "application/json", "Origin": FRONTEND})
    record("Evidox answers the frontend", status == 201, f"HTTP {status}")

    # ---- evidence, before and after every container is replaced
    status, _, body = http("POST", f"{API}/api/auth/login", json.dumps(
        {"email": "actor-owner@zoiko.example", "password": SECRETS["ZA_DEMO_PASSWORD"]}).encode(), {"Content-Type": "application/json"})
    record("a person can sign in", status == 200, f"HTTP {status}")
    auth = {"Authorization": f"Bearer {json.loads(body)['token']}"}
    content = os.urandom(20 * 1024 * 1024)  # larger than what the API keeps in memory while it receives a file
    data, kind = form({"entity_id": "entity-eu", "title": "Docker smoke test", "coverage_from": "2026-01-01T00:00:00Z",
                       "coverage_to": "2026-06-30T00:00:00Z"}, content)
    status, _, body = http("POST", f"{API}/api/evidence/upload", data, auth | kind)
    record("20 MB of evidence is accepted", status == 200, f"HTTP {status}")
    evidence = json.loads(body)["evidence_id"]
    kept = "cd /var/lib/zoiko-assure && find keys objects worm packages -type f | sort | xargs sha256sum"
    before = inside("backend", "sh", "-c", kept).stdout

    compose("stop", "redis")
    status, _, body = http("GET", f"{API}/api/health")
    record("without Redis the API goes on, degraded", status == 200 and json.loads(body)["status"] == "degraded")
    probe = json.loads(run("docker", "image", "inspect", backend, "--format", "{{json .Config.Healthcheck}}").stdout)
    began = time.monotonic()
    code, took = inside("backend", *probe["Test"][1:], ok=False).returncode, time.monotonic() - began
    record("and its container stays healthy", code == 0 and took < probe["Timeout"] / 1e9, f"answered in {took:.0f} s")
    compose("stop", "backend", "frontend", "evidox")
    codes = {json.loads(line)["Service"]: json.loads(line)["ExitCode"]
             for line in compose("ps", "-a", "--format", "json").stdout.splitlines() if line.strip()}
    record("the API, the frontend and Evidox stop when asked, without being killed",
           all(codes.get(s) in (0, 143) for s in ("backend", "frontend", "evidox")), str(codes))
    compose("down")
    compose("up", "-d", "--wait", *services_up)
    record("new containers start on the old volumes", True)

    status, _, body = http("GET", f"{API}/api/evidence/{evidence}/download", headers=auth)
    record("the evidence is unchanged, and the session still valid", status == 200
           and hashlib.sha256(body).digest() == hashlib.sha256(content).digest(), f"HTTP {status}")
    record("no key, evidence object, package or checkpoint was changed or lost", before != ""
           and inside("backend", "sh", "-c", kept).stdout == before, f"{len(before.splitlines())} files")
    for path, what in ((f"evidence/{evidence}/verify", "the evidence"), ("ledger/verify", "the ledger's hash chain")):
        status, _, body = http("POST", f"{API}/api/{path}", b"", auth)
        answer = json.loads(body)
        record(f"{what} verifies", status == 200 and answer.get("result") == "VERIFIED", str(answer.get("result")))
    logs = compose("logs", "--no-color").stdout
    record("no password in any log", clean(logs) == logs)


if __name__ == "__main__":
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="za-docker-smoke-") as folder:
        settings = Path(folder) / "smoke.env"
        settings.write_text("".join(f"{k}={v}\n" for k, v in SETTINGS.items()))
        command = ("docker", "compose", "--env-file", str(settings), "-p", PROJECT, *PROFILES)
        try:
            main(settings)
        except Exception as e:  # noqa: BLE001 - the stack must be removed and the reason shown, whatever it was
            record("the check ran to its end", False, clean("".join(traceback.format_exception(e))))
            print(clean(run(*command, "ps", "-a", ok=False).stdout))
            print(clean(run(*command, "logs", "--no-color", "--tail", "40", ok=False).stdout))
        finally:
            run(*command, "down", "--volumes", "--remove-orphans", ok=False)
    print(f"Result: {'FAIL: ' + '; '.join(failed) if failed else 'PASS'} ({time.monotonic() - started:.0f} s)")
    sys.exit(1 if failed else 0)
