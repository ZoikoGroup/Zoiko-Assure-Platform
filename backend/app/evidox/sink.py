"""Handoff destination adapter seam (D-05 OPEN). Only a synthetic MockSink exists. A real CRM/support adapter must be
idempotent on case_ref (the outbox delivers at-least-once) and report permanent refusals as PermanentSinkError."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings


class SinkError(Exception):
    """Transient failure: retry with backoff."""


class PermanentSinkError(SinkError):
    """The destination will never accept this item: quarantine, do not retry."""


@dataclass(frozen=True)
class CasePayload:
    case_ref: str
    topic: str
    email: str
    name: str | None
    message: str | None
    notice_version: str


class MockSink:
    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.delivered: dict[str, CasePayload] = {}      # keyed by case_ref: a redelivery overwrites, never duplicates
        self.attempts = 0

    def deliver(self, p: CasePayload) -> None:
        self.attempts += 1
        if self.mode == "down":
            raise SinkError("synthetic outage")
        if self.mode == "poison":
            raise PermanentSinkError("synthetic rejection")
        self.delivered[p.case_ref] = p


def build_sink(settings: Settings):
    return MockSink() if settings.mode == "mock" and settings.handoff_destination == "mock" else None
