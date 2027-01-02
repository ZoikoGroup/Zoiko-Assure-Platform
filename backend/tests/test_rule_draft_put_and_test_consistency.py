"""Rule-draft edit (PUT /rules/drafts/{id}) and golden-vector test (POST /rules/drafts/{id}/test) consistency
(routers/rules.py _refuse_draft_content, update_draft, test_vectors).

Controlling text and established contracts:
  * ZA-API-001 status semantics: 404 "Resource absent", 500 "Unexpected server fault"; API-REQ-017 (stable errors). An
    edit naming an obligation definition that does not exist is answered as creation answers it (404 "obligation
    definition"), never as a database integrity error.
  * RUL-REQ-012 "FIRST_MATCH decision-table semantics are prohibited": an edit is refused exactly as creation is (422).
  * ZA-RUL-001 §10: PUBLISHED "Immutable RuleVersion is part of signed ContentRelease", RELEASE_READY "canonical artifact
    frozen". As /validate already does, /test of a frozen draft reports on its content and stores nothing.
  * ZA-RUL-001 §17 "/test ... Results linked to draft revision"; §10 "edits create new draft revision and invalidate
    approvals/tests". /test takes the draft row lock edits, validation and review take (_locked_draft): the revision
    tested is the revision the report is stored on; an edit committed first is tested, an edit that comes later waits
    and then clears the report.
  * ZA-RUL-001 §17 "POST /rule-drafts/{id}/test ... Results linked to draft revision/evaluator build" (TASK-049): the
    report names its evaluator_build and the draft_revision it ran on (the sandbox's name for it), stored or returned.
  * Creation records the RuleVersion a draft supersedes (its definition's highest version); the rule page diffs the
    draft against it. An edit that moves the draft to another obligation definition records it again the same way; an
    edit within the same definition keeps the recorded version, as before (TASK-050).
  * Submit-review's stored golden-vector report names the draft_revision it ran on, as /test's does (Candidate 10,
    project-head task authorisation, not an approval of ZA-RUL-001): the row is locked and re-read before the vectors
    run, so the revision is that of the content evaluated; a refused submission returns the same report it stores;
    status transitions, the rule.review_requested event and the error envelopes are unchanged.

The concurrency tests (PostgreSQL only; SQLite has no row locks) hold one request at a hook point and read, from
pg_blocking_pids and pg_locks, that the other one queues at the draft row; nothing is inferred from timing.
"""
from __future__ import annotations

import copy
import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from conftest import H, add_principal
from test_authorization import db_fingerprint

TAG = secrets.token_hex(3).upper()
INSTR = f"RDC-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TENANT, ORG_CCO = f"tenant-rdc-{TAG.lower()}", f"rdc-cco-{TAG.lower()}"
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


def _body(odef: str | None = None, **over) -> dict:
    tag, p = f"s{secrets.token_hex(3)}", S["rv"]["provisions"][0]
    maps = [{"source_mapping_id": f"sm_{tag}_{n}", "requirement_version_id": S["rv"]["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": S["source"]["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    return {"obligation_definition_id": odef or S["odef"], "authoring_mode": "AST", "ast": _ast(tag),
            "golden_vectors": _vectors(), "valid_from": "2024-01-01", "valid_to": None, "decision_table": None,
            "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps, **over}


def _draft(client, body: dict | None = None) -> str:
    r = client.post("/api/rules/drafts", headers=H(AUTHOR), json=body or _body())
    assert r.status_code == 200, r.text
    return r.json()["draft_id"]


def _verified(client) -> str:
    did = _draft(client)
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    return did


def _published(client) -> str:
    did = _verified(client)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"rdc-{did[:8]}", "changelog": "rule draft consistency probe"})
    assert r.status_code == 200, r.text
    return did


def _row(did: str):
    from app.db import AdminSession
    from app.models import RuleDraft
    with AdminSession() as db:
        d = db.get(RuleDraft, did)
        db.expunge(d)
        return d


def _put(c, did: str, body: dict, actor: str = AUTHOR):
    return c.put(f"/api/rules/drafts/{did}", headers=H(actor), json=body)


def _test(c, did: str, actor: str = AUTHOR):
    return c.post(f"/api/rules/drafts/{did}/test", headers=H(actor))


def _outbox() -> int:
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(OutboxEvent)).scalar()


@pytest.fixture(scope="module")
def world(client):
    """Two obligation definitions on one verified requirement; an organisation and its CCO."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Rule draft consistency instrument", jurisdiction="EU",
                          authority="Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=ORG_CCO, tenant_id=TENANT, actor_type="HUMAN", display_name=ORG_CCO, roles=["CCO"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "Consistency Act",
        "locator": f"OJ L {TAG}/rdc", "instrument_identifier": INSTR, "raw_text": "Credit institutions shall keep a register."})
    assert src.status_code == 200, src.text
    S["source"] = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": S["source"]["source_id"], "instrument_identifier": INSTR, "requirement_key": f"RDC-{TAG}-REQ",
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
        for name in ("odef", "odef_other"):
            o = ObligationDefinition(key=f"RDC_{TAG}_{name.upper()}", title=f"Rule draft consistency {name}",
                                     instrument_id=inst.instrument_id,
                                     provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                     subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                     material=True)
            db.add(o)
            db.flush()
            S[name] = o.obligation_definition_id
        db.commit()
    return True


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Concurrent transactions. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ------------------------------------------------------------------------------------------ 1. unknown definition
def test_an_edit_naming_an_unknown_definition_is_not_found_as_creation_is_and_writes_nothing(client, world):
    from app.main import app
    c = TestClient(app, raise_server_exceptions=False)  # a database error would surface as a 500 here
    did = _draft(client)
    before = db_fingerprint()
    created = c.post("/api/rules/drafts", headers=H(AUTHOR), json=_body("no-such-definition"))
    edited = _put(c, did, _body("no-such-definition"))
    assert (created.status_code, created.json()) == (404, {"detail": "obligation definition"})
    assert (edited.status_code, edited.json()) == (404, {"detail": "obligation definition"})
    assert db_fingerprint() == before


def test_an_edit_naming_an_existing_definition_still_edits_the_draft(client, world):
    did = _draft(client)
    r = _put(client, did, _body(S["odef_other"]))
    assert r.status_code == 200, r.text
    d = _row(did)
    assert (d.revision, d.status, d.obligation_definition_id) == (2, "DRAFT", S["odef_other"])


def test_a_frozen_draft_is_refused_as_frozen_before_its_new_content_is_checked(client, world):
    did = _published(client)
    before = db_fingerprint()
    r = _put(client, did, _body("no-such-definition"))
    assert (r.status_code, r.json()["detail"]) == (409, "Frozen artifact; create a new draft")
    assert db_fingerprint() == before


# ------------------------------------------------------------------------------------------------- 2. FIRST_MATCH
def test_an_edit_to_first_match_is_refused_as_creation_is_and_writes_nothing(client, world):
    did = _draft(client)
    first_match = _body(authoring_mode="DECISION_TABLE", ast=None, decision_table={"table_mode": "FIRST_MATCH"})
    before = db_fingerprint()
    created = client.post("/api/rules/drafts", headers=H(AUTHOR), json=first_match)
    edited = _put(client, did, first_match)
    for r in (created, edited):
        assert (r.status_code, r.json()) == (422, {"detail": "FIRST_MATCH is prohibited (RUL-REQ-012)"})
    assert db_fingerprint() == before
    d = _row(did)
    assert (d.revision, d.authoring_mode, d.decision_table) == (1, "AST", None)


@pytest.mark.parametrize("mode", ["ANY_MATCH", "SINGLE_MATCH_VALIDATED"])
def test_an_edit_to_a_supported_table_mode_is_accepted(client, world, mode):
    did = _draft(client)
    r = _put(client, did, _body(authoring_mode="DECISION_TABLE", ast=None, decision_table={"table_mode": mode}))
    assert r.status_code == 200, r.text
    d = _row(did)
    assert (d.revision, d.decision_table["table_mode"]) == (2, mode)


# ------------------------------------------------------------------------------------- 3. /test on a frozen draft
def test_a_test_of_an_unpublished_draft_stores_the_report_it_returns(client, world):
    did = _draft(client)
    outbox = _outbox()
    r = _test(client, did)
    assert r.status_code == 200 and r.json()["total"] == 3 and r.json()["all_passed"] is True
    assert _row(did).vector_report == r.json()
    assert _outbox() == outbox  # a test emits nothing


@pytest.mark.parametrize("frozen", ["PUBLISHED", "RELEASE_READY"])
def test_a_test_of_a_frozen_draft_reports_but_never_overwrites_its_stored_report(client, world, monkeypatch, frozen):
    from app import codes
    from app.db import AdminSession
    from app.models import RuleDraft
    if frozen == "PUBLISHED":
        did = _published(client)
    else:  # no API path sets RELEASE_READY yet; the state is frozen wherever the routes check it (RUL §10)
        did = _verified(client)
        with AdminSession() as db:
            db.get(RuleDraft, did).status = "RELEASE_READY"
            db.commit()
    stored = _row(did).vector_report
    assert stored is not None
    monkeypatch.setattr(codes, "EVALUATOR_BUILD", "rdc-later-build")  # a later deployment's evaluator build
    before = db_fingerprint()
    for _ in range(2):  # repeated attempts change nothing either
        r = _test(client, did)
        assert r.status_code == 200 and r.json()["evaluator_build"] == "rdc-later-build"
    assert db_fingerprint() == before  # no report, no status, no audit, no outbox
    d = _row(did)
    assert (d.status, d.vector_report) == (frozen, stored)


# ----------------------------------------------------------------------------- 4. report-to-revision association
def test_an_edit_clears_the_report_and_the_next_test_reports_the_new_revision(client, world):
    did = _draft(client)
    assert _test(client, did).json()["total"] == 3
    one_vector = _body()
    one_vector["golden_vectors"] = one_vector["golden_vectors"][:1]
    outbox = _outbox()
    assert _put(client, did, one_vector).status_code == 200
    d = _row(did)
    assert (d.revision, d.vector_report) == (2, None)  # the revision-1 report is not carried onto revision 2
    r = _test(client, did)
    assert r.status_code == 200 and r.json()["total"] == 1 and _row(did).vector_report == r.json()
    assert _outbox() == outbox  # neither the edit nor the test emits an event


def _race(client, monkeypatch, first: str) -> dict:
    """first="test": the test is held inside its vector run, with the draft row it locked; an edit to revision 2 (one
    vector) competes. first="put": the edit is held with the draft row locked; the test competes. Returns both
    responses, whether the second request queued behind the first and at which table's row, and the final draft."""
    from app.db import AdminSession
    from app.engines import rules as engine
    from app.main import app
    import app.routers.rules as router
    did = _draft(client)
    one_vector = _body()
    one_vector["golden_vectors"] = one_vector["golden_vectors"][:1]
    c = TestClient(app, raise_server_exceptions=False)
    held, release = threading.Event(), threading.Event()
    pids: list[int] = []
    guard = threading.Lock()
    state = {"armed": True}
    real_run, real_lock = engine.run_golden_vectors, router._locked_draft

    def lock(ctx, draft_id):
        with guard:  # call order: the first request takes the first slot (it reaches its hold point first)
            pids.append(ctx.db.execute(text("SELECT pg_backend_pid()")).scalar())
        d = real_lock(ctx, draft_id)
        if first == "put" and state["armed"]:
            state["armed"] = False
            held.set()
            assert release.wait(60)
        return d

    def run(*a, **k):
        if first == "test" and state["armed"]:
            state["armed"] = False
            held.set()
            assert release.wait(60)
        return real_run(*a, **k)
    monkeypatch.setattr(router, "_locked_draft", lock)
    monkeypatch.setattr(engine, "run_golden_vectors", run)
    calls = {"test": lambda: _test(c, did), "put": lambda: _put(c, did, one_vector)}
    second = "put" if first == "test" else "test"
    out: dict = {}
    a = threading.Thread(target=lambda: out.__setitem__(first, calls[first]()), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__(second, calls[second]()), daemon=True)
    blocked = relation = None
    try:
        a.start()
        assert held.wait(60), f"{first} never reached its hold point"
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
    return {"first": out[first], "second": out[second], "blocked": bool(blocked), "relation": relation, "draft": _row(did)}


def test_an_edit_during_a_test_waits_for_it_and_then_clears_its_report(client, world, pg, monkeypatch):
    r = _race(client, monkeypatch, "test")
    assert r["blocked"] and r["relation"] == "catalog_rule_draft"
    assert (r["first"].status_code, r["first"].json()["total"]) == (200, 3)  # the test reported revision 1
    assert r["first"].json()["draft_revision"] == 1  # and says so
    assert r["second"].status_code == 200, r["second"].text
    assert (r["draft"].revision, r["draft"].vector_report) == (2, None)  # never revision 1's report on revision 2


def test_a_test_during_an_edit_waits_for_it_and_then_tests_the_edited_revision(client, world, pg, monkeypatch):
    r = _race(client, monkeypatch, "put")
    assert r["blocked"] and r["relation"] == "catalog_rule_draft"
    assert r["first"].status_code == 200, r["first"].text
    assert (r["second"].status_code, r["second"].json()["total"]) == (200, 1)  # revision 2's one vector
    assert r["second"].json()["draft_revision"] == 2
    assert r["draft"].revision == 2 and r["draft"].vector_report == r["second"].json()


# ------------------------------------------------------------------------------------------- 5. tenant isolation
def test_organisation_principals_can_neither_edit_nor_test_a_draft(client, world):
    did = _draft(client)
    before = db_fingerprint()
    assert _put(client, did, _body(), actor=ORG_CCO).status_code == 403
    assert _test(client, did, actor=ORG_CCO).status_code == 403
    assert db_fingerprint() == before  # denial audit rows are excluded by db_fingerprint; every other write counted
    d = _row(did)
    assert (d.revision, d.vector_report) == (1, None)


# ------------------------------------------------------- 6. TASK-049: the report names the revision it ran on
REPORT_KEYS = {"total", "passed", "failed", "all_passed", "results", "missing_mandatory_classes", "evaluator_build",
               "draft_revision"}


def test_a_test_report_names_the_draft_revision_and_the_evaluator_build_it_ran_on(client, world):
    from app import codes
    did = _draft(client)
    r = _test(client, did)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert set(rep) == REPORT_KEYS  # the existing keys, plus draft_revision
    assert (rep["draft_revision"], rep["evaluator_build"], rep["total"]) == (1, codes.EVALUATOR_BUILD, 3)
    assert _row(did).vector_report == rep  # stored exactly as returned


def test_after_an_edit_the_report_names_the_new_revision(client, world):
    did = _draft(client)
    assert _test(client, did).json()["draft_revision"] == 1
    assert _put(client, did, _body()).status_code == 200
    assert _put(client, did, _body()).status_code == 200
    r = _test(client, did)
    assert (r.json()["draft_revision"], _row(did).vector_report["draft_revision"], _row(did).revision) == (3, 3, 3)


def test_a_test_of_a_published_draft_names_its_revision_and_still_stores_nothing(client, world):
    did = _published(client)
    d = _row(did)
    before = db_fingerprint()
    r = _test(client, did)
    assert r.status_code == 200 and r.json()["draft_revision"] == d.revision
    assert db_fingerprint() == before
    assert _row(did).vector_report == d.vector_report


def test_the_test_report_and_the_sandbox_name_the_revision_and_build_alike(client, world):
    did = _draft(client)
    assert _put(client, did, _body()).status_code == 200
    t = _test(client, did).json()
    s = client.post(f"/api/rules/drafts/{did}/sandbox", headers=H(AUTHOR), json={
        "facts": {"entity.established_in_eu": True, "entity.financial_entity_type": "CREDIT_INSTITUTION"},
        "effective_at": "2025-06-01"})
    assert s.status_code == 200, s.text
    assert t["draft_revision"] == s.json()["draft_revision"] == 2
    assert t["evaluator_build"] == s.json()["evaluator_build"]


# ------------------------------------------- 7. TASK-050: the superseded version follows the obligation definition
def _definition(name: str) -> str:
    """A further obligation definition on the module's instrument and requirement."""
    from app.db import AdminSession
    from app.models import Instrument, ObligationDefinition
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"RDC_{TAG}_{name.upper()}_{secrets.token_hex(2).upper()}",
                                 title=f"Rule draft supersession {name}", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in S["rv"]["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.flush()
        oid = o.obligation_definition_id
        db.commit()
    return oid


def _release_on(client, odef: str) -> str:
    """A new RuleVersion of the definition, taken through review and shadow and published; its id."""
    did = _draft(client, _body(odef))
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        r = client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor))
        assert r.status_code == 200, (step, r.text)
    r = client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                    json={"label": f"rdc-sup-{did[:8]}", "changelog": "supersession probe"})
    assert r.status_code == 200, r.text
    return r.json()["rule_version"]["rule_version_id"]


def _supersedes(did: str) -> str | None:
    return _row(did).supersedes_rule_version_id


def test_creation_records_the_definitions_highest_version(client, world):
    odef = _definition("create")
    assert _supersedes(_draft(client, _body(odef))) is None
    v1 = _release_on(client, odef)
    assert _supersedes(_draft(client, _body(odef))) == v1
    v2 = _release_on(client, odef)
    assert _supersedes(_draft(client, _body(odef))) == v2


def test_an_edit_moving_the_draft_to_a_definition_without_versions_supersedes_nothing(client, world):
    a, b = _definition("move_a"), _definition("move_b")
    va = _release_on(client, a)
    did = _draft(client, _body(a))
    assert _supersedes(did) == va
    r = _put(client, did, _body(b))
    assert r.status_code == 200 and r.json()["supersedes_rule_version_id"] is None, r.text
    d = _row(did)
    assert (d.obligation_definition_id, d.supersedes_rule_version_id, d.revision) == (b, None, 2)


def test_an_edit_moving_the_draft_between_released_definitions_supersedes_each_ones_version(client, world):
    a, b = _definition("both_a"), _definition("both_b")
    va, vb = _release_on(client, a), _release_on(client, b)
    did = _draft(client, _body(a))
    assert _supersedes(did) == va
    assert _put(client, did, _body(b)).json()["supersedes_rule_version_id"] == vb
    assert _put(client, did, _body(a)).json()["supersedes_rule_version_id"] == va  # moved back: derived again
    assert _row(did).revision == 3


def test_an_edit_moving_the_draft_back_records_the_definitions_version_at_that_time(client, world):
    a, b = _definition("back_a"), _definition("back_b")
    v1 = _release_on(client, a)
    did = _draft(client, _body(a))
    assert _put(client, did, _body(b)).status_code == 200
    v2 = _release_on(client, a)  # published while the draft named the other definition
    assert _put(client, did, _body(a)).json()["supersedes_rule_version_id"] == v2 != v1


def test_an_edit_within_the_same_definition_keeps_the_recorded_version(client, world):
    """Unchanged behaviour: the version recorded at creation stays, even when a newer one has been published since."""
    a = _definition("same")
    v1 = _release_on(client, a)
    did = _draft(client, _body(a))
    v2 = _release_on(client, a)
    r = _put(client, did, _body(a))
    assert r.status_code == 200 and r.json()["supersedes_rule_version_id"] == v1 != v2
    assert _row(did).revision == 2


@pytest.mark.parametrize("refusal", ["unknown definition", "FIRST_MATCH", "frozen"])
def test_a_refused_edit_leaves_the_definition_and_the_recorded_version(client, world, refusal):
    a, b = _definition(f"refused_{refusal[:5]}"), _definition(f"refused_{refusal[:5]}_b")
    va = _release_on(client, a)
    _release_on(client, b)
    if refusal == "frozen":
        did = _published_on(client, a)
    else:
        did = _draft(client, _body(a))
    recorded = _supersedes(did)
    body = {"unknown definition": _body("no-such-definition"),
            "FIRST_MATCH": _body(b, authoring_mode="DECISION_TABLE", ast=None, decision_table={"table_mode": "FIRST_MATCH"}),
            "frozen": _body(b)}[refusal]
    before = db_fingerprint()
    r = _put(client, did, body)
    assert r.status_code == {"unknown definition": 404, "FIRST_MATCH": 422, "frozen": 409}[refusal], r.text
    assert db_fingerprint() == before
    d = _row(did)
    assert (d.obligation_definition_id, d.supersedes_rule_version_id, recorded) == (a, va, va)


def _published_on(client, odef: str) -> str:
    did = _draft(client, _body(odef))
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"), (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200
    assert client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"rdc-pub-{did[:8]}", "changelog": "frozen probe"}).status_code == 200
    return did


def test_the_rule_page_diff_of_a_moved_draft_compares_with_its_new_definitions_version(client, world):
    """The rule page diffs a draft against supersedes_rule_version_id; after a move that is the new definition's
    version, never a version of the definition the draft left."""
    a, b = _definition("diff_a"), _definition("diff_b")
    _release_on(client, a)
    vb = _release_on(client, b)
    did = _draft(client, _body(a))
    assert _put(client, did, _body(b)).status_code == 200
    target = _supersedes(did)
    version = client.get(f"/api/rules/versions/{target}", headers=H(AUTHOR))
    assert (target, version.json()["obligation_definition_id"]) == (vb, b)
    assert client.get(f"/api/rules/diff?a={target}&b={did}", headers=H(AUTHOR)).status_code == 200


# ------------------------------------- 8. Candidate 10: submit-review's stored report names the revision it ran on
def _submit(c, did: str, actor: str = AUTHOR):
    return c.post(f"/api/rules/drafts/{did}/submit-review", headers=H(actor))


def _review_events(did: str) -> list[dict]:
    """The rule.review_requested payloads emitted for the draft, in record order."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return [e.payload for e in db.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == did, OutboxEvent.event_type == "rule.review_requested")
            .order_by(OutboxEvent.record_seq, OutboxEvent.event_id)).scalars()]


def _one_vector() -> dict:
    body = _body()
    body["golden_vectors"] = body["golden_vectors"][:1]
    return body


def test_a_successful_submission_stores_the_report_with_the_revision_it_ran_on(client, world):
    from app import codes
    did = _draft(client)
    r = _submit(client, did)
    assert r.status_code == 200, r.text
    d = _row(did)
    assert set(d.vector_report) == REPORT_KEYS  # the existing keys, plus draft_revision
    assert (d.status, d.vector_report["draft_revision"], d.vector_report["evaluator_build"], d.vector_report["total"],
            d.vector_report["all_passed"]) == ("IN_REVIEW", 1, codes.EVALUATOR_BUILD, 3, True)
    assert r.json()["vector_report"] == d.vector_report


def test_the_revision_named_is_the_revision_whose_content_was_evaluated(client, world):
    did = _draft(client)                                     # revision 1: three vectors
    assert _put(client, did, _one_vector()).status_code == 200  # revision 2: one vector
    assert _put(client, did, _body()).status_code == 200        # revision 3: three vectors again
    r = _submit(client, did)
    d = _row(did)
    assert (r.status_code, d.revision, d.vector_report["draft_revision"], d.vector_report["total"]) == (200, 3, 3, 3)


@pytest.mark.parametrize("failure", ["a vector fails", "a mandatory class is missing"])
def test_a_refused_submission_stores_and_returns_the_same_report_naming_its_revision(client, world, failure):
    did = _draft(client)
    body = _body()
    if failure == "a vector fails":
        body["golden_vectors"][0]["expected_outcome"] = "DOES_NOT_APPLY"
    else:
        body["golden_vectors"] = body["golden_vectors"][:2]  # POSITIVE and NEGATIVE only
    assert _put(client, did, body).status_code == 200      # revision 2
    outbox = _outbox()
    r = _submit(client, did)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert set(detail) == {"error", "vectors"} and detail["error"] == "RUL_GOLDEN_FAILURE"  # envelope unchanged
    assert detail["vectors"]["draft_revision"] == 2
    d = _row(did)
    assert d.vector_report == detail["vectors"]  # stored exactly as returned
    assert (d.status, _outbox()) == ("DRAFT", outbox)  # no transition, no event


def test_an_edit_after_submission_never_carries_the_earlier_report_onto_the_new_revision(client, world):
    did = _draft(client)
    assert _submit(client, did).json()["vector_report"]["draft_revision"] == 1
    assert _put(client, did, _one_vector()).status_code == 200
    d = _row(did)
    assert (d.revision, d.status, d.vector_report) == (2, "DRAFT", None)  # the edit clears the report, as before
    r = _submit(client, did)  # one vector: the mandatory classes are missing
    assert r.status_code == 409, r.text
    assert (r.json()["detail"]["vectors"]["draft_revision"], r.json()["detail"]["vectors"]["total"]) == (2, 1)


def test_the_review_transition_and_its_event_are_unchanged(client, world):
    did = _draft(client)
    r = _submit(client, did)
    assert r.status_code == 200 and r.json()["status"] == "IN_REVIEW"
    [event] = _review_events(did)
    assert set(event) == {"revision", "ast_hash", "meta"} and event["revision"] == 1  # what it says is unchanged


def test_a_submission_refused_by_validation_runs_no_vectors_and_stores_no_report(client, world):
    body = _body()
    body["ast"]["children"][1]["node_id"] = body["ast"]["children"][0]["node_id"]  # a duplicate node ID
    did = _draft(client, body)
    r = _submit(client, did)
    assert r.status_code == 409, r.text
    assert (r.json()["detail"]["error"], r.json()["detail"]["message"]) == ("RUL_SCHEMA_INVALID",
                                                                            "Validation errors block review")
    d = _row(did)
    assert (d.status, d.vector_report) == ("VALIDATION_FAILED", None)
    assert _review_events(did) == []


def test_a_repeated_submission_of_the_same_revision_stores_the_same_report(client, world):
    """As before, submitting again re-runs the vectors and emits another event; the report and its revision repeat."""
    did = _draft(client)
    first, second = _submit(client, did), _submit(client, did)
    assert first.status_code == second.status_code == 200
    a, b = first.json()["vector_report"], second.json()["vector_report"]
    assert a == b and a["draft_revision"] == 1
    assert (_row(did).vector_report, _row(did).status) == (b, "IN_REVIEW")
    assert [e["revision"] for e in _review_events(did)] == [1, 1]


def _race_submit(client, monkeypatch, first: str) -> dict:
    """first="submit": the submission is held inside its vector run, with the draft row it locked; an edit to revision
    2 (one vector) competes. first="put": the edit is held with the row locked; the submission competes."""
    from app.db import AdminSession
    from app.engines import rules as engine
    from app.main import app
    import app.routers.rules as router
    did = _draft(client)
    c = TestClient(app, raise_server_exceptions=False)
    held, release = threading.Event(), threading.Event()
    pids: list[int] = []
    guard = threading.Lock()
    state = {"armed": True}
    real_run, real_lock = engine.run_golden_vectors, router._locked_draft

    def lock(ctx, draft_id):
        with guard:
            pids.append(ctx.db.execute(text("SELECT pg_backend_pid()")).scalar())
        d = real_lock(ctx, draft_id)
        if first == "put" and state["armed"]:
            state["armed"] = False
            held.set()
            assert release.wait(60)
        return d

    def run(*a, **k):
        if first == "submit" and state["armed"]:
            state["armed"] = False
            held.set()
            assert release.wait(60)
        return real_run(*a, **k)
    monkeypatch.setattr(router, "_locked_draft", lock)
    monkeypatch.setattr(engine, "run_golden_vectors", run)
    calls = {"submit": lambda: _submit(c, did), "put": lambda: _put(c, did, _one_vector())}
    second = "put" if first == "submit" else "submit"
    out: dict = {}
    a = threading.Thread(target=lambda: out.__setitem__(first, calls[first]()), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__(second, calls[second]()), daemon=True)
    blocked = relation = None
    try:
        a.start()
        assert held.wait(60), f"{first} never reached its hold point"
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
    return {"submit": out["submit"], "put": out["put"], "blocked": bool(blocked), "relation": relation,
            "draft": _row(did)}


def test_an_edit_during_a_submission_waits_and_never_inherits_its_report(client, world, pg, monkeypatch):
    r = _race_submit(client, monkeypatch, "submit")
    assert r["blocked"] and r["relation"] == "catalog_rule_draft"
    assert r["submit"].status_code == 200, r["submit"].text
    report = r["submit"].json()["vector_report"]
    assert (report["draft_revision"], report["total"]) == (1, 3)  # revision 1's three vectors
    assert r["put"].status_code == 200, r["put"].text
    assert (r["draft"].revision, r["draft"].status, r["draft"].vector_report) == (2, "DRAFT", None)


def test_a_submission_during_an_edit_waits_and_names_the_edited_revision(client, world, pg, monkeypatch):
    r = _race_submit(client, monkeypatch, "put")
    assert r["blocked"] and r["relation"] == "catalog_rule_draft"
    assert r["put"].status_code == 200, r["put"].text
    assert r["submit"].status_code == 409, r["submit"].text  # revision 2's single vector lacks the mandatory classes
    report = r["submit"].json()["detail"]["vectors"]
    assert (report["draft_revision"], report["total"]) == (2, 1)
    assert r["draft"].revision == 2 and r["draft"].vector_report == report
