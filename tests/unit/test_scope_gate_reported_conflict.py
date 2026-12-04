"""The scope gate's send-back path parks a story whose agent reported every
blocked path as a SCOPE-CONFLICT marker in its final report; a report that
names only some of them, or none, is sent back as before."""

import json
import logging

import pytest

import pipeline.server as p
from pipeline import no_progress, review_scope_gate
from pipeline import persistence as ppers
from pipeline import review_orchestrator as ro

OUT_OF_SCOPE = "pipeline/extra.py: outside this story's `files` scope"
SECOND_OUT_OF_SCOPE = "scripts/tool.sh: outside this story's `files` scope"
SECRET_REASON = "secret reason text"


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    return d


@pytest.fixture
def events(monkeypatch):
    calls = []

    def _record(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(ppers, "_notify_user", _record)
    return calls


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(ro, "_first_review_base", lambda _wt: "main")
    return wt


def _manifest(plan_dir, story):
    (plan_dir / "plan.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": {"S1": story}})
    )


def _story(**extra):
    story = {
        "summary": "s",
        "status": "tests_passed",
        "files": ["pipeline/a.py"],
        "rework_attempts": 0,
        "correlation_id": "cid-1",
    }
    story.update(extra)
    return story


def _gate(monkeypatch, story, wt, violations):
    monkeypatch.setattr(ro, "check_branch_scope", lambda *_a, **_k: violations)
    return review_scope_gate.first_review(
        plan_name="plan", story_key="S1", story=story, manifest={"stories": {"S1": story}},
        worktree=str(wt), branch="feature", plan_role_config={}, routing_kw={},
        cid_kwargs={}, before_sha=None,
    )


def _write_done(wt, summary):
    (wt / "agent.log").write_text(f"[step 1] bash: git push\n[step 2] DONE: {summary}\n")


def _on_disk(plan_dir):
    return json.loads((plan_dir / "plan.manifest.json").read_text())["stories"]["S1"]


def _kinds(events):
    return [e["kwargs"].get("event") for e in events]


def test_covering_markers_park_the_story(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "Done. SCOPE-CONFLICT: pipeline/extra.py :: the brief needs it")
    story = _story()
    _manifest(plan_dir, story)
    outcome = _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert outcome.result == {"status": "parked", "reason": "scope_conflict"}
    assert _on_disk(plan_dir)["status"] == "parked"
    assert _on_disk(plan_dir)["parked_reason"] == "scope conflict: pipeline/extra.py"


def test_covering_markers_record_the_scope_conflict(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "SCOPE-CONFLICT: pipeline/extra.py :: needed")
    story = _story()
    _manifest(plan_dir, story)
    _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert _on_disk(plan_dir)["scope_conflict"]["paths"] == ["pipeline/extra.py"]


def test_covering_markers_leave_rework_attempts_unchanged(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "SCOPE-CONFLICT: pipeline/extra.py :: needed")
    story = _story(rework_attempts=1)
    _manifest(plan_dir, story)
    _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert _on_disk(plan_dir)["rework_attempts"] == 1


def test_covering_markers_notify_once_as_parked_and_never_as_scope_gate_failed(
    plan_dir, worktree, monkeypatch, events
):
    _write_done(worktree, "SCOPE-CONFLICT: pipeline/extra.py :: needed")
    story = _story()
    _manifest(plan_dir, story)
    _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert _kinds(events) == ["story_parked"]


def test_partial_markers_are_sent_back_as_today(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "SCOPE-CONFLICT: pipeline/extra.py :: needed")
    story = _story()
    _manifest(plan_dir, story)
    outcome = _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE, SECOND_OUT_OF_SCOPE])
    assert outcome.result is None
    assert "scope_gate_failed" in _kinds(events)
    assert "scope_conflict" not in _on_disk(plan_dir)


def test_no_markers_are_sent_back_as_today(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "all finished")
    story = _story()
    _manifest(plan_dir, story)
    outcome = _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert outcome.result is None
    assert "scope_gate_failed" in _kinds(events)


def test_markers_for_unflagged_paths_are_sent_back_as_today(plan_dir, worktree, monkeypatch, events):
    _write_done(worktree, "SCOPE-CONFLICT: pipeline/other.py :: needed")
    story = _story()
    _manifest(plan_dir, story)
    outcome = _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert outcome.result is None
    assert "scope_gate_failed" in _kinds(events)


def test_unreadable_log_is_sent_back_with_one_warning(plan_dir, worktree, monkeypatch, events, caplog):
    story = _story()
    _manifest(plan_dir, story)

    def _denied(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(no_progress, "_last_done_summary", _denied)
    with caplog.at_level(logging.WARNING, logger="pipeline"):
        outcome = _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert outcome.result is None
    assert "scope_gate_failed" in _kinds(events)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].error_type == "PermissionError"


def test_notification_and_record_hold_paths_but_no_reason_text(plan_dir, worktree, monkeypatch, events, caplog):
    _write_done(worktree, f"SCOPE-CONFLICT: pipeline/extra.py :: {SECRET_REASON}")
    story = _story()
    _manifest(plan_dir, story)
    with caplog.at_level(logging.DEBUG, logger="pipeline"):
        _gate(monkeypatch, story, worktree, [OUT_OF_SCOPE])
    assert SECRET_REASON in _on_disk(plan_dir)["scope_conflict"]["reasons"]["pipeline/extra.py"]
    assert "pipeline/extra.py" in events[0]["args"][1]
    assert SECRET_REASON not in repr(events)
    assert SECRET_REASON not in caplog.text
