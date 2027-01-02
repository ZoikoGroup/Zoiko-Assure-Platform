"""Internal endpoints behind the two restricted admin screens: WF-KB-01 / 01B (source and FAQ review) and WF-OPS-01 (health and
safety switch). Doc 10 froze six public/internal endpoints; these are an ADDITION under a change request, and they are not
public: a request must carry no browser Origin and a service key. The only caller is the frontend's server-side bridge
(frontend/app/api/assistant-admin), which has already checked the signed-in person's role and supplies their name and the
editorial role they are acting in. Every rule still lives in editorial.py / corpus.py, which these routes only call: separation
of duties, reasons, revocation and audit are enforced there, not here.

  GET  /internal/v1/evidox/ops/summary            counters, generation state, recent safety-switch receipts   (ops read key)
  GET  /internal/v1/evidox/editorial/sources      sources with all revisions
  GET  /internal/v1/evidox/editorial/sources/{source_id}/{revision}   one revision with its spans
  POST /internal/v1/evidox/editorial/sources/{source_id}/{revision}/{submit|approve|revoke}
  GET  /internal/v1/evidox/editorial/faqs
  POST /internal/v1/evidox/editorial/faqs/{kb_id}/{submit|approve|reject|withdraw}
  GET  /internal/v1/evidox/editorial/releases     active release, releases, activation history (read only)
  GET  /internal/v1/evidox/editorial/audit        recent editorial audit records

Editorial calls carry the editorial key plus X-Editorial-Actor and X-Editorial-Role headers."""
from __future__ import annotations

import datetime as dt
import hmac
import json
import re
from typing import Literal

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from . import corpus, editorial, flags, telemetry
from .config import key_digest
from .store import (ActiveRelease, AuditReceipt, CorpusRelease, EditorialAudit, FaqRevision, ReleaseActivation, Revocation, Source,
                    SourceRevision, Span)

INTERNAL = "/internal/v1/evidox"
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{1,59}$")
REV = re.compile(r"^r[0-9]{1,6}$")
ACTOR = re.compile(r"^[\w .,'()@\-]{1,80}$")
AUDIT_LIMIT = 100


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=300)


class RevokeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: str = Field(min_length=1, max_length=40)


def register(app: FastAPI, *, settings, store, ops_role, read_json, ApiError, iso) -> None:
    def editorial_actor(request: Request) -> editorial.Actor:
        """Service key + no browser Origin, then the named person and role the bridge vouches for. Fails closed."""
        if request.headers.get("origin") or not settings.editorial_key_digest:
            raise ApiError(403, "forbidden", "Forbidden.")
        auth = request.headers.get("authorization", "")
        digest = key_digest(auth[7:]) if auth.lower().startswith("bearer ") and len(auth) > 7 else ""
        if not digest or not hmac.compare_digest(digest, settings.editorial_key_digest):
            raise ApiError(403, "forbidden", "Forbidden.")
        name, role = request.headers.get("x-editorial-actor", "").strip(), request.headers.get("x-editorial-role", "").strip()
        if not ACTOR.match(name) or role not in editorial.ROLES:
            raise ApiError(403, "forbidden", "Forbidden.")
        return editorial.Actor(name, role)

    def refuse(e: editorial.GovernanceError):
        return ApiError(409, "governance_refused", str(e))

    def ident(value: str, pattern=ID):
        if not pattern.match(value):
            raise ApiError(422, "invalid_request", "The request did not match the expected format.")
        return value

    def rev_view(r: SourceRevision, spans: int, reason: str | None) -> dict:
        t = lambda x: iso(x) if x else None  # noqa: E731
        return {"revision": r.revision, "state": r.state, "licence": r.licence, "provenance": r.provenance, "content_sha256": r.content_sha256,
                "valid_from": t(r.valid_from), "valid_to": t(r.valid_to), "created_by": r.created_by, "submitted_by": r.submitted_by,
                "approved_by": r.approved_by, "approved_at": t(r.approved_at), "revoked_at": t(r.revoked_at), "created_at": t(r.created_at),
                "span_count": spans, "revocation_reason": reason}

    # ---- WF-OPS-01 ---------------------------------------------------------------------------------------------------------
    @app.get(f"{INTERNAL}/ops/summary")
    async def ops_summary(request: Request):
        ops_role(request)
        db_ok = store.ping()
        out = {"generated_at": iso(dt.datetime.now(dt.timezone.utc)), "database": "ok" if db_ok else "unavailable",
               "generation": "disabled", "corpus_release": "set" if settings.corpus_release_id else "unset", "mode": settings.mode,
               "metrics": None, "receipts": []}
        if not db_ok:
            return out
        with store.session() as db:
            out["generation"] = "enabled" if flags.effective_generation(settings, store) else "disabled"
            out["metrics"] = telemetry.summary(db)
            out["receipts"] = [{"receipt_id": r.receipt_id, "action": r.action, "incident_id": r.incident_id, "reason_code": r.reason_code,
                                "actor_role": r.actor_role, "recorded_at": iso(r.recorded_at)}
                               for r in db.query(AuditReceipt).order_by(AuditReceipt.recorded_at.desc()).limit(10)]
        return out

    # ---- WF-KB-01: sources -------------------------------------------------------------------------------------------------
    @app.get(f"{INTERNAL}/editorial/sources")
    async def list_sources(request: Request):
        editorial_actor(request)
        with store.session() as db:
            spans = {}
            for sid, rev in db.query(Span.source_id, Span.revision):
                spans[(sid, rev)] = spans.get((sid, rev), 0) + 1
            reasons = {(r.source_id, r.revision): r.reason_code for r in db.query(Revocation)}
            revs: dict[str, list] = {}
            for r in db.query(SourceRevision).order_by(SourceRevision.id):
                revs.setdefault(r.source_id, []).append(rev_view(r, spans.get((r.source_id, r.revision), 0), reasons.get((r.source_id, r.revision))))
            return {"sources": [{"source_id": s.source_id, "title": s.title, "canonical_url": s.canonical_url, "owner_role": s.owner_role,
                                 "revisions": revs.get(s.source_id, [])} for s in db.query(Source).order_by(Source.source_id)]}

    @app.get(f"{INTERNAL}/editorial/sources/{{source_id}}/{{revision}}")
    async def get_revision(request: Request, source_id: str, revision: str):
        editorial_actor(request)
        ident(source_id); ident(revision, REV)
        with store.session() as db:
            r = db.query(SourceRevision).filter_by(source_id=source_id, revision=revision).first()
            src = db.get(Source, source_id)
            if r is None or src is None:
                raise ApiError(404, "not_found", "Not found.")
            spans = db.query(Span).filter_by(source_id=source_id, revision=revision).order_by(Span.ordinal).all()
            rv = db.get(Revocation, (source_id, revision))
            return {"source": {"source_id": src.source_id, "title": src.title, "canonical_url": src.canonical_url, "owner_role": src.owner_role},
                    "revision": rev_view(r, len(spans), rv.reason_code if rv else None),
                    "spans": [{"ordinal": s.ordinal, "text": s.text, "text_sha256": s.text_sha256} for s in spans]}

    @app.post(f"{INTERNAL}/editorial/sources/{{source_id}}/{{revision}}/{{action}}")
    async def source_action(request: Request, source_id: str, revision: str, action: Literal["submit", "approve", "revoke"]):
        who = editorial_actor(request)
        ident(source_id); ident(revision, REV)
        body = None if action == "submit" else await read_json(request, Reason if action == "approve" else RevokeBody)
        try:
            with store.session() as db:
                if action == "submit":
                    editorial.submit_source_revision(db, who, source_id, revision)
                elif action == "approve":
                    editorial.approve_source_revision(db, who, source_id, revision, body.reason)
                else:
                    corpus.revoke_source_revision(db, who, source_id, revision, body.reason_code)
                db.commit()
        except editorial.GovernanceError as e:
            raise refuse(e)
        return {"source_id": source_id, "revision": revision, "action": action, "status": "done"}

    # ---- WF-KB-01: FAQ answers ---------------------------------------------------------------------------------------------
    @app.get(f"{INTERNAL}/editorial/faqs")
    async def list_faqs(request: Request):
        editorial_actor(request)
        with store.session() as db:
            out = []
            for f in db.query(FaqRevision).order_by(FaqRevision.kb_id, FaqRevision.revision):
                out.append({"kb_id": f.kb_id, "revision": f.revision, "title": f.title, "draft_text": f.draft_text, "owner": f.owner,
                            "high_risk": f.high_risk, "intended_answer_kind": f.intended_answer_kind, "capability_stage": f.capability_stage,
                            "span_ids": json.loads(f.span_ids), "state": f.state, "created_by": f.created_by, "submitted_by": f.submitted_by,
                            "approvals": json.loads(f.approvals), "needed_approvals": 2 if f.high_risk else 1,
                            "blockers": editorial.faq_blockers(db, f) if f.state in ("DRAFT", "IN_REVIEW") else []})
            return {"faqs": out}

    @app.post(f"{INTERNAL}/editorial/faqs/{{kb_id}}/{{action}}")
    async def faq_action(request: Request, kb_id: str, action: Literal["submit", "approve", "reject", "withdraw"]):
        who = editorial_actor(request)
        ident(kb_id)
        body = None if action == "submit" else await read_json(request, Reason)
        state = None
        try:
            with store.session() as db:
                if action == "submit":
                    editorial.submit_faq(db, who, kb_id)
                elif action == "approve":
                    state = editorial.approve_faq(db, who, kb_id, body.reason)
                elif action == "reject":
                    editorial.reject_faq(db, who, kb_id, body.reason)
                else:
                    editorial.withdraw_faq(db, who, kb_id, body.reason)
                db.commit()
        except editorial.GovernanceError as e:
            raise refuse(e)
        return {"kb_id": kb_id, "action": action, "status": "done", "state": state}

    # ---- read-only context -------------------------------------------------------------------------------------------------
    @app.get(f"{INTERNAL}/editorial/releases")
    async def releases(request: Request):
        editorial_actor(request)
        with store.session() as db:
            active = db.get(ActiveRelease, 1)
            return {"active": {"release_id": active.release_id if active else None, "epoch": active.epoch if active else 0},
                    "releases": [{"release_id": r.release_id, "digest": r.digest, "created_by": r.created_by, "created_at": iso(r.created_at),
                                  "records": len(json.loads(r.manifest_json).get("records", []))}
                                 for r in db.query(CorpusRelease).order_by(CorpusRelease.created_at.desc()).limit(20)],
                    "activations": [{"release_id": a.release_id, "action": a.action, "actor": a.actor, "at": iso(a.at)}
                                    for a in db.query(ReleaseActivation).order_by(ReleaseActivation.id.desc()).limit(20)]}

    @app.get(f"{INTERNAL}/editorial/audit")
    async def audit_log(request: Request):
        editorial_actor(request)
        with store.session() as db:
            return {"records": [{"actor": a.actor, "role": a.role, "action": a.action, "target": a.target, "reason": a.reason, "at": iso(a.at)}
                                for a in db.query(EditorialAudit).order_by(EditorialAudit.id.desc()).limit(AUDIT_LIMIT)]}
