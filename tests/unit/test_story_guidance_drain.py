"""Tests for ``pipeline.story_guidance.drain_queued`` (ftc-07).

Guidance for a story still being worked is queued by ``apply_story_guidance``
(ftc-05). ``drain_queued`` applies that queue at the next transition into
review, inside the review path that already holds the plan's manifest. It
appends each entry as a fenced block to ``review_feedback``, counts one
comment reopen, and sends the story back to ``changes_requested``. At the
comment-reopen cap it parks the story with ``comment_cap`` instead.
"""

import logging

import pytest

from pipeline import story_guidance
from pipeline.rebase_conflict_feedback import _merge_ci_rework_feedback
from pipeline.story_guidance import COMMENT_REOPEN_CAP, drain_queued, fence

PLAN = "p"
STORY = "S1"


def _entry(guidance_id, text, label="alice"):
    return {
        "guidance_id": guidance_id,
        "text": text,
        "author_label": label,
        "source": "pr_comment",
        "queued_at": "2026-12-15T00:00:00+00:00",
    }


def _story(**extra):
    return {"summary": "do the thing", "status": "pr_open", **extra}


@pytest.fixture
def audit_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(story_guidance, "record_audit", lambda plan, **kw: calls.append(kw))
    return calls


def test_drain_applies_both_queued_entries_in_order(audit_calls):
    story = _story(queued_guidance=[_entry("g1", "rename foo"), _entry("g2", "add a test")])

    assert drain_queued(PLAN, STORY, story) is True

    expected = _merge_ci_rework_feedback(None, fence("rename foo", "alice"))
    expected = _merge_ci_rework_feedback(expected, fence("add a test", "alice"))
    assert story["review_feedback"] == expected


def test_drain_sends_the_story_back_to_changes_requested(audit_calls):
    story = _story(queued_guidance=[_entry("g1", "rename foo")])

    drain_queued(PLAN, STORY, story)

    assert story["status"] == "changes_requested"


def test_drain_counts_one_comment_reopen_for_the_whole_queue(audit_calls):
    story = _story(queued_guidance=[_entry("g1", "a"), _entry("g2", "b")], comment_reopens=2)

    drain_queued(PLAN, STORY, story)

    assert story["comment_reopens"] == 3


def test_drain_clears_the_queue(audit_calls):
    story = _story(queued_guidance=[_entry("g1", "a")])

    drain_queued(PLAN, STORY, story)

    assert "queued_guidance" not in story or story["queued_guidance"] == []


def test_drain_audits_each_guidance_id_as_drained(audit_calls):
    story = _story(queued_guidance=[_entry("g1", "a"), _entry("g2", "b")])

    drain_queued(PLAN, STORY, story)

    applied = [c for c in audit_calls if c["action"] == "story.guidance_applied"]
    assert [c["detail"]["guidance_id"] for c in applied] == ["g1", "g2"]
    assert all(c["detail"]["drained"] is True for c in applied)
    assert all(c["detail"]["outcome"] == "applied" for c in applied)


@pytest.mark.parametrize("story", [_story(), _story(queued_guidance=[])])
def test_drain_with_no_queue_changes_nothing(audit_calls, story):
    before = dict(story)

    assert drain_queued(PLAN, STORY, story) is False

    assert story == before
    assert audit_calls == []


def test_drain_at_the_reopen_cap_parks_with_comment_cap(audit_calls):
    story = _story(
        queued_guidance=[_entry("g1", "a")], comment_reopens=COMMENT_REOPEN_CAP,
    )

    assert drain_queued(PLAN, STORY, story) is True

    assert story["status"] == "parked"
    assert story["parked_reason"] == "comment_cap"
    assert "review_feedback" not in story
    assert "queued_guidance" not in story or story["queued_guidance"] == []
    assert story["comment_reopens"] == COMMENT_REOPEN_CAP


def test_drain_just_below_the_reopen_cap_still_applies(audit_calls):
    story = _story(
        queued_guidance=[_entry("g1", "a")], comment_reopens=COMMENT_REOPEN_CAP - 1,
    )

    drain_queued(PLAN, STORY, story)

    assert story["status"] == "changes_requested"
    assert story["comment_reopens"] == COMMENT_REOPEN_CAP


def test_drain_drops_a_malformed_entry_and_applies_the_good_one(audit_calls, caplog):
    story = _story(queued_guidance=["not a dict", _entry("g1", "rename foo"), {"guidance_id": "g2", "text": 7, "author_label": "x"}])

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        assert drain_queued(PLAN, STORY, story) is True

    assert story["review_feedback"] == _merge_ci_rework_feedback(None, fence("rename foo", "alice"))
    applied = [c["detail"]["guidance_id"] for c in audit_calls if c["action"] == "story.guidance_applied"]
    assert applied == ["g1"]
    assert "2 malformed" in caplog.text
    assert "rename foo" not in caplog.text


def test_drain_with_only_malformed_entries_still_drains_nothing_useful(audit_calls):
    story = _story(queued_guidance=["not a dict", 42])

    assert drain_queued(PLAN, STORY, story) is False

    assert story["status"] == "pr_open"
    assert "review_feedback" not in story
