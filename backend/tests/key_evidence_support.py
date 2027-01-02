"""Shared set-up for the key-safety and evidence-integrity tests (test_key_and_evidence_integrity.py,
test_evidence_key_provisioning.py, test_signing_key_integrity.py, test_key_storage_provider.py and
test_key_custody_requirements.py), and for those of evidence and packages. It holds no tests.

Every key these tests use lies in pytest's temporary folders. The evidence modules import key material only through
app.engines.keys, whose folder is redirected here; the session's own (already temporary, tests/conftest.py) key folder is
copied, never written."""
from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from conftest import H, add_principal

MASTER, SIGNING = "master.key", "cell-signing-ed25519.pem"


# ------------------------------------------------------------------------------------------------ key folders
class KeyFolder:
    """A temporary key folder that app.engines.keys reads."""

    def __init__(self, path: Path):
        self.path, self.master, self.signing = path, path / MASTER, path / SIGNING

    @staticmethod
    def restart() -> None:
        """What a new process knows: nothing. The key module keeps a key in memory once it has read it."""
        from app.engines import keys
        for reader in (keys._master, keys.signing_key):
            getattr(reader, "cache_clear", lambda: None)()

    def files(self) -> dict[str, tuple[bytes, int]]:
        """Every file of the folder with its bytes and modification time."""
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(self.path.iterdir()) if p.is_file()}

    def put(self, name: str, data: bytes) -> None:
        (self.path / name).write_bytes(data)
        self.restart()

    def remove(self, name: str) -> None:
        (self.path / name).unlink()
        self.restart()


def _redirect(path: Path, monkeypatch) -> KeyFolder:
    from app.db import DATA_DIR
    from app.engines import keys
    # The application's own folder must already be a throwaway one: these tests never run against real keys.
    assert Path(tempfile.gettempdir()).resolve() in Path(DATA_DIR).resolve().parents, DATA_DIR
    path.mkdir()
    folder = KeyFolder(path)
    monkeypatch.setattr(keys, "KEY_DIR", folder.path)
    monkeypatch.setattr(keys, "SIGNING_KEY_FILE", folder.signing)
    folder.restart()
    return folder


@pytest.fixture
def empty_keys(tmp_path, monkeypatch):
    """The key module on an empty temporary folder, as on a machine whose key files are missing."""
    folder = _redirect(tmp_path / "keys", monkeypatch)
    yield folder
    folder.restart()  # monkeypatch then points the module back at the session's folder, which is read afresh


@pytest.fixture
def session_keys(client, tmp_path, monkeypatch):
    """The key module on a copy of the test session's keys: evidence and packages the session stored stay readable, and
    a test may remove or replace a key without touching the session's own."""
    from app.engines import keys
    source = Path(keys.KEY_DIR)  # both keys were provisioned with the session
    folder = _redirect(tmp_path / "keys", monkeypatch)
    for name in (MASTER, SIGNING):
        shutil.copyfile(source / name, folder.path / name)
    folder.restart()
    yield folder
    folder.restart()


def ed25519_pem() -> bytes:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return private_pem(Ed25519PrivateKey.generate())


def private_pem(key) -> bytes:
    from cryptography.hazmat.primitives import serialization as s
    return key.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())


def outcome(call):
    """(value, None) or (None, the exception it was refused with)."""
    try:
        return call(), None
    except Exception as e:  # noqa: BLE001 - which error a refusal is belongs to the caller's decision, not to these tests
        return None, e


# ------------------------------------------------------------------------------------------------ interleavings
# sys.setprofile reports every return from a built-in function of the creating thread, file operations included. Looking
# at each of them, or starting the other process there, covers every point at which another process could act, without
# threads, timing, or knowledge of how the key file is written.
def at_each_step(run, look) -> None:
    def profile(frame, event, arg):
        if event in ("c_return", "c_exception"):
            look()
    sys.setprofile(profile)
    try:
        run()
    finally:
        sys.setprofile(None)


def seen_while_created(folder: KeyFolder, name: str, use) -> tuple[set, set]:
    """What another process could read at the key's path while `use` creates it, and what is there at the end: (size,
    digest) pairs, because a failing test never prints key bytes."""
    path, seen = folder.path / name, set()

    def contents() -> set:
        data = path.read_bytes() if path.exists() else None
        return set() if data is None else {(len(data), hashlib.sha256(data).hexdigest()[:12])}
    at_each_step(lambda: outcome(use), lambda: seen.update(contents()))
    return seen, contents()


def split_interleavings(folder: KeyFolder, use) -> tuple[int, int]:
    """For every step of a first process that creates a key by `use`, a second one starts and finishes there. How often
    they ended with different keys, or with one that is not stored, and out of how many steps. Either may be refused."""
    steps = split = 0
    while True:
        for p in folder.path.iterdir():
            p.unlink()
        KeyFolder.restart()
        count, second = [0], []

        def start_second():
            count[0] += 1
            if count[0] == steps + 1:
                KeyFolder.restart()
                second.append(outcome(use)[0])
        first = []
        at_each_step(lambda: first.append(outcome(use)[0]), start_second)
        if not second:
            return split, steps  # the first process has no further step
        KeyFolder.restart()
        stored = outcome(use)[0]
        split += len({k for k in (*first, *second, stored) if k is not None}) > 1
        steps += 1


# ------------------------------------------------------------------------------------------------ organisation
def new_organisation() -> SimpleNamespace:
    """An organisation of the calling module's own: nothing it does appears in another module's organisation."""
    from app.db import CELL_ID, AdminSession
    from app.models import LegalEntity, Subject, Tenant
    tag = secrets.token_hex(4)
    o = SimpleNamespace(tenant=f"tenant-kei-{tag}", entity=f"entity-kei-{tag}", owner=f"kei-owner-{tag}",
                        cco=f"kei-cco-{tag}", auditor=f"kei-audit-{tag}")
    with AdminSession() as db:
        db.add(Tenant(tenant_id=o.tenant, legal_name=f"{o.tenant} Group", contracting_region="EU"))
        db.flush()
        db.add(LegalEntity(entity_id=o.entity, tenant_id=o.tenant, legal_name=f"{o.entity} AG", country="DE",
                           home_cell_id=CELL_ID, subject_id=f"s-{o.entity}"))
        db.add(Subject(subject_id=f"s-{o.entity}", tenant_id=o.tenant, entity_id=o.entity, subject_type="LEGAL_ENTITY",
                       display_name=o.entity))
        for actor, role in ((o.owner, "CONTROL_OWNER"), (o.cco, "CCO"), (o.auditor, "INTERNAL_AUDIT")):
            add_principal(db, actor_id=actor, tenant_id=o.tenant, actor_type="HUMAN", display_name=actor, roles=[role])
        db.commit()
    return o


def answering(client) -> TestClient:
    """The same application for a caller that receives the answer to an unhandled error instead of its exception."""
    return TestClient(client.app, raise_server_exceptions=False)


def upload(client, o, content: bytes, **data):
    form = {"entity_id": o.entity, "title": "Key and evidence probe", "coverage_from": "2026-07-01T00:00:00Z",
            "coverage_to": "2026-08-01T00:00:00Z", **data}
    return answering(client).post("/api/evidence/upload", headers=H(o.owner), data=form,
                                  files={"file": ("e.txt", content, "text/plain")})


def captured(client, o, **data) -> SimpleNamespace:
    """A newly captured item: its ID, its plaintext and the stored object."""
    from app.db import AdminSession
    from app.engines.evidence import OBJECT_DIR
    from app.models import EvidenceArtifact
    content = b"KEI-PLAINTEXT-" + secrets.token_hex(24).encode()
    r = upload(client, o, content, **data)
    assert r.status_code == 200, r.text
    evidence_id = r.json()["evidence_id"]
    with AdminSession() as db:
        path = OBJECT_DIR / f"{db.get(EvidenceArtifact, evidence_id).object_key}.bin"
    return SimpleNamespace(id=evidence_id, content=content, path=path, stored=path.read_bytes())


QUARTER = ("2026-07-01T00:00:00Z", "2026-10-01T00:00:00Z")


def today_is(monkeypatch, *at) -> datetime:
    """The UTC instant at which the dashboard, the register and the dossier are read: a day (its noon) or a time. It alone
    decides which of an obligation's periods contains today (engines/current_assurance.py); records keep the real time."""
    from app.engines import current_assurance
    from app.routers import assurance, dashboard
    at = datetime(*(at if len(at) > 3 else (*at, 12)), tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    for module in (current_assurance, assurance, dashboard):
        monkeypatch.setattr(module, "datetime", Clock)
    return at


def proven_obligation(client, o) -> SimpleNamespace:
    """An adopted obligation of the organisation's own with everything a package carries behind it, PROVEN for QUARTER:
    its attestation, determination and evaluation (copies of the seeded organisation's), and one control whose one test
    passed on one captured item. Its ``freeze``, ``test``, ``build`` and ``members`` act through the API."""
    import io
    import json
    import zipfile
    from app.db import AdminSession
    from app.models import (AdoptionAttestation, ApplicabilityDetermination, ApplicabilityEvaluation, ControlTestPolicy,
                            ObligationInstance, SatisfactionExpressionVersion, Subject, TestDefinition, new_id)
    from app.platform import digest, next_record_seq
    start, end = QUARTER
    x = SimpleNamespace(lineage=new_id(), subject=new_id())
    with AdminSession() as db:
        def copy(row, key: str, **values):
            held = {c.key: getattr(row, c.key) for c in row.__table__.columns}
            new = type(row)(**{**held, key: new_id(), "tenant_id": o.tenant,
                               "record_seq" if "record_seq" in held else "record_from_seq": next_record_seq(db), **values})
            db.add(new)
            db.flush()
            return new
        db.add(Subject(subject_id=x.subject, tenant_id=o.tenant, entity_id=o.entity, subject_type="AI_ASSET",
                       display_name=x.subject[:8]))
        known, det, att, ev = db.execute(
            select(ObligationInstance, ApplicabilityDetermination, AdoptionAttestation, ApplicabilityEvaluation)
            .join(ApplicabilityDetermination, ApplicabilityDetermination.revision_id == ObligationInstance.determination_revision_id)
            .join(AdoptionAttestation, AdoptionAttestation.attestation_id == ObligationInstance.attestation_id)
            .join(ApplicabilityEvaluation, ApplicabilityEvaluation.evaluation_id == ApplicabilityDetermination.evaluation_id)
            .where(ObligationInstance.tenant_id == "tenant-zoiko-group", ObligationInstance.lifecycle == "ADOPTED",
                   ObligationInstance.valid_to.is_(None), ObligationInstance.record_to_seq.is_(None))).first()
        ev = copy(ev, "evaluation_id", subject_id=x.subject, evaluation_key=secrets.token_hex(32))
        det = copy(det, "revision_id", lineage_id=new_id(), evaluation_id=ev.evaluation_id, subject_id=x.subject)
        att = copy(att, "attestation_id")
        x.revision = copy(known, "revision_id", lineage_id=x.lineage, entity_id=o.entity, subject_id=x.subject,
                          valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc), attestation_id=att.attestation_id,
                          determination_revision_id=det.revision_id, owner_actor_id=o.cco).revision_id
        ast = {"node_type": "CONTROL", "node_id": "n0", "control_key": "C_ICT_INCIDENT_PROCESS"}
        db.add(SatisfactionExpressionVersion(tenant_id=o.tenant, obligation_lineage_id=x.lineage, version=1, ast=ast,
                                             ast_hash=digest(ast), rationale="probe", record_seq=next_record_seq(db),
                                             valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc)))
        db.commit()
    r = client.post("/api/controls", headers=H(o.owner), json={
        "control_key": ast["control_key"], "subject_id": x.subject, "method": "probe", "valid_from": "2026-01-01T00:00:00Z",
        "automation_requirement": "NONE", "tests": [{"name": "probe", "source_class": "MANUAL"}]})
    assert r.status_code == 200, r.text
    with AdminSession() as db:
        td = db.execute(select(TestDefinition.test_definition_id).join(
            ControlTestPolicy, ControlTestPolicy.policy_version_id == TestDefinition.policy_version_id).where(
            ControlTestPolicy.control_implementation_id == r.json()["control_implementation_id"])).scalar_one()

    def test(result: str, evidence=(), window=QUARTER) -> dict:
        r = client.post("/api/test-runs", headers=H(o.owner), json={
            "test_definition_id": td, "occurred_at": window[0], "window_from": window[0], "window_to": window[1],
            "result": result, "source_system": "probe", "evidence_ids": list(evidence)})
        assert r.status_code == 200, r.text
        return r.json()

    def freeze(**body) -> dict:
        r = client.post(f"/api/obligations/{x.lineage}/snapshots", headers=H(o.cco),
                        json={"period_from": start, "period_to": end, **body})
        assert r.status_code == 200, r.text
        return r.json()

    def build(expect: int = 200, **body):
        """The answer to a package request; a stored package with ``members``, the files it holds."""
        r = answering(client).post("/api/packages", headers=H(o.auditor), json={
            "entity_id": o.entity, "period_from": start, "period_to": end, "obligation_lineage_ids": [x.lineage], **body})
        assert r.status_code == expect, r.text
        return r.json()

    def members(package: dict) -> dict:
        r = client.get(f"/api/packages/{package['package_id']}/download", headers=H(o.auditor))
        assert r.status_code == 200, r.text
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            return {n: z.read(n) for n in z.namelist()}

    x.definition, x.test, x.freeze, x.build, x.members = td, test, freeze, build, members
    x.manifest = lambda package: json.loads(members(package)["package-manifest.json"])
    x.item = captured(client, o, coverage_from=start, coverage_to=end, validity_days="400")
    test("PASS", [x.item.id])
    return x


@contextmanager
def under_another_key():
    """What an installation may hold from before a capture asked whose key it uses (app/engines/custody.py): evidence
    captured here, under whatever key is stored, is accepted."""
    from app.engines import custody
    asked, custody.require_own_master_key = custody.require_own_master_key, lambda db, tenant_id: None
    try:
        yield
    finally:
        custody.require_own_master_key = asked


def fetch(client, o, item):
    return answering(client).get(f"/api/evidence/{item.id}/download", headers=H(o.auditor))


def assert_not_served(r, item) -> None:
    """Refused, whatever the status: no payload bytes and no attachment. The status and body are an open decision."""
    assert r.status_code >= 400, r.status_code
    assert item.content not in r.content and b"KEI-PLAINTEXT" not in r.content
    assert "content-disposition" not in r.headers


# ------------------------------------------------------------------------------------------------ what was recorded
def records(evidence_id: str) -> SimpleNamespace:
    """Everything on record about one item: audit actions, outbox events and ledger events, in the order in which they
    were recorded, and issues."""
    from app.db import AdminSession
    with AdminSession() as db:
        return records_in(db, evidence_id)


def records_in(db, evidence_id: str) -> SimpleNamespace:
    from app.models import AuditEvent, EvidenceLedgerEvent, Issue, OutboxEvent
    column = lambda c, where, *order: list(db.execute(select(c).where(where).order_by(*order)).scalars())  # noqa: E731
    return SimpleNamespace(
        audit=column(AuditEvent.action, AuditEvent.object_id == evidence_id, AuditEvent.record_seq),
        outbox=column(OutboxEvent.event_type, OutboxEvent.aggregate_id == evidence_id, OutboxEvent.record_seq),
        ledger=column(EvidenceLedgerEvent.event_type, EvidenceLedgerEvent.evidence_id == evidence_id,
                      EvidenceLedgerEvent.ledger_seq),
        issues=column(Issue.issue_type, Issue.source_ref_id == evidence_id))


def artifacts(o) -> int:
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    with AdminSession() as db:
        return db.execute(select(func.count()).select_from(EvidenceArtifact).where(
            EvidenceArtifact.tenant_id == o.tenant)).scalar_one()


def verified(o, item) -> SimpleNamespace:
    """The evidence engine's own verification, rolled back: its result (or refusal) and what it would have recorded. A
    check made while a key is missing or wrong is therefore never kept as a damage record, even in the test database."""
    from app.db import AdminSession
    from app.engines.evidence import verify_evidence
    from app.models import EvidenceArtifact
    before = records(item.id)
    with AdminSession() as db:
        result, refusal = outcome(lambda: verify_evidence(db, db.get(EvidenceArtifact, item.id), o.auditor))
        if refusal is None:
            db.flush()
            would = records_in(db, item.id)
        else:
            would = before
        db.rollback()
    assert records(item.id) == before
    checks = {c["check"]: c["result"] for c in result["checks"]} if result else {}
    return SimpleNamespace(result=result and result["result"], checks=checks, refusal=refusal, records=would)


# ------------------------------------------------------------------------------------------------ damage
def _other_ciphertext(item) -> bytes:
    from app.engines import keys
    return keys.encrypt_payload("another-tenant", "another-item", item.content)[0]


DAMAGE = {
    "missing": lambda item: item.path.unlink(),
    "altered": lambda item: item.path.write_bytes(item.stored[:-1] + bytes([item.stored[-1] ^ 0xFF])),
    "empty": lambda item: item.path.write_bytes(b""),
    "cut_to_4_bytes": lambda item: item.path.write_bytes(item.stored[:4]),
    "cut_in_half": lambda item: item.path.write_bytes(item.stored[: len(item.stored) // 2]),
    "extended": lambda item: item.path.write_bytes(item.stored + b"\0"),
    "swapped": lambda item: item.path.write_bytes(_other_ciphertext(item)),  # validly encrypted, for another item
}


@contextmanager
def damaged(item, kind: str):
    """The stored object damaged, then put back as it was."""
    DAMAGE[kind](item)
    try:
        yield
    finally:
        item.path.write_bytes(item.stored)


@contextmanager
def unreadable(path: Path):
    """A path that exists and cannot be read as a file, by a real operating-system error on every platform (a folder of
    that name); the file is then put back."""
    original = path.read_bytes()
    path.unlink()
    os.mkdir(path)
    try:
        yield
    finally:
        os.rmdir(path)
        path.write_bytes(original)
