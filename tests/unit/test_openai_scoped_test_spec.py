"""OpenAI dispatches run the local agent loop, so a scoped story carries test_scope_spec."""

import pytest

from pipeline import test_scope_run as tsr


@pytest.fixture(autouse=True)
def _no_default_branch(monkeypatch):
    monkeypatch.setattr("pipeline.server._default_branch", lambda: "master")


def _scoped_story():
    return {"test_scope_resolution": {"test_scope": "scoped"}}


def test_openai_scoped_story_carries_test_scope_spec(tmp_path):
    kwargs = tsr.local_scope_kwargs(_scoped_story(), "openai", tmp_path)
    assert "test_scope_spec" in kwargs


def test_openai_unscoped_story_gets_no_test_scope_spec(tmp_path):
    kwargs = tsr.local_scope_kwargs({}, "openai", tmp_path)
    assert kwargs == {}


def test_claude_scoped_story_gets_no_test_scope_spec(tmp_path):
    kwargs = tsr.local_scope_kwargs(_scoped_story(), "claude", tmp_path)
    assert kwargs == {}


def test_ollama_scoped_story_still_carries_test_scope_spec(tmp_path):
    kwargs = tsr.local_scope_kwargs(_scoped_story(), "ollama", tmp_path)
    assert "test_scope_spec" in kwargs


def test_gateway_scoped_story_gets_no_test_scope_spec(tmp_path):
    kwargs = tsr.local_scope_kwargs(_scoped_story(), "gateway", tmp_path)
    assert kwargs == {}
