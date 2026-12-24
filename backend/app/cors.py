"""Which browser origins may call the API (ZA_CORS), checked at start-up and never guessed (CTO directive
ZA-CTO-RESP-2026-12-22, R4; API-REQ-034).

ZA_CORS is a comma-separated list of exact origins, each scheme://host[:port] as a browser sends it. `install` refuses
to start the API on anything else: a wildcard, "null", a path, a user name, capitals, a default port, an empty entry.
Every origin is https. The one exception is http://localhost[:port], or a name under .localhost, while ZA_ENVIRONMENT is
development or test, where the frontend is served from the same machine (the rule app/webauthn_config.py already applies;
RFC 6761 reserves these names for the machine itself). There, an unset ZA_CORS means http://localhost:5173; everywhere
else it has no default and must be set (app/environment.py `deployed`).

The deployment checks the same thing before it changes anything, by running this module from the release
(``python -m app.cors --frontend-url URL``, .github/workflows/deploy-environment.yml): one set of rules, in
`allowed_origins`.

CORS only tells a browser which pages may read an answer. It is neither authorization nor CSRF protection: every route
keeps its own guard, whatever the origin.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import sys
from collections.abc import Mapping
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import Response
from starlette.types import Message, Send

from .environment import deployed
from .webauthn_config import _LABEL, DEFAULT_ORIGINS, _is_localhost

VAR = "ZA_CORS"
# What the API's routes use and the frontend sends; tests/test_cors_configuration.py compares both with the routes. The
# development identity header (X-Actor-Id) is for tests and scripts, never for a page.
ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH")
ALLOWED_HEADERS = ("Authorization", "Content-Type", "Idempotency-Key", "If-Match", "X-Step-Up")


def _host_ok(host: str) -> bool:
    if ":" in host or host.rsplit(".", 1)[-1].isdigit():  # an IP address, in the one form browsers write it
        try:
            return str(ipaddress.ip_address(host)) == host
        except ValueError:
            return False
    return len(host) <= 253 and all(_LABEL.fullmatch(label) for label in host.split("."))


def _origin_problem(origin: str, local: bool) -> str | None:
    """Why `origin` is refused, or None. The value itself is never repeated: it may hold a password."""
    if not origin:
        return "is empty"
    if "*" in origin:
        return "is a wildcard; list each origin exactly"
    if origin.lower() == "null":
        return "is 'null', which any sandboxed page or local file can send"
    try:
        u = urlsplit(origin)
        host, port = u.hostname or "", u.port
    except ValueError:
        host, port, u = "", None, None
    # Rebuilt from its parts: a path, user name, capitals, stray characters or an empty port leave a difference.
    exact = u and f"{u.scheme}://{f'[{host}]' if ':' in host else host}{'' if port is None else f':{port}'}"
    if exact != origin or port == 0 or u.scheme not in ("https", "http") or not _host_ok(host):
        return "is not an origin; write https://host[:port] in lower case, with no path, user name or trailing slash"
    if (u.scheme, port) in (("https", 443), ("http", 80)):
        return "names its scheme's default port, which browsers leave out"
    if u.scheme == "http" and not (local and _is_localhost(host)):
        return "uses http; use https (http://localhost is accepted only when ZA_ENVIRONMENT is development or test)"
    return None


def allowed_origins(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The exact origins ZA_CORS allows. Raises RuntimeError, naming each refused entry by its position, unless every
    entry is acceptable."""
    env = os.environ if environ is None else environ
    raw = env.get(VAR)
    if raw is None:
        if deployed(env):
            raise RuntimeError(f"Refusing to start: {VAR} is required in a deployed environment: list the frontend's "
                               f"https origin(s)")
        raw = DEFAULT_ORIGINS
    origins = [o.strip(" ") for o in raw.split(",")]
    if found := [f"entry {n} {p}" for n, o in enumerate(origins, 1) if (p := _origin_problem(o, not deployed(env)))]:
        raise RuntimeError(f"Refusing to start: {VAR}: " + "; ".join(found))
    return tuple(dict.fromkeys(origins))


class ExactOriginCORS(CORSMiddleware):
    """Starlette's CORS middleware, except that only an approved origin gets any Access-Control header. Starlette sends
    Access-Control-Allow-Credentials to every origin, and the methods and headers with a refused preflight."""

    def preflight_response(self, request_headers: Headers) -> Response:
        response = super().preflight_response(request_headers)
        if response.status_code != 200:  # the origin, the method or a header was refused: nothing is approved
            for name in [n for n in response.headers if n.startswith("access-control-")]:
                del response.headers[name]
        return response

    async def send(self, message: Message, send: Send, request_headers: Headers) -> None:
        origin = request_headers.get("origin")
        if message["type"] == "http.response.start" and (origin is None or not self.is_allowed_origin(origin)):
            message.setdefault("headers", [])
            MutableHeaders(scope=message).add_vary_header("Origin")  # an approved origin's answer has other headers
            await send(message)
            return
        await super().send(message, send, request_headers)


def install(app: FastAPI, environ: Mapping[str, str] | None = None) -> None:
    """Adds the CORS layer for ZA_CORS to `app`, or raises RuntimeError before the app can serve anything."""
    app.add_middleware(ExactOriginCORS, allow_origins=allowed_origins(environ), allow_credentials=True,
                       allow_methods=ALLOWED_METHODS, allow_headers=ALLOWED_HEADERS)


def main(argv: list[str] | None = None) -> int:
    """``python -m app.cors --frontend-url URL``: check this environment's ZA_CORS as the API does at start-up, and that
    it lists URL, the deployed frontend, exactly. Prints the reason and exits 1, or the accepted origins and exits 0."""
    parser = argparse.ArgumentParser(prog="python -m app.cors", description=main.__doc__)
    parser.add_argument("--frontend-url", required=True, help="the frontend's origin, which must be listed")
    frontend = parser.parse_args(argv).frontend_url
    try:
        origins = allowed_origins()
    except RuntimeError as e:
        print(e)
        return 1
    if frontend not in origins:
        print(f"{VAR} must list ZA_FRONTEND_URL, the frontend's origin, exactly")
        return 1
    print(f"{VAR} accepted: {', '.join(origins)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
