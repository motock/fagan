"""A job runner that did not complete the test run is named, not a failed test.

A configured command wrap that could not run the tests exits 124, 125 or 126
and names its reason on the last stderr line. The failed-grade reason must say
the runner did not complete the run, and must not reuse the exit-code wording
that sends an operator looking for a test fault.

These tests drive `_set_failed_grade_reason` on plain story dicts.
"""

import pytest

from pipeline import (
    server,  # noqa: F401  (import first: pipeline.* import order)
    tenant_exec,
)
from pipeline.story_status import _set_failed_grade_reason

RUNNER_LINE = "job runner: toolchain_setting_unreadable"
RUNNER_REASON = (
    "the job runner did not complete the test run (toolchain_setting_unreadable)"
)


def _red_story(returncode, **last_test_check):
    return {
        "status": "failed",
        "last_test_check": {"returncode": returncode, **last_test_check},
    }


def _configure_wrap(monkeypatch):
    monkeypatch.setenv(tenant_exec.WRAP_PLUGIN_ENV, "wrap.module:factory")


def test_wrapped_runner_refusal_names_the_job_runner_code(monkeypatch):
    _configure_wrap(monkeypatch)
    story = _red_story(126, stderr_tail=f"some wrap line\n{RUNNER_LINE}\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == RUNNER_REASON


@pytest.mark.parametrize("returncode", [124, 125])
def test_wrapped_runner_refusal_of_any_incomplete_code_is_named(monkeypatch, returncode):
    _configure_wrap(monkeypatch)
    story = _red_story(returncode, stderr_tail=f"{RUNNER_LINE}\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == RUNNER_REASON


def test_wrapped_126_with_plain_stderr_keeps_exit_code_and_hides_stderr(monkeypatch):
    _configure_wrap(monkeypatch)
    story = _red_story(126, stderr_tail="sh: permission denied\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == "tests failed (exit 126)"
    assert "permission denied" not in story["failure_reason"]


def test_unwrapped_126_with_runner_line_keeps_exit_code(monkeypatch):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    story = _red_story(126, stderr_tail=f"{RUNNER_LINE}\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == "tests failed (exit 126)"


def test_wrapped_ordinary_failure_with_runner_line_keeps_exit_code(monkeypatch):
    _configure_wrap(monkeypatch)
    story = _red_story(1, stderr_tail=f"{RUNNER_LINE}\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == "tests failed (exit 1)"


@pytest.mark.parametrize("missing", [{}, {"stderr_tail": None}])
def test_missing_stderr_tail_keeps_exit_code(monkeypatch, missing):
    _configure_wrap(monkeypatch)
    story = {"status": "failed", "last_test_check": {"returncode": 126, **missing}}

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == "tests failed (exit 126)"


def test_wrapped_not_found_keeps_the_not_found_text(monkeypatch):
    _configure_wrap(monkeypatch)
    story = _red_story(127, stderr_tail=f"{RUNNER_LINE}\n")

    _set_failed_grade_reason(story, None)

    assert story["failure_reason"] == "test command not found on the pipeline host (exit 127)"
