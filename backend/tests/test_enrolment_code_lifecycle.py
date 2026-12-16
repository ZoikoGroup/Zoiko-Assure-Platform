"""Security-key enrolment codes: only the latest code of a principal and purpose works (A7, 16 December 2026).

A7 of the CTO response of 14 December 2026, as the task brief of 16 December authorised: issue a new code "and
invalidate all previous unused codes for that principal and purpose in one serialized transaction"; "a resend invalidates
its predecessor". Before: every code stayed valid until used, revoked or expired, and two operators (or an approver and
an operator) issuing at once each left a live code.

Now (app/enrolment.py): issue_code takes the principal's enrolment lock (the lock key enrolment takes before it reads a
code, app/step_up.py) before it reads anything, and take_code refuses a code once a later one exists for the same
principal and purpose (CODE_SUPERSEDED). The runtime role may not write revoked_at (migration 0017), so a superseded code
is recognised by the later row the same serialised issuance inserts; the issuing record names the codes it supersedes.
The lifetime (DEFAULT_MINUTES) is unchanged: A7 states 15 minutes only as a proposed default.

Kept as before (tests/test_enrolment_security.py): a code is used once (s5), refused once expired (s4) or revoked (s5),
bound to its principal (s6), and two enrolments racing with one code enrol one key (s11).
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, text

from test_enrolment_security import (OPTIONS, RECOVERY, _approve, _codes_of, _enrol_with, _error, _first_key_options,
                                     _register)
from test_step_up_webauthn import SoftKey, _actions, _code, _enrol, _failures, _keys, _step_up, _super_admin, pg  # noqa: F401

INSERT_CODE = re.compile(r"^\s*INSERT INTO auth_enrolment_code\b")
ENROLMENT_LOCK = "|webauthn-enrolment|"
SEQUENCE = re.compile(r"^\s*UPDATE platform_record_sequence\b|FROM platform_record_sequence\b.*FOR UPDATE", re.S)


def _issued_reasons(actor_id: str) -> list[str]:
    return [reason for _, reason in _actions(actor_id, "auth.enrolment_code_issued")]


def _live(actor_id: str) -> list:
    from app.db import AdminSession
    from app.enrolment import platform_accounts
    with AdminSession() as db:
        return {x["actor_id"]: x for x in platform_accounts(db)}[actor_id]["live_codes"]


# ============================================================================================ replacement (both databases)
def test_a_new_code_supersedes_the_earlier_unused_one(client):
    """Two first-key codes for one keyless Super Admin: the earlier is refused at options and at registration
    (CODE_SUPERSEDED, the same answer as any invalid code), the later enrols the key once, and the issuing record names
    the code it superseded. Only the later code is listed as live."""
    sa = _super_admin(client)
    first = _code(sa)
    second = _code(sa)
    rows = _codes_of(sa["id"])
    assert len(rows) == 2 and _live(sa["id"]) == [(rows[1].code_id, "FIRST_KEY")]
    assert _issued_reasons(sa["id"])[-1].endswith(f"; supersedes code {rows[0].code_id}")
    r = _first_key_options(client, sa, first)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    o = _first_key_options(client, sa, second)
    assert o.status_code == 200, o.text
    r = _register(client, sa, o.json(), SoftKey(), enrolment_code=first)  # a valid challenge, the superseded code
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID") and _keys(sa["id"]) == []
    _enrol_with(client, sa, second)
    r = _first_key_options(client, sa, second)  # spent
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    r = _first_key_options(client, sa, first)  # still superseded, never revived
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID") and len(_keys(sa["id"])) == 1
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_SUPERSEDED", "CODE_SUPERSEDED",
                                                                "CODE_ALREADY_USED", "CODE_SUPERSEDED"]
    assert _live(sa["id"]) == []


def test_revoking_the_latest_code_does_not_revive_an_earlier_one(client):
    """The operator withdraws the latest code: the earlier one stays superseded, the withdrawn one is revoked; a new
    code then works."""
    from app.enrolment import _main
    sa = _super_admin(client)
    first, second = _code(sa), _code(sa)
    latest = _codes_of(sa["id"])[1]
    assert _main(["revoke", "--code-id", latest.code_id, "--issued-by", "Alice Operator", "--reason", "Wrong person"]) == 0
    for code in (first, second):
        r = _first_key_options(client, sa, code)
        assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_SUPERSEDED", "CODE_REVOKED"]
    assert _live(sa["id"]) == []
    _enrol_with(client, sa, _code(sa))
    assert len(_keys(sa["id"])) == 1


def test_a_recovery_code_from_an_approval_is_superseded_by_a_later_one(client):
    """A recovery code handed out by an approving Super Admin (issued under the runtime role) is superseded by a later
    recovery code for the same principal (here the operator's emergency code): the approved one is refused, the later
    one recovers."""
    victim = _super_admin(client)
    _enrol(client, victim, label="Lost key")
    approver = _super_admin(client)
    approver_key = _enrol(client, approver)
    assert _step_up(client, approver, approver_key).status_code == 200
    r = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost my key on a flight"})
    assert r.status_code == 201, r.text
    r = _approve(client, approver, approver_key, r.json()["request_id"])
    assert r.status_code == 200, r.text
    approved = r.json()["recovery_code"]
    emergency = _code(victim, "RECOVERY")
    assert _issued_reasons(victim["id"])[-1].endswith(f"; supersedes code {r.json()['code_id']}")
    o = client.post(OPTIONS, headers=victim["headers"], json={"enrolment_code": approved})
    assert (o.status_code, _error(o)) == (400, "ENROLMENT_CODE_INVALID")
    _enrol_with(client, victim, emergency)
    assert [k.label for k in _keys(victim["id"]) if k.revoked_at is None] == [None]  # the lost key replaced


# ============================================================================ issuance order, not the issuing clock
def _order_case(client, monkeypatch, clock_at_second) -> None:
    """Two first-key codes; the second issued with the issuing host's clock reading `clock_at_second(real now)`. The
    second must be the only working code, recorded once each, and the first must never work again."""
    from app import enrolment
    from app.enrolment import canonical, code_hash
    sa = _super_admin(client)
    real = enrolment._now
    first = _code(sa)
    monkeypatch.setattr(enrolment, "_now", lambda: clock_at_second(real()))
    second = _code(sa)
    monkeypatch.setattr(enrolment, "_now", real)
    rows = {r.code_hash: r for r in _codes_of(sa["id"])}
    old, new = rows[code_hash(canonical(first))], rows[code_hash(canonical(second))]
    assert new.created_at > old.created_at
    reasons = _issued_reasons(sa["id"])
    assert len(reasons) == 2 and reasons[-1].endswith(f"; supersedes code {old.code_id}")
    assert _live(sa["id"]) == [(new.code_id, "FIRST_KEY")]
    r = _first_key_options(client, sa, first)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    _enrol_with(client, sa, second)
    r = _first_key_options(client, sa, first)  # never valid again
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_SUPERSEDED", "CODE_SUPERSEDED"]
    assert len(_actions(sa["id"], "auth.mfa_enrolled")) == 1 and len(_keys(sa["id"])) == 1


def test_the_later_issuance_wins_when_the_issuing_clock_is_behind(client, monkeypatch):
    """The second code is issued on a clock two minutes behind the first issuer's (a clock step back, or the operator
    command on a host behind the API's): the second is still the later code, the only one that works."""
    _order_case(client, monkeypatch, lambda now: now - timedelta(minutes=2))


def test_the_later_issuance_wins_when_the_clock_reads_the_same_instant(client, monkeypatch):
    """Both codes are issued while the clock reads the same instant (a coarse clock): the second is the later code."""
    from app import enrolment
    frozen = enrolment._now()
    _order_case(client, monkeypatch, lambda now: frozen)


def test_codes_with_equal_creation_times_from_before_have_exactly_one_latest(client):
    """Two unused codes with the same created_at (only possible for codes issued before 16 December 2026) are ordered by
    code_id: exactly one of them works, the other is superseded."""
    from app.db import AdminSession
    from app.enrolment import code_hash, new_code
    from app.models import AuthEnrolmentCode
    sa = _super_admin(client)
    at = datetime.now(timezone.utc)
    codes = [new_code(), new_code()]
    with AdminSession() as db:
        rows = [AuthEnrolmentCode(actor_id=sa["id"], purpose="FIRST_KEY", code_hash=code_hash(c),
                                  issued_by="operator before 16 December", reason="Issued before the ordering fix",
                                  created_at=at, expires_at=at + timedelta(minutes=30)) for c in codes]
        db.add_all(rows)
        db.flush()
        ids = [r.code_id for r in rows]
        db.commit()
    winner, loser = (codes[0], codes[1]) if ids[0] > ids[1] else (codes[1], codes[0])
    assert _live(sa["id"]) == [(max(ids), "FIRST_KEY")]
    r = _first_key_options(client, sa, loser)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    _enrol_with(client, sa, winner)
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_SUPERSEDED"]


# ============================================================================ serialised issuance (PostgreSQL only)
class _HoldIssue:
    """Holds the first issue_code transaction (on the migration-role engine) right after it inserted its code."""

    def __init__(self):
        from app.db import admin_engine
        self.engine, self.held, self.release, self.pid = admin_engine, threading.Event(), threading.Event(), None
        self.threads: list[threading.Thread] = []  # joined before the listener is removed (it may be running)

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        if self.pid is None and INSERT_CODE.search(statement):
            self.pid = conn.connection.driver_connection.info.backend_pid
            self.held.set()
            assert self.release.wait(60)

    def __enter__(self):
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *exc):
        self.release.set()
        for t in self.threads:
            t.join(60)
        event.remove(self.engine, "after_cursor_execute", self._after)


def _waiting_for_advisory(holder: int, alive) -> int | None:
    """The backend PostgreSQL reports blocked by `holder` while it waits for an advisory lock, once there is one."""
    import time
    from app.db import AdminSession
    deadline = time.monotonic() + 30
    with AdminSession() as admin:
        while time.monotonic() < deadline and alive():
            pid = admin.execute(text(
                "SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted "
                "AND l.locktype = 'advisory' WHERE :h = ANY(pg_blocking_pids(a.pid))"), {"h": holder}).scalar()
            if pid:
                return pid
            admin.rollback()
            time.sleep(0.01)
    return None


def _issue_in_thread(who: dict, out: dict, key: str):
    def run():
        try:
            out[key] = _code(who)
        except Exception as e:  # noqa: BLE001 (the refusal is the result under test)
            out[key] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_two_codes_issued_at_once_leave_one_working_code(client, pg):
    """Two operators issue a first-key code for the same account at the same moment: the second waits for the first at
    the principal's enrolment lock (pg_locks: advisory), then supersedes it. One code works."""
    sa = _super_admin(client)
    out: dict = {}
    with _HoldIssue() as hold:
        a = _issue_in_thread(sa, out, "a")
        hold.threads.append(a)
        assert hold.held.wait(60)
        b = _issue_in_thread(sa, out, "b")
        hold.threads.append(b)
        assert _waiting_for_advisory(hold.pid, b.is_alive), "the second issuance did not wait for the first"
    a.join(60)
    b.join(60)
    assert isinstance(out["a"], str) and isinstance(out["b"], str)
    first, latest = _codes_of(sa["id"])
    assert _issued_reasons(sa["id"])[-1].endswith(f"; supersedes code {first.code_id}")
    assert _live(sa["id"]) == [(latest.code_id, "FIRST_KEY")]
    r = _first_key_options(client, sa, out["a"])
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    _enrol_with(client, sa, out["b"])


@pytest.mark.parametrize("first", ["redemption", "issuance"])
def test_issuance_and_redemption_run_one_after_the_other(client, pg, monkeypatch, first):
    """REDEMPTION first: an enrolment with code 1 is held after reading its code; an operator issuing code 2 waits at the
    principal's enrolment lock; the key is enrolled, and the issuance is then refused (the account has a key now), so
    no second live code is left. ISSUANCE first: issuing code 2 is held after its insert; an enrolment with code 1 waits
    at the lock and is then refused as superseded; code 2 enrols the key."""
    import app.step_up as su
    sa = _super_admin(client)
    code1 = _code(sa)
    options = _first_key_options(client, sa, code1)
    assert options.status_code == 200, options.text
    out: dict = {}
    if first == "redemption":
        held, release, state = threading.Event(), threading.Event(), {}
        real = su.take_code

        def hold(db, **kw):
            found = real(db, **kw)
            if not held.is_set():
                state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
                held.set()
                assert release.wait(60)
            return found
        monkeypatch.setattr(su, "take_code", hold)
        t = threading.Thread(target=lambda: out.update(r=_register(client, sa, options.json(), SoftKey(),
                                                                    enrolment_code=code1)), daemon=True)
        t.start()
        try:
            assert held.wait(60)
            b = _issue_in_thread(sa, out, "code2")
            waited = _waiting_for_advisory(state["pid"], b.is_alive)
        finally:
            release.set()
        t.join(60)
        b.join(60)
        assert waited, "the issuance did not wait for the enrolment"
        assert out["r"].status_code == 201, out["r"].text
        assert "already has a security key" in str(out["code2"])  # refused after the enrolment, nothing issued
        assert len(_codes_of(sa["id"])) == 1 and _live(sa["id"]) == [] and len(_keys(sa["id"])) == 1
    else:
        with _HoldIssue() as hold_issue:
            b = _issue_in_thread(sa, out, "code2")
            hold_issue.threads.append(b)
            assert hold_issue.held.wait(60)
            t = threading.Thread(target=lambda: out.update(r=_register(client, sa, options.json(), SoftKey(),
                                                                        enrolment_code=code1)), daemon=True)
            t.start()
            hold_issue.threads.append(t)
            waited = _waiting_for_advisory(hold_issue.pid, t.is_alive)
        b.join(60)
        t.join(60)
        assert waited, "the enrolment did not wait for the issuance"
        assert (out["r"].status_code, _error(out["r"])) == (400, "ENROLMENT_CODE_INVALID") and _keys(sa["id"]) == []
        assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_SUPERSEDED"]
        _enrol_with(client, sa, out["code2"])
        assert len(_keys(sa["id"])) == 1


def test_issuance_and_redemption_take_the_enrolment_lock_before_the_code_and_the_record_sequence(client, pg):
    """As PostgreSQL receives the statements: issuing takes the principal's enrolment lock, then writes the code, then
    takes the record sequence (its audit record); redeeming takes the same lock, then the code row, then the record
    sequence. One order, so neither can wait for the other in a circle."""
    from app.db import admin_engine, engine
    sa = _super_admin(client)

    def trace(eng, call):
        taken: list[str] = []

        def seen(conn, cursor, statement, parameters, context, executemany):
            kind = ("enrolment lock" if "pg_advisory_xact_lock(" in statement and ENROLMENT_LOCK in str(parameters)
                    else "code" if (INSERT_CODE.search(statement)
                                    or re.search(r"FROM auth_enrolment_code\b.*FOR UPDATE", statement, re.S))
                    else "record sequence" if SEQUENCE.search(statement) else None)
            if kind and kind not in taken:
                taken.append(kind)
        event.listen(eng, "before_cursor_execute", seen)
        try:
            result = call()
        finally:
            event.remove(eng, "before_cursor_execute", seen)
        return taken, result

    issued, code = trace(admin_engine, lambda: _code(sa))
    assert issued == ["enrolment lock", "code", "record sequence"]
    o = _first_key_options(client, sa, code)
    redeemed, r = trace(engine, lambda: _register(client, sa, o.json(), SoftKey(), enrolment_code=code))
    assert r.status_code == 201, r.text
    assert redeemed == ["enrolment lock", "code", "record sequence"]
