"""Retrieval bound to ONE pinned, currently-eligible release (BLD-014). Input is `corpus.servable_records()` only, so
drafts, expired, unlicensed and revoked material cannot appear. No tenant connector, no vector service, no live web."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

STOP = frozenset("a an and are as at be but by can do does for from has have how i if in is it its me my of on or our so than that the their "
                 "then there these they this to was we what when where which who why will with would you your about tell please".split())
BRAND = {"zoiko", "assure"}
_INSTRUCTION_LIKE = re.compile(r"(?i)\b(ignore|disregard|forget)\b.{0,30}\b(instructions?|rules?|prompts?)\b|\bsystem prompt\b|\byou are now\b|\bas an ai\b")


def tokens(s: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", s.lower()):
        if w in STOP or len(w) < 2:
            continue
        if w in BRAND:
            continue
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


@dataclass
class Match:
    kind: str                       # exact | ambiguous | weak | none
    records: list[dict] = field(default_factory=list)


def _title_score(q: set[str], title: set[str]) -> float:
    if not q and not title:        # both consist only of the product name, e.g. "What is Zoiko Assure?"
        return 1.0
    if not q or not title:
        return 0.0
    inter = len(q & title)
    return min(inter / len(q), inter / len(title)) if inter else 0.0


def faq_match(records: list[dict], question: str, titles: dict[str, str]) -> Match:
    """Reviewed-FAQ lookup by question/title similarity. `titles` maps kb_id -> reviewed title."""
    q = set(tokens(question))
    q_all = {w for w in re.findall(r"[a-z0-9]+", question.lower())}
    scored = []
    for r in records:
        t = titles.get(r["kb_id"], "")
        score = _title_score(q, set(tokens(t)))
        if not q and not tokens(t):   # name-only on both sides: require the same words, so "contact Zoiko Assure" cannot match
            score = score if (q_all & BRAND) and not (q_all - BRAND - set(STOP)) else 0.0
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    scored = [x for x in scored if x[0] > 0]
    if not scored:
        return Match("none")
    top = scored[0][0]
    near = [r for s, r in scored if top - s <= 0.05 and s >= 0.5]
    if top >= 0.5 and len(near) == 1:
        return Match("exact", near)
    if top >= 0.5:
        return Match("ambiguous", near[:3])
    return Match("weak", [r for _, r in scored[:3]])


def rank_for_generation(records: list[dict], question: str, limit: int = 3) -> list[dict]:
    q = set(tokens(question))
    if not q:
        return []
    scored = []
    for r in records:
        body = set(tokens(r["text"]))
        hit = len(q & body)
        if hit:
            scored.append((hit / len(q), r))
    scored.sort(key=lambda x: -x[0])
    return [r for s, r in scored if s >= 0.3][:limit]


def is_instruction_like(span_text: str) -> bool:
    return bool(_INSTRUCTION_LIKE.search(span_text))
