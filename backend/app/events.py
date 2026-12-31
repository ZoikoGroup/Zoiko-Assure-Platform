"""The domain events of Zoiko Assure (ZA-EVT-001): what each recorded type means, which module owns it, who may see it, what
it may carry, and the envelope it is delivered in.

This is the event registry of ZA-EVT-001 §04 ("may be repository-generated"; Phase 1 runs no registry service). A type that
is not here cannot be recorded (EVT-REQ-008), nor can a payload with a field its type does not declare, or with free text
where an identifier or a code belongs (EVT-REQ-025): app/platform.py ``emit`` checks every event as it is written.

``wire`` is the type's name in the catalogue of ZA-EVT-001 §§15-19, under which it is delivered:

* most types are recorded under their catalogue name;
* four are recorded under an older name of the same fact. The stored name stays, because recorded events are history and
  engines read some of them; the event is delivered under the catalogue's name;
* a type with no ``wire`` is recorded and never delivered. Either the catalogue has no such fact, so its owner has yet to
  register it, or (NAME_CONFLICT) two controlled documents name it differently: ZA-IPE-001 §18 says ``source_run.completed``,
  ``ipe.evaluated``, ``ipe.failed``; ZA-EVT-001 §18 says ``evidence.source_run_completed``, ``evidence.ipe_evaluated``,
  ``evidence.ipe_anomaly_detected``. Which is right is for the event owner.

Not carried, because the outbox table has no column for it: ``aggregateversion`` (EVT-REQ-012; ZA-EVT-001 §31 asks for a
database revision). A consumer has the event ID, and ``recordseq`` for the order within one aggregate.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

NAMESPACE = "com.zoiko.assure."

# Visibility (ZA-EVT-001 §04). Webhooks do not exist yet; a type is never eligible unless it says so (EVT-REQ-034).
INTERNAL = "INTERNAL_ONLY"
WEBHOOK = "CUSTOMER_WEBHOOK_ELIGIBLE"
RESTRICTED = "SECURITY_RESTRICTED"
CRITICAL = "SECURITY_CRITICAL"  # restricted, and delivered on a route of its own (EVT-REQ-028)

# Every kind of thing an event is about, and the collection its CloudEvents ``subject`` names it in.
AGGREGATES = {
    "Tenant": "tenants", "LegalEntity": "entities", "Subject": "subjects", "RegulatorySource": "sources",
    "RequirementVersion": "requirement-versions", "RuleDraft": "rule-drafts", "RuleVersion": "rule-versions",
    "ContentRelease": "content-releases", "FactAssertion": "facts", "FactRequest": "fact-requests",
    "ApplicabilityEvaluation": "applicability-evaluations", "ApplicabilityDetermination": "determinations",
    "ObligationInstance": "obligations", "ObligationOccurrence": "occurrences", "ControlEvaluation": "control-evaluations",
    "ControlImplementation": "controls", "AssuranceSnapshot": "assurance-snapshots", "Compensation": "compensations",
    "Exception": "exceptions", "Issue": "issues", "EvidenceArtifact": "evidence", "EvidenceConflict": "evidence-conflicts",
    "EvidencePackage": "evidence-packages", "Integrity": "integrity-checks", "LedgerCheckpoint": "checkpoints",
    "LegalHold": "legal-holds", "SourceRun": "source-runs", "IPEEvaluation": "ipe-evaluations", "TestRun": "test-runs",
    "ConnectorDefinition": "connectors", "ExtractionContractVersion": "extraction-contracts",
    "MappingContractVersion": "mapping-contracts", "AuthorityGrant": "authority-grants", "AIAsset": "ai-assets",
    "Principal": "principals", "Session": "sessions"}


class EventContractError(Exception):
    """An event that does not keep its type's contract. The message names the type and the field, never a value. Not a
    ValueError, which the API answers with 422 (app/main.py): the caller has done nothing wrong."""


def _word(limit: int):
    return lambda v: isinstance(v, str) and re.fullmatch(rf"\S{{1,{limit}}}", v) is not None


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_key(v) -> bool:  # a governed name such as a FactDefinition key, as its own column holds it
    return isinstance(v, str) and len(v) <= 200


def _is_time(v) -> bool:
    return isinstance(v, str) and re.fullmatch(r"\d{4}-\d\d-\d\d(T[\d:.]+(Z|[+-]\d\d:\d\d)?)?", v) is not None


def _is_ref(v, depth: int = 0) -> bool:  # an object of identifiers, codes, versions and counts, at most two levels deep
    if isinstance(v, dict):
        return depth < 2 and all(_is_ref(x, depth + 1) for x in v.values())
    return v is None or isinstance(v, (bool, int)) or _is_key(v)


def _all(one):
    return lambda v: isinstance(v, list) and all(one(x) for x in v)


KINDS = {
    "id": _word(64), "code": _word(128), "hash": _word(200), "key": _is_key, "int": _is_int,
    "bool": lambda v: isinstance(v, bool), "time": _is_time, "ref": lambda v: isinstance(v, dict) and _is_ref(v),
    "ids": _all(_word(64)), "codes": _all(_word(128)), "keys": _all(_is_key),
    "range": lambda v: isinstance(v, list) and len(v) == 2 and all(x is None or _is_time(x) for x in v),
    # Words a person wrote, only where a specification names them as part of the event's minimum payload.
    "text": lambda v: isinstance(v, str)}


@dataclass(frozen=True)
class EventType:
    """One event type. ``fields`` is ``name:kind`` for each payload field; ``?`` after the kind: it may be absent or null."""
    name: str
    wire: str | None
    module: str
    aggregates: tuple[str, ...]
    visibility: str
    fields: str
    valid: str | None = None  # the field holding the valid time the event is about (never the envelope's `time`)
    only_if: tuple[str, str] | None = None  # delivered only when this field has this value
    wire_if: tuple[str, str, str] | None = None  # (field, value, the catalogue name it is delivered under instead)
    major: int = 1
    contract: Mapping[str, tuple[str, bool]] = field(init=False, compare=False)

    def __post_init__(self):
        parts = (f.partition(":") for f in self.fields.split())
        object.__setattr__(self, "contract", {n: (k.rstrip("?"), k.endswith("?")) for n, _, k in parts})

    @property
    def critical(self) -> bool:
        return self.visibility == CRITICAL

    def check(self, aggregate_type: str, payload: dict) -> None:
        if aggregate_type not in self.aggregates:
            raise EventContractError(f"{self.name} is not an event of {aggregate_type}")
        extra = sorted(set(payload) - set(self.contract))
        if extra:
            raise EventContractError(f"{self.name} does not declare {', '.join(extra)}")
        for name, (kind, optional) in self.contract.items():
            v = payload.get(name)
            if v is None and optional:
                continue
            if v is None or not KINDS[kind](v):
                raise EventContractError(f"{self.name}: {name} is {'missing' if v is None else f'not a valid {kind}'}")


def _t(name: str, module: str, aggregates: str, visibility: str, fields: str, *, wire: str | None = "", **more) -> EventType:
    return EventType(name, name if wire == "" else wire, module, tuple(aggregates.split()), visibility, fields, **more)


_GRANT = "grant_id:id agent_subject_id:id authority_level:code expires_at:time"
_DECISION = ("determination_revision_id:id attestation_id:id authority_basis:text outcome:code evaluation_id:id "
             "obligation_lineage_id:id? obligation_revision_id:id?")
_CERTIFICATION = ("resource_id:id resource_type:code? prior_state:ref new_state:ref revision_ref:id prior_revision_ref:id? "
                  "effective_scope:ref reason_codes:codes")
_IPE_PROBLEM = "reason_codes:codes affected_evidence_ids:ids"
_RUN = "connector:key build:key outcome:code population_manifest_id:id"
_EXCEPTION = "target_type:key target:key valid_from:time valid_to:time"
_COMPENSATION = "scope:key obligation_lineage_id:id valid_from:time valid_to:time?"
_CORRECTION = ("content_release_id:id manifest_hash:hash rule_version_ids:ids requirement_version_ids:ids valid_from:time "
               "valid_to:time? corrects:id supersedes:id")

_ALL = [
    # ---------------------------------------------------------------- §15 organisation and regulatory content
    _t("tenant.created", "org", "Tenant", INTERNAL, "contracting_region:key isolation_tier:code"),
    _t("entity.registered", "org", "LegalEntity", WEBHOOK, "home_cell_id:id"),
    _t("subject.registered", "org", "Subject", INTERNAL, "subject_type:code", wire=None),
    # §15 "Authoritative source/instrument version observed/published into content ops"
    _t("regulatory.source_ingested", "catalog", "RegulatorySource", INTERNAL, "fingerprint:hash jurisdiction:key lifecycle:code",
       wire="regulation.version_published"),
    _t("regulatory.extraction_proposed", "catalog", "RequirementVersion", INTERNAL,
       "proposals:int extractor:code binding:bool", wire=None),
    _t("requirement.version_published", "catalog", "RequirementVersion", WEBHOOK,
       "requirement_key:key content_release_id:id source_fingerprint:hash"),
    _t("requirement.version_superseded", "catalog", "RequirementVersion", WEBHOOK,
       "requirement_key:key superseded_by:id content_release_id:id"),
    _t("rule.draft_created", "catalog", "RuleDraft", INTERNAL, "obligation_definition_id:id author:id"),
    _t("rule.validation_failed", "catalog", "RuleDraft", INTERNAL, "errors:codes"),
    _t("rule.review_requested", "catalog", "RuleDraft", INTERNAL, "revision:int ast_hash:hash"),
    _t("rule.verified", "catalog", "RuleDraft", INTERNAL, "revision:int"),
    # "Shadow impact finished with aggregate result ref": a reference, never the counts themselves
    _t("rule.shadow_completed", "catalog", "RuleDraft", INTERNAL, "revision:int report_hash:hash"),
    _t("content_release.published", "catalog", "ContentRelease", INTERNAL,
       "content_release_id:id manifest_hash:hash rule_version_id:id requirement_version_ids:ids valid_from:time "
       "valid_to:time? supersedes:id?"),
    _t("content_release.corrected", "catalog", "ContentRelease", WEBHOOK, _CORRECTION),
    _t("rule.superseded", "catalog", "RuleVersion", INTERNAL,
       "rule_version_id:id superseded_by_rule_version_id:id content_release_id:id obligation_definition_id:id effective_from:time"),
    # ---------------------------------------------------------------- §16 applicability and obligations
    _t("fact.changed", "applicability", "FactAssertion", INTERNAL,
       "fact_definition:key subject_id:id change_kind:code closed_revisions:ids new_revisions:ids valid_range:range",
       valid="valid_range"),
    _t("fact.requested", "applicability", "FactRequest", WEBHOOK,
       "fact_request_id:id subject_id:id fact_definition:key due_at:time reason_code:code?"),
    _t("applicability.evaluated", "applicability", "ApplicabilityEvaluation", WEBHOOK,
       "evaluation_id:id subject_ref:ref obligation_definition_id:id outcome:code rule_version_id:id effective_at:time "
       "trigger:code input_bundle_hash:hash"),
    _t("applicability.uncertain_raised", "applicability", "ApplicabilityEvaluation", WEBHOOK,
       "evaluation_id:id missing_facts:keys fact_request_ids:ids"),
    _t("applicability.changed", "applicability", "ApplicabilityEvaluation", WEBHOOK,
       "prior_evaluation_id:id new_evaluation_id:id prior_outcome:code new_outcome:code trigger:code"),
    _t("determination.proposed", "applicability", "ApplicabilityDetermination", WEBHOOK,
       "determination_revision_id:id evaluation_id:id subject_id:id obligation_definition_id:id outcome:code material:bool"),
    _t("determination.adopted", "applicability", "ApplicabilityDetermination", WEBHOOK, _DECISION),
    _t("determination.rejected", "applicability", "ApplicabilityDetermination", WEBHOOK, _DECISION),
    _t("determination.challenged", "applicability", "ApplicabilityDetermination", WEBHOOK,
       "challenge_id:id challenge_class:code determination_revision_id:id evaluation_id:id"),
    # §16 "ObligationInstance became active from adopted determination". An obligation adopted again while it is active did
    # not become active: that is a new revision of it.
    _t("obligation.adopted", "obligation", "ObligationInstance", WEBHOOK,
       "obligation_definition:key subject_id:id obligation_revision_id:id prior_revision_id:id? prior_lifecycle:code? "
       "lifecycle:code valid_from:time determination_revision_id:id attestation_id:id", wire="obligation.activated",
       wire_if=("prior_lifecycle", "ADOPTED", "obligation.revised")),
    _t("obligation.revised", "obligation", "ObligationInstance", WEBHOOK,
       "obligation_revision_id:id prior_revision_id:id lifecycle:code valid_to:time closing_determination_revision_id:id "
       "closing_attestation_id:id"),
    # §16 "duty occurrence instantiated"; "Occurrence fulfillment recorded with evidence refs"
    _t("obligation.occurrence_scheduled", "obligation", "ObligationOccurrence", WEBHOOK,
       "obligation_lineage_id:id due_at:time", wire="obligation.occurrence_created"),
    _t("obligation.occurrence_fulfilled", "obligation", "ObligationOccurrence", WEBHOOK,
       "obligation_lineage_id:id fulfilled_at:time evidence_ids:ids late:bool", wire="obligation.occurrence_completed"),
    # ---------------------------------------------------------------- §17 controls, assurance and evidence
    _t("control.evaluated", "assurance", "ControlEvaluation", INTERNAL,
       "evaluation_id:id control_implementation_id:id subject_id:id? policy_version_id:id window:range record_cutoff_seq:int "
       "state:code reason_codes:codes evaluator_version:code dependency_digest:hash", valid="window"),
    _t("control.state_changed", "assurance", "ControlImplementation", WEBHOOK,
       "resource_id:id prior_state:code new_state:code prior_evaluation_id:id new_evaluation_id:id window:range "
       "reason_codes:codes", valid="window"),
    _t("assurance.snapshot_created", "assurance", "AssuranceSnapshot", WEBHOOK,
       "obligation_lineage_id:id state:code period:range record_cutoff_seq:int dependency_digest:hash", valid="period"),
    _t("assurance.state_changed", "assurance", "AssuranceSnapshot", WEBHOOK,
       "obligation_lineage_id:id period:range prior_snapshot_id:id new_snapshot_id:id prior_state:code new_state:code "
       "rollup_engine_version:code reason_codes:codes dependency_digest:hash", valid="period"),
    _t("assurance.proof_gap_detected", "assurance", "AssuranceSnapshot", WEBHOOK,
       "obligation_lineage_id:id period:range reason_codes:codes", valid="period"),
    _t("compensation.submitted", "assurance", "Compensation", INTERNAL, _COMPENSATION, wire=None),
    _t("compensation.approved", "assurance", "Compensation", WEBHOOK, _COMPENSATION),
    _t("compensation.revoked", "assurance", "Compensation", WEBHOOK, _COMPENSATION),
    _t("compensation.rejected", "assurance", "Compensation", INTERNAL, _COMPENSATION, wire=None),
    _t("exception.requested", "assurance", "Exception", INTERNAL, _EXCEPTION, wire=None),
    _t("exception.approved", "assurance", "Exception", WEBHOOK, _EXCEPTION),
    _t("exception.revoked", "assurance", "Exception", WEBHOOK, _EXCEPTION),
    _t("exception.rejected", "assurance", "Exception", INTERNAL, _EXCEPTION, wire=None),
    # Every issue is recorded as assurance.issue_created; one raised from a control or assurance condition is also the
    # catalogue's issue.created, which is the one delivered.
    _t("assurance.issue_created", "assurance", "Issue", INTERNAL, "issue_type:code severity:code", wire=None),
    _t("assurance.issue_transitioned", "assurance", "Issue", INTERNAL, "from_state:code to_state:code", wire=None),
    _t("issue.created", "assurance", "Issue", WEBHOOK,
       "issue_id:id issue_type:code control_implementation_id:id? control_evaluation_id:id? obligation_lineage_id:id? "
       "obligation_revision_id:id? assurance_snapshot_id:id?"),
    _t("issue.closed", "assurance", "Issue", WEBHOOK,
       "issue_id:id issue_type:code verification_snapshot_id:id? verification_control_evaluation_id:id?"),
    _t("evidence.captured", "evidence", "EvidenceArtifact", WEBHOOK,
       "ledger_seq:int event_hash:hash source_run_id:id? origin_class:code"),
    # §17 "Integrity/provenance verification succeeded". The record is kept for a failed check too, which engines read
    # (assurance.INTEGRITY_OUTBOX_EVENT); what is delivered for a failure is evidence.integrity_failed.
    _t("evidence.verified", "evidence", "EvidenceArtifact", INTERNAL, "result:code", only_if=("result", "VERIFIED")),
    _t("evidence.invalidated", "evidence", "EvidenceArtifact", WEBHOOK, "reason:text"),  # ZA-EVD-001 §17 minimum: reason
    _t("evidence.superseded", "evidence", "EvidenceArtifact", WEBHOOK, "successor:id"),
    _t("evidence.erased", "evidence", "EvidenceArtifact", WEBHOOK, "ledger_seq:int payload_destroyed:bool"),
    _t("evidence.hold_placed", "evidence", "EvidenceArtifact", RESTRICTED, "hold_id:id authority:text"),  # ZA-EVD-001 §17
    _t("evidence.chain_checkpointed", "evidence", "LedgerCheckpoint", INTERNAL,
       "merkle_root:hash tsa_status:code leaf_count:int?"),
    _t("evidence.integrity_failed", "evidence", "Integrity", CRITICAL, "scope:code failed_checks:codes incident_id:id"),
    _t("evidence.package_signed", "evidence", "EvidencePackage", WEBHOOK,
       "manifest_hash:hash signer_key_id:key record_cutoff_seq:int"),
    _t("evidence.conflict_opened", "evidence", "EvidenceConflict", INTERNAL, "member_evidence_ids:ids", wire=None),
    _t("evidence.conflict_resolved", "evidence", "EvidenceConflict", INTERNAL, "member_evidence_ids:ids", wire=None),
    # ---------------------------------------------------------------- §18 IPE, connectors and identity
    _t("source_run.completed", "evidence", "SourceRun", INTERNAL, _RUN, wire=None),
    _t("source_run.partial", "evidence", "SourceRun", INTERNAL, _RUN, wire=None),
    _t("ipe.evaluated", "evidence", "IPEEvaluation", INTERNAL,
       "source_run_id:id completeness:code accuracy:code overall:code reason_codes:codes", wire=None),
    _t("ipe.failed", "evidence", "IPEEvaluation", WEBHOOK, _IPE_PROBLEM, wire=None),
    _t("ipe.inconclusive", "evidence", "IPEEvaluation", WEBHOOK, _IPE_PROBLEM, wire=None),
    _t("test.run_recorded", "assurance", "TestRun", INTERNAL, "result:code test_definition_id:id", wire=None),
    _t("connector.certification_changed", "integration",
       "ConnectorDefinition ExtractionContractVersion MappingContractVersion", WEBHOOK, _CERTIFICATION),
    _t("identity.linked", "iam", "Principal", RESTRICTED, "identity_id:id provider:code"),
    _t("session.revoked", "iam", "Session", RESTRICTED, "principal_id:id"),
    _t("authority_grant.issued", "iam", "AuthorityGrant", WEBHOOK, _GRANT),
    _t("authority_grant.revoked", "iam", "AuthorityGrant", WEBHOOK, _GRANT),
    _t("ai_asset.registered", "ai", "AIAsset", INTERNAL, "kind:code version_id:id", wire=None),
    _t("ai_asset.reclassification_required", "ai", "AIAsset", INTERNAL, "version_id:id", wire=None),
    # ---------------------------------------------------------------- §19 security, privacy and temporal corrections
    _t("security.content_signature_failed", "security", "ContentRelease", CRITICAL,
       "content_release_id:id rule_version_id:id? artifact_id:id cell_id:id verification_result:code failed_checks:codes?"),
    _t("privacy.legal_hold_placed", "privacy", "LegalHold", RESTRICTED, "hold_id:id evidence_id:id authority:text"),
    _t("privacy.legal_hold_released", "privacy", "LegalHold", RESTRICTED, "hold_id:id evidence_id:id"),
    _t("temporal.correction_recorded", "applicability", "FactAssertion", INTERNAL,
       "correction_class:code corrected_revision_ids:ids new_revision_ids:ids affected_valid_period:range",
       valid="affected_valid_period"),
    _t("temporal.retroactive_change_detected", "applicability", "FactAssertion", INTERNAL,
       "affected_valid_period:range object_classes:codes", valid="affected_valid_period"),
]

TYPES: dict[str, EventType] = {t.name: t for t in _ALL}
NAME_CONFLICT = frozenset({"source_run.completed", "source_run.partial", "ipe.evaluated", "ipe.failed", "ipe.inconclusive"})


def security_types() -> frozenset[str]:
    """The types that are not for an organisation's general readers (GET /outbox, the dashboard's recent activity)."""
    return frozenset(t.name for t in TYPES.values() if t.visibility in (RESTRICTED, CRITICAL))


def check(event_type: str, aggregate_type: str, payload: dict) -> EventType:
    """The registered type, whose contract `payload` (as JSON) keeps; EventContractError otherwise."""
    t = TYPES.get(event_type)
    if t is None:
        raise EventContractError(f"{event_type} is not a registered event type (EVT-REQ-008): add it to app/events.py")
    t.check(aggregate_type, payload)
    return t


def envelope(ev) -> dict:
    """The CloudEvents 1.0 envelope (ZA-EVT-001 §02) of a recorded event: the same for every attempt to deliver it, because
    it is made of columns that never change (EVT-REQ-016). EventContractError if the row cannot be delivered as its type
    is registered; nothing is guessed, dropped or repaired (EVT-REQ-019, -050)."""
    payload, meta = ev.data, (ev.payload or {}).get("meta") or {}
    t = check(ev.event_type, ev.aggregate_type, payload)
    if t.wire is None:
        raise EventContractError(f"{t.name} is not in the event catalogue")
    if ev.schema_version != t.major:
        raise EventContractError(f"{t.name} schema version {ev.schema_version} is not supported")
    if not _is_time(meta.get("recorded_at")):
        raise EventContractError(f"{t.name} has no recorded time")
    wire = t.wire
    if t.wire_if and payload.get(t.wire_if[0]) == t.wire_if[1]:
        wire = t.wire_if[2]
    actor = ev.actor_ref or {}
    data_meta = {
        "actor": {"type": actor.get("actor_type"), "id": actor["actor_id"]} if actor.get("actor_id") else None,
        "valid_time": payload[t.valid] if t.valid else None, "batch_ordinal": meta.get("batch_ordinal"),
        "dictionary_version": ev.dictionary_version}
    out = {
        "specversion": "1.0", "id": ev.event_id, "type": NAMESPACE + wire,
        "source": f"urn:zoiko:assure:cell:{ev.cell_id}:module:{t.module}",
        "subject": f"{AGGREGATES[ev.aggregate_type]}/{ev.aggregate_id}", "time": meta["recorded_at"],
        "datacontenttype": "application/json", "dataschema": f"urn:zoiko:assure:event-schema:{wire}:{t.major}.0.0",
        "tenantid": ev.tenant_id, "entityid": ev.entity_id, "cellid": ev.cell_id, "aggregateid": ev.aggregate_id,
        "schemaversion": t.major, "correlationid": ev.correlation_id, "causationid": meta.get("causation_id"),
        "recordseq": ev.record_seq, "data": {**payload, "meta": {k: v for k, v in data_meta.items() if v is not None}}}
    return {k: v for k, v in out.items() if v is not None}
