"""Release control (BLD-002, Doc 10 §05): production/integrated-with-live-processing refuses to start unless the ADR
register shows D-01..D-08 APPROVED with an approver and evidence digest, and every decision-bound config id is set."""
from __future__ import annotations

import json

from .config import Settings


def adr_problems(settings: Settings) -> list[str]:
    try:
        reg = json.loads(settings.adr_register.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["ADR register missing or unreadable"]
    out = []
    for d in reg.get("decisions", []):
        if d.get("status") != "APPROVED":
            out.append(f"{d.get('decision_id')} is {d.get('status')}")
        elif not (d.get("approved_by") and d.get("evidence_digest") and d.get("recorded_at_utc")):
            out.append(f"{d.get('decision_id')} is APPROVED without approver, UTC time and evidence digest")
    return out


def config_problems(s: Settings) -> list[str]:
    need = {"architecture_baseline_id": "D-01", "corpus_release_id": "D-03", "retention_schedule_id": "D-06",
            "notice_bundle_id": "D-08", "slo_policy_id": "D-07"}
    out = [f"{k} unset ({d})" for k, d in need.items() if not getattr(s, k)]
    if s.generation_enabled and not (s.provider_id and s.region_policy_ref):
        out.append("generation enabled without provider_id and region_policy_ref (D-04)")
    if not s.allowed_origins:
        out.append("EVIDOX_ALLOWED_ORIGINS unset")
    if not (s.ops_read_key_digest and s.ops_incident_key_digest):
        out.append("internal operator key digests unset")
    if not s.citation_hosts:
        out.append("EVIDOX_CITATION_HOSTS unset (D-03)")
    if len(s.release_signing_key) < 32:
        out.append("EVIDOX_RELEASE_SIGNING_KEY missing or shorter than 32 characters")
    if s.log_payloads:
        out.append("EVIDOX_LOG_PAYLOADS must be false")
    if not s.database_url or s.database_url.startswith("sqlite"):
        out.append("a PostgreSQL EVIDOX_DATABASE_URL is required")
    return out


def handoff_problems(s: Settings) -> list[str]:
    """Enabling H-01 outside mock mode needs D-05/D-06/D-08 approved and a real destination adapter and key."""
    if not s.handoff_enabled or s.mode == "mock":
        return []
    out = [p for p in adr_problems(s) if p.split()[0] in ("D-05", "D-06", "D-08")]
    if not s.notice_version:
        out.append("EVIDOX_NOTICE_VERSION unset (D-08)")
    if len(s.case_encryption_key) < 32:
        out.append("EVIDOX_CASE_ENCRYPTION_KEY missing (D-06)")
    out.append("no real handoff destination adapter exists yet (D-05)")
    return out


def startup_problems(s: Settings) -> list[str]:
    """Empty in mock mode. In production every approval and id must be present; flags default off regardless."""
    if s.mode == "mock":
        return []
    out = config_problems(s)
    out += handoff_problems(s)
    if s.mode == "production" or s.public_v1_enabled:
        out += adr_problems(s)
    if s.mode == "integrated" and s.generation_enabled:
        out += adr_problems(s)
    return out
