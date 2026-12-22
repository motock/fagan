"""Staged completion callback for a tenant-wrapped local dispatch.

With ``PIPELINE_COMMAND_WRAP_PLUGIN`` set, the plugin rewrites the bare agent
argv first, and the exit wrapper is then the outermost prefix around the
plugin's answer. The plugin never sees the token file, the wrapper or the
callback, and the token never reaches the spawned argv or env.

Driven through the real ``execution.spawn_harness``; ``spawn_local`` is the
only thing faked, so no process starts.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import agent_callback_launch as launch_mod

# ``pipeline.server`` must be imported before the dispatch modules: a pre-existing
# import cycle requires it.
from pipeline import (
    execution,
    host_state,
    server,  # noqa: F401
    tenant_exec,
)

PLAN = "callback-plan"
STORY = "S1"
ATTEMPT = 2
URL = "http://127.0.0.1:8000/agent-callback/v1/done"
AGENT = ["agent", "run", "--flag"]
PLUGIN_ANSWER = ["wrapped", *AGENT]
WRAPPER = Path(launch_mod.__file__).with_name("agent_exit_wrapper.py")
WRAP_VAR = "PIPELINE_COMMAND_WRAP_PLUGIN"
ALLOWLIST_VAR = "PIPELINE_PLUGIN_MODULES"

_STATE: dict = {}


class _StubWrapper:
    def wrap(self, argv, *, cwd, kind, namespace):
        _STATE.setdefault("calls", []).append({"argv": list(argv), "kind": kind})
        if _STATE.get("refuse"):
            raise RuntimeError("plugin refused")
        return ["wrapped", *argv]


def build():
    """Factory the seam loads through this module's allowlist entry."""
    return _StubWrapper()


@pytest.fixture(autouse=True)
def _clean_launch_env(monkeypatch):
    monkeypatch.delenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", raising=False)
    monkeypatch.delenv("PIPELINE_EVENT_BUS", raising=False)
    monkeypatch.delenv("PIPELINE_ADVANCE_MODE", raising=False)
    monkeypatch.delenv("PIPELINE_AGENT_CALLBACK_URL", raising=False)
    monkeypatch.delenv(WRAP_VAR, raising=False)
    monkeypatch.delenv(ALLOWLIST_VAR, raising=False)
    monkeypatch.delenv("PIPELINE_SANDBOX", raising=False)
    monkeypatch.delenv("PIPELINE_EXEC_DISPATCH", raising=False)
    monkeypatch.setattr(launch_mod, "_warned_invalid_url", False)
    tenant_exec.reset_for_tests()
    _STATE.clear()
    yield
    tenant_exec.reset_for_tests()
    _STATE.clear()


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    root = tmp_path / "host"
    monkeypatch.setattr(host_state, "_ROOT", root)
    return root


@pytest.fixture
def armed(host_root, monkeypatch):
    """Prerequisites met and a loopback callback URL: a launch is armed."""
    monkeypatch.setenv("PIPELINE_SCAN_SIGNALS_AT_SOURCE", "1")
    monkeypatch.setenv("PIPELINE_EVENT_BUS", "nats")
    monkeypatch.setenv("PIPELINE_ADVANCE_MODE", "queue")
    monkeypatch.setenv("PIPELINE_AGENT_CALLBACK_URL", URL)
    return host_root


@pytest.fixture
def wrap_plugin(monkeypatch):
    monkeypatch.setenv(WRAP_VAR, f"{__name__}:build")
    monkeypatch.setenv(ALLOWLIST_VAR, __name__)


@pytest.fixture
def spawned(monkeypatch):
    """Record what ``spawn_local`` would have started, and with which env."""
    calls = []

    def fake_spawn_local(cmd, **kwargs):
        calls.append({"cmd": list(cmd), **kwargs})
        return SimpleNamespace(pid=4242, model="")

    monkeypatch.setattr(execution, "spawn_local", fake_spawn_local)
    return calls


def _spawn(tmp_path, role="dispatch", cmd=None):
    return execution.spawn_harness(
        list(cmd or AGENT),
        cwd=tmp_path,
        log_path=tmp_path / "agent.log",
        append=False,
        role=role,
    )


# ---------------------------------------------------------------------------
# A staged launch through a tenant command wrap
# ---------------------------------------------------------------------------


def test_plugin_receives_exactly_the_bare_agent_argv(
    armed, wrap_plugin, spawned, tmp_path
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        _spawn(tmp_path)

    assert _STATE["calls"][0]["argv"] == AGENT


def test_no_argument_the_plugin_received_names_the_token_file_or_the_wrapper(
    armed, wrap_plugin, spawned, tmp_path
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        _spawn(tmp_path)

    received = " ".join(_STATE["calls"][0]["argv"])
    assert str(launch.token_file) not in received
    assert str(WRAPPER) not in received


def test_spawned_argv_is_the_exit_wrapper_prefix_then_the_plugin_answer(
    armed, wrap_plugin, spawned, tmp_path
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        _spawn(tmp_path)

    argv = spawned[0]["cmd"]
    separator = argv.index("--")
    assert argv[:3] == [sys.executable, "-I", str(WRAPPER)]
    assert argv[separator + 1 :] == PLUGIN_ANSWER


def test_token_value_is_in_no_spawned_argv_element_or_env_value(
    armed, wrap_plugin, spawned, tmp_path
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        token = launch.token_file.read_text(encoding="ascii")
        _spawn(tmp_path)

    env = spawned[0]["env"] or {}
    assert all(token not in element for element in spawned[0]["cmd"])
    assert all(token not in value for value in env.values())


def test_review_role_is_spawned_as_the_plugin_answer_without_the_exit_wrapper(
    armed, wrap_plugin, spawned, tmp_path
):
    with launch_mod.staged(PLAN, STORY, ATTEMPT):
        _spawn(tmp_path, role="review")

    assert spawned[0]["cmd"] == PLUGIN_ANSWER


def test_unstaged_launch_is_spawned_as_the_plugin_answer(
    armed, wrap_plugin, spawned, tmp_path
):
    _spawn(tmp_path)

    assert spawned[0]["cmd"] == PLUGIN_ANSWER


def test_plugin_refusal_spawns_nothing_and_leaves_the_launch_unused(
    armed, wrap_plugin, spawned, tmp_path, monkeypatch
):
    monkeypatch.setitem(_STATE, "refuse", True)

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        with pytest.raises(tenant_exec.CommandWrapError):
            _spawn(tmp_path)
        assert launch.used is False
        token_file = launch.token_file

    assert spawned == []
    assert not token_file.exists()


def test_spawn_failure_after_wrapping_removes_the_token_file(
    armed, wrap_plugin, monkeypatch, tmp_path
):
    def failing_spawn_local(cmd, **kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(execution, "spawn_local", failing_spawn_local)
    captured = {}

    with (
        pytest.raises(OSError, match="spawn failed"),
        launch_mod.staged(PLAN, STORY, ATTEMPT) as launch,
    ):
        captured["token_file"] = launch.token_file
        _spawn(tmp_path)

    assert not captured["token_file"].exists()


def test_docker_sandbox_staged_launch_is_not_wrapped_by_the_exit_wrapper(
    armed, spawned, tmp_path, monkeypatch
):
    monkeypatch.setenv("PIPELINE_SANDBOX", "docker")
    monkeypatch.setenv("PIPELINE_SANDBOX_IMAGE", "agent-sandbox:test")
    monkeypatch.setattr(execution, "docker_binary_available", lambda: True)

    with launch_mod.staged(PLAN, STORY, ATTEMPT) as launch:
        _spawn(tmp_path)
        used = launch.used

    assert str(WRAPPER) not in spawned[0]["cmd"]
    assert used is False
