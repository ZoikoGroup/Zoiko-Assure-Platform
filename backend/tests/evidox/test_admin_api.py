"""The internal endpoints behind WF-KB-01 / 01B and WF-OPS-01 (admin_api.py): service-key only, no browser Origin, and every
governance rule still enforced by editorial.py (separation of duties, reasons, revocation). Synthetic data only."""
import dataclasses
import datetime as dt

import pytest
from fastapi.testclient import TestClient

from evx_helpers import INCIDENT_KEY, ORIGIN, READ_KEY

ED_KEY = "editorial-key-synthetic-0001"
NOW = dt.datetime.now(dt.timezone.utc)
B = "/internal/v1/evidox"


@pytest.fixture()
def app_client(make_app):
    from app.evidox.config import key_digest
    app = make_app(editorial_key_digest=key_digest(ED_KEY))
    return app, TestClient(app)          # no Origin header: this is a server-side caller


def hdr(actor="erin", role="editor", key=ED_KEY):
    return {"Authorization": f"Bearer {key}", "X-Editorial-Actor": actor, "X-Editorial-Role": role}


def add_source(app, sid="ZA-PUB-001"):
    from app.evidox import editorial
    with app.state.store.session() as db:
        editorial.add_source_revision(db, app.state.settings, editorial.Actor("erin", "editor"), source_id=sid, revision="r1",
                                      canonical_url="https://www.example.org/x", title="Overview", owner_role="Product", licence="owned",
                                      provenance="synthetic", spans=["Designed to connect regulation to evidence."],
                                      valid_from=NOW - dt.timedelta(days=1), valid_to=NOW + dt.timedelta(days=300))
        db.commit()


def test_gate_requires_the_editorial_key_a_named_actor_and_no_browser_origin(app_client):
    app, c = app_client
    url = f"{B}/editorial/sources"
    assert c.get(url).status_code == 403
    assert c.get(url, headers=hdr(key="wrong-key")).status_code == 403
    assert c.get(url, headers=hdr(key=READ_KEY)).status_code == 403            # an ops key is not an editorial key
    assert c.get(url, headers=hdr(key=INCIDENT_KEY)).status_code == 403
    assert c.get(url, headers=hdr(role="superuser")).status_code == 403
    assert c.get(url, headers=hdr(actor="")).status_code == 403
    assert c.get(url, headers={**hdr(), "Origin": ORIGIN}).status_code == 403   # a browser can never use it
    assert c.get(url, headers=hdr()).status_code == 200
    unset = TestClient(app.__class__ and __import__("app.evidox.app", fromlist=["x"]).create_app(
        dataclasses.replace(app.state.settings, editorial_key_digest=""), app.state.store))
    assert unset.get(url, headers=hdr()).status_code == 403                    # no key configured: closed


def test_source_lifecycle_with_separation_of_duties_and_audit(app_client):
    app, c = app_client
    add_source(app)
    src = c.get(f"{B}/editorial/sources", headers=hdr()).json()["sources"]
    assert src[0]["revisions"][0]["state"] == "draft" and src[0]["revisions"][0]["span_count"] == 1
    base = f"{B}/editorial/sources/ZA-PUB-001/r1"
    assert c.get(base, headers=hdr()).json()["spans"][0]["text"].startswith("Designed")
    assert c.post(f"{base}/submit", headers=hdr("erin", "reviewer")).status_code == 409        # wrong role for the action
    assert c.post(f"{base}/submit", headers=hdr("erin", "editor")).status_code == 200
    r = c.post(f"{base}/approve", json={"reason": "checked"}, headers=hdr("erin", "reviewer"))
    assert r.status_code == 409 and "cannot approve their own" in r.json()["error"]["message"]    # author cannot approve
    assert c.post(f"{base}/approve", json={"reason": " "}, headers=hdr("rae", "reviewer")).status_code == 409   # a reason is required
    assert c.post(f"{base}/approve", json={"reason": "checked"}, headers=hdr("rae", "reviewer")).status_code == 200
    assert c.get(base, headers=hdr()).json()["revision"]["state"] == "published"
    assert c.post(f"{base}/revoke", json={"reason_code": "source_withdrawn"}, headers=hdr("rae", "editor")).status_code == 409
    assert c.post(f"{base}/revoke", json={"reason_code": "source_withdrawn"}, headers=hdr("rae", "reviewer")).status_code == 200
    rev = c.get(base, headers=hdr()).json()["revision"]
    assert rev["state"] == "revoked" and rev["revocation_reason"] == "source_withdrawn"
    audit = c.get(f"{B}/editorial/audit", headers=hdr()).json()["records"]
    assert {a["action"] for a in audit} >= {"source.revision.submit", "source.revision.approve", "source.revoke"}


def test_inputs_are_validated_and_unknown_fields_refused(app_client):
    app, c = app_client
    add_source(app)
    assert c.get(f"{B}/editorial/sources/..%2Fx/r1", headers=hdr()).status_code in (404, 405, 422)
    assert c.get(f"{B}/editorial/sources/ZA-PUB-001/latest", headers=hdr()).status_code == 422
    assert c.get(f"{B}/editorial/sources/NOPE-001/r1", headers=hdr()).status_code == 404
    base = f"{B}/editorial/sources/ZA-PUB-001/r1"
    assert c.post(f"{base}/approve", json={"reason": "x", "extra": 1}, headers=hdr("rae", "reviewer")).status_code == 422
    assert c.post(f"{base}/delete", headers=hdr()).status_code == 422                          # only the listed actions exist
    assert c.post(f"{base}/approve", content="not json", headers={**hdr("rae", "reviewer"), "Content-Type": "application/json"}).status_code == 422


def test_faq_flow_lists_blockers_and_needs_two_reviewers_when_high_risk(app_client):
    app, c = app_client
    from app.evidox import editorial
    add_source(app)
    with app.state.store.session() as db:
        ed = editorial.Actor("erin", "editor")
        editorial.import_seed(db, ed, [{"kb_id": "KB-01", "title": "t", "draft_text": "Designed to help.", "owner": "Product", "high_risk": True}])
        db.commit()
    faq = c.get(f"{B}/editorial/faqs", headers=hdr()).json()["faqs"][0]
    assert faq["state"] == "DRAFT" and faq["blockers"] and faq["needed_approvals"] == 2
    assert c.post(f"{B}/editorial/faqs/KB-01/submit", headers=hdr()).status_code == 409        # blockers stop a submission
    assert c.post(f"{B}/editorial/faqs/KB-01/approve", json={"reason": "x"}, headers=hdr("rae", "reviewer")).status_code == 409


def test_ops_summary_reads_state_and_needs_an_ops_key(app_client):
    app, c = app_client
    assert c.get(f"{B}/ops/summary").status_code == 403
    assert c.get(f"{B}/ops/summary", headers={"Authorization": f"Bearer {ED_KEY}"}).status_code == 403
    assert c.get(f"{B}/ops/summary", headers={"Authorization": f"Bearer {READ_KEY}", "Origin": ORIGIN}).status_code == 403
    s = c.get(f"{B}/ops/summary", headers={"Authorization": f"Bearer {READ_KEY}"}).json()
    assert s["database"] == "ok" and s["generation"] in ("enabled", "disabled") and "answers_by_kind" in s["metrics"] and s["receipts"] == []
    c.post(f"{B}/disable-generation", json={"incident_id": "INC-1", "reason_code": "provider_incident", "requested_state": "disabled"},
           headers={"Authorization": f"Bearer {INCIDENT_KEY}"})
    s = c.get(f"{B}/ops/summary", headers={"Authorization": f"Bearer {READ_KEY}"}).json()
    assert s["generation"] == "disabled" and s["receipts"][0]["incident_id"] == "INC-1"
