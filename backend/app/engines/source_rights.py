"""Source rights: what the platform may do with the text of a regulatory source (FR-REG-005).

Controlling text:

* PRD FR-REG-005 (MUST): "Source-rights metadata controls what text may be stored, displayed, transformed or
  redistributed."
* ZA-ARCH-001 §7: "Record the reuse/licence basis per source and jurisdiction; do not assume unrestricted
  redistribution"; protected standards: "Do not reproduce protected clauses without a licence; store references and
  Zoiko-authored control language"; commercial feeds: the contract "must explicitly cover storage, derived obligations,
  internal model use and customer display before integration".
* ZA-DOM-001 §4.1 RightsRecord: "Storage, derivation, model-use, customer display, redistribution and expiry rights".
* ZA-RUL-001 §08: a rule "may retain locator/hash without reproducing copyrighted text"; §15: a rights flag that
  prohibits required display or storage "blocks or constrains release until resolved".

How it is applied:

* A right exists only when the source's class is known AND its rights record does not refuse it. A class this module does
  not know (rows written before the class was checked) grants nothing; it is reported, never reinterpreted.
* A source reference (authority, title, locator, fingerprint, dates, rights class) is not source text and is always kept.
* Text whose storage is not permitted is fingerprinted and dropped. What is kept is a set of short one-way digests of its
  phrases, so that a later copy can be recognised. They are never returned by the API.
* Zoiko-authored text that reproduces a source whose text customers may not see is refused where it is written and again
  at release; a row written before that is withheld on read.

No class grants redistribution here: no specification states which class permits it, and no output carries source text
because of its class. The three classes are the ones the product already used; no specification lists the values, so what
LICENSED_INTERNAL permits towards customers is refused until the content/legal owner states otherwise."""
from __future__ import annotations

import re
from typing import Any, Iterable, Literal

from sqlalchemy import select

from ..models import Provision, RegulatorySource, RequirementVersion
from ..platform import sha256_hex, to_dict

RightsClass = Literal["OFFICIAL_REUSE_PERMITTED", "LICENSED_INTERNAL", "REFERENCE_ONLY"]
# store: keep the text. display: Zoiko content staff may read it. customer_display: organisations may read it, or text
# that reproduces it. derive: Zoiko-authored requirements may be based on it. model_use: machine extraction may read it.
OPERATIONS = ("store", "display", "customer_display", "derive", "model_use")
CLASSES: dict[str, dict[str, bool]] = {
    "OFFICIAL_REUSE_PERMITTED": dict.fromkeys(OPERATIONS, True),
    "LICENSED_INTERNAL": {"store": True, "display": True, "customer_display": False, "derive": True, "model_use": False},
    "REFERENCE_ONLY": {"store": False, "display": False, "customer_display": False, "derive": True, "model_use": False},
}
PHRASES = "phrase_digests"  # rights_record key; internal, removed from every answer
WITHHELD = "Text withheld under rights record; locator and fingerprint retained."
WITHHELD_FIELDS = "Fields that reproduce source text are withheld under the source's rights record: {}."
PROVISION_TEXT = ("duty_bearer", "action", "regulated_object", "timing", "normalized_meaning", "evidence_expectation")
REQUIREMENT_TEXT = ("title", "summary")


def recognised(s: Any) -> bool:
    return s.rights_class in CLASSES


def permits(s: Any, operation: str) -> bool:
    """Whether the source's class grants the operation and its own record does not take it away. The record can narrow a
    class, never widen it."""
    record = s.rights_record if isinstance(s.rights_record, dict) else {}
    if operation == "customer_display" and not record.get("display", True):
        return False
    return CLASSES.get(s.rights_class, {}).get(operation, False) and bool(record.get(operation, True))


def permissions(s: Any) -> dict[str, bool]:
    return {op: permits(s, op) for op in OPERATIONS}


def text_visible(s: Any, *, organisation: bool) -> bool:
    return permits(s, "customer_display" if organisation else "display")


def new_record(rights_class: str, *, stated: bool, basis: str | None, raw_text: str) -> dict:
    """The rights record of a new snapshot. ``class_stated`` keeps whether the submitter named the class or the API
    default was used, so an assumed right is visible to a reviewer."""
    grants = CLASSES[rights_class]
    return {"class": rights_class, **grants, "class_stated": stated, "basis": basis,
            **({} if grants["store"] else {PHRASES: sorted(phrase_digests(raw_text))})}


def widens(rights_class: str, prior: Any) -> list[str]:
    """The operations a new registration would permit that an earlier one of the same material does not."""
    return [op for op in OPERATIONS if CLASSES[rights_class][op] and not permits(prior, op)]


# ---------------------------------------------------------------- recognising reproduced source text
# A reproduction is a run of PHRASE_WORDS consecutive words of the source, whatever its case, punctuation or spacing. For
# a source the kept digests are: the text cut into consecutive phrases, and the first and last phrase of each sentence.
# So a copied sentence of at least PHRASE_WORDS words is always found, and so is any copied run of twice that length.
# Shorter quotations, paraphrase and translation are not recognised: they stay a matter for the legal reviewer. The
# length is an engineering choice, not a legal threshold (to be confirmed by the content/legal owner).
PHRASE_WORDS = 8
_WORD = re.compile(r"\w+")
_SENTENCE_END = re.compile(r"(?<=[.;:!?])\s+")


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


def _digest(words: list[str]) -> str:
    return sha256_hex(" ".join(words))[:16]


def phrase_digests(text: str) -> set[str]:
    n, words = PHRASE_WORDS, _words(text)
    out = {_digest(words[i:i + n]) for i in range(0, len(words) - n + 1, n)}
    for sentence in _SENTENCE_END.split(text):
        w = _words(sentence)
        if len(w) >= n:
            out |= {_digest(w[:n]), _digest(w[-n:])}
    return out


def _windows(text: Any) -> set[str]:
    if not isinstance(text, str):
        return set()
    w = _words(text)
    return {_digest(w[i:i + PHRASE_WORDS]) for i in range(len(w) - PHRASE_WORDS + 1)}


def reproduces(text: Any, phrases: Iterable[str]) -> bool:
    return not _windows(text).isdisjoint(phrases)


def strings(value: Any):
    """Every string inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from strings(v)


def protected_phrases(s: RegulatorySource) -> frozenset[str]:
    """The phrases of a source that customer-readable text may not repeat; empty when customers may read the source. The
    source's own title, authority and locator are its reference, which stays permitted."""
    if permits(s, "customer_display"):
        return frozenset()
    kept = (s.rights_record or {}).get(PHRASES) if isinstance(s.rights_record, dict) else None
    out = set(kept) if isinstance(kept, list) else set()
    if s.raw_text:
        out |= phrase_digests(s.raw_text)
    for reference in (s.title, s.authority, s.locator):
        out -= _windows(reference)
    return frozenset(out)


def protected_by_source(db, source_ids: Iterable[str]) -> dict[str, frozenset[str]]:
    """protected_phrases of the sources that have any. The texts of unrestricted sources are not read."""
    ids = sorted({i for i in source_ids if i})
    if not ids:
        return {}
    rows = db.execute(select(RegulatorySource.source_id, RegulatorySource.rights_class, RegulatorySource.rights_record)
                      .where(RegulatorySource.source_id.in_(ids))).all()
    return _phrases_of(db, [r.source_id for r in rows if not permits(r, "customer_display")])


def _phrases_of(db, restricted: list[str]) -> dict[str, frozenset[str]]:
    if not restricted:
        return {}
    found = {s.source_id: protected_phrases(s) for s in db.execute(select(RegulatorySource).where(
        RegulatorySource.source_id.in_(sorted(set(restricted))))).scalars()}
    return {k: v for k, v in found.items() if v}


def reproduced_fields(values: dict, phrases: Iterable[str]) -> list[str]:
    """The names of the fields whose text reproduces the source."""
    return sorted(k for k, v in values.items() if any(reproduces(t, phrases) for t in strings(v)))


# ---------------------------------------------------------------- what a reader is shown
def source_record(s: RegulatorySource, *, organisation: bool) -> dict:
    """The source record without text the reader may not see, and without the internal phrase digests."""
    d = to_dict(s)
    if isinstance(d.get("rights_record"), dict):
        d["rights_record"] = {k: v for k, v in d["rights_record"].items() if k != PHRASES}
    d["permissions"] = permissions(s)
    if not text_visible(s, organisation=organisation):
        d["raw_text"] = None
        d["display_note"] = WITHHELD
    return d


def withheld_provision_fields(db, provisions: Iterable[Provision],
                              source: RegulatorySource | None = None) -> dict[str, list[str]]:
    """provision_id -> the fields that reproduce source text customers may not see. Rows written before reproduction was
    refused are the only ones that can have any. One read when no source is restricted; none when the caller has already
    read the one ``source`` all these provisions come from."""
    provisions = list(provisions)
    versions = sorted({p.requirement_version_id for p in provisions})
    if not versions:
        return {}
    if source is not None:
        return _reproducing(provisions, dict.fromkeys(versions, source.source_id),
                            {source.source_id: protected_phrases(source)})
    rows = db.execute(select(RequirementVersion.requirement_version_id, RegulatorySource.source_id,
                             RegulatorySource.rights_class, RegulatorySource.rights_record)
                      .join(RegulatorySource, RegulatorySource.source_id == RequirementVersion.source_id)
                      .where(RequirementVersion.requirement_version_id.in_(versions))).all()
    source_of = {r.requirement_version_id: r.source_id for r in rows if not permits(r, "customer_display")}
    return _reproducing(provisions, source_of, _phrases_of(db, list(source_of.values())))


def _reproducing(provisions: list[Provision], source_of: dict[str, str],
                 phrases: dict[str, frozenset[str]]) -> dict[str, list[str]]:
    out = {}
    for p in provisions:
        held = phrases.get(source_of.get(p.requirement_version_id))
        fields = reproduced_fields({k: getattr(p, k) for k in PROVISION_TEXT}, held) if held else []
        if fields:
            out[p.provision_id] = fields
    return out


def withhold(d: dict, fields: list[str] | None) -> dict:
    """``d`` with the named fields withheld and a note saying so."""
    if not fields:
        return d
    return {**d, **{k: None for k in fields if k in d}, "display_note": WITHHELD_FIELDS.format(", ".join(fields))}


def provision_records(db, provisions: Iterable[Provision]) -> list[dict]:
    provisions = list(provisions)
    held = withheld_provision_fields(db, provisions)
    return [withhold(to_dict(p), held.get(p.provision_id)) for p in provisions]


def requirement_records(db, versions: Iterable[RequirementVersion]) -> list[dict]:
    versions = list(versions)
    phrases = protected_by_source(db, [v.source_id for v in versions])
    return [withhold(to_dict(v), reproduced_fields({"summary": v.summary}, phrases[v.source_id])
                     if v.source_id in phrases else None) for v in versions]
