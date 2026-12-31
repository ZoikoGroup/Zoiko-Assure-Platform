import os
import re
import secrets
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from database_guard import check_settings, refuse_unless_test_database

if os.environ.get("ZA_TEST_DATABASE_URL"):  # as the caller gave them, before anything below sets its own
    check_settings(os.environ)
_tmp = tempfile.mkdtemp(prefix="za-test-")
os.environ["ZA_DATA_DIR"] = _tmp
os.environ["ZA_DEV_IDENTITY_HEADER"] = "1"  # tests simulate agents/services via the dev header
os.environ["ZA_ENVIRONMENT"] = "test"       # the only environments where that header is allowed (app/security.py)
os.environ["ZA_SKIP_DOTENV"] = "1"          # never touch the real database configured in backend/.env
os.environ.pop("REDIS_URL", None)           # nor a real Redis: tests that need one set their own (test_redis_cache.py)
os.environ["ZA_DEMO_MODE"] = "1"            # tests run on the synthetic Customer Zero fixture
os.environ["ZA_DEMO_PASSWORD"] = secrets.token_urlsafe(18)  # per-session test password; none is built into the app
# Default: throwaway SQLite. To run against PostgreSQL + RLS, set ZA_ENVIRONMENT=test and point these at a DISPOSABLE test
# database, one its server records as such (tests/database_guard.py; README.md, Tests on PostgreSQL):
#   ZA_TEST_DATABASE_URL=postgresql+psycopg://assure_app:...@host/assure_test
#   ZA_TEST_DATABASE_ADMIN_URL=postgresql+psycopg://assure:...@host/assure_test
if os.environ.get("ZA_TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["ZA_TEST_DATABASE_URL"]
    os.environ["DATABASE_ADMIN_URL"] = os.environ["ZA_TEST_DATABASE_ADMIN_URL"]
else:
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("DATABASE_ADMIN_URL", None)
    os.environ["ZA_ALLOW_SQLITE"] = "1"  # explicit opt-in: the app never falls back to SQLite on its own
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if os.environ.get("ZA_TEST_DATABASE_URL"):  # before any test module or fixture: some change the database on their own
    refuse_unless_test_database()

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# SA5 BE-04 (A13-2): the four organisation registry writes require an Idempotency-Key (428 without one). Every test
# client here is a conforming client, as the frontend is: it sends a fresh key with each of those writes that has
# none. A test that needs the same key twice sends its own; a test of the missing key sends OMIT_IDEMPOTENCY_KEY, which
# is removed before the request leaves (tests/test_platform_registry_retry.py).
OMIT_IDEMPOTENCY_KEY = "X-ZA-Test-Omit-Idempotency-Key"
_REGISTRY_WRITE = re.compile(r"^/(api/)?platform/organisations(/[^/]+(/status|/admins)?)?/?$")


def _registry_write_key(request) -> None:
    if request.method not in ("POST", "PATCH") or not _REGISTRY_WRITE.match(request.url.path):
        return
    if OMIT_IDEMPOTENCY_KEY in request.headers:
        del request.headers[OMIT_IDEMPOTENCY_KEY]
        return
    if "Idempotency-Key" not in request.headers:
        request.headers["Idempotency-Key"] = uuid.uuid4().hex


_client_init = TestClient.__init__


def _conforming_client_init(self, *args, **kwargs):
    _client_init(self, *args, **kwargs)
    self.event_hooks["request"].append(_registry_write_key)


TestClient.__init__ = _conforming_client_init


@pytest.fixture(autouse=True)
def _own_rate_limit():
    """Each test starts with its own rate limit (app/ratelimit.py): they all come from one address, and the failed
    sign-ins of one would otherwise count against the next."""
    from app import ratelimit
    ratelimit.reset()


@pytest.fixture(scope="session")
def client():
    from app.db import IS_POSTGRES
    if IS_POSTGRES:  # as a deployment does: migrate and provision first, then start the API (start-up changes nothing)
        from app.migrate import provision_data, upgrade
        upgrade()
        provision_data()
        _keys_for_a_reused_database()
    from app.main import app
    with TestClient(app) as c:
        _reset_test_credentials()
        yield c
    shutil.rmtree(_tmp, ignore_errors=True)


def _keys_for_a_reused_database():
    """A persistent PostgreSQL test database may hold evidence and signatures from an earlier session, whose keys went
    with that session's temporary folder. Provisioning rightly refuses new ones there (app/key_provisioning.py), so this
    session brings its own: the earlier evidence stays unreadable, as it was. On a new database both exist already."""
    from app.db import AdminSession
    from app.engines import custody, keys
    from app.models import EvidenceArtifact
    # A key that is not the installation's own is refused where it is used (app/engines/custody.py). Here it is another one
    # on purpose, so what the earlier sessions left does not count.
    if not keys.master_is_stored():
        keys.create_master()
        with AdminSession() as db:
            earlier = {e for e, in db.query(EvidenceArtifact.evidence_id)}
        oldest = custody.oldest_keyed
        custody.oldest_keyed = lambda db, tenant: [i for i in oldest(db, tenant) if i.evidence_id not in earlier]
    if not keys.signing_key_is_stored():
        keys.create_signing_key()
        with AdminSession() as db:
            theirs, signers = custody.release_signers(db), custody.release_signers
        mine = keys.signer_key_id()  # as if it had signed the installation's releases
        custody.release_signers = lambda db: signers(db) - theirs | {mine}


def _reset_test_credentials():
    """Tests own their sign-in credentials: every interactive actor gets this session's password, unlocked.
    (A persistent PostgreSQL test database may still hold credentials from an earlier session.)"""
    from app.auth import DEMO_PASSWORD, INTERACTIVE_TYPES, hash_password
    from app.db import AdminSession
    from app.models import Actor, AuthCredential
    with AdminSession() as db:
        for a in db.query(Actor).filter(Actor.actor_type.in_(INTERACTIVE_TYPES)):
            cred = db.get(AuthCredential, a.actor_id) or AuthCredential(actor_id=a.actor_id)
            cred.password_hash, cred.failed_attempts, cred.locked_until = hash_password(DEMO_PASSWORD), 0, None
            db.merge(cred)
        db.commit()


def H(actor):
    return {"X-Actor-Id": actor}


def store_refused_draft(client, body: dict, author: str) -> str:
    """A draft the API refuses to save because it does not conform to the rule schema (ZA-RUL-001 §11 stage 1), stored as
    one written before it was refused: every later gate still has to stop it. Returns its draft_id."""
    from app.db import AdminSession
    from app.models import RuleDraft
    from app.routers.rules import DraftIn
    r = client.post("/api/rules/drafts", headers=H(author), json=body)
    assert r.status_code == 422 and r.json()["detail"]["message"] == "The rule does not conform to the rule schema", r.text
    with AdminSession() as db:
        d = RuleDraft(**DraftIn(**body).model_dump(), author_id=author)
        db.add(d)
        db.commit()
        return d.draft_id


def shadow_report_for(db, draft) -> dict:
    """The shadow report a shadow run records for `draft`, for tests that put a draft in a shadowed state below the API:
    its basis is computed as routers/rules.py records it (the executable artifact hash of the draft's current content
    and the version a release of it would supersede), so the publication gate accepts it exactly as it would a real one."""
    from app.engines import applicability as appl
    from app.routers.rules import _executable_hash, _superseded_version, _validate
    from app.security import Ctx
    rep = _validate(Ctx(db=db, actor=None), draft, mappings=False)
    prev = _superseded_version(db, draft.obligation_definition_id)
    return {"buckets": {}, "completed_at": "2026-11-07T00:00:00+00:00",
            "basis": {"executable_ast_hash": _executable_hash(rep, appl.load_sets(db)) if rep["ok"] else None,
                      "superseded_rule_version_id": prev.rule_version_id if prev else None}}


def shadow_impact_of(odef_id: str, ast: dict) -> dict:
    """The shadow engine's report for `ast` as POST /rules/drafts/{id}/shadow computes it (applicability.shadow_impact in
    system scope, with the required facts validation reports), for content static validation refuses before any shadow
    run (a SINGLE_MATCH node without an exclusivity proof, RUL-REQ-013): the shadow's own accounting of what such content
    does at runtime stays tested. Read-only; nothing is committed."""
    from app.db import AdminSession
    from app.engines import applicability as appl
    from app.engines import rules
    from app.models import ObligationDefinition
    from app.security import system_scope
    with AdminSession() as db:
        required = rules.validate(ast, appl.load_fact_defs(db), appl.load_sets(db))["required_facts"]
        with system_scope(db, "test: shadow impact of content refused before a shadow run"):
            return appl.shadow_impact(db, odef=db.get(ObligationDefinition, odef_id), candidate_ast=ast,
                                      candidate_required=required)


def attest_pins(client, headers, lineage_id) -> dict:
    """The exact determination revision an attestation of `lineage_id` decides and the evaluation it rests on, read as an
    API client reads them (POST /applicability/determinations/{lineage}/attest requires both): the current revision from
    GET /applicability/determinations and its own evaluation; for an ADOPTED revision flagged for review, the evaluation
    with the newest knowledge of its subject and obligation definition (GET /applicability/evaluations; highest record
    cutoff, then latest recorded, as engines/applicability.latest_evaluation orders them). For tests whose subject is
    not the pins: a test of the pins names them itself. A duplicate current revision planted below the API is listed
    twice; the first is named and the server refuses the ambiguity itself."""
    dets = client.get("/api/applicability/determinations", headers=headers)
    assert dets.status_code == 200, dets.text
    current = [d for d in dets.json() if d["lineage_id"] == lineage_id]
    assert current, f"no current determination revision of {lineage_id} is visible to the caller"
    cur = current[0]
    evaluation_id = cur["evaluation_id"]
    if cur["state"] == "ADOPTED" and cur["needs_review"]:
        evs = client.get("/api/applicability/evaluations", headers=headers, params={"subject_id": cur["subject_id"]})
        assert evs.status_code == 200, evs.text
        evaluation_id = max((e for e in evs.json() if e["obligation_definition_id"] == cur["obligation_definition_id"]),
                            key=lambda e: (e["record_cutoff_seq"], e["record_seq"]))["evaluation_id"]
    return {"revision_id": cur["revision_id"], "evaluation_id": evaluation_id}


def attest_pins_db(db, tenant_id, lineage_id) -> dict:
    """attest_pins for tests that call engines.applicability.attest directly: its expected_revision_id and
    expected_evaluation_id for the current revision of `lineage_id`, read in `db`."""
    from sqlalchemy import select
    from app.engines import applicability as appl
    from app.models import ApplicabilityDetermination
    cur = db.execute(select(ApplicabilityDetermination).where(
        ApplicabilityDetermination.tenant_id == tenant_id, ApplicabilityDetermination.lineage_id == lineage_id,
        ApplicabilityDetermination.record_to_seq.is_(None)).order_by(ApplicabilityDetermination.revision_id)).scalars().first()
    assert cur is not None, f"no current determination revision of {lineage_id}"
    evaluation_id = cur.evaluation_id
    if cur.state == "ADOPTED" and cur.needs_review:
        evaluation_id = appl.latest_evaluation(db, tenant_id, cur.subject_id, cur.obligation_definition_id).evaluation_id
    return {"expected_revision_id": cur.revision_id, "expected_evaluation_id": evaluation_id}


@pytest.fixture(scope="module")
def demo_assurance(client) -> list[str]:
    """The obligations of the demo organisation that have a snapshot, each with its assurance for the third quarter of
    2026 frozen again, for a module that packages them. The modules that ran before it in the session record test runs,
    exceptions and compensations for these obligations, and POST /packages refuses a snapshot that newer records have
    overtaken (tests/test_package_scope_and_chain.py)."""
    lineages = [o["lineage_id"] for o in client.get("/api/obligations", headers=H("actor-cco")).json() if o["latest_snapshot"]]
    assert lineages
    for lineage in lineages:
        r = client.post(f"/api/obligations/{lineage}/snapshots", headers=H("actor-cco"),
                        json={"period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z"})
        assert r.status_code == 200, r.text
    return lineages


def add_principal(db, **fields):
    """A test principal whose roles (fields["roles"]) are granted the way the application grants them since Stage 4b:
    recorded organisation-/platform-wide assignments in the role registry, not the org_actor.roles cache."""
    from app.iam import provision_roles
    from app.models import Actor
    roles = list(fields.pop("roles", []) or [])
    a = Actor(roles=[], **fields)
    db.add(a)
    db.flush()
    provision_roles(db, a, roles, source="TEST", reason="test principal")
    return a


def stamp(conn, tenant=None, *, actor=None, session=None, flags=()):
    """Sign this transaction's database context exactly as the API does (PostgreSQL, migration 0007). Setting
    app.tenant_id or app.system directly grants nothing any more; see tests/test_tenant_security.py."""
    from sqlalchemy import text
    from app.db import context_string
    nonce = conn.execute(text("SELECT assure_context_nonce()")).scalar_one()
    conn.execute(text("SELECT set_config('app.context', :c, true)"),
                 {"c": context_string(nonce, tenant=tenant, actor=actor, session=session, flags=flags)})
