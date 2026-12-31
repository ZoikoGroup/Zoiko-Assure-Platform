"""What describes an evidence item is refused when it cannot be recorded as given (E7, 30 December 2026).

The defect: no length was checked before the row was written. On PostgreSQL a title over 300 characters, or a file name
over 113 (it is recorded as "upload:<name>" in the 120 characters of source_system), was an unhandled error 500, as was a
content type or classification that is too long, a source checksum of a connector run, and a NUL character in any of
them. SQLite, which checks no length, recorded them all. A date that has no UTC equivalent was an error 500 on both, as
was a connector run's validity that is no number of days or gives no date (31 December 2026).

ZA-API-001 API-REQ-033 "field length ... limits"; 422 "Well-formed request violates domain semantic preconditions".
ZA-EVD-001 HUMAN_UPLOAD records the "original filename/content type": it is never shortened, and a file without a name is
refused. Evidence is created in one place, app.engines.evidence.capture_evidence, which two routes reach: POST
/evidence/upload and POST /ipe/source-runs. The answers are the same on SQLite and PostgreSQL 17.
"""
from __future__ import annotations

import secrets

import pytest
from sqlalchemy import func, select

from conftest import H
from key_evidence_support import answering, new_organisation
from test_ipe_required_checks import RUNS, _payload, _users, world  # noqa: F401

TITLE, FILE_NAME, CLASSIFICATION, CONTENT_TYPE, CHECKSUM = 300, 113, 32, 100, 128
CJK, ASTRAL = "審", "\U0001F512"  # three and four bytes in UTF-8, one character each


@pytest.fixture(scope="module")
def org(client):
    return new_organisation()


def _upload(client, o, *, name="e.txt", content_type="text/plain", content=b"E7", **form):
    data = {"entity_id": o.entity, "title": "Input limits probe", "coverage_from": "2026-07-01T00:00:00Z",
            "coverage_to": "2026-08-01T00:00:00Z", **form}
    return answering(client).post("/api/evidence/upload", headers=H(o.owner), data=data,
                                  files={"file": (name, content, content_type)})


def _upload_named(client, o, name: str):
    """An upload whose part header says exactly ``name``: the test client leaves out an empty name and escapes a NUL."""
    fields = {"entity_id": o.entity, "title": "Input limits probe", "coverage_from": "2026-07-01T00:00:00Z",
              "coverage_to": "2026-08-01T00:00:00Z"}
    body = "".join(f'--E7\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    body += (f'--E7\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: text/plain\r\n\r\n'
             "E7\r\n--E7--\r\n")
    return answering(client).post("/api/evidence/upload", content=body.encode(), headers={
        **H(o.owner), "Content-Type": "multipart/form-data; boundary=E7"})


def _recorded(tenant: str) -> dict:
    """Everything a capture could leave behind: rows of the organisation, the ledger head, the record sequence, files."""
    from app.db import AdminSession
    from app.engines.evidence import OBJECT_DIR
    from app.models import (AuditEvent, EvidenceArtifact, EvidenceLedgerEvent, IdempotencyRecord, IPEEvaluation,
                            OutboxEvent, PopulationManifest, SourceRun, TenantLedgerHead, TestRun)
    from app.platform import current_watermark
    with AdminSession() as db:
        out = {m.__tablename__: db.execute(select(func.count()).select_from(m).where(m.tenant_id == tenant)).scalar_one()
               for m in (EvidenceArtifact, EvidenceLedgerEvent, SourceRun, PopulationManifest, IPEEvaluation, TestRun,
                         OutboxEvent, AuditEvent, IdempotencyRecord)}
        head = db.get(TenantLedgerHead, tenant)
        return {**out, "head": (head.current_seq, head.current_event_hash) if head else None,
                "record_seq": current_watermark(db)["record_seq"],
                "files": sorted(p.name for p in OBJECT_DIR.iterdir())}


def _stored(r):
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    assert r.status_code == 200, r.text
    with AdminSession() as db:
        return db.get(EvidenceArtifact, r.json()["evidence_id"])


def _refused(r, *fields: str) -> list[dict]:
    """422 in the form of every other refused field, naming each field and never repeating what was sent."""
    assert r.status_code == 422, (r.status_code, r.text[:300])
    detail = r.json()["detail"]
    assert [d["loc"] for d in detail] == [["body", f] for f in fields], detail
    assert all(set(d) == {"type", "loc", "msg"} for d in detail)
    return detail


# ------------------------------------------------------------------------------------------------------- the limits
def test_the_limits_are_those_of_the_database():
    """Read from the columns, so a later migration moves both. An upload records its file name behind "upload:"."""
    from app.engines import evidence as evd
    assert {f: evd.field_limit(f) for f in ("title", "source_system", "data_classification", "content_type",
                                            "source_checksum")} == {
        "title": TITLE, "source_system": FILE_NAME + len("upload:"), "data_classification": CLASSIFICATION,
        "content_type": CONTENT_TYPE, "source_checksum": CHECKSUM}


@pytest.mark.parametrize("char", ["a", "é", CJK, ASTRAL], ids=["ascii", "latin", "cjk", "astral"])
def test_a_title_and_a_file_name_of_the_greatest_length_are_recorded_whole(client, org, char):
    """The database counts characters, not bytes."""
    title, name = char * TITLE, char * FILE_NAME
    a = _stored(_upload(client, org, title=title, name=name))
    assert a.title == title and a.source_system == f"upload:{name}"


@pytest.mark.parametrize("char", ["a", CJK, ASTRAL], ids=["ascii", "cjk", "astral"])
@pytest.mark.parametrize("field, limit", [("title", TITLE), ("file", FILE_NAME)])
def test_one_character_more_is_refused_and_leaves_nothing(client, org, field, limit, char):
    before = _recorded(org.tenant)
    text = char * (limit + 1)
    detail = _refused(_upload(client, org, **({"title": text} if field == "title" else {"name": text})), field)
    assert detail[0]["type"] == "string_too_long" and f"at most {limit} characters" in detail[0]["msg"]
    assert ("file name" in detail[0]["msg"]) == (field == "file")
    assert _recorded(org.tenant) == before


def test_the_lengths_the_audit_reported(client, org):
    before = _recorded(org.tenant)
    _refused(_upload(client, org, name="n" * 116 + ".pdf"), "file")
    _refused(_upload(client, org, title="t" * 400), "title")
    assert _recorded(org.tenant) == before


@pytest.mark.parametrize("field, limit", [("data_classification", CLASSIFICATION), ("content_type", CONTENT_TYPE)])
def test_the_other_texts_of_an_upload_have_their_limit_too(client, org, field, limit):
    def value(n):
        return "text/" + "p" * (n - 5) if field == "content_type" else "C" * n
    assert getattr(_stored(_upload(client, org, **{field: value(limit)})), field) == value(limit)
    before = _recorded(org.tenant)
    _refused(_upload(client, org, **{field: value(limit + 1)}), field)
    assert _recorded(org.tenant) == before


def test_every_refused_field_is_named_at_once(client, org):
    before = _recorded(org.tenant)
    _refused(_upload(client, org, title="t" * 301, name="n" * 114, data_classification="C" * 33), "title",
             "data_classification", "file")
    assert _recorded(org.tenant) == before


# ------------------------------------------------------------------------------------------- blank and unstorable text
@pytest.mark.parametrize("title", ["", " ", " \t\r\n ", "\u00a0\u3000"], ids=["empty", "space", "whitespace", "unicode-space"])
def test_a_title_that_says_nothing_is_refused(client, org, title):
    before = _recorded(org.tenant)
    r = _upload(client, org, title=title)
    assert r.status_code == 422 and [d["loc"] for d in r.json()["detail"]] == [["body", "title"]], r.text
    assert _recorded(org.tenant) == before


@pytest.mark.parametrize("name", ["", "   ", "\u3000"], ids=["empty", "space", "unicode-space"])
def test_a_file_without_a_name_is_refused(client, org, name):
    """Its source is then not on record (ZA-EVD-001 HUMAN_UPLOAD "original filename")."""
    before = _recorded(org.tenant)
    _refused(_upload_named(client, org, name), "file")
    assert _recorded(org.tenant) == before


def test_a_nul_character_is_refused(client, org):
    """PostgreSQL cannot store one in text."""
    before = _recorded(org.tenant)
    _refused(_upload(client, org, title="a\x00b"), "title")
    _refused(_upload_named(client, org, "a\x00b.txt"), "file")
    _refused(_upload(client, org, data_classification="A\x00"), "data_classification")
    assert _recorded(org.tenant) == before


@pytest.mark.parametrize("title, name", [
    ("Prüfbericht Q3 – Zugriffsrechte", "Prüfbericht Q3.pdf"), ("第三四半期 アクセス審査", "審査記録 (最終).xlsx"),
    ("مراجعة الوصول", "مراجعة.pdf"), ("Access review " + ASTRAL, ASTRAL + ".txt"),
    ("e\u0301 is not \u00e9", "e\u0301.txt"), ("  Spaces around it  ", " a b .txt")])
def test_ordinary_text_is_recorded_as_it_was_sent(client, org, title, name):
    a = _stored(_upload(client, org, title=title, name=name))
    assert (a.title, a.source_system) == (title, f"upload:{name}")


# --------------------------------------------------------------------------------------- what must not have changed
FIRST, LAST = "0001-01-01T00:00:00", "9999-12-31T23:59:59"  # the calendar's ends, without an offset


@pytest.mark.parametrize("field", ["coverage_from", "coverage_to"])
@pytest.mark.parametrize("instant", [f"{FIRST}+01:00", f"{LAST}-01:00", f"{FIRST}+00:01"])
def test_a_coverage_date_that_cannot_be_recorded_is_refused(client, org, field, instant):
    before = _recorded(org.tenant)
    r = _upload(client, org, **{field: instant})
    assert r.status_code == 422, (r.status_code, r.text[:300])
    [detail] = r.json()["detail"]
    assert detail["loc"] == ["body", field] and "no UTC equivalent" in detail["msg"]
    assert _recorded(org.tenant) == before


@pytest.mark.parametrize("instant, recorded", [
    (f"{FIRST}Z", f"{FIRST}+00:00"), (FIRST, f"{FIRST}+00:00"), ("0001-01-01T01:00:00+01:00", f"{FIRST}+00:00"),
    (f"{FIRST}-01:00", "0001-01-01T01:00:00+00:00"), ("2026-07-01T02:00:00+02:00", "2026-07-01T00:00:00+00:00")])
def test_the_earliest_coverage_dates_are_recorded_as_before(client, org, instant, recorded):
    from app.platform import ensure_utc
    assert ensure_utc(_stored(_upload(client, org, coverage_from=instant)).coverage_from).isoformat() == recorded


def test_a_refused_request_does_not_use_up_its_idempotency_key(client, org):
    key = secrets.token_hex(8)
    _refused(_upload(client, org, title="t" * 301, idempotency_key=key), "title")
    first = _upload(client, org, idempotency_key=key)
    assert _stored(first).title == "Input limits probe"
    assert _upload(client, org, idempotency_key=key).json() == first.json()


def test_an_upload_still_answers_and_records_what_it_did(client, org):
    before = _recorded(org.tenant)
    r = _upload(client, org, content=b"E7 unchanged")
    a, after = _stored(r), _recorded(org.tenant)
    assert r.json() == {"evidence_id": a.evidence_id, "ledger_seq": a.ledger_seq, "acknowledged": True}
    assert (a.origin_class, a.provenance_class, a.review_status, a.data_classification) == (
        "HUMAN_UPLOAD", "P4_MANUAL_UNATTESTED", "PENDING_REVIEW", "CUSTOMER_CONFIDENTIAL")
    assert after["evidence_artifact"] == before["evidence_artifact"] + 1 and len(after["files"]) == len(before["files"]) + 1
    got = client.get(f"/api/evidence/{a.evidence_id}/download", headers=H(org.owner))
    assert got.status_code == 200 and got.content == b"E7 unchanged"


def test_who_may_not_upload_learns_nothing_about_the_fields(client, org):
    """Authorisation and tenant isolation answer first."""
    other = new_organisation()
    assert _upload(client, org, entity_id=other.entity, title="t" * 301).status_code == 404
    r = answering(client).post("/api/evidence/upload", headers=H(org.auditor), files={"file": ("n" * 200, b"x", "text/plain")},
                               data={"entity_id": org.entity, "title": "t" * 301, "coverage_from": "2026-07-01T00:00:00Z",
                                     "coverage_to": "2026-08-01T00:00:00Z"})
    assert r.status_code == 403, r.text


# -------------------------------------------------------------------------------------------------- connector runs
def _run(client, world, checksum=None, **payload):  # noqa: F811
    return answering(client).post(RUNS, headers={**H("actor-owner"), "Idempotency-Key": secrets.token_hex(8)}, json={
        "installation_id": world["installation"], "ipe_policy_version_id": world["full"],
        "payload": {**_payload(_users(2), checksum=checksum), **payload}})


def _tenant_of(world) -> str:  # noqa: F811
    from app.db import AdminSession
    from app.models import ConnectorInstallation
    with AdminSession() as db:
        return db.get(ConnectorInstallation, world["installation"]).tenant_id


def test_a_connector_run_whose_evidence_cannot_be_recorded_leaves_nothing(client, world):  # noqa: F811
    from app.db import AdminSession
    from app.models import ConnectorInstallation, EvidenceArtifact
    with AdminSession() as db:
        tenant = db.get(ConnectorInstallation, world["installation"]).tenant_id
    ok = _run(client, world, "c" * CHECKSUM)
    assert ok.status_code == 200, ok.text
    with AdminSession() as db:
        assert db.get(EvidenceArtifact, ok.json()["evidence_id"]).source_checksum == "c" * CHECKSUM
    before = _recorded(tenant)
    _refused(_run(client, world, "c" * (CHECKSUM + 1)), "source_checksum")
    assert _recorded(tenant) == before


@pytest.mark.parametrize("days", [10 ** 9, 3_000_000, 10 ** 400, "35", None, [35]],
                         ids=["too-many", "past-9999", "huge", "text", "null", "list"])
def test_a_connector_run_without_a_usable_validity_is_refused_and_leaves_nothing(client, world, days):  # noqa: F811
    tenant = _tenant_of(world)
    before = _recorded(tenant)
    r = _run(client, world, validity_days=days)
    assert r.status_code == 422 and "validity_days" in r.json()["detail"], (r.status_code, r.text[:300])
    assert _recorded(tenant) == before


@pytest.mark.parametrize("stated, days", [({}, 35), ({"validity_days": 90}, 90), ({"validity_days": 1.5}, 1.5)],
                         ids=["not-stated", "stated", "part-of-a-day"])
def test_a_connector_runs_validity_is_recorded_as_before(client, world, stated, days):  # noqa: F811
    from datetime import timedelta

    from app.db import AdminSession
    from app.models import EvidenceArtifact
    r = _run(client, world, **stated)
    assert r.status_code == 200, r.text
    with AdminSession() as db:
        a = db.get(EvidenceArtifact, r.json()["evidence_id"])
        assert a.valid_until - a.coverage_to == timedelta(days=days)
