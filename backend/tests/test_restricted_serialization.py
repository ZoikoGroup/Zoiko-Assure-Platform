"""Restricted columns are serialised only on request (security review L2).

Three columns of rows every organisation can read hold data that is not every organisation's:

  * evidence_ledger_checkpoint.leaves: each organisation's tenant ID, ledger position and head hash in a checkpoint;
  * catalog_rule_draft.shadow_report and catalog_content_release.shadow_summary: the content-operations shadow run's
    counts over every organisation's subjects (API-001 §17 "No other-tenant aggregate detail").

app/platform.to_dict leaves them out unless the caller names them (include_restricted). These tests prove, on SQLite and
PostgreSQL 17:

  * the restricted columns are exactly these three, and to_dict omits them by default;
  * a caller that names one gets it, as stored; a misspelt or foreign name is refused;
  * every other column of every table serialises exactly as before (same keys, values and order);
  * the only callers that name one are the reviewed content-operations routes, each a platform route (no organisation
    principal reaches it);
  * no organisation-facing GET route returns restricted content: every one is called, with real identifiers, by
    principals of two organisations, and none returns a planted shadow marker, the release's shadow counts, a cell
    checkpoint, another organisation's checkpoint data, leaf_count or includes_tenant. The shadow fields keep their
    documented shape there (present, null: engines/corrections.shadow_summary_for).
"""
from __future__ import annotations

import ast
import json
import pathlib
import re
import secrets
from datetime import date, datetime
from decimal import Decimal

import pytest

from conftest import H, add_principal

TAG = secrets.token_hex(4)
MARKER = f"l2-restricted-{TAG}"
TENANT_A, ENTITY_A, A_OWNER, A_ADMIN = "tenant-zoiko-group", "entity-eu", "actor-owner", "actor-admin"
TENANT_B, ENTITY_B, SUBJECT_B = f"tenant-l2-b-{TAG}", f"entity-l2-b-{TAG}", f"subj-l2-b-{TAG}"
B_CCO, B_OWNER = f"l2-b-cco-{TAG}", f"l2-b-owner-{TAG}"
CONTENT = "actor-content-analyst"
# Stated here, not read from the code under test.
RESTRICTED = {("evidence_ledger_checkpoint", "leaves"), ("catalog_rule_draft", "shadow_report"),
              ("catalog_content_release", "shadow_summary")}
# Every call that names a restricted column: (module under app/, enclosing function, columns named). Each is a route
# whose guard is platform=True (Zoiko content staff), checked below. A new one fails here until it is reviewed.
OPT_INS = {("routers/rules.py", "create_draft", ("shadow_report",)),
           ("routers/rules.py", "update_draft", ("shadow_report",)),
           ("routers/rules.py", "submit_review", ("shadow_report",)),
           ("routers/rules.py", "peer_approve", ("shadow_report",)),
           ("routers/rules.py", "legal_approve", ("shadow_report",)),
           ("routers/rules.py", "publish", ("shadow_summary",))}
# Organisation principals the sweep reads as: organisation A's workforce, its external auditor and its organisation
# platform admin; organisation B's CCO.
SWEEP = ((TENANT_A, "actor-cco"), (TENANT_A, "actor-ext-auditor"), (TENANT_A, A_ADMIN), (TENANT_B, B_CCO))
NEVER_KEYS = {"leaf_count", "includes_tenant"}
SHADOW_KEYS = {"shadow_report", "shadow_summary"}


def _reference_to_dict(obj) -> dict:
    """to_dict as it was before L2 (app/platform.py at 319b9d0): every non-bytes column."""
    from app.platform import ensure_utc
    out = {}
    for col in obj.__table__.columns:
        v = getattr(obj, col.key)
        if isinstance(v, (bytes, bytearray)):
            continue
        if isinstance(v, datetime):
            v = ensure_utc(v).isoformat().replace("+00:00", "Z")
        elif isinstance(v, date):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = str(v)
        out[col.key] = v
    return out


def _upload(client, actor, entity_id) -> str:
    r = client.post("/api/evidence/upload", headers=H(actor),
                    files={"file": ("l2.txt", secrets.token_bytes(16), "text/plain")},
                    data={"entity_id": entity_id, "title": "L2 probe", "coverage_from": "2026-07-01T00:00:00Z",
                          "coverage_to": "2026-08-01T00:00:00Z"})
    assert r.status_code == 200, r.text
    return r.json()["evidence_id"]


def _checkpoint(client, actor) -> str:
    r = client.post("/api/ledger/checkpoint", headers=H(actor))
    assert r.status_code == 200 and "checkpoint_id" in r.json(), r.text
    return r.json()["checkpoint_id"]


@pytest.fixture(scope="module")
def world(client):
    """Organisation B; ledger activity and checkpoints in both organisations (a cell checkpoint over both, as taken before
    L1, then one checkpoint of each organisation's own); a seeded rule draft whose shadow report carries a marker for this
    module only; the seeded release whose shadow summary is real content-operations output."""
    from app.db import CELL_ID, AdminSession
    from app.engines import evidence as evd
    from app.models import ContentRelease, LegalEntity, LedgerCheckpoint, RuleDraft, Subject, Tenant
    from app.security import system_scope
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TENANT_B, legal_name="L2 Probe Group B", contracting_region="UK"))
        db.flush()
        db.add(LegalEntity(entity_id=ENTITY_B, tenant_id=TENANT_B, legal_name="L2 Probe Ltd", country="GB",
                           home_cell_id=CELL_ID, subject_id=SUBJECT_B))
        db.add(Subject(subject_id=SUBJECT_B, tenant_id=TENANT_B, entity_id=ENTITY_B, subject_type="LEGAL_ENTITY",
                       display_name="L2 Probe Ltd"))
        add_principal(db, actor_id=B_CCO, tenant_id=TENANT_B, actor_type="HUMAN", display_name=B_CCO, roles=["CCO"])
        add_principal(db, actor_id=B_OWNER, tenant_id=TENANT_B, actor_type="HUMAN", display_name=B_OWNER,
                      roles=["CONTROL_OWNER"])
        db.commit()
    evidence = {TENANT_A: _upload(client, A_OWNER, ENTITY_A), TENANT_B: _upload(client, B_OWNER, ENTITY_B)}
    with AdminSession() as db:
        with system_scope(db, "test: a cell checkpoint as POST /ledger/checkpoint took one before security review L1"):
            cell = evd.create_checkpoint(db, tenant_id=None)
        db.commit()
    assert cell is not None and {TENANT_A, TENANT_B} <= {leaf["tenant_id"] for leaf in cell.leaves}
    _upload(client, A_OWNER, ENTITY_A)
    _upload(client, B_OWNER, ENTITY_B)
    own = {TENANT_A: _checkpoint(client, A_ADMIN), TENANT_B: _checkpoint(client, B_CCO)}
    shadow = {"subjects_evaluated": 23, "transition_buckets": {"NONE->APPLIES": 5}, "missing_fact_counts": {"f.l2": 4},
              "adopted_determination_conflicts": 1, "execution_errors": 0, "note": MARKER}
    with AdminSession() as db:
        rows = {t: db.get(LedgerCheckpoint, cid) for t, cid in own.items()}
        release = db.query(ContentRelease).filter(ContentRelease.shadow_summary.isnot(None)) \
            .order_by(ContentRelease.cell_received_seq).first()
        draft = db.query(RuleDraft).order_by(RuleDraft.draft_id).first()
        assert release is not None and draft is not None, "the seed provides a release and a rule draft"
        prior, draft.shadow_report = draft.shadow_report, shadow
        db.commit()
        world = {"cell": cell, "own": rows, "evidence": evidence, "release": release.content_release_id,
                 "release_shadow": release.shadow_summary, "draft": draft.draft_id, "shadow": shadow}
    yield world
    with AdminSession() as db:  # the draft is mutable content: restore what the seed left there
        db.get(RuleDraft, world["draft"]).shadow_report = prior
        db.commit()


# ------------------------------------------------------------------------------------------------- the serialiser
def test_the_restricted_columns_are_exactly_the_three_reviewed_ones():
    from app.models import Base
    from app.platform import RESTRICTED_COLUMNS
    assert {(t, c) for t, cols in RESTRICTED_COLUMNS.items() for c in cols} == RESTRICTED
    tables = Base.metadata.tables
    assert all(c in tables[t].c for t, c in RESTRICTED), "every restricted column exists"


def _rows(db):
    from app.models import ContentRelease, LedgerCheckpoint, RuleDraft
    return {"evidence_ledger_checkpoint": db.query(LedgerCheckpoint).order_by(LedgerCheckpoint.created_at).first(),
            "catalog_rule_draft": db.query(RuleDraft).filter(RuleDraft.shadow_report.isnot(None))
            .order_by(RuleDraft.draft_id).first(),
            "catalog_content_release": db.query(ContentRelease).filter(ContentRelease.shadow_summary.isnot(None))
            .order_by(ContentRelease.cell_received_seq).first()}


def test_restricted_columns_are_omitted_by_default_and_returned_only_when_named(client, world):
    from app.db import AdminSession
    from app.platform import to_dict
    with AdminSession() as db:
        for table, row in _rows(db).items():
            (column,) = [c for t, c in RESTRICTED if t == table]
            assert row is not None and getattr(row, column) is not None, table
            default, named = to_dict(row), to_dict(row, include_restricted=(column,))
            assert column not in default, table
            assert named[column] == getattr(row, column), table  # as stored
            assert {k: v for k, v in named.items() if k != column} == default, table
            assert list(named) == list(_reference_to_dict(row)), table  # named: the full row, in column order


def test_a_misspelt_or_foreign_opt_in_is_refused(client, world):
    from app.db import AdminSession
    from app.platform import to_dict
    with AdminSession() as db:
        rows = _rows(db)
        draft, cp = rows["catalog_rule_draft"], rows["evidence_ledger_checkpoint"]
        for row, names in ((draft, ("shadow_reports",)), (draft, ("leaves",)), (draft, ("status",)),
                           (draft, "shadow_report"),  # a bare string is not a tuple of column names
                           (cp, ("shadow_summary",)), (cp, ("leaf_count",))):
            with pytest.raises(TypeError):
                to_dict(row, include_restricted=names)


def test_every_other_column_of_every_table_serialises_exactly_as_before(client, world):
    """Up to five rows of every mapped table: to_dict equals the pre-L2 serialiser, minus the restricted column only."""
    from app.db import AdminSession
    from app.models import Base
    from app.platform import RESTRICTED_COLUMNS, to_dict
    compared = 0
    with AdminSession() as db:
        for mapper in Base.registry.mappers:
            cls = mapper.class_
            table = cls.__table__
            for row in db.query(cls).order_by(*table.primary_key.columns).limit(5):
                before = _reference_to_dict(row)
                expected = [(k, v) for k, v in before.items() if k not in RESTRICTED_COLUMNS.get(table.name, ())]
                assert list(to_dict(row).items()) == expected, table.name  # same keys, values and order
                compared += 1
    assert compared > 100


def _opt_ins() -> set[tuple[str, str, tuple[str, ...]]]:
    """Every to_dict(..., include_restricted=...) call under app/, with its enclosing function."""
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    found = set()
    for path in sorted(app_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "include_restricted":
                            found.add((path.relative_to(app_dir).as_posix(), fn.name, ast.literal_eval(kw.value)))
    return found


def test_only_the_reviewed_platform_routes_name_a_restricted_column():
    from app.main import ROUTERS
    from app.security import operations
    found = _opt_ins()
    assert found == OPT_INS, found ^ OPT_INS
    guards = {o.operation_id: o.requirement for o in operations(ROUTERS)}
    for module, function, _ in OPT_INS:
        requirement = guards[f"{pathlib.PurePosixPath(module).stem}.{function}"]
        assert requirement is not None and requirement.platform, (module, function)  # no organisation principal
    # and nothing else spells the keyword (e.g. through **kwargs) where the scan above would not see it
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    spelt = {p.relative_to(app_dir).as_posix() for p in app_dir.rglob("*.py")
             if "include_restricted" in p.read_text(encoding="utf-8")}
    assert spelt == {"platform.py", "routers/rules.py"}, spelt


# ----------------------------------------------------------------------------------- organisation-facing responses
def _ids(db, tenant_id: str, actor: str, world) -> dict[str, str | None]:
    """A real identifier for each path parameter: the caller's organisation's first row, or global content."""
    from sqlalchemy import select
    from app import models as m
    sources = {"source_id": (m.RegulatorySource, "source_id"), "subject_id": (m.Subject, "subject_id"),
               "odef_id": (m.ObligationDefinition, "obligation_definition_id"),
               "lineage": (m.ObligationInstance, "lineage_id"), "snapshot_id": (m.AssuranceSnapshot, "snapshot_id"),
               "ci_id": (m.ControlImplementation, "control_implementation_id"),
               "evaluation_id": (m.ApplicabilityEvaluation, "evaluation_id"), "request_id": (m.FactRequest, "request_id"),
               "occurrence_id": (m.ObligationOccurrence, "occurrence_id"),
               "control_evaluation_id": (m.ControlEvaluation, "evaluation_id"), "test_run_id": (m.TestRun, "test_run_id"),
               "exception_id": (m.ExceptionRecord, "exception_id"), "comp_id": (m.Compensation, "compensation_id"),
               "issue_id": (m.Issue, "issue_id"), "conflict_id": (m.EvidenceConflict, "conflict_id"),
               "package_id": (m.EvidencePackage, "package_id"), "run_id": (m.SourceRun, "source_run_id"),
               "agent_subject_id": (m.Subject, "subject_id"), "assignment_id": (m.RoleAssignment, "assignment_id"),
               "rule_version": (m.RuleVersion, "rule_version_id"),
               "requirement_version": (m.RequirementVersion, "requirement_version_id")}
    out = {}
    for name, (model, column) in sources.items():
        col = getattr(model, column)
        q = select(col).order_by(col)
        if "tenant_id" in model.__table__.c:
            q = q.where(model.tenant_id == tenant_id)
        out[name] = db.execute(q.limit(1)).scalar()
    out.update(evidence_id=world["evidence"][tenant_id], draft_id=world["draft"], release_id=world["release"],
               principal_id=actor)
    return out


def _path(template: str, ids: dict) -> str:
    def value(match):
        name = match.group(1)
        if name == "rv_id":
            name = "rule_version" if template.startswith("/api/rules/") else "requirement_version"
        return ids.get(name) or "l2-probe"
    return re.sub(r"\{([^}]+)\}", value, template)


def _problems(body, foreign: list[str], text: str) -> list[str]:
    out = []
    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if k in NEVER_KEYS:
                    out.append(f"key {k}")
                if k in SHADOW_KEYS and v is not None:
                    out.append(f"{k} carries content")
                stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    out += [f"foreign value {v[:12]}…" for v in foreign if v in text]
    return out


def test_no_organisation_facing_route_returns_restricted_content(client, world):
    from app.db import AdminSession
    from app.main import ROUTERS
    from app.security import operations
    ops = [o for o in operations(ROUTERS)
           if o.method == "GET" and o.public is None and not (o.requirement and o.requirement.platform)]
    cell, own = world["cell"], world["own"]
    release_shadow = json.dumps(world["release_shadow"], sort_keys=True)
    served: dict[str, set[str]] = {}
    wrong = []
    for tenant_id, actor in SWEEP:
        other = TENANT_B if tenant_id == TENANT_A else TENANT_A
        theirs = own[other]
        foreign = [MARKER, cell.checkpoint_id, cell.merkle_root, *(leaf["leaf"] for leaf in cell.leaves), other,
                   *(leaf["head_hash"] for leaf in cell.leaves if leaf["tenant_id"] != tenant_id),
                   theirs.checkpoint_id, theirs.merkle_root, theirs.leaves[0]["head_hash"]]
        with AdminSession() as db:
            ids = _ids(db, tenant_id, actor, world)
        for o in ops:
            path = _path(o.path, ids)
            r = client.get(path, headers=H(actor))
            assert r.status_code < 500, (actor, path, r.status_code)
            if r.status_code != 200:
                continue
            served.setdefault(actor, set()).add(o.operation_id)
            text = r.content.decode("utf-8", errors="replace")
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else None
            problems = _problems(body, foreign, text)
            if body is not None and release_shadow in json.dumps(body, sort_keys=True):
                problems.append("the release's shadow counts")
            wrong += [f"{actor} {o.operation_id}: {p}" for p in problems]
    assert not wrong, wrong[:20]
    # The sweep reached the routes that serialise these rows, with real identifiers (not a run of 404s).
    rows_routes = {"evidence.ledger", "evidence.get_evidence", "rules.list_drafts", "rules.get_draft",
                   "catalog.releases", "catalog.release_impact", "core.outbox"}
    for _, actor in SWEEP:
        expected = rows_routes - ({"rules.list_drafts", "rules.get_draft", "core.outbox"}
                                  if actor == "actor-ext-auditor" else set())  # outside the auditor allowlist
        assert expected <= served.get(actor, set()), (actor, expected - served.get(actor, set()))
    assert min(len(v) for v in served.values()) >= 30


def test_organisation_readers_keep_the_shadow_fields_null_and_content_staff_keep_the_counts(client, world):
    """The documented shape on the shared routes (present, null for an organisation principal), and the authorised
    callers' access: content staff still receive the stored counts."""
    for actor in ("actor-cco", B_CCO):
        draft = client.get(f"/api/rules/drafts/{world['draft']}", headers=H(actor)).json()
        assert "shadow_report" in draft and draft["shadow_report"] is None
        release = next(r for r in client.get("/api/catalog/releases", headers=H(actor)).json()
                       if r["content_release_id"] == world["release"])
        assert "shadow_summary" in release and release["shadow_summary"] is None
    draft = client.get(f"/api/rules/drafts/{world['draft']}", headers=H(CONTENT)).json()
    assert draft["shadow_report"] == world["shadow"]
    listed = next(d for d in client.get("/api/rules/drafts", headers=H(CONTENT)).json() if d["draft_id"] == world["draft"])
    assert listed["shadow_report"] == world["shadow"]
    release = next(r for r in client.get("/api/catalog/releases", headers=H(CONTENT)).json()
                   if r["content_release_id"] == world["release"])
    assert release["shadow_summary"] == world["release_shadow"]


# ------------------------------------------------------------------------------------------- alternate serialisers (P4)
def test_a_row_cannot_be_written_by_the_other_json_writers(client, world):
    """canonical_json and digest (events, manifests, packages) refuse a mapped row instead of writing its columns."""
    from app.db import AdminSession
    from app.platform import canonical_json, digest
    with AdminSession() as db:
        for table, row in _rows(db).items():
            for write in (canonical_json, digest):
                for value in (row, [row], {"row": row}):
                    with pytest.raises(TypeError, match="not canonicalizable"):
                        write(value)


def test_no_other_code_writes_a_rows_columns():
    """to_dict is the one place a mapped row becomes a response. The uses below were reviewed and touch no restricted
    table: a name list of fact value columns, a column list of assurance snapshots, and the cache's encoder, which is
    given already serialised values."""
    app_dir = pathlib.Path(__file__).resolve().parent.parent / "app"
    writers = re.compile(r"__table__\.columns|jsonable_encoder|from_attributes|\bvars\(|\.__dict__\b")
    found = {p.relative_to(app_dir).as_posix() for p in app_dir.rglob("*.py")
             if "evidox" not in p.relative_to(app_dir).parts and writers.search(p.read_text(encoding="utf-8"))}
    assert found == {"platform.py", "engines/facts.py", "routers/assurance.py", "cache.py"}, found
