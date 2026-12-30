"""IAMTS-27, the requirements no test named: the access decision is local and fails closed, and IDs say nothing.

Tests only: no application behaviour is changed. Each expected result is taken from the controlled text below.

A. ZA-IAM-001 IAM-REQ-012: "Authorisation policy evaluation MUST NOT call AI/model services or rely on model-generated
   decisions." IAM-REQ-008: "Binding entity-scoped access decisions MUST be made using a cell-local deterministic policy
   capability and MUST NOT depend on a remote global PDP."
B. IAM-REQ-042: "Authorisation failures due to infrastructure errors MUST NOT be converted into ALLOW;
   privileged/mutating actions MUST fail closed."
C. ZA-TEN-001 TEN-REQ-007: "Object IDs MUST NOT encode cell/region/isolation tier; residency changes MUST NOT change
   business object identity." Only the first half: no residency change is built yet.

The other part of IAMTS-27, a security administrator ending a member's session, is in tests/test_sidebar_integration.py.
Runs on SQLite and PostgreSQL 17. Every written record is in this module's own organisation.
"""
from __future__ import annotations

import ast as pyast
import secrets
import socket
import urllib.request
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from conftest import H, add_principal

BACKEND = Path(__file__).resolve().parent.parent
TAG = secrets.token_hex(3).lower()
T, E1, E2 = f"tenant-aci-{TAG}", f"entity-aci1-{TAG}", f"entity-aci2-{TAG}"
ADMIN, LOCAL, AUDITOR, SECURITY = (f"aci-{who}-{TAG}" for who in ("admin", "local", "audit", "tsa"))


@pytest.fixture(scope="module")
def world(client):
    """An organisation with two entities: an administrator, a CCO of the first entity only, and an internal auditor."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=T, legal_name=f"{T} Group", contracting_region="EU"))
        db.flush()
        for eid in (E1, E2):
            db.add(LegalEntity(entity_id=eid, tenant_id=T, legal_name=f"{eid} AG", country="DE", home_cell_id=CELL_ID,
                               subject_id=f"s-{eid}"))
            db.add(Subject(subject_id=f"s-{eid}", tenant_id=T, entity_id=eid, subject_type="LEGAL_ENTITY", display_name=eid))
        for actor, roles in ((ADMIN, ["TENANT_OWNER"]), (AUDITOR, ["INTERNAL_AUDIT"]), (SECURITY, ["TENANT_SECURITY_ADMIN"]),
                             (LOCAL, [])):
            add_principal(db, actor_id=actor, tenant_id=T, actor_type="HUMAN", display_name=actor, roles=roles)
        db.commit()
    r = client.post("/api/role-assignments", headers=H(SECURITY), json={
        "principal_id": LOCAL, "role_code": "CCO", "scope_type": "LEGAL_ENTITY", "scope_id": E1, "reason": "probe"})
    assert r.status_code == 201, r.text
    return client


# ------------------------------------------------------------------------------ A. a local decision, without a model
def _source(module: str) -> Path | None:
    base = BACKEND / Path(*module.split("."))
    return next((p for p in (base.with_suffix(".py"), base / "__init__.py") if p.exists()), None)


def _closure(*roots: str) -> tuple[set[str], set[str]]:
    """Every application module and every other top-level package that `roots` import, at any depth and wherever the
    import statement stands."""
    ours, others, todo = set(), set(), list(roots)
    while todo:
        module = todo.pop()
        path = _source(module)
        if module in ours or path is None:
            continue
        ours.add(module)
        package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
        for n in pyast.walk(pyast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(n, pyast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, pyast.ImportFrom):
                base = ".".join([*package[:len(package) - n.level + 1], *filter(None, [n.module])]) if n.level else n.module
                names = [base, *(f"{base}.{a.name}" for a in n.names)]
            else:
                continue
            todo += [m for m in names if m.split(".")[0] == "app"]
            others |= {m.split(".")[0] for m in names if m.split(".")[0] != "app"}
    return ours, others


def test_nothing_the_access_decision_loads_can_ask_a_model():
    ours, others = _closure("app.security", "app.iam")
    assert {"app.iam", "app.auth", "app.step_up", "app.db"} <= ours  # the walk follows the decision
    assert sorted(m for m in ours if m.startswith(("app.copilot", "app.evidox", "app.routers.ai"))) == []
    assert not others & {"openai", "anthropic", "groq", "langchain", "litellm", "transformers", "torch", "redis", "requests"}


def test_the_decision_is_made_without_leaving_the_cell(world, monkeypatch):
    """Allow, deny and the entity-scoped decision, with every outgoing connection of this process refused. The database,
    the cell's own, is the only thing asked."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx, EntityOf, Requirement
    called = []

    def refuse(*args, **kwargs):
        called.append(args)
        raise OSError("no outgoing connection is allowed here")
    with SessionLocal() as db:
        set_principal(db, T, LOCAL)
        db.execute(select(1))  # connected to the database before connections are refused
        monkeypatch.setattr(socket.socket, "connect", refuse)
        monkeypatch.setattr(socket, "create_connection", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", refuse)
        monkeypatch.setattr(urllib.request, "urlopen", refuse)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        ctx = Ctx(db=db, actor=db.get(Actor, LOCAL), route="GET /test")
        assert "manage_facts" in ctx.perms(E1) and "manage_facts" not in ctx.perms(E2) | ctx.perms()
        # The route's resource, resolved to the entity named in the request.
        resource = EntityOf("evidence", lambda db, tenant, params: params["entity"], lambda db, row: row)
        ctx.check(Requirement(("manage_facts",)), resource, {"entity": E1})
        assert ctx.authority
        for entity, status in ((E2, 404), (None, 404)):
            with pytest.raises(HTTPException) as refused:
                Ctx(db=db, actor=db.get(Actor, LOCAL), route="GET /test").check(
                    Requirement(("manage_facts",)), resource, {"entity": entity})
            assert refused.value.status_code == status
        with pytest.raises(HTTPException) as refused:
            Ctx(db=db, actor=db.get(Actor, LOCAL), route="GET /test").check(Requirement(("manage_tenant",)))
        assert refused.value.status_code == 403
    assert called == []


# ---------------------------------------------------------------------------------------- B. a failure is never a yes
DOWN = OperationalError("SELECT", {}, Exception("the database went away"))


def _down(*args, **kwargs):
    raise DOWN


def _entities() -> int:
    from app.db import AdminSession
    from app.models import LegalEntity
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(LegalEntity).where(LegalEntity.tenant_id == T)).scalar()


@pytest.fixture
def api(world):
    """The running API, answering an unhandled error with a 500 as a server does instead of raising it here."""
    return TestClient(world.app, raise_server_exceptions=False)


def _create(api, actor=ADMIN):
    return api.post("/api/org/entities", headers=H(actor), json={"legal_name": f"New {secrets.token_hex(4)} AG", "country": "DE"})


class _Unreadable:
    """Stands in for the role registry's model where only the re-check before commit reads it."""
    def __getattr__(self, name):
        raise DOWN


@pytest.mark.parametrize("target, replacement", [
    pytest.param("app.iam.active_assignments", _down, id="registry-unreadable-at-the-decision"),
    pytest.param("app.security.RoleAssignment", _Unreadable(), id="registry-unreadable-before-commit"),
])
def test_a_write_whose_authority_cannot_be_read_is_not_made(api, monkeypatch, target, replacement):
    before = _entities()
    assert _create(api).status_code == 200  # the same request, with the registry answering
    assert _entities() == before + 1
    monkeypatch.setattr(target, replacement)
    r = _create(api)
    assert r.status_code >= 500, r.text
    monkeypatch.undo()
    assert _entities() == before + 1


def test_a_read_whose_authority_cannot_be_read_returns_nothing(api, monkeypatch):
    assert E1 in api.get("/api/org/tenant", headers=H(ADMIN)).text
    monkeypatch.setattr("app.iam.active_assignments", _down)
    r = api.get("/api/org/tenant", headers=H(ADMIN))
    assert r.status_code >= 500 and E1 not in r.text


def test_a_session_that_cannot_be_checked_signs_nobody_in(api, monkeypatch):
    both = {"Authorization": "Bearer anything", **H(ADMIN)}
    r = api.get("/api/org/tenant", headers=both)
    assert r.status_code == 401 and E1 not in r.text  # checked, and no such session
    monkeypatch.setattr("app.auth.resolve_token_with_status", _down)  # what get_ctx calls (app/security.py)
    r = api.get("/api/org/tenant", headers=both)
    assert r.status_code >= 500 and E1 not in r.text  # and the other identity on the request is not used instead


def test_a_refusal_stands_when_it_cannot_be_recorded(api, monkeypatch):
    before = _entities()
    monkeypatch.setattr("app.security.audit", _down)
    assert _create(api, actor=AUDITOR).status_code == 403
    monkeypatch.undo()
    assert _entities() == before


# ------------------------------------------------------------------------------------------------- C. opaque IDs
# Primary keys that are not generated. Two are the cell's own name, two are the ID of the one principal or organisation the
# row belongs to, and one is a published name and version ("set_annex_iii@4").
NOT_GENERATED = {("org_cell", "cell_id"), ("platform_record_sequence", "cell_id"), ("auth_credential", "actor_id"),
                 ("evidence_tenant_ledger_head", "tenant_id"), ("catalog_controlled_set_version", "set_version_id")}


def test_every_object_id_is_generated_opaque():
    from app import models
    keys = [(table.name, column) for table in models.Base.metadata.sorted_tables for column in table.primary_key.columns]
    assert len(keys) >= 60
    assert {(table, c.name) for table, c in keys
            if not (c.default is not None and c.default.is_callable and c.default.arg.__name__ == "new_id")} == NOT_GENERATED
    ids = [models.new_id() for _ in range(200)]
    assert len(set(ids)) == 200 and all(str(uuid.UUID(i)) == i and uuid.UUID(i).version in (4, 7) for i in ids)


def test_created_objects_carry_no_placement_in_their_ids(api):
    """The entity keeps its cell as a field of its own; neither its ID nor its subject's is derived from it."""
    from app.db import CELL_ID
    a, b = (_create(api).json() for _ in range(2))
    assert a["home_cell_id"] == b["home_cell_id"] == CELL_ID
    for key in ("entity_id", "subject_id"):
        assert a[key] != b[key]
        for value in (a[key], b[key]):
            assert str(uuid.UUID(value)) == value and uuid.UUID(value).version in (4, 7)
