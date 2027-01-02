"""Wire contracts for S-01, A-01, F-01, O-01, O-02 (Docs 05/11/12). `extra="forbid"` everywhere: an injected field
such as tenant_id is a validation error, never silently ignored. The answer-kind enum is frozen; a new value is a
versioned contract change (Doc 12 §03), not a code edit."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AnswerKind = Literal["approved_faq", "cited_answer", "clarify", "boundary", "handoff", "unavailable"]
ANSWER_KINDS = ("approved_faq", "cited_answer", "clarify", "boundary", "handoff", "unavailable")
UI_PAGES = ("public-product-page", "public-home", "public-pricing", "public-contact", "public-other")
FEEDBACK_REASONS = ("missing_detail", "incorrect", "unclear", "unrelated", "other")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UiContext(_Strict):
    page: Literal["public-product-page", "public-home", "public-pricing", "public-contact", "public-other"]


class SessionRequest(_Strict):
    locale: str = Field(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
    ui_context: UiContext


class SessionLimits(_Strict):
    max_question_chars: int
    requests_per_minute: int
    max_requests: int


class SessionResponse(_Strict):
    session_token: str
    expires_at: str
    limits: SessionLimits
    assistant_name: str


class AnswerRequest(_Strict):
    session_token: str = Field(min_length=20, max_length=200)
    request_id: str = Field(pattern=r"^[A-Za-z0-9_\-]{8,64}$")
    text: str = Field(min_length=1)           # upper bound enforced in the handler: 2,001 chars must be 413, not 422
    locale: str = Field(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
    ui_context: UiContext


class Citation(_Strict):
    citation_id: str
    label: str
    url: str
    source_revision: str
    verified_at: str


class AnswerResponse(_Strict):
    response_id: str
    correlation_id: str
    answer_kind: AnswerKind
    answer_text: str
    claims: list[dict] = []
    span_ids: list[str] = []
    citations: list[Citation] = []
    safe_actions: list[str] = []
    corpus_release_id: str | None = None
    policy_flags: list[str] = []
    suggestions: list[str] = []      # titles of other APPROVED FAQs in the pinned release; each one answers as a reviewed FAQ when asked


class FeedbackRequest(_Strict):
    session_token: str = Field(min_length=20, max_length=200)
    response_id: str = Field(pattern=r"^evx_r_[A-Za-z0-9]{8,40}$")
    rating: Literal["helpful", "not_helpful"]
    reason_code: Literal["missing_detail", "incorrect", "unclear", "unrelated", "other"] | None = None


class DisableGenerationRequest(_Strict):
    incident_id: str = Field(pattern=r"^[A-Za-z0-9_\-]{4,64}$")
    reason_code: Literal["verification_integrity_issue", "provider_incident", "source_incident", "cost_abuse", "other"]
    requested_state: Literal["disabled"]      # the kill switch can only disable; there is no "enabled" value


HANDOFF_TOPICS = ("product_enquiry", "demo_request", "general_contact")


class HandoffRequest(_Strict):
    session_token: str = Field(min_length=20, max_length=200)
    request_id: str = Field(pattern=r"^[A-Za-z0-9_\-]{8,64}$")
    contact_email: str = Field(min_length=3, max_length=254)
    name: str | None = Field(default=None, max_length=80)
    topic: Literal["product_enquiry", "demo_request", "general_contact"]
    visitor_message: str | None = Field(default=None, max_length=500)
    privacy_notice_version: str = Field(min_length=3, max_length=80)


class HandoffAccepted(_Strict):
    case_reference: str
    state: Literal["accepted"]
    correlation_id: str
