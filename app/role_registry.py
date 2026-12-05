"""Central registry for per-role provider/model resolution across the
pipeline's roles (overlord, planner, dispatch, review, decompose).

model_registry.json (repo root, or PIPELINE_MODEL_REGISTRY_PATH) declares
two things in one discoverable place: which models exist per provider
(claude/ollama/mlx/lmstudio), and which provider/model each role defaults
to. Neither section is required — a missing file, or a role missing from
`roles`, falls through to the caller's own existing default, so shipping
this file (or leaving `roles` empty) changes no behavior.

resolve_role() only ever supplies a *default*. It never overrides a value
a caller already resolved for a more specific reason (an escalation
forcing Claude, an explicit name= override, a rework's pinned backend) —
callers consult it only in their own "nothing more specific configured"
fallback branch. Within resolve_role itself the provider chain is
plan_role_config -> registry roles -> PIPELINE_BACKEND_<ROLE> ->
default_provider: the env var is only the EMPTY-STATE fallback, consulted
when the registry has no entry for the role (a fresh clone whose shipped
model_registry.json ships no `roles` block still boots on the env var).
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from app.cloud_served import endpoint_from_env, is_cloud_served
from app.inference_providers import _PROVIDERS as _BUILT_IN_PROVIDERS
from pipeline.strength_class import strength_class

_REGISTRY_PATH_ENV = "PIPELINE_MODEL_REGISTRY_PATH"
_DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "model_registry.json"

# Parse-once memo of model_registry.json contents, keyed by the file's
# identity (resolved path + dev/inode/mtime_ns/size). Every load_registry()
# call returns a copy.deepcopy of the cached master, so a caller mutating
# the dict it got back (e.g. pipeline/service.py's set_role_default
# setdefault) can never poison a later caller's view — the exact
# order/worker-dependent contamination signature seen under pytest-xdist.
# The stat tuple in the key means a rewritten/redirected file is always
# re-parsed (no stale path or stale contents survive an env change or an
# in-place rewrite), and reset_registry_cache() drops the memo entirely
# (tests/unit/conftest.py's autouse fixture calls it around every test).
_MASTER_REGISTRY_CACHE: dict[tuple, dict] = {}

# Shape of a model name a team may route to an undeclared Ollama cloud model.
# Checked before the name is echoed into an error message: a name that fails
# it is caller-supplied text and is never repeated back.
_PLAIN_MODEL_NAME = re.compile(
    r"[a-z0-9][a-z0-9._-]{0,63}(:[a-z0-9][a-z0-9._-]{0,31})?"
)

# An operator-declared OpenAI-compatible provider (providers.<name> with
# "kind": "openai_compatible"). Only the operator's registry declares one.
_OPENAI_COMPATIBLE_KIND = "openai_compatible"
_OPENAI_COMPATIBLE_NAME = re.compile(r"[a-z][a-z0-9_]{1,30}")
_OPENAI_COMPATIBLE_PATH = re.compile(r"(/[A-Za-z0-9._~-]+)*")
_BASE_URL_MAX_LENGTH = 200
_DISPLAY_NAME_MAX_LENGTH = 40


class RoleRegistryError(ValueError):
    """model_registry.json is malformed, or a roles.* entry names a
    provider/model not declared under providers.* — fail closed rather
    than silently resolving to some other model, since a typo'd name must
    never go unnoticed."""


@dataclass(frozen=True)
class RoleResolution:
    provider: str
    model: str
    # "capable" or "on-device" (see pipeline/strength_class.py). Excluded from
    # equality/hashing on purpose: it is derived context about the resolved
    # model, not part of the (provider, model) identity every caller compares.
    strength_class: str = field(default="on-device", compare=False)


@dataclass(frozen=True)
class RouteResolution:
    tier: str
    provider: str
    model: str


def _registry_path() -> Path:
    override = os.environ.get(_REGISTRY_PATH_ENV)
    return Path(override) if override else _DEFAULT_REGISTRY_PATH


def _registry_cache_key(target: Path) -> tuple | None:
    """Identity of the file on disk right now, or None if it is absent.

    Includes dev/inode/mtime_ns/size so any rewrite (os.replace swaps the
    inode; write_text bumps mtime_ns) produces a different key and forces a
    re-parse — a stale entry can never be served for changed content.
    """
    try:
        st = target.stat()
    except OSError:
        return None
    return (str(target), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def reset_registry_cache() -> None:
    """Drop every memoized parsed registry.

    Isolation seam for the test suite (tests/unit/conftest.py's autouse
    _isolate_registry_state fixture calls it before and after each test):
    guarantees no parsed-registry state survives across tests on a shared
    xdist worker, whatever a previous test did to the dict it got back.
    """
    _MASTER_REGISTRY_CACHE.clear()


def load_registry(path: Path | None = None) -> dict:
    """Load and validate model_registry.json.

    A missing file is not an error — the registry is fully optional — and
    returns {}. Malformed JSON, or a roles.* entry naming a provider/model
    not declared under providers.*, raises RoleRegistryError naming the
    exact bad key.

    Isolation contract: the returned dict is a private deep copy — mutating
    it never affects what any other load_registry() call returns (the
    parsed master is memoized per file version only to avoid re-reading an
    unchanged file, and every copy is independent). A changed
    PIPELINE_MODEL_REGISTRY_PATH, an explicit path=, or a rewritten file
    is always observed fresh; reset_registry_cache() drops the memo.
    """
    target = path if path is not None else _registry_path()
    key = _registry_cache_key(target)
    if key is not None:
        cached = _MASTER_REGISTRY_CACHE.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
    if not target.exists():
        # The file is gone: any memoized version of it is dead weight that
        # can never be served again (its stat key no longer exists), so
        # prune it rather than serving or keeping stale contents.
        for old_key in [k for k in _MASTER_REGISTRY_CACHE if k[0] == str(target)]:
            del _MASTER_REGISTRY_CACHE[old_key]
        return {}
    try:
        data = json.loads(target.read_text())
    except json.JSONDecodeError as e:
        raise RoleRegistryError(f"{target}: invalid JSON ({e})") from e

    providers = data.get("providers", {})
    for role_name, role_cfg in data.get("roles", {}).items():
        provider = role_cfg.get("provider")
        if provider is None:
            continue
        if provider not in providers:
            raise RoleRegistryError(
                f"roles.{role_name} names unknown provider {provider!r} "
                f"(not declared under providers)"
            )
        model = role_cfg.get("model")
        if model is not None and model not in providers[provider].get("models", {}):
            raise RoleRegistryError(
                f"roles.{role_name} names unknown model {model!r} for "
                f"provider {provider!r} (not declared under "
                f"providers.{provider}.models)"
            )
    _validate_model_prices(providers)
    _validate_openai_compatible(providers)
    if key is not None:
        # Keep at most one entry per path: a rewritten file's old version
        # (differing dev/ino/mtime_ns/size) is dead weight that can never be
        # served again, so prune it rather than letting the memo grow.
        for old_key in [k for k in _MASTER_REGISTRY_CACHE if k[0] == key[0]]:
            del _MASTER_REGISTRY_CACHE[old_key]
        _MASTER_REGISTRY_CACHE[key] = data
    return copy.deepcopy(data)


#: Optional per-model prices, in US dollars per million tokens. Operator
#: configuration only: the shipped registry declares none (see REFERENCE.md).
_PRICE_FIELDS = ("input_usd_per_mtok", "output_usd_per_mtok")


def _is_price(value: object) -> bool:
    """True for a finite number >= 0. A bool is not a price, though Python reads it as an int."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _validate_model_prices(providers: object) -> None:
    """Reject a declared price that is not a finite number >= 0.

    A bad price is an error naming the provider and model, never a silent
    zero: zero would claim the calls were free.
    """
    if not isinstance(providers, dict):
        return
    for provider, provider_cfg in providers.items():
        models = provider_cfg.get("models", {}) if isinstance(provider_cfg, dict) else {}
        if not isinstance(models, dict):
            continue
        for model, model_cfg in models.items():
            if not isinstance(model_cfg, dict):
                continue
            for price_field in _PRICE_FIELDS:
                if price_field in model_cfg and not _is_price(model_cfg[price_field]):
                    raise RoleRegistryError(
                        f"providers.{provider}.models.{model}.{price_field} must be a "
                        f"finite number >= 0"
                    )


def _is_display_name(value: object) -> bool:
    """True for a 1-40 character string with no control characters."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= _DISPLAY_NAME_MAX_LENGTH
        and not any(unicodedata.category(ch) == "Cc" for ch in value)
    )


def _check_base_url(key: str, value: object) -> None:
    """Syntax-check an OpenAI-compatible base URL. Never echoes the value:
    it may carry a credential, and the message names only the key and the rule."""
    refusal = (
        f"{key}.base_url must be an https URL with a host, no userinfo, query "
        f"or fragment, no whitespace, a port of none or 443, and a path such "
        f"as /api/v1 with no trailing slash, at most {_BASE_URL_MAX_LENGTH} characters"
    )
    if (
        not isinstance(value, str)
        or len(value) > _BASE_URL_MAX_LENGTH
        or any(ch.isspace() or ch in "?#@" for ch in value)
    ):
        raise RoleRegistryError(refusal)
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise RoleRegistryError(refusal) from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or port not in (None, 443)
        or not _OPENAI_COMPATIBLE_PATH.fullmatch(parts.path)
    ):
        raise RoleRegistryError(refusal)


def _validate_openai_compatible(providers: object) -> None:
    """Reject a malformed providers.<name> entry that declares kind.

    A provider without `kind` is not checked here and behaves as it always
    has. A name must not shadow a built-in provider, because a route would
    then be ambiguous about which driver serves it.
    """
    if not isinstance(providers, dict):
        return
    for name, cfg in providers.items():
        if not isinstance(cfg, dict) or "kind" not in cfg:
            continue
        key = f"providers.{name}"
        if cfg["kind"] != _OPENAI_COMPATIBLE_KIND:
            raise RoleRegistryError(
                f"{key}.kind must be {_OPENAI_COMPATIBLE_KIND!r} when present"
            )
        if (
            not _OPENAI_COMPATIBLE_NAME.fullmatch(name)
            or name in _BUILT_IN_PROVIDERS
        ):
            raise RoleRegistryError(
                f"{key} is not a valid openai_compatible provider name: use "
                f"2-31 characters from a-z, 0-9 and _, starting with a letter, "
                f"and not a built-in provider name"
            )
        _check_base_url(key, cfg.get("base_url"))
        if "display_name" in cfg and not _is_display_name(cfg["display_name"]):
            raise RoleRegistryError(
                f"{key}.display_name must be a 1-{_DISPLAY_NAME_MAX_LENGTH} "
                f"character string with no control characters"
            )


def openai_compatible_providers(registry: dict) -> dict[str, dict]:
    """Return {name: {base_url, display_name}} for each operator-declared
    OpenAI-compatible provider. display_name defaults to the provider name.

    Reads only what load_registry() has already validated, so it does not
    raise on a registry load_registry accepted.
    """
    providers = registry.get("providers")
    if not isinstance(providers, dict):
        return {}
    return {
        name: {
            "base_url": cfg["base_url"],
            "display_name": cfg.get("display_name", name),
        }
        for name, cfg in providers.items()
        if isinstance(cfg, dict) and cfg.get("kind") == _OPENAI_COMPATIBLE_KIND
    }


def declared_prices(
    registry: dict, provider: str, model: str
) -> tuple[float | None, float | None] | None:
    """Return (input, output) USD-per-million-token prices for a served model.

    *model* is the tag the call was sent with (``openai/gpt-5-mini``), which is
    what the provider bills, not the friendly key. Returns None when no entry,
    or more than one entry, declares that tag: a call with no single price is
    unknown, not free. A side with no declared price comes back as None.
    """
    providers = registry.get("providers")
    if not isinstance(providers, dict):
        return None
    provider_cfg = providers.get(provider)
    models = provider_cfg.get("models", {}) if isinstance(provider_cfg, dict) else {}
    if not isinstance(models, dict):
        return None
    matches = [
        cfg for cfg in models.values()
        if isinstance(cfg, dict) and cfg.get("tag") == model
    ]
    if len(matches) != 1:
        return None
    return matches[0].get("input_usd_per_mtok"), matches[0].get("output_usd_per_mtok")


def _fallback_value(model_fallback: str | Callable[[], str | None] | None) -> str | None:
    return model_fallback() if callable(model_fallback) else model_fallback


def is_allowed_undeclared_cloud_model(provider: str, model_name: str) -> bool:
    """True when a layer-routed model the registry does not declare may
    still resolve: an ollama model whose name is well-formed and is cloud-
    served on the configured endpoint (a plain name needs a remote endpoint,
    a ``:cloud`` tag is accepted anywhere). Anything else is denied."""
    if provider != "ollama" or not _PLAIN_MODEL_NAME.fullmatch(model_name):
        return False
    return is_cloud_served("ollama", model_name, endpoint=endpoint_from_env())


def resolve_role(
    role: str,
    *,
    plan_role_config: dict | None = None,
    model_fallback: str | Callable[[], str | None] | None = None,
    registry: dict | None = None,
    default_provider: str = "claude", environ: dict | None = None,
    layer_routing: dict | None = None,
) -> RoleResolution:
    """Resolve (provider, model) for `role`.

    `layer_routing` is the `role_routing` settings value for the caller's
    scope (role -> {provider, model}). It is consulted after plan_role_config
    and before the registry; None or an empty mapping changes nothing.

    Provider priority: plan_role_config[role]["provider"] ->
    layer_routing[role]["provider"] -> registry["roles"][role]["provider"]
    -> PIPELINE_BACKEND_<ROLE> env var
    (the same var/default get_backend() itself applies; the env var is only
    the EMPTY-STATE fallback, consulted when the registry has no entry for
    the role) -> default_provider ("claude", matching get_backend()'s own
    default, unless a caller has its own bottom-of-chain default - e.g. the
    planner role mirroring whichever provider dispatch already picked).

    Model priority: plan_role_config[role]["model"] ->
    layer_routing[role]["model"] -> registry["roles"][role]["model"] ->
    model_fallback (the caller's own bespoke default: persona frontmatter,
    DEFAULT_MODEL, etc.).

    Both plan- and registry-supplied model values are *friendly names*,
    resolved against providers.<resolved provider>.models — never a raw
    tag — so a typo is caught here, not deep inside a driver. The one
    exception: a model named by `layer_routing` (and not by plan_role_config)
    for the ollama provider may be an undeclared cloud model, resolved to
    itself, when it is a well-formed name cloud-served on the configured
    endpoint (see is_allowed_undeclared_cloud_model). The
    registry's (provider, model) pairing for a role is only used when the
    registry's own provider for that role is the one that actually won;
    if a higher-priority source (plan role_config) overrides the provider,
    the registry's model pairing (which belongs to its own provider) is
    ignored in favor of model_fallback, rather than raising against a
    provider it was never paired with.
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    reg = registry if registry is not None else load_registry()
    plan_cfg = (plan_role_config or {}).get(role, {})
    layer_cfg = (layer_routing or {}).get(role, {})
    reg_role_cfg = reg.get("roles", {}).get(role, {})

    provider = (
        plan_cfg.get("provider")
        or layer_cfg.get("provider")
        or reg_role_cfg.get("provider")
        or env.get(f"PIPELINE_BACKEND_{role.upper()}")
        or default_provider
    ).strip().lower()

    layer_model = None
    if layer_cfg.get("model") and layer_cfg.get("provider") in (None, provider):
        layer_model = layer_cfg["model"]
    registry_model = None
    if reg_role_cfg.get("model") and reg_role_cfg.get("provider") in (None, provider):
        registry_model = reg_role_cfg["model"]
    model_name = plan_cfg.get("model") or layer_model or registry_model

    if model_name:
        provider_models = reg.get("providers", {}).get(provider, {}).get("models", {})
        from_layer = bool(layer_model) and not plan_cfg.get("model")
        if model_name in provider_models:
            entry = provider_models[model_name]
            model = entry["tag"]
            entry_class = entry.get("class")
        elif from_layer and is_allowed_undeclared_cloud_model(provider, model_name):
            model = model_name
            entry_class = None
        else:
            echoed = (
                f" {model_name!r}" if _PLAIN_MODEL_NAME.fullmatch(model_name) else ""
            )
            raise RoleRegistryError(
                f"role {role!r} resolved to provider {provider!r} with "
                f"model{echoed}, which is not declared under "
                f"providers.{provider}.models and is neither declared nor "
                f"an allowed cloud model"
            )
    else:
        model = _fallback_value(model_fallback)
        entry_class = None
        if not model:
            raise RoleRegistryError(
                f"role {role!r}: no model configured (plan_role_config, "
                f"registry, and the caller's fallback are all empty)"
            )

    return RoleResolution(
        provider=provider,
        model=model,
        strength_class=strength_class(provider, model, entry_class),
    )


def resolve_route(
    role: str,
    *,
    story: dict | None = None,
    registry: dict | None = None,
    plan_role_config: dict | None = None,
) -> RouteResolution | None:
    """Resolve a routing tier for `role` from the registry's optional
    `routing` block (plan-level `routing` beats the registry's own, mirroring
    how plan_role_config beats the registry in resolve_role).

    A missing routing block, or a role missing from it, is NOT an error —
    returns None so the caller keeps its own existing behavior untouched
    (the registry is fully optional, like load_registry()).

    Resolution: evaluate `rules` IN ORDER and take the FIRST whose `when`
    clause matches the story dict; otherwise fall back to `default_tier`;
    then look the chosen tier up in `tiers` and resolve provider+model
    through the same validation resolve_role performs — the tier's model is
    a friendly name checked against providers.<provider>.models, and the
    returned `model` is that entry's concrete `tag`, never the friendly
    name.

    Supported `when` predicates, exactly these two: `max_risk` (matches when
    the story's risk is at or below the named level; a missing/unknown risk
    is treated as the HIGHEST risk, fail closed) and `persona` (exact string
    match on story["persona"]). Any other predicate key raises
    RoleRegistryError naming the exact bad key — never silently ignored,
    since that would make a rule appear to apply when it does not.
    """
    reg = registry if registry is not None else load_registry()
    routing = (plan_role_config or {}).get("routing") or reg.get("routing") or {}
    route_cfg = routing.get(role)
    if not route_cfg:
        return None

    tiers = route_cfg.get("tiers", {})
    rules = route_cfg.get("rules", [])
    story = story or {}

    # Risk ranking for the max_risk predicate — a local copy of
    # pipeline.config._RISK_ORDER rather than an import: pipeline.* modules
    # import app.role_registry eagerly (dispatch, overlord, planner, review,
    # ...), so this module deliberately imports nothing from ``pipeline``.
    risk_order = {"low": 0, "medium": 1, "high": 2}

    # Fail closed on the WHOLE block before evaluating anything: a typo in a
    # later rule (unknown predicate, unknown tier) must never lurk silently
    # until the day it becomes the first match.
    default_tier = route_cfg.get("default_tier")
    if default_tier not in tiers:
        raise RoleRegistryError(
            f"routing.{role} default_tier {default_tier!r} is not declared "
            f"under routing.{role}.tiers"
        )
    for rule in rules:
        for predicate, value in rule.get("when", {}).items():
            if predicate == "max_risk":
                if str(value).lower() not in risk_order:
                    raise RoleRegistryError(
                        f"routing.{role} rule names unknown max_risk level "
                        f"{value!r} (expected one of "
                        f"{sorted(risk_order)})"
                    )
            elif predicate != "persona":
                raise RoleRegistryError(
                    f"routing.{role} rule uses unrecognized 'when' predicate "
                    f"{predicate!r} (supported: max_risk, persona)"
                )
        if rule.get("tier") not in tiers:
            raise RoleRegistryError(
                f"routing.{role} rule names tier {rule.get('tier')!r}, which "
                f"is not declared under routing.{role}.tiers"
            )

    chosen_tier = default_tier
    for rule in rules:
        when = rule.get("when", {})
        for predicate, value in when.items():
            if predicate == "max_risk":
                max_rank = risk_order[str(value).lower()]
                story_rank = risk_order.get(
                    str(story.get("risk") or "").lower(), risk_order["high"]
                )
                if story_rank > max_rank:
                    break
            elif story.get("persona") != value:
                break
        else:
            chosen_tier = rule["tier"]
            break

    tier_cfg = tiers[chosen_tier]
    provider = str(tier_cfg.get("provider") or "").strip().lower()
    providers = reg.get("providers", {})
    if provider not in providers:
        raise RoleRegistryError(
            f"routing.{role}.tiers.{chosen_tier} names unknown provider "
            f"{provider!r} (not declared under providers)"
        )
    model_name = tier_cfg.get("model")
    provider_models = providers[provider].get("models", {})
    if model_name not in provider_models:
        raise RoleRegistryError(
            f"routing.{role}.tiers.{chosen_tier} names unknown model "
            f"{model_name!r} for provider {provider!r} (not declared under "
            f"providers.{provider}.models)"
        )
    return RouteResolution(
        tier=chosen_tier, provider=provider, model=provider_models[model_name]["tag"]
    )