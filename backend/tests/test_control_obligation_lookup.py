"""T2-10: GET /controls/{ci_id}/obligations, the obligations a control implementation serves.

The 14 December 2026 backend plan, T2-10 (gap F-A15 "No lookup from a control to its obligations"): "Read route listing
the obligations a control serves"; "Tenant-scoped; matches forward trace". No controlled document defines the endpoint
(ZA-STA-001 §18 lists GET /controls/{id}/state; WF-STA-02 none), so it adds no relationship: a control mapping is a CONTROL
leaf of an immutable SatisfactionExpressionVersion (ZA-STA-001 §07 "Leaf referring to exact ControlImplementation or
control selector resolved before evaluation"; DOM §7.1 ControlMapping; engines/satisfaction.py), and the lookup is that
mapping read backwards, with the rules the evaluator already applies:

* EXACT: a leaf naming the implementation (listed with binding_problem's reason when the stored binding is invalid);
* SELECTOR: a leaf selecting its control key, when the implementation is held by the obligation's subject or that
  subject's legal entity (the implementations engines/assurance.py _resolve_impl can resolve the selector to);
* current_resolution: what the dossier's forward trace resolves the key to now; is_this_control is true exactly when
  GET /obligations/{lineage} lists this control in its ``controls`` (the "matches forward trace" acceptance).

Reached like GET /controls/{ci_id}: 404 for an unknown control, another organisation's, or one outside an entity-scoped
reader's entity; an obligation is listed only when the caller could read it. Read-only. Both engines; each test builds
its own legal entities, subjects, controls and obligations in its own organisation.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_authorization import db_fingerprint, denials

TAG = secrets.token_hex(3).lower()
TA, TB = f"tenant-col-{TAG}", f"tenant-colb-{TAG}"
OWNER, CCO, TSA, E1_READER, E2_READER = (f"col-owner-{TAG}", f"col-cco-{TAG}", f"col-tsa-{TAG}", f"col-e1-{TAG}",
                                         f"col-e2-{TAG}")
B_OWNER, B_CCO = f"colb-owner-{TAG}", f"colb-cco-{TAG}"
HUM, MON, INC, DEV = "C_HUMAN_OVERSIGHT", "C_AI_MONITORING_LOGS", "C_ICT_INCIDENT_PROCESS", "C_DEVICE_ATTESTATION"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
OBLIGATION_FIELDS = {"lineage_id", "revision_id", "tenant_id", "entity_id", "subject_id", "obligation_definition_id",
                     "determination_revision_id", "attestation_id", "lifecycle", "valid_from", "valid_to",
                     "record_from_seq", "record_to_seq"}
W: dict = {}


@pytest.fixture(scope="module")
def org(client):
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        for tenant in (TA, TB):
            db.add(Tenant(tenant_id=tenant, legal_name=f"{tenant} Group", contracting_region="EU"))
        db.flush()
        for aid, tenant, roles in ((OWNER, TA, ["CONTROL_OWNER"]), (CCO, TA, ["CCO"]), (TSA, TA, ["TENANT_SECURITY_ADMIN"]),
                                   (E1_READER, TA, []), (E2_READER, TA, []),
                                   (B_OWNER, TB, ["CONTROL_OWNER"]), (B_CCO, TB, ["CCO"])):
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type="HUMAN", display_name=aid, roles=roles)
        db.commit()
    W["e1"], W["e2"] = _entity(), _entity()
    W["b"] = _entity(TB)
    # Readers scoped to one legal entity each, granted through the role registry as an organisation would.
    for reader, (ent, _, _) in ((E1_READER, W["e1"]), (E2_READER, W["e2"])):
        r = client.post("/api/role-assignments", headers=H(TSA), json={
            "principal_id": reader, "role_code": "CCO", "scope_type": "LEGAL_ENTITY", "scope_id": ent,
            "reason": "Entity-scoped reader for the control lookup"})
        assert r.status_code == 201, r.text
    return True


def _entity(tenant: str = TA) -> tuple[str, str, str]:
    """A fresh legal entity: (entity ID, its LEGAL_ENTITY subject, an AI_ASSET subject of it)."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, new_id
    ent, le, sys = new_id(), new_id(), new_id()
    with AdminSession() as db:
        db.add(LegalEntity(entity_id=ent, tenant_id=tenant, legal_name=f"col {ent[:8]} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=le))
        db.add(Subject(subject_id=le, tenant_id=tenant, entity_id=ent, subject_type="LEGAL_ENTITY",
                       display_name=f"col {ent[:8]} AG"))
        db.add(Subject(subject_id=sys, tenant_id=tenant, entity_id=ent, subject_type="AI_ASSET",
                       display_name=f"col system {sys[:8]}"))
        db.commit()
    return ent, le, sys


def _leaf(key: str, impl: str | None = None, node: str | None = None) -> dict:
    return {"node_type": "CONTROL", "node_id": node or f"n_{key.lower()}", "control_key": key,
            "rationale": "Required by the obligation.", **({"control_implementation_id": impl} if impl else {})}


def _obligation(*versions: list, entity: str, subject: str, tenant: str = TA) -> str:
    """An adopted obligation (seeded DORA definition) with one expression version per item of ``versions``, each the
    list of CONTROL leaves of an ALL node. Written below the API, as the evaluator reads them."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance, SatisfactionExpressionVersion, new_id
    from app.platform import digest, next_record_seq
    lineage = new_id()
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one()
        db.add(ObligationInstance(lineage_id=lineage, tenant_id=tenant, entity_id=entity, subject_id=subject,
                                  obligation_definition_id=odef.obligation_definition_id,
                                  determination_revision_id=f"det-{lineage[:8]}", attestation_id=f"att-{lineage[:8]}",
                                  lifecycle="ADOPTED", valid_from=T0, record_from_seq=next_record_seq(db)))
        for i, leaf_list in enumerate(versions, start=1):
            ast = {"node_type": "ALL", "node_id": "root", "rationale": "Obligation logic.", "children": leaf_list}
            db.add(SatisfactionExpressionVersion(tenant_id=tenant, obligation_lineage_id=lineage, version=i, ast=ast,
                                                 ast_hash=digest(ast), rationale=f"version {i}", valid_from=T0,
                                                 record_seq=next_record_seq(db)))
        db.commit()
    return lineage


def _control(client, key: str, subject: str, *, actor: str = OWNER) -> str:
    """A control implementation created through the API."""
    r = client.post("/api/controls", headers=H(actor), json={
        "control_key": key, "subject_id": subject, "method": "col", "valid_from": T0.isoformat(),
        "tests": [{"name": f"{key} test"}]})
    assert r.status_code == 200, r.text
    return r.json()["control_implementation_id"]


def _lookup(client, ci: str, actor: str = CCO):
    return client.get(f"/api/controls/{ci}/obligations", headers=H(actor))


def _ok(client, ci: str, actor: str = CCO) -> dict:
    r = _lookup(client, ci, actor)
    assert r.status_code == 200, r.text
    return r.json()


def _lineages(body: dict) -> list[str]:
    return [o["lineage_id"] for o in body["obligations"]]


def _dossier_controls(client, lineage: str, actor: str = CCO) -> dict[str, str | None]:
    r = client.get(f"/api/obligations/{lineage}", headers=H(actor))
    assert r.status_code == 200, r.text
    return {c["control_key"]: (c["implementation"] or {}).get("control_implementation_id") for c in r.json()["controls"]}


# ===================================================================================================== the lookup
def test_a_control_linked_to_one_obligation_returns_it_with_its_identifiers_and_trace(client, org):
    ent, le, sys = _entity()
    ci = _control(client, MON, sys)
    lineage = _obligation([_leaf(MON), _leaf(HUM)], entity=ent, subject=sys)
    body = _ok(client, ci)
    assert body["control"] == {"control_implementation_id": ci, "control_key": MON, "title": body["control"]["title"],
                               "subject_id": sys, "entity_id": ent}
    [o] = body["obligations"]
    assert OBLIGATION_FIELDS <= set(o)
    assert (o["lineage_id"], o["tenant_id"], o["entity_id"], o["subject_id"], o["lifecycle"]) == (lineage, TA, ent, sys,
                                                                                                 "ADOPTED")
    assert (o["determination_revision_id"], o["attestation_id"]) == (f"det-{lineage[:8]}", f"att-{lineage[:8]}")
    assert o["definition"]["key"] == "DORA_ICT_RISK_FRAMEWORK" and o["subject"]["subject_id"] == sys
    [m] = o["mappings"]
    assert (m["binding"], m["control_key"], m["node_id"], m["path"], m["version"], m["problem"]) == (
        "SELECTOR", MON, "n_c_ai_monitoring_logs", "$.children[0]", 1, None)
    assert o["current_resolution"] == {"control_implementation_id": ci, "is_this_control": True}
    assert body["record_watermark"]["perspective"] == "CURRENT" and len(body["controls_valid_time"]) == 2
    # the forward trace says the same: the obligation's dossier lists this control for the key
    assert _dossier_controls(client, lineage)[MON] == ci


def test_a_control_linked_to_several_obligations_lists_each_once_in_record_order(client, org):
    """Two obligations of the subject, one of the legal entity (the legal entity's implementation also serves its
    subjects' selectors), one linked through two leaves and two versions: each listed once, in record order, with every
    mapping that links it (version, then path)."""
    ent, le, sys = _entity()
    ci = _control(client, MON, le)  # held by the legal entity: a candidate for every subject of it
    first = _obligation([_leaf(MON)], entity=ent, subject=sys)
    second = _obligation([_leaf(MON, node="a"), _leaf(HUM), _leaf(MON, node="b")], [_leaf(MON, node="c")],
                         entity=ent, subject=sys)
    third = _obligation([_leaf(MON)], entity=ent, subject=le)
    body = _ok(client, ci)
    assert _lineages(body) == [first, second, third]
    m = body["obligations"][1]["mappings"]
    assert [(x["version"], x["node_id"], x["path"]) for x in m] == [(1, "a", "$.children[0]"), (1, "b", "$.children[2]"),
                                                                    (2, "c", "$.children[0]")]
    assert len({o["lineage_id"] for o in body["obligations"]}) == len(body["obligations"])  # never multiplied by joins
    assert _ok(client, ci)["obligations"] == body["obligations"]  # deterministic


def test_a_control_with_no_linked_obligation_answers_an_empty_list(client, org):
    ent, le, sys = _entity()
    ci = _control(client, DEV, sys)
    _obligation([_leaf(MON)], entity=ent, subject=sys)  # another key
    _obligation([_leaf(DEV)], entity=ent, subject=_entity()[2])  # the key, but another entity's subject
    body = _ok(client, ci)
    assert body["obligations"] == [] and body["control"]["control_implementation_id"] == ci


def test_selector_scope_and_current_resolution_match_the_forward_trace(client, org):
    """The subject's own implementation and its legal entity's both serve a selector leaf of the subject's obligation;
    the dossier resolves the key to the subject's own (subject first), so only that one is the current resolution. For
    every obligation, is_this_control is true exactly when its dossier lists the control."""
    ent, le, sys = _entity()
    own, entity_wide = _control(client, MON, sys), _control(client, MON, le)
    lineage = _obligation([_leaf(MON)], entity=ent, subject=sys)
    entity_obligation = _obligation([_leaf(MON)], entity=ent, subject=le)
    a, b = _ok(client, own), _ok(client, entity_wide)
    assert _lineages(a) == [lineage]  # the subject's implementation never serves its legal entity's obligation
    assert _lineages(b) == [lineage, entity_obligation]
    resolution = {(body["control"]["control_implementation_id"], o["lineage_id"]): o["current_resolution"]
                  for body in (a, b) for o in body["obligations"]}
    assert resolution[(own, lineage)] == {"control_implementation_id": own, "is_this_control": True}
    assert resolution[(entity_wide, lineage)] == {"control_implementation_id": own, "is_this_control": False}
    assert resolution[(entity_wide, entity_obligation)]["is_this_control"] is True
    for (ci, ln), r in resolution.items():
        assert (_dossier_controls(client, ln)[MON] == ci) is r["is_this_control"], (ci, ln)


def test_exact_bindings_are_listed_with_their_validity(client, org):
    """An exact leaf names the implementation: listed as EXACT. A stored binding the evaluator would refuse (it names
    another key's implementation) is listed with binding_problem's reason, never hidden or silently counted as valid."""
    ent, le, sys = _entity()
    ci = _control(client, MON, sys)
    exact = _obligation([_leaf(MON, impl=ci)], entity=ent, subject=sys)
    wrong_key = _obligation([_leaf(INC, impl=ci)], entity=ent, subject=sys)
    body = {o["lineage_id"]: o for o in _ok(client, ci)["obligations"]}
    assert [(m["binding"], m["problem"]) for m in body[exact]["mappings"]] == [("EXACT", None)]
    [bad] = body[wrong_key]["mappings"]
    assert bad["binding"] == "EXACT" and f"implements {MON}, not {INC}" in bad["problem"]
    # the forward trace agrees: the valid binding's dossier lists the control; the invalid one's does not
    assert body[exact]["current_resolution"] == {"control_implementation_id": ci, "is_this_control": True}
    assert body[wrong_key]["current_resolution"] == {"control_implementation_id": None, "is_this_control": False}
    assert _dossier_controls(client, exact)[MON] == ci and MON not in _dossier_controls(client, wrong_key)


# ======================================================================================== access and isolation
def test_an_unknown_control_another_organisations_and_an_inaccessible_one_answer_the_same_404(client, org):
    """Existence masking (ZA-API-001; Ctx.check): an unknown ID, another organisation's control and a control outside
    an entity-scoped reader's entity all answer 404 "control not found", naming nothing of the control."""
    ent, le, sys = W["e1"]
    ci = _control(client, MON, sys)
    b_ci = _control(client, MON, W["b"][2], actor=B_OWNER)
    answers = [_lookup(client, "no-such-control"), _lookup(client, b_ci), _lookup(client, ci, B_CCO),
               _lookup(client, ci, E2_READER)]
    assert [r.status_code for r in answers] == [404, 404, 404, 404]
    assert len({r.text for r in answers}) == 1 and "control not found" in answers[0].text
    assert all(ci not in r.text and b_ci not in r.text and sys not in r.text for r in answers)


def test_another_organisations_obligations_are_never_listed(client, org):
    """Organisation B's obligation with an exact leaf naming A's control, and B's selector of the same key: neither is
    ever listed for A's control, and A's obligations never for B's."""
    ent, le, sys = _entity()
    ci = _control(client, MON, sys)
    mine = _obligation([_leaf(MON)], entity=ent, subject=sys)
    b_ent, b_le, b_sys = _entity(TB)
    b_ci = _control(client, MON, b_sys, actor=B_OWNER)
    b_obligation = _obligation([_leaf(MON, impl=ci)], [_leaf(MON)], entity=b_ent, subject=b_sys, tenant=TB)
    assert _lineages(_ok(client, ci)) == [mine]
    assert _lineages(_ok(client, b_ci, B_CCO)) == [b_obligation]


def test_an_entity_scoped_reader_sees_only_its_entitys_obligations(client, org):
    """A reader scoped to entity 1 reaches entity 1's control and its obligations, but never an obligation of entity 2,
    even one whose (invalid) exact leaf names that control; an organisation-wide reader sees both, the invalid one with
    its problem. A role without a read permission is refused (403) and the refusal recorded."""
    ent, le, sys = W["e1"]
    ent2, le2, sys2 = W["e2"]
    ci = _control(client, INC, sys)  # entity 1's fixed subject; another key than the masking test's (INV-08)
    inside = _obligation([_leaf(INC)], entity=ent, subject=sys)
    outside = _obligation([_leaf(INC, impl=ci)], entity=ent2, subject=sys2)
    wide = {o["lineage_id"]: o for o in _ok(client, ci)["obligations"]}
    assert inside in wide and outside in wide and "outside the obligation's subject scope" in wide[outside]["mappings"][0]["problem"]
    scoped = _ok(client, ci, E1_READER)
    assert inside in _lineages(scoped) and outside not in _lineages(scoped)
    assert outside not in str(scoped)
    before = denials(TSA)
    r = _lookup(client, ci, TSA)  # manage_role_assignments only: no read of the organisation's records
    assert r.status_code == 403 and denials(TSA) == before + 1


def test_the_lookup_is_read_only(client, org):
    ent, le, sys = _entity()
    ci = _control(client, MON, sys)
    _obligation([_leaf(MON)], entity=ent, subject=sys)
    before = db_fingerprint()
    answers = [_ok(client, ci) for _ in range(3)]
    assert db_fingerprint() == before
    assert all(a["obligations"] == answers[0]["obligations"] for a in answers)


# =========================================================================================== regression
def test_the_route_is_declared_and_the_other_control_reads_are_unchanged(client, org):
    from app.main import ROUTERS
    from app.security import DOSSIER_READ, operations
    ops = {(o.method, o.path): o.requirement for o in operations(ROUTERS)}
    r = ops[("GET", "/api/controls/{ci_id}/obligations")]
    assert (r.permissions, r.step_up) == (tuple(DOSSIER_READ), False)
    ent, le, sys = _entity()
    ci = _control(client, MON, sys)
    lineage = _obligation([_leaf(MON)], entity=ent, subject=sys)
    assert client.get(f"/api/controls/{ci}", headers=H(CCO)).json()["implementation"]["control_implementation_id"] == ci
    assert ci in [c["control_implementation_id"] for c in client.get("/api/controls", headers=H(CCO)).json()]
    assert client.get(f"/api/obligations/{lineage}", headers=H(CCO)).status_code == 200
