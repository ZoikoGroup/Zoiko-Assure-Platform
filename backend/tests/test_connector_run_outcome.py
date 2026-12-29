"""What a connector run that did not succeed may change (ZA-IPE-001 §05 "Run outcome is separate from IPE", §17
"Scheduled run missed/failed: Raise schedule/freshness risk"; IPE-REQ-030; FR-CON-004/005; 28 December 2026).

The defects, reproduced here first:
  * every run set the installation's last-run time, so a connector that only fails kept showing CURRENT and moved its
    next expected run on;
  * a criterion over a partial extraction was a PASS when nothing in the part that arrived broke it, and where the test
    does not require IPE nothing else stopped it from supporting the control.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import H
from test_ipe_required_checks import _payload, _users, world  # noqa: F401

SUCCESS, PARTIAL, FAILED = "SUCCESS", "PARTIAL", "FAILED"


def _ends_with(outcome: str, users: list[dict]) -> dict:
    p = _payload(users)
    if outcome == PARTIAL:  # the last page never arrives
        p["terminal_reached"] = False
    if outcome == FAILED:  # the source repeats a cursor: the extraction never ends
        p["pages"].append({"page": 2, "cursor": p["pages"][0]["cursor"], "records": []})
    return p


@pytest.fixture
def connector(client, world):  # noqa: F811
    """A new installation of the seeded connector, run once a day: run(outcome) executes one run and returns it with its
    IPE evaluation and test result; shown() is what the connector screen gets."""
    from types import SimpleNamespace

    from app.db import AdminSession
    from app.engines import ipe
    from app.models import ConnectorInstallation, IPEPolicyVersion
    with AdminSession() as db:
        known = db.get(ConnectorInstallation, world["installation"])
        i = ConnectorInstallation(tenant_id=known.tenant_id, entity_id=known.entity_id, connector_id=known.connector_id,
                                  granted_scopes=known.granted_scopes, credential_ref="vault://probe", schedule_days=1)
        db.add(i)
        db.commit()
        iid, tenant = i.installation_id, i.tenant_id

    def run(outcome: str, users=None, test: str | None = None) -> dict:
        with AdminSession() as db:
            r = ipe.execute_source_run(db, tenant_id=tenant, installation=db.get(ConnectorInstallation, iid),
                                       payload=_ends_with(outcome, _users(4) if users is None else users),
                                       actor_id="actor-svc", ipe_policy=db.get(IPEPolicyVersion, world["full"]),
                                       test_definition_id=test)
            db.commit()
            assert r["source_run"].run_outcome == outcome
            return r

    def shown() -> dict:
        r = client.get("/api/connectors", headers=H("actor-owner"))
        assert r.status_code == 200, r.text
        return next(x for c in r.json() for x in c["installations"] if x["installation_id"] == iid)

    def age(days: int) -> None:
        """Everything recorded so far was completed `days` ago (a run's start is append-only)."""
        from app.models import SourceRun
        with AdminSession() as db:
            i = db.get(ConnectorInstallation, iid)
            i.last_run_at = i.last_run_at and i.last_run_at - timedelta(days=days)
            for r in db.execute(select(SourceRun).where(SourceRun.installation_id == iid)).scalars():
                r.completed_at -= timedelta(days=days)
            db.commit()
    return SimpleNamespace(id=iid, run=run, shown=shown, age=age)


def _instant(value: str) -> datetime:
    d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------------------------------------ freshness
def test_a_successful_run_is_what_makes_a_connector_current(connector):
    assert connector.shown()["freshness"] == "NEVER_RUN"
    run = connector.run(SUCCESS)["source_run"]
    x = connector.shown()
    assert x["freshness"] == "CURRENT" and x["last_successful_run"]["source_run_id"] == run.source_run_id
    assert _instant(x["next_expected_run"]) == _instant(x["last_run_at"]) + timedelta(days=1)


@pytest.mark.parametrize("outcome", [PARTIAL, FAILED])
def test_a_run_that_did_not_succeed_does_not_refresh_it(connector, outcome):
    """The last success is two days old and the schedule is daily: stale, whatever has been tried since."""
    good = connector.run(SUCCESS)["source_run"]
    connector.age(2)
    before = connector.shown()
    assert before["freshness"] == "STALE"
    bad = connector.run(outcome)["source_run"]
    x = connector.shown()
    assert x["freshness"] == "STALE", x
    assert (x["last_run_at"], x["next_expected_run"]) == (before["last_run_at"], before["next_expected_run"])
    assert x["last_successful_run"]["source_run_id"] == good.source_run_id
    # The attempt itself is not hidden, and neither is its outcome.
    assert (x["last_source_run"]["source_run_id"], x["last_source_run"]["run_outcome"]) == (bad.source_run_id, outcome)


@pytest.mark.parametrize("outcome", [PARTIAL, FAILED])
def test_a_connector_that_never_succeeded_is_not_current(connector, outcome):
    connector.run(outcome)
    x = connector.shown()
    assert (x["freshness"], x["last_run_at"], x["last_successful_run"], x["next_expected_run"]) == ("STALE", None, None, None)


def test_a_last_run_time_that_a_failed_run_already_set_is_not_believed(connector):
    """Installations hold such times from before; what counts is the recorded outcome of the runs."""
    from app.db import AdminSession
    from app.models import ConnectorInstallation
    connector.run(FAILED)
    with AdminSession() as db:
        db.get(ConnectorInstallation, connector.id).last_run_at = datetime.now(timezone.utc)
        db.commit()
    x = connector.shown()
    assert (x["freshness"], x["last_run_at"]) == ("STALE", None)


def test_what_a_run_proves_is_kept_whatever_its_outcome(connector):
    """Completeness and accuracy stay the run's own results (IPE-REQ-025): a later run changes neither."""
    from app.db import AdminSession
    from app.models import IPEEvaluation
    first = connector.run(PARTIAL)["ipe_evaluation"]
    kept = (first.completeness_result, first.accuracy_result, first.overall_result, first.checks)
    assert first.overall_result != "IPE_VERIFIED"
    connector.run(SUCCESS)
    connector.run(FAILED)
    with AdminSession() as db:
        again = db.get(IPEEvaluation, first.ipe_evaluation_id)
        assert (again.completeness_result, again.accuracy_result, again.overall_result, again.checks) == kept


# ------------------------------------------------------------------------------------------------ test results
@pytest.fixture(scope="module")
def tests_of(client):
    """Test definitions without an IPE requirement: every user has MFA enforced; some user has it."""
    from app.db import AdminSession
    from app.models import TestDefinition as Definition
    with AdminSession() as db:
        known = db.execute(select(Definition).where(Definition.tenant_id == "tenant-zoiko-group",
                                                    Definition.ipe_required.is_(True))).scalars().first()
        made = {}
        for q in ("ALL", "ANY"):
            t = Definition(tenant_id=known.tenant_id, policy_version_id=f"no-policy-{q}", name=f"MFA {q}",
                           source_class="CONNECTOR", cadence_days=7, ipe_required=False,
                           criterion={"quantifier": q, "field": "mfa_enabled", "op": "EQ", "value": True})
            db.add(t)
            db.flush()
            made[q] = t.test_definition_id
        db.commit()
        return made


def _users_with(states: list[str]) -> list[dict]:
    return [{**u, "mfaState": s} for u, s in zip(_users(len(states)), states)]


@pytest.mark.parametrize("quantifier, states, complete, partial", [
    ("ALL", ["Enforced", "Enforced"], "PASS", "INCONCLUSIVE"),  # the page that is missing may hold the exception
    ("ALL", ["Enforced", "Disabled"], "FAIL", "FAIL"),  # one exception is one, wherever the rest is
    ("ANY", ["Enforced", "Disabled"], "PASS", "PASS"),
    ("ANY", ["Disabled", "Disabled"], "FAIL", "INCONCLUSIVE")])
def test_a_partial_extraction_decides_only_what_it_can(connector, tests_of, quantifier, states, complete, partial):
    results = {o: connector.run(o, _users_with(states), tests_of[quantifier])["test_run"] for o in (SUCCESS, PARTIAL, FAILED)}
    assert {o: t.result for o, t in results.items()} == {SUCCESS: complete, PARTIAL: partial, FAILED: "ERROR"}
    if partial == "INCONCLUSIVE":
        assert "partial" in results[PARTIAL].detail


# ------------------------------------------------------------------------------------------------ the covered period
@pytest.mark.parametrize("stated, says", [
    ({"coverage_from": "2026-07-01T00:00:00Z", "coverage_to": "2099-01-01T00:00:00Z"}, "in the future"),
    ({"coverage_from": "2026-08-01T00:00:00Z", "coverage_to": "2026-07-01T00:00:00Z"}, "later than"),
    ({"coverage_from": "2026-08-01T00:00:00Z", "coverage_to": "2026-08-01T00:00:00Z"}, "later than"),
    ({"coverage_to": "last quarter"}, "not an instant"),
    ({"coverage_from": 20260701}, "not an instant")])
def test_a_run_covers_a_real_period_that_is_over(client, world, connector, stated, says):  # noqa: F811
    """TIM §08: the period the extraction covers becomes the evidence's coverage and the period its test result assesses.
    A run that claimed to cover 2099 proved a control for 2099; an unreadable date was a server error."""
    from sqlalchemy import func

    from app.db import AdminSession
    from app.models import EvidenceArtifact, SourceRun, TestRun

    def stored():
        with AdminSession() as db:
            return [db.execute(select(func.count()).select_from(m)).scalar() for m in (SourceRun, EvidenceArtifact, TestRun)]
    before = stored()
    payload = {k: v for k, v in _payload(_users(4)).items() if k not in ("coverage_from", "coverage_to")}
    r = client.post("/api/ipe/source-runs", headers=H("actor-svc"), json={
        "installation_id": connector.id, "ipe_policy_version_id": world["full"], "payload": {**payload, **stated}})
    assert r.status_code == 422 and says in r.text, (r.status_code, r.text)
    assert stored() == before
