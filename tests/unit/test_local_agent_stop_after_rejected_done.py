"""The oracle loop stops when nothing changes for a while after a rejected done."""
import subprocess

import pytest

from scripts import local_agent_oracle_loop as loop
from scripts.local_agent_loop import LoopState
from tests.unit._local_agent_oracle_test_helpers import (  # noqa: F401
    _isolate_environ,
    lao,
)

STOP_LINE = ("acceptance tests still fail and no file changed in 10 steps "
             "after done was rejected; stopping")
STEERED_LINE = "[run continues: this model is steered, not stopped]"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "t"],
        ["config", "user.email", "t@example.invalid"],
        ["commit", "-q", "--allow-empty", "-m", "base"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    monkeypatch.setattr(lao, "CWD", tmp_path)
    monkeypatch.setattr(lao, "NET_PROGRESS_MAX_STEPS", 1000)
    monkeypatch.setattr(lao, "TIMEOUT", 10**6)
    return tmp_path


def _state(rejected_step=None, rejected_state=None):
    st = LoopState(messages=[], transcript_path=None, expected_paths=set(),
                   start_time=lao.time.monotonic())
    st.rejected_step = rejected_step
    st.rejected_state = rejected_state
    return st


def _guards(st, step):
    return loop.step_guards_impl(vars(lao), st, step)


def _rejected(repo_unused, monkeypatch, step=5):
    monkeypatch.setattr(lao, "oracle_result", lambda: (False, "FAILED"))
    st = _state()
    loop._done_gate(vars(lao), st, step, {})
    return st


@pytest.mark.parametrize("park", [True, False])
def test_stops_after_ten_unchanged_steps(repo, monkeypatch, capsys, park):
    monkeypatch.setattr(lao, "PARK_ENABLED", park)
    st = _rejected(repo, monkeypatch)
    assert _guards(st, 15) == 3
    assert f"[step 15] {STOP_LINE}" in capsys.readouterr().out


def test_continues_after_nine_unchanged_steps(repo, monkeypatch):
    st = _rejected(repo, monkeypatch)
    assert _guards(st, 14) is None


def test_continues_when_state_changed(repo, monkeypatch, capsys):
    st = _rejected(repo, monkeypatch)
    (repo / "new.txt").write_text("x")
    assert _guards(st, 15) is None
    assert STOP_LINE not in capsys.readouterr().out


def test_changed_state_drops_the_count(repo, monkeypatch):
    st = _rejected(repo, monkeypatch)
    (repo / "new.txt").write_text("x")
    _guards(st, 15)
    assert st.rejected_step is None


def test_never_stops_without_a_rejection(repo, capsys):
    assert _guards(_state(), 500) is None
    assert STOP_LINE not in capsys.readouterr().out


def test_steered_line_printed_when_parking_off(repo, monkeypatch, capsys):
    monkeypatch.setattr(lao, "PARK_ENABLED", False)
    monkeypatch.setattr(lao, "NET_PROGRESS_MAX_STEPS", 3)
    assert _guards(_state(), 3) is None
    out = capsys.readouterr().out
    assert out.index("parking") < out.index(STEERED_LINE)


def test_steered_line_absent_when_parking_on(repo, monkeypatch, capsys):
    monkeypatch.setattr(lao, "PARK_ENABLED", True)
    monkeypatch.setattr(lao, "NET_PROGRESS_MAX_STEPS", 3)
    assert _guards(_state(), 3) == 3
    assert STEERED_LINE not in capsys.readouterr().out
