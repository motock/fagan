"""Operator-declared OpenAI-compatible providers: one chat endpoint per declaration.

An operator declares a provider in model_registry.json under
``providers.<name>`` with ``"kind": "openai_compatible"`` and a ``base_url``
(``https://host/path``, path included, e.g. ``/api/v1``). Its models are
served over ``<base_url>/chat/completions`` with the wire format shared with
:mod:`app.gateway_provider` and LM Studio.

Three things are decided by the operator alone, never by a team, a plan or a
request:

* **The host.** The base URL comes from the loaded registry. Only when the
  loaded registry does not declare the name may a hosted job take it from the
  environment pair ``PIPELINE_OPENAI_COMPATIBLE_PROVIDER`` /
  ``PIPELINE_OPENAI_COMPATIBLE_BASE_URL``, with the same syntax rule as the
  registry. The pair never overrides a declaration. The ``endpoint`` argument
  and ``PIPELINE_LOCAL_ENDPOINT*`` are ignored, as in
  :class:`app.openai_provider.OpenAIProvider`.
* **The key.** ``CredentialRef("model", "<name>_api_key", namespace=...)``,
  resolved through :func:`app.credentials.resolve_for_injection` inside every
  call. Nothing is cached, so one provider object reused across namespaces
  sends each tenant's key only to that tenant's call.
* **The address.** Every call requires ``https`` and a name that resolves to a
  public address (:mod:`app.outbound_guard`), and sends through a client
  pinned to the address that was validated, so no socket carries the key to a
  private or metadata address.

The 429 handling is :func:`app.openai_provider._post_with_rate_limit_retries`,
shared with the built-in OpenAI provider. Error messages carry the provider
name, the HTTP status and the error code only: never the key, the URL or the
response body.
"""
from __future__ import annotations

import os

import httpx

from app import model_relay, role_registry
from app.credentials import CredentialMissing, CredentialRef, resolve_for_injection
from app.inference_providers import (
    openai_chat_body,
    openai_response_envelope,
    resolve_role_call_timeout,
)
from app.openai_provider import _error_code, _post_with_rate_limit_retries
from app.outbound_guard import (
    OutboundRefused,
    pinned_client,
    require_https_url,
    resolve_public_address,
)
from pipeline.actor import current_namespace

#: The operator's environment pair, for a hosted job whose registry lacks the name.
PROVIDER_ENV = "PIPELINE_OPENAI_COMPATIBLE_PROVIDER"
BASE_URL_ENV = "PIPELINE_OPENAI_COMPATIBLE_BASE_URL"

#: Appended to the base URL, which already carries any ``/v1``-style prefix.
CHAT_PATH = "/chat/completions"

_KEY_SUFFIX = "_api_key"


class OpenAICompatibleError(ValueError):
    """A compatible provider cannot be called: no base URL is configured for it.

    The message names the provider and the two places it can be declared, and
    never a URL or a key.
    """


def _base_url(name: str) -> str:
    """The base URL for ``name``: the registry's declaration, else the env pair.

    Read on every call, so a registry rewrite or an environment change is seen
    immediately. Raises :class:`OpenAICompatibleError` when neither source names
    ``name``, and :class:`app.role_registry.RoleRegistryError` (a ValueError)
    when the environment base URL breaks the syntax rule.
    """
    declared = role_registry.openai_compatible_providers(role_registry.load_registry())
    if name in declared:
        return declared[name]["base_url"]
    if os.environ.get(PROVIDER_ENV, "").strip() == name:
        base_url = os.environ.get(BASE_URL_ENV, "")
        relay_path = model_relay.relay_path(base_url)
        if relay_path is not None and role_registry._OPENAI_COMPATIBLE_PATH.fullmatch(relay_path):
            return base_url
        # Same syntax rule as the registry. Its refusal names the key, never the value.
        role_registry._check_base_url("PIPELINE_OPENAI_COMPATIBLE", base_url)
        return base_url
    raise OpenAICompatibleError(
        f"openai_compatible provider {name!r} has no base URL: declare it under "
        f"providers.{name} in the model registry, or, for a hosted job, set "
        f"{PROVIDER_ENV} and {BASE_URL_ENV}"
    )


def _key(name: str) -> str:
    """The API key for ``name`` in the bound namespace, or a refusal. Never cached."""
    ref = CredentialRef("model", f"{name}{_KEY_SUFFIX}", namespace=current_namespace())
    api_key = (resolve_for_injection(ref) or "").strip()
    if not api_key:
        raise ValueError(
            f"the {name} API key credential resolved to an empty value; "
            "refusing to call the provider unauthenticated"
        )
    return api_key


def _client(base_url: str, timeout: float) -> httpx.Client:
    """A client for ``base_url``: the operator's relay directly, any other host pinned."""
    if model_relay.relay_path(base_url) is not None:
        return httpx.Client(
            timeout=httpx.Timeout(timeout), follow_redirects=False, trust_env=False
        )
    return pinned_client(base_url, _public_address(base_url), timeout)


def _public_address(base_url: str) -> str:
    """The validated public address to pin, or :class:`OutboundRefused`."""
    require_https_url(base_url)
    address = resolve_public_address(base_url)
    if not address:
        raise OutboundRefused(
            "endpoint does not resolve to a public address; "
            "refusing to send a key there"
        )
    return address


class OpenAICompatibleProvider:
    """An operator-declared OpenAI-compatible chat provider (see the module docstring)."""

    def __init__(self, name: str) -> None:
        self.name = name

    @property
    def default_endpoint(self) -> str:
        """The declared base URL, or "" when none is configured.

        ``OllamaDriver`` reads it when it is constructed; it never sends to it
        through this attribute. ``""`` rather than an error keeps construction
        working for a name whose base URL is missing - :meth:`chat` refuses then.
        """
        try:
            return _base_url(self.name)
        except ValueError:
            return ""

    def chat(
        self, messages: list, *, model: str, num_ctx: int, temperature: float,
        tools: list | None = None, endpoint: str | None = None,
        timeout: float | None = None, think: bool | str | None = None,
    ) -> dict:
        """POST one non-streaming completion; return Ollama's envelope shape.

        ``endpoint`` and ``think`` are accepted for signature parity and
        ignored: the host comes only from the operator's declaration, and the
        OpenAI-compatible protocol has no think field.

        Base URL, key and address are all checked before the request is built,
        and nothing is sent unless all three pass.
        """
        base_url = _base_url(self.name)
        api_key = _key(self.name)

        body = openai_chat_body(
            messages, model=model, num_ctx=num_ctx, temperature=temperature,
            tools=tools,
        )
        # None is coerced to the resolved role-call timeout - never an unbounded
        # read on the wire (2026-09-02 freeze).
        wire_timeout = timeout if timeout is not None else resolve_role_call_timeout()
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        with _client(base_url, wire_timeout) as client:
            resp = _post_with_rate_limit_retries(
                base_url + CHAT_PATH, body, headers, wire_timeout, model,
                post=client.post,
            )
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(
                f"{self.name} (openai_compatible) returned HTTP {resp.status_code} "
                f"(model={model}, error={_error_code(resp)})"
            )
        return openai_response_envelope(resp.json())

    def loaded_models(self, endpoint: str) -> set[str]:
        """Nothing to report: no probing, and the catalogue is the registry's."""
        return set()

    def reachable(self, endpoint: str) -> tuple[bool, str]:
        """Whether this namespace can call the provider; never raises, sends nothing.

        Backs ``OllamaDriver.resource_status()``. A missing base URL, key, or
        address is reported as unreachable with the reason.
        """
        try:
            base_url = _base_url(self.name)
            _key(self.name)
            if model_relay.relay_path(base_url) is None:
                _public_address(base_url)
        except (CredentialMissing, ValueError, OutboundRefused) as e:
            return False, f"{self.name} endpoint not usable: {e}"
        return True, ""
