"""Commercial Estate C0.3 Scope B, stage S2: migration 0023 below the API (PostgreSQL only, except the first test).

Everything here runs as the runtime role (assure_app via assure_app_rw), with contexts signed exactly as the API signs
them (migration 0007), against the policies and trigger that migration 0023 adds. What is proved:

  * without the signed ``commercial_access`` capability, from an organisation context or under system scope, no
    commercial staff grant, closure or history event can be written;
  * with it, a verified ACTIVE HUMAN staff operator grants one of the five commercial roles, at PLATFORM scope, to another
    ACTIVE HUMAN staff account, starting now and ending within 90 days, in its own name; any other role, recipient,
    operator, period or row shape is refused;
  * a grant changes once, ACTIVE to REVOKED, by another staff operator under the capability, recording who and when and
    ending no later than now; nothing re-activates or extends it, the migration role included (trigger);
  * the lock-only policies (one's own staff rows; a staff account under the capability) lock and never write, alone or
    combined with any other policy (PostgreSQL ORs permissive policies);
  * a history event only in the signed operator's name, for the grant it has just made or closed;
  * fail closed: a missing, forged or replayed context sees and writes nothing;
  * concurrency: a revocation and a commit-time re-check of the grant serialise; grants to one person serialise on the
    account lock; a deactivation and a grant serialise, and the database refuses a grant after a deactivation;
  * migration 0023 upgrades, downgrades to exactly 0022 and upgrades again, leaving every row as it was.

The grant service, its routes and the grantor role are later stages (S3/S4); nothing here goes through the API.
"""
from __future__ import annotations

import importlib.util
import itertools
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from conftest import stamp

TENANT = "tenant-zoiko-group"
CAP = ("commercial_access",)
COMMERCIAL = ("COMMERCIAL_OPERATIONS", "COMMERCIAL_APPROVER", "FINANCE_CONTROLLER", "PARTNER_MANAGER",
              "COMMERCIAL_AUDITOR")
TAG = secrets.token_hex(3)
GRANTOR, CLOSER, HOLDER, PEER, QUEUE, RACE_A, RACE_B = (
    f"s2-{n}-{TAG}" for n in ("grantor", "closer", "holder", "peer", "queue", "race-a", "race-b"))
OFF, SVC, BOT, ANALYST, ORG, GHOST = (f"s2-{n}-{TAG}" for n in ("off", "svc", "bot", "analyst", "org", "ghost"))
MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "versions" / "0023_commercial_staff_role_grants.py"
RLS = "row-level security"
_seq = itertools.count(10 ** 12 + secrets.randbelow(10 ** 9) * 1000)

INSERT = text("INSERT INTO iam_role_assignment (assignment_id, tenant_id, principal_id, role_code, scope_type, scope_id, "
              "valid_from, valid_to, status, source, granted_by, reason, record_seq, recorded_at, revoked_at, "
              "revoked_by, revoke_reason, revoked_record_seq) VALUES (:i, :t, :p, :r, :st, :sid, :vf, :vt, :s, "
              "'S2_PROBE', :g, 'S2 probe', :seq, now(), :ra, :rb, :rr, :rs)")
EVENT = text("INSERT INTO iam_role_assignment_event (event_id, tenant_id, assignment_id, principal_id, event_type, "
             "role_code, scope_type, scope_id, valid_from, valid_to, source, actor_id, reason, authorized_by, "
             "policy_version, record_seq, recorded_at) VALUES (:e, :t, :a, :p, :et, :r, :st, :sid, :vf, :vt, "
             "'S2_PROBE', :actor, 'S2 probe', CAST('[]' AS json), 'za-authz-s2-probe', :seq, now())")
CLOSE = text("UPDATE iam_role_assignment SET status = 'REVOKED', revoked_at = :at, revoked_by = :by, "
             "revoke_reason = 'S2 probe', revoked_record_seq = :seq, valid_to = :vt WHERE assignment_id = :i")
EXTEND = text("UPDATE iam_role_assignment SET valid_to = :vt WHERE assignment_id = :i")
REOPEN = text("UPDATE iam_role_assignment SET status = 'ACTIVE', revoked_at = NULL, revoked_by = NULL, "
              "revoke_reason = NULL, revoked_record_seq = NULL, valid_to = :vt WHERE assignment_id = :i")
SHARE = text("SELECT status FROM iam_role_assignment WHERE assignment_id = :i FOR SHARE")
LOCK_GRANT = text("SELECT status FROM iam_role_assignment WHERE assignment_id = :i FOR UPDATE")
LOCK_ACCOUNT = text("SELECT status FROM org_actor WHERE actor_id = :a FOR UPDATE")
DEACTIVATE = text("UPDATE org_actor SET status = 'DEACTIVATED' WHERE actor_id = :a")


# ------------------------------------------------------------------------------------------------------------ helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _grant(principal: str, grantor: str | None = GRANTOR, **over) -> dict:
    """A commercial grant as the grant service would write it (overridable column by column)."""
    start = _now()
    row = dict(i="s2-" + secrets.token_hex(16), t=None, p=principal, r="COMMERCIAL_AUDITOR", st="PLATFORM", sid=None,
               vf=start, vt=start + timedelta(days=30), s="ACTIVE", g=grantor, seq=next(_seq),
               ra=None, rb=None, rr=None, rs=None)
    row.update(over)
    return row


def _event(row: dict, kind: str, actor: str | None, **over) -> dict:
    ev = dict(e="s2e-" + secrets.token_hex(16), t=row["t"], a=row["i"], p=row["p"], et=kind, r=row["r"], st=row["st"],
              sid=row["sid"], vf=row["vf"], vt=row["vt"], actor=actor, seq=row["seq"])
    ev.update(over)
    return ev


def _closure(row: dict, by: str | None, **over) -> dict:
    at = _now()
    c = dict(i=row["i"], at=at, by=by, seq=next(_seq), vt=max(at, row["vf"]))
    c.update(over)
    return c


def _refused(c, stmt, params, match: str = RLS) -> None:
    """The statement fails with `match`; whatever it did is undone (savepoint), the transaction goes on."""
    sp = c.begin_nested()
    try:
        with pytest.raises(DBAPIError, match=match):
            c.execute(stmt, params)
    finally:
        sp.rollback()


def _reached(c, stmt, params) -> int:
    """How many rows an UPDATE reached (its USING filter), undone afterwards."""
    sp = c.begin_nested()
    try:
        return c.execute(stmt, params).rowcount
    finally:
        sp.rollback()


@contextmanager
def _undone(engine):
    """One transaction, always rolled back."""
    with engine.connect() as c:
        tx = c.begin()
        try:
            yield c
        finally:
            tx.rollback()


def _commit_grant(engine, principal: str, role: str = "COMMERCIAL_AUDITOR", grantor: str = GRANTOR) -> dict:
    """A committed grant and its ASSIGNED event, made through the runtime path under the capability."""
    row = _grant(principal, grantor, r=role)
    with engine.connect() as c, c.begin():
        stamp(c, None, actor=grantor, flags=CAP)
        c.execute(INSERT, row)
        c.execute(EVENT, _event(row, "ASSIGNED", grantor))
    return row


def _blocked(engine, timeout: float = 10.0) -> bool:
    """True once some backend waits for a lock (pg_locks is readable by every role; this cluster is the test's own)."""
    deadline = time.monotonic() + timeout
    with engine.connect() as c:
        while time.monotonic() < deadline:
            waiting = c.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one()
            c.rollback()
            if waiting:
                return True
            time.sleep(0.05)
    return False


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0023", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def pg(client):
    from app.db import IS_POSTGRES, engine
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return engine


@pytest.fixture(scope="module")
def admin(pg):
    from app.db import admin_engine
    return admin_engine


@pytest.fixture(scope="module")
def people(pg):
    """Zoiko staff accounts (tenant_id NULL) of every kind the policies distinguish, and one organisation user."""
    from app.db import AdminSession
    from app.iam import provision_roles
    from app.models import Actor
    accounts = [(a, None, "HUMAN", "ACTIVE") for a in (GRANTOR, CLOSER, HOLDER, PEER, QUEUE, RACE_A, RACE_B, ANALYST)]
    accounts += [(OFF, None, "HUMAN", "DEACTIVATED"), (SVC, None, "SERVICE", "ACTIVE"), (BOT, None, "AGENT", "ACTIVE"),
                 (ORG, TENANT, "HUMAN", "ACTIVE")]
    with AdminSession() as db:
        for actor_id, tenant, kind, status in accounts:
            db.add(Actor(actor_id=actor_id, tenant_id=tenant, actor_type=kind, display_name=f"S2 probe {actor_id}",
                         roles=[], status=status))
        db.flush()
        provision_roles(db, db.get(Actor, ANALYST), ["CONTENT_ANALYST"], source="TEST", reason="S2 lock-only probe")
        db.commit()
    return accounts


# ------------------------------------------------------------------------------------------------ the migration itself
def test_migration_0023_names_exactly_the_application_commercial_roles():
    """Runs everywhere (no database): the role list in the policies is the application's, and the revision chain."""
    from app.security import COMMERCIAL_STAFF_ROLES
    m = _migration()
    assert (m.revision, m.down_revision) == ("0023", "0022")
    assert set(m.COMMERCIAL_ROLES) == set(COMMERCIAL_STAFF_ROLES) == set(COMMERCIAL)
    assert m.CAPABILITY == CAP[0]
    assert m.MAX_GRANT == "2160 hours"  # 90 days of elapsed time


# ------------------------------------------------------------------------------------------------ no capability, no write
def test_without_the_capability_no_commercial_grant_closure_or_event_is_written(pg, people):
    held = _commit_grant(pg, HOLDER)
    attempt = _grant(PEER)
    with _undone(pg) as c:
        _refused(c, INSERT, attempt)  # no context at all
        for actor, flags in ((GRANTOR, ()),          # a verified staff principal without the capability
                             (GRANTOR, ("auth",)),   # another signed capability
                             (None, CAP)):           # the capability with no actor: not a verified platform principal
            stamp(c, None, actor=actor, flags=flags)
            _refused(c, INSERT, attempt)
            _refused(c, EVENT, _event(held, "ASSIGNED", GRANTOR))
            assert _reached(c, CLOSE, _closure(held, actor or CLOSER)) == 0


def test_an_organisation_context_writes_no_commercial_role_and_its_own_roles_as_before(pg, admin, people):
    planted = _grant(ORG, None, t=TENANT, st="TENANT", sid=TENANT, r="FINANCE_CONTROLLER", vt=None)
    with admin.begin() as a:  # a commercial row below the API (migration role), as tests/test_commercial_roles.py plants
        a.execute(INSERT, planted)
    with _undone(pg) as c:
        for flags in ((), CAP):  # the capability gives an organisation context nothing
            stamp(c, TENANT, actor=ORG, flags=flags)
            for role in COMMERCIAL:
                _refused(c, INSERT, _grant(ORG, None, t=TENANT, st="TENANT", sid=TENANT, r=role, vt=None))
                _refused(c, INSERT, _grant(PEER, ORG, r=role))
            assert _reached(c, CLOSE, _closure(planted, ORG)) == 0  # even its own organisation's commercial row
        # an organisation role is written and closed exactly as before migration 0023
        stamp(c, TENANT, actor=ORG)
        own = _grant(ORG, None, t=TENANT, st="TENANT", sid=TENANT, r="CONTROL_OWNER", vt=None)
        c.execute(INSERT, own)
        assert c.execute(CLOSE, _closure(own, ORG)).rowcount == 1


def test_system_scope_gains_nothing_over_commercial_rows(pg, people):
    """System scope passes tenant_isolation for every row; the restrictive guards still hold for commercial rows."""
    held = _commit_grant(pg, HOLDER)
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=("system",))
        _refused(c, INSERT, _grant(PEER))
        _refused(c, EVENT, _event(held, "ASSIGNED", GRANTOR))
        assert _reached(c, CLOSE, _closure(held, GRANTOR)) == 0
        stamp(c, TENANT, actor=ORG, flags=("system",))
        _refused(c, INSERT, _grant(ORG, None, t=TENANT, st="TENANT", sid=TENANT, vt=None))


# ------------------------------------------------------------------------------------------------ the grant
def test_the_capability_lets_an_active_staff_operator_grant_each_commercial_role_for_up_to_90_days(pg, people):
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for role in COMMERCIAL:
            row = _grant(HOLDER, r=role)
            c.execute(INSERT, row)
            c.execute(EVENT, _event(row, "ASSIGNED", GRANTOR))
        start = _now()
        c.execute(INSERT, _grant(PEER, vf=start, vt=start + timedelta(hours=2160)))  # exactly 90 days
        c.execute(INSERT, _grant(PEER, vf=start, vt=start + timedelta(seconds=1)))   # the shortest
        held = set(c.execute(text("SELECT role_code FROM iam_role_assignment WHERE principal_id = :p "
                                  "AND status = 'ACTIVE'"), {"p": HOLDER}).scalars())
        assert set(COMMERCIAL) <= held


@pytest.mark.parametrize("role", ["SUPER_ADMIN", "CONNECTOR_CERTIFICATION_MANAGER", "CONTENT_ANALYST",
                                  "ENCODING_ENGINEER", "CONTENT_LEGAL_REVIEWER", "CONTENT_RELEASE_MANAGER",
                                  "TENANT_OWNER", "CCO", "COMMERCIAL_ACCESS_ADMINISTRATOR", "BILLING_ADMINISTRATOR",
                                  "commercial_auditor", "COMMERCIAL_AUDITOR ", ""])
def test_no_other_role_code_is_granted_through_the_capability(pg, people, role):
    """Non-commercial roles, the (not yet approved) grantor and billing role names, and near-misses."""
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        _refused(c, INSERT, _grant(PEER, r=role))


def test_the_grant_names_the_signed_operator_who_must_be_an_active_human_staff_account(pg, people):
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for named in (CLOSER, None, GHOST):  # the grant names someone other than the signed operator
            _refused(c, INSERT, _grant(PEER, named))
        for operator in (OFF, SVC, BOT, GHOST):  # deactivated, service, agent, no such account
            stamp(c, None, actor=operator, flags=CAP)
            _refused(c, INSERT, _grant(PEER, operator))
        stamp(c, TENANT, actor=ORG, flags=CAP)  # an organisation user under the capability
        _refused(c, INSERT, _grant(PEER, ORG))


def test_no_one_grants_a_commercial_role_to_themselves(pg, people):
    with _undone(pg) as c:
        for actor in (GRANTOR, HOLDER):
            stamp(c, None, actor=actor, flags=CAP)
            _refused(c, INSERT, _grant(actor, actor))


def test_only_an_active_human_staff_account_receives_a_commercial_role(pg, people):
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for principal in (OFF, SVC, BOT, ORG, GHOST):  # deactivated, service, agent, organisation user, no account
            _refused(c, INSERT, _grant(principal))


def test_a_grant_has_an_end_at_most_90_days_after_its_start(pg, people):
    start = _now()
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for end in (None, start, start + timedelta(hours=2160, seconds=1), start + timedelta(days=91),
                    start + timedelta(days=3650)):
            _refused(c, INSERT, _grant(PEER, vf=start, vt=end))
        # an end before the start: refused by the policy (PostgreSQL checks RLS before constraints on INSERT) and by
        # ck_iam_role_assignment_period behind it
        _refused(c, INSERT, _grant(PEER, vf=start, vt=start - timedelta(seconds=1)), match=f"{RLS}|check constraint")


def test_a_grant_starts_now(pg, people):
    now = _now()
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for start in (now - timedelta(minutes=6), now - timedelta(hours=1), now - timedelta(days=30),
                      now + timedelta(minutes=6), now + timedelta(days=1)):
            _refused(c, INSERT, _grant(PEER, vf=start, vt=start + timedelta(days=1)))
        within = now + timedelta(minutes=4)  # the API's 5-minute clock skew is tolerated
        c.execute(INSERT, _grant(PEER, vf=within, vt=within + timedelta(days=1)))


def test_a_grant_is_written_active_and_open(pg, people):
    at = _now()
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        for over in (dict(s="REVOKED"), dict(ra=at), dict(rb=GRANTOR), dict(rr="closed at birth"),
                     dict(rs=next(_seq))):
            _refused(c, INSERT, _grant(PEER, **over))


# ------------------------------------------------------------------------------------------------ closure only
def test_another_staff_operator_closes_an_active_grant_once_recording_who_and_when(pg, people):
    held = _commit_grant(pg, PEER, role="PARTNER_MANAGER")
    with _undone(pg) as c:
        stamp(c, None, actor=CLOSER, flags=CAP)
        _refused(c, CLOSE, _closure(held, GRANTOR))  # recorded in someone else's name
        _refused(c, EXTEND, {"i": held["i"], "vt": held["vt"] + timedelta(days=30)},
                 match="only an ACTIVE grant can change")  # extended in place
        _refused(c, CLOSE, _closure(held, CLOSER, vt=held["vt"]), match="never extends")  # closed but still running
        _refused(c, CLOSE, _closure(held, CLOSER, at=_now() - timedelta(days=1)), match="records who")  # back-dated
        done = _closure(held, CLOSER)
        assert c.execute(CLOSE, done).rowcount == 1
        c.execute(EVENT, _event(held, "REVOKED", CLOSER, seq=done["seq"], vt=done["vt"]))
        assert _reached(c, CLOSE, _closure(held, CLOSER)) == 0  # closed once: out of reach afterwards


def test_nothing_reactivates_or_extends_a_commercial_grant_not_even_the_migration_role(pg, admin, people):
    held = _commit_grant(pg, PEER, role="FINANCE_CONTROLLER")
    closed = _commit_grant(pg, PEER, role="COMMERCIAL_OPERATIONS")
    with pg.connect() as c, c.begin():
        stamp(c, None, actor=CLOSER, flags=CAP)
        assert c.execute(CLOSE, _closure(closed, CLOSER)).rowcount == 1
    later = _now() + timedelta(days=365)
    with _undone(pg) as c:  # the runtime role under the capability: a closed grant is out of reach
        stamp(c, None, actor=CLOSER, flags=CAP)
        assert _reached(c, REOPEN, {"i": closed["i"], "vt": later}) == 0
        _refused(c, EXTEND, {"i": held["i"], "vt": later}, match="only an ACTIVE grant can change")
    with _undone(admin) as a:  # the migration role passes every policy (migrator_all); the trigger still holds
        _refused(a, REOPEN, {"i": closed["i"], "vt": later}, match="only an ACTIVE grant can change")
        _refused(a, EXTEND, {"i": closed["i"], "vt": closed["vf"]}, match="only an ACTIVE grant can change")
        _refused(a, EXTEND, {"i": held["i"], "vt": later}, match="only an ACTIVE grant can change")
        _refused(a, CLOSE, _closure(held, CLOSER, vt=later), match="never extends")
        # every other role's rows are as before: the migration role may still change their closure columns
        analyst = a.execute(text("SELECT assignment_id FROM iam_role_assignment WHERE principal_id = :p"),
                            {"p": ANALYST}).scalar_one()
        assert a.execute(EXTEND, {"i": analyst, "vt": later}).rowcount == 1


# ------------------------------------------------------------------------------------------------ lock-only policies
def test_the_lock_only_policies_lock_and_never_write_alone_or_combined(pg, people):
    held = _commit_grant(pg, HOLDER, role="COMMERCIAL_APPROVER")
    other = _commit_grant(pg, PEER, role="COMMERCIAL_APPROVER")
    with _undone(pg) as c:
        stamp(c, None, actor=HOLDER)  # without the capability, someone else's grant is not even lockable
        assert c.execute(SHARE, {"i": other["i"]}).first() is None
        for flags in ((), CAP):  # the holder, without and with the capability (with it, the close path is in reach too)
            stamp(c, None, actor=HOLDER, flags=flags)
            assert c.execute(SHARE, {"i": held["i"]}).scalar_one() == "ACTIVE"       # its own grant: lockable
            assert c.execute(LOCK_GRANT, {"i": held["i"]}).scalar_one() == "ACTIVE"
            _refused(c, CLOSE, _closure(held, HOLDER))                                # self_lock USING + close CHECK
            _refused(c, text("UPDATE iam_role_assignment SET revoke_reason = 'x' WHERE assignment_id = :i"),
                     {"i": held["i"]}, match="only an ACTIVE grant can change")
        stamp(c, None, actor=ANALYST)  # a non-commercial staff role: lockable, not writable
        analyst = c.execute(text("SELECT assignment_id FROM iam_role_assignment WHERE principal_id = :p"),
                            {"p": ANALYST}).scalar_one()
        assert c.execute(SHARE, {"i": analyst}).scalar_one() == "ACTIVE"
        _refused(c, CLOSE, _closure({"i": analyst, "vf": _now() - timedelta(days=1)}, ANALYST))
        _refused(c, EXTEND, {"i": analyst, "vt": _now()})
        stamp(c, TENANT, actor=ORG)  # an organisation context reaches no staff row
        assert c.execute(SHARE, {"i": held["i"]}).first() is None


def test_the_recipient_lock_locks_a_staff_account_under_the_capability_and_never_writes_it(pg, people):
    read = text("SELECT status FROM org_actor WHERE actor_id = :a")
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR)  # without the capability: readable, neither lockable nor writable
        assert c.execute(read, {"a": HOLDER}).scalar_one() == "ACTIVE"
        assert c.execute(LOCK_ACCOUNT, {"a": HOLDER}).first() is None
        assert _reached(c, DEACTIVATE, {"a": HOLDER}) == 0
        stamp(c, None, actor=GRANTOR, flags=CAP)  # with it: lockable, still not writable
        assert c.execute(LOCK_ACCOUNT, {"a": HOLDER}).scalar_one() == "ACTIVE"
        _refused(c, DEACTIVATE, {"a": HOLDER})
        _refused(c, text("UPDATE org_actor SET tenant_id = :t WHERE actor_id = :a"), {"a": HOLDER, "t": TENANT})
        _refused(c, text("UPDATE org_actor SET roles = CAST('[\"SUPER_ADMIN\"]' AS json) WHERE actor_id = :a"),
                 {"a": HOLDER})
        stamp(c, TENANT, actor=ORG, flags=CAP)  # an organisation context: staff accounts out of reach
        assert c.execute(LOCK_ACCOUNT, {"a": HOLDER}).first() is None


# ------------------------------------------------------------------------------------------------ history events
def test_a_history_event_names_the_signed_operator_and_the_grant_it_has_just_made_or_closed(pg, people):
    with _undone(pg) as c:
        stamp(c, None, actor=GRANTOR, flags=CAP)
        row = _grant(HOLDER, r="COMMERCIAL_OPERATIONS")
        c.execute(INSERT, row)
        _refused(c, EVENT, _event(row, "ASSIGNED", CLOSER))      # in someone else's name
        for wrong in (dict(seq=next(_seq)),                      # not that grant's record sequence
                      dict(a="s2-" + secrets.token_hex(16)),     # no such grant
                      dict(p=PEER),                              # another person
                      dict(r="COMMERCIAL_APPROVER"),             # another role
                      dict(et="REVOKED"),                        # the grant is not closed
                      dict(et="EXPIRED"), dict(et="RENEWED")):   # no other event type
            _refused(c, EVENT, _event(row, "ASSIGNED", GRANTOR, **wrong))
        c.execute(EVENT, _event(row, "ASSIGNED", GRANTOR))
        stamp(c, None, actor=CLOSER, flags=CAP)
        _refused(c, EVENT, _event(row, "ASSIGNED", CLOSER))  # CLOSER did not make it
        done = _closure(row, CLOSER)
        c.execute(CLOSE, done)
        _refused(c, EVENT, _event(row, "REVOKED", GRANTOR, seq=done["seq"]))  # not the operator who closed it
        c.execute(EVENT, _event(row, "REVOKED", CLOSER, seq=done["seq"], vt=done["vt"]))
        stamp(c, None, actor=CLOSER)  # and nothing without the capability
        _refused(c, EVENT, _event(row, "REVOKED", CLOSER, seq=done["seq"], vt=done["vt"]))


# ------------------------------------------------------------------------------------------------ fail closed
def test_a_missing_forged_or_replayed_context_sees_and_writes_nothing(pg, people):
    held = _commit_grant(pg, HOLDER)
    grants = text("SELECT count(*) FROM iam_role_assignment WHERE assignment_id = :i")
    accounts = text("SELECT count(*) FROM org_actor WHERE actor_id = :a")
    with _undone(pg) as c:
        assert c.execute(grants, {"i": held["i"]}).scalar_one() == 0  # no context
        assert c.execute(accounts, {"a": HOLDER}).scalar_one() == 0
        _refused(c, INSERT, _grant(PEER))
        stamp(c, TENANT, actor=ORG)  # an organisation
        assert c.execute(grants, {"i": held["i"]}).scalar_one() == 0
        stamp(c, None, actor=GRANTOR)  # a verified staff principal reads it (the grant service's checks rely on this)
        assert c.execute(grants, {"i": held["i"]}).scalar_one() == 1
        nonce = c.execute(text("SELECT assure_context_nonce()")).scalar_one()  # forged: right shape, wrong signature
        c.execute(text("SELECT set_config('app.context', :c, true)"),
                  {"c": f"v1||{GRANTOR}||commercial_access|{nonce}|{'0' * 64}"})
        assert c.execute(grants, {"i": held["i"]}).scalar_one() == 0
        _refused(c, INSERT, _grant(PEER))
    with pg.connect() as c:  # replayed: a context signed for an earlier transaction
        tx = c.begin()
        stamp(c, None, actor=GRANTOR, flags=CAP)
        signed = c.execute(text("SELECT current_setting('app.context')")).scalar_one()
        tx.rollback()
        tx = c.begin()
        c.execute(text("SELECT set_config('app.context', :c, true)"), {"c": signed})
        assert c.execute(grants, {"i": held["i"]}).scalar_one() == 0
        _refused(c, INSERT, _grant(PEER))
        tx.rollback()


# ------------------------------------------------------------------------------------------------ concurrency
def test_a_revocation_and_a_commit_time_recheck_of_the_grant_serialise(pg, people):
    first = _commit_grant(pg, HOLDER, role="PARTNER_MANAGER")
    # 1. The holder's request re-checks its grant first (FOR SHARE, as app/security.py _revalidate_authority does for
    #    organisation principals): the revocation waits for that request to commit.
    with pg.connect() as holder:
        htx = holder.begin()
        stamp(holder, None, actor=HOLDER)
        assert holder.execute(SHARE, {"i": first["i"]}).scalar_one() == "ACTIVE"
        with pg.connect() as c:
            tx = c.begin()
            stamp(c, None, actor=CLOSER, flags=CAP)
            c.execute(text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                c.execute(CLOSE, _closure(first, CLOSER))
            tx.rollback()
        htx.commit()
    with pg.connect() as c, c.begin():  # once it has committed, the revocation goes through
        stamp(c, None, actor=CLOSER, flags=CAP)
        assert c.execute(CLOSE, _closure(first, CLOSER)).rowcount == 1
    # 2. The revocation first: the holder's re-check waits for it, then sees REVOKED (and its commit would be refused).
    second = _commit_grant(pg, HOLDER, role="FINANCE_CONTROLLER")
    seen: dict = {}

    def recheck():
        try:
            with pg.connect() as h:
                t = h.begin()
                stamp(h, None, actor=HOLDER)
                h.execute(text("SET LOCAL lock_timeout = '15s'"))
                seen["status"] = h.execute(SHARE, {"i": second["i"]}).scalar_one_or_none()
                t.rollback()
        except Exception as e:  # noqa: BLE001 - reported to the test thread
            seen["error"] = repr(e)

    with pg.connect() as c:
        tx = c.begin()
        stamp(c, None, actor=CLOSER, flags=CAP)
        assert c.execute(CLOSE, _closure(second, CLOSER)).rowcount == 1
        waiter = threading.Thread(target=recheck)
        waiter.start()
        assert _blocked(pg) and not seen  # the re-check waits on the revocation's row lock
        tx.commit()
    waiter.join(20)
    assert not waiter.is_alive() and seen == {"status": "REVOKED"}


def test_grants_to_one_person_serialise_on_the_account_lock(pg, people):
    with pg.connect() as first:
        tx1 = first.begin()
        stamp(first, None, actor=GRANTOR, flags=CAP)
        assert first.execute(LOCK_ACCOUNT, {"a": QUEUE}).scalar_one() == "ACTIVE"
        first.execute(INSERT, _grant(QUEUE, r="COMMERCIAL_OPERATIONS"))
        with pg.connect() as second:  # a second grant to the same person, by another operator, waits
            tx2 = second.begin()
            stamp(second, None, actor=CLOSER, flags=CAP)
            second.execute(text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                second.execute(LOCK_ACCOUNT, {"a": QUEUE})
            tx2.rollback()
        tx1.commit()
    with pg.connect() as second, second.begin():  # and then decides on what the first one committed
        stamp(second, None, actor=CLOSER, flags=CAP)
        assert second.execute(LOCK_ACCOUNT, {"a": QUEUE}).scalar_one() == "ACTIVE"
        assert second.execute(text("SELECT role_code FROM iam_role_assignment WHERE principal_id = :p AND "
                                   "status = 'ACTIVE'"), {"p": QUEUE}).scalars().all() == ["COMMERCIAL_OPERATIONS"]


def test_a_deactivation_and_a_grant_serialise_and_no_grant_follows_a_deactivation(pg, admin, people):
    # 1. The grant first: a deactivation (operator, migration role) waits until the grant has committed.
    with pg.connect() as g:
        gtx = g.begin()
        stamp(g, None, actor=GRANTOR, flags=CAP)
        assert g.execute(LOCK_ACCOUNT, {"a": RACE_A}).scalar_one() == "ACTIVE"
        with admin.connect() as a:
            atx = a.begin()
            a.execute(text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                a.execute(DEACTIVATE, {"a": RACE_A})
            atx.rollback()
        g.execute(INSERT, _grant(RACE_A))
        gtx.commit()
    with admin.begin() as a:
        assert a.execute(DEACTIVATE, {"a": RACE_A}).rowcount == 1
    # 2. The deactivation first: the grant waits for it, sees DEACTIVATED, and the database refuses the grant even if
    #    the service did not look.
    seen: dict = {}

    def grant():
        try:
            with pg.connect() as g:
                t = g.begin()
                stamp(g, None, actor=GRANTOR, flags=CAP)
                g.execute(text("SET LOCAL lock_timeout = '15s'"))
                seen["status"] = g.execute(LOCK_ACCOUNT, {"a": RACE_B}).scalar_one()
                sp = g.begin_nested()
                try:
                    g.execute(INSERT, _grant(RACE_B))
                    seen["insert"] = "written"
                except DBAPIError as e:
                    seen["insert"] = "refused: " + str(e.orig).splitlines()[0]
                sp.rollback()
                t.rollback()
        except Exception as e:  # noqa: BLE001 - reported to the test thread
            seen["error"] = repr(e)

    with admin.connect() as a:
        atx = a.begin()
        assert a.execute(DEACTIVATE, {"a": RACE_B}).rowcount == 1
        waiter = threading.Thread(target=grant)
        waiter.start()
        assert _blocked(pg) and not seen  # the grant waits on the deactivation's row lock
        atx.commit()
    waiter.join(20)
    assert not waiter.is_alive() and "error" not in seen, seen
    assert seen["status"] == "DEACTIVATED"
    assert seen["insert"].startswith("refused") and RLS in seen["insert"], seen


# ------------------------------------------------------------------------------------------------ upgrade and downgrade
NEW_POLICIES = {
    ("iam_role_assignment", "commercial_grant_insert", "PERMISSIVE", "INSERT"),
    ("iam_role_assignment", "commercial_grant_close", "PERMISSIVE", "UPDATE"),
    ("iam_role_assignment", "platform_rows_self_lock", "PERMISSIVE", "UPDATE"),
    ("iam_role_assignment", "commercial_rows_insert_guard", "RESTRICTIVE", "INSERT"),
    ("iam_role_assignment", "commercial_rows_update_guard", "RESTRICTIVE", "UPDATE"),
    ("iam_role_assignment_event", "commercial_event_insert", "PERMISSIVE", "INSERT"),
    ("iam_role_assignment_event", "commercial_event_insert_guard", "RESTRICTIVE", "INSERT"),
    ("org_actor", "commercial_recipient_lock", "PERMISSIVE", "UPDATE"),
}


def _catalog(conn, schema: str) -> dict:
    """Policies, triggers, functions and every table's privileges (table and column ACLs) in `schema`. Read with that
    schema as the search_path, so expressions deparse the same way every time (names off the path come out qualified)."""
    s = {"s": schema}
    conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
    return {
        "policies": {tuple(r) for r in conn.execute(text(
            "SELECT tablename, policyname, permissive, cmd, array_to_string(roles, ','), coalesce(qual, ''), "
            "coalesce(with_check, '') FROM pg_policies WHERE schemaname = :s"), s)},
        "triggers": {tuple(r) for r in conn.execute(text(
            "SELECT c.relname, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND NOT t.tgisinternal"), s)},
        "functions": {tuple(r) for r in conn.execute(text(
            "SELECT p.proname, pg_get_userbyid(p.proowner), p.prosecdef, coalesce(array_to_string(p.proconfig, ','), "
            "'') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :s"), s)},
        "privileges": {tuple(r) for r in conn.execute(text(
            "SELECT c.relname, coalesce(c.relacl::text, ''), coalesce((SELECT string_agg(a.attname || '=' || "
            "a.attacl::text, ';' ORDER BY a.attname) FROM pg_attribute a WHERE a.attrelid = c.oid "
            "AND a.attacl IS NOT NULL), '') FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relkind = 'r'"), s)},
    }


def _rows(conn, schema: str) -> dict:
    return {t: conn.execute(text(f'SELECT * FROM "{schema}".{t} ORDER BY 1')).all()
            for t in ("org_actor", "iam_role_assignment", "iam_role_assignment_event")}


@pytest.fixture
def schema(admin):
    name = "za_s2_" + secrets.token_hex(4)
    with admin.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{name}"')
    yield name
    with admin.begin() as c:
        c.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')  # this test's throwaway schema only


def test_migration_0023_upgrades_and_downgrades_exactly_and_keeps_every_row(pg, admin, schema):
    from app import migrate
    migrate.upgrade("0022", schema=schema, provision_role=False)
    start = _now() - timedelta(days=1)
    with admin.begin() as c:  # rows that exist before 0023: staff accounts, a content and two commercial grants
        c.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        for aid in ("mig-operator", "mig-holder"):
            c.execute(text("INSERT INTO org_actor (actor_id, tenant_id, actor_type, display_name, roles, status) "
                           "VALUES (:a, NULL, 'HUMAN', :a, CAST('[]' AS json), 'ACTIVE')"), {"a": aid})
        for i, (role, status) in enumerate((("CONTENT_ANALYST", "ACTIVE"), ("COMMERCIAL_AUDITOR", "ACTIVE"),
                                            ("PARTNER_MANAGER", "REVOKED"))):
            closed = status == "REVOKED"
            row = _grant("mig-holder", "mig-operator", i=f"mig-{i}", r=role, s=status, vf=start, seq=i + 1,
                         vt=start + timedelta(hours=1) if closed else start + timedelta(days=30),
                         ra=start + timedelta(hours=1) if closed else None, rb="mig-operator" if closed else None,
                         rr="migrated" if closed else None, rs=i + 100 if closed else None)
            c.execute(INSERT, row)
            c.execute(EVENT, _event(row, "ASSIGNED", "mig-operator", e=f"mig-e-{i}"))
        before_rows, before = _rows(c, schema), _catalog(c, schema)

    up_before, up_after = migrate.upgrade("0023", schema=schema, provision_role=False)
    assert (up_before.revision, up_after.revision) == ("0022", "0023")
    with admin.connect() as c:
        after, after_rows = _catalog(c, schema), _rows(c, schema)
        c.rollback()
    added = after["policies"] - before["policies"]
    assert before["policies"] <= after["policies"]  # no existing policy replaced or changed
    assert {p[:4] for p in added} == NEW_POLICIES and {p[4] for p in added} == {"assure_app_rw"}
    assert {p[:4] for p in added if p[3] == "UPDATE" and p[6] == "false"} == {
        ("iam_role_assignment", "platform_rows_self_lock", "PERMISSIVE", "UPDATE"),
        ("org_actor", "commercial_recipient_lock", "PERMISSIVE", "UPDATE")}  # the two lock-only policies
    (trigger,) = after["triggers"] - before["triggers"]
    assert before["triggers"] <= after["triggers"]
    assert trigger[:3] == ("iam_role_assignment", "lifecycle_commercial_closure", "O")  # enabled, origin
    assert "BEFORE UPDATE" in trigger[3] and "FOR EACH ROW WHEN" in trigger[3] and "old.role_code" in trigger[3]
    assert all(f"'{r}'" in trigger[3] for r in COMMERCIAL) and "assure_commercial_closure_only()" in trigger[3]
    assert after["functions"] - before["functions"] == {
        ("assure_commercial_closure_only", "assure_table_owner", False, "search_path=pg_catalog"),
        ("assure_context_actor", "assure_table_owner", False, "search_path=pg_catalog")}  # no SECURITY DEFINER
    assert after["privileges"] == before["privileges"]  # no grant or revoke anywhere in the schema
    assert after_rows == before_rows

    with _undone(admin) as c:  # the trigger holds in the migrated schema, for the migration role too
        c.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        _refused(c, REOPEN, {"i": "mig-2", "vt": start + timedelta(days=1)}, match="only an ACTIVE grant can change")

    down = migrate.downgrade("0022", confirm=True, schema=schema)
    assert down.revision == "0022"
    with admin.connect() as c:
        assert _catalog(c, schema) == before and _rows(c, schema) == before_rows  # 0022 exactly, every row kept
        c.rollback()
    migrate.upgrade("0023", schema=schema, provision_role=False)
    with admin.connect() as c:
        assert _catalog(c, schema) == after and _rows(c, schema) == before_rows
        c.rollback()
