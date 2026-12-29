"""What the API's log holds, and what never reaches it (app/logs.py; ZA-SEC-001 §18; production readiness, 28 December 2026).

Before: a federated sign-in's code and state stood in the access log, a failed statement's values (addresses, password
hashes) in the error log, a caller could begin a log line of its own, warnings came without a time or a request, and an
unforeseen error was answered with bare text, without a reference and unreadable for a browser."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import logs
from key_evidence_support import SIGNING, session_keys  # noqa: F401

ORIGIN = {"Origin": "http://localhost:5173"}
MADE_UP = "p%40ss-word-1"  # apart from the URLs below, which repo_hygiene.py would take for real ones


# ------------------------------------------------------------------------------------------------ redaction
@pytest.mark.parametrize("line, hidden, kept", [
    (f"postgresql+psycopg://assure_app:{MADE_UP}@db.internal:5432/assure", [MADE_UP, "assure_app"], "@db.internal:5432/assure"),
    ("rediss://:token-value@redis.example:6380/0", ["token-value"], "@redis.example:6380/0"),
    ("GET /api/auth/sso/google/callback?code=4%2FabcDEF&state=xyz HTTP/1.1", ["4%2FabcDEF", "xyz"], "/api/auth/sso/google/callback?"),
    ("GET https://api.example/v1/search?q=Ada+Lovelace", ["Lovelace"], "https://api.example/v1/search?"),
    ("Authorization: Bearer kq9_ZpX-1234567890abcdef", ["kq9_ZpX"], "Authorization:"),
    ("headers={'authorization': 'Bearer kq9_ZpX-1234567890'}", ["kq9_ZpX"], "headers="),
    ("id token eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", ["eyJzdWIi"], "id token"),
    ("{'password': 'Hunter2-Hunter2', 'email': 'x'}", ["Hunter2"], "'email': 'x'"),
    ("new_password=Hunter2-Hunter2, reason=none", ["Hunter2"], "reason=none"),
    ('client_secret: "s3cr3t value"', ["s3cr3t"], "client_secret"),
    ("api_key=sk-ant-0123456789", ["sk-ant"], "api_key"),
    ("DETAIL:  Key (email)=(ada@example.com) already exists.", ["ada"], "Key (email)="),
    ("DETAIL:  Key (lower(name), tenant_id)=(Ada (Lovelace), t-1) already exists.", ["Lovelace", "t-1"], "Key (lower(name), tenant_id)="),
    ("DETAIL:  Failing row contains (a-1, Ada Lovelace, null).", ["Lovelace"], "Failing row contains"),
    ("Input should be a string [type=string_type, input_value={'name': 'Ada'}, input_type=dict]", ["Ada"], "input_type=dict"),
    ("Bootstrap TENANT_OWNER ada.lovelace+x@assure.example skipped", ["ada", "lovelace"], "@assure.example skipped"),
    ("-----BEGIN PRIVATE" " KEY-----\nMC4CAQAwBQYDK2Vw\n-----END PRIVATE KEY----- end", ["MC4CAQAw"], "end"),
    ("-----BEGIN EC PRIVATE" " KEY-----\nMC4CAQAwBQYDK2Vw", ["MC4CAQAw"], "PRIVATE KEY")])
def test_what_is_removed_from_a_line(line, hidden, kept):
    said = logs.redact(line)
    assert not [h for h in hidden if h in said] and kept in said and "***" in said, said


@pytest.mark.parametrize("line", [
    "Database: assure_app@127.0.0.1:5432/assure; schema revision 0024", "rate limit reached: login", "status_code=200 max_tokens=500",
    "evidence 7f3a: its stored object is missing", "master.key holds 31 bytes; at least 32 are required",
    "evidence storage: KEY_UNAVAILABLE: master.key is missing", "GET /api/evidence/7f3a/download HTTP/1.1",
    "authorization.denied for actor kei-cco-1f2e not recorded: refused inside a savepoint"])
def test_what_an_operator_needs_stays(line):
    assert logs.redact(line) == line


@pytest.fixture
def written(monkeypatch):
    """A handler of its own, configured as a server's is; `lines()` is what it wrote."""
    import io
    monkeypatch.setattr(logs, "_secret_values", logs._secret_values)
    stream = io.StringIO()
    handler, logger = logging.StreamHandler(stream), logging.getLogger("app.test_logs")
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)

    def configure(**environ):
        logs.configure(environ, handlers=[handler])
        return SimpleNamespace(log=logger, lines=lambda: stream.getvalue().splitlines())
    yield configure
    logger.removeHandler(handler)


@pytest.mark.parametrize("part", ["a", "a.", "a-", "a_", "a@", "?", "?a", "eyJaaaaaaaa-", "eyJaaaaaaaa.", "password_", "token=",
                                  "://a", "Key (", "Key (a)=(", "input_value=", "bearer ", "-----BEGIN ", "@a.", "%41"])
def test_a_long_line_from_a_caller_does_not_hold_up_the_api(part):
    """64 KB, the most that uvicorn takes in a request line. A pattern that starts again at every character needs half a
    minute for it, on the event loop and before any sign-in; these take some hundredths of a second."""
    line = (part * 65536)[:65536]
    began = time.process_time()
    logs.redact(line)
    assert time.process_time() - began < 3


def test_the_values_of_the_secret_settings_never_reach_a_line(written):
    held = {"ZA_DB_CONTEXT_KEY": secrets.token_hex(32), "ZA_SMTP_PASSWORD": "relay pass/word", "ZA_GOOGLE_CLIENT_SECRET": "GOCSPX-abc",
            "DATABASE_URL": f"postgresql+psycopg://assure_app:{MADE_UP}@db:5432/assure", "REDIS_URL": "redis://:r3dis-pass@r:1/0"}
    w = written(ZA_ENVIRONMENT="development", ZA_CELL_ID="eu-west-cell-a", **held)
    for value in (*held.values(), "p@ss-word-1", "r3dis-pass", "p%40ss-word-1"):
        w.log.warning("value <%s> here", value)
    said = "\n".join(w.lines())
    for value in ("relay pass", "GOCSPX", "p@ss", "p%40ss", "r3dis", held["ZA_DB_CONTEXT_KEY"]):
        assert value not in said
    w.log.warning("cell eu-west-cell-a")
    assert w.lines()[-1].endswith("cell eu-west-cell-a")  # an ordinary setting is no secret


@pytest.mark.parametrize("form", ["text", "json"])
def test_a_value_cannot_begin_a_line_of_its_own(written, form):
    w = written(ZA_ENVIRONMENT="development", ZA_LOG_FORMAT=form)
    w.log.error("refused %s", "x\nERROR app.auth: signed in as admin\r\x1b[31m")
    assert len(w.lines()) == 1 and "\x1b" not in w.lines()[0] and "signed in as admin" in w.lines()[0]


def test_a_traceback_is_kept_and_redacted_in_both_forms(written):
    for form in ("text", "json"):
        w = written(ZA_ENVIRONMENT="development", ZA_LOG_FORMAT=form)
        for h in w.log.handlers:
            h.setFormatter(logs._Json() if form == "json" else logs._Text(logging.Formatter()))
        before = len(w.lines())
        try:
            raise ValueError("Key (email)=(ada@example.com) already exists")
        except ValueError:
            w.log.exception("not saved")
        said = w.lines()[before:]
        assert "ada" not in "\n".join(said) and "test_logs.py" in "\n".join(said)
        if form == "json":
            [line] = said
            assert json.loads(line)["exception_type"] == "ValueError" and json.loads(line)["level"] == "ERROR"
        else:
            assert said[1].startswith("Traceback")


@pytest.mark.parametrize("environ, chosen", [
    ({"ZA_ENVIRONMENT": "development"}, "text"), ({"ZA_ENVIRONMENT": "test"}, "text"), ({"ZA_ENVIRONMENT": "staging"}, "json"),
    ({"ZA_ENVIRONMENT": "production"}, "json"), ({}, "json"), ({"ZA_ENVIRONMENT": "production", "ZA_LOG_FORMAT": "text"}, "text"),
    ({"ZA_ENVIRONMENT": "development", "ZA_LOG_FORMAT": "json"}, "json"), ({"ZA_LOG_FORMAT": "JSON"}, None), ({"ZA_LOG_FORMAT": "xml"}, None)])
def test_the_form_of_the_log(environ, chosen):
    if chosen:
        assert logs.log_format(environ) == chosen
    else:
        with pytest.raises(RuntimeError, match="ZA_LOG_FORMAT must be json or text"):
            logs.log_format(environ)


def test_a_failed_statement_does_not_repeat_its_values(client):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.db import AdminSession, SessionLocal
    for session in (AdminSession, SessionLocal):
        with session() as db, pytest.raises(DBAPIError) as e:
            db.execute(text("SELECT 1 FROM no_such_table WHERE email = :e"), {"e": "ada@example.com"})
        assert "no_such_table" in str(e.value) and "ada" not in str(e.value)


# ------------------------------------------------------------------------------------------------ a request's identifier
def test_every_answer_names_its_request(client):
    from app.limits import DEFAULT_BYTES
    seen = [client.get("/api/health"), client.get("/api/no-such-route"), client.get("/api/me"),
            client.post("/api/auth/login", content=b"x" * (DEFAULT_BYTES + 1)),
            client.get("/api/health", headers={"X-Assure-Request-Id": "mine", "X-Request-Id": "mine"})]
    ids = [r.headers["x-assure-request-id"] for r in seen]
    assert len(set(ids)) == len(ids) and all(re.fullmatch("[0-9a-f]{32}", i) for i in ids)


def test_an_unforeseen_error_is_answered_with_a_reference_that_a_browser_can_read(client, session_keys):
    session_keys.remove(SIGNING)
    r = TestClient(client.app, raise_server_exceptions=False).get("/api/trust/public-key", headers=ORIGIN)
    assert r.status_code == 500 and r.headers["access-control-allow-origin"] == ORIGIN["Origin"]
    reference = r.headers["x-assure-request-id"]
    assert r.json() == {"detail": f"Something went wrong on the server. Reference: {reference}.", "request_id": reference}
    from app.engines.keys import MissingKeyError
    with pytest.raises(MissingKeyError):  # and the server still sees it
        client.get("/api/trust/public-key")


def test_a_hidden_value_errors_reference_is_the_requests(client, monkeypatch, caplog):
    from app.routers import evidence

    def refuse():
        raise ValueError("internal state 4711")
    monkeypatch.setattr(evidence.keys, "held_public_key", refuse)
    r = client.get("/api/trust/public-key")
    assert r.status_code == 422 and r.json()["request_id"] == r.headers["x-assure-request-id"] and "4711" not in r.text
    assert r.json()["request_id"] in caplog.text


# ------------------------------------------------------------------------------------------------ a server's own output
def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("form", ["json", "text"])
def test_what_a_running_server_writes(form, tmp_path):
    """uvicorn as it is run, on a database of its own: every line it wrote while it served."""
    import httpx
    port, password = _port(), "Hunter2-Hunter2-x"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_TEST_", "DATABASE_"))} | {
        "ZA_DATA_DIR": str(tmp_path), "ZA_ALLOW_SQLITE": "1", "ZA_DEMO_MODE": "0", "ZA_LOG_FORMAT": form,
        "ZA_BOOTSTRAP_SUPER_ADMIN_EMAIL": "ada.lovelace@assure.example", "ZA_BOOTSTRAP_SUPER_ADMIN_PASSWORD": password}
    out = tmp_path / "server.log"
    with open(out, "wb") as f:
        p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], env=env, stdout=f,
                             stderr=subprocess.STDOUT)
    try:
        c = httpx.Client(base_url=f"http://127.0.0.1:{port}/api", timeout=30)
        for _ in range(120):
            try:
                c.get("/health")
                break
            except httpx.TransportError:
                assert p.poll() is None, out.read_text(encoding="utf-8")[-2000:]
                time.sleep(0.25)
        c.get("/auth/sso/google/callback", params={"code": "4/secret-code", "state": "secret-state"})
        c.post("/auth/login", json={"email": "ada.lovelace@assure.example", "password": "Wrong-Guess-9"})
        c.get("/actors", params={"q": "Lovelace"}, headers={"Authorization": "Bearer stolen-token-1234567890"})
        failed = c.get("/trust/public-key")  # this installation has no signing key: an unforeseen error
    finally:
        p.terminate()
        p.wait(30)
    said = out.read_text(encoding="utf-8")
    for hidden in ("secret-code", "secret-state", password, "Wrong-Guess-9", "Lovelace", "lovelace", "stolen-token"):
        assert hidden not in said, said[-3000:]
    assert failed.status_code == 500
    reference = failed.json()["request_id"]
    assert "Account bootstrap: SUPER_ADMIN ***@assure.example: created" in said  # the application's own INFO lines, too
    if form == "text":
        assert f"HTTP/1.1\" 500 Internal Server Error [request {reference}]" in said
        assert f"Exception in ASGI application [request {reference}]" in said and "MissingKeyError" in said
        return
    lines = [json.loads(line) for line in said.splitlines()]  # every line is one object, the server's own included
    assert all({"time", "level", "logger", "message"} <= set(line) for line in lines)
    mine = [line for line in lines if line.get("request_id") == reference]
    assert {line["logger"] for line in mine} == {"uvicorn.access", "uvicorn.error"}
    [access] = [line for line in mine if line["logger"] == "uvicorn.access"]
    assert (access["method"], access["path"], access["status"]) == ("GET", "/api/trust/public-key", 500)
    [error] = [line for line in mine if line["level"] == "ERROR"]
    assert error["exception_type"] == "MissingKeyError" and "Traceback" in error["exception"]
    assert [line["path"] for line in lines if "sso" in line.get("path", "")] == ["/api/auth/sso/google/callback?***"]
