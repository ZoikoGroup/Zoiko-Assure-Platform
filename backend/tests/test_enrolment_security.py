"""SA5 BE-01 F1: a copied session cannot enrol, add, revoke or recover a platform security key on its own.

Authority: the project head's instruction of 7 December 2026 to implement the recommendation of the F1 decision record
(https://claude.ai/artifact/QBQeaoVstNoujC8LWACWFq): first key by an operator-issued single-use code (D1), later keys
with an enrolled key (D2), key revocation with another key (D4), the session and authoriser in every audit record (D5),
lost-key recovery approved by another Super Admin (D6), emergency recovery by two operators (D7). The record's per-owner
approval fields are blank, so each value is a constant here (app/enrolment.py) that a ratified decision changes.

F1 as reproduced on 7 December 2026: a copied token of a keyless Super Admin enrolled a key (201), stepped up (200) and
removed an Organisation Admin (200); the planted key outlived a password change and could not be removed. Every test
below names the scenario of the implementation brief it covers (S1 to S14).

Security review D2 (migration 0020): a Super Admin's password-only session reaches only the key-setup and recovery-request
routes (app/security.py MFA_SETUP_ROUTES) until it is confirmed with an enrolled key. Approving another Super Admin's
recovery, revoking a key and changing a password therefore need a confirmed session too; organisations used as fixtures
are created by a separate, fully signed-in Super Admin (tests/platform_helpers.py) so each test's own account keeps the
keys and codes it expects.
"""
from __future__ import annotations

import re
import threading

import pytest
from sqlalchemy import select, text

from test_account_lifecycle import _audit, _live, _member, _org, _owner_assignments, _token, _wait_until_blocked
from platform_helpers import proof, super_admin
from test_authorization import denials
from test_step_up_webauthn import (SoftKey, _actions, _code, _enrol, _failures, _keys, _options, _revoke, _session_of,
                                   _step_up, _super_admin, pg, relying_party)  # noqa: F401 - fixtures

REGISTER, OPTIONS = "/api/auth/webauthn/registration", "/api/auth/webauthn/registration/options"
RECOVERY = "/api/auth/webauthn/recovery-requests"
DISPLAYED = re.compile(r"[A-Z2-7]{4}(?:-[A-Z2-7]{4}){7}")


# ------------------------------------------------------------------------------------------------------------ helpers
def _copy(who: dict) -> dict:
    """What an attacker holds: a copy of the victim's bearer token, nothing else."""
    return {"id": who["id"], "headers": dict(who["headers"])}


def _second_session(client, who: dict) -> dict:
    r = client.post("/api/auth/login", json={"email": who["email"], "password": who["pw"]})
    assert r.status_code == 200, r.text
    return {**who, "headers": {"Authorization": f"Bearer {r.json()['token']}"}}


def _first_key_options(client, who, code):
    return client.post(OPTIONS, headers=who["headers"], json={"enrolment_code": code})


def _register(client, who, options: dict, key: SoftKey, **extra):
    return client.post(REGISTER, headers=who["headers"],
                       json={"challenge_id": options["challenge_id"], "credential": key.create(options), **extra})


def _code_row(code_id: str):
    from app.db import AdminSession
    from app.models import AuthEnrolmentCode
    with AdminSession() as db:
        return db.get(AuthEnrolmentCode, code_id)


def _codes_of(actor_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuthEnrolmentCode
    with AdminSession() as db:
        return db.execute(select(AuthEnrolmentCode).where(AuthEnrolmentCode.actor_id == actor_id)
                          .order_by(AuthEnrolmentCode.created_at)).scalars().all()


def _request_row(request_id: str):
    from app.db import AdminSession
    from app.models import AuthRecoveryRequest
    with AdminSession() as db:
        return db.get(AuthRecoveryRequest, request_id)


def _error(r) -> str:
    d = r.json().get("detail")
    return d.get("error") if isinstance(d, dict) else str(d)


def _two_keys(client) -> tuple[dict, SoftKey, SoftKey]:
    """A Super Admin with two keys, its sign-in confirmed with the first (D2)."""
    who = _super_admin(client)
    first = _enrol(client, who, label="Primary")
    second = _enrol(client, who, label="Backup", with_key=first)
    assert _step_up(client, who, first).status_code == 200
    return who, first, second


def _approver(client) -> tuple[dict, SoftKey]:
    """Another Super Admin with a key, its sign-in confirmed with it: a recovery approver (D2)."""
    who = _super_admin(client)
    key = _enrol(client, who)
    assert _step_up(client, who, key).status_code == 200
    return who, key


def _approve(client, approver: dict, key: SoftKey, request_id: str, reason="Identity checked on a video call"):
    o = client.post(f"{RECOVERY}/{request_id}/approval/options", headers=approver["headers"])
    assert o.status_code == 200, o.text
    return client.post(f"{RECOVERY}/{request_id}/approve", headers=approver["headers"],
                       json={"challenge_id": o.json()["challenge_id"], "credential": key.get(o.json()), "reason": reason})


def _every_audit_reason() -> str:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return "\n".join(r or "" for r in db.execute(select(AuditEvent.reason)).scalars())


# =============================================================== S1 / S3: the first key (operator code, both engines)
def test_s1_a_copied_session_alone_cannot_enrol_the_first_key_step_up_or_revoke(client):
    victim = _super_admin(client)
    org = _org(client, super_admin(client), admins=2)
    attacker = _copy(victim)
    before = denials(victim["id"])
    o = client.post(OPTIONS, headers=attacker["headers"])  # F1 step 1: refused without the code
    assert (o.status_code, _error(o)) == (403, "ENROLMENT_CODE_REQUIRED")
    assert denials(victim["id"]) == before + 1  # recorded as authorization.denied
    wrong = _first_key_options(client, attacker, "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA")
    assert (wrong.status_code, _error(wrong)) == (400, "ENROLMENT_CODE_INVALID")
    # The victim asks for options with a real code on the shared session; the attacker answers that challenge
    # without the code, then with another account's code: both refused, nothing enrolled.
    good = _first_key_options(client, victim, _code(victim)).json()
    r = _register(client, attacker, good, SoftKey())
    assert (r.status_code, _error(r)) == (403, "ENROLMENT_CODE_REQUIRED")
    good = _first_key_options(client, victim, _code(victim)).json()
    other = _super_admin(client)
    r = _register(client, attacker, good, SoftKey(), enrolment_code=_code(other))
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    assert _keys(victim["id"]) == []
    assert _failures(victim["id"], "auth.mfa_enrolment_failed") == ["CODE_INVALID", "ENROLMENT_CODE_REQUIRED",
                                                                     "CODE_INVALID"]
    # F1 steps 2 and 3: no key, so no step-up and no revocation. Since D2 the keyless session is refused before the
    # revocation's own confirmation is asked for: it must enrol a key first.
    so = _options(client, attacker, "step-up")
    assert (so.status_code, _error(so)) == (409, "MFA_NOT_ENROLLED")
    rv = client.post(f"/api/platform/organisations/{org['tenant_id']}/admins/{org['admins'][0]['id']}/revoke",
                     headers=attacker["headers"], json={"reason": "Left the company"})
    assert (rv.status_code, _error(rv)) == (403, "MFA_ENROLMENT_REQUIRED")
    assert all([x.status for x in _owner_assignments(a["id"])] == ["ACTIVE"] for a in org["admins"])  # both kept


def test_s1_a_stolen_password_alone_cannot_enrol_the_first_key_either(client):
    victim = _super_admin(client)
    attacker = _second_session(client, victim)  # F1 R5: signed in with the password, no code
    assert _error(client.post(OPTIONS, headers=attacker["headers"])) == "ENROLMENT_CODE_REQUIRED"
    assert _keys(victim["id"]) == []


def test_s3_the_first_super_admin_enrols_with_the_operator_code_then_steps_up_and_revokes(client, capsys):
    from app.enrolment import DEFAULT_MINUTES, _main, canonical, code_hash
    sa = _super_admin(client)
    org = _org(client, super_admin(client), admins=2)
    assert _main(["issue", "--email", sa["email"].upper(), "--issued-by", "Alice Operator",
                  "--reason", "First key for the bootstrap Super Admin"]) == 0
    out = capsys.readouterr().out
    [shown] = DISPLAYED.findall(out)
    [row] = _codes_of(sa["id"])
    assert (row.purpose, row.issued_by, row.issuer_actor_id, row.used_at) == ("FIRST_KEY", "operator Alice Operator",
                                                                              None, None)
    assert row.code_hash == code_hash(canonical(shown)) and canonical(shown) not in str(vars(row))  # only the hash
    assert (row.expires_at - row.created_at).total_seconds() == DEFAULT_MINUTES * 60
    assert f"code {row.code_id}" in out and "cannot be shown again" in out
    o = _first_key_options(client, sa, shown.lower().replace("-", " "))  # as typed: any case, spaces or hyphens
    assert o.status_code == 200 and "authorisation" not in o.json()
    key = SoftKey()
    r = _register(client, sa, o.json(), key, label="YubiKey 5C", enrolment_code=shown)
    assert r.status_code == 201, r.text
    sid = _session_of(sa["headers"]).session_id
    used = _code_row(row.code_id)
    assert (used.used_session_id, used.used_credential_id) == (sid, r.json()["id"]) and used.used_at is not None
    assert _step_up(client, sa, key).status_code == 200
    sa["key"] = key
    assert _revoke(client, sa, org, org["admins"][1]["id"]).status_code == 200  # BE-01, confirmed with the key (D2)
    issued = _audit("auth.enrolment_code_issued", sa["id"])
    assert issued[0][0] is None and issued[0][3] == "FIRST_KEY"  # the operator, not a principal
    assert issued[0][4].startswith(f"code {row.code_id}; issued by operator Alice Operator; valid 30 minutes; ")
    enrolled = _audit("auth.mfa_enrolled", sa["id"])[0][4]
    assert enrolled == (f"credential {r.json()['id']} (label 'YubiKey 5C'); authorised by first-key code "
                        f"{row.code_id}; session {sid}")


# ================================================================================= S4 / S5 / S6: code lifetime and scope
def test_s4_an_expired_code_is_refused_at_options_and_at_registration(client):
    from datetime import timedelta
    from app.db import AdminSession
    from app.models import AuthEnrolmentCode
    sa = _super_admin(client)
    code = _code(sa)
    o = _first_key_options(client, sa, code).json()  # valid when the options were asked for
    [row] = _codes_of(sa["id"])
    with AdminSession() as db:
        c = db.get(AuthEnrolmentCode, row.code_id)
        c.created_at, c.expires_at = c.created_at - timedelta(hours=2), c.created_at - timedelta(minutes=1)
        db.commit()
    r = _register(client, sa, o, SoftKey(), enrolment_code=code)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    assert _error(_first_key_options(client, sa, code)) == "ENROLMENT_CODE_INVALID"
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_EXPIRED", "CODE_EXPIRED"]
    assert _keys(sa["id"]) == [] and _code_row(row.code_id).used_at is None


def test_s5_a_code_is_used_once_and_a_revoked_code_never(client, capsys):
    from app.enrolment import _main
    sa = _super_admin(client)
    # Two first-key codes issued while the account had no key: only the later one works (A7, 16 December 2026: a new
    # code supersedes every earlier unused one of the principal and purpose).
    spare, code = _code(sa), _code(sa)
    _enrol_with(client, sa, code)
    r = _first_key_options(client, sa, code)  # again, now that it is spent
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    o = client.post(OPTIONS, headers=sa["headers"]).json()  # the unused, superseded one cannot add a second key
    r = _register(client, sa, o, SoftKey(), enrolment_code=spare)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID") and len(_keys(sa["id"])) == 1
    other = _super_admin(client)
    code = _code(other)
    [row] = _codes_of(other["id"])
    assert _main(["revoke", "--code-id", row.code_id, "--issued-by", "Alice Operator", "--reason", "Sent to the "
                  "wrong address"]) == 0
    assert _error(_first_key_options(client, other, code)) == "ENROLMENT_CODE_INVALID"
    assert _main(["revoke", "--code-id", row.code_id, "--issued-by", "Alice Operator", "--reason", "Again"]) == 2
    assert _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_ALREADY_USED", "CODE_SUPERSEDED"]
    assert _failures(other["id"], "auth.mfa_enrolment_failed") == ["CODE_REVOKED"]
    assert _audit("auth.enrolment_code_revoked", other["id"])[0][4].startswith(f"code {row.code_id}; revoked by Alice")


def _enrol_with(client, who, code: str, key: SoftKey | None = None) -> SoftKey:
    key = key or SoftKey()
    o = _first_key_options(client, who, code)
    assert o.status_code == 200, o.text
    r = _register(client, who, o.json(), key, enrolment_code=code)
    assert r.status_code == 201, r.text
    return key


def test_s6_codes_challenges_and_authorisations_belong_to_one_principal_and_one_session(client):
    a, b = _super_admin(client), _super_admin(client)
    code_a = _code(a)
    r = _first_key_options(client, b, code_a)  # another principal's code
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_CODE_INVALID")
    o = _first_key_options(client, a, code_a).json()
    a2 = _second_session(client, a)
    r = _register(client, a2, o, SoftKey(), enrolment_code=code_a)  # the challenge of another session
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    r = _register(client, b, o, SoftKey(), enrolment_code=code_a)  # another principal
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    first = _enrol_with(client, a, _code(a))
    o = client.post(OPTIONS, headers=a["headers"]).json()
    auth = o["authorisation"]
    o2 = client.post(OPTIONS, headers=a2["headers"]).json()  # an authorisation issued to the first session ...
    r = _register(client, a2, o2, SoftKey(),
                  authorisation={"challenge_id": auth["challenge_id"], "credential": first.get(auth)})
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")  # ... does not authorise the second's enrolment
    assert _failures(b["id"], "auth.mfa_enrolment_failed") == ["CODE_INVALID", "UNKNOWN_CHALLENGE"]
    assert _failures(a["id"], "auth.mfa_enrolment_failed")[-2:] == ["UNKNOWN_CHALLENGE", "UNKNOWN_CHALLENGE"]
    assert len(_keys(a["id"])) == 1 and _keys(b["id"]) == []


# ============================================================================== S2 / S7: later keys and challenge replay
def test_s2_a_copied_session_cannot_add_a_key_even_right_after_a_step_up(client):
    victim = _super_admin(client)
    key = _enrol(client, victim)
    assert _step_up(client, victim, key).status_code == 200
    attacker = _copy(victim)  # copied inside the five-minute window (F1 R6)
    o = client.post(OPTIONS, headers=attacker["headers"])
    assert o.status_code == 200 and "authorisation" in o.json()  # options are harmless: answering needs the key
    r = _register(client, attacker, o.json(), SoftKey())
    assert (r.status_code, _error(r)) == (403, "KEY_AUTHORISATION_REQUIRED")
    o = client.post(OPTIONS, headers=attacker["headers"]).json()
    mine = SoftKey()  # the attacker's own key cannot vouch for itself
    r = _register(client, attacker, o, mine,
                  authorisation={"challenge_id": o["authorisation"]["challenge_id"],
                                 "credential": mine.get(o["authorisation"])})
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    # Control: the same request succeeds with what the attacker does not hold, a RECOVERY code (independent approval or
    # two operators), so the refusals above are the missing authorisation and nothing else.
    o = client.post(OPTIONS, headers=attacker["headers"]).json()
    r = _register(client, attacker, o, SoftKey(), enrolment_code=_code(victim, "RECOVERY"))
    assert r.status_code == 201
    assert _failures(victim["id"], "auth.mfa_enrolment_failed") == ["KEY_AUTHORISATION_REQUIRED", "UNKNOWN_CREDENTIAL"]
    with pytest.raises(ValueError, match="already has a security key"):  # and the operator cannot issue a first-key code
        _code(victim)


def test_s7_every_answer_is_bound_to_its_purpose_and_subject_and_used_once(client):
    who, first, second = _two_keys(client)
    # a STEP_UP challenge answered as an enrolment authorisation
    so = _options(client, who, "step-up").json()
    o = client.post(OPTIONS, headers=who["headers"]).json()
    r = _register(client, who, o, SoftKey(), authorisation={"challenge_id": so["challenge_id"],
                                                            "credential": first.get(so)})
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    # a whole enrolment replayed, then its ADD_KEY authorisation replayed with a fresh REGISTER challenge
    o = client.post(OPTIONS, headers=who["headers"]).json()
    auth = {"challenge_id": o["authorisation"]["challenge_id"], "credential": first.get(o["authorisation"])}
    assert _register(client, who, o, SoftKey(), authorisation=auth).status_code == 201
    r = _register(client, who, o, SoftKey(), authorisation=auth)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    o = client.post(OPTIONS, headers=who["headers"]).json()  # issuing new options also clears spent challenges
    r = _register(client, who, o, SoftKey(), authorisation=auth)
    assert (r.status_code, _error(r)) == (400, "ENROLMENT_FAILED")
    # a REVOKE_KEY answer naming one key used to revoke another
    keys = _keys(who["id"])
    ro = client.post(f"/api/auth/webauthn/credentials/{keys[0].id}/revocation/options", headers=who["headers"]).json()
    r = client.post(f"/api/auth/webauthn/credentials/{keys[1].id}/revoke", headers=who["headers"],
                    json={"challenge_id": ro["challenge_id"], "credential": second.get(ro), "reason": "Swap"})
    assert (r.status_code, _error(r)) == (400, "KEY_REVOCATION_FAILED")
    assert _failures(who["id"], "auth.mfa_enrolment_failed") == ["UNKNOWN_CHALLENGE", "CHALLENGE_ALREADY_USED",
                                                                 "UNKNOWN_CHALLENGE"]
    assert _failures(who["id"], "auth.mfa_revocation_failed") == ["UNKNOWN_CHALLENGE"]
    assert len(_keys(who["id"])) == 3 and all(k.revoked_at is None for k in _keys(who["id"]))


# =========================================================================== S8: key revocation and replacement (D4)
def test_s8_a_key_is_revoked_only_with_another_and_never_the_last(client):
    who, first, second = _two_keys(client)
    k1, k2 = _keys(who["id"])
    other_session = _second_session(client, who)
    attacker = _copy(who)
    # the attacker cannot answer with the key being revoked, nor with a key of its own
    for signer in (first, SoftKey()):
        ro = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revocation/options", headers=attacker["headers"])
        assert ro.status_code == 200
        allowed = {c["id"] for c in ro.json()["public_key"]["allowCredentials"]}
        assert allowed == {k2.credential_id}  # only the other key is asked for
        r = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revoke", headers=attacker["headers"],
                        json={"challenge_id": ro.json()["challenge_id"], "credential": signer.get(ro.json()),
                              "reason": "Replace it"})
        assert (r.status_code, _error(r)) == (400, "KEY_REVOCATION_FAILED")
    assert _failures(who["id"], "auth.mfa_revocation_failed") == ["UNKNOWN_CREDENTIAL", "UNKNOWN_CREDENTIAL"]
    # the holder revokes the first key with the second
    ro = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revocation/options", headers=who["headers"]).json()
    r = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revoke", headers=who["headers"],
                    json={"challenge_id": ro["challenge_id"], "credential": second.get(ro), "reason": "  Left on a train  "})
    assert r.status_code == 200, r.text
    sid = _session_of(who["headers"]).session_id
    assert r.json()["sessions_ended"] == 1 and client.get("/api/auth/session", headers=other_session["headers"]).status_code == 401
    assert [k.id for k in _keys(who["id"]) if k.revoked_at is None] == [k2.id]
    assert _step_up(client, who, first).status_code == 400  # the revoked key no longer steps up
    [(actor, _, prior, new, reason)] = _audit("auth.mfa_revoked", who["id"])
    assert (actor, prior, new) == (who["id"], "WEBAUTHN", "REVOKED")
    assert reason == (f"credential {k1.id} (label 'Primary') revoked; authorised by credential {k2.id}; session {sid}; "
                      f"1 other session(s) ended; Left on a train")
    # the last key stays: a lost last key is replaced through recovery
    r = client.post(f"/api/auth/webauthn/credentials/{k2.id}/revocation/options", headers=who["headers"])
    assert (r.status_code, _error(r)) == (409, "LAST_KEY")
    r = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revocation/options", headers=who["headers"])
    assert (r.status_code, _error(r)) == (404, "KEY_NOT_FOUND")  # already revoked
    stranger, _ = _approver(client)
    r = client.post(f"/api/auth/webauthn/credentials/{k2.id}/revocation/options", headers=stranger["headers"])
    assert (r.status_code, _error(r)) == (404, "KEY_NOT_FOUND")  # someone else's key


@pytest.mark.parametrize("change", ["revoke", "recover"])
def test_every_session_a_key_change_ends_is_announced(client, change):
    """ZA-EVT-001 §18 session.revoked, one for each other session of the caller, and none for the one that acted or for a
    refused request. They were ended without an event (31 December 2026)."""
    from app.db import AdminSession
    from app.models import OutboxEvent

    def announced() -> list:
        with AdminSession() as db:
            return [e for e in db.execute(select(OutboxEvent).where(OutboxEvent.event_type == "session.revoked")
                                          .order_by(OutboxEvent.record_seq)).scalars() if e.data["principal_id"] == who["id"]]
    who, first, second = _two_keys(client)
    others = {_session_of(_second_session(client, who)["headers"]).session_id for _ in range(2)}
    before = {e.event_id for e in announced()}  # its step-up replaced a session
    if change == "revoke":
        lost = _keys(who["id"])[0].id
        for signer, status in ((first, 400), (second, 200)):  # not with the key being revoked
            assert {e.event_id for e in announced()} == before
            ro = client.post(f"/api/auth/webauthn/credentials/{lost}/revocation/options", headers=who["headers"]).json()
            r = client.post(f"/api/auth/webauthn/credentials/{lost}/revoke", headers=who["headers"], json={
                "challenge_id": ro["challenge_id"], "credential": signer.get(ro), "reason": "Lost"})
            assert r.status_code == status, r.text
        assert r.json()["sessions_ended"] == 2
    else:
        _enrol_with(client, who, _code(who, "RECOVERY"))
    new = [e for e in announced() if e.event_id not in before]
    assert {e.aggregate_id for e in new} == others and len(new) == 2
    assert all((e.tenant_id, e.aggregate_type) == (None, "Session") for e in new)
    assert _session_of(who["headers"]).revoked_at is None  # the one that acted stays


@pytest.mark.parametrize("reason", ["", "  ", "ab", "x" * 501])
def test_s8_a_key_revocation_needs_a_reason(client, reason):
    who, first, second = _two_keys(client)
    k1 = _keys(who["id"])[0]
    ro = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revocation/options", headers=who["headers"]).json()
    r = client.post(f"/api/auth/webauthn/credentials/{k1.id}/revoke", headers=who["headers"],
                    json={"challenge_id": ro["challenge_id"], "credential": second.get(ro), "reason": reason})
    assert r.status_code == 422 and _keys(who["id"])[0].revoked_at is None


# ======================================================================= S9 / S10: lost-key recovery (D6) and its SoD
def test_s9_lost_key_recovery_needs_another_super_admins_key_and_replaces_the_lost_keys(client):
    victim = _super_admin(client)
    lost = _enrol(client, victim, label="Lost key")
    approver = _super_admin(client)
    approver_key = _enrol(client, approver)
    other_session = _second_session(client, victim)
    # The requester has lost the key, so its session is the password-only one: it can still ask for recovery (D2).
    r = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost my key on a flight"})
    assert r.status_code == 201, r.text
    req = r.json()
    assert (req["status"], req["actor_id"]) == ("PENDING", victim["id"])
    again = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Still lost"})
    assert (again.status_code, _error(again)) == (409, "RECOVERY_ALREADY_REQUESTED")
    listed = client.get(RECOVERY, headers=approver["headers"]).json()
    assert req["request_id"] in [x["request_id"] for x in listed["awaiting_decision"]]
    mine = client.get(RECOVERY, headers=victim["headers"]).json()
    assert req["request_id"] in [x["request_id"] for x in mine["own"]]
    assert req["request_id"] not in [x["request_id"] for x in mine["awaiting_decision"]]  # never offered to its requester
    # an approver signed in with the password only cannot even ask to approve (D2) ...
    r = client.post(f"{RECOVERY}/{req['request_id']}/approval/options", headers=approver["headers"])
    assert (r.status_code, _error(r)) == (403, "MFA_REQUIRED")
    assert _step_up(client, approver, approver_key).status_code == 200
    # ... and an approver's copied session cannot approve without the approver's key
    o = client.post(f"{RECOVERY}/{req['request_id']}/approval/options", headers=_copy(approver)["headers"]).json()
    r = client.post(f"{RECOVERY}/{req['request_id']}/approve", headers=approver["headers"],
                    json={"challenge_id": o["challenge_id"], "credential": SoftKey().get(o), "reason": "Checked"})
    assert (r.status_code, _error(r)) == (400, "RECOVERY_APPROVAL_FAILED")
    assert _request_row(req["request_id"]).status == "PENDING"
    r = _approve(client, approver, approver_key, req["request_id"])
    assert r.status_code == 200, r.text
    assert r.headers.get("cache-control") == "no-store"
    code, code_id = r.json()["recovery_code"], r.json()["code_id"]
    assert DISPLAYED.fullmatch(code) and _request_row(req["request_id"]).status == "APPROVED"
    assert code not in str(client.get(RECOVERY, headers=approver["headers"]).json())  # shown once only
    # the requester enrols a new key with the recovery code, without the lost key
    o = client.post(OPTIONS, headers=victim["headers"], json={"enrolment_code": code})
    assert o.status_code == 200 and "authorisation" not in o.json()
    new = SoftKey()
    r = _register(client, victim, o.json(), new, label="Replacement", enrolment_code=code)
    assert r.status_code == 201, r.text
    sid_v = _session_of(victim["headers"]).session_id
    assert [(k.label, k.revoked_at is None) for k in _keys(victim["id"])] == [("Lost key", False), ("Replacement", True)]
    assert client.get("/api/auth/session", headers=other_session["headers"]).status_code == 401
    assert _step_up(client, victim, lost).status_code == 400 and _step_up(client, victim, new).status_code == 200
    reqd = _audit("auth.recovery_requested", victim["id"])[0]
    assert reqd[0] == victim["id"] and reqd[4].startswith(f"request {req['request_id']}; session ")
    [(actor, _, prior, new_state, reason)] = _audit("auth.recovery_approved", victim["id"])
    approver_key_id = _keys(approver["id"])[0].id
    assert (actor, prior, new_state) == (approver["id"], "PENDING", "APPROVED")
    assert reason.startswith(f"request {req['request_id']}; approver session ")
    assert f"; authorised by credential {approver_key_id}; code {code_id}; Identity checked" in reason
    assert _audit("auth.enrolment_code_issued", victim["id"])[-1][0] == approver["id"]
    enrolled = _audit("auth.mfa_enrolled", victim["id"])[-1][4]
    assert f"authorised by recovery code {code_id}; session {sid_v}; 1 earlier key(s) revoked, 1 other session(s) ended" \
        in enrolled
    assert code.replace("-", "") not in _every_audit_reason() and code not in _every_audit_reason()


def test_s9_recovery_is_for_a_lost_key_and_a_request_is_decided_once(client):
    keyless = _super_admin(client)
    r = client.post(RECOVERY, headers=keyless["headers"], json={"reason": "No key yet"})
    assert (r.status_code, _error(r)) == (409, "NO_KEY_TO_RECOVER")  # a first key comes from the operator (D1)
    victim = _super_admin(client)
    _enrol(client, victim)
    approver, approver_key = _approver(client)
    req = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost it"}).json()
    # T4-11: confirmed with the rejecting Super Admin's own key (tests/test_recovery_rejection_confirmation.py)
    x = proof(client, approver, "recovery_request.reject", req["request_id"], approver_key,
              json={"reason": "Could not confirm identity"})
    r = client.post(f"{RECOVERY}/{req['request_id']}/reject", headers={**approver["headers"], "X-Step-Up": x},
                    json={"reason": "Could not confirm identity"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"
    o = client.post(f"{RECOVERY}/{req['request_id']}/approval/options", headers=approver["headers"])
    assert (o.status_code, _error(o)) == (409, "RECOVERY_REQUEST_DECIDED")
    assert _audit("auth.recovery_rejected", victim["id"])[0][0] == approver["id"]
    # an expired request cannot be approved
    from datetime import timedelta
    from app.db import AdminSession
    from app.models import AuthRecoveryRequest
    req = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost it again"}).json()
    with AdminSession() as db:
        x = db.get(AuthRecoveryRequest, req["request_id"])
        x.created_at, x.expires_at = x.created_at - timedelta(days=2), x.created_at - timedelta(days=1)
        db.commit()
    o = client.post(f"{RECOVERY}/{req['request_id']}/approval/options", headers=approver["headers"])
    assert (o.status_code, _error(o)) == (409, "RECOVERY_REQUEST_EXPIRED")
    own = {x["request_id"]: x["status"] for x in client.get(RECOVERY, headers=victim["headers"]).json()["own"]}
    assert own[req["request_id"]] == "EXPIRED" and sorted(own.values()) == ["EXPIRED", "REJECTED"]
    assert client.post(RECOVERY, headers=victim["headers"], json={"reason": "Third time"}).status_code == 201
    # a platform principal without manage_organisations is not an approver, even with a key
    analyst = _member(None, ["CONTENT_ANALYST"], password="Analyst-pass-123")
    analyst = {"id": analyst["id"], "headers": _token(client, analyst)}
    _enrol(client, analyst)
    pending = client.get(RECOVERY, headers=analyst["headers"]).json()
    assert pending["awaiting_decision"] == []
    r = client.post(f"{RECOVERY}/{req['request_id']}/approval/options", headers=analyst["headers"])
    assert r.status_code == 403 and _request_row(req["request_id"]).status == "PENDING"


def test_s10_the_requester_can_never_decide_their_own_recovery(client):
    victim, first, second = _two_keys(client)  # holds keys, so could answer a challenge if one were issued
    req = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost one of them"}).json()
    before = denials(victim["id"])
    for path, body in ((f"{RECOVERY}/{req['request_id']}/approval/options", None),
                       (f"{RECOVERY}/{req['request_id']}/approve", {"challenge_id": "x", "credential": {},
                                                                    "reason": "Approving myself"}),
                       (f"{RECOVERY}/{req['request_id']}/reject", {"reason": "Rejecting myself"})):
        r = client.post(path, headers=victim["headers"], json=body)
        assert (r.status_code, _error(r)) == (403, "SELF_APPROVAL_FORBIDDEN"), path
    assert denials(victim["id"]) == before + 3 and _request_row(req["request_id"]).status == "PENDING"
    # and the database refuses it too (migration 0017 CHECK), whoever writes
    from sqlalchemy.exc import IntegrityError
    from app.db import AdminSession
    from app.models import AuthRecoveryRequest
    with AdminSession() as db:
        x = db.get(AuthRecoveryRequest, req["request_id"])
        x.status, x.decided_by, x.decided_at = "APPROVED", victim["id"], x.created_at
        with pytest.raises(IntegrityError):
            db.commit()


# ================================================================== S13 / S14: audit records; passwords and sessions
def test_s13_each_record_names_the_actor_the_session_and_what_authorised_it(client):
    sa = _super_admin(client)
    sid0 = _session_of(sa["headers"]).session_id
    key = _enrol(client, sa)
    assert _step_up(client, sa, key).status_code == 200
    sid1 = _session_of(sa["headers"]).session_id
    sa["key"] = key
    org = _org(client, sa, admins=2)
    assert _revoke(client, sa, org, org["admins"][1]["id"]).status_code == 200
    [k] = _keys(sa["id"])
    [code] = _codes_of(sa["id"])
    rows = _actions(sa["id"], "auth.")
    assert ("auth.mfa_enrolled", f"credential {k.id}; authorised by first-key code {code.code_id}; session {sid0}") in rows
    assert ("auth.step_up", f"credential {k.id}; session {sid0} replaced by {sid1}") in rows
    assert _audit("organisation.admin_revoked", org["admins"][1]["id"])[0][4].endswith(f"; session {sid1}")
    assert all(r[0] == sa["id"] for r in _audit("auth.mfa_enrolled", sa["id"]) + _audit("auth.step_up", sa["id"]))
    # a failure names the session too, and never the presented credential
    bad = _step_up(client, sa, SoftKey())
    assert bad.status_code == 400
    assert _actions(sa["id"], "auth.step_up_failed")[-1] == ("auth.step_up_failed", f"UNKNOWN_CREDENTIAL; session {sid1}")


def test_s14_a_password_change_ends_other_sessions_and_keeps_keys_recovery_replaces_them(client):
    sa = _super_admin(client)
    key = _enrol(client, sa)
    other = _second_session(client, sa)
    # a password-only session of an account with a key cannot change the password: a stolen password alone does not
    # lock the holder out (D2)
    r = client.post("/api/auth/password", headers=other["headers"],
                    json={"current_password": sa["pw"], "new_password": sa["pw"] + "-Rotated-7"})
    assert (r.status_code, _error(r)) == (403, "MFA_REQUIRED")
    assert _actions(sa["id"], "auth.password_change_failed")[-1:] == [("auth.password_change_failed", "MFA_REQUIRED")]
    assert _step_up(client, sa, key).status_code == 200
    r = client.post("/api/auth/password", headers=sa["headers"],
                    json={"current_password": sa["pw"], "new_password": sa["pw"] + "-Rotated-7"})
    assert r.status_code == 200
    assert client.get("/api/auth/session", headers=other["headers"]).status_code == 401
    assert [k.revoked_at for k in _keys(sa["id"])] == [None]  # keys are not a password: they stay
    assert _step_up(client, sa, key).status_code == 200
    # ending a session through /sessions does not touch keys either
    sa["pw"] += "-Rotated-7"
    third = _second_session(client, sa)
    sid3 = _session_of(third["headers"]).session_id
    assert client.post(f"/api/sessions/{sid3}/revoke", headers=sa["headers"], json={}).status_code == 200
    assert [k.revoked_at for k in _keys(sa["id"])] == [None] and _live(sa["id"]) == 1


# ===================================================================================== operator command and constants
def test_the_code_format_and_the_pinned_policy_values():
    from app import enrolment as e
    assert (e.DEFAULT_MINUTES, e.MIN_MINUTES, e.MAX_MINUTES, e.RECOVERY_REQUEST_HOURS) == (30, 5, 60, 24)
    assert len(e.ALPHABET) == 32 and e.CODE_LENGTH * 5 == 160 and e.MIN_SUPER_ADMINS_WITH_KEYS == 2
    code = e.new_code()
    assert e.canonical(e.display(code)) == code == e.canonical(" " + e.display(code).lower().replace("-", " ") + " ")
    for bad in (None, 7, "", code[:-1], code + "A", code[:-1] + "1", code[:-1] + "0", "X" * 65):
        assert e.canonical(bad) is None, bad
    assert e.code_hash(code) != code and len(e.code_hash(code)) == 64
    assert len({e.new_code() for _ in range(200)}) == 200


def test_the_operator_command_refuses_what_policy_does_not_allow(client, capsys):
    from app.enrolment import _main
    sa = _super_admin(client)
    base = ["issue", "--email", sa["email"], "--issued-by", "Alice", "--reason", "Testing refusals"]
    assert _main(base + ["--minutes", "61"]) == 2
    assert _main(base + ["--minutes", "4"]) == 2
    assert _main(["issue", "--email", "nobody@step-up.example", "--issued-by", "Alice", "--reason", "Nobody"]) == 2
    assert _main(base + ["--recovery", "--second-operator", "Bob", "--incident", "INC-1"]) == 2  # no key to recover
    assert _main(base + ["--second-operator", "Bob"]) == 2  # dual-control options belong to recovery only
    org = _org(client, super_admin(client))
    owner = org["admins"][0]
    assert _main(["issue", "--email", owner["email"], "--issued-by", "Alice", "--reason", "Tenant user"]) == 2
    err = capsys.readouterr().err
    assert "61" in err and "no such account" in err and "no security key to recover" in err
    assert _codes_of(sa["id"]) == [] and _codes_of(owner["id"]) == []
    # emergency recovery: two different operators and an incident reference
    _enrol(client, sa)
    assert _main(base + ["--recovery", "--second-operator", "alice", "--incident", "INC-1"]) == 2  # same operator
    assert _main(base + ["--recovery", "--second-operator", "Bob"]) == 2  # no incident
    capsys.readouterr()
    assert _main(base + ["--recovery", "--second-operator", "Bob", "--incident", "INC-7"]) == 0
    [shown] = DISPLAYED.findall(capsys.readouterr().out)
    [row] = [c for c in _codes_of(sa["id"]) if c.purpose == "RECOVERY"]
    assert row.issued_by == "operator Alice with Bob; incident INC-7"
    assert _audit("auth.emergency_recovery_code_issued", sa["id"])[0][3] == "RECOVERY"
    _enrol_with(client, sa, shown)
    assert sum(k.revoked_at is None for k in _keys(sa["id"])) == 1  # the earlier key was replaced


def test_codes_are_issued_only_for_active_human_platform_accounts(client):
    from app.db import AdminSession
    from app.enrolment import EnrolmentError, issue_code
    from app.models import Actor
    sa = _super_admin(client)
    owner = _org(client, super_admin(client))["admins"][0]
    leaver = _super_admin(client)
    with AdminSession() as db:
        db.get(Actor, leaver["id"]).status = "DEACTIVATED"
        db.commit()
    for who, why in ((owner, "not a HUMAN platform account"), (leaver, "the account is DEACTIVATED")):
        with AdminSession() as db, pytest.raises(EnrolmentError, match=why):
            issue_code(db, actor=db.get(Actor, who["id"]), purpose="FIRST_KEY", issued_by="operator test-suite",
                       reason="Should be refused")
        assert _codes_of(who["id"]) == []
    with AdminSession() as db:
        for kw, why in (({"purpose": "OTHER"}, "unknown purpose"), ({"reason": "  x "}, "reason of 3 to 500"),
                        ({"issued_by": " "}, "issuer must be named")):
            args = {"purpose": "FIRST_KEY", "issued_by": "operator test-suite", "reason": "Refusal test", **kw}
            with pytest.raises(EnrolmentError, match=why):
                issue_code(db, actor=db.get(Actor, sa["id"]), **args)
    assert _codes_of(sa["id"]) == []


def test_the_status_command_reports_keys_and_the_approver_minimum(client, capsys):
    from app.enrolment import MIN_SUPER_ADMINS_WITH_KEYS, _main, platform_accounts
    from app.db import AdminSession
    sa = _super_admin(client)
    _enrol(client, sa)
    rc = _main(["status"])
    out = capsys.readouterr().out
    assert rc in (0, 3) and f"{sa['email']}: ACTIVE, roles SUPER_ADMIN, 1 key(s)" in out
    assert f"lost-key recovery needs at least {MIN_SUPER_ADMINS_WITH_KEYS}" in out
    with AdminSession() as db:
        ready = sum(1 for x in platform_accounts(db)
                    if "SUPER_ADMIN" in x["roles"] and x["keys"] and x["status"] == "ACTIVE")
    assert rc == (0 if ready >= MIN_SUPER_ADMINS_WITH_KEYS else 3)


def test_codes_never_reach_logs_audit_records_or_later_responses(client, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    sa = _super_admin(client)
    code = _code(sa)
    key = _enrol_with(client, sa, code)
    st = client.get("/api/auth/step-up", headers=sa["headers"]).json()
    blob = "\n".join([caplog.text, _every_audit_reason(), str(st), str(client.get(RECOVERY, headers=sa["headers"]).json())])
    assert code not in blob and code.lower() not in blob
    assert key


def test_the_routes_and_the_operation_registry_declare_who_may_call_them():
    from app.main import ROUTERS
    from app.security import operations
    ops = {(o.method, o.path): o for o in operations(ROUTERS)}
    for path in ("/api/auth/webauthn/credentials/{key_id}/revocation/options",
                 "/api/auth/webauthn/credentials/{key_id}/revoke", "/api/auth/webauthn/recovery-requests"):
        r = ops[("POST", path)].requirement
        assert (r.self_service, r.human, r.platform, r.step_up) == (True, True, True, False), path
    for path in ("/api/auth/webauthn/recovery-requests/{request_id}/approval/options",
                 "/api/auth/webauthn/recovery-requests/{request_id}/approve",
                 "/api/auth/webauthn/recovery-requests/{request_id}/reject"):
        r = ops[("POST", path)].requirement
        assert (r.permissions, r.human, r.platform, r.step_up) == (("manage_organisations",), True, True, False), path
    assert ops[("GET", "/api/auth/webauthn/recovery-requests")].requirement.self_service


# ======================================================================================= PostgreSQL: S11 and the tables
def test_s11_two_enrolments_racing_with_one_code_enrol_one_key(client, pg, monkeypatch):
    import app.step_up as su
    sa = _super_admin(client)
    sb = _second_session(client, sa)
    code = _code(sa)
    oa, ob = _first_key_options(client, sa, code).json(), _first_key_options(client, sb, code).json()
    held, release, state = threading.Event(), threading.Event(), {}
    real = su.take_code

    def hold(db, **kw):
        out = real(db, **kw)
        if not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return out
    monkeypatch.setattr(su, "take_code", hold)
    res: dict = {}

    def run(name, who, o):
        res[name] = _register(client, who, o, SoftKey(), enrolment_code=code)
    ta = threading.Thread(target=run, args=("a", sa, oa), daemon=True)
    tb = threading.Thread(target=run, args=("b", sb, ob), daemon=True)
    try:
        ta.start()
        assert held.wait(60)
        tb.start()
        blocked = _wait_until_blocked(state["pid"], tb.is_alive)
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert blocked, "the second enrolment did not wait for the first"
    assert sorted(r.status_code for r in res.values()) == [201, 400]
    loser = next(r for r in res.values() if r.status_code == 400)
    assert _error(loser) == "ENROLMENT_CODE_INVALID"
    assert len(_keys(sa["id"])) == 1 and _failures(sa["id"], "auth.mfa_enrolment_failed") == ["CODE_ALREADY_USED"]


def test_s11_two_approvers_racing_on_one_request_approve_it_once(client, pg, monkeypatch):
    import app.step_up as su
    victim = _super_admin(client)
    _enrol(client, victim)
    (a, ka), (b, kb) = _approver(client), _approver(client)
    req = client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost"}).json()["request_id"]
    opts = {n: client.post(f"{RECOVERY}/{req}/approval/options", headers=w["headers"]).json() for n, w in (("a", a), ("b", b))}
    held, release, state = threading.Event(), threading.Event(), {}
    real = su.issue_code

    def hold(db, **kw):
        out = real(db, **kw)
        if not held.is_set():
            state["pid"] = db.execute(text("SELECT pg_backend_pid()")).scalar()
            held.set()
            assert release.wait(60)
        return out
    monkeypatch.setattr(su, "issue_code", hold)
    res: dict = {}

    def run(name, who, key):
        o = opts[name]
        res[name] = client.post(f"{RECOVERY}/{req}/approve", headers=who["headers"],
                                json={"challenge_id": o["challenge_id"], "credential": key.get(o), "reason": "Checked"})
    ta = threading.Thread(target=run, args=("a", a, ka), daemon=True)
    tb = threading.Thread(target=run, args=("b", b, kb), daemon=True)
    try:
        ta.start()
        assert held.wait(60)
        tb.start()
        blocked = _wait_until_blocked(state["pid"], tb.is_alive)
    finally:
        release.set()
        ta.join(60)
        tb.join(60)
    assert blocked
    assert sorted(r.status_code for r in res.values()) == [200, 409]
    assert _error(next(r for r in res.values() if r.status_code == 409)) == "RECOVERY_REQUEST_DECIDED"
    assert len([c for c in _codes_of(victim["id"]) if c.purpose == "RECOVERY"]) == 1


def test_the_0017_tables_are_reachable_only_under_the_auth_capability_and_rows_cannot_be_rewritten(client, pg):
    from sqlalchemy.exc import ProgrammingError
    from app.db import engine
    from conftest import stamp
    victim = _super_admin(client)
    _enrol(client, victim)
    approver, approver_key = _approver(client)
    _approve(client, approver, approver_key,
             client.post(RECOVERY, headers=victim["headers"], json={"reason": "Lost"}).json()["request_id"])
    code = _codes_of(victim["id"])[-1]
    with engine.connect() as c:
        tx = c.begin()
        stamp(c, None, actor=victim["id"])  # without the capability
        for t in ("auth_enrolment_code", "auth_recovery_request"):
            assert c.execute(text(f"SELECT count(*) FROM {t}")).scalar() == 0, t
        tx.rollback()
        for sql in ("UPDATE auth_enrolment_code SET code_hash = 'x' WHERE code_id = :i",
                    "UPDATE auth_enrolment_code SET actor_id = 'someone-else' WHERE code_id = :i",
                    "UPDATE auth_enrolment_code SET expires_at = now() + interval '1 day' WHERE code_id = :i",
                    "UPDATE auth_enrolment_code SET revoked_at = now() WHERE code_id = :i",
                    "UPDATE auth_enrolment_code SET purpose = 'FIRST_KEY' WHERE code_id = :i",
                    "DELETE FROM auth_enrolment_code WHERE code_id = :i",
                    "UPDATE auth_recovery_request SET actor_id = 'someone-else' WHERE request_id = :r",
                    "UPDATE auth_recovery_request SET reason = 'other' WHERE request_id = :r",
                    "DELETE FROM auth_recovery_request WHERE request_id = :r"):
            tx = c.begin()
            stamp(c, None, actor=victim["id"], flags=("auth",))
            with pytest.raises(ProgrammingError, match="permission denied"):
                c.execute(text(sql), {"i": code.code_id, "r": code.request_id})
            tx.rollback()
        assert not c.execute(text("SELECT has_table_privilege('assure_app_ro', 'auth_enrolment_code', 'SELECT') "
                                  "OR has_table_privilege('assure_app_ro', 'auth_recovery_request', 'SELECT')")).scalar()
