"""Effective feature flags, evaluated SERVER-SIDE on every request (Doc 10 §05). A runtime override can only make the
service safer: the kill switch turns generation off and nothing in this module can turn anything on."""
from __future__ import annotations

from .config import Settings
from .store import FlagState, Store, utcnow

GENERATION_KILLED = "generation_disabled"


def generation_killed(store: Store) -> bool:
    with store.session() as db:
        row = db.get(FlagState, GENERATION_KILLED)
        return bool(row and row.value == "true")


def effective_generation(settings: Settings, store: Store) -> bool:
    return settings.generation_enabled and not generation_killed(store)


def kill_generation(db) -> bool:
    """Returns True only when this call performed the transition (so exactly one audit receipt is written)."""
    row = db.get(FlagState, GENERATION_KILLED)
    if row and row.value == "true":
        return False
    if row:
        row.value, row.updated_at = "true", utcnow()
    else:
        db.add(FlagState(key=GENERATION_KILLED, value="true", updated_at=utcnow()))
    return True


def effective_generation_db(settings: Settings, db) -> bool:
    """Same rule as effective_generation, read inside the caller's transaction (the kill switch is checked per request)."""
    row = db.get(FlagState, GENERATION_KILLED)
    return settings.generation_enabled and not (row and row.value == "true")
