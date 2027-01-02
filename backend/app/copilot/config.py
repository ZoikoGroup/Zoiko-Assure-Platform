"""Copilot switches. Everything is OFF unless explicitly enabled, per environment AND per tenant (plan D-C4)."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class CopilotSettings:
    enabled: bool
    tenants: frozenset[str]          # opted-in tenant ids; "*" = every tenant (deliberate, never a default)
    turns_per_minute: int
    roles: frozenset[str] = frozenset()   # role codes allowed to use it (plan D-C6 pilot); empty = nobody
    max_text: int = 1000

    def allows(self, tenant_id: str | None) -> bool:
        return bool(self.enabled and tenant_id and ("*" in self.tenants or tenant_id in self.tenants))


PILOT_ROLES = "CCO,REGULATORY_ANALYST"   # plan section 9, question 3: pilot with these two roles only


def load() -> CopilotSettings:
    """Read on every request so the switch can be flipped by the environment without code, and tests can set it."""
    env = os.environ.get
    try:
        per_min = max(1, int(env("ZA_COPILOT_TURNS_PER_MINUTE", "10")))
    except ValueError:
        per_min = 10
    return CopilotSettings(enabled=env("ZA_COPILOT_ENABLED", "").strip().lower() in ("1", "true", "yes"),
                           tenants=frozenset(t.strip() for t in env("ZA_COPILOT_TENANTS", "").split(",") if t.strip()),
                           turns_per_minute=per_min,
                           roles=frozenset(r.strip().upper() for r in env("ZA_COPILOT_ROLES", PILOT_ROLES).split(",") if r.strip()))
