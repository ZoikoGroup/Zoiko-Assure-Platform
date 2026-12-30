"""Response compression (T4.9, app/compression.py): gzip for JSON responses of 1 KiB or more, to requests that accept
it, at level 6; nothing else changes.

Pinned here:
  * The rules, on a minimal application with the middleware: JSON and problem+json bodies of 1 KiB or more are
    compressed (decoded, the body is byte for byte what an identity request gets; Content-Length is the compressed
    length; every other header is kept; Vary gains Accept-Encoding next to an existing value). Never compressed: a body
    under 1 KiB, another content type (text, a zip), a body that already has a Content-Encoding, a streamed body, a 206
    with a Content-Range, a 204, a response with an ETag, one marked Cache-Control: no-store, anything under /api/auth/,
    and HEAD requests. Bodies of 64 KiB or more are compressed in a worker thread and decode the same.
  * Accept-Encoding is read as RFC 9110 reads it: gzip, x-gzip or * with a q-value above 0; gzip;q=0 refuses gzip even
    with *; a malformed q-value refuses; codings are case-insensitive.
  * The application: the middleware sits inside CORS; large JSON answers (the OpenAPI document, the obligations and
    evidence lists) are compressed and decode to the identity bytes; the credential routes under /api/auth/ (sign-in,
    the demo accounts list), small answers and evidence downloads are not compressed.
"""
from __future__ import annotations

import gzip
import json

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from key_evidence_support import today_is
from conftest import H

ROWS = [{"id": f"row-{i:04d}", "title": f"Probe record {i}", "state": "OPERATING" if i % 3 else "FAILING"}
        for i in range(60)]  # about 4 KB of JSON
HUGE = [{"id": f"row-{i:05d}", "payload": "x" * 40, "n": i} for i in range(2000)]  # about 130 KB
GZIP, IDENTITY = {"Accept-Encoding": "gzip"}, {"Accept-Encoding": "identity"}


def _json(rows=ROWS, **kw):
    async def route(request):  # noqa: ARG001
        return JSONResponse(rows, **kw)
    return route


async def _streamed(request):  # noqa: ARG001
    async def chunks():
        yield b'{"rows": ['
        for i, r in enumerate(ROWS):
            yield (b"," if i else b"") + json.dumps(r).encode()
        yield b"]}"
    return StreamingResponse(chunks(), media_type="application/json")


async def _encoded(request):  # noqa: ARG001
    return Response(gzip.compress(json.dumps(ROWS).encode()), media_type="application/json",
                    headers={"Content-Encoding": "gzip"})


async def _no_content(request):  # noqa: ARG001
    return Response(status_code=204)


def _probe_app() -> Starlette:
    from app.compression import GZipJSONMiddleware
    routes = [
        Route("/big", _json(headers={"X-Probe": "kept"})),
        Route("/small", _json([{"ok": True}])),
        Route("/problem", _json(status_code=409, media_type="application/problem+json")),
        Route("/invalid", _json(status_code=422)),
        Route("/huge", _json(HUGE)),
        Route("/vary", _json(headers={"Vary": "Origin"})),
        Route("/no-store", _json(headers={"Cache-Control": "no-store"})),
        Route("/no-store-private", _json(headers={"Cache-Control": "private, no-store"})),
        Route("/etag", _json(headers={"ETag": '"v1"'})),
        Route("/range", _json(status_code=206, headers={"Content-Range": "bytes 0-99/400"})),
        Route("/text", lambda request: PlainTextResponse("probe line\n" * 400)),
        Route("/zip", lambda request: Response(b"PK" + b"\0" * 4000, media_type="application/zip")),
        Route("/encoded", _encoded),
        Route("/streamed", _streamed),
        Route("/empty", _no_content),
        Route("/api/auth/session", _json()),
        Route("/api/auth/login", _json(), methods=["POST"]),
    ]
    app = Starlette(routes=routes)
    app.add_middleware(GZipJSONMiddleware)
    return app


@pytest.fixture(scope="module")
def probe():
    with TestClient(_probe_app()) as c:
        yield c


def _raw(client, method: str, path: str, headers: dict) -> tuple:
    """The status, headers and undecoded body bytes of a request."""
    with client.stream(method, path, headers=headers) as r:
        return r.status_code, r.headers, b"".join(r.iter_raw())


# --------------------------------------------------------------------------------------------------------- the rules
@pytest.mark.parametrize("path", ["/big", "/problem", "/invalid", "/huge", "/vary"])
def test_a_json_body_of_one_kib_or_more_is_compressed_and_decodes_to_the_same_bytes(probe, path):
    status, headers, raw = _raw(probe, "GET", path, GZIP)
    plain_status, plain, body = _raw(probe, "GET", path, IDENTITY)
    assert status == plain_status and len(body) >= 1024
    assert headers["content-encoding"] == "gzip" and int(headers["content-length"]) == len(raw) < len(body)
    assert gzip.decompress(raw) == body
    assert headers["content-type"] == plain["content-type"]
    assert {k for k in headers} - {"content-encoding"} == {k for k in plain}, "only Content-Encoding is added"
    assert "accept-encoding" in headers["vary"].lower() and headers["vary"] == plain["vary"]
    assert "content-encoding" not in plain and int(plain["content-length"]) == len(body)
    if path == "/big":
        assert headers["x-probe"] == plain["x-probe"] == "kept"
    if path == "/vary":
        assert [v.strip() for v in headers["vary"].split(",")] == ["Origin", "Accept-Encoding"]


@pytest.mark.parametrize("method,path", [
    ("GET", "/small"), ("GET", "/text"), ("GET", "/zip"), ("GET", "/encoded"), ("GET", "/streamed"), ("GET", "/range"),
    ("GET", "/empty"), ("GET", "/etag"), ("GET", "/no-store"), ("GET", "/no-store-private"), ("GET", "/api/auth/session"),
    ("POST", "/api/auth/login"), ("HEAD", "/big")])
def test_everything_else_passes_through_unchanged(probe, method, path):
    status, headers, raw = _raw(probe, method, path, GZIP)
    plain_status, plain, body = _raw(probe, method, path, IDENTITY)
    assert (status, raw) == (plain_status, body)
    assert dict(headers) == dict(plain), "no header is added, changed or removed"
    if path == "/encoded":  # the application's own encoding is left as it is
        assert headers["content-encoding"] == "gzip" and json.loads(gzip.decompress(raw)) == ROWS
    else:
        assert "content-encoding" not in headers and "accept-encoding" not in headers.get("vary", "").lower()


def test_a_streamed_body_arrives_in_its_chunks_uncompressed(probe):
    with probe.stream("GET", "/streamed", headers=GZIP) as r:
        chunks = list(r.iter_raw())
        assert "content-encoding" not in r.headers
    assert json.loads(b"".join(chunks)) == {"rows": ROWS}


@pytest.mark.parametrize("header,accepted", [
    ("gzip", True), ("GZIP", True), ("x-gzip", True), ("gzip, deflate, br", True), ("br;q=1.0, gzip;q=0.5", True),
    ("*", True), ("*;q=0.1", True), ("identity", False), ("br", False), ("", False), ("gzip;q=0", False),
    ("gzip;q=0.0, *", False), ("*, gzip;q=0", False), ("*;q=0", False), ("gzip;q=abc", False), ("deflate, *;q=0", False)])
def test_accept_encoding_is_read_with_its_q_values(probe, header, accepted):
    from app.compression import accepts_gzip
    assert accepts_gzip(header) is accepted
    _status, headers, raw = _raw(probe, "GET", "/big", {"Accept-Encoding": header})
    assert (headers.get("content-encoding") == "gzip") is accepted
    assert (gzip.decompress(raw) if accepted else raw) == _raw(probe, "GET", "/big", IDENTITY)[2]


def test_the_threshold_is_one_kib():
    from starlette.datastructures import Headers
    from app.compression import LEVEL, MINIMUM_SIZE, compressible
    json_headers = Headers({"content-type": "application/json"})
    assert (MINIMUM_SIZE, LEVEL) == (1024, 6)
    assert compressible(200, json_headers, 1024) and not compressible(200, json_headers, 1023)
    assert compressible(200, Headers({"content-type": "application/json; charset=utf-8"}), 4096)
    assert not compressible(101, json_headers, 4096) and not compressible(304, json_headers, 4096)


# ------------------------------------------------------------------------------------------------------ the application
def test_the_middleware_sits_inside_cors(client):
    from app.compression import GZipJSONMiddleware
    names = [m.cls for m in client.app.user_middleware]
    assert names.index(GZipJSONMiddleware) == 1 and names[0].__name__ == "ExactOriginCORS"


@pytest.mark.parametrize("path", ["/openapi.json", "/api/obligations", "/api/evidence"])
def test_large_json_answers_are_compressed_and_decode_to_the_identity_bytes(client, path, monkeypatch):
    today_is(monkeypatch, 2026, 3, 20)  # /obligations states the instant of the read: both reads are at the same one
    status, headers, raw = _raw(client, "GET", path, {**H("actor-cco"), **GZIP})
    plain_status, plain, body = _raw(client, "GET", path, {**H("actor-cco"), **IDENTITY})
    assert status == plain_status == 200 and len(body) >= 1024
    assert headers["content-encoding"] == "gzip" and int(headers["content-length"]) == len(raw)
    assert gzip.decompress(raw) == body
    assert headers["content-type"] == plain["content-type"] == "application/json"
    assert {v.strip() for v in headers["vary"].split(",")} >= {"Accept-Encoding", "Origin"}


def test_credential_routes_small_answers_and_downloads_are_not_compressed(client):
    from app.db import AdminSession
    from app.models import EvidenceArtifact
    from sqlalchemy import select
    _s, accounts, body = _raw(client, "GET", "/api/auth/demo-accounts", GZIP)
    assert len(body) >= 1024 and "content-encoding" not in accounts  # under /api/auth/: never compressed
    with client.stream("POST", "/api/auth/login", headers=GZIP, json={"email": "nobody@example.invalid",
                                                                        "password": "not-a-password"}) as r:
        assert "content-encoding" not in r.headers
    _s, small, _b = _raw(client, "GET", "/api/watermark", {**H("actor-cco"), **GZIP})
    assert "content-encoding" not in small and "accept-encoding" not in small.get("vary", "").lower()
    with AdminSession() as db:
        art = db.execute(select(EvidenceArtifact).where(EvidenceArtifact.tenant_id == "tenant-zoiko-group")
                         .order_by(EvidenceArtifact.record_seq)).scalars().first()
    status, download, data = _raw(client, "GET", f"/api/evidence/{art.evidence_id}/download", {**H("actor-cco"), **GZIP})
    assert status == 200 and "content-encoding" not in download
    assert data == _raw(client, "GET", f"/api/evidence/{art.evidence_id}/download", {**H("actor-cco"), **IDENTITY})[2]
