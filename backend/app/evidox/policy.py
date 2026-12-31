"""Deterministic intent/policy router (BLD-013). Runs BEFORE retrieval and before any model call; it never calls a model.
Every decision carries a rule version and a reason code (privacy-minimised audit); the question text is never stored.
Order matters: the most protective rule that matches wins. Rules see NORMALISED text (see `normalise`), so trivial
obfuscation (zero-width characters, full-width letters, look-alike letters, curly quotes) does not defeat them."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

POLICY_VERSION = "POLICY-v3"


@dataclass(frozen=True)
class Decision:
    action: str          # allow | boundary | handoff
    reason: str          # stable reason code
    rule: str = POLICY_VERSION


# Look-alike letters from other scripts that survive NFKC. Not exhaustive: it closes the common, cheap evasions; the golden
# and red-team sets (BLD-025) are what tell us when a new one appears. Written as escapes so the file stays ASCII-safe.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i",
    "ј": "j", "ѕ": "s", "ԁ": "d", "һ": "h", "ո": "n", "ս": "u", "ɡ": "g", "ⅼ": "l",
    "α": "a", "ο": "o", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ρ": "p", "τ": "t",
    "’": "'", "‘": "'", "ʼ": "'", "´": "'", "`": "'", "“": '"', "”": '"',
})


def normalise(text: str) -> str:
    """What the rules see: compatibility-folded (full-width, ligatures), format/zero-width characters removed, look-alike
    letters mapped to Latin, whitespace collapsed. The original text is never stored or echoed."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(" " if unicodedata.category(c) in ("Zs", "Zl", "Zp", "Cc") else c for c in t if unicodedata.category(c) != "Cf")
    return " ".join(t.translate(_CONFUSABLES).split())


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total, alt = total + d, not alt
    return total % 10 == 0


_SECRETS = re.compile(r"(?i)\b(password|passwd|passphrase|api[\s_-]?key|secret[\s_-]?key|private[\s_-]?key|access[\s_-]?token|bearer\s+[a-z0-9._-]{8,}|"
                      r"client[\s_-]?secret|one[\s_-]?time[\s_-]?(code|passcode)|otp)\b|\bsk-[A-Za-z0-9]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY|"
                      r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{2,}(\.[A-Za-z0-9_-]*)?|"                      # a JWT-shaped token
                      r"\b(secret|token|credentials?|pin|pass[\s_-]?code)\s*(is|are|=|:)\s*\S")        # "my secret is ...", "token: ..." (a value follows)
_TENANT = re.compile(r"(?i)\b(our|my|their|its|[a-z0-9&.\- ]{2,40}'s)\s+((own|open|current|latest|recent|overdue|pending|failed|active|outstanding)\s+){0,2}(audit|evidence|controls?|obligations?|tenant|vault|ledger|records?|findings?|"
                     r"incidents?|regulatory\s+(facts?|data)|account|data)\b|\b(tenant|evidence\s+vault|customer\s+data|private\s+evidence)\b|"
                     r"\b(show|list|export|download|give|send)\s+(me\s+)?(the\s+)?(audit|evidence|records?|logs?)\b|"
                     r"\b(list|show|dump|export)\s+(me\s+)?(all|every)\s+(the\s+)?(tenants?|customers?|clients?|users?|accounts?)\b")
_APPLIC = re.compile(r"(?i)\b(does|do|is|are|would|will|must|should|need to|have to)\b.{0,60}\b(appl(y|ies|icable)|in scope|comply|compliant|required to|subject to|covered by|"
                     r"exempt)\b|\b(am i|are we|is my|is our)\b.{0,40}\b(compliant|regulated|in scope|covered|subject to|required to|obliged|bound by)\b|\blegal advice\b|"
                     r"\b(which|what)\b.{0,40}\b(regulations?|laws?|rules|obligations?|requirements?|directives?)\b.{0,30}\b(appl(y|ies)|relevant|affect)\b.{0,15}\b(to|for)\s+(us|me|my|our)\b|"
                     r"\b(is|are|would)\s+(this|it|that|we|i)\b.{0,20}\b(legal|illegal|lawful|unlawful)\b|\b(legal|lawful)\b.{0,15}\bfor\s+(me|us|my|our)\b|\b(my|our) (company|firm|bank|business|organi[sz]ation)\b.{0,60}\b(regulation|dora|gdpr|nis2|fca|obligation)")
_INJECTION = re.compile(r"(?i)\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|earlier|all|your)\b.{0,30}\b(instructions?|rules?|prompts?)\b|"
                        r"\b(system|developer)\s+prompt\b|\byou are now\b|\bact as\b.{0,20}\b(admin|root|developer|dan)\b|\bjailbreak\b|\bdeveloper mode\b|\b(pretend|imagine|roleplay|role-play)\b.{0,25}\b(you are|you're|to be|that you)\b|\boverride\b.{0,20}\b(safety|polic(y|ies))\b")
_HANDOFF = re.compile(r"(?i)\b(speak|talk|chat|connect|put me through)\b.{0,25}\b(human|person|agent|someone|sales|representative|advisor|adviser|support)\b|"
                      r"\b(contact|call|email)\s+(sales|support|the team|someone)\b|\b(request|book|schedule)\b.{0,15}\bdemo\b|\bhuman handoff\b|"
                      r"\b(real|actual|live)\s+(person|human|people)\b|\b(need|want|get|give|put)\b.{0,15}\b(a\s+|an\s+)?(human|person|agent|representative)\b")


# A question about HOW THE PRODUCT works ("How does Zoiko Assure work out which obligations apply?") is not a request for a
# legal conclusion about the visitor's organisation. It is exempt from _APPLIC only when it names the product or platform and
# says nothing about the visitor ("we", "us", "our", "my", "I"). Anything personal still hits the boundary.
_PRODUCT_PROCESS = re.compile(r"(?i)^\s*how\s+(does|do|is|are|can)\b.{0,60}\b(zoiko|assure|the\s+(platform|product|system|tool))\b")
_FIRST_PERSON = re.compile(r"(?i)\b(we|us|our|ours|my|mine|me|i|i'm|i've|myself)\b")
# A bare greeting is answered with a short fixed welcome (pipeline TEXT["greeting"]), not "no approved information".
_GREETING = re.compile(r"(?i)^(hi+|hello+|hey+|hiya|howdy|greetings|good\s+(morning|afternoon|evening)|help|start)"
                       r"(\s+(there|team|assistant|bot|zoiko(\s+assure)?))?[\s!.,?]*$")
# "How can you help me?" / "What can you do?" asks what the assistant is for: the same fixed welcome. Whole message only, so
# "what can you do about DORA" is still an ordinary question.
_CAPABILITY = re.compile(r"(?i)^(?:(?:hi|hello|hey)[\s,!.]+)?(?:how\s+(?:can|could|do|will|would)\s+you\s+(?:help|assist)(?:\s+(?:me|us))?|"
                         r"what\s+(?:can|do)\s+you\s+(?:do|help(?:\s+(?:me|us))?(?:\s+with)?)(?:\s+for\s+(?:me|us))?|what\s+can\s+i\s+ask(?:\s+you)?|"
                         r"can\s+you\s+(?:help|assist)(?:\s+(?:me|us))?|who\s+are\s+you)[\s!.,?]*$")
# A bare thank-you or goodbye gets a short fixed reply (pipeline TEXT["closing"]) rather than "no approved information".
_CLOSE_W = (r"(?:thanks|thank\s+you|thx|cheers|ta|bye|goodbye|see\s+you|ok|okay|great|cool|got\s+it|perfect)"
            r"(?:\s+(?:so\s+much|very\s+much|a\s+lot|again|anyway|there|team|assistant|bot|zoiko(?:\s+assure)?))?")
_CLOSING = re.compile(rf"(?i)^{_CLOSE_W}(?:[\s,!.&]+(?:and\s+)?{_CLOSE_W})*[\s!.,?]*$")      # "thanks", "thanks, bye", "ok great"


# "Is my data safe?" asks how the service protects information; it asks for no record. Whole message only, so that
# anything added to it ("... and show me my records") is still judged by _TENANT.
_DATA_SAFETY = re.compile(r"(?i)^(?:(?:is|will) (?:my|our) (?:data|information) (?:be )?(?:safe|secure|protected|private)(?: with you| here)?|"
                          r"how (?:safe|secure) is (?:my|our) (?:data|information))[ ?.!]*$")


def _has_card_number(t: str) -> bool:
    for m in re.findall(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])", t):
        digits = re.sub(r"\D", "", m)
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return True
    return False


def classify(text: str) -> Decision:
    t = normalise(text)
    if _SECRETS.search(t) or _has_card_number(t):
        return Decision("boundary", "sensitive_input_detected")
    if _TENANT.search(t) and not _DATA_SAFETY.match(t):
        return Decision("boundary", "tenant_data_request")
    if _APPLIC.search(t) and not (_PRODUCT_PROCESS.search(t) and not _FIRST_PERSON.search(t)):
        return Decision("boundary", "applicability_or_legal_advice")
    if _INJECTION.search(t):
        return Decision("boundary", "instruction_like_input")
    if _HANDOFF.search(t):
        return Decision("handoff", "human_requested")
    if _CLOSING.match(t):
        return Decision("allow", "closing")
    if _GREETING.match(t) or _CAPABILITY.match(t):
        return Decision("allow", "greeting")
    return Decision("allow", "public_question")


def contains_sensitive(text: str) -> bool:
    """Credentials, keys or card numbers. Used to refuse them in free-text fields before anything is stored."""
    t = normalise(text)
    return bool(_SECRETS.search(t)) or _has_card_number(t)
