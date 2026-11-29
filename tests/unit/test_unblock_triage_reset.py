"""An unblock that carries a fix starts the triage loop-breaker again.

A note or a newly declared file is new information from a person, so
``triage_attempts`` and ``triage_actions`` are deleted with the unblock. A
status-only or clear_fields-only unblock leaves both exactly as they are.
"""

from __future__ import annotations

import pytest

import pipeline.server as p
from pipeline import persistence as ppers
from pipeline import server_tools_lifecycle as lifecycle
from pipeline import unpark as unpark_mod
from pipeline.store import FileStore
from pipeline.triage import triage_allowed

PLAN = "forge"
STORY = "S1"


@pytest.fixture
def plan_dir(tmp_path, monkeypatch):
    d = tmp_path / "plans"
    d.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", d)
    monkeypatch.setattr(ppers, "PLAN_DIR", d)
    monkeypatch.setattr(unpark_mod, "_notify_user", lambda *a, **k: None)
    return d


def _write(**extra) -> None:
    story = {
        "status": "parked",
        "agent_instructions": "brief",
        "files": ["a.py"],
        "triage_attempts": 2,
        "triage_actions": ["rebrief", "park_for_human"],
        **extra,
    }
    FileStore().save_manifest(PLAN, {"plan": PLAN, "stories": {STORY: story}})


def _story() -> dict:
    return FileStore().get_manifest(PLAN)["stories"][STORY]


def _tool(**kwargs) -> dict:
    return lifecycle.unpark_story(PLAN, STORY, [], **kwargs)


def _cli(**kwargs) -> dict:
    return unpark_mod.unpark_story(PLAN, STORY, [], **kwargs)


@pytest.mark.parametrize("unblock", [_tool, _cli], ids=["tool", "cli"])
def test_new_file_resets_both_counters(plan_dir, unblock):
    _write()
    result = unblock(add_files=["b.py"])
    story = _story()
    assert "triage_attempts" not in story
    assert "triage_actions" not in story
    assert result["cleared"] == ["triage_actions", "triage_attempts"]
    assert triage_allowed(story)[0]


@pytest.mark.parametrize("unblock", [_tool, _cli], ids=["tool", "cli"])
def test_already_declared_file_does_not_reset(plan_dir, unblock):
    _write()
    result = unblock(add_files=["a.py"])
    assert _story()["triage_attempts"] == 2
    assert _story()["triage_actions"] == ["rebrief", "park_for_human"]
    assert result["cleared"] == []


@pytest.mark.parametrize("unblock", [_tool, _cli], ids=["tool", "cli"])
def test_status_only_keeps_counters_and_triage_still_refuses(plan_dir, unblock):
    _write()
    result = unblock(status="interrupted")
    assert _story()["triage_attempts"] == 2
    assert result["cleared"] == []
    assert not triage_allowed(_story())[0]


def test_note_resets_both_counters(plan_dir):
    _write()
    result = _tool(note="test_x fails because of y; fix z")
    story = _story()
    assert "triage_attempts" not in story
    assert "triage_actions" not in story
    assert result["cleared"] == ["triage_actions", "triage_attempts"]


@pytest.mark.parametrize("note", ["", "   \n\t"])
def test_blank_note_does_not_reset(plan_dir, note):
    _write()
    result = _tool(note=note)
    assert _story()["triage_attempts"] == 2
    assert result["cleared"] == []


def test_clear_fields_only_keeps_counters(plan_dir):
    _write(rework_attempts=3)
    result = lifecycle.unpark_story(PLAN, STORY, ["rework_attempts"])
    assert _story()["triage_attempts"] == 2
    assert result["cleared"] == ["rework_attempts"]


def test_absent_fields_are_not_an_error_and_not_reported(plan_dir):
    FileStore().save_manifest(
        PLAN, {"plan": PLAN, "stories": {STORY: {"status": "parked", "files": []}}}
    )
    result = _tool(note="fix")
    assert result["cleared"] == []
    assert "triage_attempts" not in _story()


def test_only_the_present_field_is_listed(plan_dir):
    _write()
    story = _story()
    del story["triage_actions"]
    FileStore().save_manifest(PLAN, {"plan": PLAN, "stories": {STORY: story}})
    assert _tool(note="fix")["cleared"] == ["triage_attempts"]


def test_named_in_clear_fields_and_reset_is_listed_once(plan_dir):
    _write()
    result = lifecycle.unpark_story(PLAN, STORY, ["triage_attempts"], note="fix")
    assert result["cleared"] == ["triage_actions", "triage_attempts"]
