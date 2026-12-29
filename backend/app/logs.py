"""What the API writes to its log, in which form, and what never reaches it (ZA-SEC-001 §18: "never key bytes").

Every line goes to the process's own output, for whatever runs it to collect; nothing here sends it anywhere, and which
monitoring service receives it is not decided. ``ZA_LOG_FORMAT``: ``json``, one object per line, the default where the
rules of a deployed environment apply; ``text``, the default on a local machine.

Each request has an identifier of its own. It stands on every line written for the request, in the answer's
``X-Assure-Request-Id`` header, and in the body of an answer to an unforeseen error, so a person who reports the reference
leads straight to the lines. It is always made here: one that a caller sends is ignored, as it could be anything. (The
header's name is ZA-API-001 §04's, which is Proposed. The request's audit records and events carry it as their
correlation, app/platform.py; correlation across services is not decided.)

Redaction is the last step before a line is written, over all of it, tracebacks included: a rule for each place that a
message is written could be forgotten in the next one. It removes the values of this process's secret settings, passwords in
URLs, credentials and tokens by their form, the query string of every URL (a federated sign-in returns its code in one, a
search may hold a name), private keys, the values PostgreSQL and pydantic repeat in their errors, and the name part of
email addresses. It is a safety net, no permission to log such things: statements name records by identifier."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from copy import copy
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from .environment import deployed

SETTING = "ZA_LOG_FORMAT"
HEADER = b"x-assure-request-id"
SERVER_ERROR = "Something went wrong on the server."
HIDDEN = "***"
SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
APPLICATION_LOGGERS = ("app", "zoiko", "evidox")  # the names this code logs under; other libraries stay at WARNING

_request: ContextVar[str | None] = ContextVar("za_request_id", default=None)
_secret_values: tuple[str, ...] = ()

_SECRET_NAME = re.compile(r"PASSWORD|SECRET|TOKEN|PRIVATE|_KEY$|_KEYS$|_URL$|_DSN$")
# A caller can put 64 KB of its own into a line, so none of these may take longer than the line is long: each match begins at
# the start of a run or is bounded, and never goes over the same characters from every position again.
_RULES = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "PRIVATE KEY " + HIDDEN),
    (re.compile(r"(?<=://)[^/\s@'\"]+@"), HIDDEN + "@"),
    (re.compile(r"\?[^\s\"'<>=?]*=[^\s\"'<>]*"), "?" + HIDDEN),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 " + HIDDEN),
    (re.compile(r"(?<![\w-])eyJ[\w-]{8,}+\.[\w-]++\.[\w-]*"), HIDDEN),
    (re.compile(r"(?i)\b((?:[a-z]+_)*(?:password|passwd|secret|token|api_?key|authorization|cookie))(['\"]?\s*[=:]\s*)"
                r"('[^']*'|\"[^\"]*\"|[^\s,;)}\]]+)"), r"\1\2" + HIDDEN),
    # PostgreSQL: DETAIL:  Key (email)=(ada@example.com) already exists. / Failing row contains (…). The rest of the line goes.
    (re.compile(r"(Key \(.{1,300}?\)=).*"), r"\1(" + HIDDEN + ")"),
    (re.compile(r"(Failing row contains ).*"), r"\1(" + HIDDEN + ")"),
    (re.compile(r"(input_value=).{0,1000}?(, input_type=)", re.S), r"\1" + HIDDEN + r"\2"),  # pydantic, which shortens it
    (re.compile(r"(?<![\w.+%-])[\w.+%-]++@(?=(?:[\w-]+\.)+[A-Za-z]{2,}\b)"), HIDDEN + "@"),
)


def _secrets_of(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The values that this process's settings keep secret, the longest first: one may contain another. A URL counts for
    its password only. Short values are left out: they would be removed from the middle of ordinary words."""
    found = set()
    for name, value in environ.items():
        if not _SECRET_NAME.search(name.upper()):
            continue
        if "://" in value:
            try:
                value = urlsplit(value).password or ""
            except ValueError:
                continue
            found.add(unquote(value))
        found.add(value.strip())
    return tuple(sorted((v for v in found if len(v) >= 8), key=len, reverse=True))


def redact(text: str) -> str:
    for value in _secret_values:
        text = text.replace(value, HIDDEN)
    for pattern, by in _RULES:
        text = pattern.sub(by, text)
    return text


def request_id() -> str | None:
    """The identifier of the request that is being handled, or None outside of one."""
    return _request.get()


def _one_line(text: str) -> str:
    """A line break or another control character in a value cannot begin a line that looks like one of the API's."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


class _Text(logging.Formatter):
    """The given formatter's own form, on one line but for a traceback, with the request's identifier, redacted."""

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        record = copy(record)
        record.exc_text = None
        if record.name != "uvicorn.access":  # its formatter needs the arguments, and uvicorn has quoted the path
            record.msg, record.args = _one_line(record.getMessage().rstrip()), ()
            if hasattr(record, "color_message"):
                del record.color_message
        text = self.inner.format(record)
        if rid := request_id():
            first, line_break, rest = text.partition("\n")
            text = f"{first} [request {rid}]{line_break}{rest}"
        return redact(text)


class _Json(logging.Formatter):
    """One object per line. `message` and `exception` are redacted before they are quoted, so a pattern sees them as they
    are."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname, "logger": record.name, "message": redact(record.getMessage())}
        if rid := request_id():
            out["request_id"] = rid
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            client, out["method"], path, _, out["status"] = record.args
            out["path"], out["client"] = redact(str(path)), str(client)
        if record.exc_info and record.exc_info[0]:
            out["exception_type"] = record.exc_info[0].__name__
            out["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(out, ensure_ascii=False, default=str)


def _without_query(record: logging.LogRecord) -> bool:
    """The access log names the path only, for every handler that a server or an operator has added to it."""
    if isinstance(record.args, tuple) and len(record.args) == 5 and "?" in str(record.args[2]):
        client, method, path, version, status = record.args
        record.args = (client, method, str(path).partition("?")[0] + "?" + HIDDEN, version, status)
    return True


def log_format(environ: Mapping[str, str] | None = None) -> str:
    """`json` or `text`. Raises RuntimeError for anything else: an operator who asked for something gets it or is told."""
    chosen = ((os.environ if environ is None else environ).get(SETTING) or "").strip()
    if not chosen:
        return "json" if deployed(environ) else "text"
    if chosen not in ("json", "text"):
        raise RuntimeError(f"Refusing to start: {SETTING} must be json or text")
    return chosen


def configure(environ: Mapping[str, str] | None = None, *, handlers: Iterable[logging.Handler] | None = None) -> None:
    """Applies the above to this process's handlers: the server's, which stand before the application is loaded, and one
    for the application's own loggers, which had none (Python then writes bare warnings, and nothing below them). Called
    again, it changes nothing further. Handlers of another kind, such as a test's, are left alone unless they are given."""
    global _secret_values
    chosen = log_format(environ)
    _secret_values = _secrets_of(os.environ if environ is None else environ)
    root = logging.getLogger()
    if handlers is None:
        if not root.handlers:
            own = logging.StreamHandler(sys.stderr)
            own.setFormatter(logging.Formatter("%(levelname)-9s %(name)s: %(message)s"))
            root.addHandler(own)
        handlers = {h for name in ("", *SERVER_LOGGERS) for h in logging.getLogger(name).handlers
                    if type(h) is logging.StreamHandler}
    for h in handlers:
        if not isinstance(h.formatter, (_Text, _Json)):
            h.setFormatter(_Json() if chosen == "json" else _Text(h.formatter or logging.Formatter()))
    access = logging.getLogger("uvicorn.access")
    if _without_query not in access.filters:
        access.addFilter(_without_query)
    for name in APPLICATION_LOGGERS:
        if logging.getLogger(name).level == logging.NOTSET:
            logging.getLogger(name).setLevel(logging.INFO)


class RequestContext:
    """Gives each request its identifier, and answers an error that nothing else has: until now that was bare text without
    a reference, sent outside the CORS layer, so a browser reported a lost connection. The error goes on to the server,
    which logs it with its traceback under the same identifier. Nothing about it is in the answer."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = uuid.uuid4().hex
        _request.set(rid)
        started = False

        async def named(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message = {**message, "headers": [*message.get("headers", ()), (HEADER, rid.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, named)
        except Exception:
            if not started:
                body = json.dumps({"detail": f"{SERVER_ERROR} Reference: {rid}.", "request_id": rid}).encode()
                await named({"type": "http.response.start", "status": 500, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await named({"type": "http.response.body", "body": body})
            raise
