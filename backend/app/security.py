"""Request context, tenant scoping and authorization (ZA-IAM-001 §06, DAT-REQ-005; roadmap Stage 4).

Identity: a signed session token (``Authorization: Bearer``) issued by ``app/auth.py``.
The ``X-Actor-Id`` development header is accepted ONLY when ``ZA_DEV_IDENTITY_HEADER=1``
(used by the test-suite and for agent/service simulation); it is off by default. Every tenant-scoped query MUST go through
``Ctx.tenant`` so cross-tenant reads are impossible from the application layer;
PostgreSQL RLS (migrations/versions/0002_*, 0007) enforces the same predicate below it.

Authorization (Stage 4): one decision, ``Ctx.check``, for every route, reads included. Authority comes from the scoped
role registry (``iam_role_assignment``, app/iam.py), read on every request: principal + role + explicit scope (TENANT,
LEGAL_ENTITY, PLATFORM) + validity window (IAM-REQ-007, IAM-REQ-010, IAM-REQ-015). Every route declares an operation and
its requirement (``authorize``/``authenticated``) or is explicitly public, and the API refuses to start otherwise
(API-REQ-031; ``unguarded_operations``).
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import Depends, Header, HTTPException, Request
from fastapi.routing import APIRoute
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from .db import SessionLocal, capability, get_db, set_principal, set_system_scope
from .models import ACCOUNT_ACTIVE, Actor, AuthCredential, AuthSession, RoleAssignment
from .platform import audit, ensure_utc
from .webauthn_config import step_up_max_age_seconds

log = logging.getLogger(__name__)

# Role catalogue -> permitted actions (separation of duties; role names are not authority by themselves).
# request_exception = ask for a governed departure (exception or compensating control); approving it is separate.
# assurance_review = governed review decisions on evidence conflicts and IPE anomalies (ZA-IAM-001 §08 ASSURANCE_REVIEWER).
# reevaluate_ipe = re-run a source run's IPE checks under the policy the run was executed with (never another one).
# Read classes (Stage 4a): "read" is the organisation's workforce read of its own records; "audit_read" is the
# ZA-IAM-001 §14 external-auditor resource allowlist (packages, evidence, control/obligation dossiers, reports), which
# only the routes in that allowlist accept. Read permissions are separate from every mutation permission.
# ZA-IAM-001 §08/§14: read selected evidence/controls/packages, verification, no tenant admin/business mutations, and no
# workforce-wide "read" (audit log, outbox, people directory, facts, drafts and AI assets stay out of reach).
EXTERNAL_AUDITOR_PERMISSIONS = {"audit_read", "verify"}
ROLE_PERMISSIONS: dict[str, set[str]] = {
    "CCO": {"read", "attest", "approve_exception", "request_evaluation", "manage_facts", "challenge", "package",
            "manage_issues", "request_exception", "assurance_review"},
    "LEGAL_REVIEWER": {"read", "attest", "challenge", "request_evaluation", "legal_disposition"},
    "REGULATORY_ANALYST": {"read", "manage_facts", "request_evaluation", "challenge"},
    "CONTROL_OWNER": {"read", "submit_evidence", "manage_controls", "manage_issues", "request_exception"},
    "INTERNAL_AUDIT": {"read", "package", "verify", "reevaluate_ipe"},
    "AI_GOVERNANCE_LEAD": {"read", "manage_ai", "manage_facts", "request_evaluation", "grant_authority",
                           "request_policy_decision"},
    # manage_connectors covers this organisation's connector installations only. The connector certification registry
    # is shared by every organisation and needs certify_connectors (Zoiko platform staff), which no tenant role holds.
    "PLATFORM_ADMIN": {"read", "manage_connectors", "manage_tenant", "checkpoint", "reevaluate_ipe"},
    # Organisation Admin = ZA-IAM-001 §08 role template TENANT_OWNER: organisation administration within its own tenant;
    # no attest/approve rights, so it cannot bypass SoD or attest legal determinations. It "may delegate admin"
    # (delegate_admin): it alone appoints or removes TENANT_SECURITY_ADMIN (app/iam.py ASSIGNABILITY), never itself.
    "TENANT_OWNER": {"read", "manage_tenant", "delegate_admin"},
    # ZA-IAM-001 §08 TENANT_SECURITY_ADMIN: role/grant management and access review for its organisation. No business
    # read or mutation: it administers access, not the regulatory record (Stage 4b).
    "TENANT_SECURITY_ADMIN": {"manage_role_assignments"},
    "RISK_APPROVER": {"read", "approve_exception", "approve_compensation", "assurance_review"},
    "EXTERNAL_AUDITOR": EXTERNAL_AUDITOR_PERMISSIONS,
    # Zoiko content operations (tenant_id NULL): no standing customer-evidence access (INV-14)
    "CONTENT_ANALYST": {"content_author"},
    "ENCODING_ENGINEER": {"content_author", "content_peer_review"},
    "CONTENT_LEGAL_REVIEWER": {"content_legal_review"},
    "CONTENT_RELEASE_MANAGER": {"content_release"},
    # Zoiko platform Super Admin (tenant_id NULL): the customer-organisation registry only. No tenant-data permission,
    # so evidence/facts/assurance stay out of reach (INV-14, IAM-REQ-024). Created only by the one-time .env bootstrap
    # (app/accounts.py); no API grants it (WF-IAM-01: no "make super admin" button).
    "SUPER_ADMIN": {"manage_organisations"},
    # Zoiko platform staff (tenant_id NULL) who record connector certification in the global registry (FR-CON-001/002,
    # INV-11). Like SUPER_ADMIN, no API grants this role.
    "CONNECTOR_CERTIFICATION_MANAGER": {"certify_connectors"},
    # Zoiko commercial staff (tenant_id NULL; Commercial Estate C0.3 Scope A, decisions CD-04/CD-05). Each role holds
    # permissions of the commercial families only (COMMERCIAL_PERMISSION_PREFIXES): no "read" and no assurance,
    # regulatory, evidence, content or organisation-registry permission, so customer records stay out of reach (INV-14).
    # Never in app/iam.py ASSIGNABILITY, so no organisation can grant one, and they confer nothing on an organisation
    # principal (iam._scope_fits). No API grants them yet. Drafting, approving, finance, partners and audit are separate
    # roles (separation of duties). No route accepts these permissions yet; the commercial routes come in later phases.
    # commercial_draft: create and edit commercial records in draft (catalogue, price books, accounts, quotes, orders);
    # never approves, publishes or changes a financial status.
    "COMMERCIAL_OPERATIONS": {"commercial_draft"},
    # commercial_approve: approve or reject commercial records drafted by someone else (quotes, price books, discounts).
    "COMMERCIAL_APPROVER": {"commercial_approve"},
    # finance_read: read financial records (invoices, payments, revenue). finance_manage: record financial status
    # changes, which only finance roles may make (COM-19).
    "FINANCE_CONTROLLER": {"finance_read", "finance_manage"},
    # partner_manage: manage partner and reseller records and their attribution.
    "PARTNER_MANAGER": {"partner_manage"},
    # commercial_audit_read: read commercial records and the commercial audit trail; changes nothing.
    "COMMERCIAL_AUDITOR": {"commercial_audit_read"},
    "SERVICE": {"read", "submit_evidence", "request_evaluation", "manage_facts", "checkpoint", "request_policy_decision"},
}

# Requirement shorthands the routers use (read classes, Stage 4a).
READ = ("read",)                                  # the organisation's own records
DOSSIER_READ = ("read", "audit_read")             # also the ZA-IAM-001 §14 external-auditor allowlist
CONTENT_READERS = ("content_author", "content_peer_review", "content_legal_review", "content_release")
PLATFORM_READERS = ("manage_organisations", "certify_connectors")
# The Commercial Estate's permission families (CD-04). Only COMMERCIAL_STAFF_ROLES hold any of them, and those roles
# hold nothing else (tests/test_commercial_roles.py). billing_* is reserved for customer organisations' own billing
# roles in a later phase; no role holds it yet.
COMMERCIAL_PERMISSION_PREFIXES = ("commercial_", "finance_", "partner_", "billing_")
COMMERCIAL_STAFF_ROLES = frozenset({"COMMERCIAL_OPERATIONS", "COMMERCIAL_APPROVER", "FINANCE_CONTROLLER",
                                    "PARTNER_MANAGER", "COMMERCIAL_AUDITOR"})


@dataclass(frozen=True)
class Requirement:
    """What a protected action needs: one of `permissions`, a named HUMAN if `human`, a Zoiko platform principal
    (tenant_id NULL) if `platform`. `self_service`: any signed-in principal acting on its own identity only.
    `step_up`: also a fresh WebAuthn confirmation of this one action (SA1 BE-07 "every platform write requires
    step-up"): an assertion from one of the caller's enrolled keys, answering a single-use PLATFORM_ACTION challenge that
    was issued to this principal and this session for `step_up_action` on the target named by the request parameter
    `step_up_subject` (None: the action has no target yet, e.g. creating an organisation), and for the SHA-256 digest
    of this request's exact body, and that has not expired. It is presented in the X-Step-Up header and consumed in the
    same transaction as the action (app/step_up.py consume_action_proof), so one confirmation authorises at most one
    committed action, with exactly the values that were confirmed."""
    permissions: tuple[str, ...]
    human: bool = False
    platform: bool = False
    self_service: bool = False
    step_up: bool = False
    step_up_action: str | None = None
    step_up_subject: str | None = None


# How long a session counts as "stepped up" after POST /auth/step-up, as GET /auth/step-up reports it. Since migration
# 0020 this no longer authorises any action by itself: a platform write needs a confirmation of that very action
# (Requirement.step_up), and the session's step-up is the security-key half of a Super Admin's sign-in (auth.py
# mfa_required). Read from ZA_STEP_UP_MAX_AGE_SECONDS: anything but a whole number of seconds, 1 or more, stops the API
# here with that variable named (app/webauthn_config.py).
STEP_UP_MAX_AGE_SECONDS = step_up_max_age_seconds()

# Every action a route guard requires a WebAuthn confirmation for -> the request parameter that names its target (or
# None). Filled by `authorize(step_up=...)` (and register_step_up_action) as the routers are imported; POST
# /auth/step-up/action-options issues challenges for these actions only.
STEP_UP_ACTIONS: dict[str, str | None] = {}
# What the person is shown before their key confirms each of those actions: its name in words, and the request-body
# fields whose values are confirmed, as (label, dotted path) pairs (app/step_up.py action_options). Filled by
# `authorize(step_up=..., step_up_label=..., step_up_shows=...)`; every confirmed action must have an entry.
STEP_UP_DISPLAY: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {}
STEP_UP_HEADER = "X-Step-Up"


def step_up_fresh_until(db: Session) -> datetime | None:
    """Until when the request's own session counts as stepped up, or None (no step-up, or no session: the development
    identity header has none). The session row is readable without the `auth` capability (0007 ``session_self``)."""
    sid = db.info.get("auth_session_id")
    if sid is None:
        return None
    at = db.execute(select(AuthSession.step_up_at).where(AuthSession.session_id == sid)).scalar()
    return None if at is None else ensure_utc(at) + timedelta(seconds=STEP_UP_MAX_AGE_SECONDS)


def step_up_required(action: str, subject_id: str | None, *, error: str = "STEP_UP_REQUIRED",
                     message: str | None = None) -> dict:
    """The refusal of a platform write without a valid confirmation: what to confirm, so the client can ask for a
    challenge for exactly this action and target (POST /api/auth/step-up/action-options) and send the request again
    with the answer in the X-Step-Up header. Only a principal who holds the permission is ever told this."""
    return {"error": error, "action": action, "subject_id": subject_id,
            "message": message or "Confirm this action with your security key, then send it again."}


STEP_UP_REQUIRED = {"error": "STEP_UP_REQUIRED",
                    "message": "Confirm this action with your security key (POST /api/auth/step-up/action-options), "
                               "then send it again."}


@dataclass(frozen=True)
class EntityOf:
    """How a route's resource resolves to one legal entity, server-side, from the identifiers in its request
    (IAM-REQ-009). Lets an entity-scoped role (IAM-REQ-010) reach that resource and nothing else.
    `find(db, tenant_id, params)` returns the row only if it belongs to `tenant_id`; `entity(db, row)` its entity."""
    label: str
    find: Callable[[Session, str, dict], Any]
    entity: Callable[[Session, Any], str | None] = lambda _db, row: getattr(row, "entity_id", None)


def entity_of(model, param: str, label: str, entity: Callable[[Session, Any], str | None] | None = None) -> EntityOf:
    """The common case: `model` is looked up by its primary key from request parameter `param`."""
    def find(db: Session, tenant_id: str, params: dict):
        key = params.get(param)
        row = db.get(model, key) if key else None
        return row if row is not None and getattr(row, "tenant_id", None) == tenant_id else None
    return EntityOf(label, find, entity or (lambda _db, row: getattr(row, "entity_id", None)))


@dataclass
class Ctx:
    db: Session
    actor: Actor
    route: str | None = None  # "METHOD /api/path/{template}" of the request; recorded with a refusal
    _grants: list | None = field(default=None, repr=False)
    authority: tuple[str, ...] = ()  # the role assignments that authorised this request (IAM-REQ-037)
    # The request's X-Step-Up header (a WebAuthn confirmation of one action; Requirement.step_up), and the (action,
    # subject) pairs a confirmation has already been consumed for in this request, so a service function that repeats
    # the route's decision (e.g. revoke_org_admin) does not need a second one.
    step_up_proof: str | None = field(default=None, repr=False)
    # The raw bytes of the request body, read by the route guard of a confirmed action only (request_body): the
    # confirmation must be for exactly these bytes. None outside an HTTP request: the empty body.
    step_up_body: bytes | None = field(default=None, repr=False)
    confirmed: set = field(default_factory=set, repr=False)

    @property
    def tenant(self) -> str:
        if not self.actor.tenant_id:
            raise self.deny("NO_TENANT_SCOPE", "Content/platform staff have no standing tenant data access (INV-14).")
        return self.actor.tenant_id

    def grants(self) -> list[RoleAssignment]:
        """The principal's role assignments in force now, read from the registry once per request."""
        if self._grants is None:
            from .iam import active_assignments
            self._grants = active_assignments(self.db, self.actor)
        return self._grants

    def perms(self, entity_id: str | None = None) -> set[str]:
        """Permissions in force for a request whose resource is `entity_id` (None: organisation-/platform-wide only)."""
        from .iam import applies
        out: set[str] = set()
        for a in self.grants():
            if applies(a, entity_id):
                out |= ROLE_PERMISSIONS.get(a.role_code, set())
        return out

    def _conferring(self, wanted: set[str], entity_id: str | None) -> list[str]:
        from .iam import applies
        return [a.assignment_id for a in self.grants()
                if applies(a, entity_id) and ROLE_PERMISSIONS.get(a.role_code, set()) & wanted]

    def require(self, perm: str) -> None:
        if perm not in self.perms():
            raise self.deny("MISSING_PERMISSION", f"Actor {self.actor.display_name} lacks permission '{perm}'.")

    def require_human(self, what: str) -> None:
        """INV-01: AI/agent/service actors can never be the accountable authorizer."""
        if self.actor.actor_type != "HUMAN":
            raise self.deny("HUMAN_REQUIRED", f"{what} requires a named HUMAN actor (INV-01); got {self.actor.actor_type}.")

    def check(self, req: Requirement, resource: EntityOf | None = None, params: dict | None = None) -> None:
        """The single authorization decision, used by route guards and by service functions that must not be callable
        around their route. Deny by default (IAM-REQ-007): principal type, platform/tenant boundary, then a permission
        conferred by a role assignment in force whose scope covers the request. An entity-scoped assignment counts only
        when `resource` resolves server-side to its entity; a resource outside that scope is answered exactly like one
        that does not exist (404), so a denial never reveals another entity's records (API-001 existence masking)."""
        if self.actor.actor_type == "AGENT":
            # FR-AI-004 / ZA-DOM-001 §10: an agent may act only under an explicit, current AuthorityGrant for the exact
            # action and scope. Agent sign-in identities are not yet bound to the agent subjects that grants name, so
            # no grant can be matched: refuse rather than let role membership or a valid identity stand in for one.
            raise self.deny("AGENT_WITHOUT_GRANT",
                            "AGENT actors cannot perform this action: it needs a matching AuthorityGrant bound "
                            "to the agent's identity (INV-01, FR-AI-004), and agent identities are not yet "
                            "bound to grants.")
        if req.platform and self.actor.tenant_id is not None:
            raise self.deny("PLATFORM_FUNCTION", "This is a Zoiko platform function; organisation roles cannot perform it.")
        if req.human:
            self.require_human("This action")
        if req.self_service:
            return
        wanted = set(req.permissions)
        conferring = self._conferring(wanted, None)
        if not conferring and resource is not None and self.actor.tenant_id and any(
                a.scope_type == "LEGAL_ENTITY" and ROLE_PERMISSIONS.get(a.role_code, set()) & wanted
                for a in self.grants()):
            row = resource.find(self.db, self.actor.tenant_id, params or {})
            if row is None:
                raise HTTPException(404, f"{resource.label} not found")
            conferring = self._conferring(wanted, resource.entity(self.db, row))
            if not conferring:
                raise self.deny("ENTITY_OUT_OF_SCOPE", f"Actor {self.actor.display_name}'s entity-scoped roles do not "
                                f"cover this {resource.label}.", status=404, public=f"{resource.label} not found")
        if not conferring:
            needed = " or ".join(f"'{p}'" for p in req.permissions)
            raise self.deny("MISSING_PERMISSION", f"Actor {self.actor.display_name} lacks permission {needed}.")
        if req.step_up:
            # Checked only once the principal holds the permission, so the refusal reveals nothing to anyone else. The
            # confirmation must name this action and this target; it is consumed now, in this request's transaction.
            subject = (params or {}).get(req.step_up_subject) if req.step_up_subject else None
            key = (req.step_up_action, None if subject is None else str(subject))
            if key not in self.confirmed:
                from .step_up import consume_action_proof
                consume_action_proof(self, *key)
                self.confirmed.add(key)
        self.authority = tuple(dict.fromkeys(self.authority + tuple(conferring)))

    def deny(self, reason_code: str, message: str, *, status: int = 403,
             public: str | dict | None = None) -> HTTPException:
        """Record ZA-IAM-001 §21 ``authorization.denied`` and return the refusal to raise (IAM-REQ-037, SEC-REQ-031).
        `status`/`public`: what the caller sees when the denial must not reveal that the resource exists (404).

        The refused request fails, so its transaction is rolled back first and nothing it may have written survives;
        the record then commits on its own, in the same session and role, under the actor's own tenant scope (platform
        staff: none), so an organisation's audit trail shows refusals of its own people. Not inside a SAVEPOINT, whose
        rollback the caller still owns: there the refusal stands unrecorded. If the record cannot be written the
        refusal still stands (IAM-REQ-042: an infrastructure failure never becomes an ALLOW)."""
        db, live = self.db, None
        try:
            if db.in_nested_transaction():
                log.warning("authorization.denied for actor %s not recorded: refused inside a savepoint", self.actor.actor_id)
            else:
                db.rollback()
                # A refusal record is not the refused action: neither the role nor the session that asked for it has to
                # be live still when it commits. Checked, a session ended meanwhile (a suspension, a deactivation) would
                # discard the record of the refusal.
                db.info.pop("authority", None)
                live = db.info.pop("revalidate_session", None)
                audit(db, action="authorization.denied", object_type="Endpoint", object_id=(self.route or "-")[:64],
                      actor=self.actor, tenant_id=self.actor.tenant_id, new=reason_code, reason=message)
                db.commit()
        except Exception:  # noqa: BLE001 - recording must never turn a refusal into anything else
            log.exception("could not record authorization.denied for actor %s", getattr(self.actor, "actor_id", "?"))
            db.rollback()
        finally:
            if live:  # anything else this request might still commit is checked as before
                db.info["revalidate_session"] = live
        return HTTPException(status, public or message)

    def actor_ref(self) -> dict:
        return {"actor_id": self.actor.actor_id, "actor_type": self.actor.actor_type, "name": self.actor.display_name}

    def scoped(self, obj, label: str = "object"):
        if obj is None or getattr(obj, "tenant_id", None) != self.tenant:
            raise HTTPException(404, f"{label} not found")
        return obj


DEV_HEADER = os.environ.get("ZA_DEV_IDENTITY_HEADER", "0") == "1"
# Roadmap 4d / audit I-08 (IAM-REQ-001, SEC-REQ-024): the unauthenticated X-Actor-Id header is a development and test
# convenience only. ZA_ENVIRONMENT is the deployment's environment name (set by .github/workflows/deploy-environment.yml);
# the header is honoured only where it names one of these, explicitly. Unset or anything else refuses to start.
DEV_HEADER_ENVIRONMENTS = frozenset({"development", "test"})


def dev_header_violation(environ=os.environ, enabled: bool | None = None) -> str | None:
    """Why the API must not start with the dev identity header, or None. Checked once at import by app/main.py."""
    if not (DEV_HEADER if enabled is None else enabled):
        return None
    env = (environ.get("ZA_ENVIRONMENT") or "").strip().lower()
    if env in DEV_HEADER_ENVIRONMENTS:
        return None
    return (f"Refusing to start: ZA_DEV_IDENTITY_HEADER=1 lets any caller act as any principal, and is allowed only when "
            f"ZA_ENVIRONMENT is one of {sorted(DEV_HEADER_ENVIRONMENTS)} (it is {env or 'unset'!r}).")


ORGANISATION_PENDING_REVIEW = {
    "error": "ORGANISATION_PENDING_REVIEW",
    "message": "Your organisation is awaiting review by the Zoiko Assure team. Its compliance workspace becomes "
               "available once the registration is approved."}
MFA_REQUIRED = {"error": "MFA_REQUIRED",
                "message": "Confirm your sign-in with your security key (POST /api/auth/step-up) to continue."}
MFA_ENROLMENT_REQUIRED = {"error": "MFA_ENROLMENT_REQUIRED",
                          "message": "Register a security key with the one-time enrolment code your platform operator "
                                     "gave you, then confirm your sign-in with it."}
# What a session that still has to confirm its sign-in with a security key may reach (a Super Admin signed in with a
# password only, auth.py mfa_required): its own security-key status, enrolling a key (the first one needs the
# operator's single-use code, app/enrolment.py), the sign-in confirmation itself, and asking another Super Admin for
# lost-key recovery. Nothing else: no password-only fallback. These are also open while a temporary password is still to
# be changed, so neither requirement can lock the other out (POST /auth/password, which is not routed through here, is
# open to such a session only while the account has no key: auth.py _change_password).
MFA_SETUP_ROUTES = frozenset({
    "GET /api/auth/step-up", "POST /api/auth/step-up/options", "POST /api/auth/step-up",
    "POST /api/auth/webauthn/registration/options", "POST /api/auth/webauthn/registration",
    "GET /api/auth/webauthn/recovery-requests", "POST /api/auth/webauthn/recovery-requests",
})


def get_ctx(request: Request, authorization: str | None = Header(default=None),
            x_actor_id: str | None = Header(default=None), db: Session = Depends(get_db)) -> Ctx:
    from .auth import (ACTIVE_STATUSES, active_key_count, bearer, mfa_required, resolve_token_with_status,
                       tenant_status)
    from .models import ORG_PENDING_REVIEW
    tok = bearer(authorization)
    if not tok and not (x_actor_id and DEV_HEADER):
        raise HTTPException(401, "Sign in required")
    route = f"{request.method} {_route_template(request)}"
    # The identity tables are reachable only inside this block (signed `auth` capability, migration 0007); the handler
    # runs without it, under the principal's own tenant, actor and session.
    with capability(db, "auth"):
        sess = None
        # The organisation's status is read once per request (T4.3; it was read three times): by resolve_token_with_status
        # for a session token, which also refuses sessions of a suspended or rejected organisation, or here for the
        # identity header. Either way it is read in this transaction under this principal's own context, just stamped,
        # and both decisions below are made from that one read. Nothing is kept for another request.
        if tok:
            actor, sess, org_status = resolve_token_with_status(db, tok)
            db.info["revalidate_session"] = True  # this request's writes commit only while its session is live
        else:
            actor = db.get(Actor, x_actor_id)
            if actor is None or actor.status != ACCOUNT_ACTIVE:  # SA5 BE-02: a deactivated account is refused
                raise HTTPException(401, "Unknown actor")
            # PostgreSQL RLS: this request sees only its tenant
            set_principal(db, actor.tenant_id, actor.actor_id, actor_type=actor.actor_type)
            org_status = tenant_status(db, actor)
        # A self-registered organisation awaiting review (app/registration.py) reaches no route that needs a principal,
        # reads included, whatever roles its people hold: they may only sign in, see their session and its review
        # status (GET /auth/session), change their password and sign out, which do not come through here.
        if org_status == ORG_PENDING_REVIEW:
            raise HTTPException(403, ORGANISATION_PENDING_REVIEW)
        if org_status not in ACTIVE_STATUSES:  # auth.tenant_active, on this read
            raise HTTPException(403, "This organisation is suspended; access is disabled.")
        if tok:
            cred = db.get(AuthCredential, actor.actor_id)
            if cred is not None and cred.must_change and route not in MFA_SETUP_ROUTES:
                raise HTTPException(403, {"error": "PASSWORD_CHANGE_REQUIRED",
                                          "message": "Change your temporary password before continuing."})
            # Sign-in MFA for the platform's Super Admins (D2): a session signed in with a password only must be
            # confirmed with a registered security key (POST /auth/step-up, which replaces it with one carrying
            # step_up_at) before it reaches anything but the routes that set that up. There is no password-only path.
            if sess.step_up_at is None and route not in MFA_SETUP_ROUTES and mfa_required(db, actor):
                raise HTTPException(403, MFA_REQUIRED if active_key_count(db, actor.actor_id)
                                    else MFA_ENROLMENT_REQUIRED)
    return Ctx(db=db, actor=actor, route=route, step_up_proof=request.headers.get(STEP_UP_HEADER))


def _route_template(request: Request) -> str:
    """The request's path with its parameters left as placeholders ("/api/evidence/{evidence_id}"); the matched route
    knows its path below the router's mount prefix only, so the prefix is taken from the concrete URL."""
    path, route = request.url.path, request.scope.get("route")
    try:
        concrete = route.path_format.format(**request.path_params)
    except (AttributeError, KeyError, IndexError, ValueError):
        return path
    return path[:len(path) - len(concrete)] + route.path if path.endswith(concrete) else path


# Accepted confirmations of platform writes (app/step_up.py consume_action_proof), recorded as auth.step_up_action when
# the request's transaction commits, so the record exists exactly when the action does. Written at commit rather than
# when the guard accepts the confirmation: every audit record takes the cell's record-sequence row, and taking it
# before the action's own row locks (e.g. a credential, which sign-in locks first) would invert the lock order that
# sign-in and deactivation share and let them deadlock.
# It is the first of the commit checks (they run in the order they are defined): it takes the record-sequence row, which
# a transaction takes before any session or role assignment (app/platform.py lock_record_seq), and the two checks below
# lock those. A repeated request that only replays its answer has not taken the row before this point.
STEP_UP_AUDITS = "step_up_audits"


@event.listens_for(SessionLocal, "before_commit")
def _record_step_up_confirmations(db: Session) -> None:
    pending = db.info.pop(STEP_UP_AUDITS, None)
    if not pending:
        return
    from .db import set_tenant_scope
    tenant = db.info.get("tenant_id")
    # The action's own rows (an organisation's audit record, a new account) are written under the scope they were made
    # in first: under the platform scope below, row-level security would refuse them (FORCE RLS, PostgreSQL).
    db.flush()
    set_tenant_scope(db, None)  # the Super Admin's own security record (a platform row), not the organisation's
    try:
        for record in pending:
            audit(db, **record)
        db.flush()
    finally:
        set_tenant_scope(db, tenant)


@event.listens_for(SessionLocal, "before_commit")
def _revalidate_session(db: Session) -> None:
    """IAM-REQ-014/015: a request's writes commit only while the session that authorised them is still live.

    The session row is read again immediately before commit with FOR SHARE (PostgreSQL), so a concurrent logout,
    password change or organisation suspension either commits first and this commit is refused, or waits until this
    transaction has committed. Requests authenticated by a session token only; nothing else is affected.

    Pending changes are written first, so this check and the next take the last locks of the transaction
    (app/platform.py lock_record_seq): a row written after them could be one that a transaction queued for the record
    sequence holds, behind a suspension that waits for this very session."""
    sid = db.info.get("auth_session_id")
    if sid is None or not db.info.get("revalidate_session"):
        return
    db.flush()
    row = db.execute(select(AuthSession.revoked_at, AuthSession.expires_at)
                     .where(AuthSession.session_id == sid).with_for_update(read=True)).first()
    if row is None or row.revoked_at is not None or ensure_utc(row.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(401, "Session is no longer valid; sign in again")


@event.listens_for(SessionLocal, "before_commit")
def _revalidate_authority(db: Session) -> None:
    """IAM-REQ-014 / IAM-REQ-036: a state change commits only while a role assignment that authorised it is still in
    force. The assignments are read again immediately before commit with FOR SHARE (PostgreSQL); a revocation takes
    FOR UPDATE on the same row (app/iam.py), so it either commits first and this commit is refused, or waits for it.
    Set by `authorize` for state-changing routes of organisation principals (platform roles have no revocation path)."""
    ids = db.info.get("authority")
    if not ids:
        return
    db.flush()  # as _revalidate_session (a request of the development identity header has no session to check)
    from .iam import ACTIVE
    now = datetime.now(timezone.utc)
    rows = db.execute(select(RoleAssignment.status, RoleAssignment.valid_from, RoleAssignment.valid_to)
                      .where(RoleAssignment.assignment_id.in_(ids)).with_for_update(read=True)).all()
    if not any(r.status == ACTIVE and ensure_utc(r.valid_from) <= now
               and (r.valid_to is None or ensure_utc(r.valid_to) > now) for r in rows):
        raise HTTPException(403, "The role that authorised this action was revoked or has expired; nothing was saved.")


@event.listens_for(SessionLocal, "after_rollback")
def _forget_step_up_confirmations(db: Session) -> None:
    db.info.pop(STEP_UP_AUDITS, None)  # a confirmation of an action that did not happen is not recorded as used


MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


async def request_body(request: Request) -> bytes:
    """The raw bytes of the request body. FastAPI has already read (and Starlette cached) them before the route's
    dependencies run, so this reads nothing new; used only by the guards of confirmed actions (authorize step_up)."""
    return await request.body()


def register_step_up_action(action: str, subject: str | None, label: str | None,
                            shows: tuple[tuple[str, str], ...] = ()) -> None:
    """Register `action` as one that needs a WebAuthn confirmation (STEP_UP_ACTIONS, STEP_UP_DISPLAY), so POST
    /auth/step-up/action-options issues challenges for it. Done by `authorize(step_up=...)`, whose guard then consumes
    the confirmation; a route that must lock its own row first consumes it itself, with app/step_up.py
    consume_action_proof (the rejection of a recovery request). `label` is required: what the person confirms."""
    if not label:
        raise ValueError(f"step-up action {action!r} needs step_up_label: what the person confirms, in words")
    if STEP_UP_ACTIONS.get(action, subject) != subject:
        raise ValueError(f"step-up action {action!r} is registered with another subject parameter")
    display = (label, tuple(shows))
    if STEP_UP_DISPLAY.get(action, display) != display:
        raise ValueError(f"step-up action {action!r} is registered with another display")
    STEP_UP_ACTIONS[action] = subject
    STEP_UP_DISPLAY[action] = display


def authorize(*permissions: str, human: bool = False, platform: bool = False, entity: EntityOf | None = None,
              step_up: str | None = None, step_up_subject: str | None = None, step_up_label: str | None = None,
              step_up_shows: tuple[tuple[str, str], ...] = ()):
    """Route guard for every protected endpoint, reads included: `ctx: Ctx = Depends(authorize("perm"))`.

    It runs before the request body is validated, so an unauthorised caller gets 403 whatever it sends and nothing is
    written. `entity`: how the route's resource resolves to a legal entity, so that entity-scoped roles can reach it.
    `step_up`: the name of the action, which then also needs a WebAuthn confirmation of exactly this action on the target
    named by request parameter `step_up_subject`, for this request's exact body (Requirement.step_up); `step_up_label`
    (required with it) and `step_up_shows` say what the person is shown before confirming (STEP_UP_DISPLAY). Deny by
    default: `unguarded_operations` lists any route without a guard that is not explicitly public, and the API refuses to
    start while one exists (app/main.py)."""
    if not permissions:
        raise ValueError("authorize() needs at least one permission")
    if step_up_subject and not step_up:
        raise ValueError("authorize(step_up_subject=...) needs the action name in step_up")
    if (step_up_label or step_up_shows) and not step_up:
        raise ValueError("authorize(step_up_label=/step_up_shows=) needs the action name in step_up")
    if step_up:
        register_step_up_action(step_up, step_up_subject, step_up_label, step_up_shows)
    req = Requirement(tuple(permissions), human, platform, step_up=bool(step_up), step_up_action=step_up,
                      step_up_subject=step_up_subject)

    def check(request: Request, ctx: Ctx) -> Ctx:
        ctx.check(req, entity, {**request.query_params, **request.path_params})
        if request.method in MUTATING_METHODS and ctx.actor.tenant_id and ctx.authority:
            ctx.db.info["authority"] = ctx.authority  # re-checked before commit (_revalidate_authority)
        return ctx

    if step_up:
        # A confirmed action's guard also reads the raw body, which its confirmation must be for (consume_action_proof).
        def guard(request: Request, ctx: Ctx = Depends(get_ctx), body: bytes = Depends(request_body)) -> Ctx:
            ctx.step_up_body = body
            return check(request, ctx)
    else:
        def guard(request: Request, ctx: Ctx = Depends(get_ctx)) -> Ctx:
            return check(request, ctx)

    guard.za_requirement = req
    guard.za_entity = entity
    return guard


def authenticated(*, human: bool = False, platform: bool = False):
    """Guard for self-service routes that act only on the caller's own identity (e.g. ``GET /me``). `human`/`platform`
    narrow who may use the route, as for `authorize` (e.g. WebAuthn enrolment: HUMAN platform principals only)."""
    req = Requirement((), human=human, platform=platform, self_service=True)

    def guard(ctx: Ctx = Depends(get_ctx)) -> Ctx:
        ctx.check(req)
        return ctx

    guard.za_requirement = req
    guard.za_entity = None
    return guard


# State-changing routes that are deliberately not behind `authorize`, each with the reason.
PUBLIC_MUTATIONS = {
    "/api/auth/login": "the credential check is the authentication step itself",
    "/api/auth/logout": "revokes only the presented session",
    "/api/auth/password": "authenticates with the session token and the current password",
    "/api/packages/verify-upload": "public by design (ZA-EVD-001 §18 offline verification); touches no tenant data",
    # Self-service registration and recovery (app/registration.py): the person has no account or session yet. Each
    # answer is the same whether or not an account exists, each is rate-limited, and nothing here grants access except
    # a single-use token sent to the email address or handed over after the password or identity was proved.
    "/api/auth/register": "records a registration and emails a verification link; reveals nothing about accounts",
    "/api/auth/register/resend": "emails a new verification link for a pending registration; same answer for all",
    "/api/auth/register/verify": "authenticated by the single-use emailed verification token",
    "/api/auth/onboarding": "authenticated by the single-use onboarding token (verified email + password/identity)",
    "/api/auth/password-reset/request": "emails a reset link to the address's account, if any; same answer for all",
    "/api/auth/password-reset/confirm": "authenticated by the single-use emailed reset token",
    "/api/auth/admin-enrolment/confirm": "authenticated by the single-use enrolment token emailed to an appointed "
                                         "Organisation Admin",
    # Organisation invitations (app/invitations.py): the invitee has no account yet.
    "/api/auth/invitations/lookup": "authenticated by the single-use invitation link; reads that invitation only "
                                    "(POST so the link stays out of URLs and logs); rate-limited",
    "/api/auth/invitations/accept": "authenticated by the single-use invitation link emailed to the invitee; creates "
                                    "only that account, with the roles its issuer can still grant; rate-limited",
    # Federated sign-in (app/federation.py): OpenID Connect authorization code + PKCE, bound to the starting browser.
    "/api/auth/sso/{provider_id}/start": "records a sign-in attempt and returns the provider's authorization URL",
    "/api/auth/sso/{provider_id}/callback": "the provider's form_post redirect; authenticated by state and the code",
    "/api/auth/sso/exchange": "authenticated by the one-time handoff code and the starting browser's binding",
}
# Read routes that are deliberately not behind `authorize`, each with the reason (Stage 4a).
PUBLIC_READS = {
    "/api/health": "liveness probe; cell ID, dictionary version, dependency states and whether demo mode is on",
    "/api/dictionary": "the controlled code dictionary (ZA-GLS-001); no tenant data",
    "/api/trust/public-key": "the package-signing public key, needed for offline verification (ZA-EVD-001 §18)",
    "/api/auth/session": "authenticates the presented session token itself and returns only its own principal",
    "/api/auth/demo-accounts": "development/test demo mode only (404 otherwise); the synthetic fixture's accounts only, "
                               "from the fixture definition; never another account, an organisation or a credential",
    "/api/auth/options": "which sign-in and registration options this deployment offers; no account data",
    "/api/auth/sso/{provider_id}/callback": "the provider's redirect; authenticated by the state and the code",
}


def route_requirement(route: APIRoute) -> Requirement | None:
    return next((d.call.za_requirement for d in route.dependant.dependencies if hasattr(d.call, "za_requirement")), None)


def route_entity(route: APIRoute) -> EntityOf | None:
    return next((d.call.za_entity for d in route.dependant.dependencies if hasattr(d.call, "za_entity")), None)


def unguarded_mutations(routers, prefix: str = "/api") -> list[str]:
    """State-changing routes that have no `authorize` guard and are not listed in PUBLIC_MUTATIONS."""
    out = []
    for router in routers:
        for route in router.routes:
            if not isinstance(route, APIRoute) or not route.methods & MUTATING_METHODS:
                continue
            path = prefix + route.path
            if route_requirement(route) is None and path not in PUBLIC_MUTATIONS:
                out.append(f"{','.join(sorted(route.methods & MUTATING_METHODS))} {path}")
    return out


def _public_reason(method: str, path: str) -> str | None:
    return PUBLIC_MUTATIONS.get(path) if method in MUTATING_METHODS else PUBLIC_READS.get(path)


@dataclass(frozen=True)
class Operation:
    """One entry of the operation registry (API-REQ-031): a stable operationId, its route, and what it requires."""
    operation_id: str
    method: str
    path: str
    requirement: Requirement | None
    entity_scoped: bool
    public: str | None


def operation_id(route: APIRoute) -> str:
    """Stable operationId: the endpoint's module and function name, e.g. ``evidence.get_evidence``."""
    return f"{route.endpoint.__module__.rsplit('.', 1)[-1]}.{route.endpoint.__name__}"


def operations(routers, prefix: str = "/api") -> list[Operation]:
    out = []
    for router in routers:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in sorted(route.methods):
                out.append(Operation(operation_id(route), method, prefix + route.path, route_requirement(route),
                                     route_entity(route) is not None, _public_reason(method, prefix + route.path)))
    return out


def unguarded_operations(routers, prefix: str = "/api") -> list[str]:
    """Every route, of any method, without a declared requirement that is not explicitly public (deny by default)."""
    return [f"{op.method} {op.path}" for op in operations(routers, prefix) if op.requirement is None and op.public is None]


def assign_operation_ids(routers) -> None:
    """Give every route its stable operationId (used by OpenAPI, the audit route record and tests). Duplicates refuse."""
    seen: dict[str, str] = {}
    for router in routers:
        for route in router.routes:
            if isinstance(route, APIRoute):
                oid = operation_id(route)
                if oid in seen and seen[oid] != route.path:
                    raise RuntimeError(f"Duplicate operationId {oid}: {seen[oid]} and {route.path}")
                seen[oid] = route.path
                route.operation_id = oid


@contextmanager
def system_scope(db: Session, reason: str):
    """Documented cell-wide platform job (bypasses tenant RLS for the enclosed work only).

    Allowed uses: rule-release impact re-evaluation, shadow impact (aggregate output only),
    cell ledger checkpoints, and the Super Admin organisation-registry read (app/routers/platform.py
    list_organisations), which reads only: org_tenant / org_legal_entity metadata, each organisation's Organisation
    Admin names and emails (iam_role_assignment, org_actor) and its pending Organisation Admin appointment requests
    (org_admin_appointment, SA-04: platform administrative records). Never wrap request handlers that return tenant
    data to a caller.
    """
    set_system_scope(db, True)
    try:
        yield
    finally:
        set_system_scope(db, False)
