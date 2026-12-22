"""The ``check_story_status`` tool holds the plan lock before it reads.

The tool can stop a hung agent and save the story. Without the lock, a
completion callback can commit between its read and its save: the save is then
refused as stale and the story stays ``in_progress`` after the watchdog stopped
its process. The registered tool is therefore a locked wrapper; the scheduler's
own call to ``check_story_status`` is unchanged.

The registered tool is called through the MCP registry so the wiring is graded,
not only the wrapper. The agent is a disposable child process: the real
terminate signals it, never the test's own pid.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pipeline import agent_callback_launch as launch_mod
from pipeline import agent_callback_token as act
from pipeline import (
    bound_records,
    checkpoint,
    concurrency,
    host_state,
    story_status,
    story_status_liveness,
)
from pipeline import persistence as ppers
from pipeline import server as p

PLAN = "lock-plan"
STORY = "S1"
ATTEMPT = 2
URL = "http://127.0.0.1:8000/agent-callback/v1/done"
# Older than any configured stale-activity threshold, so the watchdog fires
# without the test stubbing the threshold on the server module.
STALE_LOG_AGE_SECONDS = 30 * 24 * 3600
THREAD_BOUND_SECONDS = 10
LOCKED_REPLY_KEYS = {"ok", "skipped", "retry_after_seconds", "reason"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", raising=False)
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)
    monkeypatch.delenv("PIPELINE_ADVANCE_MODE", raising=False)
    monkeypatch.delenv("PIPELINE_AGENT_CALLBACK_URL", raising=False)
    monkeypatch.delenv("PIPELINE_COMMAND_WRAP_PLUGIN", raising=False)
    monkeypatch.delenv("PIPELINE_SANDBOX", raising=False)
    monkeypatch.delenv("PIPELINE_EXEC_DISPATCH", raising=False)
    monkeypatch.setattr(launch_mod, "_warned_invalid_url", False)
    monkeypatch.setenv("PIPELINE_COMMAND_LOCK_WAIT_SECONDS", "0")


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr("pipeline.store.PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


@pytest.fixture
def armed(host_root, monkeypatch):
    """Prerequisites met and a loopback callback URL: a launch is armed."""
    monkeypatch.setenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", "1")
    monkeypatch.setenv("PIPELINE_EVENT_BUS", "nats")
    monkeypatch.setenv("PIPELINE_ADVANCE_MODE", "queue")
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", URL)
    return host_root


@pytest.fixture
def child():
    """A disposable agent process; killed in teardown whatever the test did."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=THREAD_BOUND_SECONDS)


class _SixtyDaysLater(datetime):
    """The liveness clock, sixty days on: a quiet agent is past any threshold.

    The real terminate refuses to signal a pid whose process started after the
    story's dispatch, so the story is dispatched just now and only the clock the
    liveness check reads is moved.
    """

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(days=60)


@pytest.fixture
def stale_clock(monkeypatch):
    monkeypatch.setattr(story_status_liveness, "datetime", _SixtyDaysLater)


def _registered_tool():
    return p.mcp._tool_manager._tools["check_story_status"].fn


def _write_manifest(plan_dir, plan_name, stories):
    path = plan_dir / f"{plan_name}.manifest.json"
    path.write_text(json.dumps({"name": plan_name, "stories": stories, "role_config": {}}))
    return path


def _read_story(plan_dir, plan_name=PLAN, story_key=STORY):
    manifest = json.loads((plan_dir / f"{plan_name}.manifest.json").read_text())
    return manifest["stories"][story_key]


def _running_story(child, worktree, *, log_age_seconds=None, dispatched_seconds_ago=0):
    worktree.mkdir(parents=True, exist_ok=True)
    if log_age_seconds is not None:
        agent_log = worktree / "agent.log"
        agent_log.write_text("step 1 ok\n", encoding="utf-8")
        mtime = time.time() - log_age_seconds
        os.utime(agent_log, (mtime, mtime))
    return {
        "status": "in_progress",
        "pid": child.pid,
        "dispatched_at": (datetime.now(UTC) - timedelta(seconds=dispatched_seconds_ago)).isoformat(),
        "worktree": str(worktree),
    }


def _git_worktree(path):
    """A worktree the real WIP commit can run in."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "base"],
        cwd=path, check=True,
    )
    return path


def _hold_plan_lock_in_another_thread(plan_name):
    """Hold the plan lock from a second thread until the returned event is set."""
    held = threading.Event()
    release = threading.Event()

    def _holder():
        with concurrency._plan_lock(plan_name) as acquired:
            assert acquired
            held.set()
            release.wait(THREAD_BOUND_SECONDS)

    thread = threading.Thread(target=_holder)
    thread.start()
    assert held.wait(THREAD_BOUND_SECONDS), "the holder thread never took the plan lock"
    return thread, release


def _plan_lock_acquired_from_another_thread(plan_name):
    outcome = {}

    def _try():
        with concurrency._plan_lock(plan_name) as acquired:
            outcome["acquired"] = acquired

    thread = threading.Thread(target=_try)
    thread.start()
    thread.join(THREAD_BOUND_SECONDS)
    assert not thread.is_alive()
    return outcome["acquired"]


# ---------------------------------------------------------------------------
# wiring: the registered tool is the locked wrapper; the scheduler's name is not
# ---------------------------------------------------------------------------


def test_registered_tool_is_the_locked_wrapper():
    assert _registered_tool() is story_status.check_story_status_locked


def test_server_check_story_status_is_still_the_unlocked_function():
    assert p.check_story_status is story_status.check_story_status


# ---------------------------------------------------------------------------
# lock free: the tool answers what the unlocked check answers
# ---------------------------------------------------------------------------


def test_with_the_lock_free_the_tool_returns_the_unlocked_result_for_a_running_story(
    plan_dir, host_root, child, tmp_path
):
    story = _running_story(child, tmp_path / "wt", log_age_seconds=0)
    _write_manifest(plan_dir, PLAN, {STORY: story})

    locked = _registered_tool()(PLAN, STORY)
    unlocked = story_status.check_story_status(PLAN, STORY)

    assert locked == unlocked == {"status": "running", "pid": child.pid}


# ---------------------------------------------------------------------------
# lock held by another command: read, stop and save nothing
# ---------------------------------------------------------------------------


def test_while_another_command_holds_the_plan_lock_the_tool_replies_locked(
    plan_dir, host_root, child, tmp_path
):
    _write_manifest(plan_dir, PLAN, {STORY: _running_story(child, tmp_path / "wt")})
    thread, release = _hold_plan_lock_in_another_thread(PLAN)
    try:
        result = _registered_tool()(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert result["ok"] is True
    assert result["skipped"] == "locked"
    assert "retry_after_seconds" in result
    assert set(result) == LOCKED_REPLY_KEYS


def test_while_locked_the_tool_does_not_read_the_manifest(
    plan_dir, host_root, child, tmp_path, monkeypatch
):
    _write_manifest(plan_dir, PLAN, {STORY: _running_story(child, tmp_path / "wt")})

    def _no_read(*args, **kwargs):
        raise AssertionError("the manifest was read while the plan lock was held")

    monkeypatch.setattr(bound_records, "get_manifest", _no_read)
    thread, release = _hold_plan_lock_in_another_thread(PLAN)
    try:
        result = _registered_tool()(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert result["skipped"] == "locked"


def test_while_locked_the_watchdog_does_not_terminate_a_stale_agent(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    story = _running_story(
        child, _git_worktree(tmp_path / "wt"), log_age_seconds=STALE_LOG_AGE_SECONDS,
    )
    _write_manifest(plan_dir, PLAN, {STORY: story})
    thread, release = _hold_plan_lock_in_another_thread(PLAN)
    try:
        result = _registered_tool()(PLAN, STORY)
    finally:
        release.set()
        thread.join(THREAD_BOUND_SECONDS)

    assert result["skipped"] == "locked"
    assert child.poll() is None
    assert _read_story(plan_dir)["status"] == "in_progress"


def test_with_the_lock_free_the_same_stale_agent_is_terminated(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    story = _running_story(
        child, _git_worktree(tmp_path / "wt"), log_age_seconds=STALE_LOG_AGE_SECONDS,
    )
    _write_manifest(plan_dir, PLAN, {STORY: story})

    _registered_tool()(PLAN, STORY)

    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM
    assert _read_story(plan_dir)["status"] == "interrupted"


# ---------------------------------------------------------------------------
# the reproduction, now fixed: a completion callback arrives during the stop
# ---------------------------------------------------------------------------


@pytest.fixture
def watchdog_race(plan_dir, armed, child, tmp_path, monkeypatch, stale_clock):
    """A stale, live agent holding a valid callback token, and a concurrent
    completion callback injected while the real terminate commits its WIP."""
    worktree = tmp_path / "wt"
    story = _running_story(child, _git_worktree(worktree), log_age_seconds=STALE_LOG_AGE_SECONDS)
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        token = launch.token_file.read_text(encoding="ascii")
        story[act.STORY_FIELD] = launch.record
    _write_manifest(plan_dir, PLAN, {STORY: story})

    outcome = {}
    original_commit = checkpoint._commit_wip

    def _commit_with_a_concurrent_callback(*args, **kwargs):
        def _callback():
            outcome["consume"] = act.consume(
                PLAN, STORY, ATTEMPT, token, lock_attempts=2, retry_s=0.01,
            )

        callback = threading.Thread(target=_callback)
        callback.start()
        callback.join(THREAD_BOUND_SECONDS)
        assert not callback.is_alive()
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(checkpoint, "_commit_wip", _commit_with_a_concurrent_callback)
    return SimpleNamespace(outcome=outcome)


def test_a_callback_arriving_during_the_watchdog_stop_is_answered_busy(watchdog_race):
    _registered_tool()(PLAN, STORY)

    assert watchdog_race.outcome["consume"] == "busy"


def test_after_the_tool_returns_the_watchdog_stopped_story_is_interrupted(
    watchdog_race, plan_dir, child
):
    _registered_tool()(PLAN, STORY)

    assert _read_story(plan_dir)["status"] == "interrupted"


def test_after_the_tool_returns_the_stopped_story_records_one_watchdog_streak(
    watchdog_race, plan_dir, child
):
    _registered_tool()(PLAN, STORY)

    assert _read_story(plan_dir)["watchdog_streak"] == 1


# ---------------------------------------------------------------------------
# re-entrancy and failure: the lock is never left held or wrongly contended
# ---------------------------------------------------------------------------


def test_called_while_this_thread_holds_the_plan_lock_the_tool_checks_the_story(
    plan_dir, host_root, child, tmp_path
):
    story = _running_story(child, tmp_path / "wt", log_age_seconds=0)
    _write_manifest(plan_dir, PLAN, {STORY: story})

    with concurrency._plan_lock(PLAN):
        result = _registered_tool()(PLAN, STORY)

    assert "skipped" not in result
    assert result == {"status": "running", "pid": child.pid}


def test_an_invalid_plan_name_is_refused_as_the_unlocked_check_refuses_it(
    host_root, monkeypatch
):
    bad_plan = "bad/plan"
    with pytest.raises(Exception) as unlocked:
        story_status.check_story_status(bad_plan, STORY)

    with pytest.raises(type(unlocked.value), match=re.escape(str(unlocked.value))):
        _registered_tool()(bad_plan, STORY)


def test_an_invalid_plan_name_creates_no_lock_file(host_root):
    with pytest.raises(ValueError):
        _registered_tool()("bad/plan", STORY)

    lock_files = list(host_root.rglob("*")) if host_root.exists() else []
    assert not any("bad" in path.name for path in lock_files)


def test_when_the_check_raises_the_exception_propagates(plan_dir, host_root, monkeypatch):
    def _boom(plan_name, story_key):
        raise RuntimeError("boom")

    monkeypatch.setattr(story_status, "check_story_status", _boom)

    with pytest.raises(RuntimeError, match="boom"):
        _registered_tool()(PLAN, STORY)


def test_when_the_check_raises_the_plan_lock_is_free_afterwards(
    plan_dir, host_root, monkeypatch
):
    def _boom(plan_name, story_key):
        raise RuntimeError("boom")

    monkeypatch.setattr(story_status, "check_story_status", _boom)
    with pytest.raises(RuntimeError):
        _registered_tool()(PLAN, STORY)

    assert _plan_lock_acquired_from_another_thread(PLAN) is True


# ---------------------------------------------------------------------------
# per-plan, not store-wide: another plan saves while this plan's check runs
# ---------------------------------------------------------------------------


def test_another_plans_manifest_saves_while_this_plans_check_is_running(
    plan_dir, host_root, monkeypatch
):
    _write_manifest(plan_dir, PLAN, {STORY: {"status": "todo"}})
    saved = {}

    def _check_that_saves_plan_b(plan_name, story_key):
        def _save_b():
            bound_records.put_manifest(p._store, "other-plan", {"name": "other-plan", "stories": {}})
            saved["b"] = bound_records.get_manifest(p._store, "other-plan")

        writer = threading.Thread(target=_save_b)
        writer.start()
        writer.join(THREAD_BOUND_SECONDS)
        saved["finished"] = not writer.is_alive()
        return {"status": "todo"}

    monkeypatch.setattr(story_status, "check_story_status", _check_that_saves_plan_b)

    _registered_tool()(PLAN, STORY)

    assert saved["finished"] is True
    assert saved["b"]["name"] == "other-plan"
