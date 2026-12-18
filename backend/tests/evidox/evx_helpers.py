ORIGIN = "https://www.example.test"
READ_KEY, INCIDENT_KEY = "read-key-synthetic-0001", "incident-key-synthetic-0001"


def new_session(c, **kw):
    r = c.post("/public/v1/evidox/sessions", json={"locale": "en-GB", "ui_context": {"page": "public-home"}}, **kw)
    assert r.status_code == 201, r.text
    return r.json()["session_token"]


def ask(c, token, text="What does Zoiko Assure aim to do?", rid="evx_req_demo_001", **kw):
    return c.post("/public/v1/evidox/answers", json={"session_token": token, "request_id": rid, "text": text,
                  "locale": "en-GB", "ui_context": {"page": "public-home"}}, **kw)
