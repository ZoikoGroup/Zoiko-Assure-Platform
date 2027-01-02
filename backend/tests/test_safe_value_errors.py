"""Security review I2: a ValueError's message reaches the API caller only when it was written for the caller.

app/main.py ``value_error`` answers every ValueError raised while a request is handled with 422 (unchanged). Only a
ClientSafeValueError (app/codes.py; raised by its controlled-dictionary refusals) keeps its message. Any
other ValueError - a plain one, pydantic's ValidationError, json.JSONDecodeError, UnicodeDecodeError, an internal
guard - is answered with a fixed message and a reference, and its detail goes to the server log only. Request-body
validation (FastAPI's RequestValidationError) and explicit HTTPExceptions are not ValueErrors and are unchanged.

Each case raises from inside the public GET /api/dictionary route (app/routers/core.py calls
codes.dictionary_payload()), monkeypatched for that test only. Runs on the isolated test database of tests/conftest.py.
"""
import json
import logging
import re

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

MARKER = "ZA-I2-SENSITIVE-MARKER-7f3c"
GENERIC = "The request could not be processed."
REFERENCE = re.compile(r"[0-9a-f]{32}")


class _Probe(BaseModel):
    count: int


def _raising(exc: BaseException):
    def payload():
        raise exc
    return payload


def _call(client, monkeypatch, exc: BaseException):
    from app import codes
    monkeypatch.setattr(codes, "dictionary_payload", _raising(exc))
    return client.get("/api/dictionary")


def _pydantic_error() -> ValueError:
    try:
        _Probe.model_validate({"count": f"internal value {MARKER}"})
    except ValueError as e:  # pydantic_core.ValidationError is a ValueError
        return e
    raise AssertionError("the probe model accepted a non-integer")


def _json_error() -> ValueError:
    try:
        json.loads('{"stored": ' + MARKER)
    except ValueError as e:
        return e
    raise AssertionError("json.loads accepted malformed JSON")


def _unicode_error() -> ValueError:
    try:
        (MARKER.encode() + b"\xff").decode("utf-8")
    except ValueError as e:
        return e
    raise AssertionError("an invalid UTF-8 byte decoded")


def _internal_guard() -> ValueError:
    from app.db import context_string
    try:
        context_string("nonce", tenant=f"{MARKER}|other")  # app/db.py's own guard: an internal message
    except ValueError as e:
        return e
    raise AssertionError("context_string accepted a '|'")


def _assert_generic(r, exc: BaseException, caplog) -> str:
    """The fixed answer: 422, the generic text with its reference, nothing of the exception; the log has the detail."""
    assert r.status_code == 422, r.text
    body = r.json()
    assert set(body) == {"detail", "request_id"}, body
    reference = body["request_id"]
    assert REFERENCE.fullmatch(reference), reference
    assert body["detail"] == f"{GENERIC} Reference: {reference}."
    assert MARKER not in r.text and str(exc) not in r.text
    logged = [rec for rec in caplog.records if rec.name == "app.main" and reference in rec.getMessage()]
    assert len(logged) == 1, [rec.getMessage() for rec in caplog.records]
    assert logged[0].levelno == logging.ERROR and logged[0].exc_info and logged[0].exc_info[1] is exc
    assert str(exc) in caplog.text  # the detail is kept, in the server log only
    return reference


# ------------------------------------------------------------------------------------------- 1. intentional messages
def test_the_dictionary_refusals_are_client_safe_and_still_value_errors():
    from app import codes
    from app.codes import ClientSafeValueError
    assert issubclass(ClientSafeValueError, ValueError)
    with pytest.raises(ClientSafeValueError, match="^Undeclared applicability_outcome code: MAYBE$"):
        codes.assert_code("applicability_outcome", "MAYBE")
    with pytest.raises(ClientSafeValueError, match="^Undeclared reason code: NOT_A_REASON$"):
        codes.assert_reason_code("NOT_A_REASON")
    with pytest.raises(ValueError):  # existing `except ValueError` callers still catch them
        codes.assert_code("applicability_outcome", "MAYBE")
    assert codes.assert_code("applicability_outcome", "APPLIES") == "APPLIES"  # declared codes pass unchanged


@pytest.mark.parametrize("check, args, message", [
    ("assert_code", ("applicability_outcome", "MAYBE"), "Undeclared applicability_outcome code: MAYBE"),
    ("assert_reason_code", ("NOT_A_REASON",), "Undeclared reason code: NOT_A_REASON"),
])
def test_intentional_validation_messages_stay_readable(client, monkeypatch, check, args, message):
    from app import codes
    refuse = getattr(codes, check)

    def payload():
        refuse(*args)
    monkeypatch.setattr(codes, "dictionary_payload", payload)
    r = client.get("/api/dictionary")
    assert (r.status_code, r.json()) == (422, {"detail": message})


# ------------------------------------------------------------------------------- 2. internal messages are not shown
@pytest.mark.parametrize("make", [
    lambda: ValueError(f"internal state {MARKER}"),
    _json_error,
    _unicode_error,
    _internal_guard,
    # the class decides, not the text: a plain ValueError with an approved-looking message is still not shown
    lambda: ValueError(f"Undeclared applicability_outcome code: {MARKER}"),
], ids=["plain-value-error", "json-decode-error", "unicode-decode-error", "internal-guard", "approved-looking-text"])
def test_internal_value_error_messages_are_never_exposed(client, monkeypatch, caplog, make):
    exc = make()
    caplog.set_level(logging.ERROR, logger="app.main")
    _assert_generic(_call(client, monkeypatch, exc), exc, caplog)


def test_each_refusal_gets_its_own_reference(client, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="app.main")
    a = _assert_generic(_call(client, monkeypatch, exc := ValueError(MARKER)), exc, caplog)
    caplog.clear()
    b = _assert_generic(_call(client, monkeypatch, exc := ValueError(MARKER)), exc, caplog)
    assert a != b


# --------------------------------------------------------------------- 3. pydantic errors inside a handler: generic
def test_a_pydantic_validation_error_inside_a_handler_gets_the_generic_answer(client, monkeypatch, caplog):
    exc = _pydantic_error()
    assert MARKER in str(exc)  # pydantic echoes the offending input value: exactly what must not be returned
    caplog.set_level(logging.ERROR, logger="app.main")
    _assert_generic(_call(client, monkeypatch, exc), exc, caplog)


# ----------------------------------------------------------------------------------- 4. status codes are compatible
def test_request_body_validation_keeps_fastapis_answer(client):
    """RequestValidationError is not a ValueError: a malformed request body still gets FastAPI's 422 with the list of
    problems (the frontend reads it as "Some values were not accepted", lib/errors.ts), not the generic answer."""
    r = client.post("/api/auth/login", json={})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert isinstance(detail, list) and detail and GENERIC not in r.text


@pytest.mark.parametrize("status, detail", [(422, "explicit refusal written by a route"), (404, "record not found")])
def test_explicit_http_exceptions_are_unchanged(client, monkeypatch, status, detail):
    r = _call(client, monkeypatch, HTTPException(status, detail))
    assert (r.status_code, r.json()) == (status, {"detail": detail})


def test_the_route_still_answers_when_nothing_is_raised(client):
    r = client.get("/api/dictionary")
    assert r.status_code == 200 and "request_id" not in r.json()
