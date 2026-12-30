"""Connector run reads (T4.7): GET /connectors finds each installation's newest source run and its newest IPE-verified
run with one bounded query each. The verified one is selected through ipe_engine.bound_overall_result (bound_evaluation
as a correlated subquery) instead of reading every run of the installation twice and its bound evaluation run by run.
Nothing the list answers changes.

Pinned here:
  * Statements: the list reads a fixed number of statements whatever an installation's run history. Per installation,
    two statements read runs, each ending in a LIMIT, and no statement reads an IPE evaluation on its own. Before T4.7 an
    installation without an IPE-verified run cost one statement for every run it ever had (SQLite: 21, 48 and 218
    statements at 3, 30 and 200 runs; PostgreSQL: 25, 52 and 222), and its two run reads were the same statement.
  * Answers: each installation's last_source_run and last_ipe_verified_run are what the per-run derivation (the code
    before T4.7, frozen below) answers: runs with no evaluation, a failed or inconclusive one, a verified run behind newer
    failed ones, a later verified re-evaluation that is not the bound one, a verified evaluation under another policy,
    two evaluations recorded at the same instant (the bound one is the first by ID), a verified run re-evaluated as
    failed later, many runs none of them verified, and an installation without runs. The whole list equals the frozen
    code's list, for these installations and for the demo organisation's.
  * Organisations: a run recorded under another organisation is never shown for an installation, even when it names the
    installation: runs are read for the request's organisation only. Row-level security already ensures this on
    PostgreSQL; the explicit condition makes SQLite answer the same. Another organisation's installations are not listed.
  * PostgreSQL only: in A's database context the bound evaluation inside the query is A's own. An evaluation of another
    organisation that names A's run (an owner session would take it as the run's bound evaluation) does not make the run
    verified. In A's context, a request naming B's organisation lists none of B's installations.
"""
from __future__ import annotations

import json
import re
import secrets
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from conftest import H, add_principal

TAG = secrets.token_hex(3)
T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)  # run k starts k minutes after this; every installation last ran here
MINUTE = timedelta(minutes=1)
# Statements per request, header sign-in included, for an organisation with one installation, whatever its run history.
# The newest successful run (freshness, ZA-IPE-001 §17) is one bounded statement of its own.
BUDGET = {"sqlite": 19, "postgresql": 23}
OWN, OTHER = "own", "another-policy"  # the run's own IPEPolicyVersion; a policy the run was not executed with
V, F, INC = "IPE_VERIFIED", "IPE_FAILED", "IPE_INCONCLUSIVE"
DAY = 86400
# Each installation's runs, oldest first; each run's evaluations as (policy, overall result, seconds after the run
# started, ID suffix or None). Two evaluations of one run at the same instant are ordered by ID: suffix "a" sorts first.
SCENARIOS = {
    "never_run": [],
    "unevaluated": [[(OWN, V, 30, None)], []],
    "failed_ahead": [[(OWN, V, 30, None)], [(OWN, F, 30, None)], [(OWN, INC, 30, None)]],
    "reevaluated": [[(OWN, V, 30, None)], [(OWN, F, 30, None), (OWN, V, DAY, None)]],
    "other_policy": [[(OWN, V, 30, None)], [(OTHER, V, 10, None), (OWN, F, 30, None)], [(OTHER, V, 30, None)]],
    "same_instant": [[(OWN, V, 30, "a"), (OWN, F, 30, "b")], [(OWN, F, 30, "a"), (OWN, V, 30, "b")]],
    "verified_then_failed": [[(OWN, V, 30, None), (OWN, F, DAY, None)]],
    "none_verified": [[(OWN, F, 30, None)] for _ in range(12)],
}
# The run each installation shows: (newest, newest IPE-verified), as indexes into its runs; None for no run.
EXPECTED = {"never_run": (None, None), "unevaluated": (1, 0), "failed_ahead": (2, 0), "reevaluated": (1, 0),
            "other_policy": (2, 0), "same_instant": (1, 0), "verified_then_failed": (0, 0), "none_verified": (11, None)}


# ------------------------------------------------------------------------------------------------------------ builders
@dataclass
class Org:
    name: str
    tenant: str
    entity: str
    cco: str
    installations: dict = field(default_factory=dict)  # name -> installation ID
    runs: dict = field(default_factory=dict)  # (installation name, k) -> source run ID


DEMO = Org("demo", "tenant-zoiko-group", "entity-eu", "actor-cco")


def _org(name: str) -> Org:
    """An organisation of its own: a legal entity and its subject, and a Chief Compliance Officer."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    o = Org(name, f"tenant-crr-{name}-{TAG}", f"e-crr-{name}-{TAG}", f"crr-cco-{name}-{TAG}")
    subject = f"s-crr-{name}-{TAG}"
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name=f"CRR {name} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=o.entity, tenant_id=o.tenant, legal_name=f"CRR {name} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=subject))
        db.flush()
        db.add(Subject(subject_id=subject, tenant_id=o.tenant, entity_id=o.entity, subject_type="LEGAL_ENTITY",
                       display_name=f"CRR {name} AG"))
        add_principal(db, actor_id=o.cco, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.cco, roles=["CCO"])
        db.commit()
    return o


def _installation(o: Org, name: str) -> str:
    """A Microsoft Entra ID installation of the organisation, last run at T0 on a weekly schedule."""
    from app.db import AdminSession
    from app.models import ConnectorDefinition, ConnectorInstallation
    with AdminSession() as db:
        entra = db.execute(select(ConnectorDefinition).where(ConnectorDefinition.key == "entra-id")).scalar_one()
        inst = ConnectorInstallation(tenant_id=o.tenant, entity_id=o.entity, connector_id=entra.connector_id,
                                     granted_scopes=["User.Read.All"], credential_ref=f"vault://crr/{o.name}/{name}",
                                     schedule_days=7, last_run_at=T0)
        db.add(inst)
        db.commit()
        o.installations[name] = inst.installation_id
    return o.installations[name]


def _run(o: Org, name: str, k: int, evaluations=(), *, recorded_by: Org | None = None) -> str:
    """Run k of the installation `name` (a copy of a seeded run's row, started k minutes after T0) with `evaluations`
    (see SCENARIOS). `recorded_by` records the run and its evaluations under another organisation (malformed rows)."""
    from app.db import AdminSession
    from app.models import IPEEvaluation, SourceRun, new_id
    from app.platform import next_record_seq
    owner = recorded_by or o
    start = T0 + k * MINUTE
    with AdminSession() as db:
        seed = db.execute(select(SourceRun).order_by(SourceRun.record_seq, SourceRun.source_run_id)).scalars().first()
        row = {a.key: getattr(seed, a.key) for a in SourceRun.__mapper__.column_attrs}
        row.update(source_run_id=new_id(), tenant_id=owner.tenant, entity_id=owner.entity,
                   installation_id=o.installations[name], evidence_ids=[], record_seq=next_record_seq(db),
                   started_at=start, completed_at=start + timedelta(seconds=20))
        db.add(SourceRun(**row))
        for policy, result, after, suffix in evaluations:
            ident = {"ipe_evaluation_id": f"crr{TAG}-{name[:6]}{k}-{suffix}"} if suffix else {}
            db.add(IPEEvaluation(**ident, tenant_id=owner.tenant, source_run_id=row["source_run_id"],
                                 ipe_policy_version_id=row["ipe_policy_version_id"] if policy == OWN else policy,
                                 mapping_contract_version_id=row["mapping_contract_version_id"],
                                 completeness_result="PASS" if result == V else "FAIL", accuracy_result="PASS",
                                 overall_result=result, checks=[], reason_codes=[], engine_version="probe",
                                 created_at=start + timedelta(seconds=after)))
        db.commit()
    o.runs[(name, k)] = row["source_run_id"]
    return row["source_run_id"]


@pytest.fixture(scope="module")
def orgs(client):  # noqa: ARG001
    built = {n: _org(n) for n in ("main", "few", "many", "xa", "xb")}
    main = built["main"]
    for name, runs in SCENARIOS.items():
        _installation(main, name)
        for k, evaluations in enumerate(runs):
            _run(main, name, k, evaluations)
    for n, count in (("few", 2), ("many", 40)):
        _installation(built[n], "only")
        for k in range(count):
            _run(built[n], "only", k, [(OWN, F, 30, None)])
    xa, xb = built["xa"], built["xb"]
    _installation(xa, "shared")
    _run(xa, "shared", 0, [(OWN, V, 30, None)])
    _installation(xb, "own")
    _run(xb, "own", 0, [(OWN, F, 30, None)])
    # B's run (and B's verified evaluation of it) naming A's installation, newer than A's own run
    _run(xa, "shared", 5, [(OWN, V, 30, None)], recorded_by=xb)
    return built


# ------------------------------------------------------------------------------------------------------------- helpers
@contextmanager
def _statements():
    """The statements (with their parameters) the API's own engine sends while the block runs."""
    from app.db import engine
    sent: list[tuple[str, str]] = []

    def hook(conn, cursor, statement, parameters, *args):  # noqa: ARG001
        sent.append((statement, repr(parameters)))
    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _wire(value):
    """A value as GET /connectors writes it in its JSON response (FastAPI's encoder: the route returns plain values and
    next_expected_run as a datetime), read back."""
    from fastapi.encoders import jsonable_encoder
    return json.loads(json.dumps(jsonable_encoder(value)))


@contextmanager
def _api_session(context: Org, asked: Org | None = None):
    """A session as the API opens it (its session factory; the database context it signs for `context`'s Chief
    Compliance Officer) and the request context for `asked`'s organisation (`context`'s if not given)."""
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, context.tenant, context.cco)
        yield Ctx(db=db, actor=Actor(actor_id=context.cco, tenant_id=(asked or context).tenant, actor_type="HUMAN"))


def _listed(client, o: Org) -> list:
    r = client.get("/api/connectors", headers=H(o.cco))
    assert r.status_code == 200, r.text
    return r.json()


def _installations(body: list) -> dict:
    return {i["installation_id"]: i for c in body for i in c.get("installations", [])}


def _shown(item: dict) -> tuple:
    return tuple((item[k] or {}).get("source_run_id") for k in ("last_source_run", "last_ipe_verified_run"))


# ---------------------------------------------------------------------------- the derivation before T4.7, frozen here
def _connectors_before(ctx) -> list:
    """GET /connectors as it was before T4.7 (each installation's runs read again for every question, then the bound
    evaluation of one run after another until an IPE-verified one), with freshness from the last successful run, here as the reference the bounded reads must equal."""
    from app.engines import ipe as ipe_engine
    from app.models import (ConnectorDefinition, ConnectorInstallation, ExtractionContractVersion,
                            MappingContractVersion, SourceRun)
    from app.platform import ensure_utc, to_dict
    out = []
    for c in ctx.db.execute(select(ConnectorDefinition)).scalars():
        d = to_dict(c)
        d["extraction_contracts"] = [to_dict(x) for x in ctx.db.execute(select(ExtractionContractVersion).where(
            ExtractionContractVersion.connector_id == c.connector_id)).scalars()]
        d["mapping_contracts"] = [to_dict(x) for x in ctx.db.execute(select(MappingContractVersion).where(
            MappingContractVersion.connector_id == c.connector_id)).scalars()]
        if ctx.actor.tenant_id:
            d["installations"] = []
            for i in ctx.db.execute(select(ConnectorInstallation).where(ConnectorInstallation.tenant_id == ctx.tenant,
                                                                        ConnectorInstallation.connector_id == c.connector_id)).scalars():
                x = to_dict(i)
                last = ctx.db.execute(select(SourceRun).where(SourceRun.installation_id == i.installation_id)
                                      .order_by(SourceRun.started_at.desc())).scalars().first()
                lastv = None
                for r in ctx.db.execute(select(SourceRun).where(SourceRun.installation_id == i.installation_id)
                                        .order_by(SourceRun.started_at.desc())).scalars():
                    ie = ipe_engine.bound_evaluation(ctx.db, r)
                    if ie and ie.overall_result == "IPE_VERIFIED":
                        lastv = r
                        break
                ok = next((r for r in ctx.db.execute(select(SourceRun).where(SourceRun.installation_id == i.installation_id)
                                                     .order_by(SourceRun.started_at.desc())).scalars()
                           if r.run_outcome == "SUCCESS"), None)
                due = ensure_utc(ok.completed_at) + timedelta(days=i.schedule_days) if ok else None
                x["last_run_at"] = ok.completed_at if ok else None
                x["last_successful_run"] = to_dict(ok) if ok else None
                x["last_source_run"] = to_dict(last) if last else None
                x["last_ipe_verified_run"] = to_dict(lastv) if lastv else None
                x["freshness"] = "NEVER_RUN" if last is None else "CURRENT" if due and due >= datetime.now(timezone.utc) else "STALE"
                x["next_expected_run"] = due
                missing = set()
                for ext in d["extraction_contracts"]:
                    missing |= set(ext["required_scopes"]) - set(i.granted_scopes)
                x["scope_shortfall"] = sorted(missing)
                d["installations"].append(x)
        out.append(d)
    return out


# --------------------------------------------------------------------------------------------------------------- tests
def test_the_list_reads_a_fixed_number_of_statements_whatever_the_run_history(client, orgs):
    from app.db import IS_POSTGRES
    counts = {}
    for name, count in (("few", 2), ("many", 40)):
        o = orgs[name]
        with _statements() as sent:
            body = _listed(client, o)
        counts[name] = len(sent)
        assert not [s for (s, _p), n in Counter(sent).items() if n > 1], "no statement is sent twice"
        runs = [s for s, _p in sent if "FROM evidence_source_run" in s]
        assert len(runs) == 3 and all(  # the newest, the newest successful, the newest IPE-verified
            re.search(r"LIMIT \S+(\s+OFFSET \S+)?\s*$", s) for s in runs), runs
        assert not [s for s, _p in sent if s.lstrip().startswith("SELECT evidence_ipe_evaluation")]
        [item] = _installations(body).values()
        assert _shown(item) == (o.runs[("only", count - 1)], None)
    assert counts["few"] == counts["many"] <= BUDGET["postgresql" if IS_POSTGRES else "sqlite"], counts


def test_each_installation_shows_its_newest_run_and_its_newest_ipe_verified_run(client, orgs):
    o = orgs["main"]
    listed = _installations(_listed(client, o))
    assert set(listed) == set(o.installations.values())
    for name, (newest, verified) in EXPECTED.items():
        want = tuple(None if k is None else o.runs[(name, k)] for k in (newest, verified))
        assert _shown(listed[o.installations[name]]) == want, name


def test_the_list_equals_the_per_run_derivation(client, orgs):
    for o in (orgs["main"], orgs["many"], DEMO):
        api = _listed(client, o)
        with _api_session(o) as ctx:
            assert _wire(_connectors_before(ctx)) == api, o.name
    assert any(i["last_ipe_verified_run"] for i in _installations(_listed(client, DEMO)).values())


def test_another_organisations_runs_and_installations_are_not_shown(client, orgs):
    xa, xb = orgs["xa"], orgs["xb"]
    mine = _installations(_listed(client, xa))
    assert set(mine) == {xa.installations["shared"]}
    # B's run names A's installation, is newer and verified by B's evaluation: A's installation still shows its own
    assert _shown(mine[xa.installations["shared"]]) == (xa.runs[("shared", 0)], xa.runs[("shared", 0)])
    theirs = _installations(_listed(client, xb))
    assert set(theirs) == {xb.installations["own"]}
    assert _shown(theirs[xb.installations["own"]]) == (xb.runs[("own", 0)], None)


@pytest.fixture
def pg(client):  # noqa: ARG001
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def test_row_level_security_keeps_the_bound_evaluation_to_the_organisation(client, orgs, pg):  # noqa: ARG001
    from app.db import AdminSession
    from app.engines import ipe as ipe_engine
    from app.models import IPEEvaluation, SourceRun
    from app.routers import integration
    a, b = _org("pa"), orgs["xb"]
    _installation(a, "s")
    _run(a, "s", 0, [(OWN, V, 30, None)])
    newest = _run(a, "s", 1, [(OWN, INC, 30, None)])
    with AdminSession() as db:  # B's verified evaluation naming A's newest run, recorded before A's own evaluation
        run = db.get(SourceRun, newest)
        db.add(IPEEvaluation(tenant_id=b.tenant, source_run_id=newest, ipe_policy_version_id=run.ipe_policy_version_id,
                             mapping_contract_version_id=run.mapping_contract_version_id, completeness_result="PASS",
                             accuracy_result="PASS", overall_result=V, checks=[], reason_codes=[], engine_version="probe",
                             created_at=T0 + MINUTE + timedelta(seconds=1)))
        db.commit()
    newest_verified = (select(SourceRun.source_run_id)
                       .where(SourceRun.installation_id == a.installations["s"], ipe_engine.bound_overall_result() == V)
                       .order_by(SourceRun.started_at.desc()).limit(1))
    with AdminSession() as db:  # an owner session takes B's evaluation as the run's bound one
        assert db.execute(newest_verified).scalar_one() == newest
    with _api_session(a) as ctx:  # A's database context reads A's own evaluations only
        assert ctx.db.execute(newest_verified).scalar_one() == a.runs[("s", 0)]
    [item] = _installations(_listed(client, a)).values()
    assert _shown(item) == (newest, a.runs[("s", 0)])
    with _api_session(a, asked=b) as ctx:  # A's database context, a request naming B's organisation
        listed = integration.connectors(ctx)
        assert listed and all(c["installations"] == [] for c in listed)
