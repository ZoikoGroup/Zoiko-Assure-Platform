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


# Common ways of asking for a reviewed FAQ that share too few words with its title. Each pattern must match the WHOLE message,
# and only routes to the already-approved FAQ with exactly that title: it adds no wording and no source of its own.
DEMO_TITLE = "How can I request a product demonstration?"
CONTACT_TITLES = (DEMO_TITLE, "How do I contact Zoiko Assure?")
_NAME = r"(?:zoiko ?assure|this|it|your (?:product|platform|tool))"
_ALIASES = tuple((re.compile(rf"(?:{p})[ ?.!]*"), title) for p, title in (
    (rf"(?:what(?: is|'s|s)|tell me about|explain) {_NAME}|what do you (?:offer|sell)|what(?: is|'s|s) your (?:product|platform)", "What is Zoiko Assure?"),
    (rf"who (?:should|would|could|can|might) use {_NAME}|who is {_NAME} (?:for|meant for|aimed at)", "Who is Zoiko Assure designed for?"),
    (r"(?:(?:can|could|may) (?:i|we) |how (?:do|can) (?:i|we) |(?:i|we) (?:want|would like) to )?(?:book|request|schedule|get|see|arrange) (?:a |an )?(?:product )?demo(?:nstration)?(?: please)?", DEMO_TITLE),
    (r"(?:is|will) (?:my|our) (?:data|information) (?:be )?(?:safe|secure|protected|private)(?: with you| here)?|how (?:safe|secure) is (?:my|our) (?:data|information)", "How is customer information protected?"),
    (r"(?:(?:can|could) you )?(?:explain )?how (?:are |do )?controls (?:get |are )?tested|how (?:are|do you test) controls(?: tested)?", "How does the regulation-to-assurance process work?"),
))


def alias_title(question: str) -> str | None:
    q = " ".join(question.lower().replace("\u2019", "'").split())
    return next((title for pattern, title in _ALIASES if pattern.fullmatch(q)), None)


def faq_match(records: list[dict], question: str, titles: dict[str, str]) -> Match:
    """Reviewed-FAQ lookup by question/title similarity. `titles` maps kb_id -> reviewed title."""
    wanted = alias_title(question)
    aliased = [r for r in records if titles.get(r["kb_id"]) == wanted] if wanted else []
    if len(aliased) == 1:
        return Match("exact", aliased)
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
