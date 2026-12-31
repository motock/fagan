"""OpenAI dispatches run the local agent loop, so a scoped story carries test_scope_spec."""

from pipeline import test_scope_run as tsr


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
