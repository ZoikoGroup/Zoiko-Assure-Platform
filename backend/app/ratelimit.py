"""A small in-process rate limit for the public endpoints: sign-in, registration, verification, password reset, federated
sign-in and hand-over, invitations, enrolment and package verification.

Per client address and endpoint group: at most ``ZA_AUTH_RATE_LIMIT`` requests (default 30) in any
``ZA_AUTH_RATE_WINDOW_SECONDS`` (default 600). For sign-in only the failures count (`failures`), so colleagues behind one
office address do not use up each other's. ``ZA_AUTH_RATE_LIMIT=0`` turns it off, on a local machine only (`problems`).
Limits per account (the sign-in lockout, app/auth.py) and per email address (app/registration.py) are separate and
database-backed, so they hold across processes.

It is per process: N API workers allow up to N times the limit, and a reverse proxy in front of the API should enforce its
own. No shared store is decided. These figures are the existing defaults for the public account endpoints; no
specification sets others (ZA-SEC-001 §20, API-REQ-047 state the need, not the values).

The client address is the connection's, as the ASGI server reports it; the application reads no forwarding header itself.
Behind a reverse proxy, uvicorn takes the address from ``X-Forwarded-For`` for the proxies named in
``FORWARDED_ALLOW_IPS`` only. It must name them: trusting everybody (``*``) lets a caller write any address it likes, so a
deployed API refuses to start with it.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import contextmanager

from fastapi import HTTPException, Request

from .environment import deployed

log = logging.getLogger(__name__)
DEFAULT_LIMIT, DEFAULT_WINDOW = 30, 600.0
MAX_TRACKED = 10_000  # addresses remembered at once: about 10 MB at the default limit
_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = {}  # the least recently used first


def _limit(environ: Mapping[str, str] | None = None) -> tuple[int, float]:
    env = os.environ if environ is None else environ
    try:
        limit = int(env.get("ZA_AUTH_RATE_LIMIT") or DEFAULT_LIMIT)
        window = float(env.get("ZA_AUTH_RATE_WINDOW_SECONDS") or DEFAULT_WINDOW)
    except ValueError:
        return DEFAULT_LIMIT, DEFAULT_WINDOW
    return limit, window if window > 0 and window != float("inf") else DEFAULT_WINDOW  # NaN compares as neither


def client_address(host: str | None) -> str:
    """Whom an address is counted as. An IPv6 customer is given a whole /64 at least and may use any address of it, so
    the network counts; an IPv4 address written as an IPv6 one is the IPv4 address."""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return (host or "unknown")[:64]
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    return f"{ipaddress.IPv6Address(int(ip) >> 64 << 64)}/64"


def _count(key: tuple[str, str], limit: int, window: float) -> tuple[float | None, float]:
    """Counts one event for `key`: (None, when it was counted), or (seconds to wait, now) where the limit is reached and
    nothing was counted. Memory stays bounded: the address that was quiet the longest is forgotten first."""
    now = time.monotonic()
    with _lock:
        q = _hits.pop(key, None) or deque()
        _hits[key] = q  # the most recently used is last
        while q and q[0] <= now - window:
            q.popleft()
        if len(q) >= limit:
            return max(1.0, q[0] + window - now), now
        q.append(now)
        while len(_hits) > MAX_TRACKED:
            del _hits[next(iter(_hits))]
    if len(q) == limit:  # once per address and window; whose it is stands in the access log
        log.warning("rate limit reached: %s", key[0])
    return None, now


def _refuse(wait: float) -> None:
    raise HTTPException(429, {"error": "RATE_LIMITED", "message": "Too many attempts. Wait a few minutes and "
                              "try again."}, headers={"Retry-After": str(int(wait))})


def check(request: Request, group: str) -> None:
    """Count this request against `group` for its client address; 429 once the limit is reached."""
    limit, window = _limit()
    if limit <= 0:
        return
    wait, _ = _count((group, client_address(request.client.host if request.client else None)), limit, window)
    if wait is not None:
        _refuse(wait)


@contextmanager
def failures(request: Request, group: str):
    """`check`, for an endpoint where only a refused attempt counts: the enclosed work raises a 401 for one. It is counted
    before the work and taken back if it was none, so attempts made at the same time cannot outrun the limit."""
    limit, window = _limit()
    if limit <= 0:
        yield
        return
    key = (group, client_address(request.client.host if request.client else None))
    wait, counted = _count(key, limit, window)
    if wait is not None:
        _refuse(wait)
    failed = False
    try:
        yield
    except HTTPException as e:
        failed = e.status_code == 401
        raise
    finally:
        if not failed:
            with _lock:
                q = _hits.get(key)
                if q and counted in q:
                    q.remove(counted)


def allow_key(group: str, key: str, *, limit: int, window: float) -> bool:
    """Whether one more event for `key` fits `limit` per `window` seconds in this process (counted when it does). For
    notifications that must not be sent repeatedly, e.g. "you already have an account" to one address."""
    return _count((group, key), limit, window)[0] is None


def reset() -> None:
    """Tests: forget every count."""
    with _lock:
        _hits.clear()


# ------------------------------------------------------------------------------------------------ start-up
def _trusted_proxies(environ: Mapping[str, str], argv: Sequence[str]) -> str:
    """Whose X-Forwarded-For uvicorn believes: its --forwarded-allow-ips argument, or else FORWARDED_ALLOW_IPS."""
    option = "--forwarded-allow-ips"
    for i, a in enumerate(argv):
        if a == option and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(option + "="):
            return a.partition("=")[2]
    return environ.get("FORWARDED_ALLOW_IPS", "")


def _trusts_everybody(proxies: str) -> bool:
    for p in (p.strip() for p in proxies.split(",")):
        try:
            if p == "*" or ipaddress.ip_network(p, strict=False).prefixlen == 0:
                return True
        except ValueError:
            continue  # a name: uvicorn compares it as it is written
    return False


def problems(environ: Mapping[str, str] | None = None, argv: Sequence[str] | None = None) -> list[str]:
    """What makes the limits here useless, each as a sentence for the start-up log."""
    env, found = os.environ if environ is None else environ, []
    if _trusts_everybody(_trusted_proxies(env, sys.argv if argv is None else argv)):
        found.append("FORWARDED_ALLOW_IPS (or --forwarded-allow-ips) trusts every address, so any caller can choose the "
                     "address it is counted under: name the reverse proxies in front of the API")
    if _limit(env)[0] <= 0:
        found.append("ZA_AUTH_RATE_LIMIT turns the rate limit of the public endpoints off")
    return found


def require_effective_limits() -> None:
    """Start-up: a deployed API does not run with limits that anybody can step around; a local one says so and goes on."""
    if found := problems():
        if deployed():
            raise RuntimeError("Refusing to start: " + "; ".join(found))
        log.warning("%s. Accepted on a local machine only.", "; ".join(found))
