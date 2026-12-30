"""Fixed read-tool registry. A tool is nothing but an existing platform READ endpoint function, invoked in-process with the
caller's own Ctx after the SAME authorization decision the route would make (`ctx.check(requirement, entity, params)`),
so RBAC, entity scope, tenant RLS and refusal auditing are identical to the REST API. The model/planner cannot name
anything outside this table, and the checks in load() (on first use) + tests keep each tool pinned to a GET endpoint with a
declared guard."""
from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import HTTPException

from ..security import Ctx

MAX_ITEMS = 12


@dataclass(frozen=True)
class Tool:
    name: str
    method: str
    path: str                          # for the parity test: must be a registered GET operation
    endpoint: Callable[..., Any]
    kwargs: dict = field(default_factory=dict)  # EVERY non-ctx parameter of the endpoint must be pinned here


def _guard(endpoint: Callable):
    p = inspect.signature(endpoint).parameters.get("ctx")
    dep = getattr(getattr(p, "default", None), "dependency", None)
    if dep is None or not hasattr(dep, "za_requirement"):
        raise RuntimeError(f"{endpoint.__name__} has no authorize() guard on ctx")
    return dep


def _validate(t: Tool) -> None:
    if t.method != "GET":
        raise RuntimeError(f"tool {t.name} is not a read")
    g = _guard(t.endpoint)
    req = g.za_requirement
    if req.step_up or req.platform or req.self_service or not req.permissions:
        raise RuntimeError(f"tool {t.name}: requirement not suitable for a read tool")
    extra = [n for n in inspect.signature(t.endpoint).parameters if n != "ctx" and n not in t.kwargs]
    if extra:                                                           # an unpinned Query()/Path() default would leak a marker object
        raise RuntimeError(f"tool {t.name}: unpinned parameters {extra}")


# name -> the platform READ route it wraps. Resolved from the real route table, so a rename or a removed guard fails loudly.
WRAPPED = {"/dashboard": "dashboard", "/dashboard/attention": "attention", "/obligations": "obligations", "/controls": "controls",
           "/issues": "issues", "/evidence": "evidence", "/fact-requests": "fact_requests", "/evidence-conflicts": "evidence_conflicts"}
# The pinned value of every non-ctx parameter, per tool (checked by _validate). These lists have an opt-in page (T2-13):
# limit and cursor both None is the unpaged register they answered before, so each tool reads exactly what it read then.
# T3 added include_total (only read on a page) to /issues and a page plus a status filter to /fact-requests: pinned to
# their defaults, so these tools too read exactly what they read before.
PINNED = {"obligations": {"limit": None, "cursor": None}, "controls": {"limit": None, "cursor": None},
          "issues": {"limit": None, "cursor": None, "include_total": False}, "evidence": {"limit": None, "cursor": None},
          "fact_requests": {"status": None, "limit": None, "cursor": None, "include_total": False}}
TOOLS: dict[str, Tool] = {}
_LOAD_LOCK = threading.Lock()


def load() -> dict[str, Tool]:
    """The registry: built and checked on first use, and published only once every tool has passed. A failure publishes
    nothing, so it is raised again on every call instead of leaving unchecked tools behind, and the lock means no caller
    is handed a registry that is still being built or checked."""
    global TOOLS
    published = TOOLS
    if published:
        return published
    with _LOAD_LOCK:
        if TOOLS:                                       # published by another caller while this one waited
            return TOOLS
        from ..main import ROUTERS
        found: dict[str, Tool] = {}
        for rt in ROUTERS:
            for r in rt.routes:
                if getattr(r, "path", None) in WRAPPED and "GET" in r.methods:
                    name = WRAPPED[r.path]
                    found[name] = Tool(name, "GET", "/api" + r.path, r.endpoint, dict(PINNED.get(name, {})))
        missing = set(WRAPPED.values()) - set(found)
        if missing:
            raise RuntimeError(f"copilot tools not found in the route table: {sorted(missing)}")
        for t in found.values():
            _validate(t)
        TOOLS = found                                   # publish: only a registry in which every tool passed
        return TOOLS


class ToolDenied(Exception):
    def __init__(self, tool: str, status: int):
        self.tool, self.status = tool, status


def invoke(ctx: Ctx, name: str) -> Any:
    """Authorize exactly as the route would, then run it. Raises ToolDenied (403/404) or lets 5xx propagate."""
    t = load()[name]
    g = _guard(t.endpoint)
    try:
        ctx.check(g.za_requirement, g.za_entity, dict(t.kwargs))
    except HTTPException as e:
        raise ToolDenied(name, e.status_code) from None
    return t.endpoint(ctx=ctx, **t.kwargs)
