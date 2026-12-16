"""A landed story records its structural changes; a failed merge records nothing.

Drives the real ``pipeline.advance_merge_land.land_story``. Only its external
boundaries are faked: the merge itself, the notifications, the audit write and
the structure capture (``pipeline.repo_structure.collect``). The approval
digest is the real ``canonical_digest``.
"""

from datetime import UTC, datetime

import pytest

import pipeline.advance as adv
from pipeline import advance_merge_land, repo_structure
from pipeline import merge_approval as approval_mod
from pipeline.ci import settings_for_plan
from pipeline.plan_approval import canonical_digest

PLAN = "structure-plan"
KEY = "STR-1"
AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
STRUCTURE = {"reasons": ["package_added"], "paths": ["svc/package.json"]}


def _story(**over):
    story = {
        "summary": "a story",
        "status": "pr_open",
        "worktree": "",
        "pr_url": "",
        "review_verdict": "APPROVE",
        "review_verdict_sha": "head-1",
        "risk": "low",
        "dependencies": [],
    }
    story.update(over)
    return story


def _manifest(story):
    return {"stories": {KEY: story}}


def _summary() -> dict:
    return {"parked": [], "notify": [], "failed": [], "merged": [], "ci_pending": []}


@pytest.fixture
def merged(monkeypatch):
    """Record what land_story does at its external boundaries."""
    seen = {"merge_calls": 0, "audits": []}

    def _merge_pr(worktree, story_key, **kwargs):
        seen["merge_calls"] += 1

    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
    monkeypatch.setattr(adv, "_default_branch", lambda: "master")
    monkeypatch.setattr(adv, "_mcp_self_source_touched", lambda *a, **k: "")
    monkeypatch.setattr(adv, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_mark_plane_done", lambda *a, **k: None)
    monkeypatch.setattr(adv, "_maybe_record_retro", lambda *a, **k: None)
    monkeypatch.setattr(
        "pipeline.plan_completion.notify_if_plan_completed", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "pipeline.audit.record_audit",
        lambda plan, **kw: seen["audits"].append((plan, kw)),
    )
    return seen


def _land(story, manifest, worktree="/wt/story"):
    advance_merge_land.land_story(
        PLAN, KEY, story, manifest, worktree, settings_for_plan(PLAN), _summary()
    )


def test_should_store_structure_changes_on_a_landed_story(merged, monkeypatch):
    monkeypatch.setattr(repo_structure, "collect", lambda *a, **k: STRUCTURE)
    story = _story()

    _land(story, _manifest(story))

    assert story["status"] == "done"
    assert story["structure_changes"] == STRUCTURE


def test_should_collect_against_the_default_branch_of_the_worktree(merged, monkeypatch):
    calls = []
    monkeypatch.setattr(
        repo_structure, "collect", lambda *a, **k: calls.append(a) or None
    )
    story = _story()

    _land(story, _manifest(story), worktree="/wt/story")

    assert calls == [("/wt/story", "origin/master")]


def test_should_store_nothing_when_collect_returns_none(merged, monkeypatch):
    monkeypatch.setattr(repo_structure, "collect", lambda *a, **k: None)
    story = _story()

    _land(story, _manifest(story))

    assert story["status"] == "done"
    assert "structure_changes" not in story


def test_should_store_nothing_when_the_merge_fails(merged, monkeypatch):
    monkeypatch.setattr(repo_structure, "collect", lambda *a, **k: STRUCTURE)

    def _refuse(worktree, story_key, **kwargs):
        raise RuntimeError("gh refused")

    monkeypatch.setattr(adv, "_merge_pr", _refuse)
    story = _story()

    _land(story, _manifest(story))

    assert story["status"] != "done"
    assert "structure_changes" not in story


def test_should_not_change_the_approval_digest_when_structure_changes_are_recorded(
    merged, monkeypatch
):
    monkeypatch.setattr(repo_structure, "collect", lambda *a, **k: STRUCTURE)
    story = _story()
    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    manifest = _manifest(story)
    before = canonical_digest(manifest)

    _land(story, manifest)

    assert story["structure_changes"] == STRUCTURE
    assert canonical_digest(manifest) == before
