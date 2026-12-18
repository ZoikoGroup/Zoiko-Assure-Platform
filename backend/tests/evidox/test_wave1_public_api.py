"""BLD-005/006/007: S-01 lifecycle, A-01 guardrails and contract negatives, F-01. Synthetic data only."""
import dataclasses
import datetime as dt

from fastapi.testclient import TestClient

from evx_helpers import ORIGIN, ask, new_session

SES = "/public/v1/evidox/sessions"
ANS = "/public/v1/evidox/answers"
FB = "/public/v1/evidox/feedback"


def test_session_is_opaque_expiring_and_limited(client):
    r = client.post(SES, json={"locale": "en-GB", "ui_context": {"page": "public-home"}})
    b = r.json()
    assert r.status_code == 201 and len(b["session_token"]) >= 40
    assert b["limits"]["max_question_chars"] == 2000 and b["expires_at"].endswith("Z")
    assert r.headers["cache-control"] == "no-store"
    assert not any(k in b for k in ("tenant_id", "session_id", "user_id"))


def test_disabled_flag_is_enforced_server_side(make_app):
    c = TestClient(make_app(public_v1_enabled=False), headers={"Origin": ORIGIN})
    assert c.post(SES, json={"locale": "en-GB", "ui_context": {"page": "public-home"}}).status_code == 503


def test_origin_not_allowed(client):
    r = client.post(SES, json={"locale": "en-GB", "ui_context": {"page": "public-home"}}, headers={"Origin": "https://evil.test"})
    assert r.status_code == 403


def test_non_mock_mode_without_allowlist_rejects(make_app):
    import pytest
    with pytest.raises(RuntimeError):  # integrated mode refuses to start with no origin list / keys / baseline ids
        make_app(mode="integrated", allowed_origins=())


def test_session_bound_to_origin(make_app):
    c = TestClient(make_app(allowed_origins=(ORIGIN, "https://other.test")))
    tok = new_session(c, headers={"Origin": ORIGIN})
    assert ask(c, tok, headers={"Origin": "https://other.test"}).status_code == 401


def test_unknown_tampered_and_expired_tokens_share_one_error(client, make_app):
    tok = new_session(client)
    bad = ask(client, tok[:-2] + "xx")
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "session_invalid"
    # expire it
    from app.evidox.store import PublicSession
    store = client.app.state.store
    with store.session() as db:
        db.query(PublicSession).update({"expires_at": dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)})
        db.commit()
    r = ask(client, tok, rid="evx_req_demo_004")
    assert r.status_code == 401 and r.json()["error"]["code"] == "session_invalid"


def test_answer_fail_closed_envelope(client):
    r = ask(client, new_session(client))
    b = r.json()
    assert r.status_code == 200 and b["answer_kind"] == "unavailable"
    assert b["response_id"].startswith("evx_r_") and b["correlation_id"].startswith("evx_c_")
    assert b["citations"] == [] and b["corpus_release_id"] is None


def test_oversize_is_413_and_boundary_2000_ok(client):
    tok = new_session(client)
    assert ask(client, tok, text="a" * 2001, rid="evx_req_big_0001").status_code == 413
    assert ask(client, tok, text="a" * 2000, rid="evx_req_big_0002").status_code == 200


def test_unknown_field_and_bad_media_type_and_bad_json(client):
    tok = new_session(client)
    body = {"session_token": tok, "request_id": "evx_req_inj_0001", "text": "hi", "locale": "en-GB",
            "ui_context": {"page": "public-home"}, "tenant_id": "t-1"}
    assert client.post(ANS, json=body).status_code == 422
    assert client.post(ANS, content=b"x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post(ANS, content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 422
    assert client.post(ANS, content=b"x" * 20000, headers={"Content-Type": "application/json"}).status_code == 413


def test_validation_error_does_not_echo_input(client):
    r = client.post(ANS, json={"session_token": "SECRET-LOOKING-VALUE", "text": ""})
    assert r.status_code == 422 and "SECRET-LOOKING-VALUE" not in r.text


def test_request_id_idempotent_and_conflict(client):
    tok = new_session(client)
    a, b = ask(client, tok, rid="evx_req_idem_01"), ask(client, tok, rid="evx_req_idem_01")
    assert a.json() == b.json()
    c = ask(client, tok, text="a different question", rid="evx_req_idem_01")
    assert c.status_code == 409


def test_session_rate_limit_and_budget(make_app):
    c = TestClient(make_app(session_requests_per_minute=3), headers={"Origin": ORIGIN})
    tok = new_session(c)
    codes = [ask(c, tok, rid=f"evx_req_rl_{i:04d}").status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    c2 = TestClient(make_app(session_max_requests=2), headers={"Origin": ORIGIN})
    t2 = new_session(c2)
    assert [ask(c2, t2, rid=f"evx_req_bd_{i:04d}").status_code for i in range(3)] == [200, 200, 429]


def test_session_creation_throttled_per_ip(make_app):
    c = TestClient(make_app(session_creates_per_minute_per_ip=2), headers={"Origin": ORIGIN})
    codes = [c.post(SES, json={"locale": "en", "ui_context": {"page": "public-home"}}).status_code for _ in range(3)]
    assert codes == [201, 201, 429]


def test_feedback_only_for_known_response(client):
    tok = new_session(client)
    rid = ask(client, tok).json()["response_id"]
    ok = client.post(FB, json={"session_token": tok, "response_id": rid, "rating": "not_helpful", "reason_code": "missing_detail"})
    assert ok.status_code == 202
    assert client.post(FB, json={"session_token": tok, "response_id": rid, "rating": "helpful"}).status_code == 202  # idempotent
    unknown = client.post(FB, json={"session_token": tok, "response_id": "evx_r_" + "0" * 20, "rating": "helpful"})
    assert unknown.status_code == 404
    free = client.post(FB, json={"session_token": tok, "response_id": rid, "rating": "helpful", "comment": "free text"})
    assert free.status_code == 422
    other = new_session(client)
    assert client.post(FB, json={"session_token": other, "response_id": rid, "rating": "helpful"}).status_code == 404


def test_no_visitor_text_stored(client):
    tok = new_session(client)
    ask(client, tok, text="PRIVATE-CANARY-STRING-XYZ")
    import sqlite3
    path = client.app.state.settings.database_url.replace("sqlite:///", "")
    blob = b"".join(l.encode() if isinstance(l, str) else l for l in sqlite3.connect(path).iterdump())
    assert b"PRIVATE-CANARY-STRING-XYZ" not in blob


def test_security_headers_and_no_docs(client):
    r = client.post(SES, json={"locale": "en-GB", "ui_context": {"page": "public-home"}})
    assert r.headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in r.headers["content-security-policy"]
    assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404
