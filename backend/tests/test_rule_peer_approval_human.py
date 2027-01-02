"""Peer approval of a rule draft is a named human's act (POST /rules/drafts/{id}/peer-approve; routers/rules.py).

Controlling text:
  * RUL-REQ-021: "AI may suggest draft rule content but MUST NOT approve, publish, sign or directly mutate a PUBLISHED
    rule."
  * ZA-RUL-001 §10 authoring roles: the AI Assistant's prohibited actions are "Approve, publish, sign or directly mutate
    PUBLISHED rule".
  * The existing authorization mechanism (app/security.py): every route refuses AGENT actors (AGENT_WITHOUT_GRANT), and a
    route guarded with human=True also refuses every other non-HUMAN principal type (HUMAN_REQUIRED). Legal approval
    and publication already carried human=True; peer approval did not, so a SERVICE, SIGNED_CONTENT or
    EXTERNAL_AUDITOR principal holding the peer-review role could record a peer approval.

Pinned here:
  * every non-human principal type holding the peer-review role is refused (403), its refusal is recorded with its reason
    code, and nothing else is written: the draft stays IN_REVIEW with no peer reviewer;
  * a human peer reviewer still approves, the review flow continues to legal approval, and a refused attempt leaves the
    draft approvable by a human;
  * the existing refusals keep answering as before (author self-approval, a human without the role, an organisation
    principal, a draft not in review), and all three approval routes now share the human requirement.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"RPH-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
NON_HUMAN = {kind: f"rph-{kind.lower()}-{TAG.lower()}" for kind in ("SERVICE", "SIGNED_CONTENT", "EXTERNAL_AUDITOR", "AGENT")}
EXPECTED_DENIAL = {"SERVICE": "HUMAN_REQUIRED", "SIGNED_CONTENT": "HUMAN_REQUIRED", "EXTERNAL_AUDITOR": "HUMAN_REQUIRED",
                   "AGENT": "AGENT_WITHOUT_GRANT"}
HUMAN_NO_ROLE = f"rph-analyst-{TAG.lower()}"
TENANT, ORG_PEER = f"tenant-rph-{TAG.lower()}", f"rph-org-encoder-{TAG.lower()}"
S: dict = {}


def _ast(tag: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{tag}_root", "source_mappings": [f"sm_{tag}_root"],
            "children": [pred(f"{tag}_1", "entity.established_in_eu", "BOOLEAN", True),
                         pred(f"{tag}_2", "entity.financial_entity_type", "ENUM", "CREDIT_INSTITUTION")]}


def _vectors() -> list[dict]:
    facts = lambda eu, v: {"entity.established_in_eu": eu, "entity.financial_entity_type": v}  # noqa: E731
    return [{"vector_id": "P", "vector_class": "POSITIVE", "description": "in", "effective_at": "2025-06-01",
             "facts": facts(True, "CREDIT_INSTITUTION"), "expected_outcome": "APPLIES"},
            {"vector_id": "N", "vector_class": "NEGATIVE", "description": "out", "effective_at": "2025-06-01",
             "facts": facts(False, "PAYMENT_INSTITUTION"), "expected_outcome": "DOES_NOT_APPLY"},
            {"vector_id": "U", "vector_class": "UNKNOWN", "description": "unknown", "effective_at": "2025-06-01",
             "facts": facts({"unknown": "MISSING_REQUIRED_FACT"}, "CREDIT_INSTITUTION"), "expected_outcome": "UNCERTAIN"}]


def _body() -> dict:
    tag, p = f"s{secrets.token_hex(3)}", S["rv"]["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{tag}_{n}", "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    return {"obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(tag), "golden_vectors": _vectors(),
            "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps}


def _in_review(client) -> str:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body())
    assert r.status_code == 200, r.text
    did = r.json()["draft_id"]
    r = client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR))
    assert r.status_code == 200 and r.json()["status"] == "IN_REVIEW", r.text
    return did


def _step(client, did: str, step: str, actor: str):
    return client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))


def _draft_state(did: str) -> tuple:
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        return d.status, d.peer_reviewer_id, d.legal_reviewer_id, d.revision


def _last_denial(actor: str) -> str | None:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        row = db.execute(select(AuditEvent).where(AuditEvent.action == "authorization.denied", AuditEvent.actor_id == actor)
                         .order_by(AuditEvent.record_seq.desc())).scalars().first()
        return row.new_state if row else None


@pytest.fixture(scope="module")
def world(client):
    """A verified requirement and an obligation definition; platform principals of every non-human type holding the
    peer-review role (ENCODING_ENGINEER); a human without it; an organisation and its own encoding engineer."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Peer approval instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        for kind, aid in NON_HUMAN.items():
            add_principal(db, actor_id=aid, tenant_id=None, actor_type=kind, display_name=aid, roles=["ENCODING_ENGINEER"])
        add_principal(db, actor_id=HUMAN_NO_ROLE, tenant_id=None, actor_type="HUMAN", display_name=HUMAN_NO_ROLE,
                      roles=["CONTENT_ANALYST"])
        add_principal(db, actor_id=ORG_PEER, tenant_id=TENANT, actor_type="HUMAN", display_name=ORG_PEER,
                      roles=["ENCODING_ENGINEER"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Peer Review Act",
        "locator": f"OJ L {TAG}/rph", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RPH-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    S["rv"] = r.json()
    assert client.post(f"/api/catalog/requirements/{S['rv']['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RPH_{TAG}_ODEF", title="Peer approval definition", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.flush()
        S["odef"] = o.obligation_definition_id
        db.commit()
    return True


# --------------------------------------------------------------------------------- non-human principals refused
@pytest.mark.parametrize("kind", list(NON_HUMAN))
def test_a_non_human_principal_holding_the_peer_review_role_cannot_peer_approve(client, world, kind):
    did = _in_review(client)
    before = db_fingerprint()
    r = _step(client, did, "peer-approve", NON_HUMAN[kind])
    assert r.status_code == 403, r.text
    assert _last_denial(NON_HUMAN[kind]) == EXPECTED_DENIAL[kind]
    assert db_fingerprint() == before  # only the refusal's own authorization.denied record is written
    assert _draft_state(did)[:2] == ("IN_REVIEW", None)


@pytest.mark.parametrize("kind", list(NON_HUMAN))
def test_a_refused_attempt_leaves_the_draft_approvable_by_a_human(client, world, kind):
    did = _in_review(client)
    assert _step(client, did, "peer-approve", NON_HUMAN[kind]).status_code == 403
    r = _step(client, did, "peer-approve", PEER)
    assert r.status_code == 200, r.text
    assert r.json()["peer_reviewer_id"] == PEER


# -------------------------------------------------------------------------------------- human approval unchanged
def test_a_human_peer_reviewer_approves_and_the_review_flow_continues(client, world):
    did = _in_review(client)
    revision = _draft_state(did)[3]
    r = _step(client, did, "peer-approve", PEER)
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["peer_reviewer_id"]) == ("IN_REVIEW", PEER)
    r = _step(client, did, "legal-approve", LEGAL)
    assert r.status_code == 200, r.text
    assert _draft_state(did) == ("VERIFIED", PEER, LEGAL, revision)


# ----------------------------------------------------------------------------------- existing refusals unchanged
def test_the_author_still_cannot_peer_approve_their_own_draft(client, world):
    """ENCODING_ENGINEER also authors; the separation-of-duties refusal is unchanged."""
    r = client.post("/api/rules/drafts", headers=H(PEER), json=_body())
    did = r.json()["draft_id"]
    assert _step(client, did, "submit-review", PEER).status_code == 200
    r = _step(client, did, "peer-approve", PEER)
    assert (r.status_code, r.json()["detail"]) == (403, "Separation of duties: author cannot peer-approve")
    assert _draft_state(did)[:2] == ("IN_REVIEW", None)


@pytest.mark.parametrize("actor", ["HUMAN_NO_ROLE", "ORG_PEER"])
def test_a_human_without_the_platform_peer_review_role_is_still_refused(client, world, actor):
    """A platform human lacking the permission, and an organisation's own encoding engineer (a platform function)."""
    did = _in_review(client)
    who = {"HUMAN_NO_ROLE": HUMAN_NO_ROLE, "ORG_PEER": ORG_PEER}[actor]
    before = db_fingerprint()
    assert _step(client, did, "peer-approve", who).status_code == 403
    assert _last_denial(who) == {"HUMAN_NO_ROLE": "MISSING_PERMISSION", "ORG_PEER": "PLATFORM_FUNCTION"}[actor]
    assert db_fingerprint() == before


def test_a_draft_not_in_review_is_still_refused_for_a_human(client, world):
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body())
    did = r.json()["draft_id"]
    r = _step(client, did, "peer-approve", PEER)
    assert (r.status_code, r.json()["detail"]) == (409, "Draft not in review")


# ------------------------------------------------------------------------------------- the three approval routes
@pytest.mark.parametrize("step", ["peer-approve", "legal-approve", "publish"])
def test_every_approval_route_requires_a_human_principal(client, world, step):
    """A SERVICE principal holding the route's role is refused HUMAN_REQUIRED on peer approval, legal approval and
    publication alike (RUL-REQ-021: approve, publish, sign)."""
    from app.db import AdminSession
    role = {"peer-approve": "ENCODING_ENGINEER", "legal-approve": "CONTENT_LEGAL_REVIEWER",
            "publish": "CONTENT_RELEASE_MANAGER"}[step]
    aid = f"rph-svc-{step}-{TAG.lower()}"
    with AdminSession() as db:
        add_principal(db, actor_id=aid, tenant_id=None, actor_type="SERVICE", display_name=aid, roles=[role])
        db.commit()
    did = _in_review(client)
    before = db_fingerprint()
    r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(aid),
                    json={"label": f"rph-{did[:8]}", "changelog": "x"} if step == "publish" else None)
    assert r.status_code == 403, r.text
    assert _last_denial(aid) == "HUMAN_REQUIRED"
    assert db_fingerprint() == before
