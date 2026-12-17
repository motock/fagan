"""The rule-proposal sink seam (``PIPELINE_RULE_PROPOSAL_PLUGIN``, ADR 0018 decisions 7 and 9).

Core hands a finished proposal to a sink the operator loads through the plugin
allowlist. ``deliver`` is required and must be idempotent by ``proposal_id``.
The optional ``allows`` lets the sink veto a team before any model call, and
``policy_target`` supplies the team's current policy files. A configured sink
that fails to load is a :class:`_BrokenSink` marker, so the batch fails closed
rather than drafting without the organization's switch.

Logs carry the namespace, team, reason tokens and exception types only; a
policy text, a rule text or an exception message never reaches a log.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.plugin_loader import (
    load_plugin,
    plugin_spec,
    require_allowlist,
    require_methods,
)

logger = logging.getLogger("pipeline")

SEAM = "rule_proposal"
ENV_NAME = "PIPELINE_RULE_PROPOSAL_PLUGIN"
MAX_POLICY_FILES = 10
_SCOPES = ("team", "repo")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


class _BrokenSink:
    """A configured sink that could not be loaded. The batch runs nothing for it."""


def load_sink() -> object | None:
    """Return the configured sink, a :class:`_BrokenSink` marker, or ``None`` when unset.

    The load runs only through the allowlist. A failure logs one WARNING by
    exception type and returns the marker, never ``None``.
    """
    if plugin_spec(SEAM) is None:
        return None
    try:
        require_allowlist(SEAM)
        factory = load_plugin(SEAM)
        if not callable(factory):
            raise TypeError("rule proposal sink factory is not callable")
        sink = factory()
        require_methods(sink, ("deliver",), "rule proposal sink")
    except Exception as exc:  # noqa: BLE001 - a broken sink fails the batch closed; logged by type
        logger.warning(
            "rule proposal sink failed to load; batch fails closed",
            extra={"error_type": type(exc).__name__},
        )
        return _BrokenSink()
    return sink


def is_broken(sink: object) -> bool:
    """Return whether ``sink`` is the broken-sink marker."""
    return isinstance(sink, _BrokenSink)


def allows(sink: Any, namespace: str, team: str) -> bool:
    """Return whether the sink lets ``team`` draft. Only an exact ``True`` allows.

    A sink without ``allows`` allows every team. An exception or a non-bool
    answer refuses the team, and the refusal is logged by type or reason.
    """
    method = getattr(sink, "allows", None)
    if not callable(method):
        return True
    try:
        verdict = method(namespace, team)
    except Exception as exc:  # noqa: BLE001 - a veto that fails refuses the team; logged by type
        logger.warning(
            "rule proposal sink allows check failed; team skipped",
            extra={"namespace": namespace, "team": team, "error_type": type(exc).__name__},
        )
        return False
    if not isinstance(verdict, bool):
        logger.warning(
            "rule proposal sink allows answer is not a bool; team skipped",
            extra={"namespace": namespace, "team": team, "reason": "not_bool"},
        )
        return False
    return verdict


def _policy_target_fault(target: object) -> str | None:
    """Return the reason token a policy target fails on, or ``None`` when it is well formed."""
    if not isinstance(target, dict):
        return "not_dict"
    if target.get("scope") not in _SCOPES:
        return "bad_scope"
    files = target.get("files")
    if not isinstance(files, list) or len(files) > MAX_POLICY_FILES:
        return "bad_files"
    for entry in files:
        if not isinstance(entry, dict):
            return "bad_files"
        if not isinstance(entry.get("name"), str) or not isinstance(entry.get("text"), str):
            return "bad_files"
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            return "bad_files"
    remaining = target.get("remaining_chars")
    if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
        return "bad_remaining_chars"
    return None


def validated_policy_target(
    sink: Any, namespace: str, team: str, repo: str | None
) -> dict | None:
    """Return the sink's policy target for the scope, or ``None`` when absent or malformed.

    A sink without ``policy_target`` has none. An exception, or a shape outside
    the documented one, gives ``None`` and a WARNING with the reason token.
    """
    method = getattr(sink, "policy_target", None)
    if not callable(method):
        return None
    try:
        target = method(namespace, team, repo)
    except Exception as exc:  # noqa: BLE001 - a policy read that fails means no policy; logged by type
        logger.warning(
            "rule proposal sink policy target failed",
            extra={"namespace": namespace, "team": team, "error_type": type(exc).__name__},
        )
        return None
    if target is None:
        return None
    fault = _policy_target_fault(target)
    if fault is not None:
        logger.warning(
            "rule proposal sink policy target is malformed",
            extra={"namespace": namespace, "team": team, "reason": fault},
        )
        return None
    return target
