"""Effective tenant settings for one (namespace, team, repo) context.

Reads the Store layers (deployment, org, team, team_repo) and hands them to the
pure resolver in ``pipeline.settings_resolve``. When ``PIPELINE_SETTINGS_PLUGIN``
selects a provider, its org and team layers replace the Store's for those two
scopes; the deployment and team_repo layers always come from the Store. The
deployment and org layers are always the default namespace's records, whatever
namespace the caller is in; the team and team_repo layers come from the
caller's namespace.

Never raises into the caller. A failure reading the Store resolves every key to
its safe value with source ``settings_error``; the warning names the exception
type only, never a value or a path.
"""

from __future__ import annotations

import logging
from typing import Any

from pipeline.live_ref import LiveRef
from pipeline.policy_settings import (
    SETTINGS_ERROR_KEY,
    policy_settings,
    provider_configured,
)
from pipeline.settings_registry import REGISTRY
from pipeline.settings_resolve import resolve
from pipeline.store_records import DEFAULT_NAMESPACE, validate_namespace

logger = logging.getLogger("pipeline.settings_store")

_store = LiveRef("_store")
STORE_READ_ERROR = "settings_store_read_failed"
# The deployment layer is one record, held in the default namespace.
DEPLOYMENT_NAMESPACE = DEFAULT_NAMESPACE
# One record per organization, keyed by its id, held in the default namespace.
ORG_NAMESPACE = DEFAULT_NAMESPACE


def _store_layer(records, namespace: str, scope: str, scope_id: str, repo: str):
    record = records.get_settings(namespace, scope, scope_id, repo)
    if record is None:
        return None
    return {**record["values"], "allow_loosen": record["allow_loosen"]}


def _add(layers: dict, name: str, layer: Any) -> None:
    if layer is not None:
        layers[name] = layer


def _read_layers(namespace: str, *, org: str, team: str, repo: str) -> dict:
    """Return the layers mapping for the resolver. May raise on a read failure."""
    provider = provider_configured()
    layers: dict = {}
    if provider:
        policy = policy_settings(namespace, team)
        if SETTINGS_ERROR_KEY in policy:
            return policy
        layers.update(policy)
    records = _store.records()
    if not provider:
        if org:
            _add(layers, "org", _store_layer(records, ORG_NAMESPACE, "org", org, ""))
        _add(layers, "team", _store_layer(records, namespace, "team", team, ""))
    # One record for the whole deployment: every namespace reads the default one.
    _add(
        layers,
        "deployment",
        _store_layer(records, DEPLOYMENT_NAMESPACE, "deployment", "", ""),
    )
    # An empty repo names no repository, so there is no team_repo layer to read.
    if repo:
        _add(layers, "team_repo", _store_layer(records, namespace, "team_repo", team, repo))
    return layers


def _layers_or_error(namespace: str, *, org: str, team: str, repo: str) -> dict:
    try:
        return _read_layers(namespace, org=org, team=team, repo=repo)
    except Exception as exc:  # noqa: BLE001 - a settings read never raises into a gate
        logger.warning(
            "settings store read failed; resolving to safe values",
            extra={"error_type": type(exc).__name__},
        )
        return {SETTINGS_ERROR_KEY: STORE_READ_ERROR}


def read_layers(namespace: str, *, team: str, repo: str, org: str = "") -> dict:
    """The raw layers for one context, for a caller that resolves a key itself.

    Same sources as :func:`effective_setting`; a read failure returns the
    settings error marker instead of raising.
    """
    return _layers_or_error(namespace, org=org, team=team, repo=repo)


def _with_context(result: dict, team: str, repo: str) -> dict:
    return {**result, "team": team, "repo": repo}


def effective_setting(
    key: str,
    *,
    namespace: str,
    team: str,
    repo: str,
    org: str = "",
    request: Any = None,
) -> dict:
    """Return the resolved value and the layer that supplied it for one key.

    ``org`` is the plan's org; empty means the plan names none and the org
    layer is absent. ``request`` is an optional story-level request, refused
    unless the key allows it. Raises ``KeyError`` for an unknown key.
    """
    if key not in REGISTRY:
        raise KeyError(key)
    layers = _layers_or_error(namespace, org=org, team=team, repo=repo)
    return _with_context(resolve(key, layers, request=request), team, repo)


def read_deployment_setting(records, key: str, default: Any) -> Any:
    """The deployment-layer value of *key*, or *default* when it is not set.

    ``records`` is the store's record view. Raises on a read failure: the
    caller decides what an unreadable value means.
    """
    record = records.get_settings(DEPLOYMENT_NAMESPACE, "deployment", "", "")
    if record is None:
        return default
    return record["values"].get(key, default)


def deployment_wide_namespaces(records) -> tuple[str, list[str]]:
    """The namespaces a deployment-wide read covers, with the scope it reports.

    A store that lists its namespaces covers all of them. A store that does not
    is read for the default namespace only.
    """
    list_namespaces = getattr(records, "list_namespaces", None)
    if list_namespaces is None:
        return "default_namespace", [DEPLOYMENT_NAMESPACE]
    return "all_namespaces", sorted(validate_namespace(n) for n in list_namespaces())


def effective_settings(namespace: str, team: str, repo: str, *, org: str = "") -> dict:
    """Return the resolved value and source for every registry key.

    Reads the Store once for all keys, so a read failure logs one warning.
    """
    layers = _layers_or_error(namespace, org=org, team=team, repo=repo)
    return {
        name: _with_context(resolve(name, layers), team, repo) for name in REGISTRY
    }
