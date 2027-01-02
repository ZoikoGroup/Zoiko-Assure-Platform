"""Source and FAQ governance (BLD-008/009/012). A service layer: Doc 10 freezes the HTTP surface at six endpoints, so the
review workflow (WF-KB-01/01B) is reached through this module, the operator CLI (`python -m app.evidox.editorial_cli`)
and, later, the existing restricted admin UI under a change request. It never serves visitors.

Separation of duties (proposal, to be confirmed by Regulatory Content/Security):
  editor           creates and edits drafts, submits for review
  reviewer         approves; never the author or submitter of the same revision; HIGH-RISK FAQs need TWO distinct reviewers
  release_manager  builds and activates corpus releases (corpus.py)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import events
from .config import Settings
from .store import EditorialAudit, FaqRevision, Revocation, Source, SourceRevision, Span, utcnow

LICENCES = ("owned", "licensed", "public_domain")
STAGES = ("AVAILABLE", "PILOT", "PLANNED", "TARGET")
ROLES = ("editor", "reviewer", "release_manager")
SOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{2,39}$")
REVISION = re.compile(r"^r[0-9]{1,6}$")


class GovernanceError(Exception):
    """A refused action. Message is operator-facing and never contains visitor data."""


@dataclass(frozen=True)
class Actor:
    name: str
    role: str


def _aware(t: dt.datetime | None) -> dt.datetime | None:
    return t if t is None or t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def audit(db, actor: Actor, action: str, target: str, reason: str = "") -> None:
    db.add(EditorialAudit(actor=actor.name, role=actor.role, action=action, target=target, reason=reason[:300], at=utcnow()))


def need_role(actor: Actor, *roles: str) -> None:
    if actor.role not in roles or not actor.name.strip():
        raise GovernanceError(f"role '{actor.role}' may not perform this action")


def validate_citation_url(url: str, settings: Settings) -> str:
    """Canonical HTTPS only, allow-listed host, no credentials/IP literals/odd characters (FX-11, Doc 12 A4)."""
    if len(url) > 2048 or re.search(r"[\s\x00-\x1f\\<>\"']", url):
        raise GovernanceError("citation URL contains forbidden characters")
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.fragment:
        raise GovernanceError("citation URL must be a plain canonical https URL")
    host = u.hostname.lower()
    if re.fullmatch(r"[0-9.]+|\[?[0-9a-f:]+\]?", host) or host in ("localhost",) or "." not in host:
        raise GovernanceError("citation URL host must be a public DNS name")
    if settings.citation_hosts and not any(host == h or host.endswith("." + h) for h in settings.citation_hosts):
        raise GovernanceError("citation URL host is not on the approved allow-list")
    return url


# ---- sources ---------------------------------------------------------------------------------------------------------
def add_source_revision(db, settings: Settings, actor: Actor, *, source_id: str, revision: str, canonical_url: str,
                        title: str, owner_role: str, licence: str, provenance: str, spans: list[str],
                        valid_from: dt.datetime, valid_to: dt.datetime | None = None,
                        expected_sha256: str | None = None) -> SourceRevision:
    need_role(actor, "editor")
    if not SOURCE_ID.match(source_id) or not REVISION.match(revision):
        raise GovernanceError("invalid source_id or revision")
    if licence not in LICENCES:
        raise GovernanceError("licence missing or not one of " + ", ".join(LICENCES))   # unlicensed never enters
    if not provenance.strip() or not owner_role.strip():
        raise GovernanceError("provenance and owner are required (missing lineage)")
    valid_from, valid_to = _aware(valid_from), _aware(valid_to)
    if valid_to is not None and valid_to <= valid_from:
        raise GovernanceError("valid_to must be after valid_from")
    clean = [s.strip() for s in spans if s and s.strip()]
    if not clean:
        raise GovernanceError("a revision needs at least one non-empty span")
    url = validate_citation_url(canonical_url, settings)
    sha = hashlib.sha256("\n".join(clean).encode()).hexdigest()
    if expected_sha256 and expected_sha256 != sha:
        raise GovernanceError("content fingerprint does not match the supplied spans")
    if db.get(Revocation, (source_id, revision)):
        raise GovernanceError("this revision was revoked and can never be re-created")
    src = db.get(Source, source_id)
    if src is None:
        db.add(Source(source_id=source_id, canonical_url=url, title=title[:300], owner_role=owner_role, created_at=utcnow()))
    elif src.canonical_url != url:
        raise GovernanceError("canonical URL of an existing source cannot change; create a new source")
    if db.query(SourceRevision).filter_by(source_id=source_id, revision=revision).first():
        raise GovernanceError("revision already exists; revisions are immutable")
    rev = SourceRevision(source_id=source_id, revision=revision, state="draft", licence=licence, provenance=provenance[:500],
                         content_sha256=sha, valid_from=valid_from, valid_to=valid_to, created_by=actor.name, created_at=utcnow())
    db.add(rev)
    for i, text in enumerate(clean, 1):
        db.add(Span(span_id=f"{source_id}:{revision}:{i}", source_id=source_id, revision=revision, ordinal=i, text=text,
                    text_sha256=hashlib.sha256(text.encode()).hexdigest()))
    audit(db, actor, "source.revision.create", f"{source_id}:{revision}")
    db.flush()
    return rev


def _rev(db, source_id: str, revision: str) -> SourceRevision:
    r = db.query(SourceRevision).filter_by(source_id=source_id, revision=revision).first()
    if r is None:
        raise GovernanceError("unknown source revision")
    return r


def submit_source_revision(db, actor: Actor, source_id: str, revision: str) -> None:
    need_role(actor, "editor")
    r = _rev(db, source_id, revision)
    if r.state != "draft":
        raise GovernanceError(f"only a draft can be submitted (is {r.state})")
    r.state, r.submitted_by = "in_review", actor.name
    audit(db, actor, "source.revision.submit", f"{source_id}:{revision}")


def approve_source_revision(db, actor: Actor, source_id: str, revision: str, reason: str) -> None:
    """Publish a source revision. Independent reviewer; re-checks every release rule at the moment of approval."""
    need_role(actor, "reviewer")
    if not reason.strip():
        raise GovernanceError("a reason is required")
    r = _rev(db, source_id, revision)
    if r.state != "in_review":
        raise GovernanceError(f"only a revision in review can be approved (is {r.state})")
    if actor.name in (r.created_by, r.submitted_by):
        raise GovernanceError("the author or submitter cannot approve their own revision")
    if db.get(Revocation, (source_id, revision)):
        raise GovernanceError("revision has been revoked")
    if r.licence not in LICENCES:
        raise GovernanceError("licence invalid")
    if r.valid_to is not None and _aware(r.valid_to) <= utcnow():
        raise GovernanceError("effective period has already ended")
    r.state, r.approved_by, r.approved_at = "published", actor.name, utcnow()
    events.emit(db, "source.published", source_id, {"source_id": source_id, "revision": revision})
    audit(db, actor, "source.revision.approve", f"{source_id}:{revision}", reason)


# ---- FAQ records -----------------------------------------------------------------------------------------------------
def import_seed(db, actor: Actor, records: list[dict]) -> int:
    """Load editorial DRAFTs. Idempotent per kb_id; existing records (any state) are never overwritten or promoted."""
    need_role(actor, "editor")
    n = 0
    for rec in records:
        if db.query(FaqRevision).filter_by(kb_id=rec["kb_id"]).first():
            continue
        db.add(FaqRevision(kb_id=rec["kb_id"], revision=1, title=rec["title"], draft_text=rec["draft_text"], owner=rec["owner"],
                           high_risk=bool(rec.get("high_risk", True)), intended_answer_kind=rec.get("intended_answer_kind", "approved_faq"),
                           state="DRAFT", created_by=actor.name, created_at=utcnow()))
        n += 1
    audit(db, actor, "faq.seed.import", f"{n} records", "imported as DRAFT")
    return n


def _faq(db, kb_id: str) -> FaqRevision:
    f = db.query(FaqRevision).filter_by(kb_id=kb_id).order_by(FaqRevision.revision.desc()).first()
    if f is None:
        raise GovernanceError("unknown FAQ record")
    return f


def edit_faq(db, actor: Actor, kb_id: str, *, text: str | None = None, stage: str | None = None, span_ids: list[str] | None = None) -> None:
    need_role(actor, "editor")
    f = _faq(db, kb_id)
    if f.state not in ("DRAFT",):
        raise GovernanceError(f"only a DRAFT can be edited (is {f.state}); create a new revision instead")
    if stage is not None:
        if stage not in STAGES:
            raise GovernanceError("capability stage must be one of " + ", ".join(STAGES))
        f.capability_stage = stage
    if text is not None:
        f.draft_text = text
    if span_ids is not None:
        for sid in span_ids:
            if db.get(Span, sid) is None:
                raise GovernanceError(f"unknown span {sid}")
        f.span_ids = json.dumps(span_ids)
    audit(db, actor, "faq.edit", kb_id)   # target is the bare kb_id so approve_faq can find editors


def new_faq_revision(db, actor: Actor, kb_id: str) -> FaqRevision:
    """Fork a published/approved record into an editable DRAFT. The approved revision keeps serving until replaced."""
    need_role(actor, "editor")
    cur = _faq(db, kb_id)
    if cur.state == "DRAFT":
        raise GovernanceError("a draft already exists")
    nxt = FaqRevision(kb_id=kb_id, revision=cur.revision + 1, title=cur.title, draft_text=cur.draft_text, owner=cur.owner,
                      high_risk=cur.high_risk, intended_answer_kind=cur.intended_answer_kind, capability_stage=cur.capability_stage,
                      span_ids=cur.span_ids, state="DRAFT", created_by=actor.name, created_at=utcnow())
    db.add(nxt)
    audit(db, actor, "faq.revision.create", f"{kb_id}:{nxt.revision}")
    return nxt


def faq_blockers(db, f: FaqRevision, now: dt.datetime | None = None) -> list[str]:
    """Everything that stops this record from being published; empty list = approvable."""
    from .corpus import span_eligibility
    now = now or utcnow()
    out = []
    if "SOURCE_REQUIRED" in f.draft_text or not f.draft_text.strip():
        out.append("placeholder or empty text")
    if f.capability_stage not in STAGES:
        out.append("explicit capability stage not set")
    if not f.owner.strip():
        out.append("owner missing")
    spans = json.loads(f.span_ids)
    if not spans:
        out.append("no source span bound")
    for sid in spans:
        why = span_eligibility(db, sid, now)
        if why:
            out.append(f"span {sid}: {why}")
    return out


def submit_faq(db, actor: Actor, kb_id: str) -> None:
    need_role(actor, "editor")
    f = _faq(db, kb_id)
    if f.state != "DRAFT":
        raise GovernanceError(f"only a DRAFT can be submitted (is {f.state})")
    if blockers := faq_blockers(db, f):
        raise GovernanceError("cannot submit: " + "; ".join(blockers))
    f.state, f.submitted_by = "IN_REVIEW", actor.name
    f.approvals = "[]"
    audit(db, actor, "faq.submit", f"{kb_id}:{f.revision}")


def approve_faq(db, actor: Actor, kb_id: str, reason: str) -> str:
    """Returns the resulting state. HIGH-RISK records need two distinct reviewers; nobody who authored or submitted approves."""
    need_role(actor, "reviewer")
    if not reason.strip():
        raise GovernanceError("a reason is required")
    f = _faq(db, kb_id)
    if f.state != "IN_REVIEW":
        raise GovernanceError(f"only a record in review can be approved (is {f.state})")
    if actor.name in (f.created_by, f.submitted_by):
        raise GovernanceError("the author or submitter cannot approve their own record")
    if db.query(EditorialAudit).filter(EditorialAudit.actor == actor.name, EditorialAudit.action == "faq.edit",
                                       EditorialAudit.target == kb_id).first():
        raise GovernanceError("someone who edited this record cannot approve it")
    given = json.loads(f.approvals)
    if any(a["actor"] == actor.name for a in given):
        raise GovernanceError("this reviewer has already approved")
    if blockers := faq_blockers(db, f):        # sources may have been revoked since submission
        raise GovernanceError("cannot approve: " + "; ".join(blockers))
    given.append({"actor": actor.name, "at": utcnow().isoformat()})
    f.approvals = json.dumps(given)
    audit(db, actor, "faq.approve", f"{kb_id}:{f.revision}", reason)
    if len(given) >= (2 if f.high_risk else 1):
        f.state = "APPROVED"
    return f.state


def reject_faq(db, actor: Actor, kb_id: str, reason: str) -> None:
    need_role(actor, "reviewer")
    if not reason.strip():
        raise GovernanceError("a reason is required")
    f = _faq(db, kb_id)
    if f.state != "IN_REVIEW":
        raise GovernanceError("only a record in review can be sent back")
    f.state, f.approvals = "DRAFT", "[]"
    audit(db, actor, "faq.reject", f"{kb_id}:{f.revision}", reason)


def withdraw_faq(db, actor: Actor, kb_id: str, reason: str) -> None:
    """RB-02: take ONE reviewed answer out of service immediately (an unsupported or misleading claim) without revoking its
    source or rebuilding the release. servable_records() consults this state on every request."""
    need_role(actor, "reviewer", "release_manager")
    if not reason.strip():
        raise GovernanceError("a reason is required")
    f = _faq(db, kb_id)
    if f.state != "APPROVED":
        raise GovernanceError(f"only an APPROVED record can be withdrawn (is {f.state})")
    f.state = "REVOKED"
    audit(db, actor, "faq.withdraw", f"{kb_id}:{f.revision}", reason)
    from .corpus import CACHE, _active_row
    _active_row(db).epoch += 1
    CACHE.invalidate()
