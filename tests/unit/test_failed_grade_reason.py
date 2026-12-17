"""Failure reasons for a grade that ends `failed`.

Before this change a red lint or dead-code gate left the story with no
`failure_reason`, so the operator saw only "tests failed". Now the lint
gate and the dead-code gate each name their own cause, and a lint failure
wins over a dead-code list left by an earlier grade.

These tests drive `_set_failed_grade_reason` on plain story dicts. The full
`check_story_status` path is covered in test_check_story_status_lint_gate.py
and test_dead_code_gate.py, which already patch the seams it needs.
"""

from pipeline import server  # noqa: F401  (import first: pipeline.* import order)
from pipeline.failure_reasons import LINT_FAILED_REASON, unused_code_reason
from pipeline.story_status import _set_failed_grade_reason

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
# Choosing the reason for a red grade (pure: story dicts only)
# ---------------------------------------------------------------------------

def _grade(**fields):
    """A `failed` story whose test command passed, plus the given fields."""
    story = {"status": "failed", "last_test_check": {"returncode": 0}}
    story.update(fields)
    return story


def _lint(returncode, sha):
    return {"returncode": returncode, "sha": sha,
            "stdout_tail": "", "stderr_tail": ""}


def test_red_tests_name_the_exit_code_not_a_static_gate():
    story = _grade(
        last_test_check={"returncode": 1},
        last_lint_check=_lint(1, "sha1"),
        last_dead_code_check=["pipeline/a.py:f"],
    )

    _set_failed_grade_reason(story, "sha1")

    assert story["failure_reason"] == "tests failed (exit 1)"


def test_red_lint_of_this_grade_names_lint():
    story = _grade(last_lint_check=_lint(1, "sha1"))

    _set_failed_grade_reason(story, "sha1")

    assert story["failure_reason"] == LINT_FAILED_REASON


def test_lint_wins_over_a_stale_dead_code_list():
    """Lint fails this grade, so the dead-code gate never ran and the list
    on the story is from an earlier grade: it must not be named."""
    story = _grade(
        last_lint_check=_lint(1, "sha1"),
        last_dead_code_check=["pipeline/old.py:gone"],
    )

    _set_failed_grade_reason(story, "sha1")

    assert story["failure_reason"] == LINT_FAILED_REASON


def test_lint_record_from_an_earlier_commit_is_not_named():
    """A lint record with another sha was not produced by this grade, so the
    dead-code list of this grade is what is named."""
    story = _grade(
        last_lint_check=_lint(1, "0000000-earlier"),
        last_dead_code_check=["pipeline/a.py:f"],
    )

    _set_failed_grade_reason(story, "sha1")

    assert story["failure_reason"] == "unused code: nothing calls pipeline/a.py:f"


def test_green_lint_names_the_dead_function():
    story = _grade(
        last_lint_check=_lint(0, "sha1"),
        last_dead_code_check=["pipeline/a.py:f"],
    )

    _set_failed_grade_reason(story, "sha1")

    assert story["failure_reason"] == "unused code: nothing calls pipeline/a.py:f"


def test_no_static_cause_leaves_no_reason():
    story = _grade(last_dead_code_check=[])

    _set_failed_grade_reason(story, "sha1")

    assert "failure_reason" not in story


def test_no_static_cause_clears_a_reason_from_an_earlier_grade():
    story = _grade(failure_reason=LINT_FAILED_REASON)

    _set_failed_grade_reason(story, "sha1")

    assert "failure_reason" not in story


def test_missing_test_result_names_no_reason():
    story = {"status": "failed", "failure_reason": "tests failed (exit 1)"}

    _set_failed_grade_reason(story, "sha1")

    assert "failure_reason" not in story
