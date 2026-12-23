"""Checkpoint helpers for the pipeline MCP server.

_terminate_and_checkpoint SIGTERMs a dispatched process, commits its
worktree as a WIP checkpoint, journals the event, and marks the story
interrupted. _checkpoint_impl is the shared checkpoint logic used by both
the `checkpoint` MCP tool and the local dispatch agent loop.

Both read the manifest through the shared manifest reader, which resolves
this host's plan root itself (``build_host_state().root()``). Both journal their entry
through the record store (``_append_journal`` here -> ``server._store``), so
a checkpoint is visible to the same readers a resumed dispatch consults.
"""

import logging
import os
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import (
    bound_records,
    checkpoint_drop,
    process_liveness,
    process_tree,
    usage_drop,
    worktree_files,
)
from .git_ops import _commit_wip
from .store_records import InvalidRecordKeyError

logger = logging.getLogger(__name__)

#: Returned by _terminate_and_checkpoint, in place of a commit sha, when the
#: agent's pid was recorded by another instance that may still run it: nothing
#: is signalled, snapshotted or recorded, and the story keeps its status.
OWNED_BY_ANOTHER_INSTANCE = "owned_by_another_instance"


def _append_journal(plan_name: str, story_key: str, record: dict) -> None:
    """Append one journal entry through the record store (ADR 0012 stage B).

    A checkpoint's journal entry is what the next dispatch resumes *from*, so
    it has to be the same record every reader now consults: writing it to
    ``<plan>.<story>.journal.json`` directly (the old
    ``persistence._append_journal`` route) left a ``PIPELINE_STORE=sqlite``
    deployment's journal row empty, and a resumed agent then saw no prior step.

    ``FileStore``'s record view projects the entry back to the same
    ``<plan>.<story>.journal.json`` file, so the on-disk layout is unchanged.

    The module-level name is deliberately preserved: it is the seam
    ``tests/unit/test_watchdog_timeout_evidence.py`` and
    ``tests/unit/test_checkpoint_reads_manifest_through_the_store.py`` spy on.
    """
    from .server import _store

    bound_records.append_journal(_store, plan_name, story_key, record)


# last_log_line is truncated to this many characters before it is journalled.
_MAX_LOG_LINE = 300
# Explicit bound on the evidence git call: an unbounded git invocation here
# could stall the watchdog's own termination path (the exact failure class
# the watchdog exists to catch).
_EVIDENCE_GIT_TIMEOUT_SECONDS = 10


def _last_log_line(worktree: Any) -> str | None:
    """Last non-empty line of <worktree>/agent.log, truncated to 300 chars.

    Dispatch-watchdog evidence for the journal entry. Fails open: any error
    (missing worktree, unreadable log, decode problem) returns None and the
    field is simply omitted from the entry.
    """
    try:
        with worktree_files.open_read(worktree, "agent.log") as fh:
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
        for line in reversed(lines):
            if line.strip():
                return line[:_MAX_LOG_LINE]
        return None
    except Exception:  # noqa: BLE001 - expected: a missing or unreadable agent.log just omits the field; evidence never gates the watchdog
        return None


def _branch_commit_count(worktree: Any) -> int | None:
    """Commits on the worktree's checked-out branch ahead of origin's
    default branch, as an int (read-only rev-list, bounded by an explicit
    timeout). Fails open: returns None on any error so the watchdog's
    termination path is never disturbed."""
    try:
        if not worktree or not os.path.isdir(str(worktree)):
            return None
        result = subprocess.run(
            ["git", "rev-list", "--count", "origin/HEAD..HEAD"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            timeout=_EVIDENCE_GIT_TIMEOUT_SECONDS,
            check=True,
        )
        return int(result.stdout.strip())
    except Exception as exc:  # noqa: BLE001 - fail-open by design: evidence must never gate the watchdog
        logger.debug("watchdog commit count unavailable: %s", type(exc).__name__)
        return None


def _agent_done_marker(worktree: Any) -> bool | None:
    """Whether the agent's done marker exists: <worktree>/.agent_done OR
    <worktree>/.agent_done.consumed. scan_done_markers renames .agent_done
    to .agent_done.consumed right after publishing the done event, so a
    finished run usually presents only the consumed name — either name is
    evidence of a finished run (mirrors wedge_io's two-marker check). None
    only when the worktree itself is missing (or the probe fails) — a
    present worktree without either marker is a meaningful False, not a
    failed lookup."""
    try:
        if not worktree or not os.path.isdir(str(worktree)):
            return None
        return (
            worktree_files.is_regular_file(worktree, ".agent_done")
            or worktree_files.is_regular_file(worktree, ".agent_done.consumed")
        )
    except Exception:  # noqa: BLE001 - expected: a missing marker probe reads as unknown; evidence never gates the watchdog
        return None


def _watchdog_evidence(story: dict[str, Any], story_key: str) -> dict[str, Any]:
    """Completion evidence for the dispatch_watchdog_timeout journal entry.

    Each lookup is wrapped individually (one failing lookup must not
    suppress the others) and every lookup fails open: a field whose source
    is unavailable is simply absent from the entry. This must stay
    stateless — evidence is computed fresh on every call.
    """
    worktree = story.get("worktree")
    evidence: dict[str, Any] = {}
    last_log_line = _last_log_line(worktree)
    if last_log_line is not None:
        evidence["last_log_line"] = last_log_line
    branch_commit_count = _branch_commit_count(worktree)
    if branch_commit_count is not None:
        evidence["branch_commit_count"] = branch_commit_count
    agent_done_marker = _agent_done_marker(worktree)
    if agent_done_marker is not None:
        evidence["agent_done_marker"] = agent_done_marker
    return evidence


def _snapshot_agent_log(plan_name: str, story_key: str, worktree: Any) -> str | None:
    """Copy the tail of a killed agent's log under the host story-log root."""
    try:
        from .host_state import build_host_state
        from .store_records import validate_plan_name, validate_story_key

        if not worktree:
            return None
        if not worktree_files.is_regular_file(worktree, "agent.log"):
            return None
        validate_plan_name(plan_name)
        validate_story_key(story_key)
        with worktree_files.open_read(worktree, "agent.log") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > 65536:
                fh.seek(-65536, os.SEEK_END)
            tail = fh.read(65536)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = build_host_state().story_log_root() / f"{plan_name}.{story_key}.watchdog-{stamp}.log"
        dest.write_bytes(tail)
        return str(dest)
    except Exception as exc:  # noqa: BLE001 - fail-open by design: evidence must never gate the watchdog
        logger.warning("watchdog log tail not saved: %s", type(exc).__name__)
        return None


def _pid_started_after_dispatch(pid: int, dispatched_at: str | None) -> bool:
    if not dispatched_at:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )
        out = proc.stdout.strip()
        if not out:
            return False
        started = datetime.strptime(out, "%a %b %d %H:%M:%S %Y").astimezone(UTC)
        dispatched = datetime.fromisoformat(dispatched_at)
        return (started - dispatched).total_seconds() > 5
    except Exception as exc:  # noqa: BLE001 - unknown identity keeps today's kill behavior
        logger.warning("pid start time unreadable: %s", type(exc).__name__)
        return False


def _terminate_and_checkpoint(
    manifest: dict[str, Any], plan_name: str, story_key: str,
    story: dict[str, Any], *, pid: int, step: str, summary: str,
) -> str:
    """SIGTERM the dispatched process, checkpoint its worktree, journal the
    event, and mark the story interrupted (dispatch-eligible for resume).
    Shared by interrupt_story (manual) and check_story_status's dispatch
    watchdog (automatic, on a hung process past DISPATCH_WATCHDOG_SECONDS).

    A pid recorded by another instance is never signalled or snapshotted here.
    When that instance may still run it, returns OWNED_BY_ANOTHER_INSTANCE;
    when it is gone here, terminates as for a pid that already exited."""
    instance = story.get("pid_instance")
    if process_liveness.may_signal(instance):
        pid_reused = _pid_started_after_dispatch(pid, story.get("dispatched_at"))
        # Snapshot before the agent dies: its children are reparented once it is
        # gone. A reused pid belongs to someone else, so only detached processes
        # matched by the story id and worktree are taken in that case.
        tree = process_tree.snapshot(
            None if pid_reused else pid, story.get("correlation_id"), story.get("worktree"),
        )
        if not pid_reused:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    else:
        if process_liveness.owner_state(pid, instance) is process_liveness.Owner.ELSEWHERE:
            return OWNED_BY_ANOTHER_INSTANCE
        # Gone here: the pid names no process of ours, so there is nothing to snapshot or signal.
        pid_reused = True
        tree = []
    # Stopped here, before the WIP commit, so nothing writes to the worktree
    # while it is committed.
    process_tree.stop(tree)

    # The last file-dropped checkpoint of an interrupted agent is journalled
    # before the WIP commit; a failure here must not stop the termination.
    try:
        checkpoint_drop.ingest(plan_name, story_key, story)
    except Exception as exc:  # noqa: BLE001 - the termination must proceed
        logger.warning(
            "checkpoint drop ingest failed during termination: %s",
            type(exc).__name__,
            extra={"plan": plan_name, "story": story_key},
        )
    # Spend before the stop is still spend: a killed run's usage drop is
    # recorded here too, under the caller's scope.
    try:
        usage_drop.ingest(story.get("worktree"), usage_drop.scope_for(plan_name, story_key))
    except Exception as exc:  # noqa: BLE001 - the termination must proceed
        logger.warning(
            "usage drop ingest failed during termination: %s",
            type(exc).__name__,
            extra={"plan": plan_name, "story": story_key},
        )

    sha = _commit_wip(story["worktree"], story_key, step, guard_against_deletion=True)
    interrupted_at = datetime.now(UTC).isoformat()
    record: dict[str, Any] = {
        "step": step,
        "summary": summary,
        "next_hint": "",
        "commit": sha,
        "ts": interrupted_at,
    }
    if pid_reused:
        record["pid_reused"] = True
    # Completion evidence (LOCKSTARVE-D2): distinguish a run that actually
    # finished (last log line, branch commits, .agent_done) from one that
    # genuinely stalled. Each lookup fails open individually and the fields
    # are added only when their lookup succeeded, so this can never change
    # the termination outcome. Journal-only: never logged, never notified.
    # Scoped to the watchdog entry — the manual interrupt path shares this
    # function and keeps its existing contract.
    if step == "dispatch_watchdog_timeout":
        record.update(_watchdog_evidence(story, story_key))
        snapshot = _snapshot_agent_log(plan_name, story_key, story.get("worktree"))
        if snapshot is not None:
            record["log_snapshot"] = snapshot
    # The journal entry is the resume seed for the next dispatch, but a
    # rejected story key must never keep a hung agent alive: log the failure
    # and carry on to the termination below. Neither key is echoed - the
    # rejected value may be a path fragment.
    try:
        _append_journal(plan_name, story_key, record)
    except InvalidRecordKeyError:
        logger.warning(
            "checkpoint journal entry rejected: the story key is not a valid "
            "record key; terminating without a journal entry"
        )

    story["status"] = "interrupted"
    story["last_commit"] = sha
    story["interrupted_at"] = interrupted_at
    from .server import _store

    bound_records.put_manifest(_store, plan_name, manifest)
    return sha


def _plan_manifest(plan_name: str) -> dict[str, Any]:
    """Read one plan's manifest through the store's record view.

    Delegates to :func:`pipeline.manifest_source.read_plan_manifest`, the one
    store-first read (ADR 0012 stage B), so this module cannot drift from
    ``pipeline.worktree_patch`` / ``pipeline.persistence`` again.

    ``fallback_on_error=False``, stated explicitly because this manifest is
    about to be *written back*: the checkpoint mutates a story and re-saves the
    manifest, so a store failure must fail the tool loudly rather than silently
    resolving from this host's copy of the plan - which would checkpoint a
    story another host has already moved on. The plans directory is read lazily
    from the server binding, so a test that patches it is honoured. The
    returned manifest is a read-only snapshot: the caller only reads it.
    """
    from .host_state import build_host_state
    from .manifest_source import read_plan_manifest

    manifest = read_plan_manifest(plan_name, fallback_on_error=False)
    if manifest is None:
        # Neither source yielded a JSON object: report it the way the legacy
        # path did, so the tool's error surface is unchanged.
        plans_root = build_host_state().root()
        raise FileNotFoundError(str(Path(plans_root) / f"{plan_name}.manifest.json"))
    return manifest


def _checkpoint_impl(
    plan_name: str, story_key: str, step: str, summary: str, next_hint: str = "",
) -> dict[str, Any]:
    """Checkpoint logic, factored out of the `checkpoint` tool so it can be
    reused directly by the local dispatch agent loop (scripts/local_agent.py
    calls this in-process for its `checkpoint` tool) without exposing this
    whole server's orchestration toolset (dispatch_story, approve_merge,
    advance_pipeline, ...) to a dispatched agent."""
    from .server import _validate_key
    _validate_key(plan_name)
    _validate_key(story_key)
    manifest = _plan_manifest(plan_name)
    story = manifest["stories"].get(story_key)
    if not story:
        return {"ok": False, "error": f"No such story {story_key}"}

    sha = _commit_wip(story["worktree"], story_key, step)
    record = {
        "step": step,
        "summary": summary,
        "next_hint": next_hint,
        "commit": sha,
        "ts": datetime.now(UTC).isoformat(),
    }
    try:
        _append_journal(plan_name, story_key, record)
    except InvalidRecordKeyError:
        # ``_validate_key`` above is the path-safety check and accepts keys
        # such as "_S1" or "a..b" that the record store's ``validate_story_key``
        # rejects. A checkpoint with no journal entry is not a checkpoint: the
        # next dispatch would resume with no prior step. Fail closed with a
        # generic message - the rejected value may be a path fragment, so it is
        # never echoed back.
        return {"ok": False, "error": "invalid story key"}
    return {"ok": True, **record}


__all__ = [
    "_checkpoint_impl",
    "_terminate_and_checkpoint",
]