"""The off-task guard must see the story's declared files and acceptance paths,
not only the paths quoted in the brief (LOCAL_AGENT_SCOPE_FILES).

Covers the guard helpers, the loop's startup union (the real ``startup_impl``),
the OllamaDriver env plumbing and the kwargs builder that hands the scope list
to the driver for local-loop backends only.
"""
import importlib.util
import json
import os
from pathlib import Path

from app import backend as b
from pipeline import dispatch_prompt_build as dpb
from scripts import local_agent_loop
from tests.unit._backend_helpers import _FakePopenResult
from tests.unit._local_agent_test_helpers import la

os.environ.setdefault("LOCAL_AGENT_MODEL", "test-model")
_spec = importlib.util.spec_from_file_location(
    "local_agent_guards",
    str(Path(__file__).parent.parent.parent / "scripts" / "local_agent_guards.py"),
)
guards = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guards)

_BRIEF = "In clients/web/package.json set vitest. Test in `clients/web/tests/a.test.ts`."
_SCOPE = json.dumps(["clients/web/package.json"])


def _loop_expected(monkeypatch, task: str, scope_raw: str | None) -> set[str]:
    """The guard's allowed set as the real loop builds it at startup."""
    monkeypatch.setenv("LOCAL_AGENT_TASK", task)
    if scope_raw is None:
        monkeypatch.delenv("LOCAL_AGENT_SCOPE_FILES", raising=False)
    else:
        monkeypatch.setenv("LOCAL_AGENT_SCOPE_FILES", scope_raw)
    monkeypatch.delenv("LOCAL_AGENT_RESUME_TRANSCRIPT_PATH", raising=False)
    monkeypatch.delenv("LOCAL_AGENT_TRANSCRIPT_PATH", raising=False)
    monkeypatch.setattr(la, "exclude_runtime_artifacts", lambda: None)
    return local_agent_loop.startup_impl(vars(la)).expected_paths


# ---------- off-task guard decision (through the real loop startup) ----------

def test_declared_file_named_only_in_plain_text_is_not_off_task(monkeypatch):
    expected = _loop_expected(monkeypatch, _BRIEF, _SCOPE)
    assert guards._is_off_task_path("clients/web/package.json", expected) is False


def test_same_file_is_off_task_without_scope_files(monkeypatch):
    expected = _loop_expected(monkeypatch, _BRIEF, None)
    assert guards._is_off_task_path("clients/web/package.json", expected) is True


def test_path_in_neither_brief_nor_scope_files_is_off_task(monkeypatch):
    expected = _loop_expected(monkeypatch, _BRIEF, _SCOPE)
    assert guards._is_off_task_path("app/unrelated.py", expected) is True


def test_nothing_is_off_task_when_no_paths_quoted_and_no_scope_files(monkeypatch):
    expected = _loop_expected(monkeypatch, "Fix the login flow.", None)
    assert guards._is_off_task_path("app/anything.py", expected) is False


# ---------- _scope_file_paths parsing ----------

def test_scope_file_paths_returns_empty_set_for_none():
    assert guards._scope_file_paths(None) == set()


def test_scope_file_paths_returns_empty_set_for_empty_string():
    assert guards._scope_file_paths("") == set()


def test_scope_file_paths_returns_empty_set_for_invalid_json():
    assert guards._scope_file_paths("not json") == set()


def test_scope_file_paths_returns_empty_set_for_non_list_json():
    assert guards._scope_file_paths("{}") == set()


def test_scope_file_paths_returns_empty_set_when_list_holds_non_string():
    assert guards._scope_file_paths("[1]") == set()


def test_scope_file_paths_strips_leading_dot_slash():
    assert guards._scope_file_paths(json.dumps(["./a/b.py"])) == {"a/b.py"}


def test_scope_file_paths_is_exported():
    assert "_scope_file_paths" in guards.__all__


def test_agent_module_exposes_scope_file_parser_for_loop_lookup():
    # The loop reads the parser as origin["_scope_file_paths"], so the agent
    # module must re-export it.
    assert la._scope_file_paths(json.dumps(["./a.py"])) == {"a.py"}


# ---------- OllamaDriver env plumbing ----------

def test_dispatch_passes_scope_files_env(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        b.subprocess, "Popen",
        lambda argv, cwd, env, stdout, stderr: captured.update(env=env)
        or _FakePopenResult(6001),
    )
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "http://localhost:11434")

    b.OllamaDriver().dispatch(
        "do it", system=None, model="opus",
        allowed_tools="Bash,Edit,Write,Read",
        cwd=tmp_path, log_path=tmp_path / "agent.log", append=False,
        scope_files=["a.py"],
    )

    assert json.loads(captured["env"]["LOCAL_AGENT_SCOPE_FILES"]) == ["a.py"]


def test_dispatch_omits_scope_files_env_when_unset(tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        b.subprocess, "Popen",
        lambda argv, cwd, env, stdout, stderr: captured.update(env=env)
        or _FakePopenResult(6002),
    )
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "http://localhost:11434")

    b.OllamaDriver().dispatch(
        "do it", system=None, model="opus",
        allowed_tools="Bash,Edit,Write,Read",
        cwd=tmp_path, log_path=tmp_path / "agent.log", append=False,
    )

    assert "LOCAL_AGENT_SCOPE_FILES" not in captured["env"]


# ---------- dispatch kwargs builder ----------

_SPEC = {"prompt": "p", "system": "s", "model": "m", "allowed_tools": "Bash,Edit"}


def _builder_kwargs(backend: str, story: dict, acceptance_paths: list[str]) -> dict:
    return dpb._driver_kwargs(
        story, _SPEC, backend, Path("/wt"), Path("/log"), acceptance_paths, False,
    )


def test_openai_kwargs_pass_files_then_acceptance_paths_as_scope_files():
    kwargs = _builder_kwargs(
        "openai", {"summary": "s", "files": ["a.py", "b.py"]}, ["tests/t.py"],
    )
    assert kwargs["scope_files"] == ["a.py", "b.py", "tests/t.py"]


def test_ollama_kwargs_pass_scope_files():
    kwargs = _builder_kwargs("ollama", {"summary": "s", "files": ["a.py"]}, [])
    assert kwargs["scope_files"] == ["a.py"]


def test_claude_kwargs_do_not_pass_scope_files():
    kwargs = _builder_kwargs(
        "claude", {"summary": "s", "files": ["a.py"]}, ["tests/t.py"],
    )
    assert "scope_files" not in kwargs
