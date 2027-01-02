"""Claim verifier (BLD-015, Doc 12 §04). Schema validity is necessary but NOT sufficient: every material claim must be
supported by a current approved span of the pinned release, URLs must be manifest citations, and nothing model-origin is
rendered unless it passed. Any failed claim voids the whole draft (abstain), so a partial answer cannot mislead.
Support test (deterministic, lexical): >= 85% of the claim's content words (>= 3 of them) occur in the cited span and every
number in the claim occurs in the span. This is a floor, not a truth oracle: it is paired with human-approved sources
(D-03) and the Wave 5 golden-set/red-team suites."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .retrieval import tokens

URL = re.compile(r"(?i)(https?://|www\.|ftp://|javascript:|data:)\S*")
UNSAFE = re.compile(r"[<>\x00-\x08\x0b\x0c\x0e-\x1f]")
MAX_CLAIM = 600


@dataclass
class Verdict:
    ok: bool
    reason: str = ""
    claims: list[dict] | None = None


def supports(claim: str, span_text: str) -> bool:
    ct = tokens(claim)
    if len(set(ct)) < 3:
        return False
    st = set(tokens(span_text))
    covered = sum(1 for w in set(ct) if w in st)
    if covered / len(set(ct)) < 0.85:
        return False
    return all(n in span_text for n in re.findall(r"\d+(?:[.,]\d+)*", claim))


def verify(draft: list[dict], allowed_spans: dict[str, str]) -> Verdict:
    """draft: [{"text","span_id"}]; allowed_spans: span_id -> text for the spans that were put in front of the model."""
    if not isinstance(draft, list) or not draft or len(draft) > 5:
        return Verdict(False, "empty_or_oversized_draft")
    out = []
    for c in draft:
        if not isinstance(c, dict) or set(c) - {"text", "span_id"} or not isinstance(c.get("text"), str) or not isinstance(c.get("span_id"), str):
            return Verdict(False, "malformed_claim")
        text = " ".join(c["text"].split())
        if not text or len(text) > MAX_CLAIM:
            return Verdict(False, "claim_length")
        if UNSAFE.search(text):
            return Verdict(False, "unsafe_markup")
        if URL.search(text):
            return Verdict(False, "model_supplied_url")           # citations come only from the manifest
        span = allowed_spans.get(c["span_id"])
        if span is None:
            return Verdict(False, "span_not_in_context")
        if not supports(text, span):
            return Verdict(False, "claim_not_supported")
        out.append({"text": text, "span_ids": [c["span_id"]]})
    return Verdict(True, "", out)
