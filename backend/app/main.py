"""Zoiko Assure control-plane API (modular monolith, ZA-ARCH-001 §17)."""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import auth, cors, environment, federation, invitations, logs, mfa_pause, ratelimit, registration, step_up, webauthn_config
from .compression import GZipJSONMiddleware
from .copilot import router as copilot_router
from .db import check_database
from .limits import BodyLimit, default_limit
from .routers import ai, applicability, assurance, catalog, core, dashboard, evidence, integration, platform, rules
from .routers import iam as iam_routes
from .routers import platform_audit
from .security import assign_operation_ids, dev_header_violation, unguarded_operations
from .codes import ClientSafeValueError

logs.configure()  # first: whatever is said from here on is redacted (app/logs.py)

# Roadmap 4d (I-08): the development identity header never runs outside an explicit development or test environment.
if _dev_header := dev_header_violation():
    raise RuntimeError(_dev_header)
# An installation says which environment it is; nothing is assumed for one that does not (app/environment.py).
if _environment := environment.problem():
    raise RuntimeError("Refusing to start: " + _environment)
# SA5 BE-01: a WebAuthn relying party no browser can use, or a deployed environment left on the development defaults,
# stops the API here (app/webauthn_config.py; docs/ci-cd.md, "WebAuthn step-up configuration").
if _webauthn := webauthn_config.problems():
    raise RuntimeError("Refusing to start: WebAuthn step-up configuration: " + "; ".join(_webauthn))
# TEMPORARY local-development pause of the Super Admin's security-key MFA (app/mfa_pause.py): set anywhere but a local
# ZA_ENVIRONMENT=development machine, or to anything but 0/1, it stops the API here; while in effect it says so loudly.
if _mfa_pause := mfa_pause.violation():
    raise RuntimeError(_mfa_pause)
if mfa_pause.paused():
    logging.getLogger("uvicorn.error").warning(
        "%s=1: the Super Admin's security-key sign-in and action confirmations are PAUSED (local development only). "
        "Unset it and restart to restore them.", mfa_pause.FLAG)

# Rate limits that any caller can step around by naming its own address (app/ratelimit.py).
ratelimit.require_effective_limits()

@asynccontextmanager
async def lifespan(_: FastAPI):
    from .db import IS_POSTGRES, Base, engine
    from .migrate import provision_data, require_current
    from .pg_bootstrap import verify_context_key, verify_environment, verify_runtime_role
    # ZA-SEC-001 §14: a deployed environment without managed key storage stops here, before anything else is touched. It
    # never runs on local key files (app/environment.py).
    if _keys := environment.provider_problem():
        raise RuntimeError("Refusing to start: key storage: " + _keys)
    # Start-up never creates or alters the schema (DAT-REQ-023) and holds no owner or migration credential (DAT-REQ-004,
    # DAT §13). `python -m app.migrate upgrade` migrates, provisions the runtime role and the context key, and creates
    # the bootstrap accounts and (ZA_DEMO_MODE=1) the demo fixture (docs/database-migrations.md). Here, read-only and as
    # the runtime role: the server does not record the database as one of another environment, the schema is at this
    # build's head revision, the runtime role is least-privilege and the database verifies this process's context key;
    # otherwise stop.
    if IS_POSTGRES:
        database = check_database()
        with engine.connect() as conn:  # before the automatic migration, the one step here that changes a database
            verify_environment(conn)
        # Development only, opt-in (ZA_AUTO_MIGRATE): an approved disposable database is migrated by a separate operator
        # process (app/devmigrate.py), so this process still never holds the migration credential. Unset: no change.
        from .devmigrate import startup_auto_migrate
        from .migrate import SchemaVersionError
        refused = startup_auto_migrate()
        try:
            revision = require_current(engine=engine)
        except SchemaVersionError as e:
            if refused:
                raise SchemaVersionError(f"{e} Automatic migration was not performed: {refused}") from None
            raise
        with engine.connect() as conn:
            verify_runtime_role(conn)
            verify_context_key(conn)
        logging.getLogger("uvicorn.error").info("Database: %s; schema revision %s", database, revision)
    else:  # isolated SQLite test runs only (ZA_ALLOW_SQLITE=1): one database, no roles, no RLS
        Base.metadata.create_all(engine)
        provision_data()
    # Read-only: whether evidence could be captured and signed with what is stored here (app/engines/custody.py).
    from .db import SessionLocal
    from .engines import custody
    from .engines.evidence import FOLDERS, MAX_UPLOAD_BYTES
    with SessionLocal() as db:
        custody.report_at_start_up(db, FOLDERS, MAX_UPLOAD_BYTES)
    # Optional Redis (app/redis_client.py): one shared pool, verified with PING. An outage or a missing REDIS_URL never
    # stops the API unless REDIS_REQUIRED=true; it is reported by /api/health and every cache read falls back to
    # PostgreSQL. Credentials are never logged.
    from .redis_client import manager as redis_manager
    redis_manager.start()
    try:
        yield
    finally:
        redis_manager.close()


app = FastAPI(lifespan=lifespan, title="Zoiko Assure API", version="1.0.0",
              description="Regulatory obligation and proof infrastructure — deterministic applicability, "
                          "bitemporal assurance, evidence integrity and IPE.")

# Every request body has a limit, enforced as it streams in: the two uploads their own, everything else ZA_MAX_REQUEST_BYTES
# (anything but a number of bytes stops the API here). Added before CORS so CORS stays the outer layer and a 413 still
# carries CORS headers the browser can read.
app.add_middleware(BodyLimit, default=default_limit(), paths={
    "/api/packages/verify-upload": evidence.verify_upload_body_limit,
    "/api/evidence/upload": evidence.upload_body_limit})
app.add_middleware(logs.RequestContext)  # around the body limit, whose 413 has a reference too; inside CORS, as above
# Response compression (T4.9, app/compression.py): gzip for JSON responses of 1 KiB or more, never under /api/auth/ or
# for a response marked no-store. Added before CORS, so CORS stays the outer layer.
app.add_middleware(GZipJSONMiddleware)
cors.install(app)  # exact ZA_CORS origins; anything else in it stops the API here (app/cors.py)

ROUTERS = (auth.router, registration.router, federation.router, step_up.router, core.router, catalog.router, rules.router, applicability.router, assurance.router, evidence.router,
           integration.router, ai.router, dashboard.router, platform.router, platform_audit.router, iam_routes.router,
           invitations.router, invitations.public_router,
           copilot_router.router)
assign_operation_ids(ROUTERS)  # API-REQ-031: one stable operationId per operation, before the routes are mounted
for r in ROUTERS:
    app.include_router(r, prefix="/api")

# Deny by default (IAM-REQ-007, roadmap Stage 4a): every route, reads included, declares its operation's authorization
# (app/security.py `authorize` / `authenticated`) or is listed as public with its reason.
if _unguarded := unguarded_operations(ROUTERS):
    raise RuntimeError("Refusing to start: routes without an authorization requirement: " + "; ".join(_unguarded))


log = logging.getLogger(__name__)
# What the caller is told about a ValueError whose message was not written for it (security review I2).
GENERIC_VALUE_ERROR = "The request could not be processed."


@app.exception_handler(ValueError)
async def value_error(request: Request, exc: ValueError):
    """422 for a ValueError raised while a request is handled (security review I2; app/codes.py ClientSafeValueError).

    A ClientSafeValueError's message was written for the caller and is returned as before. Any other ValueError
    (pydantic's ValidationError, json.JSONDecodeError, UnicodeDecodeError, an internal guard) may describe server-side
    state: the caller gets a fixed message and a reference (``request_id``, which the frontend already reads), and the
    exception is logged here under that reference. Request-body validation is FastAPI's RequestValidationError, which is
    not a ValueError and keeps its own handler and response."""
    if isinstance(exc, ClientSafeValueError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    reference = logs.request_id() or uuid.uuid4().hex
    log.error("%s answered 422 without its message (request %s): %s %s", type(exc).__name__, reference,
              request.method, request.url.path, exc_info=(type(exc), exc, exc.__traceback__))
    return JSONResponse(status_code=422, content={"detail": f"{GENERIC_VALUE_ERROR} Reference: {reference}.",
                                                  "request_id": reference})
