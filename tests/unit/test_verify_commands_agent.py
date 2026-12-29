"""Agent-side behaviour of ``verify_commands`` (LOCAL_AGENT_VERIFY_COMMANDS).

Both local loops end a run as done only after every listed command exits 0;
``finish_if_green`` never runs them.
"""

from __future__ import annotations

import json

import pytest

from pipeline import server as p
from pipeline import story_status_failures as failures
from pipeline.config import VERIFY_FAILED_MARKER
from scripts import local_agent_loop, local_agent_oracle_loop, local_agent_verify
from scripts.local_agent_loop import BREAK, LoopState
from tests.unit._local_agent_oracle_test_helpers import _isolate_environ, lao  # noqa: F401
from tests.unit._local_agent_test_helpers import la

ENV = "LOCAL_AGENT_VERIFY_COMMANDS"
MARKER = "[ended without done — verify command failed]"


def _set(monkeypatch, commands):
    monkeypatch.setenv(ENV, json.dumps(commands))


def _state():
    return LoopState(messages=[], transcript_path=None, expected_paths=None, start_time=0.0)


@pytest.fixture
def oracle(monkeypatch, tmp_path):
    commits = []
    monkeypatch.setattr(lao, "CWD", tmp_path)
    monkeypatch.setattr(lao, "ACCEPTANCE_PATHS", ["tests/a.py"])
    monkeypatch.setattr(lao, "oracle_result", lambda: (True, ""))
    monkeypatch.setattr(lao, "_full_suite_result", lambda: (True, "", None))
    monkeypatch.setattr(lao, "worktree_dirty", lambda: True)
    monkeypatch.setattr(lao, "auto_commit", lambda reason: commits.append(reason))
    monkeypatch.setattr(lao, "write_done_marker", lambda rc: None)
    monkeypatch.setattr(lao, "_FEEDBACK_NUDGED", False, raising=False)
    monkeypatch.setattr(lao, "_VERIFY_NUDGED", False, raising=False)
    monkeypatch.setattr(lao, "REVIEW_FEEDBACK_REWORK", False)
    monkeypatch.setattr(lao, "REWORK_FULL_SUITE", False)
    monkeypatch.setattr(lao, "FULL_SUITE_DONE_BAR", False)
    lao._reset_suite_rejections()
    return commits


def _oracle_done(st):
    return local_agent_oracle_loop._done_gate(vars(lao), st, 3, {"summary": "ok"})


# ---------- the runner ----------

def test_runner_returns_none_when_every_command_passes(tmp_path):
    assert local_agent_verify.run_verify_commands(tmp_path, ["true", "echo hi"]) is None


def test_runner_stops_at_the_first_failure_with_its_output(tmp_path):
    marker = tmp_path / "ran"

    result = local_agent_verify.run_verify_commands(
        tmp_path, ["echo boom-output; exit 3", f"touch {marker}"])

    assert result[0] == "echo boom-output; exit 3"
    assert "boom-output" in result[1]
    assert not marker.exists()


def test_runner_keeps_only_the_last_3000_characters(tmp_path):
    command = "python3 -c \"print('x' * 5000 + 'END'); raise SystemExit(1)\""

    _, tail = local_agent_verify.run_verify_commands(tmp_path, [command])

    assert len(tail) <= 3000 and tail.rstrip().endswith("END")


def test_runner_runs_in_the_given_directory(tmp_path):
    assert local_agent_verify.run_verify_commands(tmp_path, ["test -f here"]) is not None
    (tmp_path / "here").write_text("")
    assert local_agent_verify.run_verify_commands(tmp_path, ["test -f here"]) is None


def test_running_out_of_the_budget_is_a_failure_that_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(local_agent_verify, "VERIFY_BUDGET_SECONDS", 1)

    result = local_agent_verify.run_verify_commands(tmp_path, ["sleep 20"])

    assert result[0] == "sleep 20"
    assert "budget" in result[1]


def test_the_budget_is_shared_by_all_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(local_agent_verify, "VERIFY_BUDGET_SECONDS", 1)

    result = local_agent_verify.run_verify_commands(tmp_path, ["sleep 0.7", "sleep 0.7", "true"])

    assert result is not None and "budget" in result[1]


def test_commands_are_read_from_the_environment(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert local_agent_verify.verify_commands() == []
    monkeypatch.setenv(ENV, "not json")
    assert local_agent_verify.verify_commands() == []
    _set(monkeypatch, ["a", "b"])
    assert local_agent_verify.verify_commands() == ["a", "b"]


def test_budget_plus_run_limit_stays_below_the_watchdog():
    from pipeline.config import DISPATCH_WATCHDOG_SECONDS

    assert local_agent_verify.VERIFY_BUDGET_SECONDS + 2700 < DISPATCH_WATCHDOG_SECONDS


def test_marker_constant():
    assert VERIFY_FAILED_MARKER == MARKER == local_agent_verify.VERIFY_FAILED_MARKER


# ---------- finish_if_green ----------

def test_green_acceptance_neither_ends_the_run_nor_runs_a_command(monkeypatch, tmp_path, oracle):
    sentinel = tmp_path / "ran"
    _set(monkeypatch, [f"touch {sentinel}"])
    messages = []

    assert lao.finish_if_green(1, messages) is False
    assert lao.finish_if_green(2, messages) is False

    assert not sentinel.exists()
    assert oracle == []
    assert len(messages) == 1
    assert "call done" in messages[0]["content"]


def test_without_commands_finish_if_green_commits_and_ends_at_once(oracle):
    messages = []

    assert lao.finish_if_green(1, messages) is True

    assert oracle == [lao.GREEN_COMMIT_SUBJECT]
    assert messages == []


# ---------- the oracle done gate ----------

def test_oracle_done_with_a_failing_command_is_rejected_with_its_output(monkeypatch, oracle):
    _set(monkeypatch, ["echo broken-here; exit 1"])
    st = _state()

    assert _oracle_done(st) == BREAK

    assert oracle == []
    assert "echo broken-here; exit 1" in st.messages[-1]["content"]
    assert "broken-here" in st.messages[-1]["content"]


def test_oracle_done_with_passing_commands_ends_the_run(monkeypatch, oracle):
    _set(monkeypatch, ["true", "echo ok"])

    assert _oracle_done(_state()) == 0
    assert oracle == [lao.GREEN_COMMIT_SUBJECT]


def test_oracle_third_failure_commits_and_prints_the_marker_last(monkeypatch, oracle, capsys):
    _set(monkeypatch, ["exit 1"])
    st = _state()

    outcomes = [_oracle_done(st) for _ in range(3)]

    assert outcomes == [BREAK, BREAK, 2]
    assert oracle == ["wip: verify command failed"]
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-1] == f"{MARKER} exit 1"


def test_commands_run_in_addition_to_the_full_suite(monkeypatch, oracle):
    _set(monkeypatch, ["true"])
    monkeypatch.setattr(lao, "FULL_SUITE_DONE_BAR", True)
    monkeypatch.setattr(lao, "_full_suite_result", lambda: (False, "suite red", None))

    assert _oracle_done(_state()) == BREAK
    assert oracle == []


# ---------- the base loop ----------

@pytest.fixture
def base(monkeypatch, tmp_path):
    commits = []
    monkeypatch.setattr(la, "CWD", tmp_path)
    monkeypatch.setattr(la, "auto_wip_commit", lambda reason: commits.append(reason))
    monkeypatch.setattr(la, "REWORK_FULL_SUITE", False)
    monkeypatch.setattr(la, "FULL_SUITE_DONE_BAR", False)
    monkeypatch.setattr(la, "emit_step_line", lambda *a, **k: "")
    return commits


def _base_done(monkeypatch, st, dirty):
    monkeypatch.setattr(la, "worktree_dirty", lambda: dirty)
    return local_agent_loop._done_gate(vars(la), st, 3, [], 0, {"summary": "ok"})


def test_clean_done_with_a_failing_command_is_rejected(monkeypatch, base):
    _set(monkeypatch, ["echo nope; exit 1"])
    st = _state()

    assert _base_done(monkeypatch, st, dirty=False) == BREAK
    assert "nope" in st.messages[-1]["content"]


def test_clean_done_with_passing_commands_ends_the_run(monkeypatch, base):
    _set(monkeypatch, ["true"])

    assert _base_done(monkeypatch, _state(), dirty=False) == 0


def test_clean_done_without_commands_ends_the_run(monkeypatch, base):
    monkeypatch.delenv(ENV, raising=False)

    assert _base_done(monkeypatch, _state(), dirty=False) == 0


def test_dirty_auto_accept_is_gated_by_the_commands(monkeypatch, base):
    _set(monkeypatch, ["exit 1"])
    st = _state()
    st.done_rejections = 1  # the next dirty done is the auto-accept one

    assert _base_done(monkeypatch, st, dirty=True) == BREAK
    assert base == []

    _set(monkeypatch, ["true"])
    st.done_rejections = 1
    assert _base_done(monkeypatch, st, dirty=True) == 0
    assert base == ["commit enforcement"]


def test_base_third_failure_commits_and_prints_the_marker_last(monkeypatch, base, capsys):
    _set(monkeypatch, ["exit 1"])
    st = _state()

    outcomes = [_base_done(monkeypatch, st, dirty=False) for _ in range(3)]

    assert outcomes == [BREAK, BREAK, 2]
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-1] == f"{MARKER} exit 1"


def test_step_cap_auto_done_does_not_finish_while_a_command_fails(monkeypatch, tmp_path):
    from scripts.local_agent_git import _step_cap_auto_done_impl

    class _Res:
        returncode = 0
        stdout = "base\n"

    def fake_git(*args):
        res = _Res()
        if args[0] == "diff":
            res.stdout = "pipeline/x.py\n"
        return res

    origin = {"git": fake_git, "_full_suite_result": lambda: (True, "", None), "CWD": tmp_path}

    _set(monkeypatch, ["exit 1"])
    assert _step_cap_auto_done_impl(origin) is False
    _set(monkeypatch, ["true"])
    assert _step_cap_auto_done_impl(origin) is True
    monkeypatch.delenv(ENV, raising=False)
    assert _step_cap_auto_done_impl(origin) is True


def test_local_agent_reexports_the_verify_functions():
    for name in ("verify_commands", "run_verify_commands", "reject_done_for_verify"):
        assert getattr(la, name) is getattr(local_agent_verify, name)


# ---------- check_story_status ----------

def test_marker_last_line_parks_the_story_with_the_command(tmp_path, plan_dir, monkeypatch):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "agent.log").write_text(f"[step 3] bash: ls\n{MARKER} make test\n")
    story = {"summary": "thing", "status": "in_progress", "pid": 4242, "worktree": str(worktree),
             "rework_attempts": 1, "review_feedback": "fix x"}
    (plan_dir / "vc.manifest.json").write_text(json.dumps({"epics": {}, "stories": {"S1": story}}))
    monkeypatch.setattr(
        p.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))

    class _Git:
        returncode = 0
        stdout = "deadbeef\n"
        stderr = ""

    monkeypatch.setattr(p.subprocess, "run", lambda cmd, **kw: _Git())
    monkeypatch.setattr(failures.persistence, "_notify_user", lambda *a, **kw: None)

    result = p.check_story_status("vc", "S1")

    saved = json.loads((plan_dir / "vc.manifest.json").read_text())["stories"]["S1"]
    assert result["status"] == "parked"
    assert saved["status"] == "parked"
    assert saved["parked_reason"] == "verify command failed: make test"
    assert "last_test_check" not in saved
    assert saved["rework_attempts"] == 1
