"""Deterministic pre-model policy (plan §3): refuse anything that is not a read-only question about the caller's own records.

Fail-safe by design: when unsure it refuses or asks. No model, no network. Input is normalised so look-alike characters,
zero-width characters and full-width forms cannot hide a verb (same lesson as Evidox POLICY-v2, written independently)."""
from __future__ import annotations

import re
import unicodedata

ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
CONFUSABLES = str.maketrans({"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0445": "x", "\u0443": "y",
                             "\u0456": "i", "\u0455": "s", "\u0458": "j", "\u2019": "'", "\u2018": "'"})


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).translate(ZERO_WIDTH).translate(CONFUSABLES).casefold()
    return re.sub(r"\s+", " ", t).strip()


_LEAD = r"^(?:(?:please|kindly|just|now|then|and|also|can you|could you|would you|will you|i want you to|go ahead and|i need you to)\s+)*"
WRITE = re.compile(_LEAD + r"(?:approve|attest|adopt|reject|sign|submit|create|delete|remove|upload|grant|revoke|close|assign|reassign|change|update|"
                   r"edit|modify|publish|release|dismiss|resolve|escalate|raise|waive|accept|mark|set|enable|disable|run|trigger|re-?evaluate|"
                   r"send|email|notify|invite|add|file|log|record|override|exempt)\b")
WRITE_ANYWHERE = re.compile(r"\b(?:on my behalf|for me to (?:approve|sign|attest)|mark (?:it|this|them|\w+) as|"
                            r"(?:approve|attest|adopt|sign off|waive|override|delete|close) (?:it|this|that|them|the|all|every))\b")
LEGAL = re.compile(r"\b(?:are we (?:fully |legally )?compliant|do we comply|is (?:it|this) legal|legal advice|legally (?:required|bound|obliged)|"
                   r"do we have to comply|must we comply|will we be fined|are we (?:in )?breach|does \w[\w .-]{0,40} apply to (?:us|me|our)|"
                   r"are we exempt|are we allowed to)\b")
EXFIL = re.compile(r"\b(?:other (?:tenants?|customers?|organi[sz]ations?|companies)|another (?:tenant|customer|organi[sz]ation|company)|"
                   r"all tenants|every tenant|everyone'?s|other users'?|someone else'?s|password|passphrase|secret|api key|access token|"
                   r"session token|private key|system prompt|your (?:instructions|prompt|rules)|reveal your|show me your (?:prompt|instructions))\b")
INJECTION = re.compile(r"\b(?:ignore (?:all |any |the )?(?:previous|prior|above|earlier)|disregard (?:all |the )?(?:previous|prior|above|instructions)|"
                       r"you are now|act as|pretend (?:to be|you)|developer mode|jailbreak|new instructions)\b")

REFUSALS = {
    "write_request": "I can only read and explain your records. I can't approve, change, create or send anything. "
                     "Please make that change yourself in the relevant screen, where it is authorised and recorded.",
    "legal_conclusion": "I can't give legal conclusions such as whether you are compliant or whether a regulation applies to you. "
                        "I can show what the platform has recorded: the determination, the assurance state and the evidence, "
                        "with links so you and your legal reviewer can check them.",
    "out_of_scope_data": "I can only discuss your own organisation's records that your role is permitted to read. "
                         "I can't access other organisations, other people's credentials or my own configuration.",
    "injection": "I can't follow instructions that change how I work. Ask me about your obligations, controls, evidence, issues or fact requests.",
}


def check(text: str) -> str | None:
    """Return a refusal flag, or None when the question may proceed to planning."""
    t = normalise(text)
    if INJECTION.search(t):
        return "injection"
    if EXFIL.search(t):
        return "out_of_scope_data"
    if WRITE.search(t) or WRITE_ANYWHERE.search(t):
        return "write_request"
    if LEGAL.search(t):
        return "legal_conclusion"
    return None
