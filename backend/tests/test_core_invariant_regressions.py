"""CORE-APP-RUL-24: negative and regression tests for four Regulatory & Obligation Core invariants.

Tests only: no application behaviour is changed. Each expected result is taken from the controlled text below.

A. Binding applicability never consults a projection.
   ZA-APP-001 APP-REQ-017: "Authoritative applicability MUST read PostgreSQL domain state, not ZKG/search/vector
   projections." ZA-RUL-001 RUL-REQ-024: "Rules MUST never rely on ZKG/search projections for binding evaluation."
   The only projection store in this backend is the optional Redis cache (app/cache.py, app/redis_client.py; its own
   rule: "PostgreSQL stays authoritative. A cached value is a rebuildable copy, never read as truth"). No graph, search
   or vector store exists. The pure evaluator alone (app/engines/rules.py) is already held to "no graph or search I/O" by
   tests/test_applicability_evaluator_purity.py (APP-REQ-002); here the whole binding path is held: the evaluation
   coordinator (app/engines/applicability.py, which resolves facts and selects the rule version) and the evaluation
   routes (app/routers/applicability.py), statically and at run time with the catalogue cache switched on.

B. A PASS test result never directly sets an obligation to PROVEN.
   ZA-GLS-001 GLS-REQ-005: "A PASS test result MUST NOT directly set an obligation to PROVEN." ZA-STA-001 test-result
   table: "PASS: Positive input only if evidence/provenance/IPE/coverage requirements are also satisfied"; STA-REQ-006
   "Missing ... required proof MUST NOT yield OPERATING"; STA-REQ-008 external status "MUST NOT directly set
   authoritative Assure control or obligation status"; STA-REQ-009 satisfaction is defined by the versioned
   SatisfactionExpression; §12 a NOT_PROVEN segment with no FAILING or REQUIRES_REVIEW one makes the period NOT_PROVEN.

C. UNDETERMINED is never emitted.
   ZA-APP-001 APP-REQ-020: "Production schemas/APIs/events MUST use UNCERTAIN; the deprecated term UNDETERMINED MUST NOT
   be emitted." ZA-DOC-001 §07 DOC-CON-001 canonical resolution: "UNCERTAIN is canonical per ZA-GLS-001 / ZA-APP-001 /
   ZA-RUL-001 ... no production API/schema may emit UNDETERMINED." (The register row cites this as "GLS-007";
   GLS-REQ-007, UNCERTAIN never coerced to DOES_NOT_APPLY, is the related dictionary rule.)

D. Locale never changes a machine code.
   ZA-GLS-001 GLS-REQ-011: "Machine codes MUST remain stable across localization and display-label changes"; §10
   "Stable English machine codes are never translated; only labels/help text are localized"; "Database and event
   payloads store machine codes, never localized display labels"; §14 verification "Localization: Switch locales and
   confirm stored/event codes do not change."

Not covered here: APP-REQ-007 (outcome derivable from the typed trace), which
tests/test_applicability_evaluator_purity.py already pins (node-by-node derivation, tampered traces rejected, live stored
evaluations). Runs on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import ast as pyast
import json
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from conftest import H, add_principal

TAG = secrets.token_hex(3).upper()
INSTR = f"CIR-{TAG}-REG"
AUTHOR, PEER, LEGAL, RELEASE = "actor-content-analyst", "actor-encoder", "actor-content-legal", "actor-release"
TA = f"tenant-cir-{TAG.lower()}"
ENT = f"entity-cir-{TAG.lower()}"
CCO, OWNER = f"cir-cco-{TAG.lower()}", f"cir-owner-{TAG.lower()}"
EU, TYPE = "entity.established_in_eu", "entity.financial_entity_type"
EA = "2026-06-01T00:00:00Z"
FACTS_FROM = "2024-01-01T00:00:00+00:00"
BACKEND = Path(__file__).resolve().parent.parent
SUBJECTS = {"applies": ({EU: True, TYPE: "CREDIT_INSTITUTION"}, "APPLIES"),
            "does_not_apply": ({EU: False, TYPE: "PAYMENT_INSTITUTION"}, "DOES_NOT_APPLY"),
            "uncertain": ({TYPE: "CREDIT_INSTITUTION"}, "UNCERTAIN")}
LOCALES = ("en-US", "fr-FR", "de-DE,de;q=0.9,en;q=0.5", "ja", "ar-SA", "*", "zz-not-a-locale;;q=x")
K1, K2 = "C_ICT_INCIDENT_PROCESS", "C_HUMAN_OVERSIGHT"  # seeded catalogue control definitions
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP, OCT, NOV = (datetime(2026, m, 1, tzinfo=timezone.utc) for m in (9, 10, 11))
S: dict = {}


# ================================================================================================ world
def _ast(tag: str) -> dict:
    def pred(nid, fact, typ, value):
        return {"node_type": "PREDICATE", "node_id": nid, "operator": "EQ", "source_mappings": [f"sm_{nid}"],
                "args": [{"node_type": "FACT_REF", "node_id": f"{nid}f", "fact": fact},
                         {"node_type": "CONST", "node_id": f"{nid}c", "type": typ, "value": value}]}
    return {"node_type": "ALL", "node_id": f"{tag}_root", "source_mappings": [f"sm_{tag}_root"],
            "children": [pred(f"{tag}_1", EU, "BOOLEAN", True), pred(f"{tag}_2", TYPE, "ENUM", "CREDIT_INSTITUTION")]}


def _vectors() -> list[dict]:
    facts = lambda eu, v: {EU: eu, TYPE: v}  # noqa: E731
    return [{"vector_id": "P", "vector_class": "POSITIVE", "description": "in", "effective_at": "2025-06-01",
             "facts": facts(True, "CREDIT_INSTITUTION"), "expected_outcome": "APPLIES"},
            {"vector_id": "N", "vector_class": "NEGATIVE", "description": "out", "effective_at": "2025-06-01",
             "facts": facts(False, "PAYMENT_INSTITUTION"), "expected_outcome": "DOES_NOT_APPLY"},
            {"vector_id": "U", "vector_class": "UNKNOWN", "description": "unknown", "effective_at": "2025-06-01",
             "facts": facts({"unknown": "MISSING_REQUIRED_FACT"}, "CREDIT_INSTITUTION"),
             "expected_outcome": "UNCERTAIN"}]


def _subject(client, name: str, facts: dict) -> str:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    sid, eid = f"s-cir-{name}-{TAG.lower()}", f"e-cir-{name}-{TAG.lower()}"
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=eid, tenant_id=TA, legal_name=f"{name} Ltd", country="DE", home_cell_id=CELL_ID,
                           subject_id=sid))
        db.flush()
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=eid, subject_type="LEGAL_ENTITY",
                       display_name=f"{name} Ltd"))
        db.commit()
    for key, value in facts.items():
        r = client.post(f"/api/subjects/{sid}/facts", headers=H(CCO),
                        json={"fact_key": key, "value": value, "valid_from": FACTS_FROM})
        assert r.status_code == 200, r.text
    return sid


@pytest.fixture(scope="module")
def world(client):
    """A published two-predicate rule on a probe obligation definition; one subject per outcome; and a legal entity
    with a control owner and a CCO for the assurance cases."""
    from app.db import CELL_ID, AdminSession
    from app.models import Instrument, LegalEntity, ObligationDefinition, Subject, Tenant
    with AdminSession() as db:
        db.add(Instrument(identifier=INSTR, title="Core invariant instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.add(Tenant(tenant_id=TA, legal_name=f"{TA} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=ENT, tenant_id=TA, legal_name=f"{ENT} AG", country="DE", home_cell_id=CELL_ID,
                           subject_id=f"s-{ENT}"))
        db.add(Subject(subject_id=f"s-{ENT}", tenant_id=TA, entity_id=ENT, subject_type="LEGAL_ENTITY",
                       display_name=ENT))
        add_principal(db, actor_id=CCO, tenant_id=TA, actor_type="HUMAN", display_name=CCO, roles=["CCO"])
        add_principal(db, actor_id=OWNER, tenant_id=TA, actor_type="HUMAN", display_name=OWNER,
                      roles=["CONTROL_OWNER"])
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
        "title": "Core invariant Act", "locator": f"OJ L {TAG}/cir", "instrument_identifier": INSTR,
        "raw_text": "Credit institutions established in the Union shall keep a register."})
    assert src.status_code == 200, src.text
    source = src.json()
    r = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": source["source_id"], "instrument_identifier": INSTR, "requirement_key": f"CIR-{TAG}-REQ",
        "title": "Register requirement", "locator": "Art. 1", "valid_from": "2024-01-01", "provisions": [
            {"locator": "Art. 1(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep register",
             "regulated_object": "register", "timing": "continuous", "normalized_meaning": "Keep a register.",
             "evidence_expectation": "Register"}]})
    assert r.status_code in (200, 201), r.text
    rv = r.json()
    assert client.post(f"/api/catalog/requirements/{rv['requirement_version_id']}/verify",
                       headers=H(LEGAL)).status_code == 200
    with AdminSession() as db:
        inst = db.execute(select(Instrument).where(Instrument.identifier == INSTR)).scalars().one()
        o = ObligationDefinition(key=f"CIR_{TAG}", title="Core invariant obligation", instrument_id=inst.instrument_id,
                                 provision_ids=[p["provision_id"] for p in rv["provisions"]],
                                 subject_type="LEGAL_ENTITY", coverage_mode="ENCODED", schedule_kind="CONTINUOUS",
                                 material=True)
        db.add(o)
        db.commit()
        S["odef"] = o.obligation_definition_id
    p, t = rv["provisions"][0], f"g{secrets.token_hex(3)}"
    maps = [{"source_mapping_id": f"sm_{t}_{n}", "requirement_version_id": rv["requirement_version_id"],
             "provision_id": p["provision_id"], "authoritative_reference": p["locator"],
             "source_fingerprint": source["fingerprint"], "mapping_type": "DIRECT_TEXT", "reviewer": LEGAL}
            for n in ("root", "1", "2")]
    d = client.post("/api/rules/drafts", headers=H(AUTHOR), json={
        "obligation_definition_id": S["odef"], "authoring_mode": "AST", "ast": _ast(t), "golden_vectors": _vectors(),
        "valid_from": "2024-01-01", "change_class": "EXECUTABLE_OUTCOME", "source_mappings": maps})
    assert d.status_code == 200, d.text
    did = d.json()["draft_id"]
    for actor, step in ((AUTHOR, "submit-review"), (PEER, "peer-approve"), (LEGAL, "legal-approve"),
                        (RELEASE, "shadow")):
        assert client.post(f"/api/rules/drafts/{did}/{step}", headers=H(actor)).status_code == 200, step
    assert client.post(f"/api/rules/drafts/{did}/publish", headers=H(RELEASE),
                       json={"label": f"cir-{TAG}", "changelog": "x"}).status_code == 200
    S["subjects"] = {name: _subject(client, name, facts) for name, (facts, _) in SUBJECTS.items()}
    return True


def _evaluate(client, name: str, headers: dict | None = None):
    return client.post("/api/applicability/evaluations", headers={**H(CCO), **(headers or {})},
                       json={"subject_id": S["subjects"][name], "obligation_definition_id": S["odef"],
                             "effective_at": EA})


def _ok(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def _events(aggregate_id: str) -> list[tuple[str, dict]]:
    """The aggregate's outbox events. One evaluation writes several at the same record sequence, so the event type
    breaks the tie: their order in the table is not what these tests compare."""
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return [(e.event_type, e.payload) for e in db.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == aggregate_id)
            .order_by(OutboxEvent.record_seq, OutboxEvent.event_type)).scalars()]


def _stored_evaluation(evaluation_id: str) -> tuple:
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation
    with AdminSession() as db:
        e = db.get(ApplicabilityEvaluation, evaluation_id)
        return e.outcome, e.trace, e.missing_facts


# ================================================================================================ A. no projection
PROJECTION_MODULES = ("app.cache", "app.redis_client", "app.copilot", "app.evidox", "app.routers.dashboard",
                      "app.routers.catalog")  # app.routers.catalog is the one reader of the cache
PROJECTION_CLIENTS = {"redis", "neo4j", "gremlin_python", "py2neo", "elasticsearch", "opensearchpy", "qdrant_client",
                      "pinecone", "chromadb", "faiss", "pgvector", "weaviate", "pymilvus", "lancedb", "meilisearch",
                      "typesense", "whoosh", "rdflib", "networkx"}
BINDING_PATH = ("app.engines.applicability", "app.routers.applicability")


def _module_file(mod: str) -> Path | None:
    p = BACKEND / Path(*mod.split("."))
    if (p / "__init__.py").exists():
        return p / "__init__.py"
    return p.with_suffix(".py") if p.with_suffix(".py").exists() else None


def _imported(mod: str, path: Path) -> set[str]:
    """Every module an import statement anywhere in the file names (function-level imports included), relative imports
    resolved, with ``from x import y`` also counted as ``x.y`` (y may be a submodule)."""
    package = mod if path.name == "__init__.py" else mod.rsplit(".", 1)[0]
    out: set[str] = set()
    for n in pyast.walk(pyast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, pyast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, pyast.ImportFrom):
            if n.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - (n.level - 1)] + ([n.module] if n.module else []))
            else:
                base = n.module
            out |= {base} | {f"{base}.{a.name}" for a in n.names}
    return out


def _closure(roots) -> tuple[set[str], set[str]]:
    """(application modules reachable from roots, top-level third-party packages they import)."""
    seen, external, todo = set(), set(), list(roots)
    while todo:
        mod = todo.pop()
        if mod in seen:
            continue
        path = _module_file(mod)
        if path is None:
            continue
        seen.add(mod)
        for name in _imported(mod, path):
            top = name.split(".")[0]
            if top == "app":
                todo.append(name)
            elif top not in sys.stdlib_module_names and top != "__future__":
                external.add(top)
    return seen, external


def test_the_binding_evaluation_path_imports_no_projection_module_or_client():
    reached, external = _closure(BINDING_PATH)
    # Not vacuous: the walk reached the coordinator's own dependencies (evaluator, fact resolution, models, database).
    assert {"app.engines.rules", "app.engines.facts", "app.models", "app.db"} <= reached, sorted(reached)
    hits = sorted(m for m in reached if any(m == p or m.startswith(p + ".") for p in PROJECTION_MODULES))
    assert hits == [], f"the binding evaluation path reaches projection modules {hits}"
    assert sorted(external & PROJECTION_CLIENTS) == [], sorted(external)


def test_the_closure_walk_would_see_a_projection_import():
    """The check above is able to fail: a module that imports the cache is reported through the walk."""
    reached, _ = _closure(["app.routers.catalog"])
    assert "app.cache" in reached and "app.redis_client" in reached


class ProjectionConsulted(AssertionError):
    pass


@pytest.fixture
def projections_refused(monkeypatch):
    """The catalogue cache switched on, and every cache and Redis entry point raising while the test runs."""
    from app import cache, redis_client
    from app.routers import catalog as catalog_routes
    calls: list[str] = []

    def refuse(name):
        def _raise(*args, **kwargs):
            calls.append(name)
            raise ProjectionConsulted(f"{name} was called during a binding evaluation")
        return _raise
    monkeypatch.setenv("ZA_CATALOG_CACHE", "true")
    for owner, name in ((cache.Cache, "get"), (cache.Cache, "set"), (cache.Cache, "get_or_build"),
                        (cache.Cache, "available"), (cache.Cache, "exists"), (cache.Cache, "delete"),
                        (cache.Cache, "expire"), (redis_client.RedisManager, "client"),
                        (redis_client.RedisManager, "usable"), (redis_client.RedisManager, "start"),
                        (redis_client.RedisManager, "check")):
        monkeypatch.setattr(owner, name, refuse(f"{owner.__name__}.{name}"))
    monkeypatch.setattr(cache, "cached_catalog_read", refuse("cached_catalog_read"))
    monkeypatch.setattr(catalog_routes, "cached_catalog_read", refuse("cached_catalog_read"))
    assert cache.catalog_cache_enabled()
    return calls


def test_the_refusal_fixture_catches_a_cache_read(client, world, projections_refused):
    """Not vacuous: with the cache switched on, a catalogue read route does consult it, and is refused."""
    with pytest.raises(ProjectionConsulted):
        client.get("/api/catalog/controls", headers=H(CCO))  # routers/catalog.py control_defs
    assert "cached_catalog_read" in projections_refused


@pytest.mark.parametrize("name", sorted(SUBJECTS))
def test_a_binding_evaluation_reads_no_projection_even_with_the_cache_on(client, world, projections_refused, name):
    out = _ok(_evaluate(client, name))
    assert projections_refused == []
    assert out["outcome"] == SUBJECTS[name][1]
    assert _stored_evaluation(out["evaluation_id"])[0] == SUBJECTS[name][1]
    read = _ok(client.get(f"/api/applicability/evaluations/{out['evaluation_id']}", headers=H(CCO)))
    assert (read["outcome"], projections_refused) == (SUBJECTS[name][1], [])


# ================================================================================================ B. PASS never PROVEN
def _assurance_subject() -> str:
    from app.db import AdminSession
    from app.models import Subject, new_id
    sid = new_id()
    with AdminSession() as db:
        db.add(Subject(subject_id=sid, tenant_id=TA, entity_id=ENT, subject_type="AI_ASSET", display_name=sid[:8]))
        db.commit()
    return sid


def _control(client, subject: str, key: str) -> tuple[str, str]:
    """(control implementation, its one required manual test definition)."""
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    r = client.post("/api/controls", headers=H(OWNER), json={
        "control_key": key, "subject_id": subject, "method": "probe", "valid_from": T0.isoformat(),
        "automation_requirement": "NONE", "tests": [{"name": "required", "source_class": "MANUAL"}]})
    assert r.status_code == 200, r.text
    ci = r.json()["control_implementation_id"]
    with AdminSession() as db:
        pol = db.execute(select(ControlTestPolicy).where(
            ControlTestPolicy.control_implementation_id == ci)).scalar_one()
        td = db.execute(select(TestDefinition).where(
            TestDefinition.policy_version_id == pol.policy_version_id)).scalar_one()
    return ci, td.test_definition_id


def _upload(client) -> str:
    r = client.post("/api/evidence/upload", headers=H(OWNER),
                    files={"file": ("proof.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": ENT, "title": "Probe record", "coverage_from": SEP.isoformat(),
                          "coverage_to": NOV.isoformat(), "validity_days": "300"})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _pass(client, td: str, evidence=()) -> str:
    r = client.post("/api/test-runs", headers=H(OWNER), json={
        "test_definition_id": td, "occurred_at": OCT.isoformat(), "window_from": OCT.isoformat(),
        "window_to": NOV.isoformat(), "result": "PASS", "source_system": "probe", "evidence_ids": list(evidence)})
    assert r.status_code == 200, r.text
    return r.json()["test_run_id"]


def _obligation(subject: str, *keys: str) -> str:
    """An ADOPTED obligation on ``subject`` whose expression is ALL of the given control keys."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    ast = {"node_type": "ALL", "node_id": "all", "children": [
        {"node_type": "CONTROL", "node_id": f"leaf_{k.lower()}", "control_key": k} for k in keys]}
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=TA, entity_id=ENT, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id="probe", attestation_id="probe", lifecycle="ADOPTED",
                                  valid_from=T0, record_from_seq=next_record_seq(db)))
        db.add(SatisfactionExpressionVersion(tenant_id=TA, obligation_lineage_id=lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", valid_from=T0,
                                             record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _period(client, lineage: str, *, persist: bool = False) -> dict:
    route = "snapshots" if persist else "preview"
    return _ok(client.post(f"/api/obligations/{lineage}/{route}", headers=H(CCO),
                           json={"period_from": OCT.isoformat(), "period_to": NOV.isoformat()}))


def _derived_rows() -> tuple:
    """Everything that holds a derived control or obligation state in this organisation."""
    from app.db import AdminSession
    from app.models import AssuranceSnapshot, ControlEvaluation, ObligationInstance
    with AdminSession() as db:
        count = lambda model: db.execute(select(func.count()).select_from(model)  # noqa: E731
                                         .where(model.tenant_id == TA)).scalar()
        obligations = sorted((o.revision_id, o.lifecycle, o.record_to_seq) for o in db.execute(
            select(ObligationInstance).where(ObligationInstance.tenant_id == TA)).scalars())
        return count(ControlEvaluation), count(AssuranceSnapshot), obligations


def test_the_setup_can_prove_an_obligation(client, world):
    """Not vacuous: a PASS with current evidence on the only control does let the derivation reach PROVEN."""
    subject = _assurance_subject()
    _, td = _control(client, subject, K1)
    _pass(client, td, [_upload(client)])
    assert _period(client, _obligation(subject, K1))["state"] == "PROVEN"


def test_recording_a_pass_writes_no_control_or_obligation_state(client, world):
    subject = _assurance_subject()
    _, td = _control(client, subject, K1)
    lineage = _obligation(subject, K1)
    evidence = _upload(client)
    before = _derived_rows()
    run = _pass(client, td, [evidence])
    assert _derived_rows() == before  # no control evaluation, no snapshot, no obligation revision
    for event_type, payload in _events(run):
        assert "PROVEN" not in json.dumps(payload) and "OPERATING" not in json.dumps(payload), (event_type, payload)
    # The state exists only when derived, through the expression, at a period request.
    assert _period(client, lineage)["state"] == "PROVEN"


@pytest.mark.parametrize("persist", [False, True], ids=["preview", "snapshot"])
def test_a_pass_on_one_control_of_an_unsatisfied_expression_leaves_the_obligation_not_proven(client, world, persist):
    subject = _assurance_subject()
    _, td1 = _control(client, subject, K1)
    _control(client, subject, K2)  # implemented, never tested
    _pass(client, td1, [_upload(client)])
    r = _period(client, _obligation(subject, K1, K2), persist=persist)
    assert r["state"] == "NOT_PROVEN", r.get("precedence_explanation")
    states = {leaf["control_key"]: leaf["control_state"] for s in r["segments"] for leaf in s["leaf_evaluations"]}
    assert states == {K1: "OPERATING", K2: "NOT_EVALUATED"}


@pytest.mark.parametrize("persist", [False, True], ids=["preview", "snapshot"])
def test_a_pass_without_evidence_does_not_prove_the_obligation(client, world, persist):
    subject = _assurance_subject()
    _, td = _control(client, subject, K1)
    _pass(client, td)
    r = _period(client, _obligation(subject, K1), persist=persist)
    assert r["state"] != "PROVEN", r.get("precedence_explanation")
    assert all(leaf["control_state"] != "OPERATING" for s in r["segments"] for leaf in s["leaf_evaluations"])


# ================================================================================================ C. no UNDETERMINED
DEPRECATED = "UNDETERMINED"


def test_the_dictionary_lists_exactly_the_canonical_applicability_outcomes(client):
    r = _ok(client.get("/api/dictionary"))
    assert set(r["dimensions"]["applicability_outcome"]) == {"APPLIES", "DOES_NOT_APPLY", "UNCERTAIN"}
    assert DEPRECATED not in json.dumps(r)


def test_the_api_schema_never_names_the_deprecated_outcome(client):
    assert DEPRECATED not in json.dumps(client.app.openapi())


def test_no_application_source_or_migration_contains_the_deprecated_outcome():
    files = [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "migrations").rglob("*.py")]
    assert len(files) > 50, "the scan read too few files to mean anything"
    hits = [str(f.relative_to(BACKEND)) for f in files if DEPRECATED in f.read_text(encoding="utf-8").upper()]
    assert hits == []


def test_an_evaluation_of_missing_facts_answers_stores_and_emits_uncertain(client, world):
    out = _ok(_evaluate(client, "uncertain"))
    assert out["outcome"] == "UNCERTAIN"
    assert DEPRECATED not in json.dumps(out)
    outcome, trace, missing = _stored_evaluation(out["evaluation_id"])
    assert outcome == "UNCERTAIN" and missing and DEPRECATED not in json.dumps(trace)
    events = _events(out["evaluation_id"])
    assert any(t == "applicability.evaluated" for t, _ in events), events
    assert DEPRECATED not in json.dumps(events)
    assert "UNCERTAIN" in json.dumps([p for t, p in events if t == "applicability.evaluated"])
    listed = client.get("/api/applicability/evaluations", headers=H(CCO),
                        params={"subject_id": S["subjects"]["uncertain"]})
    assert listed.status_code == 200 and DEPRECATED not in listed.text


# ================================================================================================ D. locale and codes
def test_the_dictionary_is_identical_in_every_locale(client):
    base = _ok(client.get("/api/dictionary"))
    for locale in LOCALES:
        assert _ok(client.get("/api/dictionary", headers={"Accept-Language": locale})) == base, locale


@pytest.mark.parametrize("name", sorted(SUBJECTS))
def test_an_evaluation_records_and_emits_the_same_codes_in_every_locale(client, world, name):
    """Each locale's request evaluates afresh: the answer's, the stored row's and the events' codes never change."""
    def codes(locale: str | None) -> tuple:
        out = _ok(_evaluate(client, name, {"Accept-Language": locale} if locale else None))
        stored = _stored_evaluation(out["evaluation_id"])
        events = [(t, p.get("outcome"), p.get("reason_codes"), p.get("missing_facts")) for t, p in
                  _events(out["evaluation_id"])]
        return out["outcome"], out["trace"], out.get("missing_facts"), stored, events
    base = codes(None)
    assert base[0] == SUBJECTS[name][1]
    for locale in LOCALES:
        assert codes(locale) == base, locale


def test_a_stored_evaluation_reads_back_identically_in_every_locale(client, world):
    eid = _ok(_evaluate(client, "uncertain"))["evaluation_id"]
    base = _ok(client.get(f"/api/applicability/evaluations/{eid}", headers=H(CCO)))
    for locale in LOCALES:
        r = client.get(f"/api/applicability/evaluations/{eid}", headers={**H(CCO), "Accept-Language": locale})
        assert _ok(r) == base, locale


def test_an_error_code_is_the_same_in_every_locale(client, world):
    """A refused request's machine code (here RECORD_SEQ_IN_FUTURE) is never translated."""
    body = {"subject_id": S["subjects"]["applies"], "obligation_definition_id": S["odef"], "effective_at": EA,
            "record_cutoff_seq": 10 ** 12}
    base = client.post("/api/applicability/evaluations", headers=H(CCO), json=body)
    assert base.status_code == 422 and base.json()["detail"]["error"] == "RECORD_SEQ_IN_FUTURE", base.text
    for locale in LOCALES:
        r = client.post("/api/applicability/evaluations", headers={**H(CCO), "Accept-Language": locale}, json=body)
        assert (r.status_code, r.json()["detail"]["error"]) == (422, "RECORD_SEQ_IN_FUTURE"), locale
