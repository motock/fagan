"""Merge-gate and reviewer self-fix runs keep the operator settings under a wrap.

The merge gate's test and build runs (``_reverify_acceptance`` and
``_reverify_build`` in ``pipeline/ci.py``) and the reviewer self-fix test run
(``_verify_reviewer_auto_fix`` in ``pipeline/review_autofix.py``) execute
repository code. With a command wrap configured, the wrap's job client reads
the ``PIPELINE_*`` settings from that environment, so the runs must keep them.
Without a wrap they are removed, as ``clean_env.test_run_env`` decides.
"""

import json
import os
import subprocess

import pytest

from pipeline import ci as pci
from pipeline import server as p
from pipeline import tenant_exec

ORIGINAL_TEST_CMD = ["pytest", "-q"]
ORIGINAL_BUILD_CMD = ["make", "build"]
SETTING = "PIPELINE_X"
SETTING_VALUE = "x-value"


class _Settings:
    """Stands in for the merge-gate settings; only ``value`` is read."""

    def __init__(self, **values):
        self._values = values

    def value(self, key):
        return self._values.get(key)


@pytest.fixture
def wrap_configured(monkeypatch):
    monkeypatch.setattr(tenant_exec, "is_configured", lambda: True)
    monkeypatch.setattr(tenant_exec, "wrap", lambda argv, *, cwd, kind: list(argv))


@pytest.fixture
def no_wrap(monkeypatch):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)


@pytest.fixture
def recorded_runs(monkeypatch):
    """Record (argv, env) for every subprocess.run that is not a git probe."""
    runs = []
    git_stdout = {"rev-parse": "after\n", "diff": "1\t1\ta.py\n"}

    def _fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=git_stdout.get(cmd[1], ""), stderr=""
            )
        runs.append((list(cmd), kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    return runs


def _run_acceptance_env(monkeypatch, recorded_runs, tmp_path):
    monkeypatch.setattr(pci, "_is_heavy", lambda cmd: False)
    monkeypatch.setattr(pci, "detect_test_command", lambda wt: (wt, list(ORIGINAL_TEST_CMD)))
    pci._reverify_acceptance(
        {"summary": "x"}, str(tmp_path), settings=_Settings(reverify_full_suite=True)
    )
    assert len(recorded_runs) == 1
    return recorded_runs[0][1]


def _run_build_env(monkeypatch, recorded_runs, tmp_path):
    build_dir = tmp_path / "svc"
    build_dir.mkdir()
    monkeypatch.setattr(pci, "_is_heavy", lambda cmd: False)
    monkeypatch.setattr(
        pci, "detect_build_command", lambda wt: (build_dir, list(ORIGINAL_BUILD_CMD))
    )
    pci._reverify_build(str(tmp_path), settings=_Settings(merge_build_gate=True))
    assert len(recorded_runs) == 1
    return recorded_runs[0][1]


def _run_autofix_env(monkeypatch, recorded_runs, tmp_path):
    # A repo-declared test_cmd is what detect_test_command returns, so the
    # real detector runs without a seam patch.
    (tmp_path / ".fagan.json").write_text(json.dumps({"test_cmd": ORIGINAL_TEST_CMD}))
    verdict, _feedback = p._verify_reviewer_auto_fix(
        str(tmp_path), {"risk": "low"}, "VERDICT: APPROVE_WITH_FIX", "before",
    )
    assert verdict == "APPROVE"
    assert len(recorded_runs) == 1
    return recorded_runs[0][1]


# --- wrap configured: the settings reach the run -----------------------------


def test_merge_gate_test_run_keeps_settings_under_a_wrap(
    monkeypatch, tmp_path, wrap_configured, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_acceptance_env(monkeypatch, recorded_runs, tmp_path)

    assert env[SETTING] == SETTING_VALUE


def test_merge_gate_build_run_keeps_settings_under_a_wrap(
    monkeypatch, tmp_path, wrap_configured, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_build_env(monkeypatch, recorded_runs, tmp_path)

    assert env[SETTING] == SETTING_VALUE


def test_reviewer_self_fix_test_run_keeps_settings_under_a_wrap(
    monkeypatch, tmp_path, wrap_configured, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_autofix_env(monkeypatch, recorded_runs, tmp_path)

    assert env[SETTING] == SETTING_VALUE


# --- no wrap: the settings are removed from every run ------------------------


def test_merge_gate_test_run_drops_settings_without_a_wrap(
    monkeypatch, tmp_path, no_wrap, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_acceptance_env(monkeypatch, recorded_runs, tmp_path)

    assert SETTING not in env


def test_merge_gate_build_run_drops_settings_without_a_wrap(
    monkeypatch, tmp_path, no_wrap, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_build_env(monkeypatch, recorded_runs, tmp_path)

    assert SETTING not in env


def test_reviewer_self_fix_test_run_drops_settings_without_a_wrap(
    monkeypatch, tmp_path, no_wrap, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)

    env = _run_autofix_env(monkeypatch, recorded_runs, tmp_path)

    assert SETTING not in env


def test_merge_gate_test_run_drops_local_agent_and_repo_root_without_a_wrap(
    monkeypatch, tmp_path, no_wrap, recorded_runs
):
    monkeypatch.setenv("LOCAL_AGENT_X", "agent-value")
    monkeypatch.setenv("REPO_ROOT", "/nonexistent-plan")

    env = _run_acceptance_env(monkeypatch, recorded_runs, tmp_path)

    assert "LOCAL_AGENT_X" not in env
    assert "REPO_ROOT" not in env


def test_merge_gate_test_run_leaves_caller_environment_unchanged(
    monkeypatch, tmp_path, no_wrap, recorded_runs
):
    monkeypatch.setenv(SETTING, SETTING_VALUE)
    before = dict(os.environ)

    _run_acceptance_env(monkeypatch, recorded_runs, tmp_path)

    assert dict(os.environ) == before
