"""The central lock-order registry (T4-08, audit finding F-H06): app/engines/locks.py.

Three parts:

  * the registry itself: every lock class, its stable identifier and the rules that order it, each rule taken from a
    comment or the code (no new policy), ranks derived from the rules;
  * a static scan of app/ (Python AST, not text matching): every lock acquisition site names a registered class, every
    registered class still has the sites the registry lists, and no raw advisory or row lock bypasses it;
  * the runtime check (``track_lock_order``, tests only): out-of-order acquisition fails, with both classes, their ranks
    and the rule; legitimate sequences of the application's own code pass. Row locks are observed for real (FOR UPDATE /
    FOR SHARE statements, UPDATE statements and flushed writes), by table.

Runs on SQLite and PostgreSQL 17; the checks that need PostgreSQL's own advisory locks are PostgreSQL-only.
"""
from __future__ import annotations

import ast
import re
import secrets
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import select, text

from conftest import H, add_principal

APP = Path(__file__).resolve().parents[1] / "app"
TAG = secrets.token_hex(3)


@pytest.fixture
def pg(client):
    from app.db import IS_POSTGRES
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL-only")  # the reason must be exactly this (CI backend-unit gate)
    return True


# ------------------------------------------------------------------------------------------------ static scan
_ADVISORY_SQL = re.compile(r"pg_(try_)?advisory_(xact_)?lock(_shared)?\s*\(\s*(?:(\d+)|:(\w+)|([^)]*?))\s*\)", re.I)
_ROW_SQL = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b|\bLOCK\s+TABLE\b", re.I)
_HELPERS = ("xact_lock", "xact_lock_within")


@dataclass(frozen=True)
class Site:
    where: str            # "module:function" under app/
    line: int
    classes: tuple[str, ...]
    problem: str | None = None


def _models() -> dict[str, str]:
    """Mapped class name -> table name, for every model of the application."""
    from app import models  # noqa: F401  (registers every mapper)
    from app.db import Base
    return {m.class_.__name__: m.local_table.name for m in Base.registry.mappers}


def _sql_of(node: ast.AST) -> str | None:
    """The SQL text of a string or f-string literal (placeholders as {}), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def _call_name(f: ast.AST) -> str | None:
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None


def scan_source(src: str, module: str, models: dict[str, str] | None = None) -> list[Site]:
    """Every lock acquisition site in one module's source: namespace lock helpers (followed through import aliases),
    raw advisory SQL, raw row-lock SQL and with_for_update (method or keyword). Unrelated SQL, docstrings, comments and
    log text are not sites."""
    from app.engines.locks import ADVISORY, ADVISORY_INT, DYNAMIC_ROW_SITES, LOCK_CLASSES, LOCKS, ROW
    models = _models() if models is None else models
    tree = ast.parse(src)
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    helpers = set(_HELPERS)
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] == "locks":
            helpers |= {a.asname for a in n.names if a.name in _HELPERS and a.asname}
    consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
              and isinstance(n.value.value, int) for t in n.targets if isinstance(t, ast.Name)}
    by_key = {c.key: c.name for c in LOCK_CLASSES if c.kind == ADVISORY_INT}

    def function(n: ast.AST) -> ast.AST | None:
        while n in parents:
            n = parents[n]
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return n
        return None

    def entity(a: ast.AST) -> str | None:
        if isinstance(a, ast.Name):
            return a.id
        if isinstance(a, ast.Attribute) and isinstance(a.value, ast.Name):
            return a.value.id
        return None

    def chain(node: ast.AST, assigns: dict, seen: tuple = ()) -> list[str | None]:
        """The models a select(...) / query(...) chain names (join targets included); None for one it cannot name."""
        out: list[str | None] = []
        while True:
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr not in ("select",
                                                                                                             "query"):
                if node.func.attr in ("join", "outerjoin", "select_from") and node.args:
                    out.append(entity(node.args[0]))
                node = node.func.value
            elif isinstance(node, ast.Call) and _call_name(node.func) in ("select", "query"):
                return out + [entity(a) for a in node.args]
            elif isinstance(node, ast.Name) and node.id in assigns:
                if node.id in seen:
                    return out
                for v in assigns[node.id]:
                    out += chain(v, assigns, seen + (node.id,))
                return out
            else:
                return out + [None]

    def row_classes(where: str, names: list[str | None]) -> tuple[tuple[str, ...], str | None]:
        if not names or any(m is None or m not in models for m in names):
            if where in DYNAMIC_ROW_SITES:
                return DYNAMIC_ROW_SITES[where], None
            return (), "row lock target cannot be resolved (register the site in DYNAMIC_ROW_SITES)"
        tables = tuple(sorted({models[m] for m in names}))
        bad = [t for t in tables if t not in LOCKS or LOCKS[t].kind != ROW]
        return tables, (f"row lock on unregistered table {', '.join(bad)}" if bad else None)

    sites: list[Site] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        fn = function(n)
        where = f"{module}:{fn.name if fn else '<module>'}"
        assigns: dict[str, list[ast.AST]] = {}
        for s in ast.walk(fn) if fn else ():
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    if isinstance(t, ast.Name):
                        assigns.setdefault(t.id, []).append(s.value)
        name = _call_name(n.func)
        if (isinstance(n.func, ast.Name) and name in helpers) or (isinstance(n.func, ast.Attribute) and name in _HELPERS):
            a = n.args[1] if len(n.args) > 1 else None
            if not (isinstance(a, ast.Constant) and isinstance(a.value, str)):
                sites.append(Site(where, n.lineno, (), "advisory lock class is not a string literal"))
            elif a.value not in LOCKS or LOCKS[a.value].kind != ADVISORY:
                sites.append(Site(where, n.lineno, (a.value,), f"unregistered advisory lock class {a.value!r}"))
            else:
                sites.append(Site(where, n.lineno, (a.value,)))
        elif name in ("text", "exec_driver_sql") and n.args and (sql := _sql_of(n.args[0])) is not None:
            m = _ADVISORY_SQL.search(sql)
            if m:
                if "hashtextextended" in sql:
                    if module != "engines/locks.py":  # the helpers' own statements are the registry's
                        sites.append(Site(where, n.lineno, (), "namespace advisory lock taken around xact_lock"))
                    continue
                if not m.group(2):
                    sites.append(Site(where, n.lineno, (), "session-level advisory lock (outlives the transaction)"))
                    continue
                key = int(m.group(4)) if m.group(4) else None
                if m.group(5):  # a bound key: the dict argument of the enclosing execute(...)
                    call = parents.get(n)
                    bound = next((v for d in (call.args[1:] if isinstance(call, ast.Call) else [])
                                  if isinstance(d, ast.Dict) for k, v in zip(d.keys, d.values)
                                  if isinstance(k, ast.Constant) and k.value == m.group(5)), None)
                    key = (bound.value if isinstance(bound, ast.Constant) else
                           consts.get(bound.id) if isinstance(bound, ast.Name) else None)
                if key is None or key not in by_key:
                    sites.append(Site(where, n.lineno, (), f"unregistered advisory lock key {key}"))
                else:
                    sites.append(Site(where, n.lineno, (by_key[key],)))
            elif _ROW_SQL.search(sql):
                sites.append(Site(where, n.lineno, (), "row lock in raw SQL"))
        elif name == "with_for_update" and isinstance(n.func, ast.Attribute):
            of = next((k.value for k in n.keywords if k.arg == "of"), None)
            names = [entity(e) for e in (of.elts if isinstance(of, (ast.List, ast.Tuple)) else [of])] if of else \
                chain(n.func.value, assigns)
            tables, problem = row_classes(where, names)
            sites.append(Site(where, n.lineno, tables, problem))
        for k in n.keywords:
            if k.arg == "with_for_update" and not (isinstance(k.value, ast.Constant) and k.value.value is None):
                target = [entity(n.args[0])] if name == "get" and n.args else [None]
                tables, problem = row_classes(where, target)
                sites.append(Site(where, n.lineno, tables, problem))
    return sorted(sites, key=lambda s: s.line)


def scan_app() -> list[Site]:
    models = _models()
    return [s for path in sorted(APP.rglob("*.py"))
            for s in scan_source(path.read_text(encoding="utf-8"), path.relative_to(APP).as_posix(), models)]


def _problems(src: str, module: str = "routers/example.py") -> list[str]:
    return [f"{s.where}: {s.problem}" for s in scan_source(textwrap.dedent(src), module) if s.problem]


def _classes(src: str, module: str = "routers/example.py") -> list[tuple[str, ...]]:
    return [s.classes for s in scan_source(textwrap.dedent(src), module) if not s.problem]


# ------------------------------------------------------------------------------------------------ registry
# The identifiers a deployed process locks on. Changing one changes which processes serialise with which: a rolling
# deploy would run old and new code holding "the same" lock under two keys. Add to this list; never edit it in place.
STABLE = {
    ("platform-retry", "advisory", None), ("idempotency", "advisory", None), ("organisation-admins", "advisory", None),
    ("platform-accounts", "advisory", None), ("account-email", "advisory", None),
    ("webauthn-enrolment", "advisory", None), ("rule-scope", "advisory", None), ("obligation", "advisory", None),
    ("satisfaction-expression", "advisory", None), ("control-issue", "advisory", None),
    ("source-snapshot", "advisory", None), ("content.verify", "advisory", None), ("evidence-key", "advisory", None),
    ("migration", "advisory-int", 724501), ("account-bootstrap", "advisory-int", 724502),
    *((t, "row", None) for t in (
        "platform_record_sequence", "org_tenant", "org_actor", "auth_credential", "auth_webauthn_challenge",
        "auth_webauthn_credential", "auth_enrolment_code", "auth_session", "iam_role_assignment",
        "evidence_tenant_ledger_head", "auth_registration", "auth_token", "auth_federation_flow",
        "auth_recovery_request", "org_admin_appointment", "assurance_issue", "catalog_source_record",
        "catalog_regulatory_instrument", "catalog_requirement_version", "catalog_provision",
        "catalog_obligation_definition", "catalog_rule_draft", "integration_connector_definition",
        "integration_extraction_contract_version", "integration_mapping_contract_version",
        "assurance_exception_revision", "evidence_conflict", "assurance_obligation_occurrence", "platform_outbox_event",
        "ai_authority_grant",
        "org_invitation")),
}


def test_registered_lock_identifiers_are_stable():
    from app.engines import locks
    assert {(c.name, c.kind, c.key) for c in locks.LOCK_CLASSES} == STABLE
    assert locks.ADVISORY_NAMESPACE == "zoiko-assure:regulatory-core"
    assert locks.advisory_key("obligation", "t", "s", "o") == "zoiko-assure:regulatory-core|obligation|t|s|o"
    assert locks.advisory_key("idempotency", "t", 7, None) == "zoiko-assure:regulatory-core|idempotency|t|7|None"
    from app.migrate import MIGRATION_LOCK
    assert MIGRATION_LOCK == locks.LOCKS["migration"].key  # app/migrate.py keeps its own constant


def test_every_class_is_registered_once_with_a_valid_rank():
    from app.engines import locks
    names = [c.name for c in locks.LOCK_CLASSES]
    assert len(names) == len(set(names))
    assert {c.kind for c in locks.LOCK_CLASSES} == {locks.ADVISORY, locks.ADVISORY_INT, locks.ROW}
    for c in locks.LOCK_CLASSES:
        assert c.purpose and c.sites, c.name
        assert (c.key is not None) == (c.kind == locks.ADVISORY_INT), c.name
        assert (c.model is not None) == (c.kind == locks.ROW), c.name
    ranks = locks.ranks()
    assert set(ranks) == set(names) and all(isinstance(r, int) and r >= 1 for r in ranks.values())
    rules = [(a, b) for a, b, _ in locks.ORDER]
    assert len(rules) == len(set(rules)), "a rule is stated twice"
    for a, b, why in locks.ORDER:
        assert a in locks.LOCKS and b in locks.LOCKS and a != b and why.strip(), (a, b)
        assert ranks[a] < ranks[b], f"{a} -> {b} must raise the rank"


def test_the_rules_have_no_cycle_and_equal_ranks_are_never_ordered():
    from app.engines import locks
    ranks = locks.ranks()  # refuses a cycle
    for a in locks.LOCKS:
        for b in locks.LOCKS:
            if a != b and ranks[a] == ranks[b]:
                assert locks.ordered_before(a, b) is None, (a, b)
            if locks.ordered_before(a, b):
                assert locks.ordered_before(b, a) is None and ranks[a] < ranks[b], (a, b)


def test_a_cycle_in_the_rules_is_refused(monkeypatch):
    from app.engines import locks
    monkeypatch.setattr(locks, "ORDER", locks.ORDER + (("platform_record_sequence", "obligation", "test"),))
    locks._chains.cache_clear()
    locks.ranks.cache_clear()
    try:
        with pytest.raises(ValueError, match="lock order cycle"):
            locks.ranks()
    finally:
        monkeypatch.undo()
        locks._chains.cache_clear()
        locks.ranks.cache_clear()
    assert locks.ordered_before("obligation", "platform_record_sequence")


def test_the_documented_orders_are_registered():
    """Each chain a comment states, end to end (rule sources are in app/engines/locks.py ORDER)."""
    from app.engines.locks import ordered_before
    documented = [
        # app/platform.py lock_record_seq (P0, 15 December 2026)
        ("organisation-admins", "org_actor", "platform_record_sequence", "auth_session", "iam_role_assignment"),
        ("auth_credential", "platform_record_sequence"), ("org_tenant", "platform_record_sequence"),
        ("auth_enrolment_code", "platform_record_sequence"),
        # app/engines/applicability.py lock_decisions
        ("rule-scope", "obligation", "platform_record_sequence"),
        # app/key_provisioning.py provision
        ("evidence-key", "platform_record_sequence"),
        # app/engines/catalog.py lock_release_content, verify, revise_provision, lock_source
        ("catalog_rule_draft", "catalog_obligation_definition", "catalog_requirement_version", "catalog_provision",
         "rule-scope"),
        ("catalog_source_record", "catalog_regulatory_instrument", "platform_record_sequence"),
        ("source-snapshot", "catalog_regulatory_instrument"),
        # app/registration.py _locked_registration (P0, 15 December 2026)
        ("account-email", "auth_registration", "auth_token", "platform_record_sequence"),
        # app/engines/evidence.py append_ledger_event (P0, 16 December 2026)
        ("platform_record_sequence", "evidence_tenant_ledger_head"),
        # app/engines/governance.py lock_issue_raising
        ("control-issue", "assurance_issue"), ("control-issue", "platform_record_sequence"),
        # app/enrolment.py issue_code
        ("webauthn-enrolment", "auth_enrolment_code"),
        # engines/platform_retry.py begin, engines/idempotency.py replay: before the write
        ("platform-retry", "organisation-admins"), ("idempotency", "obligation"), ("idempotency", "control-issue"),
    ]
    for chain in documented:
        for a, b in zip(chain, chain[1:]):
            assert ordered_before(a, b), f"{a} -> {b}"
    # Step 1 of the P0 order is one step: the person, credential, organisation and security-key rows are not ordered
    # against each other (the code takes them in several orders), nor against the admin lock's step-up guard rows.
    step_1 = ("org_actor", "auth_credential", "org_tenant", "auth_webauthn_challenge", "auth_webauthn_credential",
              "auth_enrolment_code")
    for a in step_1:
        for b in step_1:
            assert a == b or ordered_before(a, b) is None, (a, b)
    for guard in ("auth_webauthn_challenge", "auth_webauthn_credential"):
        assert ordered_before("organisation-admins", guard) is None
        assert ordered_before("platform-retry", guard) is None and ordered_before("idempotency", guard) is None


def test_row_classes_are_their_models_tables():
    models = _models()
    from app.engines.locks import LOCK_CLASSES, ROW
    for c in LOCK_CLASSES:
        if c.kind == ROW:
            assert models.get(c.model) == c.name, c.name


# ------------------------------------------------------------------------------------------------ static validation
def test_every_lock_site_in_app_is_registered_and_every_registered_site_exists():
    from app.engines.locks import LOCK_CLASSES
    sites = scan_app()
    assert len(sites) >= 80  # the inventory of 17 December 2026: a scan that finds almost nothing is itself broken
    assert [f"{s.where}:{s.line}: {s.problem}" for s in sites if s.problem] == []
    found: dict[str, set[str]] = {}
    for s in sites:
        for c in s.classes:
            found.setdefault(c, set()).add(s.where)
    registered = {c.name: set(c.sites) for c in LOCK_CLASSES}
    missing = {c: sorted(found.get(c, set()) - registered.get(c, set())) for c in found}
    stale = {c: sorted(registered[c] - found.get(c, set())) for c in registered}
    assert {c: s for c, s in missing.items() if s} == {}, "lock sites the registry does not list (add them to " \
                                                         "LOCK_CLASSES, and their order to ORDER)"
    assert {c: s for c, s in stale.items() if s} == {}, "registered sites that no longer take the lock"


def test_the_raw_integer_locks_are_found_with_their_registered_keys():
    sites = {s.where: s.classes for s in scan_app() if s.classes in (("migration",), ("account-bootstrap",))}
    assert sites == {"accounts.py:bootstrap_accounts": ("account-bootstrap",), "migrate.py:upgrade": ("migration",),
                     "migrate.py:downgrade": ("migration",)}


def test_unregistered_or_unreadable_advisory_classes_are_flagged():
    assert _problems("""
        def f(db, name):
            xact_lock(db, "no-such-class", "t")
            xact_lock(db, name)
            xact_lock_within(db, "account-bootstrap", seconds=1)
    """) == ["routers/example.py:f: unregistered advisory lock class 'no-such-class'",
             "routers/example.py:f: advisory lock class is not a string literal",
             "routers/example.py:f: unregistered advisory lock class 'account-bootstrap'"]


def test_helpers_are_followed_through_aliases_and_modules():
    src = """
        from app.engines.locks import xact_lock as grab
        from app.engines import locks
        def f(db):
            grab(db, "obligation", "t", "s", "o")
            locks.xact_lock(db, "rule-scope", "o", shared=True)
            grab(db, "bogus")
    """
    assert _classes(src) == [("obligation",), ("rule-scope",)]
    assert _problems(src) == ["routers/example.py:f: unregistered advisory lock class 'bogus'"]


def test_raw_advisory_sql_outside_the_registry_is_flagged():
    assert _problems("""
        K = 724599
        def f(db, conn):
            db.execute(text("SELECT pg_advisory_xact_lock(999)"))
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": K})
            db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": "x"})
            db.execute(text("SELECT pg_advisory_lock(724502)"))
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": compute()})
    """) == ["routers/example.py:f: unregistered advisory lock key 999",
             "routers/example.py:f: unregistered advisory lock key 724599",
             "routers/example.py:f: namespace advisory lock taken around xact_lock",
             "routers/example.py:f: session-level advisory lock (outlives the transaction)",
             "routers/example.py:f: unregistered advisory lock key None"]


def test_registered_raw_keys_are_accepted_however_written():
    assert _classes('''
        MIGRATION = 724501
        def f(db, conn):
            db.execute(text("""SELECT  pg_advisory_xact_lock( 724502 )"""))
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                         {"k": MIGRATION})
            db.execute(sqlalchemy.text("select PG_ADVISORY_XACT_LOCK(724501)"))
    ''') == [("account-bootstrap",), ("migration",), ("migration",)]


def test_row_lock_targets_are_resolved_through_chains_and_variables():
    assert _classes("""
        def f(db, pid, odef):
            db.get(Actor, pid, with_for_update=True)
            db.get(Tenant, pid, with_for_update={"read": True} if odef else None)
            q = select(Provision).where(Provision.provision_id == pid)
            q = q.order_by(Provision.provision_id)
            db.execute(q.with_for_update()).scalars()
            db.execute(
                select(RecordSequence.cell_id)
                .where(RecordSequence.cell_id == pid)
                .with_for_update()
            )
            db.execute(select(AuthToken).join(AuthRegistration, AuthRegistration.registration_id == pid)
                       .with_for_update(read=True))
            db.query(Issue).filter(Issue.issue_id == pid).with_for_update().first()
    """) == [("org_actor",), ("org_tenant",), ("catalog_provision",), ("platform_record_sequence",),
             ("auth_registration", "auth_token"), ("assurance_issue",)]


def test_row_locks_on_unregistered_or_unknown_tables_are_flagged():
    assert _problems("""
        def f(db, model, obj, x):
            db.execute(select(AuditEvent).where(AuditEvent.event_id == x).with_for_update())
            db.execute(select(model).with_for_update())
            db.refresh(obj, with_for_update=True)
    """) == ["routers/example.py:f: row lock on unregistered table platform_audit_event",
             "routers/example.py:f: row lock target cannot be resolved (register the site in DYNAMIC_ROW_SITES)",
             "routers/example.py:f: row lock target cannot be resolved (register the site in DYNAMIC_ROW_SITES)"]
    # The one registered dynamic site: CONTRACT_KINDS chooses the model at run time.
    assert _classes("""
        def set_contract_certification(ctx, model):
            ctx.db.execute(select(model).with_for_update())
    """, "engines/connectors.py") == [("integration_extraction_contract_version",
                                       "integration_mapping_contract_version")]


def test_raw_sql_row_locks_are_flagged():
    assert _problems("""
        def f(db):
            db.execute(text("SELECT * FROM catalog_provision WHERE provision_id = :p FOR UPDATE"), {"p": 1})
            db.execute(text("select 1 from org_actor for share"))
            db.execute(text("LOCK TABLE org_actor IN EXCLUSIVE MODE"))
    """) == ["routers/example.py:f: row lock in raw SQL"] * 3


def test_unrelated_code_is_not_a_lock_site():
    assert scan_source(textwrap.dedent('''
        """Takes the row FOR UPDATE; pg_advisory_xact_lock(1) is described here only."""
        log = "pg_advisory_xact_lock(42) FOR UPDATE"
        def f(db, x):
            # SELECT ... FOR UPDATE in a comment
            db.execute(text("SELECT 1"))
            db.execute(text("UPDATE org_actor SET display_name = :n"), {"n": "updated for share"})
            db.get(Actor, x, with_for_update=None)
            db.execute(select(Actor).where(Actor.actor_id == x))
            print("taken FOR UPDATE", log)
    '''), "routers/example.py") == []


# ------------------------------------------------------------------------------------------------ runtime (unit)
class _Txn:
    """A stand-in transaction owner for the tracker."""


def test_the_documented_order_passes():
    from app.engines.locks import LockOrderTracker
    t, txn = LockOrderTracker(), _Txn()
    for name in ("platform-retry", "organisation-admins", "org_actor", "auth_credential", "org_tenant",
                 "platform_record_sequence", "auth_session", "iam_role_assignment"):
        t.acquire(txn, name)
    assert t.violations == [] and t.held(txn)[-1] == "iam_role_assignment"


def test_a_reversed_order_fails_naming_both_classes_their_ranks_and_the_rule():
    from app.engines.locks import LockOrderTracker, LockOrderViolation, ranks
    t, txn = LockOrderTracker(), _Txn()
    t.acquire(txn, "platform_record_sequence", "UPDATE")
    with pytest.raises(LockOrderViolation) as e:
        t.acquire(txn, "obligation", "exclusive", key="zoiko-assure:regulatory-core|obligation|t|s|o")
    r = ranks()
    assert str(e.value) == (
        f"lock order: 'obligation' (rank {r['obligation']}) taken while 'platform_record_sequence' "
        f"(rank {r['platform_record_sequence']}) is held; the registry takes 'obligation' first (obligation -> "
        "platform_record_sequence: app/engines/applicability.py lock_decisions: rule scope, then decision scopes, then "
        "the record sequence) [exclusive]")
    assert r["obligation"] < r["platform_record_sequence"]


def test_an_inversion_through_other_rules_fails():
    from app.engines.locks import LockOrderTracker, LockOrderViolation
    t, txn = LockOrderTracker(), _Txn()
    t.acquire(txn, "iam_role_assignment")
    with pytest.raises(LockOrderViolation, match="org_actor -> platform_record_sequence: .*platform_record_sequence -> "
                                                 "auth_session: .*auth_session -> iam_role_assignment"):
        t.acquire(txn, "org_actor")


def test_equal_ranks_and_unordered_classes_pass_in_either_order():
    from app.engines.locks import LockOrderTracker, ordered_before, ranks
    r = ranks()
    # Migration 0024: the invitation row is locked before the account and organisation rows (app/invitations.py
    # accept_invitation), which lifts both a rank above the credential; no rule orders the three against each other.
    assert r["org_actor"] == r["org_tenant"]
    tier = ("org_actor", "auth_credential", "org_tenant")
    assert all(ordered_before(a, b) is None for a in tier for b in tier if a != b)
    unrelated = ("org_tenant", "catalog_provision")  # different ranks, no rule between them
    assert r[unrelated[0]] < r[unrelated[1]] and ordered_before(*unrelated) is None
    assert ordered_before(*reversed(unrelated)) is None
    for seq in (("org_actor", "auth_credential", "org_tenant"), ("org_tenant", "auth_credential", "org_actor"),
                unrelated, tuple(reversed(unrelated))):
        t, txn = LockOrderTracker(), _Txn()
        for name in seq:
            t.acquire(txn, name)
        assert t.violations == [], seq


def test_taking_a_held_lock_again_passes_but_another_key_of_its_class_is_checked():
    from app.engines.locks import LockOrderTracker, LockOrderViolation, advisory_key
    t, txn = LockOrderTracker(), _Txn()
    k1 = advisory_key("obligation", "t", "s1", "o")
    t.acquire(txn, "rule-scope", key=advisory_key("rule-scope", "o"))
    t.acquire(txn, "obligation", key=k1)
    t.acquire(txn, "platform_record_sequence", "FOR UPDATE")
    t.acquire(txn, "auth_session", "FOR UPDATE")
    t.acquire(txn, "platform_record_sequence", "UPDATE")  # the same row again: next_record_seq after lock_record_seq
    t.acquire(txn, "obligation", key=k1)                   # the same advisory lock again: re-entrant
    assert t.violations == []
    with pytest.raises(LockOrderViolation, match="'obligation' .* taken while 'platform_record_sequence'"):
        t.acquire(txn, "obligation", key=advisory_key("obligation", "t", "s2", "o"))  # another subject's scope


def test_an_unregistered_lock_fails():
    from app.engines.locks import LockOrderTracker, LockOrderViolation, order_violation
    assert order_violation([], "org_audit_log") == "lock 'org_audit_log' is not registered " \
                                                   "(app/engines/locks.py LOCK_CLASSES)"
    with pytest.raises(LockOrderViolation, match="not registered"):
        LockOrderTracker().acquire(_Txn(), "pg_advisory key 999")


def test_tracking_state_is_per_transaction():
    from app.engines.locks import LockOrderTracker
    t, a, b = LockOrderTracker(), _Txn(), _Txn()
    t.acquire(a, "platform_record_sequence")
    t.acquire(b, "obligation")                       # another transaction holds nothing of a's
    assert t.held(a) == ("platform_record_sequence",) and t.held(b) == ("obligation",)
    t.end(a)                                         # a committed
    t.acquire(a, "obligation")                       # a new transaction of the same session starts empty
    assert t.violations == [] and t.held(a) == ("obligation",)


def test_the_commit_checks_are_recorded_but_never_refused():
    """app/security.py's commit checks take the caller's own session and roles last, after whatever the transaction
    locked (an admin removal: the other person's role assignments), as that module documents. Anywhere else, the same
    acquisition is refused."""
    from app.engines.locks import COMMIT_CHECKS, LockOrderTracker, LockOrderViolation
    assert COMMIT_CHECKS == ("security.py:_revalidate_session", "security.py:_revalidate_authority")
    space: dict = {}
    exec(compile("def _revalidate_session(tracker, txn):\n    tracker.acquire(txn, 'auth_session', 'FOR SHARE')\n",
                 str(APP / "security.py"), "exec"), space)
    t, txn = LockOrderTracker(), _Txn()
    t.acquire(txn, "platform_record_sequence")
    t.acquire(txn, "iam_role_assignment", "FOR UPDATE")
    space["_revalidate_session"](t, txn)
    assert t.violations == [] and t.held(txn)[-1] == "auth_session"
    other = _Txn()
    t.acquire(other, "iam_role_assignment", "FOR UPDATE")
    with pytest.raises(LockOrderViolation, match="'auth_session' .* taken while 'iam_role_assignment'"):
        t.acquire(other, "auth_session", "FOR SHARE")  # the same acquisition outside the commit checks


def test_a_row_lock_that_matched_nothing_holds_nothing(client):
    """PostgreSQL reports how many rows a SELECT ... FOR UPDATE returned: none, and nothing is held afterwards (the
    attempt was still checked). SQLite reports no count, so there the attempt counts as held."""
    from app.db import IS_POSTGRES, AdminSession
    from app.engines.locks import track_lock_order
    from app.models import Actor
    with AdminSession() as db:
        with track_lock_order() as tracker:
            assert db.get(Actor, f"t408-nobody-{TAG}", with_for_update=True) is None
            assert tracker.held(db) == (() if IS_POSTGRES else ("org_actor",))
            assert tracker.counts == {"org_actor": 1}
            db.rollback()


def test_non_strict_tracking_records_and_reports_both_orders():
    from app.engines.locks import LockOrderTracker
    t, a, b = LockOrderTracker(strict=False), _Txn(), _Txn()
    t.acquire(a, "auth_credential")
    t.acquire(a, "org_tenant")
    t.acquire(b, "org_tenant")
    t.acquire(b, "auth_credential")
    t.acquire(b, "obligation")                       # after nothing it must follow: fine
    t.acquire(a, "platform_record_sequence")
    t.acquire(a, "obligation")                       # recorded, not raised
    assert len(t.violations) == 1 and "'obligation'" in t.violations[0]
    assert t.inconsistent() == [("auth_credential", "org_tenant")]  # unordered by the registry, seen both ways


# ------------------------------------------------------------------------------------------------ runtime (database)
def test_xact_lock_sends_the_same_statement_and_key(monkeypatch):
    """The helpers' SQL and key text are unchanged (the hook adds nothing when no test tracks lock order)."""
    from app.engines import locks
    sent = []

    class Recorder:
        def execute(self, stmt, params=None):
            sent.append((stmt.text, params))
            return type("R", (), {"scalar": lambda self: True})()

    assert locks._observer is None
    monkeypatch.setattr(locks, "IS_POSTGRES", True)
    locks.xact_lock(Recorder(), "obligation", "t", "s", "o")
    locks.xact_lock(Recorder(), "rule-scope", "o", shared=True)
    assert locks.xact_lock_within(Recorder(), "platform-retry", "op", "p", "k", seconds=1) is True
    assert sent == [
        ("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))",
         {"k": "zoiko-assure:regulatory-core|obligation|t|s|o"}),
        ("SELECT pg_advisory_xact_lock_shared(hashtextextended(:k, 0))", {"k": "zoiko-assure:regulatory-core|rule-scope|o"}),
        ("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))",
         {"k": "zoiko-assure:regulatory-core|platform-retry|op|p|k"}),
    ]
    monkeypatch.setattr(locks, "IS_POSTGRES", False)
    sent.clear()
    locks.xact_lock(Recorder(), "obligation", "t")
    assert sent == [] and locks.xact_lock_within(Recorder(), "platform-retry", seconds=1) is True and sent == []


def test_the_effective_postgres_lock_key_is_unchanged(pg):
    """What PostgreSQL holds is hashtextextended(<namespace>|<parts>, 0), the bigint split as pg_locks shows it."""
    from app.db import AdminSession
    from app.engines.locks import advisory_key, xact_lock, xact_lock_within
    with AdminSession() as db:
        xact_lock(db, "organisation-admins", f"t408-{TAG}")
        assert xact_lock_within(db, "platform-retry", "op", f"t408-{TAG}", "k", seconds=1)
        held = set(db.execute(text("SELECT classid::bigint, objid::bigint FROM pg_locks WHERE locktype = 'advisory' "
                                   "AND pid = pg_backend_pid() AND objsubid = 1")).all())
        for parts in (("organisation-admins", f"t408-{TAG}"), ("platform-retry", "op", f"t408-{TAG}", "k")):
            h = db.execute(text("SELECT hashtextextended(:k, 0)"), {"k": advisory_key(*parts)}).scalar()
            assert ((h >> 32) & 0xFFFFFFFF, h & 0xFFFFFFFF) in held, parts
        db.rollback()
        assert db.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                               "AND pid = pg_backend_pid()")).scalar() == 0


def test_tracking_is_off_outside_the_block_and_cannot_nest(client):
    from app.db import SessionLocal
    from app.engines import locks
    from app.platform import next_record_seq
    assert locks._observer is None
    with locks.track_lock_order() as tracker:
        assert locks._observer is not None
        with pytest.raises(RuntimeError, match="already being tracked"):
            with locks.track_lock_order():
                pass
    assert locks._observer is None
    with SessionLocal() as db:  # out of order, but nobody is tracking: nothing is recorded or raised
        next_record_seq(db)
        locks.xact_lock(db, "obligation", "t408", TAG, "o")
        db.execute(select(text("1"))).all()
        db.rollback()
    assert tracker.violations == [] and tracker.counts == {}


def test_a_real_decision_sequence_passes_and_its_inversion_fails(client):
    """The application's own functions: lock_decisions then the record sequence passes; a decision scope after the
    record sequence fails before it is taken (PostgreSQL: the lock is not held)."""
    from app.db import IS_POSTGRES, SessionLocal
    from app.engines.applicability import lock_decision, lock_decisions
    from app.engines.locks import LockOrderViolation, advisory_key, track_lock_order
    from app.platform import lock_record_seq, next_record_seq
    scope = ("t408", f"subject-{TAG}", f"odef-{TAG}")
    with SessionLocal() as db:
        with track_lock_order() as tracker:
            lock_decisions(db, [scope])
            next_record_seq(db)
            lock_record_seq(db)
            assert tracker.held(db) == ("rule-scope", "obligation", "platform_record_sequence")
            db.rollback()
            assert tracker.held(db) == ()
        assert tracker.counts == {"rule-scope": 1, "obligation": 1, "platform_record_sequence": 2}

    with SessionLocal() as db:
        with pytest.raises(LockOrderViolation) as e:
            with track_lock_order():
                next_record_seq(db)
                lock_decision(db, *scope)
        assert "'obligation'" in str(e.value) and "taken while 'platform_record_sequence'" in str(e.value)
        if IS_POSTGRES:
            h = db.execute(text("SELECT hashtextextended(:k, 0)"), {"k": advisory_key("obligation", *scope)}).scalar()
            assert db.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = "
                                   "pg_backend_pid() AND classid::bigint = :c AND objid::bigint = :o"),
                              {"c": (h >> 32) & 0xFFFFFFFF, "o": h & 0xFFFFFFFF}).scalar() == 0
        db.rollback()


def test_row_locks_are_observed_from_select_get_and_flush(client):
    """FOR UPDATE through Session.get and select().with_for_update(), and a row written by a flush, are each seen
    as taking their table's lock: a person's row after the record sequence fails, by any of the three."""
    from app.db import AdminSession
    from app.engines.locks import LockOrderViolation, track_lock_order
    from app.models import Actor
    from app.platform import lock_record_seq
    with AdminSession() as db:
        actor_id = db.execute(select(Actor.actor_id).order_by(Actor.actor_id)).scalars().first()
        db.rollback()
    for how in ("get", "select", "flush"):
        with AdminSession() as db:
            person = db.get(Actor, actor_id) if how == "flush" else None
            with pytest.raises(LockOrderViolation, match="'org_actor' .* taken while 'platform_record_sequence' .* "
                                                         rf"\[{'flush' if how == 'flush' else 'FOR UPDATE'}\]"):
                with track_lock_order():
                    lock_record_seq(db)
                    if how == "get":
                        db.get(Actor, actor_id, with_for_update=True)
                    elif how == "select":
                        db.execute(select(Actor).where(Actor.actor_id == actor_id).with_for_update()).first()
                    else:
                        person.display_name = person.display_name
                        db.flush()  # an unchanged value is no write: nothing is taken
                        person.display_name = person.display_name + " "
                        db.flush()
            db.rollback()


def test_rows_the_transaction_inserted_are_not_taken_again(client):
    from app.db import AdminSession
    from app.engines.locks import track_lock_order
    from app.models import Tenant
    from app.platform import next_record_seq
    with AdminSession() as db:
        with track_lock_order() as tracker:
            t = Tenant(tenant_id=f"t408-{TAG}-ins", legal_name="T408 inserted", contracting_region="EU")
            db.add(t)
            db.flush()
            next_record_seq(db)
            t.legal_name = "T408 inserted, renamed"  # its own new row: locked since the insert
            db.flush()
            assert tracker.held(db) == ("platform_record_sequence",)
            db.rollback()
        assert tracker.violations == []


def test_raw_advisory_locks_are_observed(pg):
    """The account bootstrap's fixed key 724502 (app/accounts.py, untouched) is seen as its registered class."""
    from app.accounts import bootstrap_accounts
    from app.db import AdminSession
    from app.engines.locks import track_lock_order
    with AdminSession() as db:
        with track_lock_order() as tracker:
            assert bootstrap_accounts(db, env={}) == []  # nothing configured: takes the lock, creates nothing
        assert tracker.counts == {"account-bootstrap": 1} and tracker.violations == []


def test_a_violation_swallowed_inside_the_block_still_fails_it(client):
    from app.db import SessionLocal
    from app.engines.applicability import lock_decision
    from app.engines.locks import LockOrderViolation, track_lock_order
    from app.platform import next_record_seq
    with SessionLocal() as db:
        with pytest.raises(LockOrderViolation, match="'obligation'"):
            with track_lock_order():
                next_record_seq(db)
                try:
                    lock_decision(db, "t408", f"swallowed-{TAG}", "o")
                except LockOrderViolation:
                    pass  # an exception handler in the code under test
        db.rollback()


# ------------------------------------------------------------------------------------------------ legitimate sequences
CCO = f"t408-cco-{TAG}"
EMAIL = f"t408.{TAG}@test.example"


@pytest.fixture
def person(client):
    """A CCO of the demo organisation who signs in with a password."""
    from app.auth import DEMO_PASSWORD, hash_password
    from app.db import AdminSession
    from app.models import AuthCredential
    from app.seed import DEMO_TENANT_ID
    with AdminSession() as db:
        add_principal(db, actor_id=CCO, tenant_id=DEMO_TENANT_ID, actor_type="HUMAN", display_name=CCO, email=EMAIL,
                      roles=["CCO"])
        db.add(AuthCredential(actor_id=CCO, password_hash=hash_password(DEMO_PASSWORD), must_change=False))
        db.commit()
    return DEMO_PASSWORD


def test_existing_application_flows_follow_the_registry(client, person):
    """Real requests, strictly tracked: a password sign-in, a write on that session and sign-out (credential,
    organisation, record sequence, sessions); a persisted evaluation (rule scope, decision scope, record sequence); a
    source registered under an instrument (snapshot lock, instrument, record sequence)."""
    from app.db import AdminSession
    from app.engines.locks import track_lock_order
    from app.models import Instrument
    with AdminSession() as db:
        db.add(Instrument(identifier=f"T408-{TAG}", title="T408 Instrument", jurisdiction="EU", authority="Authority",
                          coverage_mode="ENCODED", regime_owner="T408"))
        db.commit()
    odef = next(o for o in client.get("/api/catalog/obligation-definitions", headers=H("actor-cco")).json()
                if o["key"] == "DORA_ICT_RISK_FRAMEWORK")["obligation_definition_id"]
    with track_lock_order() as tracker:
        r = client.post("/api/auth/login", json={"email": EMAIL, "password": person})
        assert r.status_code == 200, r.text
        bearer = {"Authorization": f"Bearer {r.json()['token']}"}
        r = client.post("/api/applicability/evaluations", headers=bearer,
                        json={"subject_id": "subj-entity-uk", "obligation_definition_id": odef})
        assert r.status_code == 200, r.text
        assert client.post("/api/auth/logout", headers=bearer).status_code == 200
        r = client.post("/api/catalog/sources", headers=H("actor-content-analyst"), json={
            "authority": "Authority", "jurisdiction": "EU", "source_type": "PRIMARY_LEGISLATION", "title": "T408 Act",
            "locator": f"OJ L {TAG}/t408", "instrument_identifier": f"T408-{TAG}", "raw_text": "Firms shall comply."})
        assert r.status_code == 200, r.text
    assert tracker.violations == []
    taken = set(tracker.counts)
    assert {"auth_credential", "org_tenant", "platform_record_sequence", "auth_session", "rule-scope", "obligation",
            "source-snapshot", "catalog_regulatory_instrument"} <= taken, sorted(taken)
