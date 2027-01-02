"""The enrolment operator command, ``python -m app.enrolment`` (app/enrolment.py), and its platform-account lookup.

The command reads and writes platform accounts as the migration role (``AdminSession``). On a workstation that role's
URL is only in backend/.env, which app/db.py loads for operator tools alone: ``ZA_ADMIN_TOOL=1``, read once, when app.db
is first imported. The API never sets it and never holds the migration credential. Before 12 December 2026 the command
did not set it, so ``python -m app.enrolment status`` failed on a workstation with "Could not locate a bind configured
on mapper Mapper[Actor(org_actor)]": the test suite and deployments put DATABASE_ADMIN_URL in the process environment,
which app/db.py always honours, so only the .env path was broken.

The process-level cases run in a fresh interpreter, because that choice is made at import time. None reads the real
backend/.env (ZA_SKIP_DOTENV=1), and none reaches a real database: each uses this session's test database or an address
on which nothing listens.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import select, text

from platform_helpers import super_admin

BACKEND = Path(__file__).resolve().parent.parent
PLACEHOLDER = "not-a-real-password"
UNREACHABLE = f"postgresql+psycopg://assure_app:{PLACEHOLDER}@127.0.0.1:1/za_unreachable"  # nothing listens on port 1
UNREACHABLE_ADMIN = f"postgresql+psycopg://assure:{PLACEHOLDER}@127.0.0.1:1/za_unreachable"  # a migration-role URL
NO_ADMIN_URL = "ERROR DATABASE_ADMIN_URL (the migration role) is not set"


def _python(args: list[str], tmp_path: Path, *, test_database: bool = False, **env: str) -> subprocess.CompletedProcess:
    """A fresh interpreter in backend/, without ZA_ADMIN_TOOL. `test_database`: keep this session's test database
    settings (the SQLite file in its ZA_DATA_DIR, or the PostgreSQL URLs); otherwise only `env` names a database, and the
    data directory is `tmp_path`. Never the real backend/.env."""
    drop = {"ZA_ADMIN_TOOL"} | (set() if test_database else {"DATABASE_URL", "DATABASE_ADMIN_URL", "ZA_ALLOW_SQLITE"})
    clean = {k: v for k, v in os.environ.items() if k not in drop}
    clean.update({"ZA_SKIP_DOTENV": "1", "ZA_DB_CONNECT_TIMEOUT": "3", **env})
    if not test_database:
        clean["ZA_DATA_DIR"] = str(tmp_path)
    return subprocess.run([sys.executable, *args], cwd=BACKEND, env=clean, capture_output=True, text=True, timeout=180)


# ---------------------------------------------------------------- the process: operator tool, the API never
RUN_AS_MAIN = """
import os, runpy, sys
assert "app.db" not in sys.modules
sys.argv = ["python -m app.enrolment", "--help"]
try:
    runpy.run_module("app.enrolment", run_name="__main__", alter_sys=True)  # as `python -m app.enrolment` runs it
except SystemExit as e:
    assert e.code == 0, e.code
import app.db
print("operator tool:", app.db.ADMIN_TOOL, os.environ.get("ZA_ADMIN_TOOL"))
"""


def test_the_command_marks_itself_an_operator_tool_before_the_database_settings_load(tmp_path):
    """The flag must be set before app.db is first imported (by app.models): app.db reads it once, at import, to decide
    whether backend/.env may supply DATABASE_ADMIN_URL. Set later (in _main), it changes nothing."""
    r = _python(["-c", RUN_AS_MAIN], tmp_path, DATABASE_URL=UNREACHABLE)
    assert r.returncode == 0, r.stderr
    assert "operator tool: True 1" in r.stdout


API_IMPORT = """
import os, sys
from pathlib import Path
import app.main, app.step_up, app.enrolment  # the API imports app.enrolment (step_up) as a library
from app import db
print("operator tool:", db.ADMIN_TOOL, os.environ.get("ZA_ADMIN_TOOL"), "| admin engine:", db.admin_engine)
env = Path(sys.argv[1])
env.write_text(f"DATABASE_ADMIN_URL={sys.argv[2]}\\nZA_PROBE_SETTING=loaded\\n", encoding="utf-8")
db._load_dotenv(env)  # an API process whose .env holds the migration URL, as on a workstation
print("admin URL from .env:", os.environ.get("DATABASE_ADMIN_URL"), "| other setting:", os.environ.get("ZA_PROBE_SETTING"))
"""


def test_importing_the_api_does_not_enable_the_migration_role(tmp_path):
    """The flag is set only when app.enrolment runs as __main__. Importing the API, which imports app.enrolment through
    app.step_up, leaves it off: the API holds no migration engine and skips DATABASE_ADMIN_URL in a .env file."""
    r = _python(["-c", API_IMPORT, str(tmp_path / "probe.env"), UNREACHABLE_ADMIN], tmp_path, DATABASE_URL=UNREACHABLE)
    assert r.returncode == 0, r.stderr
    assert "operator tool: False None | admin engine: None" in r.stdout
    assert "admin URL from .env: None | other setting: loaded" in r.stdout
    assert PLACEHOLDER not in r.stdout + r.stderr


@pytest.mark.parametrize("args", [
    ["status"],
    ["issue", "--email", "nobody@example.invalid", "--issued-by", "Test Operator", "--reason", "Never reaches a database"],
    ["revoke", "--code-id", "none", "--issued-by", "Test Operator", "--reason", "Never reaches a database"],
], ids=["status", "issue", "revoke"])
def test_without_the_migration_role_every_subcommand_stops_with_words(tmp_path, args):
    """No DATABASE_ADMIN_URL anywhere: a clear, secret-free refusal before any query, instead of an unbound-session
    traceback. Nothing is read, issued or revoked."""
    r = _python(["-m", "app.enrolment", *args], tmp_path, DATABASE_URL=UNREACHABLE)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert NO_ADMIN_URL in r.stderr
    assert "Traceback" not in out and "UnboundExecutionError" not in out
    assert PLACEHOLDER not in out


# ---------------------------------------------------------------- the platform-account lookup
def test_the_status_command_lists_platform_accounts_and_never_organisation_accounts(client, tmp_path):
    """`python -m app.enrolment status`, end to end in its own process, against this session's database (on
    PostgreSQL: as the migration role, under FORCE row-level security)."""
    from app.db import AdminSession
    from app.models import Actor
    sa = super_admin(client)  # one key, its enrolment code used
    with AdminSession() as db:
        tenant_emails = set(db.execute(select(Actor.email).where(Actor.tenant_id.is_not(None),
                                                                 Actor.email.is_not(None))).scalars())
    r = _python(["-m", "app.enrolment", "status"], tmp_path, test_database=True)
    assert r.returncode in (0, 3), r.stdout + r.stderr  # 3: fewer than two active Super Admins hold a key
    assert f"{sa['email']}: ACTIVE, roles SUPER_ADMIN, 1 key(s), live codes -" in r.stdout
    assert "Super Admins with a security key:" in r.stdout
    listed = {line.split(":", 1)[0] for line in r.stdout.splitlines()}
    assert tenant_emails and not tenant_emails & listed


def test_platform_accounts_lists_platform_people_with_their_roles_keys_and_live_codes(client):
    from app.db import AdminSession
    from app.enrolment import FIRST_KEY, issue_code, platform_accounts, revoke_code
    from app.models import Actor
    keyed = super_admin(client)
    keyless = super_admin(client, enrol=False)
    with AdminSession() as db:
        _, row = issue_code(db, actor=db.get(Actor, keyless["id"]), purpose=FIRST_KEY, issued_by="operator test-suite",
                            reason="Status listing")
        db.commit()
        rows = {x["actor_id"]: x for x in platform_accounts(db)}
        listed = db.execute(select(Actor).where(Actor.actor_id.in_(rows))).scalars().all()
    assert {(a.tenant_id, a.actor_type) for a in listed} == {(None, "HUMAN")}  # platform people only
    k, n = rows[keyed["id"]], rows[keyless["id"]]
    assert (k["roles"], k["keys"], k["live_codes"]) == (["SUPER_ADMIN"], 1, [])
    assert (n["roles"], n["keys"], n["live_codes"]) == (["SUPER_ADMIN"], 0, [(row.code_id, FIRST_KEY)])
    with AdminSession() as db:
        revoke_code(db, code_id=row.code_id, issued_by="operator test-suite", reason="Listing checked")
        db.commit()
        assert {x["actor_id"]: x for x in platform_accounts(db)}[keyless["id"]]["live_codes"] == []


def test_on_postgresql_the_migration_role_reads_platform_accounts_through_its_policy_under_forced_rls(client):
    """The command's visibility comes from the migration role's explicit `migrator_all` policy (migration 0007), not
    from a bypass: the role is neither superuser nor BYPASSRLS and org_actor forces RLS. The runtime role, without a
    signed context, still sees no platform account."""
    from app.db import IS_POSTGRES, AdminSession, engine
    from app.enrolment import platform_accounts
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")
    sa = super_admin(client)
    with AdminSession() as db:
        role = tuple(db.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one())
        forced = tuple(db.execute(text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                                       "WHERE oid = 'org_actor'::regclass")).one())
        policy = db.execute(text("SELECT count(*) FROM pg_policies WHERE tablename = 'org_actor' "
                                 "AND policyname = 'migrator_all' AND 'assure_migrator' = ANY(roles)")).scalar()
        member = db.execute(text("SELECT pg_has_role(current_user, 'assure_migrator', 'MEMBER')")).scalar()
        listed = {x["actor_id"] for x in platform_accounts(db)}
    assert role == (False, False) and forced == (True, True) and policy == 1 and member
    assert sa["id"] in listed
    with engine.connect() as conn:  # the runtime role, no signed context
        assert conn.execute(text("SELECT count(*) FROM org_actor WHERE tenant_id IS NULL")).scalar() == 0
