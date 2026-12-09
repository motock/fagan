"""Per-worktree pytest temp roots (PYTEST_DEBUG_TEMPROOT).

Concurrent pytest sessions run as one OS user share ``<tmp>/pytest-of-<user>``;
each new session prunes all but the newest folders, so a fourth session deletes
a folder an older one still uses. Giving each worktree its own root avoids that.
"""

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import pytest_temproot

ENV_VAR = "PYTEST_DEBUG_TEMPROOT"


@pytest.fixture
def tmp_tempdir(tmp_path, monkeypatch):
    """Point tempfile.gettempdir() at an isolated folder for this test."""
    monkeypatch.setattr(pytest_temproot.tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


def test_two_worktrees_get_two_roots(tmp_tempdir):
    a = pytest_temproot.temproot_for(Path("/work/alpha"))
    b = pytest_temproot.temproot_for(Path("/work/beta"))
    assert a != b


def test_same_worktree_gets_same_root_twice(tmp_tempdir):
    first = pytest_temproot.temproot_for(Path("/work/alpha"))
    second = pytest_temproot.temproot_for(Path("/work/alpha"))
    assert first == second


def test_root_is_created_mode_0700(tmp_tempdir):
    root = pytest_temproot.temproot_for(Path("/work/alpha"))
    assert root.is_dir()
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700


def test_root_is_not_inside_the_worktree(tmp_tempdir, tmp_path):
    worktree = tmp_path / "worktrees" / "alpha"
    worktree.mkdir(parents=True)
    root = pytest_temproot.temproot_for(worktree)
    assert not root.is_relative_to(worktree)


@pytest.mark.parametrize("worktree", ["/work/..", "/", "/work/a\\b"])
def test_worktree_name_that_is_not_one_component_raises(tmp_tempdir, worktree):
    with pytest.raises(ValueError):
        pytest_temproot.temproot_for(Path(worktree))


def test_invalid_worktree_name_creates_nothing(tmp_tempdir):
    with pytest.raises(ValueError):
        pytest_temproot.temproot_for(Path("/"))
    assert not (tmp_tempdir / "pipeline-pytest").exists()


def test_gate_env_carries_the_variable_for_its_worktree(tmp_tempdir, monkeypatch):
    from pipeline import story_status_tests

    monkeypatch.delenv(ENV_VAR, raising=False)
    env = story_status_tests.story_test_env(Path("/work/alpha"))
    assert env[ENV_VAR] == str(pytest_temproot.temproot_for(Path("/work/alpha")))


def test_baseline_env_carries_the_variable_for_its_worktree(tmp_tempdir, monkeypatch):
    from pipeline import dispatch_baseline

    monkeypatch.delenv(ENV_VAR, raising=False)
    env = dispatch_baseline._baseline_test_env(Path("/work/alpha"))
    assert env[ENV_VAR] == str(pytest_temproot.temproot_for(Path("/work/alpha")))


def test_inherited_variable_is_kept(tmp_tempdir, monkeypatch):
    from pipeline import dispatch_baseline

    monkeypatch.setenv(ENV_VAR, "/operator/chosen")
    env = dispatch_baseline._baseline_test_env(Path("/work/alpha"))
    assert env[ENV_VAR] == "/operator/chosen"


def test_removing_the_worktree_removes_its_root(tmp_tempdir):
    root = pytest_temproot.temproot_for(Path("/work/alpha"))
    (root / "pytest-of-x").mkdir()
    pytest_temproot.remove_temproot(Path("/work/alpha"), story_key="ptr-01")
    assert not root.exists()


def test_failed_root_removal_does_not_raise(tmp_tempdir, monkeypatch, caplog):
    def refuse(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(pytest_temproot.shutil, "rmtree", refuse)
    pytest_temproot.temproot_for(Path("/work/alpha"))
    pytest_temproot.remove_temproot(Path("/work/alpha"), story_key="ptr-01")
    assert any(r.levelname == "WARNING" for r in caplog.records)


_PROBE_TEST = textwrap.dedent(
    """
    import time

    def test_uses_tmp_path(tmp_path):
        time.sleep(1)
        assert tmp_path.exists()
    """
)


# Reproduction note: only the per-worktree half runs here. The shared-root
# failure (a fourth session pruning a folder an older one still uses) depends
# on the timing of pytest's prune at session start, so it cannot be asserted in
# under ten seconds without making this suite flaky; it was reproduced by hand.
def _run_four(temp_root_for_session, tmp_path):
    procs = []
    for n in range(4):
        env = {**os.environ, ENV_VAR: str(temp_root_for_session(n))}
        procs.append(
            subprocess.Popen(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 str(tmp_path / f"test_probe_{n}.py")],
                env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        )
    return [p.communicate(timeout=60)[0] for p in procs], [p.returncode for p in procs]


def test_four_sessions_with_per_worktree_roots_all_pass(tmp_path):
    for n in range(4):
        (tmp_path / f"test_probe_{n}.py").write_text(_PROBE_TEST)
    roots = [tmp_path / f"root-{n}" for n in range(4)]
    for r in roots:
        r.mkdir()
    _outs, codes = _run_four(lambda n: roots[n], tmp_path)
    assert codes == [0, 0, 0, 0]


def _capture_agent_env(monkeypatch, captured):
    """Replace ``execution.spawn_harness`` with a recorder of the child env."""
    from pipeline import execution

    def fake_spawn(cmd, cwd=None, log_path=None, append=False, env=None, **kwargs):
        captured.setdefault("envs", []).append(dict(env))
        return SimpleNamespace(pid=4242, model=None)

    monkeypatch.setattr(execution, "spawn_harness", fake_spawn)


def _claude_agent_env(monkeypatch, tmp_path, worktree_name):
    from app import backend as b

    captured = {}
    monkeypatch.delenv("PIPELINE_AGENT_HARNESS", raising=False)
    monkeypatch.delenv(ENV_VAR, raising=False)
    _capture_agent_env(monkeypatch, captured)
    worktree = tmp_path / worktree_name
    worktree.mkdir()
    b.ClaudeCliDriver().dispatch(
        "implement the story", system=None, model="sonnet",
        allowed_tools="Bash,Edit,Write,Read",
        cwd=worktree, log_path=worktree / "agent.log", append=False,
    )
    return captured["envs"][0]


def _ollama_agent_env(monkeypatch, tmp_path, worktree_name):
    from app import backend as b

    captured = {}
    monkeypatch.delenv(ENV_VAR, raising=False)
    _capture_agent_env(monkeypatch, captured)
    worktree = tmp_path / worktree_name
    worktree.mkdir()
    b.OllamaDriver().dispatch(
        "fix the bug", system=None, model="opus",
        allowed_tools="Bash,Edit,Write,Read",
        cwd=worktree, log_path=worktree / "agent.log", append=False,
    )
    return captured["envs"][0]


def test_claude_agent_env_carries_temproot_for_its_worktree(tmp_tempdir, monkeypatch, tmp_path):
    env = _claude_agent_env(monkeypatch, tmp_path, "alpha")
    assert env[ENV_VAR] == str(pytest_temproot.temproot_for(tmp_path / "alpha"))


def test_two_claude_stories_get_different_agent_temproots(tmp_tempdir, monkeypatch, tmp_path):
    alpha = _claude_agent_env(monkeypatch, tmp_path, "alpha")
    beta = _claude_agent_env(monkeypatch, tmp_path, "beta")
    assert alpha[ENV_VAR] != beta[ENV_VAR]


def test_ollama_agent_env_carries_temproot_for_its_worktree(tmp_tempdir, monkeypatch, tmp_path):
    env = _ollama_agent_env(monkeypatch, tmp_path, "alpha")
    assert env[ENV_VAR] == str(pytest_temproot.temproot_for(tmp_path / "alpha"))


def test_two_ollama_stories_get_different_agent_temproots(tmp_tempdir, monkeypatch, tmp_path):
    alpha = _ollama_agent_env(monkeypatch, tmp_path, "alpha")
    beta = _ollama_agent_env(monkeypatch, tmp_path, "beta")
    assert alpha[ENV_VAR] != beta[ENV_VAR]


def test_ci_reverify_env_carries_temproot_for_its_worktree(tmp_tempdir, monkeypatch, tmp_path):
    from pipeline import ci

    worktree = tmp_path / "alpha"
    worktree.mkdir()
    (worktree / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    captured = {}

    class _Settings:
        def value(self, key):
            return True if key == "reverify_full_suite" else ""

    def fake_run(argv, **kwargs):
        captured.setdefault("envs", []).append(kwargs.get("env"))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    monkeypatch.setattr(ci, "detect_test_command", lambda _path: (worktree, ["pytest", "-q"]))
    monkeypatch.delenv(ENV_VAR, raising=False)
    ci._reverify_acceptance({}, str(worktree), "", settings=_Settings())
    assert captured["envs"][-1][ENV_VAR] == str(pytest_temproot.temproot_for(worktree))


def test_finished_worktree_removal_removes_its_temproot(tmp_tempdir, monkeypatch, tmp_path):
    from pipeline import worktree_cleanup as wc

    worktrees = tmp_path / "worktrees"
    worktree = worktrees / "alpha"
    worktree.mkdir(parents=True)
    root = pytest_temproot.temproot_for(worktree)
    monkeypatch.setattr(wc, "_status_paths", lambda _path: [])
    monkeypatch.setattr(wc, "_branch_for", lambda *_args, **_kwargs: "agent/ptr-01")
    monkeypatch.setattr(
        wc.subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    outcome = wc.remove_finished_worktree(
        tmp_path, str(worktree), "ptr-01", worktree_root=worktrees,
    )
    assert outcome == "removed"
    assert not root.exists()


def test_failed_temproot_removal_does_not_fail_worktree_removal(
    tmp_tempdir, monkeypatch, tmp_path,
):
    from pipeline import worktree_cleanup as wc

    worktrees = tmp_path / "worktrees"
    worktree = worktrees / "alpha"
    worktree.mkdir(parents=True)
    pytest_temproot.temproot_for(worktree)
    monkeypatch.setattr(wc, "_status_paths", lambda _path: [])
    monkeypatch.setattr(wc, "_branch_for", lambda *_args, **_kwargs: "agent/ptr-01")
    monkeypatch.setattr(
        wc.subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    def refuse(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(pytest_temproot.shutil, "rmtree", refuse)
    outcome = wc.remove_finished_worktree(
        tmp_path, str(worktree), "ptr-01", worktree_root=worktrees,
    )
    assert outcome == "removed"
