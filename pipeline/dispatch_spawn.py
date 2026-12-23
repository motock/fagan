"""Process-spawn phase carved out of ``pipeline.dispatch``.

Holds the tail of ``_dispatch_story_impl``: the pre-spawn fence, the launch of
the agent subprocess with the correlation env staged, and the bookkeeping that
records the pid, dispatch timestamp and dispatched instructions on the story.

The caller holds ``_plan_lock`` and the manifest write happens here at the
same point relative to the launch as before; nothing here touches the lock.
Names tests patch on ``pipeline.dispatch`` are reached through that module at
call time.
"""

import logging
import os
import signal
from pathlib import Path
from typing import Any

from . import agent_callback_launch, agent_callback_token, process_tree
from . import instance as instance_identity
from .manifest_revision import StaleManifestError

# The story fields a launch records once the agent is running.
_LAUNCH_FIELDS = (
    "status",
    "pid",
    "pid_instance",
    "dispatched_at",
    "worktree",
    "log",
    "dispatched_model",
    "persona_provenance",
    "_dispatched_agent_instructions",
    agent_callback_token.STORY_FIELD,
)
_LAUNCH_SAVE_ATTEMPTS = 3


def _save_launch_record(
    store: Any,
    plan_name: str,
    story_key: str,
    manifest: dict[str, Any],
    launch_fields: dict[str, Any],
    pid: int,
    *,
    correlation_id: str | None = None,
) -> None:
    """Write the launched story's in_progress fields, re-reading when the plan changed under the launch.

    The agent is already running here, so a refusal cannot be reported as an
    ordinary dispatch failure: the story would stay ``todo`` while the agent
    works. Each retry re-reads the stored copy and applies only this story's
    launch fields. After the last refusal the agent is stopped and the refusal
    is re-raised, so the tick abandons and the next tick re-reads.
    """
    from . import bound_records

    refusal: StaleManifestError | None = None
    for _ in range(_LAUNCH_SAVE_ATTEMPTS):
        story = manifest.get("stories", {}).get(story_key)
        if story is None:
            break
        story.pop("conflict_handoff", None)
        # A re-read copy may still hold an older attempt's callback record; this launch's
        # fields replace it, and a launch with no record leaves none behind.
        story.pop(agent_callback_token.STORY_FIELD, None)
        story.update(launch_fields)
        try:
            bound_records.put_manifest(store, plan_name, manifest)
            return
        except StaleManifestError as caught:
            refusal = caught
        manifest = bound_records.get_manifest(store, plan_name) or {}
    logging.getLogger("pipeline").error(
        "launched agent for story %s of plan %s could not record in_progress after %d attempts; stopping it",
        story_key,
        plan_name,
        _LAUNCH_SAVE_ATTEMPTS,
    )
    _stop_launched_agent(
        pid,
        correlation_id=correlation_id,
        worktree=launch_fields.get("worktree"),
    )
    raise refusal or StaleManifestError(plan_name, None, None)


def _stop_launched_agent(
    pid: int, *, correlation_id: str | None = None, worktree: str | None = None,
) -> None:
    """Terminate the agent that was launched for a story whose in_progress record could not be saved.

    The agent's children and detached processes go with it (see process_tree).
    """
    tree = process_tree.snapshot(pid, correlation_id, worktree)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    process_tree.stop(tree)


def spawn_agent(
    plan_name: str,
    story_key: str,
    story: dict[str, Any],
    manifest: dict[str, Any],
    branch: str,
    worktree_path: Path,
    log_path: Path,
    dispatch_backend: str,
    dispatch_kwargs: dict[str, Any],
    *,
    spec_model: str,
    persona_provenance: dict[str, Any] | None,
    executor_is_resume: bool,
) -> dict[str, Any]:
    """Launch the agent, record the dispatch and return the result dictionary."""
    from . import dispatch as _home

    # W4-logging slice: hand the agent subprocess the story's correlation
    # ID so its agent.log lines join the orchestrator's events; the drivers
    # build the child env from os.environ at launch time
    # (app/backend_ollama.py's `{**os.environ, ...}` and
    # app/backend_claude.py's _first_party_claude_env), so the var is
    # staged in os.environ for exactly this synchronous launch call and
    # restored afterwards; dispatches are serialized per plan by the plan
    # flock, so no concurrent launch of the same plan observes a torn value.
    # Pre-spawn fence: every slow phase above is done, so re-check for
    # positive evidence that this dispatch must not launch an agent - the
    # worker was abandoned by the scheduler's watchdog, another live
    # process now owns the lease, or the story already reached a terminal
    # status. Two agents in one worktree is the documented cause of
    # zero-output deaths; missing evidence never withholds the spawn.
    fence_error = _home.executor_fence(plan_name, story_key, _home._store)
    if fence_error is not None:
        return fence_error
    prev_correlation_env = os.environ.get("PIPELINE_CORRELATION_ID")
    if story.get("correlation_id"):
        os.environ["PIPELINE_CORRELATION_ID"] = story["correlation_id"]
    prev_traceparent = os.environ.get("TRACEPARENT")
    traceparent = _home.agent_traceparent(story.get("correlation_id"), story.get("dispatch_attempts", 0))
    if traceparent is not None:
        os.environ["TRACEPARENT"] = traceparent
    try:
        with agent_callback_launch.staged(
            plan_name, story_key, story.get("dispatch_attempts", 0)
        ) as staged:
            handle = _home.backend.get_backend("dispatch", name=dispatch_backend).dispatch(
                **dispatch_kwargs
            )
    finally:
        os.environ.pop("TRACEPARENT", None)
        if prev_traceparent is not None:
            os.environ["TRACEPARENT"] = prev_traceparent
        if prev_correlation_env is None:
            os.environ.pop("PIPELINE_CORRELATION_ID", None)
        else:
            os.environ["PIPELINE_CORRELATION_ID"] = prev_correlation_env
    # Only a launch that really went through the exit wrapper gets a callback record;
    # a relaunch that did not must not keep an older attempt's record.
    if staged is not None and staged.used:
        story[agent_callback_token.STORY_FIELD] = staged.record
    else:
        story.pop(agent_callback_token.STORY_FIELD, None)

    story["status"] = "in_progress"
    story.pop("conflict_handoff", None)
    story["pid"] = handle.pid
    # The instance that wrote the pid: a pid names a process only on that instance.
    story["pid_instance"] = instance_identity.instance_id()
    story["dispatched_at"] = _home.datetime.now(_home.UTC).isoformat()
    story["worktree"] = str(worktree_path)
    story["log"] = str(log_path)
    # Record the concrete model the agent actually boots with (the local
    # backend resolves a logical tier like "sonnet" to e.g.
    # "minimax-m3:cloud"). The dashboard shows this instead of the plan's
    # declared story["model"] so what's displayed matches what ran. The
    # declared tier is left untouched (it's a routing hint).
    if getattr(handle, "model", None):
        story["dispatched_model"] = handle.model
    # The persona text this agent was given (shipped or a provider's version,
    # see persona_source.provenance_of). Taken from the dispatch spec the agent
    # was built from, never re-resolved here; None clears an older value.
    story["persona_provenance"] = persona_provenance
    # Snapshot the agent_instructions this dispatch actually handed the
    # agent, so the next rework redispatch can diff against it to detect
    # an operator's patch_story edit (see revised_instructions_note
    # in the prompt build). Recorded on every dispatch - cold or resumed, any
    # backend - so the baseline is always current regardless of how the next
    # rework is routed.
    story["_dispatched_agent_instructions"] = story.get("agent_instructions", "")
    launch_fields = {name: story[name] for name in _LAUNCH_FIELDS if name in story}
    _save_launch_record(
        _home._store, plan_name, story_key, manifest, launch_fields, handle.pid,
        correlation_id=story.get("correlation_id"),
    )

    # W4-logging slice: stamp the success event with the story's
    # correlation ID (plus the role/model context already in scope here)
    # so dispatch's own events join the same trace as the agent
    # subprocess's PIPELINE_CORRELATION_ID. Published straight onto the
    # process bus — make_event stamps correlation_id at TOP level (the
    # W4L-01 kwarg). Lazy imports mirror persistence._notify_user so a
    # monkeypatched event_wiring.get_bus is honored; the wired bus has no
    # "agent_dispatched" handler, so this is a no-op there.
    from .event_wiring import get_bus
    from .events import make_event

    get_bus().publish(
        make_event(
            "agent_dispatched",
            plan_name,
            story_key=story_key,
            payload={
                "role": story.get("role"),
                "model": spec_model,
                "backend": dispatch_backend,
                "attempt": story.get("dispatch_attempts", 0),
                "pid": handle.pid,
                "branch": branch,
                **_home.test_scope_event_fields(story),
            },
            correlation_id=story.get("correlation_id"),
        )
    )

    return {
        "ok": True,
        "story_key": story_key,
        "pid": handle.pid,
        "branch": branch,
        "resumed": executor_is_resume,
    }
