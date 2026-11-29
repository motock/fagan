"""Resolve and record ``test_scope`` for one dispatch.

Glue between the pure resolver (``pipeline.test_scope``) and dispatch: reads
the tenant settings for the plan's (namespace, team, repo), stamps the result
on the story, and notifies the user when a policy refused a ``scoped`` request.
The environment is not a source; the plan and story carry the request.
"""

import logging
import os
from datetime import UTC, datetime

from .autonomy_settings import effective
from .ci import SettingsContext, context_from_manifest
from .file_size_policy_dispatch import stamp_file_size_policy
from .forge import get_forge
from .module_ref import _ModuleRef
from .policy_settings import policy_settings
from .settings_store import read_layers
from .test_scope import deployment_host_tests_skipped, resolve_test_scope

logger = logging.getLogger("pipeline.test_scope_dispatch")
_notify_user = _ModuleRef("pipeline.persistence", "_notify_user")
TEST_SCOPE_ENV = "PIPELINE_TEST_SCOPE"
TEST_SCOPE_ALWAYS_ENV = "PIPELINE_TEST_SCOPE_ALWAYS"
TEST_SCOPE_RELATED_MAX_ENV = "PIPELINE_TEST_SCOPE_RELATED_MAX"
DEFAULT_RELATED_MAX = 100


def rework_on_ci_fail_enabled(settings: SettingsContext) -> bool:
    """Whether a definitive CI failure routes to rework, for this repo."""
    return bool(settings.value("rework_on_ci_fail"))


def ci_unavailable_reason(manifest: dict) -> str | None:
    settings = context_from_manifest(manifest)
    if not settings.value("merge_ci_gate"):
        return "ci_gate_disabled"
    if not rework_on_ci_fail_enabled(settings):
        return "rework_on_ci_fail_off"
    repo_root = manifest.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root:
        return "no_ci_config"
    try:
        has_ci = get_forge(repo_root).has_ci_config(repo_root)
    except Exception as exc:  # noqa: BLE001 - fail closed to full, never raise
        logging.getLogger("pipeline").warning(
            "CI configuration unreadable; treating test_scope as full",
            extra={"error_type": type(exc).__name__},
        )
        return "no_ci_config"
    return None if has_ci else "no_ci_config"


def _lock_rejected_message(story_key, rejections):
    refused = ", ".join(f"{r['layer']}->{r['by']}" for r in rejections)
    return (
        f"{story_key} test_scope request refused by policy: {refused}; running full"
    )


def _context(manifest):
    # Lazy: pipeline.ci imports the settings resolver, as ci_unavailable_reason does.
    from .ci import context_from_manifest

    return context_from_manifest(manifest)


def _tenant_layers(manifest):
    context = _context(manifest)
    # A plan with no repo_url has no repository record to read: its repo_root
    # path is not a settings repo key, so the team_repo layer is skipped.
    repo = context.repo if manifest.get("repo_url") else ""
    return read_layers(context.namespace, team=context.team, repo=repo)


def _test_scope_resolution(manifest, *, plan_value, story_value=None, layers=None):
    return resolve_test_scope(
        settings=_tenant_layers(manifest) if layers is None else layers,
        plan_value=plan_value,
        story_value=story_value,
    )


def scope_always_entries(manifest):
    """The configured always-run entries for the plan's repository, unvalidated.

    The environment value stands in for the deployment layer; a team_repo,
    team or org value overrides it.
    """
    raw = effective(
        "test_scope_always", os.environ.get(TEST_SCOPE_ALWAYS_ENV, ""), _context(manifest)
    )
    if not isinstance(raw, str):
        return []
    return [entry for entry in (part.strip() for part in raw.split(",")) if entry]


def scope_related_max(manifest):
    """The cap on related tests for the plan's repository (0 turns the rule off).

    The environment value stands in for the deployment layer; an invalid one
    falls back to the default with one warning.
    """
    legacy = DEFAULT_RELATED_MAX
    raw = os.environ.get(TEST_SCOPE_RELATED_MAX_ENV, "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = -1
        if 0 <= parsed <= 2000:
            legacy = parsed
        else:
            logger.warning("test_scope_related_max: invalid environment value, using the default")
    value = effective("test_scope_related_max", legacy, _context(manifest))
    return value if isinstance(value, int) and not isinstance(value, bool) else DEFAULT_RELATED_MAX


def stamp_test_scope(plan_name, story_key, manifest, story):
    context = _context(manifest)
    settings = policy_settings(context.namespace, context.team)
    layers = _tenant_layers(manifest)
    result = _test_scope_resolution(
        manifest,
        plan_value=manifest.get("test_scope"),
        story_value=story.get("test_scope"),
        layers=layers,
    )
    if result["test_scope"] == "scoped":
        reason = ci_unavailable_reason(manifest)
        if reason is not None:
            result = {
                **result,
                "test_scope": "full",
                "degraded_from": "scoped",
                "degraded_reason": reason,
            }
            _notify_user(
                plan_name,
                f"{story_key} test_scope scoped degraded to full: {reason}",
                story_key=story_key,
                severity="warning",
                event="test_scope_degraded",
                dedup_key=f"test_scope_degraded:{plan_name}:{reason}",
            )
    story["test_scope_related_max"] = (
        scope_related_max(manifest) if result["test_scope"] == "scoped" else 0
    )
    story["test_scope_always"] = (
        scope_always_entries(manifest) if result["test_scope"] == "scoped" else []
    )
    # Only a story CI gates keeps no host tests; a degraded story is full above.
    if result["test_scope"] == "scoped" and deployment_host_tests_skipped(layers):
        result["host_tests"] = "skipped"
    result["resolved_at"] = datetime.now(UTC).isoformat()
    story["test_scope_resolution"] = result
    if result["lock_rejections"]:
        _notify_user(
            plan_name,
            _lock_rejected_message(story_key, result["lock_rejections"]),
            story_key=story_key,
            severity="info",
            event="test_scope_lock_rejected",
            dedup_key=f"test_scope_lock_rejected:{plan_name}:{story_key}",
        )
    stamp_file_size_policy(plan_name, story_key, settings, story)
    return result


def test_scope_event_fields(story):
    resolution = story.get("test_scope_resolution")
    resolved = resolution if isinstance(resolution, dict) else {}
    if story.get("ci_rework"):
        rework = "ci"
    elif story.get("review_feedback"):
        rework = "review"
    else:
        rework = "none"
    return {
        "test_scope": resolved.get("test_scope", "full"),
        "test_scope_source": resolved.get("source", "default"),
        "test_scope_lock_rejected": bool(resolved.get("lock_rejections")),
        "rework": rework,
    }


# Not a test: pytest would otherwise collect this module's `test_*` name.
test_scope_event_fields.__test__ = False  # type: ignore[attr-defined]  # function attribute, read by pytest


def effective_test_scope(manifest):
    manifest = manifest or {}
    result = _test_scope_resolution(manifest, plan_value=manifest.get("test_scope"))
    return {**result, "env": TEST_SCOPE_ENV}
