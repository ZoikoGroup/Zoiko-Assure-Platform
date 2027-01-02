"""Requirement verification and provision editing are serialised (engines/catalog.py verify, revise_provision).

Controlling text: ZA-GLS-001 §04 VERIFIED "Qualified reviewer has validated the encoded content"; INV-09 / FR-REG-002 (a
qualified human verifies; AI-extracted proposals are never verified directly: verify's PROVISIONS_NOT_REVIEWED rule
refuses content still carrying TBD_BY_REVIEWER); DOM-INV-15 (an edit is recorded with its prior values); the established
lock order documented on engines/catalog.py lock_release_content: requirement version, then provisions, then the record
sequence.

Pinned here:
  * both operations take the requirement version first, then the provision(s), then the record sequence, and read the
    rows as locked: whichever commits first, the other sees it. A verification never marks VERIFIED content it did not
    check (an edit back to TBD_BY_REVIEWER is refused, not verified), an edit never changes verified content, and the
    two never deadlock;
  * in the interleaving where the reverse order (provision, then version) deadlocks, a verification holding only the
    version lock when an edit arrives (TASK-037A), the edit queues at the version holding no provision lock, PostgreSQL
    reports no deadlock (SQLSTATE 40P01) and neither request fails with 500;
  * a refused operation writes nothing: no lifecycle change, no audit row, no record sequence, no outbox event;
  * catalogue review stays a Zoiko platform function: an organisation principal can neither edit nor verify.

The concurrency tests (PostgreSQL only; SQLite serialises writers) run two independent API transactions. Transaction A is
held at a hook point (before its first lock, with its locks held just before or just after it takes the record sequence,
or, for a verification, with the requirement version locked and its provisions not yet locked); transaction B then runs.
That B waits, on which row lock, and which locks it holds meanwhile, is read from pg_blocking_pids and pg_locks while A is
held, never inferred from timing; database errors either transaction raises are recorded as they happen.
"""
from __future__ import annotations

import secrets
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Engine

from conftest import H, add_principal
from test_authorization import db_fingerprint

AUTHOR, LEGAL = "actor-content-analyst", "actor-content-legal"
TAG = secrets.token_hex(3).upper()
TENANT, ORG_CCO = f"tenant-rvc-{TAG.lower()}", f"rvc-cco-{TAG.lower()}"
TBD = "TBD_BY_REVIEWER"
BACK_TO_TBD = {"duty_bearer": TBD, "modality": "MUST", "action": "edited back to a proposal", "regulated_object": TBD,
               "timing": None, "normalized_meaning": "Edited back to an unreviewed proposal.", "evidence_expectation": None,
               "reason": "concurrent edit"}
REVIEWED_EDIT = {"duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "review the register annually",
                 "regulated_object": "ICT third-party register", "timing": "annually",
                 "normalized_meaning": "Review the register every year.", "evidence_expectation": "Review record",
                 "reason": "concurrent edit"}
_n = iter(range(10_000))


@pytest.fixture(scope="module")
def org(client):
    """An organisation and its CCO (catalogue review is a Zoiko platform function they must not reach)."""
    from app.db import AdminSession
    from app.models import Tenant
    with AdminSession() as db:
        db.add(Tenant(tenant_id=TENANT, legal_name=f"{TENANT} Group", contracting_region="EU"))
        db.flush()
        add_principal(db, actor_id=ORG_CCO, tenant_id=TENANT, actor_type="HUMAN", display_name=ORG_CCO, roles=["CCO"])
        db.commit()
    return True


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        # Concurrent transactions. The reason must be exactly "PostgreSQL-only" (CI backend-unit gate).
        pytest.skip("PostgreSQL-only")
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _requirement(client) -> tuple[str, str, str]:
    """A REVIEW_REQUIRED requirement version with two reviewed provisions, ready to verify: (rv, first, second)."""
    from app.db import AdminSession
    from app.models import Instrument
    n = next(_n)
    inst = f"RVC-{TAG}-{n}"
    with AdminSession() as db:
        db.add(Instrument(identifier=inst, title="verification concurrency probe", jurisdiction="EU",
                          authority="Probe Authority", coverage_mode="ENCODED", regime_owner="Zoiko probe"))
        db.commit()
    src = client.post("/api/catalog/sources", headers=H(AUTHOR), json={
        "authority": "Probe Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION",
        "title": "Probe regulation (synthetic)", "locator": f"OJ L {TAG}/{n}", "instrument_identifier": inst,
        "raw_text": f"Financial entities shall keep a register and review it {TAG}{n}."})
    assert src.status_code == 200, src.text
    rv = client.post("/api/catalog/requirements", headers=H(AUTHOR), json={
        "source_id": src.json()["source_id"], "instrument_identifier": inst, "requirement_key": f"RVC-{TAG}-{n}",
        "title": "Register of ICT third-party arrangements", "locator": "Art. 4", "valid_from": "2025-01-01",
        "provisions": [
            {"locator": "Art. 4(1)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "keep a register",
             "regulated_object": "ICT third-party arrangements", "timing": "continuous",
             "normalized_meaning": "Keep a register.", "evidence_expectation": "Register"},
            {"locator": "Art. 4(2)", "duty_bearer": "FINANCIAL_ENTITY", "modality": "MUST", "action": "review the register",
             "regulated_object": "ICT third-party register", "timing": "annually",
             "normalized_meaning": "Review the register.", "evidence_expectation": "Review record"}]})
    assert rv.status_code in (200, 201), rv.text
    body = rv.json()
    first, second = sorted(body["provisions"], key=lambda p: p["locator"])
    assert body["lifecycle"] == "REVIEW_REQUIRED" and {first["lifecycle"], second["lifecycle"]} == {"REVIEW_REQUIRED"}
    return body["requirement_version_id"], first["provision_id"], second["provision_id"]


def _edit(c, provision_id: str, body: dict, actor: str = AUTHOR):
    return c.put(f"/api/catalog/provisions/{provision_id}", headers=H(actor), json=body)


def _verify(c, rv_id: str, actor: str = LEGAL):
    return c.post(f"/api/catalog/requirements/{rv_id}/verify", headers=H(actor))


def _state(rv_id: str, provision_id: str) -> dict:
    """The requirement version, the edited provision, and every record a verification or an edit writes."""
    from app.db import AdminSession
    from app.models import AuditEvent, OutboxEvent, Provision, RecordSequence, RequirementVersion
    from app.db import CELL_ID
    with AdminSession() as db:
        rv, p = db.get(RequirementVersion, rv_id), db.get(Provision, provision_id)
        audits = lambda action, oid: db.execute(select(func.count()).select_from(AuditEvent).where(  # noqa: E731
            AuditEvent.action == action, AuditEvent.object_id == oid)).scalar()
        seq = db.get(RecordSequence, CELL_ID)
        return {"requirement": rv.lifecycle, "reviewed_by": rv.reviewed_by, "provision": p.lifecycle,
                "content": {k: getattr(p, k) for k in ("duty_bearer", "action", "regulated_object", "normalized_meaning")},
                "verify_audits": audits("requirement.verify", rv_id), "revise_audits": audits("provision.revise", provision_id),
                "outbox": db.execute(select(func.count()).select_from(OutboxEvent)).scalar(),
                "record_seq": seq.current_seq if seq else 0}


def _content(body: dict) -> dict:
    return {k: body[k] for k in ("duty_bearer", "action", "regulated_object", "normalized_meaning")}


def _refused(r, status: int, code: str) -> None:
    assert r.status_code == status, r.text
    assert r.json()["detail"]["error"] == code, r.text


def _race(client, monkeypatch, *, first: str, hold: str, edit_body: dict) -> dict:
    """Transaction A (`first`: "edit" or "verify") is held at `hold` ("before_lock": before its first statement takes
    any lock; "before_seq" / "after_seq": with its row locks held, just before / just after it takes the record
    sequence; "after_version_lock", verification only: with the requirement version locked and its provisions not yet
    locked); transaction B (the other operation) runs meanwhile. Returns both responses, whether B was blocked by A,
    on which table's row lock, how many row-level locks B held on catalog_provision while it waited, every database
    error (SQLSTATE, exception class) either transaction raised, and the state before and after."""
    from app.db import AdminSession
    from app.engines import catalog as cat
    from app.main import app
    assert hold != "after_version_lock" or first == "verify"
    rv_id, _, provision_id = _requirement(client)
    before = _state(rv_id, provision_id)
    c = TestClient(app, raise_server_exceptions=False)  # a deadlock would surface as a 500, not as a test-thread error
    tl, pids = threading.local(), {}
    held, release = threading.Event(), threading.Event()
    real_seq, real_lock_version = cat.next_record_seq, cat.lock_version
    db_errors: list[tuple] = []

    def record_db_error(exc_ctx):  # PostgreSQL reports a deadlock to its victim as SQLSTATE 40P01 (deadlock_detected)
        e = exc_ctx.original_exception
        db_errors.append((getattr(e, "sqlstate", None), type(e).__name__))

    def tagged(role, real):
        def run(ctx, *a, **k):  # runs in the request's worker thread, in the request's own transaction
            tl.role = role
            pids[role] = ctx.db.execute(text("SELECT pg_backend_pid()")).scalar()
            if role == first and hold == "before_lock":
                held.set()
                assert release.wait(60)
            return real(ctx, *a, **k)
        return run

    def seq(db):
        if getattr(tl, "role", None) == first and hold in ("before_seq", "after_seq"):
            if hold == "after_seq":
                v = real_seq(db)
                held.set()
                assert release.wait(60)
                return v
            held.set()
            assert release.wait(60)
        return real_seq(db)

    def lock_version(db, rv):  # verify's first lock; it locks the provisions next
        locked = real_lock_version(db, rv)
        if getattr(tl, "role", None) == first and hold == "after_version_lock":
            held.set()
            assert release.wait(60)
        return locked
    monkeypatch.setattr(cat, "verify", tagged("verify", cat.verify))
    monkeypatch.setattr(cat, "revise_provision", tagged("edit", cat.revise_provision))
    monkeypatch.setattr(cat, "next_record_seq", seq)
    monkeypatch.setattr(cat, "lock_version", lock_version)
    out: dict = {}
    calls = {"edit": lambda: _edit(c, provision_id, edit_body), "verify": lambda: _verify(c, rv_id)}
    second = "verify" if first == "edit" else "edit"
    a = threading.Thread(target=lambda: out.__setitem__(first, calls[first]()), daemon=True)
    b = threading.Thread(target=lambda: out.__setitem__(second, calls[second]()), daemon=True)
    event.listen(Engine, "handle_error", record_db_error)
    try:
        a.start()
        assert held.wait(60), f"{first} never reached its hold point ({hold})"
        b.start()
        blocked = relation = provision_locks = None
        deadline = time.monotonic() + 60
        with AdminSession() as admin:
            # B either completes on its own (it needs nothing A holds) or queues behind A; poll for one of the two.
            while time.monotonic() < deadline and b.is_alive():
                if second in pids:
                    blocked = admin.execute(text("SELECT :a = ANY(pg_blocking_pids(:b))"),
                                            {"a": pids[first], "b": pids[second]}).scalar()
                    if blocked:
                        relation = admin.execute(text(
                            "SELECT relation::regclass::text FROM pg_locks WHERE pid = :b AND locktype = 'tuple'"),
                            {"b": pids[second]}).scalar()
                        # A SELECT ... FOR UPDATE (or an UPDATE) on catalog_provision in B's transaction shows as its
                        # table-level RowShareLock (RowExclusiveLock): held only once B has row-locked a provision.
                        provision_locks = admin.execute(text(
                            "SELECT count(*) FROM pg_locks WHERE pid = :b AND locktype = 'relation' AND granted "
                            "AND relation = 'catalog_provision'::regclass "
                            "AND mode IN ('RowShareLock', 'RowExclusiveLock')"), {"b": pids[second]}).scalar()
                        break
                admin.rollback()
                time.sleep(0.02)
        assert blocked or not b.is_alive(), f"{second} neither finished nor queued behind {first}"
    finally:
        release.set()
        a.join(60)
        b.join(60)
        event.remove(Engine, "handle_error", record_db_error)
    assert not a.is_alive() and not b.is_alive()
    return {"first": out[first], "second": out[second], "blocked": bool(blocked), "relation": relation,
            "second_provision_locks": provision_locks, "db_errors": db_errors,
            "before": before, "after": _state(rv_id, provision_id)}


# ------------------------------------------------------------------------------------- PostgreSQL: concurrent pairs
@pytest.mark.parametrize("hold", ["before_seq", "after_seq"])
def test_verification_waits_for_a_concurrent_edit_and_refuses_the_unreviewed_result(client, pg, monkeypatch, hold):
    r = _race(client, monkeypatch, first="edit", hold=hold, edit_body=BACK_TO_TBD)
    assert r["blocked"] and r["relation"] == "catalog_requirement_version"  # queued at the version lock, its first
    assert r["first"].status_code == 200, r["first"].text
    _refused(r["second"], 409, "PROVISIONS_NOT_REVIEWED")  # it checked the edited content, never the earlier copy
    after = r["after"]
    assert (after["requirement"], after["provision"], after["reviewed_by"]) == ("REVIEW_REQUIRED", "REVIEW_REQUIRED", None)
    assert after["content"] == _content(BACK_TO_TBD) and after["verify_audits"] == 0
    assert after["record_seq"] == r["before"]["record_seq"] + 1  # the edit's one sequence; the refusal took none
    assert after["outbox"] == r["before"]["outbox"]


@pytest.mark.parametrize("hold", ["before_seq", "after_seq"])
def test_verification_after_a_concurrent_edit_verifies_exactly_the_edited_content(client, pg, monkeypatch, hold):
    r = _race(client, monkeypatch, first="edit", hold=hold, edit_body=REVIEWED_EDIT)
    assert r["blocked"] and r["relation"] == "catalog_requirement_version"
    assert (r["first"].status_code, r["second"].status_code) == (200, 200), (r["first"].text, r["second"].text)
    after = r["after"]
    assert (after["requirement"], after["provision"], after["reviewed_by"]) == ("VERIFIED", "VERIFIED", LEGAL)
    assert after["content"] == _content(REVIEWED_EDIT)
    assert (after["verify_audits"], after["revise_audits"]) == (1, 1)
    assert after["record_seq"] == r["before"]["record_seq"] + 2 and after["outbox"] == r["before"]["outbox"]


@pytest.mark.parametrize("hold", ["before_seq", "after_seq"])
def test_an_edit_waits_for_a_concurrent_verification_and_is_refused(client, pg, monkeypatch, hold):
    r = _race(client, monkeypatch, first="verify", hold=hold, edit_body=BACK_TO_TBD)
    assert r["blocked"] and r["relation"] == "catalog_requirement_version"
    assert r["first"].status_code == 200, r["first"].text
    _refused(r["second"], 409, "PROVISION_NOT_EDITABLE")
    after = r["after"]
    assert (after["requirement"], after["provision"]) == ("VERIFIED", "VERIFIED")
    assert after["content"] == r["before"]["content"] and after["revise_audits"] == 0  # the verified content stands
    assert after["record_seq"] == r["before"]["record_seq"] + 1 and after["outbox"] == r["before"]["outbox"]


def test_an_edit_started_before_a_verification_took_its_locks_is_refused_once_it_has_committed(client, pg, monkeypatch):
    r = _race(client, monkeypatch, first="edit", hold="before_lock", edit_body=BACK_TO_TBD)
    assert not r["blocked"]  # the edit held nothing: the verification ran to completion first
    assert r["second"].status_code == 200, r["second"].text
    _refused(r["first"], 409, "PROVISION_NOT_EDITABLE")
    after = r["after"]
    assert (after["requirement"], after["provision"]) == ("VERIFIED", "VERIFIED")
    assert after["content"] == r["before"]["content"] and after["revise_audits"] == 0


def test_a_verification_started_before_an_edit_took_its_locks_checks_the_committed_edit(client, pg, monkeypatch):
    r = _race(client, monkeypatch, first="verify", hold="before_lock", edit_body=BACK_TO_TBD)
    assert not r["blocked"]
    assert r["second"].status_code == 200, r["second"].text
    _refused(r["first"], 409, "PROVISIONS_NOT_REVIEWED")
    after = r["after"]
    assert (after["requirement"], after["provision"]) == ("REVIEW_REQUIRED", "REVIEW_REQUIRED")
    assert after["content"] == _content(BACK_TO_TBD) and after["verify_audits"] == 0


def test_verification_checks_the_provisions_as_locked_whichever_transaction_holds_them(client, pg):
    """Verification protects the content it checks with its own row locks, not only through the edit API's lock order:
    an independent transaction holding a provision row lock (as any provision writer does) makes the verification queue
    at the provision, after the version, and the content that transaction commits is the content checked."""
    from app.db import AdminSession
    from app.main import app
    rv_id, _, pid = _requirement(client)
    before = _state(rv_id, pid)
    c = TestClient(app, raise_server_exceptions=False)
    out: dict = {}
    with AdminSession() as holder:
        holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar()
        holder.execute(text("SELECT provision_id FROM catalog_provision WHERE provision_id = :p FOR UPDATE"), {"p": pid})
        t = threading.Thread(target=lambda: out.__setitem__("verify", _verify(c, rv_id)), daemon=True)
        t.start()
        relation, deadline = None, time.monotonic() + 60
        with AdminSession() as admin:
            while relation is None and time.monotonic() < deadline and t.is_alive():
                waiter = admin.execute(text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                                       {"h": holder_pid}).scalar()
                if waiter is not None:
                    relation = admin.execute(text(
                        "SELECT relation::regclass::text FROM pg_locks WHERE pid = :w AND locktype = 'tuple'"),
                        {"w": waiter}).scalar()
                admin.rollback()
                time.sleep(0.02)
        assert relation == "catalog_provision", relation  # it took the version, then queued at the provision
        holder.execute(text("UPDATE catalog_provision SET duty_bearer = :t WHERE provision_id = :p"), {"t": TBD, "p": pid})
        holder.commit()
    t.join(60)
    assert not t.is_alive()
    _refused(out["verify"], 409, "PROVISIONS_NOT_REVIEWED")  # the committed content was checked, not an earlier read
    after = _state(rv_id, pid)
    assert (after["requirement"], after["provision"], after["verify_audits"]) == ("REVIEW_REQUIRED", "REVIEW_REQUIRED", 0)
    assert after["record_seq"] == before["record_seq"] and after["outbox"] == before["outbox"]


def test_an_edit_arriving_while_verification_holds_only_the_version_lock_queues_there_and_nothing_deadlocks(
        client, pg, monkeypatch):
    """TASK-037A, the interleaving in which the reverse lock order deadlocks. The verification has locked the requirement
    version and not yet its provisions when the edit arrives. An edit that locked its provision first would hold it while
    waiting for the version, and the verification's next step (locking its provisions) would close the cycle: PostgreSQL
    would abort one transaction with SQLSTATE 40P01 (a 500). With the established order the edit queues at the version
    holding no provision lock, the verification completes, and the edit then finds the version VERIFIED and is refused."""
    r = _race(client, monkeypatch, first="verify", hold="after_version_lock", edit_body=REVIEWED_EDIT)
    assert r["db_errors"] == [], r["db_errors"]  # PostgreSQL reported no deadlock (40P01) and no other error
    assert (r["first"].status_code, r["second"].status_code) == (200, 409), (r["first"].text, r["second"].text)
    _refused(r["second"], 409, "PROVISION_NOT_EDITABLE")
    assert r["blocked"] and r["relation"] == "catalog_requirement_version"  # it queued at the version lock
    assert r["second_provision_locks"] == 0  # holding no provision lock while it waited: no cycle could form
    after = r["after"]
    assert (after["requirement"], after["provision"], after["reviewed_by"]) == ("VERIFIED", "VERIFIED", LEGAL)
    assert after["content"] == r["before"]["content"]  # the verified content stands; the refused edit changed nothing
    assert (after["verify_audits"], after["revise_audits"]) == (1, 0)
    assert after["record_seq"] == r["before"]["record_seq"] + 1 and after["outbox"] == r["before"]["outbox"]


# --------------------------------------------------------------------------- sequential (SQLite and PostgreSQL)
def test_a_verified_requirement_refuses_a_later_edit_and_the_refusal_writes_nothing(client):
    rv_id, _, pid = _requirement(client)
    assert _verify(client, rv_id).status_code == 200
    before = db_fingerprint()
    _refused(_edit(client, pid, BACK_TO_TBD), 409, "PROVISION_NOT_EDITABLE")
    assert db_fingerprint() == before


def test_an_edit_back_to_a_proposal_blocks_verification_and_the_refusal_writes_nothing(client):
    rv_id, _, pid = _requirement(client)
    assert _edit(client, pid, BACK_TO_TBD).status_code == 200
    before = db_fingerprint()
    _refused(_verify(client, rv_id), 409, "PROVISIONS_NOT_REVIEWED")
    assert db_fingerprint() == before
    assert _state(rv_id, pid)["requirement"] == "REVIEW_REQUIRED"


def test_verification_marks_verified_exactly_the_content_it_checked_and_writes_no_outbox_event(client):
    rv_id, first, pid = _requirement(client)
    start = _state(rv_id, pid)
    edited = _edit(client, pid, REVIEWED_EDIT)
    assert edited.status_code == 200 and edited.json()["lifecycle"] == "REVIEW_REQUIRED"
    verified = _verify(client, rv_id)
    assert verified.status_code == 200 and verified.json()["lifecycle"] == "VERIFIED"
    end = _state(rv_id, pid)
    assert (end["provision"], end["content"]) == ("VERIFIED", _content(REVIEWED_EDIT))
    assert _state(rv_id, first)["provision"] == "VERIFIED"  # every provision of the version, the unedited one too
    assert (end["verify_audits"], end["revise_audits"]) == (1, 1)
    assert end["record_seq"] == start["record_seq"] + 2 and end["outbox"] == start["outbox"]


def test_an_unknown_provision_or_requirement_is_not_found_and_writes_nothing(client):
    before = db_fingerprint()
    r = _edit(client, "no-such-provision", REVIEWED_EDIT)
    assert r.status_code == 404 and r.json()["detail"] == "provision not found"
    r = _verify(client, "no-such-requirement")
    assert r.status_code == 404 and r.json()["detail"] == "requirement version not found"
    assert db_fingerprint() == before


def test_organisation_principals_can_neither_edit_nor_verify_catalogue_content(client, org):
    rv_id, _, pid = _requirement(client)
    before = db_fingerprint()
    assert _edit(client, pid, BACK_TO_TBD, actor=ORG_CCO).status_code == 403
    assert _verify(client, rv_id, actor=ORG_CCO).status_code == 403
    assert db_fingerprint() == before  # the denial audit rows are excluded by db_fingerprint, every other write counted
    assert _state(rv_id, pid)["requirement"] == "REVIEW_REQUIRED"
