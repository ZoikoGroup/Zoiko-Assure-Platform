"""Compose answers from tool results, and verify them. No model: every sentence is a template filled with values the platform's
own endpoints returned to this caller. The verifier is still real (plan §3.5): a claim survives only if every record it cites
was returned in this turn and every number it states is a value (or list length) present in the tool results."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .policy import normalise

STOP = frozenset("a an and are as at be by do does for from has have how i in is it me my of on or our show tell that the their there "
                 "this to was we what when where which who why with you your about all any can could give list need needs please "
                 "status state current currently today now open".split())
QUALIFIER = ("These are the states the platform has recorded against named requirement versions and periods. "
             "They are not a statement that you are, or are not, compliant.")
LIMIT = 8


@dataclass(frozen=True)
class Ref:
    kind: str
    id: str
    label: str
    path: str


@dataclass
class Claim:
    text: str
    refs: list[Ref] = field(default_factory=list)
    derived: tuple[int, ...] = ()   # numbers computed from the results (e.g. a remainder) that the verifier should accept


def tokens(q: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9_-]{2,}", normalise(q)) if w not in STOP}


def _match(items: list[dict], title_of, q: str) -> tuple[list[dict], bool]:
    """Items whose title shares a token with the question; (all items, False) when none does."""
    qt = tokens(q)
    hit = [i for i in items if qt & tokens(str(title_of(i)))]
    return (hit, True) if hit else (items, False)


def _plural(n: int, w: str) -> str:
    return f"{n} {w}" + ("" if n == 1 else "s")


def overview(d: dict, att: dict | None) -> list[Claim]:
    t = d.get("assurance_totals", {})
    out = [Claim("Assurance state of adopted obligations: "
                 f"{t.get('PROVEN', 0)} proven, {t.get('NOT_PROVEN', 0)} not proven, {t.get('FAILING', 0)} failing, "
                 f"{t.get('REQUIRES_REVIEW', 0)} requiring review, {t.get('NO_SNAPSHOT', 0)} not assessed for the current period, "
                 f"{t.get('NOT_CURRENT', 0)} whose snapshot of it is out of date, "
                 f"{t.get('PERIOD_AMBIGUOUS', 0)} with more than one current period.",
                 [Ref("overview", "overview", "Overview", "/")])]
    if att is not None:
        out.append(Claim(f"Open work: {_plural(att.get('open_issues', 0), 'issue')} and {_plural(att.get('open_fact_requests', 0), 'fact request')}.",
                         [Ref("issues", "issues", "Findings and actions", "/action-queue"),
                          Ref("fact_requests", "fact_requests", "Fact requests", "/fact-requests")]))
    ec = d.get("evidence_conditions") or {}
    if ec:
        out.append(Claim(f"Evidence: {ec.get('CURRENT', 0)} current and {ec.get('STALE', 0)} stale.", [Ref("evidence", "evidence", "Evidence", "/evidence")]))
    return out


# What is said of an obligation with no current state (engines/current_assurance.py), by its status.
NO_CURRENT_STATE = {
    "NO_SNAPSHOT": "not assessed for the current period, so it has no current state.",
    "NOT_CURRENT": "no current state, its snapshot of the current period is out of date.",
    "PERIOD_AMBIGUOUS": "no current state, more than one assessed period contains today."}


def _want_state(q: str) -> str | None:
    n = normalise(q).replace("_", " ")
    for phrase, state in (("not proven", "NOT_PROVEN"), ("requires review", "REQUIRES_REVIEW"), ("failing", "FAILING"), ("proven", "PROVEN")):
        if phrase in n:
            return state
    return None


def obligations(d: dict, q: str) -> list[Claim]:
    items = d.get("obligations") or []
    if not items:
        return [Claim("No adopted obligations are recorded for the organisation you can read.")]
    sel, filtered = _match(items, lambda o: f"{o.get('title','')} {o.get('subject','')} {o.get('key','')}", q)
    want = _want_state(q)
    if want and not filtered:
        sel = [o for o in items if o.get("state") == want]
        if not sel:
            unknown = sum(o.get("state") is None for o in items)  # said too: they are not known to be in another state
            return [Claim(f"No obligations are currently recorded as {want.replace('_', ' ').lower()}"
                          + (f", but {unknown} of {len(items)} have no current state." if unknown else "."),
                          [Ref("obligations", "obligations", "Obligations", "/obligations")])]
    out = [Claim(f"{o.get('title')} ({o.get('subject')}): " + (NO_CURRENT_STATE.get(o.get("status"))
                 or f"recorded state {str(o.get('state')).replace('_', ' ').lower()}."),
                 [Ref("obligation", str(o["lineage_id"]), str(o.get("title")), f"/obligations/{o['lineage_id']}")]) for o in sel[:LIMIT]]
    if len(sel) > LIMIT:
        out.append(Claim(f"{len(sel) - LIMIT} more are on the obligations register.", [Ref("obligations", "obligations", "Obligations", "/obligations")]))
    return out


def controls(rows: list[dict], q: str) -> list[Claim]:
    if not rows:
        return [Claim("No control implementations are recorded for the organisation you can read.")]
    sel, filtered = _match(rows, lambda c: f"{(c.get('definition') or {}).get('title','')} {c.get('subject','')}", q)
    state = lambda c: (c.get("current_state") or {}).get("state", "UNKNOWN")  # noqa: E731
    counts: dict[str, int] = {}
    for c in sel:
        counts[state(c)] = counts.get(state(c), 0) + 1
    out = [Claim("Control states: " + ", ".join(f"{n} {k.replace('_', ' ').lower()}" for k, n in sorted(counts.items())) + ".",
                 [Ref("controls", "controls", "Controls", "/controls")])]
    for c in sorted(sel, key=lambda c: (state(c) == "OPERATING", (c.get("definition") or {}).get("title", "")))[:LIMIT]:
        out.append(Claim(f"{(c.get('definition') or {}).get('title')} ({c.get('subject')}): {state(c).replace('_', ' ').lower()}.",
                         [Ref("control", str(c["control_implementation_id"]), str((c.get("definition") or {}).get("title")), f"/controls/{c['control_implementation_id']}")]))
    return out


def evidence(rows: list[dict], q: str) -> list[Claim]:
    if not rows:
        return [Claim("No evidence is recorded for the organisation you can read.")]
    sel, _ = _match(rows, lambda e: e.get("title", ""), q)
    counts: dict[str, int] = {}
    for e in sel:
        counts[str(e.get("condition"))] = counts.get(str(e.get("condition")), 0) + 1
    out = [Claim("Evidence conditions: " + ", ".join(f"{n} {k.lower()}" for k, n in sorted(counts.items())) + ".", [Ref("evidence", "evidence", "Evidence", "/evidence")])]
    said_stale = "stale" in tokens(q)
    said_current = re.search(r"\bcurrent\b", normalise(q)) is not None    # "current" is a stop word, so it is read here
    want = None if said_stale == said_current else "STALE" if said_stale else "CURRENT"    # both or neither named: show all
    listed = [e for e in sel if str(e.get("condition")) == want] if want else sel
    if want and not listed:
        out.append(Claim(f"None of the matching evidence is recorded as {want.lower()}."))
        return out
    ordered = sorted(listed, key=lambda e: (str(e.get("condition")) == "CURRENT", e.get("title", "")))
    seen: dict[str, int] = {}
    for e in ordered[:LIMIT]:
        seen[str(e.get("title"))] = seen.get(str(e.get("title")), 0) + 1
    for e in ordered[:LIMIT]:
        title = str(e.get("title"))
        until = str(e.get("valid_until") or "")[:10]
        tag = ""
        if seen[title] > 1:   # same title more than once: say which item, so they do not read as a duplicate
            tag = f" ({'valid until ' + until if until else 'ref ' + str(e['evidence_id'])[:8]})"
        out.append(Claim(f"{title}{tag}: {str(e.get('condition')).lower()}, provenance class {e.get('provenance_class')}.",
                         [Ref("evidence_item", str(e["evidence_id"]), title, f"/evidence/{e['evidence_id']}")]))
    if len(ordered) > LIMIT:
        rest = len(ordered) - LIMIT
        out.append(Claim(f"Showing the first {LIMIT} of {len(ordered)}; {rest} more {'is' if rest == 1 else 'are'} on the Evidence page.",
                         [Ref("evidence", "evidence", "Evidence", "/evidence")], derived=(LIMIT, len(ordered), rest)))
    return out


def issues(rows: list[dict], q: str) -> list[Claim]:
    openr = [i for i in rows if i.get("state") not in ("CLOSED", "CANCELLED")]
    if not openr:
        return [Claim("There are no open issues recorded.", [Ref("issues", "issues", "Findings and actions", "/action-queue")])]
    sel, _ = _match(openr, lambda i: i.get("title", ""), q)
    sev = [w.upper() for w in re.findall(r"\b(critical|high|medium|low)\b", normalise(q))]
    if sev:    # the question names a severity: filter on it rather than listing everything
        named = " or ".join(dict.fromkeys(w.lower() for w in sev))
        sel = [i for i in sel if str(i.get("severity")).upper() in sev]
        if not sel:
            return [Claim(f"No open issues are recorded with {named} severity.", [Ref("issues", "issues", "Findings and actions", "/action-queue")])]
    out = [Claim(f"{_plural(len(sel), 'open issue')}" + (f" with {named} severity" if sev else "") + ".", [Ref("issues", "issues", "Findings and actions", "/action-queue")])]
    for i in sel[:LIMIT]:
        out.append(Claim(f"{i.get('title')}: {str(i.get('severity')).lower()} severity, {str(i.get('state')).replace('_', ' ').lower()}.",
                         [Ref("issue", str(i["issue_id"]), str(i.get("title")), "/action-queue")]))
    return out


def fact_requests(rows: list[dict], q: str) -> list[Claim]:
    openr = [r for r in rows if r.get("status") in ("OPEN", "IN_PROGRESS")]
    if not openr:
        return [Claim("There are no open fact requests.", [Ref("fact_requests", "fact_requests", "Fact requests", "/fact-requests")])]
    sel, _ = _match(openr, lambda r: r.get("fact_label", ""), q)
    out = [Claim(f"{_plural(len(sel), 'open fact request')}.", [Ref("fact_requests", "fact_requests", "Fact requests", "/fact-requests")])]
    for r in sel[:LIMIT]:
        due = str(r.get("due_at") or "")[:10]
        out.append(Claim(f"{r.get('fact_label')}: {str(r.get('status')).replace('_', ' ').lower()}, owner role {r.get('owner_role')}" + (f", due {due}." if due else "."),
                         [Ref("fact_request", str(r["request_id"]), str(r.get("fact_label")), "/fact-requests")]))
    return out


# ---- verification --------------------------------------------------------------------------------------------------------------
def _leaves(o, ids: set, nums: set) -> None:
    if isinstance(o, dict):
        for v in o.values():
            _leaves(v, ids, nums)
    elif isinstance(o, list):
        nums.add(len(o))
        for v in o:
            _leaves(v, ids, nums)
    elif isinstance(o, bool):
        return
    elif isinstance(o, (int, float)):
        nums.add(o)
        if float(o).is_integer():
            nums.add(int(o))
    elif isinstance(o, str):
        ids.add(o)
        nums.update(int(x) for x in re.findall(r"\d{1,6}", o))   # dates in titles etc. are not asserted, only permitted


def verify(claims: list[Claim], results: dict) -> tuple[list[Claim], int]:
    """(surviving claims, number dropped). A claim is kept only if every ref id and every number in it is supported."""
    ids: set = set()
    nums: set = {0, 1}
    _leaves(results, ids, nums)
    keep, dropped = [], 0
    for c in claims:
        ok = all(r.id in ids or r.kind in ("overview", "issues", "fact_requests", "evidence", "controls", "obligations") for r in c.refs)
        stated = re.findall(r"(?<![\w-])\d+(?![\w-])", re.sub(r"\(.*?\)|\d{4}-\d{2}-\d{2}", "", c.text))
        ok = ok and all(int(n) in nums or int(n) in c.derived for n in stated)
        if ok:
            keep.append(c)
        else:
            dropped += 1
    return keep, dropped
