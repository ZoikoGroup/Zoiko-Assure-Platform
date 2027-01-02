#!/usr/bin/env python3
"""A backup restored, checked and used, exactly as docs/backup-and-recovery.md says. Used by the `restore` job of ci.yml, and
by hand from backend/, with its Python environment:

    python ../.github/scripts/restore_rehearsal.py

It takes no database and no folder: it starts two PostgreSQL 17 containers of its own, the second one as a server that has
never run Zoiko Assure, and works in a temporary folder. It fills the first with the synthetic demo organisation, backs it up
while that goes on working, and restores it on the second. All of it is removed at the end, whatever happens; no other
installation, key, .env or Redis is read. New passwords for every run; none is printed.

What it shows: `python -m app.recovery verify` passes the restored copy and the API works on it, with its evidence, sessions
and new captures; and the same check refuses a copy that is damaged, too old, cut off, restored with --no-owner or without its
keys. It shows nothing about how long a real amount of data takes. Exit 0 only if every check passes. Needs Docker."""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND, IMAGE = ROOT / "backend", os.environ.get("PG_IMAGE") or "postgres:17"
NAME = f"za-restore-{secrets.token_hex(4)}"
SECRETS = {n: secrets.token_hex(24) for n in ("superuser", "owner", "app")} | {"demo": "Aa1" + secrets.token_hex(16)}
# Nothing of the caller's own settings may reach the application: neither a database nor a key.
SHELL = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "EVIDOX_", "REDIS_", "DATABASE_", "POSTGRES_", "PG"))}
CHECKS = ("schema", "runtime role", "keys", "evidence ledgers", "evidence", "checkpoints", "evidence packages",
          "content releases", "manifest", "evidence storage")
failed: list[str] = []

# The application, in a process of its own for every step, as after a restart. `work` prints what the step made.
WORK = r"""
import json, sys
from fastapi.testclient import TestClient
from app.main import app
step, known = sys.argv[1], json.loads(sys.argv[2])
OWNER, GC, AUDIT = ({"X-Actor-Id": a} for a in ("actor-owner", "actor-gc", "actor-audit"))
TEXT = b"restore rehearsal: "


def ok(r):
    assert r.status_code == 200, (r.request.method, r.request.url.path, r.status_code, r.text[:300])
    return r


def capture(c, name):
    return ok(c.post("/api/evidence/upload", headers=OWNER, files={"file": ("e.txt", TEXT + name.encode(), "text/plain")},
                     data={"entity_id": "entity-eu", "title": name, "coverage_from": "2026-07-01T00:00:00Z",
                           "coverage_to": "2026-08-01T00:00:00Z"})).json()["evidence_id"]


with TestClient(app) as c:
    assert ok(c.get("/api/health")).json()["status"] == "ok"
    if step == "fill":
        from sqlalchemy import select
        from app.db import AdminSession
        from app.models import AssuranceSnapshot, ObligationInstance
        known = {"kept": capture(c, "kept"), "erased": capture(c, "erased")}
        ok(c.post(f"/api/evidence/{known['erased']}/erase", headers=GC, json={"reason": "restore rehearsal"}))
        with AdminSession() as db:
            s, entity = db.execute(select(AssuranceSnapshot, ObligationInstance.entity_id).join(
                ObligationInstance, ObligationInstance.lineage_id == AssuranceSnapshot.obligation_lineage_id)
                .where(ObligationInstance.tenant_id == "tenant-zoiko-group").order_by(AssuranceSnapshot.created_at)).first()
        known["package"] = ok(c.post("/api/packages", headers=AUDIT, json={
            "entity_id": entity, "period_from": s.period_from.isoformat(), "period_to": s.period_to.isoformat(),
            "obligation_lineage_ids": [s.obligation_lineage_id]})).json()["package_id"]
    elif step == "capture":
        known[sys.argv[3]] = capture(c, sys.argv[3])
    else:  # the restored installation is used: what was there is there, and new work can be added and sealed
        for name in ("kept", "before the dump"):
            assert ok(c.get(f"/api/evidence/{known[name]}/download", headers=AUDIT)).content == TEXT + name.encode()
            assert ok(c.post(f"/api/evidence/{known[name]}/verify", headers=AUDIT)).json()["result"] == "VERIFIED"
        assert c.get(f"/api/evidence/{known['erased']}/download", headers=AUDIT).status_code == 410
        assert c.get(f"/api/evidence/{known['after the dump']}", headers=AUDIT).status_code == 404
        assert ok(c.post(f"/api/packages/{known['package']}/verify", headers=AUDIT)).json()["result"].startswith("PASS")
        assert ok(c.post("/api/ledger/verify", headers=AUDIT)).json()["result"] == "VERIFIED"
        capture(c, "after the restore")
        assert "checkpoint_id" in ok(c.post("/api/ledger/checkpoint", headers=AUDIT)).json()
print(json.dumps(known))
"""


def clean(text: str) -> str:
    for value in SECRETS.values():
        text = text.replace(value, "***")
    return text


def record(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}", flush=True)
    if not ok:
        failed.append(name)
        print("      " + clean(detail).strip()[-3000:].replace("\n", "\n      "), flush=True)


def run(*command: str, env: dict | None = None, cwd: Path = ROOT, ok: bool = True, **io) -> subprocess.CompletedProcess:
    r = subprocess.run(command, cwd=cwd, env=SHELL | (env or {}), stderr=subprocess.PIPE, timeout=600,
                       **({"stdout": subprocess.PIPE} | io))
    r.stdout, r.stderr = ((s or b"").decode("utf-8", "replace") for s in (r.stdout, r.stderr))
    if ok and r.returncode:
        raise RuntimeError(clean(f"{' '.join(command)[:300]}: exit {r.returncode}\n{r.stdout}{r.stderr}"[-3000:]))
    return r


class Server:
    """A PostgreSQL 17 of this script's own, with the owner role as README.md makes it."""

    def __init__(self, which: str):
        self.name = f"{NAME}-{which}"
        run("docker", "run", "--detach", "--rm", "--name", self.name, "--env", "POSTGRES_PASSWORD", "--publish",
            "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data", IMAGE, env={"POSTGRES_PASSWORD": SECRETS["superuser"]})
        self.port = run("docker", "port", self.name, "5432/tcp").stdout.split()[0].rsplit(":", 1)[1]
        for _ in range(120):  # over TCP: the image's first start listens on its socket only
            if not run("docker", "exec", self.name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres", ok=False).returncode:
                break
            time.sleep(0.5)
        with open(ROOT / ".github/scripts/ci_postgres_bootstrap.sql", "rb") as sql:
            run("docker", "exec", "-i", "--env", "ZA_CI_OWNER_PASSWORD", self.name, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
                "-U", "postgres", "-d", "postgres", env={"ZA_CI_OWNER_PASSWORD": SECRETS["owner"]}, stdin=sql)

    def sql(self, statement: str, db: str = "postgres") -> str:
        return run("docker", "exec", self.name, "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                   "-d", db, "-c", statement).stdout.strip()

    def as_owner(self, *command: str, ok: bool = True, **io) -> subprocess.CompletedProcess:
        return run("docker", "exec", "-i", "--env", "PGPASSWORD", self.name, *command, env={"PGPASSWORD": SECRETS["owner"]},
                   ok=ok, **io)

    def dump(self, db: str, file: Path, *options: str, ok: bool = True) -> subprocess.CompletedProcess:
        with open(file, "wb") as out:
            return self.as_owner("pg_dump", "-h", "127.0.0.1", "-U", "assure", "-d", db, "--format=custom", *options, ok=ok,
                                 stdout=out)

    def restore(self, db: str, file: Path, *options: str, ok: bool = True) -> subprocess.CompletedProcess:
        self.sql(f"CREATE DATABASE {db} OWNER assure")
        with open(file, "rb") as dump:
            return self.as_owner("pg_restore", "-h", "127.0.0.1", "-U", "assure", "-d", db, "--exit-on-error", *options, ok=ok,
                                 stdin=dump)

    def settings(self, db: str, data: Path) -> dict:
        at = f"127.0.0.1:{self.port}/{db}"
        return {"ZA_SKIP_DOTENV": "1", "ZA_ENVIRONMENT": "test", "ZA_DEMO_MODE": "1", "ZA_DEMO_PASSWORD": SECRETS["demo"],
                "ZA_DEV_IDENTITY_HEADER": "1", "ZA_DATA_DIR": str(data), "PYTHONIOENCODING": "utf-8",
                "DATABASE_URL": f"postgresql+psycopg://assure_app:{SECRETS['app']}@{at}",
                "DATABASE_ADMIN_URL": f"postgresql+psycopg://assure:{SECRETS['owner']}@{at}"}


def python(settings: dict, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
    return run(sys.executable, *args, env=settings, cwd=BACKEND, ok=ok)


def verdict(settings: dict, *args: str) -> tuple[int, str, set[str]]:
    r = python(settings, "-m", "app.recovery", "verify", *args, ok=False)
    said = r.stdout + r.stderr
    return r.returncode, said, {line.split(":")[0].removeprefix("FAIL").strip() for line in said.splitlines()
                                if line.startswith("FAIL")}


def remove(folder: Path) -> None:
    def again(function, path, _):
        os.chmod(path, 0o700)  # the write-once copies are read-only, and Windows then refuses to delete them
        function(path)
    shutil.rmtree(folder, onexc=again)


def main(tmp: Path) -> None:
    import json

    def work(settings: dict, step: str, known: dict, *more: str) -> dict:
        return json.loads(python(settings, "-c", WORK, step, json.dumps(known), *more).stdout.splitlines()[-1])

    old, new = Server("old"), Server("new")
    live = old.settings("assure_test", tmp / "live")
    python(live, "-m", "app.migrate", "upgrade")
    known = work(live, "fill", {})
    early = tmp / "early.dump"
    old.dump("assure_test", early, "--enable-row-security")

    # ---- the backup, in the order of the runbook, while the API goes on capturing
    manifest, dump, files = tmp / "manifest.json", tmp / "backup.dump", tmp / "files"
    known = work(live, "capture", known, "before the manifest")
    python(live, "-m", "app.recovery", "manifest", "--out", str(manifest))
    known = work(live, "capture", known, "before the dump")
    old.dump("assure_test", dump, "--enable-row-security")
    known = work(live, "capture", known, "after the dump")
    shutil.copytree(tmp / "live", files)
    r = old.dump("assure_test", tmp / "incomplete.dump", ok=False)
    record("a dump without --enable-row-security stops with an error", r.returncode != 0, r.stderr)

    # ---- the restore, on a server that has never run Zoiko Assure
    python(new.settings("assure_test_rls", tmp / "scratch") | {"ZA_DEMO_MODE": "0"}, "-m", "app.migrate", "upgrade")  # the roles
    new.restore("restored", dump)
    restored = new.settings("restored", files)
    code, said, bad = verdict(restored, "--manifest", str(manifest))
    record("the restored installation is whole, and every check ran",
           code == 0 and not bad and all(f"PASS  {c}: " in said for c in CHECKS) and "Whole: every check passed." in said, said)
    record("evidence captured after the dump is named as unknown, not as damage", "NOTE" in said and code == 0, said)

    # ---- the same check on copies that must not be used
    def refused(name: str, settings: dict, check: str, *args: str) -> None:
        code, said, bad = verdict(settings, *(args or ("--manifest", str(manifest))))
        record(f"refused: {name}", code == 2 and check in bad and "Do not start the API" in said, said)

    def copy_of_the_database(name: str) -> dict:
        new.sql(f"CREATE DATABASE {name} TEMPLATE restored OWNER assure")
        return new.settings(name, files)

    def copy_of_the_files(name: str) -> tuple[dict, Path]:
        shutil.copytree(files, tmp / name)
        return new.settings("restored", tmp / name), tmp / name

    kept = new.sql(f"SELECT object_key FROM evidence_artifact WHERE evidence_id = '{known['kept']}'", "restored")
    lost, folder = copy_of_the_files("lost")
    (folder / "objects" / f"{kept}.bin").unlink()
    refused("an evidence file is missing", lost, "evidence")
    altered, folder = copy_of_the_files("altered")
    stored = folder / "objects" / f"{kept}.bin"
    content = stored.read_bytes()
    os.chmod(stored, 0o600)
    stored.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    refused("one byte of an evidence file was altered", altered, "evidence")
    rewritten = copy_of_the_database("rewritten")
    new.sql("ALTER TABLE evidence_ledger_event DISABLE TRIGGER USER; UPDATE evidence_ledger_event SET event_type = "
            f"'evidence.verified' WHERE evidence_id = '{known['kept']}'; ALTER TABLE evidence_ledger_event ENABLE TRIGGER USER",
            "rewritten")
    refused("a ledger event was rewritten in the database", rewritten, "evidence ledgers")
    new.restore("outdated", early)
    refused("the database is older than the manifest", new.settings("outdated", files), "manifest")
    new.restore("wrong_owner", dump, "--no-owner")
    refused("it was restored with --no-owner", new.settings("wrong_owner", files), "schema")
    keyless, folder = copy_of_the_files("keyless")
    for key in (folder / "keys").glob("master*"):
        os.chmod(key, 0o600)
        key.unlink()
    refused("the evidence master key was not in the backup", keyless, "keys")
    record("and no key was made in its place", not list((folder / "keys").glob("master*")))
    cut = tmp / "cut.dump"
    cut.write_bytes(dump.read_bytes()[:dump.stat().st_size * 2 // 3])
    r = new.restore("cut_off", cut, ok=False)
    record("a dump that was cut off does not restore without an error", r.returncode != 0, r.stderr)

    # ---- and the restored one is used
    work(restored, "use", known)
    record("the API runs on the restored installation: old evidence opens, the package verifies, new evidence is sealed", True)
    code, said, bad = verdict(restored, "--manifest", str(manifest))
    record("after that work it is still whole", code == 0 and not bad, said)


if __name__ == "__main__":
    folder = Path(tempfile.mkdtemp(prefix="za-restore-"))
    try:
        main(folder)
    except Exception as e:  # noqa: BLE001 - every failure is a failed rehearsal, and none may print a password
        record("the rehearsal ran to its end", False, clean("".join(traceback.format_exception(e))))
    finally:
        for which in ("old", "new"):
            subprocess.run(("docker", "rm", "--force", "--volumes", f"{NAME}-{which}"), capture_output=True)
        remove(folder)
    print(f"{len(failed)} check(s) failed." if failed else "Every check passed.")
    sys.exit(1 if failed else 0)
