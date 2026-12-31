"""Evidence vault, ledger, checkpoints, holds/erasure and signed packages (ZA-EVD-001)."""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from .. import pagination, ratelimit
from ..db import BASE_DIR
from ..engines import assurance as asr
from ..engines import evidence as evd
from ..engines import governance
from ..engines import ipe as ipe_engine
from ..engines import keys, proof_chain
from ..models import (ApplicabilityEvaluation, AssuranceSnapshot, EvidenceArtifact, EvidenceBinding, EvidenceConflict,
                      EvidenceConflictEvent, EvidenceLedgerEvent, EvidencePackage, LedgerCheckpoint, LegalEntity,
                      LegalHold, LegalHoldEvent, ObligationInstance, PopulationManifest, SourceRun, TenantLedgerHead)
from ..pagination import IncludeTotal, PageCursor, PageLimit
from ..platform import audit, current_watermark, emit, ensure_utc, lock_record_seq, next_record_seq, to_dict
from ..security import DOSSIER_READ, Ctx, authorize, entity_of
from .applicability import Instant

log = logging.getLogger(__name__)
router = APIRouter()
# Stage 4: how evidence and packages resolve to their legal entity, so entity-scoped roles reach their entity only.
EVIDENCE = entity_of(EvidenceArtifact, "evidence_id", "evidence")
PACKAGE = entity_of(EvidencePackage, "package_id", "package")


def _load_verifier():
    spec = importlib.util.spec_from_file_location("za_verifier", BASE_DIR / "verifier" / "verify_package.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _view(db, a: EvidenceArtifact, lc: str | None = None, held: bool | None = None, ipe_results: dict | None = None,
          integrity: str | None = None) -> dict:
    """One artifact as the API shows it. The list passes what it read once for all artifacts (lifecycles, integrity, legal
    holds, IPE result per source run) instead of querying per artifact; the values are the same."""
    d = evd._art_meta(a)
    d["lifecycle"] = lc = evd.lifecycle(db, a) if lc is None else lc
    d["integrity"] = integrity = evd.integrity(db, a) if integrity is None else integrity
    d["condition"] = evd.condition_from(a, lc, integrity=integrity)
    d["legal_hold"] = bool(evd.active_hold(db, a)) if held is None else held
    d["payload_available"] = a.object_key is not None
    if a.source_run_id:
        ipe_results = {} if ipe_results is None else ipe_results
        if a.source_run_id not in ipe_results:
            ipe = ipe_engine.bound_evaluation(db, db.get(SourceRun, a.source_run_id))
            ipe_results[a.source_run_id] = ipe.overall_result if ipe else None
        d["ipe_result"] = ipe_results[a.source_run_id]
    return d


@router.get("/evidence")
def list_evidence(limit: pagination.PageLimit = None, cursor: pagination.PageCursor = None,
                  ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    """Every artifact, newest first, as a plain list; with `limit` or `cursor`, one page of it in the ZA-API-001 §04
    envelope (API-REQ-012), 50 by default and at most 200, as on the assurance lists."""
    q = select(EvidenceArtifact).where(EvidenceArtifact.tenant_id == ctx.tenant)
    page = None
    if limit is not None or cursor is not None:
        page = pagination.newest_first(ctx.db, q, EvidenceArtifact.record_seq, EvidenceArtifact.evidence_id, filters={},
                                       scope=f"evidence:{ctx.tenant}", limit=limit or pagination.LIST_PAGE_DEFAULT, cursor=cursor)
    arts = page["items"] if page else ctx.db.execute(q.order_by(EvidenceArtifact.recorded_at.desc())).scalars().all()
    runs = {a.source_run_id for a in arts if a.source_run_id}
    q = select(SourceRun).where(SourceRun.tenant_id == ctx.tenant)
    found = ctx.db.execute(q.where(SourceRun.source_run_id.in_(runs)) if len(runs) <= 200 else q).scalars().all() if runs else []
    bound = ipe_engine.bound_evaluations(ctx.db, found)
    ipe_results = {i: bound[i].overall_result if i in bound else None for i in runs}
    lcs, held = evd.lifecycles(ctx.db, ctx.tenant, arts), evd.held_evidence_ids(ctx.db, ctx.tenant)
    checked = evd.integrities(ctx.db, ctx.tenant, arts)
    items = [_view(ctx.db, a, lcs[a.evidence_id], a.evidence_id in held, ipe_results, checked[a.evidence_id]) for a in arts]
    return {**page, "items": items} if page else items


def record_refused_capture(ctx: Ctx, entity_id: str) -> None:
    """Evidence refused because its key is unavailable (EvidenceKeyUnavailable), for the organisation's audit trail. The
    refused request is rolled back first, so nothing it wrote is kept. If it cannot be recorded, the refusal stands."""
    try:
        ctx.db.rollback()
        audit(ctx.db, action="evidence.capture_refused", object_type="LegalEntity", object_id=entity_id,
              actor=ctx.actor, tenant_id=ctx.tenant, new="REFUSED", reason="EVIDENCE_KEY_UNAVAILABLE")
        ctx.db.commit()
    except Exception:  # noqa: BLE001 - recording must never turn a refusal into anything else
        log.exception("could not record the refused evidence capture for entity %s", entity_id)
        ctx.db.rollback()


def upload_body_limit() -> int:
    """Request-body limit for an evidence upload (app.limits.BodyLimit): the largest file plus form overhead."""
    return evd.MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD


MAX_VALIDITY_DAYS = 36_500  # what a date can hold, not a policy: how long evidence stays valid is the test's freshness rule


@router.post("/evidence/upload")
def upload(*, file: UploadFile = File(...), entity_id: str = Form(...), title: str = Form(...),
           coverage_from: Annotated[Instant, Form()], coverage_to: Annotated[Instant, Form()],
           validity_days: int = Form(90, ge=1, le=MAX_VALIDITY_DAYS),
           data_classification: str = Form("CUSTOMER_CONFIDENTIAL"), idempotency_key: str | None = Form(None),
           ctx: Ctx = Depends(authorize("submit_evidence"))):
    """Manual upload: visibly lower provenance (P4/HUMAN_UPLOAD); cannot alone satisfy automation-required controls.
    Not a coroutine: a capture encrypts, writes to disk and waits for the cell's record sequence, and on the event loop
    each of those would hold up every other request."""
    ctx.scoped(ctx.db.get(LegalEntity, entity_id), "entity")  # the evidence's entity must belong to this organisation
    content = file.file.read(evd.MAX_UPLOAD_BYTES + 1)
    if len(content) > evd.MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Payload too large")
    try:
        valid_until = ensure_utc(coverage_to) + timedelta(days=validity_days)
    except OverflowError:
        raise HTTPException(422, "coverage_to and validity_days give a date that cannot be recorded") from None
    try:
        art = evd.capture_evidence(ctx.db, tenant_id=ctx.tenant, entity_id=entity_id, content=content, title=title,
                                   content_type=file.content_type or "application/octet-stream",
                                   origin_class="HUMAN_UPLOAD",
                                   acquisition_method="FILE_UPLOAD", provenance_class="P4_MANUAL_UNATTESTED",
                                   coverage_from=coverage_from, coverage_to=coverage_to,
                                   valid_until=valid_until,
                                   actor_id=ctx.actor.actor_id,
                                   data_classification=data_classification, source_system=f"{evd.UPLOAD_SOURCE}{file.filename}",
                                   idempotency_key=idempotency_key)
    except evd.EvidenceKeyUnavailable:
        record_refused_capture(ctx, entity_id)
        raise
    ctx.db.commit()  # acknowledgement only after manifest + ledger commit (EVD-REQ-001)
    return {"evidence_id": art.evidence_id, "ledger_seq": art.ledger_seq, "acknowledged": True}


@router.get("/evidence/{evidence_id}")
def get_evidence(evidence_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ, entity=EVIDENCE))):
    """WF-EVD-01 Evidence Record & Chain Explorer."""
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    d = _view(ctx.db, a)
    d["history"] = [to_dict(e) for e in ctx.db.execute(select(EvidenceLedgerEvent).where(
        EvidenceLedgerEvent.tenant_id == ctx.tenant, EvidenceLedgerEvent.evidence_id == evidence_id)
        .order_by(EvidenceLedgerEvent.ledger_seq)).scalars()]
    d["bindings"] = [to_dict(b) for b in ctx.db.execute(select(EvidenceBinding).where(EvidenceBinding.evidence_id == evidence_id)).scalars()]
    d["holds"] = [to_dict(h) for h in ctx.db.execute(select(LegalHold).where(LegalHold.evidence_id == evidence_id)).scalars()]
    head = ctx.db.get(TenantLedgerHead, ctx.tenant)
    cp = None
    if head and head.last_checkpointed_seq >= a.ledger_seq:
        # The earliest of the organisation's own checkpoints covering the artifact's manifest event; a cell checkpoint
        # is never shown to an organisation (security review L1).
        cp = next((c for c, leaf in reversed(evd.tenant_checkpoints(ctx.db, ctx.tenant))
                   if leaf["head_seq"] >= a.ledger_seq), None)
    d["checkpoint"] = {"checkpoint_id": cp.checkpoint_id, "merkle_root": cp.merkle_root, "tsa_status": cp.tsa_status,
                       "created_at": cp.created_at.isoformat()} if cp else None
    if a.source_run_id:
        run = ctx.db.get(SourceRun, a.source_run_id)
        pm = ctx.db.execute(select(PopulationManifest).where(PopulationManifest.source_run_id == a.source_run_id)).scalars().first()
        d["source_run"] = to_dict(run) if run else None
        d["population_manifest"] = to_dict(pm) if pm else None
    return d


def _record_refused_download(ctx: Ctx, evidence_id: str, why: str) -> None:
    """A download refused because the evidence could not be read intact, under a name of its own: `evidence.download`
    records served downloads only (EVD-REQ-035, SEC-REQ-048). In the audit trail, not the evidence ledger, which does
    not record reads (ZA-EVD-001 §15). If it cannot be recorded, the refusal still stands."""
    try:
        audit(ctx.db, action="evidence.download_refused", object_type="EvidenceArtifact", object_id=evidence_id,
              actor=ctx.actor, tenant_id=ctx.tenant, new="REFUSED", reason=why)
        ctx.db.commit()
    except Exception:  # noqa: BLE001 - recording must never turn a refusal into anything else
        log.exception("could not record the refused download of evidence %s", evidence_id)
        ctx.db.rollback()


@router.get("/evidence/{evidence_id}/download")
def download(evidence_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ, entity=EVIDENCE))):
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")  # authorised by the route guard
    try:
        data = evd.read_payload(a)
    except Exception as e:
        if not (isinstance(e, HTTPException) and e.status_code == 410):  # lawfully erased: no integrity failure
            _record_refused_download(ctx, evidence_id, evd.read_refusal(e))
        raise
    from ..platform import audit
    audit(ctx.db, action="evidence.download", object_type="EvidenceArtifact", object_id=evidence_id, actor=ctx.actor,
          tenant_id=ctx.tenant)
    ctx.db.commit()
    return Response(content=data, media_type=a.content_type,
                    headers={"Content-Disposition": f'attachment; filename="{evidence_id}"'})


@router.post("/evidence/{evidence_id}/verify")
def verify(evidence_id: str, ctx: Ctx = Depends(authorize("read", "verify", entity=EVIDENCE))):
    # Integrity verification changes no protected state: it appends a VERIFIED ledger record of the check (and an
    # integrity incident if the check fails). Readers, auditors included, may run it.
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    r = evd.verify_evidence(ctx.db, a, ctx.actor.actor_id)
    ctx.db.commit()
    return r


class ReasonIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    reason: str
    authority: str | None = None
    successor_evidence_id: str | None = None

    @field_validator("reason")
    @classmethod
    def _stated(cls, v: str) -> str:
        """It goes into the permanent ledger as why evidence was superseded, invalidated, held or erased."""
        if not v.strip():
            raise ValueError("a reason must be given")
        return v


@router.post("/evidence/{evidence_id}/supersede")
def supersede(evidence_id: str, body: ReasonIn, ctx: Ctx = Depends(authorize("submit_evidence"))):
    """Supersession appends an event referencing a NEW evidence id; bytes are never replaced (EVD-REQ-018)."""
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    if not body.successor_evidence_id or body.successor_evidence_id == evidence_id:
        raise HTTPException(422, "A distinct successor evidence id is required")
    ctx.scoped(ctx.db.get(EvidenceArtifact, body.successor_evidence_id), "successor")
    evd.append_ledger_event(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id, event_type="SUPERSEDED",
                            actor_id=ctx.actor.actor_id, reason=body.reason, body={"successor": body.successor_evidence_id})
    emit(ctx.db, event_type="evidence.superseded", aggregate_type="EvidenceArtifact", aggregate_id=evidence_id,
         tenant_id=ctx.tenant, entity_id=a.entity_id, payload={"successor": body.successor_evidence_id})
    ctx.db.commit()
    return _view(ctx.db, a)


@router.post("/evidence/{evidence_id}/invalidate")
def invalidate(evidence_id: str, body: ReasonIn, ctx: Ctx = Depends(authorize("submit_evidence"))):
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    evd.append_ledger_event(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id, event_type="INVALIDATED",
                            actor_id=ctx.actor.actor_id, reason=body.reason, body={})
    emit(ctx.db, event_type="evidence.invalidated", aggregate_type="EvidenceArtifact", aggregate_id=evidence_id,
         tenant_id=ctx.tenant, entity_id=a.entity_id, payload={"reason": body.reason})
    ctx.db.commit()
    return _view(ctx.db, a)


@router.post("/evidence/{evidence_id}/hold")
def place_hold(evidence_id: str, body: ReasonIn, ctx: Ctx = Depends(authorize("attest", human=True))):
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    # "Scope, authority, reason and duration/review are explicit" (ZA-PRI-001 §16). Without an authority the hold was
    # recorded, for good, as the General Counsel's, whoever placed it.
    authority = (body.authority or "").strip()
    if not 0 < len(authority) <= 200:  # the column's length
        raise HTTPException(422, "authority must name who or what orders this hold, in at most 200 characters")
    h, _ = governance.place_legal_hold(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id,
                                       actor_id=ctx.actor.actor_id, authority=authority, reason=body.reason)
    evd.append_ledger_event(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id, event_type="HOLD_PLACED",
                            actor_id=ctx.actor.actor_id, reason=body.reason, body={"authority": h.authority})
    ctx.db.commit()  # one transaction: projection, hold event, audit, outbox (engine) and ledger entry
    return _view(ctx.db, a)


@router.post("/evidence/{evidence_id}/release-hold")
def release_hold(evidence_id: str, body: ReasonIn, ctx: Ctx = Depends(authorize("attest", human=True))):
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    h, _ = governance.release_legal_hold(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id,
                                         actor_id=ctx.actor.actor_id, reason=body.reason)
    evd.append_ledger_event(ctx.db, tenant_id=ctx.tenant, evidence_id=evidence_id, event_type="HOLD_RELEASED",
                            actor_id=ctx.actor.actor_id, reason=body.reason, body={"hold_id": h.hold_id})
    ctx.db.commit()  # one transaction: projection, hold event, audit, outbox (engine) and ledger entry
    return _view(ctx.db, a)


@router.get("/evidence/{evidence_id}/holds/events")
def hold_events(evidence_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ, entity=EVIDENCE))):
    ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    return [governance.event_view(e) for e in ctx.db.execute(
        select(LegalHoldEvent).where(
            LegalHoldEvent.tenant_id == ctx.tenant,
            LegalHoldEvent.evidence_id == evidence_id,
        ).order_by(LegalHoldEvent.record_seq.asc())
    ).scalars()]


@router.post("/evidence/{evidence_id}/erase")
def erase(evidence_id: str, body: ReasonIn, ctx: Ctx = Depends(authorize("attest", human=True))):
    a = ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    stored = evd.erase_payload(ctx.db, a, ctx.actor.actor_id, body.reason)
    ctx.db.commit()
    evd.delete_object(stored)  # only once the erasure is on record
    return _view(ctx.db, a)


class BindIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    target_type: str
    target_id: str
    rationale: str | None = None


@router.post("/evidence/{evidence_id}/bindings")
def bind(evidence_id: str, body: BindIn, ctx: Ctx = Depends(authorize("submit_evidence"))):
    ctx.scoped(ctx.db.get(EvidenceArtifact, evidence_id), "evidence")
    b = EvidenceBinding(tenant_id=ctx.tenant, evidence_id=evidence_id, record_seq=next_record_seq(ctx.db), **body.model_dump())
    ctx.db.add(b)
    ctx.db.commit()
    return to_dict(b)


class ConflictIn(BaseModel):
    """ZA-EVD-001 §13 "Create EvidenceConflict object referencing evidence IDs": the member evidence set (members stay
    immutable) and what conflicts. A set that references nothing, or names one artifact twice, is not a conflict between
    evidence items; a required description of only whitespace explains nothing. How many members a conflict needs, and
    whether they may span legal entities, is not decided here (no controlled rule)."""
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    member_evidence_ids: list[str] = Field(min_length=1)
    description: str

    @model_validator(mode="after")
    def _members_and_description(self):
        repeated = sorted({e for e in self.member_evidence_ids if self.member_evidence_ids.count(e) > 1})
        if repeated:
            raise ValueError(f"member_evidence_ids lists {repeated} more than once; members are distinct evidence items")
        if not self.description.strip():
            raise ValueError("description is required")
        return self


# Idempotency-Key operation class of POST /evidence-conflicts (engines/idempotency.py; platform_idempotency_record).
OPEN_CONFLICT_OPERATION = "evidence_conflict.open"


@router.post("/evidence-conflicts")
def open_conflict(body: ConflictIn, ctx: Ctx = Depends(authorize("submit_evidence")),
                  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    """Open an evidence conflict. With an ``Idempotency-Key`` (ZA-API-001 §08; EVD-REQ-038 lifecycle events idempotent
    under retries) a retry returns the conflict the first request opened and writes nothing; the same key with another
    request is 409 idempotency_conflict (engines/idempotency.py, as for POST /test-runs)."""
    from ..engines import idempotency
    for e in body.member_evidence_ids:
        ctx.scoped(ctx.db.get(EvidenceArtifact, e), "evidence")
    request = {"member_evidence_ids": body.member_evidence_ids, "description": body.description}
    done = idempotency.replay(ctx.db, tenant_id=ctx.tenant, operation=OPEN_CONFLICT_OPERATION, key=idempotency_key,
                              request=request)
    if done is not None:
        return to_dict(ctx.scoped(ctx.db.get(EvidenceConflict, done), "conflict"))
    c, _ = governance.open_evidence_conflict(ctx.db, tenant_id=ctx.tenant, actor_id=ctx.actor.actor_id, actor=ctx.actor,
                                             member_evidence_ids=body.member_evidence_ids, description=body.description)
    idempotency.remember(ctx.db, tenant_id=ctx.tenant, operation=OPEN_CONFLICT_OPERATION, key=idempotency_key,
                         request=request, result_ref=c.conflict_id)
    ctx.db.commit()
    return to_dict(c)


class ConflictResolveIn(BaseModel):
    """The disposition of a conflict and nothing else: resolution records why (EVD §13 "Append resolution/disposition
    event"). It does not select an authoritative source or a successor (no such policy is implemented), so those fields
    are refused rather than accepted and dropped, as they were when this route shared the supersession model ReasonIn."""
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    reason: str

    @model_validator(mode="after")
    def _reason(self):
        if not self.reason.strip():
            raise ValueError("reason is required")
        return self


@router.post("/evidence-conflicts/{conflict_id}/resolve")
def resolve_conflict(conflict_id: str, body: ConflictResolveIn,
                     ctx: Ctx = Depends(authorize("assurance_review", human=True))):
    """Governed disposition of a source conflict (ZA-EVD-001: resolution is appended, history preserved).
    The conflict row's status still changes in place until the record-time revision model (audit F3) lands; the audit
    event below keeps who resolved it, when, from which state and why."""
    ctx.scoped(ctx.db.get(EvidenceConflict, conflict_id), "conflict")
    c, _ = governance.resolve_evidence_conflict(ctx.db, tenant_id=ctx.tenant, actor_id=ctx.actor.actor_id, actor=ctx.actor,
                                                conflict_id=conflict_id, reason=body.reason)
    ctx.db.commit()
    return to_dict(c)


@router.get("/evidence-conflicts/{conflict_id}/events")
def conflict_events(conflict_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    ctx.scoped(ctx.db.get(EvidenceConflict, conflict_id), "conflict")
    # Record sequence, then event ID for ties, as every governance event history (exceptions, compensations, issues).
    return [governance.event_view(e) for e in ctx.db.execute(
        select(EvidenceConflictEvent).where(
            EvidenceConflictEvent.tenant_id == ctx.tenant,
            EvidenceConflictEvent.conflict_id == conflict_id,
        ).order_by(EvidenceConflictEvent.record_seq.asc(), EvidenceConflictEvent.event_id)
    ).scalars()]


@router.get("/evidence-conflicts")
def conflicts(ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    # Creation order, then conflict ID: the order the assurance engine reads conflicts in (_EvidenceKnowledge), never
    # PostgreSQL's physical row order, which a resolution (an UPDATE) changes.
    return [to_dict(c) for c in ctx.db.execute(select(EvidenceConflict).where(EvidenceConflict.tenant_id == ctx.tenant)
                                               .order_by(EvidenceConflict.created_at, EvidenceConflict.conflict_id)).scalars()]


# ------------------------------------------------------------------ ledger / checkpoints (WF-EVD-03)
def _checkpoint_view(cp: LedgerCheckpoint) -> dict:
    """One of the organisation's own checkpoints as organisation routes show it: its recorded fields without the leaf
    list (a restricted column, platform.to_dict) and without leaf_count, which in a cell checkpoint counts the
    organisations with ledger activity in its window (security review L1)."""
    d = to_dict(cp)
    d.pop("leaf_count", None)
    return d


LEDGER_PAGE_MAX = 200  # the default this list always had, and the maximum of every paginated list


@router.get("/ledger")
def ledger(limit: int = Query(LEDGER_PAGE_MAX, ge=1, le=LEDGER_PAGE_MAX),
           cursor: str | None = Query(None, min_length=1, max_length=2048),
           event_type: str | None = Query(None, min_length=1, max_length=40, pattern=r"^[A-Z][A-Z_]*$"),
           ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    """The organisation's ledger head, its latest checkpoints and its ledger events, newest first: 200 by default and at
    most. `events_page` is the ZA-API-001 §04 page of the events; its cursor reaches the older ones (API-REQ-012), so
    the whole chain can be read. `event_type` is an exact filter."""
    head = ctx.db.get(TenantLedgerHead, ctx.tenant)
    q = select(EvidenceLedgerEvent).where(EvidenceLedgerEvent.tenant_id == ctx.tenant)
    if event_type:
        q = q.where(EvidenceLedgerEvent.event_type == event_type)
    events = pagination.newest_first(ctx.db, q, EvidenceLedgerEvent.ledger_seq, EvidenceLedgerEvent.event_id, limit=limit,
                                     cursor=cursor, scope=f"ledger:{ctx.tenant}", filters={"event_type": event_type},
                                     pin=False)
    # The organisation's own 20 latest checkpoints only: not the cell's checkpoint history (security review L1).
    cps = [cp for cp, _ in evd.tenant_checkpoints(ctx.db, ctx.tenant, limit=20)]
    return {"head": to_dict(head) if head else None, "events": [to_dict(e) for e in events["items"]],
            "events_page": events["page"], "checkpoints": [_checkpoint_view(c) for c in cps], "signer_key_id": keys.key_id_of(keys.held_public_key())}


@router.post("/ledger/verify")
def verify_ledger(ctx: Ctx = Depends(authorize("read", "verify"))):  # an integrity check; changes no protected state
    r = evd.verify_chain(ctx.db, ctx.tenant)
    ctx.db.commit()
    return r


@router.post("/ledger/checkpoint")
def checkpoint(ctx: Ctx = Depends(authorize("checkpoint", "package"))):
    """An organisation checkpoint: the caller's own organisation's ledger head only, taken in its own tenant context.
    An organisation role no longer starts the cell job that updated every organisation's head (security review L1)."""
    cp = evd.create_checkpoint(ctx.db, tenant_id=ctx.tenant)
    ctx.db.commit()
    return _checkpoint_view(cp) if cp else {"message": "No new ledger events since this organisation's last checkpoint"}


# ------------------------------------------------------------------ packages (WF-EVD-05/06)
class PackageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    entity_id: str
    period_from: datetime
    period_to: datetime
    obligation_lineage_ids: list[str]
    # Exact snapshots to package, at most one for each obligation named above: the only way to a historical one. Without
    # one, an obligation's current assurance is packaged.
    snapshot_ids: list[str] = []
    include_payloads: bool = True


def _package_snapshots(ctx: Ctx, body: PackageIn, period) -> list[tuple[ObligationInstance, AssuranceSnapshot, bool]]:
    """Each obligation, the snapshot packaged for it, and whether that is the obligation's current assurance.

    The signed manifest names one legal entity and one assurance period (ZA-EVD-001 §17), so every snapshot in the
    package is that entity's and for exactly that period. Unless the request names a snapshot, only one that states the
    current assurance is packaged: a look-back at an earlier record is never taken in its place, and one that newer
    records have overtaken is refused. A snapshot named by its ID may be either, and the package says which."""
    named: dict[str, AssuranceSnapshot] = {}
    for sid in dict.fromkeys(body.snapshot_ids):
        s = ctx.scoped(ctx.db.get(AssuranceSnapshot, sid), "snapshot")
        if s.entity_id != body.entity_id:
            raise HTTPException(409, f"Snapshot {sid} belongs to another legal entity than this package")
        if s.obligation_lineage_id not in body.obligation_lineage_ids:
            raise HTTPException(409, f"Snapshot {sid} is of an obligation this package does not name")
        if (ensure_utc(s.period_from), ensure_utc(s.period_to)) != period:
            raise HTTPException(409, f"Snapshot {sid} is for another period than this package")
        if s.obligation_lineage_id in named:
            raise HTTPException(422, f"Only one snapshot of obligation {s.obligation_lineage_id} can be packaged")
        named[s.obligation_lineage_id] = s
    chosen = []
    for lin in dict.fromkeys(body.obligation_lineage_ids):
        o = ctx.db.execute(select(ObligationInstance).where(ObligationInstance.tenant_id == ctx.tenant,
                                                            ObligationInstance.lineage_id == lin)).scalars().first()
        if o is not None and o.entity_id != body.entity_id:
            raise HTTPException(409, f"Obligation {lin} belongs to another legal entity than this package")
        s = named.get(lin) or ctx.db.execute(select(AssuranceSnapshot).where(
            AssuranceSnapshot.tenant_id == ctx.tenant, AssuranceSnapshot.obligation_lineage_id == lin,
            AssuranceSnapshot.period_from == period[0], AssuranceSnapshot.period_to == period[1],
            AssuranceSnapshot.lifecycle == "FROZEN", AssuranceSnapshot.perspective.in_(asr.CURRENT_PERSPECTIVES))
            .order_by(AssuranceSnapshot.record_cutoff_seq.desc(), AssuranceSnapshot.created_at.desc(),
                      AssuranceSnapshot.snapshot_id.desc())).scalars().first()
        if o is None or not s:
            raise HTTPException(409, f"No frozen assurance snapshot for obligation {lin} and this period states its current "
                                     "assurance; create one first")
        if s.lifecycle not in ("FROZEN", "SUPERSEDED_FOR_CURRENT_VIEW") or not asr.snapshot_intact(s):
            raise HTTPException(409, f"Snapshot {s.snapshot_id} is not an intact frozen snapshot; it is not packaged")
        why_not = asr.not_current_because(ctx.db, s, ctx.actor.actor_id)
        if why_not and lin not in named:
            raise HTTPException(409, f"Snapshot {s.snapshot_id} is no longer the current assurance of obligation {lin}: "
                                     f"{why_not}. Create a new snapshot first, or name this one in snapshot_ids to "
                                     "package it as historical")
        chosen.append((o, s, why_not is None))
    return chosen


@router.post("/packages")
def create_package(body: PackageIn, ctx: Ctx = Depends(authorize("package"))):
    ctx.scoped(ctx.db.get(LegalEntity, body.entity_id), "entity")
    period = ensure_utc(body.period_from), ensure_utc(body.period_to)
    if period[1] <= period[0]:
        raise HTTPException(422, "Empty/negative assurance period prohibited")
    # Nothing is recorded from here until the package is, and nothing read before is used: every record it states, whether
    # its snapshots are current and the record cutoff it names are one state (evd.build_package).
    lock_record_seq(ctx.db)
    ctx.db.expire_all()
    chosen = _package_snapshots(ctx, body, period)
    snaps, evs, ipe, chains, ev_ids = [], [], [], [], set()
    for o, s, _ in chosen:
        snaps.append(to_dict(s))
        chains.append(proof_chain.proof_chain(ctx.db, ctx.tenant, s))
        ev_ids |= set(s.dependency_manifest.get("evidence", []))
        evs += proof_chain.evaluations_as_disclosed(ctx.db, ctx.db.execute(select(ApplicabilityEvaluation).where(
            ApplicabilityEvaluation.tenant_id == ctx.tenant, ApplicabilityEvaluation.subject_id == o.subject_id,
            ApplicabilityEvaluation.obligation_definition_id == o.obligation_definition_id)
            .order_by(ApplicabilityEvaluation.record_seq, ApplicabilityEvaluation.evaluation_id)).scalars().all())
    arts = [ctx.scoped(ctx.db.get(EvidenceArtifact, e), "evidence") for e in sorted(ev_ids)]
    for a in arts:
        if a.source_run_id:
            run = ctx.db.get(SourceRun, a.source_run_id)
            pm = ctx.db.execute(select(PopulationManifest).where(PopulationManifest.source_run_id == a.source_run_id)).scalars().first()
            ie = ipe_engine.bound_evaluation(ctx.db, run)  # the result assurance relied on, not the newest one
            if ie is None:
                raise HTTPException(409, f"Source run {run.source_run_id} has no IPE evaluation under its own policy")
            ipe.append({"source_run": to_dict(run), "population_manifest": to_dict(pm), "ipe_evaluation": to_dict(ie),
                        "statement": f"{ie.overall_result} for SourceRun {run.source_run_id} under IPEPolicy {ie.ipe_policy_version_id} "
                                     f"and MappingContract {ie.mapping_contract_version_id}."})
    pkg = evd.build_package(ctx.db, tenant_id=ctx.tenant, entity_id=body.entity_id, period_from=body.period_from,
                            period_to=body.period_to, evidence=arts, snapshots=snaps, evaluations=evs, ipe=ipe, chains=chains,
                            include_payloads=body.include_payloads, actor_id=ctx.actor.actor_id,
                            record_cutoff_seq=current_watermark(ctx.db)["record_seq"],
                            current_snapshots=frozenset(s.snapshot_id for _, s, current in chosen if current))
    from ..platform import audit
    try:
        # EVD-REQ-035: export access to evidence is logged (EIP-05).
        audit(ctx.db, action="evidence_package.create", object_type="EvidencePackage", object_id=pkg.package_id,
              actor=ctx.actor, tenant_id=ctx.tenant, reason=f"manifest {pkg.manifest_hash}")
        ctx.db.commit()
    except BaseException:
        evd.discard_package_file(pkg)  # the row was not recorded: no unrecorded package file is left (EIP-05)
        raise
    return to_dict(pkg)


@router.get("/packages")
def packages(limit: PageLimit = None, cursor: PageCursor = None, include_total: IncludeTotal = False,
             ctx: Ctx = Depends(authorize(*DOSSIER_READ))):
    """The organisation's audit packages, newest first.

    With ``limit`` or ``cursor``: one page (app/pagination.py ListPage; T3), newest first, then package ID. A package row
    carries no record sequence; its created_at is set when it is generated and never changed, so a package generated
    during a walk sorts before every page already read and is listed by the next walk. page.total (``include_total``)
    counts the organisation's packages when the page is read."""
    if not pagination.paged(limit, cursor):
        return [to_dict(p) for p in ctx.db.execute(select(EvidencePackage).where(EvidencePackage.tenant_id == ctx.tenant)
                                                   .order_by(EvidencePackage.created_at.desc())).scalars()]
    P = EvidencePackage
    pg = pagination.ListPage(ctx.db, f"evidence-packages:{ctx.tenant}", {"sort": "created_at:desc,package_id"},
                             limit, cursor, pagination.instant, str)
    base = q = select(P).where(P.tenant_id == ctx.tenant)
    if pg.after is not None:
        q = q.where(pagination.after_newest_first(P.created_at, P.package_id, pg.after))
    rows = ctx.db.execute(q.order_by(P.created_at.desc(), P.package_id).limit(pg.limit + 1)).scalars().all()
    return pg.answer(rows, lambda page: [to_dict(p) for p in page],
                     lambda p: [pagination.instant_text(p.created_at), p.package_id],
                     total=pg.count(base) if include_total else None)


@router.get("/packages/{package_id}/download")
def download_package(package_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ, entity=PACKAGE))):
    """The stored package, only if it is still the package that was signed and recorded (EVD-REQ-026), and every
    download, served or refused, is logged (EVD-REQ-035; EIP-05)."""
    from ..platform import audit
    p = ctx.scoped(ctx.db.get(EvidencePackage, package_id), "package")
    try:
        data = (evd.PACKAGE_DIR / p.file_ref).read_bytes()
    except OSError:
        data = b""
    problems = evd.stored_package_problems(p, data)
    audit(ctx.db, action="evidence_package.download", object_type="EvidencePackage", object_id=package_id,
          actor=ctx.actor, tenant_id=ctx.tenant, new="REFUSED" if problems else "SERVED",
          reason="; ".join(problems) or f"manifest {p.manifest_hash}")
    ctx.db.commit()
    if problems:
        raise HTTPException(409, "The stored package does not match the package that was signed and recorded; "
                                 "it is not served (integrity incident)")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="zoiko-assure-package-{package_id}.zip"'})


def _verification_key() -> bytes:
    """The cell's public key as the verifier takes it. A missing key is an error: verifying never creates one."""
    return keys.public_pem_of(keys.held_public_key()).encode()


@router.post("/packages/{package_id}/verify")
def verify_stored_package(package_id: str, ctx: Ctx = Depends(authorize("read", "verify", entity=PACKAGE))):  # read-only verification
    p = ctx.scoped(ctx.db.get(EvidencePackage, package_id), "package")
    return _load_verifier().verify((evd.PACKAGE_DIR / p.file_ref).read_bytes(), _verification_key())


MULTIPART_OVERHEAD = 64 * 1024  # boundaries and part headers around the uploaded file
# Verifications at a time in this process: each may hold a whole package and its largest decompressed member in memory.
_VERIFYING = threading.BoundedSemaphore(2)


def verify_upload_body_limit() -> int:
    """Request-body limit for verify-upload (app.limits.BodyLimit): the verifier's archive limit plus form overhead."""
    return _load_verifier().limits()["archive"] + MULTIPART_OVERHEAD


@router.post("/packages/verify-upload")
async def verify_upload(request: Request, file: UploadFile = File(...)):
    """Public on purpose: ZA-EVD-001 §18 lets auditors and regulators validate a package without logging into Assure.
    It runs the same logic as the standalone verifier and touches no tenant data. The request body is capped while it
    streams in (app.limits), the file is read here in bounded chunks, and the verifier bounds decompression. An address
    may verify as often as it may use the other public endpoints (app.ratelimit), and only a few packages are in memory
    at a time, whoever sent them; the others wait on disk."""
    ratelimit.check(request, "package-verification")
    verifier = _load_verifier()
    cap = verifier.limits()["archive"]
    data = bytearray()
    while not _VERIFYING.acquire(blocking=False):  # no thread is held while waiting: there are few
        await asyncio.sleep(0.05)
    try:
        while chunk := await file.read(64 * 1024):
            data += chunk
            if len(data) > cap:
                raise HTTPException(413, f"Package exceeds the {cap} byte limit")
        # Hashing and decompression are CPU-bound: run them off the event loop so one upload cannot stall the API.
        return await run_in_threadpool(verifier.verify, bytes(data), _verification_key())
    finally:
        _VERIFYING.release()
        await file.close()


@router.get("/trust/public-key")
def public_key():
    key = keys.held_public_key()
    return {"signer_key_id": keys.key_id_of(key), "public_key_pem": keys.public_pem_of(key)}
