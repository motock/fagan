"""I/O gatherers for the wedge detector (pipeline/wedge.py), and the
detection-only scan that sweeps a plan's in_progress stories with them.

``pipeline/wedge.py`` is PURE by committed contract
(tests/unit/test_wedge_verdict.py scans its imports and module bindings and
forbids os/subprocess/time/pathlib), so the measurement side of wedge
detection lives here: read-only, never raises, bounded cost. The tick wiring
(``run_wedge_scan``) does I/O too (it notifies), so it lives here as well
rather than in wedge.py.

``collect_story_wedge_signals`` measures one dispatched story's wedge
signals:

- ``pid_alive``: three-valued liveness. True (process alive), False (dead OR
  zombie -- pipeline/story_status.py establishes that os.kill(pid, 0)
  succeeds for defunct processes and only a ``ps -o stat=`` value starting
  with Z distinguishes them, so both collapse into False), or None (story
  has no int pid / liveness unknown). A string pid like "12345" is not
  trusted; liveness is never consulted for it.
- ``activity_age_seconds``: time.time() minus the NEWEST (max) activity time
  across the story's journal and its worktree's agent.log -- the most recent
  activity wins, so a fresh agent.log outranks an old journal -- or None
  when no source is readable (fail open, same convention as
  pipeline/usage.py's staleness helper). Negative ages (future mtime /
  clock skew) are reported as-is, never clamped. The journal's time comes
  from the record store's ``get_journal_updated_at`` (ADR 0012 stage B), so
  this module no longer knows where a journal lives; the agent.log half
  stays because that is a worktree artifact, not a store record.

Bounded cost per story: one ``ps -p`` subprocess (only for int pids) and at
most two activity reads (one store read of the journal, one agent.log stat).
Stories with no pid and no readable activity files short-circuit cheaply to
``{"pid_alive": None, "activity_age_seconds": None}``.

NOTE: added by the dashboard-decoration story (8b11b51c) because its
committed contract imports ``collect_story_wedge_signals`` from
``pipeline.wedge`` (which re-exports it) while that module's purity test
forbids I/O imports there. The wedge-scan prerequisite story owns this
surface and supersedes it on merge.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import cast

from . import bound_records, config, worktree_files

# Server-owned names are resolved at CALL time through the live
# pipeline.server binding (the _ServerRef pattern from pipeline/concurrency.py
# and pipeline/store.py): a module-load copy would freeze the real
# ~/.claude/plans path and the real notifier into every test run, so
# monkeypatch.setattr(pipeline.persistence, "_notify_user", ...) would never land.
from .concurrency import _ServerRef
from .module_ref import _ModuleRef

logger = logging.getLogger(__name__)

_notify_user = _ModuleRef("pipeline.persistence", "_notify_user")
_store = _ServerRef("_store")


def _pid_is_alive(pid: int) -> bool | None:
    """Three-valued liveness for a dispatched agent pid.

    Pattern copied from pipeline/story_status.py (liveness: os.kill(pid, 0),
    which succeeds for zombie/defunct processes too, then ``ps -p <pid> -o
    stat=`` where a stat starting with Z means zombie) and
    pipeline/concurrency.py (PermissionError means the process exists but
    belongs to another user, so treat it as alive rather than dead).
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we can't signal it (owned by another user).
        # Trust that it's alive, exactly like concurrency.py's slot accounting.
        return True
    # os.kill succeeds for zombie (defunct) processes too -- check ps stat.
    ps = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        check=False,
        capture_output=True,
        text=True,
    )
    stat = ps.stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def _journal_key_for(plan_name: str, story_key: str, story: dict) -> str | None:
    """Resolve the story's journal key, or None when it cannot be determined.

    The journal itself is owned by the record store (ADR 0012 stage B), so this
    returns a KEY, not a path: the store's ``get_journal_updated_at`` and
    ``list_journal_keys`` are the only way the activity time is read. The
    on-disk layout (``<plan>.<story>.journal.json``) is unchanged -- it is just
    no longer spelled out here.

    Fallback order: the manifest key the caller passes, then ``story["key"]``,
    then -- only for dispatched (int-pid) stories -- the plan's single
    unambiguous journal. A journal's activity time says nothing about an agent
    that was never dispatched, and with several journals in the plan none can
    be attributed to a key-less story. ``type(pid) is int`` rather than
    ``isinstance`` because ``isinstance(True, int)`` is True and a bool is not
    a pid.
    """
    if isinstance(story_key, str) and story_key:
        return story_key
    key = story.get("key")
    if isinstance(key, str) and key:
        return key
    pid = story.get("pid")
    if type(pid) is not int:
        return None
    keys = _list_journal_keys(plan_name)
    if len(keys) == 1:
        return keys[0]
    return None


def _list_journal_keys(plan_name: str) -> list[str]:
    """The story keys with a journal in ``plan_name``, or [] when unanswerable.

    Fail open: the record store validates its keys and refuses an invalid plan
    name, while this module's contract is read-only-and-never-raises, so a
    store that cannot answer reads as "no journals" (the same convention as the
    OSError branch this replaces).
    """
    try:
        return list(bound_records.list_journal_keys(_store, plan_name))
    except Exception as exc:  # noqa: BLE001 - fail open, this module never raises
        logger.warning("journal key listing failed", extra={"error_class": type(exc).__name__})
        return []


def _journal_updated_at(plan_name: str, journal_key: str) -> float | None:
    """When the story's journal was last appended to, or None.

    A stat-like read through the store: it never opens, writes or bumps the
    journal, so repeated calls keep reporting the same time and a stalled
    story stays flagged. Unanswerable reads are None (fail open), which seeds
    "no activity signal yet" exactly like the OSError branch this replaces.
    """
    try:
        return _store.records().get_journal_updated_at(
            "default", plan_name, journal_key
        )
    except Exception as exc:  # noqa: BLE001 - fail open, this module never raises
        # DEBUG: runs once per story each scan, so a persistent fault must not flood.
        logger.debug("journal activity read failed", extra={"error_class": type(exc).__name__})
        return None


_LOG_TAIL_BYTES = 8192


def _log_ends_with_done(worktree: Path) -> bool:
    """True when the log's last non-empty line is a ``[step N] DONE:`` line.

    Only the last line counts: agent.log is appended to on a rework resume,
    so an older DONE followed by new steps means the worker is mid-run.
    Reads just the tail of the file and never raises.
    """
    try:
        with worktree_files.open_read(worktree, "agent.log") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _LOG_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return False
    lines = [ln for ln in tail.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return bool(lines) and "] DONE:" in lines[-1]


def collect_story_wedge_signals(plan_name: str, story_key: str, story: dict) -> dict:
    """Measure one story's wedge signals. Read-only; never raises.

    Returns ``{"pid_alive": bool | None, "activity_age_seconds": float |
    None, "agent_done": bool}`` (see module docstring for the three-valued
    semantics).
    """
    pid = story.get("pid")
    is_int_pid = isinstance(pid, int) and not isinstance(pid, bool)
    pid_alive = _pid_is_alive(cast(int, pid)) if is_int_pid else None  # is_int_pid checked pid's type

    now = time.time()
    newest_mtime: float | None = None

    journal_key = _journal_key_for(plan_name, story_key, story)
    if journal_key is not None:
        # Missing journal -> None, exactly like the OSError branch this
        # replaces: no activity signal yet (fail open).
        newest_mtime = _journal_updated_at(plan_name, journal_key)

    worktree = story.get("worktree")
    if isinstance(worktree, str) and worktree:
        try:
            mtime = worktree_files.mtime(worktree, "agent.log")
        except OSError:
            pass  # missing or linked -> treat as absent (fail open)
        else:
            newest_mtime = mtime if newest_mtime is None else max(newest_mtime, mtime)

    if newest_mtime is None:
        activity_age_seconds = None
    else:
        activity_age_seconds = now - newest_mtime

    agent_done = False
    if isinstance(worktree, str) and worktree:
        wt = Path(worktree)
        agent_done = (
            worktree_files.is_regular_file(wt, ".agent_done")
            or worktree_files.is_regular_file(wt, ".agent_done.consumed")
            or _log_ends_with_done(wt)
        )

    return {
        "pid_alive": pid_alive,
        "activity_age_seconds": activity_age_seconds,
        "agent_done": agent_done,
    }


# Cooldown state for wedge notifications: dedup_key -> last emit
# time.monotonic(). Module-level so the scan stays quiet across ticks, and
# pruned crudely inside run_wedge_scan so it cannot grow unbounded across
# plans.
_WEDGE_LAST_EMIT: dict[str, float] = {}


FINISHED_UNGRADED_WORDING = "agent finished without being graded"


def _finished_without_grade(story: dict, signals: dict) -> bool:
    """True when the agent's process is gone and its log ends with a DONE line.

    That is a turn that finished but whose story is still in_progress: nothing
    has graded it. The DONE line also suppresses the ``dead_pid`` reason, so
    this is the only way the scan can tell it apart from a plain stale story.
    """
    worktree = story.get("worktree")
    if signals.get("pid_alive") is not False or not isinstance(worktree, str) or not worktree:
        return False
    return _log_ends_with_done(Path(worktree))


def _wedge_message(
    reason: str, story: dict, signals: dict, stale_threshold: int
) -> str:
    """Build the notification message, embedding the MEASURED value next to
    the threshold so a mis-thresholded detector is diagnosable from its own
    output."""
    if reason == "dead_pid":
        return (
            f"Story wedged (dead_pid): dispatch pid {story.get('pid')} "
            "is gone or defunct"
        )
    if reason == "stale_activity":
        age = signals.get("activity_age_seconds")
        return (
            "Story wedged (stale_activity): no worktree/journal activity "
            f"for {age:.0f}s (threshold {stale_threshold}s)"
        )
    if reason == "finished_ungraded":
        age = signals.get("activity_age_seconds")
        return (
            f"Story wedged (finished_ungraded): {FINISHED_UNGRADED_WORDING}; "
            f"pid {story.get('pid')} is gone and no worktree/journal activity "
            f"for {age:.0f}s (threshold {stale_threshold}s)"
        )
    return f"Story wedged ({reason}): measured {signals}"


def run_wedge_scan(plan_name: str) -> int:
    """DETECTION ONLY: sweep a plan's in_progress stories for wedge signals
    and emit one warning notification per wedge reason.

    This scan must NOT reap, interrupt, terminate, re-dispatch, set story
    status, or write any file -- it only measures and notifies. Recovery
    already exists elsewhere: the zombie reap in pipeline/concurrency.py
    reaps dead pids, and check_story_status's watchdog in
    pipeline/story_status.py terminates hung agents.

    Returns the number of notifications actually EMITTED this call: a reason
    that passed its own cooldown check but collapsed into a same-scan
    staleness alert (see the dead_pid branch below) does not add to this
    count, since no separate notification went out for it. Thresholds are
    read from pipeline.config at CALL time (a module-level freeze would make
    them untestable and ignore env changes).
    """
    # Imported here, not at module top: wedge.py imports
    # collect_story_wedge_signals FROM this module, so a top-level
    # `from .wedge import wedge_verdict` here would be a circular import
    # (whichever module loads first hits the other's not-yet-defined name).
    from .wedge import wedge_verdict

    if not config.WEDGE_SCAN_ENABLED:
        return 0
    stale_threshold = config.WEDGE_STALE_ACTIVITY_SECONDS
    cooldown_seconds = config.WEDGE_NOTIFY_COOLDOWN_SECONDS

    manifest = _store.get_manifest_or_none(plan_name)
    if manifest is None:
        return 0

    now = time.monotonic()
    # Crude cap: the table spans every plan this process ever scanned, so
    # drop expired entries once it grows past 1000 keys. Mutate in place --
    # callers may hold a reference to the dict.
    if len(_WEDGE_LAST_EMIT) > 1000:
        for key in [
            k for k, ts in _WEDGE_LAST_EMIT.items() if now - ts >= cooldown_seconds
        ]:
            del _WEDGE_LAST_EMIT[key]

    due = 0
    for story_key, story in (manifest.get("stories") or {}).items():
        if not isinstance(story, dict):
            continue
        if story.get("status") != "in_progress":
            continue
        signals = collect_story_wedge_signals(plan_name, story_key, story)
        verdict = wedge_verdict(
            signals["pid_alive"],
            signals["activity_age_seconds"],
            stale_threshold,
            agent_done=signals.get("agent_done", False),
        )
        if not verdict["wedged"]:
            continue
        # Stale_activity is reported before dead_pid (reasons come back
        # sorted, so reversed() puts the activity evidence first): for a
        # story with no worktree the journal is the only activity surface,
        # and the dead_pid branch below collapses into a staleness alert
        # that went out during this same scan.
        #
        # "This same scan" is tracked directly with a per-story boolean, not
        # by comparing time.monotonic() reads against each other -- two
        # monotonic() calls a few lines apart can return the identical tick
        # on a coarse or frozen clock (a fixed-value test clock that never
        # advances, or two calls landing on the same real-clock tick), and a
        # strict "is this timestamp later than that one" comparison fails to
        # recognize the collapse in that case, so both notifications would
        # fire. A plain boolean, set only when stale_activity actually
        # notifies during this story's own pass, has no clock dependency and
        # cannot tie.
        reasons = list(verdict["reasons"])
        if "stale_activity" in reasons and _finished_without_grade(story, signals):
            reasons = ["finished_ungraded" if r == "stale_activity" else r for r in reasons]
        stale_activity_notified = False
        for reason in reversed(reasons):
            dedup_key = f"wedge:{plan_name}:{story_key}:{reason}"
            last_emit = _WEDGE_LAST_EMIT.get(dedup_key)
            if last_emit is not None and now - last_emit < cooldown_seconds:
                continue  # anti cry-wolf: already alerted inside the window
            if (
                reason == "dead_pid"
                and not story.get("worktree")
                and stale_activity_notified
            ):
                # The staleness alert for this worktree-less story already
                # went out earlier in this same pass: one failure, one
                # notification -- the staleness alert already carries the
                # measured age, so a dead-pid alert on top of it would be a
                # duplicate for the dashboard's duplicate-collapse. Not
                # counted in `due` (this function's contract is that `due`
                # == notifications actually emitted this call) and
                # deliberately NOT recorded into the cooldown table: only
                # successful emits enter it, so the very next scan (this
                # collapse is scoped to "the same pass", not "the whole
                # cooldown window") re-derives the dead pid on its own once
                # stale_activity itself is no longer due.
                continue
            due += 1
            _notify_user(
                plan_name,
                _wedge_message(reason, story, signals, stale_threshold),
                story_key=story_key,
                severity="warning",
                event="wedge",
                dedup_key=dedup_key,
                **(
                    {"correlation_id": story["correlation_id"]}
                    if story.get("correlation_id")
                    else {}
                ),
            )
            if reason == "stale_activity":
                stale_activity_notified = True
            # Record only after a successful emit, so a failed notify is
            # retried on the next scan instead of being silenced forever.
            _WEDGE_LAST_EMIT[dedup_key] = time.monotonic()
    return due
