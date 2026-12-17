"""One Copilot turn: policy -> plan -> authorised read tools -> compose -> verify -> audit. Fails closed at every step."""
from __future__ import annotations

import re
import hashlib
import json
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import HTTPException

from ..platform import audit
from ..security import Ctx
from . import answer as A
from . import llm, policy, tools
from .config import CopilotSettings

log = logging.getLogger(__name__)
DISCLOSURE = ("Assistant answers only restate records you can already open, and can be incomplete. Check the linked record. "
              "This is not legal advice and the assistant cannot approve or change anything.")
TEXT = {
    "clarify": "I can answer questions about your organisation's obligations, controls, evidence, issues and fact requests, "
               "or give an overview of what needs attention. Which would you like?",
    "about": "I'm the Zoiko Assure assistant. I read your organisation's own records, only what your role can already open, and explain them in plain words with links "
             "to the source. I can summarise what needs attention, and tell you about obligations and their assurance state, controls, evidence (including what is stale), "
             "open issues and fact requests. I can't approve, change or send anything, and I can't give legal conclusions such as whether you are compliant. "
             "Try: \"What needs my attention today?\" or \"Which evidence is stale?\"",
    "unavailable": "The assistant could not read your records just now, so I won't guess. Please try again shortly or open the screens directly.",
    "not_permitted": "Your role is not permitted to read that, and I can only show what you can already open yourself.",
    "empty": "I found nothing recorded that answers that for the records you can read.",
}

ABOUT = re.compile(r"\b(?:who are you|what are you|what(?:'s| is) your (?:name|purpose|role)|what can you (?:do|help)|what do you do|what are you able to|"
                   r"how can you help|how do(?:es)? (?:this|you) work|help me|what can i ask|what should i ask|what questions can)\b")

# intent -> (keywords, tools needed)
INTENTS = (
    ("overview", ("attention", "overview", "summary", "summarise", "summarize", "posture", "where do we stand", "dashboard", "how are we doing",
                  "what needs", "what should i"), ("dashboard", "attention")),
    ("obligations", ("obligation", "proven", "failing", "assurance", "requirement", "dora", "gdpr", "regulation"), ("dashboard",)),
    ("controls", ("control", "operating", "tested", "testing"), ("controls",)),
    ("evidence", ("evidence", "stale", "ipe", "proof", "artifact", "artefact"), ("evidence",)),
    ("issues", ("issue", "finding", "action", "proof gap", "problem"), ("issues",)),
    ("fact_requests", ("fact request", "facts needed", "fact needed", "facts", "fact"), ("fact_requests",)),
)
MAX_INTENTS = 3

# Follow-up questions offered under an answer: fixed, read-only, and each one is a question the planner above can answer.
# topic asked -> (question, topic it opens). A topic is skipped when the person's role may not read its tools.
FOLLOW_UPS = {
    "overview": (("Which obligations are failing or need review?", "obligations"), ("Which evidence is stale?", "evidence"), ("What open issues do we have?", "issues")),
    "obligations": (("Which controls are in place?", "controls"), ("Which evidence is stale?", "evidence"), ("What open issues do we have?", "issues")),
    "controls": (("Which obligations are failing or need review?", "obligations"), ("Which evidence is stale?", "evidence"), ("What open issues do we have?", "issues")),
    "evidence": (("Which controls are in place?", "controls"), ("What open issues do we have?", "issues"), ("What needs my attention today?", "overview")),
    "issues": (("Show open issues with high severity", "issues"), ("What fact requests are open?", "fact_requests"), ("What needs my attention today?", "overview")),
    "fact_requests": (("What open issues do we have?", "issues"), ("Which evidence is stale?", "evidence"), ("What needs my attention today?", "overview")),
}
STARTER_QUESTIONS = (("What needs my attention today?", "overview"), ("Which obligations are failing or need review?", "obligations"),
                     ("Which evidence is stale?", "evidence"), ("What open issues do we have?", "issues"))
MAX_SUGGESTIONS = 3


def suggest(text: str, intents: list[str], denied: list[str], limit: int = MAX_SUGGESTIONS) -> list[str]:
    """Up to `limit` follow-up questions for the topic just asked: never the same question, never a topic the role may not read."""
    asked = policy.normalise(text)
    tools_of = {n: tl for n, _, tl in INTENTS}
    pool: list[tuple[str, str]] = []
    for name in intents:
        pool += FOLLOW_UPS.get(name, ())
    pool += STARTER_QUESTIONS
    out: list[str] = []
    for q, topic in pool:
        if q in out or policy.normalise(q) == asked:
            continue
        if any(t in denied for t in tools_of[topic]):
            continue
        if topic in intents and topic != "issues" and q != "What needs my attention today?":
            continue                                    # the topic they just asked about
        out.append(q)
        if len(out) == limit:
            break
    return out


def plan(text: str) -> list[str]:
    t = policy.normalise(text)
    hits = [name for name, kws, _ in INTENTS if any(k in t for k in kws)]
    # a specific question beats the generic overview words
    if len(hits) > 1 and "overview" in hits and not any(k in t for k in ("overview", "summary", "attention", "dashboard", "where do we stand")):
        hits.remove("overview")
    return hits[:MAX_INTENTS]


# ---- per-actor rate limit (process-local: a second instance gets its own window; the shared limiter is a Wave 5 item) -------------
_WINDOW: dict[str, deque] = defaultdict(deque)
_LOCK = threading.Lock()


def rate_limited(actor_id: str, per_minute: int, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _LOCK:
        q = _WINDOW[actor_id]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= per_minute:
            return True
        q.append(now)
        return False


def envelope(turn_id: str, request_id: str, kind: str, text: str, *, citations=(), flags=(), tools_used=(), as_of=None, suggestions=()) -> dict:
    return {"turn_id": turn_id, "request_id": request_id, "answer_kind": kind, "answer_text": text,
            "citations": [{"kind": c.kind, "id": c.id, "label": c.label, "path": c.path} for c in citations],
            "as_of": as_of, "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "policy_flags": sorted(set(flags)), "tools_used": list(tools_used), "disclosure": DISCLOSURE, "suggestions": list(suggestions)}


def _audit(ctx: Ctx, turn_id: str, text: str, kind: str, flags, tools_used, n_refs: int) -> None:
    """Ids and hashes only: never the question or the answer text (plan D-C3 default)."""
    meta = json.dumps({"answer_kind": kind, "flags": sorted(set(flags)), "tools": list(tools_used), "refs": n_refs,
                      "q_sha256": hashlib.sha256(text.encode("utf8")).hexdigest()[:16]}, separators=(",", ":"))
    audit(ctx.db, action="copilot.turn", object_type="CopilotTurn", object_id=turn_id, actor=ctx.actor, tenant_id=ctx.tenant,
          new=kind, reason=meta)    # new_state is VARCHAR(64) on PostgreSQL (SQLite does not enforce it): details go in the Text column
    ctx.db.commit()


def run_turn(ctx: Ctx, cfg: CopilotSettings, text: str, request_id: str, history: list[dict] | None = None) -> dict:
    turn_id = "cpl_t_" + secrets.token_hex(8)
    flags: list[str] = []
    used: list[str] = []
    intents: list[str] = []
    denied: list[str] = []

    def done(kind, body, citations=(), as_of=None):
        try:
            _audit(ctx, turn_id, text, kind, flags, used, len(citations))
        except HTTPException:
            raise                                   # session/role revoked meanwhile: nothing is saved, the caller is refused
        except Exception:  # noqa: BLE001 - an audit failure must never be shown as a successful, unrecorded answer
            log.exception("copilot audit failed")
            ctx.db.rollback()
            return envelope(turn_id, request_id, "unavailable", TEXT["unavailable"], flags=flags + ["audit_failed"])
        more = suggest(text, intents or plan(text), denied) if kind in ("answer", "clarify", "refuse") else []
        return envelope(turn_id, request_id, kind, body, citations=citations, flags=flags, tools_used=used, as_of=as_of, suggestions=more)

    refusal = policy.check(text)
    if refusal:
        flags.append(refusal)
        return done("refuse", policy.REFUSALS[refusal])
    history = history or []
    use_llm = llm.enabled()
    intents = plan(text)
    needed: list[str] = []
    if use_llm:
        try:
            needed, reply = llm.plan(text, history)
            flags.append("llm_plan")
            if reply:
                return done("answer", reply)
        except llm.LLMError:
            log.warning("copilot planner unavailable; using keyword planner")
            flags.append("llm_plan_failed")
            use_llm, needed = False, []
    if not needed:
        if not intents and ABOUT.search(policy.normalise(text)):
            flags.append("about")
            return done("answer", TEXT["about"])
        if not intents:
            flags.append("no_intent")
            return done("clarify", TEXT["clarify"])
        for name, _, tl in INTENTS:
            if name in intents:
                needed += [t for t in tl if t not in needed]
    results = {}
    try:
        for t in needed:
            try:
                results[t] = tools.invoke(ctx, t)
                used.append(t)
            except tools.ToolDenied:
                denied.append(t)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - any tool failure: say so, never guess
        log.exception("copilot tool failed")
        ctx.db.rollback()
        flags.append("tool_error")
        return done("unavailable", TEXT["unavailable"])
    if denied:
        flags.append("partial_not_permitted" if results else "not_permitted")
    if not results:
        return done("refuse", TEXT["not_permitted"])

    d, att = results.get("dashboard"), results.get("attention")
    if use_llm and results:
        try:
            body, cites = llm.compose(text, history, results)
            flags.append("llm_answer")
            as_of = ({"record_seq": d["as_of"].get("record_seq"), "recorded_at": d["as_of"].get("recorded_at")}
                     if d and isinstance(d.get("as_of"), dict) else None)
            return done("answer", body + "\n\n" + A.QUALIFIER, cites, as_of)
        except llm.LLMError as e:
            log.warning("copilot composer draft rejected (%s); using template answer", e)
            flags.append("llm_fallback")
            for name, _, tl in INTENTS:                      # the template path needs the tools its own intents name
                for t in (tl if name in intents else ()):
                    if t not in results and t not in denied:
                        try:
                            results[t] = tools.invoke(ctx, t); used.append(t)
                        except tools.ToolDenied:
                            denied.append(t)
            d, att = results.get("dashboard"), results.get("attention")
    claims: list[A.Claim] = []
    for name in intents:
        if name == "overview" and d is not None:
            claims += A.overview(d, att)
        elif name == "obligations" and d is not None:
            claims += A.obligations(d, text)
        elif name == "controls" and "controls" in results:
            claims += A.controls(results["controls"], text)
        elif name == "evidence" and "evidence" in results:
            claims += A.evidence(results["evidence"], text)
        elif name == "issues" and "issues" in results:
            claims += A.issues(results["issues"], text)
        elif name == "fact_requests" and "fact_requests" in results:
            claims += A.fact_requests(results["fact_requests"], text)
    claims, dropped = A.verify(claims, results)
    if dropped:
        flags.append("claims_dropped")
    if not claims:
        return done("unavailable" if dropped else "answer", TEXT["unavailable"] if dropped else TEXT["empty"])
    seen, cites = set(), []
    for c in claims:
        for r in c.refs:
            if (r.kind, r.id) not in seen:
                seen.add((r.kind, r.id)); cites.append(r)
    body = "\n".join(c.text for c in claims) + "\n\n" + A.QUALIFIER
    as_of = None
    if d and isinstance(d.get("as_of"), dict):
        as_of = {"record_seq": d["as_of"].get("record_seq"), "recorded_at": d["as_of"].get("recorded_at")}
    return done("answer", body, cites, as_of)
