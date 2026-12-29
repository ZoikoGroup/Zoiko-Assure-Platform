"""AI governance writes are attributed, audited and typed (SQLite and PostgreSQL).

Controlling text: ZA-ARCH-001 §12 (the ten AI asset kinds), FR-AI-001 "AI assets are registered with owner, entity,
purpose, provider/model, environment and component bill of materials", FR-AI-004 authority is granted per action class,
scope and expiry; IAM-REQ-037 "Every material privileged action MUST record principal ..."; DOM INV-14; ZA-API-001 §20;
API-REQ-014 and -033 (typed, bounded input).

Defects corrected (app/routers/ai.py, POST /evidence/upload):
  * Registering an AI asset and recording a version of it wrote no audit record. A version that changed the purpose,
    provider or environment but not the model left no trace of who had changed it at all.
  * A legal entity could be given AI versions and hold an agent's authority: any subject of the organisation was taken.
  * An unknown `requested_authority` was an error 500 once a grant for the action existed, as was a `resource` that is
    not an object. A grant could end before it began, and a very long one, or a very long evidence validity, was an
    error 500.
  * Any text was an asset kind, and text longer than its column was an error 500 on PostgreSQL.
"""
from __future__ import annotations

import secrets

import pytest

from conftest import H

LEAD, READER, SERVICE = "actor-aigov", "actor-cco", "actor-svc"
VERSION = {"version_label": "1.0.0", "purpose": "Draft supplier letters", "provider": "Provider", "model": "model-a",
           "environment": "PRODUCTION", "agbom": [{"type": "MODEL", "ref": "model-a"}]}
ENTITY_SUBJECT = "subj-entity-eu"  # a legal entity of the same organisation


def _post(client, path, body, actor=LEAD, expect=200):
    r = client.post(f"/api{path}", json=body, headers=H(actor))
    assert r.status_code == expect, r.text
    return r.json()


def _records(client, object_id: str) -> list[dict]:
    r = client.get("/api/audit-events", params={"object_id": object_id}, headers=H(READER))
    assert r.status_code == 200, r.text
    return r.json()["items"]


@pytest.fixture(scope="module")
def entity(client) -> str:
    return client.get("/api/org/tenant", headers=H(READER)).json()["entities"][0]["entity_id"]


@pytest.fixture
def asset(client, entity) -> str:
    return _post(client, "/ai/assets", {"entity_id": entity, "display_name": f"Letters {secrets.token_hex(3)}",
                                        "asset_kind": "AGENT", **VERSION})["subject_id"]


def test_a_registration_is_audited_with_its_actor(client, asset):
    (rec,) = _records(client, asset)
    assert (rec["action"], rec["actor_id"], rec["new_state"]) == ("ai_asset.register", LEAD, "1.0.0")
    assert "AGENT" in rec["reason"] and "model-a" in rec["reason"]


@pytest.mark.parametrize("change,named,reclassify", [
    ({"purpose": "Send supplier letters"}, "purpose", False), ({"environment": "TEST"}, "environment", False),
    ({"provider": "Other"}, "provider", False), ({"model": "model-b"}, "model", True), ({"agbom": []}, "agbom", True)])
def test_every_version_is_audited_and_says_what_changed(client, asset, change, named, reclassify):
    r = _post(client, f"/ai/assets/{asset}/versions", {**VERSION, "version_label": "1.1.0", **change})
    assert r["reclassification_required"] is reclassify
    rec = _records(client, asset)[0]
    assert (rec["action"], rec["actor_id"], rec["prior_state"], rec["new_state"]) == (
        "ai_asset.version_record", LEAD, "1.0.0", "1.1.0")
    assert rec["reason"] == (f"Changed: version_label, {named}; reclassification "
                             f"{'required' if reclassify else 'not required'}")


def test_the_events_name_the_actor(client, asset):
    _post(client, f"/ai/assets/{asset}/versions", {**VERSION, "model": "model-b"})
    events = [e for e in client.get("/api/outbox", params={"limit": 200}, headers=H(READER)).json()
              if e["aggregate_id"] == asset]
    assert {e["event_type"] for e in events} == {"ai_asset.registered", "ai_asset.reclassification_required"}
    assert {(e["actor_ref"] or {}).get("actor_id") for e in events} == {LEAD}


def _grant(agent, **over):
    return {"agent_subject_id": agent, "action_class": "PREPARE_LETTER", "authority_level": "A2", "scope": "suppliers",
            "reversibility": "REVERSIBLE", **over}


def test_only_an_ai_asset_has_versions_or_authority(client):
    """404, as for a subject that does not exist; nothing is recorded."""
    from test_authorization import db_fingerprint
    before = db_fingerprint()
    _post(client, f"/ai/assets/{ENTITY_SUBJECT}/versions", VERSION, expect=404)
    _post(client, "/ai/grants", _grant(ENTITY_SUBJECT), expect=404)
    _post(client, "/ai/decisions", {"agent_subject_id": ENTITY_SUBJECT, "action_class": "x", "scope": "y"}, SERVICE, 404)
    _post(client, "/ai/acs/evaluate", {"agent": {"id": ENTITY_SUBJECT}, "action": {"type": "x"}}, SERVICE, 404)
    assert db_fingerprint() == before


@pytest.mark.parametrize("change", [{"asset_kind": "ROBOT"}, {"display_name": "  "}, {"display_name": "x" * 201},
                                    {"version_label": "v" * 49}, {"provider": "p" * 121}, {"model": ""},
                                    {"environment": "e" * 65}, {"purpose": ""}])
def test_a_registration_outside_the_registry_is_refused(client, entity, change):
    _post(client, "/ai/assets", {"entity_id": entity, "display_name": "x", "asset_kind": "AGENT", **VERSION, **change},
          expect=422)


@pytest.mark.parametrize("days", [0, -5, 36_501, 10 ** 12, "x"])
def test_a_grant_must_end_after_it_begins_on_a_date_that_exists(client, asset, days):
    _post(client, "/ai/grants", _grant(asset, expires_in_days=days), expect=422)


@pytest.mark.parametrize("authority,decision", [("A0", "PERMIT"), ("A2", "PERMIT"), ("A3", "DENY"), ("A4", "DENY")])
def test_a_decision_and_the_adapter_agree(client, asset, authority, decision):
    _post(client, "/ai/grants", _grant(asset))
    d = _post(client, "/ai/decisions", {"agent_subject_id": asset, "action_class": "PREPARE_LETTER", "scope": "suppliers",
                                        "requested_authority": authority}, SERVICE)
    a = _post(client, "/ai/acs/evaluate", {"agent": {"id": asset}, "action": {"type": "PREPARE_LETTER"},
                                           "resource": {"scope": "suppliers"}, "authority": authority}, SERVICE)
    assert d["decision"] == decision and a["decision"] == {"PERMIT": "allow", "DENY": "deny"}[decision]


def test_an_unknown_authority_is_refused_even_where_a_grant_exists(client, asset):
    _post(client, "/ai/grants", _grant(asset))
    for wrong in ("A9", "a2", "", None, 2):
        _post(client, "/ai/decisions", {"agent_subject_id": asset, "action_class": "PREPARE_LETTER", "scope": "suppliers",
                                        "requested_authority": wrong}, SERVICE, 422)


@pytest.mark.parametrize("change", [{"agent": "x"}, {"agent": {}}, {"agent": {"id": "s" * 37}}, {"agent": {"id": 5}},
                                    {"action": {}}, {"action": None}, {"resource": "suppliers"},
                                    {"resource": {"scope": 1}}, {"authority": "A9"}, {"hook": {}},
                                    {"action": {"type": "x", "limit": 100}}])
def test_an_unsupported_acs_request_is_refused(client, change):
    """The last two: a member that the adapter does not map may be a condition, which the decision would not have
    considered (API-REQ-014)."""
    _post(client, "/ai/acs/evaluate", {"agent": {"id": "subj-ai-payables"}, "action": {"type": "x"}, **change}, SERVICE, 422)


@pytest.mark.parametrize("days,until", [("0", "2026-02-01"), ("-5", "2026-02-01"), ("36501", "2026-02-01"),
                                        ("99999999999", "2026-02-01"), ("400", "9999-12-31")])
def test_evidence_cannot_be_valid_until_a_date_that_does_not_exist(client, entity, days, until):
    r = client.post("/api/evidence/upload", headers=H("actor-owner"), files={"file": ("a.txt", b"x", "text/plain")},
                    data={"entity_id": entity, "title": "t", "coverage_from": "2026-01-01T00:00:00Z",
                          "coverage_to": f"{until}T00:00:00Z", "validity_days": days})
    assert r.status_code == 422, r.text
