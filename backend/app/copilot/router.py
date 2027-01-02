"""POST /api/copilot/turns, GET /api/copilot/status. Turns need a signed-in HUMAN and also need the organisation's own 'read'
permission and one of the pilot roles (ZA_COPILOT_ROLES, default CCO and REGULATORY_ANALYST: plan D-C6 pilot)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..security import READ, Ctx, authenticated, authorize
from . import config, service

router = APIRouter(prefix="/copilot")


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(pattern=r"^(user|assistant)$")
    text: str = Field(max_length=config.CopilotSettings.max_text)


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1, max_length=config.CopilotSettings.max_text)
    history: list["Turn"] = Field(default_factory=list, max_length=6)       # recent messages, for follow-up questions only

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text is blank")
        return v


def _role_ok(ctx: Ctx, cfg: config.CopilotSettings) -> bool:
    """Pilot restriction (plan D-C6): only people holding one of the listed roles, in addition to 'read'."""
    return any(a.role_code in cfg.roles for a in ctx.grants())


def _gate(ctx: Ctx) -> config.CopilotSettings:
    cfg = config.load()
    if not cfg.allows(ctx.actor.tenant_id):
        raise HTTPException(404, "Not found")           # off (or not opted in) looks like no such feature
    if not _role_ok(ctx, cfg):
        raise HTTPException(403, "Not available for your role")
    return cfg


@router.get("/status")
def copilot_status(ctx: Ctx = Depends(authenticated())):
    """Lets the UI decide whether to show the panel. Never an error for an ineligible principal: just enabled=false."""
    cfg = config.load()
    ok = ctx.actor.actor_type == "HUMAN" and cfg.allows(ctx.actor.tenant_id) and "read" in ctx.perms() and _role_ok(ctx, cfg)
    return {"enabled": bool(ok), "max_text": cfg.max_text}


@router.post("/turns")
def copilot_turn(body: TurnIn, ctx: Ctx = Depends(authorize(*READ, human=True))):
    cfg = _gate(ctx)
    if service.rate_limited(ctx.actor.actor_id, cfg.turns_per_minute):
        raise HTTPException(429, "Too many questions; wait a moment.")
    return service.run_turn(ctx, cfg, body.text, body.request_id, [t.model_dump() for t in body.history])
