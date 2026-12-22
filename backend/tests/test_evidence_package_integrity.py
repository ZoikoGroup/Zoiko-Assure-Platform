"""EIP-05: signed evidence packages are audited when created and downloaded, a stored package that is no longer the one
that was signed and recorded is refused on download, and a build that does not commit leaves no package file.

ZA-EVD-001 EVD-REQ-026 (a package is immutable after signing) and EVD-REQ-035 (export access to evidence is logged).
The recorded manifest_hash is the anchor: a file re-signed with the current key over a different manifest is still not
the recorded package.
"""
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from conftest import H

AUDITOR = "actor-audit"


def _create(client, *, c=None):
    obls = client.get("/api/obligations", headers=H("actor-cco")).json()
    return (c or client).post("/api/packages", headers=H(AUDITOR), json={
        "entity_id": "entity-eu", "period_from": "2026-07-01T00:00:00Z", "period_to": "2026-10-01T00:00:00Z",
        "obligation_lineage_ids": [o["lineage_id"] for o in obls if o["latest_snapshot"]]})


def _audit(action: str, object_id: str) -> list:
    from app.db import AdminSession
    from app.models import AuditEvent
    with AdminSession() as db:
        return [tuple(r) for r in db.execute(
            select(AuditEvent.actor_id, AuditEvent.tenant_id, AuditEvent.new_state, AuditEvent.reason)
            .where(AuditEvent.action == action, AuditEvent.object_id == object_id).order_by(AuditEvent.record_seq))]


def _package_rows() -> int:
    from app.db import AdminSession
    from app.models import EvidencePackage
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(EvidencePackage)).scalar_one()


def _files() -> set:
    from app.engines.evidence import PACKAGE_DIR
    return {p.name for p in PACKAGE_DIR.iterdir()}


def _rezip(raw: bytes, replace=None, drop=(), extra=()) -> bytes:
    replace = replace or {}
    src, buf = zipfile.ZipFile(io.BytesIO(raw)), io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for name in src.namelist():
            if name not in drop:
                out.writestr(name, replace.get(name, src.read(name)))
        for name, data in extra:
            out.writestr(name, data)
    return buf.getvalue()


def _first_member(raw: bytes) -> str:
    return sorted(json.loads(zipfile.ZipFile(io.BytesIO(raw)).read("package-manifest.json"))["members"])[0]


def _resigned_manifest(raw: bytes) -> bytes:
    """A package whose manifest was changed and then re-signed with the current key: it verifies on its own, but it is
    not the manifest recorded when the package was signed."""
    from app.engines import keys
    from app.platform import canonical_json
    z = zipfile.ZipFile(io.BytesIO(raw))
    manifest = json.loads(z.read("package-manifest.json"))
    manifest["disclaimer"] = manifest["disclaimer"] + " (edited)"
    mbytes = canonical_json(manifest)
    return _rezip(raw, replace={"package-manifest.json": mbytes, "SIGNATURE": keys.sign(mbytes)})


def _wrong_signature(raw: bytes) -> bytes:
    from app.engines import keys
    return _rezip(raw, replace={"SIGNATURE": keys.sign(b"some other manifest")})


TAMPERS = {
    "member_changed": lambda raw: _rezip(raw, replace={_first_member(raw): b'{"tampered": true}'}),
    "member_removed": lambda raw: _rezip(raw, drop=(_first_member(raw),)),
    "unsigned_member_added": lambda raw: _rezip(raw, extra=[("evidence/extra.json", b"{}")]),
    "manifest_resigned": _resigned_manifest,
    "signature_wrong": _wrong_signature,
    "signature_removed": lambda raw: _rezip(raw, drop=("SIGNATURE",)),
    "not_a_zip": lambda raw: b"not a zip archive",
    "truncated": lambda raw: raw[: len(raw) // 2],
    "empty": lambda raw: b"",
}


@pytest.fixture(scope="module")
def package(client):
    r = _create(client)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def stored(package):
    """The stored file of the module's package, restored after each test."""
    from app.engines.evidence import PACKAGE_DIR
    path = PACKAGE_DIR / package["file_ref"]
    original = path.read_bytes()
    yield path, original
    path.write_bytes(original)


# ---------------------------------------------------------------- audit of creation and download
def test_creating_a_package_is_audited_with_actor_tenant_and_manifest(client, package):
    from app.seed import DEMO_TENANT_ID
    assert _audit("evidence_package.create", package["package_id"]) == [
        (AUDITOR, DEMO_TENANT_ID, None, f"manifest {package['manifest_hash']}")]


def test_an_intact_package_is_served_unchanged_and_the_download_is_audited(client, package, stored):
    from app.seed import DEMO_TENANT_ID
    path, original = stored
    before = len(_audit("evidence_package.download", package["package_id"]))
    r = client.get(f"/api/packages/{package['package_id']}/download", headers=H(AUDITOR))
    assert r.status_code == 200, r.text
    assert r.content == original
    assert r.headers["content-type"] == "application/zip"
    assert f'filename="zoiko-assure-package-{package["package_id"]}.zip"' in r.headers["content-disposition"]
    rows = _audit("evidence_package.download", package["package_id"])
    assert rows[before:] == [(AUDITOR, DEMO_TENANT_ID, "SERVED", f"manifest {package['manifest_hash']}")]


# ---------------------------------------------------------------- a stored package that is not the signed one
@pytest.mark.parametrize("tamper", sorted(TAMPERS))
def test_a_tampered_stored_package_is_refused_and_the_refusal_is_audited(client, package, stored, tamper):
    from app.seed import DEMO_TENANT_ID
    path, original = stored
    path.write_bytes(TAMPERS[tamper](original))
    before = len(_audit("evidence_package.download", package["package_id"]))
    r = client.get(f"/api/packages/{package['package_id']}/download", headers=H(AUDITOR))
    assert r.status_code == 409, (tamper, r.status_code)
    assert "integrity" in r.json()["detail"]
    assert r.headers["content-type"].startswith("application/json")  # no package bytes are served
    rows = _audit("evidence_package.download", package["package_id"])
    assert len(rows) == before + 1
    actor, tenant, outcome, reason = rows[-1]
    assert (actor, tenant, outcome) == (AUDITOR, DEMO_TENANT_ID, "REFUSED") and reason, rows[-1]


def test_a_missing_stored_package_is_refused_and_audited(client, package, stored):
    path, _ = stored
    path.unlink()
    r = client.get(f"/api/packages/{package['package_id']}/download", headers=H(AUDITOR))
    assert r.status_code == 409
    assert _audit("evidence_package.download", package["package_id"])[-1][2] == "REFUSED"


def test_restoring_the_signed_file_makes_the_package_downloadable_again(client, package, stored):
    path, original = stored
    path.write_bytes(TAMPERS["member_changed"](original))
    assert client.get(f"/api/packages/{package['package_id']}/download", headers=H(AUDITOR)).status_code == 409
    path.write_bytes(original)
    r = client.get(f"/api/packages/{package['package_id']}/download", headers=H(AUDITOR))
    assert r.status_code == 200 and r.content == original


def test_the_integrity_check_names_each_defect():
    """The engine check itself, on the module's own kinds of tampering (no request needed)."""
    from types import SimpleNamespace

    from app.engines import keys
    from app.engines.evidence import stored_package_problems
    from app.platform import canonical_json
    import hashlib
    members = {"a.json": b"{}", "b.json": b"[]"}
    manifest = {"members": {p: hashlib.sha256(b).hexdigest() for p, b in members.items()}}
    mbytes = canonical_json(manifest)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("package-manifest.json", mbytes)
        z.writestr("SIGNATURE", keys.sign(mbytes))
        for p, b in members.items():
            z.writestr(p, b)
    raw = buf.getvalue()
    pkg = SimpleNamespace(manifest_hash=hashlib.sha256(mbytes).hexdigest(), signer_key_id=keys.signer_key_id())
    assert stored_package_problems(pkg, raw) == []
    assert stored_package_problems(pkg, _rezip(raw, replace={"a.json": b"{1}"})) == [
        "1 member(s) missing or not matching their signed digest"]
    assert stored_package_problems(pkg, _rezip(raw, extra=[("c.json", b"{}")])) == [
        "1 member(s) not in the signed manifest"]
    assert stored_package_problems(pkg, _wrong_signature(raw)) == ["the package signature does not verify"]
    assert stored_package_problems(pkg, _rezip(raw, drop=("SIGNATURE",))) == ["the package signature is missing"]
    assert stored_package_problems(pkg, _rezip(raw, drop=("package-manifest.json",))) == [
        "the stored package file is not a readable package"]
    other = SimpleNamespace(manifest_hash="0" * 64, signer_key_id=keys.signer_key_id())
    assert stored_package_problems(other, raw) == [
        "the package manifest is not the one recorded when the package was signed"]
    # A package signed with an earlier key: its digests are still checked, its signature cannot be.
    rotated = SimpleNamespace(manifest_hash=pkg.manifest_hash, signer_key_id="an-earlier-key")
    assert stored_package_problems(rotated, _wrong_signature(raw)) == []
    assert stored_package_problems(rotated, _rezip(raw, replace={"b.json": b"[1]"})) == [
        "1 member(s) missing or not matching their signed digest"]


# ---------------------------------------------------------------- a build that does not commit leaves no file
def test_a_build_that_fails_before_its_row_is_recorded_leaves_no_package_file(client, monkeypatch):
    """The package's own signed event fails: the archive was built and signed in memory, but nothing was recorded."""
    from app.engines import evidence as evd
    real, reached = evd.emit, []

    def refuse_package_event(db, **kw):
        if kw.get("event_type") == "evidence.package_signed":
            reached.append(kw["aggregate_id"])
            raise RuntimeError("event store unavailable")
        return real(db, **kw)
    monkeypatch.setattr(evd, "emit", refuse_package_event)
    files, rows = _files(), _package_rows()
    r = _create(client, c=TestClient(client.app, raise_server_exceptions=False))
    assert r.status_code == 500
    assert len(reached) == 1  # the build got as far as its own event
    assert _files() == files and _package_rows() == rows


def test_a_build_whose_commit_fails_leaves_no_package_file(client):
    from app.db import SessionLocal
    from app.models import EvidencePackage

    def refuse_package_commit(db):
        if any(isinstance(o, EvidencePackage) for o in db.identity_map.values()):
            raise RuntimeError("commit refused")
    event.listen(SessionLocal, "before_commit", refuse_package_commit)
    try:
        files, rows = _files(), _package_rows()
        r = _create(client, c=TestClient(client.app, raise_server_exceptions=False))
    finally:
        event.remove(SessionLocal, "before_commit", refuse_package_commit)
    assert r.status_code == 500
    assert _files() == files and _package_rows() == rows


def test_a_build_whose_audit_record_fails_leaves_no_package_file(client, monkeypatch):
    import app.platform as platform
    real = platform.audit

    def refuse_create_audit(db, **kw):
        if kw.get("action") == "evidence_package.create":
            raise RuntimeError("audit store unavailable")
        return real(db, **kw)
    monkeypatch.setattr(platform, "audit", refuse_create_audit)
    files, rows = _files(), _package_rows()
    r = _create(client, c=TestClient(client.app, raise_server_exceptions=False))
    assert r.status_code == 500
    assert _files() == files and _package_rows() == rows


def test_a_successful_build_leaves_exactly_its_own_file(client):
    files = _files()
    r = _create(client)
    assert r.status_code == 200, r.text
    assert _files() - files == {r.json()["file_ref"]}
