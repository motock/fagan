"""Precedent wording: the overlord reads a person's answer in plain words, not the stored token."""

from __future__ import annotations

from pipeline import overlord_precedent as precedent

PLAN = "WORD-PLAN"
CLASS = "scope_gate"


def _entry(overlord_action, human_action, agree, rationale=""):
    return {
        "plan": PLAN,
        "story_key": "S-1",
        "park_class": CLASS,
        "overlord_action": overlord_action,
        "human_action": human_action,
        "agree": agree,
        "rationale": rationale,
    }


def _line(text):
    return next(line for line in text.splitlines() if line.startswith("- "))


def test_should_render_merge_held_as_merged_it():
    text = precedent.render_precedent([_entry("park", "merge_held", False)])
    assert "human merged it" in _line(text)


def test_should_not_render_the_stored_token_or_the_word_held_for_a_merge_held_entry():
    text = precedent.render_precedent([_entry("proceed", "merge_held", True)])
    assert "merge_held" not in text
    assert "held" not in text


def test_should_render_disagree_when_overlord_parked_and_person_merged():
    text = precedent.render_precedent([_entry("park", "merge_held", False)])
    assert "(disagree)" in _line(text)


def test_should_render_agree_when_overlord_proceeded_and_person_merged():
    text = precedent.render_precedent([_entry("proceed", "merge_held", True)])
    assert "(agree)" in _line(text)


def test_should_print_an_unmapped_token_unchanged():
    text = precedent.render_precedent([_entry("park_for_human", "retry", False)])
    assert "human retry (disagree)" in _line(text)


def test_should_render_missing_human_action_as_not_recorded():
    text = precedent.render_precedent([_entry("park_for_human", None, False)])
    assert "human (not recorded) (disagree)" in _line(text)


def test_should_render_non_string_human_action_as_not_recorded():
    text = precedent.render_precedent([_entry("park_for_human", 7, False)])
    assert "human (not recorded) (disagree)" in _line(text)


def test_should_render_the_header_line_only_when_there_are_no_entries():
    text = precedent.render_precedent([])
    assert text == precedent._GUIDANCE_HEADER
