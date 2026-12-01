"""A tick that hits a stale manifest save stops, wakes the plan, and fails no story.

The tick reads the manifest, then an operator writes one story field, then the
tick saves its older copy. The save is the real store seam, so the refusal is
the real ``StaleManifestError``. The sweeps and the tick body are stubbed at
the server boundary, since they run git and the dispatch backends.
"""

from __future__ import annotations

import contextlib
import logging

import pytest

# ``pipeline.server`` must be imported before the advance modules: a pre-existing
# import cycle requires it.
from pipeline import advance, advance_ready_dispatch, server
from pipeline.manifest_revision import StaleManifestError
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_plugin import PluginStore

PLAN = "tick-plan"
STORY = "S1"


@pytest.fixture()
def store():
    store = PluginStore(InMemoryRecordStore())
    store.save_manifest(PLAN, {"stories": {STORY: {"status": "todo", "dispatch_attempts": 0}}})
    return store


@pytest.fixture()
def wakes(monkeypatch):
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(advance, "request_wake", lambda plan, reason: recorded.append((plan, reason)))
    for sweep in ("run_triage_sweep", "run_park_options_sweep", "run_wedge_scan", "run_stall_scan"):
        monkeypatch.setattr(advance, sweep, lambda plan_name: None)
    return recorded


def _tick_that_saves_a_copy_loaded_before_an_operator_write(monkeypatch, store, operator_status):
    tick_copy = store.get_manifest(PLAN)

    def impl(plan_name):
        store.update_story(PLAN, STORY, {"status": operator_status})
        store.save_manifest(plan_name, tick_copy)
        return {"ok": True}

    monkeypatch.setattr(server, "_advance_pipeline_locked_impl", impl)


def test_tick_that_saved_a_stale_copy_returns_plan_changed(monkeypatch, store, wakes):
    _tick_that_saves_a_copy_loaded_before_an_operator_write(monkeypatch, store, "todo")

    assert advance._advance_pipeline_locked(PLAN) == {"ok": True, "skipped": "plan_changed"}


def test_tick_that_saved_a_stale_copy_requests_a_wake_for_the_plan(monkeypatch, store, wakes):
    _tick_that_saves_a_copy_loaded_before_an_operator_write(monkeypatch, store, "todo")

    advance._advance_pipeline_locked(PLAN)

    assert wakes == [(PLAN, "manifest changed during tick")]


def test_tick_that_saved_a_stale_copy_logs_one_warning_with_both_revisions(
    monkeypatch, store, wakes, caplog
):
    _tick_that_saves_a_copy_loaded_before_an_operator_write(monkeypatch, store, "todo")

    with caplog.at_level(logging.WARNING, logger="pipeline"):
        advance._advance_pipeline_locked(PLAN)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "changed during its tick" in r.getMessage()]
    assert len(warnings) == 1
    assert PLAN in warnings[0].getMessage()
    assert "loaded revision 1" in warnings[0].getMessage()
    assert "stored revision 2" in warnings[0].getMessage()


def test_tick_that_saved_a_stale_copy_marks_no_story_failed(monkeypatch, store, wakes):
    _tick_that_saves_a_copy_loaded_before_an_operator_write(monkeypatch, store, "in_progress")

    advance._advance_pipeline_locked(PLAN)

    story = store.get_manifest(PLAN)["stories"][STORY]
    assert story["status"] == "in_progress"
    assert story["dispatch_attempts"] == 0


def test_stale_refusal_is_not_counted_as_a_dispatch_failure(monkeypatch, store):
    def dispatch_refused(plan_name, key):
        raise StaleManifestError(plan_name, 1, 2)

    monkeypatch.setattr(advance, "dispatch_story", dispatch_refused)
    monkeypatch.setattr(advance_ready_dispatch, "_advance", lambda: advance)
    monkeypatch.setattr(advance, "_released_plan_lock", lambda plan_name: contextlib.nullcontext())

    with pytest.raises(StaleManifestError):
        advance_ready_dispatch._launch_claimed_story(PLAN, STORY, {"dispatched": []})
