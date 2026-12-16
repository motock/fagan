"""A native `claude` dispatch runs with the operator settings removed.

With no command wrap configured, the agent's shell must match the graded run:
PIPELINE_* operator settings are dropped, except the correlation id that the
process tree uses to find the story's processes. With a command wrap
configured the environment is unchanged, because the wrap is the job client
that reads those settings and forwards an allow-list itself.

Only the spawn boundary (`execution.spawn_harness`) is patched; no real
`claude` process is started.
"""
from types import SimpleNamespace

import pytest

from app import backend_claude as b
from pipeline import execution

_WRAP_ENV = "PIPELINE_COMMAND_WRAP_PLUGIN"


@pytest.fixture(autouse=True)
def _clean_shell(monkeypatch):
    for var in (
        "PIPELINE_AGENT_HARNESS",
        "PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV",
        "PIPELINE_ANTHROPIC_API_KEY",
        _WRAP_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PIPELINE_SETTINGS_KEYS_PLUGIN", "acme.settings:keys")
    monkeypatch.setenv("PIPELINE_PLUGIN_MODULES", "acme.plugins")
    monkeypatch.setenv("PIPELINE_STORE", "/var/lib/pipeline/store")
    monkeypatch.setenv("PIPELINE_CORRELATION_ID", "corr-42")
    monkeypatch.setenv("PIPELINE_ANTHROPIC_API_KEY", "sk-test")


def _dispatch_and_capture_env(monkeypatch, tmp_path):
    captured = {}

    def fake_spawn(cmd, cwd=None, log_path=None, append=False, env=None, **kwargs):
        captured["env"] = dict(env)
        return SimpleNamespace(pid=4242, model=None)

    monkeypatch.setattr(execution, "spawn_harness", fake_spawn)
    b.ClaudeCliDriver().dispatch(
        "implement the story",
        system=None,
        model="sonnet",
        allowed_tools=None,
        cwd=tmp_path,
        log_path=tmp_path / "agent.log",
        append=False,
    )
    return captured["env"]


def test_should_drop_operator_settings_when_no_wrap_configured(monkeypatch, tmp_path):
    env = _dispatch_and_capture_env(monkeypatch, tmp_path)

    assert "PIPELINE_SETTINGS_KEYS_PLUGIN" not in env
    assert "PIPELINE_PLUGIN_MODULES" not in env
    assert "PIPELINE_STORE" not in env


def test_should_keep_correlation_id_when_no_wrap_configured(monkeypatch, tmp_path):
    env = _dispatch_and_capture_env(monkeypatch, tmp_path)

    assert env["PIPELINE_CORRELATION_ID"] == "corr-42"


def test_should_keep_path_and_converted_key_when_no_wrap_configured(
    monkeypatch, tmp_path
):
    env = _dispatch_and_capture_env(monkeypatch, tmp_path)

    assert "PATH" in env
    assert env["ANTHROPIC_API_KEY"] == "sk-test"
    assert "PIPELINE_ANTHROPIC_API_KEY" not in env


def test_should_pass_operator_settings_through_when_wrap_configured(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(_WRAP_ENV, "acme.wrap:wrap")

    env = _dispatch_and_capture_env(monkeypatch, tmp_path)

    assert env["PIPELINE_SETTINGS_KEYS_PLUGIN"] == "acme.settings:keys"
    assert env["PIPELINE_STORE"] == "/var/lib/pipeline/store"


def test_first_party_claude_env_still_carries_operator_settings(monkeypatch):
    env = b._first_party_claude_env()

    assert env["PIPELINE_SETTINGS_KEYS_PLUGIN"] == "acme.settings:keys"
    assert env["PIPELINE_STORE"] == "/var/lib/pipeline/store"
