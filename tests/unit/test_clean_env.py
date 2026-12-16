"""Operator settings are removed from the environment a graded test run sees.

``without_operator_settings`` is the one place that decides which names are
operator settings. The graded run (``story_test_env``) and the dispatch
baseline (``_baseline_test_env``) both call it with no ``keep``, so the
correlation id they carry today is still dropped.
"""
from pathlib import Path

import pytest

from pipeline import dispatch_baseline
from pipeline.clean_env import AGENT_KEPT_SETTINGS, without_operator_settings
from pipeline.story_status_tests import story_test_env


def test_should_drop_pipeline_prefixed_names():
    env = {"PIPELINE_SETTINGS_KEYS_PLUGIN": "x", "PIPELINE_STORE": "y"}

    assert without_operator_settings(env) == {}


def test_should_drop_local_agent_prefixed_names():
    env = {"LOCAL_AGENT_TIMEOUT": "900"}

    assert without_operator_settings(env) == {}


def test_should_drop_repo_root_sentinel():
    env = {"REPO_ROOT": "/nonexistent-plan"}

    assert without_operator_settings(env) == {}


@pytest.mark.parametrize(
    "name",
    ["PATH", "HOME", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "MY_PIPELINE_X"],
)
def test_should_keep_names_that_are_not_operator_settings(name):
    env = {name: "value"}

    assert without_operator_settings(env) == {name: "value"}


def test_should_keep_named_settings_listed_in_keep():
    env = {"PIPELINE_CORRELATION_ID": "abc", "PIPELINE_STORE": "y"}

    cleaned = without_operator_settings(
        env, keep=frozenset({"PIPELINE_CORRELATION_ID"})
    )

    assert cleaned == {"PIPELINE_CORRELATION_ID": "abc"}


def test_should_not_keep_names_absent_from_keep_set():
    env = {"PIPELINE_CORRELATION_ID": "abc"}

    assert without_operator_settings(env, keep=frozenset({"PIPELINE_STORE"})) == {}


def test_should_not_mutate_input_mapping():
    env = {"PIPELINE_STORE": "y", "PATH": "/bin"}
    before = dict(env)

    without_operator_settings(env)

    assert env == before


def test_should_return_empty_dict_for_empty_mapping():
    assert without_operator_settings({}) == {}


def test_agent_kept_settings_names_only_the_correlation_id():
    assert AGENT_KEPT_SETTINGS == frozenset({"PIPELINE_CORRELATION_ID"})


def test_story_test_env_drops_correlation_id(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("PIPELINE_CORRELATION_ID", "corr-123")

    env = story_test_env(tmp_path)

    assert "PIPELINE_CORRELATION_ID" not in env


def test_baseline_test_env_drops_correlation_id(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("PIPELINE_CORRELATION_ID", "corr-123")

    env = dispatch_baseline._baseline_test_env(tmp_path)

    assert "PIPELINE_CORRELATION_ID" not in env
