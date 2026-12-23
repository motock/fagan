"""A story whose agent is gone and whose worktree is missing is handed to resume.

check_story_status runs the post-liveness steps (launch log, infra, step cap,
tamper, test command, detached grade) against the story's worktree. When that
directory is not on this host those steps raise or record a false failure. The
lost-worktree check runs once the agent is judged GONE and answers
``interrupted`` instead, without touching dispatch_attempts or the pid.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import (
    instance,
    persistence,
    process_liveness,
    story_status,
    story_status_liveness,
)
from pipeline import server as p

PLAN = "plan"
STORY = "S1"
GRADING_KEYS = ("grading_pid", "grading_instance", "grading_started_at", "grading_result_path")
EVENT = "story_worktree_lost"


class _NotifySpy:
    def __init__(self):
        self.calls = []

    def __call__(self, plan_name, message, **kwargs):
        self.calls.append((plan_name, message, kwargs))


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
def missing_worktree(tmp_path):
    return str(tmp_path / "not-on-this-host")


def _write_manifest(plan_dir, stories):
    path = plan_dir / f"{PLAN}.manifest.json"
    path.write_text(json.dumps({"epics": {}, "stories": stories}, indent=2))
    return path


def _story(worktree, pid, **extra):
    story = {
        "status": "in_progress",
        "pid": pid,
        "pid_instance": instance.instance_id(),
        "dispatch_attempts": 2,
        **extra,
    }
    if worktree is not _ABSENT:
        story["worktree"] = worktree
    return story


_ABSENT = object()


def _read_story(plan_dir):
    return json.loads((plan_dir / f"{PLAN}.manifest.json").read_text())["stories"][STORY]


def _grading_fields():
    return {
        "grading_pid": 999999,
        "grading_instance": "some-instance",
        "grading_started_at": "2026-12-01T00:00:00+00:00",
        "grading_result_path": "/tmp/result.json",
    }


def test_should_interrupt_story_when_worktree_is_absent(plan_dir, spy, missing_worktree, dead_pid):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid, **_grading_fields())})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "worktree_lost"}


def test_should_persist_interrupted_status_for_lost_worktree(plan_dir, spy, missing_worktree, dead_pid):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid)})

    p.check_story_status(PLAN, STORY)

    assert _read_story(plan_dir)["status"] == "interrupted"


def test_should_keep_dispatch_attempts_pid_and_pid_instance_for_lost_worktree(
    plan_dir, spy, missing_worktree, dead_pid
):
    before = _story(missing_worktree, dead_pid)
    _write_manifest(plan_dir, {STORY: before})

    p.check_story_status(PLAN, STORY)

    after = _read_story(plan_dir)
    assert after["dispatch_attempts"] == before["dispatch_attempts"]
    assert after["pid"] == dead_pid
    assert after["pid_instance"] == before["pid_instance"]


def test_should_remove_detached_grade_bookkeeping_for_lost_worktree(
    plan_dir, spy, missing_worktree, dead_pid
):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid, **_grading_fields())})

    p.check_story_status(PLAN, STORY)

    after = _read_story(plan_dir)
    assert not any(key in after for key in GRADING_KEYS)


def test_should_send_one_worktree_lost_notification(plan_dir, spy, missing_worktree, dead_pid):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid)})

    p.check_story_status(PLAN, STORY)

    assert len(spy.calls) == 1
    plan_name, message, kwargs = spy.calls[0]
    assert plan_name == PLAN
    assert STORY in message
    assert kwargs["event"] == EVENT
    assert kwargs["severity"] == "warning"
    assert kwargs["story_key"] == STORY
    assert kwargs["dedup_key"] == f"story_worktree_lost:{STORY}"


def test_should_log_one_warning_for_lost_worktree(
    plan_dir, spy, missing_worktree, dead_pid, caplog
):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid)})

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        p.check_story_status(PLAN, STORY)

    records = [r for r in caplog.records if r.getMessage() == "story worktree missing; story handed to resume"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].plan == PLAN
    assert records[0].story_key == STORY


def test_should_not_leak_worktree_path_into_notification_or_log(
    plan_dir, spy, missing_worktree, dead_pid, caplog
):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid)})

    with caplog.at_level(logging.DEBUG, logger="pipeline"):
        p.check_story_status(PLAN, STORY)

    assert missing_worktree not in json.dumps(spy.calls, default=str)
    assert missing_worktree not in caplog.text


@pytest.mark.parametrize("worktree", [_ABSENT, None, 42, ""], ids=["absent", "none", "non_string", "empty"])
def test_should_treat_missing_or_invalid_worktree_value_as_lost(
    plan_dir, spy, dead_pid, worktree
):
    _write_manifest(plan_dir, {STORY: _story(worktree, dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "worktree_lost"}
    assert _read_story(plan_dir)["status"] == "interrupted"


def test_should_treat_symlink_to_directory_as_lost(plan_dir, spy, tmp_path, dead_pid):
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    _write_manifest(plan_dir, {STORY: _story(str(link), dead_pid)})

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid, "reason": "worktree_lost"}


def test_helper_should_return_none_for_present_worktree(plan_dir, spy, tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    story = _story(str(worktree), 1)

    result = story_status_liveness.check_worktree_lost(PLAN, STORY, story, {"stories": {}}, 1, str(worktree))

    assert result is None
    assert story["status"] == "in_progress"
    assert spy.calls == []


def test_should_not_reach_lost_check_while_agent_is_running(plan_dir, spy, monkeypatch, missing_worktree):
    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("worktree-lost check must not run for a running agent")

    monkeypatch.setattr(story_status, "check_worktree_lost", _must_not_run)
    pid = os.getpid()
    path = _write_manifest(plan_dir, {STORY: _story(missing_worktree, pid, pid_instance=None)})
    before = path.read_bytes()

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "running", "pid": pid}
    assert path.read_bytes() == before
    assert spy.calls == []


def test_should_not_reach_lost_check_while_agent_is_elsewhere(plan_dir, spy, monkeypatch, missing_worktree):
    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("worktree-lost check must not run for an agent on another instance")

    monkeypatch.setattr(story_status, "check_worktree_lost", _must_not_run)
    monkeypatch.setattr(process_liveness, "owner_state", lambda pid, instance: process_liveness.Owner.ELSEWHERE)
    path = _write_manifest(plan_dir, {STORY: _story(missing_worktree, 4242, pid_instance="other-instance")})
    before = path.read_bytes()

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "running", "pid": 4242}
    assert path.read_bytes() == before
    assert spy.calls == []


def test_second_check_of_lost_story_returns_interrupted_without_second_notification(
    plan_dir, spy, missing_worktree, dead_pid
):
    _write_manifest(plan_dir, {STORY: _story(missing_worktree, dead_pid)})
    p.check_story_status(PLAN, STORY)

    result = p.check_story_status(PLAN, STORY)

    assert result == {"status": "interrupted", "pid": dead_pid}
    assert len(spy.calls) == 1


def test_helper_should_return_none_when_probe_raises_oserror(plan_dir, spy, monkeypatch, missing_worktree):
    def _denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "is_symlink", _denied)
    monkeypatch.setattr(Path, "is_dir", _denied)
    story = _story(missing_worktree, 1)

    result = story_status_liveness.check_worktree_lost(PLAN, STORY, story, {"stories": {}}, 1, missing_worktree)

    assert result is None
    assert story["status"] == "in_progress"
    assert spy.calls == []
