"""Super Admin access to the content releases and their verification (T14: SA1 BE-18, access part; security owner
decision D2).

D2: the platform Super Admin may list the published content releases (GET /catalog/releases) and run their verification
(GET /catalog/releases/{release_id}/verify), and its verifications are recorded through the existing verification audit
(content.verify; app/engines/release_verification.py `record`). Nothing else in the catalogue opens to it: sources and
their text, requirements, every other catalogue and rules read, and every catalogue or rules write stay refused. Every
principal that could use the two routes before keeps that access, and every principal refused before is still refused,
including anything but a named HUMAN Zoiko platform principal that holds the Super Admin's permission.

The Super Admin here is a real one (tests/platform_helpers.py `super_admin`): bootstrap password changed, security key
enrolled, sign-in confirmed with the key, bearer session. Only the seeded CR-2026-* releases are used and no release is
made (other modules verify every release there is). Tampering is done below the application and always restored
(tests/test_rule_integrity.py `_tampered`). No content-release trust anchor exists yet (RUL-ADR-06, C-07; task T19), so
an intact release verifies as UNVERIFIABLE, never VALID.
"""
from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from conftest import H, add_principal
from platform_helpers import super_admin
from test_rule_integrity import _tampered

TAG = secrets.token_hex(3)
TENANT = "tenant-zoiko-group"
LIST = "/api/catalog/releases"
STAFF = "actor-content-analyst"  # content staff: the platform view of the releases, which the Super Admin now shares
ALLOWED = {"catalog.releases", "catalog.verify_release"}  # the two operations D2 opens to the Super Admin, no other

# Principals that could not use the two routes before T14 and still cannot, with the refusal each gets. The Super
# Admin's role is granted only by the operator bootstrap, never by an API; below the API it confers nothing on an agent,
# a workload or an organisation user all the same.
TSA, NO_ROLE, AGENT = f"sat-tsa-{TAG}", f"sat-user-{TAG}", f"sat-agent-{TAG}"
SA_AGENT, SA_SERVICE, SA_IN_ORG = f"sat-sa-agent-{TAG}", f"sat-sa-svc-{TAG}", f"sat-sa-org-{TAG}"
REFUSED_PRINCIPALS = ((TSA, TENANT, "HUMAN", ["TENANT_SECURITY_ADMIN"]),  # access administration, no business read
                      (NO_ROLE, TENANT, "HUMAN", []),                       # an organisation user holding no role
                      (AGENT, TENANT, "AGENT", ["CCO"]),                    # an agent, even one holding a reader role
                      (SA_AGENT, None, "AGENT", ["SUPER_ADMIN"]),
                      (SA_SERVICE, None, "SERVICE", ["SUPER_ADMIN"]),
                      (SA_IN_ORG, TENANT, "HUMAN", ["SUPER_ADMIN"]))
REFUSED = ((TSA, "MISSING_PERMISSION"), (NO_ROLE, "MISSING_PERMISSION"), (AGENT, "AGENT_WITHOUT_GRANT"),
           (SA_AGENT, "AGENT_WITHOUT_GRANT"), (SA_SERVICE, "HUMAN_REQUIRED"), (SA_IN_ORG, "PLATFORM_FUNCTION"))


def _platform_role(role: str) -> bool:
    """A Zoiko platform staff role (held with no organisation): one no organisation grants, except its Organisation
    Admin, whom the Super Admin appoints."""
    from app.iam import ASSIGNABILITY
    return role not in ASSIGNABILITY and role != "TENANT_OWNER"


def _roles(*, reading: bool) -> list[str]:
    """reading=True: every role holding a catalogue read permission, i.e. every role that could use the two routes
    before T14. reading=False: the platform staff roles holding neither a catalogue read permission nor the Super
    Admin's, which stay refused (computed, so staff roles added later are covered too)."""
    from app.routers.catalog import CATALOG_READ, RELEASE_READ
    from app.security import ROLE_PERMISSIONS
    if reading:
        return sorted(r for r, p in ROLE_PERMISSIONS.items() if p & set(CATALOG_READ))
    return sorted(r for r, p in ROLE_PERMISSIONS.items() if _platform_role(r) and not p & set(RELEASE_READ))


@pytest.fixture(scope="module")
def principals(client) -> dict:
    """Adds this module's principals: one per reading role, one per refused staff role and REFUSED_PRINCIPALS.
    Returns {"readers": {actor_id: role}, "staff": {actor_id: role}}."""
    from app.db import AdminSession
    kinds = {"EXTERNAL_AUDITOR": "EXTERNAL_AUDITOR", "SERVICE": "SERVICE"}  # the actor types those roles are for
    readers = {f"sat-r{i}-{TAG}": role for i, role in enumerate(_roles(reading=True))}
    staff = {f"sat-s{i}-{TAG}": role for i, role in enumerate(_roles(reading=False))}
    with AdminSession() as db:
        for aid, role in readers.items():
            add_principal(db, actor_id=aid, tenant_id=None if _platform_role(role) else TENANT,
                          actor_type=kinds.get(role, "HUMAN"), display_name=aid, roles=[role])
        for aid, role in staff.items():
            add_principal(db, actor_id=aid, tenant_id=None, actor_type="HUMAN", display_name=aid, roles=[role])
        for aid, tenant, kind, roles in REFUSED_PRINCIPALS:
            add_principal(db, actor_id=aid, tenant_id=tenant, actor_type=kind, display_name=aid, roles=roles)
        db.commit()
    return {"readers": readers, "staff": staff}


@pytest.fixture(scope="module")
def sa(client) -> dict:
    """A real Super Admin: password changed, security key enrolled, sign-in confirmed with the key."""
    return super_admin(client)


@pytest.fixture(scope="module")
def seeded(client) -> list[dict]:
    """The seeded releases (CR-2026-*), as content staff list them, by label."""
    r = client.get(LIST, headers=H(STAFF))
    assert r.status_code == 200, r.text
    out = sorted((x for x in r.json() if x["label"].startswith("CR-2026-")), key=lambda x: x["label"])
    assert len(out) == 4
    return out


def _verify_url(cr_id: str) -> str:
    return f"/api/catalog/releases/{cr_id}/verify"


def _records(cr_id: str, actor_id: str) -> list:
    """`actor_id`'s content.verify records of release `cr_id`, oldest first."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(AuditEvent).where(AuditEvent.action == "content.verify", AuditEvent.object_id == cr_id,
                                                   AuditEvent.actor_id == actor_id)
                          .order_by(AuditEvent.record_seq, AuditEvent.id)).scalars().all()


def _count(action: str) -> int:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == action)).scalar()


def _signals(cr_id: str) -> list:
    from app.db import AdminSession
    from app.models import OutboxEvent
    with AdminSession() as db:
        return db.execute(select(OutboxEvent).where(OutboxEvent.event_type == "security.content_signature_failed",
                                                    OutboxEvent.aggregate_id == cr_id)
                          .order_by(OutboxEvent.record_seq)).scalars().all()


def _refusals(actor_id: str) -> dict:
    """{audit id: reason code} of every refusal recorded for `actor_id` (authorization.denied)."""
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return dict(db.execute(select(AuditEvent.id, AuditEvent.new_state).where(
            AuditEvent.action == "authorization.denied", AuditEvent.actor_id == actor_id)).all())


def _refused(client, path: str, actor_id: str, headers: dict, method: str = "GET") -> list[str]:
    """Calls `path` (expecting 403) and returns the reason codes of the refusals that call recorded."""
    before = _refusals(actor_id)
    r = client.request(method, path, headers=headers, **({} if method == "GET" else {"json": {}}))
    assert r.status_code == 403, f"{method} {path} as {actor_id}: {r.status_code} {r.text}"
    return [v for k, v in _refusals(actor_id).items() if k not in before]


def _catalogue_rows() -> dict:
    """The row count of every catalogue table (catalog_*)."""
    from app.db import Base, admin_engine
    with admin_engine.connect() as c:
        out = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar()
               for t in sorted(Base.metadata.tables) if t.startswith("catalog_")}
        c.rollback()
    return out


def _flip(hex_sig: str) -> str:
    return ("0" if hex_sig[0] != "0" else "1") + hex_sig[1:]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


# ------------------------------------------------------------------------------------------------ the Super Admin
def test_the_super_admin_lists_the_releases_as_content_staff_see_them(client, sa, seeded):
    verified = _count("content.verify")
    staff, mine = client.get(LIST, headers=H(STAFF)), client.get(LIST, headers=sa["headers"])
    assert (staff.status_code, mine.status_code) == (200, 200), mine.text
    # The platform view: the same releases in the same order, with what content staff get (the aggregate shadow
    # summary, no organisation's impact), since the Super Admin is a platform principal too.
    assert mine.json() == staff.json()
    assert {r["content_release_id"] for r in seeded} <= {r["content_release_id"] for r in mine.json()}
    assert all("shadow_summary" in r and "tenant_impacted_evaluations" not in r for r in mine.json())
    # An organisation reader's view is unchanged: its own impact, never the cross-organisation summary.
    org = client.get(LIST, headers=H("actor-cco")).json()
    assert [r["content_release_id"] for r in org] == [r["content_release_id"] for r in mine.json()]
    assert all(r["shadow_summary"] is None and "tenant_impacted_evaluations" in r for r in org)
    assert _count("content.verify") == verified  # listing verifies (and records) nothing


def test_the_super_admin_verifies_a_release_and_the_verification_is_recorded(client, sa, seeded):
    cr = seeded[0]
    cr_id = cr["content_release_id"]
    expected = client.get(_verify_url(cr_id), headers=H(STAFF))
    assert expected.status_code == 200, expected.text
    assert _records(cr_id, sa["id"]) == []
    signals = len(_signals(cr_id))
    responses = [client.get(_verify_url(cr_id), headers=sa["headers"]) for _ in range(5)]
    assert [r.status_code for r in responses] == [200] * 5, responses[0].text
    assert all(r.json() == expected.json() for r in responses)  # global content: the report every reader gets
    rep = responses[0].json()
    # Seeded releases predate requirement binding; and with no trust anchor nothing verifies as VALID (T19).
    assert (rep["outcome"], rep["integrity"], rep["signature"]["status"]) == ("UNVERIFIABLE", "INTACT", "VALID")
    assert rep["trust"]["status"] == "NOT_ESTABLISHED" and "PRIVATE" not in json.dumps(rep)
    # Recorded through the existing verification audit, exactly as for any caller: the first result once, and an
    # identical repeat is a plain read that writes nothing.
    assert [r.headers["Za-Verification-Recorded"] for r in responses] == ["true"] + ["false"] * 4
    [rec] = _records(cr_id, sa["id"])
    assert (rec.object_type, rec.actor_type, rec.tenant_id, rec.new_state) == ("ContentRelease", "HUMAN", None,
                                                                               "UNVERIFIABLE")
    assert "operation=verify" in rec.reason and "purpose=content_release" in rec.reason
    assert f"key_id={cr['signer_key_id']}" in rec.reason and "result=UNVERIFIABLE" in rec.reason
    assert "BEGIN" not in rec.reason  # never key material
    assert len(_signals(cr_id)) == signals  # an undecided trust anchor raises no security signal
    # A platform record (no organisation): no organisation's audit trail shows it.
    seen = {e["actor_id"] for e in client.get("/api/audit-events", params={"object_id": cr_id, "limit": 200},
                                               headers=H("actor-cco")).json()["items"]}
    assert sa["id"] not in seen
    assert client.get("/api/catalog/releases/no-such-release/verify", headers=sa["headers"]).status_code == 404


def test_an_invalid_result_found_by_the_super_admin_is_recorded_and_signalled_as_a_platform_record(client, sa, seeded):
    cr_id = seeded[1]["content_release_id"]
    url = _verify_url(cr_id)
    intact = client.get(url, headers=sa["headers"])
    assert (intact.status_code, intact.json()["outcome"]) == (200, "UNVERIFIABLE"), intact.text
    records, signals = len(_records(cr_id, sa["id"])), len(_signals(cr_id))
    flipped = {"signature": lambda row: _flip(row["signature"])}
    with _tampered("catalog_content_release", "content_release_id", cr_id, **flipped):
        bad = [client.get(url, headers=sa["headers"]) for _ in range(2)]
    assert [r.status_code for r in bad] == [200, 200] and bad[0].json() == bad[1].json()
    rep = bad[0].json()
    assert (rep["outcome"], rep["signature"]["status"]) == ("INVALID", "INVALID")
    failed = [c["check"] for c in rep["checks"] if c["status"] == "FAIL"]
    assert "SIGNATURE" in failed
    # The failure is recorded once (the repeat writes nothing) and raises SEC-REQ-048's signal, as a platform record.
    assert [r.headers["Za-Verification-Recorded"] for r in bad] == ["true", "false"]
    assert [(a.new_state, a.tenant_id) for a in _records(cr_id, sa["id"])[records:]] == [("INVALID", None)]
    [ev] = _signals(cr_id)[signals:]
    assert (ev.tenant_id, ev.payload["failed_checks"], ev.payload["verification_result"]) == (None, failed, failed[0])
    # Restored below the application, never re-signed by verification: intact again, and that change is recorded too.
    again = client.get(url, headers=sa["headers"])
    assert (again.json(), again.headers["Za-Verification-Recorded"]) == (intact.json(), "true")
    assert len(_records(cr_id, sa["id"])) == records + 2 and len(_signals(cr_id)) == signals + 1


@pytest.mark.parametrize("enrol, error", [(False, "MFA_ENROLMENT_REQUIRED"), (True, "MFA_REQUIRED")])
def test_a_super_admin_sign_in_not_confirmed_with_a_security_key_reaches_neither_route(client, seeded, enrol, error):
    who = super_admin(client, enrol=enrol, confirm=False)
    cr_id = seeded[0]["content_release_id"]
    for path in (LIST, _verify_url(cr_id)):
        r = client.get(path, headers=who["headers"])
        assert (r.status_code, r.json()["detail"]["error"]) == (403, error), path
        assert client.get(path).status_code == 401, path  # not signed in at all
    assert _records(cr_id, who["id"]) == []


def test_the_super_admin_reaches_no_other_catalogue_or_rules_route(client, sa):
    """Every other catalogue and rules route, reads and writes alike, refuses the Super Admin for want of permission,
    records the refusal and writes nothing else."""
    from app.main import ROUTERS
    from app.security import operations
    ops = [o for o in operations(ROUTERS) if o.path.startswith(("/api/catalog/", "/api/rules/"))]
    assert ALLOWED <= {o.operation_id for o in ops}
    rest = [o for o in ops if o.operation_id not in ALLOWED]
    assert {"catalog.sources", "catalog.source", "catalog.requirement", "catalog.release_impact", "rules.publish",
            "catalog.ingest_source"} <= {o.operation_id for o in rest}
    rows = _catalogue_rows()
    for o in rest:
        path = re.sub(r"\{[^}]+\}", "matrix-probe", o.path)
        assert _refused(client, path, sa["id"], sa["headers"], o.method) == ["MISSING_PERMISSION"], o.operation_id
    assert _catalogue_rows() == rows


def test_the_super_admin_gets_no_source_text_or_requirement(client, sa, seeded):
    """Sources, their text and the requirements stay refused on real records; neither the release list nor any
    verification report carries a source's text (the manifest names sources by identifier, locator and digest)."""
    sources = client.get("/api/catalog/sources", headers=H(STAFF)).json()
    texts = [s["raw_text"][:40] for s in sources if len(s.get("raw_text") or "") >= 40]
    assert texts  # source text exists, and content staff may read it
    sid = next(s["source_id"] for s in sources if len(s.get("raw_text") or "") >= 40)
    body = client.get("/api/catalog/requirements", headers=H(STAFF)).json()
    rv_id = (body["items"] if isinstance(body, dict) else body)[0]["requirement_version_id"]
    cr_id = seeded[0]["content_release_id"]
    for path in (f"/api/catalog/sources/{sid}", f"/api/catalog/requirements/{rv_id}",
                 f"/api/catalog/releases/{cr_id}/impact"):
        assert client.get(path, headers=H(STAFF)).status_code == 200, path  # real records
    for path in ("/api/catalog/sources", f"/api/catalog/sources/{sid}", f"/api/catalog/sources/{sid}/versions",
                 f"/api/catalog/sources/{sid}/diff", f"/api/catalog/sources/{sid}/trace", "/api/catalog/requirements",
                 f"/api/catalog/requirements/{rv_id}", f"/api/catalog/releases/{cr_id}/impact"):
        r = client.get(path, headers=sa["headers"])
        assert r.status_code == 403 and not any(t in s for s in _strings(r.json()) for t in texts), path
    served = [client.get(LIST, headers=sa["headers"]).json()]
    served += [client.get(_verify_url(x["content_release_id"]), headers=sa["headers"]).json() for x in seeded]
    assert not any(t in s for s in _strings(served) for t in texts)


# ------------------------------------------------------------------------------------------------ everyone else
def test_every_principal_that_used_the_two_routes_keeps_its_access(client, seeded, principals):
    """Organisation readers (the Organisation Admin and the organisation's service included), external auditors and
    content staff are served exactly as before."""
    assert {"CCO", "TENANT_OWNER", "SERVICE", "EXTERNAL_AUDITOR", "CONTENT_ANALYST",
            "CONTENT_RELEASE_MANAGER"} <= set(principals["readers"].values())
    cr_id = seeded[0]["content_release_id"]
    listed = [r["content_release_id"] for r in client.get(LIST, headers=H(STAFF)).json()]
    expected = client.get(_verify_url(cr_id), headers=H(STAFF)).json()
    for actor, role in principals["readers"].items():
        r = client.get(LIST, headers=H(actor))
        assert r.status_code == 200 and [x["content_release_id"] for x in r.json()] == listed, (role, r.text)
        r = client.get(_verify_url(cr_id), headers=H(actor))
        assert (r.status_code, r.json()) == (200, expected), role
        assert [a.new_state for a in _records(cr_id, actor)] == ["UNVERIFIABLE"], role  # recorded as before


@pytest.mark.parametrize("actor, reason", REFUSED)
def test_principals_refused_before_are_still_refused(client, seeded, principals, actor, reason):
    cr_id = seeded[0]["content_release_id"]
    for path in (LIST, _verify_url(cr_id)):
        assert _refused(client, path, actor, H(actor)) == [reason], path
    assert _records(cr_id, actor) == []


def test_platform_staff_holding_neither_permission_are_refused(client, seeded, principals):
    assert "CONNECTOR_CERTIFICATION_MANAGER" in principals["staff"].values()
    cr_id = seeded[0]["content_release_id"]
    for actor, role in principals["staff"].items():
        for path in (LIST, _verify_url(cr_id)):
            assert _refused(client, path, actor, H(actor)) == ["MISSING_PERMISSION"], (role, path)
        assert _records(cr_id, actor) == [], role


# ------------------------------------------------------------------------------------------------ declarations
def test_only_the_two_release_routes_accept_the_super_admin_permission():
    """Of every catalogue and rules route, exactly the two release routes declare manage_organisations; CATALOG_READ,
    which every other catalogue read uses, does not include it; the reviewed read matrix says the same."""
    from app.main import ROUTERS
    from app.routers.catalog import CATALOG_READ
    from app.security import operations
    opened = {o.operation_id for o in operations(ROUTERS) if o.path.startswith(("/api/catalog/", "/api/rules/"))
              and o.requirement is not None and "manage_organisations" in o.requirement.permissions}
    assert opened == ALLOWED and "manage_organisations" not in CATALOG_READ
    golden = Path(__file__).with_name("read_authorization_matrix.json")
    matrix = json.loads(golden.read_text(encoding="utf-8"))["matrix"]
    assert {op for op in matrix["SUPER_ADMIN"] if op.startswith(("catalog.", "rules."))} == ALLOWED
