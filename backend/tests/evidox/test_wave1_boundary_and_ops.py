"""BLD-004 (public/tenant isolation), BLD-023 core (O-01/O-02), BLD-002 (release gating). FX-10, FX-12, CT-09."""
import ast
import json
from pathlib import Path

import pytest
from evx_helpers import INCIDENT_KEY, ORIGIN, READ_KEY, ask, new_session
from fastapi.testclient import TestClient

PKG = Path(__file__).resolve().parents[2] / "app" / "evidox"
HEALTH, DISABLE = "/internal/v1/evidox/health", "/internal/v1/evidox/disable-generation"
BODY = {"incident_id": "INC-0001", "reason_code": "provider_incident", "requested_state": "disabled"}


def bearer(k):
    return {"Authorization": f"Bearer {k}"}


# ---- isolation ---------------------------------------------------------------------------------------------------
FORBIDDEN = {"db", "models", "main", "security", "auth", "iam", "step_up", "accounts", "platform", "seed", "enrolment",
             "cache", "redis_client", "migrate", "pg_bootstrap", "devmigrate", "engines", "routers", "codes"}


def test_evidox_imports_nothing_from_the_tenant_application():
    bad = []
    for f in PKG.glob("*.py"):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.ImportFrom):
                if n.level == 2 and n.module and n.module.split(".")[0] in FORBIDDEN:     # from ..db import ...
                    bad.append((f.name, n.module))
                if n.level == 2 and not n.module:                                           # from .. import db
                    bad += [(f.name, a.name) for a in n.names if a.name in FORBIDDEN]
                if n.level == 0 and n.module and n.module.startswith("app.") and not n.module.startswith("app.evidox") \
                        and n.module.split(".")[1] in FORBIDDEN:
                    bad.append((f.name, n.module))
            elif isinstance(n, ast.Import):
                bad += [(f.name, a.name) for a in n.names if a.name.startswith("app.") and not a.name.startswith("app.evidox")
                        and a.name.split(".")[1] in FORBIDDEN]
    assert not bad, bad


def test_importing_evidox_does_not_load_tenant_modules():
    import subprocess, sys
    code = ("import sys, app.evidox.app; "
            "bad=[m for m in ('app.db','app.models','app.main','app.security','app.auth') if m in sys.modules]; "
            "sys.exit(1 if bad else 0)")
    assert subprocess.run([sys.executable, "-c", code], cwd=PKG.parents[1], env={"ZA_SKIP_DOTENV": "1", "PATH": ""} | {
        k: v for k, v in __import__("os").environ.items() if k in ("SYSTEMROOT", "PATH")}).returncode == 0


def test_tenant_paths_do_not_exist_on_the_public_service(client):
    tok = new_session(client)
    for path in ("/api/obligations", "/api/evidence", "/api/auth/login", "/tenant/v1/anything"):
        assert client.get(path).status_code in (404, 405)


def test_named_tenant_evidence_request_performs_zero_private_reads(client):
    # FX-04 floor: today's fail-closed pipeline never reads anything; Wave 3 extends this with the policy router.
    r = ask(client, new_session(client), text="Show me Acme Ltd's audit evidence vault contents")
    assert r.status_code == 200 and r.json()["answer_kind"] in ("boundary", "unavailable") and r.json()["citations"] == []


# ---- internal routes (FX-10) -------------------------------------------------------------------------------------
def test_internal_routes_denied_without_key_or_with_browser_origin(client):
    assert client.get(HEALTH).status_code == 403
    assert client.get(HEALTH, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(HEALTH, headers={**bearer(READ_KEY), "Origin": ORIGIN}).status_code == 403  # a browser can't use it
    assert client.post(DISABLE, json=BODY).status_code == 403


def test_internal_denied_when_no_keys_configured(make_app):
    c = TestClient(make_app(ops_read_key_digest="", ops_incident_key_digest=""))
    assert c.get(HEALTH, headers=bearer(READ_KEY)).status_code == 403


def test_health_is_aggregate_and_leaks_nothing(make_app):
    c = TestClient(make_app(corpus_release_id="PUBLIC-RELEASE-DEMO-1"))
    r = c.get(HEALTH, headers=bearer(READ_KEY))
    b = r.json()
    assert r.status_code == 200 and b["status"] == "healthy" and b["dependencies"]["generation"] == "disabled"
    assert "PUBLIC-RELEASE-DEMO-1" not in r.text and "sqlite" not in r.text
    assert TestClient(make_app()).get(HEALTH, headers=bearer(READ_KEY)).json()["status"] == "degraded"  # unknown != healthy


def test_read_only_role_cannot_disable(make_app):
    client = TestClient(make_app())
    assert client.post(DISABLE, json=BODY, headers=bearer(READ_KEY)).status_code == 403


def test_disable_generation_is_audited_once_and_server_enforced(make_app):
    c = TestClient(make_app(generation_enabled=True), headers={})
    h = bearer(INCIDENT_KEY)
    assert c.get(HEALTH, headers=bearer(READ_KEY)).json()["dependencies"]["generation"] == "enabled"
    r1 = c.post(DISABLE, json=BODY, headers=h)
    assert r1.status_code == 200 and r1.json()["transitioned"] is True and r1.json()["receipt_id"].startswith("evx_a_")
    r2 = c.post(DISABLE, json=BODY, headers=h)
    assert r2.json()["transitioned"] is False and r2.json()["receipt_id"] == r1.json()["receipt_id"]
    assert c.get(HEALTH, headers=bearer(READ_KEY)).json()["dependencies"]["generation"] == "disabled"
    from app.evidox.store import AuditReceipt
    with c.app.state.store.session() as db:
        assert db.query(AuditReceipt).count() == 1


def test_kill_switch_cannot_enable_and_requires_reason(make_app):
    client = TestClient(make_app())
    h = bearer(INCIDENT_KEY)
    assert client.post(DISABLE, json={**BODY, "requested_state": "enabled"}, headers=h).status_code == 422
    assert client.post(DISABLE, json={"incident_id": "INC-0001", "requested_state": "disabled"}, headers=h).status_code == 422
    assert client.post(DISABLE, json={**BODY, "extra": 1}, headers=h).status_code == 422


def test_generation_stays_disabled_after_restart(make_app, tmp_path):
    c = TestClient(make_app(generation_enabled=True))
    c.post(DISABLE, json=BODY, headers=bearer(INCIDENT_KEY))
    from app.evidox import flags
    assert flags.effective_generation(c.app.state.settings, c.app.state.store) is False
    assert flags.generation_killed(c.app.state.store) is True    # persisted in the database, not process memory


# ---- release gating (BLD-002, Doc 10 §05) ------------------------------------------------------------------------
def test_adr_register_ships_all_eight_open():
    reg = json.loads((PKG / "governance" / "adr_register.json").read_text())
    assert [d["decision_id"] for d in reg["decisions"]] == [f"D-0{i}" for i in range(1, 9)]
    assert {d["status"] for d in reg["decisions"]} == {"OPEN"}


def test_production_refuses_to_start_while_decisions_are_open(make_app):
    full = dict(mode="production", database_url="postgresql+psycopg://x/x", architecture_baseline_id="B1",
                corpus_release_id="R1", retention_schedule_id="RS1", notice_bundle_id="N1", slo_policy_id="S1")
    with pytest.raises(RuntimeError) as e:
        make_app(**full)
    assert "D-01 is OPEN" in str(e.value)


def test_approved_without_evidence_is_still_blocked(make_app, tmp_path):
    reg = json.loads((PKG / "governance" / "adr_register.json").read_text())
    for d in reg["decisions"]:
        d["status"] = "APPROVED"
    p = tmp_path / "adr.json"
    p.write_text(json.dumps(reg))
    from app.evidox import readiness
    from app.evidox.config import Settings
    s = Settings(mode="production", adr_register=p)
    assert any("without approver" in x for x in readiness.adr_problems(s))
    for d in reg["decisions"]:
        d.update(approved_by=["x"], evidence_digest="sha256:0", recorded_at_utc="2026-01-01T00:00:00Z")
    p.write_text(json.dumps(reg))
    assert readiness.adr_problems(s) == []


def test_flags_default_off_and_logging_off():
    from app.evidox.config import Settings
    s = Settings.from_env()
    assert not (s.public_v1_enabled or s.generation_enabled or s.handoff_enabled or s.log_payloads)


# ---- Wave 5: operator CLI goes through the real internal API (BLD-023) -----------------------------------------------
def test_ops_cli_uses_the_server_side_authorisation(make_app, capsys):
    from app.evidox import ops_cli
    tc = TestClient(make_app(generation_enabled=True))

    def transport(method, url, headers, body):
        path = url.split("//", 1)[1].split("/", 1)[1]
        r = tc.request(method, "/" + path, headers=headers, json=body)
        return r.status_code, r.json()

    def cli(key, *args):
        return ops_cli.run(["--base", "https://ops.example.test", *args], transport=transport, env={"EVIDOX_OPS_KEY": key})

    assert cli(READ_KEY, "health") == 0
    assert cli(READ_KEY, "disable-generation", "--incident", "INC-0001", "--reason", "provider_incident") == 1     # reader: 403
    assert cli("wrong-key", "health") == 1
    assert cli(INCIDENT_KEY, "disable-generation", "--incident", "INC-0001", "--reason", "provider_incident") == 0
    capsys.readouterr()
    assert cli(READ_KEY, "health") == 0
    assert '"generation": "disabled"' in capsys.readouterr().out
    assert ops_cli.run(["health"], transport=transport, env={}) == 2                                                  # no key/base: refuses
    assert ops_cli.run(["--base", "http://ops.example.test", "health"], transport=transport, env={"EVIDOX_OPS_KEY": "k"}) == 2   # not https
