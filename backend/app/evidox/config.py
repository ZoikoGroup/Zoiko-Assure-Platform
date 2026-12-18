"""Evidox runtime configuration (Doc 11 §03). Every value is read from the environment; defaults fail closed.

Modes: mock (synthetic only, local), integrated (shared staging), production (requires every ADR D-01..D-08 APPROVED
and every config id set, see readiness.py). Secrets are never defaults and never logged.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

MODES = ("mock", "integrated", "production")
MAX_TEXT_CHARS = 2000          # Doc 05 A-01: 2,001 characters is rejected with 413, never truncated
MAX_BODY_BYTES = 16 * 1024     # transport cap above the character cap (multi-byte text, JSON overhead)


def _bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def key_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class Settings:
    mode: str = "mock"
    database_url: str = ""
    public_v1_enabled: bool = False
    generation_enabled: bool = False
    handoff_enabled: bool = False
    log_payloads: bool = False
    corpus_release_id: str = ""
    # ids that D-01..D-08 must supply before production (UNSET until signed)
    architecture_baseline_id: str = ""
    provider_id: str = ""
    region_policy_ref: str = ""
    retention_schedule_id: str = ""
    notice_bundle_id: str = ""
    slo_policy_id: str = ""
    allowed_origins: tuple[str, ...] = ()
    session_ttl_seconds: int = 900
    session_requests_per_minute: int = 20
    ip_requests_per_minute: int = 60
    session_creates_per_minute_per_ip: int = 10
    session_max_requests: int = 200
    generation_budget_per_session: int = 5
    mock_model_mode: str = "ok"                    # honoured ONLY when mode == mock (synthetic fault injection)
    # Internal identity stand-in (mTLS + incident role is the D-01 target): SHA-256 digests of two bearer keys.
    ops_read_key_digest: str = ""
    ops_incident_key_digest: str = ""
    editorial_key_digest: str = ""                 # the admin screens' server-side bridge (frontend), never a browser: WF-KB-01 / WF-OPS-01
    citation_hosts: tuple[str, ...] = ()           # D-03: hosts a citation URL may point at (suffix match); empty = any https in mock only
    release_signing_key: str = field(default="", repr=False)
    handoff_destination: str = ""                  # "mock" (mock mode only). A real CRM adapter needs D-05; none exists yet.
    notice_version: str = ""                        # the exact privacy notice id the widget must submit (D-08)
    case_encryption_key: str = field(default="", repr=False)   # Fernet key for contact fields at rest (D-06)
    handoffs_per_session: int = 3
    outbox_max_attempts: int = 5
    display_name: str = "Zoiko Assure Assistant"   # D-02: neutral label until the Evidox name is cleared
    retention_register: Path = field(default_factory=lambda: Path(__file__).parent / "governance" / "retention_schedule.json")
    adr_register: Path = field(default_factory=lambda: Path(__file__).parent / "governance" / "adr_register.json")

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        data_dir = Path(env("ZA_DATA_DIR", Path(__file__).resolve().parents[2] / "var"))
        data_dir.mkdir(parents=True, exist_ok=True)
        mode = env("EVIDOX_MODE", "mock").strip().lower()
        if mode not in MODES:
            raise RuntimeError(f"EVIDOX_MODE must be one of {MODES}")
        return cls(
            mode=mode,
            database_url=env("EVIDOX_DATABASE_URL", f"sqlite:///{(data_dir / 'evidox.db').as_posix()}" if mode == "mock" else ""),
            public_v1_enabled=_bool("EVIDOX_PUBLIC_V1_ENABLED"),
            generation_enabled=_bool("EVIDOX_GENERATION_ENABLED"),
            handoff_enabled=_bool("EVIDOX_HANDOFF_ENABLED"),
            log_payloads=_bool("EVIDOX_LOG_PAYLOADS"),
            corpus_release_id=env("EVIDOX_PUBLIC_CORPUS_RELEASE", ""),
            architecture_baseline_id=env("EVIDOX_ARCHITECTURE_BASELINE_ID", ""),
            provider_id=env("EVIDOX_PROVIDER_ID", ""),
            region_policy_ref=env("EVIDOX_REGION_POLICY_REF", ""),
            retention_schedule_id=env("EVIDOX_RETENTION_SCHEDULE_ID", ""),
            notice_bundle_id=env("EVIDOX_NOTICE_BUNDLE_ID", ""),
            slo_policy_id=env("EVIDOX_SLO_POLICY_ID", ""),
            allowed_origins=tuple(o.strip() for o in env("EVIDOX_ALLOWED_ORIGINS", "").split(",") if o.strip()),
            session_ttl_seconds=_int("EVIDOX_SESSION_TTL_SECONDS", 900),
            session_requests_per_minute=_int("EVIDOX_SESSION_RPM", 20),
            ip_requests_per_minute=_int("EVIDOX_IP_RPM", 60),
            session_creates_per_minute_per_ip=_int("EVIDOX_SESSION_CREATE_RPM", 10),
            session_max_requests=_int("EVIDOX_SESSION_MAX_REQUESTS", 200),
            generation_budget_per_session=_int("EVIDOX_GENERATION_BUDGET_PER_SESSION", 5),
            mock_model_mode=env("EVIDOX_MOCK_MODEL_MODE", "ok"),
            ops_read_key_digest=env("EVIDOX_OPS_READ_KEY_SHA256", ""),
            ops_incident_key_digest=env("EVIDOX_OPS_INCIDENT_KEY_SHA256", ""),
            editorial_key_digest=env("EVIDOX_EDITORIAL_KEY_SHA256", ""),
            citation_hosts=tuple(h.strip().lower() for h in env("EVIDOX_CITATION_HOSTS", "").split(",") if h.strip()),
            release_signing_key=env("EVIDOX_RELEASE_SIGNING_KEY", ""),
            handoff_destination=env("EVIDOX_HANDOFF_DESTINATION", ""),
            notice_version=env("EVIDOX_NOTICE_VERSION", ""),
            case_encryption_key=env("EVIDOX_CASE_ENCRYPTION_KEY", ""),
            handoffs_per_session=_int("EVIDOX_HANDOFFS_PER_SESSION", 3),
            outbox_max_attempts=_int("EVIDOX_OUTBOX_MAX_ATTEMPTS", 5),
            display_name=env("EVIDOX_DISPLAY_NAME", "Zoiko Assure Assistant"),
        )
