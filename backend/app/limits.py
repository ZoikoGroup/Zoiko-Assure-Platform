"""Request-body size limits, enforced while the body streams in.

The framework reads a whole body (JSON into memory, an upload to memory and then disk) before the endpoint, its sign-in
check included, runs. So a limit inside the endpoint comes too late, and anybody could make the API read any amount. This
ASGI middleware counts the bytes it hands on and refuses the request with 413 as soon as the limit is passed, whether
Content-Length is honest, wrong or absent, so at most `limit` bytes are ever read.
A reverse proxy in front of the API should enforce the same or a lower limit, and a time limit for slow requests, which
this does not have.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping

SETTING = "ZA_MAX_REQUEST_BYTES"
# Every request that is no file upload. The largest is the text of a regulatory source (POST /sources), sent as JSON. An
# engineering choice that no specification makes (API-REQ-033 asks for limits without a figure), hence the setting.
DEFAULT_BYTES, LEAST_BYTES = 5 * 1024 * 1024, 64 * 1024


def default_limit(environ: Mapping[str, str] | None = None) -> int:
    """ZA_MAX_REQUEST_BYTES, or the default. Raises ValueError for anything that is no such limit: it cannot be turned
    off by a typing error."""
    raw = ((os.environ if environ is None else environ).get(SETTING) or "").strip()
    if not raw:
        return DEFAULT_BYTES
    if not (raw.isascii() and raw.isdigit()) or int(raw) < LEAST_BYTES:
        raise ValueError(f"{SETTING} must be a whole number of bytes, {LEAST_BYTES} or more")
    return int(raw)


class _TooLarge(Exception):
    pass


class BodyLimit:
    """`paths` maps an exact request path to a function returning its byte limit (read per request, so it follows
    the environment). `default` is the limit of every other path; without it they have none."""

    def __init__(self, app, paths: dict[str, Callable[[], int]], default: int | None = None):
        self.app, self.paths, self.default = app, paths, default

    async def __call__(self, scope, receive, send):
        named = self.paths.get(scope.get("path")) if scope["type"] == "http" else None
        if scope["type"] != "http" or (named is None and self.default is None):
            await self.app(scope, receive, send)
            return
        limit, what = (named(), "Upload") if named else (self.default, "Request body")
        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await _reject(send, limit, what)  # refuse before reading any of the body
            return

        state = {"received": 0, "exceeded": False, "started": False}

        async def counted_receive():
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    state["exceeded"] = True
                    raise _TooLarge()
            return message

        async def guarded_send(message):
            # The framework may turn the interrupted body into its own error response; answer 413 instead.
            if state["exceeded"]:
                if message["type"] == "http.response.start" and not state["started"]:
                    state["started"] = True
                    await _reject(send, limit, what)
                return
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except _TooLarge:
            if not state["started"]:
                await _reject(send, limit, what)


async def _reject(send, limit: int, what: str) -> None:
    body = json.dumps({"detail": f"{what} exceeds the {limit} byte limit"}).encode()
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
