"""T4-11: rejecting a security-key recovery request needs a confirmation with the rejecting Super Admin's own key.

Before (16 December 2026): POST /auth/webauthn/recovery-requests/{id}/reject needed only manage_organisations and a
signed-in session (app/step_up.py reject_recovery). A copied session token could refuse another Super Admin's recovery,
while approving it and every other platform write needed a security-key confirmation of that one action.

Now the rejection takes the platform's existing per-action confirmation (security review D2, app/step_up.py
consume_action_proof): POST /auth/step-up/action-options for action ``recovery_request.reject`` on the request, with the
exact request body, and the assertion in the X-Step-Up header. It is bound to the principal, the session, the action,
the request and the body, single-use, and expires after CHALLENGE_SECONDS. The route consumes it after it has locked
the request row, the order the approval takes (request row, challenge, key, record sequence), so an approval and a
rejection of one request never wait for each other in a circle. Nothing new about who may reject: another Super Admin
(manage_organisations, D6), never the requester, a request decided once.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from platform_helpers import action_options, b64, body_text, proof, proof_header
from test_account_lifecycle import _audit, _member, _token
from test_authorization import denials
from test_enrolment_security import RECOVERY, _approver, _codes_of, _error, _request_row, _second_session
from test_lock_order_concurrency import Gate, _blocked_by, _waits_for_row_of, deadlocks  # noqa: F401 - fixture
from test_step_up_webauthn import (SoftKey, _actions, _enrol, _failures, _keys, _session_of, _step_up, _super_admin,
                                   pg, relying_party)  # noqa: F401 - fixtures

ACTION, LABEL = "recovery_request.reject", "Reject a security-key recovery request"
REASON = "Could not confirm the requester's identity"
REQUEST_WRITTEN = re.compile(r"^\s*UPDATE auth_recovery_request\b")
KEY_COUNTER_WRITTEN = re.compile(r"^\s*UPDATE auth_webauthn_credential\b")
SEQUENCE = re.compile(r"^\s*UPDATE platform_record_sequence\b|FROM platform_record_sequence\b.*FOR UPDATE", re.S)


# ------------------------------------------------------------------------------------------------------------ helpers
def _pending(client) -> tuple[dict, str]:
    """A Super Admin with a key who asked for recovery: (requester, request_id)."""
    victim = _super_admin(client)
    _enrol(client, victim, label="Lost key")
    r = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost my key on a flight"})
    assert r.status_code == 201, r.text
    return victim, r.json()["request_id"]


def _confirm(client, who: dict, key: SoftKey, request_id: str, reason: str = REASON, **kw) -> str:
    """An X-Step-Up value confirming the rejection of `request_id` with body {"reason": reason}, with `key`."""
    return proof(client, who, ACTION, request_id, key, json={"reason": reason}, **kw)


def _reject(c, who: dict, request_id: str, reason: str = REASON, *, x: str | None = None):
    headers = {**who["headers"], **({"X-Step-Up": x} if x is not None else {})}
    return c.post(f"{RECOVERY}/{request_id}/reject", headers=headers, json={"reason": reason})


def _challenge_id(x: str) -> str:
    return json.loads(base64.urlsafe_b64decode(x + "=" * (-len(x) % 4)))["challenge_id"]


def _challenge(challenge_id: str):
    from app.db import AdminSession
    from app.models import AuthWebauthnChallenge
    with AdminSession() as db:
        return db.get(AuthWebauthnChallenge, challenge_id)


def _refused(r, why: str | None = None) -> None:
    """403 STEP_UP_REQUIRED (nothing presented) or STEP_UP_FAILED, naming this action on this request."""
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert d["error"] == ("STEP_UP_REQUIRED" if why is None else "STEP_UP_FAILED") and d["action"] == ACTION, d


def _unchanged(victim: dict, request_id: str) -> None:
    """The request is still pending and no rejection of it was recorded."""
    assert _request_row(request_id).status == "PENDING"
    assert [r for _, r in _actions(victim["id"], "auth.recovery_rejected") if f"request {request_id};" in r] == []


def _rejected(victim: dict) -> list:
    return _audit("auth.recovery_rejected", victim["id"])


def _confirmations(who: dict) -> list[str]:
    return [reason for _, reason in _actions(who["id"], "auth.step_up_action")]


# ================================================================================================ refusals (both engines)
def test_a_rejection_without_a_confirmation_is_refused_and_changes_nothing(client):
    """The finding: no header (or an empty one) is refused 403 STEP_UP_REQUIRED naming the action and the request, is
    recorded as a refusal, and leaves the request pending. A confirmed rejection then goes through."""
    victim, rid = _pending(client)
    approver, key = _approver(client)
    before = denials(approver["id"])
    for x in (None, ""):
        r = _reject(client, approver, rid, x=x)
        _refused(r)
        assert r.json()["detail"]["subject_id"] == rid
    assert denials(approver["id"]) == before + 2
    _unchanged(victim, rid)
    assert _confirmations(approver) == []
    r = _reject(client, approver, rid, x=_confirm(client, approver, key, rid))
    assert (r.status_code, r.json()["status"]) == (200, "REJECTED"), r.text


def _not_a_proof(client, approver, key, rid):
    return b64(b"not a confirmation"), None


def _signed_by(**kw):
    def make(client, approver, key, rid):
        return _confirm(client, approver, key, rid, **kw), "INVALID_ASSERTION"
    return make


def _unenrolled_key(client, approver, key, rid):
    return _confirm(client, approver, SoftKey(), rid), "UNKNOWN_CREDENTIAL"


def _expired(client, approver, key, rid):
    from app.db import AdminSession
    from app.models import AuthWebauthnChallenge
    x = _confirm(client, approver, key, rid)
    with AdminSession() as db:
        ch = db.get(AuthWebauthnChallenge, _challenge_id(x))
        ch.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    return x, "CHALLENGE_EXPIRED"


FAULTS = {"not-a-confirmation": (_not_a_proof, "UNKNOWN_CHALLENGE"),
          "another-signer": (_signed_by(signer=ec.generate_private_key(ec.SECP256R1())), "INVALID_ASSERTION"),
          "user-not-verified": (_signed_by(uv=False), "INVALID_ASSERTION"),
          "another-origin": (_signed_by(origin="https://evil.example"), "INVALID_ASSERTION"),
          "counter-not-advanced": (_signed_by(advance=0), "INVALID_ASSERTION"),
          "unenrolled-key": (_unenrolled_key, "UNKNOWN_CREDENTIAL"),
          "expired": (_expired, "CHALLENGE_EXPIRED")}


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_an_invalid_or_expired_confirmation_is_refused_spent_and_recorded(client, fault):
    """A confirmation that does not verify is refused 403 STEP_UP_FAILED and changes nothing; the failure is recorded
    by reason class (auth.step_up_failed) and the challenge it answered is spent. A fresh confirmation then works."""
    make, why = FAULTS[fault]
    victim, rid = _pending(client)
    approver, key = _approver(client)
    x, _ = make(client, approver, key, rid)
    _refused(_reject(client, approver, rid, x=x), why)
    _unchanged(victim, rid)
    assert _failures(approver["id"], "auth.step_up_failed") == [why] and _confirmations(approver) == []
    if why != "UNKNOWN_CHALLENGE":
        assert _challenge(_challenge_id(x)).used_at is not None
    r = _reject(client, approver, rid, x=_confirm(client, approver, key, rid))
    assert (r.status_code, r.json()["status"]) == (200, "REJECTED"), r.text


def test_a_confirmation_is_spent_once_and_never_replayed(client):
    """A confirmation is answered once, whatever the outcome: one sent with another reason (BODY_MISMATCH) is spent,
    and the same one sent again with the confirmed reason is refused (CHALLENGE_ALREADY_USED). A confirmation that
    rejected a request cannot reject it again (decided once) nor reject the requester's next request (WRONG_ACTION:
    it names the first)."""
    victim, rid = _pending(client)
    approver, key = _approver(client)
    x = _confirm(client, approver, key, rid, reason=REASON)
    _refused(_reject(client, approver, rid, "Another reason entirely", x=x), "BODY_MISMATCH")
    _refused(_reject(client, approver, rid, REASON, x=x), "CHALLENGE_ALREADY_USED")
    _unchanged(victim, rid)
    good = _confirm(client, approver, key, rid)
    assert _reject(client, approver, rid, x=good).status_code == 200
    r = _reject(client, approver, rid, x=good)
    assert (r.status_code, _error(r)) == (409, "RECOVERY_REQUEST_DECIDED")
    r = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost it, asking again"})
    assert r.status_code == 201, r.text
    again = r.json()["request_id"]
    _refused(_reject(client, approver, again, x=good), "WRONG_ACTION")
    _unchanged(victim, again)
    assert _failures(approver["id"], "auth.step_up_failed") == ["BODY_MISMATCH", "CHALLENGE_ALREADY_USED",
                                                                "WRONG_ACTION"]
    assert len(_rejected(victim)) == 1 and len(_confirmations(approver)) == 1


def test_a_confirmation_of_another_request_action_session_or_person_is_refused(client):
    """Bound to this request, this action, this session and this person: a confirmation of another request or of
    another action is refused (WRONG_ACTION), one of the same person's other session too (WRONG_SESSION), and another
    person's is unknown here (and left untouched for its owner). The approval's own challenge does not confirm a
    rejection, nor a rejection's confirmation an approval."""
    victim, rid = _pending(client)
    other_victim, other_rid = _pending(client)
    approver, key = _approver(client)
    colleague, colleague_key = _approver(client)
    # another request
    _refused(_reject(client, approver, rid, x=_confirm(client, approver, key, other_rid)), "WRONG_ACTION")
    # another action on this very request (an action that names a target of its own kind)
    x = proof(client, approver, "principal.deactivate", rid, key, json={"reason": REASON})
    _refused(_reject(client, approver, rid, x=x), "WRONG_ACTION")
    # the approval's challenge for this request, presented as the rejection's confirmation: not a confirmation at all
    o = client.post(f"{RECOVERY}/{rid}/approval/options", headers=approver["headers"])
    assert o.status_code == 200, o.text
    _refused(_reject(client, approver, rid, x=proof_header(o.json()["challenge_id"], key.get(o.json()))),
             "UNKNOWN_CHALLENGE")
    assert _challenge(o.json()["challenge_id"]).used_at is None  # another kind of challenge: never touched
    # a rejection's confirmation presented to the approval: refused there, nothing issued
    x = _confirm(client, approver, key, rid)
    r = client.post(f"{RECOVERY}/{rid}/approve", headers=approver["headers"],
                    json={"challenge_id": _challenge_id(x), "credential": key.get(o.json()), "reason": REASON})
    assert (r.status_code, _error(r)) == (400, "RECOVERY_APPROVAL_FAILED")
    assert _failures(approver["id"], "auth.recovery_approval_failed") == ["UNKNOWN_CHALLENGE"]
    assert [c for c in _codes_of(victim["id"]) if c.purpose == "RECOVERY"] == []
    # the same person's other session
    elsewhere = _second_session(client, approver)
    assert _step_up(client, elsewhere, key).status_code == 200
    _refused(_reject(client, approver, rid, x=_confirm(client, elsewhere, key, rid)), "WRONG_SESSION")
    # another Super Admin's confirmation: unknown to this one, still usable by its owner
    theirs = _confirm(client, colleague, colleague_key, rid)
    _refused(_reject(client, approver, rid, x=theirs), "UNKNOWN_CHALLENGE")
    _unchanged(victim, rid)
    assert _challenge(_challenge_id(theirs)).used_at is None
    assert _failures(approver["id"], "auth.step_up_failed") == ["WRONG_ACTION", "WRONG_ACTION", "UNKNOWN_CHALLENGE",
                                                                "WRONG_SESSION", "UNKNOWN_CHALLENGE"]
    assert _confirmations(approver) == []
    r = _reject(client, colleague, rid, x=theirs)
    assert (r.status_code, r.json()["decided_by"]) == (200, colleague["id"]), r.text
    _unchanged(other_victim, other_rid)


# ============================================================================================ the rejection (both engines)
def test_a_confirmed_rejection_is_recorded_once_with_its_confirmation(client):
    """The request is rejected by this Super Admin in this session; auth.recovery_rejected is recorded once (as before)
    and auth.step_up_action once, naming the action, the request, the body's digest, the key, the challenge and the
    session. The key's counter advances. A later attempt finds the request decided and records nothing more."""
    victim, rid = _pending(client)
    approver, key = _approver(client)
    sid = _session_of(approver["headers"]).session_id
    x = _confirm(client, approver, key, rid)
    r = _reject(client, approver, rid, x=x)
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["decided_by"], r.json()["decision_reason"]) == ("REJECTED", approver["id"],
                                                                                         REASON)
    row = _request_row(rid)
    assert (row.status, row.decided_by, row.decided_session_id, row.decision_reason) == ("REJECTED", approver["id"],
                                                                                         sid, REASON)
    assert _rejected(victim) == [(approver["id"], None, "PENDING", "REJECTED", f"request {rid}; session {sid}; {REASON}")]
    [enrolled] = _keys(approver["id"])
    digest = hashlib.sha256(body_text(client, {"reason": REASON}).encode()).hexdigest()
    assert _confirmations(approver) == [f"action {ACTION} on {rid}; body sha256 {digest}; credential {enrolled.id}; "
                                        f"challenge {_challenge_id(x)}; session {sid}"]
    assert _challenge(_challenge_id(x)).used_at is not None and enrolled.sign_count == key.counter
    o = client.post(f"{RECOVERY}/{rid}/approval/options", headers=approver["headers"])
    assert (o.status_code, _error(o)) == (409, "RECOVERY_REQUEST_DECIDED")
    late = _confirm(client, approver, key, rid)
    r = _reject(client, approver, rid, x=late)
    assert (r.status_code, _error(r)) == (409, "RECOVERY_REQUEST_DECIDED")
    assert _challenge(_challenge_id(late)).used_at is None  # refused before it was consumed
    assert len(_rejected(victim)) == 1 and len(_confirmations(approver)) == 1


def test_only_a_super_admin_with_a_confirmed_session_may_reject(client):
    """Unchanged: a platform principal without manage_organisations is refused, even with a valid confirmation of its
    own (not consumed), and is never told about confirmations; a Super Admin whose sign-in was not confirmed with a key
    is refused MFA_REQUIRED; no session, 401."""
    victim, rid = _pending(client)
    analyst = _member(None, ["CONTENT_ANALYST"], password="Analyst-pass-123")
    analyst = {"id": analyst["id"], "headers": _token(client, analyst)}
    analyst_key = _enrol(client, analyst)
    x = _confirm(client, analyst, analyst_key, rid)
    r = _reject(client, analyst, rid, x=x)
    assert r.status_code == 403 and "STEP_UP" not in r.text, r.text
    assert _challenge(_challenge_id(x)).used_at is None
    unconfirmed = _super_admin(client)
    _enrol(client, unconfirmed)
    r = _reject(client, unconfirmed, rid)
    assert (r.status_code, _error(r)) == (403, "MFA_REQUIRED")
    r = client.post(f"{RECOVERY}/{rid}/reject", json={"reason": REASON})
    assert r.status_code == 401
    _unchanged(victim, rid)


def test_the_requester_cannot_reject_its_own_request_even_with_its_own_key(client):
    """Unchanged: the requester is refused SELF_APPROVAL_FORBIDDEN (ZA-IAM-001 §18) even with a valid confirmation of
    its own rejection, which is then not consumed."""
    from test_enrolment_security import _two_keys
    victim, first, _ = _two_keys(client)
    r = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost one of them"})
    assert r.status_code == 201, r.text
    rid = r.json()["request_id"]
    before = denials(victim["id"])
    x = _confirm(client, victim, first, rid)
    r = _reject(client, victim, rid, x=x)
    assert (r.status_code, _error(r)) == (403, "SELF_APPROVAL_FORBIDDEN")
    assert denials(victim["id"]) == before + 1
    assert _challenge(_challenge_id(x)).used_at is None and _confirmations(victim) == []
    _unchanged(victim, rid)


def test_a_rejection_that_fails_after_its_confirmation_leaves_nothing_and_can_be_retried(client, monkeypatch):
    """The rejection fails after its confirmation was consumed (here: writing its audit record): everything is rolled
    back, the challenge and the key's counter included, and no confirmation is recorded as used. The same confirmation
    then rejects the request once (it has still authorised nothing), and never twice."""
    import app.step_up as su
    victim, rid = _pending(client)
    approver, key = _approver(client)
    counter = _keys(approver["id"])[0].sign_count
    real, failed = su.audit, []

    def failing(db, **kw):
        if kw.get("action") == "auth.recovery_rejected" and not failed:
            failed.append(True)
            raise RuntimeError("probe: the rejection fails after its confirmation")
        return real(db, **kw)
    monkeypatch.setattr(su, "audit", failing)
    from app.main import app
    api = TestClient(app, raise_server_exceptions=False)
    x = _confirm(client, approver, key, rid)
    r = _reject(api, approver, rid, x=x)
    assert r.status_code == 500 and failed
    _unchanged(victim, rid)
    assert _challenge(_challenge_id(x)).used_at is None and _keys(approver["id"])[0].sign_count == counter
    assert _confirmations(approver) == [] and _failures(approver["id"], "auth.step_up_failed") == []
    r = _reject(api, approver, rid, x=x)
    assert (r.status_code, r.json()["status"]) == (200, "REJECTED"), r.text
    r = _reject(api, approver, rid, x=x)
    assert (r.status_code, _error(r)) == (409, "RECOVERY_REQUEST_DECIDED")
    assert len(_rejected(victim)) == 1 and len(_confirmations(approver)) == 1


def test_the_action_is_registered_shown_and_needs_its_request(client):
    """recovery_request.reject is issued by POST /auth/step-up/action-options like every confirmed action: it names the
    request, and the person is shown the action in words, the request and the reason before the key is asked. The
    route's guard is unchanged (who may call it); the confirmation is checked by the route, as the approval's is."""
    from app.main import ROUTERS
    from app.security import STEP_UP_ACTIONS, STEP_UP_DISPLAY, operations
    assert STEP_UP_ACTIONS[ACTION] == "request_id"
    assert STEP_UP_DISPLAY[ACTION] == (LABEL, (("Reason", "reason"),))
    _, rid = _pending(client)
    approver, _ = _approver(client)
    o = action_options(client, approver, ACTION, rid, body_text(client, {"reason": "Not the requester on the call"}))
    assert o.status_code == 200, o.text
    assert (o.json()["label"], o.json()["target"], o.json()["values"]) == (
        LABEL, {"kind": "Recovery request", "id": rid}, [{"label": "Reason", "value": "Not the requester on the call"}])
    o = action_options(client, approver, ACTION, None, body_text(client, {"reason": REASON}))
    assert (o.status_code, o.json()["detail"]["error"]) == (422, "SUBJECT_MISMATCH")
    ops = {(op.method, op.path): op.requirement for op in operations(ROUTERS)}
    r = ops[("POST", "/api/auth/webauthn/recovery-requests/{request_id}/reject")]
    assert (r.permissions, r.human, r.platform, r.step_up) == (("manage_organisations",), True, True, False)


# ================================================================================== concurrency (PostgreSQL only)
def test_two_rejections_at_once_decide_the_request_once(client, pg, deadlocks):
    """Two Super Admins reject one request at the same moment, each with a valid confirmation. The second waits for the
    request row (pg_locks) and then finds it decided (409) before its confirmation is consumed: its challenge is left
    unused, and one rejection and one confirmation are recorded."""
    victim, rid = _pending(client)
    (a, ka), (b, kb) = _approver(client), _approver(client)
    xa, xb = _confirm(client, a, ka, rid), _confirm(client, b, kb, rid)
    with Gate(REQUEST_WRITTEN) as gate:
        first = gate.start(lambda: _reject(client, a, rid, x=xa))
        assert gate.held.wait(60)
        second = gate.start(lambda: _reject(client, b, rid, x=xb))
        waiting = _blocked_by(gate.pid, second)
        assert waiting and _waits_for_row_of(waiting) == "auth_recovery_request"
    assert first.code == 200, first.done().text
    assert (second.code, _error(second.done())) == (409, "RECOVERY_REQUEST_DECIDED")
    assert _challenge(_challenge_id(xb)).used_at is None and _confirmations(b) == []
    assert _rejected(victim)[0][0] == a["id"] and len(_rejected(victim)) == 1 and len(_confirmations(a)) == 1


@pytest.mark.parametrize("first", ["rejection", "approval"])
def test_an_approval_and_a_rejection_with_one_key_wait_at_the_request_never_in_a_circle(client, pg, deadlocks, first):
    """One Super Admin approves and rejects one request at once with the same key (two tabs). The first is held right
    after it advanced the key's counter (it holds the request row, its challenge and the key); the other waits for the
    request row, not the key, then finds the request decided. Had the rejection consumed its confirmation before
    locking the request (a route guard does), it would hold the key while the approval held the request row and waited
    for the key: a deadlock."""
    victim, rid = _pending(client)
    approver, key = _approver(client)
    o = client.post(f"{RECOVERY}/{rid}/approval/options", headers=approver["headers"]).json()
    approval = {"challenge_id": o["challenge_id"], "credential": key.get(o), "reason": "Checked on a video call"}
    x = _confirm(client, approver, key, rid)
    calls = {"rejection": lambda: _reject(client, approver, rid, x=x),
             "approval": lambda: client.post(f"{RECOVERY}/{rid}/approve", headers=approver["headers"], json=approval)}
    then = "approval" if first == "rejection" else "rejection"
    with Gate(KEY_COUNTER_WRITTEN) as gate:
        held = gate.start(calls[first])
        assert gate.held.wait(60)
        waiter = gate.start(calls[then])
        waiting = _blocked_by(gate.pid, waiter)
        assert waiting and _waits_for_row_of(waiting) == "auth_recovery_request"
    assert held.code == 200, held.done().text
    assert (waiter.code, _error(waiter.done())) == (409, "RECOVERY_REQUEST_DECIDED")
    codes = [c for c in _codes_of(victim["id"]) if c.purpose == "RECOVERY"]
    if first == "rejection":
        assert _request_row(rid).status == "REJECTED" and codes == [] and len(_rejected(victim)) == 1
        assert _challenge(o["challenge_id"]).used_at is None
    else:
        assert _request_row(rid).status == "APPROVED" and len(codes) == 1 and _rejected(victim) == []
        assert _challenge(_challenge_id(x)).used_at is None and _confirmations(approver) == []


def test_the_rejection_takes_the_request_row_the_challenge_and_the_key_in_the_approvals_order(client, pg):
    """As PostgreSQL receives the statements: the rejection locks the request row, then its challenge, then the key,
    then takes the record sequence (its audit record), exactly the order of the approval. One order, so neither can
    wait for the other in a circle (the record sequence comes before sessions: app/platform.py lock_record_seq)."""
    from app.db import engine

    def trace(call) -> list[str]:
        taken: list[str] = []

        def seen(conn, cursor, statement, parameters, context, executemany):
            kind = ("request" if re.search(r"FROM auth_recovery_request\b.*FOR UPDATE", statement, re.S)
                    else "challenge" if re.search(r"FROM auth_webauthn_challenge\b.*FOR UPDATE", statement, re.S)
                    else "key" if re.search(r"FROM auth_webauthn_credential\b.*FOR UPDATE", statement, re.S)
                    else "record sequence" if SEQUENCE.search(statement) else None)
            if kind and kind not in taken:
                taken.append(kind)
        event.listen(engine, "before_cursor_execute", seen)
        try:
            r = call()
        finally:
            event.remove(engine, "before_cursor_execute", seen)
        assert r.status_code == 200, r.text
        return taken
    _, rid = _pending(client)
    _, other = _pending(client)
    approver, key = _approver(client)
    x = _confirm(client, approver, key, rid)
    rejection = trace(lambda: _reject(client, approver, rid, x=x))
    o = client.post(f"{RECOVERY}/{other}/approval/options", headers=approver["headers"]).json()
    approval = trace(lambda: client.post(f"{RECOVERY}/{other}/approve", headers=approver["headers"],
                                         json={"challenge_id": o["challenge_id"], "credential": key.get(o),
                                               "reason": "Checked on a video call"}))
    assert rejection == approval == ["request", "challenge", "key", "record sequence"]
