"""Rule authoring, validation, golden vectors, shadow impact and signed release (ZA-RUL-001 §§10-17)."""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from .. import codes
from ..engines import applicability as appl
from ..engines import catalog, custody, keys, rules, selection
from ..engines.corrections import shadow_summary_for as _shadow_for
from ..models import (ApplicabilityEvaluation, AuditEvent, ContentRelease, ObligationDefinition, RuleDraft, RuleVersion,
                      Subject, new_id, utcnow)
from ..platform import audit, canonical_json, caused_by, digest, emit, next_record_seq, sha256_hex, to_dict
from ..security import CONTENT_READERS, DOSSIER_READ, READ, Ctx, authorize, system_scope

router = APIRouter(prefix="/rules")
CONTENT_STAFF = ("content_author", "content_peer_review", "content_legal_review", "content_release")


# ZA-RUL-001 §14 change classes (the only values a draft may carry; RUL §15 legal approval "approves interpretation and
# change classification"). The three below may be released without a shadow impact, but only while the executable is
# the one of the version they supersede, in force at the same times (publish): the class is the author's own statement and
# proves nothing. Every other value, including a stored value that is not a §14 class, always needs one (fail closed,
# RUL-REQ-020).
CHANGE_CLASSES = ("EDITORIAL_METADATA", "SOURCE_MAPPING", "EXECUTABLE_NON_OUTCOME", "EXECUTABLE_OUTCOME", "TEMPORAL",
                  "DEPENDENCY", "CORRECTION")
SHADOW_OPTIONAL_CHANGE_CLASSES = ("EDITORIAL_METADATA", "SOURCE_MAPPING", "EXECUTABLE_NON_OUTCOME")


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    obligation_definition_id: str
    # The two authoring formats the compiler implements (_compiled); any other value used to be stored and silently
    # compiled as AST (and exceeded catalog_rule_draft.authoring_mode, varchar(32), on PostgreSQL).
    authoring_mode: Literal["AST", "DECISION_TABLE"] = "AST"
    ast: dict | None = None
    decision_table: dict | None = None
    source_mappings: list = []
    golden_vectors: list = []
    valid_from: date
    valid_to: date | None = None
    change_class: Literal["EDITORIAL_METADATA", "SOURCE_MAPPING", "EXECUTABLE_NON_OUTCOME", "EXECUTABLE_OUTCOME",
                          "TEMPORAL", "DEPENDENCY", "CORRECTION"] = "EXECUTABLE_OUTCOME"

    @model_validator(mode="after")
    def _valid_period(self):
        # TIM-REQ-002: canonical half-open [valid_from, valid_to); an empty or inverted period is never effective and
        # would otherwise be signed into a release.
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be later than valid_from (a non-empty half-open valid period)")
        return self


def _compiled(d: RuleDraft) -> tuple[dict | None, list]:
    if d.authoring_mode == "DECISION_TABLE":
        if not d.decision_table:
            return None, [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "message": "decision_table missing"}]
        return rules.compile_decision_table(d.decision_table)
    if d.ast is None:
        return None, [{"code": "RUL_SCHEMA_INVALID", "severity": "ERROR", "message": "ast missing"}]
    return d.ast, []


def _validate(ctx: Ctx, d: RuleDraft, *, mappings: bool = True) -> dict:
    """Static validation of the draft's current content (ZA-RUL-001 §11 stages 1-8): rules.validate on the compiled AST
    and, with `mappings`, stage 2 "Reference resolution" of the draft's source mappings (catalog.
    draft_source_mapping_problems(release=False): the §08 fields, IDs, AST references, grounding, requirement version /
    provision existence and relationship, instrument and source fingerprint; whether the cited content is VERIFIED stays
    the publication gate's). Every issue is an ERROR (§18: "Blocks review/release"); a mapping issue
    keeps its RULE_SOURCE_MAPPING_* code and fields and lists the AST nodes citing the mapping. `mappings=False` is for
    the golden-vector workbench (a DRAFT "Can run sandbox vectors only", §10) and for publish, which runs the same
    mapping check as its own RELEASE_CONTENT_NOT_VERIFIED gate."""
    ast, dt_issues = _compiled(d)
    if ast is None:
        return {"ok": False, "issues": dt_issues, "error_count": len(dt_issues)}
    rep = rules.validate(ast, appl.load_fact_defs(ctx.db), appl.load_sets(ctx.db))
    # A row issue both report, once; a table limit the compiler already reported is not repeated by the AST check.
    dt_limits = {i.get("limit") for i in dt_issues if i.get("limit")}
    rep["issues"] = dt_issues + [i for i in rep["issues"] if i not in dt_issues and i.get("limit") not in dt_limits]
    if mappings:
        citing: dict[str, list] = {}
        for node, _ in catalog._walk(ast):
            own = node.get("source_mappings")
            for ref in own if isinstance(own, list) else ():
                if isinstance(ref, str):
                    citing.setdefault(ref, []).append(node.get("node_id"))
        for p in catalog.draft_source_mapping_problems(ctx.db, d, ast, release=False):
            node_ids = citing.get(p.get("source_mapping_id"), [])
            rep["issues"].append({"severity": "ERROR", "node_id": node_ids[0] if node_ids else None, **p,
                                  **({"node_ids": node_ids} if node_ids else {})})
        # §08 "the release tooling must show coverage and orphaned mappings": shown, never an issue here (whether an
        # orphaned mapping record blocks publication is an open content-governance decision).
        rep["source_mapping_coverage"] = catalog.coverage_of(ast, d.source_mappings)
    rep["error_count"] = sum(1 for i in rep["issues"] if i["severity"] == "ERROR")
    rep["ok"] = rep["error_count"] == 0
    rep["compiled_ast"] = ast
    rep["canonical_ast_hash"] = rules.ast_hash(ast, {s: appl.load_sets(ctx.db)[s]["hash"] for s in rep.get("set_refs", [])}) if rep["ok"] else None
    rep["validated_at"] = utcnow().isoformat()
    return rep


@router.get("/drafts")
def list_drafts(ctx: Ctx = Depends(authorize(*READ, *CONTENT_READERS))):
    out = []
    for d in ctx.db.execute(select(RuleDraft).order_by(RuleDraft.updated_at.desc(), RuleDraft.draft_id)).scalars():
        x = to_dict(d)
        x["obligation_definition"] = ctx.db.get(ObligationDefinition, d.obligation_definition_id).key
        x["shadow_report"] = _shadow_for(ctx.actor.tenant_id, d.shadow_report)  # cross-organisation counts (API-001 §17)
        out.append(x)
    return out


# ZA-API-001 §09 optimistic concurrency for the mutable rule draft (RUL §17 "PUT /rule-drafts/{id} Edit draft using
# optimistic revision"): "Response includes ETag; update requires If-Match. Stale revision -> 412 precondition_failed."
# "ETags are opaque quoted values derived from the server resource revision/representation ... Weak ETags are not used for
# concurrency-sensitive mutations." If-Match is evaluated as RFC 9110 §13.1.1 defines it. A request without If-Match is
# answered as before: the frontend's edits send none yet, so the header is not required here (TASK-051).
_ETAG = r'(W/)?("[\x21\x23-\x7e\x80-\xff]*")'
_ETAG_LIST = re.compile(rf"[ \t]*(?:{_ETAG}[ \t]*)?(?:,[ \t]*(?:{_ETAG}[ \t]*)?)*")
IfMatch = Annotated[str | None, Header(alias="If-Match")]


def _etag(d: RuleDraft) -> str:
    """The draft's current strong entity-tag: its identity and revision (every content edit is a new revision)."""
    return f'"{d.draft_id}.{d.revision}"'


def _answer_etag(response: Response | None, d: RuleDraft) -> None:
    """Sets the ETag on the HTTP response. The handlers take `response` after `ctx` and default it to None, so the
    in-process calls the race tests make (handler(draft_id, body, ctx)) keep working; they have no response to set."""
    if response is not None:
        response.headers["ETag"] = _etag(d)


def _if_match_holds(value: str, current: str) -> bool:
    """RFC 9110 §13.1.1: "*" holds for an existing draft; a list of entity-tags holds if one matches the current one under
    the strong comparison (a weak tag never does); any other value holds false."""
    if value.strip(" \t") == "*":
        return True
    if not _ETAG_LIST.fullmatch(value):
        return False
    return any(not weak and tag == current for weak, tag in re.findall(_ETAG, value))


def _precondition_failed(d: RuleDraft) -> JSONResponse:
    """ZA-API-001 §09 "Conflict detail" (RFC 9457 problem details). Its request_id is not given: no request identifier
    exists in this API yet (X-Assure-Request-Id, §04, is not implemented), and none is invented here."""
    etag = _etag(d)
    return JSONResponse(status_code=412, media_type="application/problem+json", headers={"ETag": etag}, content={
        "type": "https://api.zoikoassure.com/problems/precondition-failed", "title": "Resource revision changed",
        "status": 412, "code": "precondition_failed", "resource_id": d.draft_id, "current_etag": etag})


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: str, ctx: Ctx = Depends(authorize(*READ, *CONTENT_READERS)), response: Response = None):
    d = ctx.db.get(RuleDraft, draft_id)
    if not d:
        raise HTTPException(404)
    _answer_etag(response, d)
    x = to_dict(d)
    x["obligation_definition"] = ctx.db.get(ObligationDefinition, d.obligation_definition_id).key
    x["shadow_report"] = _shadow_for(ctx.actor.tenant_id, d.shadow_report)  # cross-organisation counts (API-001 §17)
    x["compiled_ast"], _ = _compiled(d)
    return x


def _refuse_draft_content(ctx: Ctx, body: DraftIn) -> None:
    """The refusals every write of a draft's content makes, creation and edit alike, before anything is written: the
    obligation definition must exist (404, never a database integrity error surfacing as a 500), and FIRST_MATCH table
    semantics are prohibited (RUL-REQ-012; the compiler refuses them too, RUL_PROHIBITED_CONSTRUCT). A draft may not
    repeat protected wording of the sources it rests on: organisations can read drafts (FR-REG-005, RUL §08). Nor may it
    state anything the rule language does not have (422 with the validation issues; rules.draft_schema_problems)."""
    odef = ctx.db.get(ObligationDefinition, body.obligation_definition_id)
    if not odef:
        raise HTTPException(404, "obligation definition")
    if body.decision_table and body.decision_table.get("table_mode") == "FIRST_MATCH":
        raise HTTPException(422, "FIRST_MATCH is prohibited (RUL-REQ-012)")
    catalog.refuse_reproduction_in_rule(ctx.db, odef, body.source_mappings, {
        "ast": body.ast, "decision_table": body.decision_table, "golden_vectors": body.golden_vectors})
    problems = rules.draft_schema_problems(body.ast, body.decision_table, body.golden_vectors)
    if problems:
        raise _validation_refusal({"ok": False, "issues": problems, "error_count": len(problems)},
                                  "The rule does not conform to the rule schema", 422)


def _supersedes_for(ctx: Ctx, odef_id: str) -> str | None:
    """The RuleVersion a draft for this obligation definition supersedes: the definition's highest version, or none.
    Creation records it; an edit that moves the draft to another definition records it again the same way, so the draft
    never names a version of the definition it left (the rule page diffs the draft against this version)."""
    cur = ctx.db.execute(select(RuleVersion).where(RuleVersion.obligation_definition_id == odef_id)
                         .order_by(RuleVersion.version.desc())).scalars().first()
    return cur.rule_version_id if cur else None


@router.post("/drafts")
def create_draft(body: DraftIn, ctx: Ctx = Depends(authorize("content_author", platform=True)),
                 response: Response = None):
    _refuse_draft_content(ctx, body)
    d = RuleDraft(**body.model_dump(), author_id=ctx.actor.actor_id)
    d.supersedes_rule_version_id = _supersedes_for(ctx, body.obligation_definition_id)
    ctx.db.add(d)
    ctx.db.flush()
    emit(ctx.db, event_type="rule.draft_created", aggregate_type="RuleDraft", aggregate_id=d.draft_id,
         payload={"obligation_definition_id": d.obligation_definition_id, "author": ctx.actor.actor_id})
    ctx.db.commit()
    _answer_etag(response, d)
    return to_dict(d, include_restricted=("shadow_report",))  # platform route: content staff only (L2)


@router.put("/drafts/{draft_id}")
def update_draft(draft_id: str, body: DraftIn, ctx: Ctx = Depends(authorize("content_author", platform=True)),
                 response: Response = None, if_match: IfMatch = None):
    # Locked like the approvals: an edit and an approval are ordered, so the review reset below always sees, and clears,
    # an approval committed just before it (unlocked, the reset could miss it and leave an approval of older content).
    d = _locked_draft(ctx, draft_id)
    if d.status in ("PUBLISHED", "RELEASE_READY"):
        raise HTTPException(409, "Frozen artifact; create a new draft")
    # The precondition, read under the row lock (a concurrent edit with the same tag waits, then sees the new revision):
    # after the checks that need no request content, just before the content is processed (RFC 9110 §13.2.1).
    if if_match is not None and not _if_match_holds(if_match, _etag(d)):
        return _precondition_failed(d)  # nothing written; the transaction ends with the request
    _refuse_draft_content(ctx, body)  # the same refusals as creation, before the draft is changed
    retargeted = body.obligation_definition_id != d.obligation_definition_id
    for k, v in body.model_dump().items():
        setattr(d, k, v)
    if retargeted:  # derived as creation derives it; an edit within the same definition keeps the recorded version
        d.supersedes_rule_version_id = _supersedes_for(ctx, d.obligation_definition_id)
    d.revision += 1
    # RUL §17 "Each save creates auditable draft revision": who wrote it, which the approvals and the release ask (_writers).
    audit(ctx.db, action=DRAFT_EDIT, object_type="RuleDraft", object_id=draft_id, actor=ctx.actor, prior=d.status,
          new="DRAFT", reason=f"revision {d.revision}")
    d.status = "DRAFT"  # any edit invalidates prior review/test approvals
    d.peer_reviewer_id = d.legal_reviewer_id = None
    d.validation_report = d.vector_report = d.shadow_report = None
    d.updated_at = utcnow()
    ctx.db.commit()
    _answer_etag(response, d)
    return to_dict(d, include_restricted=("shadow_report",))  # platform route: content staff only (L2)


@router.post("/drafts/{draft_id}/validate")
def validate(draft_id: str, ctx: Ctx = Depends(authorize("content_author", platform=True))):
    # Locked like edits, review and publish, so the status read below is the committed one (a validation racing a
    # publication waits for it). RUL §10: PUBLISHED is immutable and RELEASE_READY frozen; a validation of either reports
    # on the content as it stands today and never moves it back to an editable state (VALIDATION_FAILED -> DRAFT).
    d = _locked_draft(ctx, draft_id)
    rep = _validate(ctx, d)
    if d.status in ("PUBLISHED", "RELEASE_READY"):
        return rep
    d.validation_report = rep
    if not rep["ok"]:
        d.status = "VALIDATION_FAILED"
        emit(ctx.db, event_type="rule.validation_failed", aggregate_type="RuleDraft", aggregate_id=draft_id,
             payload={"errors": [i["code"] for i in rep["issues"] if i["severity"] == "ERROR"]})
    elif d.status == "VALIDATION_FAILED":
        d.status = "DRAFT"
    ctx.db.commit()
    return rep


@router.post("/drafts/{draft_id}/test")
def test_vectors(draft_id: str, ctx: Ctx = Depends(authorize("content_author", platform=True))):
    # Locked like edits, validation and review (RUL §17 "Results linked to draft revision"): the revision tested is the
    # revision the report is stored on. An edit committed first is tested; an edit that comes later waits, then clears
    # the report with the other reviews (RUL §10 "edits create new draft revision and invalidate approvals/tests").
    # RUL §10: PUBLISHED is immutable and RELEASE_READY frozen; as validate, a test of either reports on the content as
    # it stands today and stores nothing.
    d = _locked_draft(ctx, draft_id)
    rep = _validate(ctx, d, mappings=False)
    if not rep["ok"]:
        raise _validation_refusal(rep, "Validation errors block the vector run", 422)
    vr = rules.run_golden_vectors(rep["compiled_ast"], d.golden_vectors, appl.load_fact_defs(ctx.db), appl.load_sets(ctx.db))
    # RUL §17 /test: "Results linked to draft revision/evaluator build". The report names its evaluator_build; it also
    # names the revision it ran on, under the name the sandbox uses (draft_revision), whether stored or only returned.
    vr = {**vr, "draft_revision": d.revision}
    if d.status in ("PUBLISHED", "RELEASE_READY"):
        return vr
    d.vector_report = vr
    ctx.db.commit()
    return vr


class SandboxIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    facts: dict
    # No default (RUL §13 / WF-RUL-04: the time perspective is explicit): an omitted one is refused by the fixture check
    # in sandbox() exactly as a golden vector without one is, never replaced by an assumed date.
    effective_at: str | None = None


@router.post("/drafts/{draft_id}/sandbox")
def sandbox(draft_id: str, body: SandboxIn, ctx: Ctx = Depends(authorize(*CONTENT_STAFF, platform=True))):
    """Run the exact draft artifact on synthetic fixtures only (WF-RUL-04); no customer data access. Nothing is written.
    A draft over a ZA-RUL-001 §11 complexity limit fails validation (422); should the runtime guard still refuse it,
    the answer is the structured RUL-REQ-029 refusal (EVALUATOR_UNAVAILABLE / RUL_RESOURCE_LIMIT), never an outcome."""
    d = ctx.db.get(RuleDraft, draft_id)
    if d is None:
        raise HTTPException(404, "rule draft not found")
    rep = _validate(ctx, d, mappings=False)
    if not rep["ok"]:
        raise _validation_refusal(rep, "Validation errors block the sandbox run", 422)
    over = rules.resource_limit_violations(rep["compiled_ast"])
    if over:  # before any vector or fixture is evaluated
        raise appl.draft_resource_limit_refusal(d.draft_id, d.revision, over)
    # The fixture is checked as a golden vector's input is (RUL §13 "Typed inputs or deliberate UNKNOWN reason"): a
    # malformed one is refused before it is evaluated, never run with an implicit coercion or a 500.
    fixture = {"facts": body.facts, "expected_outcome": "APPLIES",
               **({"effective_at": body.effective_at} if body.effective_at is not None else {})}
    problems = rules.vector_input_problems(fixture, appl.load_fact_defs(ctx.db))
    if problems:
        raise HTTPException(422, {"error": problems[0]["code"], "message": "Malformed sandbox fixture",
                                  "validation": {"ok": False, "issues": problems, "error_count": len(problems)}})
    vr = rules.run_golden_vectors(rep["compiled_ast"], [{"vector_id": "sandbox", "facts": body.facts,
                                                         "effective_at": body.effective_at, "expected_outcome": "APPLIES"}],
                                  appl.load_fact_defs(ctx.db), appl.load_sets(ctx.db))
    facts = {}
    for k, v in body.facts.items():
        facts[k] = {"known": False, "reason": v["unknown"]} if isinstance(v, dict) and "unknown" in v else \
            {"known": True, "value": v, "revision_id": "synthetic"}
    try:
        out = rules.evaluate(rep["compiled_ast"], facts,
                             {k: x["data_type"] for k, x in appl.load_fact_defs(ctx.db).items()},
                             appl.load_sets(ctx.db), {"effective_at": body.effective_at})
    except rules.RuleResourceLimitError as e:  # the evaluator's own guard (RUL-REQ-029)
        raise appl.draft_resource_limit_refusal(d.draft_id, d.revision, e.violations) from None
    except rules.RuleError as e:  # invariant breach: a content error, never an outcome (as appl.evaluate)
        raise HTTPException(500, {"error": e.code, "message": e.message, "node_id": e.node_id}) from None
    return {**out, "evaluator_build": codes.EVALUATOR_BUILD, "draft_revision": d.revision, "vector_probe": vr["results"][0]}


@router.post("/drafts/{draft_id}/submit-review")
def submit_review(draft_id: str, ctx: Ctx = Depends(authorize("content_author", platform=True))):
    # Locked like edits and approvals: the content validated here is the content that enters review (rule.review_requested
    # "Exact revision frozen for reviewer"); an edit committing in between would otherwise enter review unvalidated.
    d = _locked_draft(ctx, draft_id)
    # RUL §10: PUBLISHED is immutable (and RELEASE_READY frozen), as update_draft already refuses; §16: no role modifies
    # a published rule. Re-entering review would let the same draft publish a second RuleVersion on the shadow report and
    # peer approval it was first released with.
    if d.status in ("PUBLISHED", "RELEASE_READY"):
        raise HTTPException(409, "Frozen artifact; create a new draft")
    rep = _validate(ctx, d)
    d.validation_report = rep
    if not rep["ok"]:
        d.status = "VALIDATION_FAILED"  # §10: "Static/type/lint error; cannot advance"
        ctx.db.commit()
        raise _validation_refusal(rep, "Validation errors block review")
    vr = rules.run_golden_vectors(rep["compiled_ast"], d.golden_vectors, appl.load_fact_defs(ctx.db), appl.load_sets(ctx.db))
    # The stored report names the revision it ran on, as /test's does (draft_revision): the draft row is locked and re-read
    # above, so this is the revision of exactly the content just evaluated. The refusal below returns the same report.
    vr = {**vr, "draft_revision": d.revision}
    d.vector_report = vr
    if not vr["all_passed"] or vr["missing_mandatory_classes"]:
        ctx.db.commit()
        raise HTTPException(409, {"error": "RUL_GOLDEN_FAILURE", "vectors": vr})
    d.status = "IN_REVIEW"
    emit(ctx.db, event_type="rule.review_requested", aggregate_type="RuleDraft", aggregate_id=draft_id,
         payload={"revision": d.revision, "ast_hash": rep["canonical_ast_hash"]})
    ctx.db.commit()
    return to_dict(d, include_restricted=("shadow_report",))  # platform route: content staff only (L2)


def _locked_draft(ctx: Ctx, draft_id: str) -> RuleDraft:
    """The draft row, locked and re-read (as publish does): a concurrent edit commits before this read or waits until
    this transaction ends, so what is validated below is exactly what the approval is recorded against."""
    d = ctx.db.execute(select(RuleDraft).where(RuleDraft.draft_id == draft_id).with_for_update()
                       .execution_options(populate_existing=True)).scalars().first()
    if d is None:
        raise HTTPException(404, "rule draft not found")
    return d


DRAFT_EDIT = "rule.draft_edit"


def _writers(ctx: Ctx, d: RuleDraft) -> list[str]:
    """Everybody who wrote the draft, its creator first, then its editors in the order of their first edit: none of them
    may approve or release it (RUL §16 "distinct author/reviewer/release authorities"), also where a later edit replaced
    what they wrote. Read from the audit log, which nobody can alter. A draft with an edit that was not recorded (made
    before edits were) is refused: nobody can be shown to be independent of it (RUL-REQ-020 fail closed)."""
    editors = ctx.db.execute(select(AuditEvent.actor_id).where(
        AuditEvent.tenant_id.is_(None), AuditEvent.object_type == "RuleDraft", AuditEvent.object_id == d.draft_id,
        AuditEvent.action == DRAFT_EDIT).order_by(AuditEvent.record_seq)).scalars().all()
    if len(editors) != d.revision - 1:
        raise HTTPException(409, {"error": "DRAFT_AUTHORSHIP_UNKNOWN",
                                  "message": "Not every edit of this draft is on record, so its reviewers cannot be shown "
                                             "to be independent of its authors (ZA-RUL-001 §16). Create a new draft."})
    return list(dict.fromkeys([d.author_id, *editors]))


def _require_valid_for_approval(ctx: Ctx, d: RuleDraft, stage: str) -> None:
    """Revalidate the draft's current content before an approval (ZA-RUL-001 §10: VALIDATION_FAILED "cannot advance";
    the Qualified Legal Reviewer may not "Bypass technical validation"). The draft's status, stored validation report
    and earlier approvals prove nothing about its current content: an IN_REVIEW draft may have been validated by an
    older validator (e.g. before inherits_mapping stopped counting as a mapping, RUL-REQ-008, or before source mappings
    were resolved at review). Same static validation as validate, submit-review and shadow (_validate: the AST and the
    §11 stage 2 source-mapping resolution); a refusal writes nothing and lists every issue with the node_id and, for a
    mapping, the source_mapping_id it concerns."""
    rep = _validate(ctx, d)
    if not rep["ok"]:
        raise _validation_refusal(rep, f"Validation errors block {stage}")


def _validation_refusal(rep: dict, message: str, status: int = 409) -> HTTPException:
    """The one answer to a rule that does not validate, whatever the request: {"error": the first ERROR's code (ZA-RUL-001
    §18 RUL_* or a RULE_SOURCE_MAPPING_* code), "message", "validation": the full report, each issue
    with its node_id / source_mapping_id}."""
    errors = [i for i in rep["issues"] if i["severity"] == "ERROR"]
    return HTTPException(status, {"error": errors[0]["code"], "message": message, "validation": rep})


@router.post("/drafts/{draft_id}/peer-approve")
def peer_approve(draft_id: str, ctx: Ctx = Depends(authorize("content_peer_review", human=True, platform=True))):
    # A named HUMAN reviewer, as legal approval and publication require (RUL-REQ-021 and the §10 role table: the AI
    # Assistant may not approve). AGENT actors were already refused by every route guard; human=True also refuses the
    # other non-human principal types (SERVICE, SIGNED_CONTENT, EXTERNAL_AUDITOR) that could hold the role.
    d = _locked_draft(ctx, draft_id)
    if d.status != "IN_REVIEW":
        raise HTTPException(409, "Draft not in review")
    if ctx.actor.actor_id in _writers(ctx, d):
        raise HTTPException(403, "Separation of duties: author cannot peer-approve")
    _require_valid_for_approval(ctx, d, "peer approval")
    d.peer_reviewer_id = ctx.actor.actor_id
    ctx.db.commit()
    return to_dict(d, include_restricted=("shadow_report",))  # platform route: content staff only (L2)


@router.post("/drafts/{draft_id}/legal-approve")
def legal_approve(draft_id: str, ctx: Ctx = Depends(authorize("content_legal_review", human=True, platform=True))):
    d = _locked_draft(ctx, draft_id)
    if d.status != "IN_REVIEW" or not d.peer_reviewer_id:
        raise HTTPException(409, "Requires IN_REVIEW with peer approval")
    if ctx.actor.actor_id in (*_writers(ctx, d), d.peer_reviewer_id):
        raise HTTPException(403, "Separation of duties")
    _require_valid_for_approval(ctx, d, "legal approval")
    d.legal_reviewer_id = ctx.actor.actor_id
    d.status = "VERIFIED"
    emit(ctx.db, event_type="rule.verified", aggregate_type="RuleDraft", aggregate_id=draft_id, payload={"revision": d.revision})
    audit(ctx.db, action="rule.legal_approve", object_type="RuleDraft", object_id=draft_id, actor=ctx.actor,
          prior="IN_REVIEW", new="VERIFIED")
    ctx.db.commit()
    return to_dict(d, include_restricted=("shadow_report",))  # platform route: content staff only (L2)


def _superseded_version(db, odef_id: str) -> RuleVersion | None:
    """The version a release of this definition supersedes (manifest "supersedes"): its highest version. Two rows sharing
    the highest number are refused, never one named by row order (selection.highest_version; DAT-REQ-010)."""
    return selection.highest_version(db.execute(select(RuleVersion).where(
        RuleVersion.obligation_definition_id == odef_id)).scalars(), selection="rule_version_latest")


def _executable_hash(rep: dict, sets: dict) -> str:
    """The executable artifact hash a release stores and signs (ZA-RUL-001 §12 hash input, rules.ast_hash) for a
    validation report's compiled AST: canonical AST, schema and operator-set versions, referenced set hashes."""
    return rules.ast_hash(rules.canonicalize(rep["compiled_ast"]), {s: sets[s]["hash"] for s in rep["set_refs"]})


@router.post("/drafts/{draft_id}/shadow")
def shadow(draft_id: str, ctx: Ctx = Depends(authorize("content_author", "content_release", "content_legal_review",
                                                        platform=True))):
    """Home-cell shadow execution; content ops receive aggregate buckets only (FR-APP-006).

    Row-locked like edits, approvals and publish (RUL §16: "any edit invalidates approvals/tests"): an edit waits for
    the run and then discards its report, and a publication waits and releases with it. Unlocked, a report computed on
    one revision could be stored on the next, or replace the one a release was already signed with."""
    d = _locked_draft(ctx, draft_id)
    if d.status not in ("VERIFIED", "IN_REVIEW"):
        raise HTTPException(409, "Shadow requires a reviewed candidate")
    rep = _validate(ctx, d)
    if not rep["ok"]:  # §15: only a candidate that passes static validation (incl. source completeness) is shadowed
        raise _validation_refusal(rep, "Validation errors block shadow impact")
    odef = ctx.db.get(ObligationDefinition, d.obligation_definition_id)
    try:
        with system_scope(ctx.db, "shadow impact — aggregate buckets only"):
            d.shadow_report = appl.shadow_impact(ctx.db, odef=odef, candidate_ast=rep["compiled_ast"],
                                                 candidate_required=rep["required_facts"]) | {"completed_at": utcnow().isoformat()}
    except rules.RuleResourceLimitError as e:  # refused before any subject's facts are read (RUL-REQ-029)
        raise appl.draft_resource_limit_refusal(d.draft_id, d.revision, e.violations) from None
    # What this comparison was of (ZA-APP-001 §10 step 3 "Compare current released outcome vs candidate outcome"): the
    # executable evaluated and the version then latest released, which a release of this draft would supersede.
    # Publication accepts the report only while both still hold (see publish).
    prev = _superseded_version(ctx.db, d.obligation_definition_id)
    d.shadow_report = {**d.shadow_report, "basis": {
        "executable_ast_hash": _executable_hash(rep, appl.load_sets(ctx.db)),
        "superseded_rule_version_id": prev.rule_version_id if prev else None}}
    # A reference to the report, never the report: it is content-staff only (ZA-EVT-001 §15 "aggregate result ref").
    emit(ctx.db, event_type="rule.shadow_completed", aggregate_type="RuleDraft", aggregate_id=draft_id,
         payload={"revision": d.revision, "report_hash": digest(d.shadow_report)})
    ctx.db.commit()
    return d.shadow_report


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # API-REQ-014: unknown fields are refused
    # API-REQ-033: the parser enforces the column size (catalog_content_release.label is varchar(64)), so an over-long
    # label is a 422 before anything is written, not a database error inside the publication transaction after the rule
    # version was written and the manifest signed (and not a silently stored over-long value on SQLite).
    label: str = Field(max_length=64)
    changelog: str
    # ZA-RUL-001 WF-RUL-03: "Correction classification requires explicit correction reason/notice plan". Required for a
    # CORRECTION release, refused for any other; it is signed into the release manifest (the customer correction notice).
    correction_reason: str | None = Field(default=None, max_length=2000)


@router.post("/drafts/{draft_id}/publish")
def publish(draft_id: str, body: PublishIn, ctx: Ctx = Depends(authorize("content_release", human=True, platform=True))):
    """Fail-closed publication gates + signed ContentRelease (§15).

    A CORRECTION release is the customer correction notice (PRD-001 §12, FR-WRK-003, GLS-001): it must correct an
    existing published release of the same obligation definition and state its reason, both signed into the manifest.
    The corrected release is never modified (WRK-REQ-043)."""
    # Row-locked and re-read: two concurrent publications of one draft serialise here, and the second sees PUBLISHED.
    d = ctx.db.execute(select(RuleDraft).where(RuleDraft.draft_id == draft_id).with_for_update()
                       .execution_options(populate_existing=True)).scalars().first()
    if d is None:
        raise HTTPException(404, "rule draft not found")
    if d.status != "VERIFIED":
        raise HTTPException(409, "Only VERIFIED drafts can be released")
    is_correction = d.change_class == "CORRECTION"
    correction_reason = (body.correction_reason or "").strip()
    if is_correction and not correction_reason:
        raise HTTPException(422, {"error": "CORRECTION_REASON_REQUIRED",
                                  "message": "A CORRECTION release needs correction_reason (ZA-RUL-001 WF-RUL-03)."})
    if not is_correction and body.correction_reason is not None:
        raise HTTPException(422, {"error": "CORRECTION_REASON_NOT_APPLICABLE",
                                  "message": f"correction_reason applies only to CORRECTION releases, not {d.change_class}."})
    author, *editors = _writers(ctx, d)
    if ctx.actor.actor_id in (author, *editors, d.peer_reviewer_id, d.legal_reviewer_id):
        raise HTTPException(403, "Separation of duties: release manager must be distinct")
    rep = _validate(ctx, d, mappings=False)  # the mappings are checked below, as the RELEASE_CONTENT_NOT_VERIFIED gate
    if not rep["ok"]:
        missing = [i["message"] for i in rep["issues"] if i.get("code") == "RUL_SET_REF_INVALID"]
        if missing:
            raise HTTPException(409, {"error": "SET_VERSION_MISSING", "message": missing[0]})
        lossy = next((i for i in rep["issues"] if i.get("code") == "RUL_DECIMAL_CANONICALIZATION_LOSS"), None)
        if lossy:  # owner decision: DECIMAL precision-loss guard (its own code, as SET_VERSION_MISSING above)
            raise HTTPException(409, {"error": "RUL_DECIMAL_CANONICALIZATION_LOSS", "node_id": lossy["node_id"],
                                      "message": lossy["message"]})
        raise _validation_refusal(rep, "Validation failure blocks publication")
    # Owner decision "canonicalized-AST golden-vector verification": the mandatory vectors run on the canonical AST that
    # is stored, hashed and signed below (this one object, never re-derived), so the release is the artifact that passed.
    canon = rules.canonicalize(rep["compiled_ast"])
    vr = rules.run_golden_vectors(canon, d.golden_vectors, appl.load_fact_defs(ctx.db), appl.load_sets(ctx.db))
    if not vr["all_passed"]:
        raise HTTPException(409, "Mandatory golden-vector failure blocks publication")
    # RUL-REQ-017 / §13 "Minimum vector classes per RuleVersion" / §23 G1 "Minimum vector classes enforced": the set
    # the release carries must still hold every mandatory class, checked as submit-review checks it. Review alone did
    # not guarantee it: a VERIFIED draft whose vectors were stored without a class (below the API, or before review
    # checked classes) passed every vector and was released without it. Fail closed before anything is written
    # (RUL-REQ-020).
    if vr["missing_mandatory_classes"]:
        raise HTTPException(409, {"error": "RUL_GOLDEN_FAILURE",
                                  "missing_mandatory_classes": vr["missing_mandatory_classes"],
                                  "message": "Mandatory golden-vector failure blocks publication: the vector set lacks "
                                             f"the mandatory classes {vr['missing_mandatory_classes']} (ZA-RUL-001 §13)."})
    # Unchanged for the §14 classes (EXECUTABLE_OUTCOME, TEMPORAL, CORRECTION and DEPENDENCY need a shadow impact); a
    # stored class that is not a §14 class (null, or written before the request schema refused it) needs one too, so an
    # unclassified change can never skip the gate (RUL §15, RUL-REQ-020: publication fails closed).
    if d.change_class not in SHADOW_OPTIONAL_CHANGE_CLASSES and not d.shadow_report:
        raise HTTPException(409, "Shadow impact required before publication")
    # RUL §15 "Shadow completion: ... no unexplained runtime invariant breach" and fail-closed "Any SINGLE_MATCH runtime
    # overlap in shadow testing blocks publication" (RUL-REQ-013/020). A subject the candidate could not evaluate is an
    # execution error (applicability.shadow_impact), never "no impact"; no governed disposition of one exists, so a
    # shadow report that carries any blocks the release, whatever the change class.
    shadow_errors = (d.shadow_report or {}).get("execution_errors") or 0
    if shadow_errors:
        raise HTTPException(409, {"error": "SHADOW_IMPACT_INCOMPLETE", "execution_errors": shadow_errors,
                                  "message": "The shadow impact recorded execution errors (runtime invariant "
                                             "breaches); they block publication (ZA-RUL-001 §15)."})
    sets = appl.load_sets(ctx.db)
    missing_sets = [s for s in rep.get("set_refs") or [] if s not in sets]
    if missing_sets:
        raise HTTPException(409, {"error": "SET_VERSION_MISSING", "set_version_id": missing_sets[0],
                                  "message": f"Referenced SetVersion {missing_sets[0]} not found"})
    # INV-06 / INV-09 / FR-REG-001/002 release gate, before anything is written: every provision this release binds
    # belongs to a VERIFIED or PUBLISHED requirement version grounded in an intact source snapshot (app/engines/catalog.py).
    # The definition is row-locked first, the same lock link edits take, so the binding signed below is the committed
    # link set and no link edit can commit alongside this publication (DAT-REQ-012). Then every requirement version and
    # provision the release validates or changes is row-locked and re-read (catalog.lock_release_content), so the
    # release gate and the source-mapping validation below judge exactly the rows that are bound and signed, and no
    # concurrent supersession or withdrawal can change them before this release commits.
    odef_locked = catalog.lock_definition(ctx.db, d.obligation_definition_id)
    catalog.lock_release_content(ctx.db, odef_locked, d)
    binding = catalog.release_binding(ctx.db, odef_locked)
    set_hashes = {s: sets[s]["hash"] for s in rep["set_refs"]}
    catalog.validate_draft_source_mappings(ctx.db, d, canon)
    # ZA-RUL-001 §15 "Any content rights flag ... blocks or constrains release until resolved": the text this release
    # shows customers (rule, mappings, vectors, label, changelog, correction statement) repeats no protected wording.
    catalog.refuse_reproduction_in_rule(ctx.db, odef_locked, d.source_mappings, {
        "ast": canon, "decision_table": d.decision_table, "golden_vectors": d.golden_vectors, "label": body.label,
        "changelog": body.changelog, "correction_reason": correction_reason})
    h = _executable_hash(rep, sets)  # rules.ast_hash(canon, set_hashes): the hash stored and signed below
    # The version this release supersedes (manifest "supersedes"/"rollback_parent") and numbers after (read under the
    # definition lock taken above).
    prev = _superseded_version(ctx.db, d.obligation_definition_id)
    if is_correction and (prev is None or prev.content_release_id is None):
        raise HTTPException(409, {"error": "CORRECTION_TARGET_MISSING",
                                  "message": "A CORRECTION must correct a published release of this obligation "
                                             "definition; none exists."})
    # The shadow exemption above holds only when this release's executable artifact hash (h: the hash stored and signed
    # below) equals that of the version it supersedes. ZA-RUL-001 §14 says so of EDITORIAL_METADATA ("only if executable
    # artifact/hash unaffected") and of SOURCE_MAPPING ("may be waived only ... because result hash unchanged"), and
    # asks of EXECUTABLE_NON_OUTCOME "equivalence evidence", which nothing records: a shadow impact without transitions
    # is that evidence. A release that changes the executable, or that supersedes nothing, is a rule change whatever its
    # declared class (APP-REQ-013 "Rule changes MUST be shadow-evaluated before publication"; RUL-REQ-019, -020 fail
    # closed). Nothing is written yet.
    # The hash does not cover when the rule is in force, and that is no editorial matter either: §14 TEMPORAL
    # "Valid-from/transition/expiry rule change ... impact analysis mandatory".
    # ZA-APP-001 §10: a shadow impact compares "current released outcome vs candidate outcome", and the "signed content
    # release records shadow summary" (step 7). A recorded report is therefore accepted only for the executable it
    # evaluated (h) against the version this release supersedes: after another release of this definition, or for any
    # other executable, it describes a different change (APP-REQ-013) and is run again before publication. A report
    # without that basis (recorded before it was kept) proves neither, so it is refused too (RUL-REQ-020 fail closed).
    basis = (d.shadow_report or {}).get("basis")
    if d.shadow_report and not (isinstance(basis, dict) and basis.get("executable_ast_hash") == h
                                and basis.get("superseded_rule_version_id") == (prev.rule_version_id if prev else None)):
        raise HTTPException(409, "Shadow impact required before publication: the recorded shadow impact is not for "
                                 "this executable against the version this release supersedes (ZA-APP-001 §10); run "
                                 "it again.")
    if not d.shadow_report and (prev is None or prev.ast_hash != h
                                or (prev.valid_from, prev.valid_to) != (d.valid_from, d.valid_to)):
        raise HTTPException(409, f"Shadow impact required before publication: a release declared {d.change_class} is "
                                 "exempt only while it leaves the executable artifact of the version it supersedes and "
                                 "its valid period unchanged (ZA-RUL-001 §14), and this one does not.")
    # Impact targets, read and locked BEFORE the record sequence is taken (lock order: engines/applicability.
    # lock_decisions). The rule scope is held exclusively first, so an evaluation of this definition in progress
    # commits before the targets are read (and is re-evaluated), and none can start until this release commits.
    appl.lock_rule_scope(ctx.db, d.obligation_definition_id, exclusive=True)
    odef = ctx.db.get(ObligationDefinition, d.obligation_definition_id)
    with system_scope(ctx.db, "rule-release impact targeting across subjects' home cells"):
        targets = _impact_targets(ctx.db, odef)
        appl.lock_decisions(ctx.db, [(s.tenant_id, s.subject_id, odef.obligation_definition_id) for s in targets])
        candidates = _unevaluated_candidates(ctx.db, odef)
    seq = next_record_seq(ctx.db)
    # One instant for the whole publication: the version in force before this release, by the selection applicability
    # makes (catalog.effective_rule_version = appl.resolve_rule), is decided on its legal date (Option U, rules.legal_date:
    # the UTC date, never the host's local date), and the impact below re-evaluates at this same instant. Two clock reads
    # could fall either side of a UTC midnight: no rule.superseded while the impact already bound the new version.
    now = datetime.now(timezone.utc)
    today = rules.legal_date(now)
    in_force_before = catalog.effective_rule_version(ctx.db, d.obligation_definition_id, today)
    # Both rows are written once, with final values: published catalogue rows are immutable (DAT-REQ-012, migration 0004).
    rv_id, cr_id = new_id(), new_id()
    rv = RuleVersion(rule_version_id=rv_id, obligation_definition_id=d.obligation_definition_id,
                     version=(prev.version + 1) if prev else 1,
                     valid_from=d.valid_from, valid_to=d.valid_to, coverage_mode="ENCODED",
                     rule_schema_version=rules.SCHEMA_VERSION, operator_set_version=rules.OPERATOR_SET_VERSION,
                     canonical_ast=canon, ast_hash=h, required_facts=rep["required_facts"],
                     set_refs=[{"set_version_id": k, "sha256": v} for k, v in set_hashes.items()],
                     source_mappings=d.source_mappings, golden_vectors=d.golden_vectors, status="PUBLISHED",
                     content_release_id=cr_id, draft_id=d.draft_id, record_seq=seq)
    ctx.db.add(rv)
    ctx.db.flush()
    manifest = {"label": body.label, "rule_versions": [{"rule_version_id": rv.rule_version_id, "ast_sha256": h,
                                                       "rule_schema_version": rv.rule_schema_version,
                                                       "operator_set_version": rv.operator_set_version,
                                                       "valid_from": d.valid_from, "valid_to": d.valid_to,
                                                       # ZA-RUL-001 §12: source mappings "remain release-bound" (the
                                                       # records stored on the immutable RuleVersion, signed below)
                                                       **catalog.source_mapping_binding(rv.source_mappings)}],
                # RUL-REQ-017 / §23 G1 "target evaluator build recorded": the build the vectors passed on at release
                "set_refs": rv.set_refs, "golden_vector_result": {"total": vr["total"], "passed": vr["passed"],
                                                                  "evaluator_build": vr["evaluator_build"]},
                "reviewers": {"author": author, "editors": editors, "peer": d.peer_reviewer_id,
                              "legal": d.legal_reviewer_id},
                "change_class": d.change_class, "supersedes": prev.rule_version_id if prev else None,
                "rollback_parent": prev.content_release_id if prev else None,
                # ZA-RUL-001 §02: the release is the signed package of the RequirementVersion(s) it rests on, each with
                # the exact source snapshot fingerprint and the provisions linked (FR-REG-001).
                "requirement_versions": binding}
    if is_correction:
        manifest["correction"] = {"corrects_release_id": prev.content_release_id,
                                  "corrects_rule_version_id": prev.rule_version_id, "reason": correction_reason}
    import json
    manifest = json.loads(canonical_json(manifest))
    mb = canonical_json(manifest)
    cr = ContentRelease(content_release_id=cr_id, label=body.label, manifest=manifest, manifest_hash=sha256_hex(mb),
                        signature=custody.sign(ctx.db, mb),
                        signer_key_id=keys.signer_key_id(), changelog=body.changelog, shadow_summary=d.shadow_report,
                        released_by=ctx.actor.actor_id, cell_received_seq=seq,
                        correction_of_release_id=prev.content_release_id if (prev and d.change_class == "CORRECTION") else None)
    ctx.db.add(cr)
    ctx.db.flush()
    # ZA-EVT-001 CONTENT_RELEASE payload profile: release ID, signed manifest hash, rule/requirement IDs, legal valid
    # range, correction/supersession refs. Everything this publication changes was caused by it.
    release_of = {"content_release_id": cr.content_release_id, "manifest_hash": cr.manifest_hash,
                  "requirement_version_ids": [b["requirement_version_id"] for b in binding],
                  "valid_from": d.valid_from.isoformat(), "valid_to": d.valid_to.isoformat() if d.valid_to else None,
                  "supersedes": prev.rule_version_id if prev else None}
    published = emit(ctx.db, event_type="content_release.published", aggregate_type="ContentRelease",
                     aggregate_id=cr.content_release_id, record_seq=seq,
                     payload={**release_of, "rule_version_id": rv.rule_version_id})
    with caused_by(ctx.db, published.event_id):
        requirements = catalog.publish_bound(ctx, binding, content_release_id=cr_id, record_seq=seq)
        if is_correction:
            emit(ctx.db, event_type="content_release.corrected", aggregate_type="ContentRelease",
                 aggregate_id=cr.content_release_id, record_seq=seq,
                 payload={**release_of, "rule_version_ids": [rv.rule_version_id], "corrects": cr.correction_of_release_id})
    d.status = "PUBLISHED"
    audit(ctx.db, action="content.publish", object_type="ContentRelease", object_id=cr.content_release_id, actor=ctx.actor,
          new="PUBLISHED", record_seq=seq,
          reason=(f"correction of release {cr.correction_of_release_id} (rule version {prev.rule_version_id}): "
                  f"{correction_reason}") if is_correction else None)
    # ZA-EVT-001 "rule.superseded: Prior RuleVersion no longer current for new binding evaluations". Emitted only when
    # this release changes which version new binding evaluations select today: the new version is now the one in force,
    # and it replaces the version that was in force (not merely the latest-numbered one, which may never have been in
    # force). A future-effective version, or one whose valid period has already ended, leaves the version in force
    # current (TIM-REQ-026); nothing yet records a later activation (content_release.activated is not modelled).
    in_force_now = catalog.effective_rule_version(ctx.db, d.obligation_definition_id, today)
    if (in_force_before is not None and in_force_now is not None
            and in_force_now.rule_version_id == rv.rule_version_id != in_force_before.rule_version_id):
        with caused_by(ctx.db, published.event_id):
            emit(ctx.db, event_type="rule.superseded", aggregate_type="RuleVersion",
                 aggregate_id=in_force_before.rule_version_id, record_seq=seq,
                 payload={"rule_version_id": in_force_before.rule_version_id,
                          "superseded_by_rule_version_id": rv.rule_version_id,
                          "content_release_id": cr.content_release_id,
                          "obligation_definition_id": odef.obligation_definition_id,
                          "effective_from": d.valid_from.isoformat()})
    ctx.db.flush()
    # Impact: re-evaluate the targeted subjects in their home cells (system service actor). Tampered content met here
    # fails the whole publication closed (SEC-REQ-048); it is not skipped like other errors.
    with appl.integrity_fail_closed(ctx.db, actor=ctx.actor, tenant_id=None), \
            system_scope(ctx.db, "rule-release impact re-evaluation in subjects' home cells"), \
            caused_by(ctx.db, published.event_id):
        appl.verify_rule_integrity(ctx.db, rv)
        impact = _reevaluate_targets(ctx.db, odef, rv, targets, candidates, now)
    # The impact outcome is part of the release record: an incomplete impact is never left as "no impact" (ZA-RUL-001 §15).
    audit(ctx.db, action="content.impact", object_type="ContentRelease", object_id=cr.content_release_id, actor=ctx.actor,
          new=impact["status"], record_seq=seq, reason=_impact_summary(impact))
    ctx.db.commit()
    # A platform route (content staff only): the release keeps its shadow summary, a restricted column (L2).
    return {"content_release": to_dict(cr, include_restricted=("shadow_summary",)), "rule_version": to_dict(rv),
            "impact_reevaluations": impact["evaluated"],
            "impact": impact, "requirement_versions": requirements}


# ---------------------------------------------------------------- publication impact (APP §10, RUL §14/§15, TIM §17)
def _impact_targets(db, odef: ObligationDefinition) -> list:
    """Subjects already evaluated against the definition, in every organisation: the confirmed re-evaluation targets
    (APP §10 "RuleVersion published/corrected"; TIM §17 "RuleVersion/content correction: evaluations/determinations/
    obligations for affected obligation definition"). Sorted, so their locks follow the global order."""
    ids = sorted({sid for sid in db.execute(select(ApplicabilityEvaluation.subject_id).where(
        ApplicabilityEvaluation.obligation_definition_id == odef.obligation_definition_id)).scalars()})
    return [db.get(Subject, sid) for sid in ids]


def _unevaluated_candidates(db, odef: ObligationDefinition) -> int:
    """How many subjects of the definition's subject type have never been evaluated against it. APP §10 targets
    subjects "currently or prospectively in scope ... based on indexed coarse selectors; exact result only after engine
    run": they are potential impact. They are counted, not evaluated, here (no subject is evaluated for the first time
    by a content release)."""
    from sqlalchemy import func
    evaluated = select(ApplicabilityEvaluation.subject_id).where(
        ApplicabilityEvaluation.obligation_definition_id == odef.obligation_definition_id)
    return db.execute(select(func.count()).select_from(Subject).where(
        Subject.subject_type == odef.subject_type, Subject.subject_id.not_in(evaluated))).scalar_one()


def _reevaluate_targets(db, odef, rv: RuleVersion, targets: list, candidates: int, at: datetime) -> dict:
    """Re-evaluate every target at the publication's instant `at` and classify the result in aggregate buckets only:
    APP-REQ-014 (routine impact output to content operations carries no organisation, subject or fact values) and RUL
    §15 impact review ("APPLIES/DNP changes, new UNCERTAINs and adopted-determination conflicts"). A target that could
    not be evaluated is counted as failed with its error code, and the impact is INCOMPLETE, never "no impact" (RUL §15)."""
    out = {"rule_version_id": rv.rule_version_id, "targeted": len(targets), "evaluated": 0, "unchanged": 0,
           "transitions": {}, "new_uncertain": 0, "adopted_determination_conflicts": 0, "not_yet_effective": 0,
           "failed": {}, "potential_unevaluated_subjects": candidates}
    for s in targets:
        prior = appl.latest_evaluation(db, s.tenant_id, s.subject_id, odef.obligation_definition_id)
        try:
            # Inside the try: a target whose current determination is ambiguous (selection.AmbiguousSelection) is a
            # target that could not be evaluated, counted with its code like any other (RUL §15), as it would be if
            # the evaluation itself met it.
            before = appl.current_determination(db, s.tenant_id, s.subject_id, odef.obligation_definition_id)
            with db.begin_nested():
                ev = appl.evaluate(db, tenant_id=s.tenant_id, subject=s, odef=odef, effective_at=at,
                                   record_cutoff_seq=None, trigger="RULE_CHANGED", actor_id="system:impact-scheduler")
        except HTTPException as e:
            code = e.detail.get("error") if isinstance(e.detail, dict) else None
            code = code or f"HTTP_{e.status_code}"
            out["failed"][code] = out["failed"].get(code, 0) + 1
            continue
        out["evaluated"] += 1
        if ev.rule_version_id != rv.rule_version_id:
            out["not_yet_effective"] += 1  # the new version is not in force at this instant (TIM-REQ-026)
            continue
        if prior is None or prior.outcome == ev.outcome:
            out["unchanged"] += 1
        else:
            key = f"{prior.outcome}->{ev.outcome}"
            out["transitions"][key] = out["transitions"].get(key, 0) + 1
            if ev.outcome == "UNCERTAIN":
                out["new_uncertain"] += 1
        after = appl.current_determination(db, s.tenant_id, s.subject_id, odef.obligation_definition_id)
        if after is not None and after.state == "ADOPTED" and after.needs_review and (
                before is None or before.revision_id != after.revision_id):
            out["adopted_determination_conflicts"] += 1
    out["status"] = "INCOMPLETE" if out["failed"] else "COMPLETE"
    return out


def _impact_summary(i: dict) -> str:
    return (f"rule version {i['rule_version_id']}: targeted {i['targeted']}; evaluated {i['evaluated']}; not yet effective "
            f"{i['not_yet_effective']}; unchanged {i['unchanged']}; transitions {i['transitions']}; new UNCERTAIN "
            f"{i['new_uncertain']}; adopted-determination conflicts {i['adopted_determination_conflicts']}; failed "
            f"{i['failed']}; never-evaluated candidates {i['potential_unevaluated_subjects']}")[:2000]


@router.get("/versions")
def versions(ctx: Ctx = Depends(authorize(*DOSSIER_READ, *CONTENT_READERS))):
    out = []
    rows = ctx.db.execute(select(RuleVersion).order_by(RuleVersion.obligation_definition_id, RuleVersion.version,
                                                       RuleVersion.rule_version_id)).scalars().all()
    for r in rows:
        x = to_dict(r)
        x["obligation_definition"] = ctx.db.get(ObligationDefinition, r.obligation_definition_id).key
        nxt = next((o for o in rows if o.obligation_definition_id == r.obligation_definition_id and o.version > r.version), None)
        x["superseded_by"] = nxt.rule_version_id if nxt else None
        out.append(x)
    return out


@router.get("/versions/{rv_id}")
def version(rv_id: str, ctx: Ctx = Depends(authorize(*DOSSIER_READ, *CONTENT_READERS))):
    r = ctx.db.get(RuleVersion, rv_id)
    if not r:
        raise HTTPException(404)
    return to_dict(r)


def _kids(n: dict, key: str):
    """A node's `children` / `args` when they are a list. The diff reads any stored draft, and validation (which refuses
    anything else, RUL_SCHEMA_INVALID) may not have run: another value holds no nodes, as a child that is not a dict is
    no node."""
    kids = n.get(key)
    return kids if isinstance(kids, list) else ()


def _index(n, out):
    if isinstance(n, dict) and "node_id" in n:
        try:
            out[n["node_id"]] = {k: v for k, v in n.items() if k not in ("children", "args", "child")}
        except TypeError:  # an unhashable node_id identifies nothing: treated as a node without one
            return out
        for k in ("children", "args"):
            for c in _kids(n, k):
                _index(c, out)
        if n.get("child"):
            _index(n["child"], out)
    return out


# WF-RUL-03 "Before / after": each compared side as stored, in the representation GET /rules/versions/{id} and
# GET /rules/drafts/{id} already return (to_dict), limited to identity, valid time and, for a RuleVersion (which stores
# them at publication), the executable hash and the schema, operator-set and set versions it was released under. A draft
# stores none of these (its hash is computed by validation, its versions are fixed at publication), so none is reported
# for it: which hash and versions stand for a draft is an open decision and is not inferred here.
_VERSION_SIDE = ("rule_version_id", "obligation_definition_id", "version", "valid_from", "valid_to", "ast_hash",
                 "rule_schema_version", "operator_set_version", "set_refs")
_DRAFT_SIDE = ("draft_id", "obligation_definition_id", "revision", "valid_from", "valid_to")


@router.get("/diff")
def diff(a: str, b: str, ctx: Ctx = Depends(authorize(*READ, *CONTENT_READERS))):
    """Semantic diff by stable node id between RuleVersions or drafts (WF-RUL-03); `a` is the before side, `b` the after.
    The existing sections are unchanged. Added: `before` / `after` (each side as stored, see _VERSION_SIDE) and
    `source_mapping_changes` (per source mapping, see _source_mapping_diff). No change class is computed: none is
    derivable from the diff without an owner decision."""
    def load(x):
        rv = ctx.db.get(RuleVersion, x)
        if rv:
            row = to_dict(rv)
            return rv.canonical_ast, rv.source_mappings, rv.required_facts, {k: row[k] for k in _VERSION_SIDE}
        d = ctx.db.get(RuleDraft, x)
        if d:
            ast, _ = _compiled(d)
            row = to_dict(d)
            return ast, d.source_mappings, sorted(_req(ast), key=_node_order), {k: row[k] for k in _DRAFT_SIDE}
        raise HTTPException(404, x)
    def _req(n):
        # A stored draft may not have passed validation: a FACT_REF without a fact, or with an unhashable one, names no
        # fact; facts of mixed types are ordered as node IDs are (_node_order: the same string order for valid rules).
        s = set()
        if isinstance(n, dict):
            if n.get("node_type") == "FACT_REF" and "fact" in n:
                try:
                    s.add(n["fact"])
                except TypeError:
                    pass
            for k in ("children", "args"):
                for c in _kids(n, k):
                    s |= _req(c)
            if n.get("child"):
                s |= _req(n["child"])
        return s
    (aa, asm, areq, aside), (ba, bsm, breq, bside) = load(a), load(b)
    return {**_ast_node_diff(aa, ba), "facts_added": sorted(set(breq) - set(areq), key=_node_order),
            "facts_removed": sorted(set(areq) - set(breq), key=_node_order), "source_mappings_changed": asm != bsm,
            "before": aside, "after": bside, "source_mapping_changes": _source_mapping_diff(asm, bsm)}


def _source_mapping_index(mappings) -> dict | None:
    """Source mappings by source_mapping_id, under the identity validation enforces (catalog.
    draft_source_mapping_problems: every record a dict with an ID, no ID twice). A side that does not meet it (a draft
    not yet validated) has no per-mapping identity: None."""
    if not isinstance(mappings, list):
        return None
    out: dict = {}
    for m in mappings:
        mid = m.get("source_mapping_id") if isinstance(m, dict) else None
        try:
            if not mid or mid in out:
                return None
        except TypeError:  # an unhashable ID identifies nothing
            return None
        out[mid] = m
    return out


def _source_mapping_diff(a_mappings, b_mappings) -> dict | None:
    """The source-mapping section by mapping, in the AST section's form: mappings added, removed, and changed (same
    source_mapping_id, any difference in the stored record: the comparison source_mappings_changed already makes, without
    its dependence on list order), each list in source_mapping_id order (_node_order). None when either side has no
    per-mapping identity; source_mappings_changed still reports whether the stored lists differ."""
    ia, ib = _source_mapping_index(a_mappings), _source_mapping_index(b_mappings)
    if ia is None or ib is None:
        return None
    return {"added": [ib[k] for k in sorted(ib.keys() - ia.keys(), key=_node_order)],
            "removed": [ia[k] for k in sorted(ia.keys() - ib.keys(), key=_node_order)],
            "changed": [{"source_mapping_id": k, "before": ia[k], "after": ib[k]}
                        for k in sorted(ia.keys() & ib.keys(), key=_node_order) if ia[k] != ib[k]]}


def _executable_form(node):
    """The node as a release carries it: the unchanged canonicalizer the executable hash applies (§11 stage 7, §12). A
    draft holds the authored spelling and a RuleVersion the canonical one ("50000000.00" / "5E+7"), so comparing them as
    stored reported a change the hash does not see; RUL §12: "Pretty-printed authoring JSON is not the signed authority",
    §14: EDITORIAL_METADATA only "if executable artifact/hash unaffected". A node the canonicalizer cannot read (an
    invalid draft literal) is compared as written. Output stays as stored."""
    try:
        return rules.canonicalize(node)
    except (ArithmeticError, ValueError, TypeError, KeyError):
        return node


def _ast_node_diff(a_ast, b_ast) -> dict:
    """The AST section of the semantic diff, ZA-RUL-001 §14: "Added/removed/changed nodes by stable node ID". Each list
    is in node_id order, the identity the section is defined by. Built from set operations alone, the lists came out in
    string-hash order, which Python randomises per process: the same two rules diffed by two server processes (or one
    process after a restart) listed the same nodes in different orders. Membership and comparison are unchanged."""
    ia, ib = _index(a_ast, {}), _index(b_ast, {})
    return {"added": [ib[k] for k in sorted(ib.keys() - ia.keys(), key=_node_order)],
            "removed": [ia[k] for k in sorted(ia.keys() - ib.keys(), key=_node_order)],
            "changed": [{"node_id": k, "before": ia[k], "after": ib[k]}
                        for k in sorted(ia.keys() & ib.keys(), key=_node_order)
                        if _executable_form(ia[k]) != _executable_form(ib[k])]}


def _node_order(node_id) -> tuple:
    """String node IDs in string order (validation accepts only strings, ZA-RUL-001 §04). A draft that has not passed
    validation may still hold another type, and the diff reads any draft: such IDs follow the strings, ordered by type
    and spelling, so they neither break the sort nor make it depend on hashing."""
    return (0, node_id, "") if isinstance(node_id, str) else (1, type(node_id).__name__, repr(node_id))
