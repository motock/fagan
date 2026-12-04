"""The wedge scan names a finished-but-ungraded story in words.

An in_progress story whose agent process is gone and whose agent.log ends with
its ``[step N] DONE:`` line finished its turn but was never graded. The wedge
scan used to report it with the generic ``stale_activity`` text only, because
the DONE line suppresses the ``dead_pid`` reason. This file pins the safety net
that says so: its own wording, its own dedup key, WARN severity, notification
only (no status change, no manifest write).
"""

from __future__ import annotations

import os
import time

import pytest

from pipeline import config, wedge_io
from pipeline import persistence as _persistence_owner

PLAN = "wf"
KEY = "s9"
DEAD_PID = 424242
STALE = 1800
COOLDOWN = 600
FINISHED_WORDING = "agent finished without being graded"


class _Store:
    """Manifest read only; any other store call is an AttributeError."""

    def __init__(self, story):
        self._manifest = {"epics": {}, "stories": {KEY: story}}
        self.writes = 0

    def get_manifest_or_none(self, plan_name):
        return self._manifest


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    wedge_io._WEDGE_LAST_EMIT.clear()
    monkeypatch.setattr(config, "WEDGE_SCAN_ENABLED", 1)
    monkeypatch.setattr(config, "WEDGE_STALE_ACTIVITY_SECONDS", STALE)
    monkeypatch.setattr(config, "WEDGE_NOTIFY_COOLDOWN_SECONDS", COOLDOWN)
    # The journal is not part of these stories: no journal, so agent.log is the
    # only activity signal.
    monkeypatch.setattr(wedge_io, "_journal_key_for", lambda plan, key, story: None)
    yield
    wedge_io._WEDGE_LAST_EMIT.clear()


@pytest.fixture
def emitted(monkeypatch):
    calls = []
    monkeypatch.setattr(
        _persistence_owner, "_notify_user", lambda *a, **k: calls.append((a, k))
    )
    return calls


def _setup(monkeypatch, tmp_path, log_text, *, pid_alive, age_seconds=3000):
    """One in_progress story with a worktree whose agent.log is ``age_seconds`` old."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    log = worktree / "agent.log"
    log.write_text(log_text)
    mtime = time.time() - age_seconds
    os.utime(log, (mtime, mtime))
    story = {"status": "in_progress", "pid": DEAD_PID, "worktree": str(worktree)}
    store = _Store(story)
    monkeypatch.setattr(wedge_io, "_store", store)
    monkeypatch.setattr(wedge_io, "_pid_is_alive", lambda pid: pid_alive)
    return store, story


def _finished_calls(emitted):
    return [
        (a, k) for a, k in emitted
        if k.get("dedup_key", "").endswith(":finished_ungraded")
    ]


def _message(entry):
    args, kwargs = entry
    return args[1] if len(args) >= 2 else kwargs.get("message")


def test_should_say_agent_finished_without_being_graded_for_dead_pid_and_done_line(
    tmp_path, monkeypatch, emitted,
):
    _setup(monkeypatch, tmp_path, "[step 1] x\n[step 3] DONE: finished the turn\n", pid_alive=False)

    wedge_io.run_wedge_scan(PLAN)

    assert len(emitted) == 1
    (_, kwargs) = emitted[0]
    assert kwargs["dedup_key"] == f"wedge:{PLAN}:{KEY}:finished_ungraded"
    assert kwargs["severity"] == "warning"
    assert kwargs["event"] == "wedge"
    message = _message(emitted[0])
    assert FINISHED_WORDING in message
    assert str(DEAD_PID) in message
    assert "stale_activity" not in message


def test_should_keep_generic_stale_text_when_the_pid_is_alive(
    tmp_path, monkeypatch, emitted,
):
    _setup(monkeypatch, tmp_path, "[step 3] DONE: finished the turn\n", pid_alive=True)

    wedge_io.run_wedge_scan(PLAN)

    assert len(emitted) == 1
    assert emitted[0][1]["dedup_key"] == f"wedge:{PLAN}:{KEY}:stale_activity"
    assert FINISHED_WORDING not in _message(emitted[0])


def test_should_keep_generic_stale_text_when_the_last_line_is_a_tool_step(
    tmp_path, monkeypatch, emitted,
):
    _setup(monkeypatch, tmp_path, "[step 3] DONE: earlier\n[step 4] bash: ls\n", pid_alive=False)

    wedge_io.run_wedge_scan(PLAN)

    assert FINISHED_WORDING not in "".join(_message(e) for e in emitted)
    assert _finished_calls(emitted) == []


def test_should_emit_the_finished_notice_once_across_scans_in_the_cooldown_window(
    tmp_path, monkeypatch, emitted,
):
    _setup(monkeypatch, tmp_path, "[step 3] DONE: finished the turn\n", pid_alive=False)

    wedge_io.run_wedge_scan(PLAN)
    wedge_io.run_wedge_scan(PLAN)

    assert len(_finished_calls(emitted)) == 1


def test_should_not_flag_a_finished_turn_whose_activity_is_still_fresh(
    tmp_path, monkeypatch, emitted,
):
    _setup(
        monkeypatch, tmp_path, "[step 3] DONE: finished the turn\n",
        pid_alive=False, age_seconds=5,
    )

    wedge_io.run_wedge_scan(PLAN)

    assert _finished_calls(emitted) == []
    assert emitted == [], "a normally finishing story is graded on the same tick, not alarmed"


def test_should_not_change_the_story_status_or_write_the_manifest(
    tmp_path, monkeypatch, emitted,
):
    store, story = _setup(
        monkeypatch, tmp_path, "[step 3] DONE: finished the turn\n", pid_alive=False,
    )
    before = dict(story)

    wedge_io.run_wedge_scan(PLAN)

    assert story == before
    assert story["status"] == "in_progress"
    assert store.writes == 0
