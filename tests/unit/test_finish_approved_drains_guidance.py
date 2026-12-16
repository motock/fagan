"""``finish_approved`` applies queued PR-comment guidance after the approval (ftc-07).

Guidance queued while a story was in progress must not be lost. The approval
path opens the pull request and announces the approval as it always does; the
queue is then drained into ``review_feedback`` and the story goes back to
``changes_requested``, with one notice saying so. A failed pull-request open
never drains, so the queue waits for the retry.
"""

import subprocess

import pytest

import pipeline.review_orchestrator as orch
from pipeline import review_approve_path, story_guidance
from pipeline.story_guidance import fence

PR_URL = "https://gh/pr/7"
PLAN = "p"
STORY = "S1"
COMMENT = "rename foo"
LABEL = "alice"


def _entry(text):
    return {
        "guidance_id": "g1",
        "text": text,
        "author_label": LABEL,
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
def events(monkeypatch):
    """Every notice as ``(event, message)``, in the order it was sent."""
    sent = []

    def _notify(plan, message, **kwargs):
        sent.append((kwargs.get("event"), message))

    monkeypatch.setattr(orch, "_notify_user", _notify)
    monkeypatch.setattr(orch, "_warn_on_pr_title_mismatch", lambda *a, **k: None)
    monkeypatch.setattr(story_guidance, "record_audit", lambda *a, **k: None)
    return sent


class _Messages:
    """A live view of the notice messages recorded in ``events``, in send order."""

    def __init__(self, events):
        self._events = events

    def __iter__(self):
        return (message for _, message in self._events)


@pytest.fixture
def harness(events):
    return _Messages(events)


def _open(story, *, worktree=None, security_output=None):
    return review_approve_path.finish_approved(
        plan_name=PLAN, story_key=STORY, story=story,
        worktree=worktree, security_output=security_output, cid_kwargs={},
    )


def test_a_story_with_queued_guidance_ends_changes_requested_with_its_pr(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry(COMMENT)])

    result = _open(story)

    assert result is None
    assert story["status"] == "changes_requested"
    assert story["pr_url"] == PR_URL


def test_drained_guidance_becomes_the_review_feedback(monkeypatch, harness):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry(COMMENT)])

    _open(story)

    assert fence(COMMENT, LABEL) in story["review_feedback"]
    assert "stale round text" not in story["review_feedback"]
    assert "rework_attempts" not in story
    assert story["comment_reopens"] == 1


def test_a_drained_approval_is_announced_then_the_story_is_sent_back(monkeypatch, events):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry(COMMENT)])

    _open(story)

    assert [event for event, _ in events] == ["review_approved", "review_changes_requested"]
    approval, sent_back = (message for _, message in events)
    assert f"{STORY} approved by review at abcdef12: {PR_URL}" == approval
    assert sent_back == f"{STORY} sent back: queued PR comments were applied after the approval"


def test_a_drained_story_at_the_reopen_cap_parks_with_one_notice(monkeypatch, events):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry(COMMENT)], comment_reopens=5)

    _open(story)

    assert story["status"] == "parked"
    assert story["parked_reason"] == "comment_cap"
    parked = [message for event, message in events if event == "story_parked"]
    assert parked == [f"{STORY} parked: the limit of PR-comment reopens was reached"]


@pytest.mark.parametrize("comment_reopens", [0, 5])
def test_drain_notices_never_carry_the_comment_text_or_its_author(
    monkeypatch, events, comment_reopens,
):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    story = _story(queued_guidance=[_entry(COMMENT)], comment_reopens=comment_reopens)

    _open(story)

    drained_notices = [message for event, message in events if event != "review_approved"]
    assert drained_notices
    for message in drained_notices:
        assert COMMENT not in message
        assert LABEL not in message


def test_a_drained_approval_still_posts_the_security_comment(monkeypatch, harness, tmp_path):
    monkeypatch.setattr(orch, "_open_pr", lambda *a, **k: PR_URL)
    posted = []
    monkeypatch.setattr(orch, "_post_pr_comment", lambda worktree, body: posted.append(body))
    story = _story(queued_guidance=[_entry(COMMENT)])

    _open(story, worktree=str(tmp_path), security_output="VERDICT: APPROVE")

    assert posted == [orch._format_security_comment("VERDICT: APPROVE")]
    assert story["status"] == "changes_requested"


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
    queued = [_entry(COMMENT)]
    story = _story(queued_guidance=queued)

    _open(story)

    assert story["queued_guidance"] == queued
    assert story["status"] == "tests_passed"
    assert "comment_reopens" not in story
    assert "pr_url" not in story
