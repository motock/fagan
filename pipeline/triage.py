# ruff: noqa
"""
This module implements the failure‑triage layer used by the scheduler.

All public functions in this module are fails open: on any error they
return a minimal, well‑formed prompt that contains the TRIAGE QU
and the park‑and‑notify invariant.
"""

import copy
import os
import re
import subprocess
from contextlib import nullcontext
from pathlib import Path
from datetime import datetime, timezone
import logging
import json
from . import bound_records, tenant_exec
from .overlord import _invoke_overlord, _load_policy
from .overlord_context import overlord_context
from .overlord_class_mode import class_mode
from .persistence import _notify_user
from .parsers import _parse_ruling
from .parsers import _is_transient_backend_exception
from .decision_log import append_decision as _append_decision
from .persistence import _plan_role_config
from .ruling_snapshot import ruling_input
from .build_detect import detect_test_command
from .build_detect import _lint_acceptance_fixtures, _pytest_acceptance_fixtures
from .oracle_gate import acceptance_digests, validate_acceptance_fixtures
from .concurrency import _heavy_lock, _is_heavy
from .config import STEP_CAP_FALLBACK_THRESHOLD, INFRA_FAILURE_LOG_SUBSTRING, _LOCAL_BACKEND_NAMES
from .rebrief import collect_failure_evidence
from .escalation import (_auto_escalation_enabled, _escalate_to_claude, _escalate_to_local_fallback_model, _escalation_label, _escalation_target)
from .escalation import (_escalate_to_claude as _orig_escalate_to_claude, _escalate_to_local_fallback_model as _orig_escalate_to_local_fallback_model)
from .repo_health import format_findings, classify_repo_health
from .triage_park_classes import ALLOWED_ACTIONS, NEW_ACTIONS, check_ruling_allowed, classify_park, reason_key, with_lint_evidence
from .triage_digest import sweep_digest
from .triage_test_evidence import OWN_TEST_FAILURE_GUIDANCE, test_failure_evidence
from .test_scope_run import is_scoped
from .triage_executors import EXECUTORS
from .triage_rebrief import parse_diagnosis
from .branch_names import recorded_kwargs
from .git_ops import _worktree_has_new_commits, _worktree_new_commits, _resolve_base_branch
from .triage_story_actions import _MARK_DONE_UNCORROBORATED_REASON, _SUITE_PASSES_SENTINEL, _execute_mark_done, _execute_split_story  # noqa: E402,F401
from .ci_red_after_approval import is_ci_failed_park, is_ci_not_started_park  # noqa: E402
from .triage_sweep_helpers import _exception_type_chain, _merge_hold_is_stale, _merge_sweep_changes  # noqa: E402,F401
from .triage_repo_issue import _execute_repo_issue  # noqa: E402
from .triage_scope_actions import _execute_amend_scope  # noqa: E402,F401
from .triage_patch_acceptance import _FIXTURE_END_MARKER, _FIXTURE_START_MARKER, _acceptance_with_source, _execute_patch_acceptance, _parse_fixture_rewrite, _story_checkout  # noqa: E402,F401

SIBLING_NOTE = "this is one half of a split; the sibling story owns the other half"
TRIAGE_MAX_PER_TICK = 1

# Deferred actions: rulings the overlord may return before their executor
# exists; execute_ruling records them and parks for a human. Empty since E7
# gave repo_issue its executor (_execute_repo_issue), as E6 did for
# split_story (see docs/plans/OVERLORD_FAILURE_TRIAGE_PLAN.md). Kept as the
# extension point for the next action added to the output contract.
# Exported via __all__; handled in execute_ruling.
DEFERRED_ACTIONS: frozenset[str] = frozenset()
# ---------------------------------------------------------------------------
# Triage executor helpers
# ---------------------------------------------------------------------------

# from .persistence import _notify_user


def _park(plan_name, story_key, story, reason) -> str:
    """Park a story and notify the user.

    The function sets ``story['status']`` to ``'parked'`` and records the
    ``reason`` in ``story['parked_reason']``.  It then attempts to notify the
    user via :func:`pipeline.persistence._notify_user`.  Any exception raised by
    the notification is swallowed so that the park operation never fails.

    Parameters
    ----------
    plan_name: str
        The name of the plan the story belongs to.
    story_key: str
        The unique key of the story.
    story: dict
        The mutable story dictionary.
    reason: str
        Human‑readable reason for parking.

    Returns
    -------
    str
        ``"park_for_human"`` – the marker used by the scheduler.
    """
    # Mutate the story first – this must happen regardless of notification
    story["status"] = "parked"
    story["parked_reason"] = reason
    try:
        cid = story.get("correlation_id") if isinstance(story, dict) else None
        _notify_user(
            plan_name,
            f"{story_key} triage: {reason}",
            event="story_parked",
            story_key=story_key,
            **({"correlation_id": cid} if cid else {}),
        )
    except Exception as exc:  # pragma: no cover - notification failures never block a park
        logging.getLogger("pipeline").warning("triage park notification failed: %s", type(exc).__name__)
    return "park_for_human"


def _notify_escalate_model(plan_name, story_key, story, message, event) -> None:
    """Record a triage escalate_model outcome as a structured notification.

    A notification failure must never turn a completed escalation into a
    park, so any exception from the notifier is swallowed here instead of
    reaching execute_ruling's surrounding ``except`` (which parks)."""
    cid = story.get("correlation_id") if isinstance(story, dict) else None
    try:
        _notify_user(
            plan_name,
            message,
            story_key=story_key,
            event=event,
            **({"correlation_id": cid} if cid else {}),
        )
    except Exception as exc:  # noqa: BLE001 - a notification failure must not undo a completed escalation; it is logged
        logging.getLogger("pipeline").warning("triage escalate_model notification failed: %s", type(exc).__name__)


def execute_ruling(plan_name, story_key, story, ruling, manifest) -> str:
    """Execute a ruling in this slice.

    The current implementation is intentionally minimal – every action
    (recognized or not) results in parking the story.  The rationale is
    truncated to 300 characters to keep the notification concise.
    """
    action = ruling.get("action", "unknown")
    rationale = ruling.get("rationale", "")[:300]
    if action == "split_story":
        return _execute_split_story(plan_name, story_key, story, ruling, manifest)
    if action == "mark_done":
        return _execute_mark_done(plan_name, story_key, story, ruling, manifest)
    if action == "patch_acceptance":
        return _execute_patch_acceptance(plan_name, story_key, story, ruling, manifest)
    if action == "repo_issue":
        return _execute_repo_issue(plan_name, story_key, story, ruling, manifest)
    if action == "amend_scope":
        return _execute_amend_scope(plan_name, story_key, story, ruling, manifest)
    if action == "park_for_human":
        # A park_for_human ruling means "a human must look at this, keep it
        # parked".  If the story already carries a reason, that reason is what
        # the human needs to see -- overwriting it (as _park does) would
        # destroy it, and pipeline/advance.py gates its merge-hold
        # re-adjudication on the exact reason string.
        existing = story.get("parked_reason")
        if isinstance(existing, str) and existing:
            story["status"] = "parked"
            try:
                _notify_user(
                    plan_name,
                    f"{story_key} triage: {existing}",
                    event="story_parked",
                    story_key=story_key,
                    **(
                        {"correlation_id": story["correlation_id"]}
                        if story.get("correlation_id")
                        else {}
                    ),
                )
            except Exception as exc:  # pragma: no cover - notification failures never block a park
                logging.getLogger("pipeline").warning("triage park notification failed: %s", type(exc).__name__)
            return "park_for_human"
        return _park(plan_name, story_key, story, f"parked for human: {rationale}")
    if action in DEFERRED_ACTIONS:
        story["triage_deferred_action"] = action
        reason = f"triage ruled {action}, which is not implemented yet; parked for a human"
        _park(plan_name, story_key, story, reason)
        try:
            _notify_user(
                plan_name,
                f"{story_key} triage: {action} – {rationale}",
                event="triage_ruling",
                story_key=story_key,
                **({"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}),
            )
        except Exception as exc:  # noqa: BLE001 - notification must never block the park
            logging.getLogger("pipeline").warning("triage ruling notification failed: %s", type(exc).__name__)
        return "park_for_human"
    if action == "escalate_model":
        try:
            fallback = manifest.get("local_model_fallback")
            if (
                fallback
                and story.get("model") != fallback
                and not story.get("tried_fallback_model")
                and story.get("backend", "local") in _LOCAL_BACKEND_NAMES
            ):
                _escalate_to_local_fallback_model(
                    manifest, plan_name, story_key, fallback
                )
                _notify_escalate_model(
                    plan_name, story_key, story,
                    f"{story_key} triage ruled escalate_model; retrying on "
                    f"fallback model {fallback}.",
                    "model_fallback",
                )
                return "escalate_model"
            if (
                _auto_escalation_enabled()
                and not story.get("escalated")
                and _escalation_target() != (story.get("backend"), story.get("model"))
            ):
                _escalate_to_claude(
                    manifest, plan_name, story_key
                )
                _notify_escalate_model(
                    plan_name, story_key, story,
                    f"{story_key} triage ruled escalate_model; escalating to "
                    f"{_escalation_label()}.",
                    "escalated",
                )
                return "escalate_model"
        except Exception as exc:  # noqa: BLE001 - parks and notifies via _park, reason names the class
            reason = (
                f"escalate_model ruled but ladder exhausted: "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )
            return _park(plan_name, story_key, story, reason)
        # ladder exhausted
        reason = f"escalate_model ruled but ladder exhausted: {rationale}"
        return _park(plan_name, story_key, story, reason)
    if action in NEW_ACTIONS and action in EXECUTORS:
        result = EXECUTORS[action](plan_name, story_key, story, ruling, manifest)
        return result if result != "deferred" else _park(plan_name, story_key, story, f"triage ruled {action}, which is not implemented yet; parked for a human")
    reason = f"unhandled ruling action '{action}': {rationale}"
    return _park(plan_name, story_key, story, reason)

def _record_execution(plan_name, story_key, action, result, mode,
                      prior_status, prior_parked_reason, **extra) -> None:
    """Append an execution-outcome record to the plan's decisions log.

    The record captures what the triage executor did (or would do, in
    ``dry-run`` mode) together with the prior story state it acted on, so every
    autonomous action is explainable and undoable post-hoc.  Later sibling
    stories pass extra fields (e.g. ``children``, acceptance digests) via
    ``extra``; they are merged over the base record.

    The append is wrapped in try/except: an audit write failure must never
    raise out of the executor path.  The warning names only the story key.
    """
    record = {
        "story_key": story_key,
        "question": "failure triage execution",
        "action": action,
        "result": result,
        "mode": mode,
        "children": [],
        "prior_status": prior_status,
        "prior_parked_reason": prior_parked_reason,
        "decided_by": "overlord-triage",
        "decided_at": datetime.now(timezone.utc).isoformat(),
    }
    record.update(extra)
    try:
        _append_decision(plan_name, record)
    except Exception:  # noqa: BLE001 - audit write must never break execution
        logging.getLogger("pipeline").warning(
            "failed to append triage execution record for %s", story_key
        )


def _triage_mode(manifest: dict | None = None) -> str:
    """``execute`` runs the park-class actions; anything else is shadow.

    With a manifest, the plan's ``triage_mode`` setting applies over
    ``PIPELINE_TRIAGE_MODE``.
    """
    legacy = (
        "execute"
        if os.environ.get("PIPELINE_TRIAGE_MODE", "").strip().lower() == "execute"
        else "shadow"
    )
    if manifest is None:
        return legacy
    from .autonomy_settings import effective_triage_mode
    from .ci import context_from_manifest

    return effective_triage_mode(legacy, context_from_manifest(manifest))


def _apply_ruling_for_mode(plan_name, story_key, story, ruling, manifest) -> str:
    """Dispatch a ruling based on the current autonomy mode.

    * ``dry-run`` – the executor is disabled.  The story is left untouched and a
      notification is sent with the recommended action and rationale.
    * ``gated`` or ``full`` – the executor is enabled and the ruling is
      executed via :func:`execute_ruling`.

    In both modes an execution-outcome record is appended to the plan's
    decisions log (see :func:`_record_execution`) with the prior story state
    snapshotted before any mutation.
    """
    # Lazy import to avoid circular dependency
    from .autonomy_settings import effective_autonomy
    from .ci import context_from_manifest
    from . import config as _config

    # Snapshot the prior state BEFORE any executor mutates the story dict.
    prior_status = story.get("status")
    prior_parked_reason = story.get("parked_reason")
    action = ruling.get("action", "unknown")
    if action in NEW_ACTIONS and class_mode(ruling.get("park_class"), _triage_mode(manifest)) == "shadow":
        _notify_user(plan_name, f"{story_key} triage shadow: {action} - {ruling.get('rationale', '')}")
        _record_execution(plan_name, story_key, action, "shadow", "shadow", prior_status, prior_parked_reason)
        return "shadow"
    autonomy = effective_autonomy(_config.PIPELINE_AUTONOMY, context_from_manifest(manifest))
    if autonomy == "dry-run":
        # Notify but do not act
        rationale = ruling.get("rationale", "")
        _notify_user(plan_name, f"{story_key} triage dry-run: {action} – {rationale}")
        _record_execution(plan_name, story_key, action, "dry-run", "dry-run",
                          prior_status, prior_parked_reason)
        return "dry-run"
    # Any other mode – execute the ruling
    result = execute_ruling(plan_name, story_key, story, ruling, manifest)
    extra = {}
    children = story.pop("_split_children", None)
    if children:
        extra["children"] = children
    paths = story.pop("_amended_paths", None)
    if paths:
        extra["amended_paths"] = paths
    # patch_acceptance records itself (it alone knows the prior acceptance
    # digests); pop the sentinel so the ruling is never recorded twice.
    if story.pop("_patch_acceptance_recorded", None):
        return result
    _record_execution(plan_name, story_key, action, result, _config.PIPELINE_AUTONOMY,
                      prior_status, prior_parked_reason, **extra)
    return result


# expose subprocess.run for monkeypatching
globals()["subprocess.run"] = subprocess.run

# ---------------------------------------------------------------------------
# Triage loop‑breaker constants and helpers
# ---------------------------------------------------------------------------
TRIAGE_MAX_ATTEMPTS = 2
TRIAGE_MAX_CREATED_STORIES = 3
# How many sweeps may skip a story whose triage ruling failed open on a
# transient overlord backend error before triage rules on it anyway.
TRIAGE_MAX_TRANSIENT_DEFERRALS = 3

def _coerce_int(value: object, default: int = 0) -> int:
    return value if isinstance(value, int) else default


def triage_allowed(story: dict) -> tuple[bool, str]:
    attempts = _coerce_int(story.get("triage_attempts", 0))
    if attempts < TRIAGE_MAX_ATTEMPTS:
        return True, ""
    return False, f"triage attempts ({attempts}) at or above cap ({TRIAGE_MAX_ATTEMPTS})"


def action_already_tried(story: dict, action: str) -> bool:
    actions = story.get("triage_actions", [])
    if not isinstance(actions, list):
        return False
    return action in actions


def record_triage_attempt(story: dict, action: str) -> None:
    attempts = _coerce_int(story.get("triage_attempts", 0))
    story["triage_attempts"] = attempts + 1
    actions = story.get("triage_actions")
    if not isinstance(actions, list):
        actions = []
        story["triage_actions"] = actions
    if action not in actions:
        actions.append(action)


def plan_triage_budget_exhausted(manifest: dict) -> bool:
    """Ceiling ships together with the loop breaker so the guard can never be forgotten later.
    The actions that create stories (split_story, repo_issue) are deliberately out of scope.
    """
    created = _coerce_int(manifest.get("triage_created_stories", 0))
    return created >= TRIAGE_MAX_CREATED_STORIES

__all__ = [
    "_auto_triage_enabled",
    "_current_suite_state",
    "_current_git_state",
    "TRIAGE_MAX_ATTEMPTS",
    "TRIAGE_MAX_CREATED_STORIES",
    "TRIAGE_MAX_PER_TICK",
    "run_triage_sweep",
    "action_already_tried",
    "collect_triage_evidence",
    "plan_triage_budget_exhausted",
    "record_triage_attempt",
    "execute_ruling",
    "_apply_ruling_for_mode",
    "rule_on_story",
    "triage_allowed",
    "triage_candidates",
    "DEFERRED_ACTIONS",
    ]
def run_triage_sweep(plan_name: str) -> dict:
    if not _auto_triage_enabled():
        return {"ok": True, "skipped": "disabled"}
    try:
        from .server import _store
        manifest = bound_records.get_manifest(_store, plan_name)
        if manifest is None:
            return {"ok": True, "skipped": "no_manifest"}
        if manifest.get("paused"):
            return {"ok": True, "skipped": "plan_paused"}
        initial = copy.deepcopy(manifest)
        candidates = triage_candidates(manifest.get("stories", {}))
        if not candidates:
            return {"ok": True, "triaged": []}
        triaged_keys = []
        actions = {}
        digest_rows = []
        skipped_cap = []
        changed = False
        # Partition BEFORE the per-tick slice: triage_allowed is computed once
        # per candidate, and capped candidates never consume the per-tick
        # budget (a capped story ahead in sort order used to starve actionable
        # candidates on every tick).
        evaluated = []
        for key in candidates:
            allowed, reason = triage_allowed(manifest["stories"][key])
            evaluated.append((key, allowed, reason))
        actionable = [key for key, allowed, _ in evaluated if allowed]
        capped = [(key, reason) for key, allowed, reason in evaluated if not allowed]
        for key, reason in capped:
            story = manifest["stories"][key]
            if story.get("status") == "parked" and (
                str(TRIAGE_MAX_ATTEMPTS) in str(story.get("parked_reason") or "")
                or is_ci_failed_park(story)
                or is_ci_not_started_park(story)
            ):
                # Already parked AND the parked_reason already names the cap, or
                # is a CI park the CI watcher owns: skip silently -- no re-park,
                # no notification, no parked_reason clobber, no manifest write.
                skipped_cap.append(key)
                continue
            _park(plan_name, key, story, reason)
            changed = True
        for key in actionable[:TRIAGE_MAX_PER_TICK]:
            story = manifest["stories"][key]
            if plan_triage_budget_exhausted(manifest):
                _park(plan_name, key, story, "plan triage budget exhausted")
                changed = True
                continue
            try:
                findings = classify_repo_health(story, story.get("worktree") or ".")
            except Exception:  # noqa: BLE001 - classify_repo_health isolates each probe; no findings is the documented absence
                findings = []
            evidence = collect_triage_evidence(story.get("worktree", ""), story, findings)
            if (
                INFRA_FAILURE_LOG_SUBSTRING in evidence
                and _evidence_shows_no_new_commits(evidence)
            ):
                # An unresolved LLM/Ollama transport failure belongs to
                # check_story_status's own infra-failure classifier and resume
                # path (see INFRA_FAILURE_LOG_SUBSTRING's docstring in
                # config.py), not to triage's LLM ruling -- that classifier
                # excludes infra deaths from rework/attempt counters on
                # purpose, and triage has no ruling that does the same. Skip
                # this tick; do not spend a triage attempt or park the story.
                continue
            ruling = rule_on_story(plan_name, key, story, evidence)
            if ruling.get("failed_open") and ruling.get("transient"):
                deferrals = _coerce_int(story.get("triage_transient_deferrals", 0)) + 1
                story["triage_transient_deferrals"] = deferrals
                changed = True
                if deferrals <= TRIAGE_MAX_TRANSIENT_DEFERRALS:
                    # A transport blip on the overlord call is not a ruling:
                    # skip this tick without spending an attempt or parking.
                    continue
            if action_already_tried(story, ruling["action"]):
                ruling = {"action": "park_for_human", "rationale": f"action {ruling['action']} already tried"}
            record_triage_attempt(story, ruling["action"])
            outcome = _apply_ruling_for_mode(plan_name, key, story, ruling, manifest)
            digest_rows.append({"story_key": key, "park_class": ruling.get("park_class", "unknown"), "action": ruling["action"], "outcome": outcome})
            triaged_keys.append(key)
            actions[key] = ruling["action"]
            changed = True
        if changed:
            # Strip the internal patch_acceptance sentinel from every story
            # before the manifest is persisted: it is bookkeeping for
            # _apply_ruling_for_mode, never serialized plan state.
            for s in manifest.get("stories", {}).values():
                if isinstance(s, dict):
                    s.pop("_patch_acceptance_recorded", None)
            if (fresh := bound_records.get_manifest(_store, plan_name)) is None:
                raise FileNotFoundError("plan manifest not found")
            bound_records.put_manifest(
                _store, plan_name, _merge_sweep_changes(fresh, initial, manifest, plan_name)
            )
        if digest := sweep_digest(digest_rows):
            _notify_user(plan_name, digest, event="triage_sweep_summary")
        return {
            "ok": True,
            "triaged": triaged_keys,
            "actions": actions,
            "skipped_cap": skipped_cap,
        }
    except Exception as exc:  # noqa: BLE001 - the sweep never raises into the scheduler
        logging.getLogger("pipeline").warning("triage sweep failed: %s", type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__}

def _auto_triage_enabled() -> bool:
    """Whether the scheduler's failure-triage sweep is enabled.

    Mirrors :func:`pipeline.escalation._auto_escalation_enabled`'s shape so an
    operator who knows one knob knows the other: a truthy value in
    ``("1", "true", "yes", "on")`` enables it, a falsy value in
    ``("0", "false", "no", "off")`` disables it, and any unrecognized value
    fails closed to disabled.

    The one deliberate difference from escalation: escalation falls back to a
    legacy rule (``PIPELINE_BACKEND_DISPATCH == "auto"``) when its flag is
    unset, because that behavior predates the flag and must be preserved.
    Triage has no legacy behavior to preserve, so per CLAUDE.md 'Secure by
    Design / Secure defaults' new features ship disabled and the operator opts
    in: unset means OFF. This knob is independent of both
    ``PIPELINE_BACKEND_DISPATCH`` (dispatch routing) and
    ``PIPELINE_AUTO_ESCALATE`` (the escalation ladder below triage).
    """
    override = os.environ.get("PIPELINE_AUTO_TRIAGE", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    return False


def triage_candidates(stories: dict) -> list[str]:
    """Return the sorted list of story keys the triage sweep should consider.

    A story is a candidate if its ``status`` is ``"parked"``, ``"failed"`` or
    ``"blocked_oracle"``, OR its ``step_cap_streak`` is at or above
    ``STEP_CAP_FALLBACK_THRESHOLD``. A missing or non‑integer
    ``step_cap_streak`` counts as 0, and a story dict with no ``status`` key
    is treated as having no status (never raises).

    A parked/failed story that carries a merge‑gate evidence snapshot
    (``merge_park_evidence``, a dict containing ``"pr_checks"``) is NOT a
    candidate: the merge gate owns that park, not triage. The exclusion is
    keyed on the SNAPSHOT, never on ``parked_reason``: the snapshot is written
    only by the merge gate and is the immutable record of an unrefreshed
    merge‑gate ruling, whereas ``parked_reason`` is a mutable label that the
    per‑tick cap path already overwrote on the damaged stories (so keying on
    the label would leave them eligible). The one exception is a STALE hold:
    once the story's ``merge_parked_at`` timestamp is older than the triage
    grace window (``PIPELINE_TRIAGE_MERGE_HOLD_GRACE_SECONDS``, default
    86400s; fail-secure on a missing/unparseable timestamp), the hold is
    handed to the triage ladder instead of dead-ending forever. The streak
    rule below is unaffected:
    it is checked after this branch, so a story with no snapshot is still
    picked up by the streak rule.

    ``interrupted`` is deliberately NOT a trigger by itself: it is already in
    the scheduler's ready list (``("todo", "interrupted", "changes_requested")``)
    and auto‑resumes on the next tick, so triaging it would fire continuously
    during normal operation. The step‑cap STREAK is the interrupted‑adjacent
    signal worth acting on, and it is a streak, not a single interrupt.

    The result is ``sorted(...)`` so the sweep is deterministic.
    """
    candidates = []
    for key, story in stories.items():
        status = story.get("status")
        if status in ("parked", "failed", "blocked_oracle"):
            evidence = story.get("merge_park_evidence")
            if isinstance(evidence, dict) and "pr_checks" in evidence:
                # A CI failure after approval is not a hold: act on it now.
                if is_ci_failed_park(story) or _merge_hold_is_stale(story):
                    # G5: a merge-gate hold untouched longer than the grace
                    # window is handed to the triage ladder instead of
                    # dead-ending forever.
                    candidates.append(key)
                    continue
                # merge‑gate‑owned park; the merge gate owns it, not triage
                continue
            candidates.append(key)
            continue
        streak = story.get("step_cap_streak", 0)
        if not isinstance(streak, int):
            streak = 0
        if streak >= STEP_CAP_FALLBACK_THRESHOLD:
            candidates.append(key)
    return sorted(candidates)

# ---------------------------------------------------------------------------
# Helper: run the real test suite against the worktree's CURRENT HEAD
# ---------------------------------------------------------------------------

def _scoped_suite_cmd(story: dict | None) -> list | None:
    """The argv the story's last scoped gate ran, when it is scoped with graded targets."""
    if not story or not is_scoped(story) or not (story.get("test_scope_grade") or {}).get("targets"):
        return None
    cmd = (story.get("last_test_check") or {}).get("cmd")
    return cmd if isinstance(cmd, list) and cmd else None


def _current_suite_state(worktree: str, story: dict | None = None) -> str:
    """Run the REAL test suite against the worktree's CURRENT HEAD.

    This runs the full test suite against the worktree's current HEAD (unlike
    :func:`collect_failure_evidence`, which only reads cached/stale state) and
    is the fix for the gap found live on story 30e5f9fc-3681-40db-ae54-dd95387dd1e7,
    where a story sat parked with an already‑passing suite because nothing
    ever re‑checked. A scoped story (see :func:`_scoped_suite_cmd`) runs the
    scoped argv its gate recorded instead. Never raises. Fails open to ``""`` (silence) on any problem - silence preserves today's behavior exactly, it never asserts something false.
    """
    if not worktree:
        return ""
    raw_timeout = os.environ.get("PIPELINE_TRIAGE_SUITE_TIMEOUT", "").strip()
    try:
        timeout_s = int(raw_timeout)
    except (TypeError, ValueError):
        timeout_s = 240
    if timeout_s <= 0:
        return ""
    try:
        test_dir, test_cmd = detect_test_command(Path(worktree))
        scoped = _scoped_suite_cmd(story)
        test_cmd = scoped or test_cmd
        if not test_cmd:
            return ""
        label, pass_verb, fail_verb = ("scoped test targets", "PASS", "FAIL") if scoped else ("full test suite", "PASSES", "FAILS")
        with _heavy_lock() if _is_heavy(test_cmd) else nullcontext():
            r = globals()["subprocess.run"](
                tenant_exec.wrap(test_cmd, cwd=str(test_dir), kind="test"),
                cwd=test_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
            )
        if r.returncode == 0:
            return f"CURRENT STATE: {label} {pass_verb} at the worktree's current HEAD."
        if r.returncode == 5:
            return ""
        return f"CURRENT STATE: {label} {fail_verb} at the worktree's current HEAD (rc={r.returncode}):\n{(r.stdout + r.stderr)[-500:]}"
    except Exception as exc:  # noqa: BLE001 - fail open to silence
        logging.getLogger("pipeline").warning("triage suite state unavailable: %s", type(exc).__name__)
        return ""

def _current_git_state(worktree: str, story: dict) -> str:
    """Return the live ``GIT STATE:`` section plus a ``CHANGED FILES`` list.

    Fail-open, never raises: a falsy or non-string ``worktree`` returns ``""``
    immediately, and if the underlying git-state probe fails as a whole the
    result is ``""`` (silence), exactly as before this section existed.

    The changed-files section is purely ADDITIVE. It names every path the
    branch changed vs the base ref using git's own ``--name-status`` letters
    (``A``/``M``/``D``/``R100``), so a reader can never mistake an ADDED file
    for an edited pre-existing one -- the WAP-9 false accusation, where the
    overlord read the old block and concluded the branch had "edited a
    pre-existing test assertion" for a test that exists only in the branch's
    own new file. The header is emitted even when the list is empty or
    unavailable, so an absent section is never read as "no changes".

    The list is bounded to 50 paths (plus an ``... and N more`` line) because
    :func:`collect_triage_evidence` truncates the whole block at ``limit=8000``.
    """
    if not isinstance(worktree, str) or not worktree:
        return ""
    block = _current_git_state_impl(worktree, story)
    if not block:
        return ""
    hint = ""
    try:
        # Lazy import: pipeline.server imports this module at module level, so
        # a module-level import here would be circular.
        from .server import _default_branch

        hint = _default_branch()
    except Exception as exc:  # noqa: BLE001 - the hint is optional
        logging.getLogger("pipeline").debug("triage default branch hint unavailable: %s", type(exc).__name__)
        hint = ""
    # Resolve in the worktree's own repo: the server's answer need not describe
    # it, and a base that does not exist here makes the diff unavailable.
    base = _resolve_base_branch(Path(worktree), hint)
    header = f"CHANGED FILES vs {base or hint}:"
    try:
        if not base:
            return block + "\n" + header + "\n(unavailable)"
        r = globals()["subprocess.run"](
            ["git", "diff", "--name-status", f"{base}...HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if r.returncode != 0:
            return block + "\n" + header + "\n(unavailable)"
        entries = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
        if not entries:
            return block + "\n" + header + "\n(none)"
        section = [header, *entries[:50]]
        if len(entries) > 50:
            section.append(f"... and {len(entries) - 50} more")
        return block + "\n" + "\n".join(section)
    except Exception as exc:  # noqa: BLE001 - fail open to an "(unavailable)" section
        logging.getLogger("pipeline").warning("triage changed-files diff unavailable: %s", type(exc).__name__)
        return block + "\n" + header + "\n(unavailable)"


def _current_git_state_impl(worktree: str, story: dict) -> str:
    """Return a live ``GIT STATE:`` section for the story's worktree.

    Mirrors :func:`_current_suite_state`'s fail-open shape: an empty or
    non-string ``worktree`` returns ``""`` immediately (no subprocess is
    spawned), and ANY exception — from the HEAD probe, the base-branch
    resolver or the new-commits helper — returns ``""``. The function never
    raises.

    It reports three facts the overlord must never have to guess from stale
    ``parked_reason`` text (21 of 34 historical parked stories were parked on
    a now-stale "no new commits vs master" reason that live git state
    contradicted):

      (1) the worktree's current HEAD sha;
      (2) whether the story's branch has NEW COMMITS vs the base branch, via
          :func:`pipeline.git_ops._worktree_new_commits`, which resolves the
          base branch in the worktree's own repo starting from
          :func:`pipeline.server._default_branch`'s answer. If no base branch
          resolves there, that fact is reported rather than guessing a name;
      (3) the story's ``pr_url``, when present.
    """
    if not isinstance(worktree, str) or not worktree:
        return ""
    try:
        r = globals()["subprocess.run"](
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        head_sha = (r.stdout or "").strip()
        lines = [f"GIT STATE: HEAD {head_sha}" if head_sha else "GIT STATE: HEAD unknown"]
        base = ""
        try:
            # Lazy import: pipeline.server imports this module at module
            # level, so a module-level import here would be circular.
            from .server import _default_branch

            base = _default_branch()
        except Exception as exc:  # noqa: BLE001 - an unresolved base is reported below
            logging.getLogger("pipeline").debug("triage default branch unavailable: %s", type(exc).__name__)
            base = ""
        if base:
            state, resolved = _worktree_new_commits(
                Path(worktree), str(story.get("story_key") or story.get("key") or ""), base,
                **recorded_kwargs(story),
            )
            if state == "unknown":
                lines.append(
                    f"BASE BRANCH {base} UNRESOLVED in this worktree; "
                    "new-commits check INCONCLUSIVE"
                )
            else:
                lines.append(
                    f"BRANCH HAS NEW COMMITS vs {resolved}: yes"
                    if state == "yes"
                    else f"BRANCH HAS NO NEW COMMITS vs {resolved} (0 new commits beyond base)"
                )
        else:
            lines.append("base branch unresolved; new-commits check skipped")
        pr_url = story.get("pr_url")
        if pr_url:
            lines.append(f"PR: {pr_url}")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 - fail open to silence
        logging.getLogger("pipeline").warning("triage git state unavailable: %s", type(exc).__name__)
        return ""


def _evidence_shows_no_new_commits(evidence: str) -> bool:
    """True iff collect_triage_evidence's git-state section reports the
    branch has zero commits beyond base (see _current_git_state_impl).

    An INCONCLUSIVE section — no base branch resolved in the worktree, so
    nothing was compared — is not that fact, and must never be read as one.
    """
    if "INCONCLUSIVE" in evidence:
        return False
    return "0 new commits" in evidence or "NO NEW COMMITS" in evidence

# ---------------------------------------------------------------------------
# Main triage evidence collection
# ---------------------------------------------------------------------------

def collect_triage_evidence(worktree: str, story: dict, findings: list | None = None, limit: int = 8000) -> str:
    triage_question = f"TRIAGE QUESTION: this story is terminal (status={story.get('status', '?')}). Decide what to do about it."
    story_state = "\n".join(
        f"{k}: {story.get(k, '-') }"
        for k in [
            "status",
            "parked_reason",
            "scope_conflict",
            "backend",
            "model",
            "dispatched_model",
            "escalated",
            "risk",
            "persona",
            "dispatch_attempts",
            "rework_attempts",
            "review_inconclusive_count",
            "step_cap_streak",
            "merge_attempts",
            "triage_attempts",
            "triage_actions",
        ]
    )
    # Section (b2) – current suite state: a LIVE check against the
    # worktree's current HEAD, not cached/stale state (see
    # _current_suite_state's docstring for why this exists).
    current_state_section = ""
    try:
        current_state_section = _current_suite_state(worktree, story)
    except Exception as exc:  # noqa: BLE001 - evidence section is best-effort
        logging.getLogger("pipeline").warning("triage suite state section failed: %s", type(exc).__name__)
        current_state_section = ""
    # Section (b3) – live git state: HEAD sha, new-commits-vs-base and the
    # story's pr_url. 21 of 34 historical parked stories were parked on a
    # now-stale "no new commits vs master" reason that live git state
    # contradicted, so the overlord gets the live facts alongside the
    # (possibly stale) parked_reason text.
    git_state_section = ""
    try:
        git_state_section = _current_git_state(worktree, story)
    except Exception as exc:  # noqa: BLE001 - evidence section is best-effort
        logging.getLogger("pipeline").warning("triage git state section failed: %s", type(exc).__name__)
        git_state_section = ""
    # Section (c) – repo‑health findings
    findings_section = ""
    if findings:
        try:
            findings_section = format_findings(findings)
        except Exception as exc:  # noqa: BLE001 - evidence section is best-effort
            logging.getLogger("pipeline").warning("triage findings section failed: %s", type(exc).__name__)
            findings_section = ""
    # Compute the length of the fixed sections
    fixed_parts = [triage_question, "STORY STATE:\n" + story_state]
    if current_state_section:
        fixed_parts.append(current_state_section)
    if git_state_section:
        fixed_parts.append(git_state_section)
    if findings_section:
        fixed_parts.append(findings_section)
    fixed_text = "\n".join(fixed_parts)
    remaining = max(0, limit - len(fixed_text))
    try:
        failure_evidence = collect_failure_evidence(worktree, story, limit=remaining)
    except Exception as exc:  # noqa: BLE001 - evidence section is best-effort
        logging.getLogger("pipeline").warning("triage failure evidence failed: %s", type(exc).__name__)
        failure_evidence = ""
    if failure_evidence:
        result = (fixed_text + "\n" + failure_evidence)[:limit]
    else:
        result = fixed_text[:limit]
    return result + _own_test_failure_section(worktree, story)


def _own_test_failure_section(worktree: str, story: dict) -> str:
    """The failing-test evidence block for an ``own_test_failure`` park, appended after the cap.

    Fail-open: any error yields no section.
    """
    try:
        check = story.get("last_test_check")
        output = check.get("stdout_tail") if isinstance(check, dict) else None
        park = classify_park(story, with_lint_evidence(story, {"test_output": output}))
        if park.name != "own_test_failure" or not worktree:
            return ""
        base = _resolve_base_branch(Path(worktree), "master") or "origin/HEAD"
        block = test_failure_evidence({**story, "worktree": worktree}, park.facts["failing_ids"], output or "", base=base)
        history = story.get("triage_diagnosis")
        ids = sorted(park.facts["failing_ids"])
        repeat = any(isinstance(h, dict) and h.get("failing_ids") == ids for h in history) if isinstance(history, list) else False
        if not block:
            return ""
        return "\n" + block + f"\nPRIOR REBRIEF FOR THE SAME FAILING TESTS: {'yes' if repeat else 'no'}"
    except Exception as exc:  # noqa: BLE001 - evidence section is best-effort
        logging.getLogger("pipeline").warning("triage test failure evidence failed: %s", type(exc).__name__)
        return ""

# ---------------------------------------------------------------------------
# Rule on story – the core triage decision logic
# ---------------------------------------------------------------------------

def rule_on_story(plan_name: str, story_key: str, story: dict, evidence: str) -> dict:
    """Return a ruling for a terminal story.

    The function builds a prompt consisting of the policy text, a triage framing
    that states the story is terminal and asks what to do about it, the supplied
    evidence, and a closing instruction to rule now using the output contract
    exactly, including the ACTION field, and to choose the honest action even if
    it is one the pipeline cannot execute yet.

    The function is fail‑open: any exception during policy load, overlord call
    or parsing results in a default ruling that parks the story for a human
    and logs a warning containing only the exception type.
    """
    stage = "policy"
    check = story.get("last_test_check")
    park = classify_park(story, with_lint_evidence(story, {"test_output": check.get("stdout_tail") if isinstance(check, dict) else None}))
    park_lines = f"OBSERVED PARK CLASS: {park.name} facts={json.dumps(park.facts, sort_keys=True, default=str)}\nALLOWED ACTIONS: {', '.join(sorted(ALLOWED_ACTIONS[park.name]))}\n"
    try:
        policy, (ctx_block, ctx_digests) = _load_policy(), overlord_context(plan_name, story_key, "triage")
        # Build prompt
        prompt = f"{policy}{ctx_block}\nTRIAGE QUESTION: this story is terminal (status={story.get('status', '?')}). Decide what to do about it.\nEVIDENCE:\n{evidence}\n{park_lines}Please respond with the following format:\nRULING: ...\nTIER: ...\nRISK: ...\nRATIONALE: ...\nNOTIFY_USER: yes/no\nDIAGNOSIS: ... (optional; for ACTION rebrief, at most two plain sentences)\nACTION: ..."
        if park.name == "own_test_failure":
            prompt += OWN_TEST_FAILURE_GUIDANCE
        stage = "overlord"
        # Call overlord
        raw = _invoke_overlord(prompt, plan_role_config=_plan_role_config(plan_name))
        stage = "parse"
        # Parse ruling
        ruling = _parse_ruling(raw or "")
        diagnosis = parse_diagnosis(raw or "")
        if diagnosis is not None:
            ruling["diagnosis"] = diagnosis
    except Exception as exc:  # pragma: no cover - fail open
        ruling = {
            "ruling": "",
            "tier": "",
            "risk": "",
            "rationale": f"triage failed open at {stage}: {type(exc).__name__}",
            "notify_user": True,
            "action": "park_for_human",
            "failed_open": True,
            "failed_stage": stage,
            "transient": _is_transient_backend_exception(exc),
        }
        logging.getLogger("pipeline").warning(
            "triage failed open for story %s in plan %s at stage %s: %s (correlation_id=%s)",
            story_key,
            plan_name,
            stage,
            _exception_type_chain(exc),
            story.get("correlation_id") or "-",
        )
    else:
        ruling["failed_open"] = False
        if not check_ruling_allowed(park, ruling["action"]):
            ruling["rationale"] = f"action {ruling['action']} not allowed for park class {park.name}"
            ruling["action"] = "park_for_human"
    ruling["park_class"] = park.name
    # Append decision record
    record = {
        "story_key": story_key,
        "question": "failure triage",
        **ruling,
        "reason_key": reason_key(story),
        "input": ruling_input(evidence=prompt[len(policy) + len(ctx_block):] if stage != "policy" else evidence, prompt=prompt if stage != "policy" else None, policy=policy if stage != "policy" else None, context_digests=ctx_digests if stage != "policy" else None, park_class=park.name, plan_role_config=_plan_role_config(plan_name)),
        "decided_by": "overlord-triage",
        "decided_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _append_decision(plan_name, record)
    except Exception:  # pragma: no cover - persistence failure should not crash
        logging.getLogger("pipeline").warning("Failed to append decision for story %s", story_key)
    return ruling
