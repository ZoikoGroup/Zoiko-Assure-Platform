"""Optimistic revision on rule-draft edits (PUT /rules/drafts/{id}; routers/rules.py _etag, _if_match_holds).

Controlling text and established contracts:
  * ZA-RUL-001 §17: "PUT /rule-drafts/{id} Edit draft using optimistic revision. Each save creates auditable draft
    revision." API-REQ-006: mutable revisioned resources use optimistic concurrency/preconditions where lost update
    could matter.
  * ZA-API-001 §04: If-Match "value is current ETag"; ETag "Represents mutable resource revision".
  * ZA-API-001 §09: "Mutable draft/config: Response includes ETag; update requires If-Match. Stale revision -> 412
    precondition_failed." "ETags are opaque quoted values derived from the server resource revision/representation.
    Clients compare but do not parse them. Weak ETags are not used for concurrency-sensitive mutations." Conflict detail:
    412, application/problem+json, type .../problems/precondition-failed, title "Resource revision changed", status,
    code "precondition_failed", resource_id, current_etag (request_id: no request identifier exists in this API yet, so
    none is given).
  * RFC 9110 §13.1.1 (If-Match evaluation): "*" holds for an existing resource; a list of entity-tags holds if one
    matches under the strong comparison; otherwise the condition is false. §13.2.1: preconditions are evaluated after
    the checks that need no request content, just before the content is processed.
  * Not required here (TASK-051): the frontend's edits send no If-Match yet, so a request without one is answered as
    before. Making it mandatory waits for the frontend.

The concurrency test (PostgreSQL only; SQLite has no row locks) holds one edit with the draft row locked and reads from
pg_blocking_pids and pg_locks that the other queues at that row; nothing is inferred from timing.
"""
from __future__ import annotations

import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"ROR-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TENANT, ORG_CCO = f"tenant-ror-{TAG.lower()}", f"ror-cco-{TAG.lower()}"
PROBLEM_TYPE = "https://api.zoikoassure.com/problems/precondition-failed"
S: dict = {}


# ------------------------------------------------------------------------------------------------------------ helpers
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


def _body(**over) -> dict:
    tag, p = f"s{secrets.token_hex(3)}", S["rv"]["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{tag}_{n}", "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    return {"obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(tag), "golden_vectors": _vectors(),
            "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps, **over}


def _create(client):
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=_body())
    assert r.status_code == 200, r.text
    return r


def _etag_of(client, did: str) -> str:
    r = client.get(f"/api/rules/drafts/{did}", headers=H(AUTHOR))
    assert r.status_code == 200, r.text
    return r.headers["ETag"]


def _put(c, did: str, body: dict, if_match: str | None = None, actor: str = AUTHOR):
    headers = {**H(actor), **({"If-Match": if_match} if if_match is not None else {})}
    return c.put(f"/api/rules/drafts/{did}", headers=headers, json=body)


def _row(did: str):
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        db.expunge(d)
        return d


def _assert_precondition_failed(r, did: str, current: str) -> None:
    assert r.status_code == 412, r.text
    assert r.headers["content-type"].split(";")[0] == "application/problem+json"
    assert r.headers["ETag"] == current
    assert r.json() == {"type": PROBLEM_TYPE, "title": "Resource revision changed", "status": 412,
                        "code": "precondition_failed", "resource_id": did, "current_etag": current}


@pytest.fixture(scope="module")
def world(client):
    """A verified requirement, an obligation definition; an organisation and its CCO."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Optimistic revision instrument", jurisdiction="EU",
                          authority="Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=ORG_CCO, tenant_id=TENANT, actor_type="HUMAN", display_name=ORG_CCO, roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Revision Act",
        "locator": f"OJ L {TAG}/ror", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"ROR-{TAG}-REQ",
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
        o = ObligationDefinition(key=f"ROR_{TAG}_ODEF", title="Optimistic revision definition",
                                 instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.flush()
        S["odef"] = o.obligation_definition_id
        db.commit()
    return True


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Concurrent transactions. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ---------------------------------------------------------------------------------------------------- 1. the ETag
def test_creation_read_and_edit_answer_with_a_strong_quoted_etag_of_the_revision(client, world):
    created = _create(client)
    did = created.json()["draft_id"]
    tag1 = created.headers["ETag"]
    assert tag1.startswith('"') and tag1.endswith('"') and not tag1.startswith("W/")
    assert _etag_of(client, did) == tag1  # a read of the same revision answers the same tag
    edited = _put(client, did, _body(), if_match=tag1)
    assert edited.status_code == 200, edited.text
    tag2 = edited.headers["ETag"]
    assert tag2 != tag1 and _etag_of(client, did) == tag2 and edited.json()["revision"] == 2


def test_the_etag_changes_with_the_revision_only(client, world):
    """Actions that do not create a draft revision (validation, test, submission for review) leave the tag."""
    did = _create(client).json()["draft_id"]
    tag = _etag_of(client, did)
    for step in ("validate", "test", "submit-review"):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(AUTHOR)).status_code == 200, step
        assert _etag_of(client, did) == tag, step


def test_two_drafts_never_share_a_tag(client, world):
    a, b = (_create(client).json()["draft_id"] for _ in range(2))
    assert _etag_of(client, a) != _etag_of(client, b)  # both at revision 1
    r = _put(client, b, _body(), if_match=_etag_of(client, a))
    _assert_precondition_failed(r, b, _etag_of(client, b))


# ------------------------------------------------------------------------------------- 2. matching precondition
def test_a_matching_if_match_edits_the_draft(client, world):
    did = _create(client).json()["draft_id"]
    r = _put(client, did, _body(), if_match=_etag_of(client, did))
    assert r.status_code == 200, r.text
    assert (_row(did).revision, _row(did).status) == (2, "DRAFT")


@pytest.mark.parametrize("form", ["star", "star with spaces", "list containing it", "surrounded by spaces"])
def test_if_match_forms_that_hold_under_rfc_9110(client, world, form):
    did = _create(client).json()["draft_id"]
    current = _etag_of(client, did)
    value = {"star": "*", "star with spaces": " * ", "list containing it": f'"other", {current}',
             "surrounded by spaces": f"  {current}  "}[form]
    r = _put(client, did, _body(), if_match=value)
    assert r.status_code == 200, r.text
    assert _row(did).revision == 2


def test_an_edit_on_a_matching_tag_still_resets_review_as_before(client, world):
    did = _create(client).json()["draft_id"]
    assert client.post(f"/api/rules/drafts/{did}/submit-review", headers=H(AUTHOR)).status_code == 200
    assert client.post(f"/api/rules/drafts/{did}/peer-approve", headers=H(PEER)).status_code == 200
    r = _put(client, did, _body(), if_match=_etag_of(client, did))
    assert r.status_code == 200, r.text
    d = _row(did)
    assert (d.status, d.peer_reviewer_id, d.revision) == ("DRAFT", None, 2)


# --------------------------------------------------------------------------------------- 3. stale precondition
def test_a_stale_if_match_is_refused_with_412_and_nothing_is_written(client, world):
    did = _create(client).json()["draft_id"]
    stale = _etag_of(client, did)
    assert _put(client, did, _body(), if_match=stale).status_code == 200
    current = _etag_of(client, did)
    before = db_fingerprint()
    r = _put(client, did, _body(), if_match=stale)
    _assert_precondition_failed(r, did, current)
    assert db_fingerprint() == before
    assert _row(did).revision == 2


def test_the_lost_update_is_prevented_for_two_editors_holding_the_same_tag(client, world):
    did = _create(client).json()["draft_id"]
    seen = _etag_of(client, did)  # both editors read revision 1
    first, second = _body(), _body()
    assert _put(client, did, first, if_match=seen).status_code == 200
    r = _put(client, did, second, if_match=seen)
    _assert_precondition_failed(r, did, _etag_of(client, did))
    d = _row(did)
    assert (d.revision, d.ast) == (2, first["ast"])  # the first editor's content stands


def test_the_412_answer_names_the_tag_that_then_succeeds(client, world):
    did = _create(client).json()["draft_id"]
    stale = _etag_of(client, did)
    assert _put(client, did, _body(), if_match=stale).status_code == 200
    refused = _put(client, did, _body(), if_match=stale)
    assert refused.status_code == 412
    retried = _put(client, did, _body(), if_match=refused.json()["current_etag"])
    assert retried.status_code == 200 and _row(did).revision == 3, retried.text


# ---------------------------------------------------------------------------------- 4. missing and malformed values
def test_an_edit_without_if_match_is_answered_as_before(client, world):
    """Not required yet (the frontend sends none): the edit proceeds and a new tag is returned."""
    did = _create(client).json()["draft_id"]
    tag = _etag_of(client, did)
    r = _put(client, did, _body())
    assert r.status_code == 200, r.text
    assert (_row(did).revision, r.headers["ETag"] != tag) == (2, True)


@pytest.mark.parametrize("form", ["weak form of the current tag", "unquoted current tag", "empty", "unterminated quote",
                                  "bare word", "previous revision"])
def test_malformed_weak_or_non_matching_values_hold_false_and_are_refused(client, world, form):
    """RFC 9110 §13.1.1: only "*" or a list with a strongly matching entity-tag holds; "Otherwise, the condition is
    false." A weak tag never matches strongly (ZA-API-001 §09: no weak ETags for concurrency-sensitive mutations)."""
    did = _create(client).json()["draft_id"]
    assert _put(client, did, _body()).status_code == 200  # revision 2
    current = _etag_of(client, did)
    previous = current.replace(".2\"", ".1\"")
    value = {"weak form of the current tag": f"W/{current}", "unquoted current tag": current.strip('"'), "empty": "",
             "unterminated quote": current[:-1], "bare word": "revision-2", "previous revision": previous}[form]
    before = db_fingerprint()
    r = _put(client, did, _body(), if_match=value)
    _assert_precondition_failed(r, did, current)
    assert db_fingerprint() == before


# -------------------------------------------------------------------------------------------------- 5. precedence
def test_an_unknown_draft_is_not_found_whatever_the_precondition(client, world):
    r = _put(client, "no-such-draft", _body(), if_match='"anything"')
    assert r.status_code == 404


def test_a_frozen_draft_is_refused_as_frozen_before_the_precondition(client, world):
    did = _create(client).json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    assert client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"ror-{did[:8]}", "changelog": "frozen"}).status_code == 200
    before = db_fingerprint()
    r = _put(client, did, _body(), if_match='"stale"')
    assert (r.status_code, r.json()["detail"]) == (409, "Frozen artifact; create a new draft")
    assert db_fingerprint() == before


@pytest.mark.parametrize("if_match", ["stale", "current"])
def test_the_precondition_is_evaluated_before_the_content_is_refused(client, world, if_match):
    """A stale tag is answered 412 before the content refusals (FIRST_MATCH 422, unknown definition 404) are reached;
    with the current tag the content refusal answers as before."""
    did = _create(client).json()["draft_id"]
    current = _etag_of(client, did)
    value = current if if_match == "current" else current.replace(".1\"", ".0\"")
    for bad, status in ((_body(authoring_mode="DECISION_TABLE", ast=None, decision_table={"table_mode": "FIRST_MATCH"}),
                         422), (_body(obligation_definition_id="no-such-definition"), 404)):
        before = db_fingerprint()
        r = _put(client, did, bad, if_match=value)
        if if_match == "stale":
            _assert_precondition_failed(r, did, current)
        else:
            assert r.status_code == status, r.text
        assert db_fingerprint() == before


def test_an_organisation_principal_is_refused_whatever_the_precondition(client, world):
    did = _create(client).json()["draft_id"]
    before = db_fingerprint()
    assert _put(client, did, _body(), if_match=_etag_of(client, did), actor=ORG_CCO).status_code == 403
    assert db_fingerprint() == before


# ----------------------------------------------------------------------------------------- 6. concurrent edits
def test_two_concurrent_edits_with_the_same_tag_one_succeeds_the_other_waits_then_412(client, world, pg, monkeypatch):
    from app.db import AdminSession
    from app.main import app
    import app.routers.rules as router
    did = _create(client).json()["draft_id"]
    seen = _etag_of(client, did)
    first_body, second_body = _body(), _body()
    c = TestClient(app, raise_server_exceptions=False)
    held, release = threading.Event(), threading.Event()
    pids: list[int] = []
    guard = threading.Lock()
    state = {"armed": True}
    real_lock = router._locked_draft

    def lock(ctx, draft_id):
        with guard:
            pids.append(ctx.db.execute(text("SELECT pg_backend_pid()")).scalar())
        d = real_lock(ctx, draft_id)
        if state["armed"]:  # the first edit holds the draft row it locked
            state["armed"] = False
            held.set()
            assert release.wait(60)
        return d
    monkeypatch.setattr(router, "_locked_draft", lock)
    out: dict = {}
    a = threading.Thread(target=lambda: out.__setitem__("a", _put(c, did, first_body, if_match=seen)), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__("b", _put(c, did, second_body, if_match=seen)), daemon=True)
    blocked = relation = None
    try:
        a.start()
        assert held.wait(60), "the first edit never reached its hold point"
        b.start()
        deadline = time.monotonic() + 60
        with AdminSession() as admin:
            while time.monotonic() < deadline and b.is_alive():
                if len(pids) == 2:
                    blocked = admin.execute(text("SELECT :a = ANY(pg_blocking_pids(:b))"),
                                            {"a": pids[0], "b": pids[1]}).scalar()
                    if blocked:
                        relation = admin.execute(text(
                            "SELECT relation::regclass::text FROM pg_locks WHERE pid = :b AND locktype = 'tuple'"),
                            {"b": pids[1]}).scalar()
                        break
                admin.rollback()
                time.sleep(0.02)
    finally:
        release.set()
        a.join(60)
        b.join(60)
    assert not a.is_alive() and not b.is_alive()
    assert blocked and relation == "catalog_rule_draft"
    assert out["a"].status_code == 200, out["a"].text
    _assert_precondition_failed(out["b"], did, out["a"].headers["ETag"])
    d = _row(did)
    assert (d.revision, d.ast) == (2, first_body["ast"])
