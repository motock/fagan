"""Failure reasons for a grade that ends `failed` while its test command passed.

Before this change a red lint or dead-code gate left the story with no
`failure_reason`, so the operator saw only "tests failed". Now the lint
gate and the dead-code gate each name their own cause, and a lint failure
wins over a dead-code list left by an earlier grade.
"""

import json
import subprocess

import pytest

from pipeline import server as p
from pipeline.failure_reasons import LINT_FAILED_REASON, unused_code_reason

# ---------------------------------------------------------------------------
# Reason text
# ---------------------------------------------------------------------------

def test_lint_failed_reason_text():
    assert LINT_FAILED_REASON == "lint failed after passing tests"


def test_unused_code_reason_names_one_function():
    assert unused_code_reason(["pipeline/a.py:f"]) == (
        "unused code: nothing calls pipeline/a.py:f"
    )


def test_unused_code_reason_lists_up_to_three_names_exactly():
    assert unused_code_reason(
        ["pipeline/a.py:f", "pipeline/b.py:g", "pipeline/c.py:h"]
    ) == "unused code: nothing calls pipeline/a.py:f, pipeline/b.py:g, pipeline/c.py:h"


def test_unused_code_reason_counts_names_past_three():
    names = [f"pipeline/m{i}.py:f{i}" for i in range(5)]
    assert unused_code_reason(names) == (
        "unused code: nothing calls pipeline/m0.py:f0, pipeline/m1.py:f1, "
        "pipeline/m2.py:f2 and 2 more"
    )


def test_unused_code_reason_stays_within_300_characters():
    long_names = [f"pipeline/{'x' * 150}.py:f{i}" for i in range(3)]
    reason = unused_code_reason(long_names)
    assert len(reason) <= 300
    assert reason.startswith("unused code: nothing calls pipeline/")


# ---------------------------------------------------------------------------
# check_story_status wiring
# ---------------------------------------------------------------------------

@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    return d


def _read_story(plan_dir, plan_name, story_key):
    manifest = json.loads((plan_dir / f"{plan_name}.manifest.json").read_text())
    return manifest["stories"][story_key]


def _grade(plan_dir, monkeypatch, *, story_extra=None, test_rc=0,
           lint_rc=None, dead=None):
    """Grade story S1 once. `lint_rc` None means no lint signal this grade;
    `dead` is what the dead-code gate returns when it runs."""
    worktree = plan_dir / "wt"
    worktree.mkdir()
    (worktree / "agent.log").write_text("[step 0] bash: pwd\n")
    story = {"summary": "thing", "status": "in_progress",
             "pid": 4242, "worktree": str(worktree)}
    story.update(story_extra or {})
    (plan_dir / "dc.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": {"S1": story}}, indent=2)
    )
    monkeypatch.setattr(
        p.os, "kill",
        lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()),
    )
    monkeypatch.setattr(p, "detect_test_command", lambda wt: (wt, ["pytest", "-q"]))
    monkeypatch.setattr(p, "_worktree_has_new_commits", lambda *a, **k: True)
    monkeypatch.setattr(p, "_default_branch", lambda: "master")
    if lint_rc is None:
        monkeypatch.setattr(p, "detect_lint_command", lambda wt: None)
    else:
        monkeypatch.setattr(
            p, "detect_lint_command", lambda wt: (wt, ["ruff", "check", "."]),
        )

    def fake_run(cmd, **kwargs):
        if "ruff" in cmd:
            return subprocess.CompletedProcess(cmd, lint_rc, stdout="", stderr="")
        if "pytest" in cmd:
            return subprocess.CompletedProcess(cmd, test_rc, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(p.subprocess, "run", fake_run)
    monkeypatch.setattr(
        p, "_find_dead_new_functions", lambda wt, base: list(dead or []),
    )
    result = p.check_story_status("dc", "S1")
    return result, _read_story(plan_dir, "dc", "S1")


def test_dead_code_failure_names_the_unused_function(plan_dir, monkeypatch):
    result, story = _grade(
        plan_dir, monkeypatch, dead=["pipeline/a.py:f"],
    )
    assert result["status"] == "failed"
    assert story["failure_reason"] == "unused code: nothing calls pipeline/a.py:f"


def test_lint_failure_after_passing_tests_names_lint(plan_dir, monkeypatch):
    result, story = _grade(plan_dir, monkeypatch, lint_rc=1)
    assert result["status"] == "failed"
    assert story["failure_reason"] == LINT_FAILED_REASON


def test_red_tests_keep_the_exit_code_reason_not_lint(plan_dir, monkeypatch):
    result, story = _grade(plan_dir, monkeypatch, test_rc=1, lint_rc=1)
    assert result["status"] == "failed"
    assert story["failure_reason"] == "tests failed (exit 1)"


def test_lint_failure_wins_over_a_stale_dead_code_list(plan_dir, monkeypatch):
    """Lint fails this grade, so the dead-code gate never runs and the
    list on the manifest is from an earlier grade: it must not be named."""
    result, story = _grade(
        plan_dir, monkeypatch, lint_rc=1,
        story_extra={"last_dead_code_check": ["pipeline/old.py:gone"]},
    )
    assert result["status"] == "failed"
    assert story["failure_reason"] == LINT_FAILED_REASON


def test_lint_failure_from_an_earlier_commit_is_not_named(plan_dir, monkeypatch):
    """A lint record whose sha is not this grade's is stale: the grade ran
    no lint, so the dead-code finding of this grade is what is named."""
    result, story = _grade(
        plan_dir, monkeypatch, dead=["pipeline/a.py:f"],
        story_extra={"last_lint_check": {
            "returncode": 1, "sha": "0000000-earlier", "stdout_tail": "",
            "stderr_tail": "",
        }},
    )
    assert result["status"] == "failed"
    assert story["failure_reason"] == "unused code: nothing calls pipeline/a.py:f"


def test_passing_grade_removes_a_stale_lint_reason(plan_dir, monkeypatch):
    result, story = _grade(
        plan_dir, monkeypatch,
        story_extra={"failure_reason": LINT_FAILED_REASON},
    )
    assert result["status"] == "tests_passed"
    assert "failure_reason" not in story
