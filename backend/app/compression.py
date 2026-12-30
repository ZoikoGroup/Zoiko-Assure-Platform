"""Response compression (T4.9): gzip for JSON responses large enough to gain from it.

A response is compressed when the request accepts gzip (Accept-Encoding, RFC 9110 §12.5.3) and the response:
  * is application/json or application/problem+json;
  * arrives whole, in one body message (a streamed body passes through unchanged);
  * is at least MINIMUM_SIZE bytes (1 KiB);
  * has a status with a full body (not 1xx, 204, 206 or 304) and no Content-Encoding, Content-Range or ETag of its own.
    An ETag names one representation, so the strong validators of the rule drafts (app/routers/rules.py) stay valid;
  * is not under /api/auth/ and is not marked Cache-Control: no-store. Those responses carry credentials and one-time
    codes: sign-in, federation, registration, step-up, invitation links and the platform's key-enrolment codes. They are
    never compressed (BREACH).
A HEAD request is never compressed. Every other content type, evidence downloads and packages included, passes through
with its bytes and headers unchanged.

An eligible response says Vary: Accept-Encoding whether or not this request was compressed. A compressed one gains
Content-Encoding: gzip and its compressed Content-Length; every other header is kept. Level 6: T4.9 measured 5 to 15
times smaller bodies for the large lists, at about 1 to 4 ms for 140 to 340 KB; level 9 saved 1 to 3 % more and took
nearly twice as long. A body of OFF_LOOP_SIZE or more is compressed in a worker thread (zlib releases the GIL), so the
event loop keeps serving other requests meanwhile.
"""
from __future__ import annotations

import functools
import gzip

import anyio
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MINIMUM_SIZE = 1024
LEVEL = 6
OFF_LOOP_SIZE = 64 * 1024
COMPRESSIBLE_TYPES = frozenset({"application/json", "application/problem+json"})
NEVER_COMPRESSED_PATHS = ("/api/auth/",)
NO_FULL_BODY = frozenset({204, 206, 304})


def accepts_gzip(header: str) -> bool:
    """Whether an Accept-Encoding value accepts gzip: a gzip (or x-gzip) coding with a q-value above 0, otherwise a *
    with one. An explicit gzip;q=0 refuses gzip even when * is accepted, and a malformed q-value counts as 0."""
    star = False
    for part in header.split(","):
        coding, _, params = part.partition(";")
        coding = coding.strip().lower()
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value.strip())
                except ValueError:
                    q = 0.0
        if coding in ("gzip", "x-gzip"):
            return q > 0
        if coding == "*":
            star = q > 0
    return star


def compressible(status: int, headers: Headers, size: int, minimum_size: int = MINIMUM_SIZE) -> bool:
    """Whether a whole response body of `size` bytes, with this status and these headers, is one this module compresses
    (the module docstring's rules other than the request's path, method and Accept-Encoding)."""
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    cache = {d.split("=", 1)[0].strip().lower() for d in headers.get("cache-control", "").split(",")}
    return (status >= 200 and status not in NO_FULL_BODY and media_type in COMPRESSIBLE_TYPES and size >= minimum_size
            and "content-encoding" not in headers and "content-range" not in headers and "etag" not in headers
            and "no-store" not in cache)


class GZipJSONMiddleware:
    """Pure ASGI middleware applying this module's rules. The response start is held until the first body message shows
    whether the body arrives whole and is eligible; nothing else is buffered or reordered."""

    def __init__(self, app: ASGIApp, minimum_size: int = MINIMUM_SIZE, level: int = LEVEL) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compress = functools.partial(gzip.compress, compresslevel=level, mtime=0)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] == "HEAD" or scope["path"].startswith(NEVER_COMPRESSED_PATHS):
            await self.app(scope, receive, send)
            return
        accepted = accepts_gzip(Headers(scope=scope).get("accept-encoding", ""))
        held: Message | None = None
        decided = False

        async def respond(message: Message) -> None:
            nonlocal held, decided
            if decided:
                await send(message)
                return
            if message["type"] == "http.response.start":
                held = message
                return
            decided = True
            start, held = held, None
            if start is None:
                await send(message)
                return
            if message["type"] != "http.response.body":  # an extension message (pathsend, zerocopysend): unchanged
                await send(start)
                await send(message)
                return
            body = message.get("body", b"")
            headers = MutableHeaders(raw=list(start["headers"]))
            if message.get("more_body", False) or not compressible(start["status"], headers, len(body),
                                                                   self.minimum_size):
                await send(start)
                await send(message)
                return
            headers.add_vary_header("Accept-Encoding")
            if accepted:
                body = (await anyio.to_thread.run_sync(self.compress, body) if len(body) >= OFF_LOOP_SIZE
                        else self.compress(body))
                headers["Content-Encoding"] = "gzip"
                headers["Content-Length"] = str(len(body))
                message = {**message, "body": body}
            await send({**start, "headers": headers.raw})
            await send(message)

        await self.app(scope, receive, respond)
