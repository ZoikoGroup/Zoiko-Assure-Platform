"""Applicability lists (T4.5): GET /applicability/determinations reads the subjects and obligation definitions its rows
name once per request instead of once per row, and GET /applicability/evaluations?view=summary lists the evaluations
without the parts of a row that grow with its rule and its inputs. Neither changes what a default response contains.

Pinned here:
  * Determinations: the list is the list the per-row reads built (a frozen copy below), byte for byte, read through the
    API on this session's database: the same rows (the organisation's current revisions), order and fields, including
    a reference that cannot be found and one to another organisation's subject, which the request's own session
    resolves exactly as the per-row db.get did (PostgreSQL: hidden by row-level security). Its statement count does
    not grow with the number of rows.
  * Evaluations: without `view`, or with view=full, the response is the full list (the code path before T4.5).
    view=summary gives the same rows in the same order under the same 200-row cut, each the full row without
    SUMMARY_LEAVES_OUT and its rule version without the source mappings. No stored fact-value hash, input bundle hash or
    evaluation key of a listed evaluation appears in it (they stay on GET /applicability/evaluations/{id}, as the
    subject history summaries leave them). The same guard (read or audit_read) and organisation; an unknown view is
    422. Its statement count grows neither with the number of rows nor with the number of rule versions they name.
  * PostgreSQL only: in organisation A's database context both lists, asked for organisation B's rows, are empty; in
    each organisation's own context they are the API's lists.
"""
from __future__ import annotations

import copy
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from conftest import H, add_principal

TAG = secrets.token_hex(3)
DEMO, DEMO_CCO = "tenant-zoiko-group", "actor-cco"
DETS, EVALS = "/api/applicability/determinations", "/api/applicability/evaluations"
NOW = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
DAY = timedelta(days=1)
STATES = ("PROPOSED", "IN_REVIEW", "ADOPTED", "REJECTED")
# What a summary row leaves out of the full row (and "source_mappings" of its rule_version).
SUMMARY_LEAVES_OUT = {"trace", "input_bundle", "input_bundle_hash", "evaluation_key", "evaluation_key_profile",
                      "regulatory_provenance"}
# Statements per request (header sign-in included), whatever the number of rows. Before T4.5 the determinations list
# read each row's subject and definition again (the session holds a row only while something refers to it): 18, 46 and
# 130 statements on SQLite at 9, 27 and 81 rows (PostgreSQL: 22, 50 and 134). The full evaluations list also traces each
# distinct rule version and reads the facts' sensitivities, which a summary does not need.
DETERMINATIONS_BUDGET = {"sqlite": 6, "postgresql": 10}
SUMMARY_BUDGET = {"sqlite": 8, "postgresql": 12}


# ------------------------------------------------------------------------------------------------------------ builders
@dataclass
class Org:
    name: str
    tenant: str
    cco: str
    auditor: str
    tsa: str
    subjects: list = field(default_factory=list)
    entities: dict = field(default_factory=dict)
    evaluations: list = field(default_factory=list)
    determinations: list = field(default_factory=list)
    closed: list = field(default_factory=list)
    special: dict = field(default_factory=dict)


def _org(name: str) -> Org:
    """An organisation of its own with a Chief Compliance Officer and an external auditor (who may read both lists) and
    a security administrator (who may not)."""
    from app.db import AdminSession
    from app.models import Tenant
    o = Org(name, f"tenant-alr-{name}-{TAG}", f"alr-cco-{name}-{TAG}", f"alr-aud-{name}-{TAG}", f"alr-tsa-{name}-{TAG}")
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name=f"ALR {name} Group", contracting_region="EU"))
        db.flush()
        for actor, roles in ((o.cco, ["CCO"]), (o.auditor, ["EXTERNAL_AUDITOR"]), (o.tsa, ["TENANT_SECURITY_ADMIN"])):
            add_principal(db, actor_id=actor, tenant_id=o.tenant, actor_type="HUMAN", display_name=actor, roles=roles)
        db.commit()
    return o


def _subjects(o: Org, n: int) -> list[str]:
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject
    made = []
    with AdminSession() as db:
        for _ in range(n):
            i = len(o.subjects)
            sid, eid = f"s-alr-{o.name}-{i}-{TAG}", f"e-alr-{o.name}-{i}-{TAG}"
            db.add(LegalEntity(entity_id=eid, tenant_id=o.tenant, legal_name=f"ALR {o.name} {i} Ltd", country="DE",
                               home_cell_id=CELL_ID, subject_id=sid))
            db.flush()
            db.add(Subject(subject_id=sid, tenant_id=o.tenant, entity_id=eid, subject_type="LEGAL_ENTITY",
                           display_name=f"ALR {o.name} subject {i}"))
            o.subjects.append(sid)
            o.entities[sid] = eid
            made.append(sid)
        db.commit()
    return made


def _seeded_evaluations() -> list[dict]:
    """The seeded Customer Zero evaluations, column by column: real rule versions, bundles and traces to copy."""
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation as E
    with AdminSession() as db:
        rows = db.execute(select(E).where(E.tenant_id == DEMO).order_by(E.record_seq, E.evaluation_id)
                          .limit(7)).scalars().all()
        out = [{c.key: copy.deepcopy(getattr(e, c.key)) for c in E.__mapper__.column_attrs} for e in rows]
    assert len(out) >= 3 and len({e["rule_version_id"] for e in out}) >= 2, "the seeded evaluations to copy"
    return out


def _missing(kind: str) -> str:
    return f"{kind}-alr-missing-{secrets.token_hex(4)}"


def _unit(o: Org, foreign_subject: str | None = None) -> None:
    """One set of rows in `o`, recorded below the API: three subjects; a copy of each seeded evaluation for them (the
    same definition, rule version, bundle and trace); evaluations naming a subject, a definition and a rule version that
    cannot be found; one current determination revision per evaluated (subject, definition), in every state, every
    other one with an earlier revision it closed; determination revisions naming a subject and a definition that cannot
    be found and, with `foreign_subject` (once per organisation), another organisation's subject.

    The evaluation naming a subject that cannot be found names a definition that cannot be found too: a content release
    re-evaluates every subject evaluated against its definition, in every organisation (routers/rules.py
    _impact_targets), and expects each one to exist, so no seeded definition may lead to it (the last test checks)."""
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination, ApplicabilityEvaluation, new_id
    from app.platform import next_record_seq
    subjects = _subjects(o, 3)
    seeded = _seeded_evaluations()
    with AdminSession() as db:
        def evaluation(src: dict, **over) -> ApplicabilityEvaluation:
            e = ApplicabilityEvaluation(**{**{k: copy.deepcopy(v) for k, v in src.items() if k != "evaluation_id"},
                                           "tenant_id": o.tenant, "evaluation_key": secrets.token_hex(32),
                                           "record_seq": next_record_seq(db), **over})
            db.add(e)
            db.flush()
            o.evaluations.append(e.evaluation_id)
            return e

        def determination(subject: str, odef: str, ev: ApplicabilityEvaluation, state: str, *,
                          needs_review: bool = False, prior: bool = False) -> str:
            lineage, earlier = new_id(), None
            if prior:
                earlier = ApplicabilityDetermination(
                    lineage_id=lineage, tenant_id=o.tenant, subject_id=subject, obligation_definition_id=odef,
                    evaluation_id=ev.evaluation_id, outcome=ev.outcome, state="PROPOSED", valid_from=NOW - 60 * DAY,
                    record_from_seq=next_record_seq(db), actor_id=o.cco)
                db.add(earlier)
            seq = next_record_seq(db)
            if earlier is not None:
                earlier.record_to_seq = seq
            rev = ApplicabilityDetermination(
                lineage_id=lineage, tenant_id=o.tenant, subject_id=subject, obligation_definition_id=odef,
                evaluation_id=ev.evaluation_id, outcome=ev.outcome, state=state,
                basis="Board minute 2026-07" if state in ("ADOPTED", "REJECTED") else None, needs_review=needs_review,
                review_reason="Facts changed since adoption" if needs_review else None, valid_from=NOW - 30 * DAY,
                record_from_seq=seq, actor_id=o.cco)
            db.add(rev)
            db.flush()
            o.determinations.append(rev.revision_id)
            if earlier is not None:
                o.closed.append(earlier.revision_id)
            return rev.revision_id

        copies = [evaluation(src, subject_id=subjects[i % 3], entity_id=o.entities[subjects[i % 3]])
                  for i, src in enumerate(seeded)]
        o.special.setdefault("evaluation_missing_subject", []).append(
            evaluation(seeded[0], subject_id=_missing("s"), entity_id=None,
                       obligation_definition_id=_missing("od")).evaluation_id)
        o.special.setdefault("evaluation_missing_definition", []).append(
            evaluation(seeded[1], subject_id=subjects[0], obligation_definition_id=_missing("od")).evaluation_id)
        o.special.setdefault("evaluation_missing_rule", []).append(
            evaluation(seeded[2], subject_id=subjects[1], rule_version_id=_missing("rv")).evaluation_id)
        latest = {(e.subject_id, e.obligation_definition_id): e for e in copies}  # one current revision per scope
        for i, ((subject, odef), ev) in enumerate(sorted(latest.items())):
            state = STATES[i % len(STATES)]
            determination(subject, odef, ev, state, needs_review=state == "ADOPTED", prior=i % 2 == 0)
        first = copies[0]
        o.special.setdefault("determination_missing_subject", []).append(
            determination(_missing("s"), first.obligation_definition_id, first, "PROPOSED"))
        o.special.setdefault("determination_missing_definition", []).append(
            determination(subjects[2], _missing("od"), first, "IN_REVIEW"))
        if foreign_subject is not None:
            o.special["determination_foreign_subject"] = [
                determination(foreign_subject, first.obligation_definition_id, first, "PROPOSED")]
        db.commit()


@dataclass
class World:
    a: Org
    b: Org


@pytest.fixture(scope="module")
def world(client):  # noqa: ARG001 (the client fixture migrates and seeds this session's database first)
    """Organisation A with one set of rows, one of them naming B's first subject; organisation B with its own set."""
    a, b = _org("a"), _org("b")
    _unit(b)
    _unit(a, foreign_subject=b.subjects[0])
    return World(a, b)


# ------------------------------------------------------------------------------------------------------------- helpers
def _ok(client, actor: str, path: str, **params):
    r = client.get(path, headers=H(actor), params=params)
    assert r.status_code == 200, (path, params, r.text)
    return r.json()


def _dialect() -> str:
    from app.db import engine
    return engine.dialect.name


@contextmanager
def _statements():
    """The SQL statements the API's own engine sends while the block runs (the request session's engine)."""
    from app.db import engine
    sent: list[str] = []

    def hook(conn, cursor, statement, *args):  # noqa: ARG001
        sent.append(statement)
    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _counted(client, actor: str, path: str, **params) -> tuple[int, list]:
    with _statements() as sent:
        rows = _ok(client, actor, path, **params)
    return len(sent), rows


def _determination_items_per_row(db, rows) -> list[dict]:
    """GET /applicability/determinations' items as the route built them before T4.5 (a db.get per reference per row),
    frozen here as the reference the batched reads must equal."""
    from app.models import ObligationDefinition, Subject
    from app.platform import to_dict
    out = []
    for r in rows:
        d = to_dict(r)
        s = db.get(Subject, r.subject_id)
        od = db.get(ObligationDefinition, r.obligation_definition_id)
        d["subject"] = s.display_name if s else None
        d["obligation_definition"] = od.key if od else None
        d["obligation_title"] = od.title if od else None
        d["coverage_mode"] = od.coverage_mode if od else None
        d["missing_references"] = [k for k, v in (("subject_id", s), ("obligation_definition_id", od)) if v is None]
        out.append(d)
    return out


def _summary_of(full: dict) -> dict:
    """A full evaluation row as the summary view gives it."""
    d = {k: v for k, v in full.items() if k not in SUMMARY_LEAVES_OUT}
    d["rule_version"] = {k: v for k, v in full["rule_version"].items() if k != "source_mappings"}
    return d


def _actor(world: World, who: str) -> str:
    return {"demo": DEMO_CCO, "a_cco": world.a.cco, "a_auditor": world.a.auditor, "b_cco": world.b.cco}[who]


# ------------------------------------------------------------------------------------------------- determinations
@pytest.mark.parametrize("who", ["demo", "a_cco", "a_auditor", "b_cco"])
def test_the_determinations_list_is_the_per_row_list_byte_for_byte(client, world, monkeypatch, who):
    from app.routers import applicability
    actor = _actor(world, who)
    got = client.get(DETS, headers=H(actor))
    with monkeypatch.context() as m:
        m.setattr(applicability, "_determination_items", _determination_items_per_row)
        reference = client.get(DETS, headers=H(actor))
    assert got.status_code == reference.status_code == 200, got.text
    assert got.json(), "the list has rows"
    assert got.content == reference.content


def test_the_determinations_list_holds_the_organisations_current_revisions_in_record_order(client, world):
    from app.db import AdminSession
    from app.models import ApplicabilityDetermination as D
    a, b = world.a, world.b
    with AdminSession() as db:
        expected = db.execute(select(D.revision_id).where(D.tenant_id == a.tenant, D.record_to_seq.is_(None))
                              .order_by(D.record_from_seq, D.revision_id)).scalars().all()
    rows = _ok(client, a.cco, DETS)
    assert [d["revision_id"] for d in rows] == expected == a.determinations
    assert a.closed and not set(expected) & set(a.closed)                   # closed revisions are not listed
    assert not {d["revision_id"] for d in rows} & set(b.determinations)     # nor another organisation's
    assert {d["state"] for d in rows} == set(STATES)


def test_a_reference_that_cannot_be_found_is_named_on_its_row(client, world):
    from app.db import AdminSession
    from app.models import ObligationDefinition, Subject
    a, b = world.a, world.b
    rows = {d["revision_id"]: d for d in _ok(client, a.cco, DETS)}
    [no_subject] = a.special["determination_missing_subject"]
    [no_definition] = a.special["determination_missing_definition"]
    [foreign] = a.special["determination_foreign_subject"]
    with AdminSession() as db:
        od = db.get(ObligationDefinition, rows[no_subject]["obligation_definition_id"])
        own = db.get(Subject, rows[no_definition]["subject_id"])
        expected = {"obligation_definition": od.key, "obligation_title": od.title, "coverage_mode": od.coverage_mode}
    assert {k: rows[no_subject][k] for k in expected} == expected
    assert (rows[no_subject]["subject"], rows[no_subject]["missing_references"]) == (None, ["subject_id"])
    assert rows[no_definition]["subject"] == own.display_name
    assert {k: rows[no_definition][k] for k in ("obligation_definition", "obligation_title", "coverage_mode")} == \
        dict.fromkeys(("obligation_definition", "obligation_title", "coverage_mode"))
    assert rows[no_definition]["missing_references"] == ["obligation_definition_id"]
    for d in rows.values():
        if d["revision_id"] not in (no_subject, no_definition, foreign):
            assert d["missing_references"] == [] and d["subject"] and d["obligation_definition"], d
    assert rows[foreign]["subject_id"] == b.subjects[0]
    if _dialect() == "postgresql":
        # Row-level security hides organisation B's subject from A's request, for the batched read as it did for the
        # per-row db.get (byte-for-byte test above): named as not found, never B's name. (SQLite has no row-level
        # security; it is a development and test database only.)
        assert (rows[foreign]["subject"], rows[foreign]["missing_references"]) == (None, ["subject_id"])


def test_the_determinations_list_reads_a_fixed_number_of_statements(client):
    o = _org("dc")
    _unit(o)
    one, rows_one = _counted(client, o.cco, DETS)
    _unit(o)
    _unit(o)
    three, rows_three = _counted(client, o.cco, DETS)
    assert len(rows_three) == 3 * len(rows_one) >= 24
    assert one == three <= DETERMINATIONS_BUDGET[_dialect()], (one, three)


# ---------------------------------------------------------------------------------------------- evaluation summary
@pytest.mark.parametrize("who,filtered", [("demo", False), ("a_cco", False), ("a_auditor", False), ("a_cco", True),
                                          ("b_cco", False)])
def test_a_summary_row_is_the_full_row_without_its_rule_and_bundle_detail(client, world, who, filtered):
    actor = _actor(world, who)
    params = {"subject_id": (world.b if who == "b_cco" else world.a).subjects[0]} if filtered else {}
    full = _ok(client, actor, EVALS, **params)
    summary = _ok(client, actor, EVALS, view="summary", **params)
    assert full and summary == [_summary_of(r) for r in full]
    for r in summary:
        assert not set(r) & SUMMARY_LEAVES_OUT and "source_mappings" not in r["rule_version"], r
    if filtered:
        assert {r["subject_id"] for r in summary} == {params["subject_id"]}


def test_the_summary_covers_unfound_references_and_current_determinations(client, world):
    a = world.a
    rows = {r["evaluation_id"]: r for r in _ok(client, a.cco, EVALS, view="summary")}
    assert set(rows) == set(a.evaluations)
    [no_subject] = a.special["evaluation_missing_subject"]
    [no_definition] = a.special["evaluation_missing_definition"]
    [no_rule] = a.special["evaluation_missing_rule"]
    assert rows[no_subject]["subject"]["missing"] is True and rows[no_subject]["subject"]["display_name"] is None
    assert rows[no_definition]["obligation_definition"]["missing"] is True
    assert rows[no_rule]["rule_version"] == {"rule_version_id": rows[no_rule]["rule_version_id"], "missing": True}
    decided = [r for r in rows.values() if r["current_determination"]]
    assert {r["current_determination"]["revision_id"] for r in decided} <= set(a.determinations)
    assert {r["current_determination"]["state"] for r in decided} == set(STATES)


def test_without_a_view_the_list_is_the_full_list(client, world):
    for actor in (DEMO_CCO, world.a.cco):
        default = client.get(EVALS, headers=H(actor))
        full = client.get(EVALS, headers=H(actor), params={"view": "full"})
        assert default.status_code == full.status_code == 200
        assert default.content == full.content
        rows = default.json()
        assert rows and all(SUMMARY_LEAVES_OUT <= set(r) for r in rows)
        assert any("source_mappings" in r["rule_version"] for r in rows)


def test_a_summary_carries_no_fact_value_hash_bundle_hash_or_evaluation_key(client, world):
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation
    for actor in (DEMO_CCO, world.a.cco):
        r = client.get(EVALS, headers=H(actor), params={"view": "summary"})
        assert r.status_code == 200
        with AdminSession() as db:
            stored = [db.get(ApplicabilityEvaluation, x["evaluation_id"]) for x in r.json()]
            withheld = {h for e in stored for h in (e.input_bundle_hash, e.evaluation_key,
                                                     *(fi.get("typed_value_hash") for fi in
                                                       (e.input_bundle or {}).get("fact_inputs") or []
                                                       if isinstance(fi, dict)))} - {None}
        assert len(withheld) > len(stored)  # the bundle hashes, the keys and fact-value hashes
        assert not [h for h in withheld if h in r.text]


def test_the_summary_keeps_the_lists_guard_organisation_and_filter(client, world):
    a, b = world.a, world.b
    for params in ({}, {"view": "summary"}, {"view": "full"}):
        assert client.get(EVALS, headers=H(a.tsa), params=params).status_code == 403  # no read or audit_read
    assert client.get(EVALS, headers=H(a.cco), params={"view": "brief"}).status_code == 422
    b_summary = [r["evaluation_id"] for r in _ok(client, b.cco, EVALS, view="summary")]
    assert b_summary == [r["evaluation_id"] for r in _ok(client, b.cco, EVALS)]
    assert set(b_summary) == set(b.evaluations) and not set(b_summary) & set(a.evaluations)
    assert _ok(client, a.cco, EVALS, view="summary", subject_id=b.subjects[0]) == []  # B's subject, from A


def test_the_summary_is_cut_at_the_same_200_rows(client):
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation as E
    from app.platform import next_record_seq
    o = _org("cap")
    [subject] = _subjects(o, 1)
    seeded = _seeded_evaluations()
    with AdminSession() as db:
        for i in range(201):
            src = seeded[i % len(seeded)]
            db.add(E(**{**{k: copy.deepcopy(v) for k, v in src.items() if k != "evaluation_id"}, "tenant_id": o.tenant,
                        "subject_id": subject, "entity_id": o.entities[subject],
                        "evaluation_key": secrets.token_hex(32), "record_seq": next_record_seq(db)}))
        db.commit()
        newest = db.execute(select(E.evaluation_id).where(E.tenant_id == o.tenant)
                            .order_by(E.record_seq.desc(), E.evaluation_id).limit(200)).scalars().all()
    full = [r["evaluation_id"] for r in _ok(client, o.cco, EVALS)]
    summary = [r["evaluation_id"] for r in _ok(client, o.cco, EVALS, view="summary")]
    assert summary == full == newest and len(summary) == 200


def test_the_summary_reads_a_fixed_number_of_statements(client):
    o = _org("sc")
    _unit(o)
    one, rows_one = _counted(client, o.cco, EVALS, view="summary")
    filtered, rows_filtered = _counted(client, o.cco, EVALS, view="summary", subject_id=o.subjects[0])
    _unit(o)
    _unit(o)
    three, rows_three = _counted(client, o.cco, EVALS, view="summary")
    assert len(rows_three) == 3 * len(rows_one) > len(rows_filtered) >= 1
    rule_versions = {r["rule_version_id"] for r in rows_one}
    assert len(rule_versions) > len({r["rule_version_id"] for r in rows_filtered}) or len(rule_versions) >= 2
    assert one == filtered == three <= SUMMARY_BUDGET[_dialect()], (one, filtered, three)
    full, _ = _counted(client, o.cco, EVALS)
    assert full > three  # the full list also traces each rule version and reads the fact sensitivities


# ---------------------------------------------------------------------------------------- PostgreSQL row-level security
@pytest.fixture(scope="module")
def pg(client):  # noqa: ARG001
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def _below_the_api(context: Org, asked: Org, route, **params):
    """`route` run as the API runs it (a session from the API's session factory, the database context the API signs
    for `context`'s Chief Compliance Officer), except that the list's organisation is `asked`'s: every query then
    explicitly asks for that organisation's rows. Encoded as the API encodes its response."""
    from fastapi.encoders import jsonable_encoder
    from app.db import SessionLocal, set_principal
    from app.models import Actor
    from app.security import Ctx
    with SessionLocal() as db:
        set_principal(db, context.tenant, context.cco)
        ctx = Ctx(db=db, actor=Actor(actor_id=context.cco, tenant_id=asked.tenant, actor_type="HUMAN"))
        return jsonable_encoder(route(**params, ctx=ctx))


def test_row_level_security_keeps_both_lists_to_the_organisation_in_the_database_context(client, world, pg):
    from app.routers import applicability as appl_routes
    a, b = world.a, world.b
    dets = appl_routes.determinations

    def evals(view):
        return lambda ctx: appl_routes.list_evaluations(subject_id=None, view=view, ctx=ctx)
    lists = {"determinations": (dets, {}), "summary": (evals("summary"), {"view": "summary"}),
             "full": (evals("full"), {})}
    for name, (route, params) in lists.items():
        path = DETS if name == "determinations" else EVALS
        for org in (a, b):  # each organisation's own context: the API's list
            assert _below_the_api(org, org, route) == _ok(client, org.cco, path, **params), (name, org.name)
        assert _below_the_api(a, b, route) == [], name  # A's context asking for B's rows: none
        assert _below_the_api(b, a, route) == [], name


# ------------------------------------------------------------------------------------------------- suite hygiene
def test_no_row_recorded_here_leaves_a_content_release_without_its_subject(client, world):  # noqa: ARG001
    """The rows this module records below the API stay in the session's database for the modules after it. A content
    release re-evaluates every subject evaluated against its definition, in every organisation (routers/rules.py
    _impact_targets), and expects each one to exist: so no evaluation recorded here names an existing definition and a
    subject that cannot be found. Runs last, after every organisation of this module is made."""
    from app.db import AdminSession
    from app.models import ApplicabilityEvaluation as E
    from app.models import ObligationDefinition, Subject
    with AdminSession() as db:
        pairs = set(db.execute(select(E.subject_id, E.obligation_definition_id)
                               .where(E.tenant_id.like(f"tenant-alr-%-{TAG}"))).all())
        unreachable = [(s, od) for s, od in sorted(pairs)
                       if db.get(ObligationDefinition, od) is not None and db.get(Subject, s) is None]
    assert len(pairs) > 20 and unreachable == []
