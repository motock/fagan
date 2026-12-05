"""The credential provider seam: one place to obtain operator credentials.

Core **reads** credentials; it never stores or writes them. A provider is
selected ONLY by the operator-controlled environment variable
``PIPELINE_CREDENTIALS_PLUGIN=module:attr`` through :mod:`app.plugin_loader`, so
an operator-supplied module (for example an enterprise distribution reading
tenant-scoped values from a secret store) can supply credentials without a core
change per backend. Unset, :class:`EnvFileProvider` preserves the open-source
behaviour exactly. A bad plugin raises and never falls back to ambient
environment values: the plural ``PIPELINE_CREDENTIALS_PLUGINS`` is refused
outright, because the seam has exactly one provider and silently ignoring a
configured list would be a fallback.

:class:`EnvFileProvider` only reads *declared* ``purpose="env"`` credential
names (:data:`_ENV_CREDENTIAL_NAMES`), so the default provider is not a generic
orchestrator environment-read primitive: adding a credential class is an
explicit edit to this file, never a caller-chosen variable name.

The dispatch rule: a dispatched agent child is prompt-injectable, so it must
never receive a raw operator credential except through ONE named injection
function per credential class, and the raw string is obtained with
:meth:`SecretValue.reveal` only inside that function. Everything else treats a
:class:`SecretValue` as opaque and unprintable.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from dataclasses import dataclass
from typing import Protocol

from app.plugin_loader import (
    PluginError,
    load_plugin,
    plugin_env_name,
    plugin_spec,
    require_methods,
)
from pipeline.namespace_names import is_segmented_namespace
from pipeline.secret_refs import SecretRefError, parse_body, read_secret

_LOGGER = logging.getLogger("app.credentials")

# A purpose, a namespace and a scope key are lowercase dotted identifiers.
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}\Z")
# An ``env`` credential names an environment variable.
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}\Z")

_MAX_SCOPE_VALUE = 256

_LEGACY_ENV = {
    ("model", "anthropic_api_key"): "PIPELINE_ANTHROPIC_API_KEY",
    ("model", "claude_oauth_token"): "CLAUDE_CODE_OAUTH_TOKEN",
    ("model", "ollama_api_key"): "OLLAMA_API_KEY",
    ("model", "openai_api_key"): "OPENAI_API_KEY",
}

# The one literal that names the default namespace here. It equals the store
# layer's default-namespace constant; importing that would pull the store into
# this seam, so a test pins the equality instead.
_ENV_NAMESPACE = "default"

# The only ``purpose="env"`` credential names the default provider will read.
# This is an allowlist, not a naming convention: without it ``purpose="env"``
# would let any caller (or plan/story content reflected into a ref) read an
# arbitrary orchestrator variable such as ``GITHUB_TOKEN`` or
# ``PIPELINE_PLUGIN_MODULES`` through the credential seam. Declaring a new
# credential class is therefore a reviewed edit to this file.
_ENV_CREDENTIAL_NAMES = frozenset(
    {
        "PIPELINE_ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY",
    }
)

# The operator's one OpenAI-compatible provider (see
# app.openai_compatible_provider). Its key, "<name>_api_key", is served from
# OPENAI_COMPATIBLE_API_KEY only when this variable names that same provider.
# Duplicated as literals here: that module imports this one.
_OPENAI_COMPATIBLE_PROVIDER_ENV = "PIPELINE_OPENAI_COMPATIBLE_PROVIDER"
_OPENAI_COMPATIBLE_KEY_ENV = "OPENAI_COMPATIBLE_API_KEY"
_KEY_SUFFIX = "_api_key"

_REDACTED = "<redacted>"

# Provider instances keyed by the plugin spec that built them, so a seam is
# imported once per spec and one spec cannot masquerade as another.
_PLUGIN_PROVIDERS: dict[str, CredentialProvider] = {}


class CredentialError(RuntimeError):
    """A credential cannot be resolved.

    Messages never contain a credential value: they name the reference, the
    provider or the failure class, never the secret.
    """


class CredentialMissing(CredentialError):
    """No credential is configured for a non-default namespace.

    This is the explicit refusal for a namespace the process environment does
    not serve. Its message is always the stable literal ``credential_missing``.
    """


def is_default_namespace(namespace: str) -> bool:
    """True when ``namespace`` is the default one, the only one that reads env.

    The single default-namespace comparison in the seam: every namespace guard
    below goes through it.
    """
    return namespace == _ENV_NAMESPACE


class SecretValue:
    """An operator credential value that refuses to print or serialise itself.

    The raw string is only reachable through :meth:`reveal`, which the
    credential seam calls in one named injection function per credential class.
    """

    __slots__ = ("_v",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("a credential value must be a non-empty string")
        self._v = value

    def reveal(self) -> str:
        """Return the raw credential value — for injection, never for logging."""
        return self._v

    def __repr__(self) -> str:
        return _REDACTED

    def __str__(self) -> str:
        return _REDACTED

    def __format__(self, spec: str) -> str:
        # The format spec is deliberately ignored: padding a redaction is noise.
        return _REDACTED

    def __bool__(self) -> bool:
        return True

    def __reduce__(self):
        raise TypeError("SecretValue cannot be serialised or copied")

    def __reduce_ex__(self, protocol):
        raise TypeError("SecretValue cannot be serialised or copied")

    def __copy__(self):
        raise TypeError("SecretValue cannot be serialised or copied")

    def __deepcopy__(self, memo):
        raise TypeError("SecretValue cannot be serialised or copied")


def _invalid(field: str) -> CredentialError:
    """Build a validation error that names only ``field``, never its value."""
    return CredentialError(f"invalid credential reference: {field}")


def _is_namespace(value: object) -> bool:
    """True for a single identifier or a two-segment key, kept as an opaque string."""
    if isinstance(value, str) and _IDENTIFIER_RE.match(value) is not None:
        return True
    return is_segmented_namespace(value)


def _check_pattern(field: str, value: object, pattern: re.Pattern[str]) -> str:
    """Return ``value`` if it is a string matching ``pattern``, else raise."""
    if not isinstance(value, str) or pattern.match(value) is None:
        raise _invalid(field)
    return value


@dataclass(frozen=True)
class CredentialRef:
    """What a caller wants: a purpose, a name, and optionally a tenant scope."""

    purpose: str
    name: str
    namespace: str = "default"
    scope: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _check_pattern("purpose", self.purpose, _IDENTIFIER_RE)
        if not _is_namespace(self.namespace):
            raise _invalid("namespace")
        if self.purpose == "secret":
            # A secret name is ``provider/name``; the grammar lives with the
            # resolver so the two cannot drift.
            try:
                parse_body(self.name)
            except SecretRefError:
                raise _invalid("name") from None
        else:
            name_pattern = _ENV_NAME_RE if self.purpose == "env" else _IDENTIFIER_RE
            _check_pattern("name", self.name, name_pattern)
        if isinstance(self.scope, (str, bytes)) or not isinstance(
            self.scope, (tuple, list)
        ):
            raise _invalid("scope")
        for entry in self.scope:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise _invalid("scope key")
            _check_pattern("scope key", entry[0], _IDENTIFIER_RE)
        for entry in self.scope:
            value = entry[1]
            if (
                not isinstance(value, str)
                or len(value) > _MAX_SCOPE_VALUE
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
            ):
                raise _invalid("scope value")


@dataclass(frozen=True)
class Credential:
    """A credential value plus the provider's optional expiry (epoch seconds)."""

    value: SecretValue
    expires_at: float | None = None

    def __post_init__(self) -> None:
        # A plugin is arbitrary code: a plain string here would walk straight
        # past every redaction in SecretValue, so the value is checked at the
        # boundary too (``resolve`` re-checks the result defensively).
        if not isinstance(self.value, SecretValue):
            raise CredentialError("invalid credential: value")
        if self.expires_at is not None and (
            isinstance(self.expires_at, bool)
            or not isinstance(self.expires_at, (int, float))
            or not math.isfinite(self.expires_at)
        ):
            # Messages name the field only; a value could be a secret.
            raise CredentialError("invalid credential: expires_at")


class CredentialProvider(Protocol):
    """The seam an operator plugin implements."""

    def get(self, ref: CredentialRef) -> Credential | None:
        """Return the credential for ``ref``, or None when it is not configured."""
        ...


def _openai_compatible_key_variable(purpose: str, name: str, env) -> str | None:
    """The variable holding ``<provider>_api_key``, when it is the operator's compatible provider.

    Only a model-purpose ``<provider>_api_key`` whose provider equals
    PIPELINE_OPENAI_COMPATIBLE_PROVIDER maps to OPENAI_COMPATIBLE_API_KEY. Any
    other name, or an unset or different provider variable, maps to nothing.
    """
    if purpose != "model" or not name.endswith(_KEY_SUFFIX):
        return None
    provider = name[: -len(_KEY_SUFFIX)]
    if not provider:
        return None
    if str(env.get(_OPENAI_COMPATIBLE_PROVIDER_ENV, "")).strip() != provider:
        return None
    return _OPENAI_COMPATIBLE_KEY_ENV


class EnvFileProvider:
    """The open-source default: read a variable from the environment.

    It deliberately ignores ``namespace`` and ``scope``: the default deployment
    is single-tenant, so there is nothing to select between.
    """

    def __init__(self, environ=None) -> None:
        # Stored as given (never copied) so the process environment is read at
        # call time; an explicit ``{}`` means "no variables", not "ambient".
        self._environ = environ

    def get(self, ref: CredentialRef) -> Credential | None:
        env = os.environ if self._environ is None else self._environ
        # ``ref.namespace`` and ``ref.scope`` are deliberately ignored: the
        # open-source deployment is single-tenant, so there is nothing to
        # select between. An enterprise provider overrides this seam.
        if ref.purpose == "env":
            # Only declared credential names may be read. This is the control
            # that stops the seam becoming a generic environment-read
            # primitive; an undeclared name is simply "not configured".
            if ref.name not in _ENV_CREDENTIAL_NAMES:
                return None
            variable: str | None = ref.name
        else:
            variable = _LEGACY_ENV.get((ref.purpose, ref.name))
            if variable is None:
                variable = _openai_compatible_key_variable(ref.purpose, ref.name, env)
        if variable is None:
            return None
        raw = str(env.get(variable, "")).strip()
        if not raw:
            return None
        return Credential(SecretValue(raw))


def _credentials_plugin_spec(environ=None) -> str | None:
    """Return the singular credentials plugin spec, refusing the plural var.

    The seam has exactly one provider, so ``PIPELINE_CREDENTIALS_PLUGINS`` is a
    configuration error rather than something to ignore: silently ignoring it
    would fall back to :class:`EnvFileProvider` and ambient environment values,
    which contradicts the loader's documented fail-closed rule.
    """
    env = os.environ if environ is None else environ
    singular = plugin_env_name("credentials")
    plural = singular + "S"
    if str(env.get(plural, "")).strip():
        if str(env.get(singular, "")).strip():
            raise PluginError(f"set only one of {singular} and {plural}")
        raise PluginError(
            f"{plural} is not supported for the credentials seam; "
            f"set {singular} instead"
        )
    return plugin_spec("credentials", env)


def credential_provider(environ=None) -> CredentialProvider:
    """Return the configured provider: the operator plugin, else the default.

    The plugin must come from ``PIPELINE_CREDENTIALS_PLUGIN``; a bad spec raises
    :class:`~app.plugin_loader.PluginError` rather than falling back to the
    environment provider. A provider is cached per spec only after it has been
    validated.
    """
    spec = _credentials_plugin_spec(environ)
    if spec is None:
        return EnvFileProvider(environ)
    if spec in _PLUGIN_PROVIDERS:
        # Keyed by spec only: a spec fully determines the module and factory,
        # so a second ``environ`` selecting the same spec selects the same
        # provider (and must not construct a second one).
        return _PLUGIN_PROVIDERS[spec]
    # ``load_plugin``'s ``required_methods`` validates the *factory*; the seam's
    # protocol is on the provider the factory returns, so it is checked here.
    factory = load_plugin("credentials", environ)
    if factory is None:
        # Fail closed: the spec was set, so a missing factory means the
        # environment changed under us and no provider may be assumed.
        raise PluginError("credentials plugin spec is set but no factory loaded")
    provider = factory()
    require_methods(provider, ("get",), "credentials")
    _PLUGIN_PROVIDERS[spec] = provider
    return provider


def _log_outcome(ref: CredentialRef, outcome: str, level: int, **extra) -> None:
    """Log exactly one structured record for a resolve, never a value."""
    _LOGGER.log(
        level,
        "credential lookup",
        extra={
            "credential_purpose": ref.purpose,
            "credential_name": ref.name,
            "credential_namespace": ref.namespace,
            "credential_outcome": outcome,
            **extra,
        },
    )


def _resolve_secret(ref: CredentialRef, *, environ=None) -> SecretValue | None:
    """Resolve a ``secret://`` reference; logs outcome only, never the name."""
    try:
        raw = read_secret(parse_body(ref.name), environ=environ)
    except SecretRefError as exc:
        _LOGGER.warning(
            "credential lookup",
            extra={"credential_purpose": ref.purpose, "credential_outcome": "error"},
        )
        raise CredentialError(str(exc)) from None
    if raw is None:
        _LOGGER.info(
            "credential lookup",
            extra={"credential_purpose": ref.purpose, "credential_outcome": "unset"},
        )
        return None
    _LOGGER.info(
        "credential lookup",
        extra={"credential_purpose": ref.purpose, "credential_outcome": "ok"},
    )
    return SecretValue(raw)


def resolve(
    ref: CredentialRef,
    *,
    environ=None,
    now: float | None = None,
) -> SecretValue | None:
    """Resolve ``ref`` to a :class:`SecretValue`, or None when it is unset.

    Every return or failure logs exactly one record carrying the
    ``credential_*`` fields. Provider failures and expired values raise
    :class:`CredentialError`; None means "not configured", which is different
    from an error.

    A ``purpose="secret"`` reference (``name`` is ``provider/name``) bypasses
    the operator credential provider and is read by :mod:`pipeline.secret_refs`.
    Its log records carry no name, because a secret name is an identifier.
    """
    if ref.purpose == "secret":
        return _resolve_secret(ref, environ=environ)
    namespaced = not is_default_namespace(ref.namespace)
    if namespaced and _credentials_plugin_spec(environ) is None:
        # Without a plugin the only provider is the process environment, which
        # serves the default namespace alone. Refuse before it is read.
        _log_outcome(ref, "missing", logging.INFO)
        raise CredentialMissing("credential_missing")
    provider = credential_provider(environ)
    try:
        result = provider.get(ref)
    except CredentialError:
        _log_outcome(ref, "error", logging.WARNING)
        raise
    except Exception as exc:  # noqa: BLE001 - a provider is arbitrary code
        _LOGGER.warning(
            "credential provider failed",
            extra={
                "credential_purpose": ref.purpose,
                "credential_name": ref.name,
                "credential_namespace": ref.namespace,
                "credential_outcome": "error",
                "error_type": type(exc).__name__,
            },
        )
        raise CredentialError("credential provider failed") from None
    if result is None:
        if namespaced:
            _log_outcome(ref, "missing", logging.INFO)
            raise CredentialMissing("credential_missing")
        _log_outcome(ref, "unset", logging.INFO)
        return None
    if not isinstance(result, Credential) or not isinstance(
        result.value, SecretValue
    ):
        # Defence in depth: ``Credential`` validates this too, but a plugin can
        # defeat a constructor (subclass, ``object.__setattr__``) and a plain
        # string escaping here would leak past every redaction.
        _log_outcome(ref, "invalid", logging.WARNING)
        raise CredentialError("credential provider returned an invalid result")
    if result.expires_at is not None:
        current = now if now is not None else time.time()
        if current >= result.expires_at:
            _log_outcome(ref, "expired", logging.WARNING)
            raise CredentialError("credential expired")
    _log_outcome(ref, "ok", logging.INFO)
    return result.value


def resolve_for_injection(
    ref: CredentialRef,
    *,
    environ=None,
    now: float | None = None,
) -> str:
    """Return the raw text of ``ref`` for ONE named injection point.

    The only callers are the child-environment and request-header builders
    that must hand a credential to a process. The raw value is revealed here,
    so no other module calls ``SecretValue.reveal``. Raises
    :class:`CredentialMissing` when nothing is configured for the namespace.
    """
    value = resolve(ref, environ=environ, now=now)
    if value is None:
        raise CredentialMissing("credential_missing")
    return value.reveal()
