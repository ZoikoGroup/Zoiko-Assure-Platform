"""A small in-process rate limit for the public account endpoints (registration, verification, password reset,
federated sign-in start and hand-over).

Per client address and endpoint group: at most ``ZA_AUTH_RATE_LIMIT`` requests (default 30) in any
``ZA_AUTH_RATE_WINDOW_SECONDS`` (default 600). ``ZA_AUTH_RATE_LIMIT=0`` turns it off. It is per process, so N API
workers allow up to N times the limit; a reverse proxy in front of the API should enforce its own limit, and must pass
the client address through (uvicorn ``--proxy-headers``), or every request counts as the proxy's. Per-address email
limits are separate and database-backed (app/registration.py), so they hold across processes.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = {}


def _limit() -> tuple[int, float]:
    try:
        return int(os.environ.get("ZA_AUTH_RATE_LIMIT", "30")), float(os.environ.get("ZA_AUTH_RATE_WINDOW_SECONDS", "600"))
    except ValueError:
        return 30, 600.0


def check(request: Request, group: str) -> None:
    """Count this request against `group` for its client address; 429 once the limit is reached."""
    limit, window = _limit()
    if limit <= 0:
        return
    key = (group, request.client.host if request.client else "unknown")
    now = time.monotonic()
    with _lock:
        q = _hits.setdefault(key, deque())
        while q and q[0] <= now - window:
            q.popleft()
        if len(q) >= limit:
            retry = max(1, int(q[0] + window - now))
            raise HTTPException(429, {"error": "RATE_LIMITED", "message": "Too many attempts. Wait a few minutes and "
                                      "try again."}, headers={"Retry-After": str(retry)})
        q.append(now)
        if len(_hits) > 10_000:  # bounded memory: forget idle addresses
            for k in [k for k, v in _hits.items() if not v or v[-1] <= now - window]:
                _hits.pop(k, None)


def allow_key(group: str, key: str, *, limit: int, window: float) -> bool:
    """Whether one more event for `key` fits `limit` per `window` seconds in this process (counted when it does). For
    notifications that must not be sent repeatedly, e.g. "you already have an account" to one address."""
    now = time.monotonic()
    with _lock:
        q = _hits.setdefault((group, key), deque())
        while q and q[0] <= now - window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def reset() -> None:
    """Tests: forget every count."""
    with _lock:
        _hits.clear()
