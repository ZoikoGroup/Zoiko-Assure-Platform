"""Evidox public assistant service: S-01, A-01, F-01 (public) and O-01, O-02 (internal). Doc 12 §03.

Deployment rule (BLD-004): run as its own process with its own database role; the edge must route only /public/v1/evidox/*
to it from the internet. /internal/* is additionally denied here unless a service key proves an operator role and the
request carries no browser Origin, so a misrouted edge still fails closed (FX-10).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import timedelta, timezone

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from . import admin_api, corpus, events, flags, pipeline, readiness
from . import handoff as handoff_mod
from .sink import build_sink
from .model_adapter import Gateway
from .. import logs
from ..limits import BodyLimit
from .config import MAX_BODY_BYTES, MAX_TEXT_CHARS, Settings, key_digest
from .installation import named_database, verify_database
from .ratelimit import SlidingWindow
from .schemas import (AnswerRequest, AnswerResponse, DisableGenerationRequest, FeedbackRequest, HandoffRequest, SessionLimits,
                      SessionRequest, SessionResponse)
from .store import AuditReceipt, FeedbackRecord, PublicSession, RequestLedger, Store, utcnow

log = logging.getLogger("evidox")
PUBLIC = "/public/v1/evidox"
INTERNAL = "/internal/v1/evidox"


def _id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(10)}"


def _aware(t):
    """SQLite hands back naive datetimes; everything stored here is UTC."""
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t) -> str:
    return _aware(t).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logs.configure()  # as for the platform's API: what visitors write or leave as a contact is no matter for a log
    if problems := readiness.startup_problems(settings):
        raise RuntimeError("Evidox refuses to start: " + "; ".join(problems))
    # Refused in any of these lines, there is no app, so nothing is served or written.
    named_database(settings, store, changes=True)  # mode, environment and address, as for a command that changes something
    store = store or Store(settings.database_url)
    if settings.mode == "mock":
        store.create_schema()  # in a local file with no tables but Evidox's
    else:
        verify_database(store)
    window = SlidingWindow()
    gateway = Gateway(settings)
    sink = build_sink(settings)
    app = FastAPI(title="Evidox public assistant", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings, app.state.store, app.state.window, app.state.gateway = settings, store, window, gateway
    app.state.sink = sink

    app.add_middleware(BodyLimit, paths={p: (lambda: MAX_BODY_BYTES) for p in
                                         (f"{PUBLIC}/sessions", f"{PUBLIC}/answers", f"{PUBLIC}/feedback", f"{PUBLIC}/handoffs",
                                          f"{INTERNAL}/disable-generation")})
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins), allow_credentials=False,
                       allow_methods=["POST", "OPTIONS"], allow_headers=["Content-Type", "Idempotency-Key"])

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        return resp

    def err(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
        return JSONResponse(status_code=status, headers=headers,
                            content={"error": {"code": code, "message": message, "correlation_id": _id("evx_c_")}})

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, e: ApiError):
        return err(e.status, e.code, e.message, e.headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, e: RequestValidationError):   # never echo the offending input back
        return err(422, "invalid_request", "The request did not match the expected format.")

    # ---- shared guards -------------------------------------------------------------------------------------------
    async def read_json(request: Request, model):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json.")
        try:
            raw = await request.json()
        except (ValueError, RecursionError):          # RecursionError: deeply nested JSON
            raise ApiError(422, "invalid_request", "The request body must be valid JSON.")
        try:
            return model.model_validate(raw)
        except ValidationError:                       # never echo the offending input back
            raise ApiError(422, "invalid_request", "The request did not match the expected format.")

    def check_origin(request: Request) -> str:
        origin = request.headers.get("origin", "")
        if settings.allowed_origins:
            if origin not in settings.allowed_origins:
                raise ApiError(403, "origin_not_allowed", "This origin is not permitted.")
        elif settings.mode != "mock":
            raise ApiError(403, "origin_not_allowed", "This origin is not permitted.")
        return origin

    def require_enabled():
        if not settings.public_v1_enabled:
            raise ApiError(503, "assistant_disabled", "The assistant is not available.")

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def throttle(key: str, limit: int):
        if not window.allow(key, limit):
            raise ApiError(429, "rate_limited", "Too many requests. Please wait a moment and try again.",
                           {"Retry-After": "30"})

    def load_session(db, token: str, origin: str) -> PublicSession:
        row = db.query(PublicSession).filter_by(token_hash=hashlib.sha256(token.encode()).hexdigest()).one_or_none()
        # One generic error for unknown, expired or origin-mismatched tokens: nothing to enumerate.
        if row is None or _aware(row.expires_at) <= utcnow() \
                or (row.origin and row.origin != origin):
            raise ApiError(401, "session_invalid", "Your session has expired. Please start a new conversation.")
        return row

    # ---- S-01 ----------------------------------------------------------------------------------------------------
    @app.post(f"{PUBLIC}/sessions", response_model=SessionResponse, status_code=201)
    async def create_session(request: Request):
        origin = check_origin(request)
        require_enabled()
        body = await read_json(request, SessionRequest)
        throttle(f"sc:{client_ip(request)}", settings.session_creates_per_minute_per_ip)
        token = secrets.token_urlsafe(32)
        now = utcnow()
        row = PublicSession(session_id=_id("evx_s_"), token_hash=hashlib.sha256(token.encode()).hexdigest(),
                            origin=origin, locale=body.locale, created_at=now,
                            expires_at=now + timedelta(seconds=settings.session_ttl_seconds))
        with store.session() as db:
            db.add(row)
            events.emit(db, "evidox.session.started", row.session_id[:12], {"session_ref_hash": hashlib.sha256(row.session_id.encode()).hexdigest()[:16],
                        "channel": "web"})
            db.commit()
        return SessionResponse(session_token=token, expires_at=_iso(row.expires_at), assistant_name=settings.display_name,
                               limits=SessionLimits(max_question_chars=MAX_TEXT_CHARS,
                                                    requests_per_minute=settings.session_requests_per_minute,
                                                    max_requests=settings.session_max_requests))

    # ---- A-01 ----------------------------------------------------------------------------------------------------
    @app.post(f"{PUBLIC}/answers", response_model=AnswerResponse)
    async def answer(request: Request):
        origin = check_origin(request)
        require_enabled()
        body = await read_json(request, AnswerRequest)
        if len(body.text) > MAX_TEXT_CHARS:          # reject; never truncate; no model call
            raise ApiError(413, "text_too_long", f"Questions are limited to {MAX_TEXT_CHARS} characters.")
        throttle(f"ip:{client_ip(request)}", settings.ip_requests_per_minute)
        text_hash = hashlib.sha256(body.text.encode()).hexdigest()
        with store.session() as db:
            sess = load_session(db, body.session_token, origin)
            throttle(f"se:{sess.session_id}", settings.session_requests_per_minute)
            prior = db.query(RequestLedger).filter_by(session_id=sess.session_id, request_id=body.request_id).one_or_none()
            if prior:
                if prior.text_sha256 != text_hash:
                    raise ApiError(409, "request_id_conflict", "This request_id was already used for a different question.")
                cached = AnswerResponse.model_validate_json(prior.response_json)
                # Doc 05: replay a cached verified answer ONLY while every cited source is still eligible in the same release;
                # otherwise it is re-evaluated (and may now abstain). A revoked source can never be served from the ledger.
                if not cached.span_ids or corpus.recheck_at_commit(db, cached.span_ids, cached.corpus_release_id):
                    return cached
                fresh = pipeline.run(db=db, settings=settings, gateway=gateway, session=sess, text=body.text, locale=body.locale,
                                     response_id=_id("evx_r_"), correlation_id=_id("evx_c_"))
                prior.response_id, prior.answer_kind, prior.response_json = fresh.response_id, fresh.answer_kind, fresh.model_dump_json()
                db.commit()
                return fresh
            if sess.request_count >= settings.session_max_requests:
                raise ApiError(429, "session_budget_exhausted", "This conversation has reached its limit. Please start a new one.")
            sess.request_count += 1
            result = pipeline.run(db=db, settings=settings, gateway=gateway, session=sess, text=body.text, locale=body.locale,
                                  response_id=_id("evx_r_"), correlation_id=_id("evx_c_"))
            db.add(RequestLedger(session_id=sess.session_id, request_id=body.request_id, text_sha256=text_hash,
                                 response_id=result.response_id, answer_kind=result.answer_kind,
                                 response_json=result.model_dump_json(), created_at=utcnow()))
            try:
                db.commit()
            except IntegrityError:                    # concurrent retry of the same request_id: return the winner
                db.rollback()
                prior = db.query(RequestLedger).filter_by(session_id=sess.session_id, request_id=body.request_id).one()
                return AnswerResponse.model_validate_json(prior.response_json)
        return result

    # ---- F-01 ----------------------------------------------------------------------------------------------------
    @app.post(f"{PUBLIC}/feedback", status_code=202)
    async def feedback(request: Request):
        origin = check_origin(request)
        require_enabled()
        body = await read_json(request, FeedbackRequest)
        throttle(f"ip:{client_ip(request)}", settings.ip_requests_per_minute)
        with store.session() as db:
            sess = load_session(db, body.session_token, origin)
            known = db.query(RequestLedger).filter_by(session_id=sess.session_id, response_id=body.response_id).first()
            if known is None:
                raise ApiError(404, "unknown_response", "That response was not found.")
            if not db.query(FeedbackRecord).filter_by(session_id=sess.session_id, response_id=body.response_id).first():
                db.add(FeedbackRecord(session_id=sess.session_id, response_id=body.response_id, rating=body.rating,
                                      reason_code=body.reason_code, created_at=utcnow()))
                db.commit()
        return {"status": "recorded"}

    # ---- H-01 ----------------------------------------------------------------------------------------------------
    @app.post(f"{PUBLIC}/handoffs", status_code=202)
    async def handoff(request: Request):
        origin = check_origin(request)
        require_enabled()
        if not (settings.handoff_enabled and sink is not None):   # D-05/D-06/D-08 not closed: say so, create nothing
            raise ApiError(503, "handoff_unavailable", "Contact requests are not available right now. Please use the contact details published on the Zoiko Assure website.")
        key = request.headers.get("idempotency-key", "")
        if not (16 <= len(key) <= 128) or not re.fullmatch(r"[A-Za-z0-9._:\-]+", key):
            raise ApiError(400, "invalid_idempotency_key", "A valid Idempotency-Key header (16 to 128 characters) is required.")
        body = await read_json(request, HandoffRequest)
        throttle(f"ip:{client_ip(request)}", settings.ip_requests_per_minute)
        try:
            with store.session() as db:
                sess = load_session(db, body.session_token, origin)
                try:
                    return handoff_mod.submit(db, settings, sess, key, body, _id("evx_c_"))
                except handoff_mod.HandoffRefused as e:
                    raise ApiError(e.status, e.code, e.message)
        except SQLAlchemyError:
            log.exception("handoff commit failed")               # no case reference is ever invented
            raise ApiError(503, "handoff_not_confirmed", "We could not confirm your request was received. Please try again or use the published contact details.")

    # ---- internal ------------------------------------------------------------------------------------------------
    def ops_role(request: Request) -> str:
        """Stand-in for service identity (mTLS + role is the D-01 target). Fails closed on every doubt."""
        if request.headers.get("origin") or not (settings.ops_read_key_digest or settings.ops_incident_key_digest):
            raise ApiError(403, "forbidden", "Forbidden.")
        auth = request.headers.get("authorization", "")
        digest = key_digest(auth[7:]) if auth.lower().startswith("bearer ") and len(auth) > 7 else ""
        if digest and settings.ops_incident_key_digest and hmac.compare_digest(digest, settings.ops_incident_key_digest):
            return "incident_commander"
        if digest and settings.ops_read_key_digest and hmac.compare_digest(digest, settings.ops_read_key_digest):
            return "ops_read"
        raise ApiError(403, "forbidden", "Forbidden.")

    @app.get(f"{INTERNAL}/health")
    async def health(request: Request):
        ops_role(request)
        db_ok = store.ping()
        deps = {"database": "ok" if db_ok else "unavailable",
                "generation": "enabled" if db_ok and flags.effective_generation(settings, store) else "disabled",
                "corpus_release": "set" if settings.corpus_release_id else "unset"}
        status = "healthy" if db_ok and settings.corpus_release_id else ("unavailable" if not db_ok else "degraded")
        return {"status": status, "dependencies": deps, "generated_at": _iso(utcnow())}

    @app.post(f"{INTERNAL}/disable-generation")
    async def disable_generation(request: Request):
        role = ops_role(request)
        if role != "incident_commander":
            raise ApiError(403, "forbidden", "Forbidden.")
        body = await read_json(request, DisableGenerationRequest)
        with store.session() as db:
            transitioned = flags.kill_generation(db)
            if transitioned:
                receipt = AuditReceipt(receipt_id=_id("evx_a_"), action="disable_generation", incident_id=body.incident_id,
                                       reason_code=body.reason_code, actor_role=role, correlation_id=_id("evx_c_"),
                                       recorded_at=utcnow())
                db.add(receipt)
            else:
                receipt = db.query(AuditReceipt).filter_by(action="disable_generation").order_by(AuditReceipt.recorded_at).first()
            db.commit()
            out = {"state": "disabled", "transitioned": transitioned,
                   "receipt_id": receipt.receipt_id if receipt else None, "recorded_at": _iso(receipt.recorded_at) if receipt else None}
        log.warning("generation disabled incident=%s transitioned=%s", body.incident_id, transitioned)
        return out

    admin_api.register(app, settings=settings, store=store, ops_role=ops_role, read_json=read_json, ApiError=ApiError, iso=_iso)
    return app
