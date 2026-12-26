"""PIPELINE_MODEL_RELAY_ORIGIN: the one plain-http address a provider client may call."""

from __future__ import annotations

import httpx
import pytest

from app import model_relay, openai_compatible_provider, openai_provider
from app.openai_compatible_provider import OpenAICompatibleProvider
from app.openai_provider import OpenAIBaseUrlError, OpenAIProvider

ORIGIN = "http://model-relay:8080"
KEY = "sk-test-SECRET-7b2d"
MESSAGES = [{"role": "user", "content": "hello"}]
CALL = {"model": "m", "num_ctx": 4096, "temperature": 0.2}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (
        "PIPELINE_MODEL_RELAY_ORIGIN", "PIPELINE_OPENAI_BASE_URL",
        "PIPELINE_OPENAI_COMPATIBLE_PROVIDER", "PIPELINE_OPENAI_COMPATIBLE_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(openai_provider, "resolve_for_injection", lambda ref, **kwargs: KEY)
    monkeypatch.setattr(openai_compatible_provider, "resolve_for_injection", lambda ref, **kwargs: KEY)
    monkeypatch.setattr(openai_compatible_provider.role_registry, "load_registry", lambda: {"providers": {}})


@pytest.fixture
def sent(monkeypatch):
    """Every request that reaches the network boundary, answered with an empty success."""
    requests: list[httpx.Request] = []

    def handle(self, request):
        requests.append(request)
        body = {"status": "completed", "output": [], "choices": [{"message": {"content": "ok"}}], "usage": {}}
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return requests


def _compatible(monkeypatch, base_url):
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", "gw")
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_BASE_URL", base_url)
    return OpenAICompatibleProvider("gw")


@pytest.mark.parametrize("value", [None, ""])
def test_should_have_no_relay_when_unset_or_empty(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", value)

    assert model_relay.relay_origin() is None


@pytest.mark.parametrize(
    "value",
    [
        "https://model-relay:8080", "http://model-relay", "http://model-relay:8080/", "http://model-relay:8080/v1",
        "http://user@model-relay:8080", "http://model-relay:8080?x", "http://model-relay:0", "http://model-relay:65536",
        "http://Model-Relay:8080", " http://model-relay:8080", "http://model-relay:8080\n", "model-relay:8080",
    ],
)
def test_should_refuse_a_malformed_origin_without_echoing_it(monkeypatch, value):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", value)

    with pytest.raises(model_relay.ModelRelayOriginError) as raised:
        model_relay.relay_origin()
    assert value not in str(raised.value)


def test_should_send_openai_calls_to_the_relay(monkeypatch, sent):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)
    monkeypatch.setenv("PIPELINE_OPENAI_BASE_URL", ORIGIN)

    OpenAIProvider().chat(MESSAGES, **CALL)

    assert [str(request.url) for request in sent] == [ORIGIN + "/v1/responses"]


@pytest.mark.parametrize("path", ["", "/api/v1"])
def test_should_send_compatible_calls_to_the_relay(monkeypatch, sent, path):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)

    _compatible(monkeypatch, ORIGIN + path).chat(MESSAGES, **CALL)

    assert [str(request.url) for request in sent] == [ORIGIN + path + "/chat/completions"]


def test_should_report_a_compatible_provider_behind_the_relay_as_reachable(monkeypatch):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)

    assert _compatible(monkeypatch, ORIGIN).reachable("") == (True, "")


NOT_THE_RELAY = [
    "http://other:8080", "http://model-relay:8081", "http://model-relay:80800", "http://model-relay.evil.example:8080",
]


@pytest.mark.parametrize("address", NOT_THE_RELAY)
def test_should_refuse_any_other_http_address_for_openai(monkeypatch, sent, address):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)
    monkeypatch.setenv("PIPELINE_OPENAI_BASE_URL", address)

    with pytest.raises(OpenAIBaseUrlError):
        OpenAIProvider().chat(MESSAGES, **CALL)
    assert sent == []


@pytest.mark.parametrize("address", [*NOT_THE_RELAY, ORIGIN + "/", ORIGIN + "/v1?x=1", ORIGIN + "/a b"])
def test_should_refuse_any_other_http_address_for_a_compatible_provider(monkeypatch, sent, address):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)

    with pytest.raises(ValueError):
        _compatible(monkeypatch, address).chat(MESSAGES, **CALL)
    assert sent == []


def test_should_refuse_the_relay_address_when_the_operator_named_no_relay(monkeypatch, sent):
    monkeypatch.setenv("PIPELINE_OPENAI_BASE_URL", ORIGIN)

    with pytest.raises(OpenAIBaseUrlError):
        OpenAIProvider().chat(MESSAGES, **CALL)
    assert sent == []


def test_should_never_send_an_unrelated_compatible_host_past_the_public_address_check(monkeypatch, sent):
    monkeypatch.setenv("PIPELINE_MODEL_RELAY_ORIGIN", ORIGIN)
    monkeypatch.setattr(openai_compatible_provider, "resolve_public_address", lambda url: None)

    with pytest.raises(openai_compatible_provider.OutboundRefused):
        _compatible(monkeypatch, "https://gw.example/v1").chat(MESSAGES, **CALL)
    assert sent == []
