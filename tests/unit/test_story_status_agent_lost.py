"""A story whose agent died with another pipeline instance is handed to resume.

When the instance that ran a story's agent has stopped, the agent is gone but
its work is not finished. check_story_status must answer ``interrupted`` for
such a story instead of grading its branch as a finished attempt. The check
runs after the liveness probe and the lost-worktree check, and only for an
``in_progress`` story with no detached grade started.

The lease store and the instance watch are stubbed at their boundaries. The
shared/local answer comes from the real lease store with only ``shared``
replaced, as in test_agent_liveness_instance.py.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

import pytest

from pipeline import instance as instance_identity
from pipeline import (
    instance_heartbeat,
    leases,
    persistence,
    story_status,
)
from pipeline import server as p

PLAN = "plan"
STORY = "S1"
THIS = "ilc04-this-instance"
OTHER = "ilc04-other-instance"
EVENT = "story_agent_lost"
MESSAGE_PREFIX = f"{STORY} lost its agent when the pipeline instance running it stopped"
LOG_MESSAGE = "story agent lost with its instance; story handed to resume"
GRADING_KEYS = ("grading_pid", "grading_instance", "grading_started_at", "grading_result_path")
REACHED_GRADE = {"status": "sentinel"}


class _NotifySpy:
    def __init__(self):
        self.calls = []

    def __call__(self, plan_name, message, **kwargs):
        self.calls.append((plan_name, message, kwargs))


class _SharedAnswer:
    """The real lease store, with only its ``shared`` answer replaced."""

    def __init__(self, store, shared: bool):
        self._store = store
        self.shared = shared

    def __getattr__(self, name):
        return getattr(self._store, name)


class _Watch:
    """Stands in for ``InstanceWatch``; answers ``is_dead`` as configured."""

    def __init__(self, dead: bool):
        self.dead = dead

    def is_dead(self, instance_id):
        return self.dead


@pytest.fixture(autouse=True)
def this_instance(monkeypatch):
    monkeypatch.setenv(instance_identity.ENV_VAR, THIS)
    instance_identity.reset_for_tests()
    yield THIS
    instance_identity.reset_for_tests()


@pytest.fixture
def spy(monkeypatch):
    notify = _NotifySpy()
    monkeypatch.setattr(persistence, "_notify_user", notify)
    return notify


@pytest.fixture
def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@pytest.fixture
def worktree(tmp_path):
    path = tmp_path / "worktree"
    path.mkdir()
    return str(path)


@pytest.fixture
def local_store(monkeypatch):
    proxy = _SharedAnswer(leases.lease_store(), shared=False)
    monkeypatch.setattr(leases, "lease_store", lambda: proxy)


@pytest.fixture
def shared_store(monkeypatch):
    proxy = _SharedAnswer(leases.lease_store(), shared=True)
    monkeypatch.setattr(leases, "lease_store", lambda: proxy)


def _shared_judged(monkeypatch, dead: bool) -> None:
    monkeypatch.setattr(instance_heartbeat, "watch", lambda: _Watch(dead))


def _write_manifest(plan_dir, stories):
    path = plan_dir / f"{PLAN}.manifest.json"
    path.write_text(json.dumps({"epics": {}, "stories": stories}, indent=2))
    return path


def _story(worktree, pid, **extra):
    story = {
        "status": "in_progress",
        "pid": pid,
        "pid_instance": OTHER,
        "dispatch_attempts": 2,
        "worktree": worktree,
        **extra,
    }
    return story


def _read_story(plan_dir):
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())["stories"][STORY]


def _grading_fields():
    return {
        "grading_pid": 999999,
        "grading_instance": OTHER,
        "grading_started_at": "2026-12-01T00:00:00+00:00",
        "grading_result_path": "/tmp/result.json",
    }


def _stop_before_grade(monkeypatch):
    """Make the first step past the liveness phases answer, so a test sees that grading was reached."""
    monkeypatch.setattr(story_status, "check_empty_launch_log", lambda *_args, **_kwargs: REACHED_GRADE)


def test_should_interrupt_story_when_another_instance_stopped_on_a_local_store(
    plan_dir, spy, local_store, worktree, dead_pid
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "agent_lost"}


def test_should_persist_interrupted_status_when_another_instance_stopped_on_a_local_store(
    plan_dir, spy, local_store, worktree, dead_pid
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    p.check_story_status(PLAN, STORY)

    assert _read_story(plan_dir)["status"] == "interrupted"


def test_should_interrupt_story_when_another_instance_is_judged_dead_on_a_shared_store(
    plan_dir, spy, shared_store, monkeypatch, worktree, dead_pid
):
    _shared_judged(monkeypatch, dead=True)
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "agent_lost"}
    assert _read_story(plan_dir)["status"] == "interrupted"


def test_should_leave_story_running_when_another_instance_is_not_judged_dead(
    plan_dir, spy, shared_store, monkeypatch, worktree, dead_pid
):
    _shared_judged(monkeypatch, dead=False)
    path = _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})
    before = path.read_bytes()

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "running", "pid": dead_pid}
    assert path.read_bytes() == before
    assert spy.calls == []


def test_should_not_start_detached_grade_for_lost_agent(
    plan_dir, spy, local_store, monkeypatch, worktree, dead_pid
):
    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("detached grade must not start for a lost agent")

    monkeypatch.setattr(story_status, "start_detached_grade", _must_not_run)
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result["reason"] == "agent_lost"
    assert "grading_pid" not in _read_story(plan_dir)


def test_should_keep_dispatch_attempts_pid_and_pid_instance_for_lost_agent(
    plan_dir, spy, local_store, worktree, dead_pid
):
    before = _story(worktree, dead_pid)
    _write_manifest(plan_dir, {STORY: before})

    p.check_story_status(PLAN, STORY)

    after = _read_story(plan_dir)
    assert after["dispatch_attempts"] == before["dispatch_attempts"]
    assert after["pid"] == dead_pid
    assert after["pid_instance"] == OTHER


def test_should_send_one_agent_lost_notification(plan_dir, spy, local_store, worktree, dead_pid):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    p.check_story_status(PLAN, STORY)

    assert len(spy.calls) == 1
    plan_name, message, kwargs = spy.calls[0]
    assert plan_name == PLAN
    assert message == (
        f"{STORY} lost its agent when the pipeline instance running it stopped; "
        "the story will resume from its working copy."
    )
    assert kwargs["event"] == EVENT
    assert kwargs["severity"] == "warning"
    assert kwargs["story_key"] == STORY
    assert kwargs["dedup_key"] == f"story_agent_lost:{STORY}"


def test_should_log_one_warning_when_agent_is_lost(
    plan_dir, spy, local_store, worktree, dead_pid, caplog
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        p.check_story_status(PLAN, STORY)

    records = [r for r in caplog.records if r.getMessage() == LOG_MESSAGE]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].plan == PLAN
    assert records[0].story_key == STORY


def test_should_not_leak_instance_id_or_worktree_path_into_notification_or_log(
    plan_dir, spy, local_store, worktree, dead_pid, caplog
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    with caplog.at_level(logging.DEBUG, logger="pipeline"):
        p.check_story_status(PLAN, STORY)

    assert OTHER not in json.dumps(spy.calls, default=str)
    assert worktree not in json.dumps(spy.calls, default=str)
    assert OTHER not in caplog.text
    assert worktree not in caplog.text


def test_should_report_worktree_lost_and_send_only_its_event_when_worktree_is_missing(
    plan_dir, spy, local_store, tmp_path, dead_pid
):
    missing = str(tmp_path / "not-on-this-host")
    _write_manifest(plan_dir, {STORY: _story(missing, dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "worktree_lost"}
    assert [kwargs["event"] for _, _, kwargs in spy.calls] == ["story_worktree_lost"]


def test_should_reach_grade_when_dead_pid_belongs_to_this_instance(
    plan_dir, spy, local_store, monkeypatch, worktree, dead_pid
):
    _stop_before_grade(monkeypatch)
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid, pid_instance=THIS)})

    result = p.check_story_status(PLAN, STORY)

    assert result == REACHED_GRADE
    assert spy.calls == []


_ABSENT = object()


@pytest.mark.parametrize("pid_instance", [_ABSENT, None, ""], ids=["absent", "none", "empty"])
def test_should_reach_grade_when_dead_pid_has_no_instance(
    plan_dir, spy, local_store, monkeypatch, worktree, dead_pid, pid_instance
):
    _stop_before_grade(monkeypatch)
    story = _story(worktree, dead_pid)
    if pid_instance is _ABSENT:
        del story["pid_instance"]
    else:
        story["pid_instance"] = pid_instance
    _write_manifest(plan_dir, {STORY: story})

    result = p.check_story_status(PLAN, STORY)

    assert result == REACHED_GRADE
    assert spy.calls == []


def test_should_reach_grade_lifecycle_when_story_has_grading_pid(
    plan_dir, spy, local_store, monkeypatch, worktree, dead_pid
):
    _stop_before_grade(monkeypatch)
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid, **_grading_fields())})

    result = p.check_story_status(PLAN, STORY)

    assert result == REACHED_GRADE
    assert spy.calls == []


@pytest.mark.parametrize("status", ["tests_passed", "parked"])
def test_should_not_interrupt_story_in_status_other_than_in_progress(
    plan_dir, spy, local_store, monkeypatch, worktree, dead_pid, status
):
    _stop_before_grade(monkeypatch)
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid, status=status)})

    result = p.check_story_status(PLAN, STORY)

    assert result == REACHED_GRADE
    assert _read_story(plan_dir)["status"] == status
    assert spy.calls == []


def test_second_check_of_lost_agent_returns_interrupted_without_second_notification(
    plan_dir, spy, local_store, worktree, dead_pid
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})
    p.check_story_status(PLAN, STORY)

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid}
    assert len(spy.calls) == 1


def test_helper_should_return_none_and_change_nothing_for_a_story_of_this_instance(
    plan_dir, spy, local_store, worktree
):
    story = _story(worktree, 1, pid_instance=THIS)

    result = story_status.check_agent_lost(PLAN, STORY, story, 1)

    assert result is None
    assert story["status"] == "in_progress"
    assert spy.calls == []
