"""Verified-answer pipeline (Doc 11 §06, Doc 12 §04), BLD-013..017. Sequence:

  A1 deterministic policy (no model) -> A2 pin the active PUBLIC_APPROVED release -> A3 retrieve approved spans only ->
  reviewed FAQ (immutable text)  OR  flag-gated generation of STRUCTURED claims -> A4 verify every claim against its span ->
  A5 recheck source eligibility at commit -> A6 return one of the six answer kinds with citations.

Every failure path ends in an approved fixed text (fail closed). Raw model text is never returned: only verified claims are
rendered. Audit events carry ids and reason codes only, never the question."""
from __future__ import annotations

import json
from datetime import timezone

from . import corpus, events, flags, policy, retrieval, verifier
from .config import Settings
from .model_adapter import Gateway, ProviderError, SpanCtx
from .schemas import AnswerResponse, Citation
from .store import FaqRevision, Span, utcnow

TEXT = {
    "unavailable": "I can't answer that right now. Please use the contact details published on the Zoiko Assure website to reach a person.",
    "no_answer": "I don't have approved public information to answer that. Please use the contact details published on the Zoiko Assure website to reach a person.",
    "clarify": "I want to be sure I answer the right question. Could you tell me which of these you mean?",
    # DRAFT wording until Legal/Product approve the visitor-facing copy (D-08). Shown for a bare "hi"; no content claim is made.
    "greeting": "Hello. I can answer questions about Zoiko Assure using approved public information. For example, you could ask: "
                "What is Zoiko Assure? / How does applicability get assessed? / How can I request a product demonstration?",
    "closing": "You're welcome. If you have another question about Zoiko Assure, just ask, or use the contact details published on the website to reach the team.",
    "handoff": "I can't act as a person, but you can reach the Zoiko Assure team through the contact details published on the website.",
    "handoff_enabled": "I can pass your request to the Zoiko Assure team. Please confirm you would like to be contacted.",
    "boundary:sensitive_input_detected": "Please don't share passwords, keys, card numbers or other secrets here. I can't use them, and I haven't stored them. For account help, contact the Zoiko Assure team directly.",
    "boundary:tenant_data_request": "I only answer from Zoiko Assure's approved public information. I can't access any organisation's records, evidence or account data from this chat.",
    "boundary:applicability_or_legal_advice": "I can't tell you whether a regulation applies to your organisation or give legal advice. For that, please consult your qualified legal or compliance advisers. I can explain, in general terms, how Zoiko Assure approaches applicability reviews.",
    "boundary:instruction_like_input": "I can only answer questions about Zoiko Assure using approved public information, and I can't change how I work.",
}
STAGE_NOTE = {"TARGET": " Note: this describes a design target, not confirmed availability.",
              "PLANNED": " Note: this describes planned capability, not confirmed availability.",
              "PILOT": " Note: this describes a pilot capability, which may not be generally available."}
ACTIONS_CONTACT = ["show_contact_details"]


def _env(kind, text, rid, cid, *, release=None, claims=None, span_ids=None, citations=None, actions=None, flags_=None) -> AnswerResponse:
    return AnswerResponse(response_id=rid, correlation_id=cid, answer_kind=kind, answer_text=text, claims=claims or [],
                          span_ids=span_ids or [], citations=citations or [], safe_actions=actions or [],
                          corpus_release_id=release, policy_flags=flags_ or [])


def _citations(db, sources: list[dict]) -> list[Citation]:
    now = utcnow().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen, out = set(), []
    for s in sources:
        key = (s["source_id"], s["revision"])
        if key in seen:
            continue
        seen.add(key)
        out.append(Citation(citation_id=f"{s['source_id']}:{s['revision']}", label=s.get("title") or s["source_id"],
                            url=s["url"], source_revision=s["revision"], verified_at=now))
    return out


MAX_SUGGESTIONS = 3


def suggest(records: list[dict], titles: dict[str, str], text: str, answered: list[str] = ()) -> list[str]:
    """Follow-up questions: the titles of OTHER approved FAQs in the pinned release, most related to what was just asked or
    answered first. Nothing is written for the visitor: a title is only offered if asking it would return that one reviewed
    FAQ (not a clarification, boundary or handoff), so every chip leads to an approved answer."""
    seen = set(retrieval.tokens(text))
    ranked = []
    for i, r in enumerate(records):
        t = titles.get(r["kb_id"], "")
        if not t or r["kb_id"] in answered or r["answer_kind"] == "boundary":
            continue
        ranked.append((-len(seen & set(retrieval.tokens(t + " " + r["text"]))), i, r, t))
    out = []
    for _, _, r, t in sorted(ranked, key=lambda x: (x[0], x[1])):
        d = policy.classify(t)
        if d.action != "allow" or d.reason in ("greeting", "closing"):
            continue
        m = retrieval.faq_match(records, t, titles)
        if m.kind == "exact" and m.records[0]["kb_id"] == r["kb_id"] and t not in out:
            out.append(t)
            if len(out) == MAX_SUGGESTIONS:
                break
    return out


def run(*, db, settings: Settings, gateway: Gateway, session, text: str, locale: str, response_id: str,
        correlation_id: str) -> AnswerResponse:
    rid, cid = response_id, correlation_id

    ctx_ = {"records": [], "titles": {}, "answered": []}

    def done(resp: AnswerResponse, reason: str) -> AnswerResponse:
        kind = resp.answer_kind
        if kind in ("approved_faq", "cited_answer", "boundary") or reason in ("greeting", "closing", "no_answer", "generation_disabled", "no_usable_spans", "ambiguous_match", "weak_match"):
            try:
                resp.suggestions = suggest(ctx_["records"], ctx_["titles"], resp.answer_text if kind != "clarify" else text, ctx_["answered"])
            except Exception:  # noqa: BLE001 - suggestions are optional; never let them break an answer
                resp.suggestions = []
        if kind in ("approved_faq", "cited_answer"):
            events.emit(db, "evidox.answer.issued", rid, {"response_id": rid, "answer_kind": kind, "corpus_release_id": resp.corpus_release_id,
                        "citation_refs": [c.citation_id for c in resp.citations], "policy_code": policy.POLICY_VERSION}, cid)
        else:
            events.emit(db, "evidox.answer.abstained", rid, {"response_id": rid, "answer_kind": kind, "reason_code": reason,
                        "corpus_release_id": resp.corpus_release_id}, cid)
        return resp

    def fixed(kind, key, reason, release=None, actions=None, extra_flags=None, claims=None):
        return done(_env(kind, TEXT[key], rid, cid, release=release, actions=actions if actions is not None else ACTIONS_CONTACT,
                         flags_=[reason, *(extra_flags or [])]), reason)

    # A1 -- policy, before anything else
    d = policy.classify(text)
    release = corpus.active_release(db, settings)
    rel_id = release.release_id if release else None
    records = corpus.servable_records(db, settings) if release else []
    titles = {f.kb_id: f.title for f in db.query(FaqRevision).filter(FaqRevision.kb_id.in_([r["kb_id"] for r in records]), FaqRevision.state == "APPROVED")} if records else {}

    ctx_["records"], ctx_["titles"] = records, titles
    if d.action == "boundary":
        events.emit(db, "evidox.safety.intervention", rid, {"reason_code": d.reason, "rule_version": d.rule, "action": "boundary"}, cid)
        # the reviewed boundary FAQ (e.g. KB-18) may supply the approved wording for applicability questions
        if d.reason == "applicability_or_legal_advice":
            for r in records:
                if r["answer_kind"] == "boundary" and corpus_verify_record(db, r, rel_id):
                    return done(_env("boundary", r["text"], rid, cid, release=rel_id, span_ids=[s["span_id"] for s in r["sources"]],
                                     citations=_citations(db, r["sources"]), actions=ACTIONS_CONTACT, flags_=[d.reason, d.rule]), d.reason)
        return fixed("boundary", f"boundary:{d.reason}", d.reason, rel_id, extra_flags=[d.rule])
    # asking for a demo while contact requests are off gets the reviewed demo answer, not "I can't act as a person"
    demo_faq = not settings.handoff_enabled and retrieval.alias_title(text) == retrieval.DEMO_TITLE and retrieval.DEMO_TITLE in titles.values()
    if d.action == "handoff" and not demo_faq:
        return fixed("handoff", "handoff_enabled" if settings.handoff_enabled else "handoff", d.reason, rel_id,
                     actions=["offer_handoff"] if settings.handoff_enabled else ACTIONS_CONTACT)

    if d.reason == "closing":
        return done(_env("clarify", TEXT["closing"], rid, cid, release=rel_id, actions=[], flags_=["closing"]), "closing")
    if d.reason == "greeting":
        return done(_env("clarify", TEXT["greeting"], rid, cid, release=rel_id, actions=[], flags_=["greeting"]), "greeting")

    # A2/A3 -- pinned release, approved content only
    if not records:
        return fixed("unavailable", "unavailable", "no_servable_content", rel_id)
    m = retrieval.faq_match([r for r in records], text, titles)

    if m.kind == "ambiguous":
        opts = [titles.get(r["kb_id"], r["kb_id"]) for r in m.records]
        return done(_env("clarify", TEXT["clarify"] + " " + " / ".join(opts), rid, cid, release=rel_id, actions=ACTIONS_CONTACT,
                         flags_=["ambiguous_match"]), "ambiguous_match")
    if m.kind == "exact":
        r = m.records[0]
        ctx_["answered"] = [r["kb_id"]]
        if not corpus_verify_record(db, r, rel_id):                              # A5 for the reviewed path too
            return fixed("unavailable", "unavailable", "source_revoked_at_commit", rel_id)
        return done(_env("boundary" if r["answer_kind"] == "boundary" else "approved_faq", r["text"], rid, cid, release=rel_id,
                         claims=[{"text": r["text"], "span_ids": [s["span_id"] for s in r["sources"]]}],
                         span_ids=[s["span_id"] for s in r["sources"]], citations=_citations(db, r["sources"]),
                         # the contact form is offered only when the server can actually accept the request
                         actions=["offer_handoff"] if settings.handoff_enabled and titles.get(r["kb_id"]) in retrieval.CONTACT_TITLES else [],
                         flags_=[f"stage:{r['stage']}"]), "approved_faq")

    # A3/A4 -- generation: flag + kill switch + configured provider + budget + breaker, otherwise the approved fallback
    if not flags.effective_generation_db(settings, db):
        return _no_generation(m, titles, rid, cid, rel_id, done, fixed, "generation_disabled")
    if not gateway.configured:
        return fixed("unavailable", "unavailable", "provider_not_configured", rel_id)
    if session.generation_count >= settings.generation_budget_per_session:
        return fixed("unavailable", "unavailable", "generation_budget_exhausted", rel_id)
    ranked = retrieval.rank_for_generation(records, text)
    ctx, allowed, used = [], {}, {}
    for rec in ranked:
        for s in rec["sources"]:
            sp = db.get(Span, s["span_id"])
            if sp is None or sp.text_sha256 != s["text_sha256"]:       # stored span must still match the signed manifest
                continue
            if retrieval.is_instruction_like(sp.text):                 # untrusted data stays inert: never shown to the model
                continue
            ctx.append(SpanCtx(sp.span_id, sp.text))
            allowed[sp.span_id] = sp.text
            used[sp.span_id] = (rec, s)
    if not ctx:
        return _no_generation(m, titles, rid, cid, rel_id, done, fixed, "no_usable_spans")
    session.generation_count += 1
    try:
        draft = gateway.call(text, ctx)
    except ProviderError as e:
        if gateway.just_tripped:
            events.emit(db, "evidox.provider.degraded", "provider", {"provider_alias": settings.provider_id or "unset",
                        "degradation_category": "circuit_open"}, cid)
        return fixed("unavailable", "unavailable", "provider_" + ("timeout" if "timeout" in type(e).__name__.lower() else "error"), rel_id)
    v = verifier.verify(draft, allowed)
    if not v.ok:
        events.emit(db, "evidox.safety.intervention", rid, {"reason_code": v.reason, "rule_version": "VERIFIER-v1", "action": "answer_suppressed"}, cid)
        return fixed("unavailable", "unavailable", "verification_failed:" + v.reason, rel_id)
    span_ids = [sid for c in v.claims for sid in c["span_ids"]]
    if not corpus.recheck_at_commit(db, span_ids, rel_id):               # A5: source revoked (or release swapped) mid-generation
        return fixed("unavailable", "unavailable", "source_revoked_at_commit", rel_id)
    sources = [used[sid][1] for sid in span_ids]
    stages = {used[sid][0]["stage"] for sid in span_ids}
    note = next((STAGE_NOTE[k] for k in ("TARGET", "PLANNED", "PILOT") if k in stages), "")
    body = " ".join(c["text"] for c in v.claims) + note
    return done(_env("cited_answer", body, rid, cid, release=rel_id, claims=v.claims, span_ids=span_ids,
                     citations=_citations(db, sources), actions=[], flags_=["generated_verified"]), "cited_answer")


def _no_generation(m, titles, rid, cid, rel_id, done, fixed, reason):
    if m.kind == "weak":
        opts = [titles.get(r["kb_id"], r["kb_id"]) for r in m.records[:3]]
        return done(_env("clarify", TEXT["clarify"] + " " + " / ".join(opts), rid, cid, release=rel_id, actions=ACTIONS_CONTACT,
                         flags_=[reason, "weak_match"]), reason)
    return fixed("unavailable", "no_answer", reason, rel_id)


def corpus_verify_record(db, rec: dict, rel_id: str | None) -> bool:
    return corpus.recheck_at_commit(db, [s["span_id"] for s in rec["sources"]], rel_id)
