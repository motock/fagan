"""Tests: ``grade_clean_tree`` = ``shadow`` records what the clean copy decided.

The detached job decides in the worktree exactly as with ``off``; it then runs
the same checks in a clean copy and stores the comparison as
``clean_tree_check``. Only the process boundary, the record store and the check
runner are stubbed.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

# isort: off
import pipeline.merge_reverify as mr

# isort: on
from pipeline import advance_merge
from pipeline.actor import current_namespace
from pipeline.grade_tree import GradeTreeError

PLAN = "P"
KEY = "S-1"
COPY = "/clean/copy"


class _Completed:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


@pytest.fixture
def job(tmp_path, monkeypatch):
    """Run ``main`` with canned check states per directory; returns a runner."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    result_path = tmp_path / "result.json"
    monkeypatch.setattr(
        mr, "read_plan_namespace", lambda plan, requested: (current_namespace(), None)
    )
    monkeypatch.setattr(
        mr.bound_records,
        "get_manifest",
        lambda store, plan: {"epics": {}, "stories": {KEY: {"status": "merging"}}},
    )
    monkeypatch.setattr(
        mr.subprocess, "run", lambda argv, **kwargs: _Completed(stdout="abc123\n")
    )
    state = {"copy_events": [], "disk_at_copy": None}

    def _run(*, mode, worktree_state="pass", copy_state="pass", setup_error=False, copy_raises=None):
        monkeypatch.setattr(mr, "clean_tree_mode", lambda settings: mode)

        @contextmanager
        def _checked(story, wt, settings):
            yield wt

        @contextmanager
        def _clean(story, wt, settings):
            state["disk_at_copy"] = (
                json.loads(result_path.read_text()) if result_path.exists() else None
            )
            if setup_error:
                raise GradeTreeError("clean copy setup failed")
            if copy_raises is not None:
                raise copy_raises
            yield COPY

        def _checks(story, key, tree, settings, with_lint, result):
            wanted = copy_state if tree == COPY else worktree_state
            result["state"] = wanted
            result["error"] = "" if wanted == "pass" else "red"
            result["checks"]["tests"] = wanted

        monkeypatch.setattr(mr, "checked_tree", _checked)
        monkeypatch.setattr(mr, "clean_tree", _clean)
        monkeypatch.setattr(mr, "_run_checks", _checks)
        rc = mr.main([PLAN, KEY, str(worktree), str(result_path)])
        return rc, json.loads(result_path.read_text())

    _run.state = state
    return _run


def test_agreeing_copy_is_recorded_and_the_decision_is_unchanged(job):
    rc, result = job(mode="shadow")

    assert rc == 0
    assert result["state"] == "pass"
    check = result["clean_tree_check"]
    assert check["agrees"] is True
    assert check["state"] == "pass"
    assert check["sha"] == "abc123"
    assert set(check) == {"state", "error", "checks", "agrees", "seconds", "sha"}


def test_worktree_pass_and_copy_fail_keeps_pass_and_disagrees(job):
    _rc, result = job(mode="shadow", copy_state="fail")

    assert result["state"] == "pass"
    assert result["error"] == ""
    assert result["checks"]["tests"] == "pass"
    assert result["clean_tree_check"]["state"] == "fail"
    assert result["clean_tree_check"]["agrees"] is False


def test_worktree_fail_and_copy_pass_keeps_fail(job):
    rc, result = job(mode="shadow", worktree_state="fail", copy_state="pass")

    assert rc == 0
    assert result["state"] == "fail"
    assert result["error"] == "red"
    assert result["clean_tree_check"]["state"] == "pass"
    assert result["clean_tree_check"]["agrees"] is False


def test_setup_failure_is_recorded_as_error_and_the_decision_stands(job):
    rc, result = job(mode="shadow", setup_error=True)

    assert rc == 0
    assert result["state"] == "pass"
    assert result["clean_tree_check"]["state"] == "error"
    assert result["clean_tree_check"]["agrees"] is False
    assert result["clean_tree_check"]["error"] == "clean copy setup failed"


def test_other_exception_records_its_class_name_only(job):
    _rc, result = job(mode="shadow", copy_raises=ValueError("token=s3cret"))

    assert result["state"] == "pass"
    assert result["clean_tree_check"]["state"] == "error"
    assert result["clean_tree_check"]["error"] == "clean copy raised ValueError"
    assert "s3cret" not in json.dumps(result)


@pytest.mark.parametrize("mode", ["off", "on"])
def test_other_modes_record_no_clean_tree_check(job, mode):
    _rc, result = job(mode=mode)

    assert "clean_tree_check" not in result


def test_deciding_result_is_on_disk_before_the_shadow_run(job):
    job(mode="shadow", worktree_state="fail")

    on_disk = job.state["disk_at_copy"]
    assert on_disk is not None
    assert on_disk["state"] == "fail"
    assert "clean_tree_check" not in on_disk


def test_gate_copies_the_record_to_the_story(tmp_path, monkeypatch):
    head = "abc123"
    record = {"state": "pass", "agrees": True, "seconds": 1.5, "sha": head}
    monkeypatch.setattr(mr, "detached_enabled", lambda: True)
    monkeypatch.setattr(
        advance_merge,
        "collect_merge_reverify",
        lambda job, timeout: {"state": "pass", "sha": head, "clean_tree_check": record},
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    story = {
        "status": "pr_open",
        "worktree": str(worktree),
        "merge_reverify": {"pid": 1, "sha": head},
    }

    advance_merge._merge_reverify_gate("go", KEY, story, str(worktree), head, {})

    assert story["clean_tree_check"] == record


def test_gate_ignores_a_record_that_is_not_a_dict(tmp_path, monkeypatch):
    head = "abc123"
    monkeypatch.setattr(mr, "detached_enabled", lambda: True)
    monkeypatch.setattr(
        advance_merge,
        "collect_merge_reverify",
        lambda job, timeout: {"state": "pass", "sha": head, "clean_tree_check": "x"},
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    story = {
        "status": "pr_open",
        "worktree": str(worktree),
        "merge_reverify": {"pid": 1, "sha": head},
    }

    advance_merge._merge_reverify_gate("go", KEY, story, str(worktree), head, {})

    assert "clean_tree_check" not in story
