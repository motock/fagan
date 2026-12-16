"""TDD tests for recording the merge commit sha when a story lands.

ADR 0017 decision 13: the CI trigger maps a red default branch to candidate
merges through ``merged_sha`` on the team's stories. ``land_story`` stores the
sha read from the pull request after the merge succeeds, and before the story
is marked done. The read is best effort: it never changes the merge outcome.

Drives the real ``pipeline.advance_merge_land.land_story``. The merge, the
merge-commit read and the done-recording are patched at their module
boundary; the approval digest is the real ``canonical_digest``.
"""

import logging
from datetime import UTC, datetime

import pytest

import pipeline.advance as adv

# pipeline.server is imported explicitly first: a pre-existing import cycle
# makes some pipeline modules unimportable cold in any other order.
import pipeline.server  # noqa: F401
from pipeline import advance_merge_land, forge_poll
from pipeline import merge_approval as approval_mod
from pipeline.ci import settings_for_plan
from pipeline.plan_approval import canonical_digest

PLAN = "merged-sha-plan"
KEY = "MSH-1"
AT = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
PR_URL = "https://github.com/acme/widgets/pull/42"
OID = "d" * 40


def _story(**over):
    story = {
        "summary": "a story",
        "status": "pr_open",
        "worktree": "",
        "pr_url": PR_URL,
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
def forge(monkeypatch):
    """Pin the forge name (no remote probe) and the plan repo root."""
    monkeypatch.setenv("PIPELINE_FORGE", "github")
    monkeypatch.setattr("pipeline.pr._repo_root", lambda: "/plan/root")


@pytest.fixture
def boundary(monkeypatch, forge):
    """Fake the merge, the done-recording and the notifications."""
    seen = {"merge_calls": 0, "recorded_with_sha": "unset", "record_calls": 0}

    def _merge_pr(worktree, story_key, **kwargs):
        seen["merge_calls"] += 1
        return "merged"

    def _record_merged(plan_name, key, story, *args, **kwargs):
        seen["record_calls"] += 1
        seen["recorded_with_sha"] = story.get("merged_sha", "unset")

    monkeypatch.setattr(adv, "_merge_pr", _merge_pr)
    monkeypatch.setattr(advance_merge_land, "_record_merged", _record_merged)
    monkeypatch.setattr(adv, "_default_branch", lambda: "master")
    monkeypatch.setattr(adv, "_mcp_self_source_touched", lambda *a, **k: "")
    monkeypatch.setattr(adv, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr("pipeline.repo_structure.collect", lambda *a, **k: None)
    return seen


def _land(story, manifest, worktree="/wt/story"):
    advance_merge_land.land_story(
        PLAN, KEY, story, manifest, worktree, settings_for_plan(PLAN), _summary()
    )


def test_should_store_the_merge_sha_before_the_story_is_recorded_as_merged(
    boundary, monkeypatch
):
    monkeypatch.setattr(forge_poll, "merge_commit", lambda forge, handle: OID)
    story = _story()

    _land(story, _manifest(story))

    assert boundary["recorded_with_sha"] == OID
    assert story["merged_sha"] == OID


def test_should_read_the_merge_commit_of_the_story_pr_for_the_plan_forge(
    boundary, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        forge_poll,
        "merge_commit",
        lambda forge, handle: calls.append((forge, handle)) or OID,
    )
    story = _story()

    _land(story, _manifest(story))

    assert calls == [("github", PR_URL)]


def test_should_pass_the_gitlab_forge_name_from_the_plan_repo(boundary, monkeypatch):
    monkeypatch.setenv("PIPELINE_FORGE", "gitlab")
    calls = []
    monkeypatch.setattr(
        forge_poll,
        "merge_commit",
        lambda forge, handle: calls.append(forge) or None,
    )
    story = _story()

    _land(story, _manifest(story))

    assert calls == ["gitlab"]


def test_should_store_nothing_when_the_merge_commit_is_unknown(boundary, monkeypatch):
    monkeypatch.setattr(forge_poll, "merge_commit", lambda forge, handle: None)
    story = _story()

    _land(story, _manifest(story))

    assert boundary["record_calls"] == 1
    assert boundary["recorded_with_sha"] == "unset"
    assert "merged_sha" not in story


def test_should_still_record_the_merge_when_the_merge_commit_read_raises(
    boundary, monkeypatch, caplog
):
    secret = "forge-text-that-must-not-be-logged"

    def _boom(forge, handle):
        raise RuntimeError(secret)

    monkeypatch.setattr(forge_poll, "merge_commit", _boom)
    story = _story()

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        _land(story, _manifest(story))

    assert boundary["record_calls"] == 1
    assert boundary["recorded_with_sha"] == "unset"
    assert "merged_sha" not in story
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0].getMessage()
    assert PLAN in warnings[0].getMessage()
    assert KEY in warnings[0].getMessage()
    assert secret not in caplog.text


def test_should_not_read_the_merge_commit_when_the_merge_fails(boundary, monkeypatch):
    calls = []
    monkeypatch.setattr(
        forge_poll,
        "merge_commit",
        lambda forge, handle: calls.append(handle) or OID,
    )

    def _refuse(worktree, story_key, **kwargs):
        raise RuntimeError("gh refused")

    monkeypatch.setattr(adv, "_merge_pr", _refuse)
    story = _story()

    _land(story, _manifest(story))

    assert calls == []
    assert "merged_sha" not in story
    assert story["status"] != "done"


def test_should_leave_the_approval_digest_unchanged_by_a_merged_sha(
    boundary, monkeypatch
):
    story = _story()
    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    manifest = _manifest(story)
    before = canonical_digest(manifest)

    story["merged_sha"] = OID

    assert canonical_digest(manifest) == before


def test_should_not_change_the_approval_digest_when_the_merge_sha_is_recorded(
    boundary, monkeypatch
):
    monkeypatch.setattr(forge_poll, "merge_commit", lambda forge, handle: OID)
    story = _story()
    approval_mod.stamp(story, by="alice", at=AT, head_sha="head-1")
    manifest = _manifest(story)
    before = canonical_digest(manifest)

    _land(story, manifest)

    assert story["merged_sha"] == OID
    assert canonical_digest(manifest) == before
