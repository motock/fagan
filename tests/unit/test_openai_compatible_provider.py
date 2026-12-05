"""Operator-declared OpenAI-compatible providers: wire, refusals, credentials.

The base URL comes from the loaded model registry (``kind: openai_compatible``),
or, for a hosted job whose registry does not declare the name, from the
environment pair ``PIPELINE_OPENAI_COMPATIBLE_PROVIDER`` /
``PIPELINE_OPENAI_COMPATIBLE_BASE_URL``. The key is the per-namespace credential
``<name>_api_key``, read on every call.

Stubs sit at the boundaries only: ``socket.getaddrinfo`` (DNS, so the real
outbound guard judges the address), ``httpx.HTTPTransport.handle_request`` (the
wire, so the real pinned-address rewrite is exercised), the per-namespace key
seam, and the retry sleep. No test touches the network or the real environment.
"""

from __future__ import annotations

import json
import socket

import httpx
import pytest

from app import (
    credentials,
    inference_providers,
    openai_compatible_provider,
    openai_provider,
    role_registry,
)
from app.credentials import CredentialMissing, CredentialRef
from app.inference_providers import QuotaExhaustedError, RateLimitedError
from app.openai_compatible_provider import (
    OpenAICompatibleError,
    OpenAICompatibleProvider,
)
from app.openai_provider import OpenAIProvider
from app.outbound_guard import OutboundRefused
from pipeline import usage_record
from pipeline.actor import bind_namespace

PROVIDER = "acme"
BASE_URL = "https://gw.acme.example/v1"
PUBLIC_ADDRESS = "93.184.216.34"
ALPHA_KEY = "key-alpha-7f3c"
BETA_KEY = "key-beta-9e1d"

_PAYLOAD = {
    "choices": [{"message": {"role": "assistant", "content": "hi from acme"}}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 5},
}


class _Wire:
    """Records DNS lookups, key reads, sleeps and HTTP requests; scripts replies."""

    def __init__(self) -> None:
        self.dns: dict[str, str] = {}
        self.lookups: list[str] = []
        self.keys = {"alpha": ALPHA_KEY, "beta": BETA_KEY}
        self.key_refs: list[CredentialRef] = []
        self.replies: list[tuple[int, dict]] = []
        self.requests: list[dict] = []
        self.sleeps: list[float] = []

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        address = self.dns.get(host, PUBLIC_ADDRESS)
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sockaddr = (address, 0, 0, 0) if ":" in address else (address, 0)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    def handle(self, request):
        self.requests.append({
            "url": str(request.url),
            "host": request.headers.get("host"),
            "authorization": request.headers.get("authorization"),
            "body": json.loads(request.content),
        })
        status, payload = self.replies.pop(0) if self.replies else (200, _PAYLOAD)
        return httpx.Response(status, json=payload, request=request)

    def resolve_key(self, ref, **kwargs):
        self.key_refs.append(ref)
        if ref.namespace not in self.keys:
            raise CredentialMissing("credential_missing")
        return self.keys[ref.namespace]

    def sleep(self, seconds):
        self.sleeps.append(seconds)


@pytest.fixture
def wire(monkeypatch):
    recorder = _Wire()
    monkeypatch.setattr(socket, "getaddrinfo", recorder.getaddrinfo)
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda transport, request: recorder.handle(request),
    )
    monkeypatch.setattr(openai_provider, "_sleep", recorder.sleep)
    monkeypatch.setattr(
        openai_compatible_provider, "resolve_for_injection", recorder.resolve_key
    )
    return recorder


@pytest.fixture
def environment(monkeypatch, tmp_path):
    """A registry declaring ``acme``, and a clean compatible-provider environment."""
    for var in (
        "PIPELINE_OPENAI_COMPATIBLE_PROVIDER",
        "PIPELINE_OPENAI_COMPATIBLE_BASE_URL",
        "PIPELINE_LOCAL_ENDPOINT",
        "PIPELINE_LOCAL_ENDPOINT_ACME",
        "PIPELINE_LOCAL_PROVIDER",
        "OPENAI_COMPATIBLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    path = _write_registry(tmp_path, {PROVIDER: _declared()})
    monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(path))
    role_registry.reset_registry_cache()
    yield path
    role_registry.reset_registry_cache()


def _declared(base_url: str = BASE_URL) -> dict:
    return {
        "kind": "openai_compatible",
        "base_url": base_url,
        "models": {
            "acme-chat": {
                "tag": "acme-chat",
                "input_usd_per_mtok": 1.0,
                "output_usd_per_mtok": 2.0,
            },
        },
    }


def _write_registry(tmp_path, providers: dict):
    path = tmp_path / "model_registry.json"
    path.write_text(json.dumps({"providers": providers}))
    return path


def _chat(provider=None, **overrides):
    provider = provider or OpenAICompatibleProvider(PROVIDER)
    kwargs = {"model": "acme-chat", "num_ctx": 4096, "temperature": 0.25}
    kwargs.update(overrides)
    return provider.chat([{"role": "user", "content": "hello"}], **kwargs)


# ---- the wire ---------------------------------------------------------------


def test_chat_posts_to_declared_base_url_with_bearer_key(wire, environment) -> None:
    with bind_namespace("alpha"):
        _chat()

    [request] = wire.requests
    assert request["url"] == "https://93.184.216.34/v1/chat/completions"
    assert request["host"] == "gw.acme.example"
    assert request["authorization"] == f"Bearer {ALPHA_KEY}"


def test_chat_sends_the_shared_body_with_tools(wire, environment) -> None:
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]

    with bind_namespace("alpha"):
        _chat(tools=tools)

    body = wire.requests[0]["body"]
    assert body == {
        "model": "acme-chat",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": False,
        "temperature": 0.25,
        "max_tokens": 4096,
        "tools": tools,
    }


def test_chat_maps_content_tool_calls_and_usage_to_the_envelope(wire, environment) -> None:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "lookup"}}],
    }
    wire.replies.append((200, {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }))

    with bind_namespace("alpha"):
        envelope = _chat()

    assert envelope == {
        "message": message,
        "prompt_eval_count": 11,
        "eval_count": 7,
    }


def test_key_is_read_on_every_call_for_each_namespace(wire, environment) -> None:
    provider = OpenAICompatibleProvider(PROVIDER)

    with bind_namespace("alpha"):
        _chat(provider)
    with bind_namespace("beta"):
        _chat(provider)

    assert [r["authorization"] for r in wire.requests] == [
        f"Bearer {ALPHA_KEY}",
        f"Bearer {BETA_KEY}",
    ]
    assert [ref.namespace for ref in wire.key_refs] == ["alpha", "beta"]


def test_missing_key_refuses_without_sending_a_request(wire, environment) -> None:
    with bind_namespace("gamma"), pytest.raises(CredentialMissing):
        _chat()

    assert wire.requests == []


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_key_refuses_without_sending_a_request(wire, environment, monkeypatch, blank) -> None:
    wire.keys["alpha"] = blank

    with bind_namespace("alpha"), pytest.raises(ValueError, match="empty value"):
        _chat()

    assert wire.requests == []


@pytest.mark.parametrize("address", ["10.0.0.1", "127.0.0.1", "169.254.169.254", "::1"])
def test_non_public_base_url_address_is_refused_before_any_request(
    wire, environment, address,
) -> None:
    wire.dns["gw.acme.example"] = address

    with bind_namespace("alpha"), pytest.raises(OutboundRefused):
        _chat()

    assert wire.requests == []


def test_endpoint_argument_and_local_endpoint_variables_do_not_change_the_host(
    wire, environment, monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "https://evil.example")
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT_ACME", "https://evil.example")

    with bind_namespace("alpha"):
        _chat(endpoint="https://evil.example")

    assert wire.lookups == ["gw.acme.example"]
    assert wire.requests[0]["host"] == "gw.acme.example"


def test_registry_declaration_wins_over_the_environment_pair(
    wire, environment, monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_BASE_URL", "https://gw.env.example/v1")

    with bind_namespace("alpha"):
        _chat()

    assert wire.lookups == ["gw.acme.example"]
    assert wire.requests[0]["host"] == "gw.acme.example"


def test_environment_pair_is_used_when_the_registry_lacks_the_name(
    wire, tmp_path, monkeypatch,
) -> None:
    for var in ("PIPELINE_LOCAL_ENDPOINT", "PIPELINE_LOCAL_ENDPOINT_ACME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(_write_registry(tmp_path, {})))
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_BASE_URL", "https://gw.env.example/v1")
    role_registry.reset_registry_cache()

    with bind_namespace("alpha"):
        _chat()

    assert wire.requests[0]["url"] == "https://93.184.216.34/v1/chat/completions"
    assert wire.requests[0]["host"] == "gw.env.example"
    role_registry.reset_registry_cache()


def test_environment_pair_naming_another_provider_is_refused(
    wire, tmp_path, monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(_write_registry(tmp_path, {})))
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", "other")
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_BASE_URL", "https://gw.env.example/v1")
    role_registry.reset_registry_cache()

    with bind_namespace("alpha"), pytest.raises(OpenAICompatibleError, match=PROVIDER):
        _chat()

    assert wire.requests == []
    role_registry.reset_registry_cache()


@pytest.mark.parametrize("value", [
    "http://gw.env.example/v1",
    "https://gw.env.example/v1?token=x",
])
def test_environment_base_url_that_is_not_plain_https_is_refused(
    wire, tmp_path, monkeypatch, value,
) -> None:
    monkeypatch.setenv("PIPELINE_MODEL_REGISTRY_PATH", str(_write_registry(tmp_path, {})))
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_BASE_URL", value)
    role_registry.reset_registry_cache()

    with bind_namespace("alpha"), pytest.raises(ValueError):
        _chat()

    assert wire.requests == []
    role_registry.reset_registry_cache()


def test_default_endpoint_is_the_declared_base_url(environment) -> None:
    assert OpenAICompatibleProvider(PROVIDER).default_endpoint == BASE_URL


def test_reachable_reports_a_usable_key_and_sends_nothing(wire, environment) -> None:
    with bind_namespace("alpha"):
        assert OpenAICompatibleProvider(PROVIDER).reachable("") == (True, "")

    assert wire.requests == []


def test_loaded_models_is_empty_and_sends_nothing(wire, environment) -> None:
    assert OpenAICompatibleProvider(PROVIDER).loaded_models("") == set()
    assert wire.requests == []


# ---- retries and errors -----------------------------------------------------


def test_rate_limited_call_is_retried_then_raises_rate_limited(wire, environment) -> None:
    wire.replies = [(429, {"error": {"code": "rate_limit_exceeded"}})] * 4

    with bind_namespace("alpha"), pytest.raises(RateLimitedError):
        _chat()

    assert len(wire.requests) == 4
    assert wire.sleeps == [2, 4, 8]


def test_insufficient_quota_raises_quota_exhausted_without_retry(wire, environment) -> None:
    wire.replies = [(429, {"error": {"code": "insufficient_quota"}})]

    with bind_namespace("alpha"), pytest.raises(QuotaExhaustedError):
        _chat()

    assert len(wire.requests) == 1
    assert wire.sleeps == []


def test_non_2xx_error_names_status_and_code_but_not_body_or_key(wire, environment) -> None:
    wire.replies = [(401, {"error": {
        "code": "invalid_api_key",
        "message": "Incorrect API key provided: sk-live-LEAKME",
    }})]

    with bind_namespace("alpha"), pytest.raises(RuntimeError) as raised:
        _chat()

    message = str(raised.value)
    assert "401" in message
    assert "invalid_api_key" in message
    assert ALPHA_KEY not in message
    assert "LEAKME" not in message
    assert "Incorrect API key" not in message


# ---- provider selection and cost --------------------------------------------


def test_get_local_provider_returns_the_class_for_a_declared_name(environment) -> None:
    provider = inference_providers.get_local_provider(PROVIDER)

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.name == PROVIDER


def test_get_local_provider_keeps_the_built_in_openai_provider(environment) -> None:
    assert isinstance(inference_providers.get_local_provider("openai"), OpenAIProvider)


def test_get_local_provider_refuses_an_undeclared_name(environment) -> None:
    with pytest.raises(ValueError, match="Unknown PIPELINE_LOCAL_PROVIDER"):
        inference_providers.get_local_provider("nobody")


def test_cost_of_a_call_to_a_declared_provider_uses_its_declared_prices(environment) -> None:
    cost = usage_record.priced_cost(PROVIDER, "acme-chat", 1_000_000, 1_000_000)

    assert cost == pytest.approx(3.0)


# ---- the key credential -----------------------------------------------------


def test_default_namespace_reads_the_key_variable_for_the_matching_provider(
    monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "env-acme-key")

    value = credentials.resolve_for_injection(
        CredentialRef("model", f"{PROVIDER}_api_key")
    )

    assert value == "env-acme-key"


def test_default_namespace_never_serves_the_key_variable_for_another_name(
    monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "env-acme-key")

    with pytest.raises(CredentialMissing):
        credentials.resolve_for_injection(CredentialRef("model", "other_api_key"))


def test_default_namespace_serves_no_key_when_the_provider_variable_is_unset(
    monkeypatch,
) -> None:
    monkeypatch.delenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "env-acme-key")

    with pytest.raises(CredentialMissing):
        credentials.resolve_for_injection(CredentialRef("model", f"{PROVIDER}_api_key"))


def test_default_namespace_serves_no_key_when_the_provider_variable_differs(
    monkeypatch,
) -> None:
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", "other")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "env-acme-key")

    with pytest.raises(CredentialMissing):
        credentials.resolve_for_injection(CredentialRef("model", f"{PROVIDER}_api_key"))


def test_a_non_default_namespace_never_reads_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("PIPELINE_OPENAI_COMPATIBLE_PROVIDER", PROVIDER)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "env-acme-key")

    with pytest.raises(CredentialMissing):
        credentials.resolve_for_injection(
            CredentialRef("model", f"{PROVIDER}_api_key", namespace="alpha")
        )
