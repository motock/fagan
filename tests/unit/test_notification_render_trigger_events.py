"""ADR 0017 trigger events render a labelled subject (enterprise runner sends them).

``default_branch_red`` and ``trigger_stopped`` are plan-level: a story key on
the record must not reach their subject.  ``story_comment_guidance`` is
story-level: its subject carries the story key.
"""

import pytest

from pipeline.notification_render import (
    STORY_LEVEL_EVENTS,
    SUBJECT_LABELS,
    render_notification,
)


def _record(event, key=None, plan="p"):
    rec = {"plan": plan, "payload": {"event": event, "message": "hello"}}
    if key is not None:
        rec["story_key"] = key
    return rec


def test_default_branch_red_subject():
    r = render_notification(_record("default_branch_red"))
    assert r.subject == "[pipeline] default branch failing: p"


def test_trigger_stopped_subject():
    r = render_notification(_record("trigger_stopped"))
    assert r.subject == "[pipeline] trigger stopped: p"


def test_story_comment_guidance_subject():
    r = render_notification(_record("story_comment_guidance"))
    assert r.subject == "[pipeline] PR comment guidance: p"


def test_story_comment_guidance_subject_appends_story_key():
    r = render_notification(_record("story_comment_guidance", key="S-1"))
    assert r.subject == "[pipeline] PR comment guidance: p/S-1"


def test_default_branch_red_subject_never_appends_story_key():
    r = render_notification(_record("default_branch_red", key="S-1"))
    assert r.subject == "[pipeline] default branch failing: p"


def test_trigger_stopped_subject_never_appends_story_key():
    r = render_notification(_record("trigger_stopped", key="S-1"))
    assert r.subject == "[pipeline] trigger stopped: p"


def test_story_comment_guidance_is_story_level():
    assert "story_comment_guidance" in STORY_LEVEL_EVENTS


@pytest.mark.parametrize("event", ["default_branch_red", "trigger_stopped"])
def test_plan_level_trigger_events_are_not_story_level(event):
    assert event in SUBJECT_LABELS
    assert event not in STORY_LEVEL_EVENTS
