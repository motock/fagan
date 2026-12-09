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
