"""Transaction-scoped, database-backed serialisation for the regulatory and obligation core.

``xact_lock(db, *parts)`` takes a PostgreSQL transaction-level advisory lock on a key derived from ``parts``. The lock
is held by the database until the transaction commits or rolls back, so it serialises concurrent requests across API
processes, not only threads. A transaction that waited then reads with a fresh statement snapshot under READ COMMITTED
and sees what the earlier holder committed.

It is used where the "one current revision" rule has no database constraint yet (no partial unique index exists in
migrations 0001-0013; adding one is a schema change that needs review: docs/backend-remediation-report.md). Callers
take the lock BEFORE they read the state they validate.

SQLite (the no-PostgreSQL test mode) serialises writers itself, so this is a no-op there.

Lock order (T4-08, audit finding F-H06). ``LOCK_CLASSES`` names every lock the backend takes, advisory and row, and
``ORDER`` records which must be taken before which, each rule with the comment or code it comes from. The registry
takes, changes and reorders nothing. tests/test_lock_order_registry.py checks every acquisition site in app/ against it,
and ``track_lock_order`` (tests only) refuses, while a test runs, an acquisition that inverts a rule.
"""
from __future__ import annotations

import re
import sys
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from typing import Callable, Iterable, Iterator

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import IS_POSTGRES

_NAMESPACE = "zoiko-assure:regulatory-core"
ADVISORY_NAMESPACE = _NAMESPACE

# Called as (session, parts, shared) when a namespace lock is taken, only while a test tracks lock order
# (track_lock_order). None in every deployment: xact_lock and xact_lock_within then do exactly what they did before.
_observer: Callable[[Session, tuple, bool], None] | None = None


def advisory_key(*parts: object) -> str:
    """The text a namespace lock is keyed on: the namespace and the parts, joined by "|" (PostgreSQL hashes it to the
    bigint it locks). Unchanged since the first release: another text would let an old and a new process both hold
    "the same" lock during a rolling deploy."""
    return "|".join((_NAMESPACE, *(str(p) for p in parts)))


def xact_lock(db: Session, *parts: str, shared: bool = False) -> None:
    """Exclusive by default. ``shared=True`` takes the shared mode: shared holders run together and only wait for (and
    block) an exclusive holder of the same key, e.g. many evaluations of one obligation definition against one
    publication of a new RuleVersion for it."""
    if _observer is not None:
        _observer(db, parts, shared)
    if not IS_POSTGRES:
        return
    key = advisory_key(*parts)
    fn = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    # hashtextextended (PostgreSQL 11+) maps the key to a bigint; a collision only over-serialises, never under-locks.
    db.execute(text(f"SELECT {fn}(hashtextextended(:k, 0))"), {"k": key})


def xact_lock_within(db: Session, *parts: str, seconds: float, poll: float = 0.05) -> bool:
    """The exclusive lock ``xact_lock`` takes, waiting at most ``seconds``: True once held (until the transaction ends),
    False if another transaction still holds it then. Polls ``pg_try_advisory_xact_lock`` rather than setting
    lock_timeout, so no setting outlives the wait. Always True on SQLite (no-op, as ``xact_lock``)."""
    if not IS_POSTGRES:
        if _observer is not None:
            _observer(db, parts, False)
        return True
    key = advisory_key(*parts)
    deadline = time.monotonic() + seconds
    while True:
        if db.execute(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key}).scalar():
            if _observer is not None:
                _observer(db, parts, False)
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


# ---------------------------------------------------------------- lock-order registry (T4-08)
ADVISORY = "advisory"          # xact_lock / xact_lock_within: the key's first part is the class name
ADVISORY_INT = "advisory-int"  # a raw pg_advisory_xact_lock on a fixed bigint key (older code, outside the namespace)
ROW = "row"                    # rows of one table: SELECT ... FOR UPDATE / FOR SHARE, or an UPDATE / DELETE of them


@dataclass(frozen=True)
class LockClass:
    """One class of lock. `name` is its identifier: for ADVISORY the first part of its key (``xact_lock(db, name,
    ...)``), for ADVISORY_INT a label for the fixed `key`, for ROW the table whose rows are locked (`model` is its mapped
    class in app/models.py). `sites` are the places that take it, "module:function" under app/, exactly as
    tests/test_lock_order_registry.py finds them."""
    name: str
    kind: str
    purpose: str
    sites: tuple[str, ...]
    key: int | None = None
    model: str | None = None


def _row(table: str, model: str, purpose: str, *sites: str) -> LockClass:
    return LockClass(table, ROW, purpose, sites, model=model)


LOCK_CLASSES: tuple[LockClass, ...] = (
    # Namespace advisory locks (xact_lock). The key is advisory_key(name, *parts).
    LockClass("platform-retry", ADVISORY, "One request at a time per Super Admin retry key (platform writes).",
              ("engines/platform_retry.py:begin",)),
    LockClass("idempotency", ADVISORY, "A duplicate of an Idempotency-Key request waits for the first (ZA-API-001 §08).",
              ("engines/idempotency.py:replay", "engines/test_results.py:record_test_run")),
    LockClass("organisation-admins", ADVISORY, "Changes that can remove an organisation's admin, reactivation and "
              "suspension, per organisation.", ("routers/platform.py:_lock_admins",)),
    LockClass("platform-accounts", ADVISORY, "One Zoiko platform staff account status change at a time.",
              ("routers/platform.py:_set_staff_status",)),
    LockClass("account-email", ADVISORY, "Everything that involves one email address (SHA-256 of it): registration, "
              "federated callback, account creation.",
              ("routers/platform.py:_email_taken", "registration.py:_locked_registration", "registration.py:register",
               "federation.py:_resolve", "invitations.py:accept_invitation")),
    LockClass("webauthn-enrolment", ADVISORY, "Security-key enrolment, revocation, recovery and code issue for one "
              "principal.",
              ("enrolment.py:issue_code", "step_up.py:registration_options", "step_up.py:register",
               "step_up.py:key_revocation_options", "step_up.py:revoke_key", "step_up.py:request_recovery")),
    LockClass("rule-scope", ADVISORY, "One obligation definition's binding-rule scope: shared by evaluations, exclusive "
              "for a rule publication.", ("engines/applicability.py:lock_rule_scope",)),
    LockClass("obligation", ADVISORY, "The decision scope: one subject + obligation definition's determination lineage "
              "and obligation.", ("engines/applicability.py:lock_decision",)),
    LockClass("satisfaction-expression", ADVISORY, "One version change or compensation decision at a time per "
              "obligation.", ("engines/governance.py:decide_compensation", "engines/satisfaction.py:create_version")),
    LockClass("control-issue", ADVISORY, "The organisation's issue-raising lock (raise, close, cancel).",
              ("engines/governance.py:lock_issue_raising", "engines/governance.py:raise_control_issue")),
    LockClass("source-snapshot", ADVISORY, "One registration of a source snapshot at a time (DOM §4.1 content digest).",
              ("routers/catalog.py:ingest_source",)),
    LockClass("content.verify", ADVISORY, "Release verification records, per release and principal.",
              ("engines/release_verification.py:record",)),
    LockClass("evidence-key", ADVISORY, "One provisioning of an installation key at a time (either key).",
              ("key_provisioning.py:provision",)),
    # Raw advisory locks on fixed keys, outside the namespace. Recorded as they are; neither is moved here.
    LockClass("migration", ADVISORY_INT, "Schema migration and downgrade (app/migrate.py MIGRATION_LOCK).",
              ("migrate.py:upgrade", "migrate.py:downgrade"), key=724501),
    LockClass("account-bootstrap", ADVISORY_INT, "One account bootstrapper at a time across workers.",
              ("accounts.py:bootstrap_accounts",), key=724502),
    # Row locks. platform_record_sequence is also taken by every next_record_seq (its UPDATE), so by every audit record
    # and outbox event; the registry test lists only the explicit FOR UPDATE / FOR SHARE sites.
    _row("platform_record_sequence", "RecordSequence", "The cell's record sequence (TIM-REQ-004/005).",
         "platform.py:lock_record_seq"),
    _row("org_tenant", "Tenant", "An organisation, read FOR SHARE by sign-in; written by a status change.",
         "auth.py:tenant_status", "invitations.py:accept_invitation"),
    _row("org_actor", "Actor", "A person (account).",
         "iam.py:_target", "routers/platform.py:_org_admin_account", "routers/platform.py:revoke_org_admin",
         "routers/platform.py:_set_staff_status", "registration.py:confirm_password_reset",
         "registration.py:confirm_admin_enrolment", "federation.py:sso_exchange", "invitations.py:accept_invitation"),
    _row("auth_credential", "AuthCredential", "A person's password credential.",
         "auth.py:_login", "auth.py:_change_password", "iam.py:set_account_status", "step_up.py:step_up",
         "registration.py:confirm_password_reset", "registration.py:confirm_admin_enrolment"),
    _row("auth_webauthn_challenge", "AuthWebauthnChallenge", "A security-key challenge.",
         "step_up.py:_take_challenge", "step_up.py:consume_action_proof", "step_up.py:_action_refused"),
    _row("auth_webauthn_credential", "AuthWebauthnCredential", "An enrolled security key.",
         "step_up.py:_check_assertion"),
    _row("auth_enrolment_code", "AuthEnrolmentCode", "A security-key enrolment code.",
         "enrolment.py:take_code", "enrolment.py:revoke_code"),
    _row("auth_session", "AuthSession", "A session.",
         "routers/iam.py:revoke_session", "step_up.py:step_up", "security.py:_revalidate_session"),
    _row("iam_role_assignment", "RoleAssignment", "A role assignment.",
         "iam.py:revoke_role", "routers/platform.py:_admin_assignments", "security.py:_revalidate_authority",
         "invitations.py:_inviter_authority"),
    _row("evidence_tenant_ledger_head", "TenantLedgerHead", "An organisation's evidence ledger head.",
         "engines/evidence.py:append_ledger_event"),
    _row("auth_registration", "AuthRegistration", "A self-registration.",
         "registration.py:_locked_registration", "registration.py:pending_registration", "registration.py:register",
         "federation.py:_resolve", "federation.py:sso_exchange"),
    _row("auth_token", "AuthToken", "A single-use registration or reset token.", "registration.py:_live_token"),
    _row("auth_federation_flow", "AuthFederationFlow", "A federated sign-in flow.",
         "federation.py:link_identity", "federation.py:_callback", "federation.py:sso_exchange"),
    _row("auth_recovery_request", "AuthRecoveryRequest", "A security-key recovery request.", "step_up.py:_decidable"),
    _row("org_admin_appointment", "AdminAppointment", "An Organisation Admin appointment awaiting a decision.",
         "routers/platform.py:_decidable_appointment"),
    _row("org_invitation", "Invitation", "An organisation's invitation of a person (migration 0024).",
         "invitations.py:_locked_invitation", "invitations.py:accept_invitation"),
    _row("assurance_issue", "Issue", "An issue.", "engines/governance.py:_lock_issue"),
    _row("catalog_source_record", "RegulatorySource", "A source snapshot.",
         "engines/catalog.py:lock_source", "routers/catalog.py:classify_source"),
    _row("catalog_regulatory_instrument", "Instrument", "An instrument.", "engines/catalog.py:lock_instrument"),
    _row("catalog_requirement_version", "RequirementVersion", "A requirement version.",
         "engines/catalog.py:lock_version", "engines/catalog.py:revise_provision",
         "engines/catalog.py:lock_release_content"),
    _row("catalog_provision", "Provision", "A provision.",
         "engines/catalog.py:verify", "engines/catalog.py:revise_provision", "engines/catalog.py:lock_release_content"),
    _row("catalog_obligation_definition", "ObligationDefinition", "An obligation definition.",
         "engines/catalog.py:lock_definition"),
    _row("catalog_rule_draft", "RuleDraft", "A rule draft.", "routers/rules.py:_locked_draft", "routers/rules.py:publish"),
    _row("integration_connector_definition", "ConnectorDefinition", "A connector definition.",
         "engines/connectors.py:set_certification"),
    _row("integration_extraction_contract_version", "ExtractionContractVersion", "An extraction contract version.",
         "engines/connectors.py:set_contract_certification"),
    _row("integration_mapping_contract_version", "MappingContractVersion", "A mapping contract version.",
         "engines/connectors.py:set_contract_certification"),
    _row("assurance_exception_revision", "ExceptionRecord", "An exception revision.",
         "engines/governance.py:decide_exception"),
    _row("evidence_conflict", "EvidenceConflict", "An evidence conflict.",
         "engines/governance.py:resolve_evidence_conflict"),
    _row("assurance_obligation_occurrence", "ObligationOccurrence", "An obligation occurrence.",
         "engines/governance.py:fulfil_occurrence"),
    _row("platform_outbox_event", "OutboxEvent", "An undelivered event. Publishers pass over one that is taken (SKIP LOCKED).",
         "event_delivery.py:_claim", "event_delivery.py:release"),
    _row("ai_authority_grant", "AuthorityGrant", "An AI authority grant, read FOR SHARE by a decision.",
         "engines/governance.py:revoke_authority_grant", "routers/ai.py:_decide"),
)
LOCKS: dict[str, LockClass] = {c.name: c for c in LOCK_CLASSES}

# Sites whose locked model is chosen at run time, so no static reading can name it: the classes each may take.
DYNAMIC_ROW_SITES: dict[str, tuple[str, ...]] = {
    "engines/connectors.py:set_contract_certification":  # CONTRACT_KINDS[kind]
        ("integration_extraction_contract_version", "integration_mapping_contract_version"),
}

# A route's step-up guard (app/security.py check -> app/step_up.py consume_action_proof) locks the caller's own challenge
# and security key before the route body runs. app/platform.py lock_record_seq puts both in step 1, unordered against
# the admin lock, so the two "first" rules below leave them out (routers/platform.py _lock_admins says "before any row
# lock": reported under T4-08 as a wording conflict for an owner; those rows are only ever the caller's own).
STEP_UP_GUARD = ("auth_webauthn_challenge", "auth_webauthn_credential")

# Locks taken before every other lock of their transaction except a step-up guard's, and why. Nor are they ordered
# before the security-key enrolment lock, which no transaction takes together with them: app/step_up.py takes it before
# the principal's own challenge and keys, a rule per principal that a check by table cannot state (an approval takes
# the approver's challenge, then the requester's enrolment lock), so it is not registered.
_FIRST = {
    "platform-retry": "engines/platform_retry.py begin: the key is checked 'before the write reads or changes anything'",
    "idempotency": "engines/idempotency.py replay, engines/test_results.py record_test_run: taken before the action "
                   "reads anything, so a duplicate waits for the first (ZA-API-001 §08)",
    "migration": "app/migrate.py upgrade/downgrade: the first statement of the migration transaction",
    "evidence-key": "app/key_provisioning.py provision: taken before the key, its record or what it protects is read",
    "account-bootstrap": "app/accounts.py bootstrap_accounts: taken before any account is read",
}
_ADMINS = ("routers/platform.py _lock_admins: 'takes this first, before any row lock' (a step-up guard's rows aside: "
           "app/platform.py lock_record_seq step 1)")
_P0 = "app/platform.py lock_record_seq (P0, 15 December 2026): step 1, then 2 (this row), then 3 (sessions, then roles)"
_EMAIL = ("app/registration.py _locked_registration (P0, 15 December 2026): the account-email lock, then the "
          "registration row, then its token, then the record sequence")
_DECISIONS = ("app/engines/applicability.py lock_decisions: rule scope, then decision scopes, then the record sequence")
_RELEASE = ("app/engines/catalog.py lock_release_content: requirement versions, then provisions, after the draft and "
            "definition rows and before the rule scope, the decision scopes and the record sequence")
_CONTENT = ("app/engines/catalog.py verify / revise_provision: the requirement version, then the provision, then the "
            "record sequence")
_SOURCE = "app/engines/catalog.py lock_source: source -> instrument -> record sequence"
_ISSUES = ("app/engines/governance.py lock_issue_raising: 'Always taken first, before any issue row lock and before "
           "the record-sequence row'")
_ENROL_CODE = "app/enrolment.py issue_code: 'the one key enrolment takes before it reads a code'"
_STAFF = ("routers/platform.py _set_staff_status: the account is read again under the lock, then set_account_status "
          "locks its credential and takes the record sequence")
_INVITE = ("app/invitations.py accept_invitation (22 December 2026): the address's account-email lock, the invitation, "
           "the issuer's account, the organisation row, the record sequence, then the issuer's role assignments; "
           "resend and revoke lock the invitation before the record sequence")
_LEDGER = ("app/engines/evidence.py append_ledger_event (P0, 16 December 2026): the record sequence, then the ledger "
           "head")

_TIER_1 = ("org_actor", "auth_credential", "org_tenant", "auth_webauthn_challenge", "auth_webauthn_credential",
           "auth_enrolment_code")

# (taken first, taken after, source). Only what a comment or the code states; classes no rule relates are unordered.
ORDER: tuple[tuple[str, str, str], ...] = (
    *((first, c.name, why) for first, why in _FIRST.items() for c in LOCK_CLASSES
      if c.name not in _FIRST and c.name not in STEP_UP_GUARD and c.name != "webauthn-enrolment"),
    *(("organisation-admins", c.name, _ADMINS) for c in LOCK_CLASSES if c.kind == ROW and c.name not in STEP_UP_GUARD),
    *((t, "platform_record_sequence", _P0) for t in _TIER_1),
    ("platform_record_sequence", "auth_session", _P0),
    ("auth_session", "iam_role_assignment", _P0),
    ("platform_record_sequence", "evidence_tenant_ledger_head", _LEDGER),
    ("account-email", "auth_registration", _EMAIL),
    ("account-email", "org_invitation", _INVITE),
    ("org_invitation", "org_actor", _INVITE),
    ("org_invitation", "org_tenant", _INVITE),
    ("org_invitation", "platform_record_sequence", _INVITE),
    ("auth_registration", "auth_token", _EMAIL),
    ("auth_token", "platform_record_sequence", _EMAIL),
    ("platform-accounts", "org_actor", _STAFF),
    ("platform-accounts", "auth_credential", _STAFF),
    ("webauthn-enrolment", "auth_enrolment_code", _ENROL_CODE),
    ("rule-scope", "obligation", _DECISIONS),
    ("obligation", "platform_record_sequence", _DECISIONS),
    ("catalog_rule_draft", "catalog_obligation_definition", "app/routers/rules.py publish: the draft row, then "
                                                             "lock_definition"),
    ("catalog_rule_draft", "catalog_requirement_version", _RELEASE),
    ("catalog_obligation_definition", "catalog_requirement_version", _RELEASE),
    ("catalog_requirement_version", "catalog_provision", _RELEASE),
    ("catalog_provision", "rule-scope", _RELEASE),
    ("catalog_provision", "platform_record_sequence", _CONTENT),
    ("catalog_source_record", "catalog_regulatory_instrument", _SOURCE),
    ("catalog_regulatory_instrument", "platform_record_sequence", _SOURCE),
    ("source-snapshot", "catalog_regulatory_instrument", "app/routers/catalog.py ingest_source: taken 'before anything "
                                                          "is read'"),
    ("control-issue", "assurance_issue", _ISSUES),
    ("control-issue", "platform_record_sequence", _ISSUES),
    ("satisfaction-expression", "platform_record_sequence", "app/engines/governance.py decide_compensation, "
                                                            "app/engines/satisfaction.py create_version: taken before "
                                                            "the state is read, then written"),
    ("content.verify", "platform_record_sequence", "app/engines/release_verification.py record: taken before the last "
                                                   "record is read and a new one written"),
)
_RULE: dict[tuple[str, str], str] = {(a, b): why for a, b, why in ORDER}


@cache
def _chains() -> dict[tuple[str, str], tuple[str, ...]]:
    """(a, b) -> the shortest chain of rules a -> ... -> b, for every b the registry orders after a. Refuses a cycle."""
    after: dict[str, list[str]] = {}
    for a, b, _ in ORDER:
        after.setdefault(a, []).append(b)
    out: dict[tuple[str, str], tuple[str, ...]] = {}
    for start in LOCKS:
        seen, frontier = {start}, [(start,)]
        while frontier:
            nxt = []
            for path in frontier:
                for b in after.get(path[-1], ()):
                    if b == start:
                        raise ValueError(f"lock order cycle: {' -> '.join(path + (b,))}")
                    if b not in seen:
                        seen.add(b)
                        out[(start, b)] = path + (b,)
                        nxt.append(path + (b,))
            frontier = nxt
    return out


@cache
def ranks() -> dict[str, int]:
    """Each class's rank: 1 + the longest chain of rules that ends at it (1: no rule orders anything before it). A rule
    a -> b always gives b a higher rank than a, so classes of equal rank are never ordered against each other."""
    _chains()  # refuses a cycle before ranking
    before: dict[str, set[str]] = {}
    for a, b, _ in ORDER:
        before.setdefault(b, set()).add(a)
    memo: dict[str, int] = {}

    def rank(c: str) -> int:
        if c not in memo:
            memo[c] = 1 + max((rank(a) for a in before.get(c, ())), default=0)
        return memo[c]
    return {c: rank(c) for c in LOCKS}


def ordered_before(a: str, b: str) -> tuple[str, ...] | None:
    """The chain of rules that puts `a` before `b`, or None when the registry does not order them."""
    return _chains().get((a, b))


def order_violation(held: Iterable[str], name: str) -> str | None:
    """Why taking a lock of class `name` while the transaction holds locks of the classes `held` breaks the registry,
    or None.

    Refused: a class the rules put before one already held (directly or through other rules), and a lock no class
    names. Allowed: a class no rule orders against what is held, whatever the ranks (classes of equal rank are never
    ordered against each other). `name` itself in `held` changes nothing here: the tracker decides when taking a lock
    again needs no check (the very same lock, or another row of a table already held)."""
    if name not in LOCKS:
        return f"lock {name!r} is not registered (app/engines/locks.py LOCK_CLASSES)"
    r = ranks()
    for h in held:
        chain = ordered_before(name, h) if h != name else None
        if chain:
            steps = "; ".join(f"{a} -> {b}: {_RULE[(a, b)]}" for a, b in zip(chain, chain[1:]))
            return (f"lock order: {name!r} (rank {r[name]}) taken while {h!r} (rank {r[h]}) is held; the registry "
                    f"takes {name!r} first ({steps})")
    return None


# app/security.py: the commit checks "take the last locks of the transaction": the caller's own session and role
# assignments, read FOR SHARE immediately before commit, after whatever else the transaction locked (another person's
# role assignments included, e.g. an admin removal). Recorded like any lock, never checked against what is held.
COMMIT_CHECKS = ("security.py:_revalidate_session", "security.py:_revalidate_authority")


def _in_commit_check() -> bool:
    """Whether the lock being taken is one of COMMIT_CHECKS' (looked up only when a rule would refuse it)."""
    names = {site.split(":")[1] for site in COMMIT_CHECKS}
    f = sys._getframe(1)
    while f is not None:
        if f.f_code.co_name in names and f.f_code.co_filename.replace("\\", "/").endswith("/app/security.py"):
            return True
        f = f.f_back
    return False


class LockOrderViolation(AssertionError):
    """A transaction took a lock the registry orders before one it already held, or a lock no class names."""


class LockOrderTracker:
    """The lock classes each SQLAlchemy session holds in its current transaction, checked against the registry as
    each is taken (track_lock_order). `observed` maps (held, then taken) to the first acquisition that showed it;
    `counts` how many times each class was taken."""

    def __init__(self, *, strict: bool = True) -> None:
        self.strict = strict
        self.violations: list[str] = []
        self.observed: dict[tuple[str, str], str] = {}
        self.counts: dict[str, int] = {}
        self._held: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._inserted: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # owner -> rows it inserted (locked)
        self._mutex = threading.Lock()

    def acquire(self, owner: object, names: str | Iterable[str], how: str = "", key: object = None, *,
                hold: bool = True) -> None:
        """`owner` (a Session) takes locks of the classes `names`. `key` names the very lock (an advisory key; None for
        rows, which the tracker knows by table only). Taking a lock the transaction already holds checks nothing: the
        same advisory key again, or any row of a table it already holds. Another key of a held advisory class is
        checked like a new lock. Several classes at once (one flush) are each checked against what was held before,
        not against each other: their order inside one statement is the database's. hold=False checks the attempt
        only (a SELECT ... FOR UPDATE may wait, then match no row and hold nothing): ``hold`` records it once it did."""
        names = [names] if isinstance(names, str) else list(names)
        with self._mutex:
            state = self._held.setdefault(owner, {"classes": [], "locks": set()})
            before, found = list(state["classes"]), []
            for name in names:
                self.counts[name] = self.counts.get(name, 0) + 1
                if (name, key) not in state["locks"]:
                    problem = order_violation(before, name)
                    if problem and not _in_commit_check():
                        found.append(f"{problem} [{how}]" if how else problem)
                    for h in before:
                        if h != name:
                            self.observed.setdefault((h, name), how)
            if hold:
                self._hold(state, names, key)
            self.violations.extend(found)
        if found and self.strict:
            raise LockOrderViolation(found[0])

    def hold(self, owner: object, names: Iterable[str], key: object = None) -> None:
        """`owner` now holds the locks an earlier acquire(hold=False) asked for."""
        with self._mutex:
            self._hold(self._held.setdefault(owner, {"classes": [], "locks": set()}), list(names), key)

    @staticmethod
    def _hold(state: dict, names: list[str], key: object) -> None:
        for name in names:
            state["locks"].add((name, key))
            if name not in state["classes"]:
                state["classes"].append(name)

    def held(self, owner: object) -> tuple[str, ...]:
        """The classes `owner` holds in its current transaction, in the order it first took each."""
        with self._mutex:
            state = self._held.get(owner)
            return tuple(state["classes"]) if state else ()

    def inserting(self, owner: object, rows: Iterable[object]) -> None:
        """`owner` inserts these rows: its transaction holds their locks from the insert on, so writing them again later
        takes nothing new."""
        with self._mutex:
            self._inserted.setdefault(owner, weakref.WeakSet()).update(rows)

    def inserted(self, owner: object, row: object) -> bool:
        with self._mutex:
            return row in self._inserted.get(owner, ())

    def end(self, owner: object) -> None:
        """The owner's transaction committed or rolled back: it holds nothing now."""
        with self._mutex:
            self._held.pop(owner, None)
            self._inserted.pop(owner, None)

    def inconsistent(self) -> list[tuple[str, str]]:
        """Pairs of classes seen taken in both orders (by different transactions): candidates for a rule or a fix."""
        with self._mutex:
            return sorted((a, b) for a, b in self.observed if a < b and (b, a) in self.observed)


_ADVISORY_SQL = re.compile(r"pg_(?:try_)?advisory_(?:xact_)?lock(?:_shared)?\s*\(\s*(?:(\d+)|:(\w+))\s*\)", re.I)
_ROW_SQL = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b|\bLOCK\s+TABLE\b", re.I)


@contextmanager
def track_lock_order(*, strict: bool = True) -> Iterator[LockOrderTracker]:
    """Tests only: check every lock taken through a SQLAlchemy Session against the registry until the block ends.

    Observed, on SQLite and PostgreSQL alike: namespace locks (xact_lock, xact_lock_within, even on SQLite, where they
    take nothing); raw pg_advisory_*lock statements with a literal or bound key; SELECT ... FOR UPDATE / FOR SHARE
    (with_for_update, Session.get(with_for_update=...)) on every table it selects from; UPDATE and DELETE statements on
    a registered table; and rows of a registered table that a flush updates or deletes. Not observed: statements run on
    a Connection rather than a Session (app/migrate.py), locks the database takes for its own checks (foreign keys,
    unique indexes), rows a flush inserts, and raw SQL that writes rows. Row locks are known by table, not by row: a
    rule between two classes is checked even when the rows belong to different people. A SELECT ... FOR UPDATE / FOR
    SHARE is checked when it runs (it may wait) and counts as held once it returned a row (PostgreSQL counts them;
    SQLite does not, so there it counts as held). The commit checks (COMMIT_CHECKS) are recorded, never refused. Lock
    modes (shared or exclusive) are recorded, not compared: the rules order classes, whatever the mode. A transaction
    is a Session's outermost transaction: what it holds is forgotten when that commits or rolls back (rolling back to a
    savepoint forgets nothing).

    strict (default): raise LockOrderViolation at the acquisition that breaks the order (a statement is refused before
    it runs; a namespace lock before it is taken), and, on leaving the block normally, for any violation an exception
    handler swallowed meanwhile. strict=False records violations without raising."""
    global _observer
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.sql import util as sql_util
    from sqlalchemy.sql.elements import TextClause

    if _observer is not None:
        raise RuntimeError("lock order is already being tracked")
    tracker = LockOrderTracker(strict=strict)
    by_key = {c.key: c.name for c in LOCK_CLASSES if c.kind == ADVISORY_INT}
    rows = {c.name for c in LOCK_CLASSES if c.kind == ROW}
    pending = threading.local()  # the row-locking SELECT this thread is running: held once it returned a row

    def on_execute(state) -> None:
        stmt, session = state.statement, state.session
        pending.lock = None
        if state.is_select:
            fu = getattr(stmt, "_for_update_arg", None)
            if fu is not None:
                targets = [getattr(el, "table", el) for el in fu.of] if fu.of else stmt.get_final_froms()
                names = sorted({t.name for f in targets for t in sql_util.find_tables(f)})
                tracker.acquire(session, names, "FOR SHARE" if fu.read else "FOR UPDATE", hold=False)
                pending.lock = (session, names)
        elif state.is_update or state.is_delete:
            table = getattr(stmt.table, "name", None)
            if table in rows:
                tracker.acquire(session, table, "UPDATE" if state.is_update else "DELETE")
        elif isinstance(stmt, TextClause):
            m = _ADVISORY_SQL.search(stmt.text)
            if m and "hashtextextended" not in stmt.text:  # the namespace helpers report their own
                key = m.group(1)
                if key is None:  # a bound key: SELECT pg_advisory_xact_lock(:k)
                    params = state.parameters
                    params = params[0] if isinstance(params, list) and params else params
                    key = params.get(m.group(2)) if isinstance(params, dict) else None
                name = by_key.get(int(key)) if str(key).isdigit() else None
                tracker.acquire(session, name or f"pg_advisory key {key}", "raw advisory", key=key)
            elif not m and _ROW_SQL.search(stmt.text):
                tracker.acquire(session, f"raw SQL row lock: {stmt.text[:60]}", "raw SQL")

    def on_flush(session, flush_context, instances) -> None:
        def table(o) -> str | None:
            t = getattr(o, "__table__", None)
            return t.name if t is not None and t.name in rows and not tracker.inserted(session, o) else None
        names = {table(o) for o in session.dirty if session.is_modified(o, include_collections=False)}
        names |= {table(o) for o in session.deleted}
        names.discard(None)
        tracker.inserting(session, list(session.new))
        if names:
            tracker.acquire(session, sorted(names), "flush")

    def on_cursor(conn, cursor, statement, parameters, context, executemany) -> None:
        lock, pending.lock = getattr(pending, "lock", None), None
        if lock is not None and cursor.rowcount != 0:  # PostgreSQL counts the rows; SQLite answers -1 (held, then)
            tracker.hold(*lock)

    def on_end(session, transaction) -> None:
        if transaction.parent is None:
            tracker.end(session)

    listeners = (("do_orm_execute", on_execute), ("before_flush", on_flush), ("after_transaction_end", on_end))
    for name, fn in listeners:
        event.listen(Session, name, fn)
    event.listen(Engine, "after_cursor_execute", on_cursor)
    _observer = lambda db, parts, shared: tracker.acquire(  # noqa: E731
        db, str(parts[0]) if parts else "", "shared" if shared else "exclusive", key=advisory_key(*parts))

    def stop() -> None:
        global _observer
        _observer = None
        for name, fn in listeners:
            event.remove(Session, name, fn)
        event.remove(Engine, "after_cursor_execute", on_cursor)

    try:
        yield tracker
    except BaseException:
        stop()
        raise
    stop()
    if strict and tracker.violations:
        raise LockOrderViolation("; ".join(tracker.violations))
