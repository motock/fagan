"""The missing-test-tool stop is wired end to end: agent, status check, notice, triage."""
import json
from pathlib import Path

import pytest

from pipeline import (
    advance,
    advance_failed_stories,
    story_status,
    story_status_failures,
)
from pipeline import server as p
from pipeline.triage_park_classes import classify_park
from tests.unit._local_agent_oracle_test_helpers import (  # noqa: F401
    _isolate_environ,
    _sequence_chat,
    lao,
)

TOOL = "no-such-test-tool"
LOG_LINE = f"[env] acceptance test tool not installed: {TOOL}"
REASON = f"environment problem: test tool '{TOOL}' is not installed where the agent runs"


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


def test_agent_stops_before_the_first_model_call(tmp_path, monkeypatch, capsys):
    (tmp_path / "fixture.txt").write_text("x")
    monkeypatch.setattr(lao, "CWD", tmp_path)
    monkeypatch.setattr(lao, "ACCEPTANCE_PATHS", ["fixture.txt"])
    monkeypatch.setattr(lao.p, "detect_test_command", lambda cwd: (tmp_path, [TOOL, "test"]))
    fake, calls = _sequence_chat([])
    monkeypatch.setattr(lao, "chat", fake)
    assert (lao.main(), calls) == (1, [])
    assert capsys.readouterr().out.strip().splitlines()[-1] == LOG_LINE


def test_status_check_fails_the_story_with_the_tool_named(monkeypatch):
    result, story, saved = _status_check(monkeypatch, LOG_LINE)
    assert (result["status"], result["reason"]) == ("failed", "env_tool_missing")
    assert (story["status"], story["failure_reason"], len(saved)) == ("failed", REASON, 1)


def test_other_log_lines_are_left_to_the_grade(monkeypatch):
    result, story, saved = _status_check(monkeypatch, f"echo {LOG_LINE}")
    assert (result, story["status"], saved) == (None, "in_progress", [])


@pytest.mark.parametrize("manifest", [{}, {"local_model_fallback": "other-model"}])
def test_notice_names_the_tool_and_never_escalates(monkeypatch, manifest):
    notices, escalations = [], []
    monkeypatch.setattr(advance, "_auto_escalation_enabled", lambda: True)
    monkeypatch.setattr(advance, "_escalate_to_claude", lambda *a, **k: escalations.append(a))
    monkeypatch.setattr(
        advance, "_escalate_to_local_fallback_model", lambda *a, **k: escalations.append(a)
    )
    monkeypatch.setattr(advance, "_notify_user", lambda plan, message, **kw: notices.append((message, kw["event"])))
    summary = {"failed": [], "notify": []}
    advance_failed_stories._handle_failed_story(
        "p", "K", {"backend": "ollama", "model": "m"}, manifest,
        {"status": "failed", "reason": "env_tool_missing", "failure_reason": REASON}, summary,
    )
    assert notices == [(f"K ({REASON}) tests failed", "tests_failed")]
    assert (escalations, summary["failed"]) == ([], ["K"])


def test_triage_classifies_the_reason_as_a_missing_tool():
    park = classify_park({"status": "failed", "failure_reason": REASON}, {})
    assert (park.name, park.facts) == ("env_tool_missing", {"tool": TOOL})


def test_check_story_status_fails_before_grading_when_the_agent_names_a_missing_tool(
    tmp_path, monkeypatch
):
    plans = Path(p.PLAN_DIR)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "agent.log").write_text(f"[step 0] bash: pwd\n{LOG_LINE}\n")
    story = {"summary": "thing", "status": "in_progress", "pid": 4242, "worktree": str(worktree),
             "test_scope_resolution": {"test_scope": "scoped", "host_tests": "skipped"}}
    manifest_path = plans / "wiring.manifest.json"
    manifest_path.write_text(json.dumps({"epics": {}, "stories": {"S1": story}}))
    monkeypatch.setattr(
        p.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError())
    )
    monkeypatch.setattr(story_status, "agent_branch_has_commits", lambda *a, **k: True)

    result = p.check_story_status("wiring", "S1")

    saved = json.loads(manifest_path.read_text())["stories"]["S1"]
    assert (result["status"], result["reason"]) == ("failed", "env_tool_missing")
    assert (saved["status"], saved["failure_reason"]) == ("failed", REASON)
