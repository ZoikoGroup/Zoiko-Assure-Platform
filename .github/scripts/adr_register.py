#!/usr/bin/env python3
"""Checks the register of architecture decisions, governance/adr/register.yaml (ZA-ADR-001 §01, §02, §04, §26, §28).

    adr_register.py check             the register is sound: identities, required content, status history, supersession
    adr_register.py release           what the decisions hold against a production release (ADR-REQ-011)
    adr_register.py revision ADR-ID   the revision an acceptance has to name

`check` fails on a register that says something it may not say. `release` also fails while a decision the engines rest on is
not accepted, or while the code and a decision contradict each other. Neither changes anything, and neither can tell whether
an approval that is written down was really given: that is for the reviewer of the change.

Needs PyYAML (backend/requirements.lock.txt). Tested by backend/tests/test_adr_register.py."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REGISTER = ROOT / "governance" / "adr" / "register.yaml"

STATUSES = ("DRAFT", "PROPOSED", "ACCEPTED", "DEFERRED", "REJECTED", "SUPERSEDED", "DEPRECATED", "EMERGENCY_TEMPORARY")
# The statuses that are a decision, or end one: a person's alone (ADR-REQ-006). The other two only put something forward.
DECIDED = frozenset(STATUSES) - {"DRAFT", "PROPOSED"}
# From the meanings of ZA-ADR-001 §01. None: a new entry. A rejected or superseded decision comes back as a new ADR.
TRANSITIONS = {None: {"DRAFT", "PROPOSED", "EMERGENCY_TEMPORARY"}, "DRAFT": {"PROPOSED"},
               "PROPOSED": {"DRAFT", "ACCEPTED", "DEFERRED", "REJECTED"}, "DEFERRED": {"PROPOSED"},
               "ACCEPTED": {"SUPERSEDED", "DEPRECATED"}, "DEPRECATED": {"SUPERSEDED"},
               "EMERGENCY_TEMPORARY": {"SUPERSEDED", "DEPRECATED"}, "REJECTED": set(), "SUPERSEDED": set()}
RISKS = ("T0", "T1", "T2")
ACTORS = ("HUMAN", "AI", "SERVICE")
STATES = ("IMPLEMENTED", "PARTIAL", "CONTRADICTED", "NOT_IMPLEMENTED")

EVERY = {"adr_id", "title", "decision", "risk_class", "owners", "status", "history", "implementation"}
MIGRATED = {"source", "source_status"}  # an entry taken from ZA-ADR-001, whose detail stays in its source (§00)
AUTHORED = {"author", "record", "requirements", "scope", "revisit_triggers", "supersedes"}  # one written here
OPTIONAL = {"source_alias", "consolidation", "reviewers", "superseded_by", "deferral", "emergency", "removal_plan"}
EVENT = {"at", "actor", "actor_type", "authority", "reason", "prior", "new"}
EVENT_MORE = {"evidence", "effective_release", "revision", "approvals"}
# What an accepted decision says. Its status, history, successors and implementation evidence change later; this may not.
FIXED = ("adr_id", "title", "decision", "risk_class", "owners", "reviewers", "author", "source", "consolidation",
         "requirements", "scope", "revisit_triggers", "supersedes")
SECTIONS = ("Context", "Decision drivers", "Options considered", "Decision", "Rationale", "Positive consequences",
            "Negative consequences", "Scope", "Revisit triggers", "Evidence")  # §02, ADR-REQ-004 and ADR-REQ-020
VAGUE = re.compile(r"(?i)^\W*(tbd|todo|n/?a|none|later|review later|as needed|periodically|when necessary)\W*$")
ADR_ID = re.compile(r"([A-Z]{2,4})-ADR-(\d{2,3})")


class RegisterError(Exception):
    """The register cannot be read, so nothing in it can be checked."""


class _Loader(yaml.SafeLoader):
    """YAML keeps the last of two equal keys and says nothing: a second `status:` would win unseen."""


def _mapping(loader: _Loader, node: yaml.MappingNode) -> dict:
    keys = [loader.construct_object(k) for k, _ in node.value]
    twice = sorted({str(k) for k in keys if keys.count(k) > 1})
    if twice:
        raise RegisterError(f"line {node.start_mark.line + 1}: {', '.join(twice)} is given twice")
    return loader.construct_mapping(node, deep=True)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def load(path: Path) -> dict:
    try:
        reg = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506 - a SafeLoader
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise RegisterError(f"{path.name} cannot be read: {e}") from None
    if not isinstance(reg, dict) or reg.get("schema_version") != 1:
        raise RegisterError(f"{path.name} is not a register of schema version 1")
    return reg


# ------------------------------------------------------------------ small parts
def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _texts(v) -> bool:
    return isinstance(v, list) and bool(v) and all(_text(x) for x in v)


def _rows(v) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _day(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def _key(adr_id) -> tuple[str, int] | None:
    """APP-ADR-7, APP-ADR-07 and APP-ADR-007 are one identity."""
    m = ADR_ID.fullmatch(adr_id) if isinstance(adr_id, str) else None
    return (m[1], int(m[2])) if m else None


def _names(source: str) -> set[str]:
    """What a Python file defines: `name` for a function, class or constant, `Class.name` for a member."""
    out: set[str] = set()

    def walk(body, prefix=""):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(prefix + n.name)
                if isinstance(n, ast.ClassDef):
                    walk(n.body, f"{prefix}{n.name}.")
            targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
            out.update(prefix + x.id for t in targets for x in ast.walk(t) if isinstance(x, ast.Name))
    walk(ast.parse(source).body)
    return out


def reference_problem(ref, root: Path) -> str | None:
    """A reference to this repository (repo://path or repo://path.py#name) has to lead to something. Another kind, such as
    a build or a signed document, cannot be followed from here and only has to say where it leads."""
    if not _text(ref):
        return "is empty"
    scheme, sep, rest = ref.partition("://")
    if not sep or not rest:
        return "names no place (repo://..., https://..., doc://...)"
    if scheme != "repo":
        return None
    name, _, symbol = rest.partition("#")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.exists():
        return f"there is no {name}"
    if symbol and (path.suffix != ".py" or symbol not in _names(path.read_text(encoding="utf-8"))):
        return f"{name} defines no {symbol}"
    return None


def record_text(e: dict, folder: Path) -> str | None:
    name = e.get("record")
    if not _text(name) or Path(name).name != name or not (folder / name).is_file():
        return None
    return (folder / name).read_text(encoding="utf-8")  # universal newlines: a checkout may change them


def revision(e: dict, folder: Path) -> str:
    """The exact content of a decision (§26 accept: "exact ADR revision"). An acceptance names it, so an accepted decision
    that is edited afterwards no longer matches its own acceptance (ADR-REQ-003)."""
    said = {k: e.get(k) for k in FIXED} | {"record_text": record_text(e, folder)}
    return hashlib.sha256(json.dumps(said, sort_keys=True, default=str).encode()).hexdigest()


def record_problems(e: dict, folder: Path) -> list[str]:
    """What the detail record of a decision written here lacks (§02)."""
    text = record_text(e, folder)
    if text is None:
        return ["its record is missing"]
    out = []
    if not text.startswith(f"# {e.get('adr_id')}: {e.get('title')}\n"):
        out.append("its record does not begin with its own ID and title")
    said = {s for s in re.findall(r"(?im)^\W*status\W+([A-Z_]+)", text) if s in STATUSES}
    if said - {e.get("status")}:
        out.append("its record states another status than the register")
    parts = dict(re.findall(r"(?ms)^## ([^\n]+)\n(.*?)(?=^## |\Z)", text))
    out += [f"its record has no section '{s}'" for s in SECTIONS if not parts.get(s, "").strip()]
    if len(re.findall(r"(?m)^- ", parts.get("Options considered", ""))) < 2:
        out.append("its record compares fewer than two options")
    return out


# ------------------------------------------------------------------ one decision
def _person_problems(who: dict, what: str) -> list[str]:
    out = [f"{what} names no {k}" for k in ("actor", "authority") if not _text(who.get(k))]
    if who.get("actor_type") != "HUMAN":
        out.append(f"{what} is not a person's: only people decide (ADR-REQ-006)")
    return out


def approval_problems(given, owners: list, author: str | None, risk) -> list[str]:
    """Whether `given` approvals are enough: every owner's, and for T0 one that is not the author's own (ADR-REQ-005)."""
    rows = _rows(given)
    out = [p for a in rows for p in _person_problems(a, "an approval")]
    missing = [o for o in owners if o not in {a.get("authority") for a in rows}]
    if missing:
        out.append(f"the approval of {', '.join(map(str, missing))} is missing")
    if risk == "T0" and not {str(a.get("actor")).strip().casefold() for a in rows} - {str(author).strip().casefold()}:
        out.append("only its author approved a T0 decision (ADR-REQ-005)")
    return out


def _event_problems(e: dict, ev: dict, previous: dict | None, today: date, root: Path) -> list[str]:
    new, prior = ev.get("new"), ev.get("prior")
    at, before = _day(ev.get("at")), _day(_dict(previous).get("at"))
    out = [f"an event lacks {k}" for k in sorted(EVENT - ev.keys())]
    out += [f"an event has an unknown field {k}" for k in sorted(ev.keys() - EVENT - EVENT_MORE)]
    out += [f"an event gives no {k}" for k in ("actor", "authority", "reason") if k in ev and not _text(ev[k])]
    if ev.get("actor_type") not in ACTORS:
        out.append(f"an event has no actor type of {', '.join(ACTORS)}")
    if at is None or at > today:
        out.append("an event has no date, or one in the future")
    elif before is not None and at < before:
        out.append("an event is dated before the one it follows")
    if prior != (previous.get("new") if previous else None):
        out.append(f"an event starts from {prior}, which was not the status")
    if new not in TRANSITIONS.get(prior, set()):
        out.append(f"{prior or 'a new entry'} may not become {new}")
    if new in DECIDED:
        out += _person_problems(ev, f"the change to {new}")
        refs = ev.get("evidence")
        if not _texts(refs):
            out.append(f"the change to {new} has no evidence")
        else:
            out += [f"evidence {r}: {p}" for r in refs if (p := reference_problem(r, root))]
    return out


def _acceptance_problems(e: dict, ev: dict, folder: Path, ratified: list[dict]) -> list[str]:
    out = []
    if not _text(ev.get("effective_release")):
        out.append("its acceptance names no release or scope (ADR-REQ-009)")
    if ev.get("revision") != revision(e, folder):
        out.append("its content is not the revision that was accepted: a change needs a successor (ADR-REQ-003)")
    # The approval of ZA-ADR-001 ratifies what it lists (ADR-REQ-039), each decision by the approvers who own it (§00).
    given = _rows(ev.get("approvals")) + (ratified if "source" in e else [])
    return out + approval_problems(given, e.get("owners") or [], _dict(e.get("author")).get("name"), e.get("risk_class"))


def _implementation_problems(e: dict, root: Path) -> list[str]:
    i = _dict(e.get("implementation"))
    state, gaps = i.get("state"), i.get("gaps")
    out = [f"implementation lacks {k}" for k in ("evidence", "gaps", "state", "verification") if k not in i]
    if state not in STATES:
        return [*out, f"implementation state is none of {', '.join(STATES)}"]
    for k in ("evidence", "verification"):
        refs = i.get(k) if isinstance(i.get(k), list) else []
        out += [f"{k} {r}: {p}" for r in refs if (p := reference_problem(r, root))]
        if state == "IMPLEMENTED" and not refs:
            out.append(f"it is called implemented without {k}")
    if state == "IMPLEMENTED" and gaps:
        out.append("it is called implemented and has gaps")
    if state != "IMPLEMENTED" and not _texts(gaps):
        out.append(f"it is {state} and does not say what is missing")
    return out


def _entry_problems(e: dict, reg: dict, folder: Path, root: Path, today: date) -> list[str]:
    migrated, status = "source" in e or "source_status" in e, e.get("status")
    need = EVERY | (MIGRATED if migrated else AUTHORED)
    out = [f"{k} is missing" for k in sorted(need - e.keys())]
    out += [f"unknown field {k}" for k in sorted(e.keys() - need - OPTIONAL)]
    out += [f"{k} is empty" for k in ("title", "decision", "scope") if k in e and not _text(e[k])]
    out += [f"{k} is empty" for k in ("owners", "requirements", "revisit_triggers") if k in e and not _texts(e[k])]
    out += [f"revisit trigger '{t}' is no condition (ADR-REQ-021)"
            for t in (e.get("revisit_triggers") or []) if isinstance(t, str) and VAGUE.match(t)]
    if e.get("risk_class") not in RISKS:
        out.append(f"risk class is none of {', '.join(RISKS)}")
    if status not in STATUSES:
        out.append(f"status is none of {', '.join(STATUSES)}")
    if (c := e.get("consolidation")) and c not in {x.get("id") for x in _rows(reg.get("consolidations"))}:
        out.append(f"there is no consolidation {c}")

    held, listed = _dict(_dict(reg.get("source")).get("decisions")), _key(e.get("adr_id"))
    if listed is None:
        out.append("the ID is not of the form APP-ADR-07 (ADR-REQ-002)")
    elif listed[0] not in held:
        out.append(f"{listed[0]} is no series of ZA-ADR-001")
    elif (1 <= listed[1] <= held[listed[0]]) != migrated:
        out.append(f"ZA-ADR-001 has {held[listed[0]]} {listed[0]} decisions: a new one takes a number after them, and "
                   "theirs names its source")

    history = _rows(e.get("history"))
    if not history or len(history) != len(e.get("history") or []):
        return [*out, "it has no history (ADR-REQ-023)", *_implementation_problems(e, root)]
    for n, ev in enumerate(history):
        out += _event_problems(e, ev, history[n - 1] if n else None, today, root)
        if ev.get("new") == "ACCEPTED":
            approval = _dict(_dict(reg.get("source")).get("approval"))
            out += _acceptance_problems(e, ev, folder, _rows(approval.get("approvals")))
    if history[-1].get("new") != status:
        out.append(f"the status is {status} and its history ends with {history[-1].get('new')}")

    if not migrated:
        author = _dict(e.get("author"))
        if not _text(author.get("name")) or author.get("type") not in ACTORS:
            out.append("it names no author")
        if status == "DRAFT":  # still being written: only what identifies it has to be right
            out += [p for p in record_problems(e, folder) if "section" not in p and "options" not in p]
        else:
            out += record_problems(e, folder)
            if author.get("type") != "HUMAN":
                out.append("no person has taken it on as its author, which a proposal needs (WF-ADR-03)")
    if status == "DEFERRED" and not (_text(_dict(e.get("deferral")).get("trigger"))
                                     and _text(_dict(e.get("deferral")).get("interim"))):
        out.append("it is deferred without a trigger and a safe interim behaviour (ADR-REQ-012)")
    if any(ev.get("new") == "EMERGENCY_TEMPORARY" for ev in history):
        m = _dict(e.get("emergency"))
        out += [f"the emergency decision gives no {k} (ADR-REQ-013)" for k in ("owner", "reason", "review", "scope")
                if not _text(m.get(k))]
        if _day(m.get("expires")) is None:
            out.append("the emergency decision has no expiry (ADR-REQ-013)")
    if status == "DEPRECATED" and not (_text(e.get("removal_plan")) or e.get("superseded_by")):
        out.append("it is deprecated without a successor or a removal plan")
    return [*out, *_implementation_problems(e, root)]


# ------------------------------------------------------------------ between decisions
def _links(e: dict, field: str) -> dict:
    return {x.get("adr_id"): x.get("scope") for x in _rows(e.get(field))}


def _was_accepted(e: dict) -> date | None:
    return next((_day(ev.get("at")) for ev in _rows(e.get("history")) if ev.get("new") == "ACCEPTED"), None)


def supersession_problems(by_id: dict[str, dict]) -> list[str]:
    """Both ends name each other and the scope replaced (ADR-REQ-008, 028), and the successor was accepted first (§26)."""
    out = []
    for a, e in by_id.items():
        for field in ("supersedes", "superseded_by"):
            given = e.get(field) or []
            if len(_links(e, field)) != len(given) or not all(_text(s) for s in _links(e, field).values()):
                out.append(f"{a}: each entry of {field} needs one adr_id and a scope: FULL, or what it replaces (ADR-REQ-028)")
            out += [f"{a}: {field} names {x}, which is not in the register" for x in _links(e, field) if x not in by_id]
            if a in _links(e, field):
                out.append(f"{a}: it cannot supersede itself")
        for old, scope in _links(e, "supersedes").items():
            if old not in by_id or _was_accepted(e) is None:  # a proposal may say what it would replace
                continue
            if _links(by_id[old], "superseded_by").get(a) != scope:
                out.append(f"{old}: does not say that {a} superseded it for {scope}")
            if scope == "FULL" and by_id[old].get("status") != "SUPERSEDED":
                out.append(f"{old}: was fully superseded by {a} and is still {by_id[old].get('status')}")
        for successor, scope in _links(e, "superseded_by").items():
            if successor not in by_id:
                continue
            taken = _was_accepted(by_id[successor])
            ended = next((_day(ev.get("at")) for ev in _rows(e.get("history")) if ev.get("new") == "SUPERSEDED"), None)
            if _links(by_id[successor], "supersedes").get(a) != scope:
                out.append(f"{a}: {successor} does not say that it supersedes it for {scope}")
            if taken is None or (ended is not None and ended < taken):
                out.append(f"{a}: {successor} was not accepted before it took over")
        if e.get("status") == "SUPERSEDED" and "FULL" not in _links(e, "superseded_by").values():
            out.append(f"{a}: is superseded and names no successor that replaces it fully")
        seen, at = {a}, a
        while (at := next((k for k, s in _links(by_id.get(at, {}), "superseded_by").items() if s == "FULL"), None)):
            if at in seen:
                out.append(f"{a}: its successors lead back to it")
                break
            seen.add(at)
    return out


def _disposition_problems(d) -> list[str]:
    if d is None:
        return []
    out = _person_problems(_dict(d), "the disposition")
    if _day(_dict(d).get("at")) is None or not _text(_dict(d).get("decision")) or not _texts(_dict(d).get("evidence")):
        out.append("the disposition needs a date, a decision and evidence")
    return out


def problems(reg: dict, folder: Path | None = None, root: Path = ROOT, today: date | None = None) -> list[str]:
    """Everything the register says that it may not say, or leaves out. Empty: it is sound."""
    folder = folder or root / "governance" / "adr"
    today = today or datetime.now(timezone.utc).date()
    entries, out = _rows(reg.get("adrs")), []
    if not entries or len(entries) != len(reg.get("adrs") or []):
        return ["the register holds no decisions, or something that is none"]

    approval = _dict(reg.get("source")).get("approval")
    if approval is not None:
        said = approval_problems(_dict(approval).get("approvals"), ["CTO"], None, None) + _disposition_problems(approval)
        out += [f"the approval of ZA-ADR-001: {p}" for p in said]

    keys: dict = {}
    for e in entries:
        name = e.get("adr_id") or "an entry without an ID"
        for k in {_key(e.get("adr_id")) or name, e.get("source_alias")} - {None}:
            if k in keys:
                out.append(f"{name}: {keys[k]} has the same identity (ADR-REQ-001)")
            keys[k] = name
        out += [f"{name}: {p}" for p in _entry_problems(e, reg, folder, root, today)]
    by_id = {e["adr_id"]: e for e in entries if _text(e.get("adr_id"))}
    out += supersession_problems(by_id)
    records = {e.get("record") for e in entries}
    out += [f"{p.name}: no decision in the register has this record" for p in sorted(folder.glob("*-ADR-*.md"))
            if p.name not in records]

    named = set()
    for f in _rows(reg.get("findings")):
        name = f"finding {f.get('id')}"
        out += [f"{name}: {k} is missing" for k in ("adrs", "evidence", "owners") if not _texts(f.get(k))]
        out += [f"{name}: {k} is missing" for k in ("id", "question", "statement") if not _text(f.get(k))]
        if f.get("kind") not in ("CONTRADICTION", "NO_ADR"):
            out.append(f"{name}: its kind is neither CONTRADICTION nor NO_ADR")
        out += [f"{name}: {a} is not in the register" for a in f.get("adrs") or [] if a not in by_id]
        out += [f"{name}: evidence {r}: {p}" for r in f.get("evidence") or [] if (p := reference_problem(r, root))]
        out += [f"{name}: {p}" for p in _disposition_problems(f.get("disposition"))]
        if f.get("kind") == "CONTRADICTION":
            named |= set(f.get("adrs") or [])
    out += [f"{a}: the code contradicts it and no finding says so (ADR-REQ-022)" for a, e in by_id.items()
            if _dict(e.get("implementation")).get("state") == "CONTRADICTED" and a not in named]

    for o in _rows(reg.get("open_decisions")):
        out += [f"{o.get('id')}: {k} is missing (ADR-REQ-037)" for k in ("topic", "trigger") if not _text(o.get(k))]
        if not _texts(o.get("owners")):
            out.append(f"{o.get('id')}: owners is missing (ADR-REQ-037)")
        if (by := o.get("decided_by")) is not None and _was_accepted(by_id.get(by, {})) is None:
            out.append(f"{o.get('id')}: is called decided by {by}, which is not accepted")

    for c in _rows(reg.get("engine_versions")):
        values = [v.get("value") for v in _rows(c.get("versions"))]
        if not values or len(set(values)) != len(values):
            out.append(f"{c.get('constant')}: has no versions, or one twice")
        for v in _rows(c.get("versions")):
            if not _texts(v.get("governed_by")):
                out.append(f"{v.get('value')}: no decision governs it (STA-REQ-032)")
            out += [f"{v.get('value')}: {a} is not in the register" for a in v.get("governed_by") or [] if a not in by_id]
    return out


# ------------------------------------------------------------------ the release gate
def release_blockers(reg: dict, today: date | None = None) -> list[str]:
    """Why these decisions do not allow a production release (ADR-REQ-010, 011, 014; WF-ADR-06). For a sound register."""
    today = today or datetime.now(timezone.utc).date()
    out = []
    if _dict(reg.get("source")).get("approval") is None:
        out.append("ZA-ADR-001 is not approved, so none of the decisions taken from it is in force (ADR-REQ-039)")
    in_use = {a for c in _rows(reg.get("engine_versions")) for a in _rows(c.get("versions"))[-1].get("governed_by") or []}
    for e in _rows(reg.get("adrs")):
        a, status, i = e["adr_id"], e.get("status"), _dict(e.get("implementation"))
        by = f" (owners: {', '.join(e.get('owners') or [])})"
        if status == "EMERGENCY_TEMPORARY":
            if (_day(_dict(e.get("emergency")).get("expires")) or date.min) < today:
                out.append(f"{a}: the emergency decision has expired{by}")
        elif status in ("REJECTED", "SUPERSEDED", "DEPRECATED"):
            if a in in_use:
                out.append(f"{a}: is {status} and the engine in use rests on it{by}")
        elif e.get("risk_class") == "T2":
            continue
        elif status != "ACCEPTED":
            out.append(f"{a}: is {status}, not accepted{by}")
        elif i.get("state") != "IMPLEMENTED":
            out.append(f"{a}: is accepted and {i.get('state')} in the code{by}")
    out += [f"finding {f['id']}: {f['question']} (owners: {', '.join(f['owners'])})"
            for f in _rows(reg.get("findings")) if f.get("disposition") is None]
    return out


def main(argv: list[str]) -> int:
    command = argv[0] if argv else ""
    if command not in ("check", "release", "revision") or len(argv) != (2 if command == "revision" else 1):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        reg = load(REGISTER)
    except RegisterError as e:
        print(f"ADR register: {e}", file=sys.stderr)
        return 1
    if command == "revision":
        e = next((x for x in _rows(reg.get("adrs")) if x.get("adr_id") == argv[1]), None)
        print(revision(e, REGISTER.parent) if e else f"no {argv[1]} in the register")
        return 0 if e else 1
    if found := problems(reg):
        print(f"ADR register: {len(found)} problem(s)", *(f"  - {p}" for p in found), sep="\n", file=sys.stderr)
        return 1
    entries = _rows(reg["adrs"])
    print(f"ADR register: sound. {len(entries)} decisions, "
          f"{sum(e['status'] == 'ACCEPTED' for e in entries)} accepted.")
    if command == "check":
        return 0
    blocking = release_blockers(reg)
    waiting = [o for o in _rows(reg.get("open_decisions")) if o.get("decided_by") is None]
    print("Left open until their trigger occurs (ZA-ADR-001 §06). Has one of these occurred?",
          *(f"  - {o['id']} {o['topic']}: {o['trigger']}" for o in waiting), sep="\n")
    if blocking:
        print(f"Release: {len(blocking)} thing(s) in the way", *(f"  - {b}" for b in blocking), sep="\n", file=sys.stderr)
        return 1
    print("Release: no decision stands in the way.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
