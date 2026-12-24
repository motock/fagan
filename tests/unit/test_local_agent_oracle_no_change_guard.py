"""Oracle-variant run termination when the acceptance tests pass before any change.

A green oracle at the start of a run says nothing about the task, so an
unchanged branch must not end the run on its own. A red oracle that a change
turns green still ends the run on that step. Reviewer-feedback rework rounds
keep their own done rule.
"""
import subprocess

import pytest

from tests.unit._local_agent_oracle_test_helpers import (  # noqa: F401
    _isolate_environ,
    _sequence_chat,
    lao,
)

FIXTURE = "tests/test_fixture.py"
NOTICE = "already pass before any change"


@pytest.fixture
def run(tmp_path, monkeypatch):
    fixture = tmp_path / FIXTURE
    fixture.parent.mkdir()
    fixture.write_text("def test_x():\n    pass\n")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "t"],
        ["config", "user.email", "t@example.invalid"],
        ["add", "-A"],
        ["commit", "-qm", "base"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    monkeypatch.setattr(lao, "CWD", tmp_path)
    monkeypatch.setattr(lao, "ACCEPTANCE_PATHS", [FIXTURE])
    monkeypatch.setattr(lao, "REWORK_FULL_SUITE", False)
    monkeypatch.setattr(lao, "FULL_SUITE_DONE_BAR", False)
    monkeypatch.setattr(lao, "REVIEW_FEEDBACK_REWORK", False)

    def drive(test_command, script):
        monkeypatch.setattr(lao.p, "detect_test_command", lambda cwd: (tmp_path, test_command))
        fake, calls = _sequence_chat(script)
        monkeypatch.setattr(lao, "chat", fake)
        rc = lao.main()
        return rc, calls

    return drive


def test_read_only_bash_step_does_not_end_run_when_green_at_start(run):
    rc, calls = run(["true"], [
        ("bash", {"command": "git status"}),
        ("done", {"summary": "ok"}),
    ])
    assert (rc, len(calls)) == (0, 2)


def test_later_edit_does_not_end_run_when_green_at_start(run):
    rc, calls = run(["true"], [
        ("bash", {"command": "git status"}),
        ("create_file", {"path": "x.txt", "content": "hi"}),
        ("done", {"summary": "ok"}),
    ])
    assert (rc, len(calls)) == (0, 3)


def test_edit_as_first_step_does_not_end_run_when_green_at_start(run):
    rc, calls = run(["true"], [
        ("create_file", {"path": "x.txt", "content": "hi"}),
        ("done", {"summary": "ok"}),
    ])
    assert (rc, len(calls)) == (0, 2)


def test_edit_as_first_step_ends_run_when_it_turns_red_tests_green(run):
    rc, calls = run(["test", "-f", "x.txt"], [
        ("create_file", {"path": "x.txt", "content": "hi"}),
        ("done", {"summary": "not reached"}),
    ])
    assert (rc, len(calls)) == (0, 1)


def test_notice_is_sent_once_across_several_green_steps(run):
    _, calls = run(["true"], [
        ("bash", {"command": "git status"}),
        ("bash", {"command": "git status"}),
        ("bash", {"command": "git status"}),
        ("done", {"summary": "ok"}),
    ])
    final_messages = calls[-1]
    notices = [m for m in final_messages if NOTICE in str(m.get("content", ""))]
    assert len(notices) == 1


def test_red_at_start_ends_run_on_the_change_that_turns_tests_green(run):
    rc, calls = run(["test", "-f", "x.txt"], [
        ("bash", {"command": "git status"}),
        ("create_file", {"path": "x.txt", "content": "hi"}),
        ("done", {"summary": "not reached"}),
    ])
    assert (rc, len(calls)) == (0, 2)


def test_read_only_steps_do_not_rerun_the_oracle(run, monkeypatch):
    runs = []
    real_oracle = lao.oracle_result

    def counting_oracle():
        runs.append(True)
        return real_oracle()

    monkeypatch.setattr(lao, "oracle_result", counting_oracle)
    run(["true"], [
        ("bash", {"command": "git status"}),
        ("bash", {"command": "git status"}),
        ("bash", {"command": "git status"}),
        ("done", {"summary": "ok"}),
    ])
    # Once before the first turn, once when `done` is called.
    assert len(runs) == 2


def test_reviewer_feedback_rework_round_keeps_its_own_done_rule(run, monkeypatch):
    monkeypatch.setattr(lao, "REVIEW_FEEDBACK_REWORK", True)
    _, calls = run(["true"], [
        ("create_file", {"path": "x.txt", "content": "hi"}),
        ("done", {"summary": "ok"}),
    ])
    final_messages = calls[-1]
    assert not [m for m in final_messages if NOTICE in str(m.get("content", ""))]
    assert len(calls) == 2
