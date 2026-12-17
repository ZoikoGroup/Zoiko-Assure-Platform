"""BLD-008..012: source records, reviewer separation, signed atomic releases, revocation, the 18 seed FAQs (all DRAFT).
FX-03 revocation race, CT-10 replay/out-of-order, UAT-03/04/06/07 negatives. Synthetic data only."""
import datetime as dt
import json

import pytest

from app.evidox import corpus, editorial
from app.evidox.config import Settings
from app.evidox.editorial import Actor, GovernanceError
from app.evidox.store import FaqRevision, Store

ED, ED2 = Actor("erin", "editor"), Actor("eli", "editor")
R1, R2, R3 = Actor("rae", "reviewer"), Actor("ravi", "reviewer"), Actor("rosa", "reviewer")
RM = Actor("max", "release_manager")
NOW = dt.datetime.now(dt.timezone.utc)
PAST, FUTURE = NOW - dt.timedelta(days=30), NOW + dt.timedelta(days=365)


@pytest.fixture()
def env(tmp_path):
    s = Settings(mode="mock", database_url=f"sqlite:///{(tmp_path / 'g.db').as_posix()}", citation_hosts=("example.org",))
    st = Store(s.database_url)
    st.create_schema()
    corpus.CACHE.invalidate()
    with st.session() as db:
        yield s, db


def src(s, db, sid="ZA-PUB-001", rev="r1", **kw):
    args = dict(source_id=sid, revision=rev, canonical_url=f"https://www.example.org/{sid.lower()}", title="Overview",
                owner_role="Product", licence="owned", provenance="published product overview, synthetic",
                spans=["Zoiko Assure is designed to connect regulation to evidence."], valid_from=PAST, valid_to=FUTURE)
    args.update(kw)
    return editorial.add_source_revision(db, s, ED, **args)


def publish(s, db, sid="ZA-PUB-001", rev="r1", **kw):
    src(s, db, sid, rev, **kw)
    editorial.submit_source_revision(db, ED, sid, rev)
    editorial.approve_source_revision(db, R1, sid, rev, "checked against live page")


def approved_faq(s, db, kb="KB-01", sid="ZA-PUB-001"):
    editorial.import_seed(db, ED, [{"kb_id": kb, "title": "t", "draft_text": "Designed to help.", "owner": "Product", "high_risk": False}])
    editorial.edit_faq(db, ED, kb, stage="TARGET", span_ids=[f"{sid}:r1:1"])
    editorial.submit_faq(db, ED, kb)
    assert editorial.approve_faq(db, R1, kb, "ok") == "APPROVED"


# ---- BLD-008 ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw,msg", [
    (dict(licence=""), "licence"), (dict(licence="scraped"), "licence"), (dict(provenance=" "), "provenance"),
    (dict(spans=["", "  "]), "span"), (dict(valid_to=PAST - dt.timedelta(days=1)), "valid_to"),
    (dict(canonical_url="http://www.example.org/x"), "https"), (dict(canonical_url="https://user:pw@www.example.org/x"), "https"),
    (dict(canonical_url="https://10.0.0.1/x"), "public DNS"), (dict(canonical_url="https://evil.test/x"), "allow-list"),
    (dict(canonical_url="javascript:alert(1)"), "https"), (dict(expected_sha256="0" * 64), "fingerprint"),
    (dict(source_id="bad id!"), "invalid"), (dict(revision="1"), "invalid")])
def test_invalid_source_revisions_are_rejected_before_release(env, kw, msg):
    s, db = env
    with pytest.raises(GovernanceError, match=msg):
        src(s, db, **kw)


def test_drafts_and_unreviewed_revisions_have_no_public_visibility(env):
    s, db = env
    src(s, db)
    assert corpus.revision_eligibility(db, "ZA-PUB-001", "r1") == "not published (draft)"
    assert corpus.span_eligibility(db, "ZA-PUB-001:r1:1") == "not published (draft)"


def test_revisions_are_immutable_and_url_cannot_change(env):
    s, db = env
    src(s, db)
    with pytest.raises(GovernanceError, match="already exists"):
        src(s, db)
    with pytest.raises(GovernanceError, match="canonical URL"):
        src(s, db, rev="r2", canonical_url="https://www.example.org/other")


# ---- BLD-009: separation of duties -----------------------------------------------------------------------------------
def test_editor_cannot_self_approve_and_roles_are_enforced(env):
    s, db = env
    src(s, db)
    editorial.submit_source_revision(db, ED, "ZA-PUB-001", "r1")
    with pytest.raises(GovernanceError, match="may not"):
        editorial.approve_source_revision(db, ED, "ZA-PUB-001", "r1", "me")
    with pytest.raises(GovernanceError, match="own"):
        editorial.approve_source_revision(db, Actor("erin", "reviewer"), "ZA-PUB-001", "r1", "same person, other hat")
    with pytest.raises(GovernanceError, match="reason"):
        editorial.approve_source_revision(db, R1, "ZA-PUB-001", "r1", " ")
    with pytest.raises(GovernanceError, match="may not"):
        editorial.add_source_revision(db, s, R1, **dict(source_id="ZA-PUB-009", revision="r1", canonical_url="https://www.example.org/9",
                                      title="x", owner_role="p", licence="owned", provenance="p", spans=["a"], valid_from=PAST))


def test_high_risk_faq_needs_two_distinct_reviewers_and_editors_cannot_review(env):
    s, db = env
    publish(s, db)
    editorial.import_seed(db, ED, [{"kb_id": "KB-12", "title": "AI", "draft_text": "Designed to assist.", "owner": "AI Governance", "high_risk": True}])
    editorial.edit_faq(db, ED2, "KB-12", stage="TARGET", span_ids=["ZA-PUB-001:r1:1"])
    editorial.submit_faq(db, ED, "KB-12")
    with pytest.raises(GovernanceError, match="own"):
        editorial.approve_faq(db, Actor("erin", "reviewer"), "KB-12", "x")
    with pytest.raises(GovernanceError, match="edited"):
        editorial.approve_faq(db, Actor("eli", "reviewer"), "KB-12", "x")
    assert editorial.approve_faq(db, R1, "KB-12", "first") == "IN_REVIEW"
    with pytest.raises(GovernanceError, match="already"):
        editorial.approve_faq(db, R1, "KB-12", "again")
    assert editorial.approve_faq(db, R2, "KB-12", "second") == "APPROVED"


def test_every_change_is_audited_with_actor_and_reason(env):
    s, db = env
    publish(s, db)
    from app.evidox.store import EditorialAudit
    rows = db.query(EditorialAudit).all()
    assert [r.action for r in rows] == ["source.revision.create", "source.revision.submit", "source.revision.approve"]
    assert rows[-1].actor == "rae" and rows[-1].reason == "checked against live page"


# ---- BLD-012: the 18 seed FAQs ---------------------------------------------------------------------------------------
def test_seed_imports_18_drafts_and_none_are_publishable(env):
    s, db = env
    seed = json.loads((editorial.__file__.replace("editorial.py", "governance/seed_faq_draft.json") and
                       open(editorial.__file__.replace("editorial.py", "governance/seed_faq_draft.json"), encoding="utf-8")).read())
    assert editorial.import_seed(db, ED, seed["records"]) == 18
    assert editorial.import_seed(db, ED, seed["records"]) == 0          # idempotent, never overwrites
    states = {f.state for f in db.query(FaqRevision)}
    assert states == {"DRAFT"}
    assert db.query(FaqRevision).filter_by(kb_id="KB-18").one().intended_answer_kind == "boundary"
    for f in db.query(FaqRevision):
        blockers = editorial.faq_blockers(db, f)
        assert "explicit capability stage not set" in blockers and "no source span bound" in blockers
        with pytest.raises(GovernanceError, match="cannot submit"):
            editorial.submit_faq(db, ED, f.kb_id)
    with pytest.raises(GovernanceError, match="no approved|nothing is approved"):
        corpus.build_release(db, s, RM, "REL-EMPTY")                       # nothing approved -> nothing to release


def test_faq_needs_stage_and_eligible_source_and_blocks_placeholders(env):
    s, db = env
    src(s, db)                                                              # draft source only
    editorial.import_seed(db, ED, [{"kb_id": "KB-01", "title": "t", "draft_text": "SOURCE_REQUIRED here", "owner": "Product", "high_risk": False}])
    editorial.edit_faq(db, ED, "KB-01", span_ids=["ZA-PUB-001:r1:1"])
    b = editorial.faq_blockers(db, db.query(FaqRevision).one())
    assert any("placeholder" in x for x in b) and any("stage" in x for x in b) and any("not published" in x for x in b)
    with pytest.raises(GovernanceError):
        editorial.edit_faq(db, ED, "KB-01", stage="DONE")


def test_approved_faq_is_immutable_new_revision_is_a_fresh_draft(env):
    s, db = env
    publish(s, db)
    approved_faq(s, db)
    with pytest.raises(GovernanceError, match="only a DRAFT"):
        editorial.edit_faq(db, ED, "KB-01", text="sneaky change")
    nxt = editorial.new_faq_revision(db, ED2, "KB-01")
    assert nxt.state == "DRAFT" and nxt.revision == 2 and nxt.created_by == "eli"


# ---- BLD-010: signed atomic releases ---------------------------------------------------------------------------------
def test_release_build_activate_and_servable_view(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    editorial.import_seed(db, ED, [{"kb_id": "KB-02", "title": "draft only", "draft_text": "Not approved.", "owner": "P"}])
    rel = corpus.build_release(db, s, RM, "REL-1")
    m = json.loads(rel.manifest_json)
    assert [r["kb_id"] for r in m["records"]] == ["KB-01"]                  # the unapproved DRAFT is absent
    assert corpus.servable_records(db, s) == []                             # built, not active: nothing served
    corpus.activate_release(db, s, RM, "REL-1")
    assert [r["kb_id"] for r in corpus.servable_records(db, s)] == ["KB-01"]
    with pytest.raises(GovernanceError, match="immutable"):
        corpus.build_release(db, s, RM, "REL-1")
    with pytest.raises(GovernanceError, match="may not"):
        corpus.activate_release(db, s, ED, "REL-1")


def test_tampered_release_is_rejected_and_never_served(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1")
    corpus.activate_release(db, s, RM, "REL-1")
    rel = db.get(corpus.CorpusRelease, "REL-1")
    rel.manifest_json = rel.manifest_json.replace("Designed to help.", "Guaranteed compliant.")
    corpus.CACHE.invalidate()
    assert corpus.servable_records(db, s) == []                              # fail closed
    with pytest.raises(GovernanceError, match="digest"):
        corpus.activate_release(db, s, RM, "REL-1")


def test_expired_source_leaves_the_release_without_a_rebuild(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    assert corpus.servable_records(db, s, now=FUTURE + dt.timedelta(days=1)) == []
    with pytest.raises(GovernanceError, match="not releasable"):
        from app.evidox.store import SourceRevision
        db.query(SourceRevision).update({"valid_to": NOW - dt.timedelta(seconds=1)})
        corpus.build_release(db, s, RM, "REL-2")


def test_mode_other_than_mock_cannot_activate_while_d03_is_open(env):
    import dataclasses
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1")
    live = dataclasses.replace(s, mode="integrated", release_signing_key="k" * 40)
    with pytest.raises(GovernanceError, match="D-03"):
        corpus.activate_release(db, live, RM, "REL-1")


def test_rollback_restores_previous_signed_release(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    publish(s, db, "ZA-PUB-002"); approved_faq(s, db, "KB-02", "ZA-PUB-002")
    corpus.build_release(db, s, RM, "REL-2"); corpus.activate_release(db, s, RM, "REL-2")
    assert len(corpus.servable_records(db, s)) == 2
    assert corpus.rollback_release(db, s, RM) == "REL-1"
    assert [r["kb_id"] for r in corpus.servable_records(db, s)] == ["KB-01"]
    from app.evidox.store import ReleaseActivation
    assert [(a.release_id, a.action) for a in db.query(ReleaseActivation).order_by(ReleaseActivation.id)] == \
           [("REL-1", "activate"), ("REL-2", "activate"), ("REL-1", "rollback")]   # history only grows


def test_rollback_skips_releases_that_are_no_longer_eligible(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    publish(s, db, "ZA-PUB-002"); approved_faq(s, db, "KB-02", "ZA-PUB-002")
    corpus.build_release(db, s, RM, "REL-2"); corpus.activate_release(db, s, RM, "REL-2")
    corpus.revoke_source_revision(db, R1, "ZA-PUB-001", "r1", "superseded")  # REL-1 now contains a revoked source
    with pytest.raises(GovernanceError, match="no earlier eligible"):
        corpus.rollback_release(db, s, RM)


# ---- BLD-011: revocation ---------------------------------------------------------------------------------------------
def test_revocation_takes_effect_immediately_and_demotes_the_faq(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    assert corpus.servable_records(db, s)
    out = corpus.revoke_source_revision(db, R1, "ZA-PUB-001", "r1", "superseded")
    assert out["status"] == "applied"
    assert corpus.servable_records(db, s) == []                              # no rebuild needed
    assert db.query(FaqRevision).one().state == "REVOKED"
    from app.evidox.store import EventLog
    types = [e.event_type for e in db.query(EventLog).order_by(EventLog.occurred_at)]
    assert "source.revoked" in types and "evidox.source.revoked" in types


def test_revocation_race_in_flight_answer_is_suppressed_at_commit(env):
    s, db = env                                                              # FX-03
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    spans = ["ZA-PUB-001:r1:1"]
    assert corpus.recheck_at_commit(db, spans, "REL-1") is True              # verified while still approved...
    corpus.revoke_source_revision(db, R1, "ZA-PUB-001", "r1", "legal_hold")  # ...revoked before commit
    assert corpus.recheck_at_commit(db, spans, "REL-1") is False


def test_recheck_fails_when_release_changed_mid_generation(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    corpus.build_release(db, s, RM, "REL-2"); corpus.activate_release(db, s, RM, "REL-2")
    assert corpus.recheck_at_commit(db, ["ZA-PUB-001:r1:1"], "REL-1") is False


def test_duplicate_replayed_and_out_of_order_events_cannot_resurrect(env):
    s, db = env                                                              # CT-10
    publish(s, db)
    env_ = {"event_id": "evt_dup_001", "event_type": "source.revoked", "schema_version": 1,
            "payload": {"source_id": "ZA-PUB-001", "revision": "r1", "reason_code": "superseded"}}
    assert corpus.consume_source_revoked(db, env_)["status"] == "applied"
    assert corpus.consume_source_revoked(db, env_)["status"] == "duplicate_ignored"
    from app.evidox.store import EventLog
    n = db.query(EventLog).count()
    corpus.consume_source_revoked(db, env_)
    assert db.query(EventLog).count() == n                                   # duplicates repeat no side effects
    # revocation arrives BEFORE the revision is ever created
    early = {**env_, "event_id": "evt_early_01", "payload": {"source_id": "ZA-PUB-077", "revision": "r1", "reason_code": "withdrawn"}}
    corpus.consume_source_revoked(db, early)
    with pytest.raises(GovernanceError, match="revoked"):
        src(s, db, "ZA-PUB-077", "r1")
    # and a revoked revision cannot be approved afterwards
    src(s, db, "ZA-PUB-002", "r1"); editorial.submit_source_revision(db, ED, "ZA-PUB-002", "r1")
    corpus.consume_source_revoked(db, {**env_, "event_id": "evt_late_001", "payload": {"source_id": "ZA-PUB-002", "revision": "r1", "reason_code": "x"}})
    with pytest.raises(GovernanceError):
        editorial.approve_source_revision(db, R1, "ZA-PUB-002", "r1", "trying")


def test_unsupported_event_versions_and_types_are_refused(env):
    s, db = env
    base = {"event_id": "evt_x", "event_type": "source.revoked", "schema_version": 2, "payload": {"source_id": "A", "revision": "r1"}}
    with pytest.raises(GovernanceError):
        corpus.consume_source_revoked(db, base)
    with pytest.raises(GovernanceError):
        corpus.consume_source_revoked(db, {**base, "schema_version": 1, "event_type": "source.deleted"})


def test_event_payloads_carry_no_text(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    corpus.revoke_source_revision(db, R1, "ZA-PUB-001", "r1", "superseded")
    from app.evidox.store import EventLog
    blob = " ".join(e.payload_json for e in db.query(EventLog))
    assert "Zoiko Assure is designed" not in blob and "Designed to help" not in blob


# ---- Wave 5 addition (RB-02): withdraw one answer without touching its source or the release -------------------------
def test_withdrawn_faq_leaves_service_immediately_but_the_source_and_release_stay(env):
    s, db = env
    publish(s, db); approved_faq(s, db)
    editorial.import_seed(db, ED, [{"kb_id": "KB-02", "title": "t2", "draft_text": "Designed to assist.", "owner": "Product", "high_risk": False}])
    editorial.edit_faq(db, ED, "KB-02", stage="TARGET", span_ids=["ZA-PUB-001:r1:1"])
    editorial.submit_faq(db, ED, "KB-02"); editorial.approve_faq(db, R1, "KB-02", "ok")
    corpus.build_release(db, s, RM, "REL-1"); corpus.activate_release(db, s, RM, "REL-1")
    assert {r["kb_id"] for r in corpus.servable_records(db, s)} == {"KB-01", "KB-02"}
    with pytest.raises(GovernanceError, match="may not"):
        editorial.withdraw_faq(db, ED, "KB-01", "misleading")
    with pytest.raises(GovernanceError, match="reason"):
        editorial.withdraw_faq(db, R1, "KB-01", " ")
    editorial.withdraw_faq(db, R1, "KB-01", "implied certification")
    assert {r["kb_id"] for r in corpus.servable_records(db, s)} == {"KB-02"}          # no rebuild needed
    assert corpus.revision_eligibility(db, "ZA-PUB-001", "r1") is None                  # the source is untouched
    with pytest.raises(GovernanceError, match="only an APPROVED"):
        editorial.withdraw_faq(db, R1, "KB-01", "twice")
