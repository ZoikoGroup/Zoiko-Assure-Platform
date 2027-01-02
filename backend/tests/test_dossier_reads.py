"""Dossier reads (T4.6): GET /obligations/{lineage} reads each record it needs once per request, and the constituent
control issues of all its issues come from one read per kind of record instead of reads per issue and per failing leaf
(governance.constituent_control_issues_for). Nothing the dossier answers changes.

Pinned here:
  * Statements: a current and a historical dossier read a fixed number of statements, whatever the number of failure
    episodes (snapshots, obligation issues and the control issues behind them). Before T4.6 each episode added 11
    statements to a current read and 14 to a historical one (SQLite: 62, 84 and 150 at 1, 3 and 9 episodes; 40 now), and
    expression versions, control definitions, the selector scope, revisions, the adopted evaluation and its rule
    version, the content release and the requirement versions and sources of a definition-derived trace were each read
    twice. The one exact duplicate left is the provisions read of a definition-derived trace (catalog._derive), which
    the provisions section repeats (catalog.definition_provisions).
  * Sections: the issues equal what the per-issue derivation lists (the code before T4.6, frozen below), the decision
    history equals the history read without the dossier's revisions, and the controls equal each key resolved on its
    own (engines/assurance._resolve_impl without the dossier's definitions and scope), current and as of a cutoff.
  * Traces: for each issue, governance.constituent_control_issues_for answers what the per-issue derivation answers
    (frozen copy), for every problem it reports (a source snapshot that cannot be found or is another organisation's,
    no record sequence, an evaluation that is missing, another organisation's or of another state or implementation, an
    implementation outside the snapshot's entity, no active control issue, two), at each snapshot's record sequence, as
    of later cutoffs, with and without snapshots the caller has read, in the same order. The issue lookup itself (a
    dedupe key containing the lineage, which also lists issues with an older key format) is not changed.
  * PostgreSQL only: in organisation A's database context neither B's dossier nor the records behind B's traces can be
    read, even when the request names B's organisation and hands over B's snapshots; in each organisation's own context
    the issues and their traces are the API's.
"""
from __future__ import annotations

import copy
import json
import secrets
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from conftest import H, add_principal, attest_pins

TAG = secrets.token_hex(3)
KEYS = ("C_ACCESS_REVIEW", "C_ICT_RISK_FRAMEWORK", "C_MFA_PHISHING_RESISTANT")  # DORA_ICT_RISK_FRAMEWORK's controls
BASE = datetime(2025, 3, 1, tzinfo=timezone.utc)  # after the seeded DORA rule took effect (2025-01-17)
NOW = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)  # the request instant (controls are resolved for the day before)
# Statements per dossier request, header sign-in included: (current, as of a cutoff), whatever the number of episodes.
# The current dossier reads its current assurance too (engines/current_assurance.py): one statement more.
# One of them is the check of what a customer may read of the provisions shown (FR-REG-005, app/engines/source_rights.py).
BUDGET = {"sqlite": (42, 46), "postgresql": (46, 50)}
PROVISIONS = "FROM catalog_provision"  # the one duplicate left (a definition-derived trace and the provisions section)


# ------------------------------------------------------------------------------------------------------------ builders
@dataclass
class Org:
    name: str
    tenant: str
    entity: str
    subject: str
    cco: str
    owner: str
    lineage: str = ""
    tests: dict = field(default_factory=dict)
    opened: list = field(default_factory=list)  # the record watermark after each episode's snapshot (its issues open)
    marks: list = field(default_factory=list)   # the record watermark after each episode (its issues cancelled)


def _org(name: str) -> Org:
    """An organisation of its own: a legal entity and its subject, a Chief Compliance Officer and a control owner."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    o = Org(name, f"tenant-dsr-{name}-{TAG}", f"e-dsr-{name}-{TAG}", f"s-dsr-{name}-{TAG}", f"dsr-cco-{name}-{TAG}",
            f"dsr-own-{name}-{TAG}")
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name=f"DSR {name} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=o.entity, tenant_id=o.tenant, legal_name=f"DSR {name} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=o.subject))
        db.flush()
        db.add(Subject(subject_id=o.subject, tenant_id=o.tenant, entity_id=o.entity, subject_type="LEGAL_ENTITY",
                       display_name=f"DSR {name} AG"))
        add_principal(db, actor_id=o.cco, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.cco, roles=["CCO"])
        add_principal(db, actor_id=o.owner, tenant_id=o.tenant, actor_type="HUMAN", display_name=o.owner,
                      roles=["CONTROL_OWNER"])
        db.commit()
    return o


def _posted(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def _adopt(client, o: Org) -> None:
    """The seeded DORA_ICT_RISK_FRAMEWORK, through the API: the subject's facts, an evaluation (APPLIES) and its
    adoption, which creates the obligation and its first expression version. No catalogue content is published."""
    from app.db import AdminSession
    from app.models import ObligationDefinition, ObligationInstance
    for key, value in (("entity.established_in_eu", True), ("entity.financial_entity_type", "PAYMENT_INSTITUTION"),
                       ("entity.microenterprise", False)):
        _posted(client.post(f"/api/subjects/{o.subject}/facts", headers=H(o.cco),
                            json={"fact_key": key, "value": value, "valid_from": "2024-01-01T00:00:00Z"}))
    with AdminSession() as db:
        odef = db.execute(select(ObligationDefinition).where(
            ObligationDefinition.key == "DORA_ICT_RISK_FRAMEWORK")).scalar_one().obligation_definition_id
    ev = _posted(client.post("/api/applicability/evaluations", headers=H(o.cco), json={
        "subject_id": o.subject, "obligation_definition_id": odef, "effective_at": "2025-02-01T00:00:00Z"}))
    assert ev["outcome"] == "APPLIES"
    det = ev["current_determination"]["lineage_id"]
    _posted(client.post(f"/api/applicability/determinations/{det}/attest", headers=H(o.cco), json={
        "decision": "ADOPT", "authority_basis": "Board minute DSR", **attest_pins(client, H(o.cco), det)}))
    with AdminSession() as db:
        [obligation] = db.execute(select(ObligationInstance).where(
            ObligationInstance.tenant_id == o.tenant, ObligationInstance.record_to_seq.is_(None))).scalars().all()
        o.lineage = obligation.lineage_id


def _controls(client, o: Org) -> None:
    from app.db import AdminSession
    from app.models import ControlTestPolicy, TestDefinition
    for key in KEYS:
        ci = _posted(client.post("/api/controls", headers=H(o.owner), json={
            "control_key": key, "subject_id": o.subject, "method": "probe", "valid_from": "2024-01-01T00:00:00Z",
            "automation_requirement": "NONE", "tests": [{"name": "probe", "source_class": "MANUAL"}]}))
        with AdminSession() as db:
            policy = db.execute(select(ControlTestPolicy).where(
                ControlTestPolicy.control_implementation_id == ci["control_implementation_id"])).scalar_one()
            o.tests[key] = db.execute(select(TestDefinition).where(
                TestDefinition.policy_version_id == policy.policy_version_id)).scalar_one().test_definition_id


def _seq() -> int:
    from app.db import AdminSession
    from app.platform import current_watermark
    with AdminSession() as db:
        return current_watermark(db)["record_seq"]


def _episode(client, o: Org, m: int) -> None:
    """One failure episode: a FAIL result for each control in a period of its own, a snapshot of that period (FAILING:
    the obligation issue and one control issue per control), then both kinds cancelled, so the next episode raises new
    ones for the same conditions."""
    from app.db import AdminSession
    from app.models import Issue
    start, end = BASE + timedelta(days=30 * m), BASE + timedelta(days=30 * m + 30)
    for td in o.tests.values():
        _posted(client.post("/api/test-runs", headers=H(o.owner), json={
            "test_definition_id": td, "occurred_at": start.isoformat(), "window_from": start.isoformat(),
            "window_to": end.isoformat(), "result": "FAIL", "source_system": "probe", "evidence_ids": []}))
    snap = _posted(client.post(f"/api/obligations/{o.lineage}/snapshots", headers=H(o.cco),
                               json={"period_from": start.isoformat(), "period_to": end.isoformat()}))
    assert snap["state"] == "FAILING"
    o.opened.append(_seq())
    with AdminSession() as db:
        opened = db.execute(select(Issue.issue_id).where(Issue.tenant_id == o.tenant, Issue.state == "OPEN")
                            .order_by(Issue.issue_id)).scalars().all()
    assert len(opened) == 1 + len(KEYS)
    for iid in opened:
        _posted(client.post(f"/api/issues/{iid}/transition", headers=H(o.owner),
                            json={"state": "CANCELLED", "reason": "Handled under the programme issue"}))
    o.marks.append(_seq())


@pytest.fixture(scope="module")
def orgs(client):  # noqa: ARG001 (the client fixture migrates and seeds this session's database first)
    made = {}
    for name, episodes in (("one", 1), ("three", 3), ("b", 1), ("c", 2)):
        o = _org(name)
        _adopt(client, o)
        _controls(client, o)
        for m in range(episodes):
            _episode(client, o, m)
        made[name] = o
    return made


# ------------------------------------------------------------------------------------------------------------- helpers
class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: ARG003
        return NOW


def _fix_clock(monkeypatch) -> None:
    """The request instant the dossier reads (routers/assurance.py datetime.now), as test_dossier_control_resolution
    fixes it: the response echoes it and resolves controls for the day before it."""
    from app.routers import assurance as router
    monkeypatch.setattr(router, "datetime", _Clock)


def _dossier(client, o: Org, as_of: int | None = None) -> dict:
    params = {} if as_of is None else {"as_of_record_seq": as_of}
    r = client.get(f"/api/obligations/{o.lineage}", headers=H(o.cco), params=params)
    assert r.status_code == 200, r.text
    return r.json()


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
    """A value as the API writes it in a JSON response (utc_instants, then FastAPI's encoder), read back."""
    from fastapi.encoders import jsonable_encoder
    from app.platform import utc_instants
    return json.loads(json.dumps(jsonable_encoder(utc_instants(value))))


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


# ---------------------------------------------------------------------------- the derivation before T4.6, frozen here
def _per_issue_trace(db, tenant_id, issue, *, snapshot_seq, as_of=None):
    """governance.constituent_control_issues as it was before T4.6 (reads per issue and per failing leaf), frozen here
    as the reference the batched reads must equal."""
    from app.engines.catalog import _problem
    from app.engines.governance import (CONTROL_ISSUE_TYPES, SNAPSHOT_VERIFIED_ISSUE_TYPES, TERMINAL_ISSUE_STATES,
                                        control_issue_identity, issue_states_at)
    from app.models import AssuranceSnapshot, ControlEvaluation, ControlImplementation, Issue
    if issue.issue_type not in SNAPSHOT_VERIFIED_ISSUE_TYPES:
        return None
    out = {"basis": "DERIVED", "snapshot_id": None, "snapshot_record_seq": snapshot_seq, "control_issues": [],
           "problems": []}
    snap = db.get(AssuranceSnapshot, issue.source_ref_id) if issue.source_ref_type == "AssuranceSnapshot" else None
    if snap is None or snap.tenant_id != tenant_id:
        out["problems"].append(_problem("SOURCE_SNAPSHOT_NOT_FOUND", "INCOMPLETE", snapshot_id=issue.source_ref_id))
        return out
    out["snapshot_id"] = snap.snapshot_id
    leaves: dict[str, dict] = {}
    for seg in snap.segments or []:
        for leaf in seg.get("leaf_evaluations") or []:
            if leaf.get("control_state") in CONTROL_ISSUE_TYPES and leaf.get("control_evaluation_id"):
                leaves.setdefault(leaf["control_evaluation_id"], leaf)
    if leaves and snapshot_seq is None:
        out["problems"].append(_problem("SNAPSHOT_RECORD_SEQ_UNKNOWN", "INCOMPLETE", snapshot_id=snap.snapshot_id))
        return out
    for evaluation_id, leaf in leaves.items():
        ce = db.get(ControlEvaluation, evaluation_id)
        ci = db.get(ControlImplementation, ce.control_implementation_id) if ce is not None else None
        if ce is None or ce.tenant_id != tenant_id or ci is None or ci.tenant_id != tenant_id:
            out["problems"].append(_problem("CONTROL_EVALUATION_NOT_FOUND", "INCOMPLETE", control_evaluation_id=evaluation_id))
            continue
        if ce.state != leaf["control_state"] or ci.control_implementation_id != leaf.get("control_implementation_id"):
            out["problems"].append(_problem("CONTROL_EVALUATION_MISMATCH", "MISMATCH", control_evaluation_id=evaluation_id))
            continue
        if ci.entity_id != snap.entity_id:
            out["problems"].append(_problem("CONTROL_SCOPE_MISMATCH", "MISMATCH", control_evaluation_id=evaluation_id,
                                            control_implementation_id=ci.control_implementation_id))
            continue
        kind, key = control_issue_identity(ci, ce)
        candidates = db.execute(select(Issue).where(Issue.tenant_id == tenant_id, Issue.dedupe_key == key)
                                .order_by(Issue.created_at, Issue.issue_id)).scalars().all()
        then = issue_states_at(db, tenant_id, candidates, snapshot_seq)
        active = [c for c in candidates if then[c.issue_id]["known"] and then[c.issue_id]["state"] is not None
                  and then[c.issue_id]["state"] not in TERMINAL_ISSUE_STATES]
        if len(active) != 1:
            out["problems"].append(_problem("CONTROL_ISSUE_AMBIGUOUS" if active else "CONTROL_ISSUE_NOT_FOUND",
                                            "MISMATCH" if active else "INCOMPLETE", control_evaluation_id=evaluation_id))
            continue
        linked = active[0]
        entry = {"control_implementation_id": ci.control_implementation_id, "control_evaluation_id": evaluation_id,
                 "control_state": ce.state, "control_issue_id": linked.issue_id, "issue_type": kind,
                 "state": linked.state, "history_problem": None}
        if as_of is not None:
            h = issue_states_at(db, tenant_id, [linked], as_of)[linked.issue_id]
            entry["state"], entry["history_problem"] = h["state"], h["problem"]
        out["control_issues"].append(entry)
    return out


def _per_issue_issues(ctx, lineage, as_of):
    """The dossier's issues section as routers/assurance._issues_as_of built it before T4.6, frozen here."""
    from app.engines import governance
    from app.models import Issue
    from app.platform import to_dict
    from app.routers.assurance import _snapshot_record_seqs
    rows = ctx.db.execute(select(Issue).where(Issue.tenant_id == ctx.tenant, Issue.dedupe_key.like(f"%{lineage}%"))
                          .order_by(Issue.created_at, Issue.issue_id)).scalars().all()
    seqs = _snapshot_record_seqs(ctx.db, ctx.tenant, sorted({i.source_ref_id for i in rows
                                                             if i.source_ref_type == "AssuranceSnapshot"}))

    def with_trace(i, d):
        trace = _per_issue_trace(ctx.db, ctx.tenant, i, snapshot_seq=seqs.get(i.source_ref_id), as_of=as_of)
        return {**d, "constituent_control_issues": trace} if trace is not None else d
    if as_of is None:
        return [with_trace(i, to_dict(i)) for i in rows]
    hist = governance.issue_states_at(ctx.db, ctx.tenant, rows, as_of)
    return [with_trace(i, {**to_dict(i), "state": hist[i.issue_id]["state"],
                           "owner_actor_id": hist[i.issue_id]["owner_actor_id"],
                           "historical_state": {k: hist[i.issue_id][k] for k in ("source", "problem", "event_ids",
                                                                                 "created_seq")}})
            for i in rows if hist[i.issue_id]["known"]]


# --------------------------------------------------------------------------------------------------------- statements
@pytest.mark.parametrize("historical", [False, True])
def test_a_dossier_reads_a_fixed_number_of_statements_whatever_its_history(client, orgs, historical):
    from app.db import IS_POSTGRES
    budget = BUDGET["postgresql" if IS_POSTGRES else "sqlite"][historical]
    counts = {}
    for name in ("one", "three"):
        o = orgs[name]
        with _statements() as sent:
            d = _dossier(client, o, o.marks[-1] if historical else None)
        counts[name] = len(sent)
        repeated = [s for (s, _p), n in Counter(sent).items() if n > 1]
        assert len(repeated) <= 1 and all(PROVISIONS in s for s in repeated), repeated
        episodes = len(o.marks)
        assert len(d["snapshots"]) == len(d["issues"]) == episodes
        assert sum(len(i["constituent_control_issues"]["control_issues"]) for i in d["issues"]) == episodes * len(KEYS)
    assert counts["one"] == counts["three"] <= budget, counts


# ----------------------------------------------------------------------------------------------------------- sections
@pytest.mark.parametrize("historical", [False, True])
def test_the_dossier_sections_equal_the_records_read_one_by_one(client, orgs, monkeypatch, historical):
    from app.engines import assurance as asr
    from app.engines import decision_history
    from app.models import ControlDefinition, Subject
    from app.platform import to_dict
    o = orgs["three"]
    as_of = o.opened[1] if historical else None
    _fix_clock(monkeypatch)
    d = _dossier(client, o, as_of)
    cutoff = d["record_watermark"]["record_seq"]
    with _api_session(o) as ctx:
        assert d["issues"] == _wire(_per_issue_issues(ctx, o.lineage, as_of))
        assert d["decision_history"] == _wire(decision_history.obligation_decision_history(ctx.db, ctx.tenant, o.lineage,
                                                                                           as_of))
        subject = ctx.db.get(Subject, o.subject)
        controls = []
        for key in KEYS:
            ci = asr._resolve_impl(ctx.db, o.tenant, key, subject, NOW - timedelta(days=1), NOW, cutoff)
            cd = ctx.db.execute(select(ControlDefinition).where(ControlDefinition.key == key)).scalars().first()
            controls.append({"control_key": key, "title": cd.title, "implementation": to_dict(ci) if ci else None})
    assert d["controls"] == _wire(controls)
    assert all(c["implementation"]["subject_id"] == o.subject for c in d["controls"])
    linked = [x for i in d["issues"] for x in i["constituent_control_issues"]["control_issues"]]
    assert len(linked) == (2 if historical else 3) * len(KEYS)


# -------------------------------------------------------------------------------------------------------------- traces
def _craft(c: Org, b: Org) -> dict:
    """Rows recorded below the API in organisation c that reach every branch of the trace. Snapshots X, Y and Z copy c's
    second snapshot with other leaves: X's link a failing evaluation of c's to its control issue, and name an evaluation
    that does not exist, one of b's, one recorded with another state, one of another implementation and one that raises
    nothing; a second segment repeats an evaluation (its first leaf counts) and adds one of the first episode. Y is
    recorded for another legal entity of c (its implementations are out of scope); Z has no failing leaf. Issues of the
    traced types name X, Y, Z, a snapshot that does not exist, b's snapshot and a source that is not a snapshot; one of
    a control type is not traced; two open control issues share the condition of X's first leaf. Every issue has its
    CREATED event (governance.record_issue_created), and no dedupe key contains c's lineage, so c's own dossier lists
    none of them."""
    from app.db import CELL_ID, AdminSession
    from app.engines import governance
    from app.models import AssuranceSnapshot, Issue, LegalEntity, Subject, new_id
    with AdminSession() as db:
        def snapshots(o: Org) -> list:
            return db.execute(select(AssuranceSnapshot).where(
                AssuranceSnapshot.tenant_id == o.tenant, AssuranceSnapshot.obligation_lineage_id == o.lineage)
                .order_by(AssuranceSnapshot.created_at, AssuranceSnapshot.snapshot_id)).scalars().all()

        def failing(s) -> list[dict]:
            return [copy.deepcopy(x) for seg in s.segments for x in seg.get("leaf_evaluations") or []
                    if x.get("control_state") == "FAILING"]
        first, second = snapshots(c)
        [b_snap] = snapshots(b)
        ep1, ep2, foreign = failing(first), failing(second), failing(b_snap)[0]
        assert len(ep1) == len(ep2) == len(KEYS)
        other_entity, other_subject = f"e-dsr-c2-{TAG}", f"s-dsr-c2-{TAG}"
        db.add(LegalEntity(entity_id=other_entity, tenant_id=c.tenant, legal_name="DSR c2 AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=other_subject))
        db.flush()
        db.add(Subject(subject_id=other_subject, tenant_id=c.tenant, entity_id=other_entity, subject_type="LEGAL_ENTITY",
                       display_name="DSR c2 AG"))

        def crafted(segments, **over) -> str:
            cols = {k.key: copy.deepcopy(getattr(second, k.key)) for k in AssuranceSnapshot.__mapper__.column_attrs
                    if k.key != "snapshot_id"}
            s = AssuranceSnapshot(**{**cols, "segments": segments, **over})
            db.add(s)
            db.flush()
            return s.snapshot_id

        def leaf(src: dict, **over) -> dict:
            return {**src, **over}
        x = crafted([{**second.segments[0], "leaf_evaluations": [
            ep2[0], leaf(ep2[0], control_evaluation_id=f"ce-dsr-missing-{TAG}"), foreign,
            leaf(ep2[1], control_state="REQUIRES_REVIEW"),
            leaf(ep2[2], control_implementation_id=ep2[1]["control_implementation_id"]),
            leaf(ep1[2], control_state="OPERATING", control_evaluation_id=f"ce-dsr-quiet-{TAG}")]},
            {**second.segments[0], "leaf_evaluations": [leaf(ep2[0], control_key="REPEATED"), ep1[1]]}])
        y = crafted([{**second.segments[0], "leaf_evaluations": [ep1[0]]}], entity_id=other_entity)
        z = crafted([{**second.segments[0], "leaf_evaluations": [leaf(ep1[2], control_state="OPERATING")]}])

        def issue(issue_type, source_type, source_id, key=None) -> str:
            i = Issue(tenant_id=c.tenant, title=f"dsr {issue_type}", issue_type=issue_type, severity="MEDIUM",
                      priority="P2", source_ref_type=source_type, source_ref_id=source_id,
                      dedupe_key=key or f"dsr-crafted:{new_id()}")
            db.add(i)
            db.flush()
            governance.record_issue_created(db, issue=i, actor_id="system")
            return i.issue_id
        condition = db.execute(select(Issue.dedupe_key).where(
            Issue.tenant_id == c.tenant, Issue.source_ref_id == ep2[0]["control_evaluation_id"])).scalar_one()
        made = {"X": issue("OBLIGATION_FAILING", "AssuranceSnapshot", x),
                "Y": issue("PROOF_GAP", "AssuranceSnapshot", y),
                "Z": issue("ASSURANCE_REVIEW", "AssuranceSnapshot", z),
                "missing": issue("OBLIGATION_FAILING", "AssuranceSnapshot", f"snap-dsr-missing-{TAG}"),
                "foreign": issue("OBLIGATION_FAILING", "AssuranceSnapshot", b_snap.snapshot_id),
                "not a snapshot": issue("PROOF_GAP", "ControlEvaluation", ep2[0]["control_evaluation_id"]),
                "control type": issue("CONTROL_FAILING", "AssuranceSnapshot", x),
                "twin 1": issue("CONTROL_FAILING", "ControlEvaluation", ep2[0]["control_evaluation_id"], condition),
                "twin 2": issue("CONTROL_FAILING", "ControlEvaluation", ep2[0]["control_evaluation_id"], condition)}
        db.commit()
    return {"issues": made, "snapshots": {"X": x, "Y": y, "Z": z}}


def test_the_batched_traces_equal_the_per_issue_derivation(client, orgs):  # noqa: ARG001
    from app.engines import governance
    from app.models import AssuranceSnapshot, Issue
    from app.routers.assurance import _snapshot_record_seqs
    c, b = orgs["c"], orgs["b"]
    crafted = _craft(c, b)
    late = _seq()
    codes, linked, untraced = set(), 0, 0
    with _api_session(c) as ctx:
        db = ctx.db
        issues = db.execute(select(Issue).where(Issue.tenant_id == c.tenant)
                            .order_by(Issue.created_at, Issue.issue_id)).scalars().all()
        snaps = {s.snapshot_id: s for s in db.execute(select(AssuranceSnapshot).where(
            AssuranceSnapshot.tenant_id == c.tenant)).scalars()}
        recorded = _snapshot_record_seqs(db, c.tenant, sorted(snaps))
        crafted_ids = crafted["snapshots"].values()
        sequences = {"at the episode": {**recorded, **dict.fromkeys(crafted_ids, c.opened[1])},
                     "later": {**recorded, **dict.fromkeys(crafted_ids, late)},
                     "unknown": {}}
        for label, seqs in sequences.items():
            for as_of in (None, c.opened[0], late):
                for held in (None, {k: snaps[k] for k in sorted(snaps)[:2]}):
                    got = governance.constituent_control_issues_for(db, c.tenant, issues, snapshot_seqs=seqs,
                                                                    as_of=as_of, snapshots=held)
                    want = {i.issue_id: _per_issue_trace(db, c.tenant, i, snapshot_seq=seqs.get(i.source_ref_id),
                                                         as_of=as_of) for i in issues}
                    assert got == want, (label, as_of, held is not None)
                    for i in issues:  # the per-issue function answers through the batched one
                        assert governance.constituent_control_issues(
                            db, c.tenant, i, snapshot_seq=seqs.get(i.source_ref_id), as_of=as_of) == want[i.issue_id]
                    codes |= {p["code"] for t in got.values() if t for p in t["problems"]}
                    linked += sum(len(t["control_issues"]) for t in got.values() if t)
                    untraced += sum(1 for t in got.values() if t is None)
    assert codes == {"SOURCE_SNAPSHOT_NOT_FOUND", "SNAPSHOT_RECORD_SEQ_UNKNOWN", "CONTROL_EVALUATION_NOT_FOUND",
                     "CONTROL_EVALUATION_MISMATCH", "CONTROL_SCOPE_MISMATCH", "CONTROL_ISSUE_NOT_FOUND",
                     "CONTROL_ISSUE_AMBIGUOUS"}, codes
    assert linked and untraced


# ----------------------------------------------------------------------------------- PostgreSQL row-level security
@pytest.fixture(scope="module")
def pg(client):  # noqa: ARG001
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


def test_row_level_security_keeps_the_dossier_and_its_traces_to_the_organisation(client, orgs, pg):  # noqa: ARG001
    from fastapi import HTTPException
    from app.db import AdminSession
    from app.engines import governance
    from app.models import AssuranceSnapshot, Issue
    from app.routers import assurance as routes
    a, b = orgs["three"], orgs["b"]
    with _api_session(a, asked=b) as ctx:  # A's database context, a request naming B's organisation
        with pytest.raises(HTTPException) as refused:
            routes.dossier(lineage=b.lineage, as_of_record_seq=None, ctx=ctx)
        assert refused.value.status_code == 404
    with AdminSession() as db:  # B's issues and snapshots, read past row-level security
        b_issues = db.execute(select(Issue).where(Issue.tenant_id == b.tenant)).scalars().all()
        b_snaps = {s.snapshot_id: s for s in db.execute(select(AssuranceSnapshot).where(
            AssuranceSnapshot.tenant_id == b.tenant)).scalars()}
        b_seqs = routes._snapshot_record_seqs(db, b.tenant, sorted(b_snaps))
    traced = [i for i in b_issues if i.issue_type in governance.SNAPSHOT_VERIFIED_ISSUE_TYPES]
    assert traced and b_seqs
    with _api_session(a, asked=b) as ctx:
        hidden = governance.constituent_control_issues_for(ctx.db, b.tenant, b_issues, snapshot_seqs=b_seqs)
        assert {p["code"] for i in traced for p in hidden[i.issue_id]["problems"]} == {"SOURCE_SNAPSHOT_NOT_FOUND"}
        handed = governance.constituent_control_issues_for(ctx.db, b.tenant, b_issues, snapshot_seqs=b_seqs,
                                                           snapshots=b_snaps)
        assert {p["code"] for i in traced for p in handed[i.issue_id]["problems"]} == {"CONTROL_EVALUATION_NOT_FOUND"}
        assert not any(handed[i.issue_id]["control_issues"] for i in traced)
    for o in (a, b):  # each organisation's own context: the API's issues and traces
        with _api_session(o) as ctx:
            issues, _ = routes._issues_as_of(ctx, o.lineage, None)
            assert _wire(issues) == _dossier(client, o)["issues"]
            assert all(i["constituent_control_issues"]["control_issues"] for i in _wire(issues))
