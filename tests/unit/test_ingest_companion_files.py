"""Companion-file advisory: ingest reports a missing companion, never blocks."""

import json

import pytest

from pipeline import ingest as ingest_mod
from pipeline import persistence as _persistence_owner
from pipeline import server as p

RULES = {
    "companion_files": [
        {
            "when_brief": ["audit action"],
            "needs": ["docs/RUNBOOK.md"],
            "why": "every audit action is listed there",
        }
    ]
}


@pytest.fixture
def notes(monkeypatch):
    calls = []
    monkeypatch.setattr(
        _persistence_owner, "_notify_user", lambda plan, msg, **kw: calls.append((plan, msg, kw))
    )
    return calls


def _repo(tmp_path, rules=None):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    if rules is not None:
        (repo / ".fagan.json").write_text(json.dumps(rules))
    return repo


def _ingest(plan_dir, repo, **story_extra):
    story = {
        "summary": "Add an audit action",
        "key": "S1",
        "agent_instructions": "Add the audit action for logins.",
        "files": ["pipeline/audit_log.py"],
        **story_extra,
    }
    plan = {"repo_root": str(repo), "epics": [{"summary": "E", "stories": [story]}]}
    (plan_dir / "mine.json").write_text(json.dumps(plan))
    return p.ingest_plan("mine")


def _companion_notes(notes):
    return [n for n in notes if n[2].get("event") == "companion_files"]


def test_gap_is_returned_and_notified_once(plan_dir, tmp_path, notes):
    repo = _repo(tmp_path, RULES)

    result = _ingest(plan_dir, repo)

    assert result["ok"] is True
    assert result["companion_files"] == [
        {
            "story": "S1",
            "needs": ["docs/RUNBOOK.md"],
            "why": "every audit action is listed there",
        }
    ]
    found = _companion_notes(notes)
    assert len(found) == 1
    assert "S1" in found[0][1] and "docs/RUNBOOK.md" in found[0][1]
    assert found[0][2]["story_key"] == "S1"


def test_notification_never_carries_the_brief(plan_dir, tmp_path, notes):
    repo = _repo(tmp_path, RULES)

    _ingest(plan_dir, repo, agent_instructions="Add the audit action for logins. SECRETTEXT")

    for _plan, message, _kw in _companion_notes(notes):
        assert "SECRETTEXT" not in message


def test_no_rules_gives_empty_companion_list(plan_dir, tmp_path, notes):
    repo = _repo(tmp_path)

    result = _ingest(plan_dir, repo)

    assert result["companion_files"] == []
    assert _companion_notes(notes) == []


def test_declared_companion_is_not_reported(plan_dir, tmp_path, notes):
    repo = _repo(tmp_path, RULES)

    result = _ingest(plan_dir, repo, files=["pipeline/audit_log.py", "docs/RUNBOOK.md"])

    assert result["companion_files"] == []
    assert _companion_notes(notes) == []


def test_manifest_and_stories_are_identical_with_and_without_rules(plan_dir, tmp_path, notes):
    with_rules = _ingest(plan_dir, _repo(tmp_path, RULES))
    without_rules = _ingest(plan_dir, _repo(tmp_path / "bare"))

    assert with_rules["companion_files"]
    assert without_rules["companion_files"] == []
    assert with_rules["stories"] == without_rules["stories"]
    assert with_rules.get("approval") == without_rules.get("approval")


def test_story_already_done_is_not_reported(tmp_path, notes):
    repo = _repo(tmp_path, RULES)
    stories = {"S1": {"summary": "done one", "status": "done", "files": ["x.py"],
                      "agent_instructions": "Add the audit action."}}

    found = ingest_mod._companion_file_advisories("mine", stories, str(repo))

    assert found == []
    assert _companion_notes(notes) == []


def test_todo_story_is_reported_by_direct_call(tmp_path, notes):
    repo = _repo(tmp_path, RULES)
    stories = {"S1": {"summary": "todo one", "status": "todo", "files": ["x.py"],
                      "agent_instructions": "Add the audit action."}}

    found = ingest_mod._companion_file_advisories("mine", stories, str(repo))

    assert found == [
        {"story": "S1", "needs": ["docs/RUNBOOK.md"], "why": "every audit action is listed there"}
    ]
    assert len(_companion_notes(notes)) == 1


def test_plan_review_warnings_include_companion_text(tmp_path, monkeypatch):
    from pipeline import plan_review
    from pipeline.companion_rules import companion_gaps, companion_text

    monkeypatch.setenv("PIPELINE_BACKEND_DISPATCH", "claude")
    repo = _repo(tmp_path, RULES)
    story = {
        "summary": "s",
        "agent_instructions": "Add the audit action.\nPreflight: run tests\n",
        "files": ["pipeline/x.py"],
    }

    result = plan_review.review_warnings({"repo_root": str(repo), "stories": {"S1": story}})

    expected = companion_text(companion_gaps(story, str(repo)))
    assert expected and "docs/RUNBOOK.md" in expected
    assert expected in result["S1"]
