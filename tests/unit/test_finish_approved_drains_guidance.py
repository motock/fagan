"""``finish_approved`` applies queued PR-comment guidance once the PR opens (ftc-07).

Guidance queued while a story was in progress must not be lost. The approval
path opens the pull request, then drains the queue into ``review_feedback`` and
sends the story back to ``changes_requested`` instead of announcing it approved.
A failed pull-request open never drains, so the queue waits for the retry.
"""

import subprocess

import pytest

import pipeline.review_orchestrator as orch
from pipeline import review_approve_path, story_guidance
from pipeline.story_guidance import fence

PR_URL = "https://gh/pr/7"
PLAN = "p"
STORY = "S1"


def _entry(text):
    return {
        "guidance_id": "g1",
        "text": text,
        "author_label": "alice",
        "source": "pr_comment",
        "queued_at": "2026-12-15T00:00:00+00:00",
    }


def _story(**extra):
    return {
        "summary": "Add thing",
        "status": "tests_passed",
        "worktree": "/nonexistent",
        "review_verdict_sha": "abcdef1234567890",
        "rework_attempts": 1,
        "review_feedback": "stale round text",
        **extra,
    }


@pytest.fixture
def harness(monkeypatch):
    """Stub the PR open, the title check and the notice; record what was notified."""
    notified = []
    monkeypatch.setattr(orch, "_notify_user", lambda *a, **k: notified.append(a[1]))
    monkeypatch.setattr(orch, "_warn_on_pr_title_mismatch", lambda *a, **k: None)
    monkeypatch.setattr(story_guidance, "record_audit", lambda *a, **k: None)
    return notified


def _open(story):
    return review_approve_path.finish_approved(
        plan_name=PLAN, story_key=STORY, story=story,
        worktree=None, security_output=None, cid_kwargs={},
    )


def test_a_story_with_queued_guidance_ends_changes_requested_with_its_pr(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry("rename foo")])

    result = _open(story)

    assert result is None
    assert story["status"] == "changes_requested"
    assert story["pr_url"] == PR_URL


def test_drained_guidance_becomes_the_review_feedback(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry("rename foo")])

    _open(story)

    assert fence("rename foo", "alice") in story["review_feedback"]
    assert "stale round text" in story["review_feedback"]
    assert story["comment_reopens"] == 1


def test_a_drained_story_does_not_announce_the_approval(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry("rename foo")])

    _open(story)

    assert not any("approved by review" in message for message in harness)


def test_a_story_without_queued_guidance_ends_pr_open_as_before(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story()

    result = _open(story)

    assert result is None
    assert story["status"] == "pr_open"
    assert story["pr_url"] == PR_URL
    assert "review_feedback" not in story
    assert "rework_attempts" not in story
    assert "comment_reopens" not in story
    assert any(f"{STORY} approved by review at abcdef12" in message for message in harness)


def test_a_failed_pr_open_never_drains_the_queue(monkeypatch, harness):
    def _fail(*a, **k):
        raise subprocess.CalledProcessError(1, ["gh", "pr", "create"])

    monkeypatch.setattr(orch, "_open_pr", _fail)
    monkeypatch.setattr(orch, "handle_open_pr_failure", lambda *a, **k: {"ok": False})
    queued = [_entry("rename foo")]
    story = _story(queued_guidance=queued)

    _open(story)

    assert story["queued_guidance"] == queued
    assert story["status"] == "tests_passed"
    assert "comment_reopens" not in story
    assert "pr_url" not in story
