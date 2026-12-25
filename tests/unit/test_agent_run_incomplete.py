"""An agent run the job runner did not complete is failed with a reason, and a reset clears it."""
import pytest

from pipeline import server as p
from pipeline import story_status_failures, tenant_exec
from pipeline.failure_reasons import agent_run_incomplete_reason
from tests.unit._pipeline_mcp_server_test_helpers import (
    _read_manifest,
    _write_manifest,
)
from tests.unit._pipeline_mcp_server_test_helpers import plan_dir as _plan_dir

plan_dir = _plan_dir


@pytest.fixture
def wrapped(monkeypatch):
    monkeypatch.setenv(tenant_exec.WRAP_PLUGIN_ENV, "wrap.module:factory")


def _sentence(reason):
    return (
        "the agent's work was not brought back: the job runner did not "
        f"complete the run ({reason})"
    )


def _status_check(monkeypatch, line):
    saved = []
    monkeypatch.setattr(
        story_status_failures.bound_records, "put_manifest", lambda *args, **kw: saved.append(args)
    )
    story = {"status": "in_progress", "pid": 7}
    result = story_status_failures.check_infra_failure(
        "p", "K", story, {"stories": {"K": story}}, 7, None, line
    )
    return result, story, saved


@pytest.mark.parametrize("reason", ["checkout_link_escape", "126"])
def test_runner_line_fails_the_story_with_the_sentence(wrapped, monkeypatch, reason):
    result, story, saved = _status_check(monkeypatch, f"job runner: {reason}")
    assert (result["status"], result["reason"]) == ("failed", "agent_run_incomplete")
    assert (story["status"], story["failure_reason"], len(saved)) == (
        "failed",
        _sentence(reason),
        1,
    )
    assert result["failure_reason"] == _sentence(reason)


@pytest.mark.parametrize(
    "line", ["job runner: queued", "all done", "", "echo job runner: 126", "job runner: 126 extra"]
)
def test_other_lines_are_not_matched(wrapped, monkeypatch, line):
    result, story, saved = _status_check(monkeypatch, line)
    assert (result, story["status"], saved) == (None, "in_progress", [])


def test_without_a_wrap_the_line_is_not_matched(monkeypatch):
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV, raising=False)
    result, story, saved = _status_check(monkeypatch, "job runner: 126")
    assert (result, story["status"], saved) == (None, "in_progress", [])


def test_a_missing_test_tool_still_gives_its_own_reason(wrapped, monkeypatch):
    result, _story, _saved = _status_check(
        monkeypatch, "[env] acceptance test tool not installed: cargo"
    )
    assert result["reason"] == "env_tool_missing"


def test_runner_line_reason_is_none_for_queued_and_without_a_wrap(wrapped, monkeypatch):
    assert tenant_exec.runner_line_reason("job runner: queued") is None
    assert tenant_exec.runner_line_reason("job runner: 126") == "126"
    monkeypatch.delenv(tenant_exec.WRAP_PLUGIN_ENV)
    assert tenant_exec.runner_line_reason("job runner: 126") is None


def test_reason_sentence(wrapped):
    assert agent_run_incomplete_reason("job runner: 126") == _sentence("126")
    assert agent_run_incomplete_reason("nothing") is None


def test_todo_clears_the_failure_reason(plan_dir):
    _write_manifest(plan_dir, "ar1", {"S1": {"summary": "s", "status": "failed", "failure_reason": "x"}})
    assert p.set_story_status("ar1", "S1", "todo")["ok"] is True
    story = _read_manifest(plan_dir, "ar1")["stories"]["S1"]
    assert (story["status"], "failure_reason" in story) == ("todo", False)


def test_parked_keeps_the_failure_reason(plan_dir):
    _write_manifest(plan_dir, "ar2", {"S1": {"summary": "s", "status": "failed", "failure_reason": "x"}})
    assert p.set_story_status("ar2", "S1", "parked")["ok"] is True
    assert _read_manifest(plan_dir, "ar2")["stories"]["S1"]["failure_reason"] == "x"
