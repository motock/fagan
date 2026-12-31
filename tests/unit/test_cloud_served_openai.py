"""The hosted OpenAI provider is cloud-served whatever the endpoint or class.

The ``openai`` provider talks to the vendor's API, so its models never run on
this box. ``is_cloud_served`` must say so, and the dispatch path must relax the
step cap, wall-clock limit and park guards for it (odp-03).
"""

from __future__ import annotations

import pytest

from app import backend_ollama as bo
from app.cloud_served import is_cloud_served
from tests.unit._backend_helpers import _FakePopenResult


def test_openai_model_is_cloud_served_without_endpoint():
    assert is_cloud_served("openai", "gpt-6.1-terra") is True


def test_openai_model_is_cloud_served_when_registry_says_on_device():
    assert (
        is_cloud_served("openai", "gpt-6.1-terra", entry_class="on-device") is True
    )


def test_openai_provider_name_is_case_and_space_insensitive():
    assert is_cloud_served("OpenAI ", "gpt-6.1-terra") is True


def test_litellm_on_hosted_endpoint_is_still_not_classified_here():
    assert (
        is_cloud_served(
            "litellm",
            "gpt-5-mini",
            endpoint="https://ollama.com",
            entry_class="capable",
        )
        is False
    )


def test_claude_provider_is_still_not_classified_here():
    assert is_cloud_served("claude", "sonnet") is False


def test_operator_named_provider_with_openai_prefix_is_not_hosted():
    assert is_cloud_served("openai-lan", "gpt-6.1-terra") is False


@pytest.fixture(autouse=True)
def _clean_dispatch_env(monkeypatch):
    for name in (
        "PIPELINE_LOCAL_MAX_STEPS",
        "PIPELINE_CLOUD_MAX_STEPS",
        "PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS",
        "LOCAL_AGENT_PARK_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def _openai_dispatch_env(tmp_path, monkeypatch):

    driver = bo.OllamaDriver(provider_name="openai")
    captured = {}
    monkeypatch.setattr(
        bo.subprocess,
        "Popen",
        lambda argv, cwd, env, stdout, stderr: (
            captured.update(env=env) or _FakePopenResult(303)
        ),
    )
    driver.dispatch(
        "do it",
        system=None,
        model="gpt-6.1-terra",
        allowed_tools="Bash,Edit,Write,Read",
        cwd=tmp_path,
        log_path=tmp_path / "agent.log",
        append=False,
    )
    return captured["env"]


def test_openai_dispatch_raises_step_cap_to_cloud_limit(tmp_path, monkeypatch):
    env = _openai_dispatch_env(tmp_path, monkeypatch)

    assert env["PIPELINE_TRANSPORT_MAX_STEPS"] == "120"


def test_openai_dispatch_raises_wall_clock_limit_to_cloud_limit(tmp_path, monkeypatch):
    env = _openai_dispatch_env(tmp_path, monkeypatch)

    assert env["LOCAL_AGENT_TIMEOUT"] == "2700"


def test_openai_dispatch_turns_park_guards_off(tmp_path, monkeypatch):
    env = _openai_dispatch_env(tmp_path, monkeypatch)

    assert env["LOCAL_AGENT_PARK_ENABLED"] == "0"


def test_openai_dispatch_keeps_operator_park_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_PARK_ENABLED", "1")

    env = _openai_dispatch_env(tmp_path, monkeypatch)

    assert env["LOCAL_AGENT_PARK_ENABLED"] == "1"
