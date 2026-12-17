"""A configured command wrap keeps the operator settings in the test environment.

The wrap's job client reads ``PIPELINE_*`` settings itself and forwards its own
allow-list, so the graded run and the dispatch baseline must not strip them
when a wrap is configured. Without a wrap both still drop them (see
``test_clean_env.py``). ``incomplete_run_reason`` tells a baseline that the wrap
could not run at all apart from a real failure, so the baseline says nothing
about the repository in that case.

``clean_env.test_run_env`` is reached through its module, never imported by
name: pytest would collect a ``test_*`` name imported into this test module.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import build_detect, clean_env, dispatch_baseline, tenant_exec
from pipeline.story_status_tests import story_test_env

_PYTEST_CMD = [sys.executable, "-m", "pytest", "-q"]
_ACCEPTANCE = [{"path": "tests/acceptance_x.py", "source": "def test_t(): pass\n"}]
_SCOPED_STORY = {
    "test_scope_resolution": {"test_scope": "scoped"},
    "acceptance": _ACCEPTANCE,
}
_MARKER = "job runner: toolchain_setting_unreadable\n"
_OPERATOR_SETTINGS = {
    "PIPELINE_STORE": "/store",
    "PIPELINE_SETTINGS_KEYS_PLUGIN": "plugin.module:factory",
    "LOCAL_AGENT_TIMEOUT": "900",
    "REPO_ROOT": "/nonexistent-plan",
}
_GIT_RUN = subprocess.run


def _configure_wrap(monkeypatch):
    monkeypatch.setenv(tenant_exec.WRAP_PLUGIN_ENV, "wrap.module:factory")


def _set_operator_settings(monkeypatch):
    for name, value in _OPERATOR_SETTINGS.items():
        monkeypatch.setenv(name, value)


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "tests").mkdir()
    (path / "tests" / "test_x.py").write_text("def test_ok():\n    assert True\n")
    _GIT_RUN(["git", "init", "-q", str(path)], check=True)
    git = [
        "git",
        "-C",
        str(path),
        "-c",
        "user.email=t@example.com",
        "-c",
        "user.name=t",
    ]
    _GIT_RUN([*git, "add", "-A"], check=True)
    _GIT_RUN([*git, "commit", "-q", "-m", "init"], check=True)
    return path


@pytest.fixture
def wrapped_baseline(monkeypatch, tmp_path):
    """A configured wrap with the wrap call stubbed at the plugin boundary.

    Detection is pinned to pytest on ``tmp_path``, the baseline cache lives
    under ``tmp_path``, and the repository is a real git checkout so the cache
    key is derived from a real commit.
    """
    _configure_wrap(monkeypatch)
    monkeypatch.setattr(tenant_exec, "wrap", lambda argv, **_kwargs: argv)

    def detect(_worktree):
        return tmp_path, _PYTEST_CMD

    monkeypatch.setattr(dispatch_baseline, "detect_test_command", detect)
    monkeypatch.setattr(build_detect, "detect_test_command", detect)
    monkeypatch.setattr(dispatch_baseline, "_cache_dir", lambda: tmp_path / "cache")
    return _make_repo(tmp_path / "wt")


def _stub_test_command(monkeypatch, returncode, stderr=""):
    """Answer the test command with ``returncode``/``stderr``; git runs for real."""
    calls = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            return _GIT_RUN(cmd, **kwargs)
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(dispatch_baseline.subprocess, "run", fake_run)
    return calls


# ---------------------------------------------------------------------------
# A configured wrap keeps the operator settings.
# ---------------------------------------------------------------------------
def test_story_test_env_keeps_operator_settings_when_wrap_configured(
    monkeypatch, tmp_path: Path
):
    _configure_wrap(monkeypatch)
    _set_operator_settings(monkeypatch)

    env = story_test_env(tmp_path)

    assert env["PIPELINE_STORE"] == "/store"
    assert env["PIPELINE_SETTINGS_KEYS_PLUGIN"] == "plugin.module:factory"


def test_baseline_test_env_keeps_operator_settings_when_wrap_configured(
    monkeypatch, tmp_path: Path
):
    _configure_wrap(monkeypatch)
    _set_operator_settings(monkeypatch)

    env = dispatch_baseline._baseline_test_env(tmp_path)

    assert env["PIPELINE_STORE"] == "/store"
    assert env["PIPELINE_SETTINGS_KEYS_PLUGIN"] == "plugin.module:factory"


# ---------------------------------------------------------------------------
# No wrap (unset or blank): both runs still drop the operator settings.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "wrap_value", [None, "", "   "], ids=["unset", "blank", "spaces"]
)
def test_story_test_env_drops_operator_settings_without_wrap(
    monkeypatch, tmp_path: Path, wrap_value
):
    if wrap_value is None:
        monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    else:
        monkeypatch.setenv(tenant_exec.WRAP_PLUGIN_ENV, wrap_value)
    _set_operator_settings(monkeypatch)

    env = story_test_env(tmp_path)

    for name in _OPERATOR_SETTINGS:
        assert name not in env


@pytest.mark.parametrize(
    "wrap_value", [None, "", "   "], ids=["unset", "blank", "spaces"]
)
def test_baseline_test_env_drops_operator_settings_without_wrap(
    monkeypatch, tmp_path: Path, wrap_value
):
    if wrap_value is None:
        monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    else:
        monkeypatch.setenv(tenant_exec.WRAP_PLUGIN_ENV, wrap_value)
    _set_operator_settings(monkeypatch)

    env = dispatch_baseline._baseline_test_env(tmp_path)

    for name in _OPERATOR_SETTINGS:
        assert name not in env


# ---------------------------------------------------------------------------
# test_run_env: the selection itself, and its input mapping is never mutated.
# ---------------------------------------------------------------------------
def test_run_env_returns_the_mapping_unchanged_when_wrap_configured(monkeypatch):
    _configure_wrap(monkeypatch)
    environ = {"PIPELINE_STORE": "/store", "PATH": "/bin"}

    result = clean_env.test_run_env(environ)

    assert result == environ
    assert result is not environ


def test_run_env_drops_operator_settings_without_wrap(monkeypatch):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    environ = {"PIPELINE_STORE": "/store", "PATH": "/bin"}

    assert clean_env.test_run_env(environ) == {"PATH": "/bin"}


@pytest.mark.parametrize("wrapped", [True, False], ids=["wrapped", "unwrapped"])
def test_run_env_does_not_mutate_input_mapping(monkeypatch, wrapped):
    if wrapped:
        _configure_wrap(monkeypatch)
    else:
        monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    environ = {"PIPELINE_STORE": "/store", "REPO_ROOT": "/x", "PATH": "/bin"}
    before = dict(environ)

    clean_env.test_run_env(environ)

    assert environ == before


# ---------------------------------------------------------------------------
# incomplete_run_reason: a wrap that could not complete the command.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("returncode", [124, 125, 126])
def test_incomplete_run_reason_returns_reason_for_job_runner_line(
    monkeypatch, returncode
):
    _configure_wrap(monkeypatch)

    reason = tenant_exec.incomplete_run_reason(returncode, _MARKER)

    assert reason == "toolchain_setting_unreadable"


@pytest.mark.parametrize("returncode", [0, 1, 127])
def test_incomplete_run_reason_is_none_for_other_exit_codes(monkeypatch, returncode):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(returncode, _MARKER) is None


def test_incomplete_run_reason_is_none_without_wrap(monkeypatch):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)

    assert tenant_exec.incomplete_run_reason(126, _MARKER) is None


@pytest.mark.parametrize("stderr", ["", None], ids=["empty", "none"])
def test_incomplete_run_reason_is_none_for_empty_stderr(monkeypatch, stderr):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, stderr) is None


def test_incomplete_run_reason_is_none_when_matching_line_is_not_last(monkeypatch):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, _MARKER + "more output\n") is None


def test_incomplete_run_reason_ignores_trailing_blank_lines(monkeypatch):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, _MARKER + "\n\n") == (
        "toolchain_setting_unreadable"
    )


def test_incomplete_run_reason_accepts_a_64_character_reason(monkeypatch):
    _configure_wrap(monkeypatch)
    reason = "a" * 64

    assert tenant_exec.incomplete_run_reason(126, f"job runner: {reason}\n") == reason


def test_incomplete_run_reason_rejects_a_65_character_reason(monkeypatch):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, f"job runner: {'a' * 65}\n") is None


@pytest.mark.parametrize(
    "line",
    ["job runner: has space", "job runner: UpperCase", "job runner: dash-name"],
)
def test_incomplete_run_reason_rejects_reasons_outside_the_charset(monkeypatch, line):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, line + "\n") is None


def test_incomplete_run_reason_rejects_an_empty_reason(monkeypatch):
    _configure_wrap(monkeypatch)

    assert tenant_exec.incomplete_run_reason(126, "job runner: \n") is None


# ---------------------------------------------------------------------------
# Dispatch baseline: an incomplete run says nothing about the repository.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("returncode", [124, 125, 126])
def test_uncached_baseline_returns_none_for_incomplete_run(
    monkeypatch, wrapped_baseline, returncode
):
    _stub_test_command(monkeypatch, returncode, stderr=_MARKER)

    assert (
        dispatch_baseline._run_baseline_test_snapshot_uncached(wrapped_baseline) is None
    )


def test_scoped_baseline_returns_none_for_incomplete_run(monkeypatch, wrapped_baseline):
    _stub_test_command(monkeypatch, 126, stderr=_MARKER)
    snapshot = dispatch_baseline.baseline_snapshot_for(_SCOPED_STORY, lambda _p: {})

    assert snapshot(wrapped_baseline) is None


def test_incomplete_baseline_is_not_cached(monkeypatch, wrapped_baseline, tmp_path):
    _stub_test_command(monkeypatch, 126, stderr=_MARKER)

    assert dispatch_baseline._run_baseline_test_snapshot(wrapped_baseline) is None

    assert list((tmp_path / "cache").glob("*.json")) == []


def test_cached_incomplete_entry_is_run_again(monkeypatch, wrapped_baseline):
    incomplete = {
        "cmd": _PYTEST_CMD,
        "returncode": 125,
        "stdout_tail": "",
        "failed_node_ids": [],
        "stderr_tail": "job runner: sandbox_unavailable\n",
    }
    ordinary = {
        "cmd": _PYTEST_CMD,
        "returncode": 1,
        "stdout_tail": "",
        "failed_node_ids": [],
        "stderr_tail": "",
    }
    results = iter([incomplete, ordinary])
    calls = []

    def stub_uncached(worktree_path):
        calls.append(worktree_path)
        return next(results)

    monkeypatch.setattr(
        dispatch_baseline, "_run_baseline_test_snapshot_uncached", stub_uncached
    )
    # Seed the cache with the incomplete entry a live deployment already holds.
    assert dispatch_baseline._run_baseline_test_snapshot(wrapped_baseline) == incomplete

    assert dispatch_baseline._run_baseline_test_snapshot(wrapped_baseline) == ordinary
    assert len(calls) == 2


def test_ordinary_failing_baseline_is_recorded_and_cached(
    monkeypatch, wrapped_baseline
):
    calls = _stub_test_command(monkeypatch, 1, stderr="boom\n")

    first = dispatch_baseline._run_baseline_test_snapshot(wrapped_baseline)
    second = dispatch_baseline._run_baseline_test_snapshot(wrapped_baseline)

    assert first is not None
    assert first["returncode"] == 1
    assert second == first
    assert len(calls) == 1


def test_unwrapped_job_runner_line_is_an_ordinary_failure(
    monkeypatch, wrapped_baseline
):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    calls = _stub_test_command(monkeypatch, 126, stderr=_MARKER)

    result = dispatch_baseline._run_baseline_test_snapshot_uncached(wrapped_baseline)

    assert result is not None
    assert result["returncode"] == 126
    assert len(calls) == 1
