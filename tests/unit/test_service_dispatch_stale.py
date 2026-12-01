"""A dispatch refused by a stale manifest save is not a failed dispatch attempt.

``PipelineService.dispatch_story`` turns an unexpected exception into a
structured failure and counts it as a failed attempt. A refused launch record
is different: the plan changed under the dispatch and the next tick re-reads,
so the refusal must reach the tick unchanged and count against nothing.
"""

from __future__ import annotations

import pytest

from pipeline import service as service_module
from pipeline.manifest_revision import StaleManifestError
from pipeline.service import PipelineService

PLAN = "stale-dispatch-plan"
STORY = "S1"


@pytest.fixture()
def recorded_attempts(monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(service_module, "record_dispatch_attempt", lambda result: recorded.append(result))
    monkeypatch.setattr(service_module, "_record_dispatch_resolution", lambda *args, **kwargs: None)
    return recorded


def test_stale_refusal_propagates_unchanged_and_is_not_counted_as_an_attempt(monkeypatch, recorded_attempts):
    def refused(plan_name, story_key):
        raise StaleManifestError(plan_name, 1, 2)

    monkeypatch.setattr(service_module, "_dispatch_story_impl", refused)

    with pytest.raises(StaleManifestError):
        PipelineService().dispatch_story(PLAN, STORY)

    assert recorded_attempts == []


def test_other_dispatch_failure_is_still_returned_as_a_failed_attempt(monkeypatch, recorded_attempts):
    def broken(plan_name, story_key):
        raise OSError("worktree add failed")

    monkeypatch.setattr(service_module, "_dispatch_story_impl", broken)

    result = PipelineService().dispatch_story(PLAN, STORY)

    assert result["ok"] is False
    assert recorded_attempts == [result]
