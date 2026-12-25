"""Liveness phases of check_story_status: is the dispatched agent still running,
and if it is gone without output, is that a failed launch?

Extracted verbatim from pipeline/story_status.py (behavior-preserving move).
Each phase returns a finished result dictionary, or None meaning "continue".
"""

import copy
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import (
    bound_records,
    persistence,
    process_liveness,
    server_bindings,
    worktree_files,
)
from .config import STEP_CAP_FALLBACK_THRESHOLD
from .detached_grade import _GRADE_PID_FIELD
from .manifest_revision import StaleManifestError
from .story_fields import merge_into_fresh_manifest
from .story_status_authz import record_watchdog_stop

logger = logging.getLogger("pipeline")


def check_process_liveness(
    plan_name: str, story_key: str, story: dict[str, Any], manifest: dict[str, Any], pid: int
) -> dict[str, Any] | None:
    """Return the running/watchdog result while the agent process is alive, else None.

    An agent recorded by another instance counts as running here: it is never
    probed locally, and a zombie or missing local pid is not evidence of it.
    """
    if process_liveness.owner_state(pid, story.get("pid_instance")) is process_liveness.Owner.GONE:
        return None
    return _alive_result(plan_name, story_key, story, manifest, pid)


def _alive_result(
    plan_name: str, story_key: str, story: dict[str, Any], manifest: dict[str, Any], pid: int
) -> dict[str, Any]:
    dispatched_at = story.get("dispatched_at")
    if dispatched_at is None:
        return {"status": "running", "pid": pid}
    elapsed = (datetime.now(UTC) - datetime.fromisoformat(dispatched_at)).total_seconds()
    # Determine if activity is stale
    signals = server_bindings.server().collect_story_wedge_signals(plan_name, story_key, story)
    activity_age = signals.get("activity_age_seconds")
    # A redispatch reuses the worktree, so agent.log can carry an
    # mtime from a PREVIOUS attempt far older than this dispatch.
    # Activity cannot be staler than the dispatch that produced
    # it: clamp to `elapsed` so a freshly launched agent is never
    # killed before it has had a chance to write. Fires only
    # once THIS dispatch has itself been quiet past the
    # threshold.
    if activity_age is not None:
        activity_age = min(activity_age, elapsed)
    watchdog_summary = None
    dispatch_error = None
    if activity_age is not None and activity_age > server_bindings.server().DISPATCH_STALE_ACTIVITY_SECONDS:
        watchdog_summary = (
            f"Dispatch watchdog: no activity for {activity_age:.0f}s "
            f"(stale-activity watchdog); elapsed {elapsed:.0f}s; "
            f"process terminated."
        )
        dispatch_error = (
            f"watchdog killed after {activity_age:.0f}s with no activity"
        )
    # Fallback to wall-clock watchdog if activity is unknown or not stale
    elif activity_age is None and elapsed > server_bindings.server().DISPATCH_WATCHDOG_SECONDS:
        watchdog_summary = (
            f"Dispatch watchdog: no completion after {elapsed:.0f}s; process terminated."
        )
        dispatch_error = (
            f"watchdog killed after {elapsed:.0f}s with no completion"
        )
    if watchdog_summary is None:
        # No watchdog trigger
        return {"status": "running", "pid": pid}
    return _watchdog_kill(
        plan_name, story_key, story, manifest, pid, watchdog_summary, dispatch_error
    )


def _watchdog_kill(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    manifest: dict[str, Any],
    pid: int,
    watchdog_summary: str,
    dispatch_error: str | None,
) -> dict[str, Any]:
    # An agent recorded by another instance is not ours to terminate, and its
    # idle time is read from this host's files, so it is never watchdog-killed.
    if process_liveness.owner_state(pid, story.get("pid_instance")) is process_liveness.Owner.ELSEWHERE:
        return {"status": "running", "pid": pid}
    # OA2-03: every termination path must increment a counter
    # that participates in a streak/cap, or a story that keeps
    # hanging resumes the same struggling model forever.
    # Increment BEFORE the checkpoint so the persisted state
    # carries the new value - incrementing after would lag by
    # one kill and the threshold escalation would never fire.
    story_at_entry = copy.deepcopy(story)
    story["watchdog_streak"] = story.get("watchdog_streak", 0) + 1
    stale: StaleManifestError | None = None
    try:
        server_bindings.server()._terminate_and_checkpoint(
            manifest,
            plan_name,
            story_key,
            story,
            pid=pid,
            step="dispatch_watchdog_timeout",
            summary=watchdog_summary,
        )
    except StaleManifestError as exc:
        # The agent is stopped but the save of the copy read before the stop
        # was refused: another writer changed the plan meanwhile. Record the
        # stop on the plan as it is now, then pass the refusal on (below) so
        # the caller drops its out-of-date copy.
        if story.get("status") != "interrupted":
            raise
        story["dispatch_error"] = dispatch_error
        if not _record_stop_on_changed_plan(plan_name, story_key, story, story_at_entry):
            raise
        stale = exc
    record_watchdog_stop(plan_name, story_key)
    persistence._notify_user(
        plan_name,
        f"{story_key} killed by the dispatch watchdog; the "
        f"re-dispatch counts as a rework cycle.",
        story_key=story_key,
        severity="warning",
        event="dispatch_watchdog_timeout",
        **({"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}),
    )
    if stale is not None:
        raise stale
    server_bindings.server()._rebrief_step_cap_struggle(
        story, str(Path(story["worktree"])),
        plan_role_config=manifest.get("role_config"),
        plan_name=plan_name,
        story_key=story_key)
    story["dispatch_error"] = dispatch_error
    escalated = _watchdog_model_fallback(plan_name, story_key, story, manifest, pid)
    if escalated is not None:
        return escalated
    bound_records.put_manifest(server_bindings.server()._store, plan_name, manifest)
    return {
        "status": "interrupted",
        "pid": pid,
        "watchdog_killed": True,
    }


#: The stop is recorded on a changed plan only while these still name the
#: dispatch that was stopped. A story an operator finished, parked or reset
#: meanwhile, or one that was re-ingested, keeps what that writer stored.
_SAME_DISPATCH_FIELDS = ("status", "pid", "pid_instance", "dispatched_at")


def _record_stop_on_changed_plan(
    plan_name: str, story_key: str, story: dict[str, Any], story_at_entry: dict[str, Any]
) -> bool:
    """Save what the stop changed on the story onto the plan as it is now.

    Read, compared and saved inside one store transaction, so the other writer
    cannot change the plan again in between. Only the fields the stop changed
    are written. The re-brief and the model switch are left out: both rewrite
    fields (the brief, the model) the other writer may just have changed; the
    streak is saved, so a story that hangs again still escalates. Returns
    whether the stop was recorded; a reason it was not is logged.
    """
    from .concurrency import command_lock_wait_seconds

    store = server_bindings.server()._store
    fields = {"plan": plan_name, "story": story_key}
    with store.transaction(plan_name, command_lock_wait_seconds()) as acquired:
        if not acquired:
            logger.error("watchdog stop not recorded: the plan stayed busy", extra=fields)
            return False
        try:
            fresh = store.get_manifest(plan_name)
        except FileNotFoundError:
            fresh = None
        current = ((fresh or {}).get("stories") or {}).get(story_key)
        if not isinstance(current, dict) or any(
            current.get(name) != story_at_entry.get(name) for name in _SAME_DISPATCH_FIELDS
        ):
            logger.warning(
                "watchdog stop not recorded: the story changed while its agent was stopped",
                extra=fields,
            )
            return False
        merged = merge_into_fresh_manifest(
            store, plan_name, story_key, story, story_at_entry=story_at_entry
        )
        if merged is None:
            logger.warning(
                "watchdog stop not recorded: the story changed while its agent was stopped",
                extra=fields,
            )
            return False
        bound_records.put_manifest(server_bindings.server()._store, plan_name, merged)
    logger.warning(
        "watchdog stop recorded on a plan that changed meanwhile; re-brief and model switch skipped",
        extra={**fields, "watchdog_streak": story.get("watchdog_streak")},
    )
    return True


def _watchdog_model_fallback(
    plan_name: str, story_key: str, story: dict[str, Any], manifest: dict[str, Any], pid: int
) -> dict[str, Any] | None:
    """Switch model or escalate once the watchdog streak hits the threshold.

    Returns the escalated result (manifest already written) when the story was
    escalated to Claude, else None.
    """
    # OA2-03 convergence: at the threshold, stop resuming the
    # same struggling local model. Produce the SAME
    # fallback/escalation signal the step-cap streak path
    # produces at STEP_CAP_FALLBACK_THRESHOLD - a plain resume
    # here would let a story that keeps hanging loop forever.
    # The counter is deliberately NOT reset on this path: a
    # later kill must keep escalating, not restart the count.
    fallback_model = manifest.get("local_model_fallback")
    current_model = story.get("dispatched_model") or story.get("model")
    if story["watchdog_streak"] < STEP_CAP_FALLBACK_THRESHOLD:
        return None
    if (
        fallback_model
        and current_model != fallback_model
        and story.get("backend", "local") in server_bindings.server()._LOCAL_BACKEND_NAMES
    ):
        story["model"] = fallback_model
        persistence._notify_user(
            plan_name,
            f"{story_key} hit the watchdog kill {STEP_CAP_FALLBACK_THRESHOLD}x "
            f"on {current_model}; switching to fallback model "
            f"{fallback_model} for the next resume.",
            story_key=story_key,
            event="model_fallback",
            **({"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}),
        )
        return None
    if (
        not fallback_model
        and server_bindings.server()._auto_escalation_enabled()
        and story.get("backend", "local") in server_bindings.server()._LOCAL_BACKEND_NAMES
        and not story.get("escalated")
        and server_bindings.server()._escalation_target() != (story.get("backend"), story.get("model"))
    ):
        server_bindings.server()._escalate_to_claude(manifest, plan_name, story_key)
        persistence._notify_user(
            plan_name,
            f"{story_key} hit the watchdog kill {STEP_CAP_FALLBACK_THRESHOLD}x "
            f"on {current_model}; escalating to {server_bindings.server()._escalation_label()} (no "
            f"local_model_fallback configured).",
            story_key=story_key,
            event="escalated",
            **({"correlation_id": story["correlation_id"]} if story.get("correlation_id") else {}),
        )
        bound_records.put_manifest(server_bindings.server()._store, plan_name, manifest)
        return {
            "status": "todo",
            "reason": "step_cap_escalated_to_claude",
            "pid": pid,
        }
    return None


def check_worktree_lost(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    manifest: dict[str, Any],
    pid: int,
    worktree: Any,
) -> dict[str, Any] | None:
    """Hand a story whose worktree is not on this host to resume; None otherwise.

    Called once the agent is judged not running. The story keeps its place:
    dispatch_attempts, pid and pid_instance are untouched, and the next dispatch
    resumes from the story's branch or starts again from the default branch. A
    probe error is doubt, so the story is not treated as lost.
    """
    try:
        if _worktree_present(worktree):
            return None
    except OSError:
        return None
    story["status"] = "interrupted"
    persistence._notify_user(
        plan_name,
        f"{story_key} working copy is not on this host; the story will resume "
        f"from its branch, or start again from the default branch.",
        story_key=story_key,
        severity="warning",
        event="story_worktree_lost",
        dedup_key=f"story_worktree_lost:{story_key}",
    )
    logger.warning(
        "story worktree missing; story handed to resume",
        extra={"plan": plan_name, "story_key": story_key},
    )
    return {"status": "interrupted", "pid": pid, "reason": "worktree_lost"}


def check_agent_lost(
    plan_name: str, story_key: str, story: dict[str, Any], pid: int
) -> dict[str, Any] | None:
    """Hand a story whose agent died with another instance to resume; None otherwise.

    Called once the agent is judged gone. The agent was running on an instance
    that has since stopped, so its work is unfinished and the story is not
    graded. Only an in-progress story with no detached grade started qualifies,
    and only when the recorded pid belongs to another instance. A record of this
    instance, or with no instance, is left to the grade as before.

    The story keeps its place: dispatch_attempts, streaks, pid, pid_instance and
    the worktree are untouched, and uncommitted files stay for the resume. An
    agent that finished in the last moments before the stop, with no grade yet
    started, is also resumed; its next run finds the work done and ends.
    """
    if story.get("status") != "in_progress" or _GRADE_PID_FIELD in story:
        return None
    if process_liveness.may_signal(story.get("pid_instance")):
        return None
    story["status"] = "interrupted"
    persistence._notify_user(
        plan_name,
        f"{story_key} lost its agent when the pipeline instance running it stopped; "
        "the story will resume from its working copy.",
        story_key=story_key,
        severity="warning",
        event="story_agent_lost",
        dedup_key=f"story_agent_lost:{story_key}",
    )
    logger.warning(
        "story agent lost with its instance; story handed to resume",
        extra={"plan": plan_name, "story_key": story_key},
    )
    return {"status": "interrupted", "pid": pid, "reason": "agent_lost"}


def _worktree_present(worktree: Any) -> bool:
    """True only for a real directory; a symlink to one does not count."""
    if not isinstance(worktree, str) or not worktree:
        return False
    path = Path(worktree)
    if path.is_symlink():
        return False
    return path.is_dir()


def check_empty_launch_log(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    manifest: dict[str, Any],
    pid: int,
    agent_log: Path,
) -> dict[str, Any] | None:
    """Handle an agent whose log is still empty: running within the grace
    window, a counted failed launch after it. Returns None when the log has
    output and the caller should keep checking.
    """
    try:
        log_stat = worktree_files.stat_regular(agent_log.parent, agent_log.name)
    except OSError:
        return None
    if log_stat.st_size != 0:
        return None
    # Empty log within the startup grace window means the agent is alive
    # and bootstrapping - its first print() hasn't flushed yet, especially
    # when queued on Ollama's -np 1 worker behind another request. The
    # PID-alive check above already passed, so trust that and don't burn
    # dispatch_attempts on a process that's just slow to print. After the
    # grace window elapses with the log still empty, the agent is
    # presumed genuinely dead (failed launch) and we count it.
    log_age = time.time() - log_stat.st_mtime
    if log_age < server_bindings.server().DISPATCH_STARTUP_GRACE_SECONDS:
        return {"status": "running", "pid": pid}
    # The agent process exited without ever writing a byte of output -
    # a failed launch, not a real attempt. Running tests against the
    # untouched worktree would just record a misleading "failed" for
    # work that was never tried. Within the dispatch error budget we keep
    # it "interrupted" (dispatch-eligible like "todo", so the next tick
    # retries it); once the budget is spent, a launch that never works
    # becomes a terminal "failed" so it stops looping forever.
    attempts = story.get("dispatch_attempts", 0) + 1
    story["dispatch_attempts"] = attempts
    if attempts >= server_bindings.server().DISPATCH_MAX_ATTEMPTS:
        story["status"] = "failed"
        story["dispatch_error"] = (
            f"agent produced no output in {attempts} launch attempts"
        )
        persistence._notify_user(
            plan_name,
            f"{story_key} failed to launch {attempts}x; "
            f"giving up - needs human intervention.",
        )
        bound_records.put_manifest(server_bindings.server()._store, plan_name, manifest)
        return {"status": "failed", "pid": pid}
    story["status"] = "interrupted"
    bound_records.put_manifest(server_bindings.server()._store, plan_name, manifest)
    return {"status": "interrupted", "pid": pid}
