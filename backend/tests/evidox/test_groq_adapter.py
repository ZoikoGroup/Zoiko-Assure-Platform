"""Groq adapter: local/mock mode only, key never leaks, output still goes through the verifier. No network (injected opener)."""
import io
import json
import urllib.error

import pytest

from app.evidox import model_adapter as ma
from app.evidox.config import Settings

SPAN = ma.SpanCtx("ZA-PUB-001:r1:1", "Each decision keeps a review trail for later audit.")


class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _opener(content=None, exc=None, seen=None):
    def op(req, timeout):
        if seen is not None: seen.append((req, timeout))
        if exc: raise exc
        return _Resp(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
    return op


def test_returns_structured_claims_and_sends_key_only_as_header():
    seen = []
    m = ma.GroqModel("k-secret", opener=_opener('{"claims":[{"text":"Each decision keeps a review trail.","span_id":"ZA-PUB-001:r1:1"}]}', seen=seen))
    assert m.generate("q", [SPAN]) == [{"text": "Each decision keeps a review trail.", "span_id": "ZA-PUB-001:r1:1"}]
    req = seen[0][0]
    assert req.get_header("Authorization") == "Bearer k-secret" and b"k-secret" not in req.data


@pytest.mark.parametrize("content", ["not json", '{"claims":"x"}', '{"nope":1}'])
def test_unusable_output_is_a_provider_error(content):
    with pytest.raises(ma.ProviderError):
        ma.GroqModel("k", opener=_opener(content)).generate("q", [SPAN])


def test_http_error_never_leaks_body_or_key():
    err = urllib.error.HTTPError("u", 401, "bad", {}, io.BytesIO(b"key k-secret invalid"))
    with pytest.raises(ma.ProviderError) as e:
        ma.GroqModel("k-secret", opener=_opener(exc=err)).generate("q", [SPAN])
    assert "k-secret" not in str(e.value)


def test_timeout_maps_to_provider_timeout():
    with pytest.raises(ma.ProviderTimeout):
        ma.GroqModel("k", opener=_opener(exc=TimeoutError())).generate("q", [SPAN])


def test_missing_key_is_not_configured():
    with pytest.raises(ma.ProviderNotConfigured):
        ma.GroqModel("")


def test_gateway_builds_groq_only_in_mock_mode(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    assert isinstance(ma.Gateway(Settings(mode="mock", provider_id="groq")).model, ma.GroqModel)
    assert ma.Gateway(Settings(mode="integrated", provider_id="groq")).model is None        # D-04 open: no real provider outside mock
    monkeypatch.delenv("GROQ_API_KEY")
    assert not ma.Gateway(Settings(mode="mock", provider_id="groq")).configured
