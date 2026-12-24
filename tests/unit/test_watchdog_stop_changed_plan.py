"""A watchdog stop is recorded on the plan as it is now when another writer changed it.

The dispatch watchdog stops a hung agent and then saves the copy of the plan it
read before the stop. A command that holds only the store's transaction can
commit during the stop; the save is then refused. The stop is still recorded
onto the plan as it is at that moment, but only while the story is the dispatch
that was stopped, and the refusal is passed on so the tick abandons its copy.

The registered tool is called through the MCP registry so the wiring is graded,
not only the wrapper. The agent is a disposable child process: the real
terminate signals it, never the test's own pid.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from pipeline import bound_records, checkpoint, host_state, story_status_liveness
from pipeline import server as p
from pipeline.manifest_revision import StaleManifestError

PLAN = "watchdog-changed-plan"
STORY = "S1"
THREAD_BOUND_SECONDS = 10
# Older than any configured stale-activity threshold, so the watchdog fires
# without the test stubbing the threshold on the server module.
STALE_LOG_AGE_SECONDS = 30 * 24 * 3600
DISPATCH_EVENT = "dispatch_watchdog_timeout"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setenv("PIPELINE_COMMAND_LOCK_WAIT_SECONDS", "0")
    monkeypatch.delenv("PIPELINE_POLICY_ENFORCE", raising=False)


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


@pytest.fixture
def child():
    """A disposable agent process; killed in teardown whatever the test did."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=THREAD_BOUND_SECONDS)


class _SixtyDaysLater(datetime):
    """The liveness clock, sixty days on: a quiet agent is past any threshold."""

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(days=60)


@pytest.fixture
def stale_clock(monkeypatch):
    monkeypatch.setattr(story_status_liveness, "datetime", _SixtyDaysLater)


def _registered_tool():
    return p.mcp._tool_manager._tools["check_story_status"].fn


def _write_manifest(plan_dir, stories, owner="alice"):
    path = plan_dir / f"{PLAN}.manifest.json"
    path.write_text(
        json.dumps({"name": PLAN, "owner": owner, "stories": stories, "role_config": {}})
    )
    return path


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


def _running_story(pid, worktree):
    return {
        "status": "in_progress",
        "pid": pid,
        "dispatched_at": datetime.now(UTC).isoformat(),
        "worktree": str(worktree),
        "agent_instructions": "old",
    }


def _hung_story(child, tmp_path):
    """A story whose agent is quiet past the watchdog threshold (see stale_clock)."""
    worktree = _git_worktree(tmp_path / "wt")
    agent_log = worktree / "agent.log"
    agent_log.write_text("step 1 ok\n", encoding="utf-8")
    mtime = time.time() - STALE_LOG_AGE_SECONDS
    os.utime(agent_log, (mtime, mtime))
    return _running_story(child.pid, worktree)


def _read_manifest(plan_dir):
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())


def _read_story(plan_dir):
    return _read_manifest(plan_dir)["stories"][STORY]


def _notifications(plan_dir):
    path = plan_dir / f"{PLAN}.notifications.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _other_writer(change):
    """Stand in for a command that commits to the plan during the WIP commit."""

    def _commit(*args, **kwargs):
        fresh = bound_records.get_manifest(p._store, PLAN)
        change(fresh)
        bound_records.put_manifest(p._store, PLAN, fresh)
        return "abc123"

    return _commit


def _set_fields(**fields):
    return lambda manifest: manifest["stories"][STORY].update(**fields)


def _stop_with_other_writer(monkeypatch, plan_dir, child, tmp_path, change):
    """Run the watchdog check while another writer changes the plan mid-stop."""
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(checkpoint, "_commit_wip", _other_writer(change))
    with pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)
    assert child.wait(THREAD_BOUND_SECONDS) == -signal.SIGTERM


# ---------------------------------------------------------------------------
# a stop recorded on a plan that changed meanwhile
# ---------------------------------------------------------------------------


def test_the_stop_is_recorded_when_only_agent_instructions_changed(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _stop_with_other_writer(
        monkeypatch, plan_dir, child, tmp_path, _set_fields(agent_instructions="new")
    )

    story = _read_story(plan_dir)
    assert story["status"] == "interrupted"
    assert story["watchdog_streak"] == 1
    assert story["last_commit"] == "abc123"
    assert story["dispatch_error"].startswith("watchdog killed")
    assert story["agent_instructions"] == "new"


@pytest.mark.parametrize("other_status", ["done", "parked", "todo"])
def test_an_operator_status_set_meanwhile_is_kept(
    other_status, plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _stop_with_other_writer(
        monkeypatch, plan_dir, child, tmp_path, _set_fields(status=other_status)
    )

    story = _read_story(plan_dir)
    assert story["status"] == other_status
    assert "watchdog_streak" not in story


def test_a_recorded_stop_sends_one_watchdog_notification(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _stop_with_other_writer(
        monkeypatch, plan_dir, child, tmp_path, _set_fields(agent_instructions="new")
    )

    events = [r["event"] for r in _notifications(plan_dir) if r["event"] == DISPATCH_EVENT]
    assert events == [DISPATCH_EVENT]


def test_a_stop_that_was_not_recorded_sends_no_watchdog_notification(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _stop_with_other_writer(monkeypatch, plan_dir, child, tmp_path, _set_fields(status="done"))

    assert [r for r in _notifications(plan_dir) if r["event"] == DISPATCH_EVENT] == []


def test_a_story_replaced_by_another_dispatch_is_left_as_stored(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    replacement = {
        "status": "in_progress",
        "pid": 1,
        "dispatched_at": "2030-01-01T00:00:00+00:00",
        "worktree": str(tmp_path / "other"),
        "agent_instructions": "replacement",
    }
    _stop_with_other_writer(
        monkeypatch, plan_dir, child, tmp_path, lambda m: m["stories"].update({STORY: replacement})
    )

    assert _read_story(plan_dir) == replacement


def test_a_story_removed_meanwhile_is_not_recreated(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch, caplog
):
    def _remove(manifest):
        manifest["stories"].pop(STORY)

    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})
    monkeypatch.setattr(checkpoint, "_commit_wip", _other_writer(_remove))
    with caplog.at_level(logging.WARNING, logger="pipeline"), pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)

    assert _read_manifest(plan_dir)["stories"] == {}
    assert any(
        "story changed while its agent was stopped" in r.getMessage()
        for r in caplog.records
        if r.name == "pipeline" and r.levelno == logging.WARNING
    )


def test_a_plan_that_stays_busy_records_nothing_and_logs_an_error(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch, caplog
):
    @contextlib.contextmanager
    def _busy(self, *args, **kwargs):
        yield False

    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    def _commit_then_hold_the_plan(*args, **kwargs):
        sha = _other_writer(_set_fields(agent_instructions="new"))(*args, **kwargs)
        monkeypatch.setattr(type(p._store), "transaction", _busy)
        return sha

    monkeypatch.setattr(checkpoint, "_commit_wip", _commit_then_hold_the_plan)
    with caplog.at_level(logging.ERROR, logger="pipeline"), pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)
    monkeypatch.undo()

    story = _read_story(plan_dir)
    assert story["status"] == "in_progress"
    assert story["agent_instructions"] == "new"
    assert any(
        "plan stayed busy" in r.getMessage()
        for r in caplog.records
        if r.name == "pipeline" and r.levelno == logging.ERROR
    )


def test_a_recorded_stop_does_not_rebrief_the_story(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    _stop_with_other_writer(
        monkeypatch, plan_dir, child, tmp_path, _set_fields(agent_instructions="new")
    )

    assert _read_story(plan_dir)["agent_instructions"] == "new"


# ---------------------------------------------------------------------------
# no other writer: the stop is saved as it always was
# ---------------------------------------------------------------------------


def test_without_another_writer_the_stop_returns_the_normal_result(
    plan_dir, host_root, child, tmp_path, stale_clock
):
    _write_manifest(plan_dir, {STORY: _hung_story(child, tmp_path)})

    result = _registered_tool()(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": child.pid, "watchdog_killed": True}
    assert _read_story(plan_dir)["watchdog_streak"] == 1


# ---------------------------------------------------------------------------
# a refusal before the story was marked interrupted is passed on untouched
# ---------------------------------------------------------------------------


def test_a_refusal_before_the_stop_is_reraised_and_stores_nothing(
    plan_dir, host_root, child, tmp_path, stale_clock, monkeypatch
):
    def _refuse(*args, **kwargs):
        raise StaleManifestError(PLAN, 1, 2)

    story = _hung_story(child, tmp_path)
    _write_manifest(plan_dir, {STORY: story})
    before = _read_story(plan_dir)
    monkeypatch.setattr(checkpoint, "_commit_wip", _refuse)

    with pytest.raises(StaleManifestError):
        _registered_tool()(PLAN, STORY)

    assert _read_story(plan_dir) == before
