"""The chain behind an assurance snapshot, from the rule to the test runs, as an assurance package carries it.

ZA-EVD-001 §17 ``assurance/``: "Applicability traces, control evaluations, snapshot segment/roll-up trace and exact
version refs as authorized"; EVD-REQ-027 "snapshot context required for offline verification". A snapshot names its
dependencies by ID; without the records themselves the recipient of a package could not see who adopted the obligation,
under which rule version, or what the control states rest on. Everything here is read by the exact ID the snapshot
froze, never "the current one". A record that cannot be found stops the build: a package never claims a chain it does
not hold.

Regulatory text is referenced (requirement version, provision, source fingerprint), not copied: whether it may be
redistributed is a source-rights question (ZA-ARCH-001), not this module's.
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select

from ..models import (AdoptionAttestation, ApplicabilityDetermination, ApplicabilityEvaluation, AssuranceSnapshot,
                      Compensation, ContentRelease, ControlDefinition, ControlEvaluation, ControlImplementation,
                      ExceptionRecord, FactDefinition, ObligationDefinition, ObligationInstance, ObligationOccurrence,
                      RuleVersion, SatisfactionExpressionVersion, TestRun)
from ..platform import to_dict
from .facts import input_bundle_view

_MAPPING_REFS = ("source_mapping_id", "requirement_version_id", "provision_id", "authoritative_reference",
                 "source_fingerprint")


def _rows(db, tenant_id: str | None, model, column, ids) -> list:
    """The rows ``ids`` name, in ID order: this organisation's (``tenant_id`` None: shared content, which has none)."""
    wanted = sorted({i for i in ids if i})
    q = select(model).where(column.in_(wanted or ["-"]))
    if tenant_id is not None:
        q = q.where(model.tenant_id == tenant_id)
    found = {getattr(r, column.key): r for r in db.execute(q).scalars()}
    if missing := [i for i in wanted if i not in found]:
        raise HTTPException(409, f"The proof chain is incomplete: {model.__tablename__} {', '.join(missing[:3])} cannot be "
                                 "found, so no package is built")
    return [found[i] for i in wanted]


def evaluations_as_disclosed(db, evaluations: list[ApplicabilityEvaluation]) -> list[dict]:
    """Applicability evaluations as a package discloses them: whole, except the value hash of a redacted fact, which
    gives a low-entropy value away and is withheld exactly as the API withholds it (facts.input_bundle_view)."""
    sensitivities = dict(db.execute(select(FactDefinition.key, FactDefinition.sensitivity)).all())
    return [{**to_dict(e), "input_bundle": input_bundle_view(e.input_bundle, sensitivities)} for e in evaluations]


def proof_chain(db, tenant_id: str, snap: AssuranceSnapshot) -> dict:
    deps = snap.dependency_manifest
    obligations = _rows(db, tenant_id, ObligationInstance, ObligationInstance.revision_id, deps["obligation_revisions"])
    determinations = _rows(db, tenant_id, ApplicabilityDetermination, ApplicabilityDetermination.revision_id,
                           [o.determination_revision_id for o in obligations])
    attestations = _rows(db, tenant_id, AdoptionAttestation, AdoptionAttestation.attestation_id,
                         [o.attestation_id for o in obligations])
    evaluations = _rows(db, tenant_id, ApplicabilityEvaluation, ApplicabilityEvaluation.evaluation_id,
                        [d.evaluation_id for d in determinations])
    rules = _rows(db, None, RuleVersion, RuleVersion.rule_version_id, [e.rule_version_id for e in evaluations])
    releases = {r.content_release_id: r for r in _rows(db, None, ContentRelease, ContentRelease.content_release_id,
                                                       [r.content_release_id for r in rules])}
    impls = _rows(db, tenant_id, ControlImplementation, ControlImplementation.control_implementation_id,
                  deps["control_implementations"])
    controls = {c.control_definition_id: c.key for c in _rows(db, None, ControlDefinition, ControlDefinition.control_definition_id,
                                                              [i.control_definition_id for i in impls])}
    # A state may have been evaluated more than once from the same inputs: the same digest, the same answer.
    control_evaluations = {e.dependency_digest: e for e in db.execute(select(ControlEvaluation).where(
        ControlEvaluation.tenant_id == tenant_id,
        ControlEvaluation.dependency_digest.in_(sorted(deps["control_evaluation_digests"]) or ["-"]))
        .order_by(ControlEvaluation.created_at.desc(), ControlEvaluation.evaluation_id.desc())).scalars()}
    if set(control_evaluations) != set(deps["control_evaluation_digests"]):
        raise HTTPException(409, "The proof chain is incomplete: a control evaluation the snapshot rests on cannot be "
                                 "found, so no package is built")
    odef = db.get(ObligationDefinition, obligations[0].obligation_definition_id) if obligations else None
    return {
        "snapshot_id": snap.snapshot_id, "obligation_lineage_id": snap.obligation_lineage_id,
        "obligation_definition": {k: getattr(odef, k) for k in ("obligation_definition_id", "key", "title")} if odef else None,
        "rule_versions": [{
            "rule_version_id": r.rule_version_id, "version": r.version, "ast_hash": r.ast_hash,
            "content_release_id": r.content_release_id,
            "release_manifest_hash": releases[r.content_release_id].manifest_hash if r.content_release_id else None,
            "source_mappings": [{k: m.get(k) for k in _MAPPING_REFS} for m in r.source_mappings or []]} for r in rules],
        "applicability_evaluation_ids": [e.evaluation_id for e in evaluations],
        "determinations": [to_dict(d) for d in determinations],
        "attestations": [to_dict(a) for a in attestations],
        "obligation_revisions": [to_dict(o) for o in obligations],
        "expression_versions": [to_dict(x) for x in _rows(
            db, tenant_id, SatisfactionExpressionVersion, SatisfactionExpressionVersion.expression_version_id,
            deps["expression_versions"])],
        "control_implementations": [{**to_dict(i), "control_key": controls[i.control_definition_id]} for i in impls],
        "control_evaluations": [to_dict(control_evaluations[d]) for d in sorted(control_evaluations)],
        "test_runs": [to_dict(t) for t in _rows(db, tenant_id, TestRun, TestRun.test_run_id, deps["test_runs"])],
        "occurrences": [to_dict(o) for o in _rows(db, tenant_id, ObligationOccurrence, ObligationOccurrence.occurrence_id,
                                                  deps.get("occurrences") or [])],
        "exceptions": [to_dict(x) for x in _rows(db, tenant_id, ExceptionRecord, ExceptionRecord.exception_id,
                                                 deps.get("exceptions") or [])],
        "compensations": [to_dict(c) for c in _rows(db, tenant_id, Compensation, Compensation.compensation_id,
                                                    deps.get("compensations") or [])],
    }
